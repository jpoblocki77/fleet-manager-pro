"""Multi-stop trip planner: chain 2 to 5 loads into one trip. For each leg it works out the empty drive from the last
drop (deadhead), the loaded drive, the hours-of-service breaks and rests on the way (the company's HOS rules for
that game), when the driver would arrive, and whether that beats the leg's deadline. The whole trip shows its
estimated revenue, fuel, wear and driver pay, and so its profit; the cheapest diesel on the route comes from the
game's own prices, like Next Load. A trip can be saved, given to a driver, and is ticked off leg by leg as the
driver delivers matching jobs."""
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("trips", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL DEFAULT 'ats', title TEXT NOT NULL DEFAULT '',
    start_city TEXT NOT NULL DEFAULT '', driver_id INTEGER REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'planned', est_profit REAL DEFAULT 0, est_km REAL DEFAULT 0,
    created_by INTEGER, created_at REAL NOT NULL, finished_at REAL);
CREATE TABLE IF NOT EXISTS trip_legs (
    id INTEGER PRIMARY KEY, trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE, seq INTEGER NOT NULL,
    source_city TEXT NOT NULL DEFAULT '', destination_city TEXT NOT NULL DEFAULT '', cargo TEXT DEFAULT '',
    revenue REAL DEFAULT 0, deadline_h REAL, contract_id INTEGER, job_id INTEGER, delivered_at REAL,
    status TEXT NOT NULL DEFAULT 'open');
CREATE INDEX IF NOT EXISTS trip_legs_trip ON trip_legs(trip_id, seq);
"""
MIN_LEGS, MAX_LEGS = 2, 5
SPEED_KMH = 75             # average speed, empty or loaded (the same as Next Load's)
HANDLING_H = 1.0           # loading and unloading at each stop


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("trips_on", "1") == "1"


# ------------------------------------------------------------------------------------------------ distances
def _km(game, a, b, xy):
    """Road km between two cities (lower case): the game's own from the save, else from the map positions, else None."""
    if not a or not b or a == b:
        return 0.0
    from . import nextload, savegame
    try:
        km = nextload.road_km(game, a, b)
    except Exception:  # noqa: BLE001  # no save / outside a request: fall back to the map
        km = None
    if km:
        return float(km)
    pa, pb = xy.get(a), xy.get(b)
    if pa and pb:
        return math.hypot(pa[0] - pb[0], pa[1] - pb[1]) * savegame.MAP_SCALE[game] / 1000 * savegame.ROAD_FACTOR
    return None


def _xy(game):
    from . import nextload
    try:
        return nextload._names(game)[3]
    except Exception:  # noqa: BLE001  # the bundled map is missing: no positions
        return {}


# ------------------------------------------------------------------------------------------------ hours of service
def hos_drive(minutes, state, rules):
    """Drive `minutes`, taking the breaks and daily rests the rules ask for. state = {'drive', 'since_break', 'clock',
    'breaks', 'rests'} in minutes, changed in place."""
    left = minutes
    while left > 0.01:
        until_break = rules["break_after"] - state["since_break"]
        until_rest = rules["drive"] - state["drive"]
        if until_rest <= 0.01:
            state["clock"] += rules["reset"]
            state["drive"] = state["since_break"] = 0
            state["rests"] += 1
            continue
        if until_break <= 0.01:
            state["clock"] += rules["break_len"]
            state["since_break"] = 0
            state["breaks"] += 1
            continue
        step = min(left, until_break, until_rest)
        state["clock"] += step
        state["drive"] += step
        state["since_break"] += step
        left -= step


def _wx(game, src, dst):
    """Bad weather or roadworks at either end of a leg today (empty when the weather's fine or weather is off)."""
    try:
        from . import weather
        return weather.warnings(game, [src, dst])
    except Exception:  # noqa: BLE001  # no region data: no warning
        return []


def plan(game, start_city, legs, driver_id=None, rates=None):
    """Work out a trip. legs: [{source_city, destination_city, cargo, revenue (0 = estimate), deadline_h (hours from
    the start, or from the pickup for a contract's leg, or None)}]. Returns {legs: [...], totals...}."""
    from . import compliance, nextload
    xy = _xy(game)
    rules = compliance.RULESETS[compliance.ruleset_for(game)]
    if rates is None:
        try:
            rates = nextload.rates(game)
        except Exception:  # noqa: BLE001  # outside a request or no history: plain defaults
            rates = {"cargo": {}, "avg": None, "fuel": 0.0, "wear": 0.0, "pay": db.setting_f("driver_pay_per_km", 0.4)}
    if driver_id:
        from .roles import pay_rate
        rates = dict(rates, pay=pay_rate(driver_id))
    state = {"drive": 0.0, "since_break": 0.0, "clock": 0.0, "breaks": 0, "rests": 0}
    here = (start_city or "").strip().lower()
    out, unknown = [], False
    tot = {"deadhead": 0.0, "loaded": 0.0, "revenue": 0.0}
    route = [here] if here else []
    for i, lg in enumerate(legs):
        src = (lg.get("source_city") or "").strip().lower()
        dst = (lg.get("destination_city") or "").strip().lower()
        dead = _km(game, here, src, xy) if here else 0.0
        loaded = _km(game, src, dst, xy)
        if dead is None or loaded is None:
            unknown = True
        dead, loaded = dead or 0.0, loaded or 0.0
        b0, r0 = state["breaks"], state["rests"]
        hos_drive(dead / SPEED_KMH * 60, state, rules)
        state["clock"] += HANDLING_H * 30                          # loading
        since = state["clock"] / 60 if lg.get("contract_id") else 0.0      # a contract's hours start at its pickup
        hos_drive(loaded / SPEED_KMH * 60, state, rules)
        state["clock"] += HANDLING_H * 30                          # unloading
        rev = float(lg.get("revenue") or 0)
        estimated = False
        if rev <= 0 and loaded:
            per = (rates.get("cargo") or {}).get((lg.get("cargo") or "").lower())
            per = per[0] if per else rates.get("avg")
            if per:
                from . import market, worldevents
                rev, estimated = round(per * loaded * (1 + market.premium_pct(game, src) + worldevents.booster(game)(src, dst)[0]), 2), True
        dl = lg.get("deadline_h")
        eta_h = state["clock"] / 60
        out.append({**lg, "seq": i + 1, "deadhead": round(dead, 1), "loaded": round(loaded, 1),
                    "revenue": rev, "estimated": estimated, "eta_h": round(eta_h, 1),
                    "breaks": state["breaks"] - b0, "rests": state["rests"] - r0,
                    "late": dl is not None and eta_h - since > float(dl), "weather": _wx(game, src, dst),
                    "spare_h": round(float(dl) - eta_h + since, 1) if dl is not None else None})
        tot["deadhead"] += dead
        tot["loaded"] += loaded
        tot["revenue"] += rev
        route += [src, dst]
        here = dst
    km = tot["deadhead"] + tot["loaded"]
    fuel = km * (rates.get("fuel") or 0)
    wear = km * (rates.get("wear") or 0)
    pay = km * (rates.get("pay") or 0)
    diesel = None
    try:
        diesel = nextload.cheapest_diesel(game, xy, [c for c in route if c])
    except Exception:  # noqa: BLE001  # the game's prices aren't loaded: no fuel stop tip
        diesel = None
    return {"legs": out, "km": round(km, 1), "deadhead": round(tot["deadhead"], 1), "loaded": round(tot["loaded"], 1),
            "deadhead_pct": round(tot["deadhead"] / km * 100) if km else 0, "revenue": round(tot["revenue"], 2),
            "fuel": round(fuel, 2), "wear": round(wear, 2), "pay": round(pay, 2),
            "profit": round(tot["revenue"] - fuel - wear - pay, 2), "hours": round(state["clock"] / 60, 1),
            "breaks": state["breaks"], "rests": state["rests"], "rules": rules["label"], "diesel": diesel,
            "late": any(lg["late"] for lg in out), "unknown": unknown}


# ------------------------------------------------------------------------------------------------ saved trips
def save(game, title, start_city, legs, driver_id, by, p=None):
    p = p or plan(game, start_city, legs, driver_id)
    tid = db.insert("trips", game=game, title=(title or "").strip()[:80] or f"Trip from {start_city.title()}",
                    start_city=start_city.strip()[:60], driver_id=driver_id, status="planned",
                    est_profit=p["profit"], est_km=p["km"], created_by=by, created_at=time.time())
    for lg in p["legs"]:
        db.insert("trip_legs", trip_id=tid, seq=lg["seq"], source_city=lg["source_city"].strip()[:60],
                  destination_city=lg["destination_city"].strip()[:60], cargo=(lg.get("cargo") or "").strip()[:60],
                  revenue=lg["revenue"], deadline_h=lg.get("deadline_h"), contract_id=lg.get("contract_id"))
    if driver_id:
        _tell_driver(tid)
    return tid


def _tell_driver(tid):
    t = db.one("SELECT * FROM trips WHERE id=?", (tid,))
    if t and t["driver_id"]:
        n = db.val("SELECT COUNT(*) FROM trip_legs WHERE trip_id=?", (tid,), 0)
        db.notify(t["driver_id"], f"🧭 You've been given a {n}-stop trip: {t['title']}.", f"/trips/{tid}", "info")


def legs_of(tid):
    return db.q("SELECT * FROM trip_legs WHERE trip_id=? ORDER BY seq", (tid,))


def on_delivery(job):
    """A delivered job ticks off the first open leg of the driver's trips with the same cities (and cargo, when the
    leg names one), or the leg made from the same contract."""
    if not job or not job.get("user_id"):
        return None
    src, dst = (job.get("source_city") or "").strip().lower(), (job.get("destination_city") or "").strip().lower()
    cargo = (job.get("cargo") or "").strip().lower()
    for lg in db.q("""SELECT l.*, t.title, t.created_by FROM trip_legs l JOIN trips t ON t.id=l.trip_id
                      WHERE t.driver_id=? AND t.status IN ('planned','active') AND l.status='open'
                      AND COALESCE(t.game,'ats')=COALESCE(?, 'ats') ORDER BY t.id, l.seq""",
                   (job["user_id"], job.get("game"))):
        by_contract = lg["contract_id"] and lg["contract_id"] == job.get("contract_id")
        by_route = (lg["source_city"].lower() == src and lg["destination_city"].lower() == dst
                    and (not lg["cargo"] or lg["cargo"].lower() == cargo))
        if not (by_contract or by_route):
            continue
        db.update("trip_legs", lg["id"], status="delivered", job_id=job["id"], delivered_at=time.time())
        left = db.val("SELECT COUNT(*) FROM trip_legs WHERE trip_id=? AND status='open'", (lg["trip_id"],), 0)
        if left:
            db.update("trips", lg["trip_id"], status="active")
        else:
            db.update("trips", lg["trip_id"], status="done", finished_at=time.time())
            db.notify(job["user_id"], f"🏁 Trip finished: {lg['title']}.", f"/trips/{lg['trip_id']}", "success")
            if lg["created_by"] and lg["created_by"] != job["user_id"]:
                db.notify(lg["created_by"], f"🏁 {job.get('driver_name') or 'Your driver'} finished the trip "
                                            f"{lg['title']}.", f"/trips/{lg['trip_id']}", "success")
        return lg["trip_id"]
    return None


# ------------------------------------------------------------------------------------------------ pages
def _can_plan():
    u = user()
    from .auth import ROLES
    return bool(u) and ROLES.index(u["role"]) >= ROLES.index("dispatcher")


def _legs_from_form(f):
    legs = []
    for i in range(1, MAX_LEGS + 1):
        cid = f.get(f"contract_{i}", "").strip()
        lg = None
        if cid.isdigit():
            c = db.one("SELECT * FROM contracts WHERE id=? AND crew_id IS NULL AND link_by='' AND status IN ('open','assigned')", (int(cid),))
            if c:
                dl = c["deadline_h"] or None
                lg = {"source_city": c["source_city"] or "", "destination_city": c["destination_city"],
                      "cargo": c["cargo"] or "", "revenue": 0.0, "deadline_h": dl, "contract_id": c["id"]}
        if lg is None:
            src, dst = f.get(f"src_{i}", "").strip()[:60], f.get(f"dst_{i}", "").strip()[:60]
            if not src and not dst:
                continue
            if not src or not dst:
                raise ValueError(f"Leg {i} needs both a pickup and a delivery city.")
            try:
                rev = max(0.0, float(f.get(f"rev_{i}") or 0))
                dl = float(f.get(f"dl_{i}")) if f.get(f"dl_{i}", "").strip() else None
            except ValueError:
                raise ValueError(f"Leg {i}: the pay and the deadline must be numbers.") from None
            if dl is not None and not 0 < dl <= 24 * 30:
                raise ValueError(f"Leg {i}: the deadline is hours from the start, up to 720.")
            lg = {"source_city": src, "destination_city": dst, "cargo": f.get(f"cargo_{i}", "").strip()[:60],
                  "revenue": rev, "deadline_h": dl, "contract_id": None}
        legs.append(lg)
    if not MIN_LEGS <= len(legs) <= MAX_LEGS:
        raise ValueError(f"A trip has {MIN_LEGS} to {MAX_LEGS} loads.")
    return legs


def _driver_id(raw):
    if not str(raw or "").isdigit():
        return None
    return db.val("SELECT id FROM users WHERE id=? AND status!='removed'", (int(raw),))


@bp.route("/trips", methods=["GET", "POST"])
@login_required
def page():
    from .auth import game_scope
    from .pages import users_list
    u = user()
    preview, form = None, request.form if request.method == "POST" else {}
    game = (form.get("game") or game_scope() or db.setting("default_game", "ats"))
    if game not in ("ats", "ets2"):
        game = "ats"
    if request.method == "POST":
        if not _can_plan():
            abort(403)
        try:
            legs = _legs_from_form(form)
        except ValueError as e:
            flash(str(e), "error")
            legs = None
        start = form.get("start", "").strip()[:60] or (legs[0]["source_city"] if legs else "")
        if legs:
            driver = _driver_id(form.get("driver"))
            preview = plan(game, start, legs, driver)
            if form.get("action") == "save":
                tid = save(game, form.get("title", ""), start, legs, driver, u["id"], preview)
                db.audit(u["id"], "trip", f"planned trip #{tid} ({len(legs)} loads)")
                flash("Trip saved." + (" The driver has been told." if driver else ""), "success")
                return redirect(url_for("trips.detail", tid=tid))
    mine_only = not _can_plan()
    trips = db.q(f"""SELECT t.*, u.display_name driver, u.color,
                     (SELECT COUNT(*) FROM trip_legs l WHERE l.trip_id=t.id) legs,
                     (SELECT COUNT(*) FROM trip_legs l WHERE l.trip_id=t.id AND l.status='delivered') done
                     FROM trips t LEFT JOIN users u ON u.id=t.driver_id
                     {"WHERE t.driver_id=?" if mine_only else ""}
                     ORDER BY CASE t.status WHEN 'active' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END, t.created_at DESC
                     LIMIT 50""", (u["id"],) if mine_only else ())  # nosec B608  # fixed SQL fragment
    contracts = db.q("SELECT id, title, source_city, destination_city, cargo, game, deadline_h FROM contracts "
                     "WHERE status IN ('open','assigned') AND crew_id IS NULL AND link_by='' AND game=? ORDER BY deadline_h IS NULL, deadline_h LIMIT 100", (game,))
    for c in contracts:       # what picking it fills into the leg (the server takes the same values from the contract)
        c["deadline_h"] = "%g" % c["deadline_h"] if c["deadline_h"] else ""
    return render_template("trips.html", trips=trips, preview=preview, form=form, game=game, max_legs=MAX_LEGS,
                           can_plan=not mine_only, drivers=users_list(), contracts=contracts, on=on())


@bp.route("/trips/<int:tid>")
@login_required
def detail(tid):
    t = db.one("""SELECT t.*, u.display_name driver, u.color FROM trips t LEFT JOIN users u ON u.id=t.driver_id
                  WHERE t.id=?""", (tid,))
    if not t:
        abort(404)
    if not _can_plan() and t["driver_id"] != user()["id"]:
        abort(403)
    legs = legs_of(tid)
    p = plan(t["game"], t["start_city"], legs, t["driver_id"])
    for lg, pl in zip(legs, p["legs"]):
        lg.update({k: pl[k] for k in ("deadhead", "loaded", "eta_h", "breaks", "rests", "late", "spare_h")})
    from .pages import users_list
    return render_template("trip.html", t=t, legs=legs, p=p, can_plan=_can_plan(), drivers=users_list())


@bp.route("/trips/<int:tid>/<action>", methods=["POST"])
@login_required(role="dispatcher")
def action(tid, action):
    t = db.one("SELECT * FROM trips WHERE id=?", (tid,))
    if not t:
        abort(404)
    if action == "assign":
        driver = _driver_id(request.form.get("driver"))
        db.update("trips", tid, driver_id=driver)
        if driver:
            _tell_driver(tid)
        flash("Driver changed." if driver else "The trip has no driver now.", "success")
    elif action == "cancel":
        if t["status"] in ("done", "cancelled"):
            flash("That trip is already over.", "error")
        else:
            db.update("trips", tid, status="cancelled", finished_at=time.time())
            flash("Trip cancelled.", "success")
    elif action == "delete":
        db.ex("DELETE FROM trip_legs WHERE trip_id=?", (tid,))
        db.ex("DELETE FROM trips WHERE id=?", (tid,))
        db.audit(user()["id"], "trip", f"deleted trip #{tid}")
        flash("Trip deleted.", "success")
        return redirect(url_for("trips.page"))
    else:
        abort(404)
    db.audit(user()["id"], "trip", f"{action} trip #{tid}")
    return redirect(url_for("trips.detail", tid=tid))
