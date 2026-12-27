"""The Multi Drop Plugin (multidrop.py): its log, and loads with stops on the way. A throw-away company.

    python tests/multidrop_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import api, auth, db, job_finish, multidrop as md  # noqa: E402
from fmpro.telemetry import reader, service  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


PLAN = "multidrop: wal_mkt.salt_lake_city 4200 kg, pay 1850; Bob's Farm; Barn 3100 kg, pay 1400; done {}"


def main():
    folder = tempfile.mkdtemp(prefix="fmp-drop-")
    try:
        c, _post = bt.setup(bt.open_company(folder), "Drop Freight", "DF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        path = os.path.join(folder, "mdp.log")

        def write(*lines, t=None, day=False):
            t = time.localtime(t or time.time())
            with open(path, "ab") as f:
                if day:
                    f.write(time.strftime("\n===== %Y-%m-%d =====\n", t).encode())
                for s in lines:
                    f.write((time.strftime("%H:%M:%S.123 ", t) + s + "\r\n").encode())

        print("The log")
        lg = md.Log(path)
        check(lg.read() is None, "no log: nothing")
        now = time.time()
        write("version 1.1, author jon-ruda", "multidrop taken: Reno to Denver last, 2 stops", PLAN.format(0), t=now - 50, day=True)
        s = lg.read()
        check(s and [(x["name"], x["kg"], x["pay"]) for x in s["stops"]] == [("wal_mkt.salt_lake_city", 4200, 1850), ("Bob's Farm; Barn", 3100, 1400)] and s["done"] == 0, "a trip: its stops, weights and pay")
        check(abs(s["at"] - (now - 50)) < 2, "and when")
        write("stop wal_mkt.salt_lake_city done (12 m), cargo 42%, next Bob's Farm; Barn", t=now - 40)
        check(lg.read()["done"] == 1, "a stop done")
        with open(path, "ab") as f:
            f.write(time.strftime("%H:%M:%S.000 stop Bob's Farm; Barn do", time.localtime(now - 30)).encode())
        check(lg.read()["done"] == 1, "half a line isn't read yet")
        with open(path, "ab") as f:
            f.write(b"ne (3 m), cargo 0%, go to the final delivery\r\n")
        check(lg.read()["done"] == 2, "then it is")
        write(PLAN.format(1), t=now - 20)
        check(lg.read()["done"] == 1, "an older save loaded: one stop fewer")
        write("open cargo: cannot split 5", "stop somewhere else done (1 m), cargo 5%", "multidrop: done 3")
        check(lg.read() is None, "a trip without stops it knows is no trip")
        os.remove(path)
        write(PLAN.format(0), t=now - 10, day=True)
        check(lg.read()["done"] == 0, "a fresh log is read from its start")
        lg2 = md.Log(path)
        lg2.day, lg2.last = (2026, 12, 31), time.mktime((2026, 12, 31, 23, 59, 50, 0, 0, -1))
        lg2.line("00:00:05.000 " + PLAN.format(0))
        check(lg2.state["at"] == time.mktime((2027, 1, 1, 0, 0, 5, 0, 0, -1)), "past midnight, and New Year")

        db.set_setting("require_manual_approval", "0")
        print("A trip")
        ft = [0]
        base = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.kw.w900", "truck_brand": "Kenworth", "truck_name": "W900",
                "license_plate": "DROP1", "truck_wheel_count": 6, "fuel_capacity": 900.0, "fuel": 700.0, "odometer": 5000.0, "x": 100.0, "z": 200.0}

        class Clock:
            t = time.time()

            def time(self):
                return self.t
        clock = Clock()
        real, service.time = service.time, clock
        md_time, md.time = md.time, type("T", (), {"time": staticmethod(lambda: clock.t)})

        def feed(tr, vals, trip=None):
            ft[0] += 1
            f = reader.parse(reader.pack(dict(vals, render_time=ft[0], simulated_time=ft[0])))
            f["multidrop"] = trip
            tr.feed(f)

        def trip(done, age=1.0, stops=((4200, 1850), (3100, 1400))):
            return {"stops": [{"name": f"wal_mkt.city_{i}", "kg": k, "pay": p} for i, (k, p) in enumerate(stops)], "done": done, "age": age}

        def load(start, **k):
            return dict(base, **{**dict(on_job=True, cargo_loaded=True, cargo="Fruits", cargo_id="fruits", cargo_mass=12000.0, source_city="Reno",
                                       destination_city="Denver", job_income=5000, planned_distance_km=60, job_starting_time=start, game_time_abs=start), **k})

        def drive(tr, vals, tr_=None, n=90, km=0.0):
            for i in range(n):
                clock.t += 1
                feed(tr, dict(vals, speed=20.0, odometer=vals["odometer"] + km + i * .5, x=100.0 - i * 20), tr_() if tr_ else None)
        last = lambda: db.one("SELECT * FROM jobs ORDER BY id DESC LIMIT 1")  # noqa: E731
        drops = lambda j: [e["amount"] for e in db.q("SELECT amount FROM job_events WHERE job_id=? AND kind='drop' ORDER BY id", (j,))]  # noqa: E731
        booked = lambda j: round(db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND account='company' AND category NOT IN ('driver pay','fuel','reputation bonus','reputation penalty')", (j,), 0), 2)  # noqa: E731
        tr = service.JobTracker(boss)
        feed(tr, base)
        v = load(30000)
        drive(tr, v, lambda: trip(0))
        j = last()
        check(j["status"] == "in_progress" and not drops(j["id"]), "on the way, nothing done yet")
        drive(tr, v, lambda: trip(1), n=5, km=45)
        check(drops(j["id"]) == [1850], "the first stop, recorded once")
        drive(tr, v, lambda: trip(2), n=5, km=48)
        drive(tr, v, lambda: trip(1), n=5, km=48)
        check(drops(j["id"]) == [1850], "an older save: its second stop isn't done any more")
        drive(tr, v, lambda: trip(2), n=5, km=50)
        check(drops(j["id"]) == [1850, 1400], "and done again")
        # the app restarts while the cargo is a different one than at the start
        tr = service.JobTracker(boss)
        v2 = dict(v, cargo="Cheese", cargo_id="cheese", cargo_mass=4700.0, job_income=1750)
        drive(tr, v2, lambda: trip(2), n=3, km=55)
        check(last()["id"] == j["id"] and tr.job_id == j["id"], "restarted, with other cargo left: still the same load")
        clock.t += 1
        done = dict(v2, on_job=False, job_delivered=True, job_delivered_revenue=1750, job_delivered_earned_xp=90, job_delivered_distance_km=62.0, job_finished_time=30300, odometer=5062.0)
        feed(tr, done, trip(2))
        j = last()
        check(j["status"] == "delivered" and j["revenue"] == 5000, f"delivered: the stops' pay is in it ({j['status']}, {j['revenue']}, {j['flags']})")
        check(not j["deduction"] and booked(j["id"]) == 5000, f"nothing lost to damage, 5,000 in the books ({booked(j['id'])})")
        t = c.get(f"/jobs/{j['id']}").get_data(as_text=True)
        check("Stop 1 of 3: City 0, 4.2 t unloaded, paid $1,850" in t and "Last stop delivered" in t, "the stops are on the load's page")

        print("Other loads")
        old = clock.t
        v = load(31000, cargo="Steel", cargo_id="steel")
        for _ in range(3):                                   # minutes later
            clock.t += 100
            feed(tr, dict(done, fuel=600.0), trip(2, clock.t - old))
        drive(tr, v, lambda: trip(2, clock.t - old))
        clock.t += 1
        feed(tr, dict(v, on_job=False, job_delivered=True, job_delivered_revenue=5000, job_delivered_earned_xp=1, job_delivered_distance_km=61.0, job_finished_time=31300), trip(2, clock.t - old))
        j = last()
        check(j["cargo"] == "Steel" and j["revenue"] == 5000 and not drops(j["id"]), "an ordinary load after it doesn't get the last trip's stops")
        v = load(32000, cargo="Milk", cargo_id="milk", job_income=1000)
        clock.t += 300
        drive(tr, v, lambda: trip(2), n=90)
        clock.t += 1
        feed(tr, dict(v, on_job=False, job_delivered=True, job_delivered_revenue=1000, job_delivered_earned_xp=1, job_delivered_distance_km=61.0, job_finished_time=32300), trip(2))
        j = last()
        check(j["status"] == "delivered" and j["revenue"] == 4250 and "revenue" not in (j["flags"] or "") and booked(j["id"]) == 4250, f"the offer only had the last stop: not held as too much ({j['status']} {j['flags']} {booked(j['id'])})")
        v = load(33000, cargo="Logs", cargo_id="logs")
        clock.t += 300
        drive(tr, v, lambda: trip(1), n=10)
        jid = tr.job_id
        feed(tr, dict(v, on_job=False, job_cancelled=True, job_cancelled_penalty=300, job_finished_time=33100), trip(1))
        check(last()["status"] == "cancelled" and booked(jid) == 1550, f"cancelled after a stop: that stop's pay stays, less the penalty ({booked(jid)})")
        v = load(34000, cargo="Paper", cargo_id="paper")
        clock.t += 300
        drive(tr, v, lambda: trip(2), n=10)
        jid = tr.job_id
        check(job_finish.deliver(jid, None, False, 1750, 61, True, auto=True) == "paid" and db.val("SELECT revenue FROM jobs WHERE id=?", (jid,)) == 5000, "found delivered in the save: the stops are added there too")

        print("A remote driver")
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        raw = {"values": dict(base), "multidrop": trip(1)}
        check(api.clean_agent_frame(raw)["multidrop"] == trip(1), "the trip comes along with the live data")
        bad = [None, 5, {"stops": "x"}, {"stops": [], "done": 0, "age": 1}, {"stops": [{"name": "a", "kg": 1}], "done": 0, "age": 1}, dict(trip(1), age=float("nan")), dict(trip(1), done="x"), dict(trip(1), age=-5)]
        check(all(md.clean(b) is None for b in bad), "broken ones are left out")
        big = md.clean({"stops": [{"name": "n" * 500, "kg": 10**12, "pay": 10**15}] * 50, "done": 99, "age": 1})
        check(len(big["stops"]) == 10 == big["done"] and len(big["stops"][0]["name"]) == 80 and big["stops"][0]["pay"] == 10**7, "and huge ones cut down")
        tr = service.JobTracker(mia)
        feed(tr, base)
        v = load(35000, cargo="Toys", cargo_id="toys", job_income=1000)
        rem = lambda t_: api.clean_agent_frame({"values": reader.parse(reader.pack(dict(v, render_time=1)))["values"], "multidrop": t_})  # noqa: E731
        f = rem(trip(1, stops=((100, 900000),)))
        f["source"] = "agent"
        tr.feed(f)
        clock.t += 200
        f = rem(trip(1, stops=((100, 900000),)))
        f["values"].update(on_job=False, job_delivered=True, job_delivered_revenue=1000, job_finished_time=35300, job_delivered_distance_km=61.0)
        f["source"] = "agent"
        tr.feed(f)
        j = last()
        check(j["status"] == "pending_review" and "revenue" in j["flags"], "a remote driver's far too big stop is held for a manager")
        service.time, md.time = real, md_time

        print("Finding the game")
        check(md.current("nope") is None and md._exe("nope") is None, "no game running: nothing")
        frame = {"values": {"game": "ats"}}
        md._logs["ats"] = md.Log(path)
        md.attach(frame)
        check(frame.get("multidrop", {}).get("done") == 0 and len(frame["multidrop"]["stops"]) == 2, "the log goes along with this PC's own live data")
        names = [k for k in md.EXES if md._exe(k)]
        md.EXES["py"] = os.path.basename(sys.executable).lower()
        check(os.path.isfile(md._exe("py") or ""), f"a running program's folder is found (games running now: {names or 'none'})")
    finally:
        try:
            db.conn().close()
        except Exception:  # noqa: BLE001, S110
            pass
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
