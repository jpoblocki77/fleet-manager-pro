"""Dispatch Board: will a contract likely be delivered after its deadline?

A contract's deadline is real time, so the forecast uses how long the company's drivers really take per km
(the real driving seconds of their delivered loads), the assigned driver's own pace when they have enough history.
The distance is what's left of the linked job when it's under way, else the road distance between the two cities
(from the save's job offers), else the planned km of earlier loads on the same route."""
import time

from . import db

HISTORY = 180 * 86400     # deliveries looked at for the pace
MIN_KM = 300              # a driver's own pace is used once they've driven this many km of delivered loads
STOPS = 1.15              # breaks, fuel stops, loading and unloading on top of the driving
TIGHT = 0.8               # "tight" when the drive needs more than this share of the time left


def _pace(game, uid=None):
    """Real seconds per km of delivered loads in this game (one driver's when uid is given), or None."""
    sql = ("SELECT SUM(driving_s) s, SUM(COALESCE(NULLIF(driven_km, 0), planned_km, 0)) k FROM jobs "
           "WHERE status='delivered' AND game=? AND driving_s > 0 AND COALESCE(finished_at, started_at) >= ?")
    args = [game, time.time() - HISTORY]
    if uid:
        sql += " AND user_id=?"
        args.append(uid)
    r = db.one(sql, tuple(args))
    if not r or not r["k"] or not r["s"] or (uid and r["k"] < MIN_KM):
        return None
    return r["s"] / r["k"]


def _km(c):
    """(km still to drive, "left"/"route"/"history") or (None, None)."""
    if c.get("job_id"):
        j = db.one("SELECT status, planned_km, driven_km FROM jobs WHERE id=?", (c["job_id"],))
        if j and j["status"] == "in_progress" and j["planned_km"]:
            return max(0.0, j["planned_km"] - (j["driven_km"] or 0)), "left"
    src, dst = (c.get("source_city") or "").strip(), (c.get("destination_city") or "").strip()
    if not src or not dst:
        return None, None
    try:
        from . import nextload
        km = nextload.road_km(c.get("game") or "ats", src, dst)
    except Exception:  # noqa: BLE001  # no save to read: fall back to history
        km = None
    if km:
        return km, "route"
    km = db.val("SELECT AVG(planned_km) FROM jobs WHERE game=? AND planned_km > 0 "
                "AND LOWER(source_city)=LOWER(?) AND LOWER(destination_city)=LOWER(?)",
                (c.get("game") or "ats", src, dst))
    return (km, "history") if km else (None, None)


def mark(rows, now=None):
    """Set c["late_risk"] on each open/assigned contract with a deadline still ahead:
    {state: late/tight/ok, need_h, left_h, km, basis} or None when it can't be told."""
    now = now or time.time()
    paces = {}
    for c in rows:
        c["late_risk"] = None
        if c.get("status") not in ("open", "assigned") or not c.get("deadline") or c["deadline"] <= now:
            continue
        km, basis = _km(c)
        if not km:
            continue
        game, uid = c.get("game") or "ats", c.get("assigned_user_id")
        for key in ((game, None), (game, uid)):
            if key not in paces:
                paces[key] = _pace(*key) if key[1] else _pace(game)
        spk = paces[(game, uid)] or paces[(game, None)]
        if not spk:
            continue
        need_h = km * spk * STOPS / 3600
        left_h = (c["deadline"] - now) / 3600
        state = "late" if need_h > left_h else "tight" if need_h > left_h * TIGHT else "ok"
        c["late_risk"] = {"state": state, "need_h": round(need_h, 1), "left_h": round(left_h, 1),
                          "km": round(km), "basis": basis}
