"""The crew, step 4: trouble on the road, worn trucks, courses, mood, quitting and rivals' offers (crewlife.py).

    python tests/crewlife_test.py
"""
import os
import random
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, crew, crewlife as life, crewtrips as ct, db, economy, rivals, savemoney, shop, terminals  # noqa: E402

FAILS = []
HOUR, DAY, WEEK = 3600, 86400, 7 * 86400


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-crewlife-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Life Freight", "LF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        auth.create_user("mia", "Mia", "preview12", "driver")
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        page = lambda who=c: who.get("/crew").get_data(as_text=True)  # noqa: E731
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        told = lambda text: db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?", (boss, f"%{text}%"))  # noqa: E731
        now = time.time()
        life.rng = random.Random(7)
        for k in ("crew_on", "terminals_on"):
            db.set_setting(k, "1")
        economy.post("capital", 1e6, "test")
        assert terminals.open_terminal("ats", "Denver", "Denver Yard", 20, None, boss, any_city=True)[0]
        home = terminals.open_terminals("ats")[0]["id"]

        def driver(name, skill=2, strength="", at=now, truck=True, **more):
            t = db.insert("trucks", brand="Volvo", model="VNL", plate=name, game="ats", status="active", terminal_id=home, purchase_price=1, created_at=at) if truck else None
            return db.insert("crew", **dict(dict(name=name, skill=skill, strength=strength, wage=1500 * crew.PAY[skill], truck_id=t, hired_at=at, paid_to=at, free_at=at), **more))
        D = lambda i: db.one("SELECT * FROM crew WHERE id=?", (i,))  # noqa: E731
        T = lambda i: db.one("SELECT t.* FROM trucks t JOIN crew c ON c.truck_id=t.id WHERE c.id=?", (i,))  # noqa: E731
        TRIP = lambda i: db.one("SELECT * FROM crew_trips WHERE id=?", (i,))  # noqa: E731

        def upset(cid, kind, **more):
            """The driver's load of now, with this trouble half way."""
            t = ct.current(cid)
            db.update("crew_trips", t["id"], **dict(dict(trouble=kind, why="speeding", happened=0, trouble_at=(t["started_at"] + t["arrive_at"]) / 2, delay=0, cost=0, damage=0), **more))
            return ct.current(cid)

        print("How often")
        fine = {w: 0 for w in ct.WEAR}

        def share(skill, strength="", wear=0.0, kind=None):
            got = [life.trouble({"skill": skill, "strength": strength}, dict(fine, wear_engine=wear), {}, now, 10) for _ in range(6000)]
            return sum(1 for g in got if g and kind in (None, g["trouble"])) / len(got)
        s = [share(i) for i in range(1, 6)]
        check(all(a > b for a, b in zip(s, s[1:])) and .19 < s[0] < .25 and .03 < s[4] < .07, f"less trouble with every level ({', '.join(f'{x:.0%}' for x in s)})")
        check(share(2, "careful") < s[1] * .75 and share(2, wear=.24, kind="breakdown") > share(2, kind="breakdown") * 1.8, "less for careful drivers, more breakdowns with a worn truck")
        got = [g for g in (life.trouble({"skill": 1, "strength": ""}, fine, {}, now, 10) for _ in range(3000)) if g]
        check({g["trouble"] for g in got} == set(life.KINDS) and all(now < g["trouble_at"] < now + 9 * HOUR for g in got), "all four kinds, always on the way")
        db.set_setting("crew_trouble", "0")
        check(share(1) == 0, "none when it's off in Settings")

        print("On the way")
        bo = driver("BO")
        crew.process(now)
        t = upset(bo, "breakdown", why="a blown tire", delay=5, cost=400)
        half = t["trouble_at"]
        crew.process(half - 60)
        check(led("crew repairs") == 0 and "blown tire" not in page() and ct.current(bo)["arrive_at"] == t["arrive_at"], "nothing is known before it happens")
        ts = [threading.Thread(target=crew.process, args=(half + 1,)) for _ in range(4)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        check(led("crew repairs") == -400 and abs(ct.current(bo)["arrive_at"] - t["arrive_at"] - 5 * HOUR) < 1 and "blown tire" in page(), "a breakdown: paid once, five hours later, and the page says so")
        crew.process(t["arrive_at"] + 60)
        check(ct.current(bo) and led("crew freight") == 0, "not there at the old time")
        crew.process(t["arrive_at"] + 5 * HOUR + 60)
        check(TRIP(t["id"])["pay"] == t["pay"] == led("crew freight") and abs(ct.made(bo, 30) - (t["pay"] - t["fuel"] - 400)) < .02, "it still pays in full, and the week counts the repair")

        def again(kind, **more):
            db.update("crew", bo, free_at=now, streak=0)
            crew.process(now)
            t = upset(bo, kind, **more)
            paid = led("crew freight")
            crew.process(t["arrive_at"] + 12 * HOUR)
            return t, TRIP(t["id"]), round(led("crew freight") - paid, 2)
        t, x, got = again("late", delay=3)
        check(x["late"] and abs(got - t["pay"] * .85) < .02 and abs(x["lost"] - t["pay"] * .15) < .02 and "less</div>" in page(), "a delay: 15% less")
        t, x, got = again("damage", damage=.1)
        check(abs(got - t["pay"] * .9) < .02 and x["arrive_at"] == t["arrive_at"], "damaged cargo pays less by its damage")
        t, x, got = again("ticket", cost=200)
        check(got == t["pay"] and led("crew fines") == -200, "a ticket costs the fine")
        db.update("crew", bo, free_at=now, streak=0)
        crew.process(now)
        t = upset(bo, "breakdown", delay=5, cost=400)
        ct.stop(crew._driver(bo), t["trouble_at"] - 60)
        check(led("crew repairs") == -400 and TRIP(t["id"])["cost"] == 0 and TRIP(t["id"])["trouble"] == "", "a load given back before it costs nothing more")

        print("Contracts and own cargo")
        from fmpro import crewloads as cl

        def contract(**more):
            db.update("crew", bo, free_at=now, streak=0, at_key="", at_name="")
            k = db.insert("contracts", **dict(dict(title="Run", game="ats", source_city="Denver", destination_city="Salt Lake City", cargo="Lumber", bonus=100, created_by=boss, created_at=now), **more))
            ok, text = cl.give(k, bo, boss)
            assert ok and ct.current(bo), text
            return k
        for hours, late in ((None, False), (60, False), (13, True)):
            k = contract(deadline_h=hours)
            t = upset(bo, "breakdown", delay=8, cost=300, why="an engine fault")
            crew.process(t["arrive_at"] + 9 * HOUR)
            x = TRIP(t["id"])
            check(bool(x["late"]) == late and (x["lost"] > 0) == late, f"a breakdown on a contract with {'no deadline' if not hours else f'{hours} hours'}: {'late' if late else 'in time'}")
        check(told("engine fault") == 3 and db.val("SELECT status FROM contracts WHERE id=?", (k,)) == "completed", "the managers hear of trouble on a contract, and it still gets done")
        k = contract()
        t = upset(bo, "damage", damage=.25)
        db.update("crew_trips", t["id"], tons=20, pay=0)
        crew.process(t["arrive_at"] + 1)
        check(cl.job(k)["cargo_damage"] == .25 and TRIP(t["id"])["lost"] == 0, "own cargo: the damaged part is written off on the Cargo Market")

        print("Days off")
        db.set_setting("crew_workdays", "6")
        db.update("crew", bo, free_at=now - 28 * DAY, streak=0, paid_to=now)
        db.ex("DELETE FROM crew_trips WHERE crew_id=?", (bo,))
        crew.process(now)
        at = [r["started_at"] for r in db.q("SELECT started_at FROM crew_trips WHERE crew_id=? ORDER BY id", (bo,))]
        gaps = [b - a for a, b in zip(at, at[1:])]
        check(all(g >= 2 * DAY - 60 for g in gaps[5::6]) and 3 <= len(gaps[5::6]) and sum(g >= 2 * DAY - 60 for g in gaps) < len(gaps) / 2, "a day off after every six loads")
        db.set_setting("crew_workdays", "7")

        print("The shop")
        db.ex("UPDATE crew_trips SET status='dropped' WHERE status='going'")
        db.update("crew", bo, free_at=now)
        db.update("trucks", T(bo)["id"], wear_wheels=.3, crew_wear=30)
        crew.process(now)
        crew.process(now)
        check(told("worn out, so they wait") == 1 and T(bo)["status"] == "active", "no shop: the managers hear of the worn truck once")
        db.set_setting("shop_on", "1")
        crew.process(now)
        check(T(bo)["status"] == "active", "a shop without a mechanic doesn't take it")
        db.insert("mechanics", name="Pat", wage=500, level=2, specialty="", hired_at=now)
        db.ex("INSERT OR REPLACE INTO parts_stock(id, kits, updated_at) VALUES (1, 100, ?)", (now,))
        db.set_setting("crew_shop", "0")
        crew.process(now)
        check(T(bo)["status"] == "active", "nor when that's off in Settings")
        db.set_setting("crew_shop", "1")
        crew.process(now)
        crew.process(now)
        r = db.q("SELECT * FROM repair_queue")
        check(T(bo)["status"] == "maintenance" and len(r) == 1 and r[0]["status"] == "working" and told("to the Repair Shop") == 1 and "come out of the shop" in page(), "with one, the driver brings it in, once")
        shop.process(now + 40 * HOUR)
        db.update("crew", bo, free_at=now + 40 * HOUR)       # the background loop moves this on while they wait
        crew.process(now + 40 * HOUR)
        check(ct.current(bo) and shop.wear_pct(T(bo)) == 0, "and drives on when it's fixed")

        print("Courses")
        cash = economy.balance()
        check(dpost("/crew/train", {"driver": bo}).status_code in (302, 403) and not D(bo)["course"] and "Raise 10%" not in page(d), "a driver can't send anyone")
        post("/crew/train", {"driver": bo})
        check(D(bo)["course"] == -1 and cash - economy.balance() == life.price(2) == 2400 and "Course after this load" in page() and not life.train(boss, bo)[0], "on the road: booked and paid, for after this load")
        t = ct.current(bo)
        crew.process(t["arrive_at"] + HOUR)
        check(abs(D(bo)["course"] - t["arrive_at"] - 3 * DAY) < 1 and not ct.current(bo) and "On a course until" in page(), "then three days away")
        crew.process(t["arrive_at"] + 2.9 * DAY)
        check(D(bo)["skill"] == 2 and not ct.current(bo), "no loads meanwhile")
        crew.process(t["arrive_at"] + 3 * DAY + 60)
        check(D(bo)["skill"] == 3 and D(bo)["wage"] == 1880 and not D(bo)["course"] and ct.current(bo) and told("back from the course") == 1, "back a level better, with the wage to match, and off with a load")
        zed, top = driver("ZED", truck=False), driver("TOP", 5)
        check(life.train(boss, zed, now)[0] and D(zed)["course"] == now + 3 * DAY and "nothing left" in life.train(boss, top)[1], "someone without a truck goes at once; a Road master has nothing to learn")
        crew.process(now + 3 * DAY + 1)
        check(D(zed)["skill"] == 3, "and comes back too")
        db.set_setting("crew_wage", "1e6")
        check("more than the company has" in life.train(boss, zed)[1] and not D(zed)["course"], "not without the money")
        db.set_setting("crew_wage", "1500")

        print("Mood")
        db.ex("UPDATE crew SET left_at=? WHERE left_at IS NULL", (now,))
        db.ex("UPDATE crew_trips SET status='dropped' WHERE status='going'")
        base = now + 10 * DAY

        def months(weeks, days="6", trouble=0, **more):
            db.set_setting("crew_workdays", days)
            i = driver(f"M{random.random()}", at=base, free_at=base + 1000 * DAY, **more)
            for n in range(weeks):
                life.week(dict(D(i), paid_to=base + n * WEEK), 1)
            m = D(i)["mood"]
            db.ex("DELETE FROM crew WHERE id=?", (i,))
            return m
        m = {"ok": months(30), "seven": months(30, "7"), "five": months(30, "5"), "low": months(30, wage=1250), "both": months(30, "7", wage=1250), "well": months(30, wage=1700), "none": months(30, truck=False)}
        check(m["ok"] == 70 and m["five"] > 70 < m["well"] and life.QUITS < m["seven"] < 70 and life.QUITS < m["none"] < 70, f"fair pay and a day off keep them content; no days off alone doesn't lose anyone ({m})")
        check(m["low"] >= life.QUITS > m["both"], "low pay and no days off do")
        db.set_setting("crew_workdays", "6")
        sad = driver("SAD", mood=20, wage=1000)
        life.process(now)
        life.process(now + 6 * DAY)
        check(told("SAD wants to leave") == 1 and D(sad)["left_at"] is None and "Wants to leave" in page() and "Paid far under" in page(), "someone who wants to leave says so, and why")
        post("/crew/raise", {"driver": sad})
        check(D(sad)["wage"] == 1100 and D(sad)["mood"] == 32, "a raise helps")
        life.process(now + 8 * DAY)
        check(D(sad)["left_at"] is None and told("feels better") == 1, "and they stay")
        db.update("crew", sad, mood=10)
        life.process(now + 9 * DAY)
        db.update("crew", sad, free_at=now + 16.5 * DAY)
        ct._drive(sad, now + 16.5 * DAY, ct.World())
        load = ct.current(sad)
        life.process(now + 16.5 * DAY)
        check(load and D(sad)["left_at"] is None, "nobody quits in the middle of a load")
        ct._arrive(load)
        life.process(now + 16.6 * DAY)
        check(D(sad)["left_at"] and told("SAD quit") == 1 and D(sad)["truck_id"] is None, "a week after the notice they're gone, and the truck is free")
        long = driver("LONG", at=now - 100 * DAY, wage=1000, free_at=now + DAY)
        crew.process(now)
        check(D(long)["left_at"] is None and D(long)["notice_at"] == now, "closed for months: you still get the week's notice")

        print("Rivals")
        db.ex("UPDATE crew SET left_at=? WHERE left_at IS NULL", (now,))
        db.set_setting("rivals_on", "1")
        if not rivals.active("ats"):
            rivals.seed("ats", now)
        check(rivals.on() and rivals.active(), "there are rivals")

        def offers(n, **more):
            hits = 0
            i = driver("ACE", 4, at=now - 60 * DAY, paid_to=now, free_at=now + 900 * DAY, **more)
            for _ in range(n):
                db.set_setting("crew_poach_week", "")
                life.poach(now)
                hits += bool(D(i)["offer_by"])
                db.update("crew", i, offer_by="", offer_wage=0, offer_until=0)
            return i, hits / n
        i, some = offers(400)
        db.ex("DELETE FROM crew WHERE id=?", (i,))
        ace, more = offers(400, mood=20)
        check(.04 < some < .13 and more > some * 2, f"an offer now and then, more often for someone unhappy ({some:.0%}, {more:.0%} a week)")
        new = driver("NEW", 5, at=now)
        db.update("crew", ace, left_at=now)
        for _ in range(100):
            db.set_setting("crew_poach_week", "")
            life.poach(now)
        check(not D(new)["offer_by"], "nobody asks someone who just started")
        db.update("crew", ace, left_at=None, mood=70, offer_by="Iron Freight", offer_wage=2700, offer_until=now + DAY)
        pg = page()
        check("Iron Freight wants to hire ACE" in pg and "Match the offer" in pg and "Match the offer" not in page(d), "the page shows the offer")
        post("/crew/match", {"driver": ace})
        check(D(ace)["wage"] == 2700 and not D(ace)["offer_by"] and not life.match(boss, ace)[0], "matched: they stay, for that wage")
        went = 0
        for n in range(60):
            i = driver(f"G{n}", mood=30 if n % 2 else 95, at=now, free_at=now + 900 * DAY, offer_by="Iron Freight", offer_wage=2000, offer_until=now - 1)
        life.process(now)
        gone = lambda odd: sum(1 for n in range(odd, 60, 2) if db.val("SELECT left_at FROM crew WHERE name=?", (f"G{n}",)))  # noqa: E731
        went = gone(1), gone(0)
        check(went[0] > 20 > 12 > went[1] and not db.val("SELECT 1 FROM crew WHERE left_at IS NULL AND offer_by!=''"), f"not matched: unhappy drivers go, happy ones mostly stay ({went[0]} and {went[1]} of 30)")

        print("Off, and the rest")
        db.ex("UPDATE crew SET left_at=? WHERE left_at IS NULL", (now,))
        off = driver("OFF", course=now + DAY, free_at=now + DAY, offer_by="Iron Freight", offer_wage=2000, offer_until=now + DAY, notice_at=now, mood=10)
        db.set_setting("crew_on", "0")
        crew.process(now)
        crew.process(now + 30 * DAY)
        db.set_setting("crew_on", "1")
        crew.process(now + 30 * DAY)
        x = D(off)
        check(x["left_at"] is None and x["skill"] == 2 and all(abs(x[k] - now - 31 * DAY) < 1 for k in ("course", "offer_until", "free_at")), "off in Settings: courses, offers and notices stand still")
        check({"crew repairs", "crew fines", "crew training"} <= set(savemoney.KEPT), "the costs reach the linked save")
        sp = c.get("/settings?tab=recruitment").get_data(as_text=True)
        check(all(f'name="{k}"' in sp for k in ("crew_trouble", "crew_shop", "crew_workdays")), "the switches are in Settings")
        check(post("/crew/raise", {"driver": "x"}).status_code == 404, "a made-up driver is refused")

        print("A year with everything on")
        db.ex("UPDATE crew SET left_at=? WHERE left_at IS NULL", (now,))
        db.set_setting("crew_trouble", "1")
        db.set_setting("rivals_on", "0")                   # nobody here to answer an offer
        y = driver("YEAR", 2, at=now - 365 * DAY)
        db.set_setting("shop_on", "0")
        for w in range(53):                                # opened once a week, and the truck repaired
            db.ex(f"UPDATE trucks SET {', '.join(k + '=0' for k in ct.WEAR)} WHERE id=(SELECT truck_id FROM crew WHERE id=?)", (y,))
            crew.process(now - 365 * DAY + w * WEEK)
        r = db.one("SELECT COUNT(*) n, SUM(happened) bad, SUM(pay) pay, SUM(fuel) fuel, SUM(cost) cost, SUM(lost) lost FROM crew_trips WHERE crew_id=? AND status!='going'", (y,))
        check(r["n"] > 250 and .08 < r["bad"] / r["n"] < .25 and r["pay"] - r["fuel"] - r["cost"] > 52 * 1500 * 1.0 and D(y)["left_at"] is None, f"{r['n']} loads, {r['bad']} with trouble, {r['pay'] - r['fuel'] - r['cost']:,.0f} after costs against {52 * 1500:,} in wages{'' if not D(y)["left_at"] else ', LEFT: ' + str(db.val("SELECT text FROM notifications ORDER BY id DESC LIMIT 1"))}")
        check(abs(sum(led(k) for k in ("crew fines", "crew repairs"))) > r["cost"] - 1, "every cost is in the books")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
