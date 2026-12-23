"""Play sessions: each stretch of time a driver had the game running with a truck (a gap of 30 minutes or more starts a
new one), what happened in it, and a ready-to-copy episode summary ("Day 12: ...") for a video description or Discord.

Sessions are kept in their own table as telemetry comes in (the fuel readings it is built from are only kept a while).
"""
import time

from flask import Blueprint, abort, render_template, request

from . import db
from .auth import can, login_required, user

bp = Blueprint("sessions", __name__)
GAP = 30 * 60                      # seconds without the game: the session ended
MIN_LEN = 5 * 60                   # shorter, with nothing delivered: not shown
KM_PER_MI = 1.609344
SCHEMA = """
CREATE TABLE IF NOT EXISTS play_sessions (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, game TEXT DEFAULT '', start REAL NOT NULL, end REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_play_sessions ON play_sessions(user_id, start);
"""


def init():
    db.conn().executescript(SCHEMA)
    if not db.val("SELECT 1 FROM play_sessions LIMIT 1") and db.val("SELECT 1 FROM fluid_samples LIMIT 1"):
        backfill()


def backfill():
    """Sessions from the fuel readings still kept (first run of a version with sessions)."""
    for u in db.q("SELECT DISTINCT user_id FROM fluid_samples"):
        rows = db.q("SELECT t, game FROM fluid_samples WHERE user_id=? ORDER BY t", (u["user_id"],))
        start = end = None
        game = ""
        for r in rows:
            if end is not None and r["t"] - end > GAP:
                db.insert("play_sessions", user_id=u["user_id"], game=game, start=start, end=end)
                start = None
            if start is None:
                start, game = r["t"], r["game"] or ""
            end = r["t"]
        if start is not None:
            db.insert("play_sessions", user_id=u["user_id"], game=game, start=start, end=end)


def touch(uid, t=None, game=""):
    """The driver is in the game now: extend their session, or start a new one after a gap (every 15 s, indexed)."""
    t = t or time.time()
    r = db.one("SELECT id, start, end FROM play_sessions WHERE user_id=? ORDER BY end DESC LIMIT 1", (uid,))
    if r and r["start"] <= t <= r["end"]:
        return                                      # a late reading inside the session already kept
    if r and 0 <= t - r["end"] <= GAP:
        db.ex("UPDATE play_sessions SET end=? WHERE id=?", (t, r["id"]))
    else:
        db.insert("play_sessions", user_id=uid, game=game or "", start=t, end=t)


def _imperial(uid):
    pref = db.val("SELECT game_pref FROM users WHERE id=?", (uid,), "both")
    if pref == "ets2":
        return False
    return (db.setting("units", "imperial") or "imperial") == "imperial"


def listing(uid, limit=20):
    """The driver's sessions, newest first, each with its Day number and what happened."""
    rows = db.q("SELECT * FROM play_sessions WHERE user_id=? ORDER BY start", (uid,))
    out, day = [], 0
    for s in rows:
        jobs = db.q("""SELECT * FROM jobs WHERE user_id=? AND status IN ('delivered','pending_review')
                       AND COALESCE(finished_at, started_at) BETWEEN ? AND ?
                       ORDER BY COALESCE(finished_at, started_at)""", (uid, s["start"], s["end"] + 600))
        if s["end"] - s["start"] < MIN_LEN and not jobs:
            continue
        day += 1
        out.append(dict(s, day=day, jobs=jobs))
    out = out[-limit:][::-1]
    for s in out:
        s.update(summary(uid, s))
    return out


def summary(uid, s):
    jobs = s["jobs"]
    imp = _imperial(uid)
    unit, per = ("mi", KM_PER_MI) if imp else ("km", 1.0)
    cur = db.setting("currency", "$") or "$"
    km = sum((j["driven_km"] or j["planned_km"] or 0) for j in jobs)
    rev = sum(j["revenue"] or 0 for j in jobs)
    profit = sum(j["profit"] or 0 for j in jobs)
    fines = sum(j["fines"] or 0 for j in jobs)
    tolls = sum(j["tolls"] or 0 for j in jobs)
    xp = sum(j["xp"] or 0 for j in jobs)
    fuel = db.val("SELECT COALESCE(SUM(cost),0) FROM fuel_fills WHERE user_id=? AND t BETWEEN ? AND ?", (uid, s["start"], s["end"] + 60), 0)
    mins = max(0, round((s["end"] - s["start"]) / 60))
    stops = []
    for j in jobs:
        for c in (j["source_city"], j["destination_city"]):
            if c and (not stops or stops[-1] != c):
                stops.append(c)
    name = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "")
    when = time.strftime("%b %d, %Y", time.localtime(s["start"]))
    lines = [f"Day {s['day']}: " + (" → ".join(stops) if stops else "Free roam") + f" ({when})"]
    if jobs:
        lines.append(f"{len(jobs)} load{'s' if len(jobs) != 1 else ''}, {km / per:,.0f} {unit}, {mins // 60}h {mins % 60:02d}m behind the wheel")
        for i, j in enumerate(jobs, 1):
            mass = j["cargo_mass"] or 0
            m = f"{mass * 2.20462:,.0f} lb" if imp else f"{mass / 1000:,.1f} t"
            lines.append(f"  {i}. {j['cargo'] or 'Cargo'}{' (' + m + ')' if mass else ''}: {j['source_city']} → {j['destination_city']}, "
                         f"{cur}{(j['revenue'] or 0):,.0f}" + (f", {(j['cargo_damage'] or 0) * 100:.1f}% damage" if (j["cargo_damage"] or 0) >= 0.005 else ""))
        lines.append(f"Earned {cur}{rev:,.0f} · profit {cur}{profit:,.0f}" + (f" · fuel {cur}{fuel:,.0f}" if fuel else "")
                     + (f" · tolls {cur}{tolls:,.0f}" if tolls else "") + (f" · fines {cur}{fines:,.0f}" if fines else "")
                     + (f" · {xp:,} XP" if xp else ""))
    else:
        lines.append(f"{mins // 60}h {mins % 60:02d}m on the road, no loads delivered.")
    lines.append(f"Driver: {name} · {db.setting('company_name', '') or 'Fleet Manager Pro'}")
    return {"minutes": mins, "km": km, "dist": km / per, "unit": unit, "revenue": rev, "profit": profit, "fines": fines,
            "fuel": fuel, "stops": stops, "text": "\n".join(lines)}


@bp.route("/sessions")
@login_required
def page():
    me = user()
    pick = request.args.get("driver", "")
    uid = me["id"]
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        if not can("admin"):
            abort(403)
        uid = int(pick[:9])
    who = db.one("SELECT id, display_name FROM users WHERE id=?", (uid,)) or abort(404)
    people = db.q("SELECT id, display_name FROM users WHERE status!='removed' AND username!='former-drivers' "
                  "ORDER BY display_name COLLATE NOCASE") if can("admin") else []
    return render_template("sessions.html", who=who, people=people, sessions=listing(uid))
