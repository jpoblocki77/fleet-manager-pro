"""Contracts and Cargo Market loads hauled by the crew (fmpro/crewloads.py)."""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, buyout_merge, crew, crewtrips as ct, db, economy, maint_schedule, savemoney, shop, terminals  # noqa: E402

FAILS = []
HOUR, DAY = 3600, 86400


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-crewloads-")
    try:
        from fmpro import cargomarket as cm, cargoroutes, contracts, crewloads as cl
        c, post = bt.setup(bt.open_company(folder), "Load Freight", "LF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        now = time.time()
        db.set_setting("crew_trouble", "0")                    # its own test: crewlife_test.py
        for k in ("crew_on", "terminals_on", "cargo_market_on"):
            db.set_setting(k, "1")
        economy.post("capital", 1e6, "test")
        assert terminals.open_terminal("ats", "Denver", "Denver Yard", 9, None, boss, any_city=True)[0]
        home = terminals.open_terminals("ats")[0]["id"]

        def driver(name, game="ats", free=now, **more):
            t = db.insert("trucks", brand="Volvo", model="VNL", plate=name, game=game, status="active", terminal_id=home, purchase_price=1, created_at=now)
            return db.insert("crew", name=name, skill=2, strength="", wage=700, truck_id=t, hired_at=now, paid_to=now, free_at=free, **more)

        def contract(a="Reno", b="Salt Lake City", **more):
            return db.insert("contracts", **dict(dict(title="Run", game="ats", source_city=a, destination_city=b, cargo="Lumber", bonus=1000, created_by=boss, created_at=now), **more))
        K = lambda i: db.one("SELECT * FROM contracts WHERE id=?", (i,))  # noqa: E731
        page = lambda p="/dispatch", who=c: who.get(p).get_data(as_text=True)  # noqa: E731
        world = ct.World()

        print("A contract")
        bo = driver("BO")
        k1 = contract()
        check(f"/dispatch/{k1}/crew" in page() and "Give to crew</button>" in page() and "Give to crew</button>" not in page(who=d), "a dispatcher can give an open contract to the crew, a driver can't")
        dpost(f"/dispatch/{k1}/crew", {"crew": f"crew:{bo}"})
        check(K(k1)["crew_id"] is None, "nor by posting it")
        post(f"/dispatch/{k1}/crew", {"crew": f"crew:{bo}"})
        t = ct.current(bo)
        check(t and t["contract_id"] == k1 and K(k1)["status"] == "assigned" and t["src"].startswith("Reno") and t["dst"].startswith("Salt Lake City"), "a free driver sets off with it at once")
        loaded = t["km"] - t["empty_km"]
        check(t["empty_km"] > 500 and abs(t["pay"] - round(loaded * ct.rate("ats"), -1)) < 1 and abs(t["fuel"] / t["km"] - ct.litres_km("ats") * db.setting_f("fuel_price", 1.25)) < .01, "empty to the pickup: that costs fuel but only the loaded km pay")
        check("arrives" in page() and f"Contract #{k1}" in page("/crew") and "Take back" not in page(), "Dispatch and Crew show it on the road")
        dash = page("/", d)
        check("Reno" not in dash, "it isn't on the members' list of open loads")
        post(f"/dispatch/{k1}/cancel", {})
        post(f"/dispatch/{k1}/complete", {})
        check(K(k1)["status"] == "assigned" and not contracts.assign(k1, mia, boss)[0] and not contracts.assign(k1, None, boss)[0] and not cl.give(k1, bo, boss)[0], "it can't be called off, finished or given away while it's on the road")
        crew.process(t["arrive_at"] + 1)
        crew.process(t["arrive_at"] + 2)
        check(K(k1)["status"] == "completed" and led("contract bonus") == 1000 and led("crew freight") == t["pay"], "delivered: the contract is done, freight and bonus paid once")
        row = db.one("SELECT * FROM crew WHERE id=?", (bo,))
        check(row["at_key"] and row["at_name"] == t["dst"], "and they're in that city now")

        print("Waiting its turn")
        k2, k3 = contract("Denver", "Reno"), contract("", "Denver", cargo="", bonus=0)
        check(contracts.assign(k2, f"crew:{bo}", boss)[0] and contracts.assign(k3, f"crew:{bo}", boss)[0] and not ct.current(bo) and page("/crew").count(f"contract #{k2}") == 1 and f"Then: contract #{k3}" in page("/crew"), "two more wait until they've rested")
        check("Take back" in page() and db.val("SELECT assigned_user_id FROM contracts WHERE id=?", (k2,)) is None, "they can be taken back")
        post(f"/dispatch/{k2}/crew", {"crew": ""})
        check(K(k2)["status"] == "open" and K(k2)["crew_id"] is None, "taken back: open to everyone")
        contracts.assign(k2, mia, boss)
        check(K(k2)["assigned_user_id"] == mia and contracts.assign(k2, f"crew:{bo}", boss)[0] and K(k2)["assigned_user_id"] is None, "moved to a member and back")
        contracts.assign(k2, mia, boss)
        check(K(k2)["assigned_user_id"] == mia and K(k2)["crew_id"] is None, "a member can take over a waiting one")
        dpost(f"/dispatch/{k3}/claim", {})
        check(K(k3)["crew_id"] == bo, "but not claim it")
        crew.process(row["free_at"] + 1)
        t = ct.current(bo)
        check(t["contract_id"] == k3 and t["src"] == row["at_name"] and t["empty_km"] == 0 and t["cargo"] == "Any cargo", "a contract from any city starts where they are")
        text = ct.stop(crew._driver(bo), t["started_at"] + HOUR)
        check(f"Contract #{k3}" in text and K(k3)["status"] == "open" and K(k3)["crew_id"] is None, "losing the truck opens it to everyone again")

        print("What they can't take")
        eu = driver("EU", "ets2")
        ok, text = cl.give(k3, eu, boss)
        check(not ok and "ETS2" in text, "a load in the other game")
        far = contract("Reno", "Salt Lake City", deadline_h=2)
        ok, text = contracts.assign(far, f"crew:{bo}", boss)
        check(not ok and "deadline" in text and K(far)["status"] == "open", "one they can't bring in time")
        odd = contract("Reno", "Nowhereville")
        check(not contracts.assign(odd, f"crew:{bo}", boss)[0] and not contracts.assign(contract("Reno", "Reno"), f"crew:{bo}", boss)[0], "a city the game doesn't have, or no way to go")
        check(not contracts.assign(odd, "crew:999", boss)[0] and c.post(f"/dispatch/{odd}/crew", data={"crew": "x"}).status_code in (400, 403), "a driver who isn't there")
        busy = driver("BUSY", free=now + 30 * DAY)
        k4 = contract()
        check(contracts.assign(k4, f"crew:{busy}", boss)[0], "a resting driver keeps it for later")
        crew.let_go(boss, busy)
        check(K(k4)["status"] == "open" and K(k4)["crew_id"] is None, "letting them go opens it again")
        db.set_setting("crew_on", "0")
        check(not contracts.assign(k4, f"crew:{bo}", boss)[0] and "Give to crew</button>" not in page(), "nothing while the crew is off")
        db.set_setting("crew_on", "1")

        print("A new contract, and the tracker")
        idle = driver("IDLE", free=now + 30 * DAY)
        post("/dispatch/new", {"game": "ats", "source_city": "Reno", "destination_city": "Denver", "cargo": "Tires", "bonus": "5", "assigned_user_id": f"crew:{idle}"})
        k5 = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
        check(k5["crew_id"] == idle and k5["status"] == "assigned", "posted straight to a crew driver")
        from fmpro.telemetry import reader, service

        def pick_up(n):
            """Mia starts the same load in the game; the contract the tracker links it to."""
            tr = service.JobTracker(mia)
            v = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.kw.w900", "truck_brand": "Kenworth", "truck_name": "W900", "license_plate": "MIA1", "truck_wheel_count": 6,
                 "fuel_capacity": 900.0, "fuel": 700.0, "odometer": 5.0, "x": 100.0, "z": 200.0, "game_time_abs": 5000}
            for i, more in enumerate(({}, dict(on_job=True, cargo="Tires", cargo_id="tyres", cargo_mass=9000, source_city="Reno", source_city_id="reno", destination_city="Denver", destination_city_id="denver",
                                              job_income=4000, planned_distance_km=100, job_market="freight_market", cargo_loaded=True, job_starting_time=5000))):
                v.update(more, render_time=n + i, simulated_time=n + i)
                tr.feed(reader.parse(reader.pack(v)))
            return db.val("SELECT contract_id FROM jobs WHERE id=?", (tr.job_id,)) if tr.job_id else "no job"
        db.ex("UPDATE contracts SET status='cancelled' WHERE id!=? AND status='open'", (k5["id"],))
        first = pick_up(1)
        db.ex("UPDATE jobs SET status='cancelled'")
        cl.release(k5["id"])
        check(first is None and pick_up(10) == k5["id"], "a member's load never links to a crew driver's contract, only once it's open again")

        print("The company's own cargo")
        cm.process()
        key = "ats:denver"
        cm.rent(boss, "dry", key)
        cm.offered = lambda *_a: 60                        # what the market has today must not decide this test
        den = cm.places()[0]
        al = driver("AL")
        ok, text = cm.buy(boss, "tires", 20, den["id"], city="ats:reno")
        assert ok, text
        loads = db.q("SELECT contract_id FROM cargo_loads ORDER BY contract_id")
        o = db.one("SELECT * FROM cargo_orders")
        check("crew:" in page("/cargo-market"), "the Cargo Market offers the crew")
        bonus, freight = led("contract bonus"), led("crew freight")
        post("/cargo-market/assign", {"contract": loads[0]["contract_id"], "driver": f"crew:{al}"})
        t = ct.current(al)
        check(t and t["tons"] > 0 and t["pay"] == 0 and not cm.sell_back(boss, o["id"])[0] and "on the road, AL" in " ".join(page("/cargo-market").split()), "a crew driver hauls it, for no freight")
        crew.process(t["arrive_at"] + 1)
        lot = db.one("SELECT * FROM cargo_lots")
        left = db.one("SELECT * FROM cargo_orders")
        check(lot and abs(lot["tons"] - t["tons"]) < 1e-6 and abs((left["tons"] if left else 0) + lot["tons"] - 20) < 1e-6 and led("contract bonus") == bonus, "it's in storage when they arrive")
        cm.process()
        check(abs(sum(x["tons"] for x in db.q("SELECT tons FROM cargo_lots")) - t["tons"]) < 1e-6, "once")
        db.ex("UPDATE crew SET free_at=? WHERE id=?", (now, al))
        sold = led("cargo trading") + led("cargo stock")
        ok, text = cargoroutes.start(boss, "send", lot["id"], lot["tons"], None, "ats:reno", f"crew:{al}")
        t = ct.current(al)
        check(ok and "AL is on the way" in text and t["dst"].startswith("Reno"), "sent from storage to sell elsewhere")
        crew.process(t["arrive_at"] + 1)
        check(led("cargo trading") + led("cargo stock") > sold and not db.q("SELECT * FROM cargo_lots") and not db.q("SELECT * FROM cargo_orders WHERE sale=1") and "Own cargo" in page("/crew"), "it's sold when they arrive")
        n = db.val("SELECT COUNT(*) FROM cargo_orders") or 0
        ok, text = cargoroutes.start(boss, "haul", "tires", 5, den["id"], "ats:reno", f"crew:{eu}")
        check(not ok and (db.val("SELECT COUNT(*) FROM cargo_orders") or 0) == n, "nothing is bought for a driver who can't take it")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
