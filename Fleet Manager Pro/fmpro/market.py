"""Freight market: each region has a rate index for the week, from 0.80 (quiet) to 1.25 (busy). It drifts from the
week before with the season and some chance, and falls a little where the company has been hauling a lot (it takes
the spare loads). A load picked up in a busy region earns a market premium of half the index over 1.00 (an index of
1.20 adds 10% of the load's pay). Broker offers, Best Next Load and the trip planner use the same index."""
import datetime as dt
import math
import random
import time

from flask import Blueprint, render_template, request

from . import db
from .auth import login_required

bp = Blueprint("market", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_index (
    game TEXT NOT NULL, region TEXT NOT NULL, week TEXT NOT NULL, demand INTEGER NOT NULL, factor REAL NOT NULL,
    hauled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, PRIMARY KEY (game, region, week));
CREATE TABLE IF NOT EXISTS market_pay (
    job_id INTEGER PRIMARY KEY, game TEXT, region TEXT, factor REAL NOT NULL, amount REAL NOT NULL, created_at REAL NOT NULL);
"""
LOW, HIGH = 0.80, 1.25
SHARE = 0.5               # of the index over 1.00 paid as the market premium
HISTORY = 6               # weeks on the heat map
WEEK = 7 * 86400


def init():
    db.conn().executescript(SCHEMA)


def on():
    return db.setting("market_on", "1") == "1"


def _wk(t):
    from . import rivals
    return rivals.week_key(t)


def _week_start(t):
    d = dt.date.fromtimestamp(t)
    d -= dt.timedelta(days=d.weekday())
    return time.mktime(d.timetuple())


def _season(region, month):
    """A region's seasonal swing: up to ±0.05, peaking at a different month for each region."""
    peak = sum(map(ord, region)) % 12
    return 0.05 * math.cos(2 * math.pi * (month - 1 - peak) / 12)


def ensure(game, t=None):
    """Work out the index for the week containing t (and any missing weeks before it, back to HISTORY weeks) once."""
    from . import rivals
    t = t or time.time()
    regions = rivals._regions(game)
    if not regions:
        return
    starts = [_week_start(t) - i * WEEK for i in range(HISTORY - 1, -1, -1)]
    for ws in starts:
        wk = _wk(ws + 3600)
        if db.val("SELECT 1 FROM market_index WHERE game=? AND week=? LIMIT 1", (game, wk)):
            continue
        prev_wk = _wk(ws - WEEK + 3600)
        prev = {r["region"]: r["factor"] for r in db.q("SELECT region, factor FROM market_index WHERE game=? AND week=?",
                                                        (game, prev_wk))}
        hauled = {}
        for r in db.q("SELECT source_city c FROM jobs WHERE status='delivered' AND COALESCE(game,'ats')=? "
                      "AND finished_at>=? AND finished_at<?", (game, ws - WEEK, ws)):
            reg = rivals.region_of(game, r["c"])
            if reg:
                hauled[reg] = hauled.get(reg, 0) + 1
        avg = (sum(hauled.values()) / len(regions)) if hauled else 0
        month = dt.date.fromtimestamp(ws + 3 * 86400).month
        c = db.conn()
        for reg in regions:
            rng = random.Random(f"fmp-market-{db.setting('company_name', '')}-{game}-{reg.lower()}-{wk}")  # nosec B311  # game randomness, not security
            base = prev.get(reg, 1.0 + rng.uniform(-0.08, 0.08))
            n = hauled.get(reg, 0)
            sat = 0.02 * min(3.0, n / avg) if avg else 0.0
            f = base + 0.3 * (1.0 + _season(reg, month) - base) + rng.gauss(0, 0.05) - sat
            f = round(min(HIGH, max(LOW, f)), 3)
            c.execute("INSERT OR IGNORE INTO market_index(game, region, week, demand, factor, hauled, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (game, reg, wk, round((f - LOW) / (HIGH - LOW) * 100), f, n, time.time()))
        c.commit()


def factors(game, t=None):
    """{region: index} for the week (1.0 everywhere when the market is off)."""
    if not on():
        return {}
    wk = _wk(t or time.time())
    rows = db.q("SELECT region, factor FROM market_index WHERE game=? AND week=?", (game, wk))
    if not rows:
        ensure(game, t)
        rows = db.q("SELECT region, factor FROM market_index WHERE game=? AND week=?", (game, wk))
    return {r["region"]: r["factor"] for r in rows}


def factor(game, city, t=None):
    from . import rivals
    return factors(game, t).get(rivals.region_of(game, city), 1.0)


def premium_pct(game, city, t=None):
    """The share of a load's pay added as the market premium for a pickup in this city (0 in a quiet region)."""
    return max(0.0, factor(game, city, t) - 1.0) * SHARE


def booster(game, t=None):
    """premium_pct for many loads at once (Best Next Load)."""
    if not on():
        return lambda city: 0.0
    from . import rivals
    fs, memo = factors(game, t), {}

    def f(city):
        key = (city or "").lower()
        if key not in memo:
            memo[key] = max(0.0, fs.get(rivals.region_of(game, city), 1.0) - 1.0) * SHARE if city else 0.0
        return memo[key]
    return f


def on_delivery(job):
    """The market premium for a load picked up in a busy region. Returns the amount booked."""
    if not on() or not job or db.val("SELECT 1 FROM market_pay WHERE job_id=?", (job["id"],)):
        return 0.0
    from . import economy, rivals
    game = job.get("game") or "ats"
    t = job.get("started_at") or job.get("finished_at") or time.time()
    region = rivals.region_of(game, job.get("source_city"))
    f = factors(game, t).get(region, 1.0)
    if f <= 1.0:
        return 0.0
    revenue = job.get("revenue") or job.get("income") or 0
    amt = round(revenue * (f - 1.0) * SHARE, 2)
    if amt <= 0:
        return 0.0
    db.ex("INSERT INTO market_pay(job_id, game, region, factor, amount, created_at) VALUES (?,?,?,?,?,?)",
          (job["id"], game, region, f, amt, time.time()))
    economy.post("market premium", amt, f"Busy market in {region} (index {f:.2f}), job #{job['id']}", job_id=job["id"])
    return amt


def best_lanes(game=None, limit=5, t=None):
    """The company's own lanes (last 60 days) picked up in this week's busiest regions, best premium first."""
    from . import rivals
    t = t or time.time()
    out = []
    for g in ([game] if game else ["ats", "ets2"]):
        fs = factors(g, t)
        if not fs:
            continue
        for r in db.q("SELECT source_city a, destination_city b, COUNT(*) n, AVG(COALESCE(NULLIF(revenue,0), income, 0)) rev "
                      "FROM jobs WHERE status='delivered' AND COALESCE(game,'ats')=? AND finished_at>=? AND source_city!='' "
                      "AND destination_city!='' GROUP BY source_city COLLATE NOCASE, destination_city COLLATE NOCASE "
                      "ORDER BY n DESC LIMIT 60", (g, t - 60 * 86400)):
            reg = rivals.region_of(g, r["a"])
            f = fs.get(reg, 1.0)
            if f > 1.0:
                out.append({"game": g, "from_city": r["a"], "to_city": r["b"], "region": reg, "factor": f,
                            "loads": r["n"], "premium": round((r["rev"] or 0) * (f - 1.0) * SHARE, 2)})
    out.sort(key=lambda x: (-x["factor"], -x["premium"]))
    return out[:limit]


def process(now=None):
    """From the background loop: make this week's index for each game once."""
    if not on():
        return
    for g in ("ats", "ets2"):
        ensure(g, now)


@bp.route("/market")
@login_required
def page():
    game = request.args.get("game", "ats")
    game = game if game in ("ats", "ets2") else "ats"
    now = time.time()
    if on():
        ensure(game, now)
    weeks = [_wk(_week_start(now) - i * WEEK + 3600) for i in range(HISTORY - 1, -1, -1)]
    grid = {}
    for r in db.q("SELECT * FROM market_index WHERE game=? AND week IN (%s)" % ",".join("?" * len(weeks)),  # nosec B608  # only ? placeholders
                  (game, *weeks)):
        grid.setdefault(r["region"], {})[r["week"]] = r
    rows = sorted(grid.items(), key=lambda kv: -(kv[1].get(weeks[-1], {}).get("factor") or 0))
    paid = db.val("SELECT SUM(amount) FROM market_pay WHERE created_at>=?", (now - 30 * 86400,), 0) or 0
    from . import worldevents
    return render_template("market.html", events=worldevents.on_freight(game), game=game, weeks=weeks, rows=rows, lanes=best_lanes(game, 10, now), on=on(),
                           low=LOW, high=HIGH, share=SHARE, paid=paid)
