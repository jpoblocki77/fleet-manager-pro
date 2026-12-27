"""Money: the company's and your own money on one page. What there is, what came in and went out this month and last
month, and the next bills. Every figure comes from the page that owns it.

The company's half is for whoever may see its finances (perm "finance"); everybody sees their own half, and only their own.
Money moved between two accounts of the same owner (savings, the reserve, a loan taken out) is neither income nor a cost.
What goes on a credit card counts when it's spent, not again when the card is paid."""
import time

from flask import Blueprint, render_template

from . import bank, db, perms
from .auth import login_required, user

bp = Blueprint("moneypage", __name__)
DAY, AHEAD, NEXT = 86400, 30, 5                            # days ahead bills are looked for, and how many are shown
MOVED = ("savings", "retirement", "retirement withdrawal", "personal loan", "credit card", "card payment")        # a member's own money changing place


def _mine(uid, start, end):
    r = db.one(f"""SELECT COALESCE(SUM(MAX(amount,0)),0) got, COALESCE(-SUM(MIN(amount,0)),0) spent FROM ledger WHERE account='driver' AND user_id=?
                   AND created_at>=? AND created_at<? AND category NOT IN ({','.join('?' * len(MOVED))})""", (uid, start, end, *MOVED))      # nosec B608  # only ? marks
    return {"in": round(r["got"], 2), "out": round(r["spent"], 2), "left": round(r["got"] - r["spent"], 2)}


def months(what):
    """[(label, {in, out, left})] of this month so far and last month. what(start, end) adds one up."""
    from . import reports
    key = reports.month_key()
    out = []
    for k, note in ((key, " so far"), (reports.prev_month(key), "")):
        a, b, label = reports.month_bounds(k)
        out.append((label + note, what(a, b)))
    return out


def _company(start, end):
    from . import reports
    t = reports.ledger_totals(start, end)
    return {"in": t["income_total"], "out": t["expense_total"], "left": t["profit"]}


def my_bills(uid, a, b):
    """What a member has to pay in [a, b), oldest first: [{t, name, amount (positive), note, link, auto, late, pay}].
    auto: it's taken by itself; without it they have to pay it themselves. pay: what the Pay button on Bills sends and
    says, (what, id, words, amount), or None; on a loan's first payment it pays off the whole loan."""
    from . import creditcard, economy, house, household, mygarage, owneroperator, yearlytax
    out = []

    def add(t, name, amount, note, link, auto=True, pay=None):
        if amount >= 0.01:
            out.append({"t": max(t, a), "name": name, "amount": round(amount, 2), "note": note, "link": link, "auto": auto, "late": t < a, "pay": pay})
    homes = db.q("SELECT * FROM homes WHERE user_id=? AND status='owned'", (uid,))
    loans = db.q("SELECT * FROM personal_loans WHERE user_id=? AND status='active'", (uid,))
    for rows, name, link, what, owed in ((homes, "Mortgage", "/house", "house", house.owed), (loans, "Loan #%d", "/bank#loans", "loan", economy.payoff_amount)):
        for r in rows:
            due, bal, n = r["next_due"], r["balance"], r["payments_made"]
            off = (what, r["id"], "Pay it off", owed(r)) if bal > 0.01 else None
            while due < b and bal > 0.01:
                part, n = min(r["installment"], bal), n + 1
                add(due, name % r["id"] if "%" in name else name, part, f"payment {n} of {r['weeks']}", link, pay=off)
                off = None
                bal, due = round(bal - part, 2), bank.next_payday(due)
    if household.enabled():
        due, total = household.next_due(uid), household.bills(uid)[1]
        while due < b:
            add(due, "Household bills", total, "this week's choices", "/household")
            due = bank.next_payday(due)
    weekly = mygarage.weekly(uid)
    due = db.val("SELECT next_due FROM hobby_bills WHERE user_id=?", (uid,)) if weekly else None
    while due and due < b:
        add(due, "My Garage", weekly, "insurance and storage", "/my-garage")
        due = bank.next_payday(due)
    own = owneroperator.active(uid)
    if own:
        due, bal, ins = own["next_due"], own["balance"] if own["how"] == "lease" else 0, owneroperator.insurance()
        while due < b:
            part = min(own["weekly"], bal) if bal > 0.01 else 0
            add(due, "Your own truck", ins + part, "lease payment and insurance" if part else "insurance", "/bank#own-truck")
            bal, due = round(bal - part, 2), bank.next_payday(due)
    c = creditcard.info(uid)
    if c and c["due_at"] and c["due_at"] < b:
        full = c["autopay"] == "full"
        n = c["left"] if full else c["least"]
        add(c["due_at"], "Credit card", n, "the whole statement" if full else "the minimum", "/credit-card", c["autopay"] != "off", ("card", 0, "Pay", n))
    elif c and c["past_due"] > 0.01:
        add(a - 1, "Credit card", c["past_due"], "a missed payment", "/credit-card", False, ("card", 0, "Pay", c["past_due"]))
    for y in yearlytax.info(uid)["due"]:
        if y["due_at"] < b:
            add(y["due_at"], "Income tax", y["tax"], "a late fee is added after this date", "/income-tax", False, ("tax", y["id"], "Pay", y["tax"]))
    out.sort(key=lambda e: (not e["late"], e["t"], e["name"]))
    return out


def company():
    """The company's half."""
    from . import economy, investments, moneycal
    cal = moneycal.calendar(AHEAD)
    bills = moneycal.bills(cal)
    return {"balance": economy.balance(), "aside": round(investments.balance("invest") + investments.balance("reserve"), 2),
            "owed": db.val("SELECT SUM(balance) FROM loans WHERE status='active'", (), 0) or 0, "months": months(_company),
            "bills": bills[:NEXT], "more": max(0, len(bills) - NEXT), "total": round(sum(e["amount"] for e in bills), 2), "coming": cal["money_in"], "short": cal["short"]}


def mine(uid, now=None):
    """A member's own half."""
    from . import creditcard, house, retirement, savings
    now = now or time.time()
    bills = my_bills(uid, now, now + AHEAD * DAY)
    card = creditcard.info(uid)
    owed = (db.val("SELECT SUM(balance) FROM personal_loans WHERE user_id=? AND status='active'", (uid,), 0) or 0) + (card["balance"] if card else 0)
    return {"balance": bank.balance(uid), "savings": savings.balance(uid), "retirement": retirement.balance(uid), "pending": bank.pending(uid), "payday": bank.next_payday(now),
            "owed": round(owed, 2), "mortgage": (house.owned(uid) or {}).get("balance") or 0, "months": months(lambda a, b: _mine(uid, a, b)),
            "bills": bills[:NEXT], "more": max(0, len(bills) - NEXT), "total": round(sum(e["amount"] for e in bills), 2)}


@bp.route("/money")
@login_required
def page():
    bank.process()
    return render_template("money.html", co=company() if perms.has("finance") else None, me=mine(user()["id"]), DAYS=AHEAD)
