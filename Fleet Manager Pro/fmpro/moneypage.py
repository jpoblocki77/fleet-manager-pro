"""Money: the company's and your own money on one page. What there is, what came in and went out this month and last
month, and the next bills. Every figure comes from the page that owns it.

The company's half is for whoever may see its finances (perm "finance"); everybody sees their own half, and only their own.
Money moved between two accounts of the same owner (savings, the reserve, a loan taken out) is neither income nor a cost.
What goes on a credit card counts when it's spent, not again when the card is paid."""
import logging
import time

from flask import Blueprint, render_template

from . import bank, db, perms
from .auth import login_required, user

bp = Blueprint("moneypage", __name__)
DAY, AHEAD, NEXT, TOP = 86400, 30, 5, 4                    # days ahead bills are looked for, how many are shown, and how many costs
MOVED = ("savings", "retirement", "retirement withdrawal", "personal loan", "credit card", "card payment")        # a member's own money changing place


SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_warnings (user_id INTEGER PRIMARY KEY REFERENCES users(id), what TEXT NOT NULL);
"""
WARN_DAYS, MONTHS = 3, 6                                   # days before a bill the account can't cover; months on the chart
# what shows as a paid bill: (category, part of the description or "" for all of it, what it's called)
PAID_MINE = (("loan repayment", "", "Loan"), ("house", "mortgage", "Mortgage"), ("household", "", "Household bills"), ("hobby", "insurance and storage", "My Garage"),
             ("own truck", "insurance (", "Your own truck"), ("own truck", "lease payment", "Your own truck"), ("income tax", "", "Income tax"), ("card payment", "", "Credit card"))
PAID_COMPANY = (("loan repayment", "", "Loan"), ("lease payment", "", "Truck lease"), ("trailer lease payment", "", "Trailer lease"), ("garage upkeep", "", "Garage upkeep"),
                ("terminal rent", "", "Terminal rent"), ("terminal upkeep", "", "Terminal buildings"), ("insurance", "", "Truck insurance"), ("crew wages", "", "Crew wages"), ("mechanic wages", "", "Mechanics' wages"),
                ("office costs", "", "Office upgrades"), ("corporate tax", "", "Company tax"), ("bankruptcy payment", "", "Bankruptcy plan"))


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def paid(uid=None, days=AHEAD, now=None):
    """The bills paid in the last days, newest first, one line a bill and day: [{t, name, amount}]. The company's without uid."""
    who, args = ("account='driver' AND user_id=?", (uid,)) if uid else ("account='company'", ())
    names, out = PAID_MINE if uid else PAID_COMPANY, {}
    for r in db.q(f"SELECT category, description, amount, created_at t FROM ledger WHERE {who} AND amount<0 AND created_at>=? AND category IN ({','.join('?' * len(names))}) "      # nosec B608  # fixed text
                  "ORDER BY created_at DESC, id DESC", (*args, (now or time.time()) - days * DAY, *(n[0] for n in names))):
        name = next((n for cat, part, n in names if cat == r["category"] and part.lower() in (r["description"] or "").lower()), None)
        if name:
            line = out.setdefault((time.strftime("%Y%m%d", time.localtime(r["t"])), name), {"t": r["t"], "name": name, "amount": 0.0})
            line["amount"] = round(line["amount"] - r["amount"], 2)
    return list(out.values())


def remind(now=None):
    """Once an hour, from the payday chain: tell a member a bill is coming that their bank account can't cover, once a bill."""
    from . import cdl
    now = now or time.time()
    if 0 <= now - db.setting_f("bills_checked_at", 0.0) < 3600:
        return
    db.set_setting("bills_checked_at", now)
    cur = db.setting("currency", "$")
    for u in db.q("SELECT id FROM users WHERE status='active' AND username!='former-drivers'"):
        if u["id"] in cdl.SIMULATED:
            continue
        s = runs_short(u["id"], my_bills(u["id"], now, now + WARN_DAYS * DAY))
        what = f"{s['name']} {time.strftime('%Y-%m-%d', time.localtime(s['t']))}" if s else ""
        if s and db.val("SELECT what FROM bill_warnings WHERE user_id=?", (u["id"],)) != what:
            db.ex("INSERT INTO bill_warnings(user_id, what) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET what=excluded.what", (u["id"], what))
            db.notify(u["id"], f"{s['name']} is due {time.strftime('%b %d', time.localtime(s['t']))} and your bank account is {cur}{s['short']:,.2f} short."
                      + (f" You have {cur}{s['saved']:,.2f} in savings." if s["saved"] > 0 else ""), "/money", "warning")


def chart(what):
    """{labels, in, out} of the last MONTHS months, the oldest first."""
    from . import reports
    key, rows = reports.month_key(), []
    for _ in range(MONTHS):
        a, b, label = reports.month_bounds(key)
        rows.insert(0, (label[:3], what(a, b)))
        key = reports.prev_month(key)
    return {"labels": [r[0] for r in rows], "in": [r[1]["in"] for r in rows], "out": [r[1]["out"] for r in rows]}


def card(uid, finance):
    """The Dashboard's money card, or None: the dashboard never fails over a side card."""
    from . import economy, moneycal, savings
    try:
        now = time.time()
        bills = my_bills(uid, now, now + AHEAD * DAY)
        return {"balance": bank.balance(uid), "savings": savings.balance(uid), "pending": bank.pending(uid), "payday": bank.next_payday(now), "next": next(iter(grouped(bills)), None),
                "short": runs_short(uid, bills), "company": moneycal.calendar(AHEAD)["short"] if finance else None, "below": finance and economy.balance() < 0}
    except Exception:  # noqa: BLE001
        logging.getLogger("fmpro.bank").exception("money card")
        return None


def _mine(uid, start, end):
    r = db.one(f"""SELECT COALESCE(SUM(MAX(amount,0)),0) got, COALESCE(-SUM(MIN(amount,0)),0) spent FROM ledger WHERE account='driver' AND user_id=?
                   AND created_at>=? AND created_at<? AND category NOT IN ({','.join('?' * len(MOVED))})""", (uid, start, end, *MOVED))      # nosec B608  # only ? marks
    cats = db.q(f"""SELECT category, -SUM(amount) n FROM ledger WHERE account='driver' AND user_id=? AND created_at>=? AND created_at<? AND amount<0
                    AND category NOT IN ({','.join('?' * len(MOVED))}) GROUP BY category""", (uid, start, end, *MOVED))      # nosec B608  # only ? marks
    return {"costs": _costs((c["category"], c["n"]) for c in cats), "in": round(r["got"], 2), "out": round(r["spent"], 2), "left": round(r["got"] - r["spent"], 2)}


def _costs(rows):
    """The biggest costs of [(name, amount)]: [(name, amount, share of them all in %)], the rest added up as "Everything else"."""
    rows = sorted(((n, round(v, 2)) for n, v in rows if v >= 0.01), key=lambda r: -r[1])
    total = sum(v for _n, v in rows)
    top = [(n[:1].upper() + n[1:], v) for n, v in rows[:TOP]]
    if len(rows) > TOP:
        top.append(("Everything else", round(sum(v for _n, v in rows[TOP:]), 2)))
    return [(n, v, round(v / total * 100)) for n, v in top]


def grouped(rows):
    """Bills with every payment of the same one on one line: the first date and what's due that day, plus "times" (days
    it's paid on), "next" (the second of them) and "total". An overdue one keeps a line of its own."""
    sets = {}
    for e in rows:
        sets.setdefault((e["late"], e.get("key") or e["name"]), []).append(e)
    out = []
    for (_late, key), es in sets.items():
        dates = {time.strftime("%Y%m%d", time.localtime(e["t"])): e["t"] for e in reversed(es)}
        first, names = min(dates), {e["name"] for e in es}
        e = dict(es[0], amount=round(sum(x["amount"] for x in es if time.strftime("%Y%m%d", time.localtime(x["t"])) == first), 2),
                 times=len(dates), next=sorted(dates.values())[1] if len(dates) > 1 else None, total=round(sum(x["amount"] for x in es), 2))
        if key == "crew" and len(names) > 1:
            e.update(name=f"Crew wages · {len(names)} drivers", note="each paid once a week")
        out.append(e)
    return out


def runs_short(uid, bills):
    """The first bill a member's bank account can't cover with what's in it now and the pay already earned:
    {t, name, short, saved (what their savings hold)}, or None."""
    from . import savings
    left, pay, friday = bank.balance(uid), bank.pending(uid), bank.next_payday()
    for e in sorted(bills, key=lambda e: e["t"]):
        have = left + (pay if e["t"] >= friday else 0)
        if have < e["amount"] - 0.005:
            return {"t": e["t"], "name": e["name"], "short": round(e["amount"] - have, 2), "saved": savings.balance(uid)}
        left -= e["amount"]
    return None


def months(what):
    """[(label, {in, out, left, costs})] of this month so far and last month. what(start, end) adds one up."""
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
    return {"costs": _costs((c["category"], -c["total"]) for c in t["expense"]), "in": t["income_total"], "out": t["expense_total"], "left": t["profit"]}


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
    lines = grouped(bills)
    return {"balance": economy.balance(), "aside": round(investments.balance("invest") + investments.balance("reserve"), 2),
            "owed": db.val("SELECT SUM(balance) FROM loans WHERE status='active'", (), 0) or 0, "months": months(_company), "chart": chart(_company),
            "bills": lines[:NEXT], "more": max(0, len(lines) - NEXT), "payoff": moneycal.payoffs(), "total": round(sum(e["amount"] for e in bills), 2), "coming": cal["money_in"], "short": cal["short"]}


def mine(uid, now=None):
    """A member's own half."""
    from . import creditcard, house, retirement, savings
    now = now or time.time()
    bills = my_bills(uid, now, now + AHEAD * DAY)
    lines = grouped(bills)
    card = creditcard.info(uid)
    owed = (db.val("SELECT SUM(balance) FROM personal_loans WHERE user_id=? AND status='active'", (uid,), 0) or 0) + (card["balance"] if card else 0)
    return {"balance": bank.balance(uid), "savings": savings.balance(uid), "retirement": retirement.balance(uid), "pending": bank.pending(uid), "payday": bank.next_payday(now),
            "owed": round(owed, 2), "mortgage": (house.owned(uid) or {}).get("balance") or 0, "months": months(lambda a, b: _mine(uid, a, b)), "chart": chart(lambda a, b: _mine(uid, a, b)), "goal": savings.goal(uid), "apr": savings.apr(),
            "bills": lines[:NEXT], "more": max(0, len(lines) - NEXT), "payoff": {}, "short": runs_short(uid, bills), "total": round(sum(e["amount"] for e in bills), 2)}


@bp.route("/money")
@login_required
def page():
    bank.process()
    return render_template("money.html", co=company() if perms.has("finance") else None, me=mine(user()["id"]), DAYS=AHEAD)
