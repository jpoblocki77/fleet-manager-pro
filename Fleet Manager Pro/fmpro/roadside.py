"""Roadside events and the company safety rating (2.2.07).

While a load is on the road the tracker may run into:
- a weigh station: the scale checks the load against the overweight rule roadside inspections use, and fines an
  overweight load with no special permit;
- cargo theft: a loaded truck parked a long time away from the delivery may lose part of its load; the company's
  insurance policy pays part of it;
- a breakdown: a worn truck may break down on the way; the tow and roadside repair go on the ledger.

plan() rolls the dice when a load starts (called from JobTracker._compliance_at_start) and watch() runs on every
telemetry frame (from JobTracker._track). Every event is kept in roadside_events, put on the load's timeline,
sent to the driver as a notice and posted to Discord as an event.

The safety rating (Satisfactory / Conditional / Unsatisfactory) is worked out from the last 90 days: inspections,
overweight loads, collisions, accident reports and breakdowns per 10 delivered loads. Shippers pay a little more to a
Satisfactory company and less to the others: on_delivery() books that on each load (settings safety_pay_*)."""
import logging
import secrets
import time

from flask import Blueprint, render_template

from . import db, units
from .auth import game_sql, login_required

bp = Blueprint("roadside", __name__)
_rng = secrets.SystemRandom()

SCHEMA = """
CREATE TABLE IF NOT EXISTS roadside_events (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, user_id INTEGER, job_id INTEGER, truck_id INTEGER, game TEXT,
    result TEXT DEFAULT '', amount REAL DEFAULT 0, covered REAL DEFAULT 0, detail TEXT DEFAULT '',
    x REAL, z REAL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS roadside_events_t ON roadside_events(created_at);
CREATE INDEX IF NOT EXISTS roadside_events_job ON roadside_events(job_id);
CREATE TABLE IF NOT EXISTS safety_paid (job_id INTEGER PRIMARY KEY, rating TEXT, amount REAL, created_at REAL);
"""

KINDS = {"weigh": ("⚖️", "Weigh station"), "theft": ("🦹", "Cargo theft"), "breakdown": ("🔧", "Breakdown")}
RATINGS = {"satisfactory": ("Satisfactory", "ok"), "conditional": ("Conditional", "warn"),
           "unsatisfactory": ("Unsatisfactory", "bad"), "none": ("Not rated", "")}
POINTS = {"oos": 3.0, "violation": 2.0, "warning": 0.5, "overweight": 2.0, "collision": 0.5, "accident": 3.0,
          "breakdown": 1.0}
WINDOW_DAYS = 90
MIN_LOADS = 5                 # fewer delivered loads than this in the window: not rated yet
CONDITIONAL_AT = 3.0          # points per 10 loads
UNSATISFACTORY_AT = 8.0


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("roadside_on", "1") != "0"


def _pct(key, default):
    return max(0.0, min(100.0, db.setting_f(key, default))) / 100


def overweight_limit(game):
    return 25000 if game == "ets2" else 20400     # same rule as a level 1 roadside inspection (compliance.inspect)


def _worst_wear(v):
    return max(v.get(k, 0) or 0 for k in ("wear_engine", "wear_transmission", "wear_chassis", "wear_wheels",
                                         "wear_cabin"))


def plan(tr, v):
    """Roll the dice for this load: where the weigh station is (a share of the route), whether a breakdown waits."""
    tr._rs = st = {"job": tr.job_id, "done": set()}
    if not on() or not tr.job_id:
        return st
    if _rng.random() < _pct("weigh_chance_pct", 30):
        st["weigh_at"] = _rng.uniform(0.15, 0.75)
    worn = _worst_wear(v) >= db.setting_f("breakdown_wear_pct", 15) / 100
    if not worn and tr.truck_id:
        try:
            from . import fleetplus
            o = fleetplus.service_outlook(truck_id=tr.truck_id)
            worn = bool(o) and o[0]["km_status"] == "due"
        except Exception:  # noqa: BLE001  # the service outlook is only a hint here
            worn = False
    if worn and _rng.random() < _pct("breakdown_chance_pct", 20):
        st["breakdown_at"] = _rng.uniform(0.2, 0.85)
    return st


def _progress(v, a):
    planned = v.get("planned_distance_km") or (a or {}).get("planned_km") or 0
    if planned < 1:
        return 0.0
    return ((a or {}).get("driven_km") or 0) / planned


def watch(tr, v, now, a=None):
    """Called on every telemetry frame of a load."""
    if not tr.job_id or not on() or v.get("ferry") or v.get("train"):
        return
    st = getattr(tr, "_rs", None)
    if not st or st.get("job") != tr.job_id:
        st = plan(tr, v)          # the app was restarted mid-load: roll again
        st["done"].update(r["kind"] for r in db.q("SELECT kind FROM roadside_events WHERE job_id=?", (tr.job_id,)))
    done = st["done"]
    prog = _progress(v, a)
    kmh = abs(v.get("speed_kmh") or 0)
    if "weigh" not in done and st.get("weigh_at") is not None and prog >= st["weigh_at"]:
        done.add("weigh")
        weigh(tr.user_id, v, tr.job_id, tr.truck_id)
    if "breakdown" not in done and st.get("breakdown_at") is not None and prog >= st["breakdown_at"]:
        done.add("breakdown")
        breakdown(tr.user_id, v, tr.job_id, tr.truck_id)
    # theft: a loaded truck stopped for a long time, well before the delivery; one roll per stop
    if kmh < 1 and v.get("cargo_loaded", True) and prog < 0.9:
        st.setdefault("still", now)
        if "theft" not in done and not st.get("rolled") and now - st["still"] >= db.setting_f("theft_stop_min", 15) * 60:
            st["rolled"] = True
            if _rng.random() < _pct("theft_chance_pct", 3) and not _guarded(tr.job_id, v):
                done.add("theft")
                theft(tr.user_id, v, tr.job_id, tr.truck_id)
    else:
        st.pop("still", None)
        st["rolled"] = False


def _record(kind, uid, job_id, truck_id, v, result, amount, covered, detail):
    from . import economy
    rid = db.insert("roadside_events", kind=kind, user_id=uid, job_id=job_id, truck_id=truck_id,
                    game=v.get("game", "ats"), result=result, amount=amount, covered=covered, detail=detail[:200],
                    x=v.get("x"), z=v.get("z"), created_at=time.time())
    if job_id:
        db.insert("job_events", job_id=job_id, user_id=uid, kind=kind, amount=amount, detail=detail[:200],
                  x=v.get("x"), z=v.get("z"), created_at=time.time())
    ic, label = KINDS[kind]
    db.notify(uid, f"{ic} {label}: {detail}", f"/jobs/{job_id}" if job_id else "/safety",
              "success" if result in ("passed",) else "warning")
    economy.webhook("event", f"{ic} {economy.user_name(uid)}: {label.lower()}, {detail}")
    return rid


def weigh(uid, v, job_id=None, truck_id=None):
    """The scale at a weigh station. Returns the event id."""
    from . import bank, training
    game = v.get("game", "ats")
    mass = v.get("cargo_mass", 0) or 0
    limit = overweight_limit(game)
    fine = 0.0
    from . import registration
    permit = mass > limit and registration.has_permit(truck_id)       # 2.2.22: an overweight permit covers it
    if mass > limit and not v.get("special_job") and not permit:
        over = mass - limit
        fine = training.cut_fine(uid, round(500 + over * 0.1))
        result = "overweight"
        detail = f"overweight by {units.mass(over, game or 'ats')} with no permit"
        if fine:
            bank.fine(uid, "weigh station fine", fine, "Weigh station: overweight load", job_id)
            if job_id:
                db.ex("UPDATE jobs SET fines = fines + ? WHERE id=?", (fine, job_id))
    else:
        result = "passed"
        detail = (f"passed the scale with an overweight permit ({units.mass(mass, game or 'ats')} of cargo)" if permit
                  else f"passed the scale ({units.mass(mass, game or 'ats')} of cargo)")
    try:
        from . import companyrep
        companyrep.on_inspection(game, "overweight" if result == "overweight" else "passed")
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("reputation update failed at the weigh station")
    return _record("weigh", uid, job_id, truck_id, v, result, fine, 0, detail)


def _loss(v, job_id):
    value = v.get("job_income") or 0
    if not value and job_id:
        value = db.val("SELECT income FROM jobs WHERE id=?", (job_id,), 0) or 0
    return round(max(float(value), 2000.0) * _pct("theft_loss_pct", 25), 2)


def _guarded(job_id, v):
    from . import buildings
    try:
        return buildings.guarded(job_id, _loss(v, job_id))      # the security gate where the load came from
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("security gate")
        return False


def theft(uid, v, job_id=None, truck_id=None):
    """Part of the load is stolen while parked. The company's insurance (if any) pays part of it."""
    from . import economy, insurance
    game = v.get("game", "ats")
    loss = _loss(v, job_id)
    pays, covered = insurance.claim(game, loss) if insurance.active(game) else (loss, 0.0)
    economy.post("cargo theft", -pays, f"Cargo stolen from a parked truck ({economy.user_name(uid)})", job_id=job_id)
    cur = db.setting("currency", "$")
    detail = f"part of the load was stolen while parked ({cur}{loss:,.0f}"
    detail += f", insurance paid {cur}{covered:,.0f})" if covered else ", not insured)"
    return _record("theft", uid, job_id, truck_id, v, "stolen", pays, covered, detail)


def breakdown(uid, v, job_id=None, truck_id=None):
    """A worn truck breaks down: a tow and a roadside repair."""
    from . import economy
    cost = round(max(0.0, db.setting_f("tow_cost", 1200)), 2)
    part = max((("engine", v.get("wear_engine", 0)), ("transmission", v.get("wear_transmission", 0)),
                ("chassis", v.get("wear_chassis", 0)), ("wheels", v.get("wear_wheels", 0))),
               key=lambda p: p[1] or 0)[0]
    economy.post("tow and roadside repair", -cost, f"Breakdown ({part}) on the road ({economy.user_name(uid)})",
                 job_id=job_id)
    cur = db.setting("currency", "$")
    return _record("breakdown", uid, job_id, truck_id, v, "towed", cost, 0,
                   f"the {part} gave out; tow and roadside repair {cur}{cost:,.0f}")


# ---------------------------------------------------------------- safety rating

def rating(now=None):
    """{key, label, cls, measure, loads, parts: [(label, count, points)]} for the last 90 days."""
    now = now or time.time()
    since = now - WINDOW_DAYS * 86400
    loads = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered' AND finished_at>=?", (since,), 0) or 0
    parts = []

    def add(label, n, each):
        parts.append((label, n, round(n * each, 1)))

    for res in ("oos", "violation", "warning"):
        n = db.val("SELECT COUNT(*) FROM inspections WHERE result=? AND created_at>=?", (res, since), 0) or 0
        add({"oos": "Inspections: out of service", "violation": "Inspections: violations",
             "warning": "Inspections: warnings"}[res], n, POINTS[res])
    add("Overweight at a weigh station", db.val("SELECT COUNT(*) FROM roadside_events WHERE kind='weigh' AND "
                                                "result='overweight' AND created_at>=?", (since,), 0) or 0,
        POINTS["overweight"])
    add("Collisions", db.val("SELECT COUNT(*) FROM drive_moments WHERE kind='collision' AND t>=?", (since,), 0) or 0,
        POINTS["collision"])
    add("At-fault accidents", db.val("SELECT COUNT(*) FROM accident_reports WHERE driver_fault=1 AND created_at>=?",
                                     (since,), 0) or 0, POINTS["accident"])
    add("Breakdowns", db.val("SELECT COUNT(*) FROM roadside_events WHERE kind='breakdown' AND created_at>=?",
                             (since,), 0) or 0, POINTS["breakdown"])
    points = sum(p[2] for p in parts)
    measure = round(points / max(loads, 1) * 10, 2)
    if loads < MIN_LOADS:
        key = "none"
    elif measure >= UNSATISFACTORY_AT:
        key = "unsatisfactory"
    elif measure >= CONDITIONAL_AT:
        key = "conditional"
    else:
        key = "satisfactory"
    label, cls = RATINGS[key]
    return {"key": key, "label": label, "cls": cls, "measure": measure, "points": round(points, 1), "loads": loads,
            "parts": parts}


def pay_pct(key):
    return {"satisfactory": db.setting_f("safety_pay_good_pct", 2), "conditional": -db.setting_f("safety_pay_cond_pct", 2),
            "unsatisfactory": -db.setting_f("safety_pay_bad_pct", 5)}.get(key, 0.0)


def on_delivery(job):
    """Shippers pay more to a Satisfactory company and less to the others: a ledger line on each delivered load."""
    if not on() or db.setting("safety_pay_on", "1") == "0" or not job or job.get("status") != "delivered":
        return 0.0
    if db.one("SELECT job_id FROM safety_paid WHERE job_id=?", (job["id"],)):
        return 0.0
    r = rating()
    pct = pay_pct(r["key"])
    amt = round((job.get("revenue") or job.get("income") or 0) * pct / 100, 2)
    db.ex("INSERT OR IGNORE INTO safety_paid(job_id, rating, amount, created_at) VALUES (?,?,?,?)",
          (job["id"], r["key"], amt, time.time()))
    if amt:
        from . import economy
        economy.post("safety rating", amt, f"{r['label']} safety rating: {pct:+.0f}% from the shipper",
                     job_id=job["id"])
    return amt


def process(now=None):
    """Once a day: tell the Owner and Managers when the rating changes."""
    now = now or time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if not on() or db.setting("safety_rating_day") == day:
        return None
    db.set_setting("safety_rating_day", day)
    r = rating(now)
    before = db.setting("safety_rating", "")
    db.set_setting("safety_rating", r["key"])
    if before and before != r["key"]:
        for m in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
            db.notify(m["id"], f"🛡️ The company's safety rating is now {r['label']}.", "/safety",
                      "success" if r["key"] == "satisfactory" else "warning")
    return r


@bp.route("/safety")
@login_required
def page():
    r = rating()
    cond, gargs = game_sql("e.game")                # ATS only / ETS2 only in the top bar: just that game's stops
    events = db.q(f"""SELECT e.*, u.display_name FROM roadside_events e LEFT JOIN users u ON u.id=e.user_id
                      WHERE 1=1{cond} ORDER BY e.created_at DESC LIMIT 50""", gargs)
    return render_template("safety.html", r=r, events=events, KINDS=KINDS, pay=pay_pct, RATINGS=RATINGS,
                           window=WINDOW_DAYS, min_loads=MIN_LOADS, cond=CONDITIONAL_AT, bad=UNSATISFACTORY_AT)
