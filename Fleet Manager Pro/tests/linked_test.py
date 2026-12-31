"""What a driver does once for every company (linked.py), with three real copies running: the driver's own company here, and
two companies they joined with a code, each in its own process, talking through a throw-away licence server.

    python tests/linked_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["FMP_RELAY_NO_AGENT"] = "1"
MARK = "@@"

from buyout_test import client, open_company, setup  # noqa: E402
from fmpro import auth, cdl, compliance, db, linked, relay  # noqa: E402
from fmpro.telemetry.service import HUB  # noqa: E402

FAILS = []
ITEMS = {k: {"state": "ok", "note": ""} for k, _l, _h in compliance.DVIR_ITEMS}


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def truck(owner):
    return db.insert("trucks", brand="Volvo", model="VNL", plate="ABC-1", game_truck_id="vehicle.volvo.vnl", status="active",
                     game="ats", assigned_user_id=owner, created_at=time.time())


def company(folder, name):
    """A company in its own process: runs what the test asks, one line of Python at a time."""
    app = open_company(folder)
    with app.app_context():
        c, post = setup(app, name, name[:3].upper())
        dan = auth.create_user("dan", "Dan Driver", "drive1234")
        tid = truck(dan)
        db.set_setting("relay_on", "1")
        from flask import g

        def web(url, data=None):
            g.pop("user", None)
            return post(url, data)
        def page(url):
            g.pop("user", None)
            return c.get(url).get_data(as_text=True)
        web("/login", {"username": "boss", "password": "secret12"})
        env = dict(globals(), dan=dan, tid=tid, web=web, page=page, app=app, relay=relay)
        relay.start_host(app)
        print(MARK + "ready", flush=True)
        for line in sys.stdin:
            try:
                out = {"r": eval(json.loads(line), env)}  # nosec B307  # the test's own lines
            except Exception as e:  # noqa: BLE001
                out = {"error": repr(e)}
            print(MARK + json.dumps(out, default=str), flush=True)
    os._exit(0)


class Copy:
    def __init__(self, name):
        self.dir = tempfile.mkdtemp(prefix="fmp-linked-")
        self.p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "company", self.dir, name], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self._read()

    def _read(self):
        for line in self.p.stdout:
            if line.startswith(MARK):
                return line[len(MARK):].strip()
        raise RuntimeError("the company's copy stopped")

    def do(self, code):
        self.p.stdin.write(json.dumps(code) + "\n")
        self.p.stdin.flush()
        d = json.loads(self._read())
        if "error" in d:
            raise RuntimeError(f"{code}: {d['error']}")
        return d["r"]

    def close(self):
        self.p.kill()
        self.p.wait(10)
        shutil.rmtree(self.dir, ignore_errors=True)


def main():
    from e2e_test import start_licence_server
    srv, lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC = 1000                # hours of driving in one minute: the limit is relay_test's
    tmp = tempfile.mkdtemp(prefix="fmp-linked-own-")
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
                return c.get(url).get_data(as_text=True)
            post("/login", {"username": "boss", "password": "secret12"})
            me = db.val("SELECT id FROM users WHERE username='boss'")
            tid = truck(me)
            for x in (a, b):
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
            check(len(relay.load()["joined"]) == 2, "the driver's PC joined both companies")
            form = dict({f"item_{k}": "ok" for k in ITEMS}, kind="pre", truck_id=str(tid), signed="1", game="ats")
            count = "db.val('SELECT COUNT(*) FROM %s')"

            print("Pre-trip in the driver's own company")
            HUB.live[me] = {"frame": {"values": {"game": "ats", "game_time_abs": 5000, "truck_id": "vehicle.volvo.vnl",
                                                 "license_plate": "ABC-1", "odometer": 1.0}}, "t": time.time(), "source": "local"}
            r = post("/compliance/dvir", form)
            page = get("/compliance?tab=dvir")
            check(r.status_code == 302 and "on its way to Alpha Freight, Bravo Lines" in page, "saving it says which companies get it")
            check('id="linked-to"' in page and "(on its way)" in page, "the page lists the companies it goes to")
            linked.pump()
            check(not db.val("SELECT 1 FROM link_reports WHERE payload LIKE '%\"kind\": \"dvir\"%'"), "both companies take it")
            row = "db.one('SELECT kind, status, game_min, truck_id, link_from FROM dvirs ORDER BY id DESC LIMIT 1')"
            for x, n in ((a, "Alpha"), (b, "Bravo")):
                d = x.do(row)
                check(d == {"kind": "pre", "status": "ok", "game_min": 5000, "truck_id": x.do("tid"), "link_from": "Dans Own"},
                      f"{n} has it, for its own truck and with the game time it was done {d}")
                check(x.do("compliance.has_pretrip(dan, tid, 'ats')"), f"so {n}'s check for a pre-trip passes")
            ja, jb = relay.load()["joined"]
            check(ja["token"] and jb["token"], "a token that wasn't there yet is fetched on the way")
            again, kinds = db.q("SELECT payload FROM link_reports WHERE side='send'"), linked.pump()     # the first hello between companies goes now
            again = [r for r in again if '"kind": "dvir"' in r["payload"]]
            check(not again and a.do(count % "dvirs") == 1, f"it is sent once {kinds} {[r['payload'][:160] for r in again]}")
            check("(on its way)" not in get("/compliance?tab=dvir"), "nothing waits any more")
            check(a.do("'Done in Dans Own' in page('/compliance?tab=dvir')"), "its page says where it was done")

            print("Done in a joined company, with a defect")
            bad = json.dumps(dict(ITEMS, brakes={"state": "defect", "note": "Air leak"}))
            a.do("(lambda i, u: (compliance.save_dvir(dan, 'post', 'ats', i, tid, 6000, link=(u, None)), "
                 f"linked.share(dan, 'dvir', u, tid, 'ats', 6000, trip='post', items=i)))(json.loads({bad!r}), linked.new_id()) and 1")
            relay.call(ja, "GET", "/relay/hello")          # any answer from there says something is waiting: the window looks
            import urllib.request
            urllib.request.urlopen(f"http://127.0.0.1:{ja['port']}/login", timeout=30).read()
            check(ja["link_id"] in linked._fetch, "the company's window tells this PC a report is waiting")
            linked.pump()
            linked.pump(time.time() + 1)
            mine = db.one("SELECT kind, status, defects, link_from FROM dvirs ORDER BY id DESC LIMIT 1")
            check(mine == {"kind": "post", "status": "defects", "defects": "Service & parking brakes: Air leak", "link_from": "Alpha Freight"},
                  f"it is saved in the driver's own company {mine}")
            d = b.do("db.one('SELECT kind, status, link_from FROM dvirs ORDER BY id DESC LIMIT 1')")
            check(d == {"kind": "post", "status": "defects", "link_from": "Alpha Freight"}, f"and passed on to the other company {d}")
            check(db.val("SELECT status FROM trucks WHERE id=?", (tid,)) == "maintenance" and
                  b.do("db.val('SELECT status FROM trucks WHERE id=?', (tid,))") == "maintenance", "the truck is on hold in each of them")
            check(a.do(count % "dvirs") == 2 and a.do(count % "link_reports") == 0, "it doesn't come back to the company it was done in")
            for do in (lambda s: eval(s, dict(globals(), tid=tid)), a.do, b.do):
                do("(db.update('trucks', tid, status='active'), db.ex(\"UPDATE dvirs SET status='repaired'\")) and 1")

            print("Roadside inspection")
            for x in (a, b):
                x.do("[db.set_setting(k, v) for k, v in (('oos_fine', '900'), ('licence_enabled', '1'))] and 1")
                x.do("db.insert('jobs', user_id=dan, truck_id=tid, game='ats', source='telemetry', status='in_progress', cargo='Hay', "
                     "source_city='A', destination_city='Denver', game_time_start=6900, started_at=time.time())")
                x.do("(setattr(HUB.tracker(dan), 'job_id', 1), setattr(HUB.tracker(dan), 'inspect_at', 0.5)) and 1")
            db.set_setting("oos_fine", "1500")
            jid = db.insert("jobs", user_id=me, truck_id=tid, game="ats", source="telemetry", status="in_progress", cargo="Hay",
                            source_city="A", destination_city="Denver", game_time_start=6900, started_at=time.time())
            v = {"game": "ats", "game_time_abs": 7000, "air_pressure_warning": True, "destination_city": "Denver", "job_starting_time": 6900,
                 "on_job": True}
            compliance.save_dvir(me, "pre", "ats", ITEMS, tid, 6950)
            compliance.inspect(me, v, jid, tid, level=2)
            check(linked.pump() == 2, "one stop goes to both companies")
            for x, n in ((a, "Alpha"), (b, "Bravo")):
                d = x.do("db.one('SELECT level, result, fine, job_id, link_from FROM inspections')")
                check(d == {"level": 2, "result": "oos", "fine": 900.0, "job_id": 1, "link_from": "Dans Own"},
                      f"{n} has the result and fines it at its own price {d}")
                check(x.do("db.val(\"SELECT SUM(amount) FROM ledger WHERE category='inspection fine'\")") == -900, f"{n} charged it")
                check(x.do("HUB.tracker(dan).inspect_at") is None, f"{n}'s own inspector lets this load through")
            check(db.val("SELECT SUM(amount) FROM ledger WHERE category='inspection fine'") == -1500, "the driver's own company charged its own price")
            compliance.inspect(me, v, jid, tid, level=3)
            linked.pump()
            check(a.do(count % "inspections") == 1, "a load that already had its stop isn't fined again")

            print("The Owner's setting")
            a.do("db.set_setting('inspect_link_accept', '0')")
            n = a.do(count % "dvirs")
            post("/compliance/dvir", form)
            linked.pump()
            check(a.do(count % "dvirs") == n and b.do(count % "dvirs") > 2, "off: that company keeps to its own reports, the other still gets them")
            a.do("db.set_setting('inspect_link_accept', '1')")

            print("Arriving after the fine")
            a.do("db.insert('jobs', user_id=dan, truck_id=tid, game='ats', source='telemetry', status='in_progress', cargo='Oats', "
                 "source_city='A', destination_city='Reno', game_time_start=20000, started_at=time.time())")
            money = a.do("db.val('SELECT ROUND(SUM(amount),2) FROM ledger')")
            pts = a.do("(cdl.issue(dan, 'test') if hasattr(cdl, 'issue') else 0, cdl.info(dan, time.time())['left'])[1]")
            a.do("compliance.record_violation(dan, 'DVIR-PRE', 'job2', 20000, 'none', fine=250, job_id=2)")
            check(a.do("cdl.info(dan, time.time())['left']") < pts and a.do("db.val('SELECT fines FROM jobs WHERE id=2')") == 250, "fined, with points")
            HUB.live[me]["frame"]["values"]["game_time_abs"] = 19990
            post("/compliance/dvir", form)
            linked.pump()
            check(a.do("db.val('SELECT ROUND(SUM(amount),2) FROM ledger')") == money, "the money is given back")
            check(a.do("cdl.info(dan, time.time())['left']") == pts, "the points too")
            check(a.do("db.val('SELECT fines FROM jobs WHERE id=2')") == 0 and a.do("db.val(\"SELECT COUNT(*) FROM hos_violations WHERE rule='DVIR-PRE'\")") == 0,
                  "and the violation is off the load and the record")
            a.do("db.insert('jobs', user_id=dan, truck_id=tid, game='ats', source='telemetry', status='in_progress', cargo='Rye', "
                 "source_city='A', destination_city='Boise', game_time_start=30000, started_at=time.time()-7200)")
            a.do("compliance.record_violation(dan, 'DVIR-PRE', 'job3', 30000, 'none', fine=250, job_id=3)")
            HUB.live[me]["frame"]["values"]["game_time_abs"] = 30500
            post("/compliance/dvir", form)
            linked.pump()
            check(a.do("db.val('SELECT fines FROM jobs WHERE id=3')") == 250, "a pre-trip done long after the load started doesn't undo the fine")

            print("Hours of Service")
            now = time.time()
            for x in (a, b):
                x.do("db.ex('DELETE FROM hos_logs') and None")
            db.ex("DELETE FROM hos_logs")
            for do in (a.do, b.do, lambda q: eval(q, dict(globals(), dan=me))):
                do("db.insert('hos_logs', user_id=dan, status='driving', start_min=40000, end_min=40400, game='ats', created_at=1.0)")
                do("setattr(HUB.tracker(dan).hos, 'status', None)")
            live = HUB.live[me]["frame"]["values"]
            live.update(game_time_abs=40400, speed=0)
            HUB.live[me]["t"] = time.time()
            post("/compliance/simulate", {"kind": "sleeper", "game": "ats", "save": "0"})
            linked.pump()
            sim = "db.one('SELECT status, start_min, end_min, sim_rest, link_from FROM hos_logs WHERE sim_rest>0')"
            for x, n in ((a, "Alpha"), (b, "Bravo")):
                check(x.do(sim) == {"status": "sleeper", "start_min": 40400, "end_min": 41000, "sim_rest": 600, "link_from": "Dans Own"}, f"a simulated rest is in {n}'s logbook too")
                check(x.do("compliance.clocks(dan, 41001, 'ats')['drive']['used']") == 0, f"and {n}'s driving clock starts again")
            # the driver goes on; Bravo's PC is off and misses it, Alpha sees it all
            for do in (a.do, lambda q: eval(q, dict(globals(), dan=me))):
                do("db.insert('hos_logs', user_id=dan, status='driving', start_min=41010, end_min=41200, game='ats', created_at=1.0)")
                do("db.insert('hos_logs', user_id=dan, status='on', start_min=41200, end_min=41230, game='ats', created_at=1.0)")
            n = a.do(count % "hos_logs")
            linked.pump(time.time() + 200)
            d = b.do("db.q('SELECT status, start_min, end_min, link_from FROM hos_logs WHERE start_min>41000')")
            check(d == [{"status": "driving", "start_min": 41010, "end_min": 41200, "link_from": "Dans Own"}], f"driving a company missed is filled in {d}")
            check(a.do(count % "hos_logs") == n, "a company that saw it gets no doubles")
            linked.pump(time.time() + 400)
            check(b.do(count % "hos_logs") == 3, "and it is filled in once")
            HUB.live[me]["t"] = time.time()
            live["game_time_abs"] = 40700
            post("/compliance/status", {"status": "off", "game": "ats"})
            linked.pump()
            check(a.do("db.val('SELECT status FROM hos_logs ORDER BY start_min DESC, id DESC LIMIT 1')") == "off", "a duty change goes there too")
            uid2 = "0" * 32
            b.do(f"compliance.add_rest(dan, 'ats', 'off', 40500, 30, 30, {uid2!r}, 'Late')")
            d = b.do("db.q('SELECT status, start_min, end_min FROM hos_logs WHERE start_min>41000 AND status=? ORDER BY start_min', ('driving',))")
            check(d == [{"status": "driving", "start_min": 41010, "end_min": 41100}, {"status": "driving", "start_min": 41130, "end_min": 41230}],
                  f"news of a rest that comes late goes in at its own time {d}")
            check(b.do("compliance.to_log(dan, 'ats', 40600)") == 41230 and b.do("compliance.to_log(dan, 'ats', 40400, True)") == 40400,
                  "and game minutes still land in the right place")

            print("One licence")
            for do in (a.do, b.do):
                do("[db.ex(q) for q in ('DELETE FROM licence_points', 'DELETE FROM licences')] and 1")
                do("db.set_setting('licence_enabled', '1')")
            db.set_setting("licence_enabled", "1")
            db.ex("DELETE FROM licence_points")
            db.ex("DELETE FROM licences")
            left = "cdl.info(dan)['left']"
            mine = lambda: cdl.info(me)["left"]  # noqa: E731
            a.do("cdl.issue(dan, 'Passed the drivers test (90/100)')")

            def settle(link=None):
                for e in ([link] if link else [ja, jb]):
                    linked.poke(e["link_id"])
                linked.pump(time.time() + 20)
                linked.pump(time.time() + 40)
            settle()
            check(b.do(left) == 12 and mine() == 12, "a licence earned in one company is good in all of them")
            for x in (a, b):
                x.do("cdl.offence(dan, 'accident', 'truck damage +2.0%', None, 'ats')")
            cdl.offence(me, "accident", "truck damage +2.0%", None, "ats")
            settle()
            settle()
            check([a.do(left), b.do(left), mine()] == [10, 10, 10], f"one accident all three saw: 2 points, once {[a.do(left), b.do(left), mine()]}")
            check(all(x.do("db.val(\"SELECT COUNT(*) FROM ledger WHERE category='traffic ticket'\")") >= 1 for x in (a, b)), "each company still wrote its own ticket")
            check(a.do(count % "licence_points") == 1, "and the record shows it once")
            a.do("cdl.offence(dan, 'red_signal', '', None, 'ats')")
            settle()
            check([a.do(left), b.do(left), mine()] == [7, 7, 7], "an offence only one saw counts everywhere")
            check(b.do("cdl.offence(dan, 'red_signal', '', None, 'ats')") == 0 and b.do(left) == 7, "booked there a moment later: no second points")
            check("from Alpha Freight" in get("/cdl") and 'id="linked-to"' in get("/cdl"), "the page says where it came from")
            db.insert("ledger", account="driver", user_id=me, category="x", amount=1e6, created_at=time.time())
            paid = cdl.pay_fine(me)
            check(paid[0], f"points paid off {paid}")
            settle()
            check([a.do(left), b.do(left), mine()] == [12, 12, 12], "are off in every company")
            b.do("cdl.suspend(dan, 'x')")
            settle()
            check(a.do("cdl.info(dan)['status']") == "suspended" and cdl.info(me)["status"] == "suspended", "a suspension holds everywhere")
            cdl.issue(me, "Issued by me", share=False)
            linked.pump()
            check(a.do("cdl.info(dan)['status']") == "suspended", "a licence you give yourself in your own company stays there")
            b.do("cdl.issue(dan, 'Issued by Boss')")
            settle()
            check(a.do("cdl.info(dan)['status']") == "valid" and a.do(left) == 12, "a manager's new licence counts everywhere")
            for x in (a, b):
                x.do("cdl._TESTING.clear()")
            cdl._share(me, "test", on=1)
            linked.pump()
            check(a.do("cdl._TESTING[dan] > time.time()"), "a drivers test elsewhere: accidents in it cost nothing here")

            print("Medical card")
            from fmpro import drivers, medcard
            for do in (a.do, b.do, lambda q: eval(q, globals())):
                do("[db.set_setting(k, v) for k, v in (('medcard_on', '1'), ('medcard_company', '1'), ('medcard_cost', '100'))] and 1")
            days = medcard.book(me) and drivers.get_medicals(me)[0]["days"]
            linked.pump()
            for x, n in ((a, "Alpha"), (b, "Bravo")):
                x.do("globals().update(medcard=__import__('fmpro.medcard', fromlist=['x']))")
                got = x.do("__import__('fmpro.medcard', fromlist=['x']).info(dan)")
                check(got["valid"] and abs(got["ends"] - days) <= 1 and x.do("db.val(\"SELECT COUNT(*) FROM ledger WHERE category='medical exam'\")") == 0,
                      f"an exam paid once is good in {n}, at no cost there")

            print("Certifications, training, night school")
            a.do("__import__('fmpro.drivers', fromlist=['x']).add_cert(dan, 'HazMat', 1.7e9, 1.9e9, 'n', share=True)")
            a.do("__import__('fmpro.drivers', fromlist=['x']).add_training(dan, 'Winter driving', 1.7e9, 91.5, '', share=True)")
            a.do("db.insert('ledger', account='company', category='x', amount=9999999, created_at=1.0)")
            check(a.do("__import__('fmpro.training', fromlist=['x']).enroll(dan, 'hazmat')")[0], "a course paid for in one company")
            drivers.add_cert(me, "Tanker", 1.7e9, None)
            nid = db.insert("night_courses", user_id=me, course="diesel", price=1, seed="x", status="passed", started_at=1.0, ends_at=2.0, closed_at=time.time() - 5)
            linked.share_record(me, "night_courses", nid)
            settle()
            check(b.do("db.q('SELECT kind, link_from FROM certifications')") == [{"kind": "HazMat", "link_from": "Alpha Freight"}],
                  "a manager's certification goes to the others; one you gave yourself doesn't")
            check(b.do("db.one('SELECT course, score FROM training_records')") == {"course": "Winter driving", "score": 91.5}, "training records too")
            check(b.do("__import__('fmpro.training', fromlist=['x']).has(dan, 'hazmat')") and b.do("db.val(\"SELECT COUNT(*) FROM ledger WHERE category='training'\")") == 0,
                  "the hazmat course is good there, at no cost")
            check(a.do("__import__('fmpro.nightschool', fromlist=['x']).has(dan, 'diesel')"), "a night school course passed counts there")
            a.do("__import__('fmpro.drivers', fromlist=['x']).delete_record('cert', 1, dan, share=True)")
            settle()
            check(b.do(count % "certifications") == 0, "taken away where it was given: gone everywhere")

            print("XP")
            for do in (a.do, b.do, lambda q: eval(q, dict(globals(), dan=me))):
                do("db.ex('UPDATE users SET xp=1000 WHERE id=?', (dan,)) and None")
                do("db.ex('DELETE FROM link_xp') and None")
            xp = "db.val('SELECT xp FROM users WHERE id=?', (dan,))"
            job = "dict(game='ats', game_time_start=777, source_city='A', destination_city='B', flags='')"
            eco = "__import__('fmpro.economy', fromlist=['x'])"
            a.do(f"{eco}.add_xp(dan, 120, 'job', key={eco}.load_key({job}))")
            b.do(f"{eco}.add_xp(dan, 100, 'job', key={eco}.load_key({job}))")
            settle()
            settle()
            got = [a.do(xp), b.do(xp), db.val("SELECT xp FROM users WHERE id=?", (me,))]
            check(got == [1120] * 3, f"a load two companies counted earns XP once, the higher of the two {got}")
            a.do(f"{eco}.add_xp(dan, 50, 'prize')")
            settle()
            check(b.do(xp) == 1170, "a company's prize counts in all of them")
            from fmpro import economy
            economy.add_xp(me, 500, "Driver of the Month")
            linked.pump()
            check(b.do(xp) == 1170, "a prize won in your own one-driver company stays there")
            db.ex("UPDATE users SET xp=1170 WHERE id=?", (me,))

            print("First contact")
            c3 = Copy("Charlie Cargo")
            c3.do("db.set_setting('licence_enabled', '1')")
            a.do("cdl.offence(dan, 'red_signal', '', None, 'ats')")
            settle(ja)
            code = c3.do("__import__('re').search('code=([A-Z0-9-]+)', web('/relay/invite/%d' % dan).headers['Location']).group(1)")
            for _ in range(60):
                try:
                    relay.join(code)
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.5)
            for _ in range(40):
                if c3.do("len(relay.links_for(dan))"):
                    break
                time.sleep(0.25)
            for i in range(4):
                linked.pump(time.time() + 300 * (i + 1))
            check(c3.do(left) == 9 and c3.do("cdl.info(dan)['status']") == "valid", f"a company joined later takes over the licence and its points {c3.do(left)}")
            check(c3.do("__import__('fmpro.medcard', fromlist=['x']).card(dan)['days']") >= days - 1, "and the medical card")
            check(c3.do(xp) == 1170 and c3.do("__import__('fmpro.training', fromlist=['x']).has(dan, 'hazmat')"), f"and the XP and courses {c3.do(xp)}")
            check(c3.do("compliance.log_offset(dan, 'ats')") == 600 and c3.do("db.val(\"SELECT COUNT(*) FROM hos_logs WHERE status='driving'\")") == 2, "and the logbook, rests included")
            relay.leave(relay.load()["joined"][-1]["link_id"])
            c3.close()

            print("Offline, and nothing forged")
            n = b.do(count % "dvirs")
            b.do("relay.stop_host()")
            srv.relay.ONLINE_SECS = 0
            post("/compliance/dvir", form)
            linked.pump()
            check("(waiting: its PC is offline)" in get("/compliance?tab=dvir"), "a company that is off: the page says it waits")
            b.do("relay.start_host(app)")
            srv.relay.ONLINE_SECS = 90
            time.sleep(1.5)
            for i in range(20):
                linked.pump(time.time() + 20)
                if b.do(count % "dvirs") > n:
                    break
                time.sleep(0.5)
            check(b.do(count % "dvirs") == n + 1, "it arrives when that PC is back")
            good = {"v": 1, "kind": "dvir", "uuid": linked.new_id(), "at": time.time(), "game": "ats", "abs": 100, "trip": "pre", "items": ITEMS, "truck": {}}
            n = a.do(count % "dvirs")
            hdr = [("Content-Type", "application/json")]
            check(relay.call(ja, "POST", "/relay/linked", hdr, json.dumps(good).encode())["s"] == 401, "without the driver's token it's refused")
            for what, p in (("missing items", dict(good, items={})), ("a week old", dict(good, at=time.time() - 8 * 86400)),
                            ("nonsense", {"kind": "dvir"}), ("not a number", dict(good, abs="x")),
                            ("a huge fine", dict(good, kind="roadside", level=1, findings=[{"code": "X", "severity": "oos", "fine": 1e9}]))):
                check(relay.call(ja, "POST", "/relay/linked", hdr + [("X-Agent-Token", ja["token"])], json.dumps(p).encode())["s"] == 400, f"refused: {what}")
            check(a.do(count % "dvirs") == n and c.post("/relay/linked", json=good).status_code == 404, "nothing was saved, and it isn't answered outside a link")

            print("Work orders on a truck they both have")
            from fmpro import maint_plans, maint_schedule

            def sync():
                for _ in range(2):
                    linked._fetch.clear()                # Bravo was off just now: don't wait out its next try
                    for j in relay.load()["joined"]:
                        linked.poke(j["link_id"])
                    linked.pump(time.time() + 1)
            sync()
            for do in (lambda s: eval(s, dict(globals(), tid=tid)), a.do, b.do):
                do("(db.update('trucks', tid, status='active', odometer=50000, last_service_odo=1000), db.set_setting('maint_price_service', '700')) and 1")
            last = "db.one(\"SELECT status, kind, job_type, actual_cost, link_from, link_done FROM work_orders ORDER BY id DESC LIMIT 1\")"
            paid = "db.val(\"SELECT COALESCE(SUM(amount),0) FROM ledger WHERE category='maintenance'\")"
            sched, orders = "__import__('fmpro.maint_schedule', fromlist=['x'])", count % "work_orders"
            was = [db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE category='maintenance'"), a.do(paid), b.do(paid)]
            wid = maint_schedule.create_work_order(tid, "Oil and filters", due_odometer=52000, notes="Left side", job_type="service")
            sync()
            for x in (a, b):
                d = x.do(last)
                check((d["status"], d["kind"], d["link_from"]) == ("open", "Oil and filters", "Dans Own"), f"a new one shows in the other company {d}")
            page = a.do("page('/maintenance/workorders')")
            check("From Dans Own" in page and "Left side" in page, "its page says whose it is")
            check(a.do("db.val(\"SELECT COUNT(*) FROM notifications WHERE text LIKE 'New work order from Dans Own%'\")") == 1, "and its Owner is told")
            a.do(f"{sched}.start_work_order(db.val('SELECT MAX(id) FROM work_orders'))")
            sync()
            check(db.val("SELECT status FROM work_orders WHERE id=?", (wid,)) == b.do(last)["status"] == "in_progress", "started in one, started in all")
            check(b.do("db.val('SELECT COUNT(*) FROM downtime_records WHERE COALESCE(ended_at,0)=0')") == 1, "its downtime counts there too")
            b.do(f"{sched}.complete_work_order(db.val('SELECT MAX(id) FROM work_orders'))")
            sync()
            d, e = db.one("SELECT status, actual_cost, link_done FROM work_orders WHERE id=?", (wid,)), a.do(last)
            check(d == {"status": "done", "actual_cost": 0, "link_done": "Bravo Lines"} and (e["status"], e["link_done"]) == ("done", "Bravo Lines"),
                  f"finished in one, finished in all {d} {e}")
            check([db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE category='maintenance'"), a.do(paid), b.do(paid)] == [was[0], was[1], was[2] - 700],
                  "only the company that finished it paid")
            check(db.val("SELECT last_service_odo FROM trucks WHERE id=?", (tid,)) == a.do("db.val('SELECT last_service_odo FROM trucks WHERE id=?', (tid,))") == 50000,
                  "the service countdown starts again in each")
            check(a.do("db.val('SELECT COUNT(*) FROM downtime_records WHERE COALESCE(ended_at,0)=0')") == 0 and
                  "Done and paid for in Bravo Lines" in get("/maintenance/workorders"), "downtime ends, and the page says who paid")
            check(maint_schedule.complete_work_order(wid) is None, "it can't be finished and paid a second time")
            n = a.do(orders)
            sync()
            check(a.do(orders) == n == b.do(orders) == 1, "nothing comes back twice")

            mine = maint_schedule.create_work_order(tid, "New tires", job_type="other")
            a.do(f"{sched}.create_work_order(tid, 'new TIRES', job_type='other')")
            sync()
            check(a.do(orders) == b.do(orders) == db.val("SELECT COUNT(*) FROM work_orders") == 2, "made in two companies at once, it's one work order")
            maint_schedule.cancel_work_order(mine)
            sync()
            check(a.do(last)["status"] == b.do(last)["status"] == "cancelled", "cancelled in one, cancelled in all")

            other = "db.insert('trucks', brand='Mack', model='Anthem', plate='ZZ-9', status='active', game='ats', created_at=time.time())"
            pid = db.insert("maint_plans", kind="Wash", job_type="other", interval_days=30, created_at=time.time())
            w = maint_schedule.create_work_order(tid, "Wash", plan_id=pid)
            sync()
            a.do(f"{sched}.complete_work_order(db.val('SELECT MAX(id) FROM work_orders'), 50)")
            sync()
            check(db.val("SELECT status FROM work_orders WHERE id=?", (w,)) == b.do(last)["status"] == "done", "a plan's work order is done when another company does it")
            t = db.one("SELECT * FROM trucks WHERE id=?", (tid,))
            check(maint_plans.last_done({"id": pid, "job_type": "other"}, "truck", t)["odo"] == 50000, "so the plan counts on from there")
            w = maint_schedule.create_work_order(tid, "Wash", plan_id=pid)
            sync()
            b.do(f"{sched}.cancel_work_order(db.val('SELECT MAX(id) FROM work_orders'))")
            sync()
            check(db.val("SELECT status FROM work_orders WHERE id=?", (w,)) == "open", "but it isn't cancelled by another company")
            theirs, mack = a.do(other), eval(other)  # nosec B307
            maint_schedule.create_work_order(mack, "Service", job_type="service")
            a.do(f"{sched}.create_work_order({theirs}, 'Repair', job_type='repair')")
            sync()
            check(a.do(orders) == 5 and db.val("SELECT COUNT(*) FROM work_orders") == 5, "a truck the driver doesn't use in that company is left alone")
            a.do("db.set_setting('work_link_accept', '0')")
            w3 = maint_schedule.create_work_order(tid, "Check lights")
            a.do(f"{sched}.create_work_order(tid, 'Horn')")
            sync()
            check(a.do(orders) == 6 and b.do(last)["kind"] == "Check lights" and not db.val("SELECT 1 FROM work_orders WHERE kind='Horn'"),
                  "turned off in a company's settings, nothing comes in or goes out")
            db.update("work_orders", w3, status="open")
            check(not linked._clean({"kind": "work"}) and "waiting" in str(linked.status(me)), "nonsense is refused, and inspections don't wait for work orders")
            check('name="work_link_accept"' in get("/settings?tab=compliance"), "its setting is with the others")
            check('name="inspect_link_accept"' in get("/settings?tab=compliance"), "the setting is on the Compliance page")
            relay.leave(jb["link_id"])
            post("/compliance/dvir", form)
            linked.pump()
            check(db.val("SELECT COUNT(*) FROM link_reports") == 0, "after leaving a company nothing is kept for it")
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
    if sys.argv[1:2] == ["company"]:
        company(*sys.argv[2:4])
    main()
