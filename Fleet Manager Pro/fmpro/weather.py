"""Weather and road events: every region gets a forecast for each day of the week (clear, rain, fog, snow, storms or
roadworks). It's worked out from a seed, so everyone in the company sees the same forecast and it never changes once
made. A load that starts or ends in bad weather earns hazard pay (a share of the load's pay: the worst weather pays
the full hazard_pay_pct, milder weather part of it) and XP for the driver, but is more likely to run late. Broker
offers, Best Next Load and the trip planner all take the weather into account."""
import datetime as dt
import random
import time

from flask import Blueprint, render_template, request

from . import db
from .auth import login_required

bp = Blueprint("weather", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_pay (
    job_id INTEGER PRIMARY KEY, user_id INTEGER, game TEXT, region TEXT, kind TEXT NOT NULL, amount REAL NOT NULL,
    xp INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
"""
# kind: icon, label, severity (share of the full hazard pay), chance of running late, what it means
KINDS = {
    "clear": ("☀️", "Clear", 0.0, 0.0, "Good driving weather."),
    "rain": ("🌧️", "Rain", 0.25, 0.10, "Wet roads: a little slower."),
    "fog": ("🌫️", "Fog", 0.5, 0.20, "Poor visibility: slow down."),
    "snow": ("❄️", "Snow", 0.75, 0.35, "Snow and ice: long stopping distances."),
    "storm": ("⛈️", "Storm", 1.0, 0.40, "Strong wind and heavy rain: high-sided loads at risk."),
    "roadworks": ("🚧", "Roadworks", 0.0, 0.30, "Lane closures and queues: expect delays."),
}
BAD = ("fog", "snow", "storm")


def init():
    db.conn().executescript(SCHEMA)


def on():
    return db.setting("weather_on", "1") == "1"


def pct():
    return db.setting_f("hazard_pay_pct", 8)


def _day(t=None):
    return dt.date.fromtimestamp(t or time.time())


def _weights(month):
    winter = month in (12, 1, 2)
    shoulder = month in (3, 11)
    return {"clear": 55, "rain": 16 if not winter else 10, "fog": 8 if not winter else 10,
            "snow": 14 if winter else (4 if shoulder else 0), "storm": 3 if winter else 6,
            "roadworks": 4 if winter else 10}


def kind_on(game, region, day):
    """The weather in a region on a day (a date or an ISO date string): one of KINDS."""
    if not region:
        return "clear"
    day = day if isinstance(day, dt.date) else dt.date.fromisoformat(str(day))
    rng = random.Random(f"fmp-wx-{db.setting('company_name', '')}-{game}-{region.lower()}-{day.isoformat()}")  # nosec B311  # game randomness, not security
    w = _weights(day.month)
    return rng.choices(list(w), weights=list(w.values()))[0]


def at(game, city, t=None):
    """The weather at a city at a moment: {kind, icon, label, severity, late, note, region}."""
    from . import rivals
    region = rivals.region_of(game, city)
    k = kind_on(game, region, _day(t)) if on() else "clear"
    icon, label, sev, late, note = KINDS[k]
    return {"kind": k, "icon": icon, "label": label, "severity": sev, "late": late, "note": note, "region": region}


def pay_boost(game, *cities, t=None):
    """The share of a load's pay added as hazard pay if it ran now (0 when the weather's fine), from the worse end."""
    if not on() or not pct():
        return 0.0
    return max((at(game, c, t)["severity"] for c in cities if c), default=0.0) * pct() / 100


def booster(game, t=None):
    """pay_boost for many loads at once (Best Next Load): settings and regions are looked up once."""
    if not on() or not pct():
        return lambda *cities: 0.0
    from . import rivals
    share, day, memo = pct() / 100, _day(t), {}

    def sev(city):
        key = (city or "").lower()
        if key not in memo:
            memo[key] = KINDS[kind_on(game, rivals.region_of(game, city), day)][2] if city else 0.0
        return memo[key]
    return lambda *cities: max((sev(c) for c in cities), default=0.0) * share


def week(game, t=None):
    """This week's forecast for every region of a game: [{region, days: [kind...]}], plus the dates."""
    from . import rivals
    start = _day(t) - dt.timedelta(days=_day(t).weekday())
    days = [start + dt.timedelta(days=i) for i in range(7)]
    rows = [{"region": r, "days": [kind_on(game, r, d) for d in days]} for r in rivals._regions(game)]
    return days, rows


def on_delivery(job):
    """Hazard pay for a load that started in bad weather at its pickup or ended in it at its delivery. Returns the
    amount booked."""
    if not on() or not job or db.val("SELECT 1 FROM weather_pay WHERE job_id=?", (job["id"],)):
        return 0.0
    game = job.get("game") or "ats"
    end_t = job.get("finished_at") or time.time()
    ends = [at(game, job.get("source_city"), job.get("started_at") or end_t), at(game, job.get("destination_city"), end_t)]
    worst = max(ends, key=lambda w: w["severity"])
    if worst["severity"] <= 0:
        return 0.0
    revenue = job.get("revenue") or job.get("income") or 0
    amt = round(revenue * worst["severity"] * pct() / 100, 2)
    xp = int(db.setting_f("hazard_xp", 50) * worst["severity"]) if worst["kind"] in BAD else 0
    from . import economy
    db.ex("INSERT INTO weather_pay(job_id, user_id, game, region, kind, amount, xp, created_at) VALUES (?,?,?,?,?,?,?,?)",
          (job["id"], job.get("user_id"), game, worst["region"], worst["kind"], amt, xp, time.time()))
    if amt > 0:
        economy.post("hazard pay", amt, f"{worst['label']} in {worst['region'] or 'the area'}, job #{job['id']}",
                     job_id=job["id"])
    if xp and job.get("user_id"):
        economy.add_xp(job["user_id"], xp, f"{worst['label']} delivery", key=economy.load_key(job, "weather"))
    return amt if amt > 0 else 0.0


def warnings(game, cities, t=None):
    """Bad weather or roadworks at any of these cities now: [{city, ...weather}] (for the trip planner)."""
    out, seen = [], set()
    for c in cities:
        if not c or c.lower() in seen:
            continue
        seen.add(c.lower())
        w = at(game, c, t)
        if w["kind"] != "clear" and w["late"] >= 0.2:
            out.append({"city": c, **w})
    return out


def process(now=None):
    """Once a day: tell the staff about bad weather in the regions the company works most."""
    if not on():
        return
    now = now or time.time()
    today = _day(now).isoformat()
    if db.setting("weather_day", "") == today:
        return
    db.set_setting("weather_day", today)
    from . import rivals
    hits = []
    for game in ("ats", "ets2"):
        busy = db.q("SELECT destination_city c, COUNT(*) n FROM jobs WHERE status='delivered' AND COALESCE(game,'ats')=? "
                    "AND finished_at>=? GROUP BY destination_city COLLATE NOCASE ORDER BY n DESC LIMIT 15",
                    (game, now - 30 * 86400))
        regions = []
        for r in busy:
            reg = rivals.region_of(game, r["c"])
            if reg and reg not in regions:
                regions.append(reg)
        for reg in regions[:6]:
            k = kind_on(game, reg, today)
            if k in BAD:
                hits.append(f"{KINDS[k][0]} {KINDS[k][1]} in {reg}")
    if not hits:
        return
    text = "Weather today: " + ", ".join(hits[:5]) + ". Loads there earn hazard pay but may run late."
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin','dispatcher') AND status!='removed'"):
        db.notify(r["id"], text, "/weather", "warning")


@bp.route("/weather")
@login_required
def page():
    game = request.args.get("game", "ats")
    game = game if game in ("ats", "ets2") else "ats"
    days, rows = week(game)
    today = _day()
    recent = db.q("""SELECT w.*, j.source_city, j.destination_city, u.display_name FROM weather_pay w
                     LEFT JOIN jobs j ON j.id=w.job_id LEFT JOIN users u ON u.id=w.user_id
                     ORDER BY w.created_at DESC LIMIT 15""")
    return render_template("weather.html", game=game, days=days, rows=rows, kinds=KINDS, today=today, recent=recent,
                           on=on(), pct=pct(), xp=db.setting_f("hazard_xp", 50))
