"""Customer invoices with payment terms.

With Settings → Economy → Payment terms (invoice_terms, days) above 0, a delivered load's pay isn't cash at once: the
company sends the shipper an invoice, due that many days later. Load brokers always pay on their own terms (brokers.py)
the same way. Until it's paid the money is the company's but not in its account: on the ledger it moves to account
'receivable' (category "receivable", two lines, so income reports still count the freight on the day of delivery).

Who pays on time depends on the customer's reputation with the company (Customer Contracts): Trusted customers pay on
the day, Good ones up to a few days late, Fair and Poor ones later. A broker pays as its record says. The Owner can
"get paid now" (factoring): a factoring company pays the invoice at once for a fee (invoice_factor_pct, default 3%).

Late fee: a payer that settles after the due date adds invoice_late_fee (default 15) for each full day it's late. It's
booked as "invoice late fee" when the money comes in, so a fee that's still growing isn't counted as income. Selling a
late invoice to the factoring company brings in the late fee so far too; the factoring fee is on the invoice alone.

The save game: the game pays a load at delivery, so for a company account linked to a save, the receivable account
counts as the company's money (savemoney.account_balance); the factoring fee is Fleet Manager Pro's own charge and is
kept on top like its other fees.
"""
import logging
import random
import time

from flask import Blueprint, flash, redirect, render_template, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("invoices", __name__)
log = logging.getLogger("fmpro.finance")
DAY = 86400
TERMS = (0, 7, 15, 30, 60)
# days late a customer pays at most, by reputation tier (a deterministic pick per invoice, 0 up to this)
LATE_BY_TIER = {"trusted": (0, 0), "good": (0, 3), "fair": (0, 10), "poor": (4, 21)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL DEFAULT 'freight', job_id INTEGER, game TEXT DEFAULT 'ats',
    payer TEXT NOT NULL DEFAULT '', amount REAL NOT NULL, issued_at REAL NOT NULL, due_at REAL NOT NULL,
    pay_at REAL NOT NULL, paid_at REAL, status TEXT NOT NULL DEFAULT 'open', fee REAL NOT NULL DEFAULT 0,
    late_told INTEGER NOT NULL DEFAULT 0, description TEXT DEFAULT '');
CREATE UNIQUE INDEX IF NOT EXISTS invoices_job_kind ON invoices(job_id, kind) WHERE job_id IS NOT NULL;
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "late_fee" not in [r["name"] for r in c.execute("PRAGMA table_info(invoices)")]:
        c.execute("ALTER TABLE invoices ADD COLUMN late_fee REAL NOT NULL DEFAULT 0")
    c.commit()


def terms():
    """The payment terms for customers, in days (0: paid at delivery)."""
    try:
        return max(0, min(90, int(float(db.setting("invoice_terms", "0") or 0))))
    except ValueError:
        return 0


def factor_pct():
    return max(0.0, min(20.0, db.setting_f("invoice_factor_pct", 3.0)))


def late_rate():
    """What a payer adds for each day an invoice is late (0: nothing)."""
    return max(0.0, min(10000.0, db.setting_f("invoice_late_fee", 15.0)))


def late_fee(inv, when):
    """(full days late, the late fee) for an invoice settled at `when`."""
    days = int(max(0, (when - inv["due_at"]) // DAY))
    return days, round(days * late_rate(), 2)


def late_days(seed, low, high):
    """A deterministic number of days late in [low, high] for one invoice."""
    if high <= 0:
        return 0
    return random.Random(f"fmp-invoice-{seed}").randint(low, high)  # nosec B311  # game randomness, not security


def issue(kind, payer, amount, days, late, job_id=None, game="ats", description="", now=None):
    """Send an invoice: amount moves from the company account to 'receivable' until it's paid. late: (low, high)
    days late the payer may pay. Returns the invoice id, or None when nothing was invoiced."""
    from . import economy
    now = now or time.time()
    amount = round(float(amount or 0), 2)
    if amount < 0.01 or days <= 0:
        return None
    if job_id and db.val("SELECT 1 FROM invoices WHERE job_id=? AND kind=?", (job_id, kind)):
        return None
    due = now + days * DAY
    iid = db.insert("invoices", kind=kind, job_id=job_id, game=game or "ats", payer=payer or "Customer",
                    amount=amount, issued_at=now, due_at=due, pay_at=due, status="open", description=description)
    pay_at = due + late_days(iid, *late) * DAY
    db.ex("UPDATE invoices SET pay_at=? WHERE id=?", (pay_at, iid))
    text = f"Invoice #{iid} to {payer or 'the customer'}, due in {days} days"
    economy.post("receivable", -amount, text, job_id=job_id)
    economy.post("receivable", amount, text, account="receivable", job_id=job_id)
    return iid


def issue_freight(job, amount, now=None):
    """After a delivery is paid: invoice the shipper when payment terms are on."""
    t = terms()
    if t <= 0:
        return None
    from . import customers
    payer = job.get("source_company") or "Customer"
    tier = customers.reputation(job.get("game"), payer)["key"] if job.get("source_company") else "fair"
    return issue("freight", payer, amount, t, LATE_BY_TIER.get(tier, (0, 10)), job_id=job.get("id"),
                 game=job.get("game"), description=f"{job.get('source_city')} → {job.get('destination_city')} "
                                                   f"({job.get('cargo')})", now=now)


def _pay(inv, amount_in, text, now, late=0.0):
    from . import economy
    c = db.conn()
    with c:
        for account, v in (("receivable", -inv["amount"]), ("company", inv["amount"])):
            c.execute("INSERT INTO ledger(account, user_id, category, amount, description, job_id, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (account, None, "receivable", v, text, inv["job_id"], now))
    if late >= 0.01:
        economy.post("invoice late fee", late, f"Late fee on invoice #{inv['id']} from {inv['payer']}", job_id=inv["job_id"])
    fee = round(inv["amount"] - amount_in, 2)
    if fee >= 0.01:
        economy.post("factoring fee", -fee, f"Factoring fee {factor_pct():g}% on invoice #{inv['id']}",
                     job_id=inv["job_id"])
    return fee


def _claim(sql, args):
    """Run an UPDATE that moves an open invoice on; True when it did (so it's paid once)."""
    c = db.conn()
    with c:
        return c.execute(sql, args).rowcount == 1


def _owners():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status='active'")]


def process(now=None):
    """Collect the invoices whose payer pays now, and tell the Owner once when one goes past due. Returns those paid."""
    now = now or time.time()
    cur = db.setting("currency", "$") or "$"
    paid = []
    for inv in db.q("SELECT * FROM invoices WHERE status='open' AND pay_at<=? ORDER BY pay_at", (now,)):
        late, extra = late_fee(inv, inv["pay_at"])           # the day it pays, not when this PC was next switched on
        if not _claim("UPDATE invoices SET status='paid', paid_at=?, late_fee=? WHERE id=? AND status='open'", (now, extra, inv["id"])):
            continue
        _pay(inv, inv["amount"], f"Invoice #{inv['id']} paid by {inv['payer']}" + (f" ({late} days late)" if late else ""),
             now, extra)
        paid.append(inv["id"])
        if late:
            for uid in _owners():
                db.notify(uid, f"{inv['payer']} paid invoice #{inv['id']} ({cur}{inv['amount']:,.0f}) {late} days late."
                          + (f" Late fee: {cur}{extra:,.0f}." if extra else ""), "/invoices", "info")
    for inv in db.q("SELECT * FROM invoices WHERE status='open' AND due_at<? AND late_told=0", (now,)):
        db.ex("UPDATE invoices SET late_told=1 WHERE id=?", (inv["id"],))
        for uid in _owners():
            db.notify(uid, f"Invoice #{inv['id']} to {inv['payer']} ({cur}{inv['amount']:,.0f}) is past due. "
                           "You can wait, or get paid now for a fee on the Invoices page."
                           + (f" Each day late adds {cur}{late_rate():,.0f}." if late_rate() else ""), "/invoices", "warning")
    if paid:
        log.info("invoices paid: %s", paid)
    return paid


def factor(iid, now=None):
    """Get paid now for an open invoice, less the factoring fee. Returns (ok, message)."""
    now = now or time.time()
    cur = db.setting("currency", "$") or "$"
    inv = db.one("SELECT * FROM invoices WHERE id=?", (iid,))
    if not inv or inv["status"] != "open":
        return False, "That invoice isn't open."
    fee = round(inv["amount"] * factor_pct() / 100, 2)
    _days, extra = late_fee(inv, now)
    if not _claim("UPDATE invoices SET status='factored', paid_at=?, fee=?, late_fee=? WHERE id=? AND status='open'", (now, fee, extra, iid)):
        return False, "That invoice isn't open."
    _pay(inv, inv["amount"] - fee, f"Invoice #{iid} sold to a factoring company", now, extra)
    return True, f"Invoice #{iid}: {cur}{inv['amount'] - fee + extra:,.2f} paid in now ({cur}{fee:,.2f} fee)."


def open_total():
    return round(db.val("SELECT SUM(amount) FROM invoices WHERE status='open'", (), 0.0) or 0.0, 2)


def due_between(a, b, late=False):
    """What open invoices are expected to bring in [a, b) (by their due date; with late, overdue ones too)."""
    if late:
        return round(db.val("SELECT SUM(amount) FROM invoices WHERE status='open' AND due_at<?", (b,), 0.0) or 0.0, 2)
    return round(db.val("SELECT SUM(amount) FROM invoices WHERE status='open' AND due_at>=? AND due_at<?", (a, b), 0.0)
                 or 0.0, 2)


def invoiced_week(now, days):
    """The average a week invoiced over the last days."""
    v = db.val("SELECT SUM(amount) FROM invoices WHERE issued_at>=? AND issued_at<=?", (now - days * DAY, now), 0.0) or 0.0
    return round(v * 7.0 / max(7.0, days), 2)


def summary(now=None):
    now = now or time.time()
    rows = db.q("SELECT * FROM invoices WHERE status='open' ORDER BY due_at")
    for r in rows:
        r["overdue"] = r["due_at"] < now
        r["days_late"], r["late_fee"] = late_fee(r, now)
    return {"open": rows, "total": round(sum(r["amount"] for r in rows), 2),
            "overdue": round(sum(r["amount"] for r in rows if r["overdue"]), 2), "late_fees": round(sum(r["late_fee"] for r in rows), 2)}


# --------------------------------------------------------------------------------------------- page
@bp.route("/invoices")
@login_required
def page():
    process()
    now = time.time()
    s = summary(now)
    done = db.q("SELECT * FROM invoices WHERE status!='open' ORDER BY COALESCE(paid_at, issued_at) DESC LIMIT 30")
    for r in done:
        r["late"] = late_fee(r, min(r["paid_at"] or 0, r["pay_at"]))[0] if r["status"] == "paid" else 0     # the days it was charged for
    payers = db.q("SELECT payer, kind, COUNT(*) n, SUM(CASE WHEN status='paid' AND MIN(paid_at, pay_at)>=due_at+? THEN 1 ELSE 0 END) "
                  "late, AVG(CASE WHEN status='paid' THEN (MIN(paid_at, pay_at)-issued_at)/? END) days FROM invoices GROUP BY payer, kind "
                  "ORDER BY n DESC LIMIT 20", (DAY, DAY))
    return render_template("invoices.html", s=s, done=done, payers=payers, terms=terms(), fpct=factor_pct(), rate=late_rate(), now=now)


@bp.route("/invoices/<int:iid>/factor", methods=["POST"])
@login_required(role="owner")
def factor_view(iid):
    ok, msg = factor(iid)
    if ok:
        db.audit(user()["id"], "invoice factored", f"#{iid}")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("invoices.page"))
