"""Fuel-efficiency bonus: a driver whose load burnt less fuel per distance than the fleet's recent average gets a bonus.

Settings: fuel_bonus (paid per qualifying load; 0 = off) and fuel_bonus_min_km (shorter loads don't count). The
average is the fleet's other delivered loads in the same game over the last 90 days (at least 5 of them, each at
least fuel_bonus_min_km); a load qualifies when its fuel per km is under that. Paid as wages ("Fuel-efficiency bonus")
and booked as "fuel bonus" on the company. Owner-operators pay their own fuel, so they get none.
"""
import time

from . import db

MIN_LOADS = 5
WINDOW = 90 * 86400


def amount():
    return round(max(0.0, db.setting_f("fuel_bonus", 0)), 2)


def min_km():
    return max(1.0, db.setting_f("fuel_bonus_min_km", 50))


def fleet_avg(job, now=None):
    """The fleet's litres per 100 km over the window, or None with too few loads."""
    now = now or time.time()
    r = db.one("""SELECT COUNT(*) n, SUM(fuel_used) f, SUM(driven_km) km FROM jobs WHERE status='delivered' AND id!=?
                  AND COALESCE(game,'ats')=? AND driven_km>=? AND fuel_used>0 AND COALESCE(finished_at, started_at)>=?""",
               (job["id"], job.get("game") or "ats", min_km(), now - WINDOW))
    if not r or (r["n"] or 0) < MIN_LOADS or not r["km"]:
        return None
    return r["f"] / r["km"] * 100


def check(job, now=None):
    """Pay the bonus for this load if it qualifies. Returns the bonus paid (0 when none)."""
    bonus = amount()
    km = float(job.get("driven_km") or 0)
    fuel = float(job.get("fuel_used") or 0)
    if bonus <= 0 or km < min_km() or fuel <= 0:
        return 0.0
    avg = fleet_avg(job, now)
    mine = fuel / km * 100
    if avg is None or mine >= avg:
        return 0.0
    from . import bank, economy
    route = f"{job.get('source_city')} → {job.get('destination_city')}"
    economy.post("fuel bonus", -bonus, f"Fuel-efficiency bonus job #{job['id']}", job_id=job["id"])
    from . import units                              # mpg for ATS, L/100 km for ETS2
    g_ = job.get("game") or "ats"
    how = f"{units.economy_val(mine, g_):.1f} vs fleet {units.economy(avg, g_)}"
    bank.earn(job["user_id"], bonus, f"Fuel-efficiency bonus for {route} ({how})",
              job["id"])
    db.notify(job["user_id"], f"⛽ Fuel-efficiency bonus: {db.setting('currency', '$')}{bonus:,.2f} for job #{job['id']}"
              " (better than the fleet average).", f"/jobs/{job['id']}", "success")
    return bonus
