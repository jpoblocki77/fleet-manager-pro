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
* Turned off, the sites stand still and cost nothing. They can still be sold.
"""
import logging
import math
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
    for col, what in (("inputs", "REAL"), ("off", "INTEGER")):           # not there before the factories
        if col not in have:
            c.execute(f"ALTER TABLE industry_sites ADD COLUMN {col} {what} NOT NULL DEFAULT 0")
    c.commit()


def enabled():
    return db.setting("industries_on", "0") == "1" and cm.enabled()


def rate(kind, good):
    """Tons a game day."""
    v, p = SITES[kind]["value"], cm.GOODS[good]["usual"]
    if kind in RECIPES:
        p = p * (1 - cm.FEE) - sum(t * cm.GOODS[g]["usual"] for g, t in RECIPES[kind][good].items())
    return round(v / p, 1)


def needs(kind, good):
    """{cargo: tons a game day} a factory uses while it makes this; nothing for a farm or a well."""
    return {g: round(rate(kind, good) * t, 2) for g, t in RECIPES.get(kind, {}).get(good, {}).items()}


def yard(kind):
    """{kind of storage: tons} its yard holds: enough for whichever cargo it could make, and for what goes into it."""
    out = {}
    for side in ([{g: rate(kind, g)} for g in SITES[kind]["goods"]], [needs(kind, g) for g in SITES[kind]["goods"]]):
        most = {}
        for day in side:
            for store in {cm.GOODS[g]["kind"] for g in day}:
                most[store] = max(most.get(store, 0), sum(t for g, t in day.items() if cm.GOODS[g]["kind"] == store))
        for store, t in most.items():
            out[store] = round(out.get(store, 0) + YARD_DAYS * t, 1)
    return out


def running(kind):
    return SITES[kind]["value"] * (FACTORY_COSTS if kind in RECIPES else COSTS)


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
    rows = (c or db.conn()).execute("SELECT kind FROM industry_sites WHERE game=? AND city_id=?", (game, city_id)).fetchall()
    return round(sum(yard(r["kind"]).get(kind, 0) for r in rows if r["kind"] in SITES), 6)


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
    sites = [dict(x, was=x["full"], cost=0.0, start=x["day"]) for x in rows if on and x["kind"] in SITES and x["day"] < s["day"]]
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
            c.execute("UPDATE industry_sites SET full=?, made=ROUND(?, 6), value=ROUND(?, 2), inputs=ROUND(?, 2), spent=ROUND(?, 2) WHERE id=?",
                      (x["full"], x["made"], x["value"], x["inputs"], x["spent"] + x["cost"], x["id"]))
            cm._line(c, "site costs", -round(x["cost"], 2), f"{k['name']} in {x['city']}: {days} game day{'' if days == 1 else 's'}", now)
            if x["full"] and x["full"] != x["was"]:
                tell.append(x)
    for x in tell:
        name = f"{SITES[x['kind']]['name'].lower()} in {x['city']}"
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
    """One site up to a game day, inside process()'s transaction. Changes x along."""
    k, g, days = SITES[x["kind"]], cm.GOODS[x["good"]], day - x["day"]
    at = db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
    each, recipe = rate(x["kind"], x["good"]), RECIPES.get(x["kind"], {}).get(x["good"], {})
    can_ = 0.0 if x["off"] else round(each * max(0, days - max(0, min(x["ready"], day) - x["day"])), 6)
    x["day"] = day
    # what goes in makes room for what comes out, when both are kept in the same storage
    free, same = cm.room(at, g["kind"]) - cm.used(g["kind"], at["id"]) - cm.coming(g["kind"], at["id"]), sum(t for i, t in recipe.items() if cm.GOODS[i]["kind"] == g["kind"])
    fits = max(0.0, free) / (1 - same) if same < 1 else can_
    lots = {i: _have(c, at["id"], i) for i in recipe}
    stock = {i: sum(r["tons"] for r in lots[i]) / t for i, t in recipe.items()}
    n = round(max(0.0, min([can_, fits, *stock.values()])), 6)
    if n < cm.CRUMB:
        n = 0.0
    x["cost"] += running(x["kind"]) * (IDLE * days + (1 - IDLE) * n / each)
    x["lacks"] = [i for i in recipe if stock[i] < cm.CRUMB]
    if can_:
        x["full"] = EMPTY if x["lacks"] and not n else FULL if n < can_ - cm.CRUMB and fits <= n + cm.CRUMB else 0
    if not n:
        return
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


# ------------------------------------------------------------------------------------------------ buying and selling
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
            c.execute("INSERT OR IGNORE INTO cargo_storage(game, city_id, city, region) VALUES (?,?,?,?)", (at["game"], at["city_id"], at["city"], at["region"]))
            for store in yard(kind):
                who = cm.KEEPER[store]
                c.execute(f"UPDATE cargo_storage SET {who}=? WHERE game=? AND city_id=? AND {who}=''", (at["stores"][store], at["game"], at["city_id"]))  # nosec B608  # fixed names
            c.execute("INSERT INTO industry_sites(kind, good, game, city_id, city, region, paid, day, full, user_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (kind, good, at["game"], at["city_id"], at["city"], at["region"], cost, s["day"], EMPTY if k["factory"] else 0, uid, now))
            cm._line(c, "site purchase", -cost, f"Bought a {k['name'].lower()} in {at['label']}", now)
        db.audit(uid, "industries", f"bought a {k['name'].lower()} in {at['label']}")
    g = cm.GOODS[good]
    if k["factory"]:
        return True, (f"The {k['name'].lower()} in {at['city']} is yours for {cm._cur(cost)}. It makes {cm._wt(rate(kind, good))} of {g['name'].lower()} a game day out of "
                      + " and ".join(f"{cm._wt(t)} of {cm.GOODS[i]['name'].lower()}" for i, t in needs(kind, good).items()) + ", once that is in storage there.")
    return True, f"The {k['name'].lower()} in {at['city']} is yours for {cm._cur(cost)}. It makes {cm._wt(rate(kind, good))} of {g['name'].lower()} a game day, from tomorrow."


def _site(sid):
    return db.one("SELECT * FROM industry_sites WHERE id=?", (sid,))


def sell(uid, sid):
    with bank.lock:
        cm.process()
        x = _site(sid)
        if not x:
            return False, "The company doesn't have that site any more."
        k, at = SITES[x["kind"]], db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
        if any(cm.used(store, at["id"]) + cm.coming(store, at["id"]) > cm.room(at, store) - t + cm.CRUMB for store, t in yard(x["kind"]).items()):
            return False, "There's cargo in its yard, or waiting to leave it. Sell it or haul it off first, and stop its supply runs."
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


def liquidate(now=None):
    """Bankruptcy: every site is sold. The cargo is gone already (cargomarket.liquidate)."""
    c = db.conn()
    with c:
        for x in db.q("SELECT * FROM industry_sites"):
            cm._line(c, "site sale", back(x), f"Sold the {SITES[x['kind']]['name'].lower()} in {x['city']}", now or time.time())
        c.execute("DELETE FROM industry_sites")
        c.execute("DELETE FROM supply_runs")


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
        c.execute("INSERT INTO industry_sites(kind, good, game, city_id, city, region, paid, day, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (x["kind"], x["good"], x["game"], x["city_id"], x["city"], x["region"], back(x), int(mine["minute"] // cm.gametime.DAY), now))
        n += 1
    return n


# ------------------------------------------------------------------------------------------------ page
def _use(s, at, good, day, have):
    """One cargo a factory needs, for its card: how long it lasts, and how much to buy for YARD_DAYS, if that's to be had."""
    g = cm.GOODS[good]
    way = round(db.val("SELECT SUM(tons) FROM cargo_orders WHERE place=? AND good=? AND sale=0", (at["id"], good), 0) or 0, 6)
    free = cm.room(at, g["kind"]) - cm.used(g["kind"], at["id"]) - cm.coming(g["kind"], at["id"])
    n = round(min(YARD_DAYS * day - have - way, free, cm.offered(good, s["day"], s["seed"]) - cm.bought(good, s["day"])), 6)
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
        uses = [_use(s, at, i, t, tons(i)) for i, t in needs(x["kind"], x["good"]).items()]
        sites.append(dict(x, k=k, g=g, label=x["city"] + (f", {x['region']}" if x["region"] else ""), rate=rate(x["kind"], x["good"]), room=room, used=used, going=going, uses=uses, place=at["id"],
                          here=tons(x["good"]), wait=max(0, x["ready"] - s["day"]), stopped=room - used - going < cm.CRUMB, lacks=[u for u in uses if u["have"] < cm.CRUMB] if x["full"] == EMPTY else [],
                          store=cm.KIND_NAMES[g["kind"]],
                          back=back(x), cost=running(x["kind"]), profit=round(x["value"] - x["inputs"] - x["spent"], 2), goods=[cm.GOODS[i] for i in k["goods"]]))
    kinds = []
    for key, k in SITES.items():
        taken = {(x["game"], x["city_id"]) for x in sites if x["kind"] == key}
        day = k["value"] * (1 if k["factory"] else 1 - cm.FEE)
        kinds.append(dict(k, price=price(key), goods=[dict(cm.GOODS[g], rate=rate(key, g), uses=[dict(cm.GOODS[i], day=t) for i, t in needs(key, g).items()]) for g in k["goods"]],
                          day=day, cost=running(key), pays=round(price(key) / (day - running(key))),
                          cities=[c for c in all_.values() if stands(c, key) and (c["game"], c["city_id"]) not in taken]))
    from . import cargoroutes, crewloads, supplyruns
    return render_template("industries.html", runs=supplyruns.rows(), routes=supplyruns.choices(cm.places()) if can("admin") and enabled() else [], AT_ONCE=supplyruns.MOST_AT_ONCE,
                           drivers=cargoroutes.drivers() if can("admin") else [], crew=crewloads.choices() if can("admin") else [], on=enabled(), market_on=cm.enabled(), s=s, sites=sites, kinds=kinds, cash=growth.company_cash(), wt=cm._wt, shown=cm._shown, MOST=MOST, YARD_DAYS=YARD_DAYS,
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
