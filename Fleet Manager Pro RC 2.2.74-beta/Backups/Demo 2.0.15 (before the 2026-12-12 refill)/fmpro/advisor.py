"""Job advisor for the Live Cockpit: what the load in the truck will most likely earn the company, whether it gets
there in time, whether the fuel lasts, and where diesel is cheapest on the way.

Everything is worked out from the live telemetry and the company's own history, the same way a delivered load is
settled (economy.settle_job): offer - driver pay - fuel - tolls - fines (- what cargo damage takes off the pay).
"""
import math

from . import db, fuel_prices
from .savegame import MAP_SCALE

DEFAULT_L_PER_KM = 0.40          # a loaded semi, when the truck hasn't told us and there's no history yet
MARGIN = 1.15                    # fuel: keep 15% in hand


def _l_per_km(v, uid, truck_id):
    """(litres per km, where that came from)."""
    live = v.get("fuel_avg_consumption") or 0
    if 0.05 < live < 2:
        return live, "truck computer"
    r = db.one("SELECT SUM(fuel_used) l, SUM(driven_km) km FROM (SELECT fuel_used, driven_km FROM jobs WHERE status='delivered' "
               "AND fuel_used>0 AND driven_km>20 AND (truck_id=? OR (? IS NULL AND user_id=?)) ORDER BY id DESC LIMIT 20)",
               (truck_id, truck_id, uid))
    if r and r["km"] and 0.05 < (r["l"] or 0) / r["km"] < 2:
        return r["l"] / r["km"], "this truck's last loads" if truck_id else "your last loads"
    return DEFAULT_L_PER_KM, "typical truck"


def _toll_per_km():
    r = db.one("SELECT SUM(tolls) t, SUM(COALESCE(NULLIF(driven_km,0), planned_km)) km FROM (SELECT tolls, driven_km, planned_km "
               "FROM jobs WHERE status='delivered' ORDER BY id DESC LIMIT 200)")
    return (r["t"] or 0) / r["km"] if r and r["km"] else 0.0


def _cities(game):
    """[(folded name, display name, x, z, state)] for the bundled map."""
    _prices, states, cities = fuel_prices._data()
    out = []
    for n, x, z in cities.get(game, []):
        st = states.get(game, {}).get(n)
        if st:
            out.append((n, n.title(), x, z, st))
    return out


def cheapest_stops(game, x, z, destination, n=3):
    """The cheapest states/countries for diesel between the truck and the destination city (a corridor around the
    straight line): [{"place", "city", "price", "km_away"}], cheapest first."""
    prices = fuel_prices._data()[0].get(game, {})
    if not prices or not (math.isfinite(x) and math.isfinite(z)):
        return []
    cs = _cities(game)
    dest = fuel_prices._fold(destination or "")
    d = next(((cx, cz) for name, _dn, cx, cz, _s in cs if name == dest), None)
    scale = MAP_SCALE.get(game, 20.0) / 1000            # game metres -> real km
    best = {}
    for _name, disp, cx, cz, st in cs:
        price = prices.get(st)
        if not price:
            continue
        here = math.hypot(cx - x, cz - z)
        if d:
            direct = math.hypot(d[0] - x, d[1] - z)
            if here + math.hypot(d[0] - cx, d[1] - cz) > direct * 1.15 + 3000:      # off the way (a ~60 km corridor)
                continue
        elif here > 40000:
            continue
        if st not in best or here < best[st]["_d"]:
            best[st] = {"place": st, "city": disp, "price": price, "km_away": round(here * scale), "_d": here}
    out = sorted(best.values(), key=lambda s: (s["price"], s["_d"]))[:n]
    for s in out:
        s.pop("_d")
    return out


def advise(uid, v, job=None):
    """The advice for a driver on a job, or None when there's no job."""
    if not v.get("on_job"):
        return None
    job = job or {}
    game = v.get("game") or "ats"
    truck_id = db.val("SELECT truck_id FROM jobs WHERE id=?", (job["id"],)) if job.get("id") else None
    income = v.get("job_income") or job.get("income") or 0
    planned = v.get("planned_distance_km") or job.get("planned_km") or 0
    driven = job.get("driven_km") or 0
    left = v.get("navigation_km") or max(0.0, planned - driven)
    total = max(planned, driven + left)

    lpk, lpk_src = _l_per_km(v, uid, truck_id)
    price, place, _src = fuel_prices.diesel(game, v.get("x", 0), v.get("z", 0))
    rate = db.val("SELECT pay_per_km FROM users WHERE id=?", (uid,))
    rate = db.setting_f("driver_pay_per_km", 0.4) if rate is None else rate
    pay = total * rate + income * db.setting_f("driver_commission_pct", 0) / 100
    fuel = total * lpk * price
    tolls = (job.get("tolls") or 0) + left * _toll_per_km()
    fines = job.get("fines") or 0
    damage = income * min(1.0, max(0.0, v.get("cargo_damage") or 0))     # the game takes damage off the pay
    bonus = db.val("SELECT bonus FROM contracts WHERE id=?", (job["contract_id"],), 0) if job.get("contract_id") else 0
    profit = income + (bonus or 0) - pay - fuel - tolls - fines - damage

    # in time? both clocks in game minutes
    deadline = v.get("delivery_eta_min") if v.get("job_delivery_time_abs") else None
    drive_min = (v.get("navigation_time") or 0) / 60
    if deadline is None:
        on_time = {"state": "none", "text": "No deadline on this load."}
    else:
        spare = deadline - drive_min
        state = "late" if spare < 0 else ("tight" if spare < 60 else "ok")
        text = {"late": f"About {abs(spare) / 60:.1f} h late at this pace.",
                "tight": f"Only {spare:.0f} min to spare: no long stops.",
                "ok": f"{spare / 60:.1f} h to spare."}[state]
        on_time = {"state": state, "text": text, "spare_min": round(spare)}

    # fuel to the destination
    have = v.get("fuel") or 0
    rng = v.get("fuel_range") or (have / lpk if lpk else 0)
    need = left * lpk
    fstate = "none" if left < 1 else ("ok" if rng >= left * MARGIN else ("tight" if rng >= left else "short"))
    stops = cheapest_stops(game, v.get("x", 0), v.get("z", 0), v.get("destination_city", ""))
    saving = None
    if stops and stops[0]["price"] < price - 0.005:
        saving = round(max(0.0, (v.get("fuel_capacity") or need) - have) * (price - stops[0]["price"]), 2)

    lane = db.one("SELECT COUNT(*) n, AVG(profit) p FROM jobs WHERE status='delivered' AND source_city=? AND destination_city=?",
                  (v.get("source_city", ""), v.get("destination_city", "")))
    verdict = "good" if profit > 0 and (not total or profit / max(total, 1) > 0.3) else ("ok" if profit > 0 else "loss")
    return {"profit": round(profit, 2), "verdict": verdict, "per_km": round(profit / total, 2) if total else None,
            "parts": {"offer": round(income, 2), "bonus": round(bonus or 0, 2), "pay": round(pay, 2), "fuel": round(fuel, 2),
                      "tolls": round(tolls, 2), "fines": round(fines, 2), "damage": round(damage, 2)},
            "fuel_l_per_km": round(lpk, 3), "fuel_src": lpk_src, "fuel_price": round(price, 3), "place": place,
            "on_time": on_time, "fuel": {"state": fstate, "need_l": round(need, 1), "short_l": round(max(0.0, need - have), 1),
                                         "range_km": round(rng), "left_km": round(left, 1)},
            "stops": stops, "full_tank_saving": saving,
            "lane": {"loads": lane["n"], "avg_profit": round(lane["p"], 2)} if lane and lane["n"] else None}
