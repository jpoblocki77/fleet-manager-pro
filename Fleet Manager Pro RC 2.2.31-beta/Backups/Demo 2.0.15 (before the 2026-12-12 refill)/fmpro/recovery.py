"""Getting back into an account without email.

A company has no mail server, so there are three ways back in, each a one-time code (a code also tells a member who
forgot their username which account is theirs):

  * recovery codes: a set of 8 a member makes on their own profile and keeps somewhere safe;
  * a reset code from a manager who outranks them (asked for on Discord or in person), good for 24 hours;
  * on the PC that runs Fleet Manager Pro: a code written to a file in the data folder, good for 15 minutes. Whoever
    can open that folder already has the database, so this proves nothing new is being given away. It is how the
    owner gets back in when nobody outranks them.

Codes are stored as SHA-256 of the user id and the code (they are random, 50 bits, and tries are throttled with the
sign-in failures), never in plain text. A reset signs every other browser out (the session check in auth.user()).
"""
import hashlib
import logging
import os
import secrets
import time

from flask import Blueprint, abort, flash, make_response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from . import db
from .auth import PASSWORD_RULE, _throttled, login_required, start_session, user, valid_password

log = logging.getLogger("fmpro.recovery")
bp = Blueprint("recovery", __name__)

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # no 0/O or 1/I to mix up
LENGTH = 10
RECOVERY_CODES = 8
MANAGER_FOR = 24 * 3600
LOCAL_FOR = 15 * 60
LOCAL_FILE = "Password reset code.txt"
PROMPT_LATER = 30 * 24 * 3600                      # the Dashboard asks again after "Later"
KIND_TEXT = {"recovery": "a recovery code", "manager": "a reset code from a manager", "local": "a code from this PC"}


def _norm(code):
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())[:40]


def _hash(uid, code):
    return hashlib.sha256(f"{uid}:{_norm(code)}".encode()).hexdigest()


def _fmt(code):
    return code[:5] + "-" + code[5:]


def issue(uid, kind, by=None):
    """A new code of this kind for the user; returns it as shown (XXXXX-XXXXX). A new manager or PC code replaces the
    last one of that kind."""
    now = time.time()
    code = "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))
    if kind in ("manager", "local"):
        db.ex("DELETE FROM reset_codes WHERE user_id=? AND kind=? AND used_at IS NULL", (uid, kind))
    life = {"manager": MANAGER_FOR, "local": LOCAL_FOR}.get(kind)
    db.insert("reset_codes", user_id=uid, kind=kind, code_hash=_hash(uid, code), created_by=by, created_at=now,
              expires_at=now + life if life else None)
    return _fmt(code)


def new_recovery_codes(uid):
    """A fresh set of recovery codes; the old ones stop working."""
    db.ex("DELETE FROM reset_codes WHERE user_id=? AND kind='recovery'", (uid,))
    return [issue(uid, "recovery") for _ in range(RECOVERY_CODES)]


def recovery_left(uid):
    return db.val("SELECT COUNT(*) FROM reset_codes WHERE user_id=? AND kind='recovery' AND used_at IS NULL", (uid,), 0)


def _match(uid, code):
    if len(_norm(code)) != LENGTH:
        return None
    return db.one("SELECT * FROM reset_codes WHERE user_id=? AND code_hash=? AND used_at IS NULL "
                  "AND (expires_at IS NULL OR expires_at > ?)", (uid, _hash(uid, code), time.time()))


def _find(code):
    """(user, code row) for whoever this code belongs to, when the username was forgotten."""
    if len(_norm(code)) != LENGTH:
        return None, None
    for u in db.q("SELECT * FROM users WHERE status!='removed' ORDER BY id LIMIT 2000"):
        row = _match(u["id"], code)
        if row:
            return u, row
    return None, None


def _local():
    from .pages import _is_local
    return _is_local()


def _code_file():
    return os.path.join(os.path.dirname(db.DB_PATH), LOCAL_FILE)


def _drop_file():
    try:
        os.remove(_code_file())
    except OSError:
        pass


@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    """Set a new password with a recovery code, a manager's reset code or a code from this PC."""
    if user():
        return redirect(url_for("pages.profile"))
    error, name = None, (request.form.get("username") or request.args.get("username") or "").strip()[:64]
    if request.method == "POST":
        code, pw, pw2 = request.form.get("code", ""), request.form.get("password", ""), request.form.get("password2", "")
        ip, key = request.remote_addr or "?", "reset:" + name.lower()
        if _throttled(ip, key):
            error = "Too many wrong codes from this PC. Try again in a few minutes."
        elif pw != pw2:
            error = "The two new passwords don't match."
        elif not valid_password(pw, name):
            error = PASSWORD_RULE
        else:
            if name:
                u = db.one("SELECT * FROM users WHERE username=? AND status!='removed'", (name,))
                row = _match(u["id"], code) if u else None
            else:                                        # forgot the username too: the code says whose it is
                u, row = _find(code)
            if row and not valid_password(pw, u["username"]):
                error, row = PASSWORD_RULE, None
                return render_template("forgot.html", error=error, name=name, local=_local(),
                                       local_minutes=LOCAL_FOR // 60, file=_code_file() if _local() else None)
            if not row:
                db.ex("INSERT INTO login_failures(ip, username, t) VALUES (?,?,?)", (ip, key, time.time()))
                log.warning("password reset: wrong code for '%s' from ip=%s", name, ip)
                error = ("That code doesn't work for that username. Each code works once; a manager's code lasts 24 hours."
                         if name else "That code doesn't match any account. Each code works once; a manager's code lasts 24 hours.")
            else:
                now = time.time()
                db.update("users", u["id"], password_hash=generate_password_hash(pw), last_seen=now)
                db.ex("UPDATE reset_codes SET used_at=? WHERE id=?", (now, row["id"]))
                db.ex("DELETE FROM reset_codes WHERE user_id=? AND kind IN ('manager', 'local') AND used_at IS NULL", (u["id"],))
                db.ex("DELETE FROM login_failures WHERE ip=? AND username IN (?, ?)", (ip, key, name.lower()))
                if row["kind"] == "local":
                    _drop_file()
                how = KIND_TEXT[row["kind"]]
                db.audit(u["id"], "password reset", how)
                db.notify(u["id"], f"Your password was reset with {how}. If that wasn't you, tell the owner straight away.",
                          "/profile", "warning")
                if row["kind"] == "manager" and row["created_by"] and row["created_by"] != u["id"]:
                    db.notify(row["created_by"], f"{u['display_name']} used the reset code you made and has a new password.",
                              f"/drivers/{u['id']}")
                log.info("password reset for %s with %s from ip=%s", u["username"], row["kind"], ip)
                session.clear()
                start_session(u["id"])
                left = recovery_left(u["id"]) if row["kind"] == "recovery" else None
                flash("Password reset. You're signed in, and every other browser signed in as you has been signed out."
                      + ("" if name.lower() == u["username"].lower() else f" Your username is {u['username']}.")
                      + (f" You have {left} recovery code{'s' if left != 1 else ''} left." if left else "")
                      + (" That was your last recovery code: make new ones on your profile." if left == 0 else ""),
                      "success")
                return redirect(url_for("pages.dashboard"))
    return render_template("forgot.html", error=error, name=name, local=_local(),
                           local_minutes=LOCAL_FOR // 60, file=_code_file() if _local() else None)


@bp.route("/forgot/usernames")
def usernames():
    """On the PC that runs Fleet Manager Pro only: every member's username (whoever sits there can open the database
    anyway)."""
    if user():
        return redirect(url_for("pages.profile"))
    if not _local():
        abort(403)
    from .cleanup import FORMER_USERNAME
    from .auth import ROLE_LABELS
    rows = db.q("SELECT display_name, username, role FROM users WHERE status!='removed' AND username!=? "
                "ORDER BY display_name COLLATE NOCASE", (FORMER_USERNAME,))
    return render_template("forgot_usernames.html", rows=rows, ROLE_LABELS=ROLE_LABELS)


@bp.route("/forgot/this-pc", methods=["POST"])
def forgot_local():
    """On the PC that runs Fleet Manager Pro only: write a reset code to a file in the data folder."""
    if user():
        return redirect(url_for("pages.profile"))
    if not _local():
        abort(403)
    name = (request.form.get("username") or "").strip()[:64]
    ip, key = request.remote_addr or "?", "reset:" + name.lower()
    if _throttled(ip, key):
        flash("Too many tries from this PC. Try again in a few minutes.", "error")
        return redirect(url_for("recovery.forgot", username=name))
    u = db.one("SELECT * FROM users WHERE username=? AND status!='removed'", (name,)) if name else None
    if u:
        code = issue(u["id"], "local")
        until = time.strftime("%H:%M", time.localtime(time.time() + LOCAL_FOR))
        try:
            with open(_code_file(), "w", encoding="utf-8") as fh:
                fh.write(f"Fleet Manager Pro password reset code for {u['username']}:\n\n    {code}\n\n"
                         f"It works once, until {until}. Delete this file if you didn't ask for it.\n")
        except OSError as e:
            db.ex("DELETE FROM reset_codes WHERE user_id=? AND kind='local'", (u["id"],))
            flash(f"Couldn't write the code file: {e}", "error")
            return redirect(url_for("recovery.forgot", username=name))
        db.audit(u["id"], "password reset code written on this PC")
        log.info("password reset: a code for %s was written to the data folder", name)
    else:
        db.ex("INSERT INTO login_failures(ip, username, t) VALUES (?,?,?)", (ip, key, time.time()))
    flash(f"If {name or 'that name'} has an account, its code is in \"{LOCAL_FILE}\" in the data folder (the path is "
          f"below). It works once, for {LOCAL_FOR // 60} minutes.", "success")
    return redirect(url_for("recovery.forgot", username=name))


@bp.route("/account/recovery-codes", methods=["POST"])
@login_required
def make_recovery_codes():
    """A fresh set of recovery codes, shown once. Needs the current password."""
    u = user()
    if not check_password_hash(u["password_hash"], request.form.get("current", "")):
        flash("Current password is wrong: no new recovery codes were made.", "error")
        return redirect(url_for("pages.profile") + "#recovery")
    codes = new_recovery_codes(u["id"])
    db.audit(u["id"], "recovery codes made")
    resp = make_response(render_template("recovery_codes.html", codes=codes, username=u["username"]))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/account/recovery-codes/later", methods=["POST"])
@login_required
def recovery_later():
    """Hide the Dashboard's "make your recovery codes" card for 30 days."""
    db.set_setting(f"recovery_prompt_until_{user()['id']}", str(time.time() + PROMPT_LATER))
    return redirect(url_for("pages.dashboard"))


@bp.route("/drivers/<int:uid>/reset-code", methods=["POST"])
@login_required
def manager_code(uid):
    """A manager makes a one-time reset code for someone they outrank, to pass on (Discord, in person)."""
    from .pages import _manages
    me = user()
    p = db.one("SELECT * FROM users WHERE id=? AND status!='removed'", (uid,)) or abort(404)
    if p["id"] == me["id"] or not _manages(p):
        abort(403)
    code = issue(p["id"], "manager", by=me["id"])
    db.audit(me["id"], "password reset code made", f"for {p['username']}")
    flash(f"Reset code for {p['display_name']} (username {p['username']}): {code}. It works once, for 24 hours. "
          "Send it to them: they press \"Forgot your password?\" on the sign-in page and choose a new password. "
          "You won't see their password.", "success")
    return redirect(url_for("pages.driver_profile", uid=uid))
