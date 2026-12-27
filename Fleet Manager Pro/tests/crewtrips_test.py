"""The crew, step 2: finding loads, driving in real time, pay, fuel, wear (crewtrips.py): a throw-away company.

    python tests/crewtrips_test.py
"""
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
    folder = tempfile.mkdtemp(prefix="fmp-crewtrips-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Crew Freight", "CF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        page = lambda: c.get("/crew").get_data(as_text=True)  # noqa: E731
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        now = time.time()
        db.set_setting("crew_trouble", "0")                    # its own test: crewlife_test.py
        db.set_setting("crew_workdays", "7")
        for k in ("crew_on", "terminals_on"):
            db.set_setting(k, "1")
        economy.post("capital", 1e6, "test")
        for g, city in (("ats", "Denver"), ("ets2", "Berlin")):
            ok, text = terminals.open_terminal(g, city, city + " Yard", 9, None, boss, any_city=True)
            assert ok, text
        home = {g: terminals.open_terminals(g)[0]["id"] for g in ("ats", "ets2")}

        def driver(name, skill=2, strength="", game="ats", at=now, **truck):
            t = db.insert("trucks", **dict(dict(brand="Volvo", model="VNL", plate=name, game=game, status="active", terminal_id=home[game], purchase_price=1, created_at=at), **truck))
            return db.insert("crew", name=name, skill=skill, strength=strength, wage=700, truck_id=t, hired_at=at, paid_to=at, free_at=at), t
        T = lambda i: db.one("SELECT * FROM trucks WHERE id=?", (i,))  # noqa: E731
        trips = lambda i: db.q("SELECT * FROM crew_trips WHERE crew_id=? ORDER BY id", (i,))  # noqa: E731

        print("One load")
        bo, truck = driver("BO")
        crew.process(now)
        t = ct.current(bo)
        check(t and t["src"] == "Denver, Colorado" and t["dst_key"] and 250 <= t["km"] <= 950, f"a load from their terminal ({t['src']} to {t['dst']}, {t['km']} km)")
        check(abs((t["arrive_at"] - now) / HOUR - ct.hours(t["km"])) < .01 and 7 < ct.hours(644) < 7.4 and ct.hours(1200) > 22, "400 miles take about seven hours; a long trip has a sleep in it")
        check(abs(t["pay"] / t["km"] / (ct.RATE * .3) - 1) <= .11 and led("crew freight") == 0, "it pays 30% of the usual rate, and nothing before it arrives")
        pg = page()
        check(t["cargo"] in pg and "Arrives" in pg and "is on the road" in pg, "the page shows the load and when it arrives")
        crew.process(t["arrive_at"] - 1)
        check(ct.current(bo)["id"] == t["id"], "not there a second too early")
        crew.process(t["arrive_at"] + 60)
        crew.process(t["arrive_at"] + 120)
        x = T(truck)
        check(led("crew freight") == t["pay"] and led("crew fuel") == -t["fuel"] < 0, "paid once, less the fuel")
        check(abs(x["odometer"] - t["km"]) < .1 and abs(shop.wear_pct(x) - x["crew_wear"]) < .11 and x["wear_wheels"] > 0, "the km and the wear are on the truck")
        check(not ct.current(bo) and db.val("SELECT free_at FROM crew WHERE id=?", (bo,)) >= now + DAY - 1, "then a rest: one load a day")
        crew.process(now + DAY + 60)
        b = ct.current(bo)
        check(b and b["src"] == t["dst"] and b["dst"] == t["src"] and abs(b["km"] - t["km"]) < 1, "the next one brings them home")
        check(not db.val("SELECT COUNT(*) FROM jobs") and led("freight") == 0, "nothing in the Logbook")

        print("Losing the truck, and the shop")
        half = (b["started_at"] + b["arrive_at"]) / 2
        ok, text = shop.send(truck, boss)
        check(not ok and "on the road with BO" in text, "a truck on the road can't go into the shop")
        fuel, odo, paid = led("crew fuel"), T(truck)["odometer"], led("crew freight")
        text = ct.stop(crew._driver(bo), half)
        check("given back" in text and led("crew freight") == paid and abs(led("crew fuel") - fuel + b["fuel"] / 2) < .02 and abs(T(truck)["odometer"] - odo - b["km"] / 2) < .2, "a load given back half way: no pay, half the fuel and km")
        db.update("crew", bo, free_at=now)
        crew.process(now + 60)
        check(ct.current(bo) and "given back" in crew.take(boss, bo)[1] and not ct.current(bo) and ct.stop(crew._driver(bo)) == "", "taking the truck back does the same, once")
        db.update("crew", bo, truck_id=truck, free_at=now)
        crew.process(now)
        db.update("trucks", truck, assigned_user_id=mia)
        crew.process(now)
        check(not ct.current(bo) and trips(bo)[-1]["status"] == "dropped" and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%given back%'", (boss,)) == 1, "and so does giving it to a member")
        db.update("trucks", truck, assigned_user_id=None)
        db.update("crew", bo, truck_id=truck, free_at=now)
        crew.process(now)
        ok, text = crew.let_go(boss, bo, now + HOUR)
        check(ok and "given back" in text and not db.val("SELECT 1 FROM crew_trips WHERE status='going'"), "and letting them go")

        print("Repairs")
        db.update("trucks", truck, wear_engine=.10, wear_transmission=0, wear_cabin=0, wear_chassis=0, wear_wheels=.26, crew_wear=30, crew_km=500, shop_credit=0)
        mo, _ = driver("MO")
        db.update("crew", mo, truck_id=truck)
        crew.process(now + HOUR)
        check(not ct.current(mo) and "worn out" in page(), "no loads with a worn-out truck, and the page says why")
        db.set_setting("shop_on", "1")
        ok, text = shop.send(truck, boss)
        check(ok and "come out of the shop" in page(), f"it can go into the shop ({text})")
        r = db.one("SELECT * FROM repair_queue WHERE truck_id=?", (truck,))
        shop._finish(r, now)
        x = T(truck)
        check(x["shop_credit"] == 6 and x["crew_wear"] == 0 and shop.wear_pct(x) == 0, "fixed: only the game's own 6% is refunded when it's repaired there, not the crew's 30%")
        crew.process(now + 5 * HOUR)
        check(db.val("SELECT started_at FROM crew_trips WHERE crew_id=? ORDER BY id DESC LIMIT 1", (mo,)) == now + HOUR, "and they go on with a load")
        db.update("trucks", truck, wear_wheels=.3, crew_wear=30)
        maint_schedule.record(truck, "repair", uid=boss)
        check(shop.wear_pct(T(truck)) == 0, "a repair paid on Maintenance takes the crew's wear off too")
        db.update("trucks", truck, odometer=1000, crew_km=250, crew_wear=9)
        ct.seen(truck)
        check(T(truck)["odometer"] == 1250 and T(truck)["crew_wear"] == 0, "a member drives it: the game's figures, with the crew's km on top")

        print("Closed for a month")
        t0 = now - 30 * DAY
        kinds = {"tank": ("fuel", "foodtank"), "cold": ("cold",)}
        from fmpro import cargomarket
        names = {g["name"]: g["kind"] for g in cargomarket.GOODS.values()}
        crews = {k: driver(f"P{i}", *k, at=t0)[0] for i, k in enumerate(((1, "", "ats"), (2, "", "ats"), (5, "", "ats"), (3, "long", "ats"), (3, "tank", "ats"), (3, "cold", "ats"), (3, "careful", "ats"), (2, "", "ets2")))}
        before = led("crew freight")
        crew.process(now)
        rows = {k: trips(i) for k, i in crews.items()}
        base = rows[(2, "", "ats")]
        check(all(18 <= len(v) <= 31 for v in rows.values()) and all(b["started_at"] >= a["started_at"] + DAY - 1 and b["started_at"] >= a["arrive_at"] + 10 * HOUR - 1 for v in rows.values() for a, b in zip(v, v[1:])), "about a load a day, never two at once, with rests between")
        check(all(b["src"] == a["dst"] for v in rows.values() for a, b in zip(v, v[1:])) and all(v[0]["src"].startswith("Berlin" if k[2] == "ets2" else "Denver") for k, v in rows.items()), "every load starts where the last one ended, in the truck's own game")
        check(abs(led("crew freight") - before - sum(t["pay"] for v in rows.values() for t in v if t["status"] == "delivered")) < .1, "all of it is paid")
        per = lambda v: sum(t["pay"] for t in v) / sum(t["km"] for t in v)  # noqa: E731
        check(per(rows[(1, "", "ats")]) < per(rows[(5, "", "ats")]) and max(t["pay"] / t["km"] for v in rows.values() for t in v) < ct.RATE, "skill pays more, and no load pays as much a mile as the members' own")
        check(min(t["km"] for t in rows[(3, "long", "ats")]) >= 900 and max(t["km"] for t in base) <= 950, "long trips for who likes them")
        check(all(sum(names[t["cargo"]] in kinds[s] for t in rows[(3, s, "ats")]) >= len(rows[(3, s, "ats")]) * .4 for s in kinds), "tankers and cold cargo for who's best at them")
        wear = lambda k: sum(t["wear"] for t in rows[k]) / sum(t["km"] for t in rows[k])  # noqa: E731
        check(wear((3, "careful", "ats")) < wear((3, "tank", "ats")) < wear((1, "", "ats")), "careful and skilled drivers wear the truck less")
        check(sum(max(T(db.val("SELECT truck_id FROM crew WHERE id=?", (i,)))[w] for w in ct.WEAR) > .12 for i in crews.values()) >= 6, "a month leaves its mark on a truck")
        check(page().count("crew-row") == 9 and "Latest loads" in page(), "the page lists the loads")

        print("Off, clicks at once, odd homes")
        a = ct.current(crews[(2, "", "ats")]) or db.one("SELECT * FROM crew_trips WHERE status='going' LIMIT 1")
        db.set_setting("crew_on", "0")
        crew.process(now)
        n, money = db.val("SELECT COUNT(*) FROM crew_trips"), led("crew freight")
        crew.process(now + 5 * DAY)
        check(db.val("SELECT COUNT(*) FROM crew_trips") == n and led("crew freight") == money and "Standing still" in page(), "off: nobody drives")
        db.set_setting("crew_on", "1")
        crew.process(now + 6 * DAY)
        b = db.one("SELECT * FROM crew_trips WHERE id=?", (a["id"],))
        check(abs(b["arrive_at"] - a["arrive_at"] - 6 * DAY) < 1 and b["status"] == "going", "on again: they go on from where they stood")
        later = b["arrive_at"] + 1
        ts = [threading.Thread(target=crew.process, args=(later,)) for _ in range(4)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        paid = db.val("SELECT COUNT(*) FROM ledger WHERE category='crew freight'")
        check(paid == db.val("SELECT COUNT(*) FROM crew_trips WHERE status='delivered'") and db.val("SELECT COALESCE(MAX(n),0) FROM (SELECT COUNT(*) n FROM crew_trips WHERE status='going' GROUP BY crew_id)") <= 1, "four rounds at once pay and send everybody once")
        cid = crews[(5, "", "ats")]
        db.ex("DELETE FROM crew_trips WHERE crew_id=?", (cid,))
        db.update("crew", cid, free_at=later, at_key="", at_name="")
        db.ex("UPDATE trucks SET status='active', " + ", ".join(f"{w}=0" for w in ct.WEAR) + " WHERE id=(SELECT truck_id FROM crew WHERE id=?)", (cid,))
        real, inside = ct.find, []

        def find(*a, **k):                                 # while this round looks, another one gets a whole load done
            load = real(*a, **k)
            if not inside:
                inside.append(1)
                ct._drive(cid, later + 20 * HOUR, ct.World())
                done = ct.current(cid)
                if done:
                    db.update("crew_trips", done["id"], arrive_at=later + 19 * HOUR)
                    ct._arrive(ct.current(cid))
            return load
        ct.find = find
        try:
            ct._drive(cid, later + 20 * HOUR, ct.World())
        finally:
            ct.find = real
        check(db.val("SELECT COUNT(*) FROM crew_trips WHERE crew_id=? AND started_at<?", (cid, later + DAY)) == 1, "a load found by two rounds never overlaps the one before")
        odd = terminals.open_terminal("ats", "Nowhereville", "Odd Yard", 2, None, boss, any_city=True)
        tid = db.val("SELECT id FROM terminals WHERE name='Odd Yard'")
        lost, _ = driver("LOST", terminal_id=tid or home["ats"])
        crew.process(later)
        check(not odd[0] or (not ct.current(lost) and "Found no load" in page()), "a terminal in a city the game doesn't have is said so")
        db.set_setting("crew_pay", "50")
        check(abs(ct.rate("ats") - ct.RATE * .5) < .01, "the pay follows Settings")
        db.insert("jobs", user_id=boss, game="ats", status="delivered", cargo="Tires", source="telemetry", driven_km=1000, planned_km=1000, revenue=20000, income=20000, fuel_used=450, started_at=now - DAY, finished_at=now)
        check(abs(ct.rate("ats") - 10) < .01 and abs(ct.litres_km("ats") - .45) < .01, "and what the company's own loads paid and burnt")
        check("crew freight" in savemoney.EARNED and {"crew freight", "crew fuel"} <= set(savemoney.KEPT) and "crew_trips" in str(vars(buyout_merge)), "the profit reaches the linked save, and a buyout knows the new table")
        check('name="crew_pay"' in c.get("/settings?tab=recruitment").get_data(as_text=True), "the pay is in Settings")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
