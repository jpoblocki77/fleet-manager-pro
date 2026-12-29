"""Industries: farms, sawmills and wells that make cargo, and factories that work it up (industries.py): a throw-away company.

    python tests/industries_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, bankruptcy, cargomarket as cm, cargoroutes, cashflow, db, economy, income, industries as ind, savemoney, shares  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-ind-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Farm Freight", "FF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        auth.create_user("mia", "Mia", "preview12", "driver")
        auth.create_user("max", "Max", "preview12", "admin")
        page = lambda who=c, u="/industries": who.get(u).get_data(as_text=True)  # noqa: E731
        cash = lambda: round(economy.balance(), 2)  # noqa: E731
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        told = lambda t: db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?", (boss, f"%{t}%"))  # noqa: E731
        lot = lambda good: round(db.val("SELECT SUM(tons) FROM cargo_lots WHERE good=?", (good,), 0) or 0, 4)  # noqa: E731

        def days(n):
            db.ex("UPDATE users SET game_age=game_age+? WHERE id=?", (n * 1440, boss))
            return cm.process()

        print("Off to start")
        check(not ind.enabled() and 'id="ind-off"' in page() and 'href="/industries"' not in page(u="/"), "off, and not in the menu")
        check(not ind.buy(boss, "grain", "ats:denver")[0], "nothing can be bought")
        tab = page(u="/settings?tab=economy")
        check('name="industries_on"' in tab and 'name="industries_price"' in tab, "both settings are on the Economy tab")
        db.set_setting("industries_on", "1")
        db.set_setting("industries_seasons", "0"), db.set_setting("industries_breakdowns", "0")        # their own part below
        check('href="/industries"' in page(u="/") and 'id="ind-buy"' in page() and page().count("data-kind=") == len(ind.SITES), "turned on: in the menu, with every kind of site")
        db.set_setting("cargo_market_on", "0")
        check(not ind.enabled() and "needs the Cargo Market" in page(), "it needs the Cargo Market")
        db.set_setting("cargo_market_on", "1")

        print("Buying")
        days(1)
        al = cm.cities()
        gc = next(k for k, x in al.items() if x["game"] == "ats" and x["stores"]["silo"] and x["stores"]["cold"])
        none = next(k for k, x in al.items() if not x["stores"]["fuel"])
        check(not ind.buy(boss, "well", none)[0] and not ind.buy(boss, "grain", "ats:nowhere")[0] and not ind.buy(boss, "castle", gc)[0] and not ind.buy(boss, "well", gc, "milk")[0], "only a real site, in a city that keeps its cargo")
        ok, msg = ind.buy(boss, "well", next(k for k, x in al.items() if x["stores"]["fuel"]))
        check(not ok and "doesn't have" in msg, "not without the money")
        economy.post("adjustment", 5_000_000, "test money")
        b0 = cash()
        r = post("/industries/buy", {"kind": "grain", "city": gc, "good": "wheat"})
        x = db.one("SELECT * FROM industry_sites")
        check(r.status_code == 302 and x and x["good"] == "wheat" and cash() == b0 - 200_000 and led("site purchase") == -200_000, "a grain farm for $200,000")
        check(not ind.buy(boss, "grain", gc)[0], "one of a kind in a city")
        for who, pw in (("mia", "preview12"), ("max", "preview12")):
            d, dpost = bt.client(c.application)
            dpost("/login", {"username": who, "password": pw})
            n = db.val("SELECT COUNT(*) FROM industry_sites")
            dpost("/industries/buy", {"kind": "orchard", "city": gc}), dpost("/industries/sell", {"site": x["id"]})
            dpost("/industries/switch", {"site": x["id"], "good": "corn"}) if who == "mia" else None
            y = db.one("SELECT * FROM industry_sites")
            check(db.val("SELECT COUNT(*) FROM industry_sites") == n and y["good"] == "wheat" and "Grain farm" in page(d) and "/industries/buy" not in page(d), f"{who} can look, not buy or sell")

        print("Making cargo")
        check(lot("wheat") == 0, "nothing on the day it's bought")
        rate = ind.rate("grain", "wheat")
        days(1)
        check(abs(lot("wheat") - rate) < 0.001 and led("site costs") == -1800, f"a day later {lot('wheat')} t of wheat, for $1,800 of running costs")
        cm.process(), cm.process()
        check(abs(lot("wheat") - rate) < 0.001, "once a day, however often it's looked at")
        db.set_setting("industries_on", "0")
        days(3)
        check(abs(lot("wheat") - rate) < 0.001 and led("site costs") == -1800, "turned off it stands still and costs nothing")
        db.set_setting("industries_on", "1")
        cm.process()
        check(abs(lot("wheat") - rate) < 0.001, "and doesn't catch up")
        days(2)
        check(abs(lot("wheat") - 3 * rate) < 0.001 and db.val("SELECT COUNT(*) FROM cargo_lots") == 1, "two days at once, in the same heap")
        room, sp = ind.yard("grain")["silo"], led("site costs")
        days(10)
        check(abs(lot("wheat") - room) < 0.01 and told("is full") == 1 and "Yard full" in page(), f"it stops at a full yard ({room} t) and says so once")
        days(1)
        check(led("site costs") > sp - 1800 * 11 and told("is full") == 1, "it costs less while it stands still")
        sp = led("site costs")
        days(1)
        check(abs(led("site costs") - sp + 720) < 0.01, "40% of its running costs")

        print("Its cargo on the Cargo Market")
        h = page(u="/cargo-market")
        check("own yard" in h and "Our own" in h and "Give up a unit" not in h, "in storage without rent")
        check(led("storage rent") == 0, "no rent is paid")
        l_, p = db.one("SELECT * FROM cargo_lots"), cm.places()[0]
        check(not cm.give_up(boss, "silo", p["id"])[0], "there's no unit to give up")
        check(not ind.sell(boss, x["id"])[0], "a site with a full yard can't be sold")
        b0 = cash()
        got = cm.sell(boss, l_["id"], 20)
        check(got[0] and cash() > b0 + 1000 and led("cargo stock") == 0 and led("cargo trading") == round(cash() - b0, 2), "sold: all of it is earned")
        with c.application.test_request_context():
            rows = [r for r in cargoroutes.best(cm.process(), "wheat") if r["how"] == "send"]
        near = next(k for k, y in al.items() if y["game"] == "ats" and y["stores"]["silo"] and k != gc)
        check(rows and all(r["game"] == "ats" for r in rows), f"Best routes shows where to haul it ({len(rows)} for wheat)")
        ok, msg = cm.send(boss, l_["id"], 20, near)
        k = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
        check(ok and k and k["source_city_id"] == gc.split(":")[1] and k["source_company"], f"hauled off by contract from {k and k['source_company']}")
        check("being hauled" in page(), "the site's page says so")
        o = db.one("SELECT * FROM cargo_orders")
        cm._put_back(o)
        check(not db.one("SELECT 1 FROM cargo_orders"), "and it can go back into the yard")
        ok, msg = cm.rent(boss, "silo", gc)
        check(ok and cm.room(cm.places()[0], "silo") == cm.ROOM + room, "a rented unit adds to the yard")
        check(cm.give_up(boss, "silo", p["id"])[0] and cm.places(), "given up again, the yard stays")

        print("Something else, and what spoils")
        for y in db.q("SELECT * FROM cargo_lots"):
            cm.sell(boss, y["id"], y["tons"])
        ok, msg = ind.switch(boss, x["id"], "corn")
        check(ok and not ind.switch(boss, x["id"], "milk")[0], msg)
        days(3)
        check(lot("corn") == 0 and "Switching" not in page(), "three days without a harvest")
        days(1)
        check(abs(lot("corn") - ind.rate("grain", "corn")) < 0.001, "then corn comes in")
        check(ind.buy(boss, "orchard", gc)[0], "an orchard next to it")
        days(2)
        fr = db.one("SELECT * FROM cargo_lots WHERE good='fruit'")
        db.ex("UPDATE cargo_lots SET since=since-? WHERE good='fruit'", (2 * 86400,))
        days(1)
        check(fr and db.val("SELECT COUNT(*) FROM cargo_lots WHERE good='fruit'") == 2, "fruit of another real day is kept apart, so it doesn't spoil together")
        db.ex("UPDATE cargo_lots SET since=since-? WHERE good='fruit'", (30 * 86400,))
        cm.process()
        check(lot("fruit") == 0 and told("had to be thrown away.") == 2 and not told("$0 lost"), "spoiled fruit is thrown away")

        print("The money pages")
        v = ind.value()
        check(v == round(.7 * (200_000 + 325_000), 2) and bankruptcy.money()["sites"] == v, "worth 70% of what was paid")
        bv = shares.book_value()
        db.ex("UPDATE industry_sites SET paid=paid*2")
        check(abs(shares.book_value() - bv - v) < 0.02, "it counts in the company's worth")
        db.ex("UPDATE industry_sites SET paid=paid/2")
        check({"site purchase", "site sale", "site costs"} <= set(savemoney.KEPT) and {"site purchase", "site sale"} <= set(cashflow.SKIP) and "site costs" not in cashflow.SKIP and income.kind_of("site sale") == "sales", "a linked save keeps the money, and the forecast counts only the running costs")
        for u in ("/cargo-market", "/cargo-market/routes", "/bankruptcy", "/finance", "/money", "/bills", "/income", "/expenses", "/reports", "/shares", "/mergers"):
            check(c.get(u).status_code in (200, 302), f"{u} opens")

        print("Selling a site")
        for y in db.q("SELECT * FROM cargo_lots"):
            cm.sell(boss, y["id"], y["tons"])
        b0 = cash()
        ok, msg = ind.sell(boss, x["id"])
        check(ok and cash() == b0 + 140_000, msg)
        check(cm.places() and db.val("SELECT COUNT(*) FROM industry_sites") == 1, "the orchard's yard is still there")
        cm.liquidate(), ind.liquidate()
        check(not db.one("SELECT 1 FROM industry_sites") and not cm.places() and led("site sale") == round(140_000 + .7 * 325_000, 2), "bankruptcy sells the rest")
        db.set_setting("industries_price", "50")
        check(ind.price("grain") == 100_000, "half price from Settings")
        db.set_setting("industries_price", "100")

        print("Factories")
        economy.post("adjustment", 5_000_000, "test money")
        db.ex("DELETE FROM notifications")
        usual, cm.price = cm.price, lambda k, d, s=None: float(cm.GOODS[k]["usual"])
        have = lambda good: db.one("SELECT SUM(tons) t, SUM(tons*price) v, COUNT(*) n FROM cargo_lots WHERE good=?", (good,))  # noqa: E731
        try:
            fc = next(k for k, x in al.items() if x["game"] == "ats" and all(ind.stands(x, f) for f in ("mill", "foodplant", "press", "refinery")))
            check(not ind.buy(boss, "refinery", none)[0] and not ind.buy(boss, "mill", fc, "cheese")[0], "only where the city keeps all its cargo, and only what it can make")
            r = post("/industries/buy", {"kind": "mill", "city": fc})
            m = db.one("SELECT * FROM industry_sites")
            check(m and m["good"] == "flour" and "Needs wheat" in page(), "a flour mill, which needs wheat")
            place = cm.places()[0]
            check(cm.room(place, "silo") == ind.yard("mill")["silo"] and cm.room(place, "dry") == ind.yard("mill")["dry"], "its yard has room for wheat and for flour")
            sp = led("site costs")
            days(1)
            check(lot("flour") == 0 and led("site costs") - sp == -480 and not told("ran out"), "without wheat it stands still, for 40% of its costs")
            h = page(u="/cargo-market")
            check(f'name="place" value="{place["id"]}"' in h, "wheat can be bought into its yard without renting storage")
            r = post("/cargo-market/buy", {"good": "wheat", "place": place["id"], "tons": str(round(40 / .00045359237)), "to": "industries"})
            check(r.headers["Location"].endswith("/industries") and abs(have("wheat")["t"] - 40) < .01, "bought from the factory's card, and back to it")
            paid, t0 = have("wheat")["v"], cash()
            days(1)
            fl, w = have("flour"), have("wheat")
            check(abs(fl["t"] - 30.3) < .001 and abs(w["t"] - 9.7) < .01, f"a day later {fl['t']:.1f} t of flour, out of as much wheat")
            check(abs(fl["v"] + w["v"] - paid) < .05 and round(cash() - t0, 2) == -1200, "what the wheat had cost goes along to the flour; only the running costs are paid")
            days(1)
            check(abs(have("flour")["t"] - 40) < .01 and have("flour")["n"] == 1 and not have("wheat")["t"] and abs(have("flour")["v"] - paid) < .05, "the last of the wheat, in the same heap")
            days(1)
            check(told("ran out of wheat") == 1, "it says so when the wheat is gone")
            days(1)
            check(told("ran out of wheat") == 1, "once")
            y, t0 = db.one("SELECT * FROM cargo_lots WHERE good='flour'"), led("cargo trading")
            cm.sell(boss, y["id"], y["tons"])
            check(abs(led("cargo trading") - t0 - (40 * 350 * .94 - paid)) < 1, "sold: the profit is what it brings less what the wheat cost")
            check(ind.buy(boss, "grain", fc, "wheat")[0], "a wheat farm next door")
            days(1)
            check(abs(lot("flour") - 17.4) < .001 and not lot("wheat") and have("flour")["v"] == 0, "its wheat is ground the same day, and cost nothing")
            check("Needs wheat" not in page(), "and the mill isn't shown as waiting for wheat")
            days(3)
            check(abs(lot("flour") - 4 * 17.4) < .001, "three days at once give as much as three days one by one")
            r = post("/industries/stop", {"site": m["id"], "off": "1"})
            days(1)
            check(abs(lot("wheat") - 17.4) < .001 and "Start it again" in page() and not told("mill%full"), "stopped, it leaves the wheat alone")
            post("/industries/stop", {"site": m["id"], "off": "0"})
            days(1)
            check(abs(lot("flour") - 4 * 17.4 - 30.3) < .001, "and it goes on where it was")
            days(30)
            check(abs(lot("flour") - ind.yard("mill")["dry"]) < .01 and told("mill%is full") == 1, "a full yard stops it")
            check(not ind.sell(boss, m["id"])[0], "and it can't be sold like that")
            d, dpost = bt.client(c.application)
            dpost("/login", {"username": "mia", "password": "preview12"})
            dpost("/industries/stop", {"site": m["id"], "off": "1"})
            check(not db.val("SELECT off FROM industry_sites WHERE id=?", (m["id"],)) and "/industries/stop" not in page(d) and "/cargo-market/buy" not in page(d), "a driver can't stop it or buy for it")
            for y in db.q("SELECT * FROM cargo_lots"):
                cm.sell(boss, y["id"], y["tons"])
            for y in db.q("SELECT * FROM industry_sites"):
                assert ind.sell(boss, y["id"])[0]
            check(not cm.places(), "sold, with nothing left behind")
            assert ind.buy(boss, "foodplant", fc)[0]
            pl = cm.places()[0]["id"]
            cm.buy(boss, "flour", 20, pl)
            days(1)
            check(not lot("food") and abs(lot("flour") - 20) < .001 and "Needs vegetable oil" in page(), "a food plant needs both flour and vegetable oil")
            cm.buy(boss, "vegoil", 5, pl)
            days(1)
            check(abs(lot("food") - 9) < .001 and abs(lot("flour") - 13.7) < .001 and abs(lot("vegoil") - 3.2) < .001, "then it makes packaged food")
            sid = db.val("SELECT id FROM industry_sites")
            check(ind.switch(boss, sid, "frozen")[0], "it can make frozen food instead")
            cm.buy(boss, "meat", 19, pl)
            days(4)
            check(abs(lot("frozen") - 7.6) < .001 and abs(lot("meat") - 15.2) < .001, "after three days, with meat out of the same cold storage")
            db.ex("UPDATE cargo_lots SET since=since-? WHERE good='meat'", (200 * 86400,))
            days(1)
            check(abs(lot("frozen") - 7.6) < .001, "what has gone bad isn't used")
            cm.liquidate(), ind.liquidate()
        finally:
            cm.price = usual

        print("Supply runs")
        from fmpro import supplyruns as sr
        usual, cm.price = cm.price, lambda k, d, s=None: float(cm.GOODS[k]["usual"])
        one = lambda q, *a: db.one(q, a)  # noqa: E731
        run = lambda: one("SELECT * FROM supply_runs ORDER BY id DESC LIMIT 1")  # noqa: E731
        order = lambda: one("SELECT * FROM cargo_orders ORDER BY id DESC LIMIT 1")  # noqa: E731
        count = lambda t: db.val(f"SELECT COUNT(*) FROM {t}", (), 0)  # noqa: E731
        opened = lambda: db.q("SELECT * FROM contracts WHERE status='open'")  # noqa: E731

        def at_(city, good):
            return round(db.val("SELECT SUM(l.tons) FROM cargo_lots l JOIN cargo_storage p ON p.id=l.place WHERE p.city_id=? AND l.good=?", (city.split(":")[1], good), 0) or 0, 4)

        def deliver(cid, tons, damage=0.0, who=boss):
            now = time.time()
            j = db.insert("jobs", user_id=who, game="ats", source="telemetry", status="delivered", cargo="Wheat", cargo_id="wheat", cargo_mass=tons * 1000, cargo_damage=damage, started_at=now, finished_at=now, contract_id=cid)
            db.update("contracts", cid, status="completed", job_id=j)
            cm.process()

        try:
            db.ex("DELETE FROM contracts"), db.ex("DELETE FROM notifications")
            fa, fb = [k for k, x in al.items() if x["game"] == "ats" and ind.stands(x, "grain") and ind.stands(x, "mill")][:2]
            assert ind.buy(boss, "grain", fa, "wheat")[0]
            check(not sr.choices(cm.places()) and 'id="ind-runs"' not in page(), "nothing to set up with one city")
            assert ind.buy(boss, "mill", fb)[0]
            pick = sr.choices(cm.places())
            route = f"wheat:ats:{fa.split(':')[1]}:{fb.split(':')[1]}"
            check(pick and pick[0]["value"] == route and pick[0]["uses"] == "flour mill" and route in page(), "a farm's wheat to the mill in another city is offered")
            check(not sr.add(boss, "wheat:ats:nowhere:here")[0] and not sr.add(boss, route, 9)[0], "only from the list, and not too many loads")
            d, dpost = bt.client(c.application)
            dpost("/login", {"username": "mia", "password": "preview12"})
            dpost("/industries/runs/add", {"route": route, "loads": "1"})
            check(not run() and "/industries/runs" not in page(d), "a driver can't set one up")
            post("/industries/runs/add", {"route": route, "loads": "1"})
            check(run() and not order() and "Waiting for a full trailer" in page(), "set up: it waits for a full trailer")
            check(not any(x["value"] == route for x in sr.choices(cm.places())), "and isn't offered twice")
            days(1)
            check(not order() and at_(fa, "wheat") == 17.4, "17.4 t isn't a trailer yet")
            days(1)
            o, k = order(), opened()
            check(o and o["tons"] == 20 and len(k) == 1 and (k[0]["source_city_id"], k[0]["destination_city_id"]) == (fa.split(":")[1], fb.split(":")[1]) and at_(fa, "wheat") == 14.8, "with 34.8 t there, a load of 20 t posts itself")
            pa, pb = (one("SELECT * FROM cargo_storage WHERE city_id=?", x.split(":")[1]) for x in (fa, fb))
            check(cm.coming("silo", pa["id"]) == 20 and cm.coming("silo", pb["id"]) == 20, "it keeps its room at both ends")
            cm.process(), cm.process()
            check(count("cargo_orders") == 1 and len(opened()) == 1, "one at a time")
            check("supply run" in page(u="/cargo-market") and "open in Dispatch" in page(), "both pages show it")
            t0 = led("cargo trading") + led("cargo stock")
            deliver(k[0]["id"], 20, .1)
            check(at_(fb, "wheat") == 18 and run()["trips"] == 1 and run()["moved"] == 18 and told("arrived damaged.") == 1, "delivered with 10% damage: 18 t are in the mill's yard, the rest is gone")
            check(led("cargo trading") + led("cargo stock") == t0, "and no money moved")
            days(1)
            check(lot("flour") == 18 and at_(fb, "wheat") == 0, "the mill grinds it")
            o = order()
            check(o and o["run_id"] == run()["id"] and len(opened()) == 1, "and the next load is posted")
            db.ex("UPDATE contracts SET status='cancelled' WHERE id=?", (opened()[0]["id"],))
            days(1)
            check(count("cargo_orders") == 1 and not opened() and "A load was called off" in page(), "called off in Dispatch, the run waits")
            had = at_(fa, "wheat")
            post("/cargo-market/back", {"order": o["id"]})
            cm.process()
            check(at_(fa, "wheat") + sum(x["tons"] for x in db.q("SELECT tons FROM cargo_orders")) == round(had + 20, 4) and len(opened()) == 1, "put back in the farm's yard, and it goes on")
            post("/industries/runs/stop", {"run": run()["id"]})
            check(not opened() and not order() and at_(fa, "wheat") == round(had + 20, 4), "stopped, its loads are taken out of Dispatch")
            days(1)
            check(not order(), "and no new ones come")
            post("/industries/runs/start", {"run": run()["id"]})
            k = opened()
            check(len(k) == 1, "started again")
            j = db.insert("jobs", user_id=boss, game="ats", source="telemetry", status="in_progress", cargo="Wheat", cargo_id="wheat", cargo_mass=15000, started_at=time.time(), contract_id=k[0]["id"])
            db.update("contracts", k[0]["id"], status="assigned", assigned_user_id=boss, job_id=j)
            ok, msg = sr.change(boss, run()["id"], "stop")
            check(ok and "still on the road" in msg and count("cargo_orders") == 1, "a load on the road isn't called off")
            had = at_(fa, "wheat")
            db.update("jobs", j, status="delivered", finished_at=time.time()), db.update("contracts", k[0]["id"], status="completed")
            cm.process()
            check(at_(fb, "wheat") == 15 and at_(fa, "wheat") == round(had + 5, 4) and not order() and not opened(), "a smaller trailer brings 15 t, and the other 5 are in the yard again")
            check(sr.change(boss, run()["id"], "remove")[0] and not run(), "removed")
            db.ex("DELETE FROM jobs WHERE cargo_id='wheat'")
            mid = db.val("SELECT id FROM users WHERE username='max'")
            ok, msg = sr.add(boss, route, 3, mid)
            days(4)
            k = db.q("SELECT * FROM contracts WHERE status='assigned' AND assigned_user_id=?", (mid,))
            check(ok and len(k) == 3 and count("cargo_orders") == 3, "three at once, all of them for Max")
            check(cm.stock_value() > 0 and abs(cm.stock_value() - sum(x["tons"] * cm.GOODS[x["good"]]["usual"] * .94 for x in db.q("SELECT good, tons FROM cargo_lots UNION ALL SELECT good, tons FROM cargo_orders"))) < 1, "what's under way counts in the company's worth")
            for x in k:
                deliver(x["id"], 20, who=mid)
            ind.stop(boss, db.val("SELECT id FROM industry_sites WHERE kind='mill'"), True)
            for _ in range(14):
                days(1)
                for x in db.q("SELECT id FROM contracts WHERE status='assigned'"):
                    deliver(x["id"], 20, who=mid)
            full = 5 * 30.3
            check(full <= at_(fb, "wheat") < full + 20 and "has enough for now" in page() or "No room in" in page(), f"with the mill stopped it brings five days of wheat ({at_(fb, 'wheat')} t), then waits")
            m0 = count("supply_runs")
            db.set_setting("industries_on", "0")
            days(2)
            check(m0 == 1 and page() and not opened(), "turned off, nothing is posted")
            db.set_setting("industries_on", "1")
            cm.liquidate(), ind.liquidate()
            check(not count("supply_runs") and not cm.places() and not count("cargo_orders"), "a bankruptcy ends the runs")
        finally:
            cm.price = usual

        print("Seasons")
        site = lambda: db.one("SELECT * FROM industry_sites ORDER BY id DESC LIMIT 1")  # noqa: E731
        empty = lambda: db.ex("DELETE FROM cargo_lots")  # noqa: E731
        check(all(abs(sum(v) - 4) < 1e-9 for v in ind.SEASONAL.values()), "a year evens out")
        db.set_setting("industries_seasons", "1")
        while cm.process()["day"] % 56:
            days(1)
        assert ind.buy(boss, "grain", gc, "wheat")[0]
        r, got = ind.rate("grain", "wheat"), []
        for q in range(4):
            days(3)
            check(f"{ind.SEASONS[q][0]}</b><div class=\"small\">now, 11 more days" in page(), f"{ind.SEASONS[q][0].lower()} is marked on the page")
            empty(), days(2)
            got.append(round(lot("wheat") / r / 2, 3))
            days(9), empty()
        check(got == [.8, 1.1, 1.5, .6], f"the harvest follows the seasons: {got}")
        days(12), empty(), days(4)
        check(abs(lot("wheat") - r * (.8 + 3 * 1.1)) < .001, "and a season that changes on the way counts by the day")

        print("Wear, breakdowns and repairs")
        db.set_setting("industries_seasons", "0"), db.set_setting("industries_breakdowns", "1")
        usual_breaks, ind.BREAKS, ind.BREAKS_WORN = (ind.BREAKS, ind.BREAKS_WORN), 0, 0
        try:
            sid = site()["id"]
            check(site()["cond"] == 1 and "doesn't need" in ind.service(boss, sid)[1], "as new, nothing to service")
            empty(), days(3)
            check(abs(site()["cond"] - .97) < 1e-6, "three days of work take 3% off")
            days(20)
            check(site()["cond"] > .93, "a full yard doesn't wear it")
            db.update("industry_sites", sid, cond=.505), empty(), days(1)
            check(told("is worn") == 1 and "breaks down more often" in page(), "below 50% the managers are told")
            days(1)
            check(told("is worn") == 1, "once")
            b0, cost = cash(), ind.service_cost(site())
            d, dpost = bt.client(c.application)
            dpost("/login", {"username": "mia", "password": "preview12"})
            for u in ("service", "repair", "auto", "upgrade"):
                dpost(f"/industries/{u}", {"site": sid, "on": "1", "what": "size"})
                check(cash() == b0 and not site()["auto"] and f"/industries/{u}" not in page(d), f"a driver can't {u}")
            post("/industries/service", {"site": sid})
            check(site()["cond"] == 1 and cash() == round(b0 - cost, 2) and 3500 < cost < 3800, f"a service for ${cost:,.0f} makes it as new")
            ind.BREAKS = 1
            empty(), days(1)
            made = lot("wheat")
            check(site()["broken"] == 1 and abs(made - r) < .001 and told("broke down") == 1 and "Repair it" in page() and "Broken down" in page(), "it breaks down in the evening")
            sp = led("site costs")
            days(5)
            check(lot("wheat") == made and told("broke down") == 1 and abs(led("site costs") - sp + 5 * 720) < .01, "and stands still, at 40% of its running costs")
            check(not ind.repair(boss, 99999)[0], "no repair for a site that isn't there")
            ind.BREAKS, b0 = 0, cash()
            post("/industries/repair", {"site": sid})
            check(cash() == b0 - 3060 and not site()["broken"] and "Being repaired" in page() and not ind.repair(boss, sid)[0], "repaired for $3,060")
            days(2)
            check(lot("wheat") == made, "that takes two game days")
            days(1)
            check(abs(lot("wheat") - made - r) < .001, "then it works again")
            ind.BREAKS = 1
            empty(), days(1)
            b0 = cash()
            post("/industries/auto", {"site": sid, "on": "1"})
            check(site()["auto"] and not site()["broken"] and cash() == b0 - 3060, "automatic repairs start with the one that's due")
            fix = led("site repairs")
            empty(), days(9)                             # two days off, then break, two off, ...
            check(led("site repairs") == fix - 3 * 3060 and abs(lot("wheat") - 3 * r) < .001 and told("being repaired for") >= 1, "nine days at once: three days of work and three repairs")
            ind.BREAKS = 0
            days(2), db.update("industry_sites", sid, cond=.605), empty()
            fix = led("site repairs")
            days(1)
            check(site()["cond"] == 1 and led("site repairs") < fix, "and it's serviced below 60%")
            db.set_setting("industries_breakdowns", "0")
            db.update("industry_sites", sid, broken=1), empty(), days(1)
            check(abs(lot("wheat") - r) < .001 and "Condition" not in page() and "Broken down" not in page(), "turned off, nothing is broken")
            db.set_setting("industries_breakdowns", "1")
            db.update("industry_sites", sid, broken=0, auto=0)

            print("Upgrades")
            b0, w0 = cash(), ind.value()
            post("/industries/upgrade", {"site": sid, "what": "size"})
            check(site()["size"] == 1 and cash() == b0 - 40_000 and led("site upgrade") == -40_000 and ind.value() == w0 + 28_000, "bigger for $40,000, and the company's worth goes up with it")
            empty(), days(1)
            sp = led("site costs")
            check(abs(lot("wheat") - r * 1.25) < .11, f"it makes {lot('wheat')} t instead of {r}")
            days(1)
            check(abs(led("site costs") - sp + 2250) < .01, "for 25% more running costs")
            check(ind.upgrade(boss, sid, "size")[0] and not ind.upgrade(boss, sid, "size")[0] and not ind.upgrade(boss, sid, "paid")[0], "twice at most, and only what's for sale")
            before = cm.room(cm.places()[0], "silo")
            assert ind.upgrade(boss, sid, "store")[0]
            check(abs(cm.room(cm.places()[0], "silo") / before - 8 / 5) < .001, "a bigger yard holds eight days")
            assert ind.upgrade(boss, sid, "care")[0]
            db.update("industry_sites", sid, cond=1), empty(), days(4)
            check(abs(site()["cond"] - .98) < 1e-6, "sturdier equipment wears half as fast")
            empty(), cm.tidy()
            b0, w0 = cash(), ind.back(site())
            check(ind.sell(boss, sid)[0] and cash() == round(b0 + w0, 2), "sold, upgrades included")
            ind.buy(boss, "mill", fb), ind.upgrade(boss, site()["id"], "size")
            check(abs(ind.needs("mill", "flour", 1)["wheat"] / ind.needs("mill", "flour")["wheat"] - 1.25) < .01 and cm._wt(ind.needs("mill", "flour", 1)["wheat"]) in page(), "a bigger mill needs more wheat")
            db.ex("DELETE FROM industry_sites"), cm.tidy()
        finally:
            ind.BREAKS, ind.BREAKS_WORN = usual_breaks

        print("A pretend year, sold in the yard every other day, with seasons, breakdowns and automatic repairs")
        db.set_setting("industries_seasons", "1")
        db.ex("DELETE FROM ledger WHERE category LIKE 'site%' OR category LIKE 'cargo%'")
        economy.post("adjustment", 9_000_000, "test money")
        for key, k_ in ind.SITES.items():
            city = next(k for k, y in al.items() if ind.stands(y, key))
            assert ind.buy(boss, key, city)[0]
            sid, start, t0 = db.val("SELECT MAX(id) FROM industry_sites"), cash(), time.time()
            db.update("industry_sites", sid, auto=1)
            for _ in range(182):
                if k_["factory"]:                        # two days of what it needs, at the market's price
                    for g, t in ind.needs(key, k_["goods"][0]).items():
                        s_ = cm.process()
                        got = cm.buy(boss, g, min(max(1, 2 * t - lot(g)), cm.offered(g, s_["day"], s_["seed"]) - cm.bought(g, s_["day"])), cm.places()[0]["id"], slack=.001)
                        assert got[0], got
                days(2)
                for y in db.q("SELECT * FROM cargo_lots WHERE user_id IS NULL"):
                    cm.sell(boss, y["id"], y["tons"])
            for y in db.q("SELECT * FROM cargo_lots"):
                cm.sell(boss, y["id"], y["tons"])
            net = (cash() - start) / 364
            pay = ind.price(key) / net
            fixes, runs = (db.val("SELECT SUM(amount) FROM ledger WHERE category=? AND description LIKE ?", (cat, f"{k_['name']} in %"), 0) for cat in ("site repairs", "site costs"))
            print(f"       repairs {fixes / runs:.1%} of running costs, {k_['name']}: {net:,.0f} a game day, pays for itself in {pay:.0f} game days ({time.time() - t0:.1f} s)")
            check((45 < pay < 250) if k_["factory"] else (60 < pay < 160), f"{k_['name']}: about 100 days")
            assert ind.sell(boss, sid)[0]
    finally:
        try:
            db.conn().close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
