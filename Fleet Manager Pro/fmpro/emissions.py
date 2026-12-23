"""Emissions and the green fleet (2.2.22).

Every delivered load's CO2 is worked out from the fuel it burnt: 2.68 kg of CO2 per litre of diesel. Its intensity is
grams of CO2 per tonne-kilometre (the cargo's weight times the distance driven), which is how freight emissions are
compared: a heavy load driven efficiently scores better than a light one.

A load at or under the company's target (co2_target, default 55 g per t-km) earns the green bonus: green_bonus_pct
(default 2%) of what the load paid, booked to the ledger as "green bonus". Set it to 0 to keep the report without the
bonus. The Emissions page shows the last 90 days for the company and for each truck.
"""
import time

from flask import Blueprint, render_template

from . import db
from .auth import login_required

KG_PER_LITRE = 2.68
WINDOW_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_emissions (
    job_id INTEGER PRIMARY KEY,
    user_id INTEGER, truck_id INTEGER, game TEXT,
    litres REAL NOT NULL DEFAULT 0,
    co2_kg REAL NOT NULL DEFAULT 0,
    tkm REAL NOT NULL DEFAULT 0,
    bonus REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_emissions_time ON job_emissions(created_at);
"""

bp = Blueprint("emissions", __name__)


def init():
    db.conn().executescript(SCHEMA)


def on():
    return db.setting("emissions_on", "1") != "0"


def target():
    return max(1.0, db.setting_f("co2_target", 55))


def bonus_pct():
    return max(0.0, min(20.0, db.setting_f("green_bonus_pct", 2)))


def intensity(co2_kg, tkm):
    """Grams of CO2 per tonne-kilometre, or None when there was no cargo weight or distance."""
    return round(co2_kg * 1000 / tkm, 1) if tkm and tkm > 0 else None


def grade(g):
    if g is None:
        return None
    t = target()
    return "green" if g <= t else "fair" if g <= t * 1.3 else "high"


def on_delivery(job, now=None):
    """Record a delivered load's CO2 and pay the green bonus when it's at or under target. Returns the bonus."""
    if not on() or not job or not job.get("id") or db.val("SELECT 1 FROM job_emissions WHERE job_id=?", (job["id"],)):
        return 0.0
    litres = float(job.get("fuel_used") or 0)
    km = float(job.get("driven_km") or job.get("planned_km") or 0)
    if litres <= 0 or km <= 20:
        return 0.0
    co2 = round(litres * KG_PER_LITRE, 2)
    tkm = round((job.get("cargo_mass") or 0) / 1000 * km, 1)
    g = intensity(co2, tkm)
    revenue = job.get("revenue") or job.get("income") or 0
    bonus = round(revenue * bonus_pct() / 100, 2) if g is not None and g <= target() and revenue > 0 else 0.0
    db.insert("job_emissions", job_id=job["id"], user_id=job.get("user_id"), truck_id=job.get("truck_id"),
              game=job.get("game") or "ats", litres=litres, co2_kg=co2, tkm=tkm, bonus=bonus,
              created_at=now or time.time())
    if bonus:
        from . import economy
        economy.post("green bonus", bonus, f"Green bonus job #{job['id']} ({g:g} g CO2 per t-km, target {target():g})",
                     job_id=job["id"])
    return bonus


def summary(days=WINDOW_DAYS, now=None):
    since = (now or time.time()) - days * 86400
    r = db.one("SELECT COUNT(*) loads, COALESCE(SUM(co2_kg),0) co2, COALESCE(SUM(tkm),0) tkm, COALESCE(SUM(litres),0) l, "
               "COALESCE(SUM(bonus),0) bonus, COALESCE(SUM(CASE WHEN bonus>0 THEN 1 ELSE 0 END),0) green "
               "FROM job_emissions WHERE created_at>=?", (since,))
    r["g"] = intensity(r["co2"], r["tkm"])
    r["grade"] = grade(r["g"])
    return r


def by_truck(days=WINDOW_DAYS, now=None):
    since = (now or time.time()) - days * 86400
    rows = db.q("SELECT e.truck_id, t.brand, t.model, t.plate, COUNT(*) loads, SUM(e.co2_kg) co2, SUM(e.tkm) tkm, "
                "SUM(e.litres) l, SUM(e.bonus) bonus FROM job_emissions e LEFT JOIN trucks t ON t.id=e.truck_id "
                "WHERE e.created_at>=? GROUP BY e.truck_id ORDER BY SUM(e.co2_kg) DESC", (since,))
    for r in rows:
        r["g"] = intensity(r["co2"], r["tkm"])
        r["grade"] = grade(r["g"])
    return sorted(rows, key=lambda r: (r["g"] is None, r["g"] or 0))


@bp.route("/emissions")
@login_required
def page():
    return render_template("emissions.html", on=on(), s=summary(), trucks=by_truck(), target=target(),
                           pct=bonus_pct(), days=WINDOW_DAYS, kg=KG_PER_LITRE)
