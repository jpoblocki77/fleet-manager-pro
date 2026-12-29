"""Discord commands through the Owner's own bot: /stats, /leaderboard, /nextload and /driver.

The Owner makes a bot in the Discord Developer Portal, pastes its token in Settings > Integrations and invites it to
their server. While Fleet Manager Pro runs, this module keeps one connection to Discord's gateway (a small WebSocket
client below: no extra library), registers the four slash commands and answers them from the company database.

No privileged intents are needed: slash commands arrive as INTERACTION_CREATE whatever the intents. The token is kept in
the company database (setting discord_bot_token), never shown again on a page and masked in the logs.
Members are matched by the Discord username on their Fleet Manager Pro profile.
"""
import base64
import hashlib
import json
import logging
import os
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Blueprint, flash, redirect, request, url_for

from . import VERSION, db, i18n
from .auth import login_required, user

log = logging.getLogger(__name__)
bp = Blueprint("discord_bot", __name__)

API = "https://discord.com/api/v10"
GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
UA = f"DiscordBot (fleet-manager-pro, {VERSION})"
TOKEN_RX = re.compile(r"^[A-Za-z0-9_\-]{18,40}\.[A-Za-z0-9_\-]{4,10}\.[A-Za-z0-9_\-]{20,60}$")
FATAL = {4004: "Discord refused the bot token. Reset it in the Developer Portal (Bot > Reset Token) and paste the new one.",
         4010: "Discord refused the connection (invalid shard).", 4011: "The bot is in too many servers for one connection.",
         4012: "Discord refused the connection (API version).", 4013: "Discord refused the connection (intents).",
         4014: "Discord refused the connection (intents not allowed)."}
EPHEMERAL = 64

PERIOD = {"type": 3, "name": "period", "description": "Time span (default: last 30 days)",
          "choices": [{"name": "Last 7 days", "value": "week"}, {"name": "Last 30 days", "value": "month"},
                      {"name": "Last 365 days", "value": "year"}, {"name": "All time", "value": "all"}]}
GAME = {"type": 3, "name": "game", "description": "Which game (default: the company's)",
        "choices": [{"name": "American Truck Simulator", "value": "ats"}, {"name": "Euro Truck Simulator 2", "value": "ets2"}]}
COMMANDS = [
    {"name": "stats", "type": 1, "description": "Company totals: loads, distance, revenue and profit", "options": [PERIOD, GAME]},
    {"name": "leaderboard", "type": 1, "description": "Top drivers of the company", "options": [
        {"type": 3, "name": "by", "description": "Rank by (default: distance)",
         "choices": [{"name": "Distance", "value": "km"}, {"name": "Deliveries", "value": "jobs"},
                     {"name": "Revenue", "value": "revenue"}, {"name": "XP earned", "value": "xp"}]}, PERIOD, GAME]},
    {"name": "nextload", "type": 1, "description": "The best next loads from your save game (only you see it)", "options": [GAME]},
    {"name": "driver", "type": 1, "description": "A driver's card: level, loads, distance", "options": [
        {"type": 6, "name": "member", "description": "A Discord member (default: you)"},
        {"type": 3, "name": "name", "description": "Or their name in Fleet Manager Pro", "max_length": 64}]},
]

state = {"status": "off", "detail": "", "bot": "", "app_id": "", "guilds": 0, "since": None, "answered": 0}
_lock = threading.Lock()
_thread = None
_stop = threading.Event()


def token():
    return (db.setting("discord_bot_token", "") or "").strip()


def enabled():
    return db.setting("discord_bot_on", "0") == "1" and bool(token())


def invite_url(app_id=None):
    app_id = app_id or state.get("app_id") or db.setting("discord_bot_app_id", "")
    if not app_id:
        return ""
    return ("https://discord.com/oauth2/authorize?" +
            urllib.parse.urlencode({"client_id": app_id, "scope": "bot applications.commands", "permissions": "0"}))


# ------------------------------------------------------------------------------------------- WebSocket client
class Closed(Exception):
    def __init__(self, code=None, reason=""):
        super().__init__(f"closed {code} {reason}")
        self.code, self.reason = code, reason


class WS:
    """A minimal RFC 6455 client: text messages, ping/pong, close. Enough for Discord's JSON gateway."""

    def __init__(self, url, timeout=15):
        u = urllib.parse.urlsplit(url)
        secure = u.scheme == "wss"
        host, port = u.hostname, u.port or (443 if secure else 80)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        raw = socket.create_connection((host, port), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if secure else raw
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: {UA}\r\n\r\n").encode())
        deadline = time.time() + timeout
        while b"\r\n\r\n" not in self.buf:
            if not self._fill(deadline):
                raise Closed(None, "no answer to the WebSocket handshake")
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise Closed(None, f"handshake refused: {lines[0][:80]}")
        want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()  # nosec B324  # the RFC 6455 handshake, not security
        got = next((l.split(":", 1)[1].strip() for l in lines[1:] if l.lower().startswith("sec-websocket-accept:")), "")
        if got != want:
            raise Closed(None, "handshake answer didn't match")

    def _fill(self, deadline):
        """Read more bytes into the buffer; False when the deadline passes first."""
        left = deadline - time.time()
        if left <= 0:
            return False
        self.sock.settimeout(left)
        try:
            data = self.sock.recv(65536)
        except (socket.timeout, TimeoutError):
            return False
        except ssl.SSLWantReadError:
            return False
        if not data:
            raise Closed(None, "connection lost")
        self.buf += data
        return True

    def _frame(self):
        """One complete frame from the buffer: (fin, opcode, payload) or None."""
        b = self.buf
        if len(b) < 2:
            return None
        n, at = b[1] & 0x7F, 2
        if n == 126:
            if len(b) < 4:
                return None
            n, at = int.from_bytes(b[2:4], "big"), 4
        elif n == 127:
            if len(b) < 10:
                return None
            n, at = int.from_bytes(b[2:10], "big"), 10
        mask = None
        if b[1] & 0x80:
            if len(b) < at + 4:
                return None
            mask, at = b[at:at + 4], at + 4
        if len(b) < at + n:
            return None
        data = b[at:at + n]
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        self.buf = b[at + n:]
        return bool(b[0] & 0x80), b[0] & 0x0F, data

    def send(self, data, opcode=1):
        payload = data.encode() if isinstance(data, str) else data
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))

    def recv(self, timeout):
        """The next text message (str), or None when nothing complete arrives within timeout seconds."""
        deadline = time.time() + max(0.0, timeout)
        parts = []
        while True:
            fr = self._frame()
            if fr is None:
                if not self._fill(deadline if not parts else time.time() + 30):
                    if parts:
                        raise Closed(None, "message cut off")
                    return None
                continue
            fin, op, data = fr
            if op == 9:
                self.send(data, 10)
            elif op == 10:
                pass
            elif op == 8:
                code = int.from_bytes(data[:2], "big") if len(data) >= 2 else None
                raise Closed(code, data[2:].decode("utf-8", "replace"))
            elif op in (0, 1, 2):
                parts.append(data)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self, code=1000):
        try:
            self.send(code.to_bytes(2, "big"), 8)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------------------------------- REST
def rest(method, path, body=None, tok=None, retry=True):
    """A Discord REST call with the bot token. Returns the JSON answer (or None); raises urllib.error.HTTPError."""
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bot {tok or token()}", "User-Agent": UA,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310  # fixed https:// address
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        if e.code == 429 and retry:
            try:
                wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
            except ValueError:
                wait = 2
            time.sleep(min(wait, 30))
            return rest(method, path, body, tok, retry=False)
        raise


def _in(text, lang):
    """One piece of text in a language: a sentence, or a label of one word."""
    out = i18n.tr(text, lang)
    return i18n.tr_word(text, lang) if out == text else out


def _t(text):
    """Answer text in the company's language (Settings > Company > Language)."""
    return _in(text, i18n.company_lang())


def localized(commands=None):
    """The commands with German, Polish, Spanish and French descriptions and choices: Discord shows them to members whose own
    Discord is set to that language (everyone else sees English)."""
    def walk(x):
        if isinstance(x, list):
            return [walk(i) for i in x]
        if not isinstance(x, dict):
            return x
        x = {k: walk(v) for k, v in x.items()}
        for field in ("description", "name") if "value" in x else ("description",):
            if isinstance(x.get(field), str):
                loc = {lang: tx[:100] for lang in ("de", "pl", "es-ES", "fr") if (tx := _in(x[field], lang[:2])) != x[field]}
                if loc:
                    x[field + "_localizations"] = loc
        return x
    return walk(COMMANDS if commands is None else commands)


def register(app_id, tok=None):
    """Put the four commands in place (one call; only when they changed since the last time)."""
    cmds = localized()
    digest = hashlib.sha256(json.dumps([app_id, cmds], sort_keys=True).encode()).hexdigest()[:16]
    if db.setting("discord_bot_cmds", "") == digest:
        return False
    rest("PUT", f"/applications/{app_id}/commands", cmds, tok)
    db.set_setting("discord_bot_cmds", digest)
    return True


def reply(interaction, data, deferred=False):
    """Answer an interaction: right away (type 4) or, after a 'thinking…' (type 5), by editing the original."""
    if deferred:
        rest("PATCH", f"/webhooks/{interaction['application_id']}/{interaction['token']}/messages/@original", data)
    else:
        rest("POST", f"/interactions/{interaction['id']}/{interaction['token']}/callback", {"type": 4, "data": data})


# ------------------------------------------------------------------------------------------- commands
def _norm(name):
    n = (name or "").strip().lower().lstrip("@")
    return re.sub(r"#0+$", "", n) if re.search(r"#\d{4}$", n) else n


def member_for(discord_user):
    """The Fleet Manager Pro member whose profile carries this Discord user's name (username, or legacy name#1234)."""
    if not discord_user:
        return None
    names = {_norm(discord_user.get("username"))}
    disc = discord_user.get("discriminator") or "0"
    if disc not in ("0", "0000"):
        names.add(_norm(f"{discord_user.get('username')}#{disc}"))
    for u in db.q("SELECT * FROM users WHERE status!='removed' AND discord!=''"):
        if _norm(u["discord"]) in names:
            return u
    return None


def _opts(interaction):
    return {o["name"]: o.get("value") for o in (interaction.get("data") or {}).get("options") or []}


def _color():
    c = (db.setting("company_color", "") or "#c8102e").lstrip("#")
    try:
        return int(c, 16)
    except ValueError:
        return 0xC8102E


def _since(period):
    from .pages import period_start
    return period_start(period or "month")


PERIOD_TXT = {"week": "Last 7 days", "month": "Last 30 days", "year": "Last 365 days", "all": "All time"}


def _game_sql(game, args, col="j.game"):
    if game in ("ats", "ets2"):
        args.append(game)
        return f" AND {col}=?"
    return ""


def _embed(title, desc="", fields=(), footer=None):
    e = {"title": title[:256], "color": _color(), "description": desc[:4000],
         "fields": [{"name": n[:256], "value": (v or "—")[:1024], "inline": inline} for n, v, inline in fields][:25]}
    e["footer"] = {"text": (footer or f"{db.setting('company_name', '') or 'Fleet Manager Pro'} · Fleet Manager Pro")[:2048]}
    return e


def cmd_stats(o):
    from .reports import _units, money_txt
    period = o.get("period") or "month"
    args = [_since(period)]
    gsql = _game_sql(o.get("game"), args)
    r = db.one(f"""SELECT COUNT(*) n, COALESCE(SUM(j.driven_km),0) km, COALESCE(SUM(j.revenue),0) rev,
                   COALESCE(SUM(j.profit),0) profit, COALESCE(SUM(j.cargo_mass),0)/1000.0 t, COUNT(DISTINCT j.user_id) drivers
                   FROM jobs j WHERE j.status='delivered' AND j.finished_at>=? {gsql}""", tuple(args))  # nosec B608  # fixed SQL; values are ? parameters
    unit, per = _units()
    trucks = db.val("SELECT COUNT(*) FROM trucks WHERE status NOT IN ('sold','returned')", (), 0)
    fields = [(_t("Deliveries"), f"{r['n']:,}", True), (_t("Distance"), f"{r['km'] / per:,.0f} {unit}", True),
              (_t("Cargo"), f"{r['t']:,.0f} t", True), (_t("Drivers on the road"), f"{r['drivers']}", True),
              (_t("Trucks"), f"{trucks}", True)]
    if db.setting("discord_bot_money", "1") == "1":
        fields[3:3] = [(_t("Revenue"), money_txt(r["rev"]), True), (_t("Profit"), money_txt(r["profit"]), True)]
    g = {"ats": " · ATS", "ets2": " · ETS2"}.get(o.get("game") or "", "")
    name = db.setting("company_name", "") or _t("Company")
    return {"embeds": [_embed(f"{name} — {_t(PERIOD_TXT.get(period, period))}{g}", "", fields)]}


BY = {"km": ("Distance", "SUM(j.driven_km)"), "jobs": ("Deliveries", "COUNT(*)"),
      "revenue": ("Revenue", "SUM(j.revenue)"), "xp": ("XP earned", "SUM(j.xp)")}


def cmd_leaderboard(o):
    from .reports import _units, money_txt
    by = o.get("by") if o.get("by") in BY else "km"
    if by == "revenue" and db.setting("discord_bot_money", "1") != "1":
        by = "km"
    period = o.get("period") or "month"
    args = [_since(period)]
    gsql = _game_sql(o.get("game"), args)
    rows = db.q(f"""SELECT u.display_name, {BY[by][1]} value FROM jobs j JOIN users u ON u.id=j.user_id
                    WHERE j.status='delivered' AND j.finished_at>=? {gsql} AND u.status!='removed'
                    GROUP BY u.id ORDER BY value DESC LIMIT 10""", tuple(args))  # nosec B608  # column from the fixed BY table; values are ? parameters
    unit, per = _units()

    def show(v):
        if by == "km":
            return f"{(v or 0) / per:,.0f} {unit}"
        if by == "revenue":
            return money_txt(v or 0)
        return f"{int(v or 0):,}"
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i] if i < 3 else f'`{i + 1:>2}.`'} **{r['display_name']}** — {show(r['value'])}" for i, r in enumerate(rows)]
    return {"embeds": [_embed(_t(f"Leaderboard — {_t(BY[by][0])} · {_t(PERIOD_TXT.get(period, period))}"),
                              "\n".join(lines) or _t("No deliveries in that time yet."))]}


def _not_linked():
    return {"content": _t("I don't know who you are in Fleet Manager Pro yet. Open **My Profile** there and put your "
                          "Discord username in the Discord box, then try again."), "flags": EPHEMERAL}


def cmd_driver(o, interaction):
    from .reports import _units, money_txt
    from . import economy
    u = None
    if o.get("name"):
        n = str(o["name"]).strip()
        u = db.one("SELECT * FROM users WHERE status!='removed' AND (display_name=? COLLATE NOCASE OR username=? COLLATE NOCASE)", (n, n))
        if not u:
            return {"content": _t(f"No driver called “{n[:64]}” in {db.setting('company_name', '') or _t('the company')}."),
                    "flags": EPHEMERAL}
    else:
        who = (interaction.get("data") or {}).get("resolved", {}).get("users", {}).get(str(o.get("member"))) if o.get("member") \
            else (interaction.get("member") or {}).get("user") or interaction.get("user")
        u = member_for(who)
        if not u:
            if o.get("member"):
                return {"content": _t("That member hasn't put their Discord username on their Fleet Manager Pro profile."),
                        "flags": EPHEMERAL}
            return _not_linked()
    unit, per = _units()
    tot = db.one("""SELECT COUNT(*) n, COALESCE(SUM(driven_km),0) km, COALESCE(SUM(revenue),0) rev, AVG(score) score,
                    MAX(finished_at) last FROM jobs WHERE user_id=? AND status='delivered'""", (u["id"],))
    month = db.one("""SELECT COUNT(*) n, COALESCE(SUM(driven_km),0) km FROM jobs WHERE user_id=? AND status='delivered'
                      AND finished_at>=?""", (u["id"], _since("month")))
    last = db.one("""SELECT source_city, destination_city, cargo FROM jobs WHERE user_id=? AND status='delivered'
                     ORDER BY finished_at DESC LIMIT 1""", (u["id"],))
    p = economy.progress(u["xp"] or 0)
    fields = [(_t("Level"), f"{p['level']} · {_t(p['rank']['name'])}", True), (_t("Deliveries"), f"{tot['n']:,}", True),
              (_t("Distance"), f"{tot['km'] / per:,.0f} {unit}", True),
              (_t("Last 30 days"), _t(f"{month['n']} loads · {month['km'] / per:,.0f} {unit}"), True)]
    if tot["score"] is not None:
        fields.append((_t("Average score"), f"{tot['score']:.0f}", True))
    if db.setting("discord_bot_money", "1") == "1":
        fields.append((_t("Revenue earned"), money_txt(tot["rev"]), True))
    if last:
        fields.append((_t("Last delivery"),
                       f"{last['cargo'] or _t('Cargo')}: {last['source_city']} → {last['destination_city']}", False))
    return {"embeds": [_embed(f"{u['display_name']} — {_t(_role_name(u))}", (u["bio"] or "")[:300], fields)]}


def _role_name(u):
    from .roles import label
    return label(u)


def cmd_nextload(o, interaction, app):
    """Reads the save game on this PC: the caller's own linked save (the Owner: also the company's)."""
    from . import nextload, savegame, savemoney
    from .reports import _units, money_txt
    u = member_for((interaction.get("member") or {}).get("user") or interaction.get("user"))
    if not u:
        return _not_linked()
    games = ["ats", "ets2"]
    game = o.get("game") if o.get("game") in games else (db.setting("default_game", "ats") or "ats")
    mine = next((l for l in savemoney.links() if l["game"] == game and
                 (l["user_id"] == u["id"] or (l["account"] == "company" and u["role"] == "owner"))), None)
    if not mine:
        return {"content": _t(f"Best next load reads your {game.upper()} save game on the PC running Fleet Manager Pro, and "
                              f"no {game.upper()} save there is linked to you. Link it on the **Save Money** page (or ask "
                              f"the Owner)."),
                "flags": EPHEMERAL}
    with app.test_request_context("/"):
        profiles = savegame.list_profiles(game, app.config.get("SAVE_DIRS"))
        if not any(p["dir"] == mine["profile"] for p in profiles):
            return {"content": _t("Your linked save isn't on this PC any more. Link it again on the Save Money page."),
                    "flags": EPHEMERAL}
        only_state = nextload.in_state(u["id"], game)          # the Jobs choice on Best next load
        c = nextload.compute(u, game, mine["profile"], limit=3, in_state=only_state)
    if not c["rows"]:
        return {"content": _t(c["err"] or "No good loads found in your save right now."), "flags": EPHEMERAL}
    unit, per = _units()
    lines = []
    for i, r in enumerate(c["rows"], 1):
        parts = [_t(f"{money_txt(r['profit'])} profit"), _t(f"{r['loaded_km'] / per:,.0f} {unit} loaded")]
        if r_empty := round(r["empty_km"] / per):
            parts[-1] += " + " + _t(f"{r_empty} {unit} empty")
        if r.get("deal"):
            parts.append(_t(f"contract +{r['deal']['pct']:g}%"))
        lines.append(f"**{i}. {r['from_city']} → {r['to_city']}** — {r['cargo']}\n" + " · ".join(parts))
    start = (c["here"] or "").title()
    save = c["save"]["name"] if c["save"] else "?"
    foot = _t(f"From {start or _t('where you are')} · save “{save}”")
    if only_state and c["state"]:
        foot += " · " + (_t(f"Only jobs that stay in {c['state']}") if c["stay"] else
                         _t(f"Only jobs picked up in {c['state']}"))
    return {"embeds": [_embed(_t(f"Best next loads — {game.upper()}"), "\n\n".join(lines), footer=foot)],
            "flags": EPHEMERAL}


def answer(interaction, app):
    """The reply for one slash command (a dict for Discord's message data)."""
    name = (interaction.get("data") or {}).get("name")
    o = _opts(interaction)
    with app.app_context():
        if name == "stats":
            return cmd_stats(o)
        if name == "leaderboard":
            return cmd_leaderboard(o)
        if name == "driver":
            return cmd_driver(o, interaction)
        if name == "nextload":
            return cmd_nextload(o, interaction, app)
        return {"content": _t("I don't know that command."), "flags": EPHEMERAL}


def handle(interaction, app):
    """Answer one INTERACTION_CREATE (slash commands only; type 1 pings are answered with a pong)."""
    if interaction.get("type") == 1:
        rest("POST", f"/interactions/{interaction['id']}/{interaction['token']}/callback", {"type": 1})
        return
    if interaction.get("type") != 2:
        return
    slow = (interaction.get("data") or {}).get("name") == "nextload"
    if slow:      # reading a save can take longer than Discord's 3 seconds: say "thinking…" first (only to the caller)
        rest("POST", f"/interactions/{interaction['id']}/{interaction['token']}/callback",
             {"type": 5, "data": {"flags": EPHEMERAL}})
    try:
        data = answer(interaction, app)
    except Exception:  # noqa: BLE001  # one bad answer never stops the bot
        log.exception("Discord command %s failed", (interaction.get("data") or {}).get("name"))
        with app.app_context():
            data = {"content": _t("Something went wrong answering that. The Owner can find the details in the logs."),
                    "flags": EPHEMERAL}
    data.setdefault("allowed_mentions", {"parse": []})
    if slow:
        data.pop("flags", None)
    reply(interaction, data, deferred=slow)
    with _lock:
        state["answered"] += 1


# ------------------------------------------------------------------------------------------- gateway connection
def _set(**kw):
    with _lock:
        state.update(kw)


def run_once(app, tok, url=GATEWAY, stop=None):
    """One gateway session, until it drops, the token changes or the bot is switched off.
    Returns None to reconnect, or a message for a problem that reconnecting won't fix."""
    stop = stop or _stop
    with app.app_context():
        try:
            me = rest("GET", "/oauth2/applications/@me", tok=tok)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return FATAL[4004]
            raise
        app_id = str(me["id"])
        _set(app_id=app_id)
        db.set_setting("discord_bot_app_id", app_id)
        register(app_id, tok)
    ws = WS(url)
    try:
        hello = json.loads(ws.recv(20) or "{}")
        if hello.get("op") != 10:
            return None
        every = hello["d"]["heartbeat_interval"] / 1000.0
        next_beat = time.time() + every * random.random()  # nosec B311  # jitter, as Discord asks
        ws.send(json.dumps({"op": 2, "d": {"token": tok, "intents": 0,
                                           "properties": {"os": "windows", "browser": "fleet-manager-pro", "device": "fleet-manager-pro"}}}))
        seq, acked, checked = None, True, time.time()
        while not stop.is_set():
            now = time.time()
            if now >= next_beat:
                if not acked:
                    return None                       # no answer to the last heartbeat: a dead link, reconnect
                ws.send(json.dumps({"op": 1, "d": seq}))
                acked, next_beat = False, now + every
            if now - checked > 5:
                checked = now
                with app.app_context():
                    if not enabled() or token() != tok:
                        return None
            raw = ws.recv(min(1.0, max(0.05, next_beat - time.time())))
            if raw is None:
                continue
            msg = json.loads(raw)
            op = msg.get("op")
            if msg.get("s") is not None:
                seq = msg["s"]
            if op == 11:
                acked = True
            elif op == 1:
                ws.send(json.dumps({"op": 1, "d": seq}))
            elif op in (7, 9):
                return None
            elif op == 0 and msg.get("t") == "READY":
                u = msg["d"]["user"]
                tag = u["username"] + (f"#{u['discriminator']}" if u.get("discriminator") not in (None, "0") else "")
                _set(status="online", bot=tag, guilds=len(msg["d"].get("guilds") or []), since=time.time(), detail="")
                log.info("Discord bot online as %s in %s servers", tag, state["guilds"])
            elif op == 0 and msg.get("t") == "GUILD_CREATE":
                pass
            elif op == 0 and msg.get("t") == "INTERACTION_CREATE":
                threading.Thread(target=_safe_handle, args=(msg["d"], app), daemon=True, name="discord-cmd").start()
        return None
    except Closed as e:
        if e.code in FATAL:
            return FATAL[e.code]
        log.info("Discord gateway closed (%s %s); reconnecting", e.code, e.reason)
        return None
    finally:
        ws.close()


def _safe_handle(interaction, app):
    try:
        handle(interaction, app)
    except Exception:  # noqa: BLE001
        log.exception("couldn't answer a Discord command")


def _loop(app):
    wait, last_fatal_tok = 2, None
    while not _stop.is_set():
        with app.app_context():
            on, tok = enabled(), token()
        if not on:
            _set(status="off", detail="", bot="", guilds=0, since=None)
            _stop.wait(5)
            continue
        if tok == last_fatal_tok:                 # a refused token: wait for a new one
            _stop.wait(5)
            continue
        _set(status="connecting", detail="")
        try:
            problem = run_once(app, tok)
            if problem:
                last_fatal_tok = tok
                _set(status="error", detail=problem, bot="", guilds=0)
                log.warning("Discord bot stopped: %s", problem)
                continue
            wait = 2
        except (OSError, Closed, ValueError, KeyError, urllib.error.URLError) as e:
            _set(status="connecting", detail=f"Can't reach Discord ({str(e)[:120]}); trying again.")
            log.info("Discord bot: %s; retrying in %ss", e, wait)
        _stop.wait(wait)
        wait = min(wait * 2, 300)


def start(app):
    """Start the bot thread (the real program; the tests drive run_once/handle directly)."""
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(app,), daemon=True, name="discord-bot")
    _thread.start()


def stop():
    _stop.set()


# ------------------------------------------------------------------------------------------- Settings
@bp.route("/settings/discord-bot", methods=["POST"])
@login_required(role="owner")
def settings_save():
    f = request.form
    if f.get("remove") == "1":
        for k in ("discord_bot_token", "discord_bot_app_id", "discord_bot_cmds"):
            db.set_setting(k, "")
        db.set_setting("discord_bot_on", "0")
        db.audit(user()["id"], "settings", "Discord bot removed")
        flash("The bot token is removed. Fleet Manager Pro won't connect to Discord. You can also kick the bot from your server.", "success")
        return redirect(url_for("pages.settings", tab="integrations") + "#discord-bot")
    new = re.sub(r"\s+", "", f.get("discord_bot_token", ""))
    if new.lower().startswith("bot"):
        new = new[3:]
    if new:
        if not TOKEN_RX.match(new):
            flash("That doesn't look like a bot token. In the Developer Portal open your app > Bot > Reset Token, then copy the "
                  "whole token (it has two dots in it).", "error")
            return redirect(url_for("pages.settings", tab="integrations") + "#discord-bot")
        if new != token():
            db.set_setting("discord_bot_token", new)
            db.set_setting("discord_bot_cmds", "")
            _set(status="connecting" if f.get("discord_bot_on") == "1" else "off", detail="")
    db.set_setting("discord_bot_on", "1" if f.get("discord_bot_on") == "1" and token() else "0")
    db.set_setting("discord_bot_money", "1" if f.get("discord_bot_money") == "1" else "0")
    db.audit(user()["id"], "settings", "Discord bot " + ("on" if enabled() else "off"))
    if f.get("discord_bot_on") == "1" and not token():
        flash("Paste the bot token first.", "error")
    else:
        flash("Discord bot settings saved." + (" It connects within a few seconds." if enabled() else ""), "success")
    return redirect(url_for("pages.settings", tab="integrations") + "#discord-bot")


def view():
    """What Settings > Integrations shows."""
    with _lock:
        s = dict(state)
    if not enabled():
        s["status"] = "off" if s["status"] != "error" or not token() else s["status"]
    return {"has_token": bool(token()), "on": db.setting("discord_bot_on", "0") == "1", "money": db.setting("discord_bot_money", "1") == "1",
            "invite": invite_url(), **s}
