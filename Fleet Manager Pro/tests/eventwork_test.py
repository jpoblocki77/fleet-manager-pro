"""World Events step 4: what the crew does, rivals that slow down, and projects that rebuild (fmpro/eventcrew.py, rivals.py, bigprojects.py).

    python tests/eventwork_test.py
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
from fmpro import bigprojects as bp, cargomarket as cm, crewlife, crewloads, crewtrips as ct, db, eventcrew as ec, gametime, i18n, rivals, worldevents as we  # noqa: E402

DAY, M = gametime.DAY, 100 * gametime.DAY
FAILS = []


def check(ok, what):
    print(("  ok   " if ok else "  FAIL ") + what)
    if not ok:
        FAILS.append(what)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-eventwork-")
    rng = random.Random(7)
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Storm Freight", "SF")
        boss, now = db.val("SELECT id FROM users WHERE role='owner'"), time.time()
        page = lambda u: c.get(u, follow_redirects=True).get_data(as_text=True)  # noqa: E731
        one = lambda t, i: db.one(f"SELECT * FROM {t} WHERE id=?", (i,))  # noqa: E731
        notes = lambda: [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? ORDER BY id", (boss,))]  # noqa: E731
        cm.state()
        db.ex("UPDATE cargo_market SET minute=?", (float(M),))
        for k, v in {"weather_on": "0", "market_on": "0", "crew_on": "1", "crew_trouble": "0", "world_events_on": "1", "world_relief_on": "0", "rivals_on": "1", "industries_on": "0"}.items():
            db.set_setting(k, v)
        for g in ("ats", "ets2"):
            for b in "01":
                db.set_setting(f"world_quiet_{g}_{b}", "999999:0.5")
        homes = {city: db.insert("terminals", name=city, city=city, region=st, game="ats", status="open", created_at=now) for city, st in (("Denver", "Colorado"), ("Dallas", "Texas"))}

        def driver(name, city, **more):
            t = db.insert("trucks", brand="Volvo", model="VNL", plate=name, game="ats", status="active", terminal_id=homes[city], purchase_price=1, created_at=now)
            return db.insert("crew", **{**dict(name=name, skill=2, strength="", wage=700, truck_id=t, hired_at=now, paid_to=now, free_at=now), **more})

        def event(kind, places, strength=3, stage="on", **more):
            db.ex("UPDATE world_events SET stage='over'")
            e = we.post("ats", 1, M, rng, kind)
            db.update("world_events", e, places=json.dumps(places), forecast=strength, strength=strength, stage=stage, start_min=M - DAY, end_min=M + 4 * DAY, over_min=M + 6 * DAY, on_at=now, **more)
            return e

        texas = {x["city_id"] for x in we._by_region("ats")["Texas"]}

        def found(d, n=60):
            """n loads a driver would find now, with what the event does to them."""
            out, w = [], ct.World()
            truck = ct._blocked(d["truck_id"])[0]
            for _ in range(n):
                x = ct.find(d, truck, "ats", w, now, rng)
                x["risk"] = ec.on_load(x, *x["ends"], w.events("ats"))
                out.append(x)
            return out
        there = lambda x: bool(set(x["ends"]) & texas)  # noqa: E731

        print("the crew: carry on")
        pat, dee = one("crew", driver("Pat", "Denver")), one("crew", driver("Dee", "Dallas"))
        e = event("hurricane", ["Texas"])
        check(one("world_events", e)["crew"] == "carry", "that's what they do unless told otherwise")
        rows = found(dee)
        check(all(there(x) for x in rows) and all(x["event_id"] == e and x["risk"] == (1.5, 1, "the hurricane") for x in rows), "a load in the area belongs to the event, with more trouble")
        rows = found(pat, 200)
        inn, away = [x for x in rows if there(x)], [x for x in rows if not there(x)]
        check(inn and all(x["event_x"] == 1.3 for x in inn), "one going there pays the 30% everybody gets")
        check(away and all("event_id" not in x and x["risk"] == (1.0, 1, "") for x in away), "one somewhere else doesn't notice")

        print("stay out")
        r = post(f"/world-events/{e}/crew", {"what": "avoid"})
        check(r.status_code in (200, 302) and one("world_events", e)["crew"] == "avoid", "picked on the event's card")
        check(not any(there(x) for x in found(pat, 200)), "no loads into the area")
        ct._drive(dee["id"], now, ct.World())
        check(not ct.current(dee["id"]) and ct.waiting(one("crew", dee["id"])) == "event" and "Parked until the event is over" in page("/crew"), "a driver based there stays parked, and the page says why")
        inside = dict(pat, at_key="houston", at_name="Houston, Texas")
        check(all(x["ends"][0] == "houston" and x["dst"].startswith("Denver") for x in found(inside, 5)), "one who is in there drives home")
        k = db.insert("contracts", title="x", game="ats", cargo="Lumber", source_city="Denver", destination_city="Houston", bonus=100, status="assigned", crew_id=pat["id"], crew_at=now, created_at=now, created_by=boss)
        ct._drive(pat["id"], now, ct.World())
        t = ct.current(pat["id"])
        check(t and t["contract_id"] == k and t["event_id"] == e and t["event_x"] == 1.3, "a contract they're given goes there all the same")
        db.ex("UPDATE crew_trips SET status='dropped'")

        print("triple pay")
        ok, _m = ec.pick(e, "triple", boss)
        rows = found(pat, 200)
        n = sum(map(there, rows))
        check(ok and n > 2 * len(inn), f"they look for loads there: {n} of 200, not {len(inn)}")
        x = next(x for x in rows if there(x))
        check(x["event_x"] == 3 and x["risk"] == (3.0, 2, "the hurricane"), "for three times the pay, with three times the trouble that costs double")
        load = {"pay": 1000.0, "wear": .5}
        ec.on_load(load, "denver", "houston", ct.World().events("ats"))
        check(load["pay"] == 3000 and load["wear"] == 1, "pay and wear go up for real")
        load = {"pay": 0.0, "wear": .5}
        risk = ec.on_load(load, "denver", "houston", ct.World().events("ats"))
        check(load["pay"] == 0 and load["wear"] == .5 and risk[0] == 1.5, "the company's own cargo pays nothing, so it isn't rushed")
        db.set_setting("crew_trouble", "1")
        truck = ct._blocked(pat["truck_id"])[0]
        roll = lambda *a: [crewlife.trouble(pat, truck, {"src": "Denver, Colorado", "pay": 1000}, 0, 10, *a) for _ in range(3000)]  # noqa: E731
        usual, wild = [x for x in roll() if x], [x for x in roll(3.0, 2, "the hurricane") if x]
        check(2.5 < len(wild) / len(usual) < 3.5, f"trouble: {len(usual)} times in 3,000 usually, {len(wild)} on triple pay")
        cost = lambda rows: sum(x.get("cost", 0) for x in rows if x["trouble"] == "breakdown") / sum(1 for x in rows if x["trouble"] == "breakdown")  # noqa: E731
        check(1.7 < cost(wild) / cost(usual) < 2.3 and max(x.get("damage", 0) for x in wild) <= .4, "and a breakdown costs twice as much")
        check({x["why"] for x in wild if x["trouble"] in ("late", "damage")} == {"the hurricane"}, "the event gets the blame")
        db.set_setting("crew_trouble", "0")
        ct._drive(dee["id"], now, ct.World())
        t = ct.current(dee["id"])
        html = page("/crew")
        check(t and t["event_x"] == 3 and "Triple pay" in html and "data-event-load" in html and 'class="ev-crew"' in html, "the Crew page shows it, and asks there too")
        ct._arrive(t)
        t = one("crew_trips", t["id"])
        v = ec.of(we.live("ats")[0])
        check(v["loads"] == 1 and abs(v["plus"] - t["pay"] * 2 / 3) < .01 and db.val("SELECT amount FROM ledger WHERE category='crew freight'") == t["pay"], "it's paid, and the card counts what the event added")

        print("when it doesn't count")
        db.update("world_events", e, stage="recovery")
        check(all(x["event_x"] <= 1.15 and x["risk"][0] == 1 for x in found(pat, 200) if there(x)), "in the recovery they drive as usual")
        check(not ec.pick(e, "avoid", boss)[0], "and there's nothing to pick any more")
        port = event("strike", ["Houston", "Texas"], city_id="houston")
        check(not ec.pick(port, "triple", boss)[0] and ec.pick(port, "avoid", boss)[0] and ec.shun(ec.events("ats")) == {"houston"}, "a strike: no triple pay, and only the port's city to avoid")
        db.set_setting("world_events_on", "0")
        check(not ec.events("ats") and not any("event_id" in x for x in found(pat, 20)), "with World Events off the crew notices nothing")
        db.set_setting("world_events_on", "1")
        db.update("world_events", port, stage="over")
        small = we.post("ats", 0, M, rng, "factory")
        check(not ec.options(one("world_events", small)), "good news asks nothing of them")
        db.update("world_events", small, stage="over")

        print("rivals")
        db.ex("DELETE FROM rivals")
        rid = lambda name, home: db.insert("rivals", game="ats", name=name, home=home, fleet=10, cash=50000, share=.3, status="active", created_at=now)  # noqa: E731
        tex, col = rid("Lone Lines", "Texas"), rid("Blue Cargo", "Colorado")
        e = event("hurricane", ["Texas"], strength=2, stage="warning")
        db.update("world_events", e, on_at=None)
        n = len(notes())
        we.process(rng)
        r = one("rivals", tex)
        check(round(r["share"], 3) == .26 and r["cash"] == 42000 and one("rivals", col)["share"] == .3, "the one at home there loses 4% of its region and $8,000; the other nothing")
        we.process(rng)
        check(one("rivals", tex)["share"] == r["share"] and sum("Lone Lines: slowed down by the hurricane in Texas" in t for t in notes()[n:]) == 1, "once, and the Owner hears of it")
        rivals.on_delivery({"game": "ats", "source_city": "Houston"}), rivals.on_delivery({"game": "ats", "source_city": "Denver"})
        check(round(one("rivals", tex)["share"], 3) == .24 and round(one("rivals", col)["share"], 3) == .29, "a load from there takes twice as much")
        rivals.week(now, random.Random(1))
        check(round(one("rivals", tex)["share"], 3) == .24 and one("rivals", col)["share"] > .29, "and its share doesn't grow back meanwhile")
        check("Slowed down" in page("/rivals") and "Lone Lines" in page("/world-events"), "the pages show it")
        db.update("world_events", e, stage="recovery", project=0)
        rivals.week(now, random.Random(1))
        check(one("rivals", tex)["share"] > .24 and "Slowed down" not in page("/rivals"), "after it, business is as usual")

        print("rebuilding")
        e = event("hurricane", ["Texas"], strength=3)
        db.update("world_events", e, end_min=M - 1)
        we.process(rng)
        check(one("world_events", e)["stage"] == "recovery" and one("world_events", e)["project"] is None, "nothing while Big Projects is off")
        db.set_setting("bigprojects_on", "1"), db.set_setting("bigprojects_day", str(cm.state()["day"]))
        db.ex("UPDATE rivals SET event_id=? WHERE id=?", (e, tex))
        n = len(notes())
        we.process(rng)
        p = one("big_projects", one("world_events", e)["project"])
        check(p and p["city_id"] in texas and p["kind"] == "rehomes" and p["event_id"] == e, "then a city in the area wants its homes rebuilt, a size this company may take")
        check("Lone Lines" not in bp.rivals_on(p) and any("Texas has to be rebuilt" in t for t in notes()[n:]), "the slowed rival doesn't bid, and managers hear about it")
        we.process(rng)
        check(db.val("SELECT COUNT(*) FROM big_projects WHERE event_id=?", (e,)) == 1, "one for each event")
        check("Rebuilding homes" in page("/world-events") and "Rebuilding, pays more" in page("/projects") and page(f"/projects/{p['id']}").count("Rebuilding homes") >= 1, "it's on the event's card, among the bids and has its page")
        rate = lambda x: x["est"] / sum(y["loads"] * y["km"] for y in db.q("SELECT * FROM big_project_lines WHERE project_id=?", (x["id"],)))  # noqa: E731
        plain = [one("big_projects", bp.post("ats", M, rng, 1)) for _ in range(12)]
        check(not any(x["kind"] in bp.REBUILD.values() or x["event_id"] for x in plain), "ordinary offers never are one")
        check(1.0 < rate(p) / (sum(map(rate, plain)) / 12) < 1.4, "and it pays about a fifth more")
        db.ex("UPDATE big_projects SET status='missed' WHERE event_id IS NULL")
        check(db.val("SELECT status FROM big_projects WHERE id=?", (p["id"],)) == "open" and bp.bid(p["id"], p["est"] * .45, boss)[0], "you can bid on it")
        for size in (2, 3):
            q = bp.post("ats", M, rng, size, one("world_events", e), texas)
            check(q and len({x["stage"] for x in db.q("SELECT stage FROM big_project_lines WHERE project_id=?", (q,))}) == len(bp.KINDS[bp.REBUILD[size]][3]), f"size {size}: {bp.KINDS[bp.REBUILD[size]][2]}, every stage has loads")
        eu = {"id": 0, "kind": "flood"}
        spots = {x["city_id"] for k in ("Germany", "Poland", "France") for x in we._by_region("ets2").get(k, [])} or set(bp._places("ets2")[0])
        db.insert("trucks", brand="Volvo", model="FH", plate="E2", game="ets2", created_at=now)
        spots = {x["city_id"] for k in ("Germany", "Poland", "France") for x in we._by_region("ets2").get(k, [])}
        check(all(bp.post("ets2", M, rng, s, eu, spots) for s in (1, 2, 3)), "and all three sizes work in Euro Truck Simulator 2")
        cold = event("cold", ["Montana"], stage="recovery")
        we.process(rng)
        check(one("world_events", cold)["project"] is None, "a cold snap breaks nothing")

        print("every disaster")
        for kind in ("tornado", "earthquake", "blizzard", "landslide", "volcano"):
            for game in ("ats", "ets2"):
                spots = we._spots(game, kind)
                ids = {x["city_id"] for x in we._by_region(game)[spots[0]]}
                ok = kind not in bp.RUINS or any(bp.post(game, M, rng, 1, {"id": 0, "kind": kind}, {x["city_id"] for x in we._by_region(game)[s]}) for s in spots)
                check(bool(ids) and ok and ec.WHY[kind] and kind in we.SHUT, f"{kind} in {game}: {', '.join(spots)}")
        quake = event("earthquake", ["Nevada"])
        db.set_setting("world_relief_on", "1")
        we.process(rng)
        html = page("/world-events")
        check("Earthquake" in html and "A strong earthquake has hit Nevada." in html and "Relief loads" in html and one("world_events", quake)["stage"] == "on", "an earthquake has its card and its relief loads")
        for g in ("de", "pl", "es", "fr"):
            for kind, k in we.KINDS.items():
                for t in (k["name"], *k["tips"], *(k[s].replace("{0}", "Texas") for s in ("warning", "on", "recovery", "over", "calm") if s in k)):
                    if i18n.tr(t, g) == t and (g, t) not in (("de", "Tornados"), ("de", "Blizzard"), ("fr", "Blizzard")):
                        check(False, f"{g}: {t}")
        check(True, "every text is in four languages")

        print("pages and languages")
        for g in ("de", "pl", "es", "fr"):
            texts = [t for t in notes() if "slowed down by" in t or "has to be rebuilt" in t]
            check(texts and all(i18n.tr(t, g) != t for t in texts) and all(i18n.tr(ec_text, g) != ec_text for ec_text in ("Triple pay", "Stay out of the area", "Rebuilding a town", "Slowed down", "Parked until the event is over")), f"in {g}")
        check(crewloads.refusal(pat["id"], "ats") is None, "and a crew driver can still be given a load")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
