"""World Events: a hurricane, a port strike, a fuel shortage and more, in cities and regions the company's games have. Off until the
Owner turns it on (Settings, Economy).

* Everything runs on the Cargo Market's clock (cargomarket.state), which follows the Owner's in-game clock: with the game closed
  nothing happens.
* An event goes through a warning, the event itself and a recovery, then it's over (stage). The minutes for that are drawn when
  it's made. It's made at the moment it's told about, so nobody misses a warning because the clock jumped.
* Each game has at most one big event and one small one at a time. After one is over, it's quiet for a while (QUIET, by how often the
  Owner wants them). What's left of the quiet is worked out from the setting each time, so a change counts at once.
* Some warnings come out milder, or to nothing (MILDER). The forecast is what the page shows until the event starts.
* Hurricanes, tornadoes, blizzards, cold, fire and harvest keep to their months of the in-game calendar.
* What an event changes is in EFFECTS: pay of loads into or out of the area, diesel there, and cargo on the Cargo Market,
  everywhere and in the area's own cities. A weaker one changes less (SCALE), and CAP is the most for any of it. Pay is a line of
  its own on a load (event pay), going by what was going on when it was picked up or delivered, whichever is better, so a load
  never loses what it was taken for. Prices ease back during the recovery. On the Cargo Market they follow the market's days.
* A big one also needs relief loads (relief.py), changes how the crew drives (eventcrew.py) and costs the rivals at home there
  part of their trade (rivals.hit). Companies linked with a join code get the same events (jointevents.py). After one that breaks things (bigprojects.RUINS) a customer wants part of the area rebuilt (bigprojects.rebuild).
"""
import functools
import json
import logging
import math
import os
import random
import re
import threading
import time
import uuid

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import RES, bank, cargomarket as cm, db, gametime
from .auth import can, follows, game_scope, game_sql, login_required, user

bp = Blueprint("worldevents", __name__)
log = logging.getLogger("fmpro.worldevents")

SCHEMA = """
CREATE TABLE IF NOT EXISTS world_events (
    id INTEGER PRIMARY KEY, uuid TEXT NOT NULL, game TEXT NOT NULL, kind TEXT NOT NULL, big INTEGER NOT NULL, places TEXT NOT NULL,
    city_id TEXT NOT NULL DEFAULT '', forecast INTEGER NOT NULL, strength INTEGER NOT NULL, stage TEXT NOT NULL DEFAULT 'warning',
    said_min REAL NOT NULL, start_min REAL NOT NULL, end_min REAL NOT NULL, over_min REAL NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS world_events_live ON world_events(game, stage);
CREATE TABLE IF NOT EXISTS event_pay (
    job_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, pct REAL NOT NULL, amount REAL NOT NULL, created_at REAL NOT NULL);
"""
# added in step 2: when each stage began in real time, for loads that were under way
COLUMNS = ("on_at", "recovery_at", "over_at")
# places: the regions it hits, as JSON, the first one the worst; for an event in one city (city_id), that city's name and its region
STAGES = ("warning", "on", "recovery", "over")            # and "calm": a warning that came to nothing
LIVE = STAGES[:3]
WARN, ON, AFTER = (1, 2), (3, 7), (2, 3)                  # game days
QUIET = {"rare": ((10, 18), (15, 25)), "normal": ((2, 5), (6, 12)), "often": ((.5, 2), (2, 5))}      # game days between big ones, and small ones
STRENGTHS = {1: "Small", 2: "Strong", 3: "Severe"}
MILDER = .25                                              # how often a warning was too dark
PAST = 20
DAY = gametime.DAY
FAR = {"ats": 60_000, "ets2": 60_000}                     # game metres: regions further apart than this aren't hit together
SPREAD = (9_000, 26_000)                                  # the least and most an area's circle on the map measures
SAME = {"Czechia": "Czech Republic"}                      # the map's name -> the cities'
PORT = re.compile(r"(^|_)port(_|$)")                      # a port's company id: port_la, oak_port, cont_port_fr; not aport_den
PLANT = re.compile(r"(car|trk|trl|met|con|gen|el|bus|air)_pln|_sml$|_fac$|trainfoundry|^(skoda|krone|feldbinder|kathode)")

SOUTH = ("Texas", "Louisiana", "Mississippi", "Alabama", "Florida", "Georgia", "South Carolina", "North Carolina")
# kind: big or small, icon, name, months, regions that can have it (None: any), "area", "port" or "plant", what's said at each
# stage ({0}: where), and what to do about it (the first tip is only for before it starts)
KINDS = {
    "hurricane": {"big": 1, "icon": "🌀", "name": "Hurricane", "months": (6, 7, 8, 9, 10, 11), "where": "area", "regions": {"ats": SOUTH},
        "warning": "A hurricane is heading for {0}. It should make landfall in a day or two.", "on": "The hurricane has reached {0}.",
        "recovery": "The hurricane has passed. Cleaning up has begun in {0}.", "over": "Life is back to normal in {0} after the hurricane.",
        "calm": "The hurricane turned away. {0} got off lightly.", "tips": ("Bring trucks home or send them inland before it arrives.", "Plan routes around the area.")},
    "flood": {"big": 1, "icon": "🌊", "name": "Flood", "months": None, "where": "area", "regions": {
            "ats": ("Missouri", "Illinois", "Iowa", "Arkansas", "Louisiana", "Nebraska", "Washington", "Oregon"),
            "ets2": ("Germany", "Poland", "Czech Republic", "Austria", "Hungary", "Romania", "France", "Italy", "United Kingdom", "Netherlands", "Belgium", "Slovakia")},
        "warning": "Rivers are rising in {0}. A flood is expected in a day or two.", "on": "Rivers have burst their banks in {0}.",
        "recovery": "The water is going down in {0}.", "over": "The flood in {0} is over.",
        "calm": "The rivers in {0} stayed within their banks. There was no flood.", "tips": ("Bring trucks home or send them to higher ground before it arrives.", "Plan routes around the area.")},
    "strike": {"big": 1, "icon": "✊", "name": "Port strike", "months": None, "where": "port", "regions": {},
        "warning": "Dockworkers in {0} are threatening to strike in a day or two.", "on": "Dockworkers in {0} are on strike. The port is shut.",
        "recovery": "The strike in {0} is over. The port is working through a mountain of cargo.", "over": "The port in {0} is running normally again.",
        "calm": "The dockworkers in {0} reached a deal. There is no strike.", "tips": ("Pick up what you need from the port before the strike starts.", "Keep a truck near the port for when it opens again.")},
    "fuel": {"big": 1, "icon": "⛽", "name": "Fuel shortage", "months": None, "where": "area", "regions": {},
        "warning": "Fuel is running low in {0}. Stations may be short of it in a day or two.", "on": "Fuel is short in {0}.",
        "recovery": "Fuel trucks are getting through to {0} again.", "over": "Stations in {0} are full again.",
        "calm": "The fuel deliveries made it to {0} in time. There is no shortage.", "tips": ("Fill up before you drive in.", "Fuel in your own tanks is worth holding on to.")},
    "cold": {"big": 1, "icon": "🥶", "name": "Cold snap", "months": (11, 12, 1, 2, 3), "where": "area", "regions": {
            "ats": ("Montana", "Wyoming", "South Dakota", "North Dakota", "Iowa", "Nebraska", "Illinois", "Idaho", "Colorado", "Minnesota", "Wisconsin", "Michigan"),
            "ets2": ("Sweden", "Norway", "Finland", "Estonia", "Latvia", "Lithuania", "Poland", "Russia", "Denmark")},
        "warning": "Freezing air is on its way to {0}. It should arrive in a day or two.", "on": "{0} is frozen solid.",
        "recovery": "It's thawing in {0}.", "over": "The cold snap in {0} is over.",
        "calm": "The cold passed by {0}. It stayed mild.", "tips": ("People will want food and heating fuel. Stock up while it's cheap.", "Fill up before you drive in.")},
    "wildfire": {"big": 1, "icon": "🔥", "name": "Wildfire", "months": (5, 6, 7, 8, 9, 10), "where": "area", "regions": {
            "ats": ("California", "Oregon", "Washington", "Nevada", "Arizona", "New Mexico", "Idaho", "Montana", "Utah", "Colorado"),
            "ets2": ("Spain", "Portugal", "Italy", "France", "Bulgaria", "Turkey", "Greece", "Croatia")},
        "warning": "It's bone dry in {0}. Fire crews are on alert.", "on": "Wildfires are burning in {0}.",
        "recovery": "The fires in {0} are under control.", "over": "The last fires in {0} are out.",
        "calm": "Rain came to {0} just in time. No fires broke out.", "tips": ("Bring trucks home or send them elsewhere before the fires spread.", "Plan routes around the area.")},
    "tornado": {"big": 1, "icon": "🌪️", "name": "Tornadoes", "months": (3, 4, 5, 6, 7, 8), "where": "area", "regions": {
            "ats": ("Texas", "Oklahoma", "Kansas", "Nebraska", "Iowa", "Missouri", "Arkansas", "Illinois", "South Dakota", "Louisiana", "Mississippi", "Alabama", "Tennessee", "Kentucky", "Indiana", "Minnesota"),
            "ets2": ("Poland", "Germany", "France", "Italy", "Netherlands", "Belgium", "Czech Republic")},
        "warning": "The weather service warns of tornadoes in {0} in a day or two.", "on": "Tornadoes have touched down in {0}.",
        "recovery": "The storms have moved on. Cleaning up has begun in {0}.", "over": "Life is back to normal in {0} after the tornadoes.",
        "calm": "The storms broke up over {0}. No tornado touched down.", "tips": ("Bring trucks home or send them elsewhere before the storms arrive.", "Plan routes around the area.")},
    "earthquake": {"big": 1, "icon": "🫨", "name": "Earthquake", "months": None, "where": "area", "regions": {
            "ats": ("California", "Nevada", "Oregon", "Washington", "Utah", "Idaho", "Montana", "Alaska"),
            "ets2": ("Italy", "Turkey", "Romania", "Bulgaria", "Greece", "Croatia", "Albania", "Serbia", "Montenegro", "North Macedonia", "Bosnia and Herzegovina", "Portugal")},
        "warning": "Small tremors were felt in {0}. A bigger earthquake may follow in a day or two.", "on": "A strong earthquake has hit {0}. The aftershocks go on.",
        "recovery": "The ground is quiet again. Rebuilding has begun in {0}.", "over": "Life is back to normal in {0} after the earthquake.",
        "calm": "The tremors in {0} died down. There was no big earthquake.", "tips": ("Keep trucks and cargo you need out of the area for now.", "Plan routes around the area.")},
    "blizzard": {"big": 1, "icon": "❄️", "name": "Blizzard", "months": (11, 12, 1, 2, 3), "where": "area", "regions": {
            "ats": ("Colorado", "Wyoming", "Montana", "Utah", "Idaho", "Nebraska", "South Dakota", "North Dakota", "Iowa", "Kansas", "Illinois", "Minnesota", "Wisconsin", "Michigan"),
            "ets2": ("Norway", "Sweden", "Finland", "Austria", "Switzerland", "Poland", "Estonia", "Latvia", "Lithuania", "Russia", "Slovakia", "Romania")},
        "warning": "Heavy snow and strong wind are on their way to {0}. The blizzard should arrive in a day or two.", "on": "A blizzard is raging in {0}.",
        "recovery": "The snowplows are getting through in {0}.", "over": "The roads in {0} are clear again after the blizzard.",
        "calm": "The blizzard passed by {0}. Only a little snow fell.", "tips": ("Bring trucks home before the snow arrives.", "Plan routes around the area.")},
    "landslide": {"big": 1, "icon": "⛰️", "name": "Landslides", "months": None, "where": "area", "regions": {
            "ats": ("California", "Oregon", "Washington", "Colorado", "Idaho", "Montana", "Utah"),
            "ets2": ("Switzerland", "Austria", "Italy", "Norway", "Slovenia", "Bosnia and Herzegovina", "Slovakia", "Turkey")},
        "warning": "After days of rain, the slopes in {0} are soaked. Landslides are expected in a day or two.", "on": "Landslides have buried roads in {0}.",
        "recovery": "Crews are clearing the last roads in {0}.", "over": "All roads in {0} are open again after the landslides.",
        "calm": "The rain in {0} stopped in time. The slopes held.", "tips": ("Get what you need across the mountains before it starts.", "Plan routes around the area.")},
    "volcano": {"big": 1, "icon": "🌋", "name": "Volcanic eruption", "months": None, "where": "area", "regions": {"ats": ("Washington", "Oregon", "California", "Alaska"), "ets2": ("Italy", "Iceland")},
        "warning": "A volcano in {0} is rumbling. It may erupt in a day or two.", "on": "A volcano has erupted in {0}. Ash is falling everywhere.",
        "recovery": "The volcano has gone quiet. The ash is being cleared away in {0}.", "over": "Life is back to normal in {0} after the eruption.",
        "calm": "The volcano in {0} went back to sleep.", "tips": ("Bring trucks home or send them elsewhere before it erupts.", "Plan routes around the area.")},
    "harvest": {"big": 0, "icon": "🌾", "name": "Record harvest", "months": (7, 8, 9, 10), "where": "area", "regions": {
            "ats": ("Kansas", "Nebraska", "Iowa", "Illinois", "Missouri", "Oklahoma", "South Dakota", "North Dakota", "Montana", "Arkansas", "Minnesota"),
            "ets2": ("France", "Germany", "Poland", "Romania", "Hungary", "Spain", "Bulgaria", "United Kingdom", "Italy", "Lithuania")},
        "warning": "Farmers in {0} expect a record harvest. It starts in a day or two.", "on": "The harvest is in full swing in {0}.",
        "recovery": "The last fields are being cut in {0}.", "over": "The harvest in {0} is in.",
        "tips": ("Have a grain trailer ready.", "Make room in your bulk storage.")},
    "factory": {"big": 0, "icon": "🏭", "name": "Factory boom", "months": None, "where": "plant", "regions": {},
        "warning": "Factories in {0} landed a huge order. They start on it in a day or two.", "on": "Factories in {0} are working around the clock.",
        "recovery": "The rush in {0} is slowing down.", "over": "Factories in {0} are back to their usual pace.",
        "tips": ("Look for loads of metal, machines and parts there.", "Base a truck near the city while it lasts.")},
}


# what a severe one changes, in percent. in, out: the pay of loads going there, and from there; after: the same during the recovery.
# fuel: diesel in the area. cargo: its price everywhere on the Cargo Market; here: in the area's own cities, on top of that
EFFECTS = {
    "hurricane": {"in": 30, "out": 0, "after": (15, 10), "fuel": 12, "cargo": {"lumber": 18, "food": 10, "gasoline": 10, "diesel": 10}, "here": {"lumber": 10, "food": 12}},
    "flood": {"in": 25, "out": 0, "after": (12, 0), "fuel": 6, "cargo": {"lumber": 10, "wheat": 10, "corn": 10}, "here": {"food": 12, "lumber": 8}},
    "strike": {"in": 0, "out": 0, "after": (10, 30), "fuel": 0, "cargo": {"electronics": 14, "tires": 10, "fruit": 8}, "here": {"electronics": -15, "tires": -15, "steel": -12, "food": -12}},
    "fuel": {"in": 12, "out": 12, "after": (6, 6), "fuel": 30, "cargo": {"diesel": 18, "gasoline": 18, "crude": 10}, "here": {"diesel": 10, "gasoline": 10}},
    "cold": {"in": 18, "out": 0, "after": (8, 0), "fuel": 10, "cargo": {"propane": 18, "fruit": 12, "diesel": 10, "food": 10}, "here": {"propane": 10, "food": 10}},
    "wildfire": {"in": 22, "out": 0, "after": (10, 0), "fuel": 5, "cargo": {"lumber": 12}, "here": {"food": 12, "lumber": 8}},
    "tornado": {"in": 25, "out": 0, "after": (14, 6), "fuel": 5, "cargo": {"lumber": 12, "wheat": 6}, "here": {"lumber": 10, "food": 12}},
    "earthquake": {"in": 30, "out": 0, "after": (18, 6), "fuel": 12, "cargo": {"steel": 14, "lumber": 12, "food": 6}, "here": {"food": 14, "lumber": 10, "steel": 8}},
    "blizzard": {"in": 25, "out": 6, "after": (10, 0), "fuel": 10, "cargo": {"propane": 12, "milk": 8, "diesel": 8}, "here": {"food": 14, "propane": 10}},
    "landslide": {"in": 24, "out": 8, "after": (12, 0), "fuel": 6, "cargo": {"lumber": 8}, "here": {"food": 10, "gasoline": 8}},
    "volcano": {"in": 28, "out": 0, "after": (15, 0), "fuel": 8, "cargo": {"fruit": 14, "wheat": 8, "food": 8}, "here": {"food": 14, "fruit": 10}},
    "harvest": {"in": 0, "out": 20, "after": (0, 10), "fuel": 0, "cargo": {"wheat": -15, "barley": -15, "corn": -15, "soybeans": -12, "rye": -12}, "here": {"wheat": -10, "barley": -10, "corn": -10, "soybeans": -8, "rye": -8}},
    "factory": {"in": 15, "out": 15, "after": (8, 8), "fuel": 0, "cargo": {"steel": 12}, "here": {"steel": 12}},
}
NARROW = ("fuel", "tornado", "landslide", "volcano")       # two regions at the most
SCALE = {0: 0.0, 1: .6, 2: .8, 3: 1.0}
CAP = .3
SHUT = ("hurricane", "flood", "strike", "tornado", "earthquake", "blizzard", "landslide", "volcano")                   # brokers have little to offer out of there while it lasts
FEWER = .3


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    have = {r[1] for r in c.execute("PRAGMA table_info(world_events)")}
    for col in COLUMNS:
        if col not in have:
            c.execute(f"ALTER TABLE world_events ADD COLUMN {col} REAL")
    if "project" not in have:                              # the Big Project that rebuilds it; 0: no city could take one
        c.execute("ALTER TABLE world_events ADD COLUMN project INTEGER")
    c.execute("UPDATE world_events SET on_at=created_at WHERE on_at IS NULL AND stage IN ('on','recovery')")
    c.commit()


def on():
    return db.setting("world_events_on", "0") == "1"


def _often():
    o = db.setting("world_events_often", "normal")
    return o if o in QUIET else "normal"


# ------------------------------------------------------------------------------------------------ where
@functools.lru_cache(maxsize=2)
def _region_points(game):
    try:
        with open(os.path.join(RES, "fmpro", "static", "map", f"{game}.json"), encoding="utf-8") as f:
            return {SAME.get(r["n"], r["n"]): tuple(r["p"]) for r in json.load(f)["regions"]}
    except (OSError, ValueError, KeyError):
        log.warning("world events: no map of %s", game)
        return {}


def _xy(game):
    from . import cargoroutes
    try:
        return cargoroutes._table(game).xy
    except Exception:  # noqa: BLE001  # no map of that game
        log.debug("world events: no map", exc_info=True)
        return {}


def _by_region(game):
    out = {}
    for c in cm.cities().values():
        if c["game"] == game and c["region"]:
            out.setdefault(c["region"], []).append(c)
    return out


def _circle(game, region, cities, xy):
    """(x, z, radius) of a region on the map: around its cities when enough of them are on it. None when it isn't on the map."""
    pts = [xy[c["city_id"]] for c in cities if c["city_id"] in xy]
    if len(pts) >= 3:
        x, z = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
        far = sorted(math.dist((x, z), p[:2]) for p in pts)
        return x, z, min(SPREAD[1], max(SPREAD[0], far[int(len(far) * .8)]))
    p = _region_points(game).get(region) or (pts[0][:2] if pts else None)
    return (p[0], p[1], SPREAD[0] * 1.5) if p else None


def _spots(game, kind):
    """Where an event of this kind can be: regions, or cities as (city id, city, region)."""
    k, regions = KINDS[kind], _by_region(game)
    if k["where"] == "area":
        only = k["regions"].get(game, () if k["regions"] else None)
        return sorted(r for r, cs in regions.items() if len(cs) >= 2 and (only is None or r in only))
    from . import mapmods
    at = {c: set(v) for c, v in cm._lists().get("depots", {}).get(game, {}).items()}
    for r in mapmods.rows(game):
        at.setdefault(r["city_id"], set()).add(r["company_id"])
    want = PORT if k["where"] == "port" else PLANT
    return sorted((c["city_id"], c["city"], r) for r, cs in regions.items() for c in cs if any(want.search(x) for x in at.get(c["city_id"], ())))


def _neighbours(game, first, spots, n):
    """The region and up to n-1 near it that can have the same event."""
    regions, xy = _by_region(game), _xy(game)
    at = {r: _circle(game, r, regions[r], xy) for r in spots}
    if n < 2 or not at.get(first):
        return [first]
    near = sorted((math.dist(at[r][:2], at[first][:2]), r) for r in spots if r != first and at[r])
    return [first] + [r for d, r in near if d <= FAR[game]][:n - 1]


# ------------------------------------------------------------------------------------------------ the events
def _month(game):
    """The month on the Owner's in-game calendar (compliance_views), the real one while no game time is known."""
    import datetime as dt
    from . import compliance_views as cv
    uid = db.val("SELECT id FROM users WHERE role='owner' AND status!='removed' ORDER BY id LIMIT 1")
    m = cv._now_min(uid, game) if uid else None
    return (cv.GAME_EPOCH + dt.timedelta(days=int(m) // DAY)).month if m else dt.date.today().month


def _get(eid):
    return db.one("SELECT * FROM world_events WHERE id=?", (eid,))


def live(game=None):
    """The events under way, warnings included, dressed, the one that changes first at the top. None while it's off."""
    if not on():
        return []
    minute = cm.state()["minute"]
    rows = db.q("SELECT * FROM world_events WHERE stage IN ('warning','on','recovery')" + (" AND game=?" if game else ""), (game,) if game else ())
    return sorted((_dress(e, minute) for e in rows), key=lambda e: (e["stage"] == "warning", e["left"]))


def post(game, big, minute, rng, kind=None):
    """A new event, with its warning. Returns its id, or None when nothing can happen now."""
    month = _month(game)
    last = [r["kind"] for r in db.q("SELECT kind FROM world_events WHERE game=? AND big=? ORDER BY id DESC LIMIT 2", (game, int(big)))]
    could = {k: s for k, v in KINDS.items() if v["big"] == int(big) and (kind == k or kind is None and (not v["months"] or month in v["months"])) for s in [_spots(game, k)] if s}
    if not could:
        return None
    kind = rng.choice([k for k in could if k not in last] or [k for k in could if k not in last[:1]] or list(could))
    k, spots = KINDS[kind], could[kind]
    forecast = rng.choices((1, 2, 3), (3, 4, 2))[0]
    strength = forecast - (1 if k["big"] and rng.random() < MILDER else 0)
    city = ""
    if k["where"] == "area":
        places = _neighbours(game, rng.choice(spots), spots, min(2, forecast) if kind in NARROW else forecast)
    else:
        city, *places = rng.choice(spots)
    start = minute + rng.uniform(*WARN) * DAY
    end = start + (rng.uniform(*ON) + strength - 2) * DAY
    return db.insert("world_events", uuid=uuid.uuid4().hex, game=game, kind=kind, big=int(big), places=json.dumps(places), city_id=city, forecast=forecast,
                     strength=strength, said_min=minute, start_min=start, end_min=end, over_min=end + rng.uniform(*AFTER) * DAY, created_at=time.time())


def area(e):
    p = json.loads(e["places"])
    return ", ".join(p)


def says(e, stage=None):
    """The news about an event, in English (i18n turns it into the reader's language)."""
    return KINDS[e["kind"]][stage or e["stage"]].replace("{0}", area(e))


def _followed(game):
    """Whether anyone here has this game on. With everyone on the other one only, nothing new happens in it."""
    cond, args = follows(game)
    return bool(db.val("SELECT 1 FROM users WHERE status!='removed'" + cond, args))        # nosec B608  # follows() is a fixed fragment


def _tell(e, stage):
    icon, (cond, args) = KINDS[e["kind"]]["icon"], follows(e["game"])
    for r in db.q("SELECT id FROM users WHERE status!='removed'" + cond, args):        # nosec B608  # follows() is a fixed fragment
        db.notify(r["id"], f"{icon} {says(e, stage)}", "/world-events", "warning" if e["big"] and stage in ("warning", "on") else "info")


def _stage_at(e, minute):
    if minute < e["start_min"]:
        return "warning"
    if e["strength"] < 1:
        return "calm"
    return "on" if minute < e["end_min"] else "recovery" if minute < e["over_min"] else "over"


def _move(e, minute):
    """Move an event on to the stage the clock says. One message at most, however far the clock jumped."""
    stage = _stage_at(e, minute)
    if stage == e["stage"]:
        return
    new = {"stage": stage}
    if stage != "calm":                                    # a clock that jumped past a stage began it now
        reached = STAGES.index(stage)
        new.update({f"{s}_at": time.time() for i, s in enumerate(STAGES) if 0 < i <= reached and not e.get(f"{s}_at")})
    if e["stage"] == "warning" and 0 < e["strength"] < e["forecast"] and not e["city_id"]:
        new["places"] = json.dumps(json.loads(e["places"])[:e["strength"]])        # milder than expected: a smaller area
    db.update("world_events", e["id"], **new)
    if stage != "recovery":
        _tell(dict(e, **new), stage)
    if "on_at" in new and e["big"]:
        from . import rivals
        rivals.hit(dict(e, **new))


def _due(game, big, minute, rng):
    """Whether it has been quiet long enough for the next event. The quiet since the last one is kept as "since:luck"."""
    if db.val("SELECT 1 FROM world_events WHERE game=? AND big=? AND stage IN ('warning','on','recovery')", (game, big)):
        return False
    key = f"world_quiet_{game}_{big}"
    try:
        since, luck = map(float, db.setting(key, "").split(":"))
    except ValueError:                                     # the first one: a big event comes soon after it's turned on
        since, luck = minute, -1.0 if big else rng.random()
        db.set_setting(key, f"{since}:{luck}")
    over = db.val("SELECT MAX(over_min) FROM world_events WHERE game=? AND big=? AND stage='over'", (game, big), 0) or 0
    calm = db.val("SELECT MAX(start_min) FROM world_events WHERE game=? AND big=? AND stage='calm'", (game, big), 0) or 0
    if max(over, calm) > since:
        since, luck = max(over, calm), rng.random()
        db.set_setting(key, f"{since}:{luck}")
    lo, hi = QUIET[_often()][0 if big else 1]
    return minute >= since + (.5 if luck < 0 else lo + luck * (hi - lo)) * DAY


def process(rng=None):
    """From the background loop, after the market moved its clock on."""
    from . import jointevents, relief
    if not on():
        with bank.lock:                                    # its relief loads that were on the road still count
            relief.process(rng)
        return
    with bank.lock:                                        # a page and the background loop never do this at once
        rng, minute = rng or random.Random(), cm.state()["minute"]  # nosec B311  # game randomness, not security
        for e in db.q("SELECT * FROM world_events WHERE stage IN ('warning','on','recovery') ORDER BY id"):
            _move(e, minute)
        for game in filter(_followed, cm.games()):
            for big in (1, 0):
                eid = jointevents.waiting(game, big, minute)       # a linked company's comes before one of our own
                if eid:
                    _tell(_get(eid), "warning")
                elif _due(game, big, minute, rng):
                    eid = post(game, big, minute, rng)
                    if eid:
                        _tell(_get(eid), "warning")
        relief.process(rng)
        from . import bigprojects
        for e in db.q("SELECT * FROM world_events WHERE stage='recovery' AND project IS NULL ORDER BY id"):
            bigprojects.rebuild(e, rng)


# ------------------------------------------------------------------------------------------------ what they change
_seen = threading.local()


def _going():
    """The events that ever started, kept until anything in the database changes: prices are asked for by the thousand."""
    c = db.conn()
    sig = (id(c), db._gen[0], c.total_changes, c.execute("PRAGMA data_version").fetchone()[0])
    if getattr(_seen, "sig", None) != sig:
        rows = db.q("SELECT * FROM world_events WHERE strength>0 AND stage!='calm'") if on() else []
        _seen.sig, _seen.rows, _seen.days = sig, rows, {}
    return _seen.rows


def _level(e, minute):
    """How much of an event's effect on prices there is: all of it while it lasts, less and less in the recovery."""
    if not e["start_min"] <= minute < e["over_min"]:
        return 0.0
    left = 1.0 if minute < e["end_min"] else (e["over_min"] - minute) / (e["over_min"] - e["end_min"])
    return left * SCALE[e["strength"]]


def _capped(x):
    return 1 + max(-CAP, min(CAP, x))


def _area_cities(e):
    return {f"{e['game']}:{e['city_id']}"} if e["city_id"] else {c["key"] for r in json.loads(e["places"]) for c in _by_region(e["game"]).get(r, [])}


def _day(day):
    """({cargo: change everywhere}, [(cities, {cargo: change there})]) on a day of the Cargo Market. An event counts from the day it
    starts on; that's told at least a day ahead, so a day's price never changes once it's there."""
    rows = _going()
    if day not in _seen.days:
        everywhere, here = {}, []
        for e in rows:
            n = _level(e, (day + 1) * DAY - 1)
            if n:
                for k, pct in EFFECTS[e["kind"]]["cargo"].items():
                    everywhere[k] = everywhere.get(k, 0) + n * pct / 100
                here.append((_area_cities(e), {k: n * pct / 100 for k, pct in EFFECTS[e["kind"]]["here"].items()}))
        _seen.days[day] = everywhere, here
    return _seen.days[day]


def cargo(key, day):
    """What a cargo's price is multiplied by everywhere on a day."""
    return _capped(_day(day)[0].get(key, 0.0))


def cargo_in(key, city, day):
    """And by in one city ("ats:houston"), on top of that."""
    return _capped(sum(x.get(key, 0.0) for cities, x in _day(day)[1] if city in cities))


def diesel(game):
    """{region: what its diesel price is multiplied by} now, only the regions where it isn't 1."""
    rows, out = [e for e in _going() if e["game"] == game and EFFECTS[e["kind"]]["fuel"]], {}
    minute = cm.state()["minute"] if rows else 0
    for e in rows:
        x = _level(e, minute) * EFFECTS[e["kind"]]["fuel"] / 100
        for r in json.loads(e["places"]) if x else ():
            out[r] = out.get(r, 0.0) + x
    return {r: _capped(x) for r, x in out.items()}


def diesel_why(game, region):
    """"⛽ Fuel shortage: +24%" for a region where events move the diesel price, else ""."""
    from .i18n import tr
    now = diesel(game).get(region)
    if not now or round(now * 100) == 100:
        return ""
    e = max((e for e in _going() if e["game"] == game and region in json.loads(e["places"]) and e["stage"] in ("on", "recovery")), key=lambda e: EFFECTS[e["kind"]]["fuel"], default=None)
    return f"{KINDS[e['kind']]['icon']} {tr(KINDS[e['kind']]['name'])}: {(now - 1) * 100:+.0f}%" if e else ""


def on_market():
    """The events that move prices on the Cargo Market today, with their changes."""
    minute = cm.state()["minute"]
    rows = [dict(e, changes=changes(e, minute)) for e in live(game_scope()) if e["stage"] != "warning"]
    return [e for e in rows if e["changes"]["cargo"] or e["changes"]["here"]]


def on_freight(game):
    """The events that change what loads pay in a game now, with their changes."""
    minute = cm.state()["minute"]
    rows = [dict(e, changes=changes(e, minute)) for e in live(game) if e["stage"] != "warning"]
    return [e for e in rows if e["changes"]["in"] or e["changes"]["out"]]


def _pays(e, stage):
    """(share of the pay of loads into the area, and out of it) added in a stage."""
    x = EFFECTS[e["kind"]]
    both = (x["in"], x["out"]) if stage == "on" else x["after"] if stage == "recovery" else (0, 0)
    return tuple(min(CAP, p * SCALE[e["strength"]] / 100) for p in both)


def _is_in(game):
    """f(event, city name): whether that city is in the event's area."""
    from . import rivals
    regions, names = None, {}

    def f(e, city):
        nonlocal regions
        city = (city or "").strip().lower()
        if not city:
            return False
        if e["city_id"]:
            return city == json.loads(e["places"])[0].lower()
        if e["id"] not in names:
            regions = _by_region(game) if regions is None else regions
            names[e["id"]] = {c["city"].lower() for r in json.loads(e["places"]) for c in regions.get(r, [])}
        return city in names[e["id"]] and rivals.region_of(game, city) in ("", None, *json.loads(e["places"]))
    return f


def booster(game):
    """f(from, to) -> (share added to a load's pay for what's going on now, the event) for many loads at once. The best event counts."""
    rows, inside = [(e, _pays(e, e["stage"])) for e in _going() if e["game"] == game and e["stage"] in ("on", "recovery")], _is_in(game)

    def f(src, dst):
        best = (0.0, None)
        for e, (in_, out) in rows:
            x = max(in_ if in_ and inside(e, dst) else 0.0, out if out and inside(e, src) else 0.0)
            if x > best[0]:
                best = (x, e)
        return best
    return f


def lanes(game):
    """f(from, to): how much more often a broker offers that lane now."""
    boost, inside = booster(game), _is_in(game)
    shut = [e for e in _going() if e["game"] == game and e["stage"] == "on" and e["kind"] in SHUT]
    return lambda src, dst: FEWER if any(inside(e, src) for e in shut) else 1 + 4 * boost(src, dst)[0]


def badge(x, e):
    """What the pages show on a load: {icon, name, pct}, or None."""
    return {"icon": KINDS[e["kind"]]["icon"], "name": KINDS[e["kind"]]["name"], "pct": round(x * 100)} if e and round(x * 100) else None


def mark(rows):
    """Put event on Dispatch's open loads: what they'd earn on top for an event going on now."""
    by = {}
    for r in rows:
        game = r.get("game") or "ats"
        if r["status"] in ("open", "assigned"):
            by.setdefault(game, booster(game))
            r["event"] = badge(*by[game](r["source_city"], r["destination_city"]))


def on_delivery(job):
    """Extra pay for a load into or out of an event's area. Returns the amount booked."""
    if not on() or not job or db.val("SELECT 1 FROM event_pay WHERE job_id=?", (job["id"],)):
        return 0.0
    from . import economy
    game, done = job.get("game") or "ats", job.get("finished_at") or time.time()
    inside, best = _is_in(game), (0.0, None)
    for e in _going():
        if e["game"] != game or not e["on_at"]:
            continue
        for t in (job.get("started_at") or done, done):
            stage = "over" if e["over_at"] and t >= e["over_at"] else "recovery" if e["recovery_at"] and t >= e["recovery_at"] else "on" if t >= e["on_at"] else "warning"
            in_, out = _pays(e, stage)
            x = max(in_ if in_ and inside(e, job.get("destination_city")) else 0.0, out if out and inside(e, job.get("source_city")) else 0.0)
            if x > best[0]:
                best = (x, e)
    x, e = best
    amt = round((job.get("revenue") or job.get("income") or 0) * x, 2)
    if amt <= 0:
        return 0.0
    db.ex("INSERT INTO event_pay(job_id, event_id, pct, amount, created_at) VALUES (?,?,?,?,?)", (job["id"], e["id"], x * 100, amt, time.time()))
    economy.post("event pay", amt, f"{KINDS[e['kind']]['name']} in {area(e)}, job #{job['id']}", job_id=job["id"])
    return amt


def changes(e, minute):
    """What an event changes now (a warning: what it should change), for the pages: {in, out, after, fuel, cargo: [{icon, name, pct}],
    here: the same for the area's cities}. In whole percents, and nothing that's 0."""
    x, soon = EFFECTS[e["kind"]], e["stage"] == "warning"
    seen = dict(e, strength=e["forecast"]) if soon else e
    pay = [round(p * 100) for p in _pays(seen, "on" if soon else e["stage"])]
    later = [round(p * 100) for p in _pays(seen, "recovery")]
    now = SCALE[e["forecast"]] if soon else _level(e, minute)
    day = SCALE[e["forecast"]] if soon else _level(e, (int(minute // DAY) + 1) * DAY - 1)
    goods = lambda d: [{"icon": cm.GOODS[k]["icon"], "name": cm.GOODS[k]["name"], "pct": p} for k, v in d.items() for p in [round(v * day)] if p]  # noqa: E731
    return {"in": pay[0], "out": pay[1], "after": later[1] if e["stage"] != "recovery" and later[1] > pay[1] else 0, "fuel": round(now * x["fuel"]), "cargo": goods(x["cargo"]), "here": goods(x["here"])}


# ------------------------------------------------------------------------------------------------ the map, the calendar and the page
COLOURS = {"warning": "240,169,46", "on": "226,53,82", "recovery": "77,143,224"}
GOOD = "47,182,124"                                        # good news: a harvest, a factory boom


def on_map(game):
    """The areas of the events under way: [{x, z, r, color, text}], a circle for each region or the city."""
    from .i18n import tr
    out, regions, xy = [], None, None
    for e in live(game):
        if regions is None:
            regions, xy = _by_region(game), _xy(game)
        places = json.loads(e["places"])
        if e["city_id"]:
            at = [(*xy[e["city_id"]][:2], SPREAD[0] * .6)] if e["city_id"] in xy else []
            if not at:                                     # a city the map hasn't learned yet: its region
                c = _circle(game, places[1], regions.get(places[1], []), xy)
                at = [(c[0], c[1], SPREAD[0] * .6)] if c else []
        else:
            at = [c for r in places for c in [_circle(game, r, regions.get(r, []), xy)] if c]
        for i, (x, z, r) in enumerate(at):
            out.append({"x": round(x), "z": round(z), "r": round(r), "color": GOOD if not e["big"] and e["stage"] != "warning" else COLOURS[e["stage"]],
                        "text": f"{e['icon']} {tr(e['name'])}" if i == 0 else e["icon"]})
    return out


def dates(game, now_min):
    """For the Owner's in-game calendar: when an event starts, or ends."""
    return [{"min": int(now_min + e["left"] * DAY), "what": e["name"], "where": e["area"], "event": "starts" if e["stage"] == "warning" else "ends", "by": "", "url": "/world-events"}
            for e in live(game) if e["stage"] in ("warning", "on")]


def _dress(e, minute):
    k = KINDS[e["kind"]]
    seen = e["forecast"] if e["stage"] in ("warning", "calm") else e["strength"]
    ends = {"warning": e["start_min"], "on": e["end_min"], "recovery": e["over_min"]}.get(e["stage"], minute)
    whole = e["over_min"] - e["said_min"]
    e.update(icon=k["icon"], name=k["name"], area=area(e), text=says(e), tips=k["tips"] if e["stage"] == "warning" else k["tips"][1:], level=seen, strength_name=STRENGTHS[max(1, seen)], left=max(0.0, (ends - minute) / DAY),
             milder=e["stage"] in ("on", "recovery") and e["strength"] < e["forecast"], days=max(1, round((e["end_min"] - e["start_min"]) / DAY)),
             ago=max(0, int((minute - (e["start_min"] if e["stage"] == "calm" else e["over_min"])) // DAY)),
             marks=[round((e[c] - e["said_min"]) / whole * 100, 1) for c in ("start_min", "end_min")], pct=round(min(1.0, max(0.0, (minute - e["said_min"]) / whole)) * 100, 1))
    return e


def _cities(e):
    """The names of the cities in an event's area, for its card."""
    if e["city_id"]:
        return []
    regions = _by_region(e["game"])
    return [c["city"] for r in json.loads(e["places"]) for c in regions.get(r, [])]


@bp.route("/world-events")
@login_required
def page():
    from . import bigprojects, eventcrew, jointevents, relief, rivals
    process()
    gw, ga = game_sql()
    scope, minute = game_scope(), cm.state()["minute"]
    rows = live(scope or None)
    for e in rows:
        e["cities"], e["changes"] = _cities(e), changes(e, minute)
    paid = {r["event_id"]: r for r in db.q("SELECT event_id, SUM(amount) amount, COUNT(*) loads FROM event_pay GROUP BY event_id")}
    past = [_dress(e, minute) for e in db.q("SELECT * FROM world_events WHERE stage IN ('over','calm')" + gw + " ORDER BY id DESC LIMIT ?", (*ga, PAST))]  # nosec B608  # game_sql() is a fixed fragment
    for e in rows + past:
        e["paid"], e["relief"], e["shared"] = paid.get(e["id"]), relief.of(e["id"]), jointevents.shared(e)
        e["crew_view"], e["rivals"], e["build"] = eventcrew.of(e), rivals.slowed(e["id"]), bigprojects.rebuilding(e)
    return render_template("worldevents.html", on=on(), now=[e for e in rows if e["stage"] != "warning"], soon=[e for e in rows if e["stage"] == "warning"], past=past, often=_often())


@bp.route("/world-events/<int:eid>/relief", methods=["POST"])
@login_required
def relief_act(eid):
    """Stop an event's relief loads, or start them again (relief.py)."""
    from . import relief
    if not can("dispatcher"):
        abort(403)
    ok, msg = relief.stop(eid, request.form.get("stop") == "1", user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("worldevents.page"))


@bp.route("/world-events/<int:eid>/crew", methods=["POST"])
@login_required
def crew_act(eid):
    """What the crew does while an event lasts (eventcrew.py)."""
    from . import eventcrew
    if not can("dispatcher"):
        abort(403)
    ok, msg = eventcrew.pick(eid, request.form.get("what"), user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("crew.page" if request.form.get("back") == "crew" else "worldevents.page"))


@bp.route("/world-events/map")
@login_required
def map_view():
    """The Fleet Map's areas, again (every minute while the page is open): {html, areas}."""
    game = game_scope() or (request.args.get("game") if request.args.get("game") in ("ats", "ets2") else db.setting("default_game", "ats"))
    return {"html": render_template("_map_events.html", events=live(game)), "areas": on_map(game)}
