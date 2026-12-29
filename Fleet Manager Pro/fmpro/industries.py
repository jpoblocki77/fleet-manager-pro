"""Industries: sites of the company's own that make cargo for the Cargo Market (cargomarket.py).

* A site is bought in a city where the game keeps its kind of cargo (cargomarket.cities), one of each kind to a city.
* It makes so many tons a game day, on the market's own clock (cargo_market.minute): nothing while nobody plays.
* What it makes goes into its yard: YARD_DAYS of it, room in that city's storage (cargo_storage) without rent. From
  there it's cargo like any other: sold on the market, hauled by the drivers or the crew, or shown under Best routes. It
  has cost nothing to buy (price 0), so all it brings is "cargo trading"; the running costs are booked by themselves.
* A full yard stops the site, and it costs only IDLE of its running costs then.
* A farm can grow something else: SWITCH game days without a harvest. A factory can make something else just the same.
* A factory (RECIPES) uses up cargo that's in storage in its own city, its yard or a rented unit, whoever made it: what a
  farm next door brought in, or what was bought. What that had cost goes along to the goods made of it, so the profit
  when they're sold is right. Without it the factory stands still, and a manager can stop one.
* A site sells for BACK of what was paid. That's also what it counts for in the company's worth.
* Seasons: a farm brings in more in one season than in another, a year of four seasons of SEASON game days evens it out.
* Wear: every day of work takes WEAR off a site's condition, and the worse it is, the sooner the site breaks down. Then it
  stands still until a repair is paid for, and REPAIR_DAYS longer. A service brings it back to new. A site with auto on
  does both by itself.
* Upgrades (UPGRADES) are bought per site and level: they count in what was paid for it.
* Turned off, the sites stand still and cost nothing. They can still be sold.
"""
import logging
import math
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, cargomarket as cm, db, growth
from .auth import can, login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("industries", __name__)

YARD_DAYS, SWITCH, IDLE, BACK, MOST = 5, 3, 0.4, 0.7, 10
COSTS, FACTORY_COSTS = 0.45, 0.4        # running costs, of what a day's cargo usually sells for, or of what a factory adds to it
# name, icon, what it can make, what a day of it is usually worth, price, what it is
SITES = {
    "grain": ("Grain farm", "🌾", ("wheat", "barley", "corn", "soybeans", "rye"), 4_000, 200_000, "Fields of the grain you pick. You can grow something else later."),
    "dairy": ("Dairy farm", "🐄", ("bulkmilk",), 5_400, 265_000, "Raw milk every day. It spoils, so haul it off in time."),
    "orchard": ("Orchard", "🍎", ("fruit",), 6_600, 325_000, "Fresh fruit. It spoils quickly, but it's worth more than grain."),
    "sawmill": ("Sawmill", "🪵", ("lumber",), 8_400, 410_000, "Lumber, which keeps for as long as you like."),
    "well": ("Oil well", "🛢️", ("crude",), 11_000, 540_000, "Crude oil by the tanker load. The dearest site, and the one that earns the most."),
}
# factories: what goes into a ton of what they make
RECIPES = {
    "mill": {"flour": {"wheat": 1.0}},
    "press": {"vegoil": {"soybeans": 1.6}},
    "foodplant": {"food": {"flour": .7, "vegoil": .2}, "frozen": {"meat": .5, "flour": .3}, "juice": {"fruit": .7}},
    "dairyplant": {"milk": {"bulkmilk": 1.1}, "icecream": {"bulkmilk": 1.5}, "cheese": {"bulkmilk": 5.0}},
    "refinery": {"diesel": {"crude": 1.0}, "gasoline": {"crude": 1.05}},
}
# the same as SITES, but the fourth is what a day's work usually adds to the worth of what goes in, after the market's fee
FACTORIES = {
    "mill": ("Flour mill", "🏭", ("flour",), 3_000, 180_000, "Grinds wheat into flour."),
    "press": ("Oil press", "🌻", ("vegoil",), 4_700, 280_000, "Presses soybeans into vegetable oil."),
    "foodplant": ("Food plant", "🥫", ("food", "frozen", "juice"), 6_000, 360_000, "Packaged food, frozen food or fruit juice. You can change what it makes later."),
    "dairyplant": ("Dairy plant", "🧀", ("milk", "icecream", "cheese"), 6_500, 390_000, "Turns bulk milk into milk, ice cream or cheese."),
    "refinery": ("Refinery", "⛽", ("diesel", "gasoline"), 10_000, 600_000, "Refines crude oil into diesel or gasoline."),
}
SITES.update(FACTORIES)
SITES = {k: dict(zip(("name", "icon", "goods", "value", "price", "about"), v), key=k, factory=k in RECIPES) for k, v in SITES.items()}

SEASON = 14                              # game days
SEASONS = (("Spring", "🌱"), ("Summer", "☀️"), ("Autumn", "🍂"), ("Winter", "❄️"))
SEASONAL = {"grain": (.8, 1.1, 1.5, .6), "dairy": (1.1, 1.0, 1.0, .9), "orchard": (.6, 1.3, 1.6, .5)}     # each comes to 4 in a year
WEAR, WORN, AUTO_AT = 0.01, 0.5, 0.6     # condition lost in a working day; managers are warned below WORN; auto has it serviced below AUTO_AT
BREAKS, BREAKS_WORN = 0.005, 0.04        # chance to break down in a working day when it's as new, and how much is added when it's worn out
SERVICE, REPAIR, REPAIR_DAYS = 4, 1.7, 2     # days of running costs: from worn out to new, and a repair; game days a repair takes
UPKEEP = 0.055                           # what services and repairs usually come to, of the running costs (measured in tests/industries_test.py)
# upgrades: column of industry_sites -> name, icon, the most levels, a level's price as a share of the site's, what it does
UPGRADES = {
    "size": ("Bigger site", "📈", 2, .20, "Makes 25% more. A factory also uses 25% more, and running costs go up with it."),
    "store": ("Bigger yard", "📦", 2, .06, "The yard holds 3 more game days of cargo."),
    "care": ("Sturdier equipment", "🔧", 1, .05, "Wears half as fast and breaks down half as often."),
}
SIZE_STEP, STORE_STEP = .25, 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS industry_sites (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, good TEXT NOT NULL, game TEXT NOT NULL, city_id TEXT NOT NULL, city TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '', paid REAL NOT NULL, day INTEGER NOT NULL, ready INTEGER NOT NULL DEFAULT 0, full INTEGER NOT NULL DEFAULT 0,
    made REAL NOT NULL DEFAULT 0, value REAL NOT NULL DEFAULT 0, spent REAL NOT NULL DEFAULT 0, inputs REAL NOT NULL DEFAULT 0, off INTEGER NOT NULL DEFAULT 0, user_id INTEGER, created_at REAL NOT NULL);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    have = {r["name"] for r in c.execute("PRAGMA table_info(industry_sites)")}
    for col, what in (("inputs", "REAL NOT NULL DEFAULT 0"), ("off", "INTEGER NOT NULL DEFAULT 0"),                      # the factories
                      ("cond", "REAL NOT NULL DEFAULT 1"), ("broken", "INTEGER NOT NULL DEFAULT 0"), ("fixed", "INTEGER NOT NULL DEFAULT 0"), ("auto", "INTEGER NOT NULL DEFAULT 0"),
                      ("size", "INTEGER NOT NULL DEFAULT 0"), ("store", "INTEGER NOT NULL DEFAULT 0"), ("care", "INTEGER NOT NULL DEFAULT 0")):
        if col not in have:
            c.execute(f"ALTER TABLE industry_sites ADD COLUMN {col} {what}")
    c.commit()


def enabled():
    return db.setting("industries_on", "0") == "1" and cm.enabled()


def seasons():
    return db.setting("industries_seasons", "1") == "1"


def breakdowns():
    return db.setting("industries_breakdowns", "1") == "1"


def season(day):
    """(which of SEASONS a game day is in, game days until the next one)."""
    return day // SEASON % 4, SEASON - day % SEASON


def yields(kind, day):
    """What a farm brings in on a game day, as a share of its usual."""
    return SEASONAL[kind][season(day)[0]] if kind in SEASONAL and seasons() else 1.0


def rate(kind, good, size=0):
    """Tons a game day, usually. size: how often the site was made bigger."""
    v, p = SITES[kind]["value"], cm.GOODS[good]["usual"]
    if kind in RECIPES:
        p = p * (1 - cm.FEE) - sum(t * cm.GOODS[g]["usual"] for g, t in RECIPES[kind][good].items())
    return round(v / p * (1 + SIZE_STEP * size), 1)


def needs(kind, good, size=0):
    """{cargo: tons a game day} a factory uses while it makes this; nothing for a farm or a well."""
    return {g: round(rate(kind, good, size) * t, 2) for g, t in RECIPES.get(kind, {}).get(good, {}).items()}


def yard_days(store=0):
    return YARD_DAYS + STORE_STEP * store


def yard(kind, size=0, store=0):
    """{kind of storage: tons} its yard holds: enough for whichever cargo it could make, and for what goes into it."""
    out = {}
    days = yard_days(store)
    for side in ([{g: rate(kind, g, size)} for g in SITES[kind]["goods"]], [needs(kind, g, size) for g in SITES[kind]["goods"]]):
        most = {}
        for day in side:
            for store in {cm.GOODS[g]["kind"] for g in day}:
                most[store] = max(most.get(store, 0), sum(t for g, t in day.items() if cm.GOODS[g]["kind"] == store))
        for store, t in most.items():
            out[store] = round(out.get(store, 0) + days * t, 1)
    return out


def running(kind, size=0):
    return SITES[kind]["value"] * (FACTORY_COSTS if kind in RECIPES else COSTS) * (1 + SIZE_STEP * size)


def service_cost(x):
    return round(running(x["kind"], x["size"]) * SERVICE * (1 - x["cond"]), 2)


def repair_cost(x):
    return round(running(x["kind"], x["size"]) * REPAIR, 2)


def upgrade_price(x, what):
    return round(price(x["kind"]) * UPGRADES[what][3], -2)


def stands(at, kind):
    """Whether a city of cargomarket.cities() keeps every kind of cargo a site deals in."""
    return all(at["stores"][k] for k in yard(kind))


def price(kind):
    return round(SITES[kind]["price"] * db.setting_f("industries_price", 100) / 100, -2)


def back(site):
    return round(site["paid"] * BACK, 2)


def value():
    return round(sum(back(x) for x in db.q("SELECT paid FROM industry_sites")), 2)


def yard_room(game, city_id, kind, c=None):
    """Tons of a kind of storage that belong to the company's own sites in a city."""
    rows = (c or db.conn()).execute("SELECT kind, size, store FROM industry_sites WHERE game=? AND city_id=?", (game, city_id)).fetchall()
    return round(sum(yard(r["kind"], r["size"], r["store"]).get(kind, 0) for r in rows if r["kind"] in SITES), 6)


# ------------------------------------------------------------------------------------------------ what they make
FULL, EMPTY = 1, 2                       # industry_sites.full: why it stands still
STEPS = 40                               # a long time away is worked through in at most this many steps


def process(s):
    """The game days that began since the last look. Called by cargomarket.process(), which holds the lock. Day by day,
    and the farms and wells first, so a mill gets the grain that came in next door that morning."""
    rows = db.q("SELECT * FROM industry_sites WHERE day!=? ORDER BY id", (s["day"],))
    if not rows:
        return
    on, c, now, tell = enabled(), db.conn(), time.time(), []
    sites = [dict(x, was=x["full"], cost=0.0, fixes=0.0, start=x["day"], had=x["cond"], news="") for x in rows if on and x["kind"] in SITES and x["day"] < s["day"]]
    with c:
        for x in rows:
            c.execute("UPDATE industry_sites SET day=? WHERE id=?", (s["day"], x["id"]))
        sites.sort(key=lambda x: (x["kind"] in RECIPES, x["id"]))
        d = first = min((x["day"] for x in sites), default=s["day"])
        while d < s["day"]:
            d = min(s["day"], d + max(1, math.ceil((s["day"] - first) / STEPS)))
            for x in sites:
                if x["day"] < d:
                    _work(c, x, d, s, now)
        for x in sites:
            days, k = s["day"] - x["start"], SITES[x["kind"]]
            c.execute("UPDATE industry_sites SET full=?, made=ROUND(?, 6), value=ROUND(?, 2), inputs=ROUND(?, 2), spent=ROUND(?, 2), cond=ROUND(?, 5), broken=?, fixed=? WHERE id=?",
                      (x["full"], x["made"], x["value"], x["inputs"], x["spent"] + x["cost"] + x["fixes"], x["cond"], x["broken"], x["fixed"], x["id"]))
            cm._line(c, "site costs", -round(x["cost"], 2), f"{k['name']} in {x['city']}: {days} game day{'' if days == 1 else 's'}", now)
            if x["fixes"]:
                cm._line(c, "site repairs", -round(x["fixes"], 2), f"{k['name']} in {x['city']}: {x['did']}", now)
            if x["news"] or (x["cond"] < WORN <= x["had"] and not x["broken"] and breakdowns()) or x["full"] and x["full"] != x["was"]:
                tell.append(x)
    for x in tell:
        name = f"{SITES[x['kind']]['name'].lower()} in {x['city']}"
        if x["news"]:
            growth.notify_admins(f"The {name} broke down. " + x["news"], "/industries", "warning")
        elif x["cond"] < WORN <= x["had"]:
            growth.notify_admins(f"The {name} is worn: its condition is below {WORN:.0%}, so it breaks down more often. A service costs {cm._cur(service_cost(x))}.", "/industries", "warning")
        if not x["full"] or x["full"] == x["was"]:
            continue
        if x["full"] == FULL:
            text = f"The yard of the {name} is full, so it stopped. Sell or haul some of its {cm.GOODS[x['good']]['name'].lower()}."
        else:
            text = f"The {name} ran out of {_names(x['lacks'])}, so it stopped. Buy some or have it hauled there."
        growth.notify_admins(text, "/industries", "warning")


def _names(goods):
    return " and ".join(cm.GOODS[g]["name"].lower() for g in goods)


def _have(c, place, good):
    """The usable lots of a cargo in a place, the oldest first."""
    return [r for r in c.execute("SELECT id, tons, price, since FROM cargo_lots WHERE place=? AND good=? ORDER BY since, id", (place, good)).fetchall()
            if cm.quality(good, cm.age(r)) > 0]


def _work(c, x, day, s, now):
    """One site up to a game day, inside process()'s transaction: in pieces, when it breaks down on the way. Changes x along."""
    while x["day"] < day:
        end, hit = _breaks(x, day, s)
        n = _part(c, x, end, s, now)
        if not breakdowns():
            continue
        x["cond"] = max(0.0, x["cond"] - WEAR * n * (.5 if x["care"] else 1))
        if hit and n:
            cost = repair_cost(x)
            if x["auto"]:
                x["fixed"], x["fixes"], x["did"] = end + REPAIR_DAYS, x["fixes"] + cost, "repair"
                x["news"] = f"It's being repaired for {cm._cur(cost)}, and works again after {REPAIR_DAYS} game days."
            else:
                x["broken"], x["news"] = 1, f"It stands still until you have it repaired for {cm._cur(cost)}."
        if x["auto"] and x["cond"] <= AUTO_AT:
            x["fixes"], x["cond"], x["did"] = x["fixes"] + service_cost(x), 1.0, "repair and service" if x["fixes"] else "service"


def _breaks(x, day, s):
    """(the day to work up to, whether it breaks down that evening). The same day comes out however often it's asked."""
    if breakdowns() and not x["broken"] and not x["off"]:
        chance = (BREAKS + BREAKS_WORN * (1 - x["cond"])) * (.5 if x["care"] else 1)
        for d in range(max(x["day"], x["ready"], x["fixed"]) + 1, day + 1):
            if random.Random(f"{s['seed']}/{x['id']}/{d}").random() < chance:  # nosec B311  # a game's luck
                return d, True
    return day, False


def _part(c, x, day, s, now):
    """Work up to a game day. Returns how many days' work that was."""
    k, g, days = SITES[x["kind"]], cm.GOODS[x["good"]], day - x["day"]
    at = db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
    each, recipe = rate(x["kind"], x["good"], x["size"]), RECIPES.get(x["kind"], {}).get(x["good"], {})
    still = x["off"] or x["broken"] and breakdowns()
    can_ = 0.0 if still else round(each * sum(yields(x["kind"], d) for d in range(max(x["day"], x["ready"], x["fixed"]) + 1, day + 1)), 6)
    x["day"] = day
    # what goes in makes room for what comes out, when both are kept in the same storage
    free, same = cm.room(at, g["kind"]) - cm.used(g["kind"], at["id"]) - cm.coming(g["kind"], at["id"]), sum(t for i, t in recipe.items() if cm.GOODS[i]["kind"] == g["kind"])
    fits = max(0.0, free) / (1 - same) if same < 1 else can_
    lots = {i: _have(c, at["id"], i) for i in recipe}
    stock = {i: sum(r["tons"] for r in lots[i]) / t for i, t in recipe.items()}
    n = round(max(0.0, min([can_, fits, *stock.values()])), 6)
    if n < cm.CRUMB:
        n = 0.0
    x["cost"] += running(x["kind"], x["size"]) * (IDLE * days + (1 - IDLE) * n / each)
    x["lacks"] = [i for i in recipe if stock[i] < cm.CRUMB]
    if can_:
        x["full"] = EMPTY if x["lacks"] and not n else FULL if n < can_ - cm.CRUMB and fits <= n + cm.CRUMB else 0
    if not n:
        return 0.0
    paid = 0.0                                           # what the cargo that went in had cost: the goods made of it cost that now
    for i, t in recipe.items():
        left = round(n * t, 6)
        x["inputs"] += left * cm.price(i, day, s["seed"])
        for r in lots[i]:
            take = min(left, r["tons"])
            if take <= 0:
                break
            paid, left = paid + take * r["price"], round(left - take, 6)
            if r["tons"] - take < 1e-6:
                c.execute("DELETE FROM cargo_lots WHERE id=?", (r["id"],))
            else:
                c.execute("UPDATE cargo_lots SET tons=ROUND(tons-?, 6) WHERE id=?", (take, r["id"]))
    # one heap in the yard; what spoils is kept by the day it was made
    old = c.execute("SELECT id, tons, price FROM cargo_lots WHERE place=? AND good=? AND user_id IS NULL AND (?=0 OR since>?) ORDER BY since DESC LIMIT 1",
                    (at["id"], x["good"], g["fresh"], now - cm.REAL_DAY)).fetchone()
    if old:
        c.execute("UPDATE cargo_lots SET tons=ROUND(?, 6), price=? WHERE id=?", (old["tons"] + n, (old["tons"] * old["price"] + paid) / (old["tons"] + n), old["id"]))
    else:
        c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, user_id, created_at) VALUES (?,?,?,?,?,NULL,?)", (at["id"], x["good"], n, paid / n, now, now))
    x["made"] += n
    x["value"] += n * cm.price(x["good"], day, s["seed"]) * (1 - cm.FEE)
    return min(days, n / each)


# ------------------------------------------------------------------------------------------------ buying and selling
def place(c, at, kind, good, paid, day, uid, now):
    """A new site of the company's in a city of cargomarket.cities(), inside a transaction."""
    c.execute("INSERT OR IGNORE INTO cargo_storage(game, city_id, city, region) VALUES (?,?,?,?)", (at["game"], at["city_id"], at["city"], at["region"]))
    for store in yard(kind):
        who = cm.KEEPER[store]
        c.execute(f"UPDATE cargo_storage SET {who}=? WHERE game=? AND city_id=? AND {who}=''", (at["stores"][store], at["game"], at["city_id"]))  # nosec B608  # fixed names
    c.execute("INSERT INTO industry_sites(kind, good, game, city_id, city, region, paid, day, full, user_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (kind, good, at["game"], at["city_id"], at["city"], at["region"], paid, day, EMPTY if kind in RECIPES else 0, uid, now))


def buy(uid, kind, city, good=None):
    """Returns (ok, message)."""
    k, at = SITES.get(kind), cm.cities().get(city)
    if not enabled():
        return False, "Industries is turned off in this company."
    if not k:
        return False, "Pick a kind of site."
    good = good or k["goods"][0]
    if good not in k["goods"]:
        return False, f"A {k['name'].lower()} can't make that."
    if not at or not stands(at, kind):
        return False, "Pick a city from the list."
    with bank.lock:
        s, cost, now = cm.process(), price(kind), time.time()
        if db.one("SELECT 1 FROM industry_sites WHERE kind=? AND game=? AND city_id=?", (kind, at["game"], at["city_id"])):
            return False, f"The company already has a {k['name'].lower()} in {at['city']}. Pick another city."
        if db.val("SELECT COUNT(*) FROM industry_sites", (), 0) >= MOST:
            return False, f"{MOST} sites is the most a company can run."
        if growth.company_cash() < cost:
            return False, f"The company account doesn't have {cm._cur(cost)}."
        c = db.conn()
        with c:
            place(c, at, kind, good, cost, s["day"], uid, now)
            cm._line(c, "site purchase", -cost, f"Bought a {k['name'].lower()} in {at['label']}", now)
        db.audit(uid, "industries", f"bought a {k['name'].lower()} in {at['label']}")
    g = cm.GOODS[good]
    if k["factory"]:
        return True, (f"The {k['name'].lower()} in {at['city']} is yours for {cm._cur(cost)}. It makes {cm._wt(rate(kind, good))} of {g['name'].lower()} a game day out of "
                      + " and ".join(f"{cm._wt(t)} of {cm.GOODS[i]['name'].lower()}" for i, t in needs(kind, good).items()) + ", once that is in storage there.")
    return True, f"The {k['name'].lower()} in {at['city']} is yours for {cm._cur(cost)}. It {'usually ' if kind in SEASONAL and seasons() else ''}makes {cm._wt(rate(kind, good))} of {g['name'].lower()} a game day, from tomorrow."


def _site(sid):
    return db.one("SELECT * FROM industry_sites WHERE id=?", (sid,))


def sell(uid, sid):
    with bank.lock:
        cm.process()
        x = _site(sid)
        if not x:
            return False, "The company doesn't have that site any more."
        k, at = SITES[x["kind"]], db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
        if any(cm.used(store, at["id"]) + cm.coming(store, at["id"]) > cm.room(at, store) - t + cm.CRUMB for store, t in yard(x["kind"], x["size"], x["store"]).items()):
            return False, "There's cargo in its yard, or waiting to leave it. Sell it or haul it off first, and stop its supply runs and deals."
        got, c = back(x), db.conn()
        with c:
            c.execute("DELETE FROM industry_sites WHERE id=?", (sid,))
            cm._line(c, "site sale", got, f"Sold the {k['name'].lower()} in {x['city']}", time.time())
        cm.tidy()
        db.audit(uid, "industries", f"sold the {k['name'].lower()} in {x['city']}")
    return True, f"The {k['name'].lower()} in {x['city']} is sold for {cm._cur(got)}."


def switch(uid, sid, good):
    """Something else from now on."""
    with bank.lock:
        s, x = cm.process(), _site(sid)
        if not x:
            return False, "The company doesn't have that site any more."
        k = SITES[x["kind"]]
        if good not in k["goods"]:
            return False, f"A {k['name'].lower()} can't make that."
        if good == x["good"]:
            return False, f"It makes {cm.GOODS[good]['name'].lower()} already."
        db.update("industry_sites", sid, good=good, ready=s["day"] + SWITCH)
        db.audit(uid, "industries", f"the {k['name'].lower()} in {x['city']} switched to {cm.GOODS[good]['name'].lower()}")
    return True, f"The {k['name'].lower()} in {x['city']} switches to {cm.GOODS[good]['name'].lower()}. {'Nothing is made' if k['factory'] else 'Nothing comes in'} for {SWITCH} game days."


def stop(uid, sid, off):
    """A manager stops a factory, so it leaves the cargo in storage alone, or starts it again."""
    with bank.lock:
        cm.process()
        x = _site(sid)
        if not x or not SITES[x["kind"]]["factory"]:
            return False, "The company doesn't have that factory any more."
        name = f"{SITES[x['kind']]['name'].lower()} in {x['city']}"
        db.update("industry_sites", sid, off=int(off), full=0)
        db.audit(uid, "industries", f"{'stopped' if off else 'started'} the {name}")
    return True, f"The {name} {'is stopped. It leaves the cargo in storage alone and still costs part of its running costs' if off else 'works again'}."


def _pay(uid, sid, plan):
    """Do something to a site that costs money. plan(site) -> (cost, category, what for, changes, message) or (None, why not)."""
    with bank.lock:
        s, x = cm.process(), _site(sid)
        if not x:
            return False, "The company doesn't have that site any more."
        if not enabled():
            return False, "Industries is turned off in this company."
        name, got = f"{SITES[x['kind']]['name'].lower()} in {x['city']}", plan(x, s)
        if got[0] is None:
            return False, got[1]
        cost, cat, what, changes, text = got
        if growth.company_cash() < cost:
            return False, f"The company account doesn't have {cm._cur(cost)}."
        c = db.conn()
        with c:
            c.execute(f"UPDATE industry_sites SET {', '.join(f'{k}=?' for k in changes)} WHERE id=?", (*changes.values(), sid))  # nosec B608  # fixed names
            cm._line(c, cat, -cost, f"{SITES[x['kind']]['name']} in {x['city']}: {what}", time.time())
        db.audit(uid, "industries", f"{what}, {name}")
    return True, text.replace("NAME", name)


def repair(uid, sid):
    def plan(x, s):
        if not x["broken"]:
            return None, "That site isn't broken down."
        cost = repair_cost(x)
        return cost, "site repairs", "repair", {"broken": 0, "fixed": s["day"] + REPAIR_DAYS, "spent": round(x["spent"] + cost, 2)}, f"The NAME is being repaired for {cm._cur(cost)}. It works again after {REPAIR_DAYS} game days."
    return _pay(uid, sid, plan)


def service(uid, sid):
    def plan(x, s):
        if x["cond"] > .95:
            return None, "That site doesn't need a service yet."
        cost = service_cost(x)
        return cost, "site repairs", "service", {"cond": 1.0, "spent": round(x["spent"] + cost, 2)}, f"The NAME is serviced for {cm._cur(cost)}. It's as good as new."
    return _pay(uid, sid, plan)


def upgrade(uid, sid, what):
    def plan(x, s):
        if what not in UPGRADES:
            return None, "Pick an upgrade."
        name, _, most, _, _ = UPGRADES[what]
        if x[what] >= most:
            return None, "That site has that upgrade already."
        cost = upgrade_price(x, what)
        return cost, "site upgrade", name.lower(), {what: x[what] + 1, "paid": x["paid"] + cost}, f"{name} for the NAME: done, for {cm._cur(cost)}."
    return _pay(uid, sid, plan)


def look_after(uid, sid, on):
    """Have a site repaired and serviced by itself, or not any more. A site that's broken down is repaired right away."""
    with bank.lock:
        cm.process()
        x = _site(sid)
        if not x:
            return False, "The company doesn't have that site any more."
        name, more = f"{SITES[x['kind']]['name'].lower()} in {x['city']}", ""
        db.update("industry_sites", sid, auto=int(on))
        db.audit(uid, "industries", f"automatic repairs {'on' if on else 'off'}, {name}")
        if on and x["broken"]:
            more = " " + repair(uid, sid)[1]
    return True, (f"The {name} is repaired and serviced by itself from now on. The company account pays." if on else f"The {name} isn't repaired or serviced by itself any more.") + more


def liquidate(now=None):
    """Bankruptcy: every site is sold. The cargo is gone already (cargomarket.liquidate)."""
    c = db.conn()
    with c:
        for x in db.q("SELECT * FROM industry_sites"):
            cm._line(c, "site sale", back(x), f"Sold the {SITES[x['kind']]['name'].lower()} in {x['city']}", now or time.time())
        c.execute("DELETE FROM industry_sites")
        c.execute("DELETE FROM supply_runs")
        c.execute("DELETE FROM supply_deals WHERE status='active'")


def take_over(c, src, now):
    """A bought company's sites, inside the buyout's transaction (buyout_merge.py) and before its cargo, which needs their
    yards. What the buyer paid for one is what it counted for in the price."""
    mine, n = c.execute("SELECT minute FROM cargo_market WHERE id=1").fetchone(), 0
    for x in src.execute("SELECT * FROM industry_sites").fetchall():
        p = src.execute("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"])).fetchone()
        if x["kind"] not in SITES or not p or not mine:
            continue
        c.execute("INSERT OR IGNORE INTO cargo_storage(game, city_id, city, region) VALUES (?,?,?,?)", (p["game"], p["city_id"], p["city"], p["region"]))
        for who in {cm.KEEPER[store] for store in yard(x["kind"])}:
            c.execute(f"UPDATE cargo_storage SET {who}=? WHERE game=? AND city_id=? AND {who}=''", (p[who], p["game"], p["city_id"]))  # nosec B608  # fixed names
        c.execute("INSERT INTO industry_sites(kind, good, game, city_id, city, region, paid, day, created_at, cond, broken, size, store, care) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (x["kind"], x["good"], x["game"], x["city_id"], x["city"], x["region"], back(x), int(mine["minute"] // cm.gametime.DAY), now,
                   *(x[k] if k in x.keys() else new for k, new in (("cond", 1), ("broken", 0), ("size", 0), ("store", 0), ("care", 0)))))     # a copy from before they were there
        n += 1
    return n


# ------------------------------------------------------------------------------------------------ page
def _use(s, at, good, day, have, keep):
    """One cargo a factory needs, for its card: how long it lasts, and how much to buy to keep so many days of it, if that's to be had."""
    g = cm.GOODS[good]
    way = round(db.val("SELECT SUM(tons) FROM cargo_orders WHERE place=? AND good=? AND sale=0", (at["id"], good), 0) or 0, 6)
    free = cm.room(at, g["kind"]) - cm.used(g["kind"], at["id"]) - cm.coming(g["kind"], at["id"])
    n = round(min(keep * day - have - way, free, cm.offered(good, s["day"], s["seed"]) - cm.bought(good, s["day"])), 6)
    n = n if n >= 1 else 0
    return dict(g, day=day, have=have, lasts=int(have / day + 1e-6), coming=way, buy=n, cost=round(n * cm.order_price(cm.price(good, s["day"], s["seed"]), n), 2) if n else 0)


@bp.route("/industries")
@login_required
def page():
    s = cm.process()
    sites, all_ = [], cm.cities()
    for x in db.q("SELECT * FROM industry_sites ORDER BY city COLLATE NOCASE, id"):
        k, g = SITES[x["kind"]], cm.GOODS[x["good"]]
        at = db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
        room, used, going = cm.room(at, g["kind"]), cm.used(g["kind"], at["id"]), cm.coming(g["kind"], at["id"])
        tons = lambda good: round(sum(r["tons"] for r in _have(db.conn(), at["id"], good)), 6)  # noqa: E731, B023  # used at once
        uses = [_use(s, at, i, t, tons(i), yard_days(x["store"])) for i, t in needs(x["kind"], x["good"], x["size"]).items()]
        ups = [dict(zip(("name", "icon", "most", "share", "about"), u), key=key, level=x[key], price=upgrade_price(x, key)) for key, u in UPGRADES.items() if key != "care" or breakdowns()]
        sites.append(dict(x, k=k, g=g, label=x["city"] + (f", {x['region']}" if x["region"] else ""), rate=round(rate(x["kind"], x["good"], x["size"]) * yields(x["kind"], s["day"]), 1), room=room, used=used, going=going, uses=uses, place=at["id"],
                          here=tons(x["good"]), wait=max(0, x["ready"] - s["day"]), stopped=room - used - going < cm.CRUMB, lacks=[u for u in uses if u["have"] < cm.CRUMB] if x["full"] == EMPTY else [],
                          store=cm.KIND_NAMES[g["kind"]],
                          back=back(x), cost=running(x["kind"], x["size"]), ups=ups, yields=yields(x["kind"], s["day"]), broken=x["broken"] and breakdowns(), repairing=max(0, x["fixed"] - s["day"]) if breakdowns() else 0,
                          repair=repair_cost(x), service=service_cost(x) if x["cond"] <= .95 else 0, profit=round(x["value"] - x["inputs"] - x["spent"], 2), goods=[cm.GOODS[i] for i in k["goods"]]))
    kinds = []
    for key, k in SITES.items():
        taken = {(x["game"], x["city_id"]) for x in sites if x["kind"] == key}
        day = k["value"] * (1 if k["factory"] else 1 - cm.FEE)
        kinds.append(dict(k, price=price(key), goods=[dict(cm.GOODS[g], rate=rate(key, g), uses=[dict(cm.GOODS[i], day=t) for i, t in needs(key, g).items()]) for g in k["goods"]],
                          day=day, cost=running(key), pays=round(price(key) / (day - running(key) * (1 + UPKEEP * breakdowns()))),
                          cities=[c for c in all_.values() if stands(c, key) and (c["game"], c["city_id"]) not in taken]))
    now, left = season(s["day"])
    year = [dict(name=n, icon=i, now=q == now, left=left if q == now else 0, farms=[(SITES[k], round(SEASONAL[k][q] * 100 - 100)) for k in SEASONAL]) for q, (n, i) in enumerate(SEASONS)] if seasons() else []
    from . import cargoroutes, crewloads, supplydeals, supplyruns
    return render_template("industries.html", runs=supplyruns.rows(), deals=supplydeals.rows(s), offers=supplydeals.offers(s) if enabled() else [], DEAL=supplydeals, FEE=round(cm.FEE * 100), routes=supplyruns.choices(cm.places()) if can("admin") and enabled() else [], AT_ONCE=supplyruns.MOST_AT_ONCE,
                           drivers=cargoroutes.drivers() if can("admin") else [], crew=crewloads.choices() if can("admin") else [], on=enabled(), year=year, SEASON=SEASON, breakdowns=breakdowns(), WORN=WORN, REPAIR_DAYS=REPAIR_DAYS, market_on=cm.enabled(), s=s, sites=sites, kinds=kinds, cash=growth.company_cash(), wt=cm._wt, shown=cm._shown, MOST=MOST, YARD_DAYS=YARD_DAYS,
                           SWITCH=SWITCH, IDLE=round(IDLE * 100), back=round(BACK * 100), games=len({c["game"] for c in all_.values()}))


@bp.route("/industries/buy", methods=["POST"])
@login_required(role="owner")
def buy_view():
    f = request.form
    return _done(*buy(user()["id"], f.get("kind", ""), f.get("city", ""), f.get("good") or None))


@bp.route("/industries/sell", methods=["POST"])
@login_required(role="owner")
def sell_view():
    return _done(*sell(user()["id"], _ref()))


@bp.route("/industries/stop", methods=["POST"])
@login_required(role="admin")
def stop_view():
    return _done(*stop(user()["id"], _ref(), request.form.get("off") == "1"))


@bp.route("/industries/<any(repair, service):what>", methods=["POST"])
@login_required(role="admin")
def care_view(what):
    return _done(*(repair if what == "repair" else service)(user()["id"], _ref()))


@bp.route("/industries/auto", methods=["POST"])
@login_required(role="admin")
def auto_view():
    return _done(*look_after(user()["id"], _ref(), request.form.get("on") == "1"))


@bp.route("/industries/upgrade", methods=["POST"])
@login_required(role="owner")
def upgrade_view():
    return _done(*upgrade(user()["id"], _ref(), request.form.get("what", "")))


@bp.route("/industries/switch", methods=["POST"])
@login_required(role="admin")
def switch_view():
    return _done(*switch(user()["id"], _ref(), request.form.get("good", "")))


def _ref():
    v = request.form.get("site", "")
    return int(v) if v.isdecimal() and len(v) < 13 else abort(400)


def _done(ok, text):
    flash(text, "success" if ok else "error")
    return redirect(url_for("industries.page"))
