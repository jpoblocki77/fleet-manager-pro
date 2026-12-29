"""Maintenance plans: "service every 30,000 mi", "trailer inspection every 90 days".

sweep() runs every five minutes from the tracker. It opens a work order shortly before a plan falls due and tells the
Owner and Managers, then once more if it goes overdue. It never pays for anything: a work order is only paid for when
somebody presses Done. Days are real days, like a work order's due date.

A plan counts from the last time that work was logged on the truck or trailer, however it was logged (a work order,
Record maintenance, an inspection on Registration & Permits). With none logged it counts from when the plan first saw
it, and cancelling a plan's work order skips that round."""
import datetime
import math
import threading
import time

from . import db, maint_schedule

SCHEMA = """
CREATE TABLE IF NOT EXISTS maint_plan_state (
    id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES maint_plans(id), truck_id INTEGER, trailer_id INTEGER,
    from_at REAL NOT NULL, from_odo REAL DEFAULT 0, skipped INTEGER DEFAULT 0);
"""
# what a plan can be for. A repair is by wear and an upgrade is bought once, so neither repeats.
TYPES = ("service", "tyres", "inspection", "wash", "other")
SCOPES = ("trucks", "trailers", "truck", "trailer")      # every truck, every trailer, or just one
LEAD_DAYS, LEAD_KM = 7, 2000                             # a work order opens this long before it's due (less for short plans)
MIN_KM, MAX_KM, MAX_DAYS = 100, 1_000_000, 3650
lock = threading.RLock()                                 # the tracker and a page can both sweep: never two orders for one job


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table, col, kind in (("maint_plans", "job_type", "TEXT NOT NULL DEFAULT 'other'"), ("maint_plans", "scope", "TEXT NOT NULL DEFAULT 'truck'"),
                             ("maint_plans", "trailer_id", "INTEGER REFERENCES trailers(id)"),
                             ("work_orders", "done_odometer", "REAL"), ("work_orders", "late_told", "INTEGER NOT NULL DEFAULT 0")):
        if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    c.commit()


# ------------------------------------------------------------------------------------------------ who a plan is for
def fleet():
    """{"truck": {id: row}, "trailer": {id: row}}: the ones the company keeps."""
    from . import annualinsp
    return {k: {t["id"]: t for t in db.q(f"SELECT * FROM {annualinsp.TABLES[k]} ORDER BY id") if annualinsp.kept(k, t)}  # nosec B608  # fixed table names
            for k in ("truck", "trailer")}


def _work(p):
    """What makes two plans the same work: the type, or the name when it's "something else"."""
    return (p["job_type"], p["kind"].strip().lower() if p["job_type"] == "other" else "")


def targets(p, plans, vehicles):
    """[(kind, row)] a plan covers. One truck's own active plan replaces the plan for every truck for the same work."""
    kind = "trailer" if p["scope"].startswith("trailer") else "truck"
    if p["scope"] in ("truck", "trailer"):
        t = vehicles[kind].get(p[kind + "_id"])
        return [(kind, t)] if t else []
    own = {q[kind + "_id"] for q in plans if q["active"] and q["scope"] == kind and _work(q) == _work(p)}
    return [(kind, t) for vid, t in vehicles[kind].items() if vid not in own]


# ------------------------------------------------------------------------------------------------ when it's due
def _state(p, kind, t, now):
    s = db.one(f"SELECT * FROM maint_plan_state WHERE plan_id=? AND {kind}_id=?", (p["id"], t["id"]))  # nosec B608  # 'truck' or 'trailer'
    if not s:
        s = {"from_at": now, "from_odo": t.get("odometer") or 0, "skipped": 0}
        db.insert("maint_plan_state", plan_id=p["id"], from_at=s["from_at"], from_odo=s["from_odo"], **{kind + "_id": t["id"]})
    return s


def last_done(p, kind, t):
    """{"at", "odo"} of the last time this work was logged on it, or None."""
    if p["job_type"] == "other":
        return db.one(f"SELECT completed_at at, done_odometer odo FROM work_orders WHERE plan_id=? AND {kind}_id=? AND status='done' "  # nosec B608  # fixed names
                      "ORDER BY completed_at DESC LIMIT 1", (p["id"], t["id"]))
    return db.one(f"SELECT created_at at, odometer odo FROM maintenance WHERE {kind}_id=? AND kind=? ORDER BY created_at DESC LIMIT 1",  # nosec B608  # fixed names
                  (t["id"], p["job_type"]))


def due(p, kind, t, now):
    """When it's next due: {"at": midnight or 0, "odo": km or 0, "days": left or None, "km": left or None, "late", "near"}."""
    s, last = _state(p, kind, t, now), last_done(p, kind, t)
    if last and (not s["skipped"] or last["at"] >= s["from_at"]):
        at, odo = last["at"], last["odo"] if last["odo"] is not None else s["from_odo"]
    else:
        at, odo = s["from_at"], s["from_odo"]
        if not s["skipped"] and p["job_type"] == "service" and t.get("last_service_odo"):
            odo = t["last_service_odo"]
    here = t.get("odometer") or 0
    if kind == "truck" and p["job_type"] == "service":
        odo = max(odo or 0, t.get("last_service_odo") or 0)
    odo = min(odo or 0, here)                            # an odometer that was corrected down never puts it off for good
    out = {"at": 0, "odo": 0, "days": None, "km": None}
    if p["interval_days"]:
        day = datetime.date.fromtimestamp(at) + datetime.timedelta(days=int(p["interval_days"]))
        out["at"] = time.mktime(day.timetuple())
        out["days"] = maint_schedule.days_left(out["at"], now)
    if p["interval_km"] and kind == "truck":
        out["odo"] = odo + p["interval_km"]
        out["km"] = out["odo"] - here
    out["late"] = (out["days"] is not None and out["days"] < 0) or (out["km"] is not None and out["km"] < 0)
    out["near"] = (out["days"] is not None and out["days"] <= min(LEAD_DAYS, p["interval_days"] / 3)) \
        or (out["km"] is not None and out["km"] <= min(LEAD_KM, p["interval_km"] / 5))
    return out


def label(kind, t):
    from . import annualinsp
    return annualinsp.label(kind, t)


# ------------------------------------------------------------------------------------------------ the work orders
def _drop(w, why, now):
    """Take back a plan's work order nobody has started. Doesn't skip the round, unlike cancelling it by hand."""
    db.ex("UPDATE work_orders SET status='cancelled', completed_at=?, notes=TRIM(COALESCE(notes,'') || ?) WHERE id=? AND status='open'",
          (now, f" [{why}]", w["id"]))
    from . import linked
    linked.share_work(w["id"])


def skip(w, now=None):
    """A plan's work order was cancelled by hand: count the next round from now."""
    kind = "trailer" if w["trailer_id"] else "truck"
    vid = w[kind + "_id"]
    if not w["plan_id"] or not vid:
        return
    odo = db.val("SELECT odometer FROM trucks WHERE id=?", (vid,), 0) if kind == "truck" else 0
    with lock:
        db.ex(f"DELETE FROM maint_plan_state WHERE plan_id=? AND {kind}_id=?", (w["plan_id"], vid))  # nosec B608  # 'truck' or 'trailer'
        db.insert("maint_plan_state", plan_id=w["plan_id"], from_at=now or time.time(), from_odo=odo or 0, skipped=1, **{kind + "_id": vid})


def _waiting(p, kind, t):
    """A work order for this work is already open or being done, whoever made it."""
    return db.one(f"SELECT * FROM work_orders WHERE {kind}_id=? AND status IN ('open','in_progress') "  # nosec B608  # fixed names
                  "AND (plan_id=? OR (job_type=? AND job_type!='other')) ORDER BY id LIMIT 1", (t["id"], p["id"], p["job_type"]))


def _tell(made, late):
    link = "/maintenance/workorders?status=open"
    if len(made) == 1:
        m = made[0]
        when = "is overdue" if m["late"] else "is due soon"
        db.notify_staff(f"{m['what']} for the {m['name']} {when}: work order #{m['id']} is ready.", link, "warn" if m["late"] else "info")
    elif made:
        n = sum(m["late"] for m in made)
        db.notify_staff(f"Your maintenance plans made {len(made)} work orders" + (f", {n} already overdue." if n else "."), link, "warn" if n else "info")
    if len(late) == 1:
        db.notify_staff(f"Overdue: {late[0]['what']} for the {late[0]['name']} (work order #{late[0]['id']}).", link, "warn")
    elif late:
        db.notify_staff(f"{len(late)} work orders from your maintenance plans are overdue.", link, "warn")


def sweep(now=None):
    """Open the work orders that are coming due, keep the open ones up to date, and say what's new. Returns how many it made."""
    now = now or time.time()
    with lock:
        plans = db.q("SELECT * FROM maint_plans ORDER BY id")
        if not plans:
            return 0
        db.ex("DELETE FROM maint_plan_state WHERE truck_id IS NULL AND trailer_id IS NULL")      # its truck or trailer was deleted
        vehicles, made, late = fleet(), [], []
        cover = {p["id"]: {(k, t["id"]): t for k, t in targets(p, plans, vehicles)} for p in plans}
        by_id = {p["id"]: p for p in plans}
        for w in db.q("SELECT * FROM work_orders WHERE plan_id IS NOT NULL AND status='open'"):
            kind = "trailer" if w["trailer_id"] else "truck"
            p, vid = by_id.get(w["plan_id"]), w[kind + "_id"]
            t = cover[p["id"]].get((kind, vid)) if p else None
            if not t:
                _drop(w, "no longer in the plan", now)
                continue
            last = last_done(p, kind, t)
            if last and last["at"] > w["created_at"]:
                _drop(w, "already done another way", now)
                continue
            if not p["active"]:
                continue                                 # paused: its open work orders are left as they are
            d = due(p, kind, t, now)
            if abs((w["due_date"] or 0) - d["at"]) > 1 or abs((w["due_odometer"] or 0) - d["odo"]) > 0.5:
                db.ex("UPDATE work_orders SET due_date=?, due_odometer=? WHERE id=? AND status='open'", (d["at"], d["odo"], w["id"]))
            if d["late"] and not w["late_told"]:
                db.update("work_orders", w["id"], late_told=1)
                late.append({"id": w["id"], "what": w["kind"], "name": label(kind, t)})
        for p in plans:
            if not p["active"] or not (p["interval_days"] or p["interval_km"]):
                continue
            for (kind, vid), t in cover[p["id"]].items():
                d = due(p, kind, t, now)
                if not (d["near"] or d["late"]) or _waiting(p, kind, t):
                    continue
                wid = maint_schedule.create_work_order(truck_id=vid if kind == "truck" else None, trailer_id=vid if kind == "trailer" else None,
                                                       kind=p["kind"], job_type=p["job_type"], due_odometer=d["odo"], due_date=d["at"],
                                                       plan_id=p["id"], notes=p["notes"] or "")
                if d["late"]:
                    db.update("work_orders", wid, late_told=1)
                made.append({"id": wid, "what": p["kind"], "name": label(kind, t), "late": d["late"]})
        _tell(made, late)
        return len(made)


def delete(pid):
    """Delete a plan. Its unstarted work orders are cancelled; finished ones and one being done are kept."""
    now = time.time()
    with lock:
        for w in db.q("SELECT * FROM work_orders WHERE plan_id=? AND status='open'", (pid,)):
            _drop(w, "plan deleted", now)
        db.ex("UPDATE work_orders SET plan_id=NULL WHERE plan_id=?", (pid,))
        db.ex("DELETE FROM maint_plan_state WHERE plan_id=?", (pid,))
        db.ex("DELETE FROM maint_plans WHERE id=?", (pid,))


# ------------------------------------------------------------------------------------------------ what it will cost
def cost(p, kind, t):
    """What the company would pay for it today. An inspection the driver pays for costs the company nothing."""
    from . import annualinsp
    if p["job_type"] == "other":
        return p["est_cost"] or 0.0
    if p["job_type"] == "inspection" and annualinsp.payer(kind, t):
        return 0.0
    return maint_schedule.price(t["id"] if kind == "truck" else None, p["job_type"], t["id"] if kind == "trailer" else None)


def times(first, step, days):
    """How often something due in `first` days and every `step` days after that falls within `days`."""
    if first is None or first > days + 0.01:                  # a hundredth of a day: 30.0000001 days is still 30
        return 0
    return 1 + int((days - first + 0.01) // max(1.0, step))


SPANS = (30, 90, 365)


def forecast(now=None):
    """(plans, coming): every plan with "covers" and "costs" per SPANS, and the next due date of each truck and trailer on
    an active plan, soonest first. "unknown" marks one due by distance only whose truck has no recent loads."""
    from . import fleetplus
    now = now or time.time()
    with lock:
        plans, vehicles, coming = db.q("SELECT * FROM maint_plans ORDER BY active DESC, kind, id"), fleet(), []
        pace = fleetplus._km_per_day(now) if plans else {}
        for p in plans:
            covered = targets(p, plans, vehicles)
            p["covers"], p["costs"] = len(covered), [0.0] * len(SPANS)
            one = {"truck": "truck_id", "trailer": "trailer_id"}.get(p["scope"])
            p["target"] = {"trucks": "Every truck", "trailers": "Every trailer"}.get(p["scope"]) or (
                label(p["scope"], vehicles[p["scope"]][p[one]]) if p[one] in vehicles[p["scope"]] else "")
            if not p["active"]:
                continue
            for kind, t in covered:
                d, w, first, step = due(p, kind, t, now), _waiting(p, kind, t), [], []
                if d["days"] is not None:
                    first.append(d["days"])
                    step.append(p["interval_days"])
                if d["km"] is not None:
                    if d["km"] <= 0:
                        first.append(0)
                    elif pace.get(t["id"]):
                        first.append(d["km"] / pace[t["id"]])
                    if pace.get(t["id"]):
                        step.append(p["interval_km"] / pace[t["id"]])
                start = max(0.0, min(first)) if first else None
                each = cost(p, kind, t)
                bills = [each * times(start, min(step) if step else math.inf, span) for span in SPANS]
                p["costs"] = [a + b for a, b in zip(p["costs"], bills)]
                coming.append({"plan": p["kind"], "type": p["job_type"], "year": bills[-1], "name": label(kind, t), "kind": kind, "id": t["id"], "due": d, "order": w["id"] if w else None,
                               "cost": each, "in_days": start, "unknown": start is None})
        coming.sort(key=lambda r: (not r["due"]["late"], r["in_days"] is None, r["in_days"] or 0))
        return plans, coming
