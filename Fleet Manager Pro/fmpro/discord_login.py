"""Sign in with Discord (OAuth2, scope "identify" only).

The Owner pastes the Client ID and Client Secret of their Discord app (the same app as the bot is fine) in
Settings > Integrations and adds this server's redirect addresses in the Developer Portal. A member links their
Discord account once on My Profile, while signed in with their password; after that the login page's
"Sign in with Discord" button signs them in. A Discord account never creates an account here, and it can't sign in
to anyone who didn't link it themselves: members are matched by Discord's account number, never by a typed name.

Passwords keep working: Discord is a second way in, so the Owner can't be locked out by Discord.
A one-time state and PKCE tie each answer from Discord to the browser that started it, and the code is exchanged
here with the secret, so the browser can't make up who it is. The secret is never shown again on a page.
"""
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from . import VERSION, db
from .auth import _throttled, login_required, safe_next, start_session, user

log = logging.getLogger(__name__)
bp = Blueprint("discord_login", __name__)


@bp.record_once
def _globals(state):
    state.app.jinja_env.globals["discord_login_on"] = lambda: enabled()

AUTHORIZE = "https://discord.com/oauth2/authorize"
API = "https://discord.com/api/v10"
UA = f"DiscordBot (fleet-manager-pro, {VERSION})"
CLIENT_ID_RX = re.compile(r"^\d{17,20}$")
SECRET_RX = re.compile(r"^[A-Za-z0-9_\-]{16,64}$")
DISCORD_ID_RX = re.compile(r"^\d{15,22}$")
CALLBACK = "/login/discord/callback"
RELAY_PORTS = 3                    # company windows listed for join-code drivers (one per company they joined)
MAX_AGE = 600                      # a sign-in started more than 10 minutes ago is refused


def init():
    c = db.conn()
    if "discord_id" not in {r[1] for r in c.execute("PRAGMA table_info(users)")}:
        c.execute("ALTER TABLE users ADD COLUMN discord_id TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_users_discord_id ON users(discord_id) WHERE discord_id IS NOT NULL")
    c.commit()


def client_id():
    return (db.setting("discord_login_client_id", "") or "").strip()


def secret():
    return (db.setting("discord_login_secret", "") or "").strip()


def enabled():
    return db.setting("discord_login_on", "0") == "1" and bool(client_id()) and bool(secret())


def redirect_uri():
    """The callback on the address this browser used (Discord only sends people back to addresses on the app's list)."""
    return request.host_url.rstrip("/") + CALLBACK


def suggested_uris():
    """The addresses to add in the Developer Portal: this PC, each network address and the saved internet address."""
    from flask import current_app
    port = current_app.config.get("PORT") or request.environ.get("SERVER_PORT") or 5000
    lan = bool(current_app.config.get("LAN"))
    out = [f"http://localhost:{port}{CALLBACK}"]
    if lan:
        try:
            from .tablet import lan_addresses
            out += [f"https://{a}:{port}{CALLBACK}" for a in lan_addresses()]
        except Exception:                      # nosec B110  # the list is only a help; this PC's address is still shown
            pass
        pub = (db.setting("public_address", "") or "").strip()
        if pub:
            out.append(f"https://{pub}:{port}{CALLBACK}")
    try:
        from . import relay
        if relay.enabled():             # drivers who joined with a code use their own company window on 127.0.0.1:8770 up
            out += [f"http://127.0.0.1:{p}{CALLBACK}" for p in range(relay.FIRST_PORT, relay.FIRST_PORT + RELAY_PORTS)]
    except Exception:                          # nosec B110  # the list is only a help
        pass
    here = redirect_uri()
    if here not in out:
        out.insert(0, here)
    return list(dict.fromkeys(out))


# ---- Discord calls (one function, so the tests can stand in for Discord) ----

def http(method, url, data=None, headers=None, timeout=12):
    """Returns (status, parsed JSON or None)."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    if body is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if not url.startswith("https://discord.com/"):
        raise ValueError("Only discord.com is called")
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310  # fixed https://discord.com URLs only (checked above)
            raw = r.read(65536)
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(65536) or b"null")
        except ValueError:
            return e.code, None


def _basic():
    return "Basic " + base64.b64encode(f"{client_id()}:{secret()}".encode()).decode()


def who(code, verifier, uri):
    """Swap the one-time code for Discord's answer to "who is this": (id, username) or raises LookupError."""
    st, tok = http("POST", f"{API}/oauth2/token",
                   {"grant_type": "authorization_code", "code": code, "redirect_uri": uri, "code_verifier": verifier},
                   {"Authorization": _basic()})
    if st != 200 or not isinstance(tok, dict) or not tok.get("access_token"):
        err = (tok or {}).get("error") if isinstance(tok, dict) else None
        log.warning("discord login: token exchange failed (%s %s)", st, err)
        raise LookupError("invalid_client" if err == "invalid_client" else "exchange")
    access = tok["access_token"]
    st, me = http("GET", f"{API}/users/@me", headers={"Authorization": f"Bearer {access}"})
    try:                                       # we only needed it once: give it back
        http("POST", f"{API}/oauth2/token/revoke", {"token": access, "token_type_hint": "access_token"},  # nosec B105 - a field name, not a secret
             {"Authorization": _basic()}, timeout=5)
    except Exception:                          # nosec B110  # it expires on its own anyway
        pass
    if st != 200 or not isinstance(me, dict) or not DISCORD_ID_RX.match(str(me.get("id", ""))):
        raise LookupError("profile")
    return str(me["id"]), str(me.get("username") or "")[:64]


# ---- the sign-in and link round trip ----

def _start(mode, uid=None, nxt="", keep=False):
    uri = redirect_uri()
    have = portal_uris()
    if have is not None and uri not in have:     # Discord would only show "Invalid OAuth2 redirect_uri"
        log.warning("Discord sign-in refused here: %s isn't in the app's redirect list", uri)
        flash(f"Sign in with Discord doesn't work from this address yet. Ask the Owner to add {uri} to the Discord app's "
              "Redirects (Settings > Integrations lists it). Until then, use your username and password.", "error")
        return redirect(url_for("pages.profile") if mode == "link" else url_for("auth.login"))
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(24)
    session["dlogin"] = {"s": state, "v": verifier, "m": mode, "u": uid, "t": time.time(), "r": uri,
                         "n": nxt, "k": bool(keep)}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    q = {"response_type": "code", "client_id": client_id(), "scope": "identify", "redirect_uri": uri, "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "none"}
    return redirect(AUTHORIZE + "?" + urllib.parse.urlencode(q))


@bp.route("/login/discord")
def login_start():
    if not enabled():
        flash("Sign in with Discord isn't set up on this server. Sign in with your username and password.", "error")
        return redirect(url_for("auth.login"))
    return _start("login", nxt=safe_next(request.args.get("next", ""), ""), keep=request.args.get("keep") == "1")


@bp.route("/account/discord/link", methods=["POST"])
@login_required
def link_start():
    if not enabled():
        flash("The Owner hasn't set up Sign in with Discord yet.", "error")
        return redirect(url_for("pages.profile"))
    return _start("link", uid=user()["id"])


def _fail_login(msg):
    return render_template("login.html", error=msg, remembered="", typed="", keep=False)


@bp.route(CALLBACK)
def callback():
    st = session.pop("dlogin", None)
    sent = request.args.get("state", "")
    if (not isinstance(st, dict) or not sent or not hmac.compare_digest(sent, str(st.get("s", "")))
            or time.time() - float(st.get("t", 0)) > MAX_AGE):
        log.warning("discord login: state missing, wrong or too old (ip=%s)", request.remote_addr)
        flash("That Discord sign-in had expired or didn't start on this page. Try again.", "error")
        return redirect(url_for("auth.login"))
    mode = st.get("m")
    back = url_for("pages.profile") + "#discord-link" if mode == "link" else url_for("auth.login")
    if request.args.get("error"):
        if request.args.get("error") == "consent_required" and mode in ("login", "link"):
            # prompt=none only works once the app was approved before: ask Discord again, with the approval screen
            nxt = _start(mode, uid=st.get("u"), nxt=st.get("n", ""), keep=st.get("k"))
            nxt.location = nxt.location.replace("prompt=none", "prompt=consent")
            return nxt
        flash("Discord sign-in was cancelled.", "info")
        return redirect(back)
    if not enabled():
        abort(404)
    ip = request.remote_addr or "?"
    if mode == "login" and _throttled(ip, "discord"):
        return _fail_login("Too many tries from this PC. Wait a few minutes and try again.")
    code = request.args.get("code", "")
    if not code or len(code) > 200:
        flash("Discord didn't send a sign-in code. Try again.", "error")
        return redirect(back)
    try:
        did, dname = who(code, st.get("v", ""), st.get("r", ""))
    except Exception as e:                     # network trouble or Discord said no
        bad_secret = str(e) == "invalid_client"
        log.warning("discord login failed: %s", e)
        msg = ("Discord refused this server's Client ID or Client Secret. The Owner can paste them again in Settings > Integrations."
               if bad_secret else "Couldn't check your Discord account just now. Try again, or sign in with your password.")
        if mode == "login":
            return _fail_login(msg)
        flash(msg, "error")
        return redirect(back)

    if mode == "link":
        me = user()
        if not me or me["id"] != st.get("u"):
            flash("Sign in again, then link Discord from My Profile.", "error")
            return redirect(url_for("auth.login"))
        other = db.one("SELECT id, display_name, status FROM users WHERE discord_id=? AND id!=?", (did, me["id"]))
        if other and other["status"] != "removed":
            flash(f"That Discord account is already linked to {other['display_name']}. They need to unlink it first.", "error")
            return redirect(back)
        if other:                                  # a fired member's old link: let it go
            db.ex("UPDATE users SET discord_id=NULL WHERE id=?", (other["id"],))
        db.ex("UPDATE users SET discord_id=? WHERE id=?", (did, me["id"]))
        if not (me["discord"] or "").strip() and dname:
            db.ex("UPDATE users SET discord=? WHERE id=?", (dname, me["id"]))     # the bot's /driver finds them too
        db.audit(me["id"], "discord linked", dname)
        log.info("discord linked: user id=%s", me["id"])
        flash(f"Discord account {dname or ''} linked. You can now use Sign in with Discord.".replace("  ", " "), "success")
        return redirect(back)

    u = db.one("SELECT * FROM users WHERE discord_id=? AND status!='removed'", (did,))
    if not u:
        db.ex("INSERT INTO login_failures(ip, username, t) VALUES (?,?,?)", (ip, "discord", time.time()))
        log.warning("discord login: no member linked to that Discord account (ip=%s)", ip)
        return _fail_login("That Discord account isn't linked to anyone here. Sign in with your username and password, "
                           "then press Link Discord on My Profile.")
    db.ex("DELETE FROM login_failures WHERE ip=? AND username=?", (ip, "discord"))
    db.update("users", u["id"], last_seen=time.time())
    start_session(u["id"], keep=bool(st.get("k")))
    db.audit(u["id"], "login (discord)")
    log.info("login ok (discord): user=%s ip=%s", u["display_name"], ip)
    return redirect(safe_next(st.get("n", ""), url_for("pages.dashboard")))


@bp.route("/drivers/<int:uid>/discord-unlink", methods=["POST"])
@login_required
def unlink(uid):
    me = user()
    if me["id"] != uid and me["role"] != "owner":
        abort(403)
    p = db.one("SELECT id, display_name FROM users WHERE id=?", (uid,))
    if not p:
        abort(404)
    db.ex("UPDATE users SET discord_id=NULL WHERE id=?", (uid,))
    db.audit(me["id"], "discord unlinked", p["display_name"])
    flash("Discord unlinked. " + ("Sign in with your password from now on." if me["id"] == uid else
                                  f"{p['display_name']} signs in with their password until they link again."), "success")
    return redirect((url_for("pages.profile") if me["id"] == uid else f"/drivers/{uid}") + "#discord-link")


# ---- Settings > Integrations ----

_portal = {"t": 0.0, "v": None}


def portal_uris(fresh=False):
    """The redirect addresses saved in the Developer Portal, read with the bot token when there is one (else None).
    Kept for 5 minutes so the sign-in button doesn't ask Discord every time."""
    if not fresh and time.time() - _portal["t"] < 300:
        return _portal["v"]
    _portal["v"], _portal["t"] = _portal_uris(), time.time()
    return _portal["v"]


def _portal_uris():
    try:
        from . import discord_bot
        tok = discord_bot.token()
        if not tok:
            return None
        st, app = http("GET", f"{API}/oauth2/applications/@me", headers={"Authorization": f"Bot {tok}"}, timeout=6)
        if st != 200 or not isinstance(app, dict) or str(app.get("id")) != client_id():
            return None
        return [str(x) for x in app.get("redirect_uris") or []]
    except Exception:
        return None


def view():
    out = {"on": db.setting("discord_login_on", "0") == "1", "client_id": client_id(), "has_secret": bool(secret()),
           "enabled": enabled(), "uris": suggested_uris(), "here": redirect_uri(),
           "linked": db.val("SELECT COUNT(*) FROM users WHERE discord_id IS NOT NULL AND status!='removed'", (), 0) or 0,
           "missing": None}
    if not out["client_id"]:
        from . import discord_bot
        out["client_id"] = (db.setting("discord_bot_app_id", "") or "").strip()     # the bot's app is the usual choice
    if out["enabled"]:
        have = portal_uris(fresh=True)
        if have is not None:
            out["missing"] = out["here"] not in have
    return out


@bp.route("/settings/discord-login", methods=["POST"])
@login_required(role="owner")
def settings_save():
    f = request.form
    back = redirect(url_for("pages.settings", tab="integrations") + "#discord-login")
    me = user()
    if f.get("remove") == "1":
        for k in ("discord_login_client_id", "discord_login_secret"):
            db.set_setting(k, "")
        db.set_setting("discord_login_on", "0")
        db.audit(me["id"], "settings", "Sign in with Discord removed")
        flash("Sign in with Discord is off and its Client Secret is removed. Members sign in with their passwords.", "success")
        return back
    cid = re.sub(r"\s+", "", f.get("client_id", ""))
    sec = re.sub(r"\s+", "", f.get("client_secret", ""))
    if cid and not CLIENT_ID_RX.match(cid):
        flash("The Client ID is the long number on your app's OAuth2 page in the Developer Portal.", "error")
        return back
    if sec and not SECRET_RX.match(sec):
        flash("That doesn't look like a Client Secret. On the OAuth2 page press Reset Secret and copy the whole secret.", "error")
        return back
    if cid:
        db.set_setting("discord_login_client_id", cid)
    if sec:
        db.set_setting("discord_login_secret", sec)
    want = f.get("discord_login_on") == "1"
    db.set_setting("discord_login_on", "1" if want and client_id() and secret() else "0")
    db.audit(me["id"], "settings", "Sign in with Discord " + ("on" if enabled() else "off"))
    if want and not (client_id() and secret()):
        flash("Paste the Client ID and Client Secret first.", "error")
    else:
        flash("Sign in with Discord saved." + (" The button is on the login page now." if enabled() else ""), "success")
    return back
