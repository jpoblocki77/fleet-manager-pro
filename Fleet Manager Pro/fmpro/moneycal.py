"""Bills: everything the company and you have to pay, by date, with a Pay button where it can be paid by hand. Below it
the money calendar: the company's payments day by day, and the days the account would go below zero.

The dated payments are the ones the company already knows about: loan instalments, truck and trailer lease payments,
garage upkeep, terminal rent on the 1st, crew and mechanics' wages, the Friday truck insurance and office upgrade costs, invoices customers will pay, and company tax that
is owed. Friday is also pay day, but driver pay was set aside from each load as it was delivered, so it's shown
without moving the company balance.

Between those dates the company keeps trading. Each day after today adds the average day of the last four weeks
(freight in, fuel, repairs, tolls and the like out), the same averages the cash-flow forecast uses, so the balance
line is what to expect. "With no new loads" leaves the trading out: only the dated payments, the worst case.
"""
import datetime as dt
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, perms
from .auth import can, login_required, user

bp = Blueprint("moneycal", __name__)
DAY = 86400
WEEK = 7 * DAY
RANGES = [(14, "2 weeks"), (30, "30 days"), (60, "60 days"), (90, "90 days")]


def _midnight(t):
    d = dt.datetime.fromtimestamp(t).date()
    return dt.datetime.combine(d, dt.time()).timestamp()


def events(a, b):
    """The dated payments in [a, b), oldest first: [{"t", "name", "amount" (money in positive, out negative, None
    for a pay day that doesn't touch the balance), "kind", "note", "link", "late", "hand" (it isn't taken by itself: "now" or "later"), "key" (the same for every payment of one bill), "loan"
    (the id of a loan whose next instalment this is)}]. Payments already overdue
    before a are put on a, marked late: they come out at the next run."""
    from . import buildings, cashflow, crew, insurance, invoices, shop, taxes, terminals, upgrades
    out = []

    def add(t, name, amount, kind, note="", link="", hand=False, loan=None, key=None):
        if amount is not None and abs(amount) < 0.005:
            return
        out.append({"t": max(t, a), "name": name, "amount": None if amount is None else round(amount, 2), "kind": kind,
                    "note": note, "link": link, "late": t < a, "hand": hand, "loan": loan, "key": key or name})

    for loan in db.q("SELECT id, lender, installment, balance, next_due, weeks, payments_made FROM loans "
                     "WHERE status='active' ORDER BY next_due"):
        due, bal, n = loan["next_due"], loan["balance"], loan["payments_made"]
        while due < b and bal > 0.01:
            pay = min(loan["installment"], bal)
            n += 1
            add(due, f"Loan instalment · {loan['lender']}", -pay, "loan", f"payment {n} of {loan['weeks']}", "/finance#loans",
                loan=loan["id"] if n == loan["payments_made"] + 1 else None, key=f"loan{loan['id']}")
            bal, due = round(bal - pay, 2), due + WEEK
    for table, label, join, what in (
            ("leases", "Truck lease", "LEFT JOIN trucks v ON v.id=l.truck_id", "TRIM(COALESCE(v.brand,'') || ' ' || COALESCE(v.model,''))"),
            ("trailer_leases", "Trailer lease", "LEFT JOIN trailers v ON v.id=l.trailer_id", "COALESCE(v.name, '')")):
        try:
            rows = db.q(f"SELECT l.id, l.payment, l.payments_made, l.weeks, l.next_due, {what} what FROM {table} l {join} "  # nosec B608  # fixed text in the code
                        "WHERE l.status='active' ORDER BY l.next_due")
        except Exception:                                  # noqa: BLE001  # table not made yet
            rows = []
        for r in rows:
            due, made = r["next_due"], r["payments_made"]
            while due < b and made < r["weeks"]:
                made += 1
                add(due, f"{label} · {r['what'] or 'payment'}", -r["payment"], "lease", f"payment {made} of {r['weeks']}",
                    "/leasing" if table == "leases" else "/trailer-leasing", key=f"{table}{r['id']}")
                due += WEEK
    from . import bankruptcy
    for t, amount in bankruptcy.due(a, b, late=True):
        add(t, "Bankruptcy plan", -amount, "loan", "weekly payment", "/finance#bankruptcy")
    upkeep = db.val("SELECT SUM(upkeep_per_week) FROM garages", (), 0.0) or 0.0
    last = float(db.setting("last_upkeep", "0") or 0)
    if upkeep and last:
        n_garages = db.val("SELECT COUNT(*) FROM garages", (), 0) or 0
        due = last + WEEK
        while due < b:
            add(due, "Garage upkeep", -upkeep, "garage", f"{n_garages} garage{'s' if n_garages != 1 else ''}", "/fleet#garages")
            due += WEEK
    for due, t, rent in terminals.rent_due(a, b):
        add(due, f"Terminal rent · {t['name']}", -rent, "terminal", f"{t['slots']} parking slots" + (" and a garage" if t["garage"] else "") + (", with its buildings" if buildings.upkeep(t["id"]) else ""),
            f"/terminals/{t['id']}")
    for due, d, wage in crew.wages_due(a, b):
        add(due, f"Crew wages · {d['name']}", -wage, "wages", "a week", "/crew", key="crew")
    for due, wage in shop.wages_due(a, b):
        add(due, "Mechanics' wages", -wage, "wages", "a week", "/shop")
    first = True
    for friday in cashflow._paydays(a, b):
        for g, game in (("ats", "ATS"), ("ets2", "ETS2")):
            n = insurance.insured_trucks(g)
            add(friday, f"Truck insurance · {game}", -insurance.premium(g) * n, "insurance",
                f"{n} truck{'s' if n != 1 else ''}", "/insurance")
        add(friday, "Office upgrades", -upgrades.weekly_costs(), "upgrades", "running costs", "/upgrades")
        held = bank.payroll() if first else 0.0
        add(friday, "Driver pay day", None, "payroll",
            (f"{db.setting('currency', '$')}{held:,.2f} set aside for it already" if held >= 0.01 else
             "paid from what was set aside as each load was delivered"), "/bank")
        first = False
    for inv in db.q("SELECT id, payer, amount, due_at, description FROM invoices WHERE status='open' AND due_at<? "
                    "ORDER BY due_at", (b,)):
        add(inv["due_at"], f"Invoice #{inv['id']} · {inv['payer'] or 'customer'}", inv["amount"], "invoice",
            inv["description"] or "", "/invoices")
    year = dt.date.today().year
    for y in taxes.years():
        if y >= year:
            continue
        r = taxes.year_return(y)
        if r["ended"] and not r["filed"]:
            add(a, f"Company tax {y}", -r["tax"], "tax", "owed: file the return on the Finance page", "/finance#taxes", hand="now")
    jan1 = dt.datetime(year + 1, 1, 1).timestamp()
    if a <= jan1 < b:
        r = taxes.year_return(year)
        add(jan1, f"Company tax {year} (estimate)", -r["tax"], "tax",
            f"{r['rate']:g}% of the profit so far; paid when the return is filed", "/finance#taxes", hand="later")
    out.sort(key=lambda e: (e["t"], e["amount"] is None, e["amount"] or 0))
    return out


def calendar(days=30, now=None):
    """{"balance", "days": [{"t", "events", "dated" (their total), "trading", "balance", "bare", "below", "bare_below"}],
    "trading_day", "low", "low_at", "short" (the first day below zero, or None), "bare_short", "money_out", "money_in"}."""
    from . import cashflow, economy, invoices
    now = now or time.time()
    start = _midnight(now)
    end = start + days * DAY
    evs = events(now, end)
    inc, other, hist = cashflow._history(now)
    invoiced = invoices.invoiced_week(now, hist) if hist else 0.0
    terms = invoices.terms() * DAY
    bal = bare = round(economy.balance(), 2)
    out, low, low_at, short, bare_short = [], bal, now, None, None
    i = 0
    for d in range(days):
        a, b = start + d * DAY, start + (d + 1) * DAY
        todays = []
        while i < len(evs) and evs[i]["t"] < b:
            todays.append(evs[i])
            i += 1
        dated = round(sum(e["amount"] for e in todays if e["amount"] is not None), 2)
        trading = 0.0
        if d and hist:             # today's trading has partly happened already and is in the balance
            trading = round((inc - invoiced + (invoiced if a - now >= terms else 0.0) - other) / 7.0, 2)
        bal = round(bal + dated + trading, 2)
        bare = round(bare + dated, 2)
        row = {"t": a, "events": todays, "dated": dated, "trading": trading, "balance": bal, "bare": bare,
               "below": bal < 0, "bare_below": bare < 0}
        out.append(row)
        if bal < low:
            low, low_at = bal, a
        if bal < 0 and short is None:
            short = row
        if bare < 0 and bare_short is None:
            bare_short = row
    return {"balance": out[0]["balance"] - out[0]["dated"] if out else bal, "days": out,
            "trading_day": round((inc - other) / 7.0, 2) if hist else 0.0, "history": hist,
            "low": low, "low_at": low_at, "short": short, "bare_short": bare_short,
            "money_out": round(-sum(e["amount"] for e in evs if (e["amount"] or 0) < 0), 2),
            "money_in": round(sum(e["amount"] for e in evs if (e["amount"] or 0) > 0), 2)}


def bills(cal):
    """The company's payments out of calendar(), the overdue ones first, with the amounts positive."""
    out = [dict(e, amount=-e["amount"]) for d in cal["days"] for e in d["events"] if (e["amount"] or 0) < 0]
    return sorted(out, key=lambda e: (not e["late"], e["t"]))


def by_hand(rows):
    """A member's bills that aren't paid by themselves."""
    return [e for e in rows if e["pay"] and not e["auto"]]


def payoffs():
    """{loan id: what paying it off today costs} of the company's loans."""
    from . import economy
    return {r["id"]: r["payoff"] for r in economy.with_payoff(db.q("SELECT * FROM loans WHERE status='active'"))}


@bp.route("/money-calendar", endpoint="old_page")
@login_required(role="admin")
def old_page():
    return page()


@bp.route("/bills/pay", methods=["POST"])
@login_required
def pay():
    """The Pay buttons. What's paid is worked out again here, so a bill that changed meanwhile is never paid twice."""
    from . import creditcard, economy, house, moneypage, personal_loans, yearlytax
    uid, what, n = user()["id"], request.form.get("what", ""), request.form.get("id", "")
    n = int(n[:12]) if n.isdecimal() else 0
    if what == "company":
        if not can("owner"):
            abort(403)
        kind, text = economy.pay_off_loan(uid, n)
        flash(text, kind)
    elif what in ("card", "tax", "loan", "house"):
        bank.process()
        with bank.lock:
            if what == "card":
                now = time.time()
                bill = next((e["pay"] for e in moneypage.my_bills(uid, now, now + 90 * DAY) if e["pay"] and e["pay"][0] == "card"), None)
                ok, text = creditcard.pay(uid, bill[3]) if bill else (False, "That bill is already paid.")
            else:
                ok, text = yearlytax.pay(uid, n) if what == "tax" else personal_loans.payoff(uid, n) if what == "loan" else house.payoff(uid)
        flash(text, "success" if ok else "error")
    elif what == "all":
        bank.process()
        now, days = time.time(), int(request.form["days"]) if request.form.get("days", "") in {str(d) for d, _l in RANGES} else 30
        with bank.lock:
            due = by_hand(moneypage.my_bills(uid, now, _midnight(now) + days * DAY))
            for e in due:
                ok, text = creditcard.pay(uid, e["pay"][3]) if e["pay"][0] == "card" else yearlytax.pay(uid, e["pay"][1])
                flash(text, "success" if ok else "error")
        if not due:
            flash("There's nothing left to pay.", "info")
    else:
        abort(400)
    if request.form.get("back") == "money":
        return redirect(url_for("moneypage.page"))
    days = request.form.get("days", "")
    return redirect(url_for("moneycal.page", days=days if days in {str(d) for d, _l in RANGES} else None))


@bp.route("/bills")
@login_required
def page():
    from . import bigprojects, moneypage
    bank.process()
    days = request.args.get("days", "30")
    days = int(days) if days.isdecimal() and int(days) in dict(RANGES) else 30
    now = time.time()
    mine = moneypage.my_bills(user()["id"], now, _midnight(now) + days * DAY)
    own = {"mine": moneypage.grouped(mine), "by_hand": by_hand(mine), "paid": moneypage.paid(user()["id"], max(30, days)), "short": moneypage.runs_short(user()["id"], mine), "days": days, "ranges": RANGES}
    if not perms.has("finance"):
        return render_template("bills.html", cal=None, payoff={}, **own)
    cal = calendar(days)
    shown = [d for i, d in enumerate(cal["days"])
             if d["events"] or i == 0 or d is cal["short"] or d is cal["bare_short"]]
    return render_template("bills.html", ours=moneypage.grouped(bills(cal)), payoff=payoffs(), paid_ours=moneypage.paid(None, max(30, days)), projects=bigprojects.under_way(), cal=cal, shown=shown, **own)
