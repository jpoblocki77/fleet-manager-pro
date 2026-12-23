"""Driver of the Month: in the last few days of each month the team votes (one vote each, not for yourself,
trainees don't vote) for a member who delivered that month. When the month is over the winner gets XP, a badge
and an achievement, and a Discord post. Vote counts stay hidden until the month closes."""
import calendar
import time

from flask import Blueprint, abort, flash, redirect, render_template, request

from . import db
from .auth import login_required, user

bp = Blueprint("dotm", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS dotm_votes (
    month TEXT NOT NULL, voter_id INTEGER NOT NULL, nominee_id INTEGER NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (month, voter_id));
CREATE TABLE IF NOT EXISTS dotm_winners (
    month TEXT PRIMARY KEY, user_id INTEGER, votes INTEGER NOT NULL DEFAULT 0, decided_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("dotm_on", "1") == "1"


def days():
    try:
        return max(1, min(15, int(float(db.setting("dotm_days", "5") or 5))))
    except ValueError:
        return 5


def window(now=None):
    """{'open', 'month' (YYYY-MM), 'days_left', 'opens' (day of month voting starts)} for the current month."""
    t = time.localtime(now or time.time())
    last = calendar.monthrange(t.tm_year, t.tm_mon)[1]
    opens = last - days() + 1
    return {"open": on() and t.tm_mday >= opens, "month": f"{t.tm_year:04d}-{t.tm_mon:02d}",
            "days_left": last - t.tm_mday + 1, "opens": opens}


def label(month):
    y, m = (int(x) for x in month.split("-"))
    return f"{calendar.month_name[m]} {y}"


def _bounds(month):
    from . import reports
    return reports.month_bounds(month)[:2]


def nominees(month):
    """Members who delivered at least one load that month, with the month's numbers."""
    start, end = _bounds(month)
    from .pages import METRICS
    rows = db.q(f"""SELECT u.id, u.display_name, u.color, COUNT(*) loads, COALESCE(SUM(j.driven_km),0) km,
                    {METRICS['safety'][1]} safety
                    FROM jobs j JOIN users u ON u.id=j.user_id
                    WHERE j.status='delivered' AND j.finished_at>=? AND j.finished_at<? AND u.status!='removed'
                    GROUP BY u.id ORDER BY u.display_name COLLATE NOCASE""", (start, end))  # nosec B608  # fixed SQL fragment
    from . import kudos
    for r in rows:
        r["kudos"] = kudos.month_count(r["id"], start, end)
    return rows


def can_vote(u):
    return bool(u) and u["role"] != "trainee" and u["status"] != "removed"


def my_vote(month, uid):
    return db.val("SELECT nominee_id FROM dotm_votes WHERE month=? AND voter_id=?", (month, uid))


def vote(voter, nominee_id, now=None):
    """Returns (ok, message)."""
    w = window(now)
    if not w["open"]:
        return False, "Voting isn't open right now."
    if not can_vote(voter):
        return False, "Trainees can't vote yet."
    if voter["id"] == nominee_id:
        return False, "You can't vote for yourself."
    if nominee_id not in {n["id"] for n in nominees(w["month"])}:
        return False, "Only members who delivered a load this month can be voted for."
    db.ex("""INSERT INTO dotm_votes(month, voter_id, nominee_id, created_at) VALUES (?,?,?,?)
             ON CONFLICT(month, voter_id) DO UPDATE SET nominee_id=excluded.nominee_id, created_at=excluded.created_at""",
          (w["month"], voter["id"], nominee_id, now or time.time()))
    name = db.val("SELECT display_name FROM users WHERE id=?", (nominee_id,), "")
    return True, f"Your vote for {name} is in. You can change it until voting closes."


def tally(month):
    """[(user_id, votes, loads, first vote at)] best first."""
    start, end = _bounds(month)
    rows = db.q("""SELECT v.nominee_id uid, COUNT(*) votes, MIN(v.created_at) first_at,
                   (SELECT COUNT(*) FROM jobs j WHERE j.user_id=v.nominee_id AND j.status='delivered'
                    AND j.finished_at>=? AND j.finished_at<?) loads
                   FROM dotm_votes v JOIN users u ON u.id=v.nominee_id WHERE v.month=? AND u.status!='removed'
                   GROUP BY v.nominee_id""", (start, end, month))
    return sorted(rows, key=lambda r: (-r["votes"], -r["loads"], r["first_at"]))


def decide(month, now=None):
    """Pick and reward the winner of a finished month, once. Returns the winner's id or None."""
    if db.val("SELECT 1 FROM dotm_winners WHERE month=?", (month,)):
        return None
    t = tally(month)
    if not t:
        return None
    win = t[0]
    db.insert("dotm_winners", month=month, user_id=win["uid"], votes=win["votes"], decided_at=now or time.time())
    from . import economy
    xp = int(db.setting_f("dotm_xp", 500))
    if xp > 0:
        economy.add_xp(win["uid"], xp, f"Driver of the Month {month}")
    db.notify(win["uid"], f"🏆 You're Driver of the Month for {label(month)}!" + (f" (+{xp} XP)" if xp > 0 else ""),
              "/driver-of-the-month", "success")
    economy.check_achievements(win["uid"])
    name = economy.user_name(win["uid"])
    economy.webhook("achievement", f"🏆 Driver of the Month for {label(month)}: **{name}** "
                                   f"({win['votes']} vote{'' if win['votes'] == 1 else 's'})")
    db.audit(None, "driver of the month", f"{label(month)}: {name} (#{win['uid']}), {win['votes']} votes")
    return win["uid"]


def process(now=None):
    """From the background loop: close last month's vote once it's over."""
    from . import reports
    return decide(reports.prev_month(reports.month_key(now)), now)


def wins(uid):
    return [r["month"] for r in db.q("SELECT month FROM dotm_winners WHERE user_id=? ORDER BY month DESC", (uid,))]


def winners(n=12):
    return db.q("""SELECT w.*, u.display_name, u.color FROM dotm_winners w JOIN users u ON u.id=w.user_id
                   ORDER BY w.month DESC LIMIT ?""", (n,))


def banner():
    """For the dashboard: the open vote, or None."""
    w = window()
    if not w["open"]:
        return None
    u = user()
    return dict(w, voted=bool(u and my_vote(w["month"], u["id"])), can=can_vote(u))


@bp.route("/driver-of-the-month")
@login_required
def page():
    w = window()
    u = user()
    return render_template("dotm.html", w=w, label=label(w["month"]), nominees=nominees(w["month"]) if w["open"] else [],
                           mine=my_vote(w["month"], u["id"]), can_vote=can_vote(u), winners=winners(), on=on())


@bp.route("/driver-of-the-month/vote", methods=["POST"])
@login_required
def vote_view():
    try:
        nid = int(request.form.get("nominee", ""))
    except ValueError:
        abort(400)
    ok, msg = vote(user(), nid)
    flash(msg, "success" if ok else "error")
    return redirect("/driver-of-the-month")
