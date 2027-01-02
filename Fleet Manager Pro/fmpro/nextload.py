"""Best next load: the freight-market jobs in your newest save, ranked by what they should earn per mile once the
empty drive to reach them is counted.

The game's own job offers come from the save (every company's job_offer list). For each one we know the pickup
company and city, the delivery company and city, the cargo, the game's route distance, the urgency and when it
expires. The game doesn't write the pay into the save, so the pay is an estimate from this company's own history:
what loads of that cargo paid per kilometre (falling back to the average of all loads), a little more for urgent jobs.

Your hired drivers count too: the save keeps a log of what each of them earned and how far they drove loaded, so
their loads are added to yours (savemoney.hired_loads).

Costs per kilometre come from the company's own figures too: fuel (litres per km x what a litre has cost), repairs
and services per km, and driver pay per km on the loaded part. The empty drive from where you are to the pickup is
estimated from the map (straight line x the road factor measured on real saves).

Cities the bundled map doesn't have (newer DLC, smaller towns) are placed from the save itself: every offer gives
the game's road distance between two cities, so a city with distances to three or more placed cities is located the
way GPS does it (place_cities). The scale between road km and map units is measured on the pairs already on the map.

Where you are: the truck's live position when the game is running, else where your last load was delivered, else
the city you pick on the page.

Two loads ahead (chain): for each of the best loads, the best job on offer from where it delivers, among those that
won't have expired by the time you get there (both drives at EMPTY_KMH, plus HANDLING hours at each end). The pairs
are ranked by what both loads earn per km together, empty drives included, so a short first load that ends next to
a great second one can beat the single best load.

Short loads: the ranking favours long loads (the empty drive weighs less on them), so the best loads whose loaded
drive is under SHORT (500 mi, or 800 km; Settings > Economy can change it) get a list of their own.

Heading home: with a home city chosen, each load also counts the empty drive from where it delivers to home, and
the list is ranked by what the load earns per km with that drive included.

Hours of Service: with the logbook on, each load says whether it fits in the driving time you have left today, or
after how far you'd have to stop for your daily rest (both drives at EMPTY_KMH). The page can hide the ones that
don't fit.

Diesel: the cheapest state (or country) on each load's route, from the game's own prices.

Estimate check: what each listed job was estimated to pay is kept (nl_estimates). When you deliver one of them, what
it paid is compared with the estimate; after CALIB_MIN of them the estimates can be adjusted by the typical ratio.
"""
import logging
import math
import os
import threading
import time

from flask import Blueprint, current_app, flash, g, has_app_context, redirect, render_template, request

from . import RES, companyrep, db, savegame
from .auth import login_required, user

log = logging.getLogger(__name__)
bp = Blueprint("nextload", __name__)
DAY = 86400
KM = "COALESCE(NULLIF(driven_km, 0), planned_km, 0)"
URGENCY = {0: 1.0, 1: 1.05, 2: 1.1}           # the game pays a bit more for important / urgent jobs
EMPTY_KMH = 75                                 # average speed driving empty to a pickup, for "can I get there in time"
HANDLING = 1.0                                 # hours to load and unload one job, for when the second pickup is reached
PAIRS = 5                                      # two-load plans shown
SHORT = {"mi": 500, "km": 800}                 # a short load's loaded drive is under this (in the user's unit)
SHORT_ROWS = 5                                 # short loads shown
CARGO_ROWS = 10                                # Cargo Market loads shown (jobs for your own trailer)
FUEL_STEP_KM = 40                              # a route's diesel prices are looked up every this many km
EST_WITHIN = 7 * 86400                         # a delivery counts against an estimate seen up to a week before it
EST_KEEP = 60 * 86400                          # estimates nobody has seen for this long are let go
EST_LAST = 20                                  # the estimate check looks at the last 20 matched deliveries
CALIB_MIN = 5                                  # ...and can adjust the estimates once there are 5
CALIB_RANGE = (0.8, 1.25)                      # by no more than this
HISTORY_DAYS = 180
SAVE_UNITS = {"economy", "company", "job_offer_data"} | {"player", "driver_ai", "profit_log", "profit_log_entry"}
_static = {}


def _lists():
    if not _static:
        _static["lists"], _static["xy"] = savegame.load_static(RES)
    return _static["lists"], _static["xy"]


def _names(game):
    """City, company and cargo names by game id, and city positions: the bundled map plus the places this company's
    drivers have been (learned by the tracker)."""
    lists, xy = _lists()
    pos = dict(xy.get(game, {}))
    for r in db.q("SELECT name, x, z FROM map_places WHERE game=?", (game,)):
        pos.setdefault((r["name"] or "").lower(), (r["x"], r["z"]))
    return ({c["id"]: c["name"] for c in lists.get("cities", {}).get(game, [])},
            {c["id"]: c["name"] for c in lists.get("companies", {}).get(game, [])},
            {c["id"]: c["name"] for c in lists.get(game, [])}, pos)


def nice(token):
    """A readable name for a game id the bundled lists don't know (newer DLC): 'p_tea' -> 'Tea'."""
    words = (token or "").replace("_", " ").split()
    if len(words) > 1 and len(words[0]) == 1:
        words = words[1:]
    return " ".join(w.capitalize() for w in words)


def rates(game, now=None, hired=None):
    """What loads paid per km, by cargo name (lower case): {name: (rate, your loads, hired drivers' loads)}, and on
    average; costs per km. Your deliveries from the last 180 days, plus your hired drivers' loads from the save
    (hired = savemoney.hired_loads(...))."""
    since = (now or time.time()) - HISTORY_DAYS * DAY
    own, tot_r, tot_k, n_own = {}, 0.0, 0.0, 0
    for r in db.q(f"""SELECT LOWER(cargo) c, SUM(COALESCE(NULLIF(revenue, 0), income, 0)) r, SUM({KM}) k, COUNT(*) n
                      FROM jobs WHERE status='delivered' AND game=? AND COALESCE(finished_at, started_at) >= ? GROUP BY LOWER(cargo)""",  # nosec B608
                  (game, since)):
        if r["k"] and r["k"] > 0 and r["r"]:
            own[r["c"] or ""] = [r["r"], r["k"], r["n"], 0]
            tot_r += r["r"]
            tot_k += r["k"]
            n_own += r["n"]
    hired = hired or {}
    if hired.get("km") and hired.get("revenue"):
        cargos = _names(game)[2]
        for cid, (hr, hk, hn) in (hired.get("cargo") or {}).items():
            row = own.setdefault((cargos.get(cid) or nice(cid)).lower(), [0.0, 0.0, 0, 0])
            row[0] += hr
            row[1] += hk
            row[3] += hn
        tot_r += hired["revenue"]
        tot_k += hired["km"]
    by_cargo = {c: (r_ / k_, n_, h_) for c, (r_, k_, n_, h_) in own.items() if k_ > 0}
    avg = tot_r / tot_k if tot_k else None
    f = db.one(f"SELECT SUM(fuel_used) l, SUM({KM}) k FROM jobs WHERE status='delivered' AND fuel_used > 0 AND game=? "  # nosec B608
               "AND COALESCE(finished_at, started_at) >= ?", (game, since))
    l_per_km = (f["l"] / f["k"]) if f and f["k"] else 0.35
    from .analysis import _fuel_price
    price = _fuel_price(since) or 0.0
    km_all = db.val(f"SELECT SUM({KM}) FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at) >= ?",  # nosec B608
                    (since,), 0) or 0
    upkeep = db.val("SELECT SUM(cost) FROM maintenance WHERE created_at >= ?", (since,), 0) or 0
    wear = upkeep / km_all if km_all else 0.0
    from .roles import pay_rate
    pay = pay_rate(user()["id"] if user() else None)
    return {"cargo": by_cargo, "avg": avg, "fuel": l_per_km * price, "wear": wear, "pay": pay, "loads": n_own,
            "hired_loads": hired.get("loads", 0) if hired.get("km") else 0, "hired_drivers": hired.get("drivers", 0)}


def _split(target):
    """'"company.city"' -> (company id, city id)."""
    t = (target or "").strip().strip('"')
    if "." not in t:
        return None, None
    a, b = t.split(".", 1)
    return a, b


def _city_at(game, x, z, within=None):
    """The nearest bundled city to a game position (None if it's further than `within` game metres)."""
    _c, _co, _ca, xy = _names(game)
    best, bd = None, None
    for name, p in xy.items():
        d = math.hypot(p[0] - x, p[1] - z)
        if bd is None or d < bd:
            best, bd = name, d
    return best if within is None or (bd is not None and bd <= within) else None


def city_states(game):
    """({city id: state}, {city name in lower case: {states}}) from the bundled list (ETS2: countries). A few names
    are shared by two states (Kansas City, Springfield...)."""
    k = ("states", game)
    if k not in _static:
        ids, names = {}, {}
        for c in _lists()[0].get("cities", {}).get(game, []):
            if c.get("country"):
                ids[c["id"]] = c["country"]
                names.setdefault(c["name"].lower(), set()).add(c["country"])
        _static[k] = ids, names
    return _static[k]


def my_state(game, uid, here, how):
    """The state (ETS2: country) you're in, as a set: the truck's position when the game is running, else the starting
    city's. Two states for a city name two states share, empty when it can't be told."""
    from . import fuel_prices
    if how == "live":
        from .telemetry.service import HUB
        e = HUB.get(uid)
        f = (e["frame"].get("values") or {}) if e else None
        if f and f.get("game") == game and isinstance(f.get("x"), (int, float)) and isinstance(f.get("z"), (int, float)):
            st = fuel_prices.state_at(game, f["x"], f["z"])
            if st:
                return {st}
    if not here:
        return set()
    st = city_states(game)[1].get(here)
    if st:
        return set(st)
    pos = _names(game)[3].get(here)                # a city the bundled list doesn't have (newer DLC): by its position
    st = fuel_prices.state_at(game, pos[0], pos[1]) if pos else ""
    return {st} if st else set()


def where_am_i(game, uid):
    """(city name lower case, how we know) or (None, None)."""
    from .telemetry.service import HUB
    e = HUB.get(uid)
    f = (e["frame"].get("values") or {}) if e else None
    if f and f.get("game") == game and isinstance(f.get("x"), (int, float)) and (f.get("x") or f.get("z")):
        c = _city_at(game, f["x"], f["z"])
        if c:
            return c, "live"
    r = db.one("""SELECT destination_city c FROM jobs WHERE user_id=? AND game=? AND status='delivered' AND destination_city!=''
                  ORDER BY COALESCE(finished_at, started_at) DESC LIMIT 1""", (uid, game))
    if r and r["c"]:
        return r["c"].lower(), "last delivery"
    return None, None


_read = {}               # save path -> (its time and size, what read_save found); only the newest few
_reading = threading.Lock()
KEEP_READ = 2


def read_save(path):
    """{"offers", "hired", "trailer"} of a save's game.sii: offers_from_text, savemoney.hired_loads and own_trailer_kind.
    Working through a save takes half a second, so the result is kept until the file changes. Don't change what's in it."""
    from . import savemoney

    def stamp():
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    try:
        now = stamp()
    except OSError:
        now = None                                 # read_sii says what's wrong with it
    with _reading:                                 # two pages at once: the second waits for the first one's result
        hit = _read.get(path)
        if hit and now and hit[0] == now:
            return hit[1]
        text = savegame.read_sii(path, binary=True, units=SAVE_UNITS)
        got = {"offers": offers_from_text(text), "hired": savemoney.hired_loads(text), "trailer": savegame.own_trailer_kind(text)}
        _read.pop(path, None)
        try:
            if now and stamp() == now:             # the game didn't write it meanwhile
                _read[path] = now, got
        except OSError:
            pass
        while len(_read) > KEEP_READ:
            del _read[next(iter(_read))]
        return got


def offers_from_save(path):
    """[(offer dict, source company id, source city id)] from a save's game.sii."""
    return read_save(path)["offers"]


def offers_from_text(text):
    s = savegame.Save(text)
    out = []
    for name, o in s.real_offers().items():
        owner = s.owner.get(name)
        if owner:
            out.append((dict(o, _game_time=s.game_time), owner[0], owner[1]))
    return out


MIN_LINKS = 3            # distances to this many placed cities place a new one
MAX_MISFIT = 0.25        # ...when the distances agree with the position to within 25% on average
NEAREST = 12             # only the nearest placed cities are used: short road distances are the most direct


def _pairs(game, offers, ids=False):
    """{(city a, city b): road km} (names in lower case, a < b) from the offers' route distances. ids: the game's city
    ids instead of names, which two cities can share."""
    cities = _names(game)[0]
    seen = {}
    for o, _co, src_city in offers:
        _dco, dst_city = _split(o.get("target"))
        try:
            km = int(o.get("shortest_distance_km", "0"))
        except ValueError:
            continue
        if km <= 0 or not dst_city or dst_city == src_city:
            continue
        a, b = (src_city, dst_city) if ids else ((cities.get(c) or nice(c)).lower() for c in (src_city, dst_city))
        if a != b:
            seen.setdefault((a, b) if a < b else (b, a), []).append(km)
    return {k: sorted(v)[len(v) // 2] for k, v in seen.items()}


_placed = {}             # game -> (the offers, the known positions, what place_cities made of them)


def places(game, offers):
    """place_cities, kept while the save's offers and the known positions stay the same."""
    known, hit = _names(game)[3], _placed.get(game)
    if not (hit and hit[0] is offers and hit[1] == known):
        hit = _placed[game] = (offers, known, place_cities(game, offers, known))
    return hit[2]


def place_cities(game, offers, xy=None):
    """City positions: the known ones plus those placed from the offers' road distances. Returns (positions,
    names of the placed cities)."""
    xy = dict(xy if xy is not None else _names(game)[3])
    pairs = _pairs(game, offers)
    ratios = sorted(km / d for (a, b), km in pairs.items() if a in xy and b in xy
                    for d in [math.hypot(xy[a][0] - xy[b][0], xy[a][1] - xy[b][1])] if d > 1)
    per_unit = ratios[len(ratios) // 2] if len(ratios) >= 10 else savegame.MAP_SCALE[game] / 1000 * savegame.ROAD_FACTOR
    links = {}
    for (a, b), km in pairs.items():
        links.setdefault(a, []).append((b, km / per_unit))
        links.setdefault(b, []).append((a, km / per_unit))
    placed = set()
    for _round in range(6):
        new = {}
        for city, ls in links.items():
            if city in xy:
                continue
            anchors = [(xy[o], d) for o, d in ls if o in xy]
            if len(anchors) < MIN_LINKS:
                continue
            p = _locate(anchors)
            if p:
                new[city] = p
        if not new:
            break
        xy.update(new)
        placed |= set(new)
    return xy, placed


def _locate(anchors):
    """Position from [((x, z), distance)]: least squares on the nearest ones, again without the distances that
    disagree most (a ferry, a mountain detour). None when they don't agree on one place."""
    anchors = sorted(anchors, key=lambda t: t[1])[:NEAREST]
    p = _solve(anchors)
    if p and len(anchors) > 4:
        rel = [abs(math.hypot(p[0] - q[0], p[1] - q[1]) - d) / max(d, 1.0) for q, d in anchors]
        cut = sorted(rel)[len(rel) // 2] * 2.5 + 0.02
        kept = [a for a, e in zip(anchors, rel) if e <= cut]
        if len(kept) >= MIN_LINKS:
            anchors = kept
            p = _solve(anchors) or p
    if not p:
        return None
    x, z = p
    misfit = sum(abs(math.hypot(x - px, z - pz) - d) / max(d, 1.0) for (px, pz), d in anchors) / len(anchors)
    return (x, z) if misfit <= MAX_MISFIT else None


def _solve(anchors):
    w = [1.0 / max(d, 50.0) ** 2 for _p, d in anchors]
    x = sum(p[0] * wi for (p, _d), wi in zip(anchors, w)) / sum(w)
    z = sum(p[1] * wi for (p, _d), wi in zip(anchors, w)) / sum(w)
    wt = [1.0 / max(d, 50.0) for _p, d in anchors]           # nearer cities count for more
    for _i in range(30):
        a11 = a12 = a22 = b1 = b2 = 0.0
        for ((px, pz), d), wi in zip(anchors, wt):
            r = math.hypot(x - px, z - pz) or 1e-6
            jx, jz = (x - px) / r, (z - pz) / r
            res = r - d
            a11 += wi * jx * jx
            a12 += wi * jx * jz
            a22 += wi * jz * jz
            b1 += wi * jx * res
            b2 += wi * jz * res
        det = a11 * a22 - a12 * a12
        if abs(det) < 1e-12:
            return None                                       # the anchors are in a line: two answers
        dx = (a22 * b1 - a12 * b2) / det
        dz = (a11 * b2 - a12 * b1) / det
        x -= dx
        z -= dz
        if abs(dx) + abs(dz) < 0.5:
            break
    return x, z


def rank(game, offers, here=None, r=None, limit=15, skipped=None, xy=None, placed=(), start_h=0.0, exclude=(),
         max_km=None, max_loaded=None, home=None, fit_km=None, states=None, stay=False):
    """Score each offer: estimated pay, empty km to the pickup, costs, profit and profit per km. With a starting
    point, offers whose pickup isn't on the map, or that would expire before you could get there, are left out
    (counted in skipped: {"unknown": n, "too far": n}). start_h: game hours from the save until you set off from
    `here` (a second load: after the first one); exclude: offer keys already taken; max_km: leave out jobs whose
    empty drive plus loaded drive is longer (counted in skipped["long"]); max_loaded: only jobs whose loaded drive
    is shorter than this (short loads); home: a city (lower case) to end up near: each job gets home_km (the empty
    drive home from its delivery, None when that city isn't placed) and the list is ranked by home_per_km, what it
    earns per km with that drive counted; fit_km: leave out jobs whose two drives are longer (counted in
    skipped["hours"]: what your Hours of Service leave you today); states: only jobs picked up in one of these states
    (ETS2: countries), wherever they go (the rest counted in skipped["state"]); stay: and delivered in one of them too
    (the ones that leave counted in skipped["leaves"])."""
    cities, companies, cargos, known = _names(game)
    xy = known if xy is None else xy
    r = r or rates(game)
    skipped = {"unknown": 0, "too far": 0} if skipped is None else skipped
    from . import customers
    deals = customers.running(game)
    reps = customers.reps(game)
    from . import market, weather, worldevents
    wx_boost, mk_boost, ev_boost = weather.booster(game), market.booster(game), worldevents.booster(game)
    out = []
    if states:
        st_ids, st_names = city_states(game)
        at = [None]

        def state_of(city_id, name):
            st = st_ids.get(city_id)
            if not st:                             # a city the bundled list doesn't have: by its name, else its position
                both = st_names.get(name.lower()) or set()
                st = next(iter(both)) if len(both) == 1 else None
                p = xy.get(name.lower())
                if not st and p:
                    if at[0] is None:
                        from . import fuel_prices
                        at[0] = fuel_prices.finder(game)
                    st = at[0](p[0], p[1])
            return st
    for o, src_co, src_city in offers:
        key = (src_co, src_city, o.get("target"), o.get("cargo"))
        if key in exclude:
            continue
        dst_co, dst_city = _split(o.get("target"))
        try:
            loaded = int(o.get("shortest_distance_km", "0"))
        except ValueError:
            loaded = 0
        if loaded <= 0 or not dst_city or (max_loaded and loaded >= max_loaded):
            continue
        cargo_id = (o.get("cargo") or "").replace("cargo.", "", 1)
        cargo = cargos.get(cargo_id) or nice(cargo_id)
        src_name, dst_name = cities.get(src_city) or nice(src_city), cities.get(dst_city) or nice(dst_city)
        if states:
            if state_of(src_city, src_name) not in states:
                skipped["state"] = skipped.get("state", 0) + 1
                continue
            if stay and state_of(dst_city, dst_name) not in states:
                skipped["leaves"] = skipped.get("leaves", 0) + 1
                continue
        empty = 0
        rough = bool(placed) and bool(here) and (here in placed or src_name.lower() in placed)
        if here and here != src_name.lower():
            empty = savegame._game_km(game, here, src_name, xy)
            if empty is None:
                skipped["unknown"] += 1
                continue
        hit = r["cargo"].get(cargo.lower()) or (None, 0)
        rate, n, nh = hit[0], hit[1], (hit[2] if len(hit) > 2 else 0)
        basis = ("cargo" if n else "hired") if rate else "average"
        rate = rate or r["avg"]
        if not rate:
            continue
        try:
            urgency = int(o.get("urgency", "0"))
        except ValueError:
            urgency = 0
        raw = loaded * rate * URGENCY.get(urgency, 1.0)          # before the estimate check's adjustment
        pay = raw * r.get("calib", 1.0)
        deal =customers.bonus_for(deals, companies.get(src_co) or nice(src_co), companies.get(dst_co) or nice(dst_co), cargo) \
            if deals else None
        bonus = pay * deal["bonus_pct"] / 100 if deal else 0.0          # paid when it arrives on time and damage-free
        pay += bonus
        wx = pay * wx_boost(src_name, dst_name)                         # hazard pay for bad weather at either end
        mk = (pay - bonus) * mk_boost(src_name)                         # market premium for a busy pickup region
        share, event = ev_boost(src_name, dst_name)                     # a hurricane, a port that opens again
        ev = (pay - bonus) * share
        pay += wx + mk + ev
        cost = loaded * (r["fuel"] + r["wear"] + r["pay"]) + empty * (r["fuel"] + r["wear"])
        profit = pay - cost
        try:
            hours = (int(o.get("expiration_time", "0")) - o["_game_time"]) / 60
        except (ValueError, KeyError):
            hours = None
        if hours is not None and hours - start_h <= empty / EMPTY_KMH:
            if empty:
                skipped["too far"] += 1
            continue
        if max_km and loaded + empty > max_km:
            skipped["long"] = skipped.get("long", 0) + 1
            continue
        if fit_km is not None and loaded + empty > fit_km:
            skipped["hours"] = skipped.get("hours", 0) + 1
            continue
        units = o.get("units_count") or ""
        row = {"cargo_id": cargo_id.lower(), "units": int(units) if units.isdecimal() else 0,
               "from_company": companies.get(src_co) or nice(src_co), "from_city": src_name,
               "to_company": companies.get(dst_co) or nice(dst_co), "to_city": dst_name, "cargo": cargo,
               "loaded_km": loaded, "empty_km": empty, "pay": round(pay, 2), "cost": round(cost, 2),
               "profit": round(profit, 2), "per_km": profit / (loaded + empty), "basis": basis, "loads": n, "hired": nh,
               "rough": rough, "deal": {"company": deal["company"], "pct": deal["bonus_pct"], "bonus": round(bonus, 2)} if deal else None,
               "urgency": urgency, "hours": hours, "key": key, "hazard": round(wx, 2), "market": round(mk, 2), "event": worldevents.badge(share, event),
               "rep_from": customers.rep_of(reps, game, companies.get(src_co) or nice(src_co)),
               "rep_to": customers.rep_of(reps, game, companies.get(dst_co) or nice(dst_co)),
               "raw_pay": round(raw * (1 + (deal["bonus_pct"] if deal else 0) / 100), 2)}
        if home:
            hk = 0 if dst_name.lower() == home else savegame._game_km(game, dst_name, home, xy)
            row["home_km"] = hk
            if hk is not None:
                row["home_profit"] = round(profit - hk * (r["fuel"] + r["wear"]), 2)
                row["home_per_km"] = row["home_profit"] / (loaded + empty + hk)
        out.append(row)
    if home:
        out.sort(key=lambda x: (x["home_km"] is None, -round(x.get("home_per_km", 0.0), 2), -x["profit"]))
    else:
        out.sort(key=lambda x: (-round(x["per_km"], 2), -x["profit"]))
    return out[:limit]


def chain(game, offers, rows, r, xy=None, placed=(), max_km=None, states=None):
    """Two loads ahead: give each row its best follow-up from where it delivers ("then", None when nothing on offer
    there can still be reached), with "pair_profit" / "pair_per_km" for both together. Returns the best pairs.
    states: the follow-up stays in these states (countries) too (Stays in my state)."""
    for row in rows:
        set_off = (row["empty_km"] + row["loaded_km"]) / EMPTY_KMH + HANDLING
        nxt = rank(game, offers, row["to_city"].lower(), r, limit=1, xy=xy, placed=placed, start_h=set_off,
                   exclude={row["key"]}, max_km=max_km, states=states, stay=bool(states))
        row["then"] = nxt[0] if nxt else None
        if row["then"]:
            km = row["empty_km"] + row["loaded_km"] + row["then"]["empty_km"] + row["then"]["loaded_km"]
            row["pair_profit"] = round(row["profit"] + row["then"]["profit"], 2)
            row["pair_per_km"] = row["pair_profit"] / km if km else 0.0
    pairs = [row for row in rows if row.get("then")]
    pairs.sort(key=lambda x: (-round(x["pair_per_km"], 2), -x["pair_profit"]))
    return pairs[:PAIRS]


def _route(xy, names):
    """A Fleet Map link drawing the route through these cities (lower-case names), or "" when one isn't placed."""
    names = [n for i, n in enumerate(names) if n and (i == 0 or n != names[i - 1])]   # no stop twice in a row
    pts = [(n, xy.get(n)) for n in names]
    if len(pts) < 2 or any(p is None for _n, p in pts):
        return ""
    return "route=" + ";".join(f"{round(p[0])},{round(p[1])}" for _n, p in pts) + "&names=" + "|".join(
        n.title().replace("|", " ").replace("&", " ") for n, _p in pts)


def short_km():
    """The loaded drive (km) a short load stays under, and how it reads: (804.67, "500 mi"). Settings > Economy
    can change it (nl_short_km, in km; 0 = SHORT)."""
    from .reports import _units
    unit, per = _units()
    km = db.setting_f("nl_short_km", 0.0)
    if 1 <= km <= 10000:
        return km, f"{round(km / per):,} {unit}"
    return SHORT[unit] * per, f"{SHORT[unit]} {unit}"


def home_city(uid, game):
    """The city this driver is heading home to in this game (lower case), or "". Until they pick one here, it's
    where they live (the Household page)."""
    v = db.setting(f"nl_home_{int(uid)}_{game}", None)
    if v is None:
        from . import household
        v = household.city(uid, game)
    return (v or "").strip().lower()


STATE_ALL, STATE_PICKUP, STATE_STAY = 0, 1, 2


def in_state(uid, game):
    """Which jobs, by the state (country) you're in: STATE_ALL, STATE_PICKUP (picked up in it, going anywhere) or
    STATE_STAY (picked up and delivered in it). Kept for this driver and game until changed."""
    v = db.setting(f"nl_instate_{int(uid)}_{game}", "0")
    return int(v) if v in ("1", "2") else STATE_ALL


def hours_left(uid, game):
    """What the Hours of Service rules leave you to drive now: {left (minutes), day (a full day's driving),
    label}, or None when the logbook is off. An empty logbook (new, or just reset) means fully rested."""
    if db.setting("hos_enabled", "1") != "1":
        return None
    from . import compliance
    try:
        c = compliance.clocks(uid, game=game)
    except Exception:  # noqa: BLE001  # the page works without it
        log.exception("next load: reading the Hours of Service clocks failed")
        return None
    rules = compliance.RULESETS[compliance.ruleset_for(game)]
    left = c["available"] if c else min(rules["drive"], rules["window"], rules["cycle"])
    return {"left": max(0, int(left)), "day": rules["drive"], "label": rules["label"]}


def fit_hours(rows, hos):
    """Give each row "hos": {fits, need (minutes of driving)}, plus rest_km (how far you get before your daily rest)
    and rests (how many daily rests the drive takes) when it doesn't fit."""
    for r in rows:
        need = (r["empty_km"] + r["loaded_km"]) / EMPTY_KMH * 60
        if need <= hos["left"]:
            r["hos"] = {"fits": True, "need": round(need)}
        else:
            r["hos"] = {"fits": False, "need": round(need), "rest_km": round(hos["left"] / 60 * EMPTY_KMH),
                        "rests": max(1, math.ceil((need - hos["left"]) / hos["day"]))}


def cheapest_diesel(game, xy, names, at=None):
    """The cheapest diesel on a route through these cities (lower-case names), from the game's own prices:
    {state, price (per litre), near, less (per litre, than the most expensive on the way)}, or None when the route
    stays at one price, a city isn't placed, or the game's prices aren't used."""
    from . import fuel_prices
    if db.setting("fuel_price_game", "1") != "1":
        return None
    names = [n for i, n in enumerate(names) if n and (i == 0 or n != names[i - 1])]
    pts = [xy.get(n) for n in names]
    if len(pts) < 2 or any(p is None for p in pts):
        return None
    prices = fuel_prices.prices(game)
    at = at or fuel_prices.finder(game)
    per_unit = savegame.MAP_SCALE[game] / 1000 * savegame.ROAD_FACTOR
    seen = {}
    for a, b in zip(pts, pts[1:]):
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        n = max(1, min(100, int(seg * per_unit / FUEL_STEP_KM)))
        for i in range(n + 1):
            x, z = a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n
            st = at(x, z)
            if st and prices.get(st):
                seen.setdefault(st, []).append((x, z))
    if len(seen) < 2:
        return None
    best = min(seen, key=lambda s: prices[s])
    dear = max(prices[s] for s in seen)
    if prices[best] >= dear:
        return None
    x, z = seen[best][len(seen[best]) // 2]
    return {"state": best, "price": prices[best], "near": (_city_at(game, x, z) or "").title(),
            "less": round(dear - prices[best], 4)}


def record_estimates(uid, game, rows):
    """Keep what these jobs were estimated to pay (before any adjustment), for the estimate check."""
    now = time.time()
    seen = {}
    for r in rows:
        seen[(r["from_city"], r["to_city"], r["cargo"])] = r.get("raw_pay", r["pay"])
    if not seen:
        return
    c = db.conn()
    try:
        c.executemany("""INSERT INTO nl_estimates (user_id, game, from_city, to_city, cargo, est_pay, first_seen, last_seen)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                         ON CONFLICT (user_id, game, from_city, to_city, cargo) DO UPDATE SET est_pay=excluded.est_pay,
                           first_seen=CASE WHEN nl_estimates.last_seen < ? THEN excluded.first_seen ELSE nl_estimates.first_seen END,
                           last_seen=excluded.last_seen""",
                      [(uid, game, a, b, cg, p, now, now, now - EST_WITHIN) for (a, b, cg), p in seen.items()])
        c.execute("DELETE FROM nl_estimates WHERE last_seen < ?", (now - EST_KEEP,))
        c.commit()
    except Exception:  # noqa: BLE001  # the list still shows without it
        c.rollback()
        log.exception("next load: keeping the estimates failed")


def _median(xs):
    s = sorted(xs)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def accuracy(uid, game):
    """How close the estimates came on the jobs you delivered from the list (the last EST_LAST): {n, pct (what they
    paid, as a % of the estimate, the median), off (the typical miss, %), factor (the adjustment the estimates can
    take, from CALIB_MIN deliveries on, else None)}, or None before the first."""
    ests = db.q("SELECT from_city, to_city, cargo, est_pay, first_seen, last_seen FROM nl_estimates "
                "WHERE user_id=? AND game=? AND est_pay > 0", (uid, game))
    if not ests:
        return None
    by = {}
    for e in ests:
        by.setdefault((e["from_city"].lower(), e["to_city"].lower(), e["cargo"].lower()), []).append(e)
    jobs = db.q("""SELECT LOWER(source_city) a, LOWER(destination_city) b, LOWER(cargo) c,
                          COALESCE(NULLIF(revenue, 0), income, 0) pay, COALESCE(finished_at, started_at) t
                   FROM jobs WHERE user_id=? AND game=? AND status='delivered' AND COALESCE(finished_at, started_at) >= ?
                   ORDER BY t DESC""", (uid, game, min(e["first_seen"] for e in ests)))
    ratios = []
    for j in jobs:
        e = next((e for e in by.get((j["a"], j["b"], j["c"]), ()) if e["first_seen"] <= j["t"] <= e["last_seen"] + EST_WITHIN), None)
        if e and j["pay"] and j["pay"] > 0:
            ratios.append(j["pay"] / e["est_pay"])
            if len(ratios) >= EST_LAST:
                break
    if not ratios:
        return None
    med = _median(ratios)
    return {"n": len(ratios), "pct": round(med * 100), "off": round(_median([abs(x - 1) for x in ratios]) * 100),
            "factor": round(min(max(med, CALIB_RANGE[0]), CALIB_RANGE[1]), 3) if len(ratios) >= CALIB_MIN else None}


def compute(u, game, pdir="", pick="", limit=15, max_km=None, home="", fit=False, fuel=False, in_state=False,
            short_only=False):
    """Everything the page and the Dashboard card show: {rows, pairs, short, short_label, err, save, here, how,
    skipped, rt, profiles, pdir, home, hos, acc}. max_km: only jobs whose empty plus loaded drive is no longer than
    this (each load, for two loads ahead). short: the best loads under short_km(), when the list has longer ones.
    short_only: the Best Short Loads page: rows are only loads under short_km(), with no short list or two loads ahead.
    home: rank for ending up near this city (no two loads ahead then). hos: what your Hours of Service leave you
    (each row gets "hos"); fit: leave out the jobs that don't fit in it. fuel: each row gets "fuel", the cheapest
    diesel on its route. acc: the estimate check; the estimates are adjusted when nl_calibrate is on. in_state: only
    jobs picked up in the state (ETS2: country) you're in, wherever they go (STATE_PICKUP), or that stay in it as well
    (STATE_STAY, two loads ahead too) ("state": its name, "stay"; "state_err" when it can't be told, and then every
    job is listed)."""
    from . import savemoney
    profiles = savegame.list_profiles(game, current_app.config.get("SAVE_DIRS"))
    pdir = _pick_profile(u, game, profiles, pdir)
    here, how = where_am_i(game, u["id"])
    if pick:
        here, how = pick.lower(), "chosen"
    home = (home or "").strip().lower()
    out = {"rows": [], "pairs": [], "short": [], "cargo": [], "trailer": None, "short_label": short_km()[1], "err": None, "save": None, "here": here, "how": how,
           "skipped": {"unknown": 0, "too far": 0}, "rt": None, "profiles": profiles, "pdir": pdir, "home": home,
           "hos": hours_left(u["id"], game), "fit": False, "acc": None, "state": "", "state_err": False,
           "stay": in_state == STATE_STAY}
    hos = out["hos"]
    states = my_state(game, u["id"], here, how) if in_state else set()
    out["state"] = " / ".join(sorted(states))
    out["state_err"] = bool(in_state and not states)
    fit_km = hos["left"] / 60 * EMPTY_KMH if fit and hos and hos["left"] > 0 else None
    out["fit"] = fit_km is not None
    if not pdir:
        out["err"] = f"No {game.upper()} profiles with a save were found on this PC."
        return out
    save = out["save"] = savemoney.newest_save(pdir)
    if not save:
        out["err"] = "That profile has no saves yet."
        return out
    try:
        got = read_save(save["path"])
        rt = out["rt"] = rates(game, hired=got["hired"])
        acc = out["acc"] = accuracy(u["id"], game)
        if acc and acc["factor"] and db.setting("nl_calibrate", "0") == "1":
            rt["calib"] = acc["factor"]
        offers = got["offers"]
        xy, placed = places(game, offers)
        if home and home not in xy:
            out["home_err"] = True                 # not on the map: rank as usual
            home = ""
        cap = short_km()[0]
        rows = out["rows"] = rank(game, offers, here, rt, limit=limit, skipped=out["skipped"], xy=xy, placed=placed,
                                  max_km=max_km, max_loaded=cap if short_only else None, home=home or None,
                                  fit_km=fit_km, states=states, stay=out["stay"])
        if not short_only and any(r["loaded_km"] >= cap for r in rows):
            out["short"] = rank(game, offers, here, rt, limit=SHORT_ROWS, xy=xy, placed=placed, max_km=max_km,
                                max_loaded=cap, home=home or None, fit_km=fit_km, states=states, stay=out["stay"])
        kind = out["trailer"] = got["trailer"]
        mine = [o for o in offers if kind and savegame.fits_trailer(o[0].get("trailer_definition", ""), kind)]
        if mine:                                   # Cargo Market loads: the jobs your own trailer can take
            out["cargo"] = rank(game, mine, here, rt, limit=CARGO_ROWS, xy=xy, placed=placed, max_km=max_km,
                                max_loaded=cap if short_only else None, home=home or None, fit_km=fit_km,
                                states=states, stay=out["stay"])   # the short page: only short ones
        at = None
        if fuel:
            from . import fuel_prices
            at = fuel_prices.finder(game)
        for r in rows + out["short"] + out["cargo"]:
            stops = [here if here and here != r["from_city"].lower() else None, r["from_city"].lower(), r["to_city"].lower()]
            r["route"] = _route(xy, stops + ([home] if home and r.get("home_km") else []))
            if fuel:
                r["fuel"] = cheapest_diesel(game, xy, stops, at)
        if hos:
            fit_hours(rows + out["short"] + out["cargo"], hos)
        companyrep.adjust_pay(rows + out["short"] + out["cargo"], game)   # the delivery reputation's bonus or penalty
        companyrep.check(rows + out["short"], game, hos=hos)              # can it get there on time, stops included?
        companyrep.check(out["cargo"], game, cargo_market=True, hos=hos)
        if not home and not short_only:
            out["pairs"] = chain(game, offers, rows, rt, xy=xy, placed=placed, max_km=max_km,
                                 states=states if out["stay"] else None)
        for r in out["pairs"]:
            r["pair_route"] = _route(xy, [here, r["from_city"].lower(), r["to_city"].lower(),
                                          r["then"]["from_city"].lower(), r["then"]["to_city"].lower()])
        record_estimates(u["id"], game, rows + out["short"])
        if not rt["avg"]:
            out["err"] = ("Deliver a few loads first, or hire drivers in the game: the pay estimate comes from what "
                          "your loads and your hired drivers' loads have paid.")
        elif not rows and out["skipped"].get("long"):
            out["err"] = "No job fits in that distance. Raise the max distance, or clear it to see every job."
        elif not rows and out["stay"] and out["skipped"].get("leaves"):
            out["err"] = (f"No job stays in {out['state']}. Choose Picked up in my state or All jobs to see more."
                          if game == "ats" else
                          f"No job stays in {out['state']}. Choose Picked up in my country or All jobs to see more.")
        elif not rows and out["skipped"].get("state"):
            out["err"] = f"No job is picked up in {out['state']}. Choose All jobs to see every job."
        elif not rows and out["skipped"].get("hours"):
            out["err"] = "No job fits in the driving time you have left today. Untick Only loads that fit my hours to see every job."
        elif not rows and short_only and offers:
            out["err"] = (f"No job on offer has a loaded drive under {out['short_label']}. Best Next Load lists the longer ones; "
                          "the short-load limit is in Settings.")
        elif not rows:
            out["err"] = "No open job offers were found in that save. Save the game near some companies and look again."
    except (savegame.SaveError, OSError, ValueError) as e:
        out["err"] = f"Couldn't read the save: {e}"
    except Exception as e:  # noqa: BLE001  # e.g. 'cryptography' missing in a source copy
        log.exception("next load: reading %s failed", save["path"])
        out["err"] = f"Couldn't read the save ({e})."
    return out


def _pick_profile(u, game, profiles, pdir=""):
    """The profile to read: the one asked for, else the one linked to this user (or the company, for the owner), else
    the newest."""
    from . import savemoney
    if pdir in {p["dir"] for p in profiles}:
        return pdir
    linked = next((l for l in savemoney.links() if l["game"] == game and
                   (l["user_id"] == u["id"] or (l["account"] == "company" and u["role"] == "owner"))), None)
    return linked["profile"] if linked and any(p["dir"] == linked["profile"] for p in profiles) else (
        profiles[0]["dir"] if profiles else "")


def _games():
    from .auth import game_scope
    return [game_scope()] if game_scope() else ["ats", "ets2"]


LOCAL_ONLY = "Best next load reads the save game, so it only works in a browser on the PC where the game is installed."


@bp.route("/next-load")
@login_required
def page():
    return _show(short_only=False)


@bp.route("/short-loads")
@login_required
def short_page():
    """Best Short Loads: the same ranking and filters as Best Next Load, only jobs with a loaded drive under short_km()."""
    return _show(short_only=True)


def _weigh(rows, game, pdir):
    """Each row's "weight" (kg, or None)."""
    from . import cargoweight, pages
    if not rows:
        return
    libs = current_app.config.get("STEAM_LIBRARIES")              # tests point this at a temp folder
    try:
        dirs = ([os.path.join(x, "steamapps", "common", pages.GAME_DIRS[game]) for x in libs] if libs is not None
                else [d for gid, _f, d in pages._game_dirs() if gid == game])
        cargoweight.fill(rows, game, pdir, pages._steam_libraries() if libs is None else libs, dirs)
    except Exception:  # noqa: BLE001  # the page works without it
        log.exception("next load: reading the cargo weights failed")


def _show(short_only):
    from .pages import _is_local
    u = user()
    games = _games()
    game = request.args.get("game") if request.args.get("game") in games else games[0]
    cities = sorted({c["name"] for c in _lists()[0].get("cities", {}).get(game, [])})
    pick = (request.args.get("from") or "").strip()
    pick = pick if pick and pick.lower() in {c.lower() for c in cities} else ""
    from .reports import _units
    unit, per = _units()
    try:                                           # the most you want to drive, empty drive included (in miles or km)
        max_dist = round(float(request.args.get("max") or 0))
    except (ValueError, OverflowError):            # not a number, nan, inf
        max_dist = 0
    max_dist = max_dist if 0 < max_dist <= 100000 else 0
    # heading home: kept for this driver and game until changed; an empty box clears it, a name we don't know is ignored
    home, home_bad = home_city(u["id"], game), ""
    if request.args.get("home") is not None:
        h = request.args.get("home", "").strip()[:80]
        if not h or h.lower() in {c.lower() for c in cities}:
            if h.lower() != home:
                db.set_setting(f"nl_home_{int(u['id'])}_{game}", h.lower())
            home = h.lower()
        else:
            home_bad = h
    fit = request.args.get("fit") == "1"
    # jobs by my state: 0 all, 1 picked up in it, 2 staying in it; the last st counts (an old link has st=0&st=1)
    st, only_state = request.args.getlist("st"), in_state(u["id"], game)
    if st and st[-1] in ("0", "1", "2") and int(st[-1]) != only_state:
        only_state = int(st[-1])
        db.set_setting(f"nl_instate_{int(u['id'])}_{game}", str(only_state))
        _top.pop((u["id"], game), None)
    if _is_local():
        d = compute(u, game, request.args.get("profile", ""), pick, max_km=max_dist * per if max_dist else None,
                    home=home, fit=fit, fuel=True, in_state=only_state, short_only=short_only)
    else:
        here, how = where_am_i(game, u["id"])
        d = {"rows": [], "pairs": [], "short": [], "cargo": [], "trailer": None, "short_label": short_km()[1], "err": LOCAL_ONLY, "save": None, "here": pick.lower() or here, "how": "chosen" if pick else how,
             "skipped": {"unknown": 0, "too far": 0}, "rt": None, "profiles": [], "pdir": "", "home": home, "hos": None,
             "fit": False, "acc": None, "state": "", "state_err": False, "stay": False}
    _weigh(d["rows"] + d["cargo"], game, d["pdir"])
    from . import breakeven
    be = breakeven.info(game) if d["rows"] or d["short"] or d["cargo"] else None      # loads below it lose the company money
    return render_template("next_load.html", game=game, games=games, cities=cities, unit=unit, per=per, max_dist=max_dist, be=be,
                           local=_is_local(), alert_on=db.setting("nl_short_alert" if short_only else "nl_alert", "1") == "1", great=round((GREAT - 1) * 100),
                           home_bad=home_bad, fit_asked=fit, only_state=only_state, calib_on=db.setting("nl_calibrate", "0") == "1",
                           calib_min=CALIB_MIN, gal=unit == "mi", kmh=EMPTY_KMH, short_view=short_only, crep=companyrep.info(game),
                           same_args=request.query_string.decode("latin-1"), **d)


@bp.route("/next-load/alert", methods=["POST"])
@login_required
def alert_switch():
    """The great-load alert on this PC: on or off."""
    from .pages import _is_local
    if _is_local():
        on = request.form.get("on") == "1"
        db.set_setting("nl_alert", "1" if on else "0")
        flash("You'll be told when a great load shows up in your save." if on else "Great-load alerts are off.", "success")
    return redirect("/next-load")


@bp.route("/short-loads/alert", methods=["POST"])
@login_required
def short_alert_switch():
    """The great-short-load alert on this PC: on or off."""
    from .pages import _is_local
    if _is_local():
        on = request.form.get("on") == "1"
        db.set_setting("nl_short_alert", "1" if on else "0")
        flash("You'll be told when a great short load shows up in your save." if on else "Great short load alerts are off.", "success")
    return redirect("/short-loads")


@bp.route("/next-load/calibrate", methods=["POST"])
@login_required
def calibrate_switch():
    """Adjust the pay estimates by what the jobs taken from the list really paid: on or off, on this PC."""
    from .pages import _is_local
    if _is_local():
        on = request.form.get("on") == "1"
        db.set_setting("nl_calibrate", "1" if on else "0")
        _top.clear()
        flash("The pay estimates are adjusted to what your loads from the list really paid." if on
              else "The pay estimates are no longer adjusted.", "success")
    return redirect("/next-load")


@bp.route("/next-load/stamp")
@login_required
def save_stamp():
    """Which save the lists come from right now: {"stamp": "path|time"}, or "" when there's none. Best Next Load,
    Best Short Loads and the Dashboard card ask every few seconds and reload when it changes (a new save)."""
    from .pages import _is_local
    from . import savemoney
    if not _is_local():
        return {"stamp": ""}
    games = _games()
    game = request.args.get("game") if request.args.get("game") in games else games[0]
    profiles = savegame.list_profiles(game, current_app.config.get("SAVE_DIRS"))
    pdir = _pick_profile(user(), game, profiles, request.args.get("profile", ""))
    s = savemoney.newest_save(pdir) if pdir else None
    return {"stamp": f"{s['path']}|{s['mtime']}" if s else ""}


_top = {}            # (user, game) -> (profile, save path, save time, starting city, when, answer)
TOP_FOR = 120        # seconds a Dashboard answer is reused while the save doesn't change


@bp.route("/next-load/top")
@login_required
def top():
    """The Dashboard card: the best 3, as JSON. Kept while the save and the starting point don't change."""
    from .pages import _is_local
    from . import savemoney
    from .reports import _units
    u = user()
    if not _is_local():
        return {"show": False}
    games = _games()
    game = request.args.get("game") if request.args.get("game") in games else (
        db.setting("default_game", "ats") if db.setting("default_game", "ats") in games else games[0])
    here, _how = where_am_i(game, u["id"])
    home = home_city(u["id"], game)
    only_state = in_state(u["id"], game)
    key = (u["id"], game)
    hit = _top.get(key)
    profiles = savegame.list_profiles(game, current_app.config.get("SAVE_DIRS"))
    if not profiles:
        return {"show": False}
    d = None
    if hit and time.time() - hit[4] < TOP_FOR and hit[3] == (here, home, only_state):
        newest = savemoney.newest_save(hit[0])
        if newest and newest["path"] == hit[1] and newest["mtime"] == hit[2]:
            d = hit[5]
    if d is None:
        c = compute(u, game, limit=3, home=home, in_state=only_state)
        unit, per = _units()

        def card(r):
            hk = r.get("home_km")
            return {"from": r["from_city"], "to": r["to_city"], "cargo": r["cargo"], "pay": round(r["pay"]),
                    "profit": round(r["profit"]), "per": round(r.get("home_per_km", r["per_km"]) * per, 2),
                    "empty": round(r["empty_km"] / per), "loaded": round(r["loaded_km"] / per), "rough": r["rough"],
                    "urgency": r["urgency"], "route": r.get("route", ""), "home": round(hk / per) if hk is not None else None,
                    "fits": r["hos"]["fits"] if r.get("hos") else None}
        best_short = c["short"][0] if c["short"] else None       # only when none of the 3 is a short load
        if best_short and best_short["key"] in {r["key"] for r in c["rows"]}:
            best_short = None
        d = {"show": True, "game": game, "err": c["err"] if not c["rows"] else None,
             "from": (c["here"] or "").title(), "how": c["how"], "unit": unit,
             "save": c["save"]["name"] if c["save"] else None, "rows": [card(r) for r in c["rows"]],
             "short": card(best_short) if best_short else None, "short_label": c["short_label"],
             "home": home.title() if home and not c.get("home_err") else "",
             "state": c["state"] if only_state else "", "stay": bool(only_state and c["stay"])}
        if c["save"]:
            _top[key] = (c["pdir"], c["save"]["path"], c["save"]["mtime"], (here, home, only_state), time.time(), d)
    return d


# ------------------------------------------------------------------------------------------- road distances
_pair_cache = {}     # game -> (save path, save time, {(a, b): km}, the same by city id)


def save_pairs(game):
    """The game's road km between city pairs (lower-case names, a < b), from the offers in the company's linked
    save, else the newest save on this PC. {} when there's none."""
    from . import savemoney
    link = next((l for l in savemoney.links() if l["game"] == game and l["account"] == "company"), None)
    s = savemoney.newest_save(link["profile"]) if link else None
    if not s:
        app = current_app if has_app_context() else _APP[-1] if _APP else None      # a world event starts outside any request
        profs = savegame.list_profiles(game, app.config.get("SAVE_DIRS")) if app else []
        s = savemoney.newest_save(profs[0]["dir"]) if profs else None
    if not s:
        return {}
    hit = _pair_cache.get(game)
    if hit and hit[0] == s["path"] and hit[1] == s["mtime"]:
        return hit[2]
    try:
        offers = offers_from_save(s["path"])
        pairs, by_id = _pairs(game, offers), _pairs(game, offers, ids=True)
    except Exception:  # noqa: BLE001  # a save we can't read just means no road distances
        log.info("road distances: couldn't read %s", s["path"], exc_info=True)
        pairs, by_id = {}, {}
    _pair_cache[game] = (s["path"], s["mtime"], pairs, by_id)
    return pairs


def save_id_pairs(game):
    """(save_pairs by the game's city ids, which save they came from)."""
    if not save_pairs(game):
        return {}, None
    hit = _pair_cache[game]
    return hit[3], hit[:2]


def road_km(game, a, b):
    """The game's road distance in km between two cities (from the save's job offers), or None."""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if not a or not b or a == b:
        return None
    return save_pairs(game).get((a, b) if a < b else (b, a))


# ------------------------------------------------------------------------------------------- great-load alert
_APP = []            # the app, for the telemetry loop (which runs outside any request)


@bp.record_once
def _keep_app(state):
    _APP.append(state.app)


ALERT_EVERY = 60     # seconds between looks at the save
GREAT = 1.25         # a great load earns this much more per distance than the company's average load
SHORT_MIN = 5        # short loads delivered before they have an average of their own
FRESH = 6 * 3600     # a save older than this isn't news
_alert = {"t": 0.0}


def avg_profit_per_km(game):
    """What the company's delivered loads in this game made per km (the last 180 days), or None."""
    r = db.one(f"SELECT SUM(profit) p, SUM({KM}) k FROM jobs WHERE status='delivered' AND game=? "  # nosec B608
               "AND COALESCE(finished_at, started_at) >= ?", (game, time.time() - HISTORY_DAYS * DAY))
    return r["p"] / r["k"] if r and r["k"] and r["k"] > 0 and r["p"] else None


def avg_short_per_km(game, cap):
    """(the same for loads driven under cap km, True), or (the average of all loads, False) before SHORT_MIN of them."""
    r = db.one(f"SELECT COUNT(*) n, SUM(profit) p, SUM({KM}) k FROM jobs WHERE status='delivered' AND game=? AND {KM}<? "  # nosec B608
               "AND COALESCE(finished_at, started_at) >= ?", (game, cap, time.time() - HISTORY_DAYS * DAY))
    if r["n"] >= SHORT_MIN and r["k"] and r["p"] and r["p"] > 0:
        return r["p"] / r["k"], True
    return avg_profit_per_km(game), False


def watch(force=False):
    """The telemetry loop calls this every few seconds: when the save on this PC changes and its best job earns at
    least GREAT times the company's average per distance, the driver at this PC gets a notification (the bell, and
    Windows' if the tray is on). The same for the best short load, next to the average short load, unless it is the job
    just announced. Once per save. Returns the text (a line each), or None. Never raises."""
    if not force and time.time() - _alert["t"] < ALERT_EVERY:
        return None
    _alert["t"] = time.time()
    any_load, short_load = db.setting("nl_alert", "1") == "1", db.setting("nl_short_alert", "1") == "1"
    if not _APP or not (any_load or short_load):
        return None
    from . import savemoney
    from .reports import _units, money_txt
    from .telemetry.service import HUB, local_user
    try:
        uid = local_user()
        u = db.one("SELECT * FROM users WHERE id=? AND status!='removed'", (uid,)) if uid else None
        if not u:
            return None
        live = (((HUB.get(uid) or {}).get("frame") or {}).get("values") or {})
        game = live.get("game") if live.get("game") in ("ats", "ets2") else (db.setting("default_game", "ats") or "ats")
        if game not in ("ats", "ets2"):
            game = "ats"
        app = _APP[-1]
        with app.test_request_context("/next-load"):
            g.user = u
            profiles = savegame.list_profiles(game, app.config.get("SAVE_DIRS"))
            pdir = _pick_profile(u, game, profiles)
            save = savemoney.newest_save(pdir) if pdir else None
            if not save:
                return None
            key = f"{game}|{save['path']}|{save['mtime']}"
            if db.setting("nl_alert_seen", "") == key:
                return None
            db.set_setting("nl_alert_seen", key)
            if time.time() - save["mtime"] > FRESH:
                return None
            cap = short_km()[0]
            avg, (short_avg, own) = avg_profit_per_km(game), avg_short_per_km(game, cap)
            if not (avg and avg > 0 or short_avg and short_avg > 0):
                return None
            d = compute(u, game, pdir, limit=3, in_state=in_state(uid, game))   # the Jobs choice
            best = d["rows"][0] if d["rows"] else None
            # every row under the limit: then compute() has no list of short ones, and the first row is the best of them
            short = d["short"][0] if d["short"] else best if best and best["loaded_km"] < cap else None
            unit, per = _units()
            said = []

            def about(r, mean):
                return (f"{r['from_city']} → {r['to_city']}, {r['cargo']}. About {money_txt(r['profit'])} "
                        f"({money_txt(r['per_km'] * per, 2)}/{unit}, {round((r['per_km'] / mean - 1) * 100)}% above ")

            def empty(r):
                return f"{'~' if r.get('rough') else ''}{round(r['empty_km'] / per):,} {unit} empty."

            def great(r, mean):
                return r and mean and mean > 0 and r["profit"] > 0 and r["per_km"] >= mean * GREAT
            if any_load and great(best, avg):
                said.append((f"Great load in your save: {about(best, avg)}your average), {empty(best)}", "/next-load"))
            if short_load and great(short, short_avg) and not (said and short["key"] == best["key"]):
                said.append((f"Great short load in your save: {about(short, short_avg)}your average{' short load' if own else ''}), {empty(short)}",
                             "/short-loads"))
            for text, link in said:
                db.notify(uid, text, link, "success")
                log.info("great load: %s", text)
            return "\n".join(t for t, _l in said) or None
    except Exception:  # noqa: BLE001  # the telemetry loop must keep going
        log.exception("great-load alert failed")
        return None
