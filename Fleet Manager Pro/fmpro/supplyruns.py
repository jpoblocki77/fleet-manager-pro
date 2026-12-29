"""Supply runs: cargo from one city's storage to another's of the company's own, with loads that post themselves.

* A run takes one cargo from a city where the company keeps it (a farm's yard, a rented unit) to another one in the same
  game: a mill's yard, or any storage of that kind. In one city nothing has to be hauled (industries.py).
* As soon as there's a full trailer of it, and the other end wants it, a load is posted in Dispatch, for a member, a crew
  driver or everyone. No more than so many (loads) wait or roll at once.
* A factory wants it while it has less than its yard is meant to hold (yard_days); other storage as long as there's room.
* The load is an ordinary order of the Cargo Market (cargomarket.move, cargo_orders.run_id): it keeps its room at both
  ends, its cost and its age. A load called off in Dispatch holds the run up until a manager posts it again or puts it back.
* Stopped or removed, the loads nobody drives yet go back into storage.
"""
import logging
import time

from flask import Blueprint, abort, flash, redirect, request, url_for

from . import bank, cargomarket as cm, db, industries
from .auth import login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("supplyruns", __name__)

MOST, MOST_AT_ONCE = 12, 5
SCHEMA = """
CREATE TABLE IF NOT EXISTS supply_runs (
    id INTEGER PRIMARY KEY, good TEXT NOT NULL, game TEXT NOT NULL, from_id TEXT NOT NULL, from_city TEXT NOT NULL, to_id TEXT NOT NULL, to_city TEXT NOT NULL,
    loads INTEGER NOT NULL DEFAULT 1, driver TEXT NOT NULL DEFAULT '', off INTEGER NOT NULL DEFAULT 0, trips INTEGER NOT NULL DEFAULT 0, moved REAL NOT NULL DEFAULT 0,
    user_id INTEGER, created_at REAL NOT NULL);
"""
_busy = False                            # giving a load to the crew can lead back to cargomarket.process()


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def _at(game, city_id):
    return db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (game, city_id))


def _stock(place, good):
    return round(sum(r["tons"] for r in industries._have(db.conn(), place, good)), 6)


def _free(at, kind):
    return round(cm.room(at, kind) - cm.used(kind, at["id"]) - cm.coming(kind, at["id"]), 6)


def users(at, good):
    """The company's factories in a place that work this cargo up: [(site, tons a game day)]."""
    out = []
    for x in db.q("SELECT * FROM industry_sites WHERE game=? AND city_id=? ORDER BY id", (at["game"], at["city_id"])):
        day = industries.needs(x["kind"], x["good"], x["size"]).get(good) if x["kind"] in industries.SITES else None
        if day:
            out.append((x, day))
    return out


def _out(run):
    return db.q("SELECT * FROM cargo_orders WHERE run_id=? ORDER BY id", (run["id"],))


def _next(run):
    """(tons of the next load, from, to, why there's none now). why: gone, held, busy, enough, room, cargo, or ""."""
    kind, src, dst = cm.GOODS[run["good"]]["kind"], _at(run["game"], run["from_id"]), _at(run["game"], run["to_id"])
    if not src or not dst or not cm.room(src, kind) or not cm.room(dst, kind):
        return 0, src, dst, "gone"
    out = _out(run)
    if any(o["paused"] for o in out):
        return 0, src, dst, "held"
    if len(out) >= run["loads"]:
        return 0, src, dst, "busy"
    # a full trailer, or all that fits where one is more than the yard holds
    n = min(cm.trailer_tons(run["good"], run["game"]), cm.room(src, kind), cm.room(dst, kind))
    day = sum(d * industries.yard_days(x["store"]) for x, d in users(dst, run["good"]))
    way = db.val("SELECT SUM(tons) FROM cargo_orders WHERE place=? AND good=? AND sale=0", (dst["id"], run["good"]), 0) or 0
    if day and _stock(dst["id"], run["good"]) + way >= day - cm.CRUMB:
        return 0, src, dst, "enough"
    if _free(dst, kind) < n - cm.CRUMB:
        return 0, src, dst, "room"
    if _stock(src["id"], run["good"]) < n - cm.CRUMB:
        return 0, src, dst, "cargo"
    return n, src, dst, ""


def process():
    """Post the loads that are due. Called by cargomarket.process(), which holds the lock."""
    global _busy
    if _busy or not industries.enabled():
        return
    _busy = True
    try:
        from . import supplydeals
        supplydeals.post()
        for run in db.q("SELECT * FROM supply_runs WHERE off=0 ORDER BY id"):
            for _ in range(run["loads"]):
                n, src, dst, why = _next(run)
                if why:
                    break
                oid = cm.move(run["user_id"], src, dst, run["good"], n, run["id"])
                _give(run, oid)
    finally:
        _busy = False


def _give(run, oid, what="supply run"):
    """Give a new load to the driver of the run (or of the deal: supplydeals.py). When they can't take it, it stays open to everyone."""
    from . import contracts, crewloads
    who = run["driver"]
    if not who:
        return
    who = who if crewloads.picked(who) else int(who)
    for x in cm._order_loads(oid):
        no = contracts.refusal(who, run["game"])
        ok, text = (False, no) if no else contracts.assign(x["contract_id"], who, run["user_id"])
        if not ok:
            log.info("%s #%s: load #%s stays open: %s", what, run["id"], x["contract_id"], text)


# ------------------------------------------------------------------------------------------------ setting them up
def choices(here):
    """What could be hauled from where to where: [{value, good, icon, name, src, dst, uses}], factories that need it first."""
    out, had = [], {(r["good"], r["game"], r["from_id"], r["to_id"]) for r in db.q("SELECT * FROM supply_runs")}
    sites = db.q("SELECT * FROM industry_sites")
    for src in here:
        goods = {x["good"] for x in sites if (x["game"], x["city_id"]) == (src["game"], src["city_id"])}
        goods |= {r["good"] for r in db.q("SELECT DISTINCT good FROM cargo_lots WHERE place=?", (src["id"],))}
        for good in (g for g in cm.GOODS if g in goods):
            g = cm.GOODS[good]
            for dst in here:
                if dst["game"] == src["game"] and dst["id"] != src["id"] and cm.room(dst, g["kind"]) and (good, src["game"], src["city_id"], dst["city_id"]) not in had:
                    uses = [industries.SITES[x["kind"]]["name"].lower() for x, _ in users(dst, good)]
                    out.append({"value": f"{good}:{src['game']}:{src['city_id']}:{dst['city_id']}", "icon": g["icon"], "name": g["name"], "src": src["city"], "dst": dst["city"], "uses": " and ".join(uses)})
    return sorted(out, key=lambda x: not x["uses"])


def add(uid, value, loads=1, driver=""):
    """Returns (ok, message)."""
    from . import contracts, crewloads
    if not industries.enabled():
        return False, "Industries is turned off in this company."
    if not 1 <= loads <= MOST_AT_ONCE:
        return False, f"Pick 1 to {MOST_AT_ONCE} loads at once."
    with bank.lock:
        cm.process()
        pick = next((x for x in choices(cm.places()) if x["value"] == value), None)
        if not pick:
            return False, "Pick what to haul from the list."
        if db.val("SELECT COUNT(*) FROM supply_runs", (), 0) >= MOST:
            return False, f"{MOST} supply runs is the most."
        good, game, src, dst = value.split(":")
        if crewloads.picked(driver):
            no = contracts.refusal(driver, game)
            if no:
                return False, no
        db.insert("supply_runs", good=good, game=game, from_id=src, from_city=pick["src"], to_id=dst, to_city=pick["dst"], loads=loads, driver=str(driver or ""), user_id=uid, created_at=time.time())
        db.audit(uid, "supply run", f"{pick['name'].lower()}, {pick['src']} to {pick['dst']}")
        cm.process()
    return True, f"The supply run is set up: {pick['name'].lower()} from {pick['src']} to {pick['dst']}. Its loads post themselves in Dispatch."


def _call_off(run):
    """The loads nobody drives yet go back into storage. Returns how many are still on the road."""
    return _put_all_back(_out(run))


def _put_all_back(orders):
    left = 0
    for o in orders:
        if any(x["moving"] is not None for x in cm._order_loads(o["id"])):
            left += 1
        else:
            cm._put_back(o)
    return left


def change(uid, rid, what):
    """what: "stop", "start" or "remove". Returns (ok, message)."""
    with bank.lock:
        cm.process()
        run = db.one("SELECT * FROM supply_runs WHERE id=?", (rid,))
        if not run:
            return False, "That supply run isn't there any more."
        name, left = f"{cm.GOODS[run['good']]['name'].lower()} from {run['from_city']} to {run['to_city']}", 0
        if what == "start":
            db.update("supply_runs", rid, off=0)
        else:
            left = _call_off(run)
            if what == "remove":
                db.ex("DELETE FROM supply_runs WHERE id=?", (rid,))       # a load on the road still gets there
            else:
                db.update("supply_runs", rid, off=1)
        db.audit(uid, "supply run", f"{name}: {what}")
        cm.process()
    done = {"start": "runs again", "stop": "is stopped", "remove": "is removed"}[what]
    return True, f"The supply run for {name} {done}." + (f" {left} load{' is' if left == 1 else 's are'} still on the road and will be delivered." if left else "")


# ------------------------------------------------------------------------------------------------ page
def _km(game, a, b):
    from . import cargoroutes
    try:
        return cargoroutes._table(game).km(a, b)[0]
    except Exception:  # noqa: BLE001  # a city the map doesn't know: no distance then
        return None


def _who(driver):
    """The name of a run's or a deal's driver, None when its loads are open to everyone."""
    from . import crewloads
    crew = crewloads.picked(driver)
    return (db.val("SELECT name FROM crew WHERE id=? AND left_at IS NULL", (crew,)) if crew else db.val("SELECT display_name FROM users WHERE id=? AND status!='removed'", (int(driver),))) if driver else None


def rows():
    """The runs for the Industries page, each with what it's doing now."""
    out = []
    for run in db.q("SELECT * FROM supply_runs ORDER BY id"):
        g = cm.GOODS[run["good"]]
        n, src, dst, why = _next(run)
        loads = [x for o in _out(run) for x in cm._order_loads(o["id"])]
        out.append(dict(run, g=g, why=why, orders=loads, km=_km(run["game"], run["from_id"], run["to_id"]), who=_who(run["driver"]), have=_stock(src["id"], run["good"]) if src else 0, full=min(cm.trailer_tons(run["good"], run["game"]), cm.room(src, g["kind"]) or 1e9) if src else 0))
    return out


@bp.route("/industries/runs/add", methods=["POST"])
@login_required(role="admin")
def add_view():
    from . import cargoroutes
    loads = request.form.get("loads", "1")
    if not (loads.isdecimal() and len(loads) < 3):
        abort(400)
    return _done(*add(user()["id"], request.form.get("route", ""), int(loads), cargoroutes._driver() or ""))


@bp.route("/industries/runs/<any(stop, start, remove):what>", methods=["POST"])
@login_required(role="admin")
def change_view(what):
    v = request.form.get("run", "")
    return _done(*change(user()["id"], int(v) if v.isdecimal() and len(v) < 13 else abort(400), what))


def _done(ok, text):
    flash(text, "success" if ok else "error")
    return redirect(url_for("industries.page") + "#ind-runs")
