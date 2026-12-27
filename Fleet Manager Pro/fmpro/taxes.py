"""Taxes.

  * Income tax: a share of each payday (income_tax_pct, Settings > Economy, 0 = none) is withheld from the driver's
    bank account right after the pay goes in. Pay slips and the driver's yearly tax summary show it. With
    income_tax_yearly on nothing is withheld: each driver gets a bill once a year instead (yearlytax.py).
  * Company tax: once a year has ended the Owner files the company's return on the Finance page. The tax is
    company_tax_pct of the year's profit (income less costs, leaving out starting capital, loans and loan repayments).
    A loss pays nothing.

Paydays from before this version are never taxed: they are marked as done the first time the program starts.
"""
import datetime as dt
import logging
import time

from . import bank, db, economy

log = logging.getLogger("fmpro.bank")
NOT_PROFIT = ("capital", "loan", "loan repayment", "corporate tax", "receivable", "investment", "cargo stock", "rival shares", "reserve", "reserve cover",
              "bankruptcy settlement", "bankruptcy sale", "bankruptcy payment")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tax_paid (
    ledger_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, gross REAL NOT NULL, tax REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_tax_paid ON tax_paid(user_id, created_at);
CREATE TABLE IF NOT EXISTS tax_returns (
    year INTEGER PRIMARY KEY, profit REAL NOT NULL, tax REAL NOT NULL, filed_at REAL NOT NULL, filed_by INTEGER);
"""


def init():
    new = not db.val("SELECT 1 FROM sqlite_master WHERE name='tax_paid'")
    db.conn().executescript(SCHEMA)
    if new:                                     # paydays before taxes existed stay untaxed
        db.ex("INSERT OR IGNORE INTO tax_paid(ledger_id, user_id, gross, tax, created_at) SELECT id, user_id, amount, 0, "
              "created_at FROM ledger WHERE account='driver' AND category='payday' AND amount>0 AND user_id IS NOT NULL")
    db.conn().commit()


def income_rate(yearly=None):
    """The company's income tax rate: the yearly bill's when that's on, else what each payday loses."""
    from . import yearlytax
    if yearly if yearly is not None else yearlytax.enabled():
        return yearlytax.RATE
    return max(0.0, min(60.0, db.setting_f("income_tax_pct", 0.0)))


def rate_for(uid, at=None, yearly=None):
    """The rate for one member: a little less once they've passed the tax course at night school."""
    from . import nightschool
    return round(income_rate(yearly) * nightschool.less(uid, "taxes", nightschool.TAX_OFF, at), 2)


def company_rate():
    return max(0.0, min(60.0, db.setting_f("company_tax_pct", 21.0)))


def process(now=None):
    """Withhold income tax from the paydays not seen yet. Every payday is looked at once, taxed or not."""
    from . import cdl, retirement, yearlytax
    yearly = yearlytax.enabled()
    with bank.lock:
        for r in db.q("SELECT l.id, l.user_id, l.amount, l.created_at FROM ledger l LEFT JOIN tax_paid t ON t.ledger_id=l.id "
                      "WHERE l.account='driver' AND l.category='payday' AND l.amount>0 AND l.user_id IS NOT NULL "
                      "AND t.ledger_id IS NULL ORDER BY l.id"):
            if yearly:                                      # nothing withheld: it counts toward the year's bill
                db.insert("tax_paid", ledger_id=r["id"], user_id=r["user_id"], gross=r["amount"], tax=0.0, created_at=r["created_at"],
                          bill_id=None if r["user_id"] in cdl.SIMULATED else yearlytax.year_of(r["user_id"], now))
                continue
            rate = rate_for(r["user_id"], r["created_at"])
            taxable = r["amount"] - retirement.own_for(r["id"])        # a retirement contribution goes in before tax
            tax = round(taxable * rate / 100, 2) if r["user_id"] not in cdl.SIMULATED else 0.0
            db.insert("tax_paid", ledger_id=r["id"], user_id=r["user_id"], gross=r["amount"], tax=tax, created_at=r["created_at"])
            if tax >= 0.01:
                when = dt.datetime.fromtimestamp(r["created_at"]).strftime("%b %d, %Y")
                economy.post("income tax", -tax, f"Income tax {rate:g}% on payday {when}", account="driver", user_id=r["user_id"])
                log.info("income tax: driver #%s %.2f on %.2f", r["user_id"], tax, r["amount"])


def by_payday(uid):
    """{payday timestamp: tax withheld} for a driver."""
    return {r["created_at"]: r["tax"] for r in db.q("SELECT created_at, SUM(tax) tax FROM tax_paid WHERE user_id=? "
                                                    "GROUP BY created_at", (uid,))}


def _year_span(year):
    return dt.datetime(year, 1, 1).timestamp(), dt.datetime(year + 1, 1, 1).timestamp()


def summary(uid, year):
    """A driver's year: every payday with what was withheld, and the totals."""
    a, b = _year_span(year)
    rows = db.q("SELECT l.created_at, l.amount gross, COALESCE(t.tax, 0) tax, COALESCE(rp.own, 0) retirement FROM "
                "ledger l LEFT JOIN tax_paid t ON t.ledger_id=l.id LEFT JOIN retire_paid rp ON rp.ledger_id=l.id WHERE l.account='driver' AND l.category='payday' AND l.amount>0 AND l.user_id=? AND "
                "l.created_at>=? AND l.created_at<? ORDER BY l.created_at", (uid, a, b))
    for r in rows:
        r["net"] = round(r["gross"] - r["retirement"] - r["tax"], 2)
    gross, tax = round(sum(r["gross"] for r in rows), 2), round(sum(r["tax"] for r in rows), 2)
    ret = round(sum(r["retirement"] for r in rows), 2)
    loads = db.val("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status='delivered' AND finished_at>=? AND finished_at<?",
                   (uid, a, b), 0)
    from . import perdiem
    return {"year": year, "rows": rows, "gross": gross, "tax": tax, "net": round(gross - ret - tax, 2), "loads": loads,
            "retirement": ret,
            "bills": db.q("SELECT ended_at, paid_at, tax+late paid FROM income_tax_years WHERE user_id=? AND status='paid' AND tax>0 AND paid_at>=? AND paid_at<? ORDER BY paid_at", (uid, a, b)),
            "per_diem": perdiem.year_total(uid, year),
            "rate": round(tax / gross * 100, 1) if gross else 0.0, "current": year == dt.date.today().year}


def years(uid=None):
    """The years with paydays (for a driver) or company ledger entries, newest first; this year always."""
    if uid:
        got = db.q("SELECT DISTINCT CAST(strftime('%Y', created_at, 'unixepoch', 'localtime') AS INTEGER) y FROM ledger "
                   "WHERE account='driver' AND category='payday' AND user_id=?", (uid,))
    else:
        got = db.q("SELECT DISTINCT CAST(strftime('%Y', created_at, 'unixepoch', 'localtime') AS INTEGER) y FROM ledger "
                   "WHERE account='company'")
    return sorted({r["y"] for r in got if r["y"]} | {dt.date.today().year}, reverse=True)


def year_return(year):
    """The company's return for a year: income and costs by category, profit, the tax, and whether it's filed."""
    a, b = _year_span(year)
    cats = db.q("SELECT category, ROUND(SUM(amount), 2) total FROM ledger WHERE account='company' AND created_at>=? AND "  # nosec B608  # only ? placeholders
                f"created_at<? AND category NOT IN ({','.join('?' * len(NOT_PROFIT))}) GROUP BY category ORDER BY total DESC",
                (a, b, *NOT_PROFIT))
    income = round(sum(c["total"] for c in cats if c["total"] > 0), 2)
    cost = round(-sum(c["total"] for c in cats if c["total"] < 0), 2)
    profit = round(income - cost, 2)
    filed = db.one("SELECT * FROM tax_returns WHERE year=?", (year,))
    rate = company_rate()
    return {"year": year, "income": [c for c in cats if c["total"] > 0], "costs": [c for c in cats if c["total"] < 0],
            "income_total": income, "cost_total": cost, "profit": profit, "rate": rate,
            "tax": filed["tax"] if filed else round(max(0.0, profit) * rate / 100, 2), "filed": filed,
            "ended": time.time() >= b}


def file_return(year, uid):
    """File a year's return and pay the tax from the company account. Returns (ok, message)."""
    cur = db.setting("currency", "$")
    with bank.lock:
        r = year_return(year)
        if not r["ended"]:
            return False, f"{year} hasn't ended yet. The return can be filed from January 1."
        if r["filed"]:
            return False, f"The {year} return was already filed."
        db.insert("tax_returns", year=year, profit=r["profit"], tax=r["tax"], filed_at=time.time(), filed_by=uid)
        if r["tax"] >= 0.01:
            economy.post("corporate tax", -r["tax"], f"Company tax {r['rate']:g}% on the {year} profit")
        db.audit(uid, "tax return", f"{year}: profit {r['profit']:.2f}, tax {r['tax']:.2f}")
    if r["tax"] >= 0.01:
        return True, f"The {year} return is filed: {cur}{r['tax']:,.2f} company tax paid."
    return True, f"The {year} return is filed. There was no profit, so no tax is due."
