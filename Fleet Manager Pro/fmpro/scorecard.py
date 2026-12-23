"""Driving scorecard (2.2.07): moments on each trip (harsh braking, speeding, collisions, long idles), a 0-100 drive
score per load and over 30 days, manager comments on a trip, and an optional safe-trip bonus.

Moments are spotted live by the telemetry tracker (watch(), called from JobTracker._track) and shown as markers on the
job's trip replay. The drive score never changes how a load is paid or scored (economy.score_job); it only feeds the
optional safe-trip bonus."""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request

from . import db
from .auth import can, game_scope, login_required, user

bp = Blueprint("scorecard", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS drive_moments (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, user_id INTEGER, kind TEXT NOT NULL, t REAL NOT NULL,
    x REAL, z REAL, speed REAL DEFAULT 0, detail TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS drive_moments_job ON drive_moments(job_id);
CREATE INDEX IF NOT EXISTS drive_moments_user ON drive_moments(user_id, t);
CREATE TABLE IF NOT EXISTS drive_comments (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, moment_id INTEGER, author_id INTEGER NOT NULL,
    note TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS drive_comments_job ON drive_comments(job_id);
CREATE TABLE IF NOT EXISTS safe_trip_paid (job_id INTEGER PRIMARY KEY, user_id INTEGER, score INTEGER, amount REAL,
    created_at REAL);
"""

KINDS = {"harsh_brake": ("🛑", "Harsh braking"), "speeding": ("⚡", "Speeding"), "collision": ("💥", "Collision"),
         "idle": ("⏸️", "Long idle")}
WEIGHT = {"harsh_brake": 4, "speeding": 3, "collision": 12, "idle": 1}   # points off per moment, per 100 km
MAX_PER_JOB = 200
BRAKE_KMH_PER_S = 15.0       # a drop faster than this, from above 25 km/h, is harsh braking
IDLE_S = 600                 # stopped with the engine running this long on a load
COOLDOWN = {"harsh_brake": 10, "speeding": 60, "collision": 5, "idle": 0}


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("scorecard_on", "1") != "0"


def _add(tr, kind, v, now, speed, detail=""):
    st = tr.__dict__.setdefault("_sc", {})
    if now - st.get("last_" + kind, -1e9) < COOLDOWN[kind]:
        return
    st["last_" + kind] = now
    if st.get("n", 0) >= MAX_PER_JOB:
        return
    st["n"] = st.get("n", 0) + 1
    db.ex("INSERT INTO drive_moments(job_id, user_id, kind, t, x, z, speed, detail) VALUES (?,?,?,?,?,?,?,?)",
          (tr.job_id, tr.user_id, kind, now, v.get("x"), v.get("z"), round(speed, 1), detail[:120]))


def _spd(v, kmh, unit=True):
    """A speed in the game's own units: mph in ATS, km/h in ETS2."""
    from . import units
    return units.speed(kmh, v.get("game") or "ats", unit)


def watch(tr, v, now, tol=5.0):
    """Called on every telemetry frame of a load. Keeps its own small state on the tracker."""
    if not tr.job_id or not on():
        return
    st = tr.__dict__.setdefault("_sc", {})
    if st.get("job") != tr.job_id:
        st.clear()
        st["job"] = tr.job_id
        st["n"] = db.val("SELECT COUNT(*) FROM drive_moments WHERE job_id=?", (tr.job_id,), 0) or 0
    kmh = abs(v.get("speed_kmh") or 0)
    wear = max(v.get("wear_engine", 0) or 0, v.get("wear_cabin", 0) or 0, v.get("wear_chassis", 0) or 0)
    dmg = v.get("cargo_damage", 0) or 0
    prev = st.get("prev")
    if prev and not (v.get("ferry") or v.get("train")):
        dt = now - prev[0]
        if 0 < dt <= 1.5:
            drop = (prev[1] - kmh) / dt
            if prev[1] > 25 and drop > BRAKE_KMH_PER_S:
                _add(tr, "harsh_brake", v, now, prev[1], f"{_spd(v, prev[1])} → {_spd(v, kmh)}")
        if dt <= 5 and (dmg - prev[2] > 0.004 or wear - prev[3] > 0.004):
            what = "cargo" if dmg - prev[2] > 0.004 else "truck"
            _add(tr, "collision", v, now, kmh, f"{what} damage +{max(dmg - prev[2], wear - prev[3]) * 100:.1f}%")
    st["prev"] = (now, kmh, dmg, wear)
    limit = v.get("speed_limit_kmh") or 0
    over = limit > 1 and kmh > limit + tol
    if over and not st.get("over"):
        _add(tr, "speeding", v, now, kmh, f"{_spd(v, kmh, False)} in a {_spd(v, limit)} zone")
    st["over"] = over
    # idling: stopped on the load with the engine running, not on a ferry or train
    if kmh < 1 and v.get("engine_enabled", True) and not (v.get("ferry") or v.get("train")):
        st.setdefault("still", now)
        if now - st["still"] >= IDLE_S and not st.get("idle_logged"):
            st["idle_logged"] = True
            _add(tr, "idle", v, now, 0, f"stopped {int((now - st['still']) // 60)} min with the engine running")
    else:
        st.pop("still", None)
        st["idle_logged"] = False


def moments(job_id):
    return db.q("SELECT * FROM drive_moments WHERE job_id=? ORDER BY t", (job_id,))


def counts(job_id):
    c = {k: 0 for k in KINDS}
    for r in db.q("SELECT kind, COUNT(*) n FROM drive_moments WHERE job_id=? GROUP BY kind", (job_id,)):
        c[r["kind"]] = r["n"]
    return c


def drive_score(job, c=None):
    """0-100 for one delivered load: half the load's own score, half its moments per 100 km."""
    c = c if c is not None else counts(job["id"])
    km = max(50.0, float(job.get("driven_km") or job.get("planned_km") or 0))
    pen = sum(WEIGHT[k] * n for k, n in c.items()) * 100 / km
    own = job.get("score")
    clean = max(0.0, min(100.0, 100 - pen))
    return int(round(clean if own is None else (own + clean) / 2))


def summary(uid, days=30, now=None, game=None):
    """game: 'ats' or 'ets2' to count only that game's loads (the page passes the top bar's choice), None for all."""
    now = now or time.time()
    since = now - days * 86400
    gw, ga = (" AND game=?", (game,)) if game else ("", ())
    jobs = db.q("SELECT * FROM jobs WHERE user_id=? AND status='delivered' AND finished_at>=?" + gw + " ORDER BY finished_at",
                (uid, since) + ga)  # nosec B608  # gw is a fixed fragment
    rows, tot = [], {k: 0 for k in KINDS}
    for j in jobs:
        c = counts(j["id"])
        for k in tot:
            tot[k] += c[k]
        rows.append({"job": j, "counts": c, "score": drive_score(j, c)})
    by_day = {}
    for r in rows:
        by_day.setdefault(time.strftime("%Y-%m-%d", time.localtime(r["job"]["finished_at"])), []).append(r["score"])
    trend = [{"day": d, "score": round(sum(s) / len(s))} for d, s in sorted(by_day.items())]
    score = round(sum(r["score"] for r in rows) / len(rows)) if rows else None
    km = sum((r["job"]["driven_km"] or 0) for r in rows)
    return {"score": score, "rows": list(reversed(rows)), "trend": trend, "totals": tot, "km": km, "loads": len(rows)}


def grade(score):
    if score is None:
        return "—"
    return "A" if score >= 90 else "B" if score >= 80 else "C" if score >= 70 else "D" if score >= 60 else "F"


def comments(job_id):
    return db.q("""SELECT c.*, u.display_name, u.color FROM drive_comments c JOIN users u ON u.id=c.author_id
                   WHERE c.job_id=? ORDER BY c.created_at""", (job_id,))


def on_delivery(job):
    """From settle_job: the optional safe-trip bonus, paid once per load. Returns the amount."""
    amt = db.setting_f("safe_trip_bonus", 0)
    if amt <= 0 or not on() or not job or not job.get("user_id"):
        return 0.0
    if db.val("SELECT 1 FROM safe_trip_paid WHERE job_id=?", (job["id"],)):
        return 0.0
    job = db.one("SELECT * FROM jobs WHERE id=?", (job["id"],)) or job
    s = drive_score(job)
    if s < db.setting_f("safe_trip_min", 90):
        return 0.0
    from . import bank, economy
    db.ex("INSERT INTO safe_trip_paid(job_id, user_id, score, amount, created_at) VALUES (?,?,?,?,?)",
          (job["id"], job["user_id"], s, amt, time.time()))
    bank.earn(job["user_id"], amt, f"Safe-trip bonus, job #{job['id']} (drive score {s})", job_id=job["id"])
    economy.post("safe trip bonus", -amt, f"Safe-trip bonus job #{job['id']} ({economy.user_name(job['user_id'])})",
                 job_id=job["id"])
    return amt


@bp.route("/scorecard")
@bp.route("/scorecard/<int:uid>")
@login_required
def page(uid=None):
    me = user()
    uid = uid or me["id"]
    if uid != me["id"] and not can("dispatcher"):
        abort(403)
    who = db.one("SELECT id, display_name, color FROM users WHERE id=?", (uid,))
    if not who:
        abort(404)
    scope = game_scope()               # ATS only / ETS2 only in the top bar: just that game's loads
    s = summary(uid, game=scope)
    team = []
    if can("dispatcher"):
        for u in db.q("SELECT id, display_name, color FROM users WHERE status='active' ORDER BY display_name"):
            t = summary(u["id"], game=scope)
            if t["loads"]:
                team.append({"u": u, "score": t["score"], "loads": t["loads"], "totals": t["totals"]})
        team.sort(key=lambda r: -(r["score"] or 0))
    return render_template("scorecard.html", who=who, s=s, team=team, KINDS=KINDS, grade=grade, own=uid == me["id"],
                           bonus=db.setting_f("safe_trip_bonus", 0), bonus_min=db.setting_f("safe_trip_min", 90))


@bp.route("/jobs/<int:jid>/comment", methods=["POST"])
@login_required(role="dispatcher")
def comment(jid):
    j = db.one("SELECT id, user_id FROM jobs WHERE id=?", (jid,))
    if not j:
        abort(404)
    note = (request.form.get("note") or "").strip()[:280]
    mid = request.form.get("moment", type=int)
    if mid and not db.val("SELECT 1 FROM drive_moments WHERE id=? AND job_id=?", (mid, jid)):
        mid = None
    if not note:
        flash("Write a comment first.", "error")
        return redirect(f"/jobs/{jid}#coaching")
    me = user()
    db.insert("drive_comments", job_id=jid, moment_id=mid, author_id=me["id"], note=note, created_at=time.time())
    if j["user_id"] != me["id"]:
        db.notify(j["user_id"], f"💬 {me['display_name']} commented on your trip #{jid}: {note[:80]}",
                  f"/jobs/{jid}#coaching", "info")
    flash("Comment added.", "success")
    return redirect(f"/jobs/{jid}#coaching")
