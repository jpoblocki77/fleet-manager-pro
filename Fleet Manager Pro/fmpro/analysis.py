"""Insights add-ons: cargo damage and fines, fuel economy per truck and by load weight, empty miles, pay trends, and
what each truck costs over time (with "losing money" and "repairs rising" flags)."""
import time

from . import db
from . import units

DAY = 86400
DAMAGED = 0.005                    # 0.5% cargo damage or more counts as a damaged load
KM = "COALESCE(NULLIF(j.driven_km, 0), j.planned_km, 0)"
WHEN = "COALESCE(j.finished_at, j.started_at)"
L100_TO_MPG = units.L100_MPG
# Driving with no load, per truck per day (recorded by the tracker since 2.1.0: kilometres and the fuel it burned)
SCHEMA = """
CREATE TABLE IF NOT EXISTS empty_driving (
    user_id INTEGER NOT NULL, truck_id INTEGER NOT NULL, day TEXT NOT NULL, km REAL DEFAULT 0, litres REAL DEFAULT 0,
    PRIMARY KEY (user_id, truck_id, day));
"""
# load weight bands, kg (upper bound excluded); "Empty" comes from empty_driving
WEIGHT_BANDS = [("Light", 0, 10000), ("Medium", 10000, 18000), ("Heavy", 18000, 25000), ("Very heavy", 25000, 35000),
                ("Heavy haul", 35000, None)]
MAX_GAP_KM = 4000                  # an odometer gap bigger than this between two loads isn't one empty drive
MARKETS = {"cargo_market": "Cargo market", "freight_market": "Freight market", "quick_job": "Quick jobs",
           "external_contracts": "External contracts", "external_market": "External market", "other": "Other"}


def init():
    db.conn().executescript(SCHEMA)


def record_empty(user_id, truck_id, km, litres, now=None):
    """Add driving with no load to today's row (the tracker calls this every half minute or so)."""
    if not truck_id or km <= 0:
        return
    day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    db.ex("""INSERT INTO empty_driving(user_id, truck_id, day, km, litres) VALUES (?,?,?,?,?)
             ON CONFLICT(user_id, truck_id, day) DO UPDATE SET km=km+excluded.km, litres=litres+excluded.litres""",
          (user_id, truck_id, day, round(km, 3), round(max(0.0, litres), 3)))


def _g(column="j.game"):
    """ATS only / ETS2 only in the top bar: a fixed SQL fragment keeping just that game's rows ("" for Both, or
    outside a request). The value is one of two known words, never user text."""
    try:
        from .auth import game_scope
        g = game_scope()
    except RuntimeError:                     # no request (background work): every game
        g = None
    return f" AND {column}='{g}'" if g in ("ats", "ets2") else ""


def _day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "0000-00-00"


def _market_name(m):
    return MARKETS.get(m, (m or "other").replace("_", " ").capitalize())


def _fuel_price(since=0):
    """What a litre of diesel has cost the company (fill-ups, else the fuel booked on loads)."""
    r = db.one("SELECT SUM(cost) c, SUM(litres) l FROM fuel_fills WHERE kind='fuel' AND t >= ? AND litres > 0", (since,))
    if r and r["l"]:
        return r["c"] / r["l"]
    r = db.one(f"SELECT SUM(j.fuel_cost) c, SUM(j.fuel_used) l FROM jobs j WHERE j.fuel_used > 0 AND j.fuel_cost > 0 AND {WHEN} >= ?{_g()}",  # nosec B608
               (since,))
    return (r["c"] / r["l"]) if r and r["l"] else None


def fuel_by_weight(since=0):
    """Fuel economy grouped by load weight, from empty up to heavy haul: what heavy loads really cost in fuel.
    Loaded bands come from delivered loads; Empty from the tracker's record of driving with no load."""
    rows = db.q(f"""SELECT j.cargo_mass mass, j.fuel_used litres, j.driven_km km, j.fuel_cost cost FROM jobs j
                    WHERE j.status='delivered' AND {WHEN} >= ?{_g()} AND j.fuel_used > 0 AND j.driven_km > 20""", (since,))  # nosec B608
    bands = [{"name": n, "lo": lo, "hi": hi, "loads": 0, "litres": 0.0, "km": 0.0, "cost": 0.0, "mass": 0.0, "empty": False}
             for n, lo, hi in WEIGHT_BANDS]
    for r in rows:
        if not 5 < r["litres"] / r["km"] * 100 < 200:            # nonsense from a broken load
            continue
        m = r["mass"] or 0
        b = next((b for b in bands if m >= b["lo"] and (b["hi"] is None or m < b["hi"])), None)
        if b is None:
            continue
        b["loads"] += 1
        b["litres"] += r["litres"]
        b["km"] += r["km"]
        b["cost"] += r["cost"] or 0
        b["mass"] += m
    e = db.one("SELECT SUM(km) km, SUM(litres) litres, COUNT(DISTINCT day) days FROM empty_driving WHERE day >= ? AND litres > 0",
               (_day(since),))
    empty = None
    if e and (e["km"] or 0) >= 20 and 3 < e["litres"] / e["km"] * 100 < 200:
        empty = {"name": "Empty", "lo": 0, "hi": 0, "loads": 0, "days": e["days"], "litres": e["litres"], "km": e["km"],
                 "cost": 0.0, "mass": 0.0, "empty": True}
    price = _fuel_price(since)
    out = ([empty] if empty else []) + [b for b in bands if b["loads"]]
    for b in out:
        b["l100"] = b["litres"] / b["km"] * 100
        b["mpg"] = L100_TO_MPG / b["l100"]
        b["avg_mass"] = b["mass"] / b["loads"] if b["loads"] else 0
        if not b["cost"]:
            b["cost"] = b["litres"] * price if price else 0
        b["cost_per_km"] = b["cost"] / b["km"] if b["km"] else None
    base = out[0]["l100"] if out else None
    for b in out:
        b["vs_base"] = (b["l100"] / base - 1) * 100 if base else None
    return {"bands": out, "base": out[0]["name"] if out else "", "has_empty": bool(empty), "price": price}


def _legs(since=0):
    """Empty drives: the odometer gap between one load's drop-off and the next load's pickup, same truck."""
    rows = db.q(f"""SELECT j.id, j.truck_id, j.odo_start, j.odo_end, j.status, j.source_city, j.destination_city, j.started_at
                   FROM jobs j WHERE j.truck_id IS NOT NULL AND j.odo_start IS NOT NULL{_g()}
                   AND j.status IN ('delivered','pending_review','cancelled','abandoned') AND j.started_at >= ?
                   ORDER BY j.truck_id, j.started_at""", (since - 60 * DAY if since else 0,))  # nosec B608  # _g() is a fixed fragment
    legs, prev = [], None
    for r in rows:
        if prev and prev["truck_id"] == r["truck_id"] and prev["odo_end"] is not None and r["started_at"] >= since:
            gap = r["odo_start"] - prev["odo_end"]
            if 0 <= gap <= MAX_GAP_KM:
                legs.append({"truck_id": r["truck_id"], "km": gap, "after": prev["id"], "next": r["id"],
                             "from": prev["destination_city"] if prev["status"] in ("delivered", "pending_review") else "",
                             "to": r["source_city"], "t": r["started_at"]})
        prev = r
    return legs


def empty_miles(since=0):
    """How far trucks drive with no cargo between loads, what that costs in fuel and repairs, and which drop-offs
    leave a truck far from its next load."""
    legs = _legs(since)
    loaded = {r["truck_id"]: r for r in db.q(
        f"""SELECT j.truck_id, COUNT(*) loads, SUM({KM}) km, SUM(j.fuel_used) litres,
            SUM(CASE WHEN j.fuel_used > 0 THEN j.driven_km END) fkm
            FROM jobs j WHERE j.status='delivered' AND j.truck_id IS NOT NULL AND {WHEN} >= ?{_g()} GROUP BY j.truck_id""", (since,))}  # nosec B608
    measured = {r["truck_id"]: r for r in db.q(
        "SELECT truck_id, SUM(km) km, SUM(litres) litres FROM empty_driving WHERE day >= ? GROUP BY truck_id", (_day(since),))}
    upkeep = {r["truck_id"]: r["c"] or 0 for r in db.q(
        "SELECT truck_id, SUM(cost) c FROM maintenance WHERE truck_id IS NOT NULL AND created_at >= ? GROUP BY truck_id", (since,))}
    m_l = sum((r["litres"] or 0) for r in measured.values())
    m_km = sum((r["km"] or 0) for r in measured.values())
    fleet_empty = m_l / m_km if m_km >= 20 and m_l > 0 else None
    price = _fuel_price(since) or 0
    names = {t["id"]: t for t in db.q("SELECT id, brand, model, plate FROM trucks")}
    per = {}
    for g in legs:
        per.setdefault(g["truck_id"], []).append(g)
    trucks = []
    for tid in set(per) | set(loaded):
        lg = per.get(tid, [])
        ekm = sum(g["km"] for g in lg)
        ld = loaded.get(tid)
        lkm = (ld["km"] or 0) if ld else 0
        if not ekm and not lkm:
            continue
        me = measured.get(tid)
        if me and (me["km"] or 0) >= 20 and me["litres"]:
            lpk, how = me["litres"] / me["km"], "measured"
        elif fleet_empty:
            lpk, how = fleet_empty, "fleet's empty average"
        elif ld and ld["fkm"] and ld["litres"]:
            lpk, how = ld["litres"] / ld["fkm"], "its loaded average"
        else:
            lpk, how = None, ""
        fuel = ekm * lpk * price if lpk and price else 0
        rate = upkeep.get(tid, 0) / (ekm + lkm) if ekm + lkm else 0     # repairs & services per km driven
        t = names.get(tid) or {"brand": "Truck", "model": f"#{tid}", "plate": ""}
        trucks.append({"id": tid, "brand": t["brand"], "model": t["model"], "plate": t["plate"], "legs": len(lg),
                       "empty_km": ekm, "loaded_km": lkm, "share": ekm / (ekm + lkm) * 100 if ekm + lkm else 0,
                       "fuel": fuel, "repairs": ekm * rate, "how": how})
    trucks.sort(key=lambda r: (-(r["fuel"] + r["repairs"]), -r["empty_km"]))
    tot_e = sum(t["empty_km"] for t in trucks)
    tot_l = sum(t["loaded_km"] for t in trucks)
    by_city = {}
    for g in legs:
        if g["from"]:
            by_city.setdefault(g["from"], []).append(g["km"])
    stranded = sorted(({"city": c, "n": len(v), "avg": sum(v) / len(v), "max": max(v)} for c, v in by_city.items()),
                      key=lambda r: -r["avg"])[:8]
    return {"trucks": [t for t in trucks if t["empty_km"]], "empty_km": tot_e, "loaded_km": tot_l,
            "share": tot_e / (tot_e + tot_l) * 100 if tot_e + tot_l else 0,
            "fuel": sum(t["fuel"] for t in trucks), "repairs": sum(t["repairs"] for t in trucks), "legs": len(legs),
            "avg_leg": tot_e / len(legs) if legs else 0, "stranded": stranded}


def _rate(r):
    return (r["revenue"] or 0) / r["km"] if r and r["km"] else None


def _change(new, old):
    return (new / old - 1) * 100 if new is not None and old else None


def _window(a, b, group=""):
    """Delivered loads between a and b: count, revenue and km, overall or grouped by a fixed column expression."""
    sel = f"{group} g, " if group else ""
    grp = "GROUP BY g" if group else ""
    return db.q(f"""SELECT {sel}COUNT(*) loads, SUM(j.revenue) revenue, SUM({KM}) km FROM jobs j
                    WHERE j.status='delivered' AND {WHEN} >= ?{_g()} AND {WHEN} < ? AND {KM} > 0 {grp}""", (a, b))  # nosec B608  # fixed fragments


def pay_trends(months=12, now=None):
    """Pay per km over the months, by job market and by cargo: are jobs paying better or worse, and which market
    to work. Rates are per km here; the page shows them per mile or per km."""
    now = now or time.time()
    keys = _month_starts(months, now)
    start = keys[0][1]
    mk_sql = "COALESCE(NULLIF(j.market,''), 'other')"
    rows = db.q(f"""SELECT strftime('%Y-%m', {WHEN}, 'unixepoch', 'localtime') m, {mk_sql} market,
                    COUNT(*) loads, SUM(j.revenue) revenue, SUM({KM}) km FROM jobs j
                    WHERE j.status='delivered' AND {WHEN} >= ?{_g()} AND {KM} > 0 GROUP BY m, market""", (start,))  # nosec B608
    cells, totals, weight = {}, {}, {}
    for r in rows:
        cells[(r["market"], r["m"])] = r
        weight[r["market"]] = weight.get(r["market"], 0) + (r["km"] or 0)
        t = totals.setdefault(r["m"], {"loads": 0, "revenue": 0, "km": 0})
        for k in ("loads", "revenue", "km"):
            t[k] += r[k] or 0
    series = []
    for mk in sorted(weight, key=lambda m: -weight[m]):
        series.append({"market": mk, "name": _market_name(mk),
                       "points": [{"m": key, "rate": _rate(cells.get((mk, key))),
                                   "loads": cells[(mk, key)]["loads"] if (mk, key) in cells else 0} for key, _ts in keys]})
    overall = [{"m": key, "label": time.strftime("%b %y", time.strptime(key, "%Y-%m")), "rate": _rate(totals.get(key)),
                "loads": totals[key]["loads"] if key in totals else 0} for key, _ts in keys]
    recent, before = (now - 90 * DAY, now + 1), (now - 180 * DAY, now - 90 * DAY)
    tot_new, tot_old = _rate(_window(*recent)[0]), _rate(_window(*before)[0])
    m_old = {r["g"]: r for r in _window(*before, group=mk_sql)}
    markets = [{"market": r["g"], "name": _market_name(r["g"]), "loads": r["loads"], "rate": _rate(r),
                "change": _change(_rate(r), _rate(m_old.get(r["g"])))} for r in _window(*recent, group=mk_sql)]
    markets.sort(key=lambda r: -(r["rate"] or 0))
    c_old = {r["g"]: r for r in _window(*before, group="j.cargo") if r["g"]}
    cargo = [{"cargo": r["g"], "loads": r["loads"], "rate": _rate(r), "before": _rate(c_old.get(r["g"])),
              "change": _change(_rate(r), _rate(c_old.get(r["g"])))}
             for r in _window(*recent, group="j.cargo") if r["g"] and r["loads"] >= 2]
    cargo.sort(key=lambda r: -(r["rate"] or 0))
    best = next((r for r in markets if r["loads"] >= 3), markets[0] if markets else None)
    return {"months": overall, "series": series, "markets": markets, "cargo_best": cargo[:6],
            "cargo_worst": cargo[6:][::-1][:6],
            "rate_now": tot_new, "rate_before": tot_old, "change": _change(tot_new, tot_old), "best": best}


def damage_and_fines(since=0):
    """Where cargo damage and fines come from: by cargo, by driver and by offence."""
    cargo = db.q(f"""SELECT j.cargo name, COUNT(*) loads, SUM(CASE WHEN j.cargo_damage >= ? THEN 1 ELSE 0 END) damaged,
                     AVG(j.cargo_damage) avg_damage, COALESCE(SUM(CASE WHEN j.deduction_reason='cargo damage' THEN j.deduction END),0) lost
                     FROM jobs j WHERE j.status='delivered' AND {WHEN} >= ?{_g()} AND j.cargo!='' GROUP BY j.cargo
                     HAVING damaged > 0 ORDER BY lost DESC, damaged DESC LIMIT 8""", (DAMAGED, since))  # nosec B608  # fixed SQL fragments
    drivers = db.q(f"""SELECT u.id, u.display_name name, COUNT(*) loads,
                       SUM(CASE WHEN j.cargo_damage >= ? THEN 1 ELSE 0 END) damaged, AVG(j.cargo_damage) avg_damage,
                       COALESCE(SUM(j.fines),0) fines, COALESCE(SUM(CASE WHEN j.fines > 0 THEN 1 ELSE 0 END),0) fined_loads
                       FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered' AND {WHEN} >= ?{_g()}
                       GROUP BY u.id HAVING damaged > 0 OR fines > 0 ORDER BY fines + damaged DESC LIMIT 10""",  # nosec B608
                     (DAMAGED, since))
    offences = db.q("""SELECT e.detail name, COUNT(*) n, COALESCE(SUM(e.amount),0) total FROM job_events e
                       WHERE e.kind='fine' AND e.created_at >= ? GROUP BY e.detail ORDER BY total DESC LIMIT 8""", (since,))
    tot = db.one(f"""SELECT COUNT(*) loads, SUM(CASE WHEN j.cargo_damage >= ? THEN 1 ELSE 0 END) damaged,
                     COALESCE(SUM(CASE WHEN j.deduction_reason='cargo damage' THEN j.deduction END),0) lost,
                     COALESCE(SUM(j.fines),0) fines FROM jobs j WHERE j.status='delivered' AND {WHEN} >= ?{_g()}""",  # nosec B608
                 (DAMAGED, since))
    return {"cargo": cargo, "drivers": drivers, "offences": offences, "total": dict(tot) if tot else {}}


def fuel_economy(since=0):
    """Litres per 100 km (and US mpg) per truck, best first, from delivered loads with fuel and distance."""
    rows = db.q(f"""SELECT t.id, t.brand, t.model, t.plate, COUNT(*) loads, SUM(j.fuel_used) litres, SUM(j.driven_km) km,
                    SUM(j.fuel_cost) cost, AVG(j.cargo_mass) mass FROM jobs j JOIN trucks t ON t.id=j.truck_id
                    WHERE j.status='delivered' AND {WHEN} >= ?{_g()} AND j.fuel_used > 0 AND j.driven_km > 20
                    GROUP BY t.id HAVING SUM(j.driven_km) > 50""", (since,))  # nosec B608
    out = []
    for r in rows:
        l100 = r["litres"] / r["km"] * 100
        if not 5 < l100 < 200:                    # nonsense from a broken load
            continue
        out.append(dict(r, l100=l100, mpg=units.mpg(l100), cost_per_km=(r["cost"] or 0) / r["km"]))
    out.sort(key=lambda r: r["l100"])
    fleet = (sum(r["litres"] for r in out) / sum(r["km"] for r in out) * 100) if out else None
    return {"trucks": out, "fleet_l100": fleet}


def _month_starts(n, now=None):
    t = time.localtime(now or time.time())
    y, m = t.tm_year, t.tm_mon
    out = []
    for i in range(n - 1, -1, -1):
        yy, mm = y, m - i
        while mm <= 0:
            mm += 12
            yy -= 1
        out.append((f"{yy:04d}-{mm:02d}", time.mktime((yy, mm, 1, 0, 0, 0, 0, 0, -1))))
    return out


def truck_costs(months=6, now=None):
    """Per truck, month by month: profit from loads, upkeep (repairs, services, tyres...), and the net. Flags:
    losing money (the last 90 days' net below zero) and repairs rising (the last 30 days' upkeep well above the
    monthly average before it)."""
    now = now or time.time()
    keys = _month_starts(months, now)
    start = keys[0][1]
    trucks = db.q(f"SELECT id, brand, model, plate FROM trucks WHERE status='active'{_g('game')} ORDER BY brand, model")  # nosec B608
    prof = {}
    for r in db.q(f"""SELECT j.truck_id t, strftime('%Y-%m', {WHEN}, 'unixepoch', 'localtime') m, SUM(j.profit) p, COUNT(*) n
                      FROM jobs j WHERE j.status='delivered' AND j.truck_id IS NOT NULL AND {WHEN} >= ?{_g()}
                      GROUP BY t, m""", (start,)):  # nosec B608
        prof[(r["t"], r["m"])] = (r["p"] or 0, r["n"])
    upkeep = {}
    for r in db.q("""SELECT truck_id t, strftime('%Y-%m', created_at, 'unixepoch', 'localtime') m, SUM(cost) c FROM maintenance
                     WHERE truck_id IS NOT NULL AND created_at >= ? GROUP BY t, m""", (start,)):
        upkeep[(r["t"], r["m"])] = r["c"] or 0
    out = []
    for t in trucks:
        series = []
        for key, _ts in keys:
            p, n = prof.get((t["id"], key), (0, 0))
            u = upkeep.get((t["id"], key), 0)
            series.append({"m": key, "label": time.strftime("%b", time.strptime(key, "%Y-%m")), "profit": round(p, 2),
                           "upkeep": round(u, 2), "net": round(p - u, 2), "loads": n})
        if not any(s["loads"] or s["upkeep"] for s in series):
            continue
        p90 = db.val(f"SELECT COALESCE(SUM(j.profit),0) FROM jobs j WHERE j.truck_id=? AND j.status='delivered' AND {WHEN} >= ?{_g()}",  # nosec B608
                     (t["id"], now - 90 * DAY), 0)
        u90 = db.val("SELECT COALESCE(SUM(cost),0) FROM maintenance WHERE truck_id=? AND created_at >= ?", (t["id"], now - 90 * DAY), 0)
        u30 = db.val("SELECT COALESCE(SUM(cost),0) FROM maintenance WHERE truck_id=? AND created_at >= ?", (t["id"], now - 30 * DAY), 0)
        before = db.val("SELECT COALESCE(SUM(cost),0) FROM maintenance WHERE truck_id=? AND created_at >= ? AND created_at < ?",
                        (t["id"], now - 120 * DAY, now - 30 * DAY), 0) / 3
        flags = []
        if p90 - u90 < 0:
            flags.append("losing money")
        if u30 > 200 and u30 > before * 1.5:
            flags.append("repairs rising")
        out.append(dict(t, series=series, net90=round(p90 - u90, 2), upkeep30=round(u30, 2), upkeep_avg=round(before, 2),
                        flags=flags, total=round(sum(s["net"] for s in series), 2)))
    out.sort(key=lambda r: (not r["flags"], r["total"]))
    return out
