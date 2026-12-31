"""The pre-trip and post-trip checks: which are on which report, what the game's readings mark, reminders and defects
(fmpro/compliance.py), and reports from a linked company on an older version.

    python tests/dvir_test.py
"""
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import compliance as co, compliance_views as cv, db, economy, linked  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-dvir-")
    live, trailers = cv._live_values, cv._live_trailers
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Check Freight", "CF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        tid = db.insert("trucks", brand="Volvo", model="VNL", plate="CHK1", game="ats", game_truck_id="vehicle.vnl", status="active",
                        purchase_price=1, created_at=1)
        for k, v in (("dvir_required", "1"), ("licence_enabled", "0"), ("medcard_on", "0")):
            db.set_setting(k, v)

        print("The checks")
        pre, after = ({i[0] for i in co.dvir_items(k)} for k in ("pre", "post"))
        check(pre - after == {"papers"} and after - pre == {"damage", "parked"} and co.DVIR_FIRST < pre & after and len(co.DVIR_ITEMS) == len(pre | after),
              f"{len(pre)} on a pre-trip, {len(after)} on a post-trip")

        print("The game's readings")
        good = {"game": "ats", "truck_id": "vehicle.vnl", "license_plate": "CHK1", "fuel": 500, "fuel_capacity": 800, "adblue": 60, "adblue_capacity": 80,
                "parking_brake": True, "engine_enabled": False, "game_time_abs": 5000, "oil_pressure_warning": True, "battery_voltage_warning": True}
        check(co.telemetry_hints(good) == {} and co.telemetry_hints(None) == {}, "a sound, parked truck marks nothing (no oil pressure with the engine off is normal)")
        bad = dict(good, engine_enabled=True, water_temperature_warning=True, wear_engine=.12, wear_transmission=.2, fuel=80, adblue=4, parking_brake=False,
                   lights_beam_low=True)
        h = co.telemetry_hints(bad)
        check(h["engine"] == ["Engine wear 12%", "Low oil pressure warning is on"] and h["cooling"] and h["battery"] and h["transmission"] == ["Transmission wear 20%"]
              and h["fluids"] == ["Fuel is at 10%", "DEF/AdBlue is at 5%"] and len(h["parked"]) == 3, f"each problem marks its own check ({h})")
        check("fluids" not in co.telemetry_hints(dict(good, adblue_capacity=0, adblue=0)), "a truck without DEF isn't told to fill it")
        tr = [{"attached": True, "id": "t", "license_plate": "T1", "wear_body": .2}]
        check("trailer" in co.telemetry_hints(good, tr) and "trailer" not in co.telemetry_hints(dict(good, on_job=True, job_market="freight_market"), tr),
              "your own trailer's wear counts, a freight-market one's doesn't")
        before = co.wear_now(dict(good, wear_chassis=.02), [dict(tr[0], wear_body=.01)])
        h = co.telemetry_hints(dict(good, wear_chassis=.07, wear_wheels=.02), [dict(tr[0], wear_body=.06)], before)
        check(h["damage"] == ["Chassis wear is up 5% since the pre-trip", "Trailer wear is up 5% since the pre-trip"], f"new damage is found, ordinary wear isn't ({h})")
        check("damage" not in co.telemetry_hints(good, [dict(tr[0], id="other", wear_body=.09)], before), "another trailer isn't compared")

        print("The report")
        now, frame = {"tr": []}, {"v": dict(good, wear_chassis=.01)}
        cv._live_values, cv._live_trailers = (lambda u: frame["v"]), (lambda u: now["tr"])
        form = lambda kind, **k: dict({f"item_{i[0]}": "ok" for i in co.dvir_items(kind)}, kind=kind, game="ats", signed="1", truck_id=str(tid), **k)  # noqa: E731
        last = lambda: db.one("SELECT * FROM dvirs ORDER BY id DESC LIMIT 1")  # noqa: E731
        post("/compliance/dvir", dict(form("pre"), item_fluids="note", note_fluids="Fill up first"))
        r = last()
        check(r["status"] == "ok" and not r["defects"] and co.has_pretrip(boss, tid, "ats") and db.val("SELECT status FROM trucks WHERE id=?", (tid,)) == "active",
              "a reminder is no defect: the pre-trip counts and the truck isn't held")
        check(json.loads(r["wear"])["wear_chassis"] == .01, "the wear is kept with the pre-trip")
        page = c.get("/compliance?tab=dvir").get_data(as_text=True)
        check("Fill up first" in page and page.count('<tr data-check="') == len(co.DVIR_ITEMS) and page.count('class="dvir-group"') == len(co.DVIR_GROUPS), "the page has every check in its group, and the reminder")
        frame["v"] = dict(good, wear_chassis=.09)
        check("Chassis wear is up 8% since the pre-trip" in c.get("/compliance?tab=dvir").get_data(as_text=True), "the page shows new damage")
        n = db.val("SELECT COUNT(*) FROM dvirs")
        post("/compliance/dvir", dict(form("post"), item_parked="defect"))
        f = form("post")
        del f["item_damage"]
        post("/compliance/dvir", f)
        post("/compliance/dvir", dict(form("pre"), item_engine="note"))
        check(db.val("SELECT COUNT(*) FROM dvirs") == n, "a check left out, or marked with what it can't be, isn't saved")
        post("/compliance/dvir", dict(form("post"), item_damage="defect", note_damage="Dented; scraped"))
        r = last()
        check(r["defects"] == "New damage since the pre-trip: Dented, scraped" and economy.dvir_repair_price(r["defects"]) == economy.dvir_repair_price("one") and db.val("SELECT status FROM trucks WHERE id=?", (tid,)) == "maintenance", "new damage is one defect, whatever the note says, and holds the truck")
        db.update("trucks", tid, status="active")

        print("Papers")
        db.set_setting("licence_enabled", "1")
        check("No valid driver's licence" in co.paper_problems(boss, tid), "a missing licence is on the pre-trip")
        check(b"No valid driver" in c.get("/compliance?tab=dvir").data, "and on the page")
        db.set_setting("licence_enabled", "0")

        print("The logbook's own refresh")
        part = lambda: c.get("/compliance?tab=logbook&game=ats&part=log")  # noqa: E731
        cv._live_values = lambda u: None
        db.ex("DELETE FROM hos_logs")
        check(part().status_code == 200 and not part().data, "nothing to show with an empty logbook")
        lid = db.insert("hos_logs", user_id=boss, status="driving", start_min=600, end_min=660, game="ats", created_at=1)
        one = part().get_data(as_text=True)
        check("10:00<span" in one and "<html" not in one and "Change duty status" not in one, "only the clocks and the graph, so a note you're typing stays")
        db.update("hos_logs", lid, end_min=720)
        check("9:00<span" in part().get_data(as_text=True), "an hour more of driving shows at the next refresh")
        full = c.get("/compliance?tab=logbook&game=ats").get_data(as_text=True)
        check('id="eld-live"' in full and "EVERY = 15000" in full and "Change duty status" in full, "the page refreshes every 15 seconds")
        check(app.test_client().get("/compliance?tab=logbook&part=log").status_code == 302, "not without signing in")

        print("Linked companies")
        rep = {"v": 1, "kind": "dvir", "uuid": linked.new_id(), "at": time.time(), "game": "ats", "abs": 100, "trip": "pre", "truck": {}, "src": "0123456789ab"}
        old = {k: {"state": "ok", "note": ""} for k in co.DVIR_FIRST}
        got = linked._clean(dict(rep, items=old))
        check(got and set(got["items"]) == co.DVIR_FIRST, "a report from an older version, with only its eight checks, is taken")
        new = {i[0]: {"state": "ok", "note": ""} for i in co.dvir_items("pre")}
        check(linked._clean(dict(rep, items=dict(new, fluids={"state": "note", "note": "x"})))["items"]["fluids"]["state"] == "note", "a new one keeps its reminders")
        check(not linked._clean(dict(rep, items={k: v for k, v in new.items() if k != "brakes"})) and not linked._clean(dict(rep, items=dict(new, brakes={"state": "note"}))),
              "a report without brakes, or with a made-up mark, isn't")
        co.save_dvir(boss, "pre", "ats", got["items"], tid, 100, link=(rep["uuid"], "Old Co"))
        check(last()["status"] == "ok" and c.get("/compliance?tab=dvir").status_code == 200, "and it's saved and shown")
    finally:
        cv._live_values, cv._live_trailers = live, trailers
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
