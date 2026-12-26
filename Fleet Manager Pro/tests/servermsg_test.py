"""Messages to every copy (servermsg.py, License Host/send_message.py): a throw-away company and server on this PC.

    python tests/servermsg_test.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from e2e_test import start_licence_server  # noqa: E402
import buyout_test as bt  # noqa: E402
from fmpro import auth, db, licensing, servermsg as sm  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    from flask import g
    srv, host = start_licence_server()
    import ed25519
    import send_message as tool
    folder = tempfile.mkdtemp(prefix="fmp-msg-")
    try:
        app = bt.open_company(folder)
        with app.app_context():
            bt.setup(app, "Message Freight", "MF")
            auth.create_user("mia", "Mia", "preview12", "driver")

            def login(name, pw):
                c, post_ = bt.client(app)

                def fresh(f):
                    def run(*a, **k):
                        g.pop("user", None)
                        return f(*a, **k)
                    return run
                get, post = fresh(c.get), fresh(post_)
                post("/login", {"username": name, "password": pw})
                return get, post
            boss, boss_post = login("boss", "secret12")
            mia, mia_post = login("mia", "preview12")
            popup = lambda get: get("/server-message/popup").get_data(as_text=True)  # noqa: E731
            newest = lambda get: get("/api/notifications").get_json()["server_msg"]  # noqa: E731

            print("Sending")
            me = tool.Sender(host)
            check(me.current() == [] and newest(boss) == 0 and popup(boss) == "", "nothing to start")
            sm.check()
            check(not sm._stored(), "a server without messages is fine")
            one = me.send("Server <b>down</b> tonight", "From 10 to 11 PM.\nSorry!", link="https://example.com/x")
            check([m["id"] for m in me.current()] == [one] and os.path.isfile(os.path.join(host, "messages.json")), "it's on the server")
            check(newest(boss) == 0, "copies get it at their next look")
            sm.check()
            check(newest(boss) == newest(mia) == one, "then every member's open page is told")
            p = popup(mia)
            check("<dialog" in p and "&lt;b&gt;down&lt;/b&gt;" in p and "<b>down" not in p and "From 10 to 11 PM." in p
                  and 'href="https://example.com/x"' in p and "Important" not in p, "a popup, with the text escaped and the link")
            check("showServerMsg(d.server_msg)" in open(os.path.join(app.static_folder, "js", "app.js"), encoding="utf-8").read(), "the page opens it")

            print("Seen once")
            r = mia_post("/server-message/seen", {"id": str(one)})
            check(r.status_code == 204 and newest(mia) == 0 and mia("/server-message/popup").status_code == 204, "closed: Mia doesn't get it again")
            check(newest(boss) == one, "the Owner still does")
            check(mia_post("/server-message/seen", {"id": "9" * 30}).status_code == 204 and mia_post("/server-message/seen", {"id": "x"}).status_code == 204
                  and json.loads(db.val("SELECT server_msgs_hidden FROM users WHERE username='mia'")) == [one], "nonsense ids change nothing")
            db.set_setting("buyout_state", "sold")
            boss_post("/server-message/seen", {"id": str(one)})
            check(newest(boss) == 0, "it closes in a sold, read-only company too")
            db.set_setting("buyout_state", "")
            out, _p = bt.client(app)
            g.pop("user", None)
            check(out.get("/server-message/popup").status_code in (302, 401), "signed out: no message")

            print("Who and how long")
            two = me.send("Managers", managers=True, important=True)
            three = me.send("Beta only", build=tool.BETA)
            four = me.send("Short", days=1)
            sm.check()
            check(newest(mia) == four and "Managers" not in popup(mia), "a message for Owners and Managers isn't shown to drivers")
            p = popup(boss)
            check("Beta only" not in p and "Important" in p and p.index("Managers") < p.index("Short"), "another version's message isn't shown; the important one is first")
            was, licensing.BUILD_TAG = licensing.BUILD_TAG, tool.BETA
            check("Beta only" in popup(boss) and newest(mia) == four, "a beta copy shows it")
            licensing.BUILD_TAG = was
            with app.test_request_context():
                g.user = db.one("SELECT * FROM users WHERE username='mia'")
                check([m["id"] for m in sm.for_user(g.user, time.time() + 2 * 86400)] == [], "gone when its time is up")
            me.remove(four)
            check(newest(mia) == four, "(not checked yet)")
            sm.check()
            check(newest(mia) == 0 and {m["id"] for m in me.current()} == {one, two, three}, "taken down")

            print("Only the real thing")
            doc = json.load(open(os.path.join(host, "messages.json"), encoding="utf-8"))
            have = db.setting("server_messages")

            def signed(key=None, **k):
                d = {**doc, "rev": doc["rev"] + 1, **k}
                d.pop("sig")
                return {**d, "sig": ed25519.sign(key or me.secret, licensing._canonical(d)).hex()}

            def server_says(d):
                try:
                    licensing._post("/v1/messages/publish", {"doc": d})
                    return "ok"
                except licensing.ServerRefused as e:
                    return e.code
            fake = signed(key=b"\x01" * 32)
            changed = {**signed(), "messages": []}
            for bad, why in ((fake, "somebody else's key"), (changed, "a changed list"), ({**doc, "sig": "zz"}, "a broken signature"), (None, "nothing"), ("x", "text"), ([], "a list"),
                             (signed(product="Other"), "another program's"), (signed(kind="manifest"), "another kind of document")):
                check(server_says(bad) == "bad_signature" and sm.accept(bad) and db.setting("server_messages") == have, f"{why}: refused by the server and by the app")
            check(server_says(doc) == "too_old" and server_says(signed(rev=1)) == "too_old" and sm.accept(signed(rev=1)), "an old list can't be brought back")
            check(server_says(signed(messages=[{}] * 11)) == "bad_request", "no more than ten")
            check(sm.accept(signed(messages=[{"id": 5, "title": "Odd", "link": "javascript:alert(1)", "at": 1}, {"id": "x"}, None, {"id": 6, "title": " "}])) is None
                  and [(m["id"], m["link"]) for m in sm._stored()["messages"]] == [(5, "")], "a bad link or a broken message is dropped")
            with open(os.path.join(host, "messages.json"), "w") as fh:
                fh.write("{broken")
            sm.check()
            check(srv.messages() is None and sm._stored()["messages"], "a broken file on the server is ignored")
            os.remove(os.path.join(host, "messages.json"))

            print("The tool")
            for kw, why in (({"title": " "}, "no title"), ({"title": "x" * 81}, "a long title"), ({"title": "x", "body": "x" * 1001}, "a long message"),
                            ({"title": "x", "link": "http://a.b"}, "a link that isn't https"), ({"title": "x", "days": 999}, "too many days"), ({"title": "x", "build": "no"}, "nobody")):
                try:
                    me.send(**kw)
                    check(False, why)
                except tool.Problem:
                    check(me.current() == [], f"{why}: not sent")
            srv.hits.clear()                  # the per-minute limit is for the outside world
            for i in range(10):
                me.send(f"Nr {i}", "é" * 1000)
            try:
                me.send("One more")
                check(False, "ten at most")
            except tool.Problem as e:
                check("Take one down" in str(e) and len(me.current()) == 10, "ten full-length messages fit, an eleventh doesn't")
            other = tempfile.mkdtemp(prefix="fmp-msg-key-")
            try:
                tool.Sender(other)
                check(False, "no key")
            except tool.Problem as e:
                check("host_key.json" in str(e), "without the signing key it says so")
            with open(os.path.join(other, "host_key.json"), "w") as fh:
                json.dump({"private": "01" * 32}, fh)
            try:
                tool.Sender(other)
                check(False, "wrong key")
            except tool.Problem as e:
                check("isn't the one the app trusts" in str(e), "the wrong key too")
            shutil.rmtree(other)
            srv.hits.clear()
            real = tool.Sender
            tool.Sender = lambda: real(host)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                tool.main(["remove", str(me.current()[0]["id"])])
                tool.main(["send", "From the command line", "Hi", "--days", "0", "--public"])
                tool.main(["list"])
            check("From the command line   (the public version, until you take it down)" in buf.getvalue() and "Taken down." in buf.getvalue(), "it works typed in as well")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(host, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL MESSAGE TESTS PASSED")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
