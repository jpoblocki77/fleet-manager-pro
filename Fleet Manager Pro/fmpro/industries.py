"""Industries: sites of the company's own that make cargo for the Cargo Market (cargomarket.py).

* A site is bought in a city where the game keeps its kind of cargo (cargomarket.cities), one of each kind to a city.
* It makes so many tons a game day, on the market's own clock (cargo_market.minute): nothing while nobody plays.
* What it makes goes into its yard: YARD_DAYS of it, room in that city's storage (cargo_storage) without rent. From
  there it's cargo like any other: sold on the market, hauled by the drivers or the crew, or shown under Best routes. It
  has cost nothing to buy (price 0), so all it brings is "cargo trading"; the running costs are booked by themselves.
* A full yard stops the site, and it costs only IDLE of its running costs then.
* A farm can grow something else: SWITCH game days without a harvest.
* A site sells for BACK of what was paid. That's also what it counts for in the company's worth.
* Turned off, the sites stand still and cost nothing. They can still be sold.
"""
import logging
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, cargomarket as cm, db, growth
from .auth import login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("industries", __name__)

YARD_DAYS, SWITCH, IDLE, BACK, MOST = 5, 3, 0.4, 0.7, 10
COSTS = 0.45                             # running costs, of what a day's cargo usually sells for
# name, icon, what it can make, what a day of it is usually worth, price, what it is
SITES = {
    "grain": ("Grain farm", "🌾", ("wheat", "barley", "corn", "soybeans", "rye"), 4_000, 200_000, "Fields of the grain you pick. You can grow something else later."),
    "dairy": ("Dairy farm", "🐄", ("bulkmilk",), 5_400, 265_000, "Raw milk every day. It spoils, so haul it off in time."),
    "orchard": ("Orchard", "🍎", ("fruit",), 6_600, 325_000, "Fresh fruit. It spoils quickly, but it's worth more than grain."),
    "sawmill": ("Sawmill", "🪵", ("lumber",), 8_400, 410_000, "Lumber, which keeps for as long as you like."),
    "well": ("Oil well", "🛢️", ("crude",), 11_000, 540_000, "Crude oil by the tanker load. The dearest site, and the one that earns the most."),
}
SITES = {k: dict(zip(("name", "icon", "goods", "value", "price", "about"), v), key=k, kind=cm.GOODS[v[2][0]]["kind"]) for k, v in SITES.items()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS industry_sites (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, good TEXT NOT NULL, game TEXT NOT NULL, city_id TEXT NOT NULL, city TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '', paid REAL NOT NULL, day INTEGER NOT NULL, ready INTEGER NOT NULL DEFAULT 0, full INTEGER NOT NULL DEFAULT 0,
    made REAL NOT NULL DEFAULT 0, value REAL NOT NULL DEFAULT 0, spent REAL NOT NULL DEFAULT 0, user_id INTEGER, created_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("industries_on", "0") == "1" and cm.enabled()


def rate(kind, good):
    """Tons a game day."""
    return round(SITES[kind]["value"] / cm.GOODS[good]["usual"], 1)


def yard(kind):
    """Tons its yard holds: enough for whichever cargo it could make."""
    return round(YARD_DAYS * max(rate(kind, g) for g in SITES[kind]["goods"]), 1)


def running(kind):
    return SITES[kind]["value"] * COSTS


def price(kind):
    return round(SITES[kind]["price"] * db.setting_f("industries_price", 100) / 100, -2)


def back(site):
    return round(site["paid"] * BACK, 2)


def value():
    return round(sum(back(x) for x in db.q("SELECT paid FROM industry_sites")), 2)


def yard_room(game, city_id, kind, c=None):
    """Tons of a kind of storage that belong to the company's own sites in a city."""
    rows = (c or db.conn()).execute("SELECT kind FROM industry_sites WHERE game=? AND city_id=?", (game, city_id)).fetchall()
    return round(sum(yard(r["kind"]) for r in rows if r["kind"] in SITES and SITES[r["kind"]]["kind"] == kind), 6)


# ------------------------------------------------------------------------------------------------ what they make
def process(s):
    """The game days that began since the last look. Called by cargomarket.process(), which holds the lock."""
    for x in db.q("SELECT * FROM industry_sites WHERE day!=? ORDER BY id", (s["day"],)):
        days = s["day"] - x["day"]
        if days < 0 or not enabled() or x["kind"] not in SITES:
            db.update("industry_sites", x["id"], day=s["day"])
            continue
        _work(x, days, s)


def _work(x, days, s):
    k, g, now = SITES[x["kind"]], cm.GOODS[x["good"]], time.time()
    at = db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
    each = rate(x["kind"], x["good"])
    can_ = round(each * max(0, days - max(0, min(x["ready"], s["day"]) - x["day"])), 6)
    n = round(max(0.0, min(can_, cm.room(at, k["kind"]) - cm.used(k["kind"], at["id"]) - cm.coming(k["kind"], at["id"]))), 6)
    cost = round(running(x["kind"]) * (IDLE * days + (1 - IDLE) * n / each), 2)
    worth, c = round(n * cm.price(x["good"], s["day"], s["seed"]) * (1 - cm.FEE), 2), db.conn()
    full = int(n < can_ - cm.CRUMB)
    with c:
        if n > 0:
            # one heap in the yard; what spoils is kept by the day it was made
            old = db.one("SELECT id FROM cargo_lots WHERE place=? AND good=? AND price=0 AND (?=0 OR since>?) ORDER BY since DESC LIMIT 1",
                         (at["id"], x["good"], g["fresh"], now - cm.REAL_DAY))
            if old:
                c.execute("UPDATE cargo_lots SET tons=ROUND(tons+?, 6) WHERE id=?", (n, old["id"]))
            else:
                c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, user_id, created_at) VALUES (?,?,?,0,?,NULL,?)", (at["id"], x["good"], n, now, now))
        c.execute("UPDATE industry_sites SET day=?, full=?, made=ROUND(made+?, 6), value=ROUND(value+?, 2), spent=ROUND(spent+?, 2) WHERE id=?", (s["day"], full, n, worth, cost, x["id"]))
        cm._line(c, "site costs", -cost, f"{k['name']} in {x['city']}: {days} game day{'' if days == 1 else 's'}", now)
    if full and not x["full"]:
        growth.notify_admins(f"The yard of the {k['name'].lower()} in {x['city']} is full, so it stopped. Sell or haul some of its {g['name'].lower()}.", "/industries", "warning")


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
    if not at or not at["stores"][k["kind"]]:
        return False, "Pick a city from the list."
    with bank.lock:
        s, cost, now = cm.process(), price(kind), time.time()
        if db.one("SELECT 1 FROM industry_sites WHERE kind=? AND game=? AND city_id=?", (kind, at["game"], at["city_id"])):
            return False, f"The company already has a {k['name'].lower()} in {at['city']}. Pick another city."
        if db.val("SELECT COUNT(*) FROM industry_sites", (), 0) >= MOST:
            return False, f"{MOST} sites is the most a company can run."
        if growth.company_cash() < cost:
            return False, f"The company account doesn't have {cm._cur(cost)}."
        who, c = cm.KEEPER[k["kind"]], db.conn()
        with c:
            c.execute("INSERT OR IGNORE INTO cargo_storage(game, city_id, city, region) VALUES (?,?,?,?)", (at["game"], at["city_id"], at["city"], at["region"]))
            c.execute(f"UPDATE cargo_storage SET {who}=? WHERE game=? AND city_id=? AND {who}=''", (at["stores"][k["kind"]], at["game"], at["city_id"]))  # nosec B608  # fixed names
            c.execute("INSERT INTO industry_sites(kind, good, game, city_id, city, region, paid, day, user_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (kind, good, at["game"], at["city_id"], at["city"], at["region"], cost, s["day"], uid, now))
            cm._line(c, "site purchase", -cost, f"Bought a {k['name'].lower()} in {at['label']}", now)
        db.audit(uid, "industries", f"bought a {k['name'].lower()} in {at['label']}")
    g = cm.GOODS[good]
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
        if cm.used(k["kind"], at["id"]) + cm.coming(k["kind"], at["id"]) > cm.room(at, k["kind"]) - yard(x["kind"]) + cm.CRUMB:
            return False, "There's cargo in its yard, or waiting to leave it. Sell it or haul it off first."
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
    return True, f"The {k['name'].lower()} in {x['city']} switches to {cm.GOODS[good]['name'].lower()}. Nothing comes in for {SWITCH} game days."


def liquidate(now=None):
    """Bankruptcy: every site is sold. The cargo is gone already (cargomarket.liquidate)."""
    c = db.conn()
    with c:
        for x in db.q("SELECT * FROM industry_sites"):
            cm._line(c, "site sale", back(x), f"Sold the {SITES[x['kind']]['name'].lower()} in {x['city']}", now or time.time())
        c.execute("DELETE FROM industry_sites")


def take_over(c, src, now):
    """A bought company's sites, inside the buyout's transaction (buyout_merge.py) and before its cargo, which needs their
    yards. What the buyer paid for one is what it counted for in the price."""
    mine, n = c.execute("SELECT minute FROM cargo_market WHERE id=1").fetchone(), 0
    for x in src.execute("SELECT * FROM industry_sites").fetchall():
        p = src.execute("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"])).fetchone()
        if x["kind"] not in SITES or not p or not mine:
            continue
        who = cm.KEEPER[SITES[x["kind"]]["kind"]]
        c.execute("INSERT OR IGNORE INTO cargo_storage(game, city_id, city, region) VALUES (?,?,?,?)", (p["game"], p["city_id"], p["city"], p["region"]))
        c.execute(f"UPDATE cargo_storage SET {who}=? WHERE game=? AND city_id=? AND {who}=''", (p[who], p["game"], p["city_id"]))  # nosec B608  # fixed names
        c.execute("INSERT INTO industry_sites(kind, good, game, city_id, city, region, paid, day, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (x["kind"], x["good"], x["game"], x["city_id"], x["city"], x["region"], back(x), int(mine["minute"] // cm.gametime.DAY), now))
        n += 1
    return n


# ------------------------------------------------------------------------------------------------ page
@bp.route("/industries")
@login_required
def page():
    s = cm.process()
    sites, all_ = [], cm.cities()
    for x in db.q("SELECT * FROM industry_sites ORDER BY city COLLATE NOCASE, id"):
        k = SITES[x["kind"]]
        at = db.one("SELECT * FROM cargo_storage WHERE game=? AND city_id=?", (x["game"], x["city_id"]))
        room, used = cm.room(at, k["kind"]), cm.used(k["kind"], at["id"])
        going = cm.coming(k["kind"], at["id"])
        sites.append(dict(x, k=k, g=cm.GOODS[x["good"]], label=x["city"] + (f", {x['region']}" if x["region"] else ""), rate=rate(x["kind"], x["good"]), room=room, used=used, going=going,
                          here=round(sum(l["tons"] for l in db.q("SELECT tons FROM cargo_lots WHERE place=? AND good=?", (at["id"], x["good"]))), 6),
                          wait=max(0, x["ready"] - s["day"]), stopped=room - used - going < cm.CRUMB, back=back(x), cost=running(x["kind"]), profit=round(x["value"] - x["spent"], 2),
                          goods=[cm.GOODS[g] for g in k["goods"]], key=f"{x['game']}:{x['city_id']}"))
    kinds = []
    for key, k in SITES.items():
        taken = {(x["game"], x["city_id"]) for x in sites if x["kind"] == key}
        day = k["value"] * (1 - cm.FEE)
        kinds.append(dict(k, price=price(key), goods=[dict(cm.GOODS[g], rate=rate(key, g)) for g in k["goods"]], day=day, cost=running(key), yard=yard(key),
                          pays=round(price(key) / (day - running(key))), cities=[c for c in all_.values() if c["stores"][k["kind"]] and (c["game"], c["city_id"]) not in taken]))
    return render_template("industries.html", on=enabled(), market_on=cm.enabled(), s=s, sites=sites, kinds=kinds, cash=growth.company_cash(), wt=cm._wt, MOST=MOST, YARD_DAYS=YARD_DAYS,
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
