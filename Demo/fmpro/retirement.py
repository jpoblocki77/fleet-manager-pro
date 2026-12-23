"""A retirement plan for drivers, with a company match.

A driver picks a share of each payday (0–15%) to put into their retirement account. It comes out before income tax
(taxes.py taxes the payday less the contribution). The company adds a match: retire_match_pct % of what the driver put
in, on up to retire_match_cap % of the pay. The account grows every Friday by retire_return % a year.

Vesting: the driver's own money is always theirs. The company's match becomes theirs after retire_vest_weeks weeks in
the plan (counted from the first contribution); a driver who is removed sooner loses it back to the company.

Taking money out before retiring costs income tax (it went in untaxed) plus a fixed 5% penalty (not a setting), and only the vested part
can be taken out.

On the ledger the plan is account 'retirement'. A contribution is two lines (category "retirement"): out of the
driver's bank account, into the retirement account. The match: out of the company account, in (category "retirement
match"). The save game sync counts the retirement account as the driver's money, like savings.
"""
import datetime as dt
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db
from .auth import can, login_required, user

bp = Blueprint("retirement", __name__)
log = logging.getLogger("fmpro.bank")
MAX_PCT = 15.0
PENALTY_PCT = 5.0       # locked: the early withdrawal penalty isn't a setting
WEEK = 7 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS retire_prefs (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), pct REAL NOT NULL DEFAULT 0, since REAL NOT NULL DEFAULT 0,
    week REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS retire_paid (
    ledger_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, gross REAL NOT NULL, own REAL NOT NULL,
    match REAL NOT NULL, created_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def match_pct():
    return max(0.0, min(200.0, db.setting_f("retire_match_pct", 50.0)))


def match_cap():
    return max(0.0, min(MAX_PCT, db.setting_f("retire_match_cap", 6.0)))


def growth():
    return max(0.0, min(15.0, db.setting_f("retire_return", 5.0)))


def vest_weeks():
    return int(max(0, min(260, db.setting_f("retire_vest_weeks", 26.0))))


def pct(uid):
    return db.val("SELECT pct FROM retire_prefs WHERE user_id=?", (uid,), 0.0) or 0.0


def set_pct(uid, value):
    """From the next payday on, put value % of each payday into the plan."""
    from . import bank
    value = round(max(0.0, min(MAX_PCT, float(value))), 1)
    db.ex("INSERT INTO retire_prefs(user_id, pct, since, week) VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
          "pct=excluded.pct, since=excluded.since", (uid, value, bank.last_payday(), bank.last_payday()))
    return value


def balance(uid):
    from . import economy
    return economy.balance("retirement", uid)


def _sum(uid, category):
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account='retirement' AND user_id=? AND category=?",
                        (uid, category), 0.0) or 0.0, 2)


def free_years():
    return max(0.0, min(50.0, db.setting_f("retire_free_years", 2)))


def first_in(uid):
    """When this driver's first money went into the plan (a payday share or money put in by hand)."""
    return db.val("SELECT MIN(created_at) FROM ledger WHERE account='retirement' AND user_id=? AND category='retirement' "
                  "AND amount>0", (uid,), None)


def free_at(uid):
    """When taking money out stops costing the penalty, or None (no money in yet, or turned off)."""
    f, y = first_in(uid), free_years()
    return f + y * 365 * 86400 if f and y > 0 else None


def penalty_free(uid, now=None):
    t = free_at(uid)
    return t is not None and (now or time.time()) >= t


def started(uid):
    return db.val("SELECT MIN(created_at) FROM retire_paid WHERE user_id=? AND own>0", (uid,), None)


def vested(uid, now=None):
    """True when the company's match is the driver's."""
    now = now or time.time()
    s = started(uid)
    return vest_weeks() == 0 or (s is not None and now - s >= vest_weeks() * WEEK)


def unvested(uid, now=None):
    """The part of the account that is still the company's (its match, before vesting)."""
    if vested(uid, now):
        return 0.0
    return max(0.0, min(balance(uid), _sum(uid, "retirement match") + _sum(uid, "retirement forfeit")))


def own_for(ledger_id):
    """What a payday line put into the plan (taken off before income tax)."""
    return db.val("SELECT own FROM retire_paid WHERE ledger_id=?", (ledger_id,), 0.0) or 0.0


def by_payday(uid):
    """{payday timestamp: the driver's contribution}."""
    return {r["created_at"]: r["own"] for r in db.q("SELECT created_at, SUM(own) own FROM retire_paid WHERE user_id=? "
                                                   "GROUP BY created_at", (uid,))}


def info(uid, now=None):
    now = now or time.time()
    s = started(uid)
    b = balance(uid)
    un = unvested(uid, now)
    return {"balance": b, "pct": pct(uid), "own": _sum(uid, "retirement"),
            "match": _sum(uid, "retirement match"), "growth": _sum(uid, "retirement growth"),
            "taken": -_sum(uid, "retirement withdrawal"), "unvested": un, "available": round(max(0.0, b - un), 2),
            "started": s, "vests_at": (s + vest_weeks() * WEEK) if s and un > 0 else None,
            "match_pct": match_pct(), "match_cap": match_cap(), "growth_pct": growth(), "vest_weeks": vest_weeks(),
            "growth_week": round(max(0.0, b) * growth() / 100 / 52, 2), "free_at": free_at(uid),
            "free_years": free_years(), "penalty_free": penalty_free(uid, now)}


def _post2(uid, category, amount, text, a, b, when):
    c = db.conn()
    with c:
        for account, v in ((a, -amount), (b, amount)):
            c.execute("INSERT INTO ledger(account, user_id, category, amount, description, created_at) VALUES "
                      "(?,?,?,?,?,?)", (account, uid, category, v, text, when))


def process(now=None):
    """On payday, before income tax: each driver's contribution and the company's match; then once a week, the
    growth; and the unvested match of drivers who were removed goes back to the company. Returns the paydays seen."""
    from . import bank, cdl, economy
    now = now or time.time()
    cut = bank.last_payday(now)
    cur = db.setting("currency", "$")
    mp, cap, rate = match_pct(), match_cap(), growth()
    seen = []
    with bank.lock:
        rows = db.q("SELECT l.id, l.user_id, l.amount, l.created_at, p.pct FROM ledger l JOIN retire_prefs p ON "
                    "p.user_id=l.user_id LEFT JOIN retire_paid r ON r.ledger_id=l.id WHERE l.account='driver' AND "
                    "l.category='payday' AND l.amount>0 AND r.ledger_id IS NULL AND p.pct>0 AND l.created_at>p.since "
                    "ORDER BY l.id")
        for r in rows:
            uid = r["user_id"]
            own = round(r["amount"] * r["pct"] / 100, 2) if uid not in cdl.SIMULATED else 0.0
            match = round(min(own, r["amount"] * cap / 100) * mp / 100, 2)
            db.insert("retire_paid", ledger_id=r["id"], user_id=uid, gross=r["amount"], own=own, match=match,
                      created_at=r["created_at"])
            if own >= 0.01:
                _post2(uid, "retirement", own, f"Retirement {r['pct']:g}% of payday (before tax)", "driver",
                       "retirement", r["created_at"])
            if match >= 0.01:
                _post2(uid, "retirement match", match, f"Company match {mp:g}% (up to {cap:g}% of pay)", "company",
                       "retirement", r["created_at"])
            seen.append((uid, own, match))
        db.ex("INSERT OR IGNORE INTO retire_prefs(user_id, pct, since, week) SELECT DISTINCT user_id, 0, ?, ? FROM "
              "ledger WHERE account='retirement' AND user_id IS NOT NULL", (cut, cut))
        for r in db.q("SELECT user_id, week FROM retire_prefs WHERE week<?", (cut,)):
            db.ex("UPDATE retire_prefs SET week=? WHERE user_id=?", (cut, r["user_id"]))
            g = round(max(0.0, balance(r["user_id"])) * rate / 100 / 52, 2)
            if g >= 0.01:
                economy.post("retirement growth", g, f"Growth {rate:g}% a year", account="retirement",
                             user_id=r["user_id"])
        for r in db.q("SELECT DISTINCT l.user_id FROM ledger l JOIN users u ON u.id=l.user_id WHERE "
                      "l.account='retirement' AND u.status='removed'"):
            un = round(unvested(r["user_id"], now), 2)
            if un >= 0.01:
                _post2(r["user_id"], "retirement forfeit", un, "Company match not vested: back to the company",
                       "retirement", "company", now)
                log.info("retirement: driver #%s left before vesting, %.2f back to the company", r["user_id"], un)
    for uid, own, match in seen:
        if own >= 0.01:
            db.notify(uid, f"Retirement: {cur}{own:,.2f} from your pay" + (f" and {cur}{match:,.2f} from the company"
                                                                         if match >= 0.01 else "") + ".",
                      "/retirement", "success")
    return len(seen)


def deposit(uid, amount, now=None):
    """Put money from the driver's bank account into their retirement account by hand. No company match on it.
    Returns (ok, message)."""
    from . import bank, economy
    cur = db.setting("currency", "$")
    try:
        amount = round(float(amount or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0
    if amount < 0.01:
        return False, "Enter an amount to put in."
    with bank.lock:
        have = economy.balance("driver", uid)
        if amount > have + 0.001:
            return False, f"You have {cur}{max(0.0, have):,.2f} in your bank account."
        _post2(uid, "retirement", amount, "Put in by hand", "driver", "retirement", now or time.time())
    return True, f"{cur}{amount:,.2f} moved from your bank account into your retirement account."


def withdraw(uid, amount, now=None):
    """Take vested money out early: income tax on it and the fixed 5% penalty. Returns (ok, message)."""
    from . import bank, economy, taxes
    cur = db.setting("currency", "$")
    amount = round(float(amount or 0), 2)
    if amount < 0.01:
        return False, "Enter an amount to take out."
    with bank.lock:
        avail = info(uid, now)["available"]
        if amount > avail + 0.001:
            return False, f"You can take out up to {cur}{avail:,.2f} (the company's match isn't yours until it vests)."
        tax = round(amount * taxes.income_rate() / 100, 2)
        free = penalty_free(uid, now)
        pen = 0.0 if free else round(amount * PENALTY_PCT / 100, 2)
        economy.post("retirement withdrawal", -amount, "Taken out" if free else "Taken out early", account="retirement", user_id=uid)
        economy.post("retirement withdrawal", amount, "From your retirement account", account="driver", user_id=uid)
        if tax >= 0.01:
            economy.post("income tax", -tax, f"Income tax {taxes.income_rate():g}% on a retirement withdrawal",
                         account="driver", user_id=uid)
        if pen >= 0.01:
            economy.post("retirement penalty", -pen, f"Early withdrawal penalty {PENALTY_PCT:g}%", account="driver",
                         user_id=uid)
    return True, f"{cur}{amount - tax - pen:,.2f} paid into your bank account ({cur}{tax:,.2f} tax, {cur}{pen:,.2f} penalty)."


# --------------------------------------------------------------------------------------------- page
@bp.route("/retirement")
@login_required
def page():
    me = user()
    uid = me["id"]
    if can("owner") and request.args.get("driver", "").isdecimal():
        uid = int(request.args["driver"])
    who = db.one("SELECT id, display_name FROM users WHERE id=?", (uid,)) or me
    hist = db.q("SELECT category, amount, description, created_at FROM ledger WHERE account='retirement' AND user_id=? "
                "ORDER BY created_at DESC, id DESC LIMIT 40", (uid,))
    team = None
    if can("admin"):
        team = db.q("SELECT u.id, u.display_name, COALESCE(p.pct, 0) pct, COALESCE(SUM(l.amount), 0) bal FROM users u "
                    "LEFT JOIN retire_prefs p ON p.user_id=u.id LEFT JOIN ledger l ON l.user_id=u.id AND "
                    "l.account='retirement' WHERE u.status!='removed' GROUP BY u.id ORDER BY bal DESC")
        for t in team:
            t["match_total"] = _sum(t["id"], "retirement match")
    return render_template("retirement.html", r=info(uid), who=who, mine=uid == me["id"], hist=hist, team=team,
                           penalty=PENALTY_PCT, max_pct=MAX_PCT)


@bp.route("/retirement/pct", methods=["POST"])
@login_required
def pct_view():
    try:
        v = float(request.form.get("pct", "0") or 0)
    except ValueError:
        v = 0.0
    v = set_pct(user()["id"], v)
    flash(f"From the next payday on, {v:g}% of your pay goes into your retirement account." if v else
          "Retirement contributions stopped from the next payday on.", "success")
    return redirect(url_for("retirement.page"))


@bp.route("/retirement/deposit", methods=["POST"])
@login_required
def deposit_view():
    ok, msg = deposit(user()["id"], request.form.get("amount", "0"))
    if ok:
        db.audit(user()["id"], "retirement deposit", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("retirement.page"))


@bp.route("/retirement/withdraw", methods=["POST"])
@login_required
def withdraw_view():
    try:
        amount = float(request.form.get("amount", "0") or 0)
    except ValueError:
        amount = 0.0
    ok, msg = withdraw(user()["id"], amount)
    if ok:
        db.audit(user()["id"], "retirement withdrawal", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("retirement.page"))


def year_total(uid, year):
    a, b = dt.datetime(year, 1, 1).timestamp(), dt.datetime(year + 1, 1, 1).timestamp()
    return round(db.val("SELECT SUM(own) FROM retire_paid WHERE user_id=? AND created_at>=? AND created_at<?",
                        (uid, a, b), 0.0) or 0.0, 2)
