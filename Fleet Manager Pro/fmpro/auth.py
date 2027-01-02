"""Accounts, sessions, roles, CSRF and first-run setup."""
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time

from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from . import db, economy

log = logging.getLogger("fmpro.auth")

bp = Blueprint("auth", __name__)

ROLES = ["trainee", "driver", "dispatcher", "admin", "owner"]
DEFAULT_ROLE_LABELS = {"trainee": "Trainee", "driver": "Driver", "dispatcher": "Dispatcher", "admin": "Manager",
                       "owner": "Owner"}


class _RoleLabels(dict):
    """The built-in roles' names: the Owner can rename them (Settings > Roles, setting role_name_<role>), and every
    page that reads ROLE_LABELS shows the new name. Permissions never depend on the name."""

    def __getitem__(self, role):
        default = dict.__getitem__(self, role)
        try:
            name = (db.setting(f"role_name_{role}", "") or "").strip()
        except Exception:  # noqa: BLE001  # no database yet (start-up, tools): the standard name
            name = ""
        return name or default

    def get(self, role, default=None):
        return self[role] if role in self else default

    def values(self):
        return [self[k] for k in self]

    def items(self):
        return [(k, self[k]) for k in self]


ROLE_LABELS = _RoleLabels(DEFAULT_ROLE_LABELS)


def role_level(role):
    return ROLES.index(role) if role in ROLES else 0


def user():
    if "user" not in g:
        uid = session.get("uid")
        u = db.one("SELECT * FROM users WHERE id=? AND status!='removed'", (uid,)) if uid else None
        # a session only counts while the password it signed in with is still the current one,
        # so changing or resetting a password signs every other browser out
        if u and session.get("pv") != u["password_hash"][-16:]:
            u = None
        g.user = u
    return g.user


def start_session(uid, keep=True):
    """keep: stay signed in on this device for 90 days (renewed on every visit); otherwise until the browser closes."""
    lang = session.get("lang")                  # picked on the sign-in page: it's this member's from now on
    session.clear()
    if lang:
        db.update("users", uid, lang=lang)
    session["uid"] = uid
    session["pv"] = db.val("SELECT password_hash FROM users WHERE id=?", (uid,))[-16:]
    session.permanent = keep


FAREWELL_DAYS = 30


def _hash(*parts):
    return hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()


def leave_farewell(u, text):
    """Keep a message for a member who is about to be deleted (fired). Only hashes of their sign-in and overlay key
    are stored, so their open page, overlay or next visit can still be told, and nothing personal stays behind."""
    now = time.time()
    db.ex("DELETE FROM farewells WHERE created_at<?", (now - FAREWELL_DAYS * 86400,))
    db.insert("farewells", session_hash=_hash(u["id"], (u["password_hash"] or "")[-16:]),
              token_hash=_hash(u["agent_token"] or secrets.token_hex(16)), text=text, created_at=now)


def farewell(token=None):
    """The message for the fired member this browser was signed in as (or whose overlay key this is), or None."""
    if token:
        col, key = "token_hash", _hash(token)
    elif session.get("uid") and session.get("pv"):
        col, key = "session_hash", _hash(session["uid"], session["pv"])
    else:
        return None
    return db.one(f"SELECT text, created_at FROM farewells WHERE {col}=? AND created_at>? ORDER BY created_at DESC",  # nosec B608  # the column is one of two fixed names
                  (key, time.time() - FAREWELL_DAYS * 86400))


REMEMBER_COOKIE = "fmp_remember"        # the username only, never the password


def safe_next(target, default):
    """Only follow redirects to a path on this site (no //host, no backslash tricks, no control characters)."""
    t = target or ""
    if t.startswith("/") and not t.startswith("//") and "\\" not in t and all(ord(c) >= 32 for c in t):
        return t
    return default


_changes = threading.RLock()
_UNQUEUED = {"api.agent_frame", "pages.update_action"}

_LOCAL_NAMES = {"localhost", socket.gethostname().lower(), socket.getfqdn().lower()}


def host_allowed(host):
    """Refuse requests addressed to a host name that isn't this PC (DNS-rebinding protection).
    IP addresses, localhost and this PC's own name are fine; add others with FMP_ALLOWED_HOSTS or
    the allowed_hosts setting (comma separated), e.g. when publishing through a reverse proxy."""
    h = (host or "").strip().lower()
    if h.startswith("["):
        h = h[1:h.index("]")] if "]" in h else h
    elif h.count(":") == 1:
        h = h.split(":")[0]
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    extra = (os.environ.get("FMP_ALLOWED_HOSTS", "") + "," + (db.setting("allowed_hosts", "") or "")).lower()
    return h in _LOCAL_NAMES or h in {x.strip() for x in extra.split(",") if x.strip()}


GAME_UNITS = {"ats": "imperial", "ets2": "metric"}
GAME_LABELS = {"ats": "American Truck Simulator", "ets2": "Euro Truck Simulator 2", "both": "Both games"}


def game_pref():
    u = user()
    p = (u or {}).get("game_pref") or "both"
    return p if p in GAME_LABELS else "both"


def game_scope():
    """'ats' or 'ets2' when the signed-in user chose one game (pages then show only that game's data),
    None for Both."""
    p = game_pref()
    return p if p in GAME_UNITS else None


def game_sql(column="game"):
    """SQL condition + arguments for the user's game filter, e.g.  f"... WHERE x {cond}", args + gargs."""
    g_ = game_scope()
    return (f" AND {column}=?", (g_,)) if g_ else ("", ())


def follows(game):
    """SQL condition + arguments for the users who didn't pick only the other game in the top bar: who a message about a game is for."""
    return " AND COALESCE(game_pref,'')!=?", ("ets2" if game == "ats" else "ats",)


def units_for(pref):
    """ATS -> imperial (mi, mph, lb, gal, °F); ETS2 -> metric; both -> the company's default units."""
    return GAME_UNITS.get(pref) or db.setting("units", "imperial")


def current_units():
    if "units_override" in g:
        return g.units_override
    return units_for(game_pref())


def can(min_role):
    u = user()
    return bool(u) and role_level(u["role"]) >= role_level(min_role)


def allowed(role):
    """can(role), except that a Manager-level route the Owner opened up in Settings > Roles (perms.py) follows the
    permission's roles instead."""
    if role == "admin" and request.url_rule is not None:
        from . import perms
        key = perms.for_rule(request.url_rule.rule)
        ok = perms.has(key) if key else can(role)
        if not ok and request.method == "POST" and user():
            from . import terminals       # a branch manager decides their own drivers' jobs and expense claims
            ok = terminals.may(request.url_rule.rule, request.view_args, request.form, user()["id"])
        return ok
    return can(role)


def login_required(fn=None, role="trainee"):
    def deco(f):
        @functools.wraps(f)
        def inner(*a, **kw):
            if not user():
                if request.path.startswith("/api/"):
                    abort(401)
                # come back to the same view (filters, tabs) after signing in; a POST can't be repeated, so just its page
                back = request.full_path if request.method == "GET" and request.query_string else request.path
                return redirect(url_for("auth.login", next=back))
            if not allowed(role):
                abort(403)
            return f(*a, **kw)
        return inner
    return deco(fn) if fn else deco


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def install(app):
    app.jinja_env.globals.update(csrf_token=csrf_token, current_user=user, can=can, ROLE_LABELS=ROLE_LABELS,
                                 ROLES=ROLES, current_units=current_units, game_pref=game_pref, GAME_LABELS=GAME_LABELS,
                                 game_scope=game_scope)

    @app.before_request
    def _guard():
        ep = request.endpoint or ""
        if not host_allowed(request.host):
            abort(400, "This address isn't recognised as this Fleet Manager Pro server.")
        if ep == "static":
            return
        if ep == "auth.eula" or (ep == "auth.set_language" and not (agreed() and db.setting("initialized") == "1")
                                  and hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "-"))):
            # the licence agreement can always be read, in any language
            return
        if not agreed() and ep not in ("auth.agree", "auth.activate"):
            if request.path.startswith("/api/"):
                return {"ok": False, "error": "Accept the Fleet Manager Pro licence agreement on this PC first."}, 403
            return redirect(url_for("auth.agree"))
        initialized = db.setting("initialized") == "1"
        if not initialized and ep not in ("auth.setup", "auth.agree", "auth.activate", "static", "move.restore_view",
                                     "move.import_copy_view"):
            return redirect(url_for("auth.setup"))
        if ep == "move.restore_view":                # a move file is far bigger than any form (read before the check below)
            from .move import MAX_FILE
            request.max_content_length = MAX_FILE
        if ep == "insights.offsite_decrypt":         # an off-site copy is the whole database too
            request.max_content_length = 1024 * 1024 * 1024
        if request.method == "POST" and ep not in ("api.agent_frame", "relay.linked_in", "relay.linked_ack", "relay.ask_in"):   # these prove the agent token
            sent = request.form.get("csrf") or request.headers.get("X-CSRF", "")
            if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
                abort(400, "Security token missing or expired — reload the page and try again.")
        u = user()
        if u and (not u["last_seen"] or time.time() - u["last_seen"] > 60) and not request.environ.get("fmpro.copy"):
            db.update("users", u["id"], last_seen=time.time())

    # Changes are made one at a time: a double click, or two managers pressing the same button, finds the first
    # change already made instead of paying, buying or ending something twice. The driver agent's telemetry and a
    # long update download don't wait in this queue.
    @app.before_request
    def _one_change_at_a_time():
        if request.method == "POST" and request.endpoint not in _UNQUEUED:
            _changes.acquire()
            g.queued = True

    @app.teardown_request
    def _release(_exc=None):
        if g.pop("queued", False):
            _changes.release()

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
                                # discord.com: Link Discord is a form whose answer sends the browser on to Discord's
                                # approval page, and the browser applies form-action to that hop too
                                "form-action 'self' https://discord.com; frame-ancestors 'self'")
        return resp

    @app.errorhandler(403)
    def _403(e):
        return render_template("error.html", code=403, msg="You don't have permission to do that."), 403

    @app.errorhandler(404)
    def _404(e):
        return render_template("error.html", code=404, msg="That page doesn't exist."), 404

    @app.errorhandler(OverflowError)
    def _too_big(e):                    # a number too large for the database: no such record
        db.conn().rollback()
        return _404(e)

    @app.errorhandler(500)
    def _500(e):
        msg = "Something went wrong on this page. The details are in System & Backups > Logs."
        if request.path.startswith("/api/"):
            return {"error": msg}, 500
        try:
            return render_template("error.html", code=500, msg=msg), 500
        except Exception:               # the page itself can't be drawn (a database problem, say)
            return msg, 500, {"Content-Type": "text/plain; charset=utf-8"}

    @app.errorhandler(400)
    def _400(e):
        return render_template("error.html", code=400, msg=getattr(e, "description", "Bad request")), 400


def create_user(username, display_name, password, role="driver", **extra):
    return db.insert("users", username=username.strip(), display_name=display_name.strip() or username.strip(),
                     password_hash=generate_password_hash(password), role=role,
                     agent_token=secrets.token_urlsafe(24), created_at=time.time(), **extra)


_DUMMY_HASH = generate_password_hash(secrets.token_hex(8))


MIN_PASSWORD = 8
PASSWORD_RULE = f"Passwords need at least {MIN_PASSWORD} characters and can't be a common or easy-to-guess one."
_COMMON = {"password", "password1", "password12", "password123", "passw0rd", "12345678", "123456789", "1234567890",
           "87654321", "qwertyui", "qwerty123", "qwertyuiop", "1q2w3e4r", "abc12345", "abcd1234", "iloveyou",
           "letmein1", "welcome1", "welcome123", "admin123", "administrator", "trucking", "trucker1", "truckers",
           "fleetmanager", "fleetmanagerpro", "changeme", "football", "baseball", "sunshine", "princess", "superman"}


def valid_password(pw, username=""):
    if not isinstance(pw, str) or len(pw) < MIN_PASSWORD or len(pw) > 200:
        return False
    low = pw.lower()
    if low in _COMMON or len(set(low)) < 3:                  # "aaaaaaaa", "abababab"
        return False
    name = (username or "").strip().lower()
    if name and (low == name or low == name + name or low.strip("0123456789!") == name):
        return False
    return True


LOCK_AFTER, LOCK_SECONDS, PER_PC_LIMIT = 5, 300, 20


def by_name(name):
    """The member who signs in as `name`: their username, else the name the app shows for them, since that's the one people
    remember. Capitals and spaces don't matter there. A name that fits two members fits nobody."""
    u = db.one("SELECT * FROM users WHERE username=? AND status!='removed'", (name,))
    want = "".join(name.split()).casefold()
    if u or not want:
        return u
    fits = [m for m in db.q("SELECT * FROM users WHERE status!='removed'")
            if want in ("".join((m[k] or "").split()).casefold() for k in ("username", "display_name"))]
    return fits[0] if len(fits) == 1 else None


def tries_key(name):
    """What wrong passwords for `name` are counted under: however a member's name is typed, it's the same tries."""
    u = by_name(name)
    return (u["username"] if u else name).lower()[:64]


def _throttled(ip, name):
    """Wrong passwords are counted per PC (IP address), never per account - so nobody can lock another
    person's account by guessing at it, while a guesser still gets 5 tries per name and 20 overall."""
    now = time.time()
    db.ex("DELETE FROM login_failures WHERE t < ?", (now - 900,))
    pair = db.val("SELECT COUNT(*) FROM login_failures WHERE ip=? AND username=? AND t>=?", (ip, name, now - LOCK_SECONDS), 0)
    total = db.val("SELECT COUNT(*) FROM login_failures WHERE ip=? AND t>=?", (ip, now - 600), 0)
    return pair >= LOCK_AFTER or total >= PER_PC_LIMIT


def agreed():
    """True once someone on this PC has accepted the licence agreement (kept in the company database)."""
    return bool(db.setting("eula_accepted"))


@bp.route("/agree", methods=["GET", "POST"])
def agree():
    """The licence agreement, shown once before anything else (Fleet Manager Pro needs no key)."""
    if agreed():
        return redirect(url_for("pages.dashboard"))
    error = None
    if request.method == "POST":
        if request.form.get("agree") != "1":
            error = "Tick the box to agree to the licence agreement before continuing."
        else:
            db.set_setting("eula_accepted", time.strftime("%Y-%m-%d %H:%M:%S"))
            db.audit(session.get("uid"), "licence agreement accepted", "")
            return redirect(url_for("pages.dashboard"))
    return render_template("agree.html", error=error, blocks=eula_blocks(eula_text()))


@bp.route("/activate", methods=["GET", "POST"])
def activate():
    """Old address of the activation screen (bookmarks, old guides): there's no activation any more."""
    return redirect(url_for("auth.agree"))


def eula_text():
    from . import RES
    for p in (os.path.join(RES, "fmpro", "EULA.txt"), os.path.join(os.path.dirname(os.path.abspath(__file__)), "EULA.txt")):
        if os.path.isfile(p):
            return open(p, encoding="utf-8").read()
    return "The licence agreement file is missing from this copy. Reinstall Fleet Manager Pro to get it back."


def eula_blocks(text):
    """Re-flow the hard-wrapped agreement into (kind, text) blocks for the web page: title, head, item or para."""
    import re
    blocks = []
    for para in re.split(r"\n[ \t]*\n", text.strip()):
        cur = None                                   # the block lines of this paragraph are joined onto
        for line in para.splitlines():
            t = line.strip()
            if not blocks:
                blocks.append(["title", t])
            elif re.match(r"^\d+\.\s+[A-Z][A-Z '&-]+$", t):
                blocks.append(["head", t])
                cur = None
            elif re.match(r"^[a-z]\)\s", t):
                cur = ["item", t]
                blocks.append(cur)
            elif cur is not None:
                cur[1] += " " + t
            else:
                cur = ["para", t]
                blocks.append(cur)
    return [tuple(b) for b in blocks]


@bp.route("/licence-agreement")
def eula():
    return render_template("eula.html", blocks=eula_blocks(eula_text()))


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    if db.setting("initialized") == "1":
        return redirect(url_for("pages.dashboard"))
    error = None
    if request.method == "POST":
        f = request.form
        sent = f.get("csrf", "")
        if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
            abort(400)
        name, user_n, pw = f.get("company_name", "").strip(), f.get("username", "").strip(), f.get("password", "")
        if not name or not user_n:
            error = "Company name and your username are required."
        elif not valid_password(pw, user_n):
            error = PASSWORD_RULE
        elif pw != f.get("password2"):
            error = "Passwords don't match."
        else:
            for k in ("company_name", "company_tag", "company_motto", "units", "currency", "default_game"):
                if f.get(k) is not None:
                    db.set_setting(k, f.get(k).strip())
            start = float(db.STARTING_CAPITAL)            # locked: the form can't change it
            uid = create_user(user_n, f.get("display_name", ""), pw, role="owner")
            db.insert("divisions", name="Freight", description="General freight division", color="#c8102e")
            db.insert("divisions", name="Heavy Haul", description="Oversize and special transport", color="#1f4e9c")
            economy.post("capital", start, "Starting capital")
            db.set_setting("starting_balance", str(db.STARTING_CAPITAL))
            db.set_setting("telemetry_user_id", uid)
            db.set_setting("initialized", "1")
            db.insert("announcements", title=f"Welcome to {name}!",
                      body="Your company is set up. Start ATS or ETS2 with the telemetry plugin installed and your jobs will be logged automatically.",
                      pinned=1, author_id=uid, created_at=time.time())
            start_session(uid)
            return redirect(url_for("pages.dashboard"))
    from . import move
    return render_template("setup.html", error=error, others=move.offer_other_copies())


@bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        name, pw = request.form.get("username", "").strip(), request.form.get("password", "")
        u = by_name(name)
        ip, key = request.remote_addr or "?", tries_key(name)
        if _throttled(ip, key):
            log.warning("login throttled for '%s' from ip=%s (too many failures)", name, ip)
            error = "Too many wrong passwords from this PC. Try again in a few minutes."
        elif u and check_password_hash(u["password_hash"], pw):
            db.ex("DELETE FROM login_failures WHERE ip=? AND username=?", (ip, key))
            db.update("users", u["id"], last_seen=time.time())
            keep = request.form.get("keep") == "1"
            start_session(u["id"], keep=keep)
            db.audit(u["id"], "login")
            log.info("login ok: user=%s (%s) ip=%s keep=%s", u["display_name"], name, ip, keep)
            resp = redirect(safe_next(request.args.get("next", ""), url_for("pages.dashboard")))
            if request.form.get("remember") == "1":     # this device fills in the username next time
                resp.set_cookie(REMEMBER_COOKIE, json.dumps({"u": u["username"], "keep": keep}), max_age=365 * 86400,
                                httponly=True, samesite="Lax", secure=request.is_secure)
            else:
                resp.delete_cookie(REMEMBER_COOKIE)
            return resp
        else:
            if not u:   # spend the same time as a real check, so timing doesn't reveal which names exist
                check_password_hash(_DUMMY_HASH, pw)
            db.ex("INSERT INTO login_failures(ip, username, t) VALUES (?,?,?)", (ip, key, time.time()))
            log.warning("login failed for '%s' from ip=%s", name, ip)
            error = "Wrong username or password."
    try:
        mem = json.loads(request.cookies.get(REMEMBER_COOKIE, "") or "{}")
        mem = mem if isinstance(mem, dict) else {}
    except ValueError:
        mem = {}
    typed = request.form.get("username", "").strip() if request.method == "POST" else ""
    bye = farewell() if request.method == "GET" and not user() else None
    # fired while signed in: told here until they dismiss it (a sign-out) or sign in. Showing it must not use it up:
    # a page left open fetches things in the background, and those are redirected here without anyone seeing it.
    return render_template("login.html", error=error, fired=bye["text"] if bye else "", remembered=str(mem.get("u", ""))[:64], typed=typed[:64],
                           keep=bool(mem.get("keep")) if mem else False)


@bp.route("/logout", methods=["POST"])
def logout():
    uid, lang = session.get("uid"), (user() or {}).get("lang")
    session.clear()
    if lang:
        session["lang"] = lang                 # the sign-in page stays in their language
    log.info("logout (user id=%s)", uid)
    return redirect(url_for("auth.login"))


@bp.route("/account/game", methods=["POST"])
@login_required
def set_game():
    """Which game this driver plays - decides the units shown on every page."""
    pref = request.form.get("game", "")
    if pref not in GAME_LABELS:
        abort(400)
    db.update("users", user()["id"], game_pref=pref)
    if request.headers.get("X-CSRF"):
        return {"ok": True, "game": pref, "units": units_for(pref)}
    return redirect(safe_next(request.form.get("next", ""), url_for("pages.dashboard")))


@bp.route("/account/language", methods=["POST"])
def set_language():
    """The language dropdown at the top of every page. Signed out (sign-in, setup), this browser remembers it."""
    from .i18n import LANGS
    lang = request.form.get("lang", "")
    if lang not in LANGS:
        abort(400)
    if user():
        db.update("users", user()["id"], lang=lang)
    else:
        session["lang"] = lang
    return redirect(safe_next(request.form.get("next", ""), url_for("pages.dashboard")))


@bp.route("/account/password", methods=["POST"])
@login_required
def change_password():
    u = user()
    if not check_password_hash(u["password_hash"], request.form.get("current", "")):
        flash("Current password is wrong.", "error")
    elif not valid_password(request.form.get("new", ""), u["username"]):
        flash(PASSWORD_RULE, "error")
    else:
        new_hash = generate_password_hash(request.form["new"])
        db.update("users", u["id"], password_hash=new_hash)
        session["pv"] = new_hash[-16:]          # keep this browser signed in; every other session ends
        db.audit(u["id"], "password changed")
        flash("Password changed. Other browsers signed in to your account have been signed out.", "success")
    return redirect(url_for("pages.profile"))
