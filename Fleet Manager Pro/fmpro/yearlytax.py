"""The yearly income tax bill, instead of tax taken from every payday (taxes.py). Off until the Owner turns it on
(Settings, Economy): then nothing is withheld, and once a year every member owes RATE % of their gross wages.

* Each member has their own tax year: 365 days on their in-game clock (gametime.py), or a real year if that ends first.
  It starts when this is turned on, or when they join. Paydays taxed before that aren't taxed again.
* Wages are the paydays (tax_paid.bill_id says which year each belongs to). What they put into retirement comes off
  first, since it's taxed when it's taken out (retirement.withdraw).
* When the year ends the bill arrives, with PAY_DAYS real days to pay it from the bank account and savings, or with a
  credit card: all of it, or what fits on the card with the rest from the bank account. Not paid by
  then: LATE_PCT % is added, it's all taken from the bank account, even below zero, and the credit score drops.
* The rate is fixed: no setting changes it. It's a little less for a member who passed the tax course (taxes.rate_for).
* Turning it off ends everyone's year there and then, with a bill for the wages so far.

The calculator on the page estimates a year's tax from a week's pay; yearly_tax.js works it out as the member types.
"""
import logging
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy, gametime
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("yearlytax", __name__)
DAY = 86400
RATE = 18.0                             # % of gross wages
YEAR_DAYS, PAY_DAYS, REMIND, LATE_PCT = 365, 30, 3, 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS income_tax_years (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), started_at REAL NOT NULL, start_age REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', ended_at REAL, gross REAL NOT NULL DEFAULT 0, retirement REAL NOT NULL DEFAULT 0,
    rate REAL NOT NULL DEFAULT 0, tax REAL NOT NULL DEFAULT 0, late REAL NOT NULL DEFAULT 0, due_at REAL,
    reminded INTEGER NOT NULL DEFAULT 0, paid_at REAL);
CREATE INDEX IF NOT EXISTS ix_income_tax_years ON income_tax_years(user_id, status);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "bill_id" not in {r[1] for r in c.execute("PRAGMA table_info(tax_paid)")}:
        c.execute("ALTER TABLE tax_paid ADD COLUMN bill_id INTEGER")
    c.commit()


def enabled():
    return db.setting("income_tax_yearly", "0") == "1"


def _cur(v):
    return f"{db.setting('currency', '$')}{v:,.2f}"


def _day(t):
    return time.strftime("%b %d, %Y", time.localtime(t))


def _open(uid):
    return db.one("SELECT y.*, u.game_age FROM income_tax_years y JOIN users u ON u.id=y.user_id WHERE y.user_id=? AND y.status='open' ORDER BY y.id DESC LIMIT 1", (uid,))


def year_of(uid, now=None):
    """The id of the member's year under way, started now if there's none. Call with bank.lock held."""
    y = _open(uid)
    return y["id"] if y else db.insert("income_tax_years", user_id=uid, started_at=now or time.time(),
                                       start_age=db.val("SELECT game_age FROM users WHERE id=?", (uid,), 0.0) or 0.0)


def _wages(yid):
    """(gross wages, retirement contributions) of a year so far."""
    r = db.one("SELECT SUM(t.gross) gross, SUM(COALESCE(rp.own,0)) own FROM tax_paid t LEFT JOIN retire_paid rp ON rp.ledger_id=t.ledger_id WHERE t.bill_id=?", (yid,))
    return round(r["gross"] or 0.0, 2), round(r["own"] or 0.0, 2)


def tax_on(gross, own, rate):
    return round(max(0.0, gross - own) * rate / 100, 2)


def _gone(y, now):
    """Days of the year gone by: game days, or real days if there are more of those."""
    return max(0.0, (y["game_age"] - y["start_age"]) / gametime.DAY, (now - y["started_at"]) / DAY)


# ------------------------------------------------------------------------------------------------ the year ends, the bill is due
def _close(y, now):
    from . import taxes
    uid, (gross, own), rate = y["user_id"], _wages(y["id"]), taxes.rate_for(y["user_id"], yearly=True)
    tax = tax_on(gross, own, rate)
    db.update("income_tax_years", y["id"], status="due" if tax else "paid", ended_at=now, gross=gross, retirement=own, rate=rate, tax=tax,
              due_at=now + PAY_DAYS * DAY if tax else None, paid_at=None if tax else now)
    if tax:
        db.notify(uid, f"Your tax year is over. You owe {_cur(tax)} income tax on {_cur(gross)} gross wages, due {_day(now + PAY_DAYS * DAY)}.", "/income-tax", "warning")
        log.info("member #%s: income tax bill %.2f on %.2f", uid, tax, gross)


def _collect(y, now):
    """Nobody paid it in time: the late fee is added and it all comes out of the bank account."""
    from . import drivercredit, savings
    late = round(y["tax"] * LATE_PCT / 100, 2)
    owed = round(y["tax"] + late, 2)
    have = round(max(0.0, savings.balance(y["user_id"])) + bank.balance(y["user_id"]), 2)
    savings.cover(y["user_id"], min(owed, have), "income tax")               # savings make up what they can
    economy.post("income tax", -y["tax"], f"Income tax {y['rate']:g}%, tax year ended {_day(y['ended_at'])}", account="driver", user_id=y["user_id"])
    economy.post("income tax", -late, f"Late fee {LATE_PCT}% on the income tax", account="driver", user_id=y["user_id"])
    db.update("income_tax_years", y["id"], status="paid", late=late, paid_at=now)
    drivercredit.mark(y["user_id"], "tax_missed", now=now)
    db.notify(y["user_id"], f"Your income tax wasn't paid in time. {_cur(owed)} was taken from your bank account, with a {LATE_PCT}% late fee.", "/income-tax", "error")


def process(now=None):
    """Called on payday runs, after taxes.process has put the new paydays into their years."""
    from . import cdl
    now = now or time.time()
    with bank.lock:
        on = enabled()
        if on:
            for u in db.q("SELECT id FROM users WHERE status='active' AND username!='former-drivers' AND id NOT IN "
                          "(SELECT user_id FROM income_tax_years WHERE status='open')"):
                if u["id"] not in cdl.SIMULATED:
                    year_of(u["id"], now)
        for y in db.q("SELECT y.*, u.game_age FROM income_tax_years y JOIN users u ON u.id=y.user_id WHERE y.status='open' AND u.status='active'"):
            if not on or _gone(y, now) >= YEAR_DAYS:
                _close(y, now)
                if on:
                    year_of(y["user_id"], now)
        for y in db.q("SELECT y.* FROM income_tax_years y JOIN users u ON u.id=y.user_id WHERE y.status='due' AND u.status='active'"):
            if y["due_at"] <= now:
                _collect(y, now)
            elif not y["reminded"] and y["due_at"] - now <= REMIND * DAY:
                db.update("income_tax_years", y["id"], reminded=1)
                db.notify(y["user_id"], f"Your income tax of {_cur(y['tax'])} is due {_day(y['due_at'])}.", "/income-tax", "warning")


def pay(uid, yid, with_card=False):
    """with_card: as much as fits goes on their credit card, the bank account pays the rest. Returns (ok, message)."""
    from . import creditcard
    from .house import _take
    with bank.lock:
        y = db.one("SELECT * FROM income_tax_years WHERE id=? AND user_id=? AND status='due'", (yid, uid))
        if not y:
            return False, "That bill is already paid."
        on_card = min(y["tax"], creditcard.room(uid)) if with_card else 0.0
        if with_card and on_card < 0.01:
            return False, "Nothing more can go on your credit card right now."
        rest = round(y["tax"] - on_card, 2)
        short = _take(uid, rest, "income tax") if rest else 0.0
        if short and on_card:
            return False, f"Not enough money: {_cur(on_card)} fits on your credit card, and your bank account and savings are {_cur(short)} short of the other {_cur(rest)}."
        if short:
            return False, f"Not enough money: you owe {_cur(y['tax'])} and your bank account and savings are {_cur(short)} short."
        if on_card:
            creditcard.put(uid, on_card, "tax", "Income tax", f"tax{y['id']}")
        economy.post("income tax", -y["tax"], f"Income tax {y['rate']:g}%, tax year ended {_day(y['ended_at'])}", account="driver", user_id=uid)
        db.update("income_tax_years", y["id"], status="paid", paid_at=time.time())
        db.audit(uid, "income tax", f"#{y['id']} paid: {y['tax']:.2f} on {y['gross']:.2f}")
    return True, f"{_cur(y['tax'])} income tax paid" + (f", {_cur(on_card)} of it with your credit card." if on_card else ".")


# ------------------------------------------------------------------------------------------------ the page and the calculator
def weekly_pay(uid):
    """What an average week of the last eight paid, or 0."""
    rows = db.q("SELECT amount FROM ledger WHERE account='driver' AND category='payday' AND amount>0 AND user_id=? ORDER BY created_at DESC LIMIT 8", (uid,))
    return round(sum(r["amount"] for r in rows) / len(rows), 2) if rows else 0.0


def _weeks_left(y, now):
    """Paydays still to come this tax year, at the pace their game clock has gone since it began (once there's a week to go by)."""
    real, game = (now - y["started_at"]) / DAY, (y["game_age"] - y["start_age"]) / gametime.DAY
    left = YEAR_DAYS - real
    if real >= 7 and game > real:
        left = min(left, (YEAR_DAYS - game) / (game / real))
    return max(0, round(left / 7))


def estimate(earned, weekly, weeks, own_pct, rate):
    """The calculator: a year's gross wages, what isn't taxed, the tax, and what to put aside from each week still to come."""
    gross = round(earned + weekly * weeks, 2)
    own = round(gross * own_pct / 100, 2)
    tax = tax_on(gross, own, rate)
    return {"gross": gross, "own": own, "tax": tax, "left": round(gross - own - tax, 2), "aside": round(tax / weeks, 2) if weeks else tax}


def info(uid, now=None):
    from . import taxes
    now, y = now or time.time(), _open(uid)
    rate = taxes.rate_for(uid, yearly=enabled() or db.setting_f("income_tax_pct", 0) <= 0)
    if y:
        gross, own = _wages(y["id"])
        gone = min(YEAR_DAYS, _gone(y, now))
        y = dict(y, gross=gross, own=own, sofar=tax_on(gross, own, rate), pct=round(gone / YEAR_DAYS * 100), left=max(1, math.ceil(YEAR_DAYS - gone)),
                 latest=y["started_at"] + YEAR_DAYS * DAY)
    return {"on": enabled(), "rate": rate, "now": y,
            "due": db.q("SELECT * FROM income_tax_years WHERE user_id=? AND status='due' ORDER BY due_at", (uid,)),
            "past": db.q("SELECT * FROM income_tax_years WHERE user_id=? AND status='paid' AND tax>0 ORDER BY ended_at DESC LIMIT 20", (uid,))}


def calculator(uid, i, args, now=None):
    """What the calculator starts with, or what was sent in, and the answer."""
    from . import retirement
    y = i["now"]

    def num(key, usual, most):
        try:
            v = float(args.get(key, ""))
        except ValueError:
            return usual
        return min(most, max(0.0, v)) if math.isfinite(v) else usual
    v = {"earned": num("earned", y["gross"] if y else 0.0, 1e9), "weekly": num("weekly", weekly_pay(uid), 1e8),
         "weeks": int(num("weeks", _weeks_left(y, now or time.time()) if y else 52, 520)), "own_pct": num("own_pct", float(retirement.pct(uid) or 0), 100), "rate": i["rate"]}
    return dict(v, **estimate(**v))


@bp.route("/income-tax")
@login_required
def page():
    from . import bank_views, creditcard, savings
    bank.process()
    who = me = user()
    pick = request.args.get("driver", "")
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not bank_views.may_see(who):
            abort(403)
    i = info(who["id"])
    return render_template("income_tax.html", who=who, mine=who["id"] == me["id"], t=i, calc=calculator(who["id"], i, request.args), balance=bank.balance(who["id"]),
                           saved=savings.balance(who["id"]), card_room=creditcard.room(who["id"]), payday_pct=db.setting_f("income_tax_pct", 0), late=LATE_PCT, pay_days=PAY_DAYS, year_days=YEAR_DAYS)


@bp.route("/income-tax/<int:yid>/pay", methods=["POST"])
@login_required
def pay_view(yid):
    ok, text = pay(user()["id"], yid, request.form.get("how") == "card")
    flash(text, "success" if ok else "error")
    return redirect(url_for("yearlytax.page"))
