"""What the crew (crew.py) does while a big world event lasts (worldevents.py). A dispatcher picks it on the event's card:

* avoid: they look for no loads into the area. Someone whose home is in it stays parked until the worst is over; a driver who
  is in there may still drive out. A contract a dispatcher gives them goes there all the same.
* carry on (the usual): they drive as always. A load into or out of the area earns what the event adds for everybody, but more
  goes wrong (RISK).
* triple pay: they look for loads in the area on purpose, for TRIPLE times the pay. RISK more goes wrong, it costs twice as much,
  and the truck wears twice as fast. A port on strike has nothing to pay it for.

It counts from the next load on. In the recovery they drive as usual, for what the event still adds. The crew drives in real
time, so what goes on is read when a load begins; it keeps its pay when the event ends on the way."""
from . import bank, db

CHOICES = ("avoid", "carry", "triple")
RISK = {"avoid": 1.5, "carry": 1.5, "triple": 3.0}        # times as much trouble on a load in the area
TRIPLE = 3
THERE = .6                                                 # how often a driver on triple pay looks in the area first
WHY = {"hurricane": "the hurricane", "flood": "the flood", "strike": "the strike", "fuel": "the fuel shortage", "cold": "the cold snap", "wildfire": "the wildfires",
       "tornado": "the tornadoes", "earthquake": "the earthquake", "blizzard": "the blizzard", "landslide": "the landslides", "volcano": "the eruption"}


def init():
    c = db.conn()
    for table, col, kind in (("world_events", "crew", "TEXT NOT NULL DEFAULT 'carry'"), ("crew_trips", "event_id", "INTEGER"), ("crew_trips", "event_x", "REAL NOT NULL DEFAULT 1")):
        if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    c.commit()


def options(e):
    """The choices for an event; none for a small one."""
    return () if not e["big"] or e["stage"] not in ("warning", "on") else CHOICES[:2] if e["kind"] == "strike" else CHOICES


def choice(e):
    return e["crew"] if e["crew"] in options(dict(e, stage="on")) else "carry"


def pick(eid, what, uid):
    """Set what the crew does. Returns (ok, message)."""
    from . import worldevents as we
    with bank.lock:
        e = we._get(eid)
        if not e or not we.on() or not options(e):
            return False, "That event has ended."
        if what not in options(e):
            return False, "Pick one of the choices."
        db.update("world_events", eid, crew=what)
    db.audit(uid, "event crew", f"#{eid}: {what}")
    return True, {"avoid": "The crew stays out of the area. A load that's already on the road is still brought in.", "carry": "The crew drives as usual.",
                  "triple": "The crew looks for loads in the area, for triple pay. More can go wrong, so keep an eye on them."}[what]


# ------------------------------------------------------------------------------------------------ finding a load
def events(game):
    """The events that touch the crew now: [(event, the ids of its cities, what they do: "" once it's only the recovery)]."""
    from . import worldevents as we
    out, regions = [], None
    for e in we._going():
        if e["game"] != game or e["stage"] not in ("on", "recovery"):
            continue
        if e["city_id"]:
            ids = {e["city_id"]}
        else:
            regions = we._by_region(game) if regions is None else regions
            ids = {c["city_id"] for r in we.json.loads(e["places"]) for c in regions.get(r, [])}
        out.append((e, ids, choice(e) if e["big"] and e["stage"] == "on" else ""))
    return out


def shun(rows):
    """The cities to stay out of."""
    return set().union(*(ids for _e, ids, what in rows if what == "avoid"))


def want(rows):
    """The cities where loads pay triple."""
    return set().union(*(ids for _e, ids, what in rows if what == "triple"))


def parked(d, home, rows):
    """Whether a driver has to wait: their home, where the next load would start or end, is in an area to avoid."""
    return home in shun(rows)


def on_load(load, src, dst, rows):
    """Put what an event does on a load that's about to begin. Returns (how many times the trouble, how many times its cost, what to blame)."""
    from . import worldevents as we
    best = None
    for e, ids, what in rows:
        if src not in ids and dst not in ids:
            continue
        if what == "triple" and not load["pay"]:           # the company's own cargo pays no freight
            what = "carry"
        in_, out = we._pays(e, e["stage"])
        x = TRIPLE if what == "triple" else 1 + max(in_ if dst in ids else 0, out if src in ids else 0)
        if not best or (bool(what), x) > (bool(best[2]), best[1]):
            best = e, x, what
    if not best:
        return 1.0, 1, ""
    e, x, what = best
    load.update(event_id=e["id"], event_x=round(x, 3), pay=float(round(load["pay"] * x, -1)))
    if what == "triple":
        load["wear"] = round(load["wear"] * 2, 4)
    return RISK.get(what, 1.0), 2 if what == "triple" else 1, WHY.get(e["kind"], "") if what else ""


# ------------------------------------------------------------------------------------------------ for the pages
def of(e):
    """For an event's card and the Crew page: {options, what, loads, plus, moving}, or None when there's nothing to say."""
    if not e["big"] or not db.val("SELECT 1 FROM crew WHERE left_at IS NULL LIMIT 1") and not db.val("SELECT 1 FROM crew_trips WHERE event_id=? LIMIT 1", (e["id"],)):
        return None
    r = db.one("""SELECT COALESCE(SUM(status='delivered'), 0) loads, COALESCE(SUM(status='going'), 0) moving, COALESCE(SUM(CASE WHEN status='delivered' THEN pay*(1-1/event_x) END), 0) plus,
                  COALESCE(SUM(happened), 0) trouble FROM crew_trips WHERE event_id=?""", (e["id"],))
    can = options(e) if db.setting("crew_on") == "1" else ()
    return dict(r, options=can, what=choice(e)) if can or r["loads"] or r["moving"] else None


def on_trip(t):
    """What the Crew page shows on a load that an event touches: {icon, name, x, pct}, or None."""
    from . import worldevents as we
    e = we._get(t["event_id"]) if t and t["event_id"] else None
    return {"icon": we.KINDS[e["kind"]]["icon"], "name": we.KINDS[e["kind"]]["name"], "triple": t["event_x"] >= TRIPLE, "pct": round((t["event_x"] - 1) * 100)} if e else None
