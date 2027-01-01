"""Requests made in the offline copy of a company (offasks.py): they wait while it's off and are carried out once it's back.
The company runs as its own process, the browser is played with plain HTTP, like offcopy_test.py.

    python tests/offasks_test.py
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["FMP_RELAY_NO_AGENT"] = "1"

from buyout_test import open_company, setup  # noqa: E402
from linked_test import Copy  # noqa: E402
from offcopy_test import Browser  # noqa: E402
from fmpro import db, offasks, offcopy, relay  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    from e2e_test import start_licence_server
    srv, lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC, srv.relay.ONLINE_SECS, srv.relay.POLL_WAIT, srv.relay.WAIT = 1000, 3, 1, 10
    tmp = tempfile.mkdtemp(prefix="fmp-offasks-own-")
    a = Copy("Alpha Freight")
    app = open_company(tmp)
    offcopy.GAP = 0
    try:
        with app.app_context():
            c, post_ = setup(app, "Dans Own", "DAN")
            from flask import g

            def post(url, data=None):
                g.pop("user", None)
                return post_(url, data)

            def get(url):
                g.pop("user", None)
                return c.get(url).get_data(as_text=True)
            post("/login", {"username": "boss", "password": "secret12"})
            a.run = lambda code: a.do(f"exec({code!r})")
            a.run("from werkzeug.security import generate_password_hash as gp\nfrom fmpro import offcopy, offasks\n"
                  "def one(q, *a): return db.one(q, a)\ndef val(q, *a): return db.val(q, a)\n"
                  "for k in ('hos_enabled', 'cdl_enabled', 'dvir_required', 'licence_enabled', 'medcard_on', 'registration_on'): db.set_setting(k, '0')\n"
                  "db.update('users', dan, password_hash=gp('driver123'))\n"
                  "def load(t): return db.insert('contracts', title=t, game='ats', source_city='Reno', destination_city='Elko', cargo='Paint', bonus=100, status='open', created_at=time.time()-500)\n"
                  "globals().update(c1=load('Paint to Elko'), c2=load('Popular load'), c3=load('Dropped load'))")
            ids = [a.do(x) for x in ("c1", "c2", "c3")]
            name, dan = a.do("val('SELECT username FROM users WHERE id=?', dan)"), a.do("dan")
            boss = a.do("val('SELECT display_name FROM users WHERE id=1')")
            a.run("db.insert('messages', from_id=1, to_id=dan, body='Call me', created_at=time.time()-100)")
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
            b = Browser(e["port"])
            b.login(name, "driver123")
            b.go("/")
            check(offcopy.refresh(relay.load()["joined"][0]), "the copy is made")

            def off():
                a.run("relay.stop_host()")
                time.sleep(4.5)

            def back():
                a.run("relay.start_host(app)")
                for _ in range(60):
                    db.ex("UPDATE link_asks SET next_at=0")
                    offasks.send()
                    if not offasks.waiting(lid):
                        return True
                    time.sleep(0.3)
                return False
            ask = lambda path, **f: b.go(path, {"csrf": "offline", **f})  # noqa: E731

            print("While the company is off")
            off()
            s, h = b.go("/dispatch")
            check(s == 200 and h.count("data-ask=") >= 3 and 'data-about="Paint to Elko"' in h and "copy-asks-data\">[]" in h, "Dispatch lets the driver claim")
            for n, t in zip(ids, ("Paint to Elko", "Popular load", "Dropped load")):
                s, _ = ask(f"/dispatch/{n}/claim", _about=t)
                check(s == 303 and b.head["Location"] == "/dispatch", f"claiming {t} goes back to Dispatch")
            ask(f"/dispatch/{ids[0]}/claim", _about="Paint to Elko")
            s, h = b.go("/dispatch")
            d = json.loads(re.search(r'id="copy-asks-data">(.*?)</script>', h).group(1))
            check(len(d) == 3 and d[0] == {"id": d[0]["id"], "kind": "claim", "about": "Paint to Elko", "n": ids[0]}, f"three wait, the second press doesn't count {d}")
            s, _ = ask("/messages", to="1", body="Back at 9 </script><b>", _about=boss)
            wrote = time.time()
            check(s == 303 and b.head["Location"] == "/messages?with=1", "a message waits")
            check("</script><b>" not in b.go("/messages?with=1")[1], "what was typed can't break the page")
            day = time.strftime("%Y-%m-%d", time.localtime(time.time() + 9 * 86400))
            check(ask(f"/drivers/{dan}/time-off", start_day=day, end_day="", note="Fishing")[0] == 303, "time off waits")
            check(ask("/expense-claims", category="meals", amount="12.50", note="Lunch")[0] == 303 and ask("/expense-claims", category="meals", amount="99999", note="")[0] == 303, "expense claims wait")
            n = len(offasks.waiting(lid))
            for path, f, why in (("/drivers/1/time-off", {"start_day": day}, "time off for someone else"), (f"/dispatch/{ids[0]}/cancel", {}, "cancelling a contract"),
                                 ("/bank/transfer", {"amount": "5"}, "anything else"), ("/messages", {"body": ""}, "an empty message")):
                check(ask(path, **f)[0] == 503, f"{why} can't wait")
            check(b.go("/expense-claims", {"csrf": "x", "category": "meals", "amount": "5"})[0] == 503 and b.go("/expense-claims", {"csrf": "offline", "amount": "5"}, Origin="http://127.0.0.1:1")[0] == 503
                  and len(offasks.waiting(lid)) == n == 7, "nor anything from outside the copy")
            page = get("/relay/join")
            check(page.count(">Waiting<") == 7 and "Paint to Elko" in page, "My companies lists them")
            x = offasks.waiting(lid)[-1]["id"]
            s, _ = ask("/__copy/cancel", id=x, back="/expense-claims")
            check(s == 303 and b.head["Location"] == "/expense-claims" and len(offasks.waiting(lid)) == 6, "one can be taken back in the copy")
            ask("/expense-claims", category="meals", amount="99999")
            offasks.send()
            check(len(offasks.waiting(lid)) == 7, "sending while it's off keeps them all")

            print("The company comes back")
            time.sleep(2.5)
            a.run("db.update('contracts', c2, status='assigned', assigned_user_id=1)\ndb.update('contracts', c3, status='cancelled')")
            check(back(), "all are sent")
            check(a.do("one('SELECT status, assigned_user_id u FROM contracts WHERE id=?', c1)") == {"status": "assigned", "u": dan}, "the load is the driver's")
            check(a.do("val('SELECT assigned_user_id FROM contracts WHERE id=?', c2)") == 1, "one that someone took first stays theirs")
            m = a.do("one('SELECT body, to_id, created_at FROM messages WHERE from_id=? ORDER BY id DESC LIMIT 1', dan)")
            check(m["body"] == "Back at 9 </script><b>" and m["to_id"] == 1 and 0 <= wrote - m["created_at"] < 2, f"the message is there, from when it was written {m}")
            check(a.do("one('SELECT start_day, note FROM time_off WHERE user_id=?', dan)") == {"start_day": day, "note": "Fishing"}, "the time off is booked")
            x = a.do("db.q('SELECT amount, status FROM expense_claims WHERE user_id=?', (dan,))")
            check([dict(r) for r in x] == [{"amount": 12.5, "status": "pending"}], f"{x} one expense claim waits for a decision")
            r = {x["about"]: (x["state"], x["result"]) for x in offasks.listed(lid)}
            check(r["Popular load"] == ("refused", "Someone else took this load first.") and r["Dropped load"][0] == "refused" and r["Paint to Elko"][0] == "done", f"each has its answer {r}")
            check(r["99999"][0] == "refused" and "Enter an amount" in r["99999"][1], "with the company's own reason")
            page = get("/relay/join")
            check("Someone else took this load first." in page and page.count(">Done<") == 4, "My companies shows them")
            check(db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE 'Alpha Freight:%'") == 7, "and the driver's own bell")
            w = a.do("__import__('fmpro.awaylist', fromlist=['x']).rows(one('SELECT * FROM users WHERE id=1'))")
            got = sorted((x["kind"], x["about"], x["state"]) for x in w["items"])
            check(w["asks"] == 6 and not w["loads"] and ("claim", "Popular load", "refused") in got and ("timeoff", day, "done") in got and ("expense", "12.50 · Lunch", "done") in got,
                  f"the Owner's Dashboard lists them, without the message {got}")
            page = a.do("page('/')")
            check("While you were away" in page and "Someone else took this load first." in page and "Back at 9" not in page, "on the page too")
            check(a.do("val(\"SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'A request you made%'\", dan)") == 3, "the company's bell has those that didn't go through")

            print("Once only, and only from the driver")
            p = {"uuid": "a" * 32, "kind": "expense", "n": 0, "form": {"category": "meals", "amount": "7"}, "at": time.time(), "made": time.time(), "grant": a.do("offcopy.grant(one('SELECT * FROM users WHERE id=?', dan))")}
            one = a.do(f"offasks.take(app, dan, {p!r})")
            check(one["ok"] and a.do(f"offasks.take(app, dan, {p!r})") == one and a.do("val('SELECT COUNT(*) FROM expense_claims WHERE amount=7')") == 1, "sent twice, it's done once, with the same answer")
            check(not a.do(f"offasks.take(app, dan, {dict(p, uuid='b' * 32, grant='x')!r})")["ok"], "not after a new password")
            check(not a.do(f"offasks.take(app, dan, {dict(p, uuid='c' * 32, kind='claim', n=ids[1], made=5)!r})")["ok"], "not for a load that wasn't in the copy")
            for what, q in (("no address", dict(p, uuid="d" * 32, kind="bank")), ("a bad number", dict(p, uuid="e" * 32, n="x")), ("too old", dict(p, uuid="f" * 32, at=5)), ("not a request", [1]), ("a bad id", dict(p, uuid="1"))):
                check(a.do(f"offasks.take(app, dan, {q!r})") is None, f"{what}: refused")
            check(relay.call(e, "POST", "/relay/ask", [("Content-Type", "application/json")], json.dumps(p).encode())["s"] == 401, "not without the driver's token")
            check(a.do("val('SELECT COUNT(*) FROM expense_claims')") == 2, "and nothing was booked by any of that")
            s, _ = ask("/expense-claims", category="parking", amount="3")
            check(s == 303 and back() and a.do("val('SELECT COUNT(*) FROM expense_claims WHERE amount=3')") == 1, "a page of the copy still open when the company is back works too")

            print("Giving up")
            off()
            ask("/expense-claims", category="parking", amount="4")
            db.ex("UPDATE link_asks SET created_at=? WHERE state='waiting'", (time.time() - 31 * 86400,))
            db.ex("UPDATE link_asks SET next_at=0")
            offasks.send()
            check("30 days" in offasks.listed(lid)[0]["result"] and not offasks.waiting(lid), "after 30 days the driver is told it wasn't sent")
            ask("/expense-claims", category="parking", amount="6")
            post(f"/relay/asks/{offasks.waiting(lid)[0]['id']}/cancel")
            check(not offasks.waiting(lid), "My companies can take one back")
            ask("/expense-claims", category="parking", amount="6")
            db.ex("UPDATE link_asks SET state='sending' WHERE state='waiting'")
            offasks.wake()
            check(db.val("SELECT COUNT(*) FROM link_asks WHERE state='waiting'") == 1, "one that was being sent when the program closed waits again")
            relay.leave(lid)
            check(not db.val("SELECT 1 FROM link_asks"), "leaving the company drops them")
    finally:
        a.close()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(lic, ignore_errors=True)
    print("\n" + ("ALL PASSED" if not FAILS else f"FAILED: {', '.join(FAILS)}"))
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
