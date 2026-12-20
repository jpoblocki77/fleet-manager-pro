"""Delivery reputation: how reliable the whole company is, one score per game, 0 to 100, starting at 50.

Every delivered load moves it. On time: +1; late: -3 (-5 when more than 2 game hours late). Cargo damage at most 2%:
+1; up to 10%: -2; more: -5. Each accident on the load (the licence points' crash detector): -3, a serious one -6. A load the game gave no deadline for only counts its damage.

Roadside inspections (2.2.22) count too, when they happen: a clean inspection +1, warnings only 0, violations -3, out of
service -6, and an overweight load caught at a weigh station -2. So does every cargo claim a customer files for damaged
cargo: -3 (-5 when the claim is over half of what the load paid), on top of what the damage itself costs.

Improving it: a perfect load (on time, at most 2% damage, no accident) earns +1 more; every 5th perfect load in a row
earns a streak bonus of +3; and while the score is under 50, what a load adds counts double, so a bad run can be
worked back.

What it changes:
- Pay: every delivery earns a reputation bonus, or pays a reputation penalty, of (score - 50) / 50 x PAY_MAX %
  of what the load paid (-8% at 0, +8% at 100). Best Loads and Best Short Loads count it in their estimates.
- Deals: Good (60+) and Trusted (80+) companies get more customer contract offers with a bigger bonus, and brokers
  pay them more; a Poor one (under 30) gets a single contract offer at a time and brokers pay it less.

Best Loads and Best Short Loads also say whether a job can be delivered on time: the hours the game allows for it are
estimated from this company's own past loads (deadline against distance). The hours it needs are the driving time
(from how fast the company's loads move between rests) plus the Hours of Service stops the game's rules call for: in
ATS a 30-minute break after 8 hours of driving and a 10-hour sleep after 11; in ETS2 the EU rules' 45-minute break and
11-hour rest. The first sleep comes when your logbook's driving time runs out (a fresh day when it has nothing yet).
A Freight Market job counts the empty drive to the pickup too (its clock runs from when it's taken).
"""
import statistics
import time

from . import db

START, PAY_MAX = 50, 8.0
PERFECT, STREAK_EVERY, STREAK_BONUS = 1, 5, 3
CLEAN = 0.02
# (from score, key, name, contract offers added, contract bonus points added, broker pay factor)
TIERS = [(80, "trusted", "Trusted", 2, 4, 1.10), (60, "good", "Good", 1, 2, 1.05), (30, "fair", "Fair", 0, 0, 1.0),
         (0, "poor", "Poor", None, -3, 0.85)]
ALLOW_KMH = 30.0       # the game's deadline: about this many km of planned route per game hour (when no history)
DRIVE_KMH = 70.0       # how fast a load moves between rests (when no history)
URGENT = {0: 1.0, 1: 0.85, 2: 0.7}   # an important or urgent job gets less time
TIGHT = 0.85           # needing more than this share of the time allowed: tight

SCHEMA = """
CREATE TABLE IF NOT EXISTS company_rep (game TEXT PRIMARY KEY, score REAL NOT NULL DEFAULT 50,
    loads INTEGER NOT NULL DEFAULT 0, on_time INTEGER NOT NULL DEFAULT 0, late INTEGER NOT NULL DEFAULT 0,
    damaged INTEGER NOT NULL DEFAULT 0, accidents INTEGER NOT NULL DEFAULT 0, streak INTEGER NOT NULL DEFAULT 0,
    updated_at REAL);
CREATE TABLE IF NOT EXISTS company_rep_jobs (job_id INTEGER PRIMARY KEY, delta REAL, pay REAL);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(company_rep)")}
    for col in ("accidents", "streak", "inspections", "inspect_bad", "claims"):
        if col not in cols:
            c.execute(f"ALTER TABLE company_rep ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    c.commit()


def on():
    return db.setting("delivery_rep_on", "1") == "1"


def score(game):
    if not on():
        return float(START)
    return float(db.val("SELECT score FROM company_rep WHERE game=?", (game or "ats",), START))


def tier(s):
    for low, key, name, offers, bonus, broker in TIERS:
        if s >= low:
            break
    return {"key": key, "name": name, "score": round(s), "offers": offers, "bonus": bonus, "broker": broker,
            "pay_pct": pay_pct(s)}


def info(game):
    """The tier for a game, with its counts (None with the delivery reputation off)."""
    if not on():
        return None
    r = db.one("SELECT * FROM company_rep WHERE game=?", (game or "ats",))
    t = tier(r["score"] if r else START)
    t.update(loads=r["loads"] if r else 0, on_time=r["on_time"] if r else 0, late=r["late"] if r else 0,
             damaged=r["damaged"] if r else 0, accidents=r["accidents"] if r else 0,
             streak=r["streak"] if r else 0, inspections=r["inspections"] if r else 0,
             inspect_bad=r["inspect_bad"] if r else 0, claims=r["claims"] if r else 0)
    return t


def pay_pct(s):
    return round((s - START) / (100 - START) * PAY_MAX, 2)


def max_offers(base):
    """How many customer contract offers may be open at a time: the worst game's standing decides."""
    worst = min([score(g) for g in ("ats", "ets2")] or [START])
    extra = tier(worst)["offers"]
    return 1 if extra is None else base + extra


def offer_bonus(game):
    return tier(score(game))["bonus"]


def broker_factor(game):
    return tier(score(game))["broker"]


def delta_for(job):
    """How much one delivered load moves the score: (delta, late, damaged, timed, accidents)."""
    from .ops import _timing
    state, mins = _timing(job)
    d = 0.0
    if state == "on_time":
        d += 1
    elif state == "late":
        d -= 5 if (mins or 0) > 120 else 3
    dmg = job.get("cargo_damage") or 0
    d += 1 if dmg <= CLEAN else -2 if dmg <= 0.10 else -5
    crashes = db.q("SELECT code FROM licence_points WHERE job_id=? AND code IN ('accident', 'serious')", (job["id"],))
    d -= max(0, min(12, sum(6 if c["code"] == "serious" else 3 for c in crashes)))
    return d, state == "late", dmg > CLEAN, state != "none", len(crashes)


def on_delivery(job, now=None):
    """Book the reputation bonus or penalty for a delivered load (at the standing it had before), then move the score.
    Each load counts once. Returns the amount booked (negative for a penalty)."""
    if not on() or not job or not job.get("id") or db.val("SELECT 1 FROM company_rep_jobs WHERE job_id=?", (job["id"],)):
        return 0.0
    now = now or time.time()
    game = job.get("game") or "ats"
    s = score(game)
    revenue = job.get("revenue") or job.get("income") or 0
    amt = round(revenue * pay_pct(s) / 100, 2)
    d, late, damaged, timed, crashes = delta_for(job)
    perfect = not late and not damaged and not crashes
    streak = (db.val("SELECT streak FROM company_rep WHERE game=?", (game,), 0) or 0) + 1 if perfect else 0
    if perfect:
        d += PERFECT + (STREAK_BONUS if streak % STREAK_EVERY == 0 else 0)
    if d > 0 and s < START:
        d *= 2                                      # working back from a bad run goes twice as fast
    db.ex("INSERT INTO company_rep_jobs(job_id, delta, pay) VALUES (?,?,?)", (job["id"], d, amt))
    db.ex("INSERT INTO company_rep(game, score, loads, on_time, late, damaged, accidents, streak, updated_at) "
          "VALUES (?,?,1,?,?,?,?,?,?) "
          "ON CONFLICT(game) DO UPDATE SET score=MAX(0, MIN(100, score + ?)), loads=loads+1, "
          "on_time=on_time+excluded.on_time, late=late+excluded.late, damaged=damaged+excluded.damaged, "
          "accidents=accidents+excluded.accidents, streak=excluded.streak, updated_at=excluded.updated_at",
          (game, max(0, min(100, START + d)), int(timed and not late), int(late), int(damaged), crashes, streak, now, d))
    if amt:
        from . import economy
        what = "reputation bonus" if amt > 0 else "reputation penalty"
        economy.post(what, amt, f"{tier(s)['name']} delivery reputation ({pay_pct(s):+g}%), job #{job['id']}",
                     job_id=job["id"])
    return amt


INSPECTION = {"passed": 1, "warning": 0, "violation": -3, "oos": -6, "overweight": -2}


def adjust(game, d, col=None, bad=False, now=None):
    """Move the score outside a delivery (inspections, claims) and count it. Gains count double under 50, as on loads."""
    if not on():
        return 0.0
    game = game or "ats"
    if d > 0 and score(game) < START:
        d *= 2
    cnt = f", {col}={col}+1" if col in ("inspections", "claims") else ""
    if bad and col == "inspections":
        cnt += ", inspect_bad=inspect_bad+1"
    db.ex("INSERT INTO company_rep(game, score, updated_at) VALUES (?,?,?) ON CONFLICT(game) DO NOTHING",
          (game, START, now or time.time()))
    db.ex(f"UPDATE company_rep SET score=MAX(0, MIN(100, score + ?)), updated_at=?{cnt} WHERE game=?",  # nosec B608  # fixed column names
          (d, now or time.time(), game))
    return d


def on_inspection(game, result):
    """A roadside inspection or weigh station result: 'passed', 'warning', 'violation', 'oos' or 'overweight'."""
    if result not in INSPECTION:
        return 0.0
    return adjust(game, INSPECTION[result], "inspections", bad=result in ("violation", "oos", "overweight"))


def on_claim(job, amount):
    """A customer filed a cargo claim for a delivered load."""
    revenue = job.get("revenue") or job.get("income") or 0
    return adjust(job.get("game"), -5 if revenue and amount > revenue / 2 else -3, "claims")


# ------------------------------------------------------------------------------------------- on time?

def speeds(game):
    """(km of route the game allows per game hour, km the company's loads cover per game hour), from its own loads."""
    rows = db.q("SELECT planned_km, driven_km, game_time_start s, game_time_deadline d, game_time_end e FROM jobs "
                "WHERE status='delivered' AND game=? AND planned_km > 50 AND game_time_start > 0 "
                "AND game_time_deadline > game_time_start ORDER BY id DESC LIMIT 200", (game or "ats",))
    allow = [r["planned_km"] / ((r["d"] - r["s"]) / 60) for r in rows]
    allow = [a for a in allow if 15 <= a <= 90]          # a job with days to spare isn't a guide
    drive = [(r["driven_km"] or r["planned_km"]) / ((r["e"] - r["s"]) / 60) for r in rows
             if r["e"] and r["s"] + 30 < r["e"] <= r["s"] + 8 * 60]     # loads done without a sleep: the moving speed
    drive = [v for v in drive if 30 <= v <= 110]
    # the slower quarter: the past loads mix urgent ones (less time) with normal ones, and check() cuts urgent ones itself
    return (statistics.quantiles(allow, n=4, method="inclusive")[0] if len(allow) >= 3 else ALLOW_KMH,
            statistics.median(drive) if len(drive) >= 3 else DRIVE_KMH)


def with_stops(drive_min, rules, left=None):
    """Game minutes a drive of drive_min takes with the Hours of Service stops: (minutes, breaks, sleeps).
    left: driving minutes the logbook leaves before the next sleep (None: a fresh day)."""
    t, breaks, sleeps = 0.0, 0, 0
    shift = rules["drive"] if left is None else max(0, left)
    since = 0.0
    while drive_min > 0:
        if shift <= 0:
            t, shift, since, sleeps = t + rules["reset"], rules["drive"], 0.0, sleeps + 1
            continue
        if since >= rules["break_after"]:
            t, since, breaks = t + rules["break_len"], 0.0, breaks + 1
            continue
        step = min(drive_min, shift, rules["break_after"] - since)
        t, drive_min, shift, since = t + step, drive_min - step, shift - step, since + step
    return t, breaks, sleeps


def allowances(game):
    """[(planned km, game hours the game gave)] of the company's delivered loads, for estimating a load's deadline."""
    rows = db.q("SELECT planned_km, game_time_start s, game_time_deadline d FROM jobs "
                "WHERE status='delivered' AND game=? AND planned_km > 50 AND game_time_start > 0 "
                "AND game_time_deadline > game_time_start ORDER BY id DESC LIMIT 300", (game or "ats",))
    out = [(r["planned_km"], (r["d"] - r["s"]) / 60) for r in rows]
    return [(km, h) for km, h in out if 15 <= km / h <= 90]     # a job with days to spare isn't a guide


def allow_hours(km, seen, allow_kmh):
    """Game hours the game likely gives a normal-urgency load of km: from past loads of a similar length (the game gives long loads
    time for a sleep, short ones none), else km / allow_kmh."""
    near = [h / k for k, h in seen if km * 0.8 <= k <= km * 1.25]
    # the more generous quarter: what a normal (not urgent) load gets; the past loads include urgent ones, which get
    # less time, and check() takes urgency off this itself
    return km * statistics.quantiles(near, n=4, method="inclusive")[2] if len(near) >= 3 else km / allow_kmh


def check(rows, game, cargo_market=False, hos=None):
    """Mark each Best Loads row with r["ontime"]: {state: ok/tight/late, need_h, allow_h, breaks, sleeps, rest_first}.
    Shown with the reputation off too: it's only a forecast. The time runs from the pickup (the game's deadline is
    measured the same way in allowances()), from a fresh logbook: you can sleep before taking the job.
    rest_first: with the hours your logbook has left now (hos: {left: minutes}), it would be late."""
    if not rows:
        return
    from . import compliance
    rules = compliance.RULESETS[compliance.ruleset_for(game or "ats")]
    left = hos["left"] if hos else None
    allow_kmh, drive_kmh = speeds(game)
    seen = allowances(game)
    for r in rows:
        loaded = r.get("loaded_km") or 0
        if not loaded:
            continue
        allow_h = allow_hours(loaded, seen, allow_kmh) * URGENT.get(r.get("urgency") or 0, 1.0)
        total, breaks, sleeps = with_stops(loaded / drive_kmh * 60, rules)
        need_h = total / 60
        state = "late" if need_h > allow_h else "tight" if need_h > allow_h * TIGHT else "ok"
        rest_first = left is not None and state != "late" and with_stops(loaded / drive_kmh * 60, rules, left)[0] / 60 > allow_h
        r["ontime"] = {"state": state, "need_h": round(need_h, 1), "allow_h": round(allow_h, 1), "breaks": breaks,
                       "sleeps": sleeps, "rest_first": rest_first, "break_len": rules["break_len"],
                       "reset_h": round(rules["reset"] / 60)}


def adjust_pay(rows, game):
    """Count the delivery reputation's bonus or penalty in Best Loads' pay estimates."""
    pct = pay_pct(score(game))
    if not pct:
        return
    for r in rows:
        extra = r["pay"] * pct / 100
        r["pay"] = round(r["pay"] + extra, 2)
        r["profit"] = round(r["profit"] + extra, 2)
        km = (r.get("loaded_km") or 0) + (r.get("empty_km") or 0)
        if km and r.get("per_km") is not None:
            r["per_km"] += extra / km
        r["rep_pay"] = round(extra, 2)
