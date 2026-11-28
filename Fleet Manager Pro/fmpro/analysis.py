"""Insights add-ons: cargo damage and fines, fuel economy per truck, and what each truck costs over time (with
"losing money" and "repairs rising" flags)."""
import time

from . import db

DAY = 86400
DAMAGED = 0.005                    # 0.5% cargo damage or more counts as a damaged load
KM = "COALESCE(NULLIF(j.driven_km, 0), j.planned_km, 0)"
WHEN = "COALESCE(j.finished_at, j.started_at)"


def damage_and_fines(since=0):
    """Where cargo damage and fines come from: by cargo, by driver and by offence."""
    cargo = db.q(f"""SELECT j.cargo name, COUNT(*) loads, SUM(CASE WHEN j.cargo_damage >= ? THEN 1 ELSE 0 END) damaged,
                     AVG(j.cargo_damage) avg_damage, COALESCE(SUM(CASE WHEN j.deduction_reason='cargo damage' THEN j.deduction END),0) lost
                     FROM jobs j WHERE j.status='delivered' AND {WHEN} >= ? AND j.cargo!='' GROUP BY j.cargo
                     HAVING damaged > 0 ORDER BY lost DESC, damaged DESC LIMIT 8""", (DAMAGED, since))  # nosec B608  # fixed SQL fragments
    drivers = db.q(f"""SELECT u.id, u.display_name name, COUNT(*) loads,
                       SUM(CASE WHEN j.cargo_damage >= ? THEN 1 ELSE 0 END) damaged, AVG(j.cargo_damage) avg_damage,
                       COALESCE(SUM(j.fines),0) fines, COALESCE(SUM(CASE WHEN j.fines > 0 THEN 1 ELSE 0 END),0) fined_loads
                       FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered' AND {WHEN} >= ?
                       GROUP BY u.id HAVING damaged > 0 OR fines > 0 ORDER BY fines + damaged DESC LIMIT 10""",  # nosec B608
                     (DAMAGED, since))
    offences = db.q("""SELECT e.detail name, COUNT(*) n, COALESCE(SUM(e.amount),0) total FROM job_events e
                       WHERE e.kind='fine' AND e.created_at >= ? GROUP BY e.detail ORDER BY total DESC LIMIT 8""", (since,))
    tot = db.one(f"""SELECT COUNT(*) loads, SUM(CASE WHEN j.cargo_damage >= ? THEN 1 ELSE 0 END) damaged,
                     COALESCE(SUM(CASE WHEN j.deduction_reason='cargo damage' THEN j.deduction END),0) lost,
                     COALESCE(SUM(j.fines),0) fines FROM jobs j WHERE j.status='delivered' AND {WHEN} >= ?""",  # nosec B608
                 (DAMAGED, since))
    return {"cargo": cargo, "drivers": drivers, "offences": offences, "total": dict(tot) if tot else {}}


def fuel_economy(since=0):
    """Litres per 100 km (and US mpg) per truck, best first, from delivered loads with fuel and distance."""
    rows = db.q(f"""SELECT t.id, t.brand, t.model, t.plate, COUNT(*) loads, SUM(j.fuel_used) litres, SUM(j.driven_km) km,
                    SUM(j.fuel_cost) cost, AVG(j.cargo_mass) mass FROM jobs j JOIN trucks t ON t.id=j.truck_id
                    WHERE j.status='delivered' AND {WHEN} >= ? AND j.fuel_used > 0 AND j.driven_km > 20
                    GROUP BY t.id HAVING SUM(j.driven_km) > 50""", (since,))  # nosec B608
    out = []
    for r in rows:
        l100 = r["litres"] / r["km"] * 100
        if not 5 < l100 < 200:                    # nonsense from a broken load
            continue
        out.append(dict(r, l100=l100, mpg=235.215 / l100, cost_per_km=(r["cost"] or 0) / r["km"]))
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
    trucks = db.q("SELECT id, brand, model, plate FROM trucks WHERE status='active' ORDER BY brand, model")
    prof = {}
    for r in db.q(f"""SELECT j.truck_id t, strftime('%Y-%m', {WHEN}, 'unixepoch', 'localtime') m, SUM(j.profit) p, COUNT(*) n
                      FROM jobs j WHERE j.status='delivered' AND j.truck_id IS NOT NULL AND {WHEN} >= ?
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
        p90 = db.val(f"SELECT COALESCE(SUM(j.profit),0) FROM jobs j WHERE j.truck_id=? AND j.status='delivered' AND {WHEN} >= ?",  # nosec B608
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
