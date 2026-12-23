"""Profit-share pool: after a profitable month, a share of that month's company profit is split among the drivers who
delivered in it (by loads, by revenue, or equally). The run waits for the Owner or a Manager to approve it; only
then is anyone paid (into wages, so it lands on the Friday pay stub). Off by default."""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request

from . import db
from .auth import login_required, user

bp = Blueprint("profitshare", __name__)
SPLITS = ("loads", "revenue", "equal")

SCHEMA = """
CREATE TABLE IF NOT EXISTS profit_share_runs (
    month TEXT PRIMARY KEY, profit REAL NOT NULL, pct REAL NOT NULL, pool REAL NOT NULL, split TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL, decided_by INTEGER, decided_at REAL);
CREATE TABLE IF NOT EXISTS profit_share_lines (
    month TEXT NOT NULL, user_id INTEGER NOT NULL, basis REAL NOT NULL, amount REAL NOT NULL,
    PRIMARY KEY (month, user_id));
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("profit_share_on", "0") == "1"


def pct():
    return max(0.0, min(50.0, db.setting_f("profit_share_pct", 10)))


def split():
    s = db.setting("profit_share_split", "loads")
    return s if s in SPLITS else "loads"


def _label(month):
    from . import dotm
    return dotm.label(month)


def eligible(month):
    """[{'id', 'display_name', 'loads', 'revenue'}]: members (not the Owner, not owner-operators) who delivered that month."""
    from . import owneroperator, reports
    start, end = reports.month_bounds(month)[:2]
    rows = db.q("""SELECT u.id, u.display_name, COUNT(*) loads, COALESCE(SUM(j.revenue),0) revenue
                   FROM jobs j JOIN users u ON u.id=j.user_id
                   WHERE j.status='delivered' AND j.finished_at>=? AND j.finished_at<? AND u.status!='removed'
                   AND u.role!='owner' GROUP BY u.id ORDER BY u.id""", (start, end))
    return [r for r in rows if not owneroperator.active(r["id"])]


def shares(pool, people, how):
    """[(user_id, basis, amount)] in cents, adding up to the pool exactly (the last line takes the rounding)."""
    if not people or pool <= 0:
        return []
    basis = [(p["id"], 1.0 if how == "equal" else float(p["loads"] if how == "loads" else p["revenue"])) for p in people]
    total = sum(b for _, b in basis)
    if total <= 0:                                       # e.g. every load paid nothing: share it equally
        basis, total = [(i, 1.0) for i, _ in basis], float(len(basis))
    cents = round(pool * 100)
    out, given = [], 0
    for n, (uid, b) in enumerate(basis):
        c = cents - given if n == len(basis) - 1 else int(cents * b // total)
        given += c
        out.append((uid, b, c / 100))
    return out


def build(month, now=None):
    """Make the pending run for a finished month, once. Returns the run or None (off, a loss, nobody to pay)."""
    if not on() or db.val("SELECT 1 FROM profit_share_runs WHERE month=?", (month,)):
        return None
    from . import reports
    profit = round(reports.ledger_totals(*reports.month_bounds(month)[:2])["profit"], 2)
    people = eligible(month)
    if profit <= 0 or not people or pct() <= 0:
        return None
    pool = round(profit * pct() / 100, 2)
    how = split()
    lines = shares(pool, people, how)
    db.insert("profit_share_runs", month=month, profit=profit, pct=pct(), pool=pool, split=how, status="pending",
              created_at=now or time.time())
    for uid, b, amt in lines:
        db.insert("profit_share_lines", month=month, user_id=uid, basis=b, amount=amt)
    for m in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(m["id"], f"💰 Profit share for {_label(month)} is ready to approve.", "/profit-share", "info")
    return db.one("SELECT * FROM profit_share_runs WHERE month=?", (month,))


def process(now=None):
    """From the background loop: build last month's run once the month is over."""
    from . import reports
    return build(reports.prev_month(reports.month_key(now)), now)


def lines(month):
    return db.q("""SELECT l.*, u.display_name, u.color FROM profit_share_lines l JOIN users u ON u.id=l.user_id
                   WHERE l.month=? ORDER BY l.amount DESC""", (month,))


def approve(month, by):
    """Pay a pending run, once. Returns the number of drivers paid, or None if it wasn't pending."""
    cur = db.conn().execute("UPDATE profit_share_runs SET status='paid', decided_by=?, decided_at=? "
                            "WHERE month=? AND status='pending'", (by, time.time(), month))
    db.conn().commit()
    if cur.rowcount != 1:
        return None
    from . import bank, economy
    run = db.one("SELECT * FROM profit_share_runs WHERE month=?", (month,))
    label = _label(month)
    paid = 0
    for ln in lines(month):
        if ln["amount"] <= 0:
            continue
        bank.earn(ln["user_id"], ln["amount"], f"Profit share {label}")
        cur_sym = db.setting("currency", "$") or "$"
        db.notify(ln["user_id"], f"💰 Profit share for {label}: {cur_sym}{ln['amount']:,.2f} on your next payday.", "/bank", "success")
        paid += 1
    economy.post("profit share", -run["pool"], f"Profit share {label} ({paid} driver{'' if paid == 1 else 's'})")
    db.audit(by, "profit share paid", f"{label}: {run['pool']:.2f} to {paid} drivers")
    return paid


def skip(month, by):
    cur = db.conn().execute("UPDATE profit_share_runs SET status='skipped', decided_by=?, decided_at=? "
                            "WHERE month=? AND status='pending'", (by, time.time(), month))
    db.conn().commit()
    if cur.rowcount == 1:
        db.audit(by, "profit share skipped", _label(month))
    return cur.rowcount == 1


@bp.route("/profit-share")
@login_required(role="admin")
def page():
    runs = db.q("""SELECT r.*, u.display_name decider FROM profit_share_runs r LEFT JOIN users u ON u.id=r.decided_by
                   ORDER BY r.month DESC LIMIT 24""")
    pending = next((r for r in runs if r["status"] == "pending"), None)
    return render_template("profit_share.html", runs=runs, pending=pending, label=_label,
                           pending_lines=lines(pending["month"]) if pending else [], on=on(), pct=pct(), split=split())


def _month_arg():
    m = request.form.get("month", "")
    if len(m) != 7 or not db.val("SELECT 1 FROM profit_share_runs WHERE month=?", (m,)):
        abort(404)
    return m


@bp.route("/profit-share/approve", methods=["POST"])
@login_required(role="admin")
def approve_view():
    m = _month_arg()
    n = approve(m, user()["id"])
    flash(f"Profit share for {_label(m)} paid to {n} driver{'' if n == 1 else 's'}: it lands on their next payday."
          if n is not None else "That profit share was already decided.", "success" if n is not None else "error")
    return redirect("/profit-share")


@bp.route("/profit-share/skip", methods=["POST"])
@login_required(role="admin")
def skip_view():
    m = _month_arg()
    flash(f"Profit share for {_label(m)} skipped; nobody was paid." if skip(m, user()["id"])
          else "That profit share was already decided.", "success")
    return redirect("/profit-share")
