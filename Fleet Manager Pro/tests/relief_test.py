"""Relief loads for World Events: the drive, its loads in Dispatch, the goal and its bonus (fmpro/relief.py).

    python tests/relief_test.py
"""
import json
import os
import random
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
os.environ["FMP_NO_TRAY"] = "1"

import buyout_test as bt  # noqa: E402
from fmpro import bigprojects as bp, cargomarket as cm, companyrep, contracts, db, economy, gametime, i18n, relief, savemoney, worldevents as we  # noqa: E402

DAY = gametime.DAY
FAILS = []


def check(ok, what):
    print(("  ok   " if ok else "  FAIL ") + what)
    if not ok:
        FAILS.append(what)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-relief-")
    rng = random.Random(5)
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Relief Freight", "RF")
        boss, now = db.val("SELECT id FROM users WHERE role='owner'"), time.time()
        page = lambda u: c.get(u, follow_redirects=True).get_data(as_text=True)  # noqa: E731
        notes = lambda: [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? ORDER BY id", (boss,))]  # noqa: E731
        one = lambda e: db.one("SELECT * FROM relief WHERE event_id=?", (e,))  # noqa: E731
        loads = lambda e, st="open": db.q("SELECT c.* FROM contracts c JOIN relief_loads l ON l.contract_id=c.id WHERE l.event_id=? AND c.status=? ORDER BY c.id", (e, st))  # noqa: E731
        M = 100 * DAY

        def row(table, **have):
            """A row with 1 in whatever else it can't do without."""
            need = {r[1]: 1 for r in db.conn().execute(f"PRAGMA table_info({table})") if r[3] and r[4] is None and not r[5]}  # nosec B608
            return db.insert(table, **{**need, **have})

        def clock(m):
            cm.state()
            db.ex("UPDATE cargo_market SET minute=?", (float(m),))

        def go():
            we.process(rng)

        def event(kind, places=None, game="ats", strength=2, start=-1, end=4, over=6, stage="on", **more):
            e = we.post(game, 1, M, rng, kind)
            db.update("world_events", e, forecast=strength, strength=strength, start_min=M + start * DAY, end_min=M + end * DAY, over_min=M + over * DAY, stage=stage, on_at=now,
                      **({"places": json.dumps(places)} if places else {}), **more)
            return e

        def drive(x, status="delivered"):
            j = db.insert("jobs", user_id=boss, game=x["game"], status=status, cargo=x["cargo"], source_city=x["source_city"], destination_city=x["destination_city"], revenue=2000, income=2000,
                          driven_km=900, planned_km=900, started_at=now, finished_at=now, contract_id=x["id"])
            db.update("contracts", x["id"], job_id=j, status="completed", assigned_user_id=boss, completed_at=now)
            if status == "delivered":
                economy.settle_job(j)
            return j

        clock(M)
        db.set_setting("weather_on", "0"), db.set_setting("market_on", "0")
        for g in ("ats", "ets2"):
            for b in "01":
                db.set_setting(f"world_quiet_{g}_{b}", "999999:0.5")

        print("the cargo")
        lists = cm._lists()["projects"]
        check(all(ids[g] in lists[g] and lists[g][ids[g]]["in"] and lists[g][ids[g]]["out"] for ids in relief.CARGO.values() for g in ids), "every supply has companies that ship it and take it in")
        check(all(any(g in relief.CARGO[n] for n in needs) for needs in relief.NEEDS.values() for g in ("ats", "ets2")) and set(relief.NEEDS) == {k for k, v in we.KINDS.items() if v["big"]}, "every bad event needs something in both games")

        print("off, and only when it starts")
        storm = event("hurricane", ["Texas", "Louisiana"], stage="warning", start=1)
        go()
        check(not one(storm) and not db.val("SELECT COUNT(*) FROM contracts"), "nothing while World Events is off")
        db.set_setting("world_events_on", "1")
        go()
        check(not one(storm), "nothing for a warning")
        db.set_setting("world_relief_on", "0")
        db.update("world_events", storm, stage="on", start_min=M - DAY)
        go()
        check(not one(storm), "nor with relief loads turned off")
        db.set_setting("world_relief_on", "1")

        print("a drive")
        n = len(notes())
        go()
        r, wait = one(storm), loads(storm)
        area = {x["city"] for p in ("Texas", "Louisiana") for x in we._by_region("ats")[p]}
        check(r and r["goal"] == 5 and r["status"] == "going" and r["bonus"] >= 500, "a strong one: 5 loads, and a bonus for the goal")
        check(len(wait) == 3 and len({x["cargo_id"] for x in wait}) == 3 and all(x["destination_city"] in area and x["source_city"] not in area and x["bonus"] >= 150 and x["source_company"] and x["destination_company"] for x in wait), "3 of them wait in Dispatch, of different supplies, into the area, each with its own bonus")
        check(len(notes()) == n + 1 and "Relief loads needed: Hurricane in Texas, Louisiana. 5 loads" in notes()[-1], "everyone hears about it once")
        go()
        check(len(loads(storm)) == 3 and len(notes()) == n + 1, "and looking again changes nothing")
        html = page("/world-events")
        check("0 of 5 delivered" in html and "In Dispatch: 3" in html and "Stop relief loads" in html, "the event's card shows it")
        html = page("/dispatch")
        check("Relief load:" in html and "0 of 5 loads made it" in html, "and Dispatch says what they're for")

        print("hauling")
        x = loads(storm)[0]
        j = drive(x)
        check(db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND category='contract bonus'", (j,)) == x["bonus"] and db.val("SELECT amount FROM ledger WHERE job_id=? AND category='event pay'", (j,)) == 480, "a delivered one pays its bonus, on top of the event's own pay")
        go()
        check(one(storm)["done"] == 1 and len(loads(storm)) == 3, "it counts, and the next one is posted")
        go()
        check(one(storm)["done"] == 1, "once")
        x = loads(storm)[0]
        said = post("/dispatch/%d/cancel" % x["id"], {}).get_data(as_text=True) or page("/dispatch")
        said += page("/dispatch")
        check(db.val("SELECT status FROM contracts WHERE id=?", (x["id"],)) == "cancelled" and "another one is posted in its place" in said, "cancelling one says another comes")
        go()
        check(len(loads(storm)) == 3 and one(storm)["done"] == 1, "so another takes its place")
        db.update("contracts", x["id"], status="open")
        go()
        check(len(loads(storm)) == 4 == 5 - one(storm)["done"], "opening it again never makes more than the goal needs")
        ok, _msg = relief.stop(storm, True, boss)
        go()
        check(ok and not loads(storm) and "Stopped: no loads are posted." in page("/world-events"), "stopped: Dispatch is empty")
        relief.stop(storm, False, boss)
        check(len(loads(storm)) == 3, "and started again")
        db.set_setting("world_events_on", "0")
        k = drive(loads(storm)[0], "in_progress")
        go()
        check(len(loads(storm)) == 2 and one(storm)["status"] == "going", "turned off meanwhile: no new ones")
        db.update("jobs", k, status="delivered")
        go()
        check(one(storm)["done"] == 2, "but one that was on the road counts")
        db.set_setting("world_events_on", "1")

        print("the goal")
        rep, xp = companyrep.score("ats"), db.val("SELECT xp FROM users WHERE id=?", (boss,))
        n = len(notes())
        while one(storm)["status"] == "going" and one(storm)["done"] < 5:
            go()
            left = 5 - one(storm)["done"]
            if one(storm)["status"] == "going":
                check(len(loads(storm)) == min(3, left), f"{left} to go: {min(3, left)} wait")
                y = loads(storm)[0]
                db.update("contracts", y["id"], status="completed", assigned_user_id=boss, job_id=db.insert("jobs", user_id=boss, game="ats", status="delivered", cargo=y["cargo"], source_city=y["source_city"], destination_city=y["destination_city"], started_at=now, finished_at=now))
                go()
        check(one(storm)["status"] == "done" and not loads(storm), "reached: nothing is left in Dispatch")
        paid = db.q("SELECT amount FROM ledger WHERE category='relief bonus'")
        go()
        check([p["amount"] for p in paid] == [one(storm)["bonus"]] == [p["amount"] for p in db.q("SELECT amount FROM ledger WHERE category='relief bonus'")] and {"relief bonus"} <= set(savemoney.KEPT) & set(savemoney.EARNED), "its bonus is paid once, and a linked save keeps it")
        check(companyrep.score("ats") - rep == relief.REP, "the delivery reputation goes up")
        check(db.val("SELECT xp FROM users WHERE id=?", (boss,)) >= xp + relief.XP, "and whoever hauled gets XP")
        check(db.val("SELECT 1 FROM user_achievements WHERE user_id=? AND code='relief_3'", (boss,)), "3 relief loads earn Helping Hand")
        last = [t for t in notes()[n:] if "goal reached" in t]
        check(len(last) == 1 and "reputation went up" in last[0], "one message says so")
        html = page("/world-events")
        check("Goal reached" in html and "Hauled by" in html, "the card thanks the drivers by name")
        check(all(i18n.tr(last[0], g) != last[0] and "Hurricane" not in i18n.tr(last[0], g) for g in ("de", "pl", "es", "fr")), "in every language")

        print("a port after a strike")
        port = event("strike", ["Houston", "Texas"], city_id="houston", strength=3)
        go()
        check(not one(port), "nothing while the port is shut")
        db.update("world_events", port, stage="recovery", end_min=M - DAY, over_min=M + 3 * DAY, recovery_at=now)
        go()
        check(one(port)["goal"] == 5 and all(x["source_city"] == "Houston" and x["destination_city"] != "Houston" for x in loads(port)) and len(loads(port)) == 3, "once it opens, its cargo has to go out")

        print("out of time")
        x, y = loads(port)[:2]
        k = drive(x, "in_progress")
        db.update("contracts", y["id"], status="assigned", assigned_user_id=boss)
        clock(M + 4 * DAY), go()
        check(one(port)["status"] == "going" and not loads(port), "a load on the road is waited for, the others are taken back")
        db.update("jobs", k, status="delivered")
        n = len(notes())
        go()
        r = one(port)
        check(r["status"] == "missed" and r["done"] == 1 and any("1 of 5 loads made it" in t for t in notes()[n:]) and db.val("SELECT status FROM contracts WHERE id=?", (y["id"],)) == "cancelled", "then it ends, with nothing lost")
        check(db.val("SELECT COUNT(*) FROM ledger WHERE category='relief bonus'") == 1, "and no bonus")
        check("1 / 5" in page("/world-events") or "1 of 5 delivered" in page("/world-events"), "it's in the list")

        print("the crew, and too late to begin")
        clock(M)
        late = event("fuel", ["Nevada"], over=.5)
        go()
        check(not one(late), "an event that's nearly over needs none")
        db.ex("UPDATE world_events SET stage='over'")
        cold = event("cold", ["Montana", "Idaho"], strength=1)
        go()
        x = loads(cold)[0]
        d = row("crew", name="Pat Crew")
        row("crew_trips", crew_id=d, contract_id=x["id"], name="Pat Crew", status="delivered", tons=20, damage=0, arrive_at=now)
        db.update("contracts", x["id"], status="completed", crew_id=d)
        go()
        check(one(cold)["done"] == 1 and relief.of(cold)["who"] == [("Pat Crew", 1)], "a load a crew driver brought counts too")

        print("Distances from the save, outside a page (an event starts from the telemetry loop)")
        from flask import has_app_context
        from fmpro import distance, nextload, savegame
        km, asked = {("a", "b"): 123}, []
        swap = {(savegame, "list_profiles"): lambda g, dirs=None: asked.append((g, dirs)) or [{"dir": "P"}],
                (savemoney, "newest_save"): lambda _d: {"path": "S", "mtime": 1}, (nextload, "offers_from_save"): lambda _p: [1],
                (nextload, "_pairs"): lambda _g, _o, ids=False: km}
        real = {k: getattr(*k) for k in swap}
        kept, app.config["SAVE_DIRS"] = app.config.get("SAVE_DIRS"), {"ats": ["mine"]}
        try:
            for k, f in swap.items():
                setattr(*k, f)
            nextload._pair_cache.clear()
            check(not has_app_context() and distance.Table("ats").save == km and asked[-1] == ("ats", {"ats": ["mine"]}), "the save's road distances are found there too, in the app's own save folders")
        finally:
            for k, f in real.items():
                setattr(*k, f)
            app.config["SAVE_DIRS"] = kept
            nextload._pair_cache.clear()
        t = distance.Table("ats")
        t.xy, t.per, t.links, t.ways = {"a": (0, 0), "b": (700, 0)}, 1.0, {"a": {"x": 4300.0}, "x": {"a": 4300.0, "b": 2800.0}, "b": {"x": 2800.0}}, {}
        check(t.estimate("a", "b") == (700.0, "map"), "one odd job offer doesn't double a route")
        t.links["a"]["y"], t.links["y"], t.links["b"]["y"], t.ways = 2000.0, {"a": 2000.0, "b": 1100.0}, 1100.0, {}
        check(t.estimate("a", "b") == (900.0, "map"), "two that agree do lengthen it")

        print("Euro Truck Simulator 2")
        db.insert("trucks", brand="Volvo", model="FH", plate="E2", game="ets2", created_at=now)
        e2 = event("flood", ["Poland", "Germany"], game="ets2", strength=1)
        go()
        check(one(e2)["goal"] == 3 and len(loads(e2)) == 3 and all(x["game"] == "ets2" for x in loads(e2)), "the same there")
        none = [k for k in relief.NEEDS["strike"] if not relief.CARGO[k]]
        cities, at, _names = bp._places("ets2")
        ports = [p for p in we._spots("ets2", "strike") if not any(at.get(p[0], set()) & set(lists["ets2"][relief.CARGO[k]["ets2"]]["out"]) for k in relief.NEEDS["strike"])]
        check(not none and not ports, "every port has something to send")
        check(not contracts.paid(x["id"]), "no bonus is paid for a load nobody hauled")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
