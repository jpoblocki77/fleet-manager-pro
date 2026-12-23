"""Connecting drivers with a join code (2.2.16): a throw-away company and licence server on this PC. The company is
both the Owner's side and the driver's side here, so the whole tunnel runs in one process.

    python tests/relay_test.py
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import http.cookiejar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["FMP_RELAY_NO_AGENT"] = "1"

from e2e_test import start_licence_server  # noqa: E402
from buyout_test import client, open_company, setup  # noqa: E402
from fmpro import auth, db, licensing, online_id, relay  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    import tempfile
    import shutil
    srv, lic_folder = start_licence_server()
    tmp = tempfile.mkdtemp(prefix="fmp-relay-")
    app = open_company(tmp)
    with app.app_context():
        c, post = setup(app, "Relay Road Freight", "RRF")
        dan = auth.create_user("dan", "Dan Driver", "drive1234")
        sue = auth.create_user("sue", "Sue Spare", "drive1234")
        c, post_ = client(app)
        from flask import g

        class Fresh:                                     # the test keeps one app context open: forget g.user each time
            def get(self, *a, **k):
                g.pop("user", None)
                return c_.get(*a, **k)
        c_ = c
        c = Fresh()

        def post(*a, **k):
            g.pop("user", None)
            return post_(*a, **k)
        post("/login", {"username": "boss", "password": "secret12"})

        print("Owner: join codes")
        page = c.get("/drivers/connect?driver=%d" % dan).get_data(as_text=True)
        check("Easiest: connect with a join code" in page and "Turn on join codes" in page
              and 'formaction="/network/open-all"' in page and "Or connect directly" in page,
              "Connect a driver shows the join-code card first; the direct steps and one-click tool stay below")
        r = post("/relay/invite/%d" % dan)
        check(r.status_code == 302 and "code=" not in r.headers["Location"], "no code while join codes are off")
        post("/relay/switch", {"on": "1"})
        check(relay.enabled(), "the Owner turns join codes on")
        r = post("/relay/invite/%d" % dan)
        code = re.search(r"code=([A-Z0-9-]+)", r.headers.get("Location", ""))
        code = code.group(1) if code else ""
        check(re.fullmatch(r"FMP-[2-9A-HJ-NP-Z]{5}-[2-9A-HJ-NP-Z]{5}", code) is not None, f"Invite makes a code ({code[:4]}...)")
        page = c.get(r.headers["Location"]).get_data(as_text=True)
        check(code in page and "Send it to them only" in page, "the code is shown to the Owner")
        rows = srv.store.db.execute("SELECT code_hash FROM relay_invites").fetchall()
        check(len(rows) == 1 and code not in json.dumps([tuple(x) for x in rows]) and rows[0][0] == relay.code_hash(code),
              "the server keeps only the code's hash")
        code2 = re.search(r"code=([A-Z0-9-]+)", post("/relay/invite/%d" % sue).headers["Location"]).group(1)

        relay.start_host(app)
        for _ in range(50):                              # the Owner's app checks in with the server
            if srv.relay.online(online_id.company_id()):
                break
            time.sleep(0.1)
        print("Driver: join")
        try:
            relay.join("FMP-22222-22222")
            check(False, "a wrong code is refused")
        except licensing.ServerRefused as e:
            check(True, f"a wrong code is refused ({e.message})")
        e = relay.join(code.lower().replace("-", " "))
        check(e["company"] == "Relay Road Freight" and e.get("token") and e["token"] == db.val(
            "SELECT agent_token FROM users WHERE id=?", (dan,)), "joining gets the company's name and Dan's agent token")
        try:
            relay.join(code)
            check(False, "a used code can't be used again")
        except licensing.ServerRefused:
            check(True, "a used code can't be used again")
        time.sleep(1.5)
        check(any(l["uid"] == dan for l in relay.links_for(dan)), "the Owner's app learns the link on its next poll")
        port = e["port"]
        base = f"http://127.0.0.1:{port}"
        jar = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        def get(path, data=None):
            try:
                with op.open(urllib.request.Request(base + path, data=data), timeout=60) as r_:
                    return r_.status, r_.read().decode("utf-8", "replace"), r_
            except urllib.error.HTTPError as ex:
                return ex.code, ex.read().decode("utf-8", "replace"), ex

        st, body, _ = get("/login")
        check(st == 200 and "Relay Road Freight" in body, "the company window shows the company's sign-in page")
        tok = re.search(r'name="csrf" value="([^"]+)"', body)
        tok = tok.group(1) if tok else ""
        import urllib.parse as up
        st, body, _ = get("/login", up.urlencode({"username": "dan", "password": "drive1234", "csrf": tok}).encode())
        st, body, _ = get("/")
        check(st == 200 and "Dan Driver" in body, "the driver signs in and sees the company's pages through the tunnel")
        st, body, _ = get("/login", up.urlencode({"username": "dan", "password": "drive1234"}).encode())
        check(st in (400, 403), "CSRF is still enforced through the tunnel")
        st, body, _ = get("/relay/hello")
        check(st == 200 and json.loads(body)["token"], "hello answers through the tunnel")
        check(c.get("/relay/hello").status_code == 404, "hello isn't answered outside the tunnel")
        n_audit = db.val("SELECT COUNT(*) FROM audit_log")
        with app.test_request_context("/", environ_base={"REMOTE_ADDR": relay._addr("x")}):
            from fmpro import network
            check(not network._here(), "a tunnelled request never counts as this PC")
        check(db.val("SELECT COUNT(*) FROM audit_log") == n_audit, "nothing changed")

        print("Agent frames")
        w = relay._state["windows"][e["link_id"]]
        f = {k: None for k in relay._flag_keys()}
        b = json.dumps({"frame": f}).encode()
        check(not w.RequestHandlerClass._skip(type("H", (), {"server": w})(), b), "the first frame goes")
        check(w.RequestHandlerClass._skip(type("H", (), {"server": w})(), b), "an unchanged frame a moment later is skipped")
        f2 = dict(f, **{relay._flag_keys()[0]: True})
        check(not w.RequestHandlerClass._skip(type("H", (), {"server": w})(), json.dumps({"frame": f2}).encode()),
              "a frame with a delivery/fine/toll flag is never skipped")

        print("Limits and removal")
        st, body, _ = get("/login", b"x" * (relay.MAX_REQUEST + 1))
        check(st == 413, "a request over 2 MB is refused at the company window")
        def gone(lid_, secs=5):
            for _ in range(secs * 10):
                if not any(j["link_id"] == lid_ for j in relay.joined()):
                    return lid_ not in relay._state["windows"]
                time.sleep(0.1)
            return False

        def invite(uid):
            return re.search(r"code=([A-Z0-9-]+)", post("/relay/invite/%d" % uid).headers["Location"]).group(1)

        print("Rejoining")
        e3 = relay.join(invite(dan))
        mine = [j for j in relay.joined() if j.get("host_pub") == e["host_pub"]]
        check(len(mine) == 1 and mine[0]["link_id"] == e3["link_id"] and gone(e["link_id"]),
              "joining the same company again replaces the old entry")
        check(e3["port"] == port, "the new entry keeps the old window's address")
        st, body, _ = get("/login")
        check(st == 200 and "Relay Road Freight" in body, "the window works on the new link")
        auth_status = db.q("SELECT status FROM users WHERE id=?", (dan,))[0]["status"]
        db.ex("UPDATE users SET status='suspended' WHERE id=?", (dan,))
        st, body, _ = get("/")
        check(st == 410 and "ended" in body and "taken off My companies" in body, "a suspended driver's PC gets nothing")
        check(gone(e3["link_id"]), "an ended place drops off My companies on its own")
        db.ex("UPDATE users SET status=? WHERE id=?", (auth_status, dan))
        e4 = relay.join(invite(dan))
        base = f"http://127.0.0.1:{e4['port']}"
        time.sleep(1.5)
        lid = e4["link_id"]
        post(f"/relay/disconnect/{lid}")
        check(not relay.links_for(dan), "Disconnect drops the link")
        st, body, _ = get("/")
        check(st == 410 and "new join code" in body, "the driver's window then says the link is gone")
        check(gone(lid), "a disconnected company drops off My companies on its own")
        relay.stop_host()                                # the Owner's PC closes
        srv.relay.ONLINE_SECS = 0                        # (the server's grace period for a PC that just went quiet)
        e2 = relay.join(code2)
        check(any(j["link_id"] == e2["link_id"] and not j.get("token") for j in relay.joined()),
              "joining while the Owner's PC is off still keeps the company (its details come later)")
        base = f"http://127.0.0.1:{e2['port']}"
        t0 = time.time()
        st, body, _ = get("/")
        check(st == 503 and "offline" in body and "refresh" in body, f"Owner offline: a clear page that retries ({time.time()-t0:.0f}s)")
        relay.leave(e2["link_id"])
        check(not any(j["link_id"] == e2["link_id"] for j in relay.joined()), "Leave removes the company on this PC")
        check(c.get("/relay/join").status_code == 200, "Join a company page opens")
        check("FMP" not in json.dumps([tuple(x) for x in srv.store.db.execute(
            "SELECT * FROM relay_links").fetchall()]), "the server stores no codes")

        print("Server: join-code polling has its own limit")
        from license_server import LicenceError

        def polls(n, ip, **change):
            """Poll n times from one address: how many were answered, refused as too many, refused otherwise."""
            out = {"ok": 0, "rate_limited": 0, "other": 0}
            for _ in range(n):
                try:
                    srv.relay_handle("poll", relay._body(quick=True, **change), ip)
                    out["ok"] += 1
                except LicenceError as err:
                    out["rate_limited" if err.code == "rate_limited" else "other"] += 1
            return out
        r = polls(200, "198.51.100.1")
        check(r == {"ok": 200, "rate_limited": 0, "other": 0}, f"200 polls in a minute from a busy company are all answered {r}")
        check(srv.rate_ok("198.51.100.1", limit=5), "and they leave the address's other requests alone")
        r = polls(80, "198.51.100.2", company_secret="x" * 43)
        check(r["ok"] == 0 and r["rate_limited"] == 20, f"a wrong secret is never let in, and stays on 60 a minute {r}")
        was, srv.relay.POLLS_PER_MIN = srv.relay.POLLS_PER_MIN, 210
        r = polls(30, "198.51.100.3")
        check(r["rate_limited"] > 0, f"a company still has a limit of its own, from any address {r}")
        srv.relay.POLLS_PER_MIN = was
        srv.store.db.execute("UPDATE companies SET revoked='2026-01-01' WHERE cid=?", (online_id.company_id(),))
        r = polls(80, "198.51.100.4")
        check(r["ok"] == 0 and r["rate_limited"] >= 19, f"a blocked company is refused at once and back on 60 a minute {r}")
    db.close_all()
    shutil.rmtree(tmp, ignore_errors=True)
    srv.store.db.close()
    shutil.rmtree(lic_folder, ignore_errors=True)
    print()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED")
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
