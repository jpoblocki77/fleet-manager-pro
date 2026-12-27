"""The crew, step 1: applicants, hiring, trucks, wages (crew.py): a throw-away company.

    python tests/crew_test.py
"""
import os
import re
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, crew, db, economy, profitplan, savemoney, terminals  # noqa: E402

FAILS = []
DAY = 86400


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-crew-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Crew Freight", "CF")
        app = c.application
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        auth.create_user("max", "Max", "preview12", "admin")
        d, dpost = bt.client(app)
        dpost("/login", {"username": "mia", "password": "preview12"})
        a, apost = bt.client(app)
        apost("/login", {"username": "max", "password": "preview12"})
        page = lambda who=c: who.get("/crew").get_data(as_text=True)  # noqa: E731
        led = lambda: round(db.val("SELECT SUM(amount) FROM ledger WHERE category='crew wages'", (), 0) or 0, 2)  # noqa: E731
        now = time.time()

        def truck(plate, **k):
            return db.insert("trucks", **dict(dict(brand="Volvo", model="VNL", plate=plate, game="ats", status="active", purchase_price=1, created_at=now), **k))

        def told(text):
            return db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?", (boss, f"%{text}%"))

        print("Off, and on")
        check(not crew.on() and "The crew is off" in page() and 'href="/crew"' not in c.get("/").get_data(as_text=True) and not crew.hire(boss, 1)[0], "off until it's turned on, and not in the menu")
        sp = c.get("/settings?tab=recruitment").get_data(as_text=True)
        check('name="crew_on"' in sp and 'name="crew_wage"' in sp, "the switch and the wage are in Settings, Recruitment")
        db.set_setting("crew_on", "1")
        check('href="/crew"' in c.get("/").get_data(as_text=True) and "Applicants this week" in page() and "Applicants this week" not in page(d), "on: in the menu, with this week's list for managers")

        print("Applicants and hiring")
        p = crew.pool()
        check(len(p) == crew.POOL == len({x["name"] for x in p}) and {1, 2, 3} <= {x["skill"] for x in p} and set(crew.STRENGTHS) <= {x["strength"] for x in p}, "eight people, from trainee to skilled, every strength among them")
        check(all(.9 <= x["wage"] / (1500 * crew.PAY[x["skill"]]) <= 1.12 for x in p) and [x["id"] for x in crew.pool()] == [x["id"] for x in p], "they ask for a wage by their skill, and the list stays the same all week")
        check(crew.room() == 3, "room for three without terminals")
        check(dpost("/crew/hire", {"cand": p[0]["id"]}).status_code in (302, 403) and not crew.drivers(), "a driver can't hire")
        apost("/crew/hire", {"cand": p[0]["id"]})
        check([x["name"] for x in crew.drivers()] == [p[0]["name"]] and len(crew.pool()) == 7, "a manager can, and they're off the list")
        check(not any(crew.hire(boss, x)[0] for x in (p[0]["id"], "x", None, 999)), "nobody twice, nobody made up")
        got = []
        ts = [threading.Thread(target=lambda i=i: got.append(crew.hire(boss, p[i]["id"])[0])) for i in range(1, 7)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(got.count(True) == 2 and len(crew.drivers()) == 3 and "The crew is full" in crew.hire(boss, crew.pool()[0]["id"])[1], "six clicks at once still end at three")
        new = crew.pool(now + 7 * DAY)
        check(len(new) == 8 and not {x["name"] for x in new} & {x["name"] for x in crew.drivers()}, "a new list next week, without the people who work here")
        db.set_setting("crew_pool_week", "")

        print("Trucks and terminals")
        one, two, three = crew.drivers()
        t1, mine, quick, sold, shop, hired, ets = truck("A1"), truck("A2", assigned_user_id=mia), truck("A3", quick_job=1), truck("A4", status="sold"), truck("A5", status="maintenance"), truck("AI 1"), truck("E1", game="ets2")
        keep = profitplan._hired_plates
        profitplan._hired_plates = lambda: {"AI1"}
        check({x["id"] for x in crew.free_trucks()} == {t1, ets}, "only active trucks nobody drives: not a member's, a quick job's, a sold one, one in the shop or one of the game's hired drivers'")
        check("Open one first" in crew.give(boss, one["id"], t1)[1], "a crew driver needs a terminal")
        db.set_setting("terminals_on", "1")
        economy.post("capital", 1e6, "test")
        for city in ("Reno", "Denver"):
            ok, text = terminals.open_terminal("ats", city, city + " Yard", 2, None, boss, any_city=True)
            assert ok, text
        reno, denver = [x["id"] for x in terminals.open_terminals("ats")][::-1]
        check(crew.room() == 5, "a second terminal makes room for two more")
        check(not crew.give(boss, one["id"], t1)[0] and not crew.give(boss, one["id"], ets, reno)[0] and not db.val("SELECT terminal_id FROM trucks WHERE id=?", (ets,)), "a truck without a home needs one, in its own game")
        check(not any(crew.give(boss, one["id"], x, reno)[0] for x in (mine, quick, sold, shop, hired, 999, "x")), "nor can the others be picked by hand")
        pg = page()
        check("A1" in pg and "no terminal yet" in pg and "Reno Yard" in pg and ">A2" not in pg.split('id="crew-pool"')[0].split('id="crew-list"')[1], "the page offers the free trucks and the terminals")
        post("/crew/truck", {"driver": one["id"], "truck": t1, "home": reno})
        check(crew._driver(one["id"])["truck_id"] == t1 and db.val("SELECT terminal_id FROM trucks WHERE id=?", (t1,)) == reno and "Reno Yard" in page(d), "they got it, and it's based in Reno now")
        check(not crew.give(boss, two["id"], t1)[0], "not to two drivers")
        t2 = truck("B1", terminal_id=denver)
        check("from Denver Yard" in crew.give(boss, two["id"], t2)[1], "a truck that has a home keeps it")
        t3 = truck("B2", terminal_id=denver)
        truck("B3", terminal_id=denver)
        t4 = truck("B4")
        check("no free parking slot" in crew.give(boss, three["id"], t4, denver)[1], "a full terminal is said so")
        check(dpost("/crew/truck", {"driver": three["id"], "truck": t3}).status_code in (302, 403) and not crew._driver(three["id"])["truck_id"], "a driver can't give trucks")
        check(crew.give(boss, two["id"], t3)[0] and crew._driver(two["id"])["truck_id"] == t3 and t2 in {x["id"] for x in crew.free_trucks()}, "another truck frees the one before")
        db.update("trucks", t1, assigned_user_id=mia)
        db.update("trucks", t3, status="sold")
        crew.process()
        check(not crew._driver(one["id"])["truck_id"] and not crew._driver(two["id"])["truck_id"] and told("has another driver now") == 1 and told("left the fleet") == 1, "a truck given to a member or sold is taken off them, and the managers hear of it")
        crew.give(boss, one["id"], t2)
        db.update("trucks", t2, status="maintenance")
        crew.process()
        check(crew._driver(one["id"])["truck_id"] == t2 and "in the shop" in page(), "one in the shop stays theirs")
        db.update("trucks", t2, status="active")
        check(crew.take(boss, one["id"])[0] and not crew.take(boss, one["id"])[0] and post("/crew/take", {"driver": "x"}).status_code == 404, "and it can be taken back")
        profitplan._hired_plates = keep

        print("Wages")
        w = {x["id"]: x["wage"] for x in crew.drivers()}
        at = min(x["hired_at"] for x in crew.drivers())
        crew.process(at + 6.9 * DAY)
        check(led() == 0, "nothing before the first week is over")
        crew.process(at + 7.1 * DAY)
        crew.process(at + 7.2 * DAY)
        check(led() == -round(sum(w.values()), 2), "one week each, once")
        crew.process(at + 21.1 * DAY)
        check(led() == -round(sum(w.values()) * 3, 2) and "2 weeks" in db.val("SELECT description FROM ledger WHERE category='crew wages' ORDER BY id DESC LIMIT 1"), "two weeks closed: both are paid when it opens again")
        paid, base = led(), crew._driver(three["id"])["paid_to"]
        ok, text = crew.let_go(boss, three["id"], base + 3.5 * DAY)
        check(ok and abs(led() - paid + w[three["id"]] / 2) < .02 and len(crew.drivers()) == 2 and not crew.let_go(boss, three["id"])[0], f"half a week worked, half a week paid ({text})")
        db.set_setting("crew_on", "0")
        paid = led()
        crew.process(at + 60 * DAY)
        db.set_setting("crew_on", "1")
        crew.process(at + 60.1 * DAY)
        check(led() == paid and "crew wages" in savemoney.KEPT, "nothing runs up while the crew is off, and wages come out of the game's bank too")
        db.set_setting("crew_wage", "3000")
        db.set_setting("crew_pool_week", "")
        check(all(x["wage"] >= 3000 * .8 * .9 for x in crew.pool()) and crew._driver(one["id"])["wage"] == w[one["id"]], "a new wage in Settings counts for new people only")
        db.ex("UPDATE crew SET name='<b>Bo</b>' WHERE id=?", (one["id"],))
        check("<b>Bo</b>" not in page() and "&lt;b&gt;Bo" in page() and re.search(r"How to use this page", page()), "names are plain text, and the page explains itself")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
