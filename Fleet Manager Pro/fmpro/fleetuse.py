"""Truck utilisation: how many of the last 30 days each truck sat without a load, what those days cost the company,
and what to do about it.

A day counts as worked when the truck was on a load at any time that day. A truck's cost a day is its share of what
the company pays every week whether it drives or not: the lease payment, the truck insurance premium and its share of
its garage's upkeep. The suggestion: give a truck with no driver a driver; return a leased one; sell an owned one.
(There's no way to rent a company truck out to someone else.)
"""
import datetime as dt
import time

from . import db

DAY = 86400
WINDOW = 30
MIN_IDLE = 7                      # fewer idle days than this isn't worth a mention


def _day(t):
    return dt.date.fromtimestamp(t)


def idle(now=None, game=None):
    """[{"id", "name", "plate", "days" (in the window), "idle", "per_day", "cost", "leased", "lease_id", "driver",
    "action", "action_text", "link"}] for the active trucks idle at least MIN_IDLE days, most costly first."""
    from . import insurance
    now = now or time.time()
    since = now - WINDOW * DAY
    gsql, gargs = (" AND (t.game IS NULL OR t.game=?)", (game,)) if game else ("", ())
    trucks = db.q("SELECT t.id, t.brand, t.model, t.plate, t.game, t.created_at, t.assigned_user_id, t.garage_id, "
                  "COALESCE(t.leased, 0) leased, u.display_name driver FROM trucks t LEFT JOIN users u ON u.id=t.assigned_user_id "
                  "WHERE t.status='active' AND COALESCE(t.quick_job, 0)=0" + gsql, gargs)  # nosec B608  # fixed text
    if not trucks:
        return []
    leases = {r["truck_id"]: r for r in db.q("SELECT id, truck_id, payment FROM leases WHERE status='active'")}
    upkeep = {r["id"]: (r["upkeep_per_week"] or 0) / max(1, r["n"]) for r in db.q(
        "SELECT g.id, g.upkeep_per_week, (SELECT COUNT(*) FROM trucks WHERE garage_id=g.id AND status='active') n FROM garages g")}
    worked = {}
    for j in db.q("SELECT truck_id, started_at, COALESCE(finished_at, ?) f FROM jobs WHERE truck_id IS NOT NULL "
                  "AND status IN ('delivered', 'in_progress', 'cancelled', 'abandoned') AND COALESCE(finished_at, ?)>=?",
                  (now, now, since)):
        a, b = _day(max(j["started_at"] or since, since)), _day(min(j["f"] or now, now))
        d = a
        s = worked.setdefault(j["truck_id"], set())
        while d <= b:
            s.add(d)
            d += dt.timedelta(days=1)
    today = _day(now)
    out = []
    for t in trucks:
        start = max(since, t["created_at"] or since)
        first = _day(start)
        days = (today - first).days + 1
        if days < MIN_IDLE:
            continue
        busy = {d for d in worked.get(t["id"], ()) if first <= d <= today}
        n_idle = days - len(busy)
        if n_idle < MIN_IDLE:
            continue
        lease = leases.get(t["id"])
        week = (lease["payment"] if lease else 0.0) + insurance.premium((t["game"] or "ats")) + upkeep.get(t["garage_id"], 0.0)
        per_day = week / 7
        if not t["assigned_user_id"]:
            action, text, link = "assign", "Give it a driver", f"/fleet/truck/{t['id']}"
        elif t["leased"] or lease:
            action, text, link = "return", "Return the lease", f"/fleet/lease/{lease['id']}" if lease else f"/fleet/truck/{t['id']}"
        else:
            action, text, link = "sell", "Sell it", "/fleet"
        out.append({"id": t["id"], "name": f"{t['brand']} {t['model']}".strip(), "plate": t["plate"] or "", "days": days,
                    "idle": n_idle, "per_day": round(per_day, 2), "cost": round(per_day * n_idle, 2),
                    "leased": bool(t["leased"] or lease), "lease_id": lease["id"] if lease else None,
                    "driver": t["driver"] or "", "action": action, "action_text": text, "link": link})
    out.sort(key=lambda r: (-r["cost"], -r["idle"]))
    return out
