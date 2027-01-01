"""Connect drivers with a join code, through the Fleet Manager server (2.2.16). No port forward, firewall rule or
router change: both PCs only make outgoing connections.

The Owner presses Invite a driver and gets a one-time code. The driver types it into Join a company in their own
Fleet Manager Pro. From then on the driver's app opens a local "company window" at http://127.0.0.1:<port> that
forwards every request (pages, sign-in, the telemetry agent) to the server, which hands it to the Owner's app; the
Owner's app runs it through its own pages and sends the answer back the same way.

Everything that passes is end-to-end encrypted (X25519 -> HKDF -> AES-GCM). The key is mixed with the join code
itself, which the server only ever sees hashed until the driver uses it, so the server can't read or change what
passes. Keys live in data/relay.json, not in fleet.db, so a company that is sold doesn't hand its links to the buyer.
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import serialization

from . import db, licensing, online_id

log = logging.getLogger("fmpro.relay")

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"       # no 0/O, 1/I/L lookalikes
FIRST_PORT = 8770
MAX_REQUEST = 2 * 1024 * 1024
MAX_RESPONSE = 10 * 1024 * 1024
SKEW = 120
HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate", "te", "trailer",
       "transfer-encoding", "upgrade", "host", "content-length", "forwarded", "x-real-ip"}
_lock = threading.RLock()
_state = {"dir": None, "host": None, "windows": {}, "pool": None}


# ------------------------------------------------------------------ keys and storage
def _b64(b):
    return base64.b64encode(b).decode()


def _ub64(s):
    return base64.b64decode(s.encode() if isinstance(s, str) else s)


def _new_priv():
    return _b64(X25519PrivateKey.generate().private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                                          serialization.NoEncryption()))


def _pub(priv_b64):
    k = X25519PrivateKey.from_private_bytes(_ub64(priv_b64))
    return _b64(k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def norm(code):
    c = re.sub(r"[^A-Z0-9]", "", str(code or "").upper())
    return c if c.startswith("FMP") else "FMP" + c


def code_hash(code):
    return hashlib.sha256(norm(code).encode()).hexdigest()


def new_code():
    r = "".join(secrets.choice(ALPHABET) for _ in range(10))
    return f"FMP-{r[:5]}-{r[5:]}"


def keys(priv_b64, peer_pub_b64, code):
    """(driver->owner key, owner->driver key) for one link."""
    shared = X25519PrivateKey.from_private_bytes(_ub64(priv_b64)).exchange(
        X25519PublicKey.from_public_bytes(_ub64(peer_pub_b64)))
    salt = hashlib.sha256(b"fmp-relay:" + norm(code).encode()).digest()
    out = []
    for d in (b"c2h", b"h2c"):
        out.append(HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=b"fmp-relay " + d).derive(shared))
    return out


def seal(key, obj):
    n = secrets.token_bytes(12)
    return _b64(n + AESGCM(key).encrypt(n, json.dumps(obj, separators=(",", ":")).encode(), None))


def open_(key, data):
    raw = _ub64(data)
    return json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], None))


def _path():
    return os.path.join(_state["dir"] or ".", "relay.json")


def load():
    with _lock:
        try:
            with open(_path(), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d.setdefault("invites", {})       # owner: code_hash -> {uid, code, expires}
        d.setdefault("links", {})         # owner: link_id -> {uid, code, client_pub}
        d.setdefault("joined", [])        # driver: companies this PC joined
        return d


def save(d):
    with _lock:
        if not d.get("priv"):
            d["priv"] = _new_priv()
        tmp = _path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, _path())


def setup(app):
    _state["dir"] = app.config.get("DATA_DIR") or "."


def _body(**kw):
    return online_id.body(product=licensing.PRODUCT, **kw)


# ------------------------------------------------------------------ owner: invites and links
def enabled():
    return db.setting("relay_on", "0") == "1"


def invite(uid, company):
    """A one-time join code for this member. Registers only its hash with the server."""
    with _lock:
        d = load()
        if not d.get("priv"):
            d["priv"] = _new_priv()
            save(d)
    code = new_code()
    r = licensing._post("/v1/relay/invite", _body(code_hash=code_hash(code), host_pub=_pub(d["priv"]), company=company))
    now = time.time()
    with _lock:                         # load, change, save under the lock: the poll thread writes this file too
        d = load()
        d["invites"] = {h: v for h, v in d["invites"].items() if v.get("expires", 0) > now}
        d["invites"][code_hash(code)] = {"uid": int(uid), "code": norm(code), "expires": now + 48 * 3600}
        save(d)
    return code, r.get("expires", "")


def links_for(uid=None):
    d = load()
    return [dict(v, link_id=k) for k, v in d["links"].items() if uid is None or v["uid"] == uid]


def pending_for(uid):
    now = time.time()
    return [v for v in load()["invites"].values() if v["uid"] == uid and v.get("expires", 0) > now]


def disconnect(link_id):
    with _lock:
        d = load()
        d["links"].pop(link_id, None)
        save(d)
    try:
        licensing._post("/v1/relay/revoke", _body(link_id=link_id))
    except (licensing.ServerRefused, ConnectionError) as e:
        log.warning("relay revoke %s: %s", link_id, e)


def disconnect_user(uid):
    for l in links_for(uid):
        disconnect(l["link_id"])
    with _lock:
        d = load()
        d["invites"] = {h: v for h, v in d["invites"].items() if v["uid"] != uid}
        save(d)


def _reconcile(server_links):
    """The server's list of live links is the truth: claimed invites become links, dropped links go."""
    with _lock:
        d, changed = load(), False
        live = {l["link_id"]: l for l in server_links or [] if isinstance(l, dict)}
        for lid, l in live.items():
            if lid not in d["links"] and l.get("code_hash") in d["invites"]:
                inv = d["invites"].pop(l["code_hash"])
                d["links"][lid] = {"uid": inv["uid"], "code": inv["code"], "client_pub": l["client_pub"],
                                   "since": time.time()}
                changed = True
        for lid in [k for k in d["links"] if k not in live]:
            del d["links"][lid]
            changed = True
        if changed:
            save(d)
        return d


def _addr(link_id):
    """A documentation-only address per link (never local, never on the LAN): sign-in limits stay per driver."""
    h = hashlib.sha256(link_id.encode()).hexdigest()
    return f"2001:db8::{h[:4]}:{h[4:8]}"


def serve_one(app, d, item, seen):
    """Run one driver's encrypted request through this app; return the encrypted answer (or None to drop it)."""
    link = d["links"].get(item.get("link"))
    if not link:
        return None
    c2h, h2c = keys(d["priv"], link["client_pub"], link["code"])
    try:
        m = open_(c2h, item["data"])
    except Exception:                                   # noqa: BLE001 - tampered or wrong key: drop it
        return None
    nonce = str(m.get("n", ""))
    if abs(time.time() - float(m.get("t", 0))) > SKEW or not nonce or nonce in seen:
        return None
    seen[nonce] = time.time()
    with app.app_context():
        u = db.q("SELECT status FROM users WHERE id=?", (link["uid"],))
    if not u or u[0]["status"] not in ("active", "on_leave"):
        return seal(h2c, {"n": nonce, "s": 403, "h": [["Content-Type", "text/plain"], ["X-FMP-Ended", "1"]],
                          "b": _b64(ENDED)})
    from werkzeug.test import EnvironBuilder, run_wsgi_app
    host = str(m.get("host") or "127.0.0.1")
    if not re.fullmatch(r"(127\.0\.0\.1|localhost):\d{2,5}", host):
        host = "127.0.0.1"
    hdrs = [(k, v) for k, v in (m.get("h") or []) if isinstance(k, str) and isinstance(v, str)
            and k.lower() not in HOP and not k.lower().startswith("x-forwarded")]
    b = _ub64(m.get("b") or "")
    env = EnvironBuilder(path=str(m.get("p") or "/"), method=str(m.get("m") or "GET")[:10], headers=hdrs, data=b,
                         base_url=f"http://{host}",
                         environ_base={"REMOTE_ADDR": _addr(item["link"]), "fmpro.relay_user": link["uid"]}).get_environ()
    it, status, rh = run_wsgi_app(app, env, buffered=True)
    try:
        body = b"".join(it)
    finally:
        if hasattr(it, "close"):
            it.close()
    if len(body) > MAX_RESPONSE:
        status, rh, body = "502 Too large", [("Content-Type", "text/plain")], b"That page is too large to send this way."
    from . import linked
    with app.app_context():
        held = linked.held(item["link"])
    out = [[k, v] for k, v in rh] + ([["X-FMP-Linked", "1"]] if held else [])       # an inspection waits for this driver
    return seal(h2c, {"n": nonce, "s": int(str(status).split()[0]), "h": out, "b": _b64(body)})


def host_loop(app, stop):
    """Owner's PC: wait for drivers' requests at the server and answer them. Runs while Connect with a code is on."""
    pool = ThreadPoolExecutor(8, thread_name_prefix="relay")
    seen = {}
    while not stop.is_set():
        with app.app_context():
            on = enabled() and bool(online_id.company_id())
            body = _body() if on else None
        if not on:
            stop.wait(10)
            continue
        try:
            r = licensing._post("/v1/relay/poll", body, timeout=40)
        except (licensing.ServerRefused, ConnectionError, OSError) as e:
            log.info("relay poll: %s", e)
            stop.wait(15)
            continue
        if stop.is_set():                               # switched off while waiting: answer nothing more
            break
        d = _reconcile(r.get("links"))
        t = time.time()
        for k in [k for k, v in seen.items() if t - v > 2 * SKEW]:
            del seen[k]
        hk = r.get("hk")
        for item in r.get("requests") or []:
            pool.submit(_answer, app, d, item, seen, hk)
    pool.shutdown(wait=False)


def _answer(app, d, item, seen, hk):
    try:
        data = serve_one(app, d, item, seen)
        if data:
            licensing._post("/v1/relay/reply", {"hk": hk, "replies": [{"id": item["id"], "data": data}]}, timeout=20)
    except Exception as e:                              # noqa: BLE001 - one bad request never stops the loop
        log.warning("relay answer: %s", e)


def stop_host():
    stop, _state["host"] = _state["host"], None
    if stop:
        stop.set()


def start_host(app):
    setup(app)
    if _state["host"]:
        return
    stop = threading.Event()
    _state["host"] = stop
    threading.Thread(target=host_loop, args=(app, stop), daemon=True, name="relay-host").start()


# ------------------------------------------------------------------ driver: join and company windows
class Offline(Exception):
    pass


ENDED = b"Your place in this company has ended."


class Ended(licensing.ServerRefused):
    """The company ended this link, or the account it belongs to there is no longer active."""
    def __init__(self, message="Your place in this company has ended."):
        super().__init__("ended", message)


def join(code):
    """Claim a join code. Returns the joined company's entry (already saved and opened)."""
    priv = _new_priv()
    r = licensing._post("/v1/relay/claim", {"code": norm(code), "client_pub": _pub(priv)})
    e = {"link_id": r["link_id"], "secret": r["link_secret"], "host_pub": r["host_pub"], "company": r.get("company") or
         "Company", "code": norm(code), "priv": priv, "joined": time.time()}
    old = [j for j in load()["joined"] if j.get("host_pub") == e["host_pub"]]   # joined this company before
    for j in old:                                       # the new code replaces it; its window's address is kept
        leave(j["link_id"])
    used = {j.get("port") for j in load()["joined"]}
    keep = [j.get("port") for j in old if j.get("port")]
    e["port"] = next(p for p in keep[:1] + list(range(FIRST_PORT, FIRST_PORT + 200)) if p not in used and _free(p))
    e["token"] = ""
    try:                                                # never under the lock: on one PC the answer needs it
        _hello(e)
    except Offline:                                     # the code is used up now: keep the link, ask again later
        log.info("relay join: %s is offline; its details come when it's back", e["company"])
    with _lock:
        d = load()
        d["joined"].append(e)
        save(d)
    open_window(e)
    return e


def _hello(e):
    """The company's name and this member's agent token, from the Owner's PC. Saves them when they change."""
    hello = call(e, "GET", "/relay/hello")
    if hello["s"] != 200:
        return False
    h = json.loads(hello["b"])
    e["company"], e["token"] = h.get("company") or e["company"], h.get("token") or ""
    with _lock:
        d = load()
        for j in d["joined"]:
            if j["link_id"] == e["link_id"]:
                j["company"], j["token"] = e["company"], e["token"]
                save(d)
    return bool(e["token"])


def leave(link_id):
    with _lock:
        d = load()
        e = next((j for j in d["joined"] if j["link_id"] == link_id), None)
        d["joined"] = [j for j in d["joined"] if j["link_id"] != link_id]
        save(d)
    w = _state["windows"].pop(link_id, None) if e else None
    if w:
        w.shutdown()
        w.server_close()
    from . import offasks, offcopy
    offcopy.forget(link_id)
    offasks.dropped(link_id)
    if e:
        try:
            licensing._post("/v1/relay/leave", {"link_id": link_id, "link_secret": e["secret"]})
        except (licensing.ServerRefused, ConnectionError) as ex:
            log.warning("relay leave: %s", ex)


def joined():
    return [dict(j, open=j["link_id"] in _state["windows"]) for j in load()["joined"]]


def _free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def call(e, method, path, headers=(), body=b"", host=None):
    """Send one request to the company's PC through the server; returns {s, h, b(bytes)}."""
    c2h, h2c = keys(e["priv"], e["host_pub"], e["code"])
    nonce = secrets.token_hex(12)
    msg = {"t": time.time(), "n": nonce, "m": method, "p": path, "h": [list(x) for x in headers], "b": _b64(body),
           "host": host or f"127.0.0.1:{e.get('port') or FIRST_PORT}"}
    try:
        r = licensing._post("/v1/relay/request", {"link_id": e["link_id"], "link_secret": e["secret"],
                                                  "data": seal(c2h, msg)}, timeout=45)
    except licensing.ServerRefused as ex:
        if ex.code in ("offline", "timeout", "busy"):
            raise Offline(ex.message)
        if ex.code == "unlinked":
            raise Ended(ex.message)
        raise
    out = open_(h2c, r["data"])
    if out.get("n") != nonce:
        raise ConnectionError("The answer didn't match the request.")
    out["b"] = _ub64(out.get("b") or "")
    if out.get("s") == 403 and (out["b"] == ENDED or any(
            str(k).lower() == "x-fmp-ended" for k, _ in out.get("h") or [])):
        raise Ended()
    return out


def drop_ended(e):
    """Take an ended company off My companies (in the background: its own window may be the one asking)."""
    log.info("relay: %s ended this PC's link; taking it off My companies", e.get("company"))
    threading.Thread(target=leave, args=(e["link_id"],), name="relay-drop", daemon=True).start()


def _flag_keys():
    from .telemetry import reader
    return [f[0] for f in reader.FIELDS if len(f) > 1 and f[1] == "flags"] + [
        "fine_amount", "toll_amount", "ferry_amount", "train_amount", "refuel_amount"]


class _Window(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FleetManagerPro-CompanyWindow"
    entry = None
    last = {"flags": None, "t": 0.0}

    def log_message(self, *a):
        pass

    def _go(self):
        e = self.server.entry
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_REQUEST:
            # read and drop the body first (up to a cap): replying while the sender is still uploading makes Windows
            # reset the connection, and the browser shows a network error instead of the 413
            left = min(n, 4 * MAX_REQUEST)
            try:
                while left > 0:
                    got = self.rfile.read(min(65536, left))
                    if not got:
                        break
                    left -= len(got)
            except OSError:
                pass
            self.close_connection = True
            return self._send(413, [("Content-Type", "text/plain"), ("Connection", "close")], b"Too large.")
        body = self.rfile.read(n) if n else b""
        if self.command == "POST" and self.path.split("?")[0] == "/api/agent/frame" and self._skip(body):
            return self._send(200, [("Content-Type", "application/json")], b'{"ok":true}')
        from . import offcopy
        lid, now, here = e["link_id"], time.time(), self.path.split("?")[0]
        secret = offcopy.secret_of(lid, self.headers.get("Cookie"))
        if here == "/__copy/online":                    # asked by the offline copy's own page
            return self._send(200, [("Content-Type", "application/json"), ("Cache-Control", "no-store")],
                              b'{"online":true}' if self._online(e) else b'{"online":false}')
        if self.command == "GET" and now < self.server.off_until and here.startswith(("/static/", "/api/")):
            if self._copy(offcopy, lid, here, secret):  # just found to be off: don't ask again for every picture
                return None
        if self.command == "POST" and b"csrf=offline" in body and self._copy(offcopy, lid, here, secret, body):
            return None                                 # pressed in the copy, whether or not the company is back
        hdrs = self._cookies_in([(k, v) for k, v in self.headers.items() if k.lower() not in HOP])
        try:
            r = call(e, self.command, self.path, hdrs, body, host=self.headers.get("Host"))
        except Offline:
            self.server.off_until = now + 10
            if self._copy(offcopy, lid, here, secret):
                return None
            return self._offline(e)
        except Ended:
            drop_ended(e)
            return self._send(410, [("Content-Type", "text/html; charset=utf-8")], _page(
                e["company"], f"Your place in {e['company']} has ended, so it has been taken off My companies on "
                              "this PC. To come back, ask the company for a new join code."))
        except licensing.ServerRefused as ex:
            return self._send(502, [("Content-Type", "text/html; charset=utf-8")], _page(
                e["company"], ex.message + (" Ask the company for a new join code." if ex.code == "unlinked" else "")))
        except (ConnectionError, OSError, ValueError) as ex:
            if self._copy(offcopy, lid, here, secret):
                return None
            return self._send(502, [("Content-Type", "text/html; charset=utf-8")],
                              _page(e["company"], f"Couldn't reach the Fleet Manager server: {ex}", retry=True))
        hs = []
        self.server.off_until = 0
        if self.command == "POST" and here == "/logout" and int(r.get("s") or 0) == 302:
            offcopy.forget(lid)                         # signed out: nothing of the company stays readable here
        elif self.command == "POST" and not here.startswith(("/api/", "/relay/")) and offcopy.made(lid):
            offcopy.soon(lid, offcopy.SOON)             # the driver changed something: the copy should have it
        for k, v in r.get("h") or []:
            kl = k.lower()
            if kl in HOP or kl == "strict-transport-security":
                continue
            if kl == "x-fmp-linked":
                from . import linked
                linked.poke(e["link_id"])
                continue
            if kl == "x-fmp-copy":
                if v == "off":
                    offcopy.forget(lid)
                elif re.fullmatch(r"[0-9a-f]{64};[01]", v) and self.headers.get("Sec-Fetch-Dest", "document") == "document":
                    c = offcopy.allow(lid, secret, v[:64], v[-1] == "1")
                    if c:
                        hs.append(("Set-Cookie", c))
                continue
            if kl == "set-cookie":
                v = re.sub(r"^fmp_session=", f"fmp_session_{self.server.server_port}=", v)
                v = re.sub(r";\s*Secure", "", v, flags=re.I)
            hs.append((k, v))
        self._send(int(r.get("s") or 502), hs, r["b"])

    def _cookies_in(self, hdrs):
        """A browser shares its cookies between all ports of this PC, so each company's sign-in has its own name here:
        signing in to one never signs the driver out of another, or of their own company."""
        mine, out = f"fmp_session_{self.server.server_port}", []
        for k, v in hdrs:
            if k.lower() == "cookie":
                keep = []
                for c in v.split(";"):
                    n, _, x = c.strip().partition("=")
                    if n == mine:
                        keep.append("fmp_session=" + x)
                    elif not n.startswith(("fmp_session", "fmp_copy_")):
                        keep.append(c.strip())
                v = "; ".join(keep)
                if not v:
                    continue
            out.append((k, v))
        return out

    def _online(self, e):
        """Is the company back? Asked at most once in 10 seconds, however many pages are open."""
        st, t = self.server.ping, time.time()
        if t - st["t"] >= 10:
            st["t"] = t
            try:
                st["on"] = call(e, "GET", "/relay/hello")["s"] == 200
            except (Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError):
                st["on"] = False
        return st["on"]

    def _copy(self, offcopy, lid, here, secret, body=b""):
        """Show the offline copy (offcopy.py), if this browser may see it. False when it may not."""
        if not (secret or here.startswith("/static/")) or not re.fullmatch(r"(127\.0\.0\.1|localhost):\d{2,5}", self.headers.get("Host") or ""):
            return False
        if self.command not in ("GET", "HEAD") and (self.headers.get("X-Agent-Token") or self.headers.get("Origin", "http://" + self.headers["Host"])
                                                    != "http://" + self.headers["Host"]):
            return False
        if here.startswith("/static/") and self.command == "GET":
            f = offcopy.static_file(here)
            a = (200, [("Content-Type", f[0]), ("Cache-Control", "no-cache")], f[1]) if f else (404, [("Content-Type", "text/plain")], b"")
        elif here.startswith("/api/") or self.headers.get("Sec-Fetch-Dest", "document") != "document":
            a = 503, [("Content-Type", "application/json")], b'{"error":"offline"}'
        else:
            a = offcopy.answer(lid, self.command, self.path, secret, f"fmp_session_{self.server.server_port}", body)
            db.done()                                   # this thread is the browser's and ends with it
        if not a:
            return False
        self._send(*a)
        return True

    def _skip(self, body):
        """Agent frames: send one every 2 s, plus any frame with a delivery, fine, toll or refuel in it."""
        try:
            f = json.loads(body).get("frame") or json.loads(body)
            flags = tuple(f.get(k) for k in _flag_keys())
        except (ValueError, AttributeError):
            return False
        st, t = self.server.last, time.time()
        if flags != st["flags"] or t - st["t"] >= 2:
            st["flags"], st["t"] = flags, t
            return False
        return True

    def _offline(self, e):
        self._send(503, [("Content-Type", "text/html; charset=utf-8"), ("Retry-After", "15")],
                   _page(e["company"], f"{e['company']}'s PC is offline (Fleet Manager Pro isn't open there). "
                                       "This page tries again every 15 seconds. Loads you finish meanwhile are kept on this PC and sent when it's back.", retry=True))

    def _send(self, status, headers, body):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _go


def _page(company, msg, retry=False):
    from html import escape
    return (f"<!doctype html><meta charset=utf-8><title>{escape(company)}</title>"
            + ('<meta http-equiv="refresh" content="15">' if retry else "")
            + "<body style=\"font-family:system-ui;max-width:560px;margin:60px auto;padding:0 20px\">"
            f"<h2>{escape(company)}</h2><p>{escape(msg)}</p></body>").encode()


def open_window(e):
    """Start the local company window and the telemetry agent for one joined company."""
    if e["link_id"] in _state["windows"]:
        return
    port = e.get("port") or FIRST_PORT
    if not _free(port):
        port = next(p for p in range(FIRST_PORT, FIRST_PORT + 200) if _free(p))
        with _lock:
            d = load()
            for j in d["joined"]:
                if j["link_id"] == e["link_id"]:
                    j["port"] = port
            save(d)
        e["port"] = port
    srv = ThreadingHTTPServer(("127.0.0.1", port), _Window)
    srv.daemon_threads = True
    srv.entry, srv.last = e, {"flags": None, "t": 0.0}
    srv.off_until, srv.ping = 0, {"t": 0, "on": False}
    _state["windows"][e["link_id"]] = srv
    threading.Thread(target=srv.serve_forever, daemon=True, name=f"relay-window-{port}").start()
    if os.environ.get("FMP_RELAY_NO_AGENT") != "1":
        threading.Thread(target=_agent, args=(srv, e), daemon=True, name=f"relay-agent-{port}").start()


def _agent(srv, e):
    """The telemetry agent for one joined company; waits for its token first if the Owner's PC was off at join."""
    from .telemetry import service
    url = f"http://127.0.0.1:{e['port']}"
    try:
        while not e.get("token"):
            if _state["windows"].get(e["link_id"]) is not srv:
                return                                  # left meanwhile
            try:
                if _hello(e):
                    break
            except Ended:
                drop_ended(e)
                return
            except (Offline, licensing.ServerRefused, ConnectionError, OSError):
                pass
            time.sleep(30)
        service.run_agent(url, e["token"], join=True)
    except Exception as ex:                             # noqa: BLE001
        log.warning("relay agent %s: %s", url, ex)


def start_driver(app):
    setup(app)
    for e in load()["joined"]:
        try:
            open_window(e)
        except OSError as ex:
            log.warning("relay window %s: %s", e.get("company"), ex)


def start(app):
    """At start-up: the Owner's side (it waits quietly while switched off) and every joined company's window."""
    start_host(app)
    start_driver(app)
    from . import linked, offcopy
    linked.start(app)
    threading.Thread(target=offcopy.loop, daemon=True, name="relay-copies").start()
