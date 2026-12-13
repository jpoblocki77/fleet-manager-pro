"""Quarterly performance reviews: a Manager scores a driver 1-5 on safety, on-time delivery and fuel, adds a note.

The form starts from scores worked out from the quarter's delivered loads (suggest()), which the Manager can change.
One review per driver per quarter: saving again replaces it. The driver and Managers see the reviews on the profile.
"""
import time

from flask import Blueprint, abort, flash, redirect, request, url_for

from . import db, perms
from .auth import can, login_required, role_level, user

bp = Blueprint("reviews", __name__)
AREAS = (("safety", "Safety"), ("ontime", "On time"), ("fuel", "Fuel"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS perf_reviews (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, by_id INTEGER, quarter TEXT NOT NULL,
    safety INTEGER NOT NULL, ontime INTEGER NOT NULL, fuel INTEGER NOT NULL, overall REAL NOT NULL,
    note TEXT DEFAULT '', created_at REAL NOT NULL, UNIQUE(user_id, quarter));
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def quarter_key(now=None):
    t = time.localtime(now or time.time())
    return f"{t.tm_year}-Q{(t.tm_mon - 1) // 3 + 1}"


def quarter_bounds(q):
    """(start, end) epoch seconds, local time, of a 'YYYY-Qn' key."""
    y, n = int(q[:4]), int(q[-1])
    start = time.mktime((y, 3 * (n - 1) + 1, 1, 0, 0, 0, 0, 0, -1))
    end = time.mktime((y + (n == 4), 1 if n == 4 else 3 * n + 1, 1, 0, 0, 0, 0, 0, -1))
    return start, end


def quarter_label(q):
    return f"Q{q[-1]} {q[:4]}"


def _band(x, cuts):
    """5 for x at or above cuts[0], down to 1 below cuts[-1]."""
    for i, c in enumerate(cuts):
        if x >= c:
            return 5 - i
    return 1


def suggest(uid, q=None):
    """{loads, safety, ontime, fuel, overall, avg_score, late, l_per_100} from the quarter's delivered loads."""
    q = q or quarter_key()
    s, e = quarter_bounds(q)
    where = "status='delivered' AND COALESCE(finished_at, started_at)>=? AND COALESCE(finished_at, started_at)<?"
    rows = db.q(f"SELECT score, game_time_end, game_time_deadline, fuel_used, "  # nosec B608  # where is a fixed string
                f"COALESCE(NULLIF(driven_km,0), planned_km) km FROM jobs WHERE user_id=? AND {where}", (uid, s, e))
    out = {"quarter": q, "loads": len(rows)}
    if not rows:
        return dict(out, safety=3, ontime=3, fuel=3, overall=3.0, avg_score=None, late=0, l_per_100=None)
    avg = sum(r["score"] or 0 for r in rows) / len(rows)
    late = sum(1 for r in rows if r["game_time_deadline"] and r["game_time_end"] and r["game_time_end"] > r["game_time_deadline"])
    on = 1 - late / len(rows)
    fuel, km = sum(r["fuel_used"] or 0 for r in rows), sum(r["km"] or 0 for r in rows)
    mine = fuel / km * 100 if fuel > 0 and km > 0 else None
    team = db.one(f"SELECT SUM(fuel_used) f, SUM(COALESCE(NULLIF(driven_km,0), planned_km)) km FROM jobs "  # nosec B608  # where is a fixed string
                  f"WHERE fuel_used>0 AND {where}", (s, e))
    team = team["f"] / team["km"] * 100 if team and team["f"] and team["km"] else None
    fuel_score = _band(team / mine, (1.1, 1.0, 0.9, 0.8)) if mine and team else 3   # better than the fleet: higher
    out.update(safety=_band(avg, (95, 85, 70, 55)), ontime=_band(on, (0.98, 0.9, 0.8, 0.65)), fuel=fuel_score,
               avg_score=round(avg, 1), late=late, l_per_100=round(mine, 1) if mine else None)
    out["overall"] = round((out["safety"] + out["ontime"] + out["fuel"]) / 3, 1)
    return out


def history(uid):
    return db.q("SELECT r.*, u.display_name by_name FROM perf_reviews r LEFT JOIN users u ON u.id=r.by_id "
                "WHERE r.user_id=? ORDER BY r.quarter DESC LIMIT 12", (uid,))


def save(by, uid, form, q=None):
    """Save (or replace) this quarter's review. Returns (ok, message)."""
    from . import economy
    q = q or quarter_key()
    scores = {}
    for k, label in AREAS:
        v = str(form.get(k, "")).strip()
        if not v.isdecimal() or not 1 <= int(v) <= 5:
            return False, f"{label} is a score from 1 to 5."
        scores[k] = int(v)
    note = (form.get("note") or "").strip()[:1000]
    overall = round(sum(scores.values()) / len(scores), 1)
    db.ex("INSERT INTO perf_reviews (user_id, by_id, quarter, safety, ontime, fuel, overall, note, created_at) "
          "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id, quarter) DO UPDATE SET by_id=excluded.by_id, "
          "safety=excluded.safety, ontime=excluded.ontime, fuel=excluded.fuel, overall=excluded.overall, "
          "note=excluded.note, created_at=excluded.created_at",
          (uid, by, q, scores["safety"], scores["ontime"], scores["fuel"], overall, note, time.time()))
    db.notify(uid, f"📋 {economy.user_name(by)} wrote your {quarter_label(q)} review: {overall:g} out of 5.",
              f"/drivers/{uid}#reviews")
    db.audit(by, "performance review", f"user #{uid} {q} {overall:g}")
    return True, f"{quarter_label(q)} review saved for {economy.user_name(uid)}."


@bp.route("/drivers/<int:uid>/review", methods=["POST"])
@login_required(role="admin")
def review_view(uid):
    me = user()
    p = db.one("SELECT id, role, status FROM users WHERE id=?", (uid,)) or abort(404)
    if p["id"] == me["id"] or not (me["role"] == "owner" or role_level(me["role"]) > role_level(p["role"])):
        abort(403)                          # not your own review, and only for someone you outrank
    if p["status"] == "removed":
        abort(404)
    ok, msg = save(me["id"], uid, request.form)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.driver_profile", uid=uid) + "#reviews")


def visible(uid):
    return user()["id"] == uid or can("admin") or perms.has("reviews")


def can_write(p):
    """The signed-in member may review p (someone they outrank, not themself)."""
    me = user()
    return bool(perms.has("reviews") and p and p["id"] != me["id"] and p.get("status") != "removed" and
                (me["role"] == "owner" or role_level(me["role"]) > role_level(p["role"])))
