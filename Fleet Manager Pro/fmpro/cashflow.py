"""The company's cash-flow forecast for the next weeks (Finance page), and a warning to the Owner when the balance
would drop below zero.

Each week starts from the balance the week before ended with and adds:
  * money in: the company's average weekly income over the last four weeks (freight, bonuses...);
  * with payment terms on (invoices.py): the invoices falling due that week instead of the invoiced part of that
    income, until the terms have passed and the loads delivered from today on are being paid;
  * costs that are scheduled: loan instalments, truck and trailer lease payments, garage upkeep, terminal rent, truck insurance,
    crew and mechanics' wages and the office's weekly fees, each on the day it falls due;
  * other costs: the average weekly spending over the last four weeks that isn't one of those (driver pay, fuel,
    repairs, tolls, fines...).
Starting capital, loans taken, save game adjustments and one-off lease down payments or buyouts aren't counted as
income or costs, so one big entry doesn't skew the weeks to come.
"""
import logging
import time

from . import db

log = logging.getLogger("fmpro.finance")
WEEK = 7 * 86400
DAY = 86400
HISTORY_DAYS = 28
# never income or a running cost: money moved in or out once
SKIP = ("capital", "loan", "receivable", "save game", "corporate tax", "fuel tax", "truck purchase", "truck sale", "trailer purchase",
        "trailer sale", "garage purchase", "garage sale", "terminal fee", "terminal garage", "terminal building", "terminal parking", "rival research", "site purchase", "site upgrade", "site sale", "cargo stock", "project pay", "project penalty", "rival shares", "investment", "reserve", "reserve cover",
        "bankruptcy fee", "bankruptcy settlement", "bankruptcy sale")
# booked on their own schedule below, so left out of the averages
SCHEDULED = ("loan repayment", "lease payment", "trailer lease payment", "garage upkeep", "terminal rent", "terminal upkeep", "insurance", "bankruptcy payment",
             "crew wages", "mechanic wages", "office costs")
WARN_EVERY = DAY                     # the Owner is told at most once a day


def _history(now):
    """(weekly income, weekly other costs, days of history used)."""
    first = db.val("SELECT MIN(created_at) FROM ledger WHERE account='company'", (), None)
    if not first:
        return 0.0, 0.0, 0
    days = max(7.0, min(float(HISTORY_DAYS), (now - first) / DAY))
    since = now - days * DAY
    skip = SKIP + SCHEDULED
    marks = ",".join("?" * len(skip))
    rows = db.q(f"SELECT category, amount FROM ledger WHERE account='company' AND created_at>=? AND created_at<=? "  # nosec B608  # fixed text; every value is a ? parameter
                f"AND category NOT IN ({marks})", (since, now, *skip))
    inc = sum(r["amount"] for r in rows if r["amount"] > 0)
    out = -sum(r["amount"] for r in rows if r["amount"] < 0 and "lease" not in (r["category"] or ""))   # down payments, buyouts
    per = 7.0 / days
    return round(inc * per, 2), round(out * per, 2), int(round(days))


def _paydays(a, b):
    """The Friday noons in [a, b)."""
    from . import bank
    out, t = [], bank.next_payday(a - 1)
    while t < b:
        if t >= a:
            out.append(t)
        t = bank.next_payday(t)
    return out


def _scheduled(a, b, late=False):
    """{name: amount} of the scheduled costs that fall due in [a, b), with the amounts positive. With late, the ones
    already overdue before a are counted too (they come out at the next run)."""
    out = {}

    def add(k, v):
        if v >= 0.005:
            out[k] = round(out.get(k, 0.0) + v, 2)

    def counts(due):
        return due >= a or late

    for loan in db.q("SELECT installment, balance, next_due FROM loans WHERE status='active'"):
        due, bal = loan["next_due"], loan["balance"]
        while due < b and bal > 0.01:
            pay = min(loan["installment"], bal)
            if counts(due):
                add("Loan instalments", pay)
            bal, due = round(bal - pay, 2), due + WEEK
    for table, label in (("leases", "Truck lease payments"), ("trailer_leases", "Trailer lease payments")):
        try:
            rows = db.q(f"SELECT payment, payments_made, weeks, next_due FROM {table} WHERE status='active'")  # nosec B608  # table names are fixed in the code
        except Exception:                                  # noqa: BLE001  # table not made yet
            rows = []
        for r in rows:
            due, made = r["next_due"], r["payments_made"]
            while due < b and made < r["weeks"]:
                if counts(due):
                    add(label, r["payment"])
                due, made = due + WEEK, made + 1
    from . import bankruptcy
    for _when, amount in bankruptcy.due(a, b, late):
        add("Bankruptcy plan", amount)
    upkeep = db.val("SELECT SUM(upkeep_per_week) FROM garages", (), 0.0) or 0.0
    last = float(db.setting("last_upkeep", "0") or 0)
    if upkeep and last:
        due = last + WEEK
        while due < b:
            if counts(due):
                add("Garage upkeep", upkeep)
            due += WEEK
    from . import terminals
    for due, _t, rent in terminals.rent_due(a, b):
        if counts(due):
            add("Terminal rent", rent)
    from . import crew, shop
    for due, _d, wage in crew.wages_due(a, b):
        if counts(due):
            add("Crew wages", wage)
    for _due, wage in shop.wages_due(a, b) if late else [w for w in shop.wages_due(a, b) if w[0] > a]:
        add("Mechanics' wages", wage)
    from . import insurance
    fridays = len(_paydays(a, b))
    if fridays:
        for g in ("ats", "ets2"):
            add("Truck insurance", insurance.premium(g) * insurance.insured_trucks(g) * fridays)
        from . import upgrades
        add("Office upgrades", upgrades.weekly_costs() * fridays)
    return out


def forecast(weeks=4, now=None):
    """{"balance", "income", "other", "days", "weeks": [{"start", "end", "income", "scheduled": {name: amount},
    "scheduled_total", "other", "net", "balance"}], "low" (the lowest week-end balance), "short" (the first week that
    ends below zero, or None)}."""
    from . import economy, invoices
    now = now or time.time()
    start = bal = round(economy.balance(), 2)
    inc, other, days = _history(now)
    invoiced = invoices.invoiced_week(now, days) if days else 0.0   # the part of that income paid later
    terms = invoices.terms()
    out, low, short = [], bal, None
    for i in range(weeks):
        a, b = now + i * WEEK, now + (i + 1) * WEEK
        sch = _scheduled(a, b, late=(i == 0))
        st = round(sum(sch.values()), 2)
        due = invoices.due_between(a, b, late=(i == 0))
        cash = round(inc - invoiced + due + (invoiced if a - now >= terms * DAY else 0.0), 2)
        net = round(cash - st - other, 2)
        bal = round(bal + net, 2)
        w = {"start": a, "end": b, "income": cash, "invoices": due, "scheduled": sch, "scheduled_total": st,
             "other": other, "net": net, "balance": bal}
        out.append(w)
        low = min(low, bal)
        if bal < 0 and short is None:
            short = w
    return {"balance": start, "income": inc, "invoiced": invoiced, "other": other, "days": days, "weeks": out, "low": low, "short": short}


def check(now=None):
    """Tell the Owner (and admins) when the forecast ends a week below zero; at most once a day. Returns True when
    a warning was sent."""
    now = now or time.time()
    last = db.setting_f("cashflow_warned_at", 0.0)
    if 0 <= now - last < WARN_EVERY:
        return False
    if not db.val("SELECT 1 FROM ledger WHERE account='company' LIMIT 1"):
        return False
    f = forecast(now=now)
    if not f["short"]:
        return False
    db.set_setting("cashflow_warned_at", now)
    cur = db.setting("currency", "$")
    when = time.strftime("%b %d", time.localtime(f["short"]["end"]))
    text = (f"Cash flow: the company account is heading for {cur}{f['short']['balance']:,.0f} by {when}. "
            "See the forecast on the Finance page.")
    for u in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status='active'"):
        db.notify(u["id"], text, "/finance#forecast", "warning")
    log.info("cash-flow warning sent: %.2f by %s", f["short"]["balance"], when)
    return True
