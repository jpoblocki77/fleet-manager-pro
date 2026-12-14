"""The weekly company newsletter (2.2.07).

Early each week the background loop writes a draft about the week that just ended: loads and distance, the top
drivers, the safest driver, achievements, new members, roadside news and rival news. The Owner (or a Manager) can add
a note and publish it; a draft not published within newsletter_hold_h hours is published as it is. Publishing tells
every member and, only when newsletter_discord is on, posts a short version to Discord (never any money). The money
section (revenue, profit, balance) is kept in the issue but shown to admins only.
"""
import json
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db
from .auth import can, login_required, user

bp = Blueprint("newsletter", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS newsletter_issues (
    id INTEGER PRIMARY KEY, week TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, body TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'draft', published_at REAL, published_by INTEGER);
"""
DAY = 86400
WEEK = 7 * DAY
NOTE_MAX = 2000


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("newsletter_on", "1") != "0"


def week_key(t):
    import datetime as dt
    iso = dt.date.fromtimestamp(t).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def week_bounds(now):
    """[start, end) of the ISO week before the one `now` is in, local time."""
    lt = time.localtime(now)
    monday = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - lt.tm_wday, 0, 0, 0, 0, 1, -1))
    return monday - WEEK, monday


def _safe(fn, default):
    try:
        return fn()
    except Exception:  # noqa: BLE001  # one section failing must not stop the issue
        import logging
        logging.getLogger("fmpro.newsletter").exception("newsletter section failed")
        return default


def build(now=None):
    """The issue for last week, as a dict (not saved)."""
    from . import reports
    now = now or time.time()
    start, end = week_bounds(now)
    jt = _safe(lambda: reports.job_totals(start, end), {})
    top = db.q("""SELECT u.id, u.display_name, u.color, COUNT(*) loads,
                  COALESCE(SUM(COALESCE(NULLIF(j.driven_km,0), j.planned_km, 0)),0) km
                  FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered' AND j.finished_at>=?
                  AND j.finished_at<? GROUP BY u.id ORDER BY loads DESC, km DESC LIMIT 5""", (start, end))

    def safest():
        from . import scorecard
        best = None
        for t in top:
            s = scorecard.summary(t["id"], days=7, now=end)
            if s["score"] is not None and (best is None or s["score"] > best["score"]):
                best = {"id": t["id"], "display_name": t["display_name"], "color": t["color"], "score": s["score"]}
        return best

    names = {a[0]: (a[1], a[3]) for a in _safe(lambda: __import__(f"{__package__}.economy",
                                                                    fromlist=["x"]).ACHIEVEMENTS, [])}
    ach = [{"name": r["display_name"], "title": names.get(r["code"], (r["code"], "🏅"))[0],
            "icon": names.get(r["code"], ("", "🏅"))[1]}
           for r in db.q("""SELECT a.code, u.display_name FROM user_achievements a JOIN users u ON u.id=a.user_id
                            WHERE a.earned_at>=? AND a.earned_at<? ORDER BY a.earned_at LIMIT 20""", (start, end))]
    joined = [r["display_name"] for r in db.q("SELECT display_name FROM users WHERE created_at>=? AND created_at<? "
                                              "AND status!='removed' ORDER BY created_at", (start, end))]
    roadside = _safe(lambda: db.q("SELECT kind, result, COUNT(*) n FROM roadside_events WHERE created_at>=? AND "
                                  "created_at<? GROUP BY kind, result", (start, end)), [])
    rivals = _safe(lambda: db.q("SELECT name, status FROM rivals WHERE (broke_at>=? AND broke_at<?) OR "
                                "(ended_at>=? AND ended_at<?)", (start, end, start, end)), [])
    money = _safe(lambda: {**{k: v for k, v in reports.ledger_totals(start, end).items() if k != "income"
                              and k != "expense"}, "revenue": jt.get("revenue", 0)}, {})
    return {"week": week_key(start), "start": start, "end": end,
            "loads": jt.get("loads", 0), "km": round(jt.get("km", 0) or 0, 1), "clean": jt.get("clean", 0),
            "top": [dict(t) for t in top], "safest": _safe(safest, None), "achievements": ach, "joined": joined,
            "roadside": roadside, "rivals": rivals, "money": money,
            "safety_rating": db.setting("safety_rating", "") if db.setting("roadside_on", "1") != "0" else ""}


def draft(now=None):
    """Write last week's draft once. Returns its id, or None when it exists already."""
    now = now or time.time()
    body = build(now)
    if db.val("SELECT 1 FROM newsletter_issues WHERE week=?", (body["week"],)):
        return None
    cur = db.conn().execute("INSERT OR IGNORE INTO newsletter_issues(week, created_at, body, status) VALUES (?,?,?,?)",
                            (body["week"], now, json.dumps(body), "draft"))
    db.conn().commit()
    if cur.rowcount != 1:
        return None
    iid = cur.lastrowid
    for m in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(m["id"], f"📰 The newsletter for {body['week']} is ready. Add a note and publish it, or it goes out "
                           f"as it is in {int(db.setting_f('newsletter_hold_h', 48))} hours.", f"/newsletter/{iid}", "info")
    return iid


def discord_text(issue, body):
    lines = [f"📰 **{db.setting('company_name') or 'Company'} weekly, {issue['week']}**",
             f"{body['loads']} loads delivered."]
    if body["top"]:
        lines.append("Top drivers: " + ", ".join(f"{t['display_name']} ({t['loads']})" for t in body["top"][:3]))
    if body.get("safest"):
        lines.append(f"Safest driver: {body['safest']['display_name']} ({body['safest']['score']})")
    if body["joined"]:
        lines.append("Welcome " + ", ".join(body["joined"][:5]) + "!")
    return "\n".join(lines)


def publish(iid, uid=None, now=None):
    now = now or time.time()
    cur = db.conn().execute("UPDATE newsletter_issues SET status='published', published_at=?, published_by=? "
                            "WHERE id=? AND status='draft'", (now, uid, iid))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, "That issue is already out."
    issue = db.one("SELECT * FROM newsletter_issues WHERE id=?", (iid,))
    body = json.loads(issue["body"])
    for m in db.q("SELECT id FROM users WHERE status='active'"):
        db.notify(m["id"], f"📰 The company newsletter for {issue['week']} is out.", f"/newsletter/{iid}", "info")
    if db.setting("newsletter_discord", "0") == "1":
        from . import economy
        economy.webhook("newsletter", discord_text(issue, body))
    if uid:
        db.audit(uid, "newsletter published", issue["week"])
    return True, f"The newsletter for {issue['week']} is out."


def process(now=None):
    """From the background loop: write last week's draft, publish drafts past their hold."""
    if not on():
        return None
    now = now or time.time()
    made = draft(now)
    hold = db.setting_f("newsletter_hold_h", 48) * 3600
    for d in db.q("SELECT id FROM newsletter_issues WHERE status='draft' AND created_at<=?", (now - hold,)):
        publish(d["id"], None, now)
    return made


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/newsletter")
@login_required
def archive():
    admin = can("admin")
    rows = db.q("SELECT id, week, status, published_at, created_at FROM newsletter_issues "
                + ("" if admin else "WHERE status='published' ") + "ORDER BY week DESC LIMIT 60")  # nosec B608  # fixed SQL
    return render_template("newsletter.html", rows=rows, issue=None, on=on(), admin=admin)


@bp.route("/newsletter/<int:iid>")
@login_required
def issue_view(iid):
    issue = db.one("SELECT * FROM newsletter_issues WHERE id=?", (iid,))
    admin = can("admin")
    if not issue or (issue["status"] != "published" and not admin):
        abort(404)
    body = json.loads(issue["body"])
    if not admin:
        body.pop("money", None)
    return render_template("newsletter.html", rows=None, issue=issue, b=body, on=on(), admin=admin,
                           note_max=NOTE_MAX)


@bp.route("/newsletter/<int:iid>/note", methods=["POST"])
@login_required(role="admin")
def note_view(iid):
    issue = db.one("SELECT * FROM newsletter_issues WHERE id=?", (iid,))
    if not issue:
        abort(404)
    if issue["status"] != "draft":
        flash("A published issue can't be changed.", "error")
    else:
        db.update("newsletter_issues", iid, note=(request.form.get("note") or "").strip()[:NOTE_MAX])
        if request.form.get("publish") == "1":
            ok, msg = publish(iid, user()["id"])
            flash(msg, "success" if ok else "error")
        else:
            flash("Note saved.", "success")
    return redirect(url_for("newsletter.issue_view", iid=iid))
