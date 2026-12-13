"""Company investments and the emergency reserve: money set aside from the company account.

  * Fixed deposits: 4, 12 or 26 weeks at a fixed rate. Paid back with interest when they mature (checked on payday and
    when the page opens). Broken early: the money comes back, the interest doesn't.
  * The Haulers' Index Fund: buy and sell units at the week's price. The price follows a made-up market that is the
    same for everyone (a seeded random walk, about 7% a year with ups and downs), so it can lose money too.
  * Emergency reserve: money parked for bad weeks. On payday it pays the company back for the week's repairs,
    maintenance and the fines the company paid, as far as it holds. While it holds at least reserve_target, the truck
    insurance is 10% cheaper (insurers like a company with a cushion).

On the ledger the money sits in accounts 'invest' and 'reserve'. Moving it there takes it out of the company account
(category "investment" or "reserve"), and the company-side lines, interest and gains ("investment return") and the
reserve's cover ("reserve cover") are Fleet Manager Pro's own money: kept on top of a linked save and settled into it
from the Save game page, so the game's bank holds what the company really has to spend.
"""
import datetime as dt
import logging
import math
import random
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, growth
from .auth import login_required, user

bp = Blueprint("investments", __name__)
log = logging.getLogger("fmpro.finance")
WEEK = 7 * 86400
# weeks: annual rate %
TERMS = {4: 3.0, 12: 4.0, 26: 5.0}
FUND = "Haulers' Index Fund"
FUND_START = dt.datetime(2026, 1, 2, 12).timestamp()      # a Friday noon: week 0, price 100
DRIFT, SWING = 0.0013, 0.021                              # weekly mean and spread (about 7% a year)
RESERVE_CUT = 0.10
COVERS = ("repairs", "maintenance", "compliance fine", "inspection fine", "licence fine", "traffic ticket", "fines")
_prices = [100.0]

SCHEMA = """
CREATE TABLE IF NOT EXISTS invest_deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT, amount REAL NOT NULL, rate REAL NOT NULL, weeks INTEGER NOT NULL,
    opened_at REAL NOT NULL, matures_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'open', closed_at REAL,
    interest REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS invest_fund (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, units REAL NOT NULL, price REAL NOT NULL,
    amount REAL NOT NULL, gain REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("growth_on", "1") != "0"


# ------------------------------------------------------------------------------------------- the fund's price
def week_of(now=None):
    return max(0, int(((now or time.time()) - FUND_START) // WEEK))


def price_at_week(w):
    while len(_prices) <= w:
        i = len(_prices)
        r = random.Random(f"fmp-fund-{i}").gauss(DRIFT, SWING)  # nosec B311  # game randomness, not security
        _prices.append(round(max(5.0, _prices[-1] * math.exp(r)), 4))
    return _prices[w]


def price(now=None):
    return round(price_at_week(week_of(now)), 2)


def chart(now=None, weeks=26):
    w = week_of(now)
    return [{"week": i, "price": round(price_at_week(i), 2),
             "t": FUND_START + i * WEEK} for i in range(max(0, w - weeks + 1), w + 1)]


def holding():
    """(units, cost basis) of the fund the company holds."""
    r = db.one("SELECT SUM(CASE WHEN kind='buy' THEN units ELSE -units END) u FROM invest_fund")
    units = round((r["u"] if r else 0) or 0, 6)
    basis = round(db.val("SELECT SUM(CASE WHEN kind='buy' THEN amount ELSE -(amount-gain) END) FROM invest_fund", (),
                         0.0) or 0.0, 2)
    return (units, basis) if units > 1e-6 else (0.0, 0.0)


def _move(account, category, amount, text, now):
    """Company money to (amount > 0) or from (amount < 0) an investment account."""
    c = db.conn()
    with c:
        for acc, cat, amt in (("company", category, -amount), (account, category, amount)):
            c.execute("INSERT INTO ledger(account, user_id, category, amount, description, created_at) VALUES (?,?,?,?,?,?)",
                      (acc, None, cat, round(amt, 2), text, now))


def balance(account):
    """What the "invest" or "reserve" account holds (they belong to no one, so not economy.balance)."""
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account=? AND user_id IS NULL", (account,), 0.0) or 0.0, 2)


# ------------------------------------------------------------------------------------------- deposits
def open_deposit(amount, weeks, now=None):
    now = now or time.time()
    try:
        amount, weeks = round(float(amount), 2), int(weeks)
    except (TypeError, ValueError):
        return False, "Enter the amount and pick a term."
    if weeks not in TERMS or amount < 100:
        return False, "A deposit is at least 100, for 4, 12 or 26 weeks."
    cur = growth.cur()
    if growth.company_cash() < amount:
        return False, f"The company account doesn't have {cur}{amount:,.0f}."
    rate = TERMS[weeks]
    did = db.insert("invest_deposits", amount=amount, rate=rate, weeks=weeks, opened_at=now, matures_at=now + weeks * WEEK)
    _move("invest", "investment", amount, f"Fixed deposit #{did}: {weeks} weeks at {rate:g}%", now)
    return True, f"Deposited {cur}{amount:,.0f} for {weeks} weeks at {rate:g}% a year."


def interest_of(d):
    return round(d["amount"] * d["rate"] / 100 * d["weeks"] / 52, 2)


def close_deposit(did, now=None, early=False):
    now = now or time.time()
    d = db.one("SELECT * FROM invest_deposits WHERE id=? AND status='open'", (did,))
    if not d:
        return False, "That deposit isn't open."
    if not early and d["matures_at"] > now:
        return False, "That deposit hasn't matured yet."
    gain = 0.0 if early and d["matures_at"] > now else interest_of(d)
    c = db.conn()
    with c:
        if c.execute("UPDATE invest_deposits SET status=?, closed_at=?, interest=? WHERE id=? AND status='open'",
                     ("broken" if gain == 0 and d["matures_at"] > now else "paid", now, gain, did)).rowcount != 1:
            return False, "That deposit isn't open."
    _move("invest", "investment", -d["amount"], f"Fixed deposit #{did} paid back", now)
    growth.post("investment return", gain, f"Interest on fixed deposit #{did}", now)
    cur = growth.cur()
    if gain:
        return True, f"Deposit #{did} paid back: {cur}{d['amount']:,.0f} plus {cur}{gain:,.2f} interest."
    return True, f"Deposit #{did} broken early: {cur}{d['amount']:,.0f} back, no interest."


def mature(now=None):
    now = now or time.time()
    out = []
    for d in db.q("SELECT id FROM invest_deposits WHERE status='open' AND matures_at<=?", (now,)):
        ok, msg = close_deposit(d["id"], now)
        if ok:
            out.append(d["id"])
            growth.notify_admins(msg, "/investments", "success")
    return out


# ------------------------------------------------------------------------------------------- the fund
def buy(amount, now=None):
    now = now or time.time()
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "Enter the amount to invest."
    if amount < 100:
        return False, "Invest at least 100."
    cur = growth.cur()
    if growth.company_cash() < amount:
        return False, f"The company account doesn't have {cur}{amount:,.0f}."
    p = price(now)
    units = round(amount / p, 6)
    db.insert("invest_fund", kind="buy", units=units, price=p, amount=amount, created_at=now)
    _move("invest", "investment", amount, f"{FUND}: bought {units:,.3f} units at {cur}{p:,.2f}", now)
    return True, f"Bought {units:,.3f} units of the {FUND} at {cur}{p:,.2f} ({cur}{amount:,.0f})."


def sell(share=1.0, now=None):
    """Sell a share (0..1) of the holding at this week's price."""
    now = now or time.time()
    units, basis = holding()
    if units <= 0:
        return False, "The company holds no units."
    share = max(0.0, min(1.0, float(share)))
    sold = round(units * share, 6)
    if sold <= 0:
        return False, "Pick how much to sell."
    p = price(now)
    value = round(sold * p, 2)
    cost = round(basis * share, 2)                   # the average price paid for the units sold
    gain = round(value - cost, 2)
    db.insert("invest_fund", kind="sell", units=sold, price=p, amount=value, gain=gain, created_at=now)
    _move("invest", "investment", -cost, f"{FUND}: sold {sold:,.3f} units", now)
    growth.post("investment return", gain, f"{FUND}: {'gain' if gain >= 0 else 'loss'} on {sold:,.3f} units", now)
    cur = growth.cur()
    return True, (f"Sold {sold:,.3f} units at {cur}{p:,.2f}: {cur}{value:,.0f} "
                  f"({'+' if gain >= 0 else '-'}{cur}{abs(gain):,.0f} on what they cost).")


# ------------------------------------------------------------------------------------------- the reserve
def reserve_target():
    return max(0.0, db.setting_f("reserve_target", 25000.0))


def reserve_move(amount, now=None):
    """Into the reserve (amount > 0) or back to the company (amount < 0)."""
    now = now or time.time()
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "Enter an amount."
    cur = growth.cur()
    if not amount:
        return False, "Enter an amount."
    if amount > 0 and growth.company_cash() < amount:
        return False, f"The company account doesn't have {cur}{amount:,.0f}."
    if amount < 0 and balance("reserve") < -amount - 0.005:
        return False, f"The reserve holds only {cur}{balance('reserve'):,.0f}."
    _move("reserve", "reserve", amount, "Into the emergency reserve" if amount > 0 else "Out of the emergency reserve", now)
    return True, (f"{cur}{abs(amount):,.0f} {'into' if amount > 0 else 'out of'} the reserve: it holds "
                  f"{cur}{balance('reserve'):,.0f}.")


def insurance_factor():
    t = reserve_target()
    return 1.0 - RESERVE_CUT if on() and t > 0 and balance("reserve") >= t else 1.0


def cover(a, b, now=None):
    """Pay the company back from the reserve for the repairs, maintenance and company fines booked between a and b."""
    now = now or time.time()
    have = balance("reserve")
    if have < 0.01:
        return 0.0
    q = ",".join("?" * len(COVERS))
    spent = -(db.val(f"SELECT SUM(amount) FROM ledger WHERE account='company' AND category IN ({q}) AND amount<0 "  # nosec B608  # fixed text
                     "AND created_at>? AND created_at<=?", (*COVERS, a, b), 0.0) or 0.0)
    pay = round(min(have, spent), 2)
    if pay < 0.01:
        return 0.0
    when = time.strftime("%b %d", time.localtime(b))
    c = db.conn()
    with c:
        for acc, amt in (("reserve", -pay), ("company", pay)):
            c.execute("INSERT INTO ledger(account, user_id, category, amount, description, created_at) VALUES (?,?,?,?,?,?)",
                      (acc, None, "reserve cover", amt, f"The reserve covers the week's repairs and fines (to {when})", now))
    if balance("reserve") < reserve_target() <= have:
        growth.notify_admins("The emergency reserve dropped below its target: the insurance discount stops until it's "
                             "topped up.", "/investments", "warning")
    return pay


def process(now=None):
    """From the payday chain: deposits that matured, and the reserve's cover for each week that ended."""
    now = now or time.time()
    mature(now)
    for week in growth.weeks_due("reserve_cover_week", now):
        cover(week - WEEK, week, now)


def summary(now=None):
    now = now or time.time()
    units, basis = holding()
    value = round(units * price(now), 2)
    dep = round(db.val("SELECT SUM(amount) FROM invest_deposits WHERE status='open'", (), 0.0) or 0.0, 2)
    return {"deposits": dep, "units": units, "basis": basis, "value": value, "price": price(now),
            "reserve": balance("reserve"), "target": reserve_target(), "total": round(dep + value + balance("reserve"), 2),
            "returns": round(db.val("SELECT SUM(amount) FROM ledger WHERE category='investment return'", (), 0.0) or 0.0, 2),
            "covered": round(db.val("SELECT SUM(amount) FROM ledger WHERE category='reserve cover' AND account='company'",
                                    (), 0.0) or 0.0, 2)}


# ------------------------------------------------------------------------------------------- page
@bp.route("/investments")
@login_required
def page():
    now = time.time()
    mature(now)
    deps = db.q("SELECT * FROM invest_deposits ORDER BY status='open' DESC, opened_at DESC LIMIT 30")
    for d in deps:
        d["interest_due"] = interest_of(d)
    trades = db.q("SELECT * FROM invest_fund ORDER BY created_at DESC LIMIT 20")
    return render_template("investments.html", s=summary(now), deps=deps, trades=trades, terms=TERMS, fund=FUND,
                           chart=chart(now), on=on(), now=now, cut=round(RESERVE_CUT * 100))


@bp.route("/investments/deposit", methods=["POST"])
@login_required(role="admin")
def deposit_view():
    ok, msg = open_deposit(request.form.get("amount"), request.form.get("weeks"))
    return _done(ok, msg, "fixed deposit")


@bp.route("/investments/deposit/<int:did>/break", methods=["POST"])
@login_required(role="admin")
def break_view(did):
    ok, msg = close_deposit(did, early=True)
    return _done(ok, msg, "fixed deposit")


@bp.route("/investments/fund", methods=["POST"])
@login_required(role="admin")
def fund_view():
    if request.form.get("sell"):
        try:
            share = float(request.form.get("share") or 100) / 100
        except ValueError:
            share = 0.0
        ok, msg = sell(share)
    else:
        ok, msg = buy(request.form.get("amount"))
    return _done(ok, msg, "index fund")


@bp.route("/investments/reserve", methods=["POST"])
@login_required(role="admin")
def reserve_view():
    try:
        amount = float(request.form.get("amount") or 0)
    except ValueError:
        amount = 0.0
    if request.form.get("out"):
        amount = -abs(amount)
    ok, msg = reserve_move(abs(amount) if not request.form.get("out") else amount)
    return _done(ok, msg, "emergency reserve")


def _done(ok, msg, what):
    if ok:
        db.audit(user()["id"], what, msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("investments.page"))
