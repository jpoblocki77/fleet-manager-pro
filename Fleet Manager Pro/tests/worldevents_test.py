"""World Events: the events, their stages, the page, the Fleet Map, the in-game calendar, and what they do to pay and prices (fmpro/worldevents.py).

    python tests/worldevents_test.py
"""
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, brokers, cargomarket as cm, compliance_views as cv, db, economy, fuel_prices as fp, i18n, market, nextload, savemoney, trips, worldevents as we  # noqa: E402

FAILS = []
DAY = 1440


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-world-")
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "News Freight", "NF")
        boss, now, rng = db.val("SELECT id FROM users WHERE role='owner'"), time.time(), random.Random(3)
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        d, dpost = bt.client(app)
        dpost("/login", {"username": "mia", "password": "preview12"})
        db.insert("trucks", brand="Volvo", model="VNL", plate="A1", game="ats", status="active", purchase_price=1, created_at=now)      # ATS only
        page = lambda url, who=c: " ".join(who.get(url).get_data(as_text=True).split())  # noqa: E731
        clock = lambda m: db.ex("UPDATE cargo_market SET minute=?", (float(m),))  # noqa: E731
        minute = lambda: cm.state()["minute"]  # noqa: E731
        notes = lambda uid=boss: [n["text"] for n in db.q("SELECT text FROM notifications WHERE user_id=? AND link='/world-events' ORDER BY id", (uid,))]  # noqa: E731
        count = lambda: db.val("SELECT COUNT(*) FROM world_events", (), 0)  # noqa: E731
        one = lambda e: db.one("SELECT * FROM world_events WHERE id=?", (e,))  # noqa: E731

        led = lambda j: round(db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND category='event pay'", (j,), 0) or 0, 2)  # noqa: E731

        def wipe():
            db.ex("DELETE FROM world_events"), db.ex("DELETE FROM notifications"), db.ex("DELETE FROM settings WHERE key LIKE 'world_quiet_%'")

        print("off")
        we.process(rng)
        check(count() == 0 and "World Events is off" in page("/world-events") and 'href="/world-events"' in page("/"), "nothing happens while it's off, and the Owner can find the page")
        check('href="/world-events"' not in page("/", d), "a driver has no link to it")
        check("world_events_on" in page("/settings?tab=recruitment"), "the switch is in Settings")
        post("/settings", {"tab": "recruitment", "has_world_events_on": "1", "world_events_on": "1", "world_events_often": "often"})
        check(db.setting("world_events_on") == "1" and db.setting("world_events_often") == "often", "the Owner turns it on")
        check('href="/world-events"' in page("/", d) and "All quiet" in page("/world-events", d), "then a driver sees it")

        print("where")
        for game in ("ats", "ets2"):
            if game == "ets2":
                db.insert("trucks", brand="Volvo", model="FH", plate="E1", game="ets2", status="active", purchase_price=1, created_at=now)
            known = {x["region"] for x in cm.cities().values() if x["game"] == game}
            for kind, k in we.KINDS.items():
                spots = we._spots(game, kind)
                if kind == "hurricane" and game == "ets2":
                    check(not spots, "no hurricanes in Europe")
                    continue
                check(len(spots) >= (1 if kind == "volcano" else 2) and all((s if isinstance(s, str) else s[2]) in known for s in spots), f"{game} {kind}: {len(spots)} places it can hit, all in the game")
        ports = [s[1] for s in we._spots("ats", "strike")]
        check("Houston" in ports and "Denver" not in ports, "a port strike needs a port, not an airport")
        near = we._neighbours("ats", "Texas", we._spots("ats", "hurricane"), 3)
        check(near[:2] == ["Texas", "Louisiana"], f"a hurricane in Texas takes its neighbour: {near}")

        print("the months")
        real = we._month
        for month, no, yes in ((1, {"hurricane", "wildfire", "harvest", "tornado"}, "blizzard"), (8, {"cold", "blizzard"}, "tornado")):
            we._month = lambda g, m=month: m
            got = {one(we.post("ats", b, 0, rng))["kind"] for b in (1, 0) for _ in range(80)}
            check(not got & no and yes in got, f"month {month}: {sorted(got)}")
        we._month = real
        db.ex("DELETE FROM trucks WHERE game='ets2'")
        wipe()

        print("one after the other")
        db.set_setting("world_events_often", "normal")
        start = minute()
        we.process(rng)
        check(count() == 0, "not in the same minute it's turned on")
        clock(start + .6 * DAY)
        we.process(rng), we.process(rng)
        e = db.one("SELECT * FROM world_events")
        check(count() == 1 and e["big"] == 1 and e["game"] == "ats" and e["stage"] == "warning", "a big one comes within the first day, once")
        check(len(notes()) == 1 == len(notes(mia)) and we.area(e) in notes()[0], f"everyone hears it: {notes()[0]}")
        most, starts, day = {0: 0, 1: 0}, [], 0
        for day in range(1, 240):
            clock(start + day * DAY)
            we.process(rng)
            for b in (0, 1):
                most[b] = max(most[b], db.val("SELECT COUNT(*) FROM world_events WHERE big=? AND stage IN ('warning','on','recovery')", (b,), 0))
        starts = [r["said_min"] / DAY for r in db.q("SELECT said_min FROM world_events WHERE big=1 ORDER BY id")]
        every = (starts[-1] - starts[0]) / (len(starts) - 1)
        small = db.val("SELECT COUNT(*) FROM world_events WHERE big=0", (), 0)
        check(most == {0: 1, 1: 1}, "never two big ones at once, and one small one beside it")
        check(10 <= every <= 15 and small >= 8, f"normal: a big one every {every:.1f} game days, {small} small ones in 240")
        kinds = [r["kind"] for r in db.q("SELECT kind FROM world_events WHERE big=1 ORDER BY id")]
        check(all(a != b for a, b in zip(kinds, kinds[1:])), "never the same kind twice in a row")
        rows = db.q("SELECT * FROM world_events")
        check(all(DAY <= r["start_min"] - r["said_min"] <= 2 * DAY and (1.9 if r["strength"] else .9) * DAY <= r["end_min"] - r["start_min"] <= 8.1 * DAY for r in rows), "a warning of 1 to 2 days, then 2 to 8 days")
        check(0 < sum(r["strength"] < r["forecast"] for r in rows if r["big"]) < len(starts) and all(r["strength"] == r["forecast"] for r in rows if not r["big"]), "some warnings are too dark, good news never is")

        print("its stages")
        wipe(), clock(5000)
        db.set_setting("world_quiet_ats_0", "999999:0.5")     # opening the page moves events on too: no small one may turn up by chance
        eid = we.post("ats", 1, 5000, rng, "fuel")
        db.update("world_events", eid, forecast=2, strength=2, places='["Texas", "Oklahoma"]', start_min=5000 + 1.5 * DAY, end_min=5000 + 6 * DAY, over_min=5000 + 8.5 * DAY)
        html = page("/world-events")
        check("Starts within 2 game days" in html and "Texas, Oklahoma" in html and "Strong" in html and "Houston" in html and "On the way" in html, "the card says where, how strong and when")
        clock(5000 + 2 * DAY), we.process(rng)
        check(one(eid)["stage"] == "on" and "Ends within 4 game days" in page("/world-events") and notes()[-1] == "⛽ Fuel is short in Texas, Oklahoma.", "it starts")
        clock(5000 + 7 * DAY), we.process(rng)
        check(one(eid)["stage"] == "recovery" and len(notes()) == 1 and "Back to normal within 2 game days" in page("/world-events"), "it eases off, without a message")
        clock(5000 + 9 * DAY), we.process(rng)
        html = page("/world-events")
        check(one(eid)["stage"] == "over" and "again" in notes()[1] and "Earlier events" in html and "Today" in html, "it's over, and in the list of earlier ones")

        wipe(), clock(5000)
        eid = we.post("ats", 1, 5000, rng, "cold")
        db.update("world_events", eid, forecast=3, strength=1, places='["Montana", "Idaho", "Wyoming"]')
        check("Severe" in page("/world-events"), "a warning shows the forecast, not what it will be")
        clock(5000 + 2.01 * DAY), we.process(rng)
        check(we.area(one(eid)) == "Montana" and "weaker than expected" in page("/world-events"), "a milder one hits a smaller area")
        wipe(), clock(5000)
        eid = we.post("ats", 1, 5000, rng, "strike")
        db.update("world_events", eid, forecast=1, strength=0)
        clock(5000 + 2.01 * DAY), we.process(rng)
        check(one(eid)["stage"] == "calm" and "There is no strike" in notes()[-1] and "Came to nothing" in page("/world-events") and not we.live(), "a false alarm")
        wipe(), clock(5000)
        eid = we.post("ats", 1, 5000, rng, "flood")
        db.update("world_events", eid, strength=2, forecast=2)
        clock(5000 + 60 * DAY), db.set_setting("world_events_often", "rare"), we.process(rng)
        check(one(eid)["stage"] == "over" and len(notes()) in (1, 2), "a clock that jumps gives one message, not three")

        print("the map and the calendar")
        wipe(), clock(5000)
        db.set_setting("world_quiet_ats_1", "999999:0.5"), db.set_setting("world_quiet_ats_0", "999999:0.5")
        eid = we.post("ats", 1, 5000, rng, "wildfire")
        db.update("world_events", eid, forecast=2, strength=2, places='["California", "Nevada"]', start_min=5000 + 1.5 * DAY)
        sid = we.post("ats", 1, 5000, rng, "strike")
        a = we.on_map("ats")
        check(len(a) == 3 and all(we.SPREAD[0] * .6 <= x["r"] <= we.SPREAD[1] for x in a) and min(x["x"] for x in a) < -50_000, "a circle for each region and one for the port")
        check(we.on_map("ets2") == [], "nothing on the other game's map")
        html, data = page("/map?game=ats"), d.get("/world-events/map?game=ats").get_json()
        check('"areas":' not in html and "Wildfire" in html and "California, Nevada" in html and len(data["areas"]) == 3 and "Wildfire" in data["html"], "the Fleet Map shows them, for a driver too")
        cv._now_min, old = (lambda uid, game=None: 40 * DAY), cv._now_min
        try:
            got = [x for x in cv.load_deadlines(boss, "ats", 40 * DAY) if x.get("event")]
            check(len(got) == 2 and got[0]["event"] == "starts" and any(x["min"] == int(41.5 * DAY) for x in got), "the Owner's calendar has the day each one starts")
            check(not [x for x in cv.load_deadlines(mia, "ats", 40 * DAY) if x.get("event")], "a driver's own calendar runs on another clock, so not there")
        finally:
            cv._now_min = old
        db.insert("jobs", user_id=boss, game="ats", status="delivered", cargo="X", source_city="a", destination_city="b", started_at=now, finished_at=now, game_time_start=40 * DAY, game_time_end=40 * DAY)
        home = page("/")
        if "In the game it" in home:
            check(re.search(r"Wildfire</a> starts \d\d:\d\d <span class=\"muted\">\(California, Nevada\)", home) is not None, "and the dashboard shows it")
        else:
            check(cv.game_calendar(boss, "ats") is None, "no calendar on the dashboard without a game clock")

        print("languages")
        lost = []
        for lang in ("de", "pl", "es", "fr"):
            for kind, k in we.KINDS.items():
                e = {"kind": kind, "places": '["Texas", "Ohio"]'}
                for text in [k["name"], *k["tips"]] + [t for s in ("warning", "on", "recovery", "over", "calm") if s in k for t in (we.says(e, s), *([f"{k['icon']} {we.says(e, s)}"] if s != "recovery" else []))]:
                    got = i18n.tr(text, lang)
                    if got == text or ("Texas" in text and "Texas, Ohio" not in got):
                        lost.append((lang, text, got))
        check(not lost, f"every message in four languages {lost[:3]}")
        db.ex("UPDATE users SET lang='de' WHERE id=?", (boss,))
        html = page("/world-events")
        check("Weltereignisse" in html and "Waldbrand" in html and "Beginnt innerhalb von 2 Spieltagen" in html, "the page in German")

        print("what they change")
        wipe()
        db.ex("UPDATE users SET lang='en' WHERE id=?", (boss,))
        db.set_setting("market_on", "0"), db.set_setting("weather_on", "0"), db.set_setting("cargo_market_on", "1")
        seed, M = cm.state()["seed"], 100 * DAY
        clock(M)
        base = {k: cm.price(k, 100, seed) for k in cm.GOODS}
        old_price = fp.prices("ats")["Texas"]
        db.set_setting("world_quiet_ats_1", "999999:0.5"), db.set_setting("world_quiet_ats_0", "999999:0.5")

        def event(kind, places=None, strength=3, start=-2, end=4, over=6, stage="on", **more):
            e = we.post("ats", we.KINDS[kind]["big"], cm.state()["minute"], rng, kind)
            db.update("world_events", e, forecast=strength, strength=strength, start_min=M + start * DAY, end_min=M + end * DAY, over_min=M + over * DAY, stage=stage,
                      on_at=now - 5000 if stage != "warning" else None, **({"places": json.dumps(places)} if places else {}), **more)
            return e

        def load(a, b, **k):
            j = db.insert("jobs", **{**dict(user_id=mia, game="ats", status="delivered", cargo="Gravel", source_city=a, destination_city=b, revenue=1000, income=1000, driven_km=300, planned_km=300,
                                            started_at=now - 3000, finished_at=now), **k})
            return j, we.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (j,)))

        soon = event("fuel", ["Texas"], stage="warning", start=1, end=5)
        check(fp.prices("ats")["Texas"] == old_price and cm.price("diesel", 100, seed) == base["diesel"] and load("Houston", "Denver")[1] == 0, "a warning changes nothing yet")
        html = page("/world-events")
        check("What it should change" in html and "Diesel costs 30% more there." in html and "going there or picked up there pay 12% more" in html, "but its card says what to expect")
        check(we.cargo("diesel", 100) == 1 and abs(we.cargo("diesel", 101) - 1.18) < .001, "the market's price goes up on the day it starts")
        db.ex("DELETE FROM world_events WHERE id=?", (soon,))

        fuel = event("fuel", ["Texas"])
        check(abs(fp.prices("ats")["Texas"] / old_price - 1.3) < .001 and fp.prices("ats")["Nevada"] == fp._data()[0]["ats"]["Nevada"], "a severe fuel shortage: diesel 30% up in its area only")
        x, z = next((cx, cz) for n, cx, cz in fp._data()[2]["ats"] if n == "dallas")
        check(abs(fp.diesel("ats", x, z)[0] / old_price - 1.3) < .001 and "+30%" in we.diesel_why("ats", "Texas") and not we.diesel_why("ats", "Nevada"), "the pump charges it, and the Fuel page says why")
        fp.book(boss, "fuel", 100, "ats", x, z)
        paid = {r["category"]: r["amount"] for r in db.q("SELECT category, amount FROM ledger ORDER BY id DESC LIMIT 2")}
        check(paid == {"fuel": -round(old_price * 100, 2), "event fuel": -round(fp.prices("ats")["Texas"] * 100 - old_price * 100, 2)} and {"event fuel", "event pay"} <= set(savemoney.KEPT), "a fill-up books the extra on its own line, and a linked save keeps it")
        db.set_setting("fuel_price_game", "0")
        check(fp.diesel("ats", x, z)[0] == db.setting_f("fuel_price", 1.25), "the company's own fixed price stays put")
        db.set_setting("fuel_price_game", "1")
        s = cm.state()
        check(abs(cm.price("diesel", 100, seed) / base["diesel"] - 1.18) < .002, "diesel on the Cargo Market 18% up")
        there = cm.city_level("diesel", "ats:houston", 100, seed)
        check(all(cm.price(k, 100, seed) == base[k] for k in base if k not in ("diesel", "gasoline", "crude")), "and no other cargo")
        db.update("world_events", fuel, strength=1)
        check(abs(fp.prices("ats")["Texas"] / old_price - 1.18) < .001, "a small one does 60% of that")
        db.update("world_events", fuel, strength=3, stage="recovery", end_min=M - DAY, over_min=M + DAY, recovery_at=now - 100)
        check(abs(fp.prices("ats")["Texas"] / old_price - 1.15) < .001, "and it eases off in the recovery")
        db.set_setting("world_events_on", "0")
        check(fp.prices("ats")["Texas"] == old_price and cm.price("diesel", 100, seed) == base["diesel"] and there > cm.city_level("diesel", "ats:houston", 100, seed) * 1.09, "turned off: everything as before")
        db.set_setting("world_events_on", "1")
        db.ex("DELETE FROM world_events")

        for kind, k in we.EFFECTS.items():
            both = [abs((1 + k["cargo"].get(g, 0) / 100) * (1 + k["here"].get(g, 0) / 100) - 1) for g in {*k["cargo"], *k["here"]}]
            check(max([*both, k["in"] / 100, k["out"] / 100, k["fuel"] / 100, *(a / 100 for a in k["after"])]) <= .3 and {*k["cargo"], *k["here"]} <= set(cm.GOODS), f"{kind}: nothing over 30%")
        check(set(we.EFFECTS) == set(we.KINDS), "every kind changes something")

        print("pay")
        storm = event("hurricane", ["Texas", "Louisiana"])
        j, got = load("Denver", "Houston")
        check(got == 300 and led(j) == 300 and we.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (j,))) == 0, "a load into a severe hurricane: 30% more, once")
        check(load("Houston", "Denver")[1] == 0 and load("Reno", "Denver")[1] == 0, "not one out of it, or somewhere else")
        db.update("world_events", storm, stage="over", recovery_at=now - 2000, over_at=now - 1000)
        check(load("Denver", "Houston")[1] == 300, "a load picked up before it ended keeps what it was promised")
        check(load("Denver", "Houston", started_at=now - 1500)[1] == 150 and load("Denver", "Houston", started_at=now - 500)[1] == 0, "half in the recovery, nothing after")
        check("$750" in page("/world-events"), "the page adds up what it earned")
        event("strike", ["Houston", "Texas"], city_id="houston", stage="recovery", end=-1, over=2, recovery_at=now - 4000)
        check(load("Houston", "Denver")[1] == 300 and load("Dallas", "Denver")[1] == 0, "after a port strike the port's own loads pay")
        full = db.insert("jobs", user_id=mia, game="ats", status="delivered", cargo="Gravel", source_city="Houston", destination_city="Denver", revenue=1000, income=1000, driven_km=300, planned_km=300, started_at=now - 3000, finished_at=now)
        economy.settle_job(full)
        check(led(full) == 300, "a delivered load is paid it with the rest")

        print("where it shows")
        f = we.booster("ats")
        check(f("Houston", "Denver")[0] == .3 and f("houston", "denver")[1]["kind"] == "strike" and f("Dallas", "Denver") == (0.0, None), "what a load would earn now")
        db.insert("contracts", title="Port run", game="ats", source_city="Houston", destination_city="Denver", status="open", created_at=now)
        check("+30% pay" in page("/dispatch"), "Dispatch has it on the load")
        check("picked up there pay 30% more" in page("/market?game=ats") and "World Events" in page("/market?game=ats") and 'id="market-events"' not in page("/market?game=ets2"), "the Freight Market explains it, in that game")
        event("cold", ["Montana"])
        html = page("/cargo-market")
        check('id="cm-events"' in html and "Propane <b>+18%</b>" in html, "and the Cargo Market its prices")
        legs = [{"source_city": "Houston", "destination_city": "Denver", "cargo": "Gravel"}]
        rates = {"cargo": {}, "avg": 2.0, "fuel": 0, "wear": 0, "pay": 0}
        with_ = trips.plan("ats", "Houston", legs, rates=rates)["revenue"]
        db.set_setting("world_events_on", "0")
        without = trips.plan("ats", "Houston", legs, rates=rates)["revenue"]
        db.set_setting("world_events_on", "1")
        check(without > 0 and abs(with_ / without - 1.3) < .01, "the trip planner counts it")
        check("worldevents.booster" in open(nextload.__file__, encoding="utf-8").read() and market.on() is False, "without the freight market too")
        db.set_setting("brokers_on", "1")
        db.ex("UPDATE jobs SET source_city='Houston', destination_city='Denver'")
        brokers.make_offers(now, force=True)
        o = db.one("SELECT * FROM broker_offers ORDER BY id DESC LIMIT 1")
        check(o and o["event"] == "strike" and "because of a world event" in page("/brokers"), "brokers pay more for it, and the offer says why")
        w = we.lanes("ats")
        db.ex("DELETE FROM world_events"), event("hurricane", ["Texas"])
        w2 = we.lanes("ats")
        check(w("Houston", "Denver") > 2 and w("Reno", "Denver") == 1 and w2("Houston", "Denver") == we.FEWER and w2("Denver", "Houston") > 2, "and offer such lanes more often, but few out of a storm")

        print("one game only")
        db.ex("DELETE FROM world_events")
        both = {"ats": event("cold", ["Montana"]), "ets2": event("volcano", ["Italy"])}
        db.update("world_events", both["ets2"], game="ets2")
        pref = lambda who, g: db.ex("UPDATE users SET game_pref=? WHERE id=?", (g, who))  # noqa: E731
        pref(boss, "ats"), pref(mia, "both")
        db.ex("DELETE FROM notifications")
        for g, e in both.items():
            we._tell(one(e), "on")
        check(len(notes()) == 1 and "Montana" in notes()[0] and len(notes(mia)) == 2, "ATS only: no messages about Europe, and both games still get both")
        html = page("/cargo-market")
        box = html[html.index('id="cm-events"'):html.index("</ul></div></div>", html.index('id="cm-events"'))]
        check("Montana" in box and "ETS2" not in box and "Italy" not in page("/world-events"), "nor on the Cargo Market, or the World Events page")
        from fmpro import bigprojects as bp_, relief as rl_, rivals as rv_
        db.ex("DELETE FROM notifications")
        rl_._tell("x", "info", everyone=True, game="ets2"), bp_._tell("x", "info", game="ets2"), rv_._tell_owner("x", "info", game="ets2")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (boss,)) == 0 and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (mia,)) == 1, "nor about its relief loads, projects and rivals")
        rv_._tell_owner("x", "info"), check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (boss,)) == 1, "a message about no game still comes")
        check(we._followed("ets2"), "someone still has ETS2 on")
        pref(mia, "ats")
        db.ex("DELETE FROM world_events"), db.ex("DELETE FROM settings WHERE key LIKE 'world_quiet_%'")
        at = minute()
        for i in range(60):
            clock(at + i * DAY), we.process(rng)
        seen = {x["game"] for x in db.q("SELECT DISTINCT game FROM world_events")}
        check(not we._followed("ets2") and seen == {"ats"}, f"everyone on ATS only: nothing new happens in Europe ({seen})")
        db.ex("UPDATE users SET game_pref='both'")

        print("turned off again")
        db.set_setting("world_events_on", "0")
        sid, n = event("strike", ["Houston", "Texas"], stage="warning", start=1), len(notes())
        clock(5000 + 30 * DAY), we.process(rng)
        check(one(sid)["stage"] == "warning" and len(notes()) == n and not we.live() and we.on_map("ats") == [], "events stop and leave the map")
        check(json.loads(one(sid)["places"]), "and are kept")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
