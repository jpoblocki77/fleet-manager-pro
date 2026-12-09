"""Calendar feed (.ics): each member's own link to company events and the deadlines of the loads assigned to them.
The link carries its own token (users.cal_token), never the telemetry agent_token, and a new link turns the old one off."""
import secrets
import time

from flask import Blueprint, Response, abort, flash, redirect, request, url_for

from . import db
from .auth import GAME_LABELS, login_required, user

bp = Blueprint("calfeed", __name__)
EVENT_HOURS = 2


def init():
    have = {r["name"] for r in db.q("PRAGMA table_info(users)")}
    if "cal_token" not in have:
        db.conn().execute("ALTER TABLE users ADD COLUMN cal_token TEXT")
        db.conn().commit()


def token_for(uid, new=False):
    tok = None if new else db.val("SELECT cal_token FROM users WHERE id=?", (uid,))
    if not tok:
        tok = secrets.token_urlsafe(24)
        db.ex("UPDATE users SET cal_token=? WHERE id=?", (tok, uid))
    return tok


def esc(s):
    return (str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n"))


def fold(line):
    """RFC 5545 3.1: lines over 75 octets continue on the next line after a space, never splitting a character."""
    out, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > (75 if not out else 74):
            out.append(cur)
            cur, size = "", 0
        cur += ch
        size += n
    out.append(cur)
    return "\r\n ".join(out)


def stamp(ts):
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))


def build(uid, base):
    u = db.one("SELECT id, game_pref FROM users WHERE id=?", (uid,))
    game = u["game_pref"] if u and u["game_pref"] in ("ats", "ets2") else None
    gq, ga = (" AND game=?", (game,)) if game else ("", ())
    now = time.time()
    company = db.setting("company_name", "Fleet Manager Pro")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Fleet Manager Pro//Calendar//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:" + esc(company), "X-PUBLISHED-TTL:PT1H"]
    host = (request.host or "fleetmanager").split(":")[0]
    events = db.q("SELECT * FROM events WHERE status!='cancelled' AND start_at BETWEEN ? AND ?" + gq +  # nosec B608  # fixed column names; values are ? parameters
                  " ORDER BY start_at", (now - 30 * 86400, now + 366 * 86400) + ga)
    for e in events:
        where = " → ".join(x for x in (e["departure"], e["destination"]) if x)
        desc = "\n".join(x for x in (e["description"], f"{e['kind'].title()} · {GAME_LABELS.get(e['game'], e['game'])}"
                                     + (f" · {e['server']}" if e["server"] else ""),
                                     f"Meet-up: {e['meetup']}" if e["meetup"] else "", f"{base}/events/{e['id']}") if x)
        lines += ["BEGIN:VEVENT", f"UID:event-{e['id']}@{host}", "DTSTAMP:" + stamp(now),
                  "DTSTART:" + stamp(e["start_at"]), "DTEND:" + stamp(e["start_at"] + EVENT_HOURS * 3600),
                  "SUMMARY:" + esc(e["title"]), "DESCRIPTION:" + esc(desc), f"URL:{base}/events/{e['id']}"]
        if where:
            lines.append("LOCATION:" + esc(where))
        lines.append("END:VEVENT")
    loads = db.q("SELECT * FROM contracts WHERE assigned_user_id=? AND status='assigned' AND deadline IS NOT NULL" + gq +  # nosec B608
                 " ORDER BY deadline", (uid,) + ga)
    for c in loads:
        route = " → ".join(x for x in (c["source_city"], c["destination_city"]) if x)
        lines += ["BEGIN:VEVENT", f"UID:load-{c['id']}@{host}", "DTSTAMP:" + stamp(now),
                  "DTSTART:" + stamp(c["deadline"] - 3600), "DTEND:" + stamp(c["deadline"]),
                  "SUMMARY:" + esc(f"Load due: {c['cargo'] or c['title']} → {c['destination_city']}"),
                  "DESCRIPTION:" + esc(f"Dispatch #{c['id']}: {route}\n{base}/dispatch"), f"URL:{base}/dispatch",
                  "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + esc("Load due in 2 hours"), "TRIGGER:-PT1H", "END:VALARM",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(x) for x in lines) + "\r\n"


@bp.route("/calendar/<token>.ics")
def feed(token):
    if len(token) < 20 or len(token) > 64:
        abort(404)
    uid = db.val("SELECT id FROM users WHERE cal_token=? AND status!='removed'", (token,))
    if not uid:
        abort(404)
    body = build(uid, request.host_url.rstrip("/"))
    return Response(body, mimetype="text/calendar", headers={
        "Content-Disposition": "inline; filename=fleet-calendar.ics", "Cache-Control": "private, max-age=300",
        "X-Robots-Tag": "noindex"})


@bp.route("/calendar/new-link", methods=["POST"])
@login_required
def new_link():
    token_for(user()["id"], new=True)
    db.audit(user()["id"], "calendar link", "made a new calendar link; the old one no longer works")
    flash("New calendar link made. The old link no longer works; add the new one to your calendar.", "success")
    return redirect(url_for("pages.events") + "#cal-feed")
