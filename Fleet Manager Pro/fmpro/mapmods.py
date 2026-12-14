"""Map-mod depots: companies and cities that a map mod adds (ProMods, Reforma, Sierra Nevada ...).

The app's own lists (cargo_list.json) come from the base game and its DLC. A player's save names every company
depot on the map they drive, mods included ("company : company.volatile.<company>.<city> {"), so a scan of the
newest save on this PC finds the ones the base lists don't have. They're kept in the database so every member's
Dispatch screen (on any PC or phone) can use them. A new scan replaces the game's list: a removed mod drops off.
"""
import re
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS map_depots (
    game TEXT NOT NULL, company_id TEXT NOT NULL, city_id TEXT NOT NULL,
    company TEXT DEFAULT '', city TEXT DEFAULT '', found_at REAL,
    PRIMARY KEY (game, company_id, city_id)
);
"""
_DEPOT_RX = re.compile(r"^company : company\.volatile\.([a-z0-9_]{1,40})\.([a-z0-9_]{1,40}) \{", re.M)
MAX_ROWS = 20000


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def nice(token):
    """'rfm_cement' -> 'Rfm Cement' (a mod's ids are all the save has)."""
    return " ".join(w.capitalize() for w in (token or "").split("_") if w)[:64]


def depots_in(text):
    """{(company id, city id)} named in a save's text."""
    return set(_DEPOT_RX.findall(text or ""))


def scan(game, save_path, base):
    """Read one save and store the depots the base lists don't have. base = the raw cargo_list.json dict.
    Returns (new depots, mod cities, mod companies)."""
    from . import savegame
    text = savegame.read_sii(save_path, binary=True, units={"company"})
    found = depots_in(text)
    known = {(co, city) for city, cos in base.get("depots", {}).get(game, {}).items() for co in cos}
    co_names = {c["id"]: c["name"] for c in base.get("companies", {}).get(game, [])}
    city_names = {c["id"]: c["name"] for c in base.get("cities", {}).get(game, [])}
    extra = sorted(found - known)[:MAX_ROWS]
    now = time.time()
    c = db.conn()
    c.execute("DELETE FROM map_depots WHERE game=?", (game,))
    c.executemany("INSERT INTO map_depots (game, company_id, city_id, company, city, found_at) VALUES (?,?,?,?,?,?)",
                  [(game, co, city, co_names.get(co) or nice(co), city_names.get(city) or nice(city), now)
                   for co, city in extra])
    c.commit()
    db.set_setting(f"map_mods_scanned_{game}", str(int(now)))
    return (len(extra), len({x[1] for x in extra if x[1] not in city_names}),
            len({x[0] for x in extra if x[0] not in co_names}))


def rows(game):
    return db.q("SELECT company_id, city_id, company, city FROM map_depots WHERE game=? ORDER BY city, company", (game,))


def merge(game, cities, companies, depots, base_city_ids):
    """Add this game's mod depots to the Dispatch lists (copies, the cached base lists aren't changed).
    cities: [[id, name, label]], companies: [names], depots: {city id: [company names]}."""
    found = rows(game)
    if not found:
        return cities, companies, depots
    cities, companies, depots = list(cities), set(companies), {k: list(v) for k, v in depots.items()}
    added = set()
    for r in found:
        if r["city_id"] not in base_city_ids and r["city_id"] not in added:
            added.add(r["city_id"])
            cities.append([r["city_id"], r["city"], r["city"] + " (map mod)"])
        companies.add(r["company"])
        lst = depots.setdefault(r["city_id"], [])
        if r["company"] not in lst:
            lst.append(r["company"])
    for k in depots:
        depots[k].sort(key=str.lower)
    cities.sort(key=lambda c: c[2].lower())
    return cities, sorted(companies, key=str.lower), depots


def for_save_writer(game, lists):
    """Mod companies and cities added to the save writer's lists, so a contract to a mod depot can be sent to the game."""
    found = rows(game)
    if not found:
        return lists
    lists = dict(lists)
    cos = list(lists.get("companies", {}).get(game, []))
    have = {c["id"] for c in cos}
    cos += [{"id": r["company_id"], "name": r["company"]} for r in {r["company_id"]: r for r in found}.values()
            if r["company_id"] not in have]
    cities = list(lists.get("cities", {}).get(game, []))
    have = {c["id"] for c in cities}
    cities += [{"id": r["city_id"], "name": r["city"], "country": ""} for r in {r["city_id"]: r for r in found}.values()
               if r["city_id"] not in have]
    lists["companies"] = dict(lists.get("companies", {}), **{game: cos})
    lists["cities"] = dict(lists.get("cities", {}), **{game: cities})
    return lists
