"""The driver app: Fleet Manager Pro installed on a phone or tablet, with notifications on the phone and offline pages.

* /manifest.webmanifest and the icons make the site installable ("Add to Home Screen" / "Install app").
* /sw.js is the service worker. Pages are network-first: a page that loaded once is kept (up to PAGES_KEPT of them) and
  shown when the phone has no signal, with a banner; a page never seen shows /offline. /api and anything that isn't a
  page or a static file is never touched. Signing out empties the kept pages.
* Web Push: a phone that turns notifications on sends its push subscription here (push_subs). Every notification
  Fleet Manager Pro makes for that member (db.notify) is also sent to their phones, encrypted end to end (RFC 8291,
  aes128gcm) and signed with this PC's VAPID key (RFC 8292, data/vapid.json, made on first use). The push service
  (Google, Apple, Mozilla, Microsoft) only sees ciphertext.

Browsers allow service workers and push only on a secure page: http://localhost on this PC, or https with a
certificate the phone trusts. The tablet door's own certificate is self-made, so a phone shows a warning and won't
install the app; the Owner can make a phone certificate (tlsfront.make_phone_cert) that phones install once.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import struct
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request,
                   send_file, url_for)

from . import db
from .auth import can, login_required, user

bp = Blueprint("pwa", __name__)
log = logging.getLogger("fmpro.pwa")
PAGES_KEPT = 30
MAX_SUBS = 10                     # phones and browsers per member
GIVE_UP = 10                      # failed sends in a row before a subscription is dropped
DEFAULT_CONTACT = "mailto:fleet-manager-pro@example.com"

SCHEMA = """
CREATE TABLE IF NOT EXISTS push_subs (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL,
    auth TEXT NOT NULL, agent TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, last_ok REAL,
    fails INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS push_subs_user ON push_subs(user_id);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def install():
    """Send db.notify() notifications to phones too (once per process)."""
    if on_notify not in db.NOTIFY_HOOKS:
        db.NOTIFY_HOOKS.append(on_notify)


def on():
    return db.setting("pwa_on", "1") != "0"


def push_on():
    return on() and db.setting("push_on", "1") != "0"


# ------------------------------------------------------------------------------------------ keys
def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s):
    s = (s or "").strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _hmac(key, msg):
    return hmac.new(key, msg, hashlib.sha256).digest()


def _data_dir():
    try:
        return current_app.config["DATA_DIR"]
    except (RuntimeError, KeyError):
        return os.path.dirname(os.path.abspath(db.DB_PATH))


_keys = {}
_klock = threading.Lock()


def keys():
    """(private key, public key as base64url): this PC's VAPID key pair, made on first use and kept in data/vapid.json
    (never in the database, so a shared or moved database doesn't carry it)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    path = os.path.join(_data_dir(), "vapid.json")
    with _klock:
        if _keys.get("path") == path:
            return _keys["priv"], _keys["pub"]
        priv = None
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    priv = serialization.load_pem_private_key(json.load(f)["private_pem"].encode("ascii"), None)
            except (OSError, ValueError, KeyError, TypeError):
                log.exception("vapid.json unreadable: making a new key (phones must turn notifications on again)")
                priv = None
        if priv is None:
            priv = ec.generate_private_key(ec.SECP256R1())
            pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode("ascii")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"private_pem": pem, "made": time.time()}, f)
            os.replace(tmp, path)
            db.ex("DELETE FROM push_subs")          # old subscriptions were made for the old key
        pub = _b64(priv.public_key().public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.UncompressedPoint))
        _keys.update(path=path, priv=priv, pub=pub)
        return priv, pub


def contact():
    c = (db.setting("push_contact", "") or "").strip()
    if c.startswith(("mailto:", "https://")):
        return c
    return f"mailto:{c}" if "@" in c else DEFAULT_CONTACT


def _jwt(endpoint, priv, now=None):
    """The VAPID token (ES256) for one push service."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    u = urlsplit(endpoint)
    seg = lambda d: _b64(json.dumps(d, separators=(",", ":")).encode())  # noqa: E731
    head = seg({"typ": "JWT", "alg": "ES256"}) + "." + seg({"aud": f"{u.scheme}://{u.netloc}",
                                                           "exp": int((now or time.time()) + 12 * 3600),
                                                           "sub": contact()})
    r, s = decode_dss_signature(priv.sign(head.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    return head + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


# ------------------------------------------------------------------------------------------ encryption (RFC 8291)
def encrypt(payload, p256dh, auth, salt=None, server_key=None):
    """Encrypt payload (bytes) for one browser subscription: the aes128gcm message body."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ua_pub, secret = _unb64(p256dh), _unb64(auth)
    as_priv = server_key or ec.generate_private_key(ec.SECP256R1())
    as_pub = as_priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = as_priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub))
    ikm = _hmac(_hmac(secret, shared), b"WebPush: info\x00" + ua_pub + as_pub + b"\x01")
    salt = salt or os.urandom(16)
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    return salt + struct.pack("!IB", 4096, len(as_pub)) + as_pub + AESGCM(cek).encrypt(nonce, payload + b"\x02", None)


def decrypt(body, ua_priv, auth):
    """The browser's side of encrypt() (used by the self-test)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, idlen = body[:16], body[20]
    as_pub, ct = body[21:21 + idlen], body[21 + idlen:]
    ua_pub = ua_priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = ua_priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ikm = _hmac(_hmac(auth, shared), b"WebPush: info\x00" + ua_pub + as_pub + b"\x01")
    prk = _hmac(salt, ikm)
    plain = AESGCM(_hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]).decrypt(
        _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12], ct, None)
    return plain.rstrip(b"\x00")[:-1]


# ------------------------------------------------------------------------------------------ sending
def _post(url, body, headers):
    """POST to a push service. Returns the HTTP status, or None when it couldn't be reached. (Tests replace this.)"""
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310  # https push-service URL checked by valid_endpoint
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError) as e:
        log.info("push: %s unreachable: %s", urlsplit(url).netloc, e)
        return None


def send_to(sub, data, ttl=86400):
    """Send one message (a dict, as JSON) to one subscription row. Returns the HTTP status (or None)."""
    priv, pub = keys()
    body = encrypt(json.dumps(data, separators=(",", ":")).encode("utf-8")[:3000], sub["p256dh"], sub["auth"])
    code = _post(sub["endpoint"], body, {"TTL": str(int(ttl)), "Content-Encoding": "aes128gcm",
                                         "Content-Type": "application/octet-stream", "Urgency": "normal",
                                         "Authorization": f"vapid t={_jwt(sub['endpoint'], priv)}, k={pub}"})
    if code is not None and 200 <= code < 300:
        db.ex("UPDATE push_subs SET last_ok=?, fails=0 WHERE id=?", (time.time(), sub["id"]))
    elif code in (404, 410):                      # the phone unsubscribed or the app was removed
        db.ex("DELETE FROM push_subs WHERE id=?", (sub["id"],))
        log.info("push: subscription #%s for member #%s is gone (%s), removed", sub["id"], sub["user_id"], code)
    else:
        db.ex("UPDATE push_subs SET fails=fails+1 WHERE id=?", (sub["id"],))
        db.ex("DELETE FROM push_subs WHERE id=? AND fails>=?", (sub["id"], GIVE_UP))
        log.info("push: send to member #%s failed (%s)", sub["user_id"], code)
    return code


def message(text, link="", kind="info"):
    return {"title": db.setting("company_name", "") or "Fleet Manager Pro", "body": (text or "")[:240],
            "url": link if (link or "").startswith("/") else "/", "tag": f"fmp-{kind}", "ts": int(time.time() * 1000)}


def send_user(uid, data):
    """Send to every phone of one member, now. Returns how many got it."""
    return sum(1 for s in db.q("SELECT * FROM push_subs WHERE user_id=?", (uid,))
               if (c := send_to(s, data)) is not None and 200 <= c < 300)


def on_notify(uid, text, link, kind):
    """db.notify hook: the same notification on the member's phones, sent in the background."""
    if not uid or not push_on():
        return
    if not db.val("SELECT 1 FROM push_subs WHERE user_id=? LIMIT 1", (uid,)):
        return
    data = message(text, link, kind)

    def run():
        try:
            send_user(uid, data)
        except Exception:                                # a phone notification must never break anything
            log.exception("push send failed")
    threading.Thread(target=run, name="fmp-push", daemon=True).start()


def valid_endpoint(url):
    """A push service's URL: https, a real host name (never this PC, the network or an IP address)."""
    try:
        u = urlsplit(url or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or "." not in host or len(url) > 1000 or u.username or u.password:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False
    except ValueError:
        pass
    return not host.endswith((".local", ".localhost", ".lan", ".internal", ".home", ".arpa")) and host != "localhost"


def subscribe(uid, sub, agent=""):
    """Save a browser PushSubscription (its toJSON()). Returns an error message or None."""
    if not isinstance(sub, dict):
        return "No subscription sent."
    endpoint, k = sub.get("endpoint", ""), sub.get("keys") or {}
    if not valid_endpoint(endpoint):
        return "That isn't a push service address."
    try:
        p, a = _unb64(k.get("p256dh", "")), _unb64(k.get("auth", ""))
    except (ValueError, TypeError):
        return "The subscription's keys aren't readable."
    if len(p) != 65 or p[0] != 4 or len(a) != 16:
        return "The subscription's keys aren't readable."
    c = db.conn()
    with c:
        c.execute("INSERT INTO push_subs(user_id, endpoint, p256dh, auth, agent, created_at) VALUES (?,?,?,?,?,?) "
                  "ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id, p256dh=excluded.p256dh, "
                  "auth=excluded.auth, agent=excluded.agent, fails=0",
                  (uid, endpoint, _b64(p), _b64(a), (agent or "")[:120], time.time()))
        c.execute("DELETE FROM push_subs WHERE user_id=? AND id NOT IN (SELECT id FROM push_subs WHERE user_id=? "
                  "ORDER BY created_at DESC LIMIT ?)", (uid, uid, MAX_SUBS))
    return None


def _device(agent):
    a = agent or ""
    for key, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows PC"),
                      ("Macintosh", "Mac"), ("Linux", "Linux")):
        if key in a:
            return name
    return "Browser"


# ------------------------------------------------------------------------------------------ files
SW_JS = r"""// Fleet Manager Pro driver app (service worker) __VERSION__
const SHELL = "fmp-shell-__VERSION__", PAGES = "fmp-pages", KEEP = __KEEP__;
const SHELL_FILES = ["/offline", "/static/css/app.css?v=__VERSION__", "/static/js/app.js?v=__VERSION__&l=en",
  "/static/img/app-192.png", "/static/img/badge-96.png"];
const LIVE = /^\/updates(\/|$)/;      // says nothing true once the program is closed: never kept
const NEVER = /^\/(api|login|logout|setup|pair|sw\.js|manifest\.webmanifest|agent|download|update|backup|move)(\/|$|\?)/;

self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(SHELL_FILES)).catch(() => null).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith("fmp-shell-") && k !== SHELL)
    .map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("message", e => { if (e.data === "fmp-forget") e.waitUntil(caches.delete(PAGES)); });

async function keepPage(req, resp) {
  const c = await caches.open(PAGES);
  await c.put(req, resp);
  const ks = await c.keys();
  for (let i = 0; i < ks.length - KEEP; i++) await c.delete(ks[i]);
}

self.addEventListener("fetch", e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin) return;
  if (req.mode === "navigate") {
    if (NEVER.test(url.pathname)) {
      if (/^\/(login|logout)/.test(url.pathname)) e.waitUntil(caches.delete(PAGES));
      return;
    }
    e.respondWith(fetch(req).then(resp => {
      const html = (resp.headers.get("Content-Type") || "").includes("text/html");
      if (resp.redirected && /^\/login/.test(new URL(resp.url).pathname)) caches.delete(PAGES);
      else if (resp.ok && html && !resp.redirected && !LIVE.test(url.pathname)) e.waitUntil(keepPage(req, resp.clone()));
      return resp;
    }).catch(() => (LIVE.test(url.pathname) ? Promise.resolve() : caches.match(req, {cacheName: PAGES, ignoreVary: true}))
      .then(r => r || caches.match("/offline", {cacheName: SHELL})).then(r => r || Response.error())));
    return;
  }
  if (url.pathname.startsWith("/static/")) {
    e.respondWith(caches.open(SHELL).then(c => c.match(req).then(hit => {
      const net = fetch(req).then(resp => { if (resp.ok) c.put(req, resp.clone()); return resp; });
      // A page kept from before an update asks for the old version's files: this version's do the job.
      if (!hit) return net.catch(() => c.match(req, {ignoreSearch: true}).then(r => r || Response.error()));
      net.catch(() => null);
      return hit;
    })));
  }
});

self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = {body: e.data ? e.data.text() : ""}; }
  e.waitUntil(self.registration.showNotification(d.title || "Fleet Manager Pro", {
    body: d.body || "", tag: d.tag || "fmp", renotify: true, timestamp: d.ts || Date.now(),
    icon: "/static/img/app-192.png", badge: "/static/img/badge-96.png", data: {url: d.url || "/"}}));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  const target = new URL((e.notification.data && e.notification.data.url) || "/", self.location.origin).href;
  e.waitUntil(self.clients.matchAll({type: "window", includeUncontrolled: true}).then(list => {
    for (const w of list) if (new URL(w.url).origin === self.location.origin && "focus" in w)
      return w.focus().then(w2 => (w2 || w).navigate ? (w2 || w).navigate(target) : null).catch(() => null);
    return self.clients.openWindow(target);
  }));
});
"""

SW_OFF = """// Fleet Manager Pro: the driver app is off (Settings), so this worker removes itself.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith("fmp-"))
  .map(k => caches.delete(k)))).then(() => self.registration.unregister())));
"""


@bp.route("/sw.js")
def service_worker():
    from . import VERSION
    body = (SW_JS.replace("__VERSION__", VERSION).replace(
        "__KEEP__", "0" if "fmpro.relay_user" in request.environ else str(PAGES_KEPT)) if on() else SW_OFF)
    return Response(body, mimetype="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@bp.route("/manifest.webmanifest")
def manifest():
    name = db.setting("company_name", "") or "Fleet Manager Pro"
    img = lambda f: url_for("static", filename="img/" + f)  # noqa: E731
    data = {
        "id": "/", "name": name, "short_name": name[:12] if len(name) > 12 else name,
        "description": "Your trucking company: loads, pay, messages and notifications.",
        "start_url": "/?source=app", "scope": "/", "display": "standalone",
        "background_color": "#0a1a33", "theme_color": "#0a1a33",
        "icons": [{"src": img("app-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
                  {"src": img("app-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
                  {"src": img("app-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
        "shortcuts": [{"name": "Co-driver screen", "url": "/codriver"}, {"name": "Logbook", "url": "/jobs"}, {"name": "Dispatch", "url": "/dispatch"},
                      {"name": "Bank", "url": "/bank"}, {"name": "Messages", "url": "/messages"}],
    }
    return Response(json.dumps(data), mimetype="application/manifest+json", headers={"Cache-Control": "no-cache"})


@bp.route("/offline")
def offline():
    return render_template("offline.html")


# ------------------------------------------------------------------------------------------ the app page
def _local_host():
    host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def _secure():
    return request.is_secure or _local_host()


@bp.route("/app")
@login_required
def page():
    from . import tlsfront
    uid = user()["id"]
    subs = db.q("SELECT id, agent, created_at, last_ok, fails FROM push_subs WHERE user_id=? ORDER BY created_at DESC",
                (uid,))
    for s in subs:
        s["device"] = _device(s["agent"])
    dd = current_app.config.get("DATA_DIR") or _data_dir()
    phone_ca = bool(tlsfront.phone_ca(dd))
    # https from a tablet or phone only counts once there's a phone certificate: before that the connection uses this
    # PC's self-made certificate, which the tablet only got past with a warning, and browsers won't install from that.
    remote = request.is_secure and not _local_host()
    return render_template("app.html", on=on(), push=push_on(), secure=_secure() and (phone_ca or not remote),
                           subs=subs, phone_ca=phone_ca, https=request.is_secure, selfmade=remote and not phone_ca,
                           lan=current_app.config.get("LAN"))


@bp.route("/api/push/key")
@login_required
def push_key():
    if not push_on():
        return jsonify(ok=False, error="Phone notifications are off (Settings)."), 403
    try:
        return jsonify(ok=True, key=keys()[1])
    except ImportError:
        return jsonify(ok=False, error="This copy is missing the encryption package (cryptography)."), 500


@bp.route("/api/push/subscribe", methods=["POST"])
@login_required
def push_subscribe():
    if not push_on():
        return jsonify(ok=False, error="Phone notifications are off (Settings)."), 403
    err = subscribe(user()["id"], request.get_json(silent=True), request.headers.get("User-Agent", ""))
    if err:
        return jsonify(ok=False, error=err), 400
    log.info("push: member #%s turned on notifications (%s)", user()["id"],
             _device(request.headers.get("User-Agent", "")))
    return jsonify(ok=True)


@bp.route("/api/push/unsubscribe", methods=["POST"])
@login_required
def push_unsubscribe():
    d = request.get_json(silent=True) or {}
    c = db.conn()
    with c:
        n = c.execute("DELETE FROM push_subs WHERE user_id=? AND endpoint=?", (user()["id"], d.get("endpoint", ""))).rowcount
    return jsonify(ok=True, removed=n)


@bp.route("/app/push/test", methods=["POST"])
@login_required
def push_test():
    uid = user()["id"]
    if not db.val("SELECT 1 FROM push_subs WHERE user_id=?", (uid,)):
        flash("No phone has notifications on yet. Open this page on the phone and tap Turn on notifications.", "error")
        return redirect(url_for("pwa.page"))
    n = send_user(uid, message("Test notification: your phone gets Fleet Manager Pro notifications.", "/app", "info"))
    flash(f"Sent to {n} device{'' if n == 1 else 's'}." if n else
          "The push service didn't take it. Check the phone is online, then turn notifications off and on again.",
          "success" if n else "error")
    return redirect(url_for("pwa.page"))


@bp.route("/app/push/<int:sid>/remove", methods=["POST"])
@login_required
def push_remove(sid):
    db.ex("DELETE FROM push_subs WHERE id=? AND user_id=?", (sid, user()["id"]))
    flash("That device won't get notifications any more.", "success")
    return redirect(url_for("pwa.page"))


@bp.route("/app/phone-cert", methods=["POST"])
@login_required(role="owner")
def phone_cert():
    from . import tablet, tlsfront
    app = current_app._get_current_object()
    try:
        fp = tlsfront.make_phone_cert(app.config["DATA_DIR"])
    except ImportError:
        flash("This copy is missing the encryption package (cryptography).", "error")
        return redirect(url_for("pwa.page"))
    db.audit(user()["id"], "phone certificate made", f"new LAN certificate {fp[:16]}…")
    reopened = False
    if tablet.door_open():                                 # the tablet door loads the certificate when it opens
        tablet.stop_network(app)
        reopened = tablet.start_network(app) is None
    flash("Phone certificate made. " + ("Tablet access was reopened with it. " if reopened else
          "Restart Fleet Manager Pro to use it. ") + "Each phone installs it once (step 2). Drivers' copies that connect "
          "with a fingerprint (--pin) need the new one from their profile page.", "success")
    return redirect(url_for("pwa.page"))


@bp.route("/app/fleet-manager-pro-ca.crt")
@login_required
def ca_download():
    from . import tlsfront
    p = tlsfront.phone_ca(current_app.config.get("DATA_DIR") or _data_dir())
    if not p:
        abort(404)
    return send_file(p, mimetype="application/x-x509-ca-cert", as_attachment=True,
                     download_name="fleet-manager-pro-ca.crt")
