"""Income: every bit of money that comes into the company account, grouped by where it comes from.

Earned income (freight, broker premiums, interest and the rest) is kept apart from money that comes in without being
earned: selling trucks, trailers and garages, starting capital and loans, company money coming back from its own
investments and reserve, and the corrections made when the company is matched to the game's save.
"""
import csv
import datetime as dt
import io
import time

from flask import Blueprint, Response, render_template, request

from . import db
from .auth import login_required

bp = Blueprint("income", __name__)
DAY = 86400
PERIODS = [("week", "7 days"), ("month", "30 days"), ("year", "Year"), ("all", "All time")]

# kind -> (label, categories). Anything not listed is earned income.
KINDS = {
    "sales": ("Sales", ("truck sale", "trailer sale", "garage sale", "site sale", "bankruptcy sale")),
    "borrowed": ("Capital & loans", ("capital", "loan", "receivable", "bankruptcy settlement")),
    "transfers": ("Back from savings", ("investment", "reserve", "reserve cover")),
    "stock": ("Cargo stock sold", ("cargo stock",)),
    "shares": ("Rival shares sold", ("rival shares",)),
    "adjust": ("Save game matches", ("save game",)),
}
KIND_LABELS = [("earned", "Earned income")] + [(k, v[0]) for k, v in KINDS.items()]
NOT_EARNED = tuple(c for _label, cats in KINDS.values() for c in cats)


def kind_of(category):
    for k, (_label, cats) in KINDS.items():
        if category in cats:
            return k
    return "earned"


def _since(period):
    now = time.time()
    return {"week": now - 7 * DAY, "month": now - 30 * DAY, "year": now - 365 * DAY}.get(period, 0)


def _csv_cell(v):
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def _filter():
    a = {k: request.args.get(k, "") for k in ("period", "category", "kind", "driver", "q")}
    a["period"] = a["period"] if a["period"] in dict(PERIODS) else "month"
    a["kind"] = a["kind"] if a["kind"] in dict(KIND_LABELS) else ""
    where = ["l.account='company'", "l.amount > 0", "l.created_at >= ?"]
    args = [_since(a["period"])]
    if a["category"]:
        where.append("l.category = ?")
        args.append(a["category"][:40])
    if a["kind"] == "earned":
        where.append(f"l.category NOT IN ({','.join('?' * len(NOT_EARNED))})")
        args += list(NOT_EARNED)
    elif a["kind"]:
        cats = KINDS[a["kind"]][1]
        where.append(f"l.category IN ({','.join('?' * len(cats))})")
        args += list(cats)
    if a["driver"].isdecimal():
        where.append("COALESCE(l.driver_id, j.user_id) = ?")
        args.append(int(a["driver"]))
    if a["q"]:
        where.append("(l.description LIKE ? OR l.category LIKE ? OR j.source_company LIKE ? OR j.cargo LIKE ?)")
        args += [f"%{a['q'][:60]}%"] * 4
    return a, " AND ".join(where), args


_SQL = """SELECT l.*, COALESCE(l.driver_id, j.user_id) driver, u.display_name, u.color,
          j.cargo, j.source_city, j.source_company, j.destination_city, e.display_name entered_name
          FROM ledger l LEFT JOIN jobs j ON j.id=l.job_id
          LEFT JOIN users u ON u.id=COALESCE(l.driver_id, j.user_id)
          LEFT JOIN users e ON e.id=l.entered_by WHERE """
_FROM = " FROM ledger l LEFT JOIN jobs j ON j.id=l.job_id WHERE "


def _trend(a, where, args):
    """Earned and other money in, per day for 7 and 30 days, per month for a year or all time."""
    fmt = "%Y-%m-%d" if a["period"] in ("week", "month") else "%Y-%m"
    nots = ",".join("?" * len(NOT_EARNED))
    rows = db.q(f"""SELECT strftime('{fmt}', l.created_at, 'unixepoch', 'localtime') d,
                    SUM(CASE WHEN l.category NOT IN ({nots}) THEN l.amount ELSE 0 END) earned,
                    SUM(CASE WHEN l.category IN ({nots}) THEN l.amount ELSE 0 END) other""" + _FROM + where +
                " GROUP BY d ORDER BY d", list(NOT_EARNED) * 2 + args)  # nosec B608  # fixed SQL; every value is a ? parameter
    if a["period"] == "year":                         # fill in the months with nothing, so the year reads left to right
        have = {r["d"]: r for r in rows}
        today = dt.date.today()
        months = [((today.year * 12 + today.month - 1 - i) // 12, (today.year * 12 + today.month - 1 - i) % 12 + 1)
                  for i in range(11, -1, -1)]
        rows = [have.get(f"{y}-{m:02d}", {"d": f"{y}-{m:02d}", "earned": 0, "other": 0}) for y, m in months]
    return [{"d": r["d"], "earned": round(r["earned"] or 0, 2), "other": round(r["other"] or 0, 2)} for r in rows]


@bp.route("/income")
@login_required
def page():
    a, where, args = _filter()
    rows = db.q(_SQL + where + " ORDER BY l.created_at DESC, l.id DESC LIMIT 500", args)  # nosec B608  # fixed SQL; every value is a ? parameter
    totals = [dict(t, kind=kind_of(t["category"])) for t in db.q(
        "SELECT l.category, SUM(l.amount) total, COUNT(*) n" + _FROM + where + " GROUP BY l.category ORDER BY total DESC", args)]  # nosec B608  # fixed SQL; every value is a ? parameter
    total = sum(t["total"] for t in totals)
    count = sum(t["n"] for t in totals)
    earned = sum(t["total"] for t in totals if t["kind"] == "earned")
    kinds = []
    for k, label in KIND_LABELS:
        v = sum(t["total"] for t in totals if t["kind"] == k)
        if v:
            kinds.append({"kind": k, "label": label, "total": v})
    days = max(1, (time.time() - _since(a["period"])) / DAY) if a["period"] != "all" else None
    customers = db.q("""SELECT COALESCE(NULLIF(j.source_company, ''), 'Unknown') name, SUM(l.amount) total, COUNT(*) n""" + _FROM +
                     where + " AND l.job_id IS NOT NULL GROUP BY name ORDER BY total DESC LIMIT 8", args)  # nosec B608  # fixed SQL; every value is a ? parameter
    drivers_in = db.q("""SELECT u.id, u.display_name, u.color, SUM(l.amount) total, COUNT(*) n
                         FROM ledger l LEFT JOIN jobs j ON j.id=l.job_id JOIN users u ON u.id=COALESCE(l.driver_id, j.user_id)
                         WHERE """ + where + " GROUP BY u.id ORDER BY total DESC LIMIT 8", args)  # nosec B608  # fixed SQL; every value is a ? parameter
    cats = sorted({r["category"] for r in db.q("SELECT DISTINCT category FROM ledger WHERE account='company' AND amount>0")})
    return render_template("income.html", rows=rows, totals=totals, total=total, count=count, earned=earned, kinds=kinds,
                           a=a, periods=PERIODS, kind_labels=KIND_LABELS, cats=cats, customers=customers,
                           drivers_in=drivers_in, trend=_trend(a, where, args),
                           per_day=(earned / days) if days else None,
                           drivers=db.q("SELECT id, display_name FROM users WHERE status!='removed' ORDER BY display_name"))


@bp.route("/income.csv")
@login_required(role="admin")
def csv_file():
    _a, where, args = _filter()
    rows = db.q(_SQL + where + " ORDER BY l.created_at, l.id", args)  # nosec B608  # fixed SQL; every value is a ? parameter
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "date", "type", "category", "amount", "description", "customer", "cargo", "driver", "job", "entered by"])
    labels = dict(KIND_LABELS)
    for r in rows:
        w.writerow([_csv_cell(x) for x in (
            r["id"], dt.datetime.fromtimestamp(r["created_at"]).strftime("%Y-%m-%d %H:%M"), labels[kind_of(r["category"])],
            r["category"], r["amount"], r["description"], r["source_company"] or "", r["cargo"] or "", r["display_name"] or "",
            r["job_id"] or "", r["entered_name"] or "")])
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=fleet-income.csv"})
