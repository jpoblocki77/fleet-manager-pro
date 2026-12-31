"""World Events, step 1: the events, their stages, the page, the Fleet Map and the in-game calendar (fmpro/worldevents.py).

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
from fmpro import auth, cargomarket as cm, compliance_views as cv, db, i18n, worldevents as we  # noqa: E402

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
                check(len(spots) >= 2 and all((s if isinstance(s, str) else s[2]) in known for s in spots), f"{game} {kind}: {len(spots)} places it can hit, all in the game")
        ports = [s[1] for s in we._spots("ats", "strike")]
        check("Houston" in ports and "Denver" not in ports, "a port strike needs a port, not an airport")
        near = we._neighbours("ats", "Texas", we._spots("ats", "hurricane"), 3)
        check(near[:2] == ["Texas", "Louisiana"], f"a hurricane in Texas takes its neighbour: {near}")

        print("the months")
        real = we._month
        for month, no, yes in ((1, {"hurricane", "wildfire", "harvest"}, "cold"), (8, {"cold"}, "wildfire")):
            we._month = lambda g, m=month: m
            got = {one(we.post("ats", b, 0, rng))["kind"] for b in (1, 0) for _ in range(40)}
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
        check(all(DAY <= r["start_min"] - r["said_min"] <= 2 * DAY and 1.9 * DAY <= r["end_min"] - r["start_min"] <= 8.1 * DAY for r in rows), "a warning of 1 to 2 days, then 2 to 8 days")
        check(0 < sum(r["strength"] < r["forecast"] for r in rows if r["big"]) < len(starts) and all(r["strength"] == r["forecast"] for r in rows if not r["big"]), "some warnings are too dark, good news never is")

        print("its stages")
        wipe(), clock(5000)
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

        print("turned off again")
        db.set_setting("world_events_on", "0")
        n = len(notes())
        clock(5000 + 30 * DAY), we.process(rng)
        check(one(sid)["stage"] == "warning" and len(notes()) == n and not we.live() and we.on_map("ats") == [], "events stop and leave the map")
        check(json.loads(one(sid)["places"]), "and are kept")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
