"""Company handbook with sign-off: the Owner writes the company's rules; every member reads them and presses
"I've read and agree". A new version asks everyone to sign again (a minor fix doesn't). A banner on every page
reminds members who haven't signed; with "handbook_block" on, they can't use the rest of the app until they do.
Who has signed is shown to the Owner and anyone with the Handbook sign-off permission (Settings > Roles).
A member who still hasn't signed handbook_remind_days (default 3; 0 = never) after a version came out, or after they
joined, gets one reminder per version; the people who see the sign-off list are told who that was.

The text is plain: "# " starts a heading, "- " a bullet; everything else is a paragraph. Nothing is run as HTML."""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from markupsafe import Markup, escape

from . import db, perms
from .auth import login_required, user

bp = Blueprint("handbook", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS handbook_versions (
    id INTEGER PRIMARY KEY, body TEXT NOT NULL, note TEXT, created_by INTEGER, created_at REAL NOT NULL,
    edited_at REAL);
CREATE TABLE IF NOT EXISTS handbook_signs (
    user_id INTEGER NOT NULL, version_id INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY (user_id, version_id));
CREATE TABLE IF NOT EXISTS handbook_reminders (
    user_id INTEGER NOT NULL, version_id INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY (user_id, version_id));
"""

MAX_BODY = 20000
# Pages a member who hasn't signed can still open when the handbook blocks the app
_OPEN = ("handbook.", "auth.", "static", "pwa.", "api.", "pages.profile", "pages.notification", "pages.tray_notify", "welcome.")


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def current():
    return db.one("SELECT * FROM handbook_versions ORDER BY id DESC LIMIT 1")


def signed(uid, version=None):
    v = version or current()
    if not v:
        return True
    return bool(db.val("SELECT 1 FROM handbook_signs WHERE user_id=? AND version_id=?", (uid, v["id"]), 0))


def needs_sign(u=None):
    """The current version, when this member still has to sign it, else None."""
    u = u or user()
    if not u:
        return None
    v = current()
    return v if v and not signed(u["id"], v) else None


def render(body):
    """Plain text to safe HTML: headings, bullets, paragraphs; all text escaped."""
    out, items, para = [], [], []

    def flush():
        if para:
            out.append("<p>" + "<br>".join(str(escape(x)) for x in para) + "</p>")
            para.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{escape(x)}</li>" for x in items) + "</ul>")
            items.clear()
    for line in (body or "").splitlines():
        s = line.strip()
        if not s:
            flush()
        elif s.startswith("#"):
            flush()
            out.append(f"<h2>{escape(s.lstrip('#').strip())}</h2>")
        elif s.startswith(("- ", "* ")):
            if para:
                flush()
            items.append(s[2:].strip())
        else:
            if items:
                flush()
            para.append(s)
    flush()
    return Markup("".join(out))  # nosec B704  # every piece of text above is escaped


def status():
    """Active members with whether they've signed the current version."""
    v = current()
    if not v:
        return []
    return db.q("SELECT u.id, u.display_name, u.color, u.role, s.at FROM users u "
                "LEFT JOIN handbook_signs s ON s.user_id=u.id AND s.version_id=? "
                "WHERE u.status='active' ORDER BY s.at IS NOT NULL, u.display_name", (v["id"],))


def remind_days():
    try:
        return max(0, min(60, int(float(db.setting("handbook_remind_days", "3") or 0))))
    except ValueError:
        return 3


def remind(now=None):
    """Background tick: remind members who are late signing the current version (once per version each), and tell
    whoever sees the sign-off list who they were. Returns how many were reminded."""
    days, v = remind_days(), current()
    if not days or not v:
        return 0
    now = now or time.time()
    late = []
    for r in db.q("SELECT u.id, u.display_name, u.created_at FROM users u WHERE u.status='active' AND u.role<>'owner' "
                  "AND u.username<>'former-drivers' "
                  "AND NOT EXISTS (SELECT 1 FROM handbook_signs s WHERE s.user_id=u.id AND s.version_id=?) "
                  "AND NOT EXISTS (SELECT 1 FROM handbook_reminders m WHERE m.user_id=u.id AND m.version_id=?)",
                  (v["id"], v["id"])):
        if now - max(v["created_at"], r["created_at"] or 0) < days * 86400:
            continue
        cur = db.conn().execute("INSERT OR IGNORE INTO handbook_reminders(user_id, version_id, at) VALUES(?,?,?)",
                                (r["id"], v["id"], now))
        db.conn().commit()
        if not cur.rowcount:
            continue
        db.notify(r["id"], "📘 Reminder: please read and sign the company handbook.", "/handbook", "handbook")
        late.append(r["display_name"])
    if late:
        names = ", ".join(late[:8]) + (f" and {len(late) - 8} more" if len(late) > 8 else "")
        for uid in perms.holders("handbook_status"):
            db.notify(uid, f"📘 Still haven't signed the handbook after {days} days: {names}. They've been reminded.",
                      "/handbook", "handbook")
    return len(late)


def install(app):
    @app.before_request
    def _handbook_first():
        if db.setting("handbook_block", "0") != "1" or request.method != "GET":
            return
        ep = request.endpoint or ""
        if ep.startswith(_OPEN) or ep in ("static",):
            return
        u = user()
        if u and u["role"] != "owner" and needs_sign(u):
            return redirect(url_for("handbook.page"))


@bp.route("/handbook")
@login_required
def page():
    me = user()
    v = current()
    return render_template("handbook.html", v=v, html=render(v["body"]) if v else "",
                           mine=signed(me["id"], v) if v else True,
                           my_at=db.val("SELECT at FROM handbook_signs WHERE user_id=? AND version_id=?",
                                        (me["id"], v["id"]), None) if v else None,
                           rows=status() if perms.has("handbook_status") else None,
                           versions=db.q("SELECT id, note, created_at FROM handbook_versions ORDER BY id DESC LIMIT 20"))


@bp.route("/handbook/sign", methods=["POST"])
@login_required
def sign():
    v = current() or abort(404)
    try:
        vid = int(request.form.get("version", ""))
    except ValueError:
        abort(400)
    if vid != v["id"]:
        flash("The handbook changed while you were reading it. Read the new version and sign again.", "error")
        return redirect(url_for("handbook.page"))
    me = user()
    db.ex("INSERT OR IGNORE INTO handbook_signs(user_id, version_id, at) VALUES(?,?,?)", (me["id"], v["id"], time.time()))
    try:
        from . import welcome
        welcome.check(me["id"])
    except Exception:  # nosec B110  # noqa: BLE001  # signing never fails over the checklist
        pass
    flash("Thanks, you've signed the company handbook.", "success")
    return redirect(url_for("handbook.page"))


@bp.route("/handbook/edit", methods=["GET", "POST"])
@login_required(role="owner")
def edit():
    v = current()
    if request.method == "GET":
        return render_template("handbook_edit.html", v=v)
    body = (request.form.get("body") or "").replace("\r\n", "\n").strip()
    if len(body) > MAX_BODY:
        flash(f"The handbook can be up to {MAX_BODY:,} characters.", "error")
        return render_template("handbook_edit.html", v=v, draft=body), 400
    if not body:
        flash("Write the handbook first.", "error")
        return redirect(url_for("handbook.edit"))
    me = user()
    note = (request.form.get("note") or "").strip()[:200]
    now = time.time()
    if v and request.form.get("kind") == "minor":
        db.update("handbook_versions", v["id"], body=body, edited_at=now)
        db.audit(me["id"], "edit handbook", "minor fix")
        flash("Saved as a minor fix. Nobody has to sign again.", "success")
    else:
        vid = db.insert("handbook_versions", body=body, note=note, created_by=me["id"], created_at=now)
        db.ex("INSERT OR IGNORE INTO handbook_signs(user_id, version_id, at) VALUES(?,?,?)", (me["id"], vid, now))
        db.audit(me["id"], "new handbook version", note or str(vid))
        for r in db.q("SELECT id FROM users WHERE status='active' AND id<>?", (me["id"],)):
            db.notify(r["id"], "📘 The company handbook " + ("changed" if v else "is ready") + ": please read and sign it.",
                      "/handbook", "handbook")
        flash("New version saved. Everyone has been asked to read and sign it.", "success")
    return redirect(url_for("handbook.page"))
