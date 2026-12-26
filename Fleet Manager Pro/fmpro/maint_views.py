"""Maintenance pages: what each truck needs next, work orders, parts on the shelf and downtime.

Finishing a work order logs the maintenance and pays for it like Record maintenance on Fleet & Garages does. The parts
list is the company's own record: it isn't the repair shop's parts kits."""
import datetime
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, maint_schedule, units
from .auth import game_sql, login_required, user

bp = Blueprint("maint", __name__)

STATUSES = {"open": "Open", "in_progress": "In progress", "done": "Done", "cancelled": "Cancelled"}
SOON_KM, SOON_DAYS = 2000, 7
GAME = "COALESCE(NULLIF(t.game,''),'ats')"


def _number(name, default=0.0):
    """A number of 0 or more typed in a form; the default when it's empty or not a number."""
    try:
        v = float(request.form.get(name) or default)
    except ValueError:
        return default
    return min(v, 1e9) if math.isfinite(v) and v >= 0 else default


def _name(t):
    return f"{t['brand']} {t['model']}" if t.get("brand") else "A truck that is gone"


def _level(left, soon):
    return "bad" if left < 0 else "warn" if left < soon else ""


def _trucks():
    cond, args = game_sql(GAME)
    return db.q(f"SELECT t.* FROM trucks t WHERE t.status NOT IN ('sold','returned') AND COALESCE(t.quick_job,0)=0 {cond} ORDER BY t.brand, t.model", args)  # nosec B608  # fixed text


def _next(truck, now):
    """What a truck needs next by distance and by date: ({text, level}, {text, level}), either None."""
    odo = truck["odometer"] or 0
    by_km = db.one("SELECT kind, due_odometer FROM work_orders WHERE truck_id=? AND status IN ('open','in_progress') "
                   "AND due_odometer>0 ORDER BY due_odometer LIMIT 1", (truck["id"],))
    by_day = db.one("SELECT kind, due_date FROM work_orders WHERE truck_id=? AND status IN ('open','in_progress') "
                    "AND due_date>0 ORDER BY due_date LIMIT 1", (truck["id"],))
    left, kind = None, "Service"
    if truck["service_interval_km"]:
        left = (truck["last_service_odo"] or 0) + truck["service_interval_km"] - odo
    if by_km and (left is None or by_km["due_odometer"] - odo < left):
        left, kind = by_km["due_odometer"] - odo, by_km["kind"]
    km = day = None
    if left is not None:
        km = {"kind": kind, "level": _level(left, SOON_KM),
              "text": "due now" if abs(left) < 1 else f"{units.dist(abs(left))} overdue" if left < 0 else f"in {units.dist(left)}"}
    if by_day:
        d = maint_schedule.days_left(by_day["due_date"], now)
        day = {"kind": by_day["kind"], "level": _level(d, SOON_DAYS),
               "text": "today" if d == 0 else f"{abs(d)} day{'' if abs(d) == 1 else 's'} overdue" if d < 0 else f"in {d} day{'' if d == 1 else 's'}"}
    return km, day


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/maintenance/schedule")
@login_required
def schedule():
    now = time.time()
    rows = []
    for t in _trucks():
        t["next_km"], t["next_day"] = _next(t, now)
        levels = {n["level"] for n in (t["next_km"], t["next_day"]) if n}
        t["rank"] = 0 if "bad" in levels else 1 if "warn" in levels else 2
        rows.append(t)
    rows.sort(key=lambda t: t["rank"])                       # what needs doing first; else by name
    return render_template("maintenance.html", tab="schedule", trucks=rows, overdue=sum(t["rank"] == 0 for t in rows),
                           soon=sum(t["rank"] == 1 for t in rows))


@bp.route("/maintenance/workorders")
@login_required
def workorders():
    status = request.args.get("status", "")
    status = status if status in STATUSES else ""
    truck = request.args.get("truck_id", 0, type=int) or 0
    cond, args = game_sql(GAME)
    if status:
        cond, args = cond + " AND w.status=?", (*args, status)
    if truck:
        cond, args = cond + " AND w.truck_id=?", (*args, truck)
    orders = db.q(f"""SELECT w.*, t.brand, t.model, t.plate, t.odometer FROM work_orders w LEFT JOIN trucks t ON t.id=w.truck_id
                      WHERE 1=1 {cond} ORDER BY w.status IN ('done','cancelled'), w.created_at DESC, w.id DESC LIMIT 300""", args)  # nosec B608  # fixed text
    now = time.time()
    for w in orders:
        w["truck"] = _name(w)
        w["price"] = maint_schedule.price(w["truck_id"], w["job_type"]) if w["job_type"] != "other" else None
        w["late"] = w["status"] in ("open", "in_progress") and bool(
            (w["due_date"] and maint_schedule.days_left(w["due_date"], now) < 0)
            or (w["due_odometer"] and (w["odometer"] or 0) > w["due_odometer"]))
    return render_template("maintenance.html", tab="workorders", orders=orders, statuses=STATUSES, status=status, truck=truck, types=maint_schedule.TYPES,
                           prices={k: maint_schedule.price(None, k) for k in maint_schedule.MAINT_PRICES},
                           trucks=_trucks())


@bp.route("/maintenance/parts")
@login_required
def parts():
    rows = db.q("SELECT * FROM parts_inventory ORDER BY name")
    for p in rows:
        p["low"] = (p["qty_on_hand"] or 0) <= (p["reorder_point"] or 0)
    return render_template("maintenance.html", tab="parts", parts=rows, low=sum(p["low"] for p in rows),
                           value=sum((p["qty_on_hand"] or 0) * (p["unit_cost"] or 0) for p in rows))


@bp.route("/maintenance/downtime")
@login_required
def downtime():
    cond, args = game_sql(GAME)
    now = time.time()
    trucks = {}
    for r in db.q(f"""SELECT d.*, w.kind, t.brand, t.model, t.plate FROM downtime_records d
                      LEFT JOIN trucks t ON t.id=d.truck_id LEFT JOIN work_orders w ON w.id=d.work_order_id
                      WHERE 1=1 {cond} ORDER BY t.brand, t.model, d.truck_id, d.started_at DESC""", args):  # nosec B608  # fixed text
        r["days"] = max(0.0, ((r["ended_at"] or now) - r["started_at"]) / 86400)
        t = trucks.setdefault(r["truck_id"], {"id": r["truck_id"], "name": _name(r), "plate": r["plate"], "days": 0.0, "now": False, "rows": []})
        t["days"] += r["days"]
        t["now"] = t["now"] or not r["ended_at"]
        t["rows"].append(r)
    return render_template("maintenance.html", tab="downtime", down=list(trucks.values()),
                           total=sum(t["days"] for t in trucks.values()), now_down=sum(t["now"] for t in trucks.values()))


# ------------------------------------------------------------------------------------------------ actions
def _in_fleet(truck):
    """A truck the company pays maintenance for: not sold or returned, and not one lent by the game for a quick job."""
    return db.val("SELECT 1 FROM trucks WHERE id=? AND status NOT IN ('sold','returned') AND COALESCE(quick_job,0)=0", (truck,))


def _order(wid):
    return db.one("SELECT * FROM work_orders WHERE id=?", (wid,)) or abort(404)


def _orders(msg, ok=True):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("maint.workorders"))


@bp.route("/maintenance/workorders/new", methods=["POST"])
@login_required(role="admin")
def new_workorder():
    truck = request.form.get("truck_id", type=int)
    job_type = request.form.get("job_type", "other")
    job_type = job_type if job_type in maint_schedule.TYPES else "other"
    kind = request.form.get("kind", "").strip()[:80] or (maint_schedule.TYPES[job_type] if job_type != "other" else "")
    if not truck or not kind or not _in_fleet(truck):
        return _orders("Pick a truck and say what needs doing.", False)
    due = None
    if request.form.get("due_date", "").strip():
        try:
            due = time.mktime(datetime.date.fromisoformat(request.form["due_date"].strip()).timetuple())
        except (ValueError, OverflowError):
            return _orders("Enter a valid date.", False)
    maint_schedule.create_work_order(truck_id=truck, kind=kind, job_type=job_type, due_odometer=units.km_from(_number("due_odometer")),
                                     due_date=due, notes=request.form.get("notes", "").strip()[:300])
    return _orders("Work order created.")


@bp.route("/maintenance/workorders/<int:wid>/start", methods=["POST"])
@login_required(role="admin")
def start_workorder(wid):
    if not maint_schedule.start_work_order(_order(wid)["id"]):
        return _orders("That work order isn't open any more.", False)
    return _orders("Started. The truck's downtime counts from now.")


@bp.route("/maintenance/workorders/<int:wid>/complete", methods=["POST"])
@login_required(role="admin")
def complete_workorder(wid):
    from .pages import affordable
    w, cost = _order(wid), _number("actual_cost")
    if w["status"] not in ("open", "in_progress"):
        return _orders("That work order is already finished.", False)
    if not _in_fleet(w["truck_id"]):
        return _orders("That truck isn't in the fleet any more. Cancel the work order instead.", False)
    if w["job_type"] == "other" and not affordable(cost, w["kind"]):          # a typed cost: a slip can't empty the account
        return redirect(url_for("maint.workorders"))
    if w["job_type"] == "inspection":
        from . import annualinsp
        short = annualinsp.cant_pay("truck", annualinsp.row("truck", w["truck_id"]), annualinsp.price("truck"), "The inspection")
        if short:
            return _orders(short, False)
    paid = maint_schedule.complete_work_order(wid, cost, request.form.get("notes", "").strip()[:300], user()["id"])
    if paid is None:
        return _orders("That work order is already finished.", False)
    cur = db.setting("currency", "$")
    msg = f"Work order done. {cur}{paid['cost']:,.2f} paid from the company account." if paid["cost"] else "Work order done."
    if paid["driver"]:
        msg = f"Work order done. {cur}{paid['driver']:,.2f} paid by the driver."
    for who, k in (("Insurance", "insured"), ("Warranty", "warranty")):
        if paid[k]:
            msg += f" {who} paid {cur}{paid[k]:,.2f}."
    if paid["failed"]:
        return _orders(f"{msg} The truck failed its inspection: {'; '.join(paid['failed'])}. Repair it, then have it inspected again.", False)
    if w["job_type"] == "service":
        msg += " The truck's service countdown starts again."
    return _orders(msg)


@bp.route("/maintenance/workorders/<int:wid>/cancel", methods=["POST"])
@login_required(role="admin")
def cancel_workorder(wid):
    if _order(wid)["status"] not in ("open", "in_progress"):
        return _orders("That work order is already finished.", False)
    maint_schedule.cancel_work_order(wid)
    return _orders("Work order cancelled.")


@bp.route("/maintenance/parts/add", methods=["POST"])
@login_required(role="admin")
def add_part():
    f = request.form
    name = f.get("name", "").strip()[:80]
    if not name:
        flash("Give the part a name.", "error")
        return redirect(url_for("maint.parts"))
    row = dict(part_number=f.get("part_number", "").strip()[:60], qty_on_hand=_number("qty_on_hand"),
               reorder_point=_number("reorder_point", 1.0), unit_cost=_number("unit_cost"),
               supplier=f.get("supplier", "").strip()[:80], updated_at=time.time())
    old = db.val("SELECT id FROM parts_inventory WHERE name=?", (name,))
    if old:                                                  # the same name again updates it
        db.update("parts_inventory", old, **row)
    else:
        db.insert("parts_inventory", name=name, **row)
    flash(f"{name} {'updated' if old else 'added'}.", "success")
    return redirect(url_for("maint.parts"))


@bp.route("/maintenance/parts/<int:pid>/adjust", methods=["POST"])
@login_required(role="admin")
def adjust_part(pid):
    part = db.one("SELECT * FROM parts_inventory WHERE id=?", (pid,)) or abort(404)
    try:
        delta = float(request.form.get("delta") or 0)
    except ValueError:
        delta = math.nan
    if not math.isfinite(delta):
        flash("Type how many to add, or a minus number to take away.", "error")
    else:
        db.update("parts_inventory", pid, qty_on_hand=min(1e9, max(0.0, (part["qty_on_hand"] or 0) + delta)), updated_at=time.time())
    return redirect(url_for("maint.parts"))
