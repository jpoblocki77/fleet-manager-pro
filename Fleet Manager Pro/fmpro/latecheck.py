"""Dispatch Board: will a contract likely be delivered after its deadline?

A contract's deadline is game hours from the pickup (contracts.py), so the forecast is the game hours the drive takes at
the pace of the company's own loads, with the Hours of Service breaks and sleeps (companyrep.py).
The distance is what's left of the linked job when it's under way, else the road distance between the two cities
(from the save's job offers), else the planned km of earlier loads on the same route."""
from . import db

TIGHT = 0.8               # "tight" when the drive needs more than this share of the time left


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


def mark(rows):
    """Set c["late_risk"] on each open/assigned contract with time left (after contracts.mark_due()):
    {state: late/tight/ok, need_h, left_h, km, basis}, in game hours, or None when it can't be told."""
    from . import companyrep, compliance
    pace = {}
    for c in rows:
        c["late_risk"] = None
        if c.get("status") not in ("open", "assigned") or not c.get("left_h") or c["left_h"] <= 0:
            continue
        km, basis = _km(c)
        if not km:
            continue
        game = c.get("game") or "ats"
        if game not in pace:
            pace[game] = companyrep.speeds(game)[1], compliance.RULESETS[compliance.ruleset_for(game)]
        need_h = companyrep.with_stops(km / pace[game][0] * 60, pace[game][1])[0] / 60
        state = "late" if need_h > c["left_h"] else "tight" if need_h > c["left_h"] * TIGHT else "ok"
        c["late_risk"] = {"state": state, "need_h": round(need_h, 1), "left_h": round(c["left_h"], 1), "km": round(km), "basis": basis}
