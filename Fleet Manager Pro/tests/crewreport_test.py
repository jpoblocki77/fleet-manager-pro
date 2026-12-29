"""The crew, step 5: on the Fleet Map, in the reports, per truck and the daily summary (crewreport.py).

    python tests/crewreport_test.py
"""
import datetime as dt
import os
import random
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro.i18n import tr  # noqa: E402
from fmpro import auth, crew, crewlife, crewreport as cr, crewtrips as ct, db, economy, fleetplus, profitplan, reports, terminals  # noqa: E402

FAILS = []
HOUR, DAY, WEEK = 3600, 86400, 7 * 86400


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-crewreport-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Report Freight", "RF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        auth.create_user("mia", "Mia", "preview12", "driver")
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        get = lambda url, who=c: who.get(url).get_data(as_text=True)  # noqa: E731
        told = lambda: [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? AND text LIKE '📋 Crew%' ORDER BY id", (boss,))]  # noqa: E731
        now = time.time()
        crewlife.rng = random.Random(3)
        for k in ("crew_on", "terminals_on"):
            db.set_setting(k, "1")
        db.set_setting("crew_trouble", "0")
        db.set_setting("rivals_on", "0")
        economy.post("capital", 1e6, "test")
        assert terminals.open_terminal("ats", "Denver", "Denver Yard", 20, None, boss, any_city=True)[0]
        home = terminals.open_terminals("ats")[0]["id"]

        def driver(name, at=now, truck=True, wage=1400, **more):
            t = db.insert("trucks", brand="Volvo", model="VNL", plate=name, game="ats", status="active", terminal_id=home, purchase_price=150000, created_at=at) if truck else None
            return db.insert("crew", **dict(dict(name=name, skill=2, strength="", wage=wage, truck_id=t, hired_at=at, paid_to=at, free_at=now + 900 * DAY), **more))
        D = lambda i: db.one("SELECT * FROM crew WHERE id=?", (i,))  # noqa: E731

        def trip(i, end, pay=3000, fuel=500, status="delivered", **more):
            x = D(i)
            return db.insert("crew_trips", **dict(dict(crew_id=i, name=x["name"], truck_id=x["truck_id"], game="ats", src="Denver, Colorado", dst="Reno, Nevada", dst_key="", cargo="Lumber",
                                                       km=1000, pay=pay, fuel=fuel, wear=1, started_at=end - 20 * HOUR, arrive_at=end, done_at=end if status != "going" else None, status=status), **more))

        print("Results")
        ann, bob, cy = driver("ANN", now - 20 * DAY, paid_to=now - 3 * DAY), driver("BOB", now - 20 * DAY, paid_to=now - 3 * DAY), driver("CY", now - 20 * DAY, paid_to=now - 3 * DAY)
        for i in (ann, bob, cy):
            for k in (2, 1):
                cr.paid(D(i), 1400, now - (3 + 7 * k) * DAY, now - (3 + 7 * (k - 1)) * DAY)
        for k in range(4):
            trip(ann, now - (k + 1) * DAY)
        trip(bob, now - 2 * DAY, pay=900, fuel=400, trouble="breakdown", why="a brake fault", happened=1, cost=300, empty_km=200)
        trip(bob, now - 3 * DAY, pay=0, fuel=100, status="dropped")
        trip(cy, now - 2 * DAY, pay=0, fuel=400, tons=20)
        rows = {r["name"]: r for r in cr.results(now - WEEK, now, now)}
        check(abs(rows["ANN"]["wage"] - 1400) < 1 and abs(rows["ANN"]["net"] - 8600) < 1 and rows["ANN"]["loads"] == 4, "loads less fuel and a week's wage, paid or not yet")
        check(rows["BOB"]["loads"] == 1 and rows["BOB"]["trouble"] == 300 and abs(rows["BOB"]["net"] + 1300) < 1, "trouble and a load given back cost, and only a delivered load counts")
        check(rows["CY"]["own"] == 1 and list(rows)[0] == "ANN", "own cargo is marked; the best is first")
        t = cr.total(now - WEEK, now, now)
        check(t["loads"] == 6 and abs(t["net"] - sum(r["net"] for r in rows.values())) < .05 and cr.total(now - 400 * DAY, now - 300 * DAY) is None, "all together, and nothing for a time without a crew")
        a, b = cr.total(now - WEEK, now - 3 * DAY, now)["wage"], cr.total(now - 3 * DAY, now, now)["wage"]
        check(abs(a + b - t["wage"]) < .05 and abs(b - 1800) < 1, "a wage is spread over its days, so two halves make the whole")

        print("Trucks")
        T = lambda i: next(r for r in fleetplus.fleet_pnl(now - 90 * DAY) if r["id"] == D(i)["truck_id"])  # noqa: E731
        x, y = T(ann), T(bob)
        cost = dict(y["costs"])
        check(x["loads"] == 4 and x["crew_loads"] == 4 and x["revenue"] == 12000 and abs(x["profit"] - (12000 - 2000 - 2800 - 600)) < 1, "a truck's profit has the crew's loads and wages")
        check(cost["Breakdowns on the road"] == 300 and cost["Fuel on loads"] == 500 and y["empty_km"] == 200 and y["loaded_km"] == 1800, "breakdowns, fuel and empty distance too")
        plan = {r["id"]: r for r in profitplan.trucks(now)}
        P = lambda i: plan[D(i)["truck_id"]]  # noqa: E731
        check(P(ann)["loads"] == 4 and P(ann)["verdict"] in ("keep", "sell") and abs(P(ann)["running"] - 5400) < 1, "the Profit Planner judges it by them")
        check(P(cy)["verdict"] == "early" and "own cargo" in P(cy)["why"], "a truck with own cargo isn't called a loser for it")
        idle = driver("IDLE", now - 60 * DAY, paid_to=now - DAY)
        poor = {p["id"]: p for p in cr.poor_trucks(now)}
        check(D(idle)["truck_id"] in poor and "IDLE from the crew has it" in poor[D(idle)["truck_id"]]["why"], "a crew truck standing still is named, with its driver")
        x = trip(idle, now + HOUR, status="going")
        check(D(idle)["truck_id"] not in {p["id"] for p in cr.poor_trucks(now)}, "not while it's on its first load")
        db.ex("DELETE FROM crew_trips WHERE id=?", (x,))
        lone = db.insert("trucks", brand="Mack", model="Anthem", plate="LONE", game="ats", status="active", purchase_price=1, created_at=now - 60 * DAY)
        check(lone not in {p["id"] for p in cr.poor_trucks(now)}, "other trucks are the Profit Planner's business")
        check("4 by the crew" in get(f"/fleet/truck/{D(ann)['truck_id']}") and get("/profit-planner") and "ANN" in get("/insights"), "the truck page, the planner and Insights show it")

        print("Reports")
        key = reports.month_key(now - 1)
        r = reports.month_report(key)
        s, e, _l = reports.month_bounds(key)
        check(r["crew"] and r["crew"]["loads"] == db.val("SELECT COUNT(*) FROM crew_trips WHERE status='delivered' AND done_at>=? AND done_at<?", (s, e)) and r["jt"]["loads"] == 0, "the month has its crew part, and the members' loads stay theirs")
        check('id="crew-month"' in get(f"/reports?month={key}") and 'id="crew-line"' in get(f"/reports/{key}/statement"), "on Reports and the statement")
        csv = get(f"/reports/{key}.csv")
        check("## Crew" in csv and "ANN" in csv and c.get(f"/reports/{key}.xlsx").status_code == 200, "in the CSV and Excel files")
        check('id="crew-month"' not in get("/reports?month=2001-05") and "## Crew" not in get("/reports/2001-05.csv"), "a month without a crew has none")
        economy.post("crew freight", 10, "x")
        check("👷 Crew: 6 loads more" in reports.digest(now=now + 1), "a line in the weekly review")
        check(db.val("SELECT COUNT(*) FROM jobs") == 0, "nothing in the Logbook")

        print("The Crew page")
        pg = get("/crew")
        check('id="crew-results"' in pg and "ANN" in pg and "crew-poor" in pg and 'id="crew-results"' in get("/crew?days=30") and get("/crew?days=x"), "results for the managers, over 7 or 30 days")
        check('id="crew-results"' not in get("/crew", d), "a driver doesn't see them")

        print("The map")
        db.ex("UPDATE crew SET free_at=? WHERE id=?", (now + 5 * HOUR, ann))
        trip(bob, now + 10 * HOUR, status="going", started_at=now - 10 * HOUR)
        spots = {m["name"]: m for m in cr.on_map("ats", now)}
        m, tab = spots["BOB"], __import__("fmpro.cargoroutes", fromlist=["x"])._table("ats")
        w = ct.World()
        den, reno = tab.xy[w.home("ats", "Denver", "Colorado")], tab.xy[w.home("ats", "Reno", "Nevada")]
        check(m["state"] == "driving" and abs(m["x"] - (den[0] + reno[0]) / 2) < 2 and abs(m["z"] - (den[1] + reno[1]) / 2) < 2 and m["part"] == .5, "half the time gone: half way")
        check(.5 > m["heading"] > 0 and m["way"] == [{"x": round(reno[0]), "z": round(reno[1])}] and "10 hours" in m["text"], "heading west, with the way still to go")
        check(spots["ANN"]["state"] == "waiting" and "x" not in spots["ANN"] and "Resting in Denver" in spots["ANN"]["text"], "a resting driver is listed, not drawn")
        db.ex("UPDATE crew_trips SET km=2000, empty_km=1000, src='Reno, Nevada', dst='Denver, Colorado', contract_id=7 WHERE status='going'")
        m = next(m for m in cr.on_map("ats", now - 5 * HOUR) if m["name"] == "BOB")
        check(len(m["way"]) == 2 and abs(m["x"] - (den[0] + reno[0]) / 2) < 2 and m["heading"] < .5, "the empty way to a contract's pickup comes first")
        m = next(m for m in cr.on_map("ats", now + 5 * HOUR) if m["name"] == "BOB")
        check(len(m["way"]) == 1 and m["heading"] > .5, "then the loaded way back")
        db.ex("UPDATE crew_trips SET src='Nowhere, Atlantis' WHERE status='going'")
        m = next(m for m in cr.on_map("ats", now) if m["name"] == "BOB")
        check("x" not in m and m["state"] == "driving", "a city the map doesn't know: listed without a place")
        check(len(c.get("/crew/map?game=ats").get_json()["crew"]) == 4 and c.get("/crew/map?game=ets2").get_json()["crew"] == [] and d.get("/crew/map").status_code == 200, "for its own game, for every member")
        check("crew-card" in get("/map") and "Nobody" not in str(c.get("/api/live/all?game=ats").get_json()["drivers"]) and not c.get("/api/live/all?game=ats").get_json()["drivers"], "not among the members on the road")
        db.set_setting("crew_on", "0")
        check(cr.on_map("ats", now) == [] and get("/crew") and get("/map"), "nobody on the map while the crew is off")
        db.set_setting("crew_on", "1")
        db.ex("DELETE FROM crew_trips WHERE status='going'")

        print("The daily summary")
        noon = dt.datetime.combine(dt.date.today(), dt.time(12)).timestamp()
        db.ex("DELETE FROM crew_trips WHERE done_at>=?", (noon - 12 * HOUR,))
        db.set_setting("crew_summary_day", "")
        check(cr.daily(noon) == "" and not told(), "the first day has nothing to tell")
        trip(ann, noon + HOUR)
        check(cr.daily(noon + 6 * HOUR) == "" and cr.daily(noon + 18 * HOUR) == "", "not twice a day, and not at 6 in the morning")
        text = cr.daily(noon + 20 * HOUR)
        check(told() == [text] and "1 load came in" in text and "Made the most in 7 days: ANN (" in text and "BOB (" in text and "CY (" not in text, "at 8: what came in, who made money and who lost it")
        check("IDLE" in text.split("not worth keeping")[-1] != text, "and the trucks not worth keeping")
        check(cr.daily(noon + 21 * HOUR) == "" and len(told()) == 1, "once a day")
        text = cr.daily(noon + 20 * HOUR + 4 * DAY)
        check("last 4 days" in text and "no loads came in" in text and len(told()) == 2, "after days with the program closed: one summary for all of them")
        db.set_setting("crew_daily", "0")
        check(cr.daily(noon + 20 * HOUR + 5 * DAY) == "" and len(told()) == 2, "off in Settings: none")
        db.set_setting("crew_daily", "1")
        check(cr.daily(noon + 20 * HOUR + 6 * DAY).startswith("📋 Crew, ") and "last" not in told()[-1].split(":")[0], "on again: only the day before")
        for lang in ("de", "pl", "es", "fr"):
            for words in told() + [cr.summary(dt.date.today() - dt.timedelta(days=1), dt.date.today(), noon)]:
                say = tr(words, lang)
                check(not any(x in say for x in (" came ", "wages", "yesterday", "Made the", "Lost money", "worth", "days")), f"{lang}: {say[:150]}")
            db.ex("UPDATE users SET lang=? WHERE id=?", (lang, boss))
            say = [m["text"] for m in c.get("/crew/map?game=ats").get_json()["crew"]]
            check(say and not any("Resting" in x or "Looking" in x or "Waiting" in x for x in say), f"{lang}: on the map: {say[:2]}")
        db.ex("UPDATE users SET lang='en' WHERE id=?", (boss,))
        check('name="crew_daily"' in get("/settings?tab=recruitment"), "the switch is in Settings")

        print("Wages")
        db.ex("DELETE FROM crew_wages")
        db.ex("DELETE FROM ledger WHERE category='crew wages'")
        db.ex("UPDATE crew SET left_at=? WHERE id!=?", (now, ann))
        db.update("crew", ann, paid_to=now - 15 * DAY)
        crew._pay(D(ann), now)
        w = db.one("SELECT * FROM crew_wages")
        check(w["amount"] == 2800 and w["truck_id"] == D(ann)["truck_id"] and abs(w["to_at"] - now + DAY) < 1 and abs(w["from_at"] - now + 15 * DAY) < 1, "a payday is kept with its days and truck")
        crew.let_go(boss, ann, now)
        check(abs(sum(a for i, _t, a in cr.wages(now - 15 * DAY, now + DAY, now)) - 3000) < 1 and abs(db.val("SELECT SUM(amount) FROM ledger WHERE category='crew wages'") + 3000) < 1, "the last days too: the same as in the books")
        db.ex("DROP TABLE crew_wages")
        cr.init()
        check(abs(db.val("SELECT SUM(amount) FROM crew_wages") - 3000) < 1 and db.val("SELECT COUNT(*) FROM crew_wages WHERE crew_id=?", (ann,)) == 2, "a company from before this gets its old paydays from the books")
        cr.init()
        check(db.val("SELECT COUNT(*) FROM crew_wages") == 2, "once")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
