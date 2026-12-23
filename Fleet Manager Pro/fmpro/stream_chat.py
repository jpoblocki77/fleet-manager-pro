"""Stream chat commands: viewers type !load, !route, !eta, !truck or !fmp in Twitch or YouTube live chat and the
streamer's own account answers from the live game on this PC.

Each platform signs in with the Owner's own app (a Twitch "Public" client, a Google "TVs and Limited Input devices"
client) through the device-code flow: the Owner opens a short link, types the code shown in Settings and approves.
Tokens stay in the company database (settings twitch_* / yt_*), are never shown on a page and are masked in the logs.

Twitch: one IRC connection over TLS (irc.chat.twitch.tv:6697), standard library only.
YouTube: the Data API v3. It finds the channel's live broadcast, reads its chat at the pace YouTube asks for, and answers
there. YouTube gives each project a daily quota (10,000 units), so it polls no faster than every 10 seconds.

Answers never contain pay or profit, never start with "/" or "." (so chat can't make the account run a chat command)
and never start with "!" (so two bots can't talk to each other forever).
"""
import json
import logging
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Blueprint, abort, flash, jsonify, redirect, request, url_for

from . import VERSION, db
from .auth import login_required, units_for, user

log = logging.getLogger(__name__)
bp = Blueprint("stream_chat", __name__)

COMMANDS = {"load": "what's in the trailer", "route": "where to and how far", "eta": "drive time and deadline",
            "truck": "the truck", "fmp": "the list of commands"}
TWITCH_HOST, TWITCH_PORT = "irc.chat.twitch.tv", 6697
TWITCH_ID = "https://id.twitch.tv/oauth2"
GOOGLE_DEVICE, GOOGLE_TOKEN = "https://oauth2.googleapis.com/device/code", "https://oauth2.googleapis.com/token"
YT_API = "https://www.googleapis.com/youtube/v3"
YT_SCOPE = "https://www.googleapis.com/auth/youtube"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MAX_LEN = {"twitch": 400, "youtube": 200}
YT_MIN_POLL = 10.0
CLIENT_RX = re.compile(r"^[A-Za-z0-9_.\-]{10,120}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")

state = {p: {"status": "off", "detail": "", "account": "", "answered": 0, "pending": None} for p in ("twitch", "youtube")}
_lock = threading.Lock()
_stop = threading.Event()
_threads = {}


def _set(platform, **kw):
    with _lock:
        state[platform].update(kw)


# ------------------------------------------------------------------------------------------------ the answers
def enabled_cmds():
    got = [c for c in (db.setting("stream_chat_cmds", ",".join(COMMANDS)) or "").split(",") if c in COMMANDS]
    return got


def cooldown():
    try:
        return max(5, min(300, int(db.setting("stream_chat_cooldown", "15") or 15)))
    except ValueError:
        return 15


def parse(text):
    """'!Load please' -> 'load'. None when it isn't one of our commands."""
    m = re.match(r"\s*!([A-Za-z]{2,12})\b", text or "")
    return m.group(1).lower() if m and m.group(1).lower() in COMMANDS else None


def safe(text, n=400):
    """One clean chat line: no control characters, never a leading / . ! (chat commands, other bots), at most n long."""
    text = _CTRL.sub(" ", str(text or "")).strip()
    while text and text[0] in "/.!\\ ":
        text = text[1:].lstrip()
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def answer(cmd, v, hud=None, imperial=True, enabled=None):
    """The reply to one command from the live values v (the telemetry frame). Never pay or profit."""
    from . import overlay_fields
    enabled = list(COMMANDS) if enabled is None else enabled
    if cmd not in COMMANDS or cmd not in enabled:
        return None
    if cmd == "fmp":
        return "Chat commands: " + " ".join("!" + c for c in enabled if c != "fmp") + " · live from Fleet Manager Pro"
    if not v:
        return "The game isn't running right now."

    def val(k):
        return overlay_fields.value(k, v, hud or {}, imperial)[0]
    if cmd == "truck":
        odo = val("odometer")
        return f"Driving a {val('truck')}" + (f" with {odo} on the clock." if v.get("odometer") else ".")
    if not v.get("on_job"):
        return "Not on a job right now. Free roaming!"
    if cmd == "load":
        mass = val("cargo_mass")
        to = v.get("destination_company") or ""
        return f"Hauling {v.get('cargo') or 'cargo'}" + (f" ({mass})" if mass not in ("—", "") else "") + \
            (f" for {to} in {v.get('destination_city')}." if to and v.get("destination_city") else ".")
    if cmd == "route":
        return f"{val('route')} · {val('navigation_km')} to go."
    if cmd == "eta":
        drive = overlay_fields._num(v.get("navigation_time")) / 60
        text = f"About {_dur(drive)} of driving left" if drive else "Almost there"
        if v.get("job_delivery_time_abs"):
            m = overlay_fields._num(v.get("delivery_eta_min"))
            return text + (f" · running late {_dur(-m)}!" if m < 0 else f" · deadline in {_dur(m)}.")
        return text + "."
    return None


def _dur(minutes):
    """90 -> '1h 30m', 45 -> '45 min'."""
    m = int(round(abs(minutes)))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"


class Limiter:
    """A per-command cooldown plus a cap on messages in a window (Twitch: 20 in 30 s for a normal account)."""

    def __init__(self, cooldown=15.0, burst=20, window=30.0, clock=time.monotonic):
        self.cooldown, self.burst, self.window, self.clock = cooldown, burst, window, clock
        self.last, self.sent = {}, []

    def ok(self, cmd):
        now = self.clock()
        self.sent = [t for t in self.sent if now - t < self.window]
        if len(self.sent) >= self.burst or now - self.last.get(cmd, -1e9) < self.cooldown:
            return False
        self.last[cmd] = now
        self.sent.append(now)
        return True


def reply_for(app, cmd, platform):
    """The reply for this PC's driver's live truck, cleaned and cut to the platform's length."""
    from .api import _overlay_extras
    from .telemetry.service import HUB, local_user
    with app.app_context():
        uid = local_user()
        e = HUB.get(uid) if uid else None
        v = (e or {}).get("frame", {}).get("values") if e else None
        hud = _overlay_extras(uid, v) if v else {}
        imperial = units_for(v.get("game") if v else None) == "imperial"
        text = answer(cmd, v, hud, imperial, enabled_cmds())
    return safe(text, MAX_LEN[platform]) if text else None


# ------------------------------------------------------------------------------------------------ http
def _http(method, url, form=None, body=None, headers=None, timeout=15):
    """(status, json) for one HTTPS call. The tests replace this function."""
    h = {"User-Agent": f"FleetManagerPro/{VERSION}", "Accept": "application/json", **(headers or {})}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 - fixed https endpoints
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


# ------------------------------------------------------------------------------------------------ sign-in
def _client(platform):
    if platform == "twitch":
        return db.setting("twitch_client_id", ""), ""
    return db.setting("yt_client_id", ""), db.setting("yt_client_secret", "")


def device_start(platform):
    """Ask for a device code. Returns the pending dict shown in Settings, or raises ValueError with a reason."""
    cid, secret = _client(platform)
    if not cid or (platform == "youtube" and not secret):
        raise ValueError("Paste your app's client ID" + (" and client secret" if platform == "youtube" else "") + " first.")
    if platform == "twitch":
        code, d = _http("POST", f"{TWITCH_ID}/device", form={"client_id": cid, "scopes": "chat:read chat:edit"})
        url = d.get("verification_uri") or "https://www.twitch.tv/activate"
    else:
        code, d = _http("POST", GOOGLE_DEVICE, form={"client_id": cid, "scope": YT_SCOPE})
        url = d.get("verification_url") or "https://www.google.com/device"
    if code != 200 or not d.get("device_code"):
        raise ValueError(f"{'Twitch' if platform == 'twitch' else 'Google'} refused the client ID "
                         f"({str(d.get('message') or d.get('error_description') or d.get('error') or code)[:120]}).")
    pending = {"user_code": str(d.get("user_code", ""))[:20], "url": url, "device_code": d["device_code"],
               "interval": max(2, int(d.get("interval") or 5)), "expires": time.time() + int(d.get("expires_in") or 600)}
    _set(platform, pending=pending, detail="")
    return pending


def device_check(platform):
    """Poll once: 'pending', 'done', or a message for a problem. Saves the tokens when approved."""
    with _lock:
        p = state[platform]["pending"]
    if not p:
        return "No sign-in is waiting."
    if time.time() > p["expires"]:
        _set(platform, pending=None)
        return "The code ran out. Press Connect again."
    cid, secret = _client(platform)
    if platform == "twitch":
        code, d = _http("POST", f"{TWITCH_ID}/token", form={"client_id": cid, "scopes": "chat:read chat:edit",
                                                          "device_code": p["device_code"], "grant_type": DEVICE_GRANT})
    else:
        code, d = _http("POST", GOOGLE_TOKEN, form={"client_id": cid, "client_secret": secret,
                                                     "device_code": p["device_code"], "grant_type": DEVICE_GRANT})
    err = str(d.get("error") or d.get("message") or "")
    if code != 200 or not d.get("access_token"):
        if "pending" in err or "slow_down" in err:
            return "pending"
        _set(platform, pending=None)
        return "The sign-in was turned down." if "denied" in err else f"The sign-in didn't finish ({err[:80] or code})."
    _save_tokens(platform, d)
    _set(platform, pending=None, detail="", status="connecting")
    if platform == "twitch":
        login = twitch_validate()
        if not login:
            return "Twitch didn't accept the new sign-in."
    else:
        code, ch = _http("GET", f"{YT_API}/channels?part=snippet&mine=true", headers=_yt_auth())
        title = ((ch.get("items") or [{}])[0].get("snippet") or {}).get("title", "") if code == 200 else ""
        db.set_setting("yt_channel", title[:100])
        _set("youtube", account=title[:100])
    db.set_setting(f"stream_chat_{'twitch' if platform == 'twitch' else 'yt'}_on", "1")
    return "done"


def _device_wait(app, platform):
    while not _stop.is_set():
        with _lock:
            p = state[platform]["pending"]
        if not p:
            return
        _stop.wait(p["interval"])
        with _lock:
            if state[platform]["pending"] is not p:
                return                                    # cancelled, signed out or started again meanwhile
        try:
            with app.app_context():
                r = device_check(platform)
        except (OSError, ValueError) as e:
            r = f"Couldn't reach the sign-in server ({str(e)[:80]})."
        if r == "pending":
            continue
        if r != "done":
            _set(platform, detail=r, status="error")
        return


def _save_tokens(platform, d):
    pre = "twitch" if platform == "twitch" else "yt"
    db.set_setting(f"{pre}_token", d["access_token"])
    if d.get("refresh_token"):
        db.set_setting(f"{pre}_refresh", d["refresh_token"])
    db.set_setting(f"{pre}_token_exp", str(int(time.time() + int(d.get("expires_in") or 3600) - 60)))


def _refresh(platform):
    pre = "twitch" if platform == "twitch" else "yt"
    rt = db.setting(f"{pre}_refresh", "")
    cid, secret = _client(platform)
    if not rt or not cid:
        return False
    form = {"client_id": cid, "grant_type": "refresh_token", "refresh_token": rt}
    if platform == "youtube":
        form["client_secret"] = secret
    code, d = _http("POST", f"{TWITCH_ID}/token" if platform == "twitch" else GOOGLE_TOKEN, form=form)
    if code != 200 or not d.get("access_token"):
        return False
    _save_tokens(platform, d)
    return True


def forget(platform):
    pre = "twitch" if platform == "twitch" else "yt"
    for k in (f"{pre}_token", f"{pre}_refresh", f"{pre}_token_exp", "twitch_login" if pre == "twitch" else "yt_channel"):
        db.set_setting(k, "")
    db.set_setting(f"stream_chat_{pre}_on", "0")
    _set(platform, status="off", account="", detail="", pending=None)


# ------------------------------------------------------------------------------------------------ Twitch
def twitch_validate():
    """Check the token (Twitch asks apps to do this hourly), refreshing it once if needed. Returns the login or ''."""
    for attempt in (0, 1):
        tok = db.setting("twitch_token", "")
        if tok:
            code, d = _http("GET", f"{TWITCH_ID}/validate", headers={"Authorization": f"OAuth {tok}"})
            if code == 200 and d.get("login"):
                login = re.sub(r"[^a-z0-9_]", "", str(d["login"]).lower())[:25]
                db.set_setting("twitch_login", login)
                _set("twitch", account=login)
                return login
        if attempt == 0 and not _refresh("twitch"):
            break
    return ""


def twitch_run_once(app, tok, login, host=TWITCH_HOST, port=TWITCH_PORT, tls=True, stop=None, limiter=None, max_s=3600):
    """One IRC session until it drops, the bot is switched off, or an hour passes (time to validate the token again).
    Returns None to reconnect, or 'auth' when Twitch refused the sign-in."""
    stop = stop or _stop
    limiter = limiter or Limiter(cooldown())
    raw = socket.create_connection((host, port), timeout=15)
    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if tls else raw
    sock.settimeout(1.0)
    chan = "#" + login

    def send(line):
        sock.sendall((line.replace("\r", " ").replace("\n", " ") + "\r\n").encode("utf-8"))
    try:
        send(f"PASS oauth:{tok}")
        send(f"NICK {login}")
        send(f"JOIN {chan}")
        buf, started, checked = b"", time.time(), time.time()
        while not stop.is_set() and time.time() - started < max_s:
            if time.time() - checked > 5:
                checked = time.time()
                with app.app_context():
                    if db.setting("stream_chat_twitch_on", "0") != "1" or db.setting("twitch_token", "") != tok:
                        return None
            try:
                got = sock.recv(4096)
            except socket.timeout:
                continue
            if not got:
                return None
            buf += got
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                line = line.decode("utf-8", "replace")
                if line.startswith("PING"):
                    send("PONG" + line[4:])
                elif " NOTICE * :" in line and ("authentication failed" in line.lower() or "improperly formatted" in line.lower()):
                    return "auth"
                elif " 001 " in line:
                    _set("twitch", status="online", detail="", account=login)
                    log.info("Twitch chat connected as %s", login)
                elif " PRIVMSG " in line:
                    m = re.match(r"^(?:@\S+ )?:([^!\s]+)!\S+ PRIVMSG (#\S+) :(.*)$", line)
                    if not m or m.group(1).lower() == login:
                        continue                          # our own account's lines are never answered
                    cmd = parse(m.group(3))
                    if not cmd or not limiter.ok(cmd):
                        continue
                    text = reply_for(app, cmd, "twitch")
                    if text:
                        send(f"PRIVMSG {chan} :{text}")
                        with _lock:
                            state["twitch"]["answered"] += 1
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _twitch_loop(app):
    wait = 2
    while not _stop.is_set():
        with app.app_context():
            on = db.setting("stream_chat_twitch_on", "0") == "1" and bool(db.setting("twitch_token", ""))
            login = twitch_validate() if on else ""
            tok = db.setting("twitch_token", "")
        if not on:
            if state["twitch"]["status"] != "error":
                _set("twitch", status="off")
            _stop.wait(5)
            continue
        if not login:
            _set("twitch", status="error", detail="Twitch didn't accept the sign-in. Press Connect Twitch again.")
            _stop.wait(60)
            continue
        _set("twitch", status="connecting")
        try:
            r = twitch_run_once(app, tok, login)
            if r == "auth":
                with app.app_context():
                    _refresh("twitch")
            wait = 2
        except OSError as e:
            _set("twitch", status="connecting", detail=f"Can't reach Twitch chat ({str(e)[:100]}); trying again.")
            log.info("Twitch chat: %s; retrying in %ss", e, wait)
        _stop.wait(wait)
        wait = min(wait * 2, 300)


# ------------------------------------------------------------------------------------------------ YouTube
def _yt_auth():
    return {"Authorization": "Bearer " + db.setting("yt_token", "")}


def _yt_token_ok():
    try:
        exp = float(db.setting("yt_token_exp", "0") or 0)
    except ValueError:
        exp = 0
    return bool(db.setting("yt_token", "")) and (time.time() < exp or _refresh("youtube"))


def _yt_error(d):
    """The reason of a Google API error ('quotaExceeded', ...), or ''."""
    err = d.get("error") if isinstance(d, dict) else None
    errs = (err.get("errors") if isinstance(err, dict) else None) or [{}]
    return str((errs[0] or {}).get("reason") or "")


def yt_run_once(app, stop=None, limiter=None, sleep=None, polls=None):
    """Find the live broadcast and answer its chat until it ends. Returns None (look again), 'offline' (no live
    stream right now), 'quota' (the daily quota is used up) or 'auth' (sign in again)."""
    stop = stop or _stop
    sleep = sleep or stop.wait
    limiter = limiter or Limiter(max(30, cooldown()), burst=10, window=60)
    with app.app_context():
        if not _yt_token_ok():
            return "auth"
        code, d = _http("GET", f"{YT_API}/liveBroadcasts?part=snippet&broadcastStatus=active&broadcastType=all&maxResults=5",
                        headers=_yt_auth())
    if code == 401:
        return "auth"
    if code == 403 and _yt_error(d) in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
        return "quota"
    if code != 200:
        raise OSError(f"YouTube answered {code} {_yt_error(d)}")
    chat = next((i["snippet"]["liveChatId"] for i in d.get("items") or [] if (i.get("snippet") or {}).get("liveChatId")), "")
    if not chat:
        return "offline"
    _set("youtube", status="online", detail="")
    log.info("YouTube live chat found; answering commands")
    page, first, mine, n = "", True, set(), 0
    while not stop.is_set() and (polls is None or n < polls):
        n += 1
        with app.app_context():
            if db.setting("stream_chat_yt_on", "0") != "1" or not _yt_token_ok():
                return None
            q = {"liveChatId": chat, "part": "snippet,authorDetails", "maxResults": 200}
            if page:
                q["pageToken"] = page
            code, d = _http("GET", f"{YT_API}/liveChat/messages?" + urllib.parse.urlencode(q), headers=_yt_auth())
        if code == 401:
            return "auth"
        if code == 403 and _yt_error(d) in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
            return "quota"
        if code in (403, 404):
            return None                                   # the chat ended or was turned off
        if code != 200:
            raise OSError(f"YouTube answered {code} {_yt_error(d)}")
        page = d.get("nextPageToken") or page
        if not first:                                     # the first page is the chat so far: don't answer old messages
            for it in d.get("items") or []:
                sn = it.get("snippet") or {}
                if it.get("id") in mine or sn.get("type") != "textMessageEvent":
                    continue
                cmd = parse(sn.get("displayMessage") or (sn.get("textMessageDetails") or {}).get("messageText"))
                if not cmd or not limiter.ok(cmd):
                    continue
                text = reply_for(app, cmd, "youtube")
                if not text:
                    continue
                with app.app_context():
                    c2, r = _http("POST", f"{YT_API}/liveChat/messages?part=snippet", headers=_yt_auth(),
                                  body={"snippet": {"liveChatId": chat, "type": "textMessageEvent",
                                                    "textMessageDetails": {"messageText": text}}})
                if c2 == 200:
                    mine.add(r.get("id"))
                    with _lock:
                        state["youtube"]["answered"] += 1
                elif c2 == 403 and _yt_error(r) in ("quotaExceeded", "dailyLimitExceeded"):
                    return "quota"
        first = False
        sleep(max(YT_MIN_POLL, (d.get("pollingIntervalMillis") or 0) / 1000.0))
    return None


def _yt_loop(app):
    wait = 2
    while not _stop.is_set():
        with app.app_context():
            on = db.setting("stream_chat_yt_on", "0") == "1" and bool(db.setting("yt_token", ""))
        if not on:
            if state["youtube"]["status"] != "error":
                _set("youtube", status="off")
            _stop.wait(5)
            continue
        if state["youtube"]["status"] == "off":
            _set("youtube", status="connecting", account=db_get("yt_channel", app))
        try:
            r = yt_run_once(app)
            wait = 2
            if r == "offline":
                _set("youtube", status="waiting", detail="Signed in. Commands start when your live stream starts.")
                _stop.wait(120)
            elif r == "quota":
                _set("youtube", status="waiting", detail="YouTube's daily quota for your app is used up. It resets at midnight Pacific time.")
                _stop.wait(3600)
            elif r == "auth":
                _set("youtube", status="error", detail="YouTube didn't accept the sign-in. Press Connect YouTube again.")
                _stop.wait(60)
            continue
        except (OSError, ValueError, KeyError) as e:
            _set("youtube", status="connecting", detail=f"Can't reach YouTube ({str(e)[:100]}); trying again.")
            log.info("YouTube chat: %s; retrying in %ss", e, wait)
        _stop.wait(wait)
        wait = min(wait * 2, 300)


def db_get(key, app):
    with app.app_context():
        return db.setting(key, "")


# ------------------------------------------------------------------------------------------------ start / stop
def start(app):
    """Start both chat threads (the real program; the tests drive the pieces directly)."""
    _stop.clear()
    for name, fn in (("twitch", _twitch_loop), ("youtube", _yt_loop)):
        t = _threads.get(name)
        if not (t and t.is_alive()):
            _threads[name] = threading.Thread(target=fn, args=(app,), daemon=True, name=f"chat-{name}")
            _threads[name].start()


def stop():
    _stop.set()


# ------------------------------------------------------------------------------------------------ Settings
def _back():
    return redirect(url_for("pages.settings", tab="integrations") + "#stream-chat")


@bp.route("/settings/stream-chat", methods=["POST"])
@login_required(role="owner")
def settings_save():
    f = request.form
    for field, key in (("twitch_client_id", "twitch_client_id"), ("yt_client_id", "yt_client_id"),
                       ("yt_client_secret", "yt_client_secret")):
        new = f.get(field, "").strip()
        if not new:
            continue                                     # blank keeps what's saved (the secret is never shown again)
        if not CLIENT_RX.match(new):
            flash("That client ID or secret doesn't look right. Copy it again from the developer console.", "error")
            return _back()
        if new != db.setting(key, ""):
            db.set_setting(key, new)
            forget("twitch" if key.startswith("twitch") else "youtube")
    db.set_setting("stream_chat_cmds", ",".join(c for c in COMMANDS if f.get(f"cmd_{c}") == "1"))
    try:
        db.set_setting("stream_chat_cooldown", str(max(5, min(300, int(f.get("cooldown") or 15)))))
    except ValueError:
        pass
    for p, pre in (("twitch", "twitch"), ("youtube", "yt")):
        db.set_setting(f"stream_chat_{pre}_on", "1" if f.get(f"{pre}_on") == "1" and db.setting(f"{pre}_token", "") else "0")
    db.audit(user()["id"], "settings", "Stream chat commands saved")
    flash("Stream chat settings saved.", "success")
    return _back()


@bp.route("/settings/stream-chat/<platform>/<action>", methods=["POST"])
@login_required(role="owner")
def settings_action(platform, action):
    if platform not in ("twitch", "youtube") or action not in ("connect", "disconnect"):
        abort(404)
    name = "Twitch" if platform == "twitch" else "YouTube"
    if action == "disconnect":
        forget(platform)
        db.audit(user()["id"], "settings", f"Stream chat: {name} signed out")
        flash(f"{name} is signed out. Fleet Manager Pro won't answer in that chat.", "success")
        return _back()
    try:
        device_start(platform)
    except (ValueError, OSError) as e:
        flash(str(e) if isinstance(e, ValueError) else f"Couldn't reach {name} ({str(e)[:80]}).", "error")
        return _back()
    from flask import current_app
    threading.Thread(target=_device_wait, args=(current_app._get_current_object(), platform), daemon=True,
                     name=f"chat-signin-{platform}").start()
    db.audit(user()["id"], "settings", f"Stream chat: {name} sign-in started")
    return _back()


@bp.route("/settings/stream-chat/status")
@login_required(role="owner")
def settings_status():
    return jsonify(view())


def view():
    """What Settings > Integrations shows. Never a token, secret or device code."""
    with _lock:
        s = {p: dict(v) for p, v in state.items()}
    out = {"cmds": enabled_cmds(), "all_cmds": COMMANDS, "cooldown": cooldown()}
    for p, pre in (("twitch", "twitch"), ("youtube", "yt")):
        pend = s[p].pop("pending")
        signed = bool(db.setting(f"{pre}_token", ""))
        on = db.setting(f"stream_chat_{pre}_on", "0") == "1" and signed
        out[p] = {**s[p], "on": on, "signed_in": signed, "status": s[p]["status"] if on or s[p]["status"] == "error" else "off",
                  "account": s[p]["account"] or db.setting("twitch_login" if p == "twitch" else "yt_channel", ""),
                  "has_client": bool(db.setting(f"{pre}_client_id", "")),
                  "has_secret": bool(db.setting("yt_client_secret", "")) if p == "youtube" else True,
                  "pending": {"user_code": pend["user_code"], "url": pend["url"]} if pend and time.time() < pend["expires"] else None}
    return out
