"""Company polls: someone with the Polls permission (Settings > Roles) asks a question with 2 to 8 answers; every
active member gets one vote, which they can change while the poll is open. Results show once you've voted or the
poll has closed. Polls close by themselves after 1 to 30 days (the background tick), and everyone is told the
result; a Discord post is optional per poll, and is sent only while "Post announcements, events and contracts" is on
in Settings > Discord (the same switch as announcements).

An anonymous poll never shows who voted for what, to anyone. On an ordinary poll the people who manage polls see
each answer's voters once results show."""
import json
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import login_required, user

bp = Blueprint("polls", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY, question TEXT NOT NULL, options TEXT NOT NULL, created_by INTEGER,
    created_at REAL NOT NULL, closes_at REAL NOT NULL, closed_at REAL, post_discord INTEGER NOT NULL DEFAULT 0,
    anonymous INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS poll_votes (
    poll_id INTEGER NOT NULL, user_id INTEGER NOT NULL, option INTEGER NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (poll_id, user_id));
"""

MAX_OPTIONS = 8
OPTION_LEN = 80
QUESTION_LEN = 200


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "anonymous" not in {r[1] for r in c.execute("PRAGMA table_info(polls)")}:
        c.execute("ALTER TABLE polls ADD COLUMN anonymous INTEGER NOT NULL DEFAULT 0")
    c.commit()


def voters(p):
    """Names who picked each answer, in answer order; empty for an anonymous poll."""
    if p["anonymous"]:
        return []
    out = [[] for _ in options(p)]
    for r in db.q("SELECT v.option, u.display_name FROM poll_votes v JOIN users u ON u.id=v.user_id "
                  "WHERE v.poll_id=? ORDER BY u.display_name COLLATE NOCASE", (p["id"],)):
        if 0 <= r["option"] < len(out):
            out[r["option"]].append(r["display_name"])
    return out


def options(p):
    try:
        o = json.loads(p["options"] or "[]")
        return [str(x) for x in o] if isinstance(o, list) else []
    except ValueError:
        return []


def is_open(p, now=None):
    return not p["closed_at"] and p["closes_at"] > (now or time.time())


def results(pid):
    """[(option text, votes, percent)], with the total."""
    p = db.one("SELECT * FROM polls WHERE id=?", (pid,))
    opts = options(p) if p else []
    counts = {r["option"]: r["n"] for r in db.q("SELECT option, COUNT(*) n FROM poll_votes WHERE poll_id=? GROUP BY option", (pid,))}
    total = sum(counts.values())
    return [(o, counts.get(i, 0), round(100 * counts.get(i, 0) / total) if total else 0) for i, o in enumerate(opts)], total


def my_vote(pid, uid):
    return db.val("SELECT option FROM poll_votes WHERE poll_id=? AND user_id=?", (pid, uid), None)


def banner(uid=None):
    """Open polls this member hasn't voted in, for the dashboard."""
    uid = uid or (user() or {}).get("id")
    if not uid:
        return []
    return db.q("SELECT id, question, closes_at FROM polls WHERE closed_at IS NULL AND closes_at>? AND id NOT IN "
                "(SELECT poll_id FROM poll_votes WHERE user_id=?) ORDER BY closes_at", (time.time(), uid))


def _active_members():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE status='active'")]


def _winner_text(p):
    rows, total = results(p["id"])
    if not total:
        return "no votes"
    top = max(r[1] for r in rows)
    winners = [r[0] for r in rows if r[1] == top]
    pct = rows[[r[0] for r in rows].index(winners[0])][2]
    if len(winners) > 1:
        return "a tie between " + ", ".join(f'"{w}"' for w in winners) + f" ({top} votes each)"
    return f'"{winners[0]}" with {top} of {total} votes ({pct}%)'


def close(pid, now=None):
    """Close one poll, tell everyone the result. Returns False when it was already closed."""
    from . import economy
    now = now or time.time()
    cur = db.conn().execute("UPDATE polls SET closed_at=? WHERE id=? AND closed_at IS NULL", (now, pid))
    db.conn().commit()
    if not cur.rowcount:
        return False
    p = db.one("SELECT * FROM polls WHERE id=?", (pid,))
    result = _winner_text(p)
    for uid in _active_members():
        db.notify(uid, f"📊 Poll closed: {p['question'][:80]}: {result}", f"/polls#poll-{pid}", "poll")
    if p["post_discord"]:   # the announcements switch (webhook_on_event) decides whether it goes out
        economy.webhook("event", f"📊 Poll result: {p['question']}\nWinner: {result}")
    return True


def process(now=None):
    """Background tick: close polls whose time is up. Returns how many it closed."""
    now = now or time.time()
    n = 0
    for p in db.q("SELECT id FROM polls WHERE closed_at IS NULL AND closes_at<=?", (now,)):
        n += bool(close(p["id"], now))
    return n


@bp.route("/polls")
@login_required
def page():
    me = user()
    now = time.time()
    rows = db.q("SELECT p.*, u.display_name AS by_name FROM polls p LEFT JOIN users u ON u.id=p.created_by "
                "ORDER BY (p.closed_at IS NULL AND p.closes_at>?) DESC, p.created_at DESC LIMIT 100", (now,))
    manage = perms.has("polls")
    polls = []
    for p in rows:
        mine = my_vote(p["id"], me["id"])
        res, total = results(p["id"])
        open_ = is_open(p, now)
        show = (not open_) or mine is not None or manage
        polls.append({**dict(p), "opts": options(p), "open": open_, "mine": mine, "res": res, "total": total,
                      "show": show, "who": voters(p) if show and manage else [],
                      "days_left": max(0, int((p["closes_at"] - now) // 86400))})
    return render_template("polls.html", polls=polls, manage=manage)


@bp.route("/polls/new", methods=["POST"])
@login_required
def create():
    if not perms.has("polls"):
        abort(403)
    f = request.form
    q = (f.get("question") or "").strip()[:QUESTION_LEN]
    opts = []
    for line in (f.get("options") or "").splitlines():
        line = line.strip()[:OPTION_LEN]
        if line and line not in opts:
            opts.append(line)
    try:
        days = max(1, min(30, int(f.get("days") or 7)))
    except ValueError:
        days = 7
    if not q:
        flash("Write the question.", "error")
        return redirect(url_for("polls.page"))
    if not 2 <= len(opts) <= MAX_OPTIONS:
        flash(f"Give 2 to {MAX_OPTIONS} different answers, one per line.", "error")
        return redirect(url_for("polls.page"))
    now = time.time()
    me = user()
    pid = db.insert("polls", question=q, options=json.dumps(opts), created_by=me["id"], created_at=now,
                    closes_at=now + days * 86400, post_discord=1 if f.get("post_discord") == "1" else 0,
                    anonymous=1 if f.get("anonymous") == "1" else 0)
    db.audit(me["id"], "start poll", q[:100])
    for uid in _active_members():
        if uid != me["id"]:
            db.notify(uid, f"📊 New poll: {q[:100]}", f"/polls#poll-{pid}", "poll")
    flash("Poll started. Everyone has been told.", "success")
    return redirect(url_for("polls.page") + f"#poll-{pid}")


@bp.route("/polls/<int:pid>/vote", methods=["POST"])
@login_required
def vote(pid):
    p = db.one("SELECT * FROM polls WHERE id=?", (pid,)) or abort(404)
    if not is_open(p):
        flash("That poll has closed.", "error")
        return redirect(url_for("polls.page") + f"#poll-{pid}")
    try:
        opt = int(request.form.get("option", ""))
    except ValueError:
        abort(400)
    if not 0 <= opt < len(options(p)):
        abort(400)
    me = user()
    db.ex("INSERT INTO poll_votes(poll_id, user_id, option, created_at) VALUES(?,?,?,?) "
          "ON CONFLICT(poll_id, user_id) DO UPDATE SET option=excluded.option, created_at=excluded.created_at",
          (pid, me["id"], opt, time.time()))
    flash("Vote saved.", "success")
    return redirect(url_for("polls.page") + f"#poll-{pid}")


@bp.route("/polls/<int:pid>/close", methods=["POST"])
@login_required
def close_now(pid):
    if not perms.has("polls"):
        abort(403)
    db.one("SELECT id FROM polls WHERE id=?", (pid,)) or abort(404)
    if close(pid):
        db.audit(user()["id"], "close poll", str(pid))
        flash("Poll closed. Everyone has been told the result.", "success")
    return redirect(url_for("polls.page") + f"#poll-{pid}")


@bp.route("/polls/<int:pid>/delete", methods=["POST"])
@login_required
def delete(pid):
    if not perms.has("polls"):
        abort(403)
    p = db.one("SELECT question FROM polls WHERE id=?", (pid,)) or abort(404)
    db.ex("DELETE FROM poll_votes WHERE poll_id=?", (pid,))
    db.ex("DELETE FROM polls WHERE id=?", (pid,))
    db.audit(user()["id"], "delete poll", p["question"][:100])
    flash("Poll deleted.", "success")
    return redirect(url_for("polls.page"))
