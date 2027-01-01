"""The offline copy of a company joined with a code (2.2.72): its driver can still read their main pages while the
company's PC is off. Nothing can be changed in it.

The company's side (pages, serve) renders the pages exactly as this driver sees them. The driver's side (the rest)
fetches them in the background and keeps them in data/offline, sealed for a key that only the browsers that signed in to the
company hold: the file alone, or another browser on the same PC, shows nothing.

It is deleted when the driver signs out, leaves, or is removed, when their password changes, when the Owner turns
copies off, and after 30 days without reaching the company."""
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
import zlib
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from . import db

log = logging.getLogger("fmpro.relay")

KEEP = 30 * 86400
EVERY, SOON, GAP = 900, 30, 120        # seconds: between two copies / after a sign-in or a change / never closer than this
BROWSERS = 10
MAX_PAGES, MAX_SIZE = 80, 40 * 1024 * 1024
LOADS, CHATS = 10, 5
MAIN = ("/", "/jobs", "/dispatch", "/compliance?tab=logbook", "/compliance?tab=dvir", "/compliance?tab=inspections", "/compliance?tab=violations",
        "/messages", "/announcements", "/handbook", "/profile", "/expense-claims", "/cdl", "/medical-card", "/bank", "/money", "/bills",
        "/credit-card", "/events", "/trucks", "/fuel", "/training")
NOTES = {"missing": "/relay/copy/note/missing", "nosave": "/relay/copy/note/nosave", "out": "/relay/copy/note/out"}
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'")
_lock = threading.RLock()
_open, _due, _last, _busy = {}, {}, {}, set()      # link_id -> the unlocked key / when to copy next / when last tried / copying now


# ------------------------------------------------------------------------------------------------ the company
def on():
    return db.setting("offline_copies", "1") == "1"


def grant(u):
    """What a browser signed in as this member proves. It changes with the password, like their sign-in."""
    return hashlib.sha256(f"fmp-copy:{u['id']}:{u['password_hash']}".encode()).hexdigest()


def game(u=None):
    """The game the logbook opens with for this member."""
    from . import auth, compliance_views
    u = u or auth.user()
    v = compliance_views._live_values(u["id"]) or {}
    return v["game"] if v.get("game") in ("ats", "ets2") else u["game_pref"] if u["game_pref"] in ("ats", "ets2") else db.setting("default_game", "ats")


def pages(uid):
    """The addresses this driver's copy holds."""
    out = list(MAIN) + [f"/drivers/{uid}/records"]
    out += [f"/jobs/{r['id']}" for r in db.q("SELECT id FROM jobs WHERE user_id=? ORDER BY COALESCE(finished_at, started_at) DESC LIMIT ?", (uid, LOADS))]
    out += [f"/messages?with={r['o']}" for r in db.q(
        "SELECT CASE WHEN from_id=? THEN to_id ELSE from_id END o, MAX(created_at) t FROM messages WHERE to_id IS NOT NULL AND (from_id=? OR to_id=?) "
        "GROUP BY o ORDER BY t DESC LIMIT ?", (uid, uid, uid, CHATS))]
    return out


def _as(app, uid, path, **how):
    """Ask this app for a page as this member: (status, headers, body)."""
    from werkzeug.test import EnvironBuilder, run_wsgi_app
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    cookie = app.session_interface.get_signing_serializer(app).dumps({"uid": uid, "pv": u["password_hash"][-16:], "csrf": "offline"})
    env = EnvironBuilder(path=path, headers=[("Cookie", f"{app.config['SESSION_COOKIE_NAME']}={cookie}")], base_url="http://127.0.0.1",
                         environ_base={"REMOTE_ADDR": "127.0.0.1", "fmpro.copy": True, **how.pop("env", {})}, **how).get_environ()
    with app.app_context():                     # its own g: the request asking for this is someone else's as far as it goes
        it, status, h = run_wsgi_app(app, env, buffered=True)
        try:
            body = b"".join(it)
        finally:
            if hasattr(it, "close"):
                it.close()
    return int(status.split()[0]), h, body


def render(app, uid, path):
    """One page as this member sees it, or None when it isn't there for them. Opening it marks nothing as read or seen."""
    status, _h, body = _as(app, uid, path)
    return body if status == 200 else None


def press(app, uid, path, form, at):
    """Send a form as this member (offasks.py): (status, [(category, message)] the page would have shown)."""
    status, h, _b = _as(app, uid, path, method="POST", data={**form, "csrf": "offline"}, env={"fmpro.asked_at": at})
    name, notes = app.config["SESSION_COOKIE_NAME"] + "=", []
    for c in h.getlist("Set-Cookie"):
        if c.startswith(name):
            notes = app.session_interface.get_signing_serializer(app).loads(c[len(name):].split(";")[0]).get("_flashes") or []
    return status, [tuple(x) for x in notes]


# ------------------------------------------------------------------------------------------------ the driver's PC: storage
def _base(link_id):
    from . import relay
    return os.path.join(relay._state["dir"] or ".", "offline", hashlib.sha256(link_id.encode()).hexdigest()[:20])


def cookie_name(link_id):
    return "fmp_copy_" + hashlib.sha256(link_id.encode()).hexdigest()[:10]


def _meta(link_id):
    try:
        with open(_base(link_id) + ".json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _save(link_id, m):
    _write(_base(link_id) + ".json", json.dumps(m).encode())


def _wrap_key(secret):
    return hashlib.sha256(b"fmp-copy-browser:" + secret.encode()).digest()


def _box(priv, pub):
    from . import relay
    return relay.keys(priv, pub, "FMPCOPY")[0]


def forget(link_id):
    """Delete a company's copy from this PC."""
    with _lock:
        _open.pop(link_id, None)
        _due.pop(link_id, None)
        for ext in (".json", ".bin", ".json.tmp", ".bin.tmp"):
            try:
                os.remove(_base(link_id) + ext)
            except FileNotFoundError:
                pass
            except OSError as e:
                log.warning("offline copy %s: %s", ext, e)


def _unlock(link_id, secret, m=None):
    """The copy's key, for a browser that holds its part; None for any other."""
    from . import relay
    m = m or _meta(link_id)
    w = (m or {}).get("browsers", {}).get(hashlib.sha256((secret or "").encode()).hexdigest()) if secret else None
    if not w:
        return None
    try:
        k = relay.open_(_wrap_key(secret), w)["k"]
    except Exception:  # noqa: BLE001  # a damaged file is the same as no copy
        return None
    _open[link_id] = k
    return k


def allow(link_id, secret, grant_, keep):
    """A browser is signed in to the company: let it open the copy. Returns the cookie to set, or None when it has it."""
    from . import relay
    with _lock:
        m = _meta(link_id)
        if m and m.get("grant") != grant_:                          # another password: start again
            forget(link_id)
            m = None
        if m and _unlock(link_id, secret, m):
            return None
        priv = _open.get(link_id) if m else None
        if not priv:                                                # nobody here can open the old one
            forget(link_id)
            priv = relay._new_priv()
            m = {"pub": relay._pub(priv), "grant": grant_, "browsers": {}, "made": 0}
            _open[link_id] = priv
        secret = secrets.token_urlsafe(32)
        m["browsers"][hashlib.sha256(secret.encode()).hexdigest()] = relay.seal(_wrap_key(secret), {"k": priv})
        while len(m["browsers"]) > BROWSERS:
            del m["browsers"][next(iter(m["browsers"]))]
        _save(link_id, m)
        soon(link_id)
        return f"{cookie_name(link_id)}={secret}; Path=/; HttpOnly; SameSite=Lax" + ("; Max-Age=7776000" if keep else "")


def read(link_id, secret):
    """The copy, for a browser that may open it: {"made", "uid", "game", "pages": {address: html}}. None for any other."""
    from . import relay
    with _lock:
        m = _meta(link_id)
        k = _unlock(link_id, secret, m)
        if not k or not m.get("made"):
            return None
        if time.time() - m["made"] > KEEP:
            forget(link_id)
            return None
        try:
            with open(_base(link_id) + ".bin", "rb") as f:
                head, _, data = f.read().partition(b"\n")
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            return json.loads(zlib.decompress(AESGCM(_box(k, head.decode())).decrypt(data[:12], data[12:], None)))
        except Exception as e:  # noqa: BLE001  # damaged: as if there were none
            log.warning("offline copy can't be opened: %s", type(e).__name__)
            return None


def made(link_id):
    """When the copy is from, or 0."""
    m = _meta(link_id)
    return m.get("made", 0) if m and m.get("made", 0) > time.time() - KEEP else 0


def _store(link_id, grant_, copy):
    from . import relay
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    with _lock:
        m = _meta(link_id)
        if not m or m.get("grant") != grant_:                       # signed out while it was being fetched
            return False
        once, n = relay._new_priv(), secrets.token_bytes(12)
        data = n + AESGCM(_box(once, m["pub"])).encrypt(n, zlib.compress(json.dumps(copy).encode(), 6), None)
        _write(_base(link_id) + ".bin", relay._pub(once).encode() + b"\n" + data)
        m["made"] = copy["made"]
        _save(link_id, m)
        return True


# ------------------------------------------------------------------------------------------------ the driver's PC: fetching
def soon(link_id, wait=3):
    _due[link_id] = min(_due.get(link_id, 1e12), max(time.time() + wait, _last.get(link_id, 0) + GAP if wait else 0))


def refresh(e):
    """Fetch this company's pages again. True when a new copy is kept."""
    from . import licensing, relay
    lid = e["link_id"]
    with _lock:
        m = _meta(lid)
        if not m or lid in _busy:
            return False
        _busy.add(lid)
        _last[lid] = time.time()
        _due[lid] = time.time() + EVERY
    try:
        hdr = [("X-Agent-Token", e.get("token") or ""), ("X-FMP-Grant", m["grant"])]
        r = relay.call(e, "GET", "/relay/copy", hdr)
        if r["s"] in (409, 410):                                    # copies are off there / the password changed
            forget(lid)
            return False
        if r["s"] != 200:                                           # an older version, or a new token it's about to learn
            if r["s"] == 401:
                relay._hello(e)
            return False
        d = json.loads(r["b"])
        out, size = {}, 0
        for p in [str(x) for x in d["pages"]][:MAX_PAGES] + list(NOTES.values()):
            r = relay.call(e, "GET", "/relay/copy?p=" + quote(p, safe=""), hdr)
            if r["s"] in (409, 410):
                forget(lid)
                return False
            if r["s"] == 200:
                z = zlib.decompressobj()
                html = z.decompress(r["b"], relay.MAX_RESPONSE)
                size += len(html)
                if size > MAX_SIZE:
                    break
                out[p] = html.decode("utf-8", "replace")
            time.sleep(0.1)                                         # the line to the company is for its driver first
        if "/" not in out:
            return False
        return _store(lid, m["grant"], {"made": time.time(), "uid": int(d["uid"]), "game": str(d["game"]), "pages": out})
    except relay.Ended:
        relay.drop_ended(e)
        return False
    except (relay.Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError, KeyError, TypeError, zlib.error) as ex:
        log.info("offline copy of %s: %s", e.get("company"), ex)
        _due[lid] = time.time() + GAP
        return False
    finally:
        _busy.discard(lid)


def loop():
    from . import relay
    from . import offasks
    offasks.wake()
    time.sleep(20)
    while True:
        try:
            offasks.send()
        except Exception:  # noqa: BLE001  # tried again in a moment
            log.exception("requests from an offline copy")
        for e in relay.load()["joined"]:
            try:
                if time.time() >= _due.get(e["link_id"], 0) and os.path.exists(_base(e["link_id"]) + ".json"):
                    refresh(e)
            except Exception:  # noqa: BLE001  # one company's copy never stops the others
                log.exception("offline copy")
        time.sleep(3)


# ------------------------------------------------------------------------------------------------ the driver's PC: showing it
def key_of(path, uid, game):
    """The address a page is kept under: without what only repeats who and which game it is for."""
    u = urlsplit(path)
    qs = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
          if not (k == "driver" and v == str(uid)) and not (k == "game" and v == game) and k != "source"]
    if u.path == "/compliance" and not any(k == "tab" for k, _ in qs):
        qs.insert(0, ("tab", "logbook"))
    return u.path + ("?" + urlencode(qs) if qs else "")


def static_file(path):
    """A style, script or picture from this PC's own copy of the program: (type, bytes) or None."""
    from werkzeug.security import safe_join
    from . import RES
    rel = urlsplit(path).path
    if not rel.startswith("/static/"):
        return None
    f = safe_join(os.path.join(RES, "fmpro", "static"), rel[len("/static/"):])
    if not f or not os.path.isfile(f):
        return None
    with open(f, "rb") as fh:
        return mimetypes.guess_type(f)[0] or "application/octet-stream", fh.read()


def answer(link_id, method, path, secret, session="fmp_session", sent=b""):
    """What the company's window shows while the company is off: (status, headers, body), or None when there's no copy
    for this browser."""
    c = read(link_id, secret)
    if not c:
        return None
    html = [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "SAMEORIGIN"), ("Referrer-Policy", "same-origin"), ("Content-Security-Policy", CSP)]
    made_ = str(int(c["made"])).encode()

    from . import offasks

    def page(status, key, more=()):
        asks = json.dumps(offasks.waiting(link_id)).replace("<", "\\u003c").encode()
        return status, html + list(more), c["pages"].get(key, "").encode().replace(b"__COPY_MADE__", made_, 1).replace(b"__COPY_ASKS__", asks, 1)
    if method not in ("GET", "HEAD"):
        if urlsplit(path).path == "/logout":
            forget(link_id)
            return page(200, NOTES["out"], [("Set-Cookie", f"{n}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0") for n in (cookie_name(link_id), session)])
        back = None
        if b"csrf=offline" in sent:                                 # only from a page of this copy
            if urlsplit(path).path == "/__copy/cancel":
                f = dict(parse_qsl(sent.decode("utf-8", "replace")))
                offasks.cancel(int(f["id"]) if f.get("id", "").isdecimal() and len(f["id"]) < 19 else 0, link_id)
                back = key_of(f.get("back", "/"), c["uid"], c["game"])
                back = back if back in c["pages"] else "/"
            else:
                back = offasks.add(link_id, path, sent, c["uid"], c["made"], (_meta(link_id) or {}).get("grant", ""))
        return (303, [("Location", back), ("Cache-Control", "no-store")], b"") if back else page(503, NOTES["nosave"])
    k = key_of(path, c["uid"], c["game"])
    return page(200, k) if k in c["pages"] and k not in NOTES.values() else page(404, NOTES["missing"])


def secret_of(link_id, cookie_header):
    m = re.search(r"(?:^|;\s*)" + cookie_name(link_id) + r"=([A-Za-z0-9_-]{20,100})(?:;|$)", cookie_header or "")
    return m.group(1) if m else ""
