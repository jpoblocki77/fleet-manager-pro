"""Break-even rate: what a load has to pay per km (or mile) before the company makes anything on it.

Two parts:
  * fixed costs a week, spread over the distance the company usually drives in a week (the last four weeks): loan
    instalments, truck and trailer lease payments, garage upkeep, truck insurance and office upgrades. Truck leases,
    garages and insurance belong to one game; loans, trailer leases and the office are split by each game's share of
    the distance driven;
  * costs for every km driven: fuel, wear and repairs, driver pay (the same figures the Next Load page uses) and tolls.

A load that pays less than break-even x its distance (the empty drive included) loses the company money, even when
the Next Load estimate says it makes a profit: that estimate leaves the fixed costs out.
"""
import time

from . import db

DAY = 86400
WEEK = 7 * DAY
HISTORY_DAYS = 28
KM = "COALESCE(NULLIF(driven_km, 0), planned_km, 0)"
_cache = {}
CACHE_S = 60                       # the overlay asks every second or two: work it out once a minute


def _km_week(now):
    """{game: km driven a week} over the last four weeks (less when the company is newer)."""
    first = db.val("SELECT MIN(COALESCE(finished_at, started_at)) FROM jobs WHERE status='delivered'", (), None)
    if not first:
        return {}, 0.0
    days = max(7.0, min(float(HISTORY_DAYS), (now - first) / DAY))
    rows = db.q(f"SELECT COALESCE(NULLIF(game, ''), 'ats') g, SUM({KM}) km FROM jobs WHERE status='delivered' "  # nosec B608  # fixed text
                "AND COALESCE(finished_at, started_at)>=? GROUP BY 1", (now - days * DAY,))
    return {r["g"]: (r["km"] or 0.0) * 7.0 / days for r in rows}, days


def _sum(sql, args=()):
    try:
        return float(db.val(sql, args, 0.0) or 0.0)
    except Exception:                                   # noqa: BLE001  # table not made yet
        return 0.0


def fixed_week(game, share=1.0):
    """{name: weekly amount} of the fixed costs that game carries."""
    from . import insurance, upgrades
    g = game if game in ("ats", "ets2") else "ats"
    out = {
        "Loan instalments": _sum("SELECT SUM(installment) FROM loans WHERE status='active'") * share,
        "Truck leases": _sum("SELECT SUM(l.payment) FROM leases l JOIN trucks t ON t.id=l.truck_id WHERE l.status='active' "
                             "AND COALESCE(NULLIF(t.game, ''), 'ats')=?", (g,)),
        "Trailer leases": _sum("SELECT SUM(payment) FROM trailer_leases WHERE status='active'") * share,
        "Garage upkeep": _sum("SELECT SUM(upkeep_per_week) FROM garages WHERE COALESCE(NULLIF(game, ''), 'ats')=?", (g,)),
        "Truck insurance": insurance.premium(g) * insurance.insured_trucks(g),
        "Office upgrades": upgrades.weekly_costs() * share,
    }
    return {k: round(v, 2) for k, v in out.items() if v >= 0.005}


def info(game, now=None, rates=None, uid=None):
    """{"game", "fixed" {name: weekly}, "fixed_week", "km_week", "fixed_km", "var" {name: per km}, "var_km",
    "per_km" (the break-even rate, or None with no distance driven yet), "per_unit", "unit"}."""
    from . import advisor, nextload, reports
    now = now or time.time()
    g = game if game in ("ats", "ets2") else "ats"
    weekly, _days = _km_week(now)
    total = sum(weekly.values())
    km = weekly.get(g, 0.0)
    share = km / total if total else (1.0 if g == "ats" else 0.0)
    fixed = fixed_week(g, share)
    fw = round(sum(fixed.values()), 2)
    r = rates or nextload.rates(g, now)
    pay = r["pay"]
    if uid is not None:
        p = db.val("SELECT pay_per_km FROM users WHERE id=?", (uid,))
        pay = db.setting_f("driver_pay_per_km", 0.4) if p is None else p
    var = {"Fuel": r["fuel"] or 0.0, "Wear and repairs": r["wear"] or 0.0, "Driver pay": pay or 0.0,
           "Tolls": advisor._toll_per_km()}
    vk = sum(var.values())
    fk = fw / km if km >= 1 else None
    per_km = (fk + vk) if fk is not None else (vk if not fw else None)
    unit, per = reports._units()
    return {"game": g, "fixed": fixed, "fixed_week": fw, "km_week": round(km, 1), "fixed_km": fk,
            "var": var, "var_km": vk, "per_km": per_km, "per_unit": per_km * per if per_km is not None else None,
            "unit": unit, "per": per}


def cached(game, uid=None, now=None):
    """info() worked out at most once a minute per game and driver (for the overlay)."""
    now = now or time.time()
    key = (db.DB_PATH, game, uid)
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_S:
        return hit[1]
    try:
        val = info(game, now, uid=uid)
    except Exception:                                   # noqa: BLE001  # the overlay keeps going without it
        val = None
    _cache[key] = (now, val)
    return val


def loses(be, pay, km):
    """True when a load paying `pay` for `km` (empty drive included) earns less than the break-even rate."""
    return bool(be and be.get("per_km") is not None and km and pay < be["per_km"] * km)
