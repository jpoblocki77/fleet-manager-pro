"""Cargo Market and storage: the company buys cargo when it's cheap, keeps it in rented dry or
cold storage, bulk storage or tanks, and sells it when the price is up.

* Time is game time: the market's day moves with the Owner's own clock (users.game_age, gametime.py), so prices and rent
  stand still while nobody plays. The market keeps its own count of minutes (cargo_market.minute), so a new Owner with
  another clock never makes it jump.
* Every cargo has a usual price. The day's price wanders around it and is pulled back slowly (PULL). Now and then the
  news moves one a lot (SHOCK). It's worked out from the company's own seed, so it's the same however often it's asked.
* Weights are kept in metric tons (to the gram) and prices per metric ton. People see and type pounds or tons, whichever
  units they use, like in Dispatch; text about one lot uses its city's game (ATS pounds, ETS2 tons).
* So many tons of each cargo are offered every day (offered). An order over BULK tons gets BULK_OFF off all of it.
  Selling has no limit, but costs FEE of the price: more than BULK_OFF, so buying in bulk to sell at once never pays.
* Every city has its own prices, near the market's (CITY_MOST either way at most): what cargo costs or brings when it's
  hauled from or to there. A world event (worldevents.py) moves prices too, there and everywhere. Trades on the page itself are at the market's price.
* Cargo can be bought in a city at that city's price and hauled to storage in another one: an order. It's paid at once and
  waits in its city, split into dispatch contracts (cargo_loads), one per trailer. _follow looks at what became of each
  contract, however it was closed, and puts what was delivered into storage: the weight the game reported, less the damaged
  share. A cancelled load's cargo goes on waiting. Its room in storage is kept from the start, and it ages from the day it
  was bought.
* Cargo in storage can be hauled to another city and sold there: an order too (sale=1), from its storage to that city. It
  leaves the lot at once but keeps its room, so it can always go back. What's delivered sells at that city's price on the
  day it arrives, for its age then, less the damaged share.
* Storage is in a city, at a company there that keeps all kinds of cargo (STORES). Cities come from the game's own lists
  and the map-mod scan (mapmods.py), without the ones the scanned save doesn't have.
* Storage is rented by the unit: ROOM tons each, RENT a game day, the first day when it's rented. Cold cargo only goes
  in cold storage.
* Freshness is the one thing in real time: cargo stays fresh for so many real days from when it was bought (since),
  whether anybody plays or not, then loses SPOIL of its worth a day until it's thrown away. The dashboard's Schedule
  calendar (calview.py) shows both dates (spoiling).

On the ledger what the cargo cost is "cargo stock" (money moved, not a cost: it comes back when it's sold), what
was made or lost on it "cargo trading" and the rent "storage rent". Turning it off stops buying and renting; what the
company has can still be sold, and the rent runs until the units are given up.
"""
import datetime
import functools
import logging
import math
import random
import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, gametime, growth, units
from .auth import can, login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("cargomarket", __name__)

FEE = 0.06
BULK, BULK_OFF = 10, 0.05                # an order of more than this many tons is this much cheaper
PULL, SHOCK, SHOCK_CHANCE = 0.10, (0.18, 0.32), 0.018
SPOIL, REAL_DAY = 0.10, 86400
ROOM, MOST_UNITS = 80, 10
RENT = {"dry": 80, "cold": 200, "silo": 60, "fuel": 160, "foodtank": 220}
KIND_NAMES = {"dry": "Dry storage", "cold": "Cold storage", "silo": "Bulk storage", "fuel": "Fuel tanks", "foodtank": "Food tanks"}
KIND_ICONS = {"dry": "📦", "cold": "❄️", "silo": "🌾", "fuel": "🛢️", "foodtank": "🚰"}
KEEPER = {"dry": "company", "cold": "company", "silo": "silo_company", "fuel": "fuel_company", "foodtank": "foodtank_company"}      # cargo_storage's column with who rents it out
CHART_DAYS, NEWS_DAYS = 14, 5
CITY_MOST, CITY_USUAL, CITY_MOVE, CITY_STEP = 0.08, 0.035, 0.03, 5    # a city's price: the most it's off, how much always, how much for now, days between turns
CITY_ROWS = 8
LOAD, LOAD_LEAST, LOAD_MOST, MOST_LOADS = 20, 8, 45, 10     # tons on a trailer when the company never hauled that cargo, what counts as one, loads at once
CRUMB = 0.001                            # a kilogram: less than this isn't worth a trip

# the companies that rent out storage: warehouses, logistics firms, ports and rail yards, the first one in a city counts
STORES = {
    "ats": ("ven_whs", "ent_whs", "sg_whs", "equ_whs", "elm_whs", "sb_whs", "re_train", "rp_port"),
    "ets2": ("posped", "lkwlog", "transinet", "tradeaux", "stokes", "trameri", "fle", "rt_log", "renar", "itcc", "acc", "wgcc", "log_atlan", "drekkar",
             "lisette_log", "trans_cab", "ts_atlas", "cargotras", "te_logistica", "tras_med", "wilnet_trans", "brawen", "polarislines", "eolo_lines", "dfh",
             "euroflow", "cont_port", "cont_port_fr", "cont_port_it", "cont_port_ru"),
}
# and bulk storage and tanks: grain depots, food plants, fuel depots and refineries, then ports and rail yards. They take such cargo in the game itself (company/<id>/in)
_PORTS = ("port_bea", "port_bro", "port_cor", "port_no", "port_gal", "port_hou", "port_la", "oak_port", "port_sea", "sf_port", "port_tac")
_FREIGHT = ("balkan_loco", "rt_log", "dfh", "posped", "lkwlog", "tradeaux", "stokes", "renar", "log_atlan", "drekkar", "lisette_log", "trans_cab", "cargotras",
            "te_logistica", "tras_med", "wilnet_trans", "brawen", "globeur", "gnt", "exomar", "blt", "blt_ru", "ttk_bg")
SPECIAL = {
    "silo": {"ats": ("flv_food_str", "gm_food_str", "fb_farm_pln", "bn_live_auc", "gp_live_auc", "flv_food_pln", "gm_food_plnt", "re_train", "garc_train", "rp_port", *_PORTS),
             "ets2": ("eurogoodies", "shuttle", "subse", "lavish_food", "nord_crown", "tesore_gust", "eppa", "ateria", "lateds", "nosko", "granoro", "pk_medved_ru",
                      "rt_log", "transinet", "dfh", "balkan_loco", "nch", "nch_ru", "euroflow", "tm_istanbul")},
    "fuel": {"ats": ("gal_oil_str", "vor_oil_str", "eg_che_str", "gas_che_str", "gal_oil_ref", "vor_oil_ref", "re_train", "garc_train", *_PORTS),
             "ets2": ("ns_oil", "cnp", "nbfc", "nch", "huilant", "ibp", "bhb_raffin", "pp_chimica", "ns_oil_ru", "nch_ru", "wgcc", *_FREIGHT)},
    "foodtank": {"ats": ("gm_food_plnt", "gm_chs_plnt", "flv_food_pln", "usb_food_pln", "fb_farm_pln", "mon_food_pln", "re_train", "garc_train", "rp_port", *_PORTS),
                 "ets2": ("eurogoodies", "norr_food", "lavish_food", "nord_crown", "subse", "tesore_gust", "shuttle", *_FREIGHT)},
}
CHEAP, HIGH = 0.92, 1.08                 # of the usual price

# name, icon, where it's kept, usual price of a ton, how much it moves a day, tons offered a day, real days fresh, news up, news down
GOODS = {
    "flour": ("Flour", "🥖", "dry", 350, .035, (40, 120), 0, "Bakeries can't get enough flour", "Mills have too much flour"),
    "lumber": ("Lumber", "🪵", "dry", 700, .035, (40, 100), 0, "A building boom uses up lumber", "Sawmills have too much lumber"),
    "food": ("Packaged food", "🥫", "dry", 1_200, .020, (20, 100), 0, "Stores stock up on packaged food", "Stores are full of packaged food"),
    "steel": ("Metal coils", "⚙️", "dry", 1_600, .030, (20, 80), 0, "A steel mill shut down", "Cheap steel is flooding in"),
    "tires": ("Tires", "🛞", "dry", 2_300, .022, (20, 60), 0, "Early snow has everyone buying tires", "A tire maker clears its warehouse"),
    "electronics": ("Electronics", "📺", "dry", 6_000, .024, (0, 40), 0, "A chip shortage hits electronics", "New models push out old electronics"),
    "fruit": ("Fresh fruit", "🍎", "cold", 1_100, .050, (20, 100), 6, "Frost hit the orchards", "A bumper fruit crop"),
    "milk": ("Milk", "🥛", "cold", 1_400, .030, (20, 80), 10, "Dairy farms can't keep up", "Too much milk on the market"),
    "icecream": ("Ice cream", "🍦", "cold", 1_700, .040, (20, 80), 30, "A heat wave sells out ice cream", "Cold, wet weather: nobody wants ice cream"),
    "meat": ("Frozen meat", "🥩", "cold", 3_100, .026, (20, 60), 40, "Meat plants are on strike", "Freezers everywhere are full of meat"),
    "frozen": ("Frozen food", "🧊", "cold", 2_600, .030, (20, 60), 45, "Freezer aisles are empty", "Too much frozen food was made"),
    "cheese": ("Cheese", "🧀", "cold", 5_000, .022, (0, 40), 60, "Cheese makers can't keep up", "Cheese cellars are full"),
    "wheat": ("Wheat", "🌾", "silo", 230, .038, (40, 160), 0, "A dry summer cut the wheat harvest", "A record wheat harvest"),
    "barley": ("Barley", "🍺", "silo", 210, .036, (40, 140), 0, "Breweries buy up barley", "Too much barley was planted"),
    "corn": ("Corn", "🌽", "silo", 190, .040, (40, 160), 0, "A drought hits the corn fields", "A bumper corn crop"),
    "soybeans": ("Soybeans", "🫘", "silo", 400, .038, (40, 140), 0, "Big soybean orders from overseas", "Overseas buyers cancel soybean orders"),
    "rye": ("Rye", "🍞", "silo", 200, .034, (20, 100), 0, "Little rye was planted this year", "More rye than anyone needs"),
    "crude": ("Crude oil", "🛢️", "fuel", 550, .038, (40, 160), 0, "Oil producers cut back", "Oil wells are pumping too much"),
    "diesel": ("Diesel", "⛽", "fuel", 900, .034, (40, 140), 0, "A refinery fire makes diesel scarce", "Fuel depots are full of diesel"),
    "gasoline": ("Gasoline", "🚗", "fuel", 950, .036, (40, 140), 0, "Everyone is driving: gasoline runs short", "A quiet season leaves gasoline unsold"),
    "propane": ("Propane", "🔥", "fuel", 450, .042, (40, 100), 0, "A cold snap uses up propane", "A mild winter leaves propane unsold"),
    "bulkmilk": ("Bulk milk", "🐄", "foodtank", 450, .034, (40, 120), 6, "Dairies are short of raw milk", "Farms have more raw milk than dairies want"),
    "vegoil": ("Vegetable oil", "🌻", "foodtank", 1_100, .030, (20, 100), 0, "A poor oilseed harvest", "Oil presses made too much vegetable oil"),
    "juice": ("Fruit juice", "🧃", "foodtank", 1_300, .030, (20, 80), 20, "Juice makers can't get enough fruit", "Juice plants are overflowing"),
}
FIELDS = ("name", "icon", "kind", "usual", "move", "offer", "fresh", "up", "down")
GOODS = {k: dict(zip(FIELDS, v), key=k) for k, v in GOODS.items()}

# the game's own cargoes for each of them (ids in cargo_list.json, base game and DLC), the one to haul first
GAME_CARGO = {
    "flour": {"ats": ("flour",), "ets2": ("flour",)},
    "lumber": {"ats": ("lumber_p", "lumber", "lumber_b"), "ets2": ("lumber_p", "lumber")},
    "food": {"ats": ("food",), "ets2": ("packag_food",)},
    "steel": {"ats": ("mtl_coil",), "ets2": ("mtl_coil",)},
    "tires": {"ats": ("tyres",), "ets2": ("tyres", "truck_tyres")},
    "electronics": {"ats": ("electro_comp",), "ets2": ("electronics",)},
    "fruit": {"ats": ("fruits",), "ets2": ("apples", "apples_c")},
    "milk": {"ats": ("milk",), "ets2": ("milk",)},
    "icecream": {"ats": ("icecream",), "ets2": ("icecream",)},
    "meat": {"ats": ("meat",), "ets2": ("beef_meat", "chicken_meat")},
    "frozen": {"ats": ("frozen_food",), "ets2": ("frozen_hake",)},
    "cheese": {"ats": ("cheese",), "ets2": ("cheese",)},
    "wheat": {"ats": ("wheat", "grain_b"), "ets2": ("wheat",)},
    "barley": {"ats": ("barley",), "ets2": ("barley",)},
    "corn": {"ats": ("corn_b",), "ets2": ("wheat",)},
    "soybeans": {"ats": ("soybean_b",), "ets2": ("wheat",)},
    "rye": {"ats": ("rye",), "ets2": ("rye",)},
    "crude": {"ats": ("crude_oil",), "ets2": ("oil",)},
    "diesel": {"ats": ("diesel",), "ets2": ("diesel",)},
    "gasoline": {"ats": ("petrol",), "ets2": ("petrol",)},
    "propane": {"ats": ("propane", "lpg_t"), "ets2": ("propane", "lpg_t")},
    "bulkmilk": {"ats": ("rawmilk", "milk_t"), "ets2": ("milk_t",)},
    "vegoil": {"ats": ("fruit_juic_t",), "ets2": ("food_oil_t", "olive_oil_t")},
    "juice": {"ats": ("fruit_juic_t",), "ets2": ("conc_juice_t",)},
}
STAND_IN = {("vegoil", "ats"), ("corn", "ets2"), ("soybeans", "ets2")}           # the game has no such cargo: another one that rides in the same trailer takes its place

SCHEMA = """
CREATE TABLE IF NOT EXISTS cargo_market (
    id INTEGER PRIMARY KEY CHECK (id=1), seed TEXT NOT NULL, owner_id INTEGER, owner_age REAL NOT NULL DEFAULT 0,
    minute REAL NOT NULL DEFAULT 0, rent_day INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cargo_storage (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, city_id TEXT NOT NULL, city TEXT NOT NULL, region TEXT NOT NULL DEFAULT '',
    company TEXT NOT NULL DEFAULT '', dry INTEGER NOT NULL DEFAULT 0, cold INTEGER NOT NULL DEFAULT 0, UNIQUE (game, city_id));
CREATE TABLE IF NOT EXISTS cargo_lots (
    id INTEGER PRIMARY KEY, place INTEGER NOT NULL, good TEXT NOT NULL, tons REAL NOT NULL, price REAL NOT NULL, since REAL NOT NULL,
    warned INTEGER NOT NULL DEFAULT 0, user_id INTEGER, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS cargo_orders (
    id INTEGER PRIMARY KEY, good TEXT NOT NULL, tons REAL NOT NULL, price REAL NOT NULL, since REAL NOT NULL, game TEXT NOT NULL,
    city_id TEXT NOT NULL, city TEXT NOT NULL, region TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '', place INTEGER NOT NULL,
    paused INTEGER NOT NULL DEFAULT 0, warned INTEGER NOT NULL DEFAULT 0, user_id INTEGER, created_at REAL NOT NULL,
    sale INTEGER NOT NULL DEFAULT 0, to_id TEXT NOT NULL DEFAULT '', to_city TEXT NOT NULL DEFAULT '', to_region TEXT NOT NULL DEFAULT '',
    to_company TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS cargo_loads (
    contract_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'open');
CREATE TABLE IF NOT EXISTS cargo_trades (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, good TEXT NOT NULL, tons REAL NOT NULL, price REAL NOT NULL,
    amount REAL NOT NULL, gain REAL NOT NULL DEFAULT 0, day INTEGER NOT NULL, city TEXT NOT NULL DEFAULT '',
    user_id INTEGER, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_cargo_trades ON cargo_trades(good, day);
"""
_walks = {}                              # (seed, good) -> [(level, news)] by day


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    have = {r[1] for r in c.execute("PRAGMA table_info(cargo_storage)")}
    for k in SPECIAL:
        for col, decl in ((k, "INTEGER NOT NULL DEFAULT 0"), (KEEPER[k], "TEXT NOT NULL DEFAULT ''")):
            if col not in have:
                c.execute(f"ALTER TABLE cargo_storage ADD COLUMN {col} {decl}")
    have = {r[1] for r in c.execute("PRAGMA table_info(cargo_orders)")}
    for col in ("from_place", "run_id", "project_line"):       # out of the company's own storage, the supply run (supplyruns.py) or the project's line (bigprojects.py) it's for
        if col not in have:
            c.execute(f"ALTER TABLE cargo_orders ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    c.execute("INSERT OR IGNORE INTO cargo_market(id, seed) VALUES (1, ?)", (secrets.token_hex(8),))
    c.commit()


def enabled():
    return db.setting("cargo_market_on", "1") == "1"


def _cur(v):
    return f"{'-' if v < 0 else ''}{growth.cur()}{abs(v):,.0f}"


def _wt(tons, game=None):
    """"44,000 lb" or "20.0 t": the viewer's units, or a game's."""
    return units.mass(tons * 1000, game)


def _unit():
    """How the viewer reads weights: {unit, per: what a price is for, per_tons, step, slack: half a step in tons}."""
    if units.imp():
        return {"unit": "lb", "per": "1,000 lb", "per_tons": units.KG_PER_LB, "step": 1, "slack": units.KG_PER_LB / 2000}
    return {"unit": "t", "per": "metric ton", "per_tons": 1.0, "step": 0.1, "slack": 0.05}


def _shown(tons):
    """A weight as the number in a box."""
    return round(tons * 1000 / units.KG_PER_LB) if units.imp() else round(tons, 1)


def _typed(v):
    """What someone typed in their own units, in tons."""
    try:
        n = float(str(v).strip().replace(",", ""))
    except (TypeError, ValueError):
        return 0
    return n * units.KG_PER_LB / 1000 if units.imp() else n


# ------------------------------------------------------------------------------------------------ the clock and the prices
def state():
    s = db.one(f"SELECT m.*, {', '.join(f'(SELECT COALESCE(SUM({k}), 0) FROM cargo_storage) {k}' for k in RENT)} FROM cargo_market m WHERE id=1")  # nosec B608  # fixed names
    return dict(s, day=int(s["minute"] // gametime.DAY))


def _tick():
    """Move the market's clock on by what the Owner's clock moved. Returns the state."""
    s, o = state(), db.one("SELECT id, game_age FROM users WHERE role='owner' AND status!='removed' ORDER BY id LIMIT 1")
    if o and (o["id"] != s["owner_id"] or o["game_age"] != s["owner_age"]):
        d = max(0.0, o["game_age"] - s["owner_age"]) if o["id"] == s["owner_id"] else 0.0
        db.ex("UPDATE cargo_market SET owner_id=?, owner_age=?, minute=minute+? WHERE id=1", (o["id"], o["game_age"], d))
        s = state()
    return s


def _walk(seed, key, day):
    """(price against the usual one, news: 1 up, -1 down, 0 none) on a day."""
    g, w = GOODS[key], _walks.setdefault((seed, key), [])
    while len(w) <= day:
        r = random.Random(f"{seed}:{key}:{len(w)}")  # nosec B311  # game randomness, not security
        x = math.log(w[-1][0]) * (1 - PULL) if w else r.gauss(0, 2 * g["move"])
        x, news = x + r.gauss(0, g["move"]), 0
        if w and r.random() < SHOCK_CHANCE:
            news = 1 if r.random() < 0.5 else -1
            x += news * r.uniform(*SHOCK)
        w.append((math.exp(max(-0.7, min(0.6, x))), news))
    return w[day]


def price(key, day, seed=None):
    from . import worldevents
    return float(round(GOODS[key]["usual"] * _walk(seed or state()["seed"], key, day)[0] * worldevents.cargo(key, day)))


# ------------------------------------------------------------------------------------------------ the cities
def games():
    """The games this company drives, both while nobody has yet."""
    got = {r["game"] for r in db.q("SELECT DISTINCT game FROM jobs UNION SELECT DISTINCT game FROM trucks")} & set(STORES)
    return [g for g in STORES if g in got] or list(STORES)


@functools.lru_cache(maxsize=1)
def _lists():
    from . import RES, savegame
    return savegame.load_static(RES)[0]


def cities():
    """{"ats:denver": {key, game, city_id, city, region, label, company, stores}} of every city with companies, map mods included.
    stores: {kind: who rents that out there, "" when nobody does}; company is the warehouse's."""
    from . import mapmods
    lists, out = _lists(), {}
    for g in games():
        base = {c["id"]: c for c in lists.get("cities", {}).get(g, [])}
        cos = {c["id"]: c["name"] for c in lists.get("companies", {}).get(g, [])}
        at = {k: set(v) for k, v in lists.get("depots", {}).get(g, {}).items() if v and k in base}
        mods = {}
        for r in mapmods.rows(g):
            at.setdefault(r["city_id"], set()).add(r["company_id"])
            mods.setdefault(r["city_id"], r)
        seen = {r["city_id"] for r in db.q("SELECT city_id FROM map_cities WHERE game=?", (g,))}
        for cid, ids in at.items():
            if seen and cid not in seen:
                continue
            name, region = (base[cid]["name"], base[cid].get("country") or "") if cid in base else (mods[cid]["city"], mods[cid]["region"] or "")
            keep = lambda who: next((cos.get(x, x) for x in who[g] if x in ids), "")  # noqa: E731, B023  # used at once
            store = keep(STORES)
            out[f"{g}:{cid}"] = {"key": f"{g}:{cid}", "game": g, "city_id": cid, "city": name, "region": region,
                                 "label": name + (f", {region}" if region else ""), "company": store,
                                 "stores": {k: keep(SPECIAL[k]) if k in SPECIAL else store for k in RENT}}
    return dict(sorted(out.items(), key=lambda x: (x[1]["game"], x[1]["region"].lower(), x[1]["city"].lower())))


def city_level(key, city, day, seed):
    """A city's price against the market's that day: part of it always there, part of it coming and going."""
    r = lambda what, by: random.Random(f"{seed}:{key}:{city}:{what}").gauss(0, by)  # noqa: E731  # nosec B311  # game randomness, not security
    n, part = divmod(day, CITY_STEP)
    part /= CITY_STEP
    x = r("usual", CITY_USUAL) + r(n, CITY_MOVE) * (1 - part) + r(n + 1, CITY_MOVE) * part
    from . import worldevents
    return (1 + CITY_MOST * math.tanh(x / CITY_MOST)) * worldevents.cargo_in(key, city, day)        # never past the most, and never stuck at it; a world event there comes on top


def city_price(key, city, s):
    return float(round(price(key, s["day"], s["seed"]) * city_level(key, city, s["day"], s["seed"])))


def order_price(p, n):
    """What a ton costs in an order of n tons."""
    return round(p * (1 - BULK_OFF), 2) if n > BULK else p


def offered(key, day, seed=None):
    """How many tons the market has on a day, before what the company bought."""
    r = random.Random(f"{seed or state()['seed']}:{key}:{day}:offer")  # nosec B311  # game randomness, not security
    return r.randint(*GOODS[key]["offer"])


def age(x, now=None):
    """How many whole real days ago cargo (a lot or an order) was bought."""
    return int(max(0.0, (now or time.time()) - x["since"]) // REAL_DAY)


def quality(key, age):
    """What's left of a ton's worth so many real days after it was bought: 1 while it's fresh, 0 when it's to be thrown away."""
    fresh = GOODS[key]["fresh"]
    return 1.0 if not fresh else round(max(0.0, 1 - SPOIL * max(0, age - fresh)), 2)


def worth(lot, s):
    """What one ton of it sells for today, after the market's fee."""
    return round(price(lot["good"], s["day"], s["seed"]) * quality(lot["good"], age(lot)) * (1 - FEE), 2)


def used(kind, place=None):
    """Tons in storage of a kind, in one place or in all of them."""
    return round(sum(r["tons"] for r in db.q("SELECT good, tons, place FROM cargo_lots") if GOODS[r["good"]]["kind"] == kind and place in (None, r["place"])), 6)


def coming(kind, place, sale=None):
    """Tons this place keeps room for: still to come from elsewhere (sale=0), or to be hauled off (sale=1). What goes from
    one storage of the company's to another counts in both until it's there."""
    from . import linkup
    return round(linkup.held_tons(kind, place, sale) + sum(r["tons"] for r in db.q("SELECT good, tons, sale FROM cargo_orders WHERE place=? UNION ALL SELECT good, tons, 1 FROM cargo_orders WHERE from_place=?", (place, place)) if GOODS[r["good"]]["kind"] == kind and sale in (None, r["sale"])), 6)


def room(at, kind):
    """Tons of a kind this place holds: the rented units, and the yards of the company's own sites there (industries.py)."""
    from . import industries
    return round(at[kind] * ROOM + industries.yard_room(at["game"], at["city_id"], kind), 6)


def tidy():
    """Forget the cities where nothing is rented and there's no site either."""
    db.ex("DELETE FROM cargo_storage WHERE dry=0 AND cold=0 AND silo=0 AND fuel=0 AND foodtank=0 AND NOT EXISTS "
          "(SELECT 1 FROM industry_sites i WHERE i.game=cargo_storage.game AND i.city_id=cargo_storage.city_id)")


def places():
    return db.q("SELECT * FROM cargo_storage ORDER BY city COLLATE NOCASE, id")


def _place(pid, kind=None, yards=False):
    """The storage with that id; without one, the only one there is (of that kind; yards: the company's own count too).
    None when that isn't clear."""
    if pid in (None, ""):
        got = [p for p in places() if not kind or (room(p, kind) if yards else p[kind])]
        return got[0] if len(got) == 1 else None
    return db.one("SELECT * FROM cargo_storage WHERE id=?", (int(pid),)) if str(pid).isdecimal() and len(str(pid)) < 13 else None


def stock_value():
    from . import linkup
    s = state()
    return round(linkup.stock_value(s) + sum(worth(x, s) * x["tons"] for x in db.q("SELECT * FROM cargo_lots")) + sum(back_price(x, s) * x["tons"] for x in db.q("SELECT * FROM cargo_orders")), 2)


def back_price(order, s):
    """What a ton still waiting in its city sells back for: never more than was paid, so waiting is no way to trade.
    Cargo on its way out of storage is worth what it is in storage."""
    if order.get("sale") or order.get("from_place"):
        return worth(order, s)
    p = min(order["price"], city_price(order["good"], f"{order['game']}:{order['city_id']}", s))
    return round(p * quality(order["good"], age(order)) * (1 - FEE), 2)


def sale_price(key, days, city, s):
    """What a ton so many real days old brings in a city today, after the market's fee."""
    return round(city_price(key, city, s) * quality(key, days) * (1 - FEE), 2)


# ------------------------------------------------------------------------------------------------ trading
def _count(v):
    """A weight in tons to the gram, 0 when it isn't one."""
    try:
        n = round(float(v), 6)
    except (TypeError, ValueError):
        return 0
    return n if 0.0004 <= n <= 1000 else 0            # a pound at least


def buy(uid, key, tons, place=None, slack=0.0, city=None):
    """Buy so many metric tons (slack: how far a rounded number may be over what there is) for storage in one place: at the
    market's price, there at once, or in a city ("ats:reno") at its price, to be hauled there. Returns (ok, message)."""
    g, n = GOODS.get(key), _count(tons)
    if not enabled():
        return False, "The Cargo Market is turned off in this company."
    if not g or not n:
        return False, "Pick a cargo and how much of it to buy."
    src = cities().get(city) if city else None
    if city and not src:
        return False, "Pick the city to buy it in."
    with bank.lock:
        s = process()
        left = round(offered(key, s["day"], s["seed"]) - bought(key, s["day"]), 6)
        if n > left + slack or left <= 0:
            return False, f"The market has only {_wt(left)} of {g['name'].lower()} left today." if left > 0 else f"No {g['name'].lower()} left today. Look again tomorrow, in the game."
        at = _place(place, g["kind"], True)
        if not at:
            return False, "Pick the city to store it in." if any(room(p, g["kind"]) for p in places()) else f"Rent {KIND_NAMES[g['kind']].lower()} first."
        if src and (src["game"] != at["game"] or src["city_id"] == at["city_id"]):
            return False, f"{src['city']} and {at['city']} aren't in the same game." if src["game"] != at["game"] else f"The cargo is already in {at['city']}. Buy it on the market instead, no hauling needed."
        free = round(room(at, g["kind"]) - used(g["kind"], at["id"]) - coming(g["kind"], at["id"]), 6)
        if n > free + slack or free <= 0:
            return False, f"Not enough {KIND_NAMES[g['kind']].lower()} in {at['city']}: there's room for {_wt(max(0, free))}. Rent more first."
        n = min(left if left - n <= slack else n, free)      # all that's left, not all but a crumb
        p = order_price(city_price(key, city, s) if src else price(key, s["day"], s["seed"]), n)
        cost = round(p * n, 2)
        if growth.company_cash() < cost:
            return False, f"The company account doesn't have {_cur(cost)}."
        now, c = time.time(), db.conn()
        if src:
            with c:
                oid = c.execute("INSERT INTO cargo_orders(good, tons, price, since, game, city_id, city, region, company, place, user_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                (key, n, p, now, src["game"], src["city_id"], src["city"], src["region"], src["stores"][g["kind"]], at["id"], uid, now)).lastrowid
                _trade(c, "buy", key, n, p, -cost, 0, s["day"], src["city"], uid, now)
                _line(c, "cargo stock", -cost, f"Cargo Market: bought {_wt(n, at['game'])} of {g['name'].lower()} in {src['city']}, to haul to {at['city']}", now)
            made = make_loads(uid, oid)[2]
            return True, (f"Bought {_wt(n)} of {g['name'].lower()} in {src['city']} for {_cur(cost)}. {made} load{'' if made == 1 else 's'} to {at['city']} "
                          f"{'is' if made == 1 else 'are'} waiting in Dispatch.")
        with c:
            c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, user_id, created_at) VALUES (?,?,?,?,?,?,?)", (at["id"], key, n, p, now, uid, now))
            _trade(c, "buy", key, n, p, -cost, 0, s["day"], at["city"], uid, now)
            _line(c, "cargo stock", -cost, f"Cargo Market: bought {_wt(n, at['game'])} of {g['name'].lower()}, stored in {at['city']}", now)
    return True, f"Bought {_wt(n)} of {g['name'].lower()} for {_cur(cost)}, stored in {at['city']}{f', with {BULK_OFF:.0%} off for buying over {_wt(BULK)}' if n > BULK else ''}."


def bought(key, day):
    return db.val("SELECT SUM(tons) FROM cargo_trades WHERE kind='buy' AND good=? AND day=?", (key, day), 0) or 0


def _trade(c, kind, key, n, p, amount, gain, day, city, uid, now):
    c.execute("INSERT INTO cargo_trades(kind, good, tons, price, amount, gain, day, city, user_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (kind, key, n, p, amount, gain, day, city, uid, now))


def _line(c, category, amount, text, now):
    if round(amount, 2):
        c.execute("INSERT INTO ledger(account, category, amount, description, created_at) VALUES ('company',?,?,?,?)", (category, round(amount, 2), text, now))


def _close(lot, n, p, kind, s, uid, now=None):
    """n tons of a lot leave storage at p each: sold, or thrown away at 0. Returns (what came in, what was made)."""
    now, name = now or time.time(), GOODS[lot["good"]]["name"].lower()
    got, cost = round(p * n, 2), round(lot["price"] * n, 2)
    c, at = db.conn(), db.one("SELECT city, game FROM cargo_storage WHERE id=?", (lot["place"],)) or {"city": "", "game": None}
    with c:
        if n == lot["tons"]:
            c.execute("DELETE FROM cargo_lots WHERE id=?", (lot["id"],))
        else:
            c.execute("UPDATE cargo_lots SET tons=? WHERE id=?", (round(lot["tons"] - n, 6), lot["id"]))
        _trade(c, kind, lot["good"], n, p, got, round(got - cost, 2), s["day"], at["city"], uid, now)
        text = f"Cargo Market: {'sold' if kind == 'sell' else 'threw away'} {_wt(n, at['game'])} of {name}"
        _line(c, "cargo stock", cost, text, now)
        _line(c, "cargo trading", got - cost, text, now)
    return got, round(got - cost, 2)


def sell(uid, lot_id, tons, slack=0.0):
    n = _count(tons)
    with bank.lock:
        s = process()
        lot = db.one("SELECT * FROM cargo_lots WHERE id=?", (lot_id,))
        if not lot:
            return False, "That cargo isn't in storage any more."
        if not n or n > lot["tons"] + slack:
            return False, f"There's {_wt(lot['tons'])} of it. Pick that or less."
        if lot["tons"] - n <= slack:                 # all of it, not all but a crumb
            n = lot["tons"]
        got, gain = _close(lot, n, worth(lot, s), "sell", s, uid)
    return True, f"Sold {_wt(n)} of {GOODS[lot['good']]['name'].lower()} for {_cur(got)}: {_cur(abs(gain))} {'made' if gain >= 0 else 'lost'}."


def send(uid, lot_id, tons, city, slack=0.0):
    """Haul cargo out of storage to a city ("ats:reno") and sell it there when it's delivered. Returns (ok, message)."""
    n, to = _count(tons), cities().get(city)
    if not to:
        return False, "Pick the city to sell it in."
    with bank.lock:
        s = process()
        lot = db.one("SELECT * FROM cargo_lots WHERE id=?", (lot_id,))
        if not lot:
            return False, "That cargo isn't in storage any more."
        at, g = db.one("SELECT * FROM cargo_storage WHERE id=?", (lot["place"],)), GOODS[lot["good"]]
        if to["game"] != at["game"] or to["city_id"] == at["city_id"]:
            return False, f"{at['city']} and {to['city']} aren't in the same game." if to["game"] != at["game"] else f"The cargo is already in {at['city']}. Pick another city, or sell it from storage."
        if not n or n > lot["tons"] + slack:
            return False, f"There's {_wt(lot['tons'])} of it. Pick that or less."
        if lot["tons"] - n <= max(slack, CRUMB):
            n = lot["tons"]
        c = db.conn()
        with c:
            if n == lot["tons"]:
                c.execute("DELETE FROM cargo_lots WHERE id=?", (lot["id"],))
            else:
                c.execute("UPDATE cargo_lots SET tons=? WHERE id=?", (round(lot["tons"] - n, 6), lot["id"]))
            oid = c.execute("INSERT INTO cargo_orders(good, tons, price, since, game, city_id, city, region, company, place, warned, user_id, created_at, sale, to_id, to_city, to_region, to_company) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
                            (lot["good"], n, lot["price"], lot["since"], at["game"], at["city_id"], at["city"], at["region"], at[KEEPER[g["kind"]]], at["id"], lot["warned"], uid, time.time(),
                             to["city_id"], to["city"], to["region"], to["stores"][g["kind"]])).lastrowid
        made = make_loads(uid, oid)[2]
    return True, (f"{made} load{'' if made == 1 else 's'} of {g['name'].lower()} to {to['city']} {'is' if made == 1 else 'are'} waiting in Dispatch: {_wt(n)}. "
                  f"It's sold when it's delivered, at {to['city']}'s price that day.")


def move(uid, src, dst, good, tons, run_id=0, deal=None):
    """Haul so many tons out of one storage of the company's into another one, the oldest first: one order, one trailer.
    deal: {id, city_id, city, region, company} of the customer it goes to instead (supplydeals.py; line: a project's, bigprojects.py), so it's a sale. Called under the lock, with that much there and room for it. Returns the order's id."""
    c, left, paid, since, warned = db.conn(), tons, 0.0, time.time(), 1
    with c:
        for r in c.execute("SELECT * FROM cargo_lots WHERE place=? AND good=? ORDER BY since, id", (src["id"], good)).fetchall():
            take = min(left, r["tons"])
            if take <= 0:
                break
            left, paid, since, warned = round(left - take, 6), paid + take * r["price"], min(since, r["since"]), min(warned, r["warned"])
            if r["tons"] - take < 1e-6:
                c.execute("DELETE FROM cargo_lots WHERE id=?", (r["id"],))
            else:
                c.execute("UPDATE cargo_lots SET tons=ROUND(tons-?, 6) WHERE id=?", (take, r["id"]))
        n = round(tons - left, 6)
        oid = c.execute("INSERT INTO cargo_orders(good, tons, price, since, game, city_id, city, region, company, place, warned, user_id, created_at, from_place, run_id, project_line, sale, deal_id, to_id, to_city, to_region, to_company) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (good, n, paid / n, since, src["game"], src["city_id"], src["city"], src["region"], src[KEEPER[GOODS[good]["kind"]]], src["id"] if deal else dst["id"], warned, uid, time.time(), 0 if deal else src["id"], run_id, (deal or {}).get("line", 0),
                         *((1, deal["id"], deal["city_id"], deal["city"], deal["region"], deal["company"]) if deal else (0, 0, "", "", "", "")))).lastrowid
    make_loads(uid, oid)
    return oid


# ------------------------------------------------------------------------------------------------ hauling
def trailer_tons(key, game):
    """What a trailer of it carries: the average of what this company has hauled, a usual load when it never has."""
    ids = GAME_CARGO[key][game]
    kg = db.val(f"SELECT AVG(cargo_mass) FROM jobs WHERE game=? AND cargo_mass>0 AND status IN ('delivered','pending_review') AND cargo_id IN ({','.join('?' * len(ids))})", (game, *ids))  # nosec B608  # only ? marks
    return min(LOAD_MOST, max(LOAD_LEAST, kg / 1000)) if kg else LOAD


def _order_loads(oid):
    """An order's loads still to be delivered, with their contract, and moving: what the game says is on the trailer now, in tons."""
    return db.q("SELECT l.contract_id, c.status, c.assigned_user_id, c.crew_id, COALESCE(u.display_name, k.name) who, "
                "CASE WHEN j.status='in_progress' THEN COALESCE(j.cargo_mass, 0) / 1000.0 WHEN t.id IS NOT NULL THEN t.tons END moving "
                "FROM cargo_loads l JOIN contracts c ON c.id=l.contract_id LEFT JOIN jobs j ON j.id=c.job_id LEFT JOIN users u ON u.id=c.assigned_user_id "
                "LEFT JOIN crew k ON k.id=c.crew_id AND c.status='assigned' LEFT JOIN crew_trips t ON t.contract_id=c.id AND t.status='going' "
                "WHERE l.order_id=? AND l.state='open' ORDER BY l.contract_id", (oid,))


def _missing(o, loads):
    """How many more loads the order needs."""
    if o["run_id"] or o["deal_id"] or o["project_line"]:       # a supply run's, deal's or project's order is one trailer
        return 0 if loads else 1
    each = trailer_tons(o["good"], o["game"])
    left = o["tons"] - sum(x["moving"] or each for x in loads)
    return max(0, min(MOST_LOADS - len(loads), math.ceil(round(left / each, 6)))) if left > CRUMB else 0


def _post(o, n, uid):
    """Post n contracts for an order."""
    at, g = db.one("SELECT * FROM cargo_storage WHERE id=?", (o["place"],)), GOODS[o["good"]]
    to = (o["to_city"], o["to_id"], o["to_company"]) if o["sale"] else (at["city"], at["city_id"], at[KEEPER[g["kind"]]])
    why = f"The company's own cargo, for a supply deal in {to[0]}." if o["deal_id"] else f"The company's own cargo, sold in {to[0]} when it's delivered." if o["sale"] else "The company's own cargo, for its storage."
    cid = GAME_CARGO[o["good"]][o["game"]][0]
    name = next((c["name"] for c in _lists().get(o["game"], []) if c["id"] == cid), g["name"])
    title = f"Our {g['name'].lower()} to {to[0]}"
    site = None
    if o["project_line"]:                                # a project's load: the cargo the site asked for, to the company that takes it in
        from . import bigprojects
        site = bigprojects.own_load(o["project_line"])
        title, why, name, cid, to = site["title"], site["notes"], site["cargo"], site["cargo_id"], (to[0], to[1], site["to_company"])
    note = "" if site else f" The game has no {g['name'].lower()}, so in the game it's {name.lower()}." if (o["good"], o["game"]) in STAND_IN else ""
    now, c = time.time(), db.conn()
    with c:
        for _ in range(n):
            k = c.execute("INSERT INTO contracts(title, game, source_city, source_city_id, source_company, destination_city, destination_city_id, destination_company, cargo, cargo_id, "
                          "bonus, notes, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
                          (title, o["game"], o["city"], o["city_id"], o["company"], *to, name, cid,
                           why + note, uid, now)).lastrowid
            c.execute("INSERT INTO cargo_loads(contract_id, order_id) VALUES (?,?)", (k, o["id"]))
            if site:
                c.execute("INSERT INTO big_project_loads(contract_id, project_id, line_id, own) VALUES (?,?,?,1)", (k, site["project_id"], o["project_line"]))


def make_loads(uid, oid):
    """Post the loads an order still needs. Returns (ok, message, how many)."""
    with bank.lock:
        o = db.one("SELECT * FROM cargo_orders WHERE id=?", (oid,))
        if not o:
            return False, "That cargo isn't waiting any more.", 0
        n = _missing(o, _order_loads(oid))
        db.update("cargo_orders", oid, paused=0)
        if n:
            _post(o, n, uid)
    return (True, f"{n} load{'' if n == 1 else 's'} posted in Dispatch.", n) if n else (False, "Its loads are in Dispatch already.", 0)


def _mark(contract_id, now):
    db.ex("UPDATE cargo_loads SET state=? WHERE contract_id=?", (now, contract_id))


def _drop_loads(oid, all_=False):
    """Take back an order's contracts nobody is driving (all_: those too, the order is gone)."""
    for x in _order_loads(oid):
        if x["moving"] is None or all_:
            _mark(x["contract_id"], "closed")
        if x["moving"] is None:
            db.ex("UPDATE contracts SET status='cancelled' WHERE id=? AND status IN ('open','assigned')", (x["contract_id"],))
            if x["assigned_user_id"]:
                db.notify(x["assigned_user_id"], f"Contract #{x['contract_id']} isn't needed any more: the cargo is all taken care of.", "/dispatch", "info")


def _write_off(o, n, kind, s, uid, text):
    """n tons of an order are lost. Returns what they had cost."""
    now, cost, c = time.time(), round(o["price"] * n, 2), db.conn()
    with c:
        c.execute("UPDATE cargo_orders SET tons=? WHERE id=?", (round(o["tons"] - n, 6), o["id"]))
        _trade(c, kind, o["good"], n, 0.0, 0.0, -cost, s["day"], o["city"], uid, now)
        _line(c, "cargo stock", cost, text, now)
        _line(c, "cargo trading", -cost, text, now)
    o["tons"] = round(o["tons"] - n, 6)
    return cost


def _arrive(o, job, s):
    """A load was delivered: what the trailer carried, less what was damaged, goes into storage or is sold there."""
    g, at = GOODS[o["good"]], db.one("SELECT * FROM cargo_storage WHERE id=?", (o["place"],))
    n = min(o["tons"], round((job["cargo_mass"] or 0) / 1000, 6) or trailer_tons(o["good"], o["game"]))
    if o["tons"] - n < CRUMB:
        n = o["tons"]
    bad = round(n * min(1.0, max(0.0, job["cargo_damage"] or 0)), 6)
    lost = _write_off(o, bad, "damaged", s, job["user_id"], f"Cargo Market: {_wt(bad, o['game'])} of {g['name'].lower()} damaged on load #{job['id']}") if bad >= CRUMB else 0
    bad = bad if bad >= CRUMB else 0                     # what the company made itself had cost nothing, but it's gone all the same
    good = round(n - bad, 6)
    if o["sale"]:
        _sold(o, good, job, s, bad, lost)
        if (o["deal_id"] or o["project_line"]) and o["tons"] >= CRUMB:          # as below: the next load takes the rest
            _put_back(o)
        return
    c = db.conn()
    with c:
        if good > 0:
            c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, user_id, created_at) VALUES (?,?,?,?,?,?,?)", (at["id"], o["good"], good, o["price"], o["since"], job["user_id"], time.time()))
        c.execute("UPDATE cargo_orders SET tons=? WHERE id=?", (round(o["tons"] - good, 6), o["id"]))
    o["tons"] = round(o["tons"] - good, 6)
    if o["run_id"]:
        db.ex("UPDATE supply_runs SET trips=trips+1, moved=ROUND(moved+?, 6) WHERE id=?", (good, o["run_id"]))
        if o["tons"] >= CRUMB:                           # it didn't all fit on the trailer: the rest goes with the next load
            _put_back(o)
    growth.notify_admins(f"{_wt(good, o['game'])} of {g['name'].lower()} from {o['city']} is in storage in {at['city']} (load #{job['id']})." + _damaged(o, bad, lost), "/cargo-market", "warning" if bad else "success")


def _damaged(o, bad, lost):
    return f" {_wt(bad, o['game'])} arrived damaged{f': {_cur(lost)} lost' if lost else ''}." if bad else ""


def _sells_at(o, s):
    """What a ton of a sale brings where it goes: the city's price today, or what a project's site there pays."""
    if o["project_line"]:
        from . import bigprojects
        p = bigprojects.site_price(o, s)
        if p:
            return p
    return sale_price(o["good"], age(o), f"{o['game']}:{o['to_id']}", s)


def _sold(o, n, job, s, bad, lost):
    """n tons of a sale arrived in good shape: they bring that city's price today."""
    name, now, c = GOODS[o["good"]]["name"].lower(), time.time(), db.conn()
    p = _sells_at(o, s)
    from . import supplydeals
    deal, want = supplydeals.takes(o)
    want = min(n, want)                                  # at the deal's price; more than that, or a deal that's over, at the city's
    part = round(deal["price"] * quality(o["good"], age(o)) * want, 2) if deal else 0.0
    got, cost, cat = round(part + p * (n - want), 2), round(o["price"] * n, 2), "supply deals" if deal else "cargo trading"
    p = round(got / n, 2) if deal and n > 0 else p
    text = f"{'Supply deal' if deal else 'Cargo Market'}: sold {_wt(n, o['game'])} of {name} in {o['to_city']} (load #{job['id']})"
    with c:
        if deal and n > 0:
            supplydeals.delivered(c, deal, want, part)
        c.execute("UPDATE cargo_orders SET tons=? WHERE id=?", (round(o["tons"] - n, 6), o["id"]))
        if n > 0:
            _trade(c, "sell", o["good"], n, p, got, round(got - cost, 2), s["day"], o["to_city"], job["user_id"], now)
            _line(c, "cargo stock", cost, text, now)
            _line(c, cat, got - cost, text, now)
    o["tons"] = round(o["tons"] - n, 6)
    gain = got - cost
    growth.notify_admins((f"Sold {_wt(n, o['game'])} of {name} in {o['to_city']} for {_cur(got)}: {_cur(abs(gain))} {'made' if gain >= 0 else 'lost'} (load #{job['id']})." if n > 0 else f"Load #{job['id']} of {name} to {o['to_city']} was ruined.")
                         + _damaged(o, bad, lost), "/cargo-market", "warning" if bad or gain < 0 else "success")


def _follow(s):
    """See what became of every load's contract, then make each order's loads fit what's still waiting."""
    from . import crewloads
    for x in db.q("SELECT l.*, c.status, c.job_id FROM cargo_loads l JOIN cargo_orders o ON o.id=l.order_id LEFT JOIN contracts c ON c.id=l.contract_id ORDER BY l.contract_id"):
        if x["state"] == "closed" and x["status"] in ("open", "assigned"):
            _mark(x["contract_id"], "open")           # reopened in Dispatch
        if x["state"] == "done" or x["status"] in ("open", "assigned"):
            continue
        job = db.one("SELECT * FROM jobs WHERE id=? AND status IN ('delivered','pending_review')", (x["job_id"],)) if x["status"] == "completed" and x["job_id"] else None
        if x["status"] == "completed" and not x["job_id"]:
            job = crewloads.job(x["contract_id"])        # a crew driver brought it
        if x["state"] == "closed" and not job:
            continue                                     # called off for good. With a job: cancelled in Dispatch, delivered all the same
        _mark(x["contract_id"], "done" if job else "closed")
        if job:
            _arrive(db.one("SELECT * FROM cargo_orders WHERE id=?", (x["order_id"],)), job, s)
        else:                                            # cancelled, or closed without a delivery: it waits until someone says so
            db.update("cargo_orders", x["order_id"], paused=1)
    for o in db.q("SELECT * FROM cargo_orders"):
        g, old = GOODS[o["good"]], age(o)
        if o["tons"] >= CRUMB and quality(o["good"], old) <= 0:
            lost = _write_off(o, o["tons"], "spoiled", s, None, f"Cargo Market: threw away {_wt(o['tons'], o['game'])} of {g['name'].lower()} in {o['city']}")
            growth.notify_admins(f"The {g['name'].lower()} waiting in {o['city']} went bad and had to be thrown away{f': {_cur(lost)} lost' if lost else ''}.", "/cargo-market", "error")
        elif o["tons"] >= CRUMB and g["fresh"] and old >= g["fresh"] and not o["warned"]:
            db.update("cargo_orders", o["id"], warned=1)
            growth.notify_admins(f"The {g['name'].lower()} waiting in {o['city']} is past its best: it loses {SPOIL:.0%} of its worth every day. Haul it soon.", "/cargo-market", "warning")
        if o["tons"] < CRUMB:
            _drop_loads(o["id"], True)
            db.ex("DELETE FROM cargo_loads WHERE order_id=?", (o["id"],))
            db.ex("DELETE FROM cargo_orders WHERE id=?", (o["id"],))
            continue
        loads = _order_loads(o["id"])
        if sum(x["moving"] or 0 for x in loads) >= o["tons"] - CRUMB:
            if any(x["moving"] is None for x in loads):
                _drop_loads(o["id"])                     # the trailers under way carry all of it
        elif not o["paused"]:
            n = _missing(o, loads)
            if n:
                _post(o, n, o["user_id"])


def sell_back(uid, oid):
    """Sell what's waiting in its city again, or put what was to be sold elsewhere back in storage, when no trailer is on the way with it."""
    with bank.lock:
        s = process()
        o = db.one("SELECT * FROM cargo_orders WHERE id=?", (oid,))
        if not o:
            return False, "That cargo isn't waiting any more."
        if any(x["moving"] is not None for x in _order_loads(oid)):
            return False, "A driver is on the way with some of it. " + ("Put the rest back once it's delivered." if o["sale"] or o["from_place"] else "Sell the rest once it's delivered.")
        if o["sale"] or o["from_place"]:
            return True, _put_back(o)
        got, gain = _back(o, s, uid)
    return True, f"Sold {_wt(o['tons'])} of {GOODS[o['good']]['name'].lower()} back in {o['city']} for {_cur(got)}: {_cur(-gain)} lost."


def _put_back(o):
    """Cargo that was to be hauled out of storage is there again. Its room was kept."""
    _drop_loads(o["id"], True)
    o = dict(o, place=o["from_place"] or o["place"])
    same, c = db.one("SELECT id FROM cargo_lots WHERE place=? AND good=? AND price=? AND since=?", (o["place"], o["good"], o["price"], o["since"])), db.conn()
    with c:
        if same:
            c.execute("UPDATE cargo_lots SET tons=ROUND(tons+?, 6) WHERE id=?", (o["tons"], same["id"]))
        else:
            c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, warned, user_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (o["place"], o["good"], o["tons"], o["price"], o["since"], o["warned"], o["user_id"], time.time()))
        c.execute("DELETE FROM cargo_loads WHERE order_id=?", (o["id"],))
        c.execute("DELETE FROM cargo_orders WHERE id=?", (o["id"],))
    return f"{_wt(o['tons'])} of {GOODS[o['good']]['name'].lower()} is back in storage in {o['city']}."


def _back(o, s, uid, now=None):
    now, p, c = now or time.time(), back_price(o, s), db.conn()
    got, cost = round(p * o["tons"], 2), round(o["price"] * o["tons"], 2)
    text = f"Cargo Market: sold {_wt(o['tons'], o['game'])} of {GOODS[o['good']]['name'].lower()} {'' if o['sale'] or o['from_place'] else 'back '}in {o['city']}"
    _drop_loads(o["id"], True)
    with c:
        c.execute("DELETE FROM cargo_loads WHERE order_id=?", (o["id"],))
        c.execute("DELETE FROM cargo_orders WHERE id=?", (o["id"],))
        _trade(c, "sell", o["good"], o["tons"], p, got, round(got - cost, 2), s["day"], o["city"], uid, now)
        _line(c, "cargo stock", cost, text, now)
        _line(c, "cargo trading", got - cost, text, now)
    return got, round(got - cost, 2)


def liquidate(now=None):
    """Bankruptcy: everything in storage is sold and the units are given up."""
    from . import linkup
    with bank.lock:
        s = process()
        linkup.close_offers(now)
        for lot in db.q("SELECT * FROM cargo_lots"):
            _close(lot, lot["tons"], worth(lot, s), "sell", s, None, now)
        for o in db.q("SELECT * FROM cargo_orders"):
            _back(o, s, None, now)
        db.ex("DELETE FROM cargo_storage")


def take_over(c, src, now, contracts_off=0):
    """A bought company's cargo joins this one's storage, inside the buyout's transaction (buyout_merge.py). The seller's
    price for it was part of what was paid, so that's what each ton cost now. It stays as old as it was, in the city
    it was in, and rented units come along only where there's no room for it. Cargo still to be hauled is in storage too: its loads are called off."""
    from . import industries
    theirs, mine = src.execute("SELECT * FROM cargo_market WHERE id=1").fetchone(), c.execute("SELECT * FROM cargo_market WHERE id=1").fetchone()
    lots_ = [dict(r) for r in src.execute("SELECT * FROM cargo_lots") if r["good"] in GOODS and r["tons"] > 0]
    lots_ += [dict(r) for r in src.execute("SELECT * FROM cargo_orders") if r["good"] in GOODS and r["tons"] > 0]
    if src.execute("SELECT 1 FROM sqlite_master WHERE name='link_offers'").fetchone():               # offered to a linked company, and not sold
        lots_ += [dict(r, sale=1) for r in src.execute("SELECT * FROM link_offers WHERE side='out' AND state='open'") if r["good"] in GOODS]
    lots_ = [dict(x, place=x.get("from_place") or x["place"]) for x in lots_]              # not hauled yet: still where it came from
    for r in src.execute("SELECT contract_id FROM cargo_loads").fetchall():
        c.execute("UPDATE contracts SET status='cancelled' WHERE id=? AND status IN ('open','assigned')", (r["contract_id"] + contracts_off,))
    if not theirs or not mine or not lots_:
        return 0
    s = {"seed": theirs["seed"], "day": int(theirs["minute"] // gametime.DAY)}
    at = {}
    for p in src.execute("SELECT * FROM cargo_storage").fetchall():
        if any(x["place"] == p["id"] for x in lots_):
            c.execute("INSERT OR IGNORE INTO cargo_storage(game, city_id, city, region) VALUES (?,?,?,?)", (p["game"], p["city_id"], p["city"], p["region"]))
            for col in sorted(set(KEEPER.values()) & set(p.keys())):
                c.execute(f"UPDATE cargo_storage SET {col}=? WHERE game=? AND city_id=? AND {col}=''", (p[col], p["game"], p["city_id"]))  # nosec B608  # fixed names
            at[p["id"]] = c.execute("SELECT id FROM cargo_storage WHERE game=? AND city_id=?", (p["game"], p["city_id"])).fetchone()["id"]
    lots_ = [x for x in lots_ if x["place"] in at]
    for x in lots_:
        c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, warned, user_id, created_at) VALUES (?,?,?,?,?,?,NULL,?)",
                  (at[x["place"]], x["good"], x["tons"], back_price(x, s) if "city_id" in x else worth(x, s), x["since"], x["warned"], now))
    for k, pid in ((k, pid) for k in RENT for pid in at.values()):
        full = sum(r["tons"] for r in c.execute("SELECT good, tons FROM cargo_lots WHERE place=?", (pid,)) if GOODS[r["good"]]["kind"] == k)
        own = industries.yard_room(*c.execute("SELECT game, city_id FROM cargo_storage WHERE id=?", (pid,)).fetchone(), k, c)
        c.execute(f"UPDATE cargo_storage SET {k}=MAX({k}, ?) WHERE id=?", (math.ceil(round(max(0, full - own) / ROOM, 6)), pid))  # nosec B608  # fixed names
    return round(sum(x["tons"] for x in lots_), 6)


# ------------------------------------------------------------------------------------------------ storage
def rent(uid, kind, city=None):
    """One more unit in a city ("ats:denver"); without one, where the company already rents."""
    if not enabled():
        return False, "The Cargo Market is turned off in this company."
    if kind not in RENT:
        return False, "Pick a kind of storage."
    if not city:
        at = _place(None)
        city = at and f"{at['game']}:{at['city_id']}"
    at = cities().get(city)
    if not at:
        return False, "Pick a city for the storage."
    who, col = at["stores"][kind], KEEPER[kind]
    if not who:
        return False, f"Nobody rents out {'storage' if kind in ('dry', 'cold') else KIND_NAMES[kind].lower()} in {at['city']}. Pick another city."
    with bank.lock:
        s = process()
        if s[kind] >= MOST_UNITS:
            return False, f"{MOST_UNITS} units of each, in all cities together, is the most."
        if growth.company_cash() < RENT[kind]:
            return False, f"The company account doesn't have {_cur(RENT[kind])}."
        db.ex(f"INSERT INTO cargo_storage(game, city_id, city, region, {col}, {kind}) VALUES (?,?,?,?,?,1) "  # nosec B608  # a kind of storage, checked above
              f"ON CONFLICT(game, city_id) DO UPDATE SET {kind}={kind}+1, {col}=excluded.{col}", (at["game"], at["city_id"], at["city"], at["region"], who))
        growth.post("storage rent", -RENT[kind], f"{KIND_NAMES[kind]} in {at['city']}: a new unit's first day")
        db.audit(uid, "cargo storage", f"rented a unit in {at['label']}: {KIND_NAMES[kind].lower()}")
    return True, f"{KIND_NAMES[kind]} rented at {who} in {at['city']}: room for {_wt(ROOM)} more, {_cur(RENT[kind])} a game day."


def give_up(uid, kind, place=None):
    if kind not in RENT:
        return False, "Pick a kind of storage."
    with bank.lock:
        process()
        at = _place(place, kind)
        if not at or not at[kind]:
            return False, "The company doesn't rent any there."
        if used(kind, at["id"]) + coming(kind, at["id"]) > room(at, kind) - ROOM:
            return False, "There's cargo in it, on its way to it or waiting to leave it. Sell some first."
        db.ex(f"UPDATE cargo_storage SET {kind}={kind}-1 WHERE id=?", (at["id"],))  # nosec B608  # a kind of storage, checked above
        tidy()
        db.audit(uid, "cargo storage", f"gave up a unit in {at['city']}: {KIND_NAMES[kind].lower()}")
    return True, f"One unit of {KIND_NAMES[kind].lower()} in {at['city']} given up. Its rent stops."


def process():
    """From the background loop and before every trade: the clock, the rent for the days that began, and spoiled cargo.
    Returns the state."""
    from . import industries, supplydeals, supplyruns
    with bank.lock:
        s = _tick()
        days = s["day"] - s["rent_day"]
        if days > 0:
            cost = days * sum(s[k] * RENT[k] for k in RENT)
            c = db.conn()
            with c:
                c.execute("UPDATE cargo_market SET rent_day=? WHERE id=1", (s["day"],))
                _line(c, "storage rent", -cost, f"Cargo storage: {days} game day{'' if days == 1 else 's'}, {', '.join(f'{KIND_NAMES[k].lower()} {s[k]}' for k in RENT if s[k])}", time.time())
            s["rent_day"] = s["day"]
        _follow(s)
        industries.process(s)
        supplydeals.process(s)
        at = {p["id"]: p for p in places()}
        where = lambda x: at[x["place"]]["city"] if x["place"] in at else "?"  # noqa: E731
        for lot in db.q("SELECT * FROM cargo_lots"):
            g = GOODS[lot["good"]]
            old = age(lot)
            if quality(lot["good"], old) <= 0:
                _, lost = _close(lot, lot["tons"], 0.0, "spoiled", s, None)
                growth.notify_admins(f"{_wt(lot['tons'], (at.get(lot['place']) or {}).get('game'))} of {g['name'].lower()} went bad in {KIND_NAMES[g['kind']].lower()} in {where(lot)} and had to be thrown away{f': {_cur(-lost)} lost' if lost else ''}.", "/cargo-market", "error")
            elif g["fresh"] and old >= g["fresh"] and not lot["warned"]:
                db.update("cargo_lots", lot["id"], warned=1)
                growth.notify_admins(f"The {g['name'].lower()} in {KIND_NAMES[g['kind']].lower()} in {where(lot)} is past its best: it loses {SPOIL:.0%} of its worth every day. Sell it soon.", "/cargo-market", "warning")
        supplyruns.process()
        return s


# ------------------------------------------------------------------------------------------------ page
def goods(s):
    out = []
    for k, g in GOODS.items():
        a = max(0, s["day"] - CHART_DAYS + 1)
        hist = [price(k, d, s["seed"]) for d in range(a, s["day"] + 1)]
        lo, hi, now = min(hist), max(hist), hist[-1]
        step = 118 / max(1, len(hist) - 1)
        out.append(dict(g, price=now, bulk=now * (1 - BULK_OFF), change=round((now / hist[-2] - 1) * 100, 1) if len(hist) > 1 else 0.0, low=lo, high=hi,
                        level="cheap" if now < CHEAP * g["usual"] else "high" if now > HIGH * g["usual"] else "usual",
                        line=" ".join(f"{1 + i * step:.1f},{25 - 22 * ((p - lo) / (hi - lo) if hi > lo else .5):.1f}" for i, p in enumerate(hist)) if len(hist) > 1 else "",
                        left=max(0, round(offered(k, s["day"], s["seed"]) - bought(k, s["day"]), 6))))
    return out


def _dates(x):
    """When cargo that doesn't keep starts to lose its worth, and when it's thrown away: real times, or (None, None)."""
    fresh = GOODS[x["good"]]["fresh"]
    return (x["since"] + (fresh + 1) * REAL_DAY, x["since"] + (fresh + math.ceil(1 / SPOIL)) * REAL_DAY) if fresh else (None, None)


def _keeps(x, g, old):
    fades, gone = _dates(x)
    return {"quality": quality(x["good"], old), "fresh_left": g["fresh"] - old if g["fresh"] else None, "fades": fades, "gone": gone}


def spoiling(lo, hi):
    """What happens to the company's cargo between two real times, for the Schedule calendar: [{at, gone, icon, name, city}],
    gone: it's thrown away then, else it starts to lose its worth."""
    out, at = [], {p["id"]: p["city"] for p in places()}
    for x in db.q("SELECT good, since, place, '' city FROM cargo_lots") + db.q("SELECT good, since, place, city FROM cargo_orders"):
        for when, gone in zip(_dates(x), (False, True)):
            if when and lo <= when < hi:
                g = GOODS[x["good"]]
                out.append({"at": when, "gone": gone, "icon": g["icon"], "name": g["name"], "city": x["city"] or at.get(x["place"], "")})
    return sorted(out, key=lambda x: (x["at"], x["name"]))


def lots(s):
    out, at = [], {p["id"]: p["city"] for p in places()}
    for x in db.q("SELECT * FROM cargo_lots ORDER BY since, id"):
        g, w, old = GOODS[x["good"]], worth(x, s), age(x)
        out.append(dict(x, g=g, city=at.get(x["place"], ""), worth=round(w * x["tons"], 2), gain=round((w - x["price"]) * x["tons"], 2), age=old, **_keeps(x, g, old)))
    return out


def orders(s):
    out, at = [], {p["id"]: p["city"] for p in places()}
    for o in db.q("SELECT * FROM cargo_orders ORDER BY id"):
        g, old, loads = GOODS[o["good"]], age(o), _order_loads(o["id"])
        out.append(dict(o, g=g, to=o["to_city"] if o["sale"] else at.get(o["place"], ""), sells=round(_sells_at(o, s) * o["tons"], 2) if o["sale"] else None, loads=loads, moving=any(x["moving"] is not None for x in loads), needs=_missing(o, loads),
                        back=round(back_price(o, s) * o["tons"], 2), **_keeps(o, g, old)))
    return out


def news(s):
    out = []
    for d in range(s["day"], max(0, s["day"] - NEWS_DAYS), -1):
        for g in GOODS.values():
            n = _walk(s["seed"], g["key"], d)[1]
            if n:
                out.append({"ago": s["day"] - d, "icon": g["icon"], "text": g["up"] if n > 0 else g["down"], "up": n > 0})
    return out


def city_board(s, key, all_):
    """The cities where a cargo is cheapest and where it brings the most today."""
    p = price(key, s["day"], s["seed"])
    rows = sorted((dict(c, price=float(round(p * city_level(key, k, s["day"], s["seed"])))) for k, c in all_.items()), key=lambda c: (c["price"], c["label"]))
    for r in rows:
        r["off"] = round((r["price"] / p - 1) * 100, 1)
    n = min(CITY_ROWS, len(rows) // 2)
    return {"g": GOODS[key], "price": p, "low": rows[:n], "high": rows[::-1][:n]}


@bp.route("/cargo-market")
@login_required
def page():
    from . import calview, cargoroutes, crewloads, linkup
    s = process()
    stock = lots(s)
    all_, here = cities(), places()
    for p in here:
        p["label"] = p["city"] + (f", {p['region']}" if p["region"] else "")
        p["rooms"] = [{"kind": k, "name": KIND_NAMES[k], "icon": KIND_ICONS[k], "who": p[KEEPER[k]], "units": p[k], "room": room(p, k), "yard": round(room(p, k) - p[k] * ROOM, 6), "used": used(k, p["id"]), "rent": RENT[k]} for k in RENT]
        p["has"] = {r["kind"]: r["room"] for r in p["rooms"]}
        p["left"] = {k: round(room(p, k) - used(k, p["id"]) - coming(k, p["id"]), 6) for k in RENT}
        for r in p["rooms"]:
            r["coming"], r["going"] = coming(r["kind"], p["id"], 0), coming(r["kind"], p["id"], 1)
        p["key"] = f"{p['game']}:{p['city_id']}"
    good = request.args.get("cargo") if request.args.get("cargo") in GOODS else next(iter(GOODS))
    city = all_.get(request.args.get("city") or (here[0]["key"] if here else ""))
    if city:
        city = dict(city, goods=[dict(g, price=city_price(k, city["key"], s), off=round((city_level(k, city["key"], s["day"], s["seed"]) - 1) * 100, 1)) for k, g in GOODS.items()])
        game_of = {p["id"]: p for p in here}
        city["lots"] = []
        for x in stock:                                  # what's stored in another city and could be sold in this one
            p = game_of.get(x["place"])
            if p and p["game"] == city["game"] and p["key"] != city["key"]:
                v = round(sale_price(x["good"], x["age"], city["key"], s) * x["tons"], 2)
                city["lots"].append(dict(x, here=v, more=round(v - x["worth"], 2)))
        city["lots"].sort(key=lambda x: (x["good"] != good, -x["more"]))       # the cargo being looked at first, then what gains most
    trades = db.q("SELECT t.*, u.display_name who FROM cargo_trades t LEFT JOIN users u ON u.id=t.user_id ORDER BY t.id DESC LIMIT 25")
    for t in trades:
        t["g"], t["ago"] = GOODS[t["good"]], s["day"] - t["day"]
    made = round(db.val("SELECT SUM(gain) FROM cargo_trades", (), 0.0) or 0.0, 2)
    from . import worldevents
    return render_template("cargo_market.html", events=worldevents.on_market(), on=enabled(), offers=linkup.offers(s), peers=linkup.peers() if linkup.accepts("offer") else [], s=s, goods=goods(s), stock=stock, places=here, cities=[dict(x, kinds=" ".join(k for k in RENT if x["stores"][k])) for x in all_.values()], board=city_board(s, good, all_), city=city, RENT=RENT, KIND_NAMES=KIND_NAMES, renters={k: sum(1 for x in all_.values() if x["stores"][k]) for k in RENT}, trades=trades, news=news(s), made=made,
                           value=round(sum(x["worth"] for x in stock), 2), cash=growth.company_cash(), next_h=math.ceil((gametime.DAY - s["minute"] % gametime.DAY) / 60),
                           orders=orders(s), drivers=cargoroutes.drivers() if can("dispatcher") else [], crew=crewloads.choices() if can("dispatcher") else [], W=_unit(), wt=_wt, shown=_shown, LOAD=LOAD, day_of=lambda ts: calview.short_date(datetime.date.fromtimestamp(ts)),
                           ROOM=ROOM, BULK=BULK, off=round(BULK_OFF * 100), MOST=MOST_UNITS, fee=round(FEE * 100), spoil=round(SPOIL * 100))


@bp.route("/cargo-market/<any(buy, sell, send, rent, drop, loads, back):what>", methods=["POST"])
@login_required(role="admin")
def act_view(what):
    uid, f, slack = user()["id"], request.form, _unit()["slack"]
    ref = f.get("lot" if what in ("sell", "send") else "order", "")
    if what in ("sell", "send", "loads", "back") and not (ref.isdecimal() and len(ref) < 13):
        abort(400)
    ok, text = (buy(uid, f.get("good", ""), _typed(f.get("tons")), f.get("place"), slack, f.get("city") or None) if what == "buy" else sell(uid, int(ref), _typed(f.get("tons")), slack) if what == "sell"
                else send(uid, int(ref), _typed(f.get("tons")), f.get("city", ""), slack) if what == "send" else make_loads(uid, int(ref))[:2] if what == "loads" else sell_back(uid, int(ref)) if what == "back"
                else rent(uid, f.get("kind", ""), f.get("city") or "?") if what == "rent" else give_up(uid, f.get("kind", ""), f.get("place") or "?"))
    flash(text, "success" if ok else "error")
    return redirect(url_for("industries.page" if f.get("to") == "industries" else "cargomarket.page"))
