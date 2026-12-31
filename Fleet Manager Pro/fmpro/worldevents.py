"""World Events: a hurricane, a port strike, a fuel shortage and more, in cities and regions the company's games have. Off until the
Owner turns it on (Settings, Economy).

* Everything runs on the Cargo Market's clock (cargomarket.state), which follows the Owner's in-game clock: with the game closed
  nothing happens.
* An event goes through a warning, the event itself and a recovery, then it's over (stage). The minutes for that are drawn when
  it's made. It's made at the moment it's told about, so nobody misses a warning because the clock jumped.
* Each game has at most one big event and one small one at a time. After one is over, it's quiet for a while (QUIET, by how often the
  Owner wants them). What's left of the quiet is worked out from the setting each time, so a change counts at once.
* Some warnings come out milder, or to nothing (MILDER). The forecast is what the page shows until the event starts.
* Storms, cold, fire and harvest keep to their months of the in-game calendar.
"""
import functools
import json
import logging
import math
import os
import random
import re
import time
import uuid

from flask import Blueprint, render_template, request

from . import RES, bank, cargomarket as cm, db, gametime
from .auth import game_scope, game_sql, login_required

bp = Blueprint("worldevents", __name__)
log = logging.getLogger("fmpro.worldevents")

SCHEMA = """
CREATE TABLE IF NOT EXISTS world_events (
    id INTEGER PRIMARY KEY, uuid TEXT NOT NULL, game TEXT NOT NULL, kind TEXT NOT NULL, big INTEGER NOT NULL, places TEXT NOT NULL,
    city_id TEXT NOT NULL DEFAULT '', forecast INTEGER NOT NULL, strength INTEGER NOT NULL, stage TEXT NOT NULL DEFAULT 'warning',
    said_min REAL NOT NULL, start_min REAL NOT NULL, end_min REAL NOT NULL, over_min REAL NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS world_events_live ON world_events(game, stage);
"""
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


def init():
    db.conn().executescript(SCHEMA)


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
        places = _neighbours(game, rng.choice(spots), spots, min(2, forecast) if kind == "fuel" else forecast)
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


def _tell(e, stage):
    icon = KINDS[e["kind"]]["icon"]
    for r in db.q("SELECT id FROM users WHERE status!='removed'"):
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
    if e["stage"] == "warning" and 0 < e["strength"] < e["forecast"] and not e["city_id"]:
        new["places"] = json.dumps(json.loads(e["places"])[:e["strength"]])        # milder than expected: a smaller area
    db.update("world_events", e["id"], **new)
    if stage != "recovery":
        _tell(dict(e, **new), stage)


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
    if not on():
        return
    with bank.lock:                                        # a page and the background loop never do this at once
        rng, minute = rng or random.Random(), cm.state()["minute"]  # nosec B311  # game randomness, not security
        for e in db.q("SELECT * FROM world_events WHERE stage IN ('warning','on','recovery') ORDER BY id"):
            _move(e, minute)
        for game in cm.games():
            for big in (1, 0):
                if _due(game, big, minute, rng):
                    eid = post(game, big, minute, rng)
                    if eid:
                        _tell(_get(eid), "warning")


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
    process()
    gw, ga = game_sql()
    scope, minute = game_scope(), cm.state()["minute"]
    rows = live(scope or None)
    for e in rows:
        e["cities"] = _cities(e)
    past = [_dress(e, minute) for e in db.q("SELECT * FROM world_events WHERE stage IN ('over','calm')" + gw + " ORDER BY id DESC LIMIT ?", (*ga, PAST))]  # nosec B608  # game_sql() is a fixed fragment
    return render_template("worldevents.html", on=on(), now=[e for e in rows if e["stage"] != "warning"], soon=[e for e in rows if e["stage"] == "warning"], past=past, often=_often())


@bp.route("/world-events/map")
@login_required
def map_view():
    """The Fleet Map's areas, again (every minute while the page is open): {html, areas}."""
    game = game_scope() or (request.args.get("game") if request.args.get("game") in ("ats", "ets2") else db.setting("default_game", "ats"))
    return {"html": render_template("_map_events.html", events=live(game)), "areas": on_map(game)}
