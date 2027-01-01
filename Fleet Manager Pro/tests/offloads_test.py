"""Loads driven while a company's PC was off (offloads.py). Three real copies running, like linked_test.py: the driver's own
company here, and two they joined with a code; one of them goes offline.

    python tests/offloads_test.py
"""
import copy
import json
import os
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
from fmpro import db, linked, offloads, relay  # noqa: E402
from fmpro.telemetry import reader, service  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Clock:
    """The tracker's clock: a drive of ten minutes takes no time here."""
    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t

    def __getattr__(self, k):
        return getattr(time, k)


def play(uid, start, t0, cargo="Logs", part="all", end="delivered", secs=600, km=200.0, pay=5000.0, remote=False, fuel=True):
    """Drive a load from Denver to Cheyenne as this company's tracker sees it: a toll at 1/4 of the way, a fine at 1/2 and a
    fill-up at 3/4. part: "all", "first" (the tracker stops seeing it a third of the way). Returns the job's id."""
    clock, real = Clock(t0), service.time
    service.time = clock
    try:
        tr, n = service.JobTracker(uid), [0]
        v = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.volvo.vnl", "truck_brand": "Volvo", "truck_name": "VNL",
             "license_plate": "ABC-1", "truck_wheel_count": 6, "fuel_capacity": 900.0, "fuel": 400.0, "odometer": 1000.0 + start, "x": 100.0, "z": 200.0,
             "game_time_abs": start}

        def feed():
            n[0] += 1
            clock.t += 1
            f = reader.parse(reader.pack(dict(v, render_time=n[0], simulated_time=n[0])))
            tr.feed(dict(f, source="agent") if remote else f)
        feed()
        v.update(on_job=True, cargo=cargo, cargo_id=cargo.lower(), cargo_mass=20000.0, source_city="Denver", source_city_id="denver", source_company="Wallbert",
                 source_company_id="wal", destination_city="Cheyenne", destination_city_id="cheyenne", destination_company="Rail Export",
                 destination_company_id="rail", job_income=int(pay), planned_distance_km=int(km), job_market="freight_market", cargo_loaded=True,
                 job_starting_time=start, job_delivery_time_abs=start + 900)
        for i in range(secs):
            if part == "first" and i > secs // 3:
                tr.feed(None)
                return tr.job_id
            v.update(speed=22.0, odometer=v["odometer"] + km / secs, x=v["x"] + 20, fuel=v["fuel"] - 0.1, game_time_abs=start + i // 2)
            if i == secs // 4:
                v.update(tollgate=True, toll_amount=12)
            elif i == secs // 2:
                v.update(fined=True, fine_amount=100, fine_offence="red_signal")
            elif fuel and i == secs * 3 // 4:
                v.update(refuel_paid=True, refuel_amount=300.0, fuel=v["fuel"] + 300)
            feed()
        v.update(on_job=False, speed=0.0, cargo="", cargo_id="", cargo_mass=0.0, job_finished_time=start + secs // 2)
        if end == "delivered":
            v.update(job_delivered=True, job_delivered_revenue=int(pay), job_delivered_earned_xp=50, job_delivered_distance_km=km)
        else:
            v.update(job_cancelled=True, job_cancelled_penalty=700)
        jid = tr.job_id
        feed()
        return jid
    finally:
        service.time = real


LOAD = ("one('SELECT id, status, revenue, round(driven_km) km, tolls, fines, flags, contract_id, started_at, finished_at, came_in, driver_pay, truck_id "
        "FROM jobs WHERE game_time_start=? ORDER BY id DESC LIMIT 1', %d)")


def main():
    from e2e_test import start_licence_server
    srv, lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC, srv.relay.ONLINE_SECS, srv.relay.POLL_WAIT, srv.relay.WAIT = 1000, 4, 1, 15
    tmp = tempfile.mkdtemp(prefix="fmp-offloads-own-")
    a, b = Copy("Alpha Freight"), Copy("Bravo Lines")
    app = open_company(tmp)
    offloads.FIRST = 0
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
            me = db.val("SELECT id FROM users WHERE username='boss'")
            truck(me)
            helpers = (f"import sys\nsys.path.insert(0, {HERE!r})\nimport offloads_test as T\nfrom fmpro import offloads, contracts, economy\n"
                       "from fmpro.telemetry import service\nfrom fmpro.telemetry.service import HUB\n"
                       "def one(q, *a): return db.one(q, a)\ndef val(q, *a): return db.val(q, a)\n"
                       "def books(j): return {r['category']: round(r['s'], 2) for r in db.q('SELECT category, SUM(amount) s FROM ledger WHERE job_id=? GROUP BY category', (j,))}\n")
            own = {"hos_enabled": "0", "cdl_enabled": "0", "dvir_required": "0", "inspections_enabled": "0", "roadside_on": "0"}
            for k, x in own.items():
                db.set_setting(k, x)
            for x in (a, b):
                x.run = lambda code, x=x: x.do(f"exec({code!r})")
                x.run(helpers + f"for k, v in {own!r}.items(): db.set_setting(k, v)\n")
                code = x.do("__import__('re').search('code=([A-Z0-9-]+)', web('/relay/invite/%d' % dan).headers['Location']).group(1)")
                for _ in range(60):
                    try:
                        relay.join(code)
                        break
                    except Exception:  # noqa: BLE001  # its first check-in with the server
                        time.sleep(0.5)
            ja, jb = relay.load()["joined"]
            for _ in range(60):
                if a.do("len(relay.links_for(dan))") and b.do("len(relay.links_for(dan))"):
                    break
                time.sleep(0.25)

            def waiting(e=None):
                return db.val("SELECT COUNT(*) FROM link_reports WHERE side='send' AND payload LIKE '%\"kind\": \"job\"%'" + (" AND link_id=?" if e else ""),
                              (e["link_id"],) if e else ())

            def send():
                db.ex("UPDATE link_reports SET next_at=0")
                linked.pump(time.time() + 1)

            def sent(jid):
                return json.loads(json.dumps(offloads.record(jid)))

            send()
            print("A load while Alpha's PC is off and Bravo's is on")
            a.run("contracts_ = db.insert('contracts', title='Logs run', game='ats', source_city='Denver', destination_city='Cheyenne', cargo='Logs', "
                  "cargo_id='logs', bonus=900, status='open', created_at=time.time()-9999)\nglobals()['cid'] = contracts_")
            cid = a.do("val('SELECT MAX(id) FROM contracts')")
            a.run("relay.stop_host()")
            time.sleep(5)
            t0 = time.time() - 700
            j1 = play(me, 10000, t0)
            mine = db.one("SELECT * FROM jobs WHERE id=?", (j1,))
            check(mine["status"] == "delivered" and waiting() == 2, f"the load is finished here and waits for both companies ({mine['status']}, {mine['flags']!r}, {waiting()})")
            check(mine["source_city_id"] == "denver" and mine["destination_city_id"] == "cheyenne", "the city ids are kept with the load")
            send()
            d = b.do(LOAD % 10000)
            check(waiting(ja) == 1 and waiting(jb) == 0, "Bravo takes it, Alpha's waits")
            post("/login", {"username": "boss", "password": "secret12"})
            r = get("/relay/join")
            check(r.count("data-waiting") == 1 and "Loads on their way to this company:</span> 1" in r, "My companies says a load is on its way")
            check(d and d["status"] == "delivered" and d["revenue"] == 5000 and d["km"] == 200, f"Bravo has the whole load {d}")
            check(a.do(LOAD % 10000) is None, "Alpha has nothing yet")
            print("Alpha's PC comes back")
            a.run("relay.start_host(app)")
            for _ in range(40):
                send()
                if not waiting():
                    break
                time.sleep(0.5)
            d = a.do(LOAD % 10000)
            check(d and d["status"] == "delivered" and d["tolls"] == 12 and d["fines"] == 100 and d["driver_pay"] > 0, f"the load came in and is paid {d}")
            check(d and abs(d["finished_at"] - mine["finished_at"]) < 1 and abs(d["started_at"] - mine["started_at"]) < 1 and d["came_in"] > d["finished_at"],
                  "with the time it was really driven")
            bk = a.do("books(%d)" % d["id"])
            check(bk.get("freight") == 5000 and bk.get("tolls") == -12 and bk.get("fuel", 0) < 0 and bk.get("driver pay", 0) < 0 and bk.get("contract bonus") == 900,
                  f"freight, toll, fuel, the driver's pay and the contract's bonus are booked {bk}")
            k = a.do("one('SELECT status, job_id, assigned_user_id FROM contracts WHERE id=?', %d)" % cid)
            check(k == {"status": "completed", "job_id": d["id"], "assigned_user_id": a.do("dan")}, f"its Dispatch contract is done {k}")
            check(a.do("val(\"SELECT COUNT(*) FROM notifications WHERE text LIKE '%has now come in and is paid%'\")") == 1, "the Owner is told once")
            kinds = a.do("[r['kind'] for r in db.q('SELECT kind FROM job_events WHERE job_id=? ORDER BY id', (%d,))]" % d["id"])
            check(sorted(kinds) == sorted(["started", "toll", "fine", "refuel", "delivered"]), f"the load's own log is complete {kinds}")
            check(d["truck_id"] == a.do("tid"), "on the company's own truck")

            print("Nothing is counted twice")
            p = sent(j1)
            n = "(val('SELECT COUNT(*) FROM jobs'), val('SELECT COUNT(*) FROM ledger'), val('SELECT xp FROM users WHERE id=?', dan))"
            before = a.do(n)
            check(a.do(f"linked.take(dan, {p!r})") == "have" and a.do(n) == before, "the same load sent again changes nothing")
            j2 = play(me, 20000, time.time() - 700)
            send()
            live = b.do("T.play(dan, 30000, time.time() - 700, remote=True)")
            j3 = play(me, 30000, time.time() - 700)
            before = b.do(n)
            check(b.do(LOAD % 30000)["status"] == "delivered" and b.do(f"linked.take(dan, {sent(j3)!r})") == "have" and b.do(n) == before,
                  f"a load the company saw itself is left alone (#{live})")

            print("The company saw only the start")
            for how, start in (("open", 40000), ("abandoned", 50000)):
                part = a.do(f"T.play(dan, {start}, time.time() - 700, part='first', remote=True)")
                if how == "abandoned":
                    a.run(f"db.update('jobs', {part}, status='abandoned', finished_at=time.time())")
                check(a.do(LOAD % start)["tolls"] == 0 or a.do(LOAD % start)["tolls"] == 12, "the first third is there")
                seen = a.do("books(%d)" % part).get("tolls")
                full = sent(play(me, start, time.time() - 700))
                got = a.do(f"linked.take(dan, {full!r})")
                d = a.do(LOAD % start)
                bk = a.do("books(%d)" % part)
                check(got == "saved" and d["id"] == part and d["status"] == "delivered" and d["km"] == 200, f"{how}: the same load is completed, not added again {got} {d}")
                check(seen == -12 and bk.get("tolls") == -12 and bk.get("fines", 0) + a.do("val('SELECT driver_fines FROM jobs WHERE id=?', %d)" % part) * -1 in (-100, -200)
                      and d["fines"] == 100 and bk.get("freight") == 5000, f"{how}: the toll it saw isn't booked again, the fine it missed is {bk}")
            a.run("db.ex(\"DELETE FROM jobs WHERE status='in_progress'\")")

            print("Live right now, and held for a manager")
            part = a.do("T.play(dan, 60000, time.time() - 700, part='first', remote=True)")
            a.run("HUB.live[dan] = {'frame': {'values': {'on_job': True, 'game': 'ats', 'job_starting_time': 60000}}, 't': time.time() + 60, 'source': 'agent'}")
            full = sent(play(me, 60000, time.time() - 700))
            check(a.do(f"linked.take(dan, {full!r})") == "wait" and a.do(LOAD % 60000)["status"] == "in_progress", "a load on the road right now is left to the tracker")
            a.run("HUB.live.clear()")
            check(a.do(f"linked.take(dan, {full!r})") == "saved", "and taken once it isn't")
            bad = sent(play(me, 70000, time.time() - 700))
            bad["job"]["max_speed"] = 400
            check(a.do(f"linked.take(dan, {bad!r})") == "saved", "a load that looks wrong comes in")
            d = a.do(LOAD % 70000)
            check(d["status"] == "pending_review" and "top-speed" in d["flags"] and not a.do("books(%d)" % d["id"]).get("freight"), f"but waits for a manager, unpaid {d}")
            a.run("db.set_setting('agent_jobs_need_approval', '1')")
            ok = sent(play(me, 80000, time.time() - 700))
            a.do(f"linked.take(dan, {ok!r})")
            check(a.do(LOAD % 80000)["status"] == "pending_review", "with every remote load checked, so is a clean one")
            a.run("db.set_setting('agent_jobs_need_approval', '0')")
            part = a.do("T.play(dan, 85000, time.time() - 700, part='first', remote=True)")
            a.run(f"db.update('jobs', {part}, status='pending_review', flags='unobserved', game_time_end=85300, finished_at=time.time())")
            full = sent(play(me, 85000, time.time() - 700))
            check(a.do(f"linked.take(dan, {full!r})") == "saved" and a.do(LOAD % 85000)["status"] == "delivered",
                  "a load held only because this PC missed most of the drive is paid once the whole of it is known")

            print("Cancelled, switched off, and someone else's contract")
            x = sent(play(me, 90000, time.time() - 700, end="cancelled"))
            a.do(f"linked.take(dan, {x!r})")
            d = a.do(LOAD % 90000)
            check(d["status"] == "cancelled" and a.do("books(%d)" % d["id"]).get("cancellation") == -700, f"a cancelled load costs its penalty {d}")
            a.run("db.set_setting('jobs_link_accept', '0')")
            x = sent(play(me, 100000, time.time() - 700))
            check(a.do(f"linked.take(dan, {x!r})") == "off" and a.do(LOAD % 100000) is None, "the Owner can turn it off")
            a.run("db.set_setting('jobs_link_accept', '1')")
            a.run("globals()['c2'] = db.insert('contracts', title='Theirs', game='ats', source_city='Denver', destination_city='Cheyenne', cargo='Pipes', cargo_id='pipes', "
                  "bonus=500, status='assigned', assigned_user_id=1, created_at=time.time()-9999)\n"
                  "globals()['c3'] = db.insert('contracts', title='Later', game='ats', source_city='Denver', destination_city='Cheyenne', cargo='Pipes', cargo_id='pipes', "
                  "bonus=500, status='open', created_at=time.time())")
            x = sent(play(me, 110000, time.time() - 700, cargo="Pipes"))
            a.do(f"linked.take(dan, {x!r})")
            check(a.do(LOAD % 110000)["contract_id"] is None and a.do("val(\"SELECT COUNT(*) FROM contracts WHERE cargo='Pipes' AND status='completed'\")") == 0,
                  "a contract that is someone else's, or posted after the pickup, is not taken")

            print("Holding every such load, and the list on the Dashboard")
            a.run("db.set_setting('jobs_link_hold', '1')\nfrom fmpro import awaylist\ndef away(u=1): return awaylist.rows(db.one('SELECT * FROM users WHERE id=?', (u,)))")
            x = sent(play(me, 115000, time.time() - 700, cargo="Held pipes"))
            n = a.do("len(away()['items'])")
            a.do(f"linked.take(dan, {x!r})")
            h = a.do(LOAD % 115000)
            check(h["status"] == "pending_review" and not h["driver_pay"], f"a load with nothing wrong waits for approval and isn't paid {h}")
            check(a.do("val(\"SELECT COUNT(*) FROM notifications WHERE user_id=1 AND text LIKE '%driven while this PC was off%'\")") == 1, "the Owner is told why")
            w = a.do("away()")
            check(len(w["items"]) == n + 1 and w["items"][0]["id"] == h["id"] and w["items"][0]["status"] == "pending_review" and w["loads"] >= 3, "it tops the list, after the earlier ones")
            page = a.do("page('/')")
            check('id="away"' in page and f'class="btn sm primary" href="/jobs/{h["id"]}">Review' in page, "the Dashboard shows it with Review")
            a.run(f"web('/jobs/{h['id']}/review', {{'action': 'approve'}})")
            check(a.do(LOAD % 115000)["status"] == "delivered" and a.do("away()['items'][0]['status']") == "delivered", "approving it pays it, and the list follows")
            a.run(f"web('/dashboard/away/clear', {{'upto': {w['items'][0]['at'] - 0.001!r}}})")
            check(len(a.do("away()['items']")) == 1, "Clear leaves what came in after the page was opened")
            a.run("web('/dashboard/away/clear', {'upto': time.time()})")
            check(a.do("away()") is None and 'id="away"' not in a.do("page('/')"), "then the list is gone")
            check(len(a.do("away(dan)")["items"]) >= n, "another manager still has theirs")
            a.run("db.set_setting('jobs_link_hold', '0')")

            print("Booked from the game's save, and a company on an older version")
            from fmpro import job_finish
            db.ex("DELETE FROM link_reports")
            part = play(me, 120000, time.time() - 700, part="first")
            job_finish.deliver(part, None, True, 5000, 200, from_save=True, auto=True)
            check(waiting() == 2, f"a delivery found in the save is sent too ({waiting()})")
            b.run("globals()['real_clean'] = linked._clean\nlinked._clean = lambda p: None")
            send()
            r = db.one("SELECT next_at, note FROM link_reports WHERE link_id=? AND payload LIKE '%\"kind\": \"job\"%'", (jb["link_id"],))
            check(waiting(ja) == 0 and a.do(LOAD % 120000)["status"] in ("delivered", "pending_review"), "the other company has it")
            check(r and r["note"] == "refused" and 3000 < r["next_at"] - time.time() < 3700, f"one that doesn't know loads yet is asked again in an hour {r}")
            b.run("linked._clean = real_clean")
            send()
            check(waiting() == 0 and b.do(LOAD % 120000)["revenue"] == 5000, "and gets it after its update")

            print("What comes in is checked")
            good = sent(j2)
            for what, change in (("no number", lambda q: q["job"].update(revenue=float("nan"))), ("negative pay", lambda q: q["job"].update(revenue=-5)),
                                 ("damage over 100%", lambda q: q["job"].update(cargo_damage=3)), ("an unknown event", lambda q: q["events"].append(["gift", 5, "", 0, 0, 0])),
                                 ("no destination", lambda q: q["job"].update(destination_city="")), ("another result", lambda q: q.update(result="paid")),
                                 ("more than 30 days old", lambda q: q.update(at=time.time() - 31 * 86400))):
                q = copy.deepcopy(good)
                q["uuid"] = linked.new_id()
                change(q)
                check(linked._clean(q) is None, f"{what}: refused")
            old = dict(copy.deepcopy(good), at=time.time() - 20 * 86400, start=time.time() - 20 * 86400 - 600, uuid=linked.new_id())
            check(linked._clean(old) is not None, "a load of 20 days ago still counts")
            db.ex("DELETE FROM link_reports")
            linked._queue("send", jb["link_id"], dict(old, uuid=linked.new_id()), next_at=time.time() + 9e6)
            linked._queue("send", jb["link_id"], {"uuid": linked.new_id(), "kind": "medical"}, next_at=time.time() + 9e6)
            db.ex("UPDATE link_reports SET created_at=?", (time.time() - 10 * 86400,))
            linked.pump()
            check(waiting() == 1 and db.val("SELECT COUNT(*) FROM link_reports") == 1, "after 10 days a load still waits, other reports are given up")
            db.ex("UPDATE link_reports SET created_at=?", (time.time() - 31 * 86400,))
            linked.pump()
            check(waiting() == 0, "after 30 days the load is given up too")
            demo = service.JobTracker(me)
            demo.job_id, demo.remote, demo.demo = j1, False, True
            demo._share_load()
            check(waiting() == 0, "the simulator's loads are never sent")
            post("/login", {"username": "boss", "password": "secret12"})
            page = get("/settings?tab=compliance")
            check('name="jobs_link_accept"' in page and 'name="jobs_link_hold"' in page, "the settings are on the Settings page")
    finally:
        a.close()
        b.close()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(lic, ignore_errors=True)
    print("\n" + ("ALL PASSED" if not FAILS else f"FAILED: {', '.join(FAILS)}"))
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
