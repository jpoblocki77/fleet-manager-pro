"""Big Projects: a customer in a city builds something (a bridge, a wind farm, a stadium) and wants one company to haul it.

* Up to OFFERS projects are up for bids at a time. The company names a price for the whole project; two to four rivals
  bid too. The lowest bid wins, with a small edge for delivering on time and for projects finished before (edge()).
* The price comes on top of what each load earns by itself. Loads are the games' own cargo, from companies that ship it
  to companies in the project's city that take it in (cargo_list.json "projects", made by tools/build_projects.py).
* The review (review()) works out what a project would cost this company, how likely each price is to win and which price
  is the best one to bid. It never bids by itself.
* Everything runs on the market's clock (cargo_market.minute): it only moves while the Owner's game does.
* Medium projects open after NEEDS small ones, large ones after NEEDS medium ones.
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
CREATE INDEX IF NOT EXISTS big_project_lines_p ON big_project_lines(project_id);
"""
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
LATE_COST, SPARE = .02, 1.15                              # of the price for a late day; time lost to rests, shops and traffic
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
}


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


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


def _bidders(game, rng):
    """The rivals that want a project, filled up with local haulers when the company has few or none."""
    from . import rivals
    n = rng.randint(*RIVALS)
    names = [r["name"] for r in rivals.active(game)]
    names = rng.sample(names, min(n, len(names)))
    return names + rng.sample(LOCALS, max(0, min(RIVALS[0], n) - len(names)))


def post(game, now_min, rng=None, size=None):
    """A customer puts a project up for bids. Returns its id, or None when no city can take it."""
    from . import tenders
    rng = rng or random.Random()  # nosec B311  # game randomness, not security
    made = cm._lists().get("projects", {}).get(game) or {}
    names = {c["id"]: c["name"] for c in cm._lists().get(game, [])}
    cities, at, companies = _places(game)
    size = size or rng.choice(sizes())
    busy = {(r["kind"], r["city_id"]) for r in db.q("SELECT kind, city_id FROM big_projects WHERE status IN ('open','won')")}
    kinds, spots = [k for k, v in KINDS.items() if v[0] == size], list(cities)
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
            pid = db.insert("big_projects", game=game, kind=kind, size=size, client=rng.choice(ENERGY if kind in ("solar", "wind") else CLIENTS), city_id=city_id, city=city["city"], region=city["region"], loads=sum(loads),
                            days=max(5, round(driver_days(lines) * rng.uniform(*SIZES[size][2]) + 1)), est=max(500, round(worth * SHARE * rng.uniform(.95, 1.1), -2)),
                            closes=now_min + OPEN_DAYS * gametime.DAY, created_at=now)
            for x in lines:
                db.insert("big_project_lines", project_id=pid, **x)
            for b in _bidders(game, rng):
                db.insert("big_project_bids", project_id=pid, bidder=b, amount=None, created_at=now)
            return pid
    return None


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
    """A won project whose work hasn't begun goes back to the customer. It costs nothing."""
    p = db.one("SELECT * FROM big_projects WHERE id=?", (pid,))
    if not p or not _claim("UPDATE big_projects SET status='returned' WHERE id=? AND status='won'", (pid,)):
        return False, "That project can't be given back."
    db.audit(uid, "project given back", title(p))
    return True, "Project given back. It cost nothing, because the work hadn't begun."


def _claim(sql, args):
    """An UPDATE that must happen once: True when it changed a row."""
    c = db.conn()
    cur = c.execute(sql, args)
    c.commit()
    return cur.rowcount == 1


def _tell(text, kind):
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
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
        _tell(f"🏗️ You won a project: {title(p)}, for {money_txt(ours)}.", "success")
        from .economy import webhook
        webhook("achievement", f"🏗️ Won a big project: **{title(p)}**, {p['loads']} loads")
    elif status == "lost":
        _tell(f"You lost a project: {title(p)}. It went to {best[2]} for {money_txt(best[1])}, and your price was {money_txt(ours)}.", "info")


def process(rng=None):
    """From the background loop, after the market moved its clock on: close bidding, and one new project a game day until
    OFFERS are up (all at once the first time)."""
    if on():
        with bank.lock:                                    # a page and the background loop never do this at once
            _process(rng or random.Random())  # nosec B311  # game randomness, not security


def _process(rng):
    s = cm.state()
    for p in db.q("SELECT * FROM big_projects WHERE status='open' AND closes<=?", (s["minute"],)):
        _close(p, rng)
    last = db.setting("bigprojects_day", "")
    if last == str(s["day"]):
        return
    db.set_setting("bigprojects_day", str(s["day"]))
    n = OFFERS - (db.val("SELECT COUNT(*) FROM big_projects WHERE status='open'", (), 0) or 0)
    games = cm.games()
    made = [post(rng.choice(games), s["minute"], rng) for _ in range(min(n, OFFERS if not last else 1))]
    new = [db.one("SELECT * FROM big_projects WHERE id=?", (x,)) for x in made if x]
    if len(new) == 1:
        _tell(f"🏗️ A new project is up for bids: {title(new[0])}, {new[0]['loads']} loads.", "info")
    elif new:
        _tell(f"🏗️ {len(new)} projects are up for bids.", "info")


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
    cut = min(.5, late * LATE_COST)                                   # the part of the price that lateness would eat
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
    # more than ten days late and the customer gives the rest to someone else
    if not pick or late > 10:
        verdict = "leave"
    elif late > 0 or pick["chance"] < 25 or pick["profit"] <= 0:
        verdict = "careful"
    else:
        verdict = "good"
    return {"rows": rows, "parts": parts, "freight": freight, "cost": cost, "km": km, "way": way, "one": one, "days": days, "late": late, "drivers": c["drivers"], "spare": p["days"] - days,
            "need": need, "lo": lo, "hi": hi, "prices": prices, "pick": pick, "verdict": verdict, "guess": c["guess"], "edge": round((1 - e) * 100, 1), "bidders": len(usuals),
            "low": min(usuals, default=0) * (1 - 1.5 * SPREAD), "high": max(usuals, default=0) * (1 + 1.5 * SPREAD), "empty": empty, "keep": keep}


# ------------------------------------------------------------------------------------------------ pages
def _dress(p, minute):
    size, icon, name, stages = KINDS[p["kind"]]
    p.update(icon=icon, name=name, stages=[s for s, _w in stages], size_name=SIZES[size][0], left=max(0, (p["closes"] - minute) / gametime.DAY),
             mine=db.val("SELECT amount FROM big_project_bids WHERE project_id=? AND bidder=?", (p["id"], US)))
    return p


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
    next_ = next((s for s in (2, 3) if s not in sizes()), None)
    return render_template("bigprojects.html", on=on(), offers=offers, won=[p for p in rows if p["status"] == "won"], past=[p for p in rows if p["status"] in ("lost", "missed", "returned", "done")][:20],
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
    p = db.one("SELECT * FROM big_projects WHERE id=?", (pid,))
    if not p:
        abort(404)
    _dress(p, cm.state()["minute"])
    lines = db.q("SELECT * FROM big_project_lines WHERE project_id=? ORDER BY stage, id", (pid,))
    unit, per = _units()
    is_open = p["status"] == "open" and p["left"] > 0
    r = review(p, lines, empty=_num("empty", 0, 100, EMPTY), keep=_num("keep", 0, 1e9, 0)) if can("admin") and is_open else None
    return render_template("bigproject.html", p=p, lines=lines, r=r, on=on(), is_open=is_open, unit=unit, per=per, who=rivals_on(p), full=won() >= MAX_ACTIVE, MAX_ACTIVE=MAX_ACTIVE,
                           bids=db.q("SELECT * FROM big_project_bids WHERE project_id=? AND amount IS NOT NULL ORDER BY amount", (pid,)) if p["status"] != "open" else [], US=US)


def _done(pid, ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("bigprojects.project", pid=pid))


@bp.route("/projects/<int:pid>/<any(bid, withdraw, back):what>", methods=["POST"])
@login_required(role="admin")
def act(pid, what):
    if not db.val("SELECT 1 FROM big_projects WHERE id=?", (pid,)):
        abort(404)
    me = user()["id"]
    if what == "bid":
        return _done(pid, *bid(pid, (request.form.get("amount") or "").replace(",", ""), me))
    return _done(pid, *(withdraw if what == "withdraw" else give_back)(pid, me))
