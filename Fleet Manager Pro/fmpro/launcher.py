"""Fleet Manager Pro launcher (see run.py for the command-line options)."""
import argparse
import os
import socket
import sys
import threading
import webbrowser


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _fail(msg):
    """Stop with a message: in the console window, or as a pop-up when there is none."""
    from fmpro import tray
    if tray.no_console():
        tray.message(msg.strip(), warn=True)
    sys.exit(msg)


def stop_program():
    """Stop Fleet Manager Pro (tray icon, or Settings > About): the icon and the overlay go first, then the process."""
    from fmpro import ingame, tray, updater
    tray.remove()
    try:
        from fmpro import talk
        talk.stop()
        ingame.stop()
    except Exception:  # nosec B110  # stopping anyway
        pass
    updater._hard_exit()


def _running(app, url):
    """The tray icon (how a copy with no window is opened and stopped) and the Stop button's way out."""
    from fmpro import db, tray
    app.config["STOP"] = stop_program
    from fmpro import talk
    threading.Thread(target=talk.autostart, args=(app,), daemon=True, name="talk-start").start()
    if tray.start(app, url, stop_program) and tray.on_notify not in db.NOTIFY_HOOKS:
        db.NOTIFY_HOOKS.append(tray.on_notify)       # notifications for this PC's driver also pop up by the clock


def start_page(url):
    """Where the browser opens: the release notes right after an update, otherwise the app itself."""
    from fmpro import whatsnew
    return url.rstrip("/") + "/whats-new" if whatsnew.UPDATED else url


def main():
    ap = argparse.ArgumentParser(description="Fleet Manager Pro")
    ap.add_argument("mode", nargs="?", default="serve", choices=["serve", "agent", "overlay", "watch"])
    ap.add_argument("--lan", action="store_true")
    ap.add_argument("--insecure-http", action="store_true", help="with --lan: no HTTPS")
    ap.add_argument("--port", type=int, default=8760)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--data", default=None, help="data folder (default: ./data)")
    ap.add_argument("--server")
    ap.add_argument("--token")
    ap.add_argument("--pin", default="", help="agent: SHA-256 fingerprint of the server's certificate")
    ap.add_argument("--build-tag", action="store_true", help=argparse.SUPPRESS)   # seller: whose copy is this?
    a = ap.parse_args()

    if a.build_tag:
        from fmpro import licensing
        licensing.load_build()
        print(licensing.BUILD_TAG or "No build tag (developer or seller copy).")
        return

    if a.mode == "overlay":                     # the in-game overlay window (started by the app itself)
        from fmpro import ingame
        ingame.main(a.port)
        return

    if a.mode == "watch":                       # auto start: starts Fleet Manager Pro when ATS/ETS2 starts
        from fmpro import ROOT, autostart
        autostart.main(a.data or os.path.join(ROOT, "data"), a.port if a.port != 8760 else None)
        return

    if a.mode == "agent":
        if not a.server or not a.token:
            _fail("agent mode needs --server and --token (find them on your profile page)")
        from fmpro.telemetry.service import run_agent
        run_agent(a.server, a.token, a.pin)
        return

    # Windows lets two programs listen on one port; then a second copy silently answers instead of the
    # first. Refuse to start when something already answers on this port.
    try:
        socket.create_connection(("127.0.0.1", a.port), timeout=1).close()
        print(f"\n  Something is already running on port {a.port} - most likely Fleet Manager Pro itself.\n"
              f"  Open http://127.0.0.1:{a.port} in your browser, or close the other Fleet Manager Pro window first.\n"
              f"  (To run a second copy on purpose, start it with  --port {a.port + 10})\n")
        if not a.no_browser:
            webbrowser.open(f"http://127.0.0.1:{a.port}")
        sys.exit(1)
    except OSError:
        pass

    from waitress import serve
    from fmpro import APP_NAME, VERSION, create_app

    app = create_app(a.data)
    url = f"http://127.0.0.1:{a.port}"
    print(f"\n  {APP_NAME} {VERSION}\n  Open {url}")
    kw = dict(threads=32, ident=f"{APP_NAME}/{VERSION}")
    from fmpro import autostart
    app.config["AUTOSTART_PORT"] = a.port                  # what the watcher checks and starts (LAN copies too)
    app.config["AUTOSTART_ARGS"] = (["--lan"] + (["--insecure-http"] if a.insecure_http else [])) if a.lan else []
    threading.Thread(target=autostart.ensure, args=(app,), daemon=True, name="autostart").start()
    from fmpro import connectfiles
    from fmpro import relay
    relay.start(app)                                       # join codes: the Owner's side and every joined company
    with app.app_context():
        for f in connectfiles.run_all():
            print(f"  Started {f}")
    if not a.lan:
        app.config["PORT"] = a.port            # Let other PCs in and tablet access open their doors on this port
        from fmpro import network, tablet
        err = network.autostart(app)
        tablet.autostart(app)
        from fmpro import ingame
        ingame.autostart(app)
        if network.is_open():
            ips = tablet.lan_addresses()
            print(f"  Other PCs: https://{ips[0] if ips else 'THIS-PC'}:{a.port}   (encrypted; browsers show a one-time warning for the self-made certificate)")
            from fmpro import firewall
            firewall.warn_at_start()
        elif err:
            print(f"  Other PCs can't connect: {err}")
        if tablet.door_open():
            print(f"  Tablets: on (https, port {tablet.tablet_port(app)}) - open Connect a Tablet for the QR code")
        print("  Press Ctrl+C to stop.\n")
        _running(app, url)
        if not a.no_browser:
            threading.Timer(1.2, webbrowser.open, args=(start_page(url),)).start()
        serve(app, host="127.0.0.1", port=a.port, **kw)
        return

    # the address on the network the other PCs are on. gethostbyname(gethostname()) often answers with a virtual
    # adapter's (WSL, Hyper-V, VirtualBox, a VPN) - other PCs trying that address just time out
    from fmpro.tablet import lan_addresses
    ips = lan_addresses()
    ip = ips[0] if ips else "THIS-PC"
    app.config["LAN"] = {"scheme": "http" if a.insecure_http else "https", "port": a.port}
    from fmpro import upnp
    upnp.refresh_on_start(app, a.port)        # what the owner chose on Connect a Driver: current IP, port kept open
    from fmpro import ingame
    if a.insecure_http:
        app.config["OVERLAY_PORT"] = a.port                    # the in-game overlay talks to this PC directly
        ingame.autostart(app)
        print(f"  Other PCs: http://{ip}:{a.port}   (NOT encrypted - passwords cross your network in the clear)")
        print("  Press Ctrl+C to stop.\n")
        _running(app, url)
        if not a.no_browser:
            threading.Timer(1.2, webbrowser.open, args=(start_page(url),)).start()
        serve(app, host="0.0.0.0", port=a.port, **kw)  # nosec B104  # listens on the network on purpose so other PCs can connect; admin is LAN-only + token
        return

    from fmpro import tlsfront
    try:
        cert, key, pin = tlsfront.ensure_cert(app.config["DATA_DIR"])
    except ImportError:
        _fail("\n  LAN mode encrypts with HTTPS and needs one more package:\n\n      python -m pip install cryptography\n\n"
                 "  (or add --insecure-http to share without encryption on a network you fully trust)")
    backend = _free_port()
    tlsfront.start("0.0.0.0", a.port, backend, cert, key)  # nosec B104  # listens on the network on purpose so other PCs can connect; admin is LAN-only + token
    app.wsgi_app = tlsfront.Middleware(app.wsgi_app)
    app.config["OVERLAY_PORT"] = backend                       # the in-game overlay uses the private local port
    ingame.autostart(app)
    print(f"  Other PCs: https://{ip}:{a.port}   (encrypted; browsers show a one-time warning for the self-made certificate)")
    print(f"  Certificate fingerprint (for agents, --pin): {pin}")
    from fmpro import firewall
    firewall.warn_at_start()
    print("  Press Ctrl+C to stop.\n")
    _running(app, url)
    if not a.no_browser:
        threading.Timer(1.2, webbrowser.open, args=(start_page(url),)).start()
    serve(app, host="127.0.0.1", port=backend, **kw)

