"""Best routes for the company's own cargo, and which driver hauls it (the Cargo Market, cargomarket.py).

A route is one trailer load, of one of three kinds:
  send  from storage to a city, sold there. What counts is what it brings over selling it from storage today.
  run   bought on the market into storage in a city, then sent to another one and sold there.
  haul  bought in a city, hauled to storage in another one. What counts is what it sells for from storage today.
Each kind's cargo part is worked out at today's prices. The freight part is what this company's loads paid per km (that
cargo's, else the average) less fuel, wear and the driver's pay (nextload.rates). Without any deliveries yet there's no
freight part: only the driving costs are taken off.

Only cities with a company that takes that cargo are suggested, and only what there's money and room for."""
import time

from flask import abort, flash, redirect, render_template, request, url_for

from . import bank, cargomarket as cm, contracts, crewloads, db, growth, units
from .auth import can, login_required, user
from .cargomarket import bp

ROWS, SAME = 20, 3                       # routes shown, and how many of them for one cargo from (or to) one storage
KEEP = 300                               # seconds a game's distances are kept: working them out takes a moment
LONGEST = (250, 500, 1000)               # the choices for the longest trip, in the viewer's units
_tables = {}                             # game -> (when, distance.Table)


def _table(game):
    from . import distance
    hit = _tables.get(game)
    if not hit or not 0 <= time.time() - hit[0] < KEEP:
        hit = _tables[game] = (time.time(), distance.Table(game))
    return hit[1]


def _freight(key, game, rates):
    """(what a km pays, what it costs) with this cargo."""
    lists = cm._lists().get(game, [])
    names = [c["name"].lower() for i in cm.GAME_CARGO[key][game] for c in lists if c["id"] == i]
    pays = next((rates["cargo"][n][0] for n in names if n in rates["cargo"]), None) or rates["avg"] or 0
    return pays, rates["fuel"] + rates["wear"] + (rates["pay"] if pays else 0)


def best(s, good=None, max_km=None, by="profit", limit=ROWS):
    """Today's best routes: {how, g, lot, place, city, src, dst, tons, cost, cargo, freight, profit, km, about, per_km}."""
    from . import nextload
    all_, here = cm.cities(), cm.places()
    cash, on, rows = growth.company_cash(), cm.enabled(), []
    left = {k: cm.offered(k, s["day"], s["seed"]) - cm.bought(k, s["day"]) for k in cm.GOODS} if on else {}
    stored = db.q("SELECT * FROM cargo_lots")
    market = {k: cm.price(k, s["day"], s["seed"]) for k in cm.GOODS}
    level = {}

    def there(key, city):                                # a city's price
        if (key, city) not in level:
            level[key, city] = cm.city_price(key, city, s)
        return level[key, city]

    for game in {p["game"] for p in here}:
        near, rates = _table(game), nextload.rates(game)
        towns = [c for c in all_.values() if c["game"] == game]
        for p in (p for p in here if p["game"] == game):
            mine = f"{game}:{p['city_id']}"
            home = {"key": mine, "city": p["city"]}
            away = []
            for c in towns:
                if c["key"] != mine:
                    km, how = near.km(p["city_id"], c["city_id"])
                    if km and (not max_km or km <= max_km):
                        away.append((c, km, how == "map"))
            free = {k: p[k] * cm.ROOM - cm.used(k, p["id"]) - cm.coming(k, p["id"]) for k in cm.RENT}
            for key, g in cm.GOODS.items():
                if good and key != good:
                    continue
                each, kind = cm.trailer_tons(key, game), g["kind"]
                pays, costs = _freight(key, game, rates)

                def add(how, c, km, about, n, cost, gain, lot=None):
                    freight = km * (pays - costs)  # noqa: B023  # used at once
                    rows.append({"how": how, "g": g, "lot": lot, "place": p["id"], "city": c["key"], "src": c if how == "haul" else home, "dst": home if how == "haul" else c,  # noqa: B023
                                 "game": game, "tons": n, "cost": round(cost, 2), "cargo": round(gain, 2), "freight": round(freight, 2), "profit": round(gain + freight, 2),  # noqa: B023
                                 "km": km, "about": about, "per_km": (gain + freight) / km, "paid": bool(pays)})  # noqa: B023

                takes = [x for x in away if x[0]["stores"][kind]]
                for lot in (x for x in stored if x["place"] == p["id"] and x["good"] == key):
                    n, now, w = min(each, lot["tons"]), cm.worth(lot, s), cm.quality(key, cm.age(lot))
                    for c, km, about in takes:
                        add("send", c, km, about, n, 0, n * (there(key, c["key"]) * w * (1 - cm.FEE) - now), lot["id"])
                n = round(min(each, left.get(key, 0), free[kind]), 6)
                if n < min(each, cm.LOAD_LEAST):
                    continue
                cost = cm.order_price(market[key], n) * n
                for c, km, about in takes:
                    if cost <= cash:
                        add("run", c, km, about, n, cost, n * there(key, c["key"]) * (1 - cm.FEE) - cost)
                    pay = cm.order_price(there(key, c["key"]), n) * n
                    if pay <= cash:
                        add("haul", c, km, about, n, pay, n * market[key] * (1 - cm.FEE) - pay)
    rows.sort(key=lambda r: (-(r["per_km"] if by == "km" else r["profit"]), r["km"]))
    out, seen = [], {}
    for r in rows:
        k = (r["how"], r["g"]["key"], r["lot"], r["place"])
        if r["profit"] > 0 and seen.get(k, 0) < SAME:
            seen[k] = seen.get(k, 0) + 1
            out.append(r)
            if len(out) == limit:
                break
    return out


def start(uid, how, ref, tons, place, city, driver=None):
    """Post a route's load, buying the cargo first when it isn't in storage yet, and give it to a driver. ref: the lot
    (send) or the cargo. Nothing is bought when the driver can't take it. Returns (ok, message)."""
    to = cm.cities().get(city)
    if not to:
        return False, "Pick a city for that route."
    if driver:
        no = contracts.refusal(driver, to["game"])
        if no:
            return False, no
    with bank.lock:
        before = db.val("SELECT MAX(id) FROM cargo_orders", (), 0) or 0
        if how == "send":
            ok, text = cm.send(uid, ref, tons, city, cm.CRUMB)
        elif how == "haul":
            ok, text = cm.buy(uid, ref, tons, place, cm.CRUMB, city)
        else:
            at = cm._place(place)
            if not at or at["game"] != to["game"] or at["city_id"] == to["city_id"]:
                return False, "That route isn't there any more. Pick another one."
            last = db.val("SELECT MAX(id) FROM cargo_lots", (), 0) or 0
            ok, text = cm.buy(uid, ref, tons, place, cm.CRUMB)
            lot = db.one("SELECT * FROM cargo_lots WHERE id>? ORDER BY id DESC LIMIT 1", (last,)) if ok else None
            if lot:
                ok, more = cm.send(uid, lot["id"], lot["tons"], city)
                text += " " + more
        oid = db.val("SELECT MAX(id) FROM cargo_orders WHERE id>?", (before,)) if ok else None
        if oid and driver:
            for x in cm._order_loads(oid):
                given = contracts.assign(x["contract_id"], driver, uid)
            text += f" {db.val('SELECT display_name FROM users WHERE id=?', (driver,))} hauls it." if isinstance(driver, int) else " " + given[1]
    return ok, text


def drivers():
    """The members a load can be given to: [{id, display_name, off}]."""
    from . import timeoff
    off = timeoff.off_ids()
    return [dict(r, off=r["id"] in off) for r in db.q("SELECT id, display_name FROM users WHERE status!='removed' ORDER BY display_name COLLATE NOCASE")]


def _driver():
    """The driver picked in a form: their id, None for nobody."""
    v = request.form.get("driver", "")
    if not v:
        return None
    if crewloads.picked(v):
        return v
    if not (v.isdecimal() and len(v) < 13 and db.one("SELECT 1 FROM users WHERE id=? AND status!='removed'", (int(v),))):
        abort(400)
    return int(v)


@bp.route("/cargo-market/routes")
@login_required
def routes():
    s = cm.process()
    good = request.args.get("cargo") if request.args.get("cargo") in cm.GOODS else ""
    longest = request.args.get("longest", "")
    longest = int(longest) if longest in map(str, LONGEST) else 0
    by = "km" if request.args.get("by") == "km" else "profit"
    rows = best(s, good, units.km_from(longest) if longest else None, by)
    return render_template("cargo_routes.html", on=cm.enabled(), rows=rows, places=cm.places(), GOODS=cm.GOODS, good=good, longest=longest, LONGEST=LONGEST, by=by, wt=cm._wt,
                           drivers=drivers() if can("admin") else [], crew=crewloads.choices() if can("admin") else [], unit=units.dist_unit(), rate=units.rate_val, fee=round(cm.FEE * 100), cash=growth.company_cash())


@bp.route("/cargo-market/start", methods=["POST"])
@login_required(role="admin")
def start_view():
    f, how, ref = request.form, request.form.get("how", ""), request.form.get("ref", "")
    if how not in ("send", "run", "haul") or (how == "send" and not (ref.isdecimal() and len(ref) < 13)):
        abort(400)
    ok, text = start(user()["id"], how, int(ref) if how == "send" else ref, f.get("tons"), f.get("place") or "?", f.get("city", ""), _driver())
    flash(text, "success" if ok else "error")
    return redirect(url_for("cargomarket.page", _anchor="cm-orders") if ok else url_for("cargomarket.routes"))


@bp.route("/cargo-market/assign", methods=["POST"])
@login_required(role="dispatcher")
def assign_view():
    cid = request.form.get("contract", "")
    if not (cid.isdecimal() and len(cid) < 13 and db.one("SELECT 1 FROM cargo_loads WHERE contract_id=?", (int(cid),))):
        abort(400)
    ok, text = contracts.assign(int(cid), _driver(), user()["id"])
    flash(text, "success" if ok else "error")
    return redirect(url_for("cargomarket.page", _anchor="cm-orders"))
