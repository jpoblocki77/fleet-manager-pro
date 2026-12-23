"""Kudos: a short thank-you from one member to another, on a delivered load or on their profile.
At most DAILY a day per giver, one per load, never to yourself. Shows on profiles and the leaderboard."""
import time

from flask import Blueprint, abort, flash, redirect, request

from . import db
from .auth import login_required, user

bp = Blueprint("kudos", __name__)
DAILY = 5
NOTE_MAX = 140

SCHEMA = """
CREATE TABLE IF NOT EXISTS kudos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, from_id INTEGER NOT NULL, to_id INTEGER NOT NULL, job_id INTEGER,
    note TEXT DEFAULT '', created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS kudos_job ON kudos(from_id, job_id) WHERE job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS kudos_to ON kudos(to_id, created_at);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def day_start(now=None):
    """Midnight today on this PC's clock."""
    t = time.localtime(now or time.time())
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def left_today(uid, now=None):
    n = db.val("SELECT COUNT(*) FROM kudos WHERE from_id=? AND created_at>=?", (uid, day_start(now)), 0) or 0
    return max(0, DAILY - n)


def give(from_id, to_id, note="", job_id=None, now=None):
    """Returns (ok, message)."""
    note = " ".join((note or "").split())[:NOTE_MAX]
    if from_id == to_id:
        return False, "You can't give yourself kudos."
    to = db.one("SELECT id, display_name FROM users WHERE id=? AND status!='removed'", (to_id,))
    if not to:
        return False, "That member wasn't found."
    if job_id is not None:
        j = db.one("SELECT id, user_id, status FROM jobs WHERE id=?", (job_id,))
        if not j or j["user_id"] != to_id or j["status"] != "delivered":
            return False, "Kudos can only go on a delivered load."
        if db.val("SELECT 1 FROM kudos WHERE from_id=? AND job_id=?", (from_id, job_id)):
            return False, "You already gave kudos for this load."
    if left_today(from_id, now) <= 0:
        return False, f"You can give {DAILY} kudos a day. Try again tomorrow."
    db.insert("kudos", from_id=from_id, to_id=to_id, job_id=job_id, note=note, created_at=now or time.time())
    who = db.val("SELECT display_name FROM users WHERE id=?", (from_id,), "Someone")
    db.notify(to_id, f"👏 Kudos from {who}" + (f": {note}" if note else "") + (f" (load #{job_id})" if job_id else ""),
              f"/jobs/{job_id}" if job_id else f"/drivers/{to_id}", "success")
    from . import economy
    economy.check_achievements(to_id)
    return True, f"Kudos sent to {to['display_name']}."


def count(uid):
    return db.val("SELECT COUNT(*) FROM kudos WHERE to_id=?", (uid,), 0) or 0


def recent(uid, n=5):
    return db.q("""SELECT k.*, u.display_name from_name FROM kudos k JOIN users u ON u.id=k.from_id
                   WHERE k.to_id=? ORDER BY k.created_at DESC LIMIT ?""", (uid, n))


def given_on(from_id, job_id):
    return bool(db.val("SELECT 1 FROM kudos WHERE from_id=? AND job_id=?", (from_id, job_id)))


def on_job(job_id):
    return db.val("SELECT COUNT(*) FROM kudos WHERE job_id=?", (job_id,), 0) or 0


def top(since, n=5):
    return db.q("""SELECT u.id, u.display_name, u.color, COUNT(*) n FROM kudos k JOIN users u ON u.id=k.to_id
                   WHERE k.created_at>=? AND u.status!='removed' GROUP BY u.id ORDER BY n DESC, MAX(k.created_at) ASC
                   LIMIT ?""", (since, n))


def month_count(uid, start, end):
    return db.val("SELECT COUNT(*) FROM kudos WHERE to_id=? AND created_at>=? AND created_at<?", (uid, start, end), 0) or 0


@bp.route("/kudos", methods=["POST"])
@login_required
def give_view():
    try:
        to_id = int(request.form.get("to", ""))
        job_id = int(request.form["job"]) if request.form.get("job") else None
    except ValueError:
        abort(400)
    ok, msg = give(user()["id"], to_id, request.form.get("note", ""), job_id)
    flash(msg, "success" if ok else "error")
    back = f"/jobs/{job_id}" if job_id else f"/drivers/{to_id}"
    return redirect(back + "#kudos")
