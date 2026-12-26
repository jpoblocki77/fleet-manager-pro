"""A house of your own: a member buys a home in their home city from My Bank, when the Owner allows it (Settings, Economy).

* Paid in cash, or 10% or 20% down with a mortgage from the bank: weekly payments on Fridays, right after payday. The
  interest follows the member's credit score (drivercredit.py), and Fair or better is needed. Savings make up what the
  bank account lacks for the down payment. One home at a time.
* While they live in it, the weekly home bill on the Household page isn't charged: the mortgage takes its place. Rented
  out, the tenants pay rent every Friday, and the member pays for the home they picked on the Household page again.
* The home's value moves a little every week, mostly up. The walk is drawn from the home's own seed, so it is the same
  however often it's worked out, and nothing has to be made up after the program was closed.
* Selling pays the value less SELL_FEE_PCT and what's still owed on the mortgage.

Turning it off stops new purchases; homes already bought carry on. The money is on the ledger as "house" (paid) and
"house income" (rent and sales); a driver's linked save game keeps both (savemoney.DRIVER_KEPT).
"""
import logging
import random
import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("house", __name__)

# key, name, price before "Household costs x"
KINDS = [("mobile", "Mobile home", 38_000), ("condo", "Two-bedroom condo", 72_000),
         ("family", "Family house", 120_000), ("ranch", "Ranch with land", 210_000)]
BY_KEY = {k: (name, price) for k, name, price in KINDS}
DOWN = (10, 20, 100)                    # percent paid now; 100 is cash
WEEKS = (52, 104, 156)
APR, LOW_DOWN_APR = 6.5, 1.0            # the mortgage's interest, and what 10% down adds to it
SELL_FEE_PCT = 6.0
RENT_PCT = 0.2                          # rent a week, percent of the home's value
GROWTH, SWING = 0.0008, 0.006           # the value's average change a week, and how much it varies
LOWEST, HIGHEST = 0.6, 2.5              # the value never leaves these times the price
DAY, WEEK = 86400, 7 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS homes (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, game TEXT NOT NULL,
    city TEXT NOT NULL, price REAL NOT NULL, down REAL NOT NULL, principal REAL NOT NULL DEFAULT 0,
    apr REAL NOT NULL DEFAULT 0, weeks INTEGER NOT NULL DEFAULT 0, installment REAL NOT NULL DEFAULT 0,
    balance REAL NOT NULL DEFAULT 0, payments_made INTEGER NOT NULL DEFAULT 0, next_due REAL NOT NULL,
    rented_at REAL, seed TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'owned', created_at REAL NOT NULL,
    sold_at REAL, sold_for REAL);
CREATE INDEX IF NOT EXISTS ix_homes ON homes(user_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_homes_owned ON homes(user_id) WHERE status='owned';
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("homes_on", "0") == "1"


def _cur(v):
    return f"{'-' if v < 0 else ''}{db.setting('currency', '$')}{abs(v):,.2f}"


def name(row):
    return BY_KEY.get(row["kind"], (row["kind"], 0))[0]


def owned(uid):
    """The member's home, or None."""
    return db.one("SELECT * FROM homes WHERE user_id=? AND status='owned'", (uid,))


def lives_in(uid):
    """The member's home when they live in it themselves, else None."""
    row = owned(uid)
    return row if row and not row["rented_at"] else None


# ------------------------------------------------------------------------------------------------------ money
def price(kind):
    """What a home costs now. Household costs x scales it (never to nothing: a free home could be sold for money)."""
    from . import household
    return round(BY_KEY[kind][1] * max(0.05, household.scale()), -2)


def rate(uid, down):
    """The mortgage's interest for this member."""
    from . import drivercredit
    return drivercredit.apr(uid, APR + (LOW_DOWN_APR if down < 20 else 0))


def weekly(principal, apr, weeks):
    r = apr / 100 / 52
    return round(principal * r / (1 - (1 + r) ** -weeks), 2)


def value(row, now=None):
    """What the home is worth: a small step for every whole week since it was bought."""
    n = int(max(0.0, (now or time.time()) - row["created_at"]) // WEEK)
    v = 1.0
    for i in range(min(n, 2600)):
        v *= 1 + GROWTH + random.Random(f"{row['seed']}:{i}").gauss(0, SWING)  # nosec B311  # a game's house prices
        v = max(LOWEST, min(HIGHEST, v))
    return round(row["price"] * v, 2)


def rent(row, now=None):
    return round(value(row, now) * RENT_PCT / 100, 2)


def owed(row, now=None):
    """What paying off the mortgage costs today."""
    return economy.payoff_amount(row, now) if row["balance"] > 0.01 else 0.0


def info(uid, now=None):
    """The home with everything the pages show, or None."""
    row = owned(uid)
    if not row:
        return None
    v, o = value(row, now), owed(row, now)
    fee = round(v * SELL_FEE_PCT / 100, 2)
    return dict(row, name=name(row), value=v, owed=o, equity=round(v - o, 2), fee=fee, proceeds=round(v - fee - o, 2),
                rent=rent(row, now), saves=round(max(0.0, row["balance"] - o), 2), change=round(v - row["price"], 2))


def payment(uid):
    """The mortgage payment a week (0 without one)."""
    row = owned(uid)
    return min(row["installment"], row["balance"]) if row and row["balance"] > 0.01 else 0.0


def _take(uid, need, why, use="", text="", ref=""):
    """Have `need` in the bank account, savings making up what it lacks. Returns what's missing (0 when it's there).
    use: what it counts as on a credit card (creditcard.USES), which pays first when the member put that on it."""
    from . import creditcard, savings
    if use and creditcard.charge(uid, need, use, text, ref):
        return 0.0
    have = round(bank.balance(uid) + max(0.0, savings.balance(uid)), 2)
    if have + 0.001 < need or not savings.cover(uid, need, why):
        return round(max(0.01, need - have), 2)
    return 0.0


def buy(uid, kind, game, down, weeks):
    """Buy a home in the member's home city in that game. Returns (ok, message)."""
    from . import drivercredit, household
    if not enabled():
        return False, "Buying a house is turned off in this company."
    if kind not in BY_KEY or game not in household.GAMES or down not in DOWN or (down < 100 and weeks not in WEEKS):
        return False, "Pick a home and how to pay for it."
    city = household.city(uid, game)
    if not city:
        return False, "Pick your home city on the Household page first: that's where the house will be."
    if down < 100 and not drivercredit.info(uid, marks=0)["oo"]:
        return False, "The bank doesn't give a mortgage with a Poor credit score. Raise it to Fair (580) first, or pay cash."
    now = time.time()
    with bank.lock:
        if owned(uid):
            return False, "You already own a home. Sell it before you buy another."
        cost = price(kind)
        first = cost if down == 100 else round(cost * down / 100, 2)
        principal, apr, inst = round(cost - first, 2), 0.0, 0.0
        if principal > 0:
            apr = rate(uid, down)
            inst = weekly(principal, apr, weeks)
        else:
            weeks = 0
        short = _take(uid, first, "house")
        if short:
            return False, f"Not enough money: it takes {_cur(first)} and your bank account and savings are {_cur(short)} short."
        hid = db.insert("homes", user_id=uid, kind=kind, game=game, city=city, price=cost, down=first, principal=principal,
                        apr=apr, weeks=weeks, installment=inst, balance=round(inst * weeks, 2),
                        next_due=bank.next_payday(now + 3 * DAY), seed=secrets.token_hex(8), created_at=now)
        text = f"House #{hid}: {BY_KEY[kind][0]} in {city}, " + (f"{down}% down payment" if principal else "paid in cash")
        economy.post("house", -first, text, account="driver", user_id=uid)
        db.audit(uid, "house", f"#{hid} bought: {kind} in {city}, {cost:.2f}, {down}% down")
    log.info("member #%s bought a house: %s, %s%% down", uid, kind, down)
    if principal:
        return True, (f"Welcome home! {_cur(first)} down; you pay {_cur(inst)} every Friday for {weeks} weeks "
                      f"at {apr:g}% interest.")
    return True, f"Welcome home! The house is yours: {_cur(first)}."


def payoff(uid):
    """Pay off the mortgage today. Returns (ok, message)."""
    from . import drivercredit
    with bank.lock:
        row = owned(uid)
        if not row or row["balance"] <= 0.01:
            return False, "There's no mortgage to pay off."
        amount = owed(row)
        saved = round(row["balance"] - amount, 2)
        short = _take(uid, amount, "mortgage")
        if short:
            return False, f"Not enough money: it takes {_cur(amount)} and your bank account and savings are {_cur(short)} short."
        economy.post("house", -amount, f"House #{row['id']}: mortgage paid off early", account="driver", user_id=uid)
        db.update("homes", row["id"], balance=0)
        db.audit(uid, "house", f"#{row['id']} mortgage paid off: {amount:.2f}")
    drivercredit.mark(uid, "home_paid_off", f"house #{row['id']}")
    return True, f"The house is all yours: {_cur(amount)} paid." + (f" Paying early saved {_cur(saved)} of interest."
                                                                   if saved >= 0.01 else "")


def let(uid, out):
    """Rent the home out, or move back in. Returns (ok, message)."""
    with bank.lock:
        row = owned(uid)
        if not row:
            return False, "You don't own a home."
        if bool(row["rented_at"]) == bool(out):
            return False, "It's already rented out." if out else "You already live there."
        db.ex("UPDATE homes SET rented_at=? WHERE id=?", (time.time() if out else None, row["id"]))
        db.audit(uid, "house", f"#{row['id']} " + ("rented out" if out else "moved back in"))
    if out:
        return True, (f"Your home is rented out for about {_cur(rent(row))} a week. The first rent comes once the tenants "
                      "have been there most of a week. The home you picked on the Household page is billed again.")
    return True, "Welcome back home. The home bill on the Household page stops while you live here."


def sell(uid):
    """Sell the home: its value, less the agent's fee and the mortgage. Returns (ok, message)."""
    now = time.time()
    with bank.lock:
        row = owned(uid)
        if not row:
            return False, "You don't own a home."
        v, o = value(row, now), owed(row, now)
        fee = round(v * SELL_FEE_PCT / 100, 2)
        net = round(v - fee - o, 2)
        if net < 0:
            short = _take(uid, -net, "house sale")
            if short:
                return False, (f"The sale wouldn't cover the mortgage: you'd have to add {_cur(-net)}, and your bank account "
                               f"and savings are {_cur(short)} short.")
        text = f"House #{row['id']} sold for {_cur(v)}, less {_cur(fee)} in fees" + (f" and {_cur(o)} of mortgage" if o else "")
        economy.post("house income" if net > 0 else "house", net, text, account="driver", user_id=uid)
        db.ex("UPDATE homes SET status='sold', balance=0, rented_at=NULL, sold_at=?, sold_for=? WHERE id=?", (now, v, row["id"]))
        db.audit(uid, "house", f"#{row['id']} sold: {v:.2f}, {net:.2f} after fees and mortgage")
    return True, f"Sold for {_cur(v)}. After {_cur(fee)} in fees" + (f" and {_cur(o)} of mortgage" if o else "") + (
        f", {_cur(net)} is in your bank account." if net >= 0 else f", you paid {_cur(-net)}.")


def process(now=None):
    """Friday's rent and mortgage payment, after payday. Fridays missed while the program was closed are made up."""
    from . import drivercredit
    now = now or time.time()
    with bank.lock:
        for row in db.q("SELECT h.* FROM homes h JOIN users u ON u.id=h.user_id WHERE h.status='owned' AND h.next_due<=? "
                        "AND u.status!='removed' ORDER BY h.id", (now,)):
            uid, bal, made, due = row["user_id"], row["balance"], row["payments_made"], row["next_due"]
            had = bal > 0.01
            while due <= now:
                if row["rented_at"] and row["rented_at"] <= due - 6 * DAY:      # not for a day or two before Friday
                    economy.post("house income", rent(row, due), f"House #{row['id']}: rent (week of "
                                 f"{time.strftime('%b %d', time.localtime(due))})", account="driver", user_id=uid)
                paid = min(row["installment"], bal) if bal > 0.01 else 0.0
                if paid:
                    economy.post("house", -paid, f"House #{row['id']}: mortgage payment {made + 1}/{row['weeks']}",
                                 account="driver", user_id=uid)
                    bal, made = max(0.0, round(bal - paid, 2)), made + 1
                due = bank.next_payday(due)
                db.update("homes", row["id"], balance=bal, payments_made=made, next_due=due)
                if paid:
                    drivercredit.mark(uid, "home_paid" if bank.balance(uid) >= 0 else "home_short", f"house #{row['id']}")
            if had and bal <= 0.01:
                drivercredit.mark(uid, "home_paid_off", f"house #{row['id']}")
                db.notify(uid, "The mortgage is paid off: the house is all yours.", "/house", "success")
            elif had and bank.balance(uid) < 0:
                db.notify(uid, "Your mortgage payment took your bank account below zero. Your next pay covers it.",
                          "/house", "warning")


# ------------------------------------------------------------------------------------------------------ pages
@bp.route("/house")
@login_required
def page():
    from . import bank_views, drivercredit, household, savings
    bank.process()
    who = me = user()
    pick = request.args.get("driver", "")
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not bank_views.may_see(who):
            abort(403)
    uid = who["id"]
    return render_template(
        "house.html", who=who, mine=uid == me["id"], on=enabled(), h=info(uid), kinds=[(k, n, price(k)) for k, n, _ in KINDS],
        cities={g: household.city(uid, g) for g in household.GAMES}, credit=drivercredit.info(uid, marks=0),
        rates={d: rate(uid, d) for d in DOWN if d < 100}, terms=WEEKS, fee_pct=SELL_FEE_PCT, rent_pct=RENT_PCT,
        balance=bank.balance(uid), saved=savings.balance(uid), pay=household.weekly_pay(uid), bills_on=household.enabled(),
        past=[dict(r, name=name(r)) for r in db.q("SELECT * FROM homes WHERE user_id=? AND status='sold' ORDER BY id DESC "
                                                  "LIMIT 10", (uid,))])


def _done(result):
    flash(result[1], "success" if result[0] else "error")
    return redirect(url_for("house.page"))


@bp.route("/house/buy", methods=["POST"])
@login_required
def buy_view():
    n = {k: int(v) if (v := request.form.get(k, "")).isascii() and v.isdigit() and len(v) < 5 else 0 for k in ("down", "weeks")}
    return _done(buy(user()["id"], request.form.get("kind", ""), request.form.get("game", ""), n["down"], n["weeks"]))


@bp.route("/house/payoff", methods=["POST"])
@login_required
def payoff_view():
    return _done(payoff(user()["id"]))


@bp.route("/house/rent", methods=["POST"])
@login_required
def rent_view():
    return _done(let(user()["id"], request.form.get("out") == "1"))


@bp.route("/house/sell", methods=["POST"])
@login_required
def sell_view():
    return _done(sell(user()["id"]))
