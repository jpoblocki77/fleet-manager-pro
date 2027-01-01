"""The offline copy of a company joined with a code (offcopy.py): the company runs as its own process and goes offline;
a browser is played with plain HTTP against the company's window.

    python tests/offcopy_test.py
"""
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["FMP_RELAY_NO_AGENT"] = "1"

from buyout_test import open_company, setup  # noqa: E402
from linked_test import Copy  # noqa: E402
from fmpro import offcopy, relay  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Browser:
    def __init__(self, port):
        self.port, self.jar, self.head = port, {}, {}

    def go(self, path, data=None, host=None, **hdr):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.jar.items()), "Host": host or f"127.0.0.1:{self.port}", **hdr}
        if data is not None:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request("POST" if data is not None else "GET", path, urllib.parse.urlencode(data) if data is not None else None, h)
        r = c.getresponse()
        body, self.head = r.read().decode("utf-8", "replace"), r.headers
        for s in r.headers.get_all("Set-Cookie") or []:
            k, _, v = s.split(";")[0].partition("=")
            if v and "Max-Age=0" not in s:
                self.jar[k] = v
            else:
                self.jar.pop(k, None)
        return r.status, body

    def login(self, name, pw):
        m = re.search(r'name="csrf"[^>]*value="([^"]+)"', self.go("/login")[1])
        return self.go("/login", {"csrf": m.group(1), "username": name, "password": pw, "remember": "1", "keep": "1"})


def main():
    from e2e_test import start_licence_server
    srv, lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC, srv.relay.ONLINE_SECS, srv.relay.POLL_WAIT, srv.relay.WAIT = 1000, 3, 1, 10
    tmp = tempfile.mkdtemp(prefix="fmp-offcopy-own-")
    a = Copy("Alpha Freight")
    app = open_company(tmp)
    offcopy.GAP = 0
    try:
        with app.app_context():
            c, post = setup(app, "Dans Own", "DAN")
            a.run = lambda code: a.do(f"exec({code!r})")
            a.run("from werkzeug.security import generate_password_hash as gp\nfrom fmpro import offcopy\n"
                  "def one(q, *a): return db.one(q, a)\ndef val(q, *a): return db.val(q, a)\n"
                  "db.update('users', dan, password_hash=gp('driver123'), handbook_ok=1) if 'handbook_ok' in one('SELECT * FROM users LIMIT 1') else db.update('users', dan, password_hash=gp('driver123'))\n"
                  "db.insert('announcements', title='Secret picnic', body='Friday', author_id=1, created_at=time.time()) if val(\"SELECT 1 FROM sqlite_master WHERE name='announcements'\") else None\n"
                  "db.insert('messages', from_id=1, to_id=dan, body='Call me tonight', created_at=time.time())\n"
                  "db.insert('jobs', user_id=dan, game='ats', source='telemetry', status='delivered', cargo='Blue paint', source_city='Reno', destination_city='Elko', "
                  "income=900, revenue=900, driven_km=300, started_at=time.time()-900, finished_at=time.time()-60)\n")
            name, dan = a.do("val('SELECT username FROM users WHERE id=?', dan)"), a.do("dan")
            code = a.do("__import__('re').search('code=([A-Z0-9-]+)', web('/relay/invite/%d' % dan).headers['Location']).group(1)")
            for _ in range(60):
                try:
                    relay.join(code)
                    break
                except Exception:  # noqa: BLE001  # its first check-in with the server
                    time.sleep(0.5)
            e = relay.load()["joined"][0]
            lid = e["link_id"]
            for _ in range(60):
                if a.do("len(relay.links_for(dan))"):
                    break
                time.sleep(0.25)
            relay._hello(e)
            b, files = Browser(e["port"]), lambda: [f for f in (os.listdir(os.path.join(tmp, "offline")) if os.path.isdir(os.path.join(tmp, "offline")) else [])]

            print("Signed in while the company is on")
            b.jar["fmp_session"] = "own-company"
            check(b.go("/")[0] in (302, 200) and not files(), "nobody signed in: nothing is kept")
            s, _ = b.login(name, "driver123")
            check(s == 302 and b.jar["fmp_session"] == "own-company" and f"fmp_session_{e['port']}" in b.jar,
                  "signing in to the company leaves the sign-in to the driver's own company alone")
            s, page = b.go("/")
            check(s == 200 and offcopy.cookie_name(lid) in b.jar and "X-FMP-Copy" not in b.head and 'id="copy-bar"' not in page, "the live page opens, and this browser gets its key")
            check(offcopy.refresh(relay.load()["joined"][0]), "the pages are fetched")
            raw = b"".join(open(os.path.join(tmp, "offline", f), "rb").read() for f in files())
            check(len(files()) == 2 and b"Blue paint" not in raw and b.jar[offcopy.cookie_name(lid)].encode() not in raw, "what's on the disk is locked, and the key isn't next to it")
            check(a.do("val('SELECT read FROM messages WHERE to_id=? ORDER BY id DESC LIMIT 1', dan)") == 0, "making the copy doesn't mark a message as read")
            c_ = offcopy.read(lid, b.jar[offcopy.cookie_name(lid)])
            check(c_ and len(c_["pages"]) > 15 and not [p for p, h in c_["pages"].items() if "__COPY_MADE__" not in h], f"{len(c_ and c_['pages'])} pages, each with its bar")
            live = b.go("/jobs")[1]
            check("Blue paint" in live and 'id="copy-bar"' not in live, "while the company is on, pages are live")

            print("The company's PC goes off")
            a.run("relay.stop_host()")
            time.sleep(4.5)
            for p, want in (("/jobs", "Blue paint"), ("/messages?with=1", "Call me tonight"), ("/", "Alpha Freight"), ("/?source=app", "Alpha Freight"),
                            (f"/compliance?tab=dvir&driver={dan}&game=ats", "DVIR"), ("/compliance", "logbook"), ("/jobs/1", "Blue paint")):
                s, h = b.go(p)
                check(s == 200 and want in h and 'id="copy-bar"' in h and "__COPY_MADE__" not in h, f"{p} opens from the copy")
            check(b.head["Cache-Control"] == "no-store" and "frame-ancestors" in b.head["Content-Security-Policy"], "the browser doesn't keep it")
            t = time.time()
            s, css = b.go("/static/css/app.css?v=1", **{"Sec-Fetch-Dest": "style"})
            check(s == 200 and len(css) > 1000 and time.time() - t < 1, "with its looks")
            check(b.go("/static/..%2f..%2f..%2frun.py")[0] == 404 and b.go("/static/../../run.py")[0] == 404, "no other file can be read that way")
            s, h = b.go("/settings")
            check(s == 404 and "isn't in the offline copy" in h, "a page that isn't in it says so")
            s, h = b.go("/bank/transfer", {"amount": "5", "csrf": "offline"})
            check(s == 503 and "Nothing was saved" in h, "what can't wait is refused")
            check(b.go("/api/notifications", **{"Sec-Fetch-Dest": "empty"})[0] == 503, "the live parts are told it's off")
            check(json.loads(b.go("/__copy/online")[1]) == {"online": False}, "the page can ask whether the company is back")
            other = Browser(e["port"])
            s, h = other.go("/jobs")
            check(s == 503 and "Blue paint" not in h and "offline" in h, "another browser on this PC sees nothing")
            other.jar[offcopy.cookie_name(lid)] = "x" * 43
            check("Blue paint" not in other.go("/jobs")[1], "nor does one with a made-up key")
            check("Blue paint" not in b.go("/jobs", host="evil.example:8770")[1], "nor a page that pretends to be this PC")
            offcopy._open.clear()
            check("Blue paint" in b.go("/jobs")[1], "the same browser still opens it after Fleet Manager Pro restarts")
            check("Offline copy from" in c.get("/relay/join").get_data(as_text=True) or c.get("/relay/join").status_code == 302, "My companies says when it's from")

            print("Signing out")
            s, h = b.go("/logout", {"csrf": "offline"}, Origin="http://127.0.0.1:1")
            check(files() and "signed out" not in h, "another site's page can't do it")
            s, h = b.go("/logout", {"csrf": "offline"})
            check(s == 200 and "signed out" in h and not files() and not [k for k in b.jar if k != "fmp_session" and k.startswith("fmp_") and k != "fmp_remember"],
                  f"Sign out in the copy deletes it, and the sign-in {sorted(b.jar)}")
            check(b.go("/jobs")[0] == 503, "and it's gone")

            a.run("relay.start_host(app)")
            for _ in range(40):
                if b.go("/login")[0] == 200:
                    break
                time.sleep(0.5)

            def again():
                b.login(name, "driver123")
                b.go("/")
                return offcopy.refresh(relay.load()["joined"][0]) and len(files()) == 2
            check(again(), "signed in again: a new copy")
            m = re.search(r'name="csrf" content="([^"]+)"', b.go("/")[1])
            b.go("/logout", {"csrf": m.group(1)})
            check(not files(), "signing out while the company is on deletes it too")

            print("The company takes it back")
            check(again(), "a copy again")
            a.run("db.set_setting('offline_copies', '0')")
            check(not offcopy.refresh(relay.load()["joined"][0]) and not files(), "the Owner turns copies off: deleted")
            b.go("/")
            check(not files(), "and none is started")
            a.run("db.set_setting('offline_copies', '1')")
            check(again(), "a copy again")
            a.run("db.update('users', dan, password_hash=gp('another123'))")
            check(not offcopy.refresh(relay.load()["joined"][0]) and not files(), "a new password: deleted")
            a.run("db.update('users', dan, password_hash=gp('driver123'))")
            check(again(), "a copy again")
            m = offcopy._meta(lid)
            offcopy._save(lid, dict(m, made=time.time() - 31 * 86400))
            check(offcopy.read(lid, b.jar[offcopy.cookie_name(lid)]) is None and not files(), "a copy that's 30 days old is deleted")
            b.jar.clear()
            check(again(), "a copy again")
            a.run("db.update('users', dan, status='removed')")
            check(not offcopy.refresh(relay.load()["joined"][0]), "the driver is removed")
            for _ in range(40):
                if not files() and not relay.load()["joined"]:
                    break
                time.sleep(0.25)
            check(not files() and not relay.load()["joined"], "the copy goes with the company")
    finally:
        a.close()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(lic, ignore_errors=True)
    print("\n" + ("ALL PASSED" if not FAILS else f"FAILED: {', '.join(FAILS)}"))
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
