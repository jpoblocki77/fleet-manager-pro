"""Big Projects: a customer in a city builds something (a bridge, a wind farm, a stadium) and wants one company to haul it.

* Up to OFFERS projects are up for bids at a time. The company names a price for the whole project; two to four rivals
  bid too. The lowest bid wins, with a small edge for delivering on time and for projects finished before (edge()).
* The price comes on top of what each load earns by itself. Loads are the games' own cargo, from companies that ship it
  to companies in the project's city that take it in (cargo_list.json "projects", made by tools/build_projects.py).
* The review (review()) works out what a project would cost this company, how likely each price is to win and which price
  is the best one to bid. It never bids by itself.
* Everything runs on the market's clock (cargo_market.minute): it only moves while the Owner's game does.
* Medium projects open after NEEDS small ones, large ones after NEEDS medium ones.
* A won project posts its own loads (work()): ordinary contracts in Dispatch, for the stage it's in, so many waiting at a
  time (at_once). A driver claims them, sends them into the game or gives them to the crew like any other. What became of a
  load is read from its contract and job (_loads()), so one that's cancelled, lost or rejected is posted again by itself.
  The next stage begins when every load of the one before is delivered, and after the last one the project is finished.
* The price is paid in parts (_settle()): ADVANCE of it when the project is won, the rest as each stage is finished, shared
  out by loads. Finished a game day early, EARLY of the price comes on top. A stage finished after the project's deadline
  loses LATE_COST of its pay for each late day begun. LATE_MOST days late, a rival takes over what's left; what was paid
  stays. Each part is one row in big_project_pays, booked with its ledger lines, so it's never paid twice.
  While Big Projects is off, the deadline waits too.
* Crew drivers can haul for a project (set_crew()): whoever is picked and has no load given to them takes a waiting one,
  one at a time (_give_crew()). The rest stay open to everyone.
* The site takes some cargo (OWN) from the company's own storage too (set_own()). Such a load is an order of the Cargo
  Market (cargomarket.move, cargo_orders.project_line), and the site pays SITE_PLUS over the city's price for the cargo.
  With less than a full trailer of it in storage, the supplier the project came with sends the load as usual.
* A project can be hauled together with linked companies (joint.py): what they delivered is paid to them, and comes off the stage's pay.
* After a disaster that breaks things (RUINS, worldevents.py) a customer wants part of the area rebuilt (rebuild()): a project of its own kind
  (REBUILD), beside the OFFERS, for URGENT times the usual estimate. The rivals at home in the area have their hands full and don't bid.
* The Fleet Map shows the sites (map_view()), and the projects page has a wall of the finished ones (wall()).
"""
import logging
import math
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, cargomarket as cm, db, gametime
from .auth import game_sql, login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("bigprojects", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS big_projects (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL, client TEXT NOT NULL,
    city_id TEXT NOT NULL, city TEXT NOT NULL, region TEXT NOT NULL DEFAULT '', loads INTEGER NOT NULL,
    days INTEGER NOT NULL, est REAL NOT NULL, status TEXT NOT NULL DEFAULT 'open', closes REAL NOT NULL,
    winner TEXT, our_bid REAL, win_bid REAL, created_at REAL NOT NULL, decided_at REAL);
CREATE TABLE IF NOT EXISTS big_project_lines (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, stage INTEGER NOT NULL, cargo_id TEXT NOT NULL, cargo TEXT NOT NULL,
    loads INTEGER NOT NULL, from_city_id TEXT NOT NULL, from_city TEXT NOT NULL, from_company TEXT NOT NULL,
    to_company TEXT NOT NULL, km REAL NOT NULL);
CREATE TABLE IF NOT EXISTS big_project_bids (
    project_id INTEGER NOT NULL, bidder TEXT NOT NULL, amount REAL, created_at REAL NOT NULL,
    PRIMARY KEY (project_id, bidder));
CREATE TABLE IF NOT EXISTS big_project_loads (
    contract_id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, line_id INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS big_project_pays (
    project_id INTEGER NOT NULL, part TEXT NOT NULL, amount REAL NOT NULL, taken REAL NOT NULL DEFAULT 0, late INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, PRIMARY KEY (project_id, part));
CREATE INDEX IF NOT EXISTS big_project_lines_p ON big_project_lines(project_id);
CREATE INDEX IF NOT EXISTS big_project_loads_p ON big_project_loads(project_id);
"""
# added with the loads. stage: the one being worked on. start_min, end_min: on the market's clock
COLUMNS = (("big_projects", "stage", "INTEGER NOT NULL DEFAULT 0"), ("big_projects", "at_once", "INTEGER NOT NULL DEFAULT 3"), ("big_projects", "start_min", "REAL"),
           ("big_projects", "end_min", "REAL"), ("big_project_lines", "done", "INTEGER NOT NULL DEFAULT 0"),
           ("big_projects", "warned", "INTEGER NOT NULL DEFAULT 0"),
           # crew: the crew drivers that haul for it ("3,8"), crew_by: who picked them. own_from: the city of the storage a line comes from; own: a load out of it
           ("big_projects", "crew", "TEXT NOT NULL DEFAULT ''"), ("big_projects", "crew_by", "INTEGER"), ("big_project_lines", "own_from", "TEXT NOT NULL DEFAULT ''"),
           ("big_project_loads", "own", "INTEGER NOT NULL DEFAULT 0"),
           # joint.py. link_uuid: the project's number for the companies it's shared with; share: what one of them gets for a load
           ("big_projects", "link_uuid", "TEXT NOT NULL DEFAULT ''"), ("big_project_loads", "share", "REAL NOT NULL DEFAULT 0"),
           ("big_projects", "event_id", "INTEGER"))        # the world event it rebuilds after
AT_ONCE = 10                                              # the most loads waiting in Dispatch for one project
US = "us"
OFFERS, OPEN_DAYS, MAX_ACTIVE, NEEDS = 3, 3, 2, 2         # projects up for bids, game days bids stay open, ours at once
BID_RANGE = (.4, 1.6)                                     # of the customer's estimate
SHARE = .5                                                # the estimate, against what the loads earn by themselves
SPREAD, FAR = .2, (.55, 1.5)                              # how far rivals' bids lie apart, and the least and most, of the estimate
NEXT = .35                                                # what losing leaves: the chance on another project, of the estimate
RIVALS = (2, 4)
LOCALS = ("Ironside Haulage", "Pioneer Site Services", "Northgate Transport", "Big River Carriers")
CLIENTS = ("Hartwell Construction", "Granite State Builders", "Meridian Civil Works", "Summit Infrastructure", "Crestline Developments",
           "Oakridge Contractors", "Vanguard Engineering")
ENERGY = ("Bluewater Energy", "Highline Power", "Prairie Renewables")          # solar parks and wind farms
SIZES = {1: ("Small", (7, 9), (1.5, 2.0)), 2: ("Medium", (18, 22), (1.4, 1.8)), 3: ("Large", (36, 44), (1.25, 1.6))}   # loads; time against what one driver needs
NEAR = (120, 1000)                                        # km a load should run
WORK_H, LOAD_H = 10, 1                                    # hours a driver drives in a game day, and spends at each load
ADVANCE, EARLY, LATE_MOST = .1, .05, 10                   # of the price: paid at the start, and for finishing a day early; late days until it's lost
SOON, CLOSE = 2, 3                                        # game days before the deadline, and before it's lost, that managers are warned
LATE_COST, SPARE = .02, 1.15                              # of a stage's pay for a late day; time lost to rests, shops and traffic
EMPTY = 30                                                # % of the way driven empty again, unless the reader says otherwise
FUEL_L, FUEL_PRICE, WEAR = .35, 1.0, .05                  # a km's usual costs, until the company has its own

# what a stage needs -> the cargo in each game, all of it in the base games
CARGO = {
    "gravel": {"ats": "gravel", "ets2": "gravel"}, "sand": {"ats": "sand", "ets2": "sand"}, "stones": {"ats": "stones", "ets2": "stones"},
    "cement": {"ats": "cement", "ets2": "cement"}, "blocks": {"ats": "conc_barr", "ets2": "bricks"}, "concrete": {"ats": "ctubes", "ets2": "concr_beams2"},
    "steel": {"ats": "wire_rod", "ets2": "metal_beams"}, "pipes": {"ats": "pipes", "ets2": "iron_pipes"}, "bigpipes": {"ats": "largetubes", "ets2": "largetubes"},
    "lumber": {"ats": "lumber", "ets2": "lumber"}, "glass": {"ats": "glass", "ets2": "glass"}, "roof": {"ats": "roof_tiles", "ets2": "roof_tiles"},
    "panels": {"ats": "ins_panel", "ets2": "sandwch_pnls"}, "scaffold": {"ats": "scaffolding", "ets2": "scaffoldings"},
    "vents": {"ats": "ventilation", "ets2": "vent_tube"}, "cable": {"ats": "cable", "ets2": "hi_volt_cabl"},
    "power": {"ats": "generator_c", "ets2": "diesel_gen"}, "digger": {"ats": "excavator", "ets2": "excavator"},
    "loader": {"ats": "digger500", "ets2": "digger500"}, "tower": {"ats": "windml_tube", "ets2": "windml_tube"}, "nacelle": {"ats": "windml_eng", "ets2": "windml_eng"},
}
OWN = {(game, CARGO[need][game]): good for need, good in (("lumber", "lumber"), ("steel", "steel")) for game in ("ats", "ets2")}      # cargo of a line -> what the Cargo Market calls it
SITE_PLUS = .05                                           # what a site pays for it over the city's price, and there's no market fee
WALL = 60                                                 # finished projects on the wall
# kind -> (size, icon, name, ((stage, what it needs), ...))
KINDS = {
    "warehouse": (1, "🏬", "Warehouse", (("Groundwork", ("digger", "gravel", "cement")), ("Building", ("steel", "panels")))),
    "road": (1, "🛣️", "Road repair", (("Groundwork", ("loader", "gravel")), ("New surface", ("sand", "stones", "blocks")))),
    "houses": (1, "🏘️", "Housing estate", (("Foundations", ("digger", "cement", "blocks")), ("Houses", ("lumber", "roof")))),
    "bridge": (2, "🌉", "Road bridge", (("Foundations", ("digger", "gravel", "cement")), ("Steelwork", ("steel", "scaffold")), ("Road deck", ("concrete", "blocks", "sand")))),
    "solar": (2, "☀️", "Solar park", (("Groundwork", ("loader", "gravel")), ("Frames", ("steel", "glass")), ("Power", ("cable", "power")))),
    "hospital": (2, "🏥", "Hospital", (("Foundations", ("digger", "cement", "gravel")), ("Building", ("steel", "blocks", "panels")), ("Fitting out", ("glass", "vents", "power")))),
    "stadium": (3, "🏟️", "Stadium", (("Foundations", ("digger", "gravel", "cement")), ("Steelwork", ("steel", "scaffold")), ("Stands and roof", ("concrete", "panels")), ("Fitting out", ("glass", "vents", "cable")))),
    "wind": (3, "🌬️", "Wind farm", (("Access roads", ("loader", "gravel", "stones")), ("Foundations", ("cement", "steel")), ("Turbines", ("tower", "nacelle")), ("Power", ("cable", "power")))),
    "airport": (3, "🛫", "Airport terminal", (("Groundwork", ("digger", "gravel", "bigpipes")), ("Building", ("steel", "concrete")), ("Roof and front", ("panels", "glass")), ("Fitting out", ("vents", "cable", "power")))),
    "rehomes": (1, "🏚️", "Rebuilding homes", (("Clearing up", ("loader", "power")), ("Repairs", ("lumber", "roof", "panels")))),
    "reroads": (2, "🚧", "Rebuilding roads", (("Clearing up", ("digger", "gravel")), ("New surface", ("stones", "blocks", "sand")), ("Power", ("cable", "power")))),
    "retown": (3, "🏙️", "Rebuilding a town", (("Clearing up", ("digger", "loader", "gravel")), ("Homes", ("lumber", "roof", "panels")), ("Roads", ("stones", "concrete", "blocks")), ("Power", ("cable", "power")))),
}
REBUILD = {1: "rehomes", 2: "reroads", 3: "retown"}       # after a world event, by size: never among the usual ones
RUINS = ("hurricane", "flood", "wildfire", "tornado", "earthquake", "landslide", "volcano")
URGENT = 1.2
HELP = ("County Relief Fund", "Disaster Recovery Office", "Rebuild Together")


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table, col, kind in COLUMNS:
        if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    c.commit()
    from . import joint
    joint.init()


def on():
    return db.setting("bigprojects_on", "0") == "1"


# ------------------------------------------------------------------------------------------------ new projects
def finished(size=None):
    return db.val("SELECT COUNT(*) FROM big_projects WHERE status='done'" + (" AND size=?" if size else ""), (size,) if size else (), 0) or 0


def sizes():
    """The sizes the company may bid on."""
    out = [1]
    for s in (2, 3):
        if finished(s - 1) < NEEDS:
            break
        out.append(s)
    return out


def driver_days(lines, empty=EMPTY):
    """Game days of work for one driver: the drive, part of it back empty, and the time at each load."""
    from .trips import SPEED_KMH
    return sum(x["loads"] * (x["km"] * (1 + empty / 100) / SPEED_KMH + LOAD_H) for x in lines) / WORK_H


def _places(game):
    """({city id: city}, {city id: its companies' ids}, {company id: name}), only cities the game has, map mods included."""
    from . import mapmods
    lists = cm._lists()
    at = {k: set(v) for k, v in lists.get("depots", {}).get(game, {}).items()}
    names = {c["id"]: c["name"] for c in lists.get("companies", {}).get(game, [])}
    for r in mapmods.rows(game):
        at.setdefault(r["city_id"], set()).add(r["company_id"])
        names.setdefault(r["company_id"], r["company"])
    return {c["city_id"]: c for c in cm.cities().values() if c["game"] == game}, at, names


def _km(game, a, b):
    from . import cargoroutes
    try:
        return cargoroutes._table(game).km(a, b)[0]
    except Exception:  # noqa: BLE001  # cities the map doesn't know
        log.debug("big projects: no distance", exc_info=True)
        return None


def _source(game, cargo, city_id, cities, at, rng):
    """(city id, company id, km) a load of this cargo can come from, or None."""
    ships = set(cargo["out"])
    could = [c for c in cities if c != city_id and at.get(c, set()) & ships]
    rng.shuffle(could)
    best = None
    for c in could[:60]:
        km = _km(game, c, city_id)
        if km is None:
            continue
        if NEAR[0] <= km <= NEAR[1]:
            best = (c, km)
            break
        if km > NEAR[0] and (best is None or km < best[1]):
            best = (c, km)
    return (best[0], rng.choice(sorted(at[best[0]] & ships)), best[1]) if best else None


def _split(total, n, rng):
    """total in n parts of at least 1, not all the same."""
    cuts = sorted(rng.sample(range(1, total), n - 1))
    even = [total // n + (i < total % n) for i in range(n)]
    odd = [b - a for a, b in zip([0, *cuts], [*cuts, total])]
    out = [max(1, round((a * 3 + b) / 4)) for a, b in zip(even, odd)]
    out[out.index(max(out))] += total - sum(out)
    return out


def _bidders(game, rng, busy=()):
    """The rivals that want a project, filled up with local haulers when the company has few or none."""
    from . import rivals
    n = rng.randint(*RIVALS)
    names = [r["name"] for r in rivals.active(game) if r["name"] not in busy]
    names = rng.sample(names, min(n, len(names)))
    return names + rng.sample(LOCALS, max(0, min(RIVALS[0], n) - len(names)))


def post(game, now_min, rng=None, size=None, event=None, inside=()):
    """A customer puts a project up for bids. Returns its id, or None when no city can take it. event: rebuild after it, in one of the cities inside."""
    from . import tenders
    rng = rng or random.Random()  # nosec B311  # game randomness, not security
    made = cm._lists().get("projects", {}).get(game) or {}
    names = {c["id"]: c["name"] for c in cm._lists().get(game, [])}
    cities, at, companies = _places(game)
    size = size or rng.choice(sizes())
    busy = {(r["kind"], r["city_id"]) for r in db.q("SELECT kind, city_id FROM big_projects WHERE status IN ('open','won')")}
    kinds, spots = [REBUILD[size]] if event else [k for k, v in KINDS.items() if v[0] == size and k not in REBUILD.values()], [c for c in cities if not event or c in inside]
    from . import rivals
    slow = {r["name"] for r in rivals.slowed(event["id"])} if event else ()
    up = {k for k, _c in busy}
    rng.shuffle(kinds)
    kinds.sort(key=lambda k: k in up)                     # something else than what's on offer already, when there is
    rng.shuffle(spots)
    for kind in kinds:
        stages = KINDS[kind][3]
        need = [(i, CARGO[x][game]) for i, (_n, what) in enumerate(stages) for x in what]
        if any(c not in made for _i, c in need):
            continue
        takes = [c for c in spots if (kind, c) not in busy and all(at.get(c, set()) & set(made[x]["in"]) for _i, x in need)]
        for city_id in takes[:8]:
            loads = _split(rng.randint(*SIZES[size][1]), len(need), rng)
            lines, site = [], {}
            for (stage, cargo), n in zip(need, loads):
                src = _source(game, made[cargo], city_id, cities, at, rng)
                if not src:
                    break
                to = sorted(at[city_id] & set(made[cargo]["in"]))
                to = next((c for c in to if c in site), None) or rng.choice(to)       # the same receiver as often as possible
                site[to] = True
                lines.append({"stage": stage, "cargo_id": cargo, "cargo": names.get(cargo, cargo), "loads": n, "from_city_id": src[0], "from_city": cities[src[0]]["city"],
                              "from_company": companies.get(src[1], src[1]), "to_company": companies.get(to, to), "km": round(src[2], 1)})
            if len(lines) < len(need):
                continue
            city, now = cities[city_id], time.time()
            worth = sum(x["loads"] * x["km"] for x in lines) * tenders.base_rate(game)
            pid = db.insert("big_projects", game=game, kind=kind, size=size, client=rng.choice(HELP if event else ENERGY if kind in ("solar", "wind") else CLIENTS), city_id=city_id, city=city["city"], region=city["region"], loads=sum(loads),
                            days=max(5, round(driver_days(lines) * rng.uniform(*SIZES[size][2]) + 1)), est=max(500, round(worth * SHARE * (URGENT if event else 1) * rng.uniform(.95, 1.1), -2)), event_id=event["id"] if event else None,
                            closes=now_min + OPEN_DAYS * gametime.DAY, created_at=now)
            for x in lines:
                db.insert("big_project_lines", project_id=pid, **x)
            for b in _bidders(game, rng, slow):
                db.insert("big_project_bids", project_id=pid, bidder=b, amount=None, created_at=now)
            return pid
    return None


def rebuild(e, rng=None):
    """The worst is over: part of a world event's area has to be rebuilt. Once for each event; returns the project's id or None."""
    if not on() or e["kind"] not in RUINS or e["project"] is not None:
        return None
    from . import worldevents as we
    regions = we._by_region(e["game"])
    inside = {c["city_id"] for r in we.json.loads(e["places"]) for c in regions.get(r, [])}
    pid = None
    for size in range(min(e["strength"], max(sizes())), 0, -1):
        pid = pid or post(e["game"], cm.state()["minute"], rng, size, e, inside)
    db.update("world_events", e["id"], project=pid or 0)
    if pid:
        p = db.one("SELECT * FROM big_projects WHERE id=?", (pid,))
        _tell(f"🏗️ {we.area(e)} has to be rebuilt. A project is up for bids: {title(p)}, {p['loads']} loads.", "info", game=e["game"])
    return pid


def rebuilding(e):
    """The project that rebuilds after an event, for its card: {id, icon, name, city, loads, status, got}, or None."""
    p = db.one("SELECT * FROM big_projects WHERE id=?", (e["project"],)) if e["project"] else None
    return {"id": p["id"], "icon": KINDS[p["kind"]][1], "name": KINDS[p["kind"]][2], "city": p["city"], "loads": p["loads"], "status": p["status"],
            "got": db.val("SELECT SUM(done) FROM big_project_lines WHERE project_id=?", (p["id"],), 0) or 0} if p else None


# ------------------------------------------------------------------------------------------------ bidding
def title(p):
    return f"{KINDS[p['kind']][2]}, {p['city']}"


def edge():
    """What our bid counts as, against its amount: up to 5% less for delivering on time, 1% for each project finished (3 at most)."""
    from . import tenders
    return 1 - max(0, (tenders.on_time_pct() or 0) - 80) / 20 * .05 - min(3, finished()) * .01


def _usual(p, name):
    """What a rival bids on this project on average: a big one can go a little lower."""
    share = db.val("SELECT share FROM rivals WHERE name=? AND game=?", (name, p["game"]), 0) or 0
    return p["est"] * (1 - min(share, .5) * .2)


def rivals_on(p):
    return [r["bidder"] for r in db.q("SELECT bidder FROM big_project_bids WHERE project_id=? AND bidder!=? ORDER BY bidder", (p["id"], US))]


def rival_bid(usual, rng):
    return usual * min(FAR[1], max(FAR[0], rng.gauss(1, SPREAD)))


def chance(amount, usuals, edge_):
    """How likely this price is to beat every rival (0 to 1)."""
    p = 1.0
    for usual in usuals:
        x = amount * edge_ / usual
        p *= 1.0 if x < FAR[0] else 0.0 if x >= FAR[1] else (1 - math.erf((x - 1) / SPREAD / math.sqrt(2))) / 2
    return p


def limits(p):
    return round(p["est"] * BID_RANGE[0]), round(p["est"] * BID_RANGE[1])


def _open(pid):
    p = db.one("SELECT * FROM big_projects WHERE id=?", (pid,))
    return p if p and on() and p["status"] == "open" and p["closes"] > cm.state()["minute"] else None


def won():
    return db.val("SELECT COUNT(*) FROM big_projects WHERE status='won'", (), 0) or 0


def bid(pid, amount, uid):
    """Our price for a project; a new one replaces the old. Returns (ok, message)."""
    from .reports import money_txt
    p = _open(pid)
    if not p:
        return False, "Bidding on that project has closed."
    if won() >= MAX_ACTIVE:
        return False, f"The company already has {MAX_ACTIVE} projects. Finish one first."
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return False, "Type your price as a number."
    lo, hi = limits(p)
    if not lo <= amount <= hi:
        return False, f"The customer only looks at prices from {money_txt(lo)} to {money_txt(hi)}."
    db.ex("INSERT OR REPLACE INTO big_project_bids(project_id, bidder, amount, created_at) VALUES (?,?,?,?)", (pid, US, round(amount, 2), time.time()))
    db.audit(uid, "project bid", f"{title(p)}: {money_txt(amount)}")
    return True, f"Bid of {money_txt(amount)} placed. You can change it until bidding closes."


def withdraw(pid, uid):
    p = _open(pid)
    if not p:
        return False, "Bidding on that project has closed."
    db.ex("DELETE FROM big_project_bids WHERE project_id=? AND bidder=?", (pid, US))
    db.audit(uid, "project bid withdrawn", title(p))
    return True, "Bid withdrawn."


def give_back(pid, uid):
    """A won project whose work hasn't begun goes back to the customer, with what was paid at the start."""
    with bank.lock:
        _work_one(pid, False)
        p = db.one("SELECT * FROM big_projects WHERE id=?", (pid,))
        if p and p["status"] == "won" and begun(pid):
            return False, "The work on that project has begun, so it can't be given back."
        if not p or not _claim("UPDATE big_projects SET status='returned' WHERE id=? AND status='won'", (pid,)):
            return False, "That project can't be given back."
        _pay(p, "back", -paid(pid), f"Project given back: {title(p)}")
        _call_off(pid)
    db.audit(uid, "project given back", title(p))
    return True, "Project given back, with the money paid at the start."


def _claim(sql, args):
    """An UPDATE that must happen once: True when it changed a row."""
    c = db.conn()
    cur = c.execute(sql, args)
    c.commit()
    return cur.rowcount == 1


def _tell(text, kind, game=None):
    from .auth import follows
    cond, args = follows(game) if game else ("", ())
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'" + cond, args):        # nosec B608  # follows() is a fixed fragment
        db.notify(r["id"], text, "/projects", kind)


def _close(p, rng):
    """Bidding is over: the rivals name their price, the best one wins."""
    from .reports import money_txt
    now, ours, e = time.time(), None, edge()
    bids = []
    for b in db.q("SELECT * FROM big_project_bids WHERE project_id=?", (p["id"],)):
        if b["bidder"] == US:
            ours = b["amount"]
            continue
        amount = round(rival_bid(_usual(p, b["bidder"]), rng), -1)
        db.ex("UPDATE big_project_bids SET amount=? WHERE project_id=? AND bidder=?", (amount, p["id"], b["bidder"]))
        bids.append((amount, amount, b["bidder"]))
    if ours is not None and won() < MAX_ACTIVE:
        bids.append((ours * e, ours, US))
    best = min(bids, key=lambda b: b[0]) if bids else (0, None, None)
    status = "won" if best[2] == US else "lost" if ours is not None else "missed"
    if not _claim("UPDATE big_projects SET status=?, winner=?, our_bid=?, win_bid=?, decided_at=? WHERE id=? AND status='open'", (status, best[2], ours, best[1], now, p["id"])):
        return
    if status == "won":
        db.update("big_projects", p["id"], start_min=cm.state()["minute"])
        _tell(f"🏗️ You won a project: {title(p)}, for {money_txt(ours)}. {money_txt(shares(dict(p, our_bid=ours))[0])} of it is paid now.", "success")
        from .economy import webhook
        webhook("achievement", f"🏗️ Won a big project: **{title(p)}**, {p['loads']} loads")
    elif status == "lost":
        _tell(f"You lost a project: {title(p)}. It went to {best[2]} for {money_txt(best[1])}, and your price was {money_txt(ours)}.", "info")


def process(rng=None):
    """From the background loop, after the market moved its clock on: close bidding, and one new project a game day until
    OFFERS are up (all at once the first time)."""
    with bank.lock:                                        # a page and the background loop never do this at once
        if on():
            _process(rng or random.Random())  # nosec B311  # game randomness, not security
        work()


def _process(rng):
    s = cm.state()
    for p in db.q("SELECT * FROM big_projects WHERE status='open' AND closes<=?", (s["minute"],)):
        _close(p, rng)
    last = db.setting("bigprojects_day", "")
    if last == str(s["day"]):
        return
    db.set_setting("bigprojects_day", str(s["day"]))
    n = OFFERS - (db.val("SELECT COUNT(*) FROM big_projects WHERE status='open' AND event_id IS NULL", (), 0) or 0)
    games = cm.games()
    made = [post(rng.choice(games), s["minute"], rng) for _ in range(min(n, OFFERS if not last else 1))]
    new = [db.one("SELECT * FROM big_projects WHERE id=?", (x,)) for x in made if x]
    if len(new) == 1:
        _tell(f"🏗️ A new project is up for bids: {title(new[0])}, {new[0]['loads']} loads.", "info")
    elif new:
        _tell(f"🏗️ {len(new)} projects are up for bids.", "info")


# ------------------------------------------------------------------------------------------------ the work
def _loads(pid):
    """A project's loads that aren't counted yet, each with now: "waiting" (nobody has it), "claimed", "moving", "review" (delivered,
    a manager has to approve it), "done" (delivered, to be counted) or "off" (cancelled, lost or rejected)."""
    return waiting("big_project_loads l", "l.project_id=? AND l.done=0", (pid,))


def waiting(table, where, args):
    """The same for any table (l) that keeps loads by their contract_id: relief loads too (relief.py)."""
    from . import crewloads
    rows = db.q(f"""SELECT l.*, c.status, c.job_id, c.assigned_user_id, c.crew_id, c.cargo, c.source_city, c.game_slot, c.link_by, c.link_taken, j.status job, t.id trip, COALESCE(u.display_name, k.name) who
                   FROM {table} JOIN contracts c ON c.id=l.contract_id LEFT JOIN jobs j ON j.id=c.job_id LEFT JOIN users u ON u.id=c.assigned_user_id
                   LEFT JOIN crew k ON k.id=c.crew_id LEFT JOIN crew_trips t ON t.contract_id=c.id AND t.status='going'
                   WHERE {where} ORDER BY l.contract_id""", args)  # nosec B608  # fixed fragments from the code; every value is a ? parameter
    for x in rows:
        waits = x["status"] in ("open", "assigned")
        if x["job"] == "in_progress" or x["trip"]:
            x["now"] = "moving"                                # also one whose contract was cancelled or closed on the way
        elif waits:
            x["now"] = "claimed" if x["status"] == "assigned" else "waiting"
        elif x["job"] in ("delivered", "pending_review"):
            x["now"] = "done" if x["job"] == "delivered" else "review"
        else:
            x["now"] = "done" if x["status"] == "completed" and not x["job_id"] and (x["link_by"] or crewloads.job(x["contract_id"])) else "off"
    return rows


def brought(c):
    """Whether a closed contract was really hauled: "done", "review" (waiting for approval) or "no"."""
    from . import crewloads
    st = db.val("SELECT status FROM jobs WHERE id=?", (c["job_id"],)) if c["job_id"] else None
    return "done" if st == "delivered" or (not c["job_id"] and crewloads.job(c["id"])) else "review" if st in ("pending_review", "in_progress") else "no"


def begun(pid):
    """Whether a load of a project was delivered or is on the road, or a linked company has one."""
    return bool(db.val("SELECT 1 FROM big_project_lines WHERE project_id=? AND done>0", (pid,))) or any(x["now"] in ("moving", "review", "done") or (x["now"] == "claimed" and x["link_by"]) for x in _loads(pid))


def _drop(x):
    """Take back a load nobody is driving. The company's own cargo goes back into storage."""
    o = _own_order(x["contract_id"])
    if o:
        cm._put_back(o)                                    # calls the contract off too, and tells its driver
        return
    db.ex("UPDATE contracts SET status='cancelled' WHERE id=? AND status IN ('open','assigned')", (x["contract_id"],))
    if x["assigned_user_id"] and x["status"] == "assigned":
        db.notify(x["assigned_user_id"], f"Contract #{x['contract_id']} isn't needed any more: the cargo is all taken care of.", "/dispatch", "info")


def _call_off(pid):
    for x in _loads(pid):
        if x["now"] in ("waiting", "claimed"):
            _drop(x)


def shares(p, lines=None):
    """How a price is paid: (at the start, [for each stage], for finishing early)."""
    lines = lines or db.q("SELECT stage, loads FROM big_project_lines WHERE project_id=?", (p["id"],))
    n, price = len(KINDS[p["kind"]][3]), p["our_bid"] or 0
    first = round(price * ADVANCE, 2)
    rest, all_ = round(price - first, 2), sum(x["loads"] for x in lines) or 1
    out = [round(rest * sum(x["loads"] for x in lines if x["stage"] == i) / all_, 2) for i in range(n)]
    last = max((x["stage"] for x in lines), default=n - 1)
    out[last] = round(out[last] + rest - sum(out), 2)                   # the odd cent
    return first, out, round(price * EARLY, 2)


def late_days(p, minute):
    """The late days begun, 0 when it's still in time."""
    return max(0, math.ceil((minute - p["start_min"]) / gametime.DAY - p["days"] - 1e-6))


def paid(pid):
    """What a project has paid so far, late days off."""
    return round(db.val("SELECT SUM(amount - taken) FROM big_project_pays WHERE project_id=?", (pid,), 0) or 0, 2)


def _pay(p, part, amount, text, late=0, always=False):
    """Book one part of a project's price, once. Returns (what came in, what lateness took), or None when it was booked before."""
    if not amount and not always:
        return None
    c, now, taken = db.conn(), time.time(), round(amount * min(1, late * LATE_COST), 2)
    with c:
        if not c.execute("INSERT OR IGNORE INTO big_project_pays(project_id, part, amount, taken, late, created_at) VALUES (?,?,?,?,?,?)", (p["id"], part, amount, taken, late, now)).rowcount:
            return None
        cm._line(c, "project pay", amount, text, now)
        cm._line(c, "project penalty", -taken, f"Project late by {late} game days: {title(p)}", now)
    return round(amount - taken, 2), taken


def _settle(p, lines, stage, minute):
    """Pay what's due: the part at the start, and every finished stage. Returns [(came in, taken)] of the stages paid just now."""
    from . import joint
    first, each, _early = shares(p, lines)
    theirs = joint.given(p["id"])                                       # what linked companies were paid for their loads
    _pay(p, "start", first, f"Project start: {title(p)}")
    late, n = late_days(p, minute), len(each)
    return [x for x in (_pay(p, f"stage{i}", max(0, round(each[i] - theirs.get(i, 0), 2)), f"Project stage {i + 1} of {n}: {title(p)}", late, i in theirs) for i in range(min(stage, n))) if x]


# ------------------------------------------------------------------------------------------------ the company's own cargo
def _own_order(cid):
    return db.one("SELECT o.* FROM cargo_loads l JOIN cargo_orders o ON o.id=l.order_id WHERE l.contract_id=? AND o.project_line!=0", (cid,))


def own_sources(p, x):
    """The company's storage a line's cargo could come from: [{city_id, city, have}], the fullest first. Empty when it isn't cargo it can keep."""
    from . import supplydeals
    good = OWN.get((p["game"], x["cargo_id"]))
    return supplydeals.sources({"good": good, "game": p["game"], "city_id": p["city_id"]}) if good else []


def _own_next(p, x):
    """(the storage the next load of a line comes from, its tons), or (None, 0) when the supplier sends it."""
    from . import supplyruns
    good, src = OWN.get((p["game"], x["cargo_id"])), supplyruns._at(p["game"], x["own_from"]) if x["own_from"] else None
    if not good or not src:
        return None, 0
    n = min(cm.trailer_tons(good, p["game"]), cm.room(src, cm.GOODS[good]["kind"]))
    return (src, n) if n > cm.CRUMB and supplyruns._stock(src["id"], good) >= n - cm.CRUMB else (None, 0)


def own_load(line_id):
    """What a contract for a line's own cargo says (cargomarket._post)."""
    x = db.one("SELECT * FROM big_project_lines WHERE id=?", (line_id,))
    p = db.one("SELECT * FROM big_projects WHERE id=?", (x["project_id"],))
    return {"project_id": p["id"], "title": title(p), "notes": _stage_note(p, x), "cargo": x["cargo"], "cargo_id": x["cargo_id"], "to_company": x["to_company"]}


def site_price(o, s):
    """What a ton of an order brings at its site today, or None when the project is over."""
    if not db.val("SELECT 1 FROM big_project_lines x JOIN big_projects p ON p.id=x.project_id WHERE x.id=? AND p.status='won'", (o["project_line"],)):
        return None
    return round(cm.city_price(o["good"], f"{o['game']}:{o['to_id']}", s) * cm.quality(o["good"], cm.age(o)) * (1 + SITE_PLUS), 2)


def _tidy_own():
    """Own cargo whose load was cancelled, or closed without a delivery, goes back into storage. One on the road, or delivered
    but not sold yet (cargomarket._follow does that), stays."""
    for o in db.q("SELECT * FROM cargo_orders WHERE project_line!=0"):
        if not db.val("""SELECT 1 FROM cargo_loads l JOIN contracts c ON c.id=l.contract_id LEFT JOIN jobs j ON j.id=c.job_id LEFT JOIN crew_trips t ON t.contract_id=c.id AND t.status='going'
                         WHERE l.order_id=? AND (c.status IN ('open','assigned') OR j.status='in_progress' OR t.id IS NOT NULL OR (c.status='completed' AND l.state='open'))""", (o["id"],)):
            cm._put_back(o)


def set_own(pid, line_id, city_id, uid):
    """Where a line's cargo comes from: the company's storage in a city, or "" for the supplier. Returns (ok, message)."""
    with bank.lock:
        p = db.one("SELECT * FROM big_projects WHERE id=? AND status='won'", (pid,))
        x = db.one("SELECT * FROM big_project_lines WHERE id=? AND project_id=?", (line_id, pid))
        if not p or not x:
            return False, "That project isn't running."
        at = next((s for s in own_sources(p, x) if s["city_id"] == city_id), None)
        if city_id and not at:
            return False, "Pick one of your storages for that cargo."
        db.update("big_project_lines", line_id, own_from=city_id)
        for load in _loads(pid):
            if load["line_id"] == line_id and load["now"] == "waiting" and not load["game_slot"]:
                _drop(load)                                # posted again from the new place
        _work_one(pid, on())
    db.audit(uid, "project cargo", f"#{pid}: {x['cargo']} from {at['city'] if at else x['from_city']}")
    return True, f"Saved. {x['cargo']} comes from your storage in {at['city']} when there's a full trailer of it." if at else f"Saved. {x['cargo']} comes from {x['from_city']} again."


# ------------------------------------------------------------------------------------------------ the crew
def crew_ids(p):
    return [int(v) for v in (p["crew"] or "").split(",") if v.isdecimal()]


def crew_choices(p):
    """The crew drivers with a truck in the project's game: [{id, name, on}]."""
    from . import crewloads
    has = set(crew_ids(p))
    return [{"id": d["id"], "name": d["name"], "on": d["id"] in has} for d in crewloads.choices() if d["game"] == p["game"]]


def _give_crew(p):
    """Waiting loads for the picked crew drivers who have none given to them. Returns how many were given."""
    from . import crewloads, crewtrips
    given, picked = 0, set(crew_ids(p))
    if not picked:
        return 0
    waits = [x["contract_id"] for x in _loads(p["id"]) if x["now"] == "waiting" and not x["game_slot"]]      # not one somebody has in their game
    for d in crewloads.choices():
        if not waits:
            break
        if d["id"] not in picked or d["game"] != p["game"] or db.val("SELECT 1 FROM contracts WHERE crew_id=? AND status='assigned'", (d["id"],)):
            continue
        if crewtrips._blocked(db.val("SELECT truck_id FROM crew WHERE id=?", (d["id"],)))[1] in ("home", "truck", "shop"):
            continue
        for cid in waits:
            if crewloads.give(cid, d["id"], p["crew_by"])[0]:
                waits.remove(cid)
                given += 1
                break
    return given


def set_crew(pid, ids, uid):
    """The crew drivers that haul for a project. Returns (ok, message)."""
    from . import crewloads
    with bank.lock:
        p = db.one("SELECT * FROM big_projects WHERE id=? AND status='won'", (pid,))
        if not p:
            return False, "That project isn't running."
        can = {d["id"]: d["name"] for d in crew_choices(p)}
        ids = [i for i in can if i in ids]
        gone = set(crew_ids(p)) - set(ids)
        db.update("big_projects", pid, crew=",".join(map(str, ids)), crew_by=uid)
        for x in _loads(pid):
            if x["now"] == "claimed" and x["crew_id"] in gone:
                crewloads.release(x["contract_id"])
        _work_one(pid, on())
    db.audit(uid, "project crew", f"#{pid}: {', '.join(can[i] for i in ids) or 'nobody'}")
    return True, f"Saved. These crew drivers haul for the project now: {', '.join(can[i] for i in ids)}." if ids else "Saved. No crew driver takes this project's loads by themselves."


# ------------------------------------------------------------------------------------------------ posting
def _stage_note(p, x):
    stages = KINDS[p["kind"]][3]
    return f"Stage {x['stage'] + 1} of {len(stages)}: {stages[x['stage']][0]}"


def _post_load(p, x):
    """One load of a line, as a contract in Dispatch: out of the company's own storage when that's picked and has a trailer of it."""
    src, tons = _own_next(p, x)
    if src:
        cm.move(None, src, None, OWN[(p["game"], x["cargo_id"])], tons, deal={"id": 0, "line": x["id"], "city_id": p["city_id"], "city": p["city"], "region": p["region"], "company": x["to_company"]})
        return
    c = db.conn()
    with c:
        k = c.execute("INSERT INTO contracts(title, game, source_city, source_city_id, source_company, destination_city, destination_city_id, destination_company, cargo, cargo_id, bonus, notes, created_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)",
                      (title(p), p["game"], x["from_city"], x["from_city_id"], x["from_company"], p["city"], p["city_id"], x["to_company"], x["cargo"], x["cargo_id"],
                       _stage_note(p, x), time.time())).lastrowid
        c.execute("INSERT INTO big_project_loads(contract_id, project_id, line_id) VALUES (?,?,?)", (k, p["id"], x["id"]))


def work():
    """See what became of every won project's loads, move on to the next stage, and post what's due. Called under the lock."""
    db.ex("DELETE FROM big_project_loads WHERE contract_id NOT IN (SELECT id FROM contracts)")      # all data cleared: their numbers are used again
    _tidy_own()
    minute, seen = cm.state()["minute"], db.setting_f("bigprojects_clock", -1)
    if not on() and 0 <= seen < minute:                        # off: no loads are posted, so the deadline waits
        db.ex("UPDATE big_projects SET start_min=start_min+? WHERE status='won'", (minute - seen,))
    if seen != minute:
        db.set_setting("bigprojects_clock", str(minute))
    for r in db.q("SELECT id FROM big_projects WHERE status='won' ORDER BY id"):
        _work_one(r["id"], on())


def _work_one(pid, posting):
    from .reports import money_txt
    p, minute = db.one("SELECT * FROM big_projects WHERE id=? AND status='won'", (pid,)), cm.state()["minute"]
    if not p:
        return
    if p["start_min"] is None:                                 # won before the loads were there
        p["start_min"] = minute
        db.update("big_projects", pid, start_min=p["start_min"])
    c, loads = db.conn(), _loads(pid)
    for x in loads:
        if x["own"] and x["now"] in ("waiting", "claimed") and not _own_order(x["contract_id"]):
            _drop(x)                                           # opened again after its cargo went back into storage
            x["now"] = "off"
        if x["now"] == "done":
            with c:
                if c.execute("UPDATE big_project_loads SET done=1 WHERE contract_id=? AND done=0", (x["contract_id"],)).rowcount:
                    c.execute("UPDATE big_project_lines SET done=MIN(loads, done+1) WHERE id=?", (x["line_id"],))
    lines = db.q("SELECT * FROM big_project_lines WHERE project_id=? ORDER BY stage, id", (pid,))
    out = [x for x in loads if x["now"] in ("waiting", "claimed", "moving", "review")]
    for line in lines:                                         # a cancelled load that was opened again after another took its place
        have = [x for x in out if x["line_id"] == line["id"]]
        spare = len(have) - (line["loads"] - line["done"])
        for x in sorted((x for x in have if x["now"] in ("waiting", "claimed")), key=lambda x: (x["now"] == "claimed", -x["contract_id"]))[:max(0, spare)]:
            _drop(x)
            out.remove(x)
    stages = KINDS[p["kind"]][3]
    stage = min((x["stage"] for x in lines if x["done"] < x["loads"]), default=len(stages))
    came = _settle(p, lines, stage, minute)
    if stage >= len(stages):
        _finish(p, lines, minute)
        return
    if stage > p["stage"]:
        db.update("big_projects", pid, stage=stage)
        got, off = sum(x[0] for x in came), sum(x[1] for x in came)
        _tell(f"🏗️ A stage is finished: {title(p)}. It paid {money_txt(got)}{f', after {money_txt(off)} off for being late' if off else ''}. Stage {stage + 1} of {len(stages)} begins: {stages[stage][0]}.", "success")
    over = (minute - p["start_min"]) / gametime.DAY - p["days"]
    if over > LATE_MOST and not any(x["now"] == "review" for x in out):      # one waiting for approval may still finish it
        _lose(p, minute)
        return
    _warn(p, over, sum(x["loads"] - x["done"] for x in lines))
    if not posting:
        return
    here = [x for x in lines if x["stage"] == stage]
    _post_due(p, here)
    if _give_crew(p):
        _post_due(p, here)                                     # what the crew took makes room for the next ones


def _post_due(p, here):
    """Post loads of the current stage until so many wait as the project should have."""
    out = [x for x in _loads(p["id"]) if x["now"] in ("waiting", "claimed", "moving", "review")]
    n = {x["id"]: sum(o["line_id"] == x["id"] for o in out) for x in here}
    for _ in range(p["at_once"] - sum(o["now"] == "waiting" for o in out)):
        due = [x for x in here if x["done"] + n[x["id"]] < x["loads"]]
        if not due:
            break
        x = min(due, key=lambda x: (x["done"] + n[x["id"]]) / x["loads"])       # every cargo of the stage gets its turn
        _post_load(p, x)
        n[x["id"]] += 1


def _warn(p, over, left):
    """Tell the managers once when the deadline is near, once when it's past, and once when the project is almost lost."""
    level = 3 if over >= LATE_MOST - CLOSE else 2 if over > 0 else 1 if over >= -SOON else 0
    if level <= p["warned"] or not _claim("UPDATE big_projects SET warned=? WHERE id=? AND warned<?", (level, p["id"], level)):
        return
    if level == 1:
        _tell(f"⏰ A project is due soon: {title(p)}. Loads left: {left}. Game days left: {max(0, -over):.1f}.", "warning")
    elif level == 2:
        _tell(f"⏰ A project is late: {title(p)}. Loads left: {left}. Each late game day takes {LATE_COST:.0%} off a stage's pay.", "warning")
    else:
        _tell(f"⏰ You're about to lose a project: {title(p)}. Loads left: {left}. A rival gets it in {max(0, LATE_MOST - over):.1f} game days.", "error")


def _lose(p, minute):
    """Too late: the customer gives the rest to a rival. What was paid stays, and a load on the road still pays its freight."""
    from .reports import money_txt
    rival = db.val("SELECT bidder FROM big_project_bids WHERE project_id=? AND bidder!=? AND amount IS NOT NULL ORDER BY amount LIMIT 1", (p["id"], US)) or LOCALS[p["id"] % len(LOCALS)]
    if not _claim("UPDATE big_projects SET status='failed', winner=?, end_min=? WHERE id=? AND status='won'", (rival, minute, p["id"])):
        return
    _call_off(p["id"])
    _tell(f"🏗️ You were too late with a project: {title(p)}. {rival} hauls the rest, and you keep the {money_txt(paid(p['id']))} it paid.", "error")


def _finish(p, lines, minute):
    from .reports import money_txt
    early = minute <= p["start_min"] + (p["days"] - 1) * gametime.DAY
    if early:
        _pay(p, "early", shares(p, lines)[2], f"Project finished early: {title(p)}")
    if not _claim("UPDATE big_projects SET status='done', end_min=?, stage=? WHERE id=? AND status='won'", (minute, len(KINDS[p["kind"]][3]), p["id"])):
        return
    _tell(f"🏗️ A project is finished{' early' if early else ''}: {title(p)}. It paid {money_txt(paid(p['id']))} in all{', with the bonus' if early else ''}.", "success")
    from .economy import webhook
    webhook("achievement", f"🏗️ Finished a big project: **{title(p)}**, {p['loads']} loads")


def set_at_once(pid, n, uid):
    """How many of a project's loads wait in Dispatch at a time; 0 stops it. Returns (ok, message)."""
    if not 0 <= n <= AT_ONCE:
        return False, f"Pick 0 to {AT_ONCE} loads."
    with bank.lock:
        if not _claim("UPDATE big_projects SET at_once=? WHERE id=? AND status='won'", (n, pid)):
            return False, "That project isn't running."
        for x in [x for x in reversed(_loads(pid)) if x["now"] == "waiting"][:-n or None]:
            _drop(x)
        _work_one(pid, on())
    db.audit(uid, "project loads", f"#{pid}: {n} at a time")
    return True, "No more loads are posted for this project until you change it back." if not n else "Saved. Its loads are in Dispatch."


def mark(rows):
    """Set project on each contract that hauls for a running one: {id, icon, name, city, stage, of, stage_name}. For the Dispatch page."""
    at = {r["contract_id"]: r for r in db.q("""SELECT l.contract_id, p.id, p.kind, p.city, x.stage FROM big_project_loads l JOIN big_projects p ON p.id=l.project_id AND p.status IN ('won','done')
                                               JOIN big_project_lines x ON x.id=l.line_id""")}
    for c in rows:
        r = at.get(c["id"])
        kind = KINDS[r["kind"]] if r else None
        c["project"] = {"id": r["id"], "icon": kind[1], "name": kind[2], "city": r["city"], "stage": r["stage"] + 1, "of": len(kind[3]), "stage_name": kind[3][r["stage"]][0]} if r else None
        c["joint"] = db.val("SELECT id FROM big_joint WHERE uuid=? AND src=?", (c["link_project"], c["link_src"])) if c.get("link_project") and c["link_from"] else None


def running(cid):
    """Whether a contract is a load of a project that's under way, and nobody is driving it."""
    return bool(db.val("""SELECT 1 FROM big_project_loads l JOIN big_projects p ON p.id=l.project_id JOIN contracts c ON c.id=l.contract_id LEFT JOIN jobs j ON j.id=c.job_id
                          WHERE l.contract_id=? AND l.done=0 AND p.status='won' AND COALESCE(j.status,'')!='in_progress'""", (cid,)))


def leave_behind(c, src, contracts_off):
    """The company is bought by another one (buyout_merge.py): its projects stay behind, so their loads aren't wanted any more."""
    for r in src.execute("SELECT contract_id FROM big_project_loads WHERE done=0").fetchall():
        c.execute("UPDATE contracts SET status='cancelled' WHERE id=? AND status IN ('open','assigned') AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id=contracts.job_id AND j.status='in_progress')", (r[0] + contracts_off,))


# ------------------------------------------------------------------------------------------------ the review
def costs(game):
    """What a km costs and pays this company in that game, its own numbers where it has them: {fuel, wear, tolls, pay,
    avg, cargo, guess: [what is a usual number instead]}."""
    from . import advisor, nextload, roles
    r = nextload.rates(game)
    since = time.time() - 30 * 86400
    drivers = [x["id"] for x in db.q("""SELECT id FROM users u WHERE status='active' AND EXISTS (SELECT 1 FROM jobs j WHERE j.user_id=u.id AND j.game=? AND j.status='delivered'
                                      AND j.finished_at>=?)""", (game, since))]
    pays = [float(roles.pay_rate(u) or 0) for u in drivers]
    guess = [k for k, has in (("fuel", r["fuel"]), ("repairs", r["wear"]), ("pay per load", r["avg"])) if not has]
    return {"fuel": r["fuel"] or FUEL_L * FUEL_PRICE, "wear": r["wear"] or WEAR, "tolls": advisor._toll_per_km(), "pay": sum(pays) / len(pays) if pays else float(r["pay"] or 0),
            "avg": r["avg"] or db.setting_f("tender_base_rate", 1.8), "cargo": r["cargo"], "guess": guess, "drivers": max(1, len(drivers))}


def _round(v):
    step = 10 if v < 2000 else 50 if v < 20000 else 100
    return round(v / step) * step


def review(p, lines=None, c=None, empty=EMPTY, keep=0.0):
    """What a project means for this company and what to bid. empty: % of the way driven empty again. keep: the least the
    price should leave after costs. Returns a dict for the page."""
    lines = lines if lines is not None else db.q("SELECT * FROM big_project_lines WHERE project_id=? ORDER BY stage, id", (p["id"],))
    c = c or costs(p["game"])
    rows, freight, km = [], 0.0, 0.0
    for x in lines:
        own = c["cargo"].get(x["cargo"].lower())
        rate = own[0] if own and own[1] >= 3 else c["avg"]           # three loads of a cargo tell what it pays
        d = x["loads"] * x["km"]
        cost = d * (c["fuel"] + c["wear"]) * (1 + empty / 100) + d * (c["tolls"] + c["pay"])
        rows.append(dict(x, freight=rate * d, cost=cost, left=rate * d - cost))
        freight, km = freight + rate * d, km + d
    way = km * (1 + empty / 100)
    parts = [("Fuel", c["fuel"] * way), ("Repairs and wear", c["wear"] * way), ("Tolls", c["tolls"] * km), ("Driver pay", c["pay"] * km)]
    cost = sum(v for _n, v in parts)
    one = driver_days(lines, empty) * SPARE
    days = one / c["drivers"]                                         # what we need, with the drivers of the last 30 days
    late = max(0, days - p["days"])
    behind, cut = 0, 0.0                                              # the part of the price that lateness would eat: only stages that end late lose
    for i in sorted({x["stage"] for x in lines}):
        part = driver_days([x for x in lines if x["stage"] == i], empty) * SPARE / c["drivers"]
        behind += part
        cut += (1 - ADVANCE) * sum(x["loads"] for x in lines if x["stage"] == i) / sum(x["loads"] for x in lines) * LATE_COST * min(LATE_MOST, max(0, behind - p["days"]))
    need = (max(0.0, cost - freight) + max(0.0, keep)) / (1 - cut)      # under this the project isn't worth the miles
    lo, hi = limits(p)
    e, usuals = edge(), [_usual(p, r) for r in rivals_on(p)]
    floor = max(lo, need)
    grid = [floor + (hi - floor) * i / 400 for i in range(401)] if floor <= hi else []
    odds = lambda a: chance(a, usuals, e)  # noqa: E731
    # The freight can be earned on other loads too, so a price is judged by what it adds over the costs it has to cover.
    # Losing costs nothing and the next project comes along, so it only pays to win for more than NEXT.
    best = max(grid, key=lambda a: (odds(a) * (a - need - p["est"] * NEXT), a)) if grid else None

    def row(name, a):
        a = min(hi, max(lo, _round(a)))
        return {"name": name, "amount": a, "chance": round(odds(a) * 100), "late": a * cut, "profit": freight + a * (1 - cut) - cost}
    prices = []
    if best is not None and odds(best) > 0:
        safe = max((a for a in grid if odds(a) >= .9), default=None)
        high = max((a for a in grid if odds(a) >= .4), default=None)
        prices = [row("Suggested", best)]
        if safe and _round(safe) < _round(best):
            prices.insert(0, row("Safer", safe))
        if high and _round(high) > _round(best):
            prices.append(row("Higher", high))
    pick = next((x for x in prices if x["name"] == "Suggested"), None)
    # so late that the customer gives the rest to someone else
    if not pick or late > LATE_MOST:
        verdict = "leave"
    elif late > 0 or pick["chance"] < 25 or pick["profit"] <= 0:
        verdict = "careful"
    else:
        verdict = "good"
    return {"rows": rows, "parts": parts, "freight": freight, "cost": cost, "km": km, "way": way, "one": one, "days": days, "late": late, "drivers": c["drivers"], "spare": p["days"] - days,
            "need": need, "lo": lo, "hi": hi, "prices": prices, "pick": pick, "verdict": verdict, "guess": c["guess"], "edge": round((1 - e) * 100, 1), "bidders": len(usuals),
            "low": min(usuals, default=0) * (1 - 1.5 * SPREAD), "high": max(usuals, default=0) * (1 + 1.5 * SPREAD), "empty": empty, "keep": keep}


# ------------------------------------------------------------------------------------------------ the wall, and the map
def wall():
    """The finished projects, the last one first, each with who brought most of its loads: [{..., early, late, top, top_n}]."""
    gw, ga = game_sql("p.game")
    rows = db.q("SELECT p.*, (SELECT 1 FROM big_project_pays y WHERE y.project_id=p.id AND y.part='early') early FROM big_projects p WHERE p.status='done'" + gw + " ORDER BY p.end_min DESC, p.id DESC LIMIT ?", (*ga, WALL))  # nosec B608  # game_sql() is a fixed fragment
    top = {}
    for r in db.q("""SELECT l.project_id, COALESCE(u.display_name, k.name, c.link_taken) who, COUNT(*) n FROM big_project_loads l JOIN contracts c ON c.id=l.contract_id LEFT JOIN jobs j ON j.id=c.job_id
                     LEFT JOIN users u ON u.id=j.user_id LEFT JOIN crew k ON k.id=c.crew_id AND c.job_id IS NULL WHERE l.done=1 AND (COALESCE(u.id, k.id) IS NOT NULL OR c.link_by!='')
                     GROUP BY l.project_id, u.id, k.id, c.link_by ORDER BY n DESC, who"""):
        top.setdefault(r["project_id"], r)
    when = {r["project_id"]: r["at"] for r in db.q("SELECT project_id, MAX(created_at) at FROM big_project_pays GROUP BY project_id")}
    minute = cm.state()["minute"]
    for p in rows:
        _dress(p, minute)
        p.update(early=bool(p["early"]), late=p["to_go"] < 0, ended=when.get(p["id"]), top=(top.get(p["id"]) or {}).get("who"), top_n=(top.get(p["id"]) or {}).get("n", 0))
    return rows


def on_map(game):
    """The sites for the Fleet Map of one game: (running projects, [pins]). A pin: {x, z, text, r, color}."""
    from . import cargoroutes
    from .i18n import tr
    try:
        xy = cargoroutes._table(game).xy
    except Exception:  # noqa: BLE001  # no map of that game
        log.debug("big projects: no map", exc_info=True)
        return [], []
    minute, pins, running_ = cm.state()["minute"], [], []
    for p in db.q("SELECT * FROM big_projects WHERE game=? AND status IN ('won','done') ORDER BY status, id DESC LIMIT ?", (game, WALL)):
        at = xy.get(p["city_id"])
        _dress(p, minute)
        if p["status"] == "won":
            running_.append(p)
        if at:
            name = f"{p['icon']} {tr(p['name'])}"
            pins.append({"x": round(at[0]), "z": round(at[1]), **({"text": f"{name} · {p['got']}/{p['loads']}", "r": 9, "color": "#e0a23a"} if p["status"] == "won" else {"text": p["icon"], "r": 4, "color": "#2fb67c"})})
    from . import joint
    for p in joint.joined(game):
        at = xy.get(p["city_id"])
        running_.append(p)
        if at:
            pins.append({"x": round(at[0]), "z": round(at[1]), "text": f"{p['icon']} {tr(p['name'])} · {p['got']}/{p['loads']}", "r": 9, "color": "#e0a23a"})
    return running_, pins


@bp.route("/projects/map")
@login_required
def map_view():
    """The Fleet Map's sites, again (every minute while the page is open): {html, pins}."""
    from .auth import game_scope
    game = game_scope() or (request.args.get("game") if request.args.get("game") in ("ats", "ets2") else db.setting("default_game", "ats"))
    rows, pins = on_map(game)
    return {"html": render_template("_map_projects.html", projects=rows), "pins": pins}


# ------------------------------------------------------------------------------------------------ pages
def _dress(p, minute):
    size, icon, name, stages = KINDS[p["kind"]]
    p.update(icon=icon, name=name, stages=[s for s, _w in stages], size_name=SIZES[size][0], left=max(0, (p["closes"] - minute) / gametime.DAY),
             mine=db.val("SELECT amount FROM big_project_bids WHERE project_id=? AND bidder=?", (p["id"], US)))
    if p["status"] in ("won", "done", "failed"):
        parts = {r["stage"]: r for r in db.q("SELECT stage, SUM(loads) loads, SUM(done) done FROM big_project_lines WHERE project_id=? GROUP BY stage", (p["id"],))}
        p["steps"] = [{"name": s, "loads": parts[i]["loads"], "done": parts[i]["done"], "pct": round(100 * parts[i]["done"] / parts[i]["loads"])} for i, s in enumerate(p["stages"]) if i in parts]
        p["got"] = sum(s["done"] for s in p["steps"])
        p["spent"] = max(0, ((p["end_min"] or minute) - (minute if p["start_min"] is None else p["start_min"])) / gametime.DAY)
        p["to_go"] = p["days"] - p["spent"]
        had = {r["part"]: r for r in db.q("SELECT * FROM big_project_pays WHERE project_id=?", (p["id"],))}
        p["first"], each, p["bonus"] = shares(p)
        off = late_days(p, minute) * LATE_COST if p["status"] == "won" and p["start_min"] is not None else 0
        from . import joint
        theirs = joint.given(p["id"])
        for i, s in enumerate(p["steps"]):                        # every stage has loads, so this is its number
            b = had.get(f"stage{i}")
            s.update(paid=bool(b), taken=b["taken"] if b else 0, theirs=theirs.get(i, 0), pay=round(b["amount"] - b["taken"] if b else max(0, each[i] - theirs.get(i, 0)) * (1 - off), 2))
        p["paid"] = paid(p["id"])
        p["to_come"] = round(sum(s["pay"] for s in p["steps"] if not s["paid"]), 2) if p["status"] == "won" else 0
        p["lost_in"] = LATE_MOST + p["to_go"]
    return p


def under_way(game=None):
    """The running projects, dressed, the one due first at the top: for the Bills page and the in-game calendar."""
    minute = cm.state()["minute"]
    return sorted((_dress(p, minute) for p in db.q("SELECT * FROM big_projects WHERE status='won' AND start_min IS NOT NULL" + (" AND game=?" if game else ""), (game,) if game else ())), key=lambda p: p["to_go"])


@bp.route("/projects")
@login_required
def page():
    from .auth import can
    process()
    gw, ga = game_sql()
    minute = cm.state()["minute"]
    rows = [_dress(p, minute) for p in db.q("SELECT * FROM big_projects WHERE 1=1" + gw + " ORDER BY COALESCE(decided_at, 0) DESC, id DESC LIMIT 80", ga)]  # nosec B608  # game_sql() is a fixed fragment
    offers = [p for p in rows if p["status"] == "open" and p["left"] > 0]
    if can("admin"):
        per_game = {g: costs(g) for g in {p["game"] for p in offers}}
        for p in offers:
            p["r"] = review(p, c=per_game[p["game"]])
        order = {"good": 0, "careful": 1, "leave": 2}
        # best first: what the suggested price adds, times how likely it wins
        offers.sort(key=lambda p: (order[p["r"]["verdict"]], -((p["r"]["pick"]["amount"] - p["r"]["need"]) * p["r"]["pick"]["chance"] if p["r"]["pick"] else 0)))
    next_, done = next((s for s in (2, 3) if s not in sizes()), None), wall()
    from . import joint
    return render_template("bigprojects.html", joint=joint.rows(), joint_past=joint.rows(("done", "failed"), 6), on=on(), offers=offers, won=[p for p in rows if p["status"] == "won"], past=[p for p in rows if p["status"] in ("lost", "missed", "returned", "failed")][:20], wall=done, wall_loads=sum(p["loads"] for p in done), wall_paid=sum(p["paid"] for p in done),
                           next_size=SIZES[next_][0] if next_ else "", left=NEEDS - finished(next_ - 1) if next_ else 0,
                           OPEN_DAYS=OPEN_DAYS, MAX_ACTIVE=MAX_ACTIVE)


def _num(name, low, high, usual):
    try:
        v = float((request.args.get(name) or "").replace(",", ""))
    except ValueError:
        return usual
    return min(high, max(low, v)) if v == v else usual


@bp.route("/projects/<int:pid>")
@login_required
def project(pid):
    from .auth import can
    from .reports import _units
    process()                                              # as fresh as the projects page
    p = db.one("SELECT * FROM big_projects WHERE id=?", (pid,))
    if not p:
        abort(404)
    _dress(p, cm.state()["minute"])
    lines = db.q("SELECT * FROM big_project_lines WHERE project_id=? ORDER BY stage, id", (pid,))
    unit, per = _units()
    is_open = p["status"] == "open" and p["left"] > 0
    r = review(p, lines, empty=_num("empty", 0, 100, EMPTY), keep=_num("keep", 0, 1e9, 0)) if can("admin") and is_open else None
    running_ = p["status"] == "won"
    own = _own_rows(p, lines) if running_ and can("admin") else []
    from . import joint, linkup
    asked = {x["src"]: x for x in joint.partners(pid)}
    firms = [dict(asked.get(x["src"]) or {"state": "off", "loads": 0, "paid": 0}, src=x["src"], company=x["company"]) for x in linkup.peers()] if running_ and joint.on() else []
    firms += [x for x in asked.values() if x["loads"] and x["src"] not in {f["src"] for f in firms}]
    return render_template("bigproject.html", firms=firms, load_pay=joint.per_load(p) if running_ else 0, own=own, wt=cm._wt, SITE_PLUS=SITE_PLUS, crew=crew_choices(p) if running_ and can("admin") else [], loads=[x for x in _loads(pid) if x["now"] != "off"] if running_ else [], begun=running_ and begun(pid), AT_ONCE=AT_ONCE, LATE_MOST=LATE_MOST, p=p, lines=lines, r=r, on=on(), is_open=is_open, unit=unit, per=per, who=rivals_on(p), full=won() >= MAX_ACTIVE, MAX_ACTIVE=MAX_ACTIVE,
                           bids=db.q("SELECT * FROM big_project_bids WHERE project_id=? AND amount IS NOT NULL ORDER BY amount", (pid,)) if p["status"] != "open" else [], US=US)


def _own_rows(p, lines):
    """The lines of a running project the site takes from the company's storage too, with what it pays now."""
    s, out = cm.state(), []
    for x in lines:
        good = OWN.get((p["game"], x["cargo_id"]))
        if good and x["done"] < x["loads"]:
            out.append(dict(x, good=cm.GOODS[good]["name"], sources=own_sources(p, x), full=cm.trailer_tons(good, p["game"]), now=bool(_own_next(p, x)[0]),
                            price=round(cm.city_price(good, f"{p['game']}:{p['city_id']}", s) * (1 + SITE_PLUS), 2)))
    return out


def _done(pid, ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("bigprojects.project", pid=pid))


@bp.route("/projects/<int:pid>/<any(bid, withdraw, back, loads, crew, own):what>", methods=["POST"])
@login_required(role="admin")
def act(pid, what):
    if not db.val("SELECT 1 FROM big_projects WHERE id=?", (pid,)):
        abort(404)
    me = user()["id"]
    if what == "bid":
        return _done(pid, *bid(pid, (request.form.get("amount") or "").replace(",", ""), me))
    if what == "loads":
        n = request.form.get("at_once", "")
        return _done(pid, *set_at_once(pid, int(n) if n.isdecimal() and len(n) < 3 else abort(400), me))
    if what == "crew":
        return _done(pid, *set_crew(pid, {int(v) for v in request.form.getlist("crew") if v.isdecimal() and len(v) < 10}, me))
    if what == "own":
        line = request.form.get("line", "")
        return _done(pid, *set_own(pid, int(line) if line.isdecimal() and len(line) < 13 else abort(400), request.form.get("from", ""), me))
    return _done(pid, *(withdraw if what == "withdraw" else give_back)(pid, me))
