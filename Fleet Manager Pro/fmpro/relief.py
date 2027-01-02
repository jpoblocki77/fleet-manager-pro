"""Relief loads: what a World Event (worldevents.py) needs hauled, as a drive with a goal (step 3).

* When a disaster or a fuel shortage starts, its area needs supplies. A port that opens again after a
  strike needs its cargo taken away. Each gets one drive: so many loads (GOAL) before things are back to normal.
* The loads are ordinary contracts in Dispatch, AT_ONCE of them waiting at a time, open to members, the crew and linked companies.
  The extra (EXTRA of what the load is worth) is the contract's bonus, so it's paid and kept on a linked save like any other,
  on top of the event's own pay.
* Reaching the goal pays a bonus once ("relief bonus"), raises the delivery reputation and gives everyone who hauled for it XP.
  Running out of time costs nothing: what was hauled stays paid, and the loads nobody drives are taken back.
* An event shared with linked companies has one goal for all of them (jointevents.py): joint is 1, and others is what they brought. Each
  posts and hauls its own loads. Reaching it pays everyone who brought at least one, also when their own time was up (missed) by then.
* A manager can stop a drive and start it again. A load that's cancelled goes back on the list and is posted again, as with projects.
"""
import json
import logging
import random
import time

from . import bank, bigprojects as bp, cargomarket as cm, db, gametime

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS relief (
    event_id INTEGER PRIMARY KEY, goal INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0, bonus REAL NOT NULL, status TEXT NOT NULL DEFAULT 'going',
    stopped INTEGER NOT NULL DEFAULT 0, ends_min REAL NOT NULL, created_at REAL NOT NULL, ended_at REAL);
CREATE TABLE IF NOT EXISTS relief_loads (
    contract_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, need TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, user_id INTEGER, hauler TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS relief_loads_e ON relief_loads(event_id);
"""
# what's needed -> the game's cargo. Only the ones a game has; which companies ship and take them in: tools/build_projects.py
CARGO = {
    "food": {"ats": "food", "ets2": "packag_food"}, "water": {"ats": "beverages", "ets2": "bottle_water"}, "medical": {"ets2": "med_equip"},
    "clothes": {"ats": "clothes", "ets2": "clothes"}, "power": bp.CARGO["power"], "lumber": bp.CARGO["lumber"], "roof": bp.CARGO["roof"], "sand": bp.CARGO["sand"],
    "pumps": {"ets2": "pumps"}, "diesel": {"ats": "diesel", "ets2": "diesel"}, "petrol": {"ats": "petrol", "ets2": "petrol"}, "propane": {"ats": "propane", "ets2": "propane"},
    "electronics": {"ats": "electro_comp", "ets2": "electronics"}, "tires": {"ats": "tyres", "ets2": "tyres"}, "furniture": {"ats": "furniture", "ets2": "furniture"},
    "timber": {"ats": "lumber_p", "ets2": "lumber_p"},
}
# event -> what it needs. A strike's loads go out of the port once it's open again; the others go into the area
NEEDS = {
    "hurricane": ("water", "food", "power", "medical", "lumber", "clothes", "roof"), "flood": ("sand", "water", "food", "pumps", "clothes", "medical", "power"),
    "wildfire": ("water", "food", "clothes", "medical", "power"), "cold": ("propane", "food", "diesel", "clothes"), "fuel": ("diesel", "petrol"),
    "tornado": ("lumber", "water", "food", "roof", "power", "clothes", "medical"), "earthquake": ("water", "food", "medical", "power", "clothes", "lumber", "pumps"),
    "blizzard": ("propane", "food", "diesel", "sand", "clothes"), "landslide": ("food", "water", "diesel", "medical", "power"), "volcano": ("water", "food", "medical", "clothes", "power"),
    "strike": ("electronics", "tires", "furniture", "food", "clothes", "timber", "water"),
}
OUT = ("strike",)
GOAL = {1: 3, 2: 5, 3: 8}                                  # loads, by how strong the event is
GOAL_OUT = {1: 2, 2: 3, 3: 5}                              # a port has only the recovery for it
AT_ONCE = 3
NEAR = (250, 1600)                                         # km a load should run
EXTRA, LEAST = .5, 150                                     # of what a load is worth by itself, and the least
BONUS_KM, BONUS = 800, .3                                  # the goal's bonus: this share of its loads' worth, each taken as this far
REP, XP = 3, 200                                           # delivery reputation for the company, XP for everyone who hauled
SHORT = 1.0                                                # game days left an event needs for a drive to begin


def init():
    db.conn().executescript(SCHEMA)
    have = {r[1] for r in db.conn().execute("PRAGMA table_info(relief)")}
    for col in ("joint", "others"):                        # joint: 1 one goal with linked companies, 0 ours, -1 ours for good
        if col not in have:
            db.conn().execute(f"ALTER TABLE relief ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    db.conn().commit()


def on():
    from . import worldevents
    return worldevents.on() and db.setting("world_relief_on", "1") == "1"


def base(e):
    """The goal a company has for an event by itself, 0 when it needs no relief."""
    return (GOAL_OUT if e["kind"] in OUT else GOAL).get(e["strength"], 0) if e["kind"] in NEEDS else 0


def _get(eid):
    return db.one("SELECT r.*, e.kind, e.game, e.places, e.city_id, e.stage, e.strength, e.over_min, e.uuid, e.link_src, e.link_goal, r.done + r.others total FROM relief r JOIN world_events e ON e.id=r.event_id WHERE r.event_id=?", (eid,))


def name(r):
    """ "Hurricane in Texas", in English."""
    from . import worldevents
    return f"{worldevents.KINDS[r['kind']]['name']} in {worldevents.area(r)}"


def _tell(text, kind, everyone=False, link="/world-events", game=None):
    from .auth import follows
    cond, args = follows(game) if game else ("", ())
    for r in db.q("SELECT id FROM users WHERE status='active'" + ("" if everyone else " AND role IN ('owner','admin','dispatcher')") + cond, args):        # nosec B608  # fixed fragments
        db.notify(r["id"], text, link, kind)


# ------------------------------------------------------------------------------------------------ the loads
def _area(r):
    """The ids of the cities in the event's area."""
    from . import worldevents
    if r["city_id"]:
        return {r["city_id"]}
    regions = worldevents._by_region(r["game"])
    return {c["city_id"] for p in json.loads(r["places"]) for c in regions.get(p, [])}


def _route(r, cargo, area, cities, at, rng):
    """((from city, company), (to city, company), km) for a load of a cargo into the area (out of it for a port), or None."""
    ships, takes = set(cargo["out"]), set(cargo["in"])
    inside = [c for c in area if c in cities and at.get(c, set()) & (ships if r["kind"] in OUT else takes)]
    outside = [c for c in cities if c not in area and at.get(c, set()) & (takes if r["kind"] in OUT else ships)]
    rng.shuffle(inside), rng.shuffle(outside)
    best = None
    for a in inside[:4]:
        for b in outside[:40]:
            src, dst = (a, b) if r["kind"] in OUT else (b, a)
            km = bp._km(r["game"], src, dst)
            if not km:
                continue
            off = max(NEAR[0] - km, km - NEAR[1], 0)
            if best is None or off < best[0]:
                best = (off, src, dst, km)
            if not off:
                break
        if best and not best[0]:
            break
    if not best:
        return None
    _off, src, dst, km = best
    return (src, rng.choice(sorted(at[src] & ships))), (dst, rng.choice(sorted(at[dst] & takes))), km


def _post_load(r, rng):
    """One more load in Dispatch: the supplies there were fewest of so far. False when no road leads there."""
    from . import tenders, worldevents
    made, titles = cm._lists().get("projects", {}).get(r["game"]) or {}, {c["id"]: c["name"] for c in cm._lists().get(r["game"], [])}
    cities, at, companies = bp._places(r["game"])
    had = {x["need"]: x["n"] for x in db.q("SELECT need, COUNT(*) n FROM relief_loads WHERE event_id=? GROUP BY need", (r["event_id"],))}
    area = _area(r)
    for need in sorted(NEEDS[r["kind"]], key=lambda n: (had.get(n, 0), NEEDS[r["kind"]].index(n))):
        cargo = CARGO[need].get(r["game"])
        way = _route(r, made[cargo], area, cities, at, rng) if cargo in made else None
        if not way:
            continue
        (src, by), (dst, to), km = way
        bonus = max(LEAST, round(km * tenders.base_rate(r["game"]) * EXTRA, -1))
        c = db.conn()
        with c:
            k = c.execute("INSERT INTO contracts(title, game, source_city, source_city_id, source_company, destination_city, destination_city_id, destination_company, cargo, cargo_id, bonus, priority, notes, created_at) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,'high','',?)",
                          (f"Relief: {worldevents.KINDS[r['kind']]['name']}", r["game"], cities[src]["city"], src, companies.get(by, by), cities[dst]["city"], dst, companies.get(to, to),
                           titles.get(cargo, cargo), cargo, bonus, time.time())).lastrowid
            c.execute("INSERT INTO relief_loads(contract_id, event_id, need) VALUES (?,?,?)", (k, r["event_id"], need))
        return True
    return False


def _loads(eid):
    return bp.waiting("relief_loads l", "l.event_id=? AND l.done=0", (eid,))


def _call_off(eid):
    for x in _loads(eid):
        if x["now"] in ("waiting", "claimed") and not (x["link_by"] and x["now"] == "claimed"):
            bp._drop(x)


# ------------------------------------------------------------------------------------------------ the drive
def _begin(minute):
    """A drive for every event that needs one now and has none."""
    from . import jointevents, tenders
    for e in db.q("SELECT * FROM world_events WHERE stage IN ('on','recovery') AND strength>0 AND id NOT IN (SELECT event_id FROM relief)"):
        if e["kind"] not in NEEDS or (e["kind"] in OUT and e["stage"] == "on") or e["over_min"] - minute < SHORT * gametime.DAY:
            continue
        goal, x = base(e), jointevents.shared(e)
        late = bool(x and x["goal"] and x["others"] >= x["goal"])          # the others are done already
        db.insert("relief", event_id=e["id"], goal=goal, joint=-1 if late else 0, bonus=max(500, round(goal * BONUS_KM * tenders.base_rate(e["game"]) * BONUS, -2)), ends_min=e["over_min"], created_at=time.time())
        _tally(e["id"])
        r = _get(e["id"])
        if not _post_load(r, random):                      # no company there takes any of it: no drive
            db.ex("UPDATE relief SET status='none' WHERE event_id=?", (e["id"],))
            continue
        _tell(f"🚨 Relief loads needed: {name(r)}. You and your linked companies need {r['goal']} loads together, and yours are in Dispatch." if r["joint"] == 1 else
              f"🚨 Relief loads needed: {name(r)}. {goal} loads are wanted, and they're in Dispatch.", "warning", everyone=True, link="/dispatch", game=r["game"])


def _count(r):
    """Add up what was brought since the last look."""
    from . import economy
    c = db.conn()
    for x in _loads(r["event_id"]):
        if x["now"] != "done":
            continue
        uid = db.val("SELECT user_id FROM jobs WHERE id=?", (x["job_id"],)) if x["job_id"] else None
        who = (x["link_taken"] or "") if x["link_by"] else db.val("SELECT display_name FROM users WHERE id=?", (uid,), "") if uid else x["who"] or ""
        with c:
            if not c.execute("UPDATE relief_loads SET done=1, user_id=?, hauler=? WHERE contract_id=? AND done=0", (uid, who, x["contract_id"])).rowcount:
                continue
            c.execute("UPDATE relief SET done=done+1 WHERE event_id=?", (r["event_id"],))
        if uid:
            economy.check_achievements(uid)


def _tally(eid):
    """What the linked companies brought, and the goal with them. Back to our own once the event isn't shared any more."""
    from . import jointevents
    r = _get(eid)
    if not r or r["joint"] < 0:
        return
    x = jointevents.shared(dict(r, id=eid))
    if x and x["goal"]:
        new = (1, x["goal"], x["others"])
    elif r["joint"]:
        new = (0, base(r), 0)
    else:
        return
    if new != (r["joint"], r["goal"], r["others"]):
        db.ex("UPDATE relief SET joint=?, goal=?, others=? WHERE event_id=?", (*new, eid))


def _finish(r):
    from . import companyrep, economy
    from .reports import money_txt
    if not bp._claim("UPDATE relief SET status='done', ended_at=? WHERE event_id=? AND status IN ('going','missed')", (time.time(), r["event_id"])):
        return
    if not r["done"]:                                      # the linked companies brought all of it
        db.ex("UPDATE relief SET bonus=0 WHERE event_id=?", (r["event_id"],))
        _call_off(r["event_id"])
        _tell(f"🚨 Relief goal reached: {name(r)}. Your linked companies brought all the loads, so there's no bonus for you.", "success", everyone=True, game=r["game"])
        return
    economy.post("relief bonus", r["bonus"], f"Relief goal reached: {name(r)}")
    rep = companyrep.adjust(r["game"], REP)
    for x in db.q("SELECT DISTINCT user_id FROM relief_loads WHERE event_id=? AND done=1 AND user_id IS NOT NULL", (r["event_id"],)):
        economy.add_xp(x["user_id"], XP, f"relief {r['event_id']}", key=f"relief {r['event_id']}")
    _call_off(r["event_id"])
    _tell(f"🚨 Relief goal reached: {name(r)}. It paid a bonus of {money_txt(r['bonus'])}{', and your delivery reputation went up' if rep else ''}. Thank you!", "success", everyone=True)
    economy.webhook("achievement", f"🚨 Relief goal reached: **{name(r)}**, {r['goal']} loads")


def process(rng=None):
    """From worldevents.process(), under its lock: start drives, count what came in, post what's still needed, and end them."""
    db.ex("DELETE FROM relief_loads WHERE contract_id NOT IN (SELECT id FROM contracts)")      # all data cleared: their numbers are used again
    minute, rng = cm.state()["minute"], rng or random.Random()  # nosec B311  # game randomness, not security
    if on():
        _begin(minute)
    for x in db.q("SELECT event_id FROM relief WHERE status='missed' AND joint=1 AND done>0"):       # the others may still get there
        _tally(x["event_id"])
        r = _get(x["event_id"])
        if r and r["joint"] == 1 and r["total"] >= r["goal"]:
            _finish(r)
    for x in db.q("SELECT event_id FROM relief WHERE status='going' ORDER BY event_id"):
        _work(x["event_id"], minute, rng)


def _work(eid, minute, rng):
    r = _get(eid)
    if not r:                                              # its event was deleted
        db.ex("UPDATE relief SET status='none' WHERE event_id=?", (eid,))
        return
    _count(r)
    _tally(eid)
    r = _get(eid)
    if r["total"] >= r["goal"]:
        _finish(r)
        return
    out = [x for x in _loads(eid) if x["now"] != "off"]
    if minute >= r["ends_min"] and on():
        if any(x["now"] in ("moving", "review") for x in out):          # what's on the road still counts
            for x in out:
                if x["now"] == "waiting":
                    bp._drop(x)
            return
        if bp._claim("UPDATE relief SET status='missed', ended_at=? WHERE event_id=? AND status='going'", (time.time(), eid)):
            _call_off(eid)
            _tell(f"The time for relief loads is over: {name(r)}. {r['total']} of {r['goal']} loads made it. You keep what they paid.", "info", game=r["game"])
        return
    spare = len(out) - (r["goal"] - r["total"])
    for x in sorted((x for x in out if x["now"] == "waiting"), key=lambda x: -x["contract_id"])[:max(0, spare)]:      # a cancelled one that was opened again
        bp._drop(x)
        out.remove(x)
    if r["stopped"] or not on() or minute >= r["ends_min"]:
        return
    for _ in range(min(AT_ONCE - sum(x["now"] == "waiting" for x in out), r["goal"] - r["total"] - len(out))):
        if not _post_load(r, rng):
            break


def stop(eid, yes, uid):
    """Take a drive's waiting loads out of Dispatch, or start it again. Returns (ok, message)."""
    with bank.lock:
        if not bp._claim("UPDATE relief SET stopped=? WHERE event_id=? AND status='going'", (int(yes), eid)):
            return False, "Those relief loads have ended."
        if yes:
            _call_off(eid)
        else:
            _work(eid, cm.state()["minute"], random)
    db.audit(uid, "relief loads", f"#{eid}: {'stopped' if yes else 'started again'}")
    return True, "Its relief loads are out of Dispatch. You can start them again any time before it's over." if yes else "Its relief loads are in Dispatch again."


# ------------------------------------------------------------------------------------------------ for the pages
def running(cid):
    """Whether a contract is a relief load that's still wanted, so cancelling it only puts it back on the list."""
    return bool(db.val("SELECT 1 FROM relief_loads l JOIN relief r ON r.event_id=l.event_id WHERE l.contract_id=? AND l.done=0 AND r.status='going' AND r.stopped=0", (cid,)))


def of(eid):
    """An event's drive for its card and the list of earlier ones, or None: goal, done, pct, bonus, status, stopped, out (loads in
    Dispatch and on the road), who: [(name, loads)]."""
    r = db.one("SELECT * FROM relief WHERE event_id=? AND status!='none'", (eid,))
    if not r:
        return None
    now = [x["now"] for x in _loads(eid)] if r["status"] == "going" else []
    total = r["done"] + r["others"]
    return dict(r, total=total, pct=min(100, round(total / r["goal"] * 100)), waiting=sum(n in ("waiting", "claimed") for n in now), moving=sum(n in ("moving", "review") for n in now),
                who=[(x["who"], x["n"]) for x in db.q("SELECT hauler who, COUNT(*) n FROM relief_loads WHERE event_id=? AND done=1 AND hauler!='' GROUP BY hauler ORDER BY n DESC, hauler", (eid,))])


def mark(rows):
    """Set relief on each contract that's a relief load: {icon, name, area, done, goal, status}. For the Dispatch page."""
    from . import worldevents
    at = {x["contract_id"]: x for x in db.q("SELECT l.contract_id, r.*, e.kind, e.places FROM relief_loads l JOIN relief r ON r.event_id=l.event_id JOIN world_events e ON e.id=l.event_id")}
    for c in rows:
        r = at.get(c["id"])
        k = worldevents.KINDS[r["kind"]] if r else None
        c["relief"] = {"icon": k["icon"], "name": k["name"], "area": worldevents.area(r), "done": r["done"] + r["others"], "goal": r["goal"], "status": r["status"]} if r else None


def leave_behind(c, src, contracts_off):
    """The company is bought by another one (buyout_merge.py): its events stay behind, so their loads aren't wanted any more."""
    for r in src.execute("SELECT contract_id FROM relief_loads WHERE done=0").fetchall():
        c.execute("UPDATE contracts SET status='cancelled' WHERE id=? AND status IN ('open','assigned') AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id=contracts.job_id AND j.status='in_progress')", (r[0] + contracts_off,))
