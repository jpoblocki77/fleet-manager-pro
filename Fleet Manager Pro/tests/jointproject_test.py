"""Joint projects (fmpro/joint.py): the company here wins a Big Project and hauls it with two others over their join codes.
Three real copies running, like linkup_test.py.

    python tests/jointproject_test.py
"""
import json
import os
import random
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["FMP_RELAY_NO_AGENT"] = "1"

from buyout_test import open_company, setup  # noqa: E402
from linked_test import Copy, truck  # noqa: E402
from linkup_test import MODS, drive  # noqa: E402
from fmpro import bigprojects as bp, cargomarket as cm, db, gametime, joint, linked, linkup as lk, relay  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    from e2e_test import start_licence_server
    srv, _lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC = 1000
    tmp = tempfile.mkdtemp(prefix="fmp-joint-own-")
    a, b = Copy("Alpha Freight"), Copy("Bravo Lines")
    app = open_company(tmp)
    try:
        with app.app_context():
            c, post_ = setup(app, "Dans Own", "DAN")
            from flask import g

            def post(url, data=None):
                g.pop("user", None)
                return post_(url, data)

            def get(url):
                g.pop("user", None)
                return " ".join(c.get(url).get_data(as_text=True).split())
            post("/login", {"username": "boss", "password": "secret12"})
            me, rng = db.val("SELECT id FROM users WHERE username='boss'"), random.Random(5)
            truck(me)
            helpers = f"import sys\nsys.path.insert(0, {HERE!r})\n{MODS}\nfrom fmpro import joint, bigprojects as bp, crew, crewloads\nimport linkup_test as T\ndef one(q, *a): return db.one(q, a)\ndef val(q, *a): return db.val(q, a)\n"
            for x in (a, b):
                x.run = lambda code, x=x: x.do(f"exec({code!r})")
                x.run(helpers)
                x.do("db.set_setting('hos_enabled', '0')")
                code = x.do("__import__('re').search('code=([A-Z0-9-]+)', web('/relay/invite/%d' % dan).headers['Location']).group(1)")
                for _ in range(60):
                    try:
                        relay.join(code)
                        break
                    except Exception:  # noqa: BLE001  # its first check-in with the server
                        time.sleep(0.5)
            db.set_setting("hos_enabled", "0")
            db.set_setting("bigprojects_on", "1")
            db.set_setting("bigprojects_day", str(cm.state()["day"]))          # no offers in between

            def sync(n=2):
                for _ in range(n):
                    for x in (a, b):
                        x.run("linked.pump()")
                    with linked._lock:
                        linked._fetch.clear()
                    for j in relay.load()["joined"]:
                        linked.poke(j["link_id"])
                    db.ex("UPDATE link_reports SET next_at=0")
                    linked.pump(time.time() + 1)
                    bp.process(rng)
            for _ in range(40):
                sync(1)
                if len(lk.peers()) == 2 and a.do("lk.peers()") and b.do("lk.peers()"):
                    break
                time.sleep(0.25)
            asrc, bsrc = (next(x["src"] for x in lk.peers() if x["company"].startswith(n)) for n in ("Alpha", "Bravo"))
            one = lambda pid: db.one("SELECT * FROM big_projects WHERE id=?", (pid,))  # noqa: E731
            led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
            bonus = "round(val(\"SELECT COALESCE(SUM(amount),0) FROM ledger WHERE category='contract bonus'\"), 2)"
            state = "val('SELECT state FROM big_joint ORDER BY id DESC LIMIT 1')"
            waits = "db.q(\"SELECT * FROM contracts WHERE link_project!='' AND status='open' ORDER BY id\")"

            def win(kind="warehouse", price=9000, days=40):
                db.ex("UPDATE big_projects SET status='returned' WHERE status='open'")
                for _ in range(300):
                    pid = bp.post("ats", cm.state()["minute"], rng, 1)
                    if pid and one(pid)["kind"] == kind:
                        break
                    if pid:
                        db.update("big_projects", pid, status="missed")
                db.update("big_projects", pid, status="won", winner="us", our_bid=price, win_bid=price, days=days, start_min=cm.state()["minute"])
                bp.process(rng)
                return pid

            odo = [20000.0]

            def haul(x, cid):
                """Another company's driver drives a claimed load, or this one's (x None)."""
                odo[0] += 1000
                return x.do(f"T.drive(dan, {cid}, {odo[0]})") if x else drive(me, cid, odo[0])

            print("Asking")
            pid = win()
            p = one(pid)
            pay = joint.per_load(p)
            check(pay == int(8100 / p["loads"] * 100) / 100, f"a load pays its part of the price, less the start: {pay}")
            page = get(f"/projects/{pid}")
            check('id="bp-share"' in page and page.count('name="firm"') == 2 and "Not shared" in page, "both companies can be picked on the project's page")
            sync()
            check(not a.do(state) and not a.do(waits), "nobody hears of a project that isn't shared")
            post(f"/projects/{pid}/share", {"firm": [asrc, bsrc]})
            sync()
            check(a.do(state) == b.do(state) == "open" and not a.do(waits), "both are asked, without loads yet")
            check(a.do("val(\"SELECT COUNT(*) FROM notifications WHERE text LIKE '%asks you to join a project%'\")") == 1 and "asked to join" in a.do("page('/projects')"), "they're told, and it's on their projects page")
            url = "'/projects/joint/%d' % val('SELECT MAX(id) FROM big_joint')"
            check("Join the project" in a.do(f"page({url})") and "Dans Own" in a.do(f"page({url})"), "its page has a button to join")
            check(lk.share_load(bp._loads(pid)[0]["contract_id"], True, me)[0] is False, "a load of a project can't be shared by itself")

            print("Joining")
            a.do(f"web({url} + '/join', {{}})")
            sync(3)
            check([x["state"] for x in joint.partners(pid)] == ["joined", "offered"] and "Asked, no answer yet" in get(f"/projects/{pid}"), "one joined, one hasn't answered")
            mine = [x["contract_id"] for x in bp._loads(pid) if x["now"] == "waiting"]
            w = a.do(waits)
            check(len(w) == len(mine) == 3 and {x["bonus"] for x in w} == {pay} and w[0]["link_from"] == "Dans Own", f"its waiting loads are in their Dispatch, each at {pay}")
            check(not b.do(waits), "and not with the one that hasn't joined")
            check(not a.do("val(\"SELECT 1 FROM notifications WHERE text LIKE '%shares a load%'\")") and "/projects/joint/" in a.do("page('/dispatch')"), "no message for every load, and Dispatch links to the project")
            check(db.val("SELECT SUM(bonus) FROM contracts WHERE link_project!=''") == 0, "the winner's own drivers get no bonus for them: the stage pays")
            b.do(f"web({url} + '/join', {{}})")
            sync(3)
            check(len(b.do(waits)) == 3, "the other one joins too")

            print("Hauling")
            i, k = w[0]["id"], next(x["id"] for x in b.do(waits) if x["link_uuid"] == w[0]["link_uuid"])
            a.do(f"contracts.assign({i}, dan, dan)"), b.do(f"contracts.assign({k}, dan, dan)")
            sync(3)
            got = [x.do(f"val('SELECT link_state FROM contracts WHERE id={n}')") for x, n in ((a, i), (b, k))]
            check(sorted(got) == ["lost", "ok"], f"claimed by two at once, one gets it {got}")
            win_, cid = (a, i) if got[0] == "ok" else (b, k)
            own = db.one("SELECT * FROM contracts WHERE link_uuid=?", (w[0]["link_uuid"],))
            check(own["status"] == "assigned" and "Linked company" in get(f"/projects/{pid}"), "the project's page says who has it")
            check(len([x for x in bp._loads(pid) if x["now"] == "waiting"]) == 3, "and another one is posted in its place")
            check(not bp.give_back(pid, me)[0], "the project can't be given back while a company has a load")
            x_ = haul(win_, cid), win_.do(bonus)
            check(x_ == (cid, pay), f"the company that delivers it is paid for it {x_} {cid} {win_.do('one('+repr('SELECT status, flags, contract_id, income FROM jobs ORDER BY id DESC LIMIT 1')+')')}")
            sync(3)
            check(sum(x["done"] for x in db.q("SELECT done FROM big_project_lines WHERE project_id=?", (pid,))) == 1, "and it counts on the project")
            f = next(x for x in joint.partners(pid) if x["loads"])
            check((f["loads"], f["paid"]) == (1, pay), f"with what it was paid {f}")
            check(win_.do("joint.rows()[0]['mine']") == 1 and win_.do("joint.rows()[0]['got']") == 1 and f"{int(pay):,}" in win_.do(f"page({url})"), f"their page counts it too {[(z['mine'], z['got'], z['earned']) for z in win_.do('joint.rows()')]}")

            print("A load closed without hauling it")
            x_ = a.do(waits)[0]
            a.do(f"contracts.assign({x_['id']}, dan, dan)")
            sync(3)
            a.do(f"web('/dispatch/{x_['id']}/complete', {{}})")
            sync(3)
            check(sum(x["done"] for x in db.q("SELECT done FROM big_project_lines WHERE project_id=?", (pid,))) == 1, "doesn't count")
            check(db.val("SELECT status FROM contracts WHERE link_uuid=?", (x_["link_uuid"],)) == "open" and a.do(f"val('SELECT status FROM contracts WHERE id={x_['id']}')") == "open", "and is open for everyone again")

            print("Taken back")
            a.do(f"contracts.assign({x_['id']}, dan, dan)")
            sync(3)
            m = db.val("SELECT id FROM contracts WHERE link_uuid=?", (x_["link_uuid"],))
            post(f"/dispatch/{m}/cancel")
            sync(3)
            check(a.do(f"val('SELECT status FROM contracts WHERE id={x_['id']}')") == "cancelled" and len([x for x in bp._loads(pid) if x["now"] == "waiting"]) == 3, "a claimed load is taken back, and posted again")

            print("The end of a stage, and of the project")
            before, turn, had = led("project pay"), 0, {id(a): a.do(bonus), id(b): b.do(bonus)}
            check(before == 900, f"so far only the part at the start came in {before}")
            for _ in range(40):
                if one(pid)["status"] != "won":
                    break
                if not [x for x in bp._loads(pid) if x["now"] == "waiting"]:
                    sync(1)
                    continue
                x, turn = (a, None, b)[turn % 3], turn + 1
                if x:
                    n = x.do(waits)[0]["id"]
                    x.do(f"contracts.assign({n}, dan, dan)")
                    sync(2)
                    if x.do(f"val('SELECT link_state FROM contracts WHERE id={n}')") != "ok":
                        continue
                    haul(x, n)
                else:
                    n = next(x["contract_id"] for x in bp._loads(pid) if x["now"] == "waiting")
                    post(f"/dispatch/{n}/claim")
                    haul(None, n)
                sync(2)
            sync(2)
            theirs = round(a.do(bonus) + b.do(bonus), 2)
            rows = joint.partners(pid)
            check(one(pid)["status"] == "done", f"finished together {one(pid)['status']}")
            check(sum(x["loads"] for x in rows) >= 3 and round(sum(x["paid"] for x in rows), 2) == theirs, f"what they were paid here and there is the same: {theirs} {rows}")
            check(not led("contract bonus"), "none of it was paid here too")
            early = db.val("SELECT amount FROM big_project_pays WHERE project_id=? AND part='early'", (pid,), 0) or 0
            check(abs(led("project pay") - early + theirs - 9000) < 0.02, f"all together the customer paid the price: {led('project pay')} - {early} + {theirs}")
            check(a.do(state) == b.do(state) == "done" and not a.do(waits), "it's finished for them too")
            check(a.do("val(\"SELECT COUNT(*) FROM notifications WHERE text LIKE '%joint project with Dans Own is finished%'\")") == 1 and "Finished" in a.do(f"page({url})"), "and they're told")
            check("These companies hauled for this project too" in get(f"/projects/{pid}") and bp.wall()[0]["id"] == pid, "the finished project says who helped")

            print("Late, and too late")
            pid = win("road")
            joint.share(pid, {asrc}, me)
            sync()
            a.do(f"web({url} + '/join', {{}})")
            sync(3)
            p, w = one(pid), a.do(waits)
            full = joint.per_load(p)
            check(w and not b.do(waits) and b.do("val('SELECT COUNT(*) FROM big_joint')") == 1, "shared with one company, the other never hears of it")
            a.do(f"contracts.assign({w[0]['id']}, dan, dan)")
            sync(3)
            db.update("big_projects", pid, start_min=cm.state()["minute"] - (p["days"] + 2.5) * gametime.DAY)
            sync(3)
            late = joint.per_load(one(pid))
            check(abs(late - full * .94) < .02 and {x["bonus"] for x in a.do(waits)} == {late}, f"three late days: what isn't claimed yet pays 6% less {full} {late}")
            check(a.do(f"val('SELECT bonus FROM contracts WHERE id={w[0]['id']}')") == full, "what was claimed pays what it said")
            db.update("big_projects", pid, start_min=cm.state()["minute"] - (p["days"] + 11) * gametime.DAY)
            sync(3)
            check(one(pid)["status"] == "failed" and a.do(state) == "failed" and not a.do(waits), "lost to a rival, it's over for all")
            check(a.do(f"val('SELECT status FROM contracts WHERE id={w[0]['id']}')") == "cancelled", "a load nobody drives yet goes too")

            print("Leaving, and stopping")
            pid = win("road", days=60)
            joint.share(pid, {asrc, bsrc}, me)
            sync()
            a.do(f"web({url} + '/join', {{}})"), b.do(f"web({url} + '/join', {{}})")
            sync(3)
            n = a.do(waits)[0]
            a.do(f"contracts.assign({n['id']}, dan, dan)")
            sync(3)
            a.do(f"web({url} + '/leave', {{}})")
            sync(3)
            check(a.do(state) == "left" and not a.do(waits) and next(x for x in joint.partners(pid) if x["src"] == asrc)["state"] == "left", "a company can leave")
            check(haul(a, n["id"]) == n["id"], "and still delivers the load it had")
            sync(3)
            check(next(x for x in joint.partners(pid) if x["src"] == asrc)["loads"] == 1, "which counts")
            a.do(f"web({url} + '/join', {{}})")
            sync(3)
            up = lambda: len([x for x in bp._loads(pid) if x["now"] == "waiting"])  # noqa: E731
            check(a.do(state) == "joined" and len(a.do(waits)) == up() > 0, f"it can come back {a.do(state)} {len(a.do(waits))} {up()}")
            joint.share(pid, {bsrc}, me)
            sync(3)
            check(a.do(state) == "off" and not a.do(waits) and len(b.do(waits)) == up(), f"taken off the list, it's over for that company only {a.do(state)} {len(a.do(waits))} {len(b.do(waits))} {up()}")
            joint.share(pid, {asrc, bsrc}, me)
            sync(3)
            check(a.do(state) == "open", "asked again, it can join again")
            b.do("db.set_setting('projects_link_accept', '0')")
            sync(3)
            check(b.do(state) == "left" and not b.do(waits), "turning it off in Settings leaves the project")

            print("Crew drivers of another company")
            a.do(f"web({url} + '/join', {{}})")
            sync(3)
            a.run("db.set_setting('crew_on', '1')")
            n = a.do(waits)[0]
            a.do(f"contracts.assign({n['id']}, dan, dan)")
            sync(3)
            was = a.do(bonus)
            a.run(f"import time\ndb.update('contracts', {n['id']}, status='completed', assigned_user_id=None, crew_id=1)\ndb.insert('crew_trips', **dict(dict((r[1], 0) for r in db.conn().execute('PRAGMA table_info(crew_trips)') if r[3] and r[4] is None and r[1] != 'id'), contract_id={n['id']}, status='delivered', tons=20, damage=0))")
            sync(3)
            check(db.val("SELECT status FROM contracts WHERE link_uuid=?", (n["link_uuid"],)) == "completed" and next(x for x in joint.partners(pid) if x["src"] == asrc)["loads"] == 2, f"a crew driver's delivery counts {was}")

            print("What isn't one is refused")
            story = {"v": 1, "uuid": linked.new_id(), "at": time.time(), "game": "ats", "company": "X", "src": asrc, "to": linked.source(), "kind": "project", "ref": linked.new_id(), "state": "open", "joined": False,
                     "project": {"kind": "road", "client": "C", "city": "Reno", "city_id": "reno", "region": "", "days": 9, "stage": 0, "to_go": 9, "pay": 500, "steps": [[3, 0], [4, 0]], "firms": []}}
            check(linked._clean(story), "a good one is one")
            for bad, what in ((dict(kind="castle"), "a kind there isn't"), (dict(steps=[[3, 0]]), "a stage missing"), (dict(steps=[[3, 9], [4, 0]]), "more than all delivered"), (dict(pay=1e12), "pay out of this world"), (dict(to_go=float("nan")), "no number")):
                check(linked._clean(dict(story, project=dict(story["project"], **bad))) is None, f"refused: {what}")
            check(joint.take(linked._clean(dict(story, kind="projectask", act="join", ref=one(pid)["link_uuid"], src="b" * 12))) == "off", "a company that wasn't asked can't join")
            check(db.val("SELECT COUNT(*) FROM big_joint") == 0 and 'name="projects_link_accept"' in get("/settings?tab=compliance"), "and there's a setting")

            print("The map, and the languages")
            check("/projects/joint/" in a.do("page('/projects/map?game=ats')"), "the site is on the other company's Fleet Map")
            for lang in ("de", "pl", "es", "fr"):
                with open(os.path.join(os.path.dirname(HERE), "fmpro", "lang", lang + ".json"), encoding="utf-8") as f_:
                    d = json.load(f_)
                miss = [k for k in ("Joint projects", "Join the project", "Share with linked companies", "Who hauls it", "§Joint projects") if k not in d]
                check(not miss, f"{lang}: the new texts are there {miss}")

            print("When the link ends")
            n = a.do(waits)[0]
            a.do(f"contracts.assign({n['id']}, dan, dan)")
            sync(3)
            for j in relay.load()["joined"]:
                relay.leave(j["link_id"])
            sync(1)
            loads = [(x["now"], x["link_by"]) for x in bp._loads(pid) if x["now"] != "off"]
            check(all(x["state"] == "off" for x in joint.partners(pid)) and loads and not any(who for _n, who in loads), f"a load the other company had is posted again {loads} {joint.partners(pid)}")
    finally:
        a.close()
        b.close()
    db.close_all()
    shutil.rmtree(tmp, ignore_errors=True)
    print()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED")
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
