"""The loads of the crew (crew.py): they find them, drive them in real time and bring the money home.

* A driver takes a load from their terminal to a city that keeps that kind of cargo, then one back home, and so on: one
  load a day at the most, with REST hours after each.
* A trip takes its km at SPEED, HANDLING hours of loading and unloading, and a sleep after every SHIFT hours of driving.
* It pays crew_pay % (Settings) of what this company's own loads paid per km, a little more for a better driver (SKILL)
  and for cargo they're best at (MATCH); someone best at long trips earns by the extra km. So a km of theirs never pays as much as one the members drive.
* Paid when it arrives: the freight ("crew freight") less the fuel ("crew fuel"). The km go on the truck (crew_km, which
  the game's odometer doesn't have) and so does the wear (crew_wear: the part the game never charges for).
* With a part WEAR_DUE worn, or the truck off the road, there are no new loads until that's fixed.
* process() works through everything since last time, so a closed program catches up. While the crew is off in Settings
  the clock stands still (pause, resume).
* Trouble on the way, worn trucks, courses and days off are in crewlife.py.
* While a world event lasts they avoid its area, carry on, or haul there for triple pay (eventcrew.py).
* Contracts and own cargo a dispatcher gives them come first (crewloads.py).
* Losing the truck on the way drops the load: no pay, but the fuel, km and wear so far count (stop)."""
import logging
import math
import random
import time

from . import bank, buildings, crewlife, db, eventcrew

log = logging.getLogger("fmpro.crew")
SCHEMA = """
CREATE TABLE IF NOT EXISTS crew_trips (
    id INTEGER PRIMARY KEY, crew_id INTEGER NOT NULL, name TEXT NOT NULL, truck_id INTEGER NOT NULL, game TEXT NOT NULL,
    src TEXT NOT NULL, dst TEXT NOT NULL, dst_key TEXT NOT NULL DEFAULT '', cargo TEXT NOT NULL, km REAL NOT NULL, pay REAL NOT NULL, fuel REAL NOT NULL,
    wear REAL NOT NULL, started_at REAL NOT NULL, arrive_at REAL NOT NULL, done_at REAL, status TEXT NOT NULL DEFAULT 'going');
CREATE INDEX IF NOT EXISTS ix_crew_trips ON crew_trips(crew_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS crew_trip_going ON crew_trips(crew_id) WHERE status='going';
"""
HOUR, DAY = 3600, 86400
SPEED = 96.5                                               # km/h: 60 mph
HANDLING, SHIFT, SLEEP, REST = 0.5, 11, 10, 10             # hours
USUAL, LONG = (250, 950), (900, 1600)                      # km of a trip out; someone best at long trips takes the second
SKILL = {1: .92, 2: 1.0, 3: 1.05, 4: 1.1, 5: 1.15}         # x the pay
CARE = {1: 1.25, 2: 1.0, 3: .95, 4: .9, 5: .85}            # x the wear
MATCH, LUCK = 1.1, .1                                      # cargo they're best at; loads pay this much more or less
RATE = 10.0                                                # what a km pays while the company has no deliveries to go by
WEAR = {"wear_engine": .005, "wear_transmission": .004, "wear_cabin": .003, "wear_chassis": .006, "wear_wheels": .01}      # every 1,000 km
KINDS = {"tank": ("fuel", "foodtank"), "cold": ("cold",)}
STEPS = 500                                                # trips caught up for one driver at a time


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table, cols in (("crew_trips", {"contract_id": "INTEGER", "tons": "REAL NOT NULL DEFAULT 0", "empty_km": "REAL NOT NULL DEFAULT 0", "fuel_saved": "REAL NOT NULL DEFAULT 0"}),
                        ("trucks", {"crew_km": "REAL DEFAULT 0", "crew_wear": "REAL DEFAULT 0"}),
                        ("crew", {"at_key": "TEXT NOT NULL DEFAULT ''", "at_name": "TEXT NOT NULL DEFAULT ''", "free_at": "REAL NOT NULL DEFAULT 0", "wait": "TEXT NOT NULL DEFAULT ''"})):
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    crewlife.init()


# ------------------------------------------------------------------------------------------------ finding a load
def hours(km):
    """Real hours a trip takes."""
    drive = km / SPEED
    return HANDLING + drive + SLEEP * max(0, math.ceil(drive / SHIFT) - 1)


def rate(game, now=None):
    """What a km pays a level-2 driver."""
    from .reports import KM
    since = (now or time.time()) - 180 * DAY
    r = db.one(f"""SELECT SUM(COALESCE(NULLIF(revenue,0), income, 0)) r, SUM({KM}) k FROM jobs WHERE status='delivered' AND game=?
                   AND COALESCE(flags,'') NOT LIKE '%demo%' AND COALESCE(finished_at, started_at)>=?""", (game, since))      # nosec B608  # fixed text
    own = r["r"] / r["k"] if r and r["k"] and r["r"] else RATE
    return own * db.setting_f("crew_pay", 30) / 100


def litres_km(game):
    from .reports import KM
    r = db.one(f"SELECT SUM(fuel_used) l, SUM({KM}) k FROM jobs WHERE status='delivered' AND fuel_used>0 AND game=?", (game,))      # nosec B608  # fixed text
    return min(.7, max(.2, r["l"] / r["k"])) if r and r["k"] else .35


class World:
    """What finding loads takes, read once for a round."""

    def __init__(self):
        self.towns, self.rates, self.used, self.homes, self.now = None, {}, {}, {}, {}

    def events(self, game):
        if game not in self.now:
            self.now[game] = eventcrew.events(game)
        return self.now[game]

    def cities(self, game):
        from . import cargomarket
        if self.towns is None:
            self.towns = cargomarket.cities()
        return {c["city_id"]: c for c in self.towns.values() if c["game"] == game}

    def money(self, game, now):
        if game not in self.rates:
            self.rates[game], self.used[game] = rate(game, now), litres_km(game)
        return self.rates[game], self.used[game]

    def home(self, game, city, region):
        """The city key of a terminal, or None when the game has no such city."""
        from . import cargoroutes, distance
        k = (game, city, region)
        if k not in self.homes:
            known, key = cargoroutes._table(game).known, None
            for text in (f"{city}, {region}", city):
                try:
                    key = key or distance.find(game, text, known)
                except distance.Unknown:
                    pass
            self.homes[k] = key or next((c for c, (n, _l) in known.items() if n.lower() == city.lower()), None)
        return self.homes[k]


def find(d, home, game, w, now, rng=random):
    """The next load of a driver: {src, dst, dst_key, cargo, km, pay, fuel, wear, ends: the two cities}, or None when there's nothing."""
    rows = w.events(game)
    from . import cargomarket, cargoroutes, distance
    here = w.home(game, home["city"], home["region"])
    if not here:
        return None
    table, towns = cargoroutes._table(game), w.cities(game)
    best = KINDS.get(d["strength"], ())

    def kinds(a, b):                                       # what both cities keep; a city nobody's list has could be anything
        lists = [{k for k, who in towns[c]["stores"].items() if who} for c in (a, b) if c in towns]
        return set.intersection(*lists) if lists else {"dry"}
    if d["at_key"] and d["at_key"] != here:                # out: a load home. With no known way there they start over at home
        src, dst, km = d["at_key"], here, table.km(d["at_key"], here)[0]
    else:
        src, dst, km = here, None, None
    if not km:
        src, near = here, []
        lo, hi = LONG if d["strength"] == "long" else USUAL
        out, there = eventcrew.shun(rows), eventcrew.want(rows)
        picks = [c for c in towns if c != here and any(towns[c]["stores"].values()) and c not in out]
        rng.shuffle(picks)
        if there and here not in there and rng.random() < eventcrew.THERE:
            picks.sort(key=lambda c: c not in there)
        for c in picks:
            way = table.km(here, c)[0]
            if way and way >= 60:
                near.append((0 if lo <= way <= hi else min(abs(way - lo), abs(way - hi)), 0 if not best or kinds(here, c) & set(best) else 1, len(near), c, way))
                if near[-1][:2] == (0, 0):
                    break
        if not near:
            return None
        _off, _kind, _n, dst, km = min(near)
    can = sorted(kinds(src, dst)) or ["dry"]
    mine = [k for k in can if k in best]
    kind = rng.choice(mine) if mine and rng.random() < .7 else rng.choice(can)
    cargo = rng.choice([g["name"] for g in cargomarket.GOODS.values() if g["kind"] == kind])
    pays, litres = w.money(game, now)
    careful = d["strength"] == "careful"
    label = lambda c: distance.label_of(c, table.known)  # noqa: E731
    return {"ends": (src, dst), "src": label(src), "dst": label(dst), "dst_key": "" if dst == here else dst, "cargo": cargo, "km": round(km, 1),
            "pay": float(round(km * pays * SKILL[d["skill"]] * (MATCH if kind in best else 1) * rng.uniform(1 - LUCK, 1 + LUCK), -1)),
            "fuel": round(km * litres * (.95 if careful else 1) * db.setting_f("fuel_price", 1.25), 2),
            "wear": round(km / 1000 * CARE[d["skill"]] * (.6 if careful else 1), 4)}


# ------------------------------------------------------------------------------------------------ driving
def _onto(truck_id, km, wear):
    """Put a trip's km and wear on the truck. wear: in 1,000 km of ordinary driving."""
    sets = ", ".join(f"{c}=MIN(1.0, COALESCE({c},0)+{x * wear:.6f})" for c, x in WEAR.items())
    db.ex(f"UPDATE trucks SET odometer=COALESCE(odometer,0)+?, crew_km=COALESCE(crew_km,0)+?, crew_wear=COALESCE(crew_wear,0)+?, {sets} WHERE id=?",      # nosec B608  # fixed names and our own numbers
          (km, km, sum(WEAR.values()) * wear * 100, truck_id))


def _arrive(t):
    from . import cargomarket, crewloads, economy, fleetplus
    with bank.lock:
        if db.val("SELECT status FROM crew_trips WHERE id=?", (t["id"],)) != "going":
            return
        end = crewlife.result(t)
        t = dict(t, **end)
        db.update("crew_trips", t["id"], status="delivered", done_at=t["arrive_at"], **end)
        streak, free = crewlife.worked(db.one("SELECT streak FROM crew WHERE id=?", (t["crew_id"],)), max(t["arrive_at"] + REST * HOUR, t["started_at"] + DAY))
        db.update("crew", t["crew_id"], at_key=t["dst_key"], at_name=t["dst"], free_at=free, streak=streak)
        crewlife.begin(t["crew_id"], t["arrive_at"])
        what = f"{t['name']}: {t['cargo']}, {t['src']} → {t['dst']}"
        if t["pay"]:
            economy.post("crew freight", t["pay"], what)
        economy.post("crew fuel", -t["fuel"], what)
        buildings.crew_saved(t)
        _onto(t["truck_id"], t["km"], t["wear"])
        if t["contract_id"]:
            crewloads.arrived(t)
    try:
        if t["tons"]:
            cargomarket.process()                          # the company's own cargo: sold or stored now
    except Exception:  # noqa: BLE001  # the background loop tries again
        log.exception("crew: own cargo")
    try:
        fleetplus.check_service(t["truck_id"])
    except Exception:  # noqa: BLE001  # a reminder must never stop a load being paid
        log.exception("crew: service reminder failed")


def stop(d, now=None):
    """The driver loses their truck: a load on the way is given back. Returns a sentence about it, or ""."""
    from . import economy
    now = now or time.time()
    with bank.lock:
        t = current(d["id"]) if d else None
        if not t:
            return ""
        done = min(1.0, max(0.0, (now - t["started_at"]) / max(1.0, t["arrive_at"] - t["started_at"])))
        fuel, km = round(t["fuel"] * done, 2), round(t["km"] * done, 1)
        db.update("crew_trips", t["id"], status="dropped", done_at=now, pay=0, fuel=fuel, km=km, **crewlife.untold(t))
        economy.post("crew fuel", -fuel, f"{t['name']}: gave back {t['cargo']} to {t['dst']}")
        _onto(t["truck_id"], km, t["wear"] * done)
        buildings.crew_saved(t, done)
        db.update("crew", d["id"], at_key="", at_name="")
        crewlife.begin(d["id"], now)
        if t["contract_id"]:
            db.ex("UPDATE contracts SET crew_id=NULL, status='open' WHERE id=? AND crew_id=? AND status='assigned'", (t["contract_id"], d["id"]))
            return f" Contract #{t['contract_id']} to {t['dst']} was given back and is open to everyone."
    return f" Their load of {t['cargo'].lower()} to {t['dst']} was given back, so it doesn't pay."


def _blocked(truck_id):
    """(the truck with its terminal, why it can't take a load: '' when it can)."""
    t = db.one("""SELECT t.*, x.city, x.region, x.status home_open FROM trucks t LEFT JOIN terminals x ON x.id=t.terminal_id AND x.status='open' WHERE t.id=?""", (truck_id,))
    if not t:
        return None, "truck"
    if t["status"] != "active":
        return t, "shop" if t["status"] == "maintenance" else "truck"
    from .fleetplus import WEAR_DUE
    if max(t[c] or 0 for c in WEAR) >= WEAR_DUE:
        return t, "worn"
    return t, "" if t["home_open"] else "home"


def _drive(cid, now, w):
    from . import crewloads
    for _ in range(STEPS):
        t = current(cid)
        if t:
            if t["trouble"] and not t["happened"] and t["trouble_at"] <= now:
                crewlife.happen(t)
                continue
            if t["arrive_at"] > now:
                return
            _arrive(t)
            continue
        d = db.one("SELECT * FROM crew WHERE id=? AND left_at IS NULL", (cid,))
        if not d or not d["truck_id"] or d["free_at"] > now:
            return
        if d["course"] > 0:                                # back from a course: a better driver from this load on
            d = crewlife.finish(d, now)
            if not d or not d["truck_id"] or d["course"] > now:
                return
        truck, why = _blocked(d["truck_id"])
        if why == "worn":
            why = crewlife.to_shop(d, truck)
        load, given = (None, 0) if why else crewloads.next_for(d, truck, w, now)
        game = truck["game"] or "ats" if truck else "ats"
        if not load and not why and eventcrew.parked(d, w.home(game, truck["city"], truck["region"]), w.events(game)):
            why = "event"
        load = load or (None if why else find(d, truck, game, w, now))
        with bank.lock:                                    # someone may have taken the truck back while it was looking
            still = db.one("SELECT truck_id, free_at FROM crew WHERE id=? AND left_at IS NULL", (cid,))
            if not still or still["truck_id"] != d["truck_id"] or still["free_at"] != d["free_at"] or current(cid):
                return
            if load and load.get("contract_id") and not crewloads.still(load["contract_id"], cid):
                continue                                   # it was called off meanwhile
            if not load:
                db.update("crew", cid, free_at=now, wait=why or "none")      # no loads for the time it stood still
                return
            load["fuel"], load["fuel_saved"] = buildings.crew_fuel(truck["game"] or "ats", load["src"], load["fuel"])
            risk = eventcrew.on_load(load, *load.pop("ends"), w.events(game))
            start, takes = max(d["free_at"] or now, given), hours(load["km"])
            db.insert("crew_trips", crew_id=cid, name=d["name"], truck_id=d["truck_id"], game=truck["game"] or "ats", started_at=start,
                      arrive_at=start + takes * HOUR, **load, **crewlife.trouble(d, truck, load, start, takes, *risk))
            db.update("crew", cid, wait="")


def process(now):
    w = World()
    for r in db.q("SELECT id FROM crew WHERE left_at IS NULL AND truck_id IS NOT NULL"):
        try:
            _drive(r["id"], now, w)
        except Exception:  # noqa: BLE001  # one driver's trouble must not stop the others, or their wages
            log.exception("crew: driver #%s", r["id"])


def pause(now):
    if not db.setting("crew_paused", ""):
        db.set_setting("crew_paused", str(now))


def resume(now):
    """Turned on again: every trip and rest goes on from where it stood."""
    since = db.setting("crew_paused", "")
    if since:
        with bank.lock:
            off = max(0.0, now - float(since))
            db.ex("UPDATE crew_trips SET started_at=started_at+?, arrive_at=arrive_at+? WHERE status='going'", (off, off))
            db.ex("UPDATE crew SET free_at=free_at+? WHERE left_at IS NULL AND free_at>0", (off,))
            crewlife.resume(off)
            db.set_setting("crew_paused", "")


# ------------------------------------------------------------------------------------------------ the truck elsewhere
def seen(truck_id):
    """The game just wrote its own odometer and wear on the truck: the crew's km go on top, and their wear is gone with
    the rest (the game's figures are the truth for a truck a member drives)."""
    db.ex("UPDATE trucks SET odometer=odometer+COALESCE(crew_km,0), crew_wear=0 WHERE id=? AND (COALESCE(crew_km,0)>0 OR COALESCE(crew_wear,0)>0)", (truck_id,))


def repaired(truck_id):
    """A paid repair: the game can't take the crew's wear off the truck, so it's done here."""
    if db.val("SELECT crew_wear FROM trucks WHERE id=?", (truck_id,), 0):
        db.ex(f"UPDATE trucks SET crew_wear=0, {', '.join(c + '=0' for c in WEAR)} WHERE id=?", (truck_id,))      # nosec B608  # fixed names


def out(truck_id):
    """Why the truck can't go into the shop now, or ""."""
    t = db.one("SELECT * FROM crew_trips WHERE truck_id=? AND status='going'", (truck_id,))
    if not t:
        return ""
    return f"That truck is on the road with {t['name']}, who arrives in {t['dst']} {time.strftime('%b %d at %H:%M', time.localtime(t['arrive_at']))}. Send it to the shop after that."


# ------------------------------------------------------------------------------------------------ for the page
def current(cid):
    return db.one("SELECT * FROM crew_trips WHERE crew_id=? AND status='going'", (cid,))


def waiting(d):
    """Why a driver with a truck has no load: course, worn, shop, home, truck, event (their home is in an area to avoid), none, rest or soon."""
    if not d["truck_id"]:
        return ""
    why = _blocked(d["truck_id"])[1]
    return ("course" if d["course"] > 0 else "") or why or (d["wait"] if d["wait"] in ("none", "event") else "rest" if d["free_at"] > time.time() else "soon")


def made(cid, days=7):
    """What a driver's loads brought in over the last days, after fuel, breakdowns and tickets."""
    return db.val("SELECT SUM(pay-fuel-cost) FROM crew_trips WHERE crew_id=? AND status!='going' AND done_at>=?", (cid, time.time() - days * DAY), 0) or 0


def recent(n):
    from .auth import game_sql
    gw, ga = game_sql("game")
    return db.q("SELECT * FROM crew_trips WHERE status!='going'" + gw + " ORDER BY done_at DESC, id DESC LIMIT ?", (*ga, n))      # nosec B608  # fixed text
