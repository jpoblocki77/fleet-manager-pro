"""HTTPS for LAN mode.

Waitress itself speaks plain HTTP, so in LAN mode it listens only on 127.0.0.1 and this small front door
takes the public port:

* a TLS connection (first byte 0x16) is decrypted here and passed to Waitress;
* plain HTTP from this PC itself is passed through (no certificate warning on localhost);
* plain HTTP from any other PC is answered with a redirect to https:// - nothing is served unencrypted.

The certificate is self-signed (made on first use, kept in the data folder), so other PCs see a one-time
browser warning; remote agents pin its fingerprint instead (`--pin`).
"""
import datetime as dt
import hashlib
import ipaddress
import logging
import os
import socket
import ssl
import threading

_LIVE = {}          # listening socket -> the connections that came through it
PEERS = {}          # local port of our connection to Waitress -> (real client address, "http" | "https")
_lock = threading.Lock()


# ------------------------------------------------------------------------------------------ certificate
def _local_ips():
    ips = {"127.0.0.1"}
    try:
        ips.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:   # the address used to reach the network, even when the host name doesn't resolve to it
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


def fingerprint(data_dir):
    """SHA-256 of the LAN certificate (what agents pin), or None when there is none yet."""
    path = os.path.join(data_dir, "tls_cert.pem")
    if not os.path.exists(path):
        return None
    with open(path, encoding="ascii") as f:
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(_first_pem(f.read()))).hexdigest()


def _first_pem(text):
    """The first certificate of a PEM file (with a phone certificate, tls_cert.pem is this PC's + its authority's)."""
    end = "-----END CERTIFICATE-----"
    i = text.find(end)
    return text[:i + len(end)] if i >= 0 else text


def ensure_cert(data_dir):
    """Create data/tls_cert.pem + tls_key.pem once. Needs the 'cryptography' package (ImportError if missing)."""
    cert_path, key_path = os.path.join(data_dir, "tls_cert.pem"), os.path.join(data_dir, "tls_key.pem")
    if not (os.path.exists(cert_path) and os.path.exists(key_path)):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        host = socket.gethostname()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Fleet Manager Pro ({host})"[:64])])
        alt = [x509.DNSName("localhost"), x509.DNSName(host)] + [x509.IPAddress(ipaddress.ip_address(i)) for i in _local_ips()]
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=3650))
                .add_extension(x509.SubjectAlternativeName(alt), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        with open(key_path, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
    elif phone_ca(data_dir):
        try:
            _renew_phone_leaf(data_dir)
        except Exception:                             # keep serving the certificate there is
            logging.getLogger("fmpro.tls").exception("couldn't renew the phone certificate")
    return cert_path, key_path, fingerprint(data_dir)


# ------------------------------------------------------------------------------------------ phone certificate
# Phones won't install the driver app (service worker, notifications) from a page with a certificate warning. On the
# Owner's request this PC makes its own small certificate authority, which each phone installs once, and signs the LAN
# certificate with it. The authority is limited (name constraints) to private network addresses and this PC's name,
# so even if its key leaked it couldn't vouch for any website on the internet.
PHONE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")
LEAF_DAYS = 820                                       # Apple refuses server certificates valid for over 825 days


def phone_ca(data_dir):
    """Path of the phone certificate authority (public part), or None when the Owner hasn't made one."""
    p = os.path.join(data_dir, "tls_ca.pem")
    return p if os.path.exists(p) and os.path.exists(os.path.join(data_dir, "tls_ca_key.pem")) else None


def _phone_ips():
    nets = [ipaddress.ip_network(n) for n in PHONE_NETS]
    return [i for i in _local_ips() if any(ipaddress.ip_address(i) in n for n in nets)]


def _issue_leaf(data_dir, ca_cert, ca_key):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    host = socket.gethostname()
    alt = [x509.DNSName("localhost"), x509.DNSName(host)] + [x509.IPAddress(ipaddress.ip_address(i)) for i in _phone_ips()]
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Fleet Manager Pro ({host})"[:64])]))
            .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=LEAF_DAYS))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    cert_path, key_path = os.path.join(data_dir, "tls_cert.pem"), os.path.join(data_dir, "tls_key.pem")
    with open(key_path + ".tmp", "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(cert_path + ".tmp", "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(serialization.Encoding.PEM))
    os.replace(key_path + ".tmp", key_path)
    os.replace(cert_path + ".tmp", cert_path)
    return fingerprint(data_dir)


def _load_ca(data_dir):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    with open(os.path.join(data_dir, "tls_ca.pem"), "rb") as f:
        ca_cert = x509.load_pem_x509_certificate(f.read())
    with open(os.path.join(data_dir, "tls_ca_key.pem"), "rb") as f:
        ca_key = serialization.load_pem_private_key(f.read(), None)
    return ca_cert, ca_key


def _renew_phone_leaf(data_dir):
    """A new LAN certificate when it's about to run out or this PC's network address changed."""
    from cryptography import x509
    with open(os.path.join(data_dir, "tls_cert.pem"), "rb") as f:
        leaf = x509.load_pem_x509_certificate(f.read())
    ca_cert, ca_key = _load_ca(data_dir)
    try:
        ips = {str(i) for i in leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
               .get_values_for_type(x509.IPAddress)}
    except x509.ExtensionNotFound:
        ips = set()
    left = leaf.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)
    if leaf.issuer != ca_cert.subject or left < dt.timedelta(days=30) or not set(_phone_ips()) <= ips:
        return _issue_leaf(data_dir, ca_cert, ca_key)
    return None


def make_phone_cert(data_dir):
    """Make the phone certificate authority (once) and a LAN certificate signed by it. The old certificate and key are
    kept as tls_cert.old.pem / tls_key.old.pem. Returns the new fingerprint (drivers' --pin)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    if phone_ca(data_dir):
        ca_cert, ca_key = _load_ca(data_dir)
    else:
        host = socket.gethostname()
        ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Fleet Manager Pro phones ({host})"[:64]),
                          x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Fleet Manager Pro")])
        permitted = ([x509.IPAddress(ipaddress.ip_network(n)) for n in PHONE_NETS]
                     + [x509.DNSName("localhost"), x509.DNSName(host)])
        now = dt.datetime.now(dt.timezone.utc)
        ca_cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
                   .not_valid_after(now + dt.timedelta(days=3650))
                   .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                   .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False),
                                  critical=True)
                   .add_extension(x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None),
                                  critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
                   .sign(ca_key, hashes.SHA256()))
        with open(os.path.join(data_dir, "tls_ca_key.pem"), "wb") as f:
            f.write(ca_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
        with open(os.path.join(data_dir, "tls_ca.pem"), "wb") as f:
            f.write(ca_cert.public_bytes(serialization.Encoding.PEM))
    for n in ("tls_cert", "tls_key"):
        p, old = os.path.join(data_dir, n + ".pem"), os.path.join(data_dir, n + ".old.pem")
        if os.path.exists(p) and not os.path.exists(old):     # keep the very first (self-made) one
            os.replace(p, old)
    return _issue_leaf(data_dir, ca_cert, ca_key)


# ------------------------------------------------------------------------------------------ front door
def _is_loopback(addr):
    try:
        a = ipaddress.ip_address(addr)
        return a.is_loopback or bool(getattr(a, "ipv4_mapped", None) and a.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def _pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except (OSError, ssl.SSLError):
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _redirect_to_https(conn, port):
    """Plain HTTP from another PC: never serve it, point the browser at https instead."""
    try:
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 8192:
            chunk = conn.recv(2048)
            if not chunk:
                break
            head += chunk
        lines = head.decode("latin-1", "replace").split("\r\n")
        path = lines[0].split(" ")[1] if len(lines[0].split(" ")) > 1 else "/"
        host = next((ln.split(":", 1)[1].strip() for ln in lines[1:] if ln.lower().startswith("host:")), "")
        host = host.split(":")[0] if host.count(":") == 1 else host
        if not host or not path.startswith("/") or any(c in host + path for c in "\r\n "):
            host, path = host or "localhost", "/"
        body = b"Fleet Manager Pro only answers other PCs over https://"
        conn.sendall(f"HTTP/1.1 308 Permanent Redirect\r\nLocation: https://{host}:{port}{path}\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("latin-1") + body)
    except OSError:
        pass
    finally:
        conn.close()


def _handle(conn, addr, ctx, port, backend_port, live):
    backend, mine = None, []
    try:
        conn.settimeout(20)
        first = conn.recv(1, socket.MSG_PEEK)
        if first == b"\x16":
            conn = ctx.wrap_socket(conn, server_side=True)
            scheme = "https"
        elif _is_loopback(addr[0]):
            scheme = "http"
        else:
            return _redirect_to_https(conn, port)
        conn.settimeout(None)
        backend = socket.create_connection(("127.0.0.1", backend_port), timeout=10)
        backend.settimeout(None)
        mine = [conn, backend]
        with _lock:
            closed = live.get("closed")
            live["socks"].update(mine)
        if closed:
            return None
        local = backend.getsockname()[1]
        with _lock:
            PEERS[local] = (addr[0], scheme)
        t = threading.Thread(target=_pipe, args=(backend, conn), daemon=True)
        t.start()
        _pipe(conn, backend)
        t.join(5)
        with _lock:
            PEERS.pop(local, None)
    except (OSError, ssl.SSLError):
        pass
    finally:
        with _lock:
            live["socks"].difference_update(mine)
        for s in (conn, backend):
            try:
                if s:
                    s.close()
            except OSError:
                pass


def start(host, port, backend_port, cert_path, key_path):
    """Listen on host:port and forward to Waitress on 127.0.0.1:backend_port. Returns the listening socket."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert_path, key_path)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(64)
    live = _LIVE[srv] = {"socks": set(), "closed": False}

    def loop():
        while True:
            try:
                conn, addr = srv.accept()
            except OSError:
                return
            threading.Thread(target=_handle, args=(conn, addr, ctx, port, backend_port, live), daemon=True).start()

    threading.Thread(target=loop, daemon=True, name="tls-front").start()
    return srv


def stop(srv, linger=0.0):
    """Stop listening, and cut the connections that came through (after `linger` seconds)."""
    live = _LIVE.pop(srv, None)
    try:
        srv.close()
    except OSError:
        pass

    def cut():
        with _lock:
            live["closed"] = True
            socks = list(live["socks"])
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    if live:
        if linger:
            t = threading.Timer(linger, cut)
            t.daemon = True
            t.start()
        else:
            cut()


class Middleware:
    """Gives the app the real client address and scheme for requests that came through the front door."""

    def __init__(self, wsgi_app):
        self.app = wsgi_app

    def __call__(self, environ, start_response):
        try:
            info = PEERS.get(int(environ.get("REMOTE_PORT") or 0)) if _is_loopback(environ.get("REMOTE_ADDR", "")) else None
        except ValueError:
            info = None
        if info:
            environ["REMOTE_ADDR"], environ["wsgi.url_scheme"] = info
        return self.app(environ, start_response)
