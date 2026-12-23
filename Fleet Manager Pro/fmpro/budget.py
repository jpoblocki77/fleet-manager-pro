"""Company budget planner: a monthly limit per expense category (the same limits the Reports page shows), what was
spent against it, a projection to the end of the month at the pace so far, and a 12-month trend. The Owner and
Managers get a notice once a month when a category reaches 80% of its budget and again at 100%. One click copies
last month's actual spending in as the new budgets."""
import json
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, perms, reports
from .auth import login_required, user

bp = Blueprint("budget", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS budget_alerts (
    month TEXT NOT NULL, category TEXT NOT NULL, level INTEGER NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (month, category, level));
"""
LEVELS = (80, 100)
SUGGESTED = ("fuel", "repairs", "maintenance", "tolls", "fines", "lease payment", "loan repayment", "insurance",
             "wages", "garage rent")


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("budget_alerts_on", "1") == "1"


def _round_up(v):
    """Last month's spending as a budget: rounded up to a tidy figure."""
    step = 10 if v < 1000 else 100 if v < 20000 else 1000
    return float(-(-v // step) * step)


def plan(key=None, now=None):
    """Budget against actual for a month: each category's limit, spent, % used, projection and status."""
    key = key or reports.month_key(now)
    start, end, label = reports.month_bounds(key)
    now = now or time.time()
    lt = reports.ledger_totals(start, end)
    spent = {r["category"]: -r["total"] for r in lt["expense"]}
    current = start <= now < end
    progress = max(0.0, min(1.0, (now - start) / (end - start))) if current else (1.0 if now >= end else 0.0)
    rows = []
    for cat, limit in sorted(reports.budgets().items()):
        s = round(spent.get(cat, 0.0), 2)
        proj = round(s / progress, 2) if current and progress >= 0.1 else s
        pct = s / limit * 100 if limit else 0
        status = "over" if s > limit else "warn" if pct >= LEVELS[0] or (current and proj > limit) else "ok"
        rows.append({"category": cat, "limit": limit, "spent": s, "pct": pct, "left": round(limit - s, 2),
                     "projected": proj, "proj_pct": proj / limit * 100 if limit else 0, "status": status})
    unbudgeted = sorted(({"category": c, "spent": round(v, 2)} for c, v in spent.items()
                         if c not in reports.budgets() and v > 0), key=lambda r: -r["spent"])
    total_limit = sum(r["limit"] for r in rows)
    total_spent = sum(r["spent"] for r in rows)
    return {"key": key, "label": label, "current": current, "progress": progress, "rows": rows,
            "unbudgeted": unbudgeted, "total_limit": round(total_limit, 2), "total_spent": round(total_spent, 2),
            "total_projected": round(sum(r["projected"] for r in rows), 2),
            "prev": reports.prev_month(key), "next": reports.next_month(key)}


def trend(key=None, months=12):
    """The last `months` months, oldest first: total budgeted spending and actual spending in those categories,
    and all expenses. Budgets are today's limits (they aren't kept per month)."""
    key = key or reports.month_key()
    b = reports.budgets()
    keys = [key]
    for _ in range(months - 1):
        keys.append(reports.prev_month(keys[-1]))
    out = []
    for k in reversed(keys):
        start, end, label = reports.month_bounds(k)
        lt = reports.ledger_totals(start, end)
        spent = {r["category"]: -r["total"] for r in lt["expense"]}
        in_budget = round(sum(spent.get(c, 0.0) for c in b), 2)
        out.append({"key": k, "label": label[:3] + " " + label[-2:], "spent": in_budget, "limit": round(sum(b.values()), 2),
                    "all": lt["expense_total"]})
    top = max([max(r["spent"], r["limit"], r["all"]) for r in out] + [1])
    for r in out:
        r["h_spent"], r["h_limit"], r["h_all"] = (round(r[x] / top * 100, 1) for x in ("spent", "limit", "all"))
    return out


def copy_last_month(key=None):
    """Set every budget to what was actually spent in the month before `key` (rounded up). Returns the new budgets."""
    key = key or reports.month_key()
    start, end, _l = reports.month_bounds(reports.prev_month(key))
    lt = reports.ledger_totals(start, end)
    new = {r["category"][:40]: _round_up(-r["total"]) for r in lt["expense"] if -r["total"] > 0}
    if new:
        db.set_setting("budgets", json.dumps(new))
    return new


def process(now=None):
    """Run by the 5-minute tick: a notice to the Owner and Managers when a category reaches 80% and 100%, once each
    per month."""
    if not on() or not reports.budgets():
        return 0
    now = now or time.time()
    p = plan(reports.month_key(now), now)
    sent = 0
    for r in p["rows"]:
        for level in LEVELS:
            if r["pct"] < level:
                continue
            if db.one("SELECT 1 FROM budget_alerts WHERE month=? AND category=? AND level=?", (p["key"], r["category"], level)):
                continue
            db.ex("INSERT OR IGNORE INTO budget_alerts(month, category, level, created_at) VALUES (?,?,?,?)",
                  (p["key"], r["category"], level, now))
            text = (f"Budget: {r['category']} is over its {reports.money_txt(r['limit'])} budget for {p['label']} "
                    f"({reports.money_txt(r['spent'])} spent)." if level >= 100 else
                    f"Budget: {r['category']} has used {r['pct']:.0f}% of its {reports.money_txt(r['limit'])} budget "
                    f"for {p['label']}.")
            for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
                db.notify(m["id"], text, "/budget", "warn")
            sent += 1
    return sent


def _can_see():
    return perms.has("reports") or perms.has("finance")


@bp.route("/budget")
@login_required
def page():
    if not _can_see():
        return "Forbidden", 403
    key = request.args.get("month", "") or reports.month_key()
    try:
        p = plan(key)
    except (ValueError, TypeError):
        p = plan()
    cats = sorted({r["category"] for r in db.q("SELECT DISTINCT category FROM ledger WHERE account='company' AND amount<0")}
                  | set(SUGGESTED))
    return render_template("budget.html", p=p, trend=trend(p["key"]), budgets=reports.budgets(), cats=cats,
                           levels=LEVELS, alerts_on=on())


@bp.route("/budget/save", methods=["POST"])
@login_required
def save():
    if not perms.has("reports"):
        return "Forbidden", 403
    b = {}
    for cat, lim in zip(request.form.getlist("budget_cat"), request.form.getlist("budget_limit")):
        cat = (cat or "").strip().lower()[:40]
        try:
            lim = round(float(lim or 0), 2)
        except ValueError:
            continue
        if cat and 0 < lim < 1e12:
            b[cat] = lim
    db.set_setting("budgets", json.dumps(b))
    db.audit(user()["id"], "budget", json.dumps(b)[:200])
    flash("Budgets saved.", "success")
    return redirect(url_for("budget.page"))


@bp.route("/budget/copy", methods=["POST"])
@login_required
def copy():
    if not perms.has("reports"):
        return "Forbidden", 403
    new = copy_last_month()
    if new:
        db.audit(user()["id"], "budget", "copied last month's actuals: " + json.dumps(new)[:180])
        flash(f"Budgets set from last month's spending ({len(new)} categories). Adjust any you like.", "success")
    else:
        flash("Nothing was spent last month, so there's nothing to copy.", "error")
    return redirect(url_for("budget.page"))
