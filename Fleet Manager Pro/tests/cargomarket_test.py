"""The Cargo Market and its storage (cargomarket.py): a throw-away company.

    python tests/cargomarket_test.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, bankruptcy, cargomarket as cm, cashflow, db, economy, income, reports, savegame, savemoney, shares, taxes  # noqa: E402

FAILS = []


def wait(n):
    """n real days go by for what the company has bought."""
    for t in ("cargo_lots", "cargo_orders"):
        db.ex(f"UPDATE {t} SET since=since-?", (n * 86400,))
    return cm.process()


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def haul(c, post, boss, cash, page, days, told):
    print("Hauling what was bought")
    from fmpro import job_finish
    from fmpro.telemetry import service
    from fmpro.telemetry import reader
    for t in ("cargo_lots", "cargo_storage", "contracts"):
        db.ex(f"DELETE FROM {t}")
    db.ex("DELETE FROM map_cities")
    cm.price, cm.offered = (lambda key, day, seed=None: float(cm.GOODS[key]["usual"])), (lambda key, day, seed=None: 200)
    economy.post("adjustment", 2_000_000, "test money")
    db.set_setting("units", "imperial")
    cm.rent(boss, "dry", "ats:denver"), cm.rent(boss, "cold", "ats:denver")
    den = cm.places()[0]
    odo, ft = [10_000.0], [0]

    def feed(tr, v):
        ft[0] += 1
        tr.feed(reader.parse(reader.pack(dict(v, render_time=ft[0], simulated_time=ft[0]))))

    def drive(cid, kg, damage=0.0, end="delivered", during=None):
        """A contract's load driven in the game, as the tracker sees it."""
        k = db.one("SELECT * FROM contracts WHERE id=?", (cid,))
        tr = service.JobTracker(boss)
        v = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.kw.w900", "truck_brand": "Kenworth", "truck_name": "W900", "license_plate": "HAUL1",
             "truck_wheel_count": 6, "fuel_capacity": 900.0, "fuel": 700.0, "odometer": odo[0], "x": 100.0, "z": 200.0, "game_time_abs": int(5000 + odo[0])}
        feed(tr, v)
        v.update(on_job=True, cargo=k["cargo"], cargo_id=k["cargo_id"], cargo_mass=kg, source_city=k["source_city"], source_city_id=k["source_city_id"], source_company=k["source_company"],
                 destination_city=k["destination_city"], destination_city_id=k["destination_city_id"], destination_company=k["destination_company"], job_income=4000, planned_distance_km=100,
                 job_market="freight_market", cargo_loaded=True, job_starting_time=int(5000 + odo[0]))
        feed(tr, v)
        jid = tr.job_id
        if during:
            during()
        odo[0] += 100
        v.update(on_job=False, odometer=odo[0], cargo="", cargo_mass=0)
        if end == "delivered":
            v.update(job_delivered=True, job_delivered_revenue=4000, job_delivered_earned_xp=10, job_delivered_distance_km=100.0, job_delivered_cargo_damage=damage, job_finished_time=int(5000 + odo[0]))
        elif end == "cancelled":
            v.update(job_cancelled=True, job_cancelled_penalty=500, job_finished_time=int(5000 + odo[0]))
        feed(tr, v)
        cm.process()
        return jid

    waiting = lambda: db.q("SELECT id FROM contracts WHERE status IN ('open','assigned') ORDER BY id")  # noqa: E731
    order = lambda: db.one("SELECT * FROM cargo_orders ORDER BY id DESC LIMIT 1")  # noqa: E731
    stock = lambda: round(sum(x["tons"] for x in db.q("SELECT tons FROM cargo_lots")), 4)  # noqa: E731

    m0, w0 = cash(), cm.stock_value()
    check(not cm.buy(boss, "tires", 5, den["id"], city="ats:denver")[0] and not cm.buy(boss, "tires", 5, den["id"], city="ets2:lyon")[0] and not cm.buy(boss, "tires", 5, den["id"], city="ats:nowhere")[0]
          and cash() == m0, "not from the city it's going to, the other game or a made-up city")
    ok, text = cm.buy(boss, "tires", 60, den["id"], city="ats:reno")
    p = cm.order_price(cm.city_price("tires", "ats:reno", cm.state()), 60)
    ks = db.q("SELECT * FROM contracts")
    check(ok and "3 loads to Denver" in text and cash() == round(m0 - 60 * p, 2) and stock() == 0, "60 tons in Reno at Reno's price: paid, not in storage yet")
    check(len(ks) == 3 and all((k["source_city"], k["destination_city"], k["cargo"], k["cargo_id"], k["destination_company"], k["bonus"]) == ("Reno", "Denver", "Tires", "tyres", "Venture", 0) for k in ks), "3 contracts in Dispatch, in the game's own names")
    check(abs(cm.stock_value() - w0 - 60 * cm.back_price(order(), cm.state())) < .01 and cm.stock_value() > w0 + 60 * 2300 * .8, "it counts in what the company is worth on the way")
    pg = page()
    check('id="cm-orders"' in pg and "Reno → Denver" in pg and "132,277 lb" in pg and "on its way" in pg and "Our tires to Denver" in c.get("/dispatch").get_data(as_text=True), "the page and Dispatch show it")
    check(not cm.give_up(boss, "dry", den["id"])[0] and "room for 44,092 lb" in cm.buy(boss, "steel", 30, den["id"])[1], "its room is kept, and the unit too")
    cm.process()
    check(len(waiting()) == 3, "no loads are added while it waits")
    refused = []
    jid = drive(waiting()[0]["id"], 35_000, during=lambda: refused.append(cm.sell_back(boss, order()["id"])[0]))
    lot = db.one("SELECT * FROM cargo_lots")
    check(refused == [False], "nothing is sold back while a trailer is on the way with it")
    check(lot["tons"] == 35 and lot["place"] == den["id"] and lot["price"] == p and order()["tons"] == 25 and db.one("SELECT status, contract_id FROM jobs WHERE id=?", (jid,))["contract_id"], "delivered: the 35 tons the game had on the trailer are in storage")
    check(any("77,162 lb of tires from Reno is in storage in Denver" in t for t in [r["text"] for r in db.q("SELECT text FROM notifications")]), "the managers hear of it")
    cm.process()
    check(stock() == 35, "once")
    m0 = cash()
    jid = drive(waiting()[0]["id"], 35_000, damage=0.1)
    check(stock() == 57.5 and not order() and not waiting() and not db.one("SELECT 1 FROM cargo_loads"), "the last 25, 10% damaged: 22.5 go in, and the load too many is taken out of Dispatch")
    led = {r["category"]: r["a"] for r in db.q("SELECT category, ROUND(SUM(amount),2) a FROM ledger WHERE description LIKE '%damaged on load%' GROUP BY category")}
    check(led == {"cargo stock": round(2.5 * p, 2), "cargo trading": -round(2.5 * p, 2)} and "Damaged" in page(), f"what was damaged is a loss, and no money moves ({led})")
    db.ex("DELETE FROM cargo_lots")

    r = post("/cargo-market/buy", {"good": "tires", "tons": "44000", "place": den["id"], "city": "ats:reno"})
    check(r.status_code == 302 and abs(order()["tons"] - 19.958064) < 1e-5 and len(waiting()) == 1, "bought on the page, in pounds")
    drive(waiting()[0]["id"], 20_000, end="cancelled")
    check(stock() == 0 and len(waiting()) == 1 and order(), "cancelled in the game: still in Reno, and the contract is open again")
    drive(waiting()[0]["id"], 12_000)
    check(stock() == 12 and len(waiting()) == 1 and abs(order()["tons"] - 7.958064) < 1e-5, "a small trailer: the rest waits, with a load posted for it")
    post(f"/dispatch/{waiting()[0]['id']}/cancel", {})
    cm.process()
    check(not waiting() and order()["paused"] and "Post loads" in page(), "cancelled in Dispatch: it waits, and nothing is posted by itself")
    post("/cargo-market/loads", {"order": order()["id"]})
    check(len(waiting()) == 1 and not cm.make_loads(boss, order()["id"])[0], "Post loads puts it back, once")
    m0, o = cash(), order()
    post("/cargo-market/back", {"order": o["id"]})
    check(not order() and not waiting() and abs(cash() - m0 - o["tons"] * o["price"] * .94) < .05, "sold back in Reno for what it cost, less the fee")
    check(post("/cargo-market/back", {"order": "x"}).status_code == 400 and not cm.sell_back(boss, 999)[0], "a made-up order")
    db.ex("DELETE FROM cargo_lots")

    cm.buy(boss, "tires", 10, den["id"], city="ats:reno")
    k = waiting()[0]["id"]
    drive(k, 20_000, during=lambda: (post(f"/dispatch/{k}/cancel", {}), cm.process()))
    check(stock() == 10 and not order(), "cancelled in Dispatch with the trailer on the road, and delivered: it's in storage")
    db.ex("DELETE FROM cargo_lots")

    cm.buy(boss, "tires", 10, den["id"], city="ats:reno")
    post(f"/dispatch/{waiting()[0]['id']}/complete", {})
    cm.process()
    check(stock() == 0 and order() and order()["paused"], "Done in Dispatch without a delivery: nothing arrives")
    cm.sell_back(boss, order()["id"])

    cm.buy(boss, "tires", 10, den["id"], city="ats:reno")
    lost = []
    jid = drive(waiting()[0]["id"], 20_000, end="gone", during=lambda: lost.append(1))
    check(stock() == 0 and order()["tons"] == 10, "gone from the game without a delivery: nothing arrives yet")
    job_finish.drop(jid, boss)
    cm.process()
    check(len(waiting()) == 1 and order()["tons"] == 10, "closed as not delivered: the load is open again")
    cm.sell_back(boss, order()["id"])

    cm.buy(boss, "fruit", 20, den["id"], city="ats:reno")
    n0 = len(told())
    wait(6)
    check(len(told()) == n0 + 1 and "waiting in Reno" in told()[-1], "cold cargo ages while it waits: a warning")
    wait(11)
    check(not order() and not waiting() and "went bad" in told()[-1], "and it goes bad, its loads with it")

    print("Hauling what's sold")
    said = lambda: db.val("SELECT text FROM notifications WHERE user_id=? AND link='/cargo-market' ORDER BY id DESC LIMIT 1", (boss,))  # noqa: E731
    db.ex("DELETE FROM cargo_lots")
    cm.buy(boss, "tires", 60, den["id"])
    lot = db.one("SELECT * FROM cargo_lots")
    bad = [cm.send(boss, lot["id"], *a)[0] for a in ((10, "ats:denver"), (10, "ets2:lyon"), (10, "ats:nowhere"), (61, "ats:reno"), (0, "ats:reno"), ("x", "ats:reno"))] + [cm.send(boss, 9999, 1, "ats:reno")[0]]
    check(not any(bad) and stock() == 60 and not order(), "not to its own city, the other game or a made-up one, and not more than there is")
    m0, w0, n0 = cash(), cm.stock_value(), len(waiting())
    ok, text = cm.send(boss, lot["id"], 40, "ats:reno")
    o = order()
    ks = db.q("SELECT * FROM contracts WHERE status='open'")
    check(ok and cash() == m0 and stock() == 20 and o["tons"] == 40 and o["sale"] == 1 and (o["price"], o["since"]) == (lot["price"], lot["since"]) and abs(cm.stock_value() - w0) < .02, f"40 of 60 tons leave storage, no money yet, worth as much as before ({text})")
    check(len(ks) > n0 and all((k["source_city"], k["source_company"], k["destination_city"], k["cargo_id"]) == ("Denver", "Venture", "Reno", "tyres") and "sold in Reno" in k["notes"] for k in ks), "contracts from the storage to Reno")
    check(cm.coming("dry", den["id"], 1) == 40 and cm.coming("dry", den["id"], 0) == 0 and "room for 44,092 lb" in cm.buy(boss, "steel", 30, den["id"])[1] and not cm.give_up(boss, "dry", den["id"])[0], "its room is kept, so it can go back")
    pg = page()
    check("Denver → Reno, to sell there" in pg and "going out" in pg and "Put back" in pg and "brings $" in pg, "the page shows it")
    p = cm.sale_price("tires", 0, "ats:reno", cm.state())
    check(p == round(cm.city_price("tires", "ats:reno", cm.state()) * .94, 2), "Reno's price, less the 6% fee")
    refused = []
    drive(waiting()[0]["id"], 15_000, during=lambda: refused.append(cm.sell_back(boss, order()["id"])[0]))
    t = db.one("SELECT * FROM cargo_trades ORDER BY id DESC LIMIT 1")
    check(refused == [False] and stock() == 20 and order()["tons"] == 25 and (t["kind"], t["tons"], t["amount"], t["city"]) == ("sell", 15, round(15 * p, 2), "Reno") and t["gain"] == round(15 * p - 15 * lot["price"], 2), "15 tons delivered: sold in Reno, nothing in storage")
    led = {r["category"]: r["a"] for r in db.q("SELECT category, ROUND(SUM(amount),2) a FROM ledger WHERE description LIKE '%of tires in Reno (load #%' GROUP BY category")}
    check(led == {"cargo stock": round(15 * lot["price"], 2), "cargo trading": t["gain"]} and "Sold 33,069 lb of tires in Reno for" in said(), f"the books add up, and the managers hear of it ({led})")
    was_ = cm.price
    cm.price = lambda k, d, s=None: was_(k, d, s) * (2 if k == "tires" else 1)
    p2 = cm.sale_price("tires", 0, "ats:reno", cm.state())
    drive(waiting()[0]["id"], 10_000, damage=0.2)
    t = db.one("SELECT * FROM cargo_trades WHERE kind='sell' ORDER BY id DESC LIMIT 1")
    check(p2 > p * 1.9 and (t["tons"], t["amount"]) == (8, round(8 * p2, 2)) and order()["tons"] == 15 and "arrived damaged" in said(), "the price on the day it's delivered counts, and the damaged 2 of 10 tons bring nothing")
    drive(waiting()[0]["id"], 5_000, damage=1.0)
    check(order()["tons"] == 10 and "ruined" in said() and t["id"] == db.val("SELECT MAX(id) FROM cargo_trades WHERE kind='sell'"), "a ruined load brings nothing")
    cm.price = was_
    drive(waiting()[0]["id"], 10_000, end="cancelled")
    check(order()["tons"] == 10 and stock() == 20 and waiting(), "cancelled in the game: still to be sold, its load open again")
    post(f"/dispatch/{waiting()[0]['id']}/cancel", {})
    cm.process()
    check(order()["paused"] == 1 and "Post loads" in page(), "cancelled in Dispatch: it waits")
    m0 = cash()
    r_ = post("/cargo-market/back", {"order": order()["id"]})
    check(r_.status_code == 302 and not order() and not waiting() and stock() == 30 and cash() == m0 and len(db.q("SELECT id FROM cargo_lots")) == 1 and db.one("SELECT * FROM cargo_lots")["since"] == lot["since"], "put back in storage with the rest, no money moves")
    pg = c.get("/cargo-market?cargo=tires&city=ats:reno").get_data(as_text=True)
    check('id="cm-send"' in pg and "in Denver: $" in pg and "Nothing in storage in another" in c.get("/cargo-market?cargo=tires&city=ats:denver").get_data(as_text=True), "Reno's page offers to sell it there, Denver's doesn't")
    r_ = post("/cargo-market/send", {"lot": lot["id"], "tons": "66139", "city": "ats:reno"})
    check(r_.status_code == 302 and order()["tons"] == 30 and stock() == 0 and post("/cargo-market/send", {"lot": "x", "tons": "1", "city": "ats:reno"}).status_code == 400, "sent on the page, in pounds: all of it, no crumbs")
    drive(waiting()[0]["id"], 44_000)
    check(not order() and not waiting() and stock() == 0, "a trailer bigger than what's left takes it all, once")
    if db.val("SELECT cold FROM cargo_storage WHERE id=?", (den["id"],)):
        cm.buy(boss, "fruit", 10, den["id"])
        fr = db.one("SELECT * FROM cargo_lots WHERE good='fruit'")
        cm.send(boss, fr["id"], 10, "ats:reno")
        wait(9)
        drive(waiting()[0]["id"], 10_000)
        t = db.one("SELECT * FROM cargo_trades WHERE kind='sell' ORDER BY id DESC LIMIT 1")
        check(t["good"] == "fruit" and t["price"] == round(cm.city_price("fruit", "ats:reno", cm.state()) * .7 * .94, 2), "fruit that got old on the way brings 70%")
        cm.buy(boss, "fruit", 10, den["id"])
        cm.send(boss, db.val("SELECT id FROM cargo_lots WHERE good='fruit'"), 10, "ats:reno")
        wait(17)
        check(not order() and not waiting() and "went bad" in told()[-1], "and too old, it's thrown away")
    else:
        check(False, "there's cold storage to test with")
    cm.buy(boss, "tires", 10, den["id"])
    cm.send(boss, db.val("SELECT id FROM cargo_lots WHERE good='tires'"), 10, "ats:reno")
    db.set_setting("units", "imperial")

    cm.buy(boss, "tires", 200, None, city="ats:reno")
    check(db.val("SELECT COUNT(*) FROM cargo_orders") == 1, "not more than there's room for")
    cm.buy(boss, "steel", 70, den["id"], city="ats:reno")
    check(db.val("SELECT COUNT(*) FROM cargo_orders") == 2, "one on its way in, one on its way out")
    want = round(cash() + cm.stock_value(), 2)
    cm.liquidate()
    check(abs(cash() - want) < .02 and not order() and not waiting() and not cm.places(), "a bankruptcy sells what's waiting too")


def tanks(c, post, boss, cash, page, days):
    print("Tanks and bulk storage")
    al = cm.cities()
    both = [k for k, x in al.items() if x["game"] == "ats" and all(x["stores"].values())]
    none = next(k for k, x in al.items() if x["game"] == "ats" and x["company"] and not x["stores"]["fuel"])
    only = next(k for k, x in al.items() if x["game"] == "ats" and x["stores"]["fuel"] and not x["company"])
    a, b = both[:2]
    check("Rent fuel tanks first" in cm.buy(boss, "crude", 1)[1] and "Rent food tanks first" in cm.buy(boss, "bulkmilk", 1)[1] and "Rent bulk storage first" in cm.buy(boss, "wheat", 1)[1], "each needs its own kind")
    check("Nobody rents out fuel tanks in" in cm.rent(boss, "fuel", none)[1], "not every city has them")
    m0 = cash()
    check(all(cm.rent(boss, k, a)[0] for k in ("silo", "fuel", "foodtank")) and cash() == m0 - 60 - 160 - 220 and len(cm.places()) == 1, "one of each in one city")
    at = cm.places()[0]
    check([at[cm.KEEPER[k]] for k in cm.SPECIAL] == [al[a]["stores"][k] for k in cm.SPECIAL] and at["company"] == "", "each at the company there that has it")
    check(all(cm.buy(boss, k, 20)[0] for k in ("wheat", "barley", "corn", "soybeans", "crude", "diesel", "gasoline", "propane", "bulkmilk", "vegoil", "juice"))
          and [cm.used(k) for k in ("silo", "fuel", "foodtank", "dry", "cold")] == [80, 80, 60, 0, 0], "loose crops, fuels and liquid food, 20 tons of each")
    check(not cm.buy(boss, "rye", 1)[0] and not cm.buy(boss, "steel", 1)[0] and not cm.give_up(boss, "fuel", at["id"])[0], "full is full, and steel doesn't go in a tank")
    pg = page()
    check(all(x in pg for x in ("Bulk storage", "Fuel tanks", "Food tanks", "Crude oil", "Vegetable oil", "Soybeans", 'data-kinds="', "food tank</span>", "Rent dry storage first")), "the page shows them")
    m0 = cash()
    days(1)
    check(cash() == m0 - 440 and "bulk storage 1, fuel tanks 1, food tanks 1" in db.val("SELECT description FROM ledger WHERE category='storage rent' ORDER BY id DESC"), "a day's rent for all of them")
    days(5), wait(6)
    told = [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? AND link='/cargo-market'", (boss,))]
    check("bulk milk in food tanks in" in told[-1] and cm.quality("bulkmilk", 8) == 0.8 and cm.quality("crude", 900) == cm.quality("wheat", 900) == 1, "bulk milk goes bad, oil and wheat keep")
    check(cm.rent(boss, "fuel", only)[0], "a city with tanks and no warehouse")
    x = next(p for p in cm.places() if f"ats:{p['city_id']}" == only)
    ok, text = cm.buy(boss, "crude", 20, x["id"], city=b)
    k = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
    check(ok and (k["cargo"], k["cargo_id"], k["source_company"], k["destination_company"]) == ("Crude Oil", "crude_oil", al[b]["stores"]["fuel"], al[only]["stores"]["fuel"]) and "no crude" not in k["notes"], f"hauled from tank to tank ({text})")
    cm.rent(boss, "foodtank", a)
    cm.buy(boss, "vegoil", 20, at["id"], city=b)
    k = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
    check(k["title"].startswith("Our vegetable oil to") and k["cargo_id"] == "fruit_juic_t" and "The game has no vegetable oil, so in the game it's fruit juice." in k["notes"], "ATS has no vegetable oil: it rides as fruit juice, and the contract says so")
    cm.liquidate()
    check(not cm.places() and not db.one("SELECT 1 FROM cargo_lots") and not db.one("SELECT 1 FROM cargo_orders"), "a bankruptcy empties them too")
    lists = {"ats": [{"id": "milk", "name": "Milk"}, {"id": "milk_t", "name": "Milk"}], "cities": {"ats": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]}, "companies": {"ats": []}}
    offer = "job_offer_data : _nameless.%s {\n target: \"y.b\"\n expiration_time: 9000\n urgency: 0\n shortest_distance_km: 100\n cargo: cargo.%s\n trailer_definition: trailer_def.%s\n units_count: 1\n}\n"
    save = savegame.Save("game_time: 10\n" + offer % ("1", "milk", "reefer") + offer % ("2", "milk_t", "foodtank"))
    save.companies = {("x", "a"): ["_nameless.1", "_nameless.2"], ("y", "b"): []}
    save.owner = {"_nameless.1": ("x", "a"), "_nameless.2": ("x", "a")}
    if len(save.offers) == 2:
        got = [savegame.plan_offer(save, "ats", {"cargo": "Milk", "cargo_id": i, "source_city_id": "a", "destination_city_id": "b"}, lists, {})["cargo"] for i in ("milk", "milk_t")]
        check(got == ["milk", "milk_t"], f"two cargoes named Milk: the right one goes into the game ({got})")
    else:
        check(False, f"the test's save has its offers ({save.offers})")


def routes(c, post, boss, mia, cash, page):
    print("Best routes, and who hauls them")
    from fmpro import cargoroutes as cr, compliance, contracts, distance, nextload
    db.ex("UPDATE jobs SET contract_id=NULL")
    for t in ("cargo_lots", "cargo_storage", "contracts", "cargo_orders", "cargo_loads", "cargo_trades"):
        db.ex(f"DELETE FROM {t}")
    look = lambda q="": c.get("/cargo-market/routes" + q).get_data(as_text=True)  # noqa: E731
    check("Rent storage first" in look(), "nothing without storage")
    economy.post("adjustment", 1_000_000, "test money")
    cm.rent(boss, "dry", "ats:denver")
    den = cm.places()[0]
    real, same = (distance.Table, nextload.rates, compliance.holds), cr.SAME
    al = cm.cities()
    far = {k: 100.0 + 10 * i for i, k in enumerate(sorted(x["city_id"] for x in al.values() if x["game"] == "ats"))}

    class Table:
        def __init__(self, game):
            pass

        def km(self, a, b):
            return (None, None) if "reno" in (a, b) else (far[b if a == "denver" else a], "map" if b == "elko" else "game")
    try:
        distance.Table, compliance.holds = Table, lambda uid, game: []
        nextload.rates = lambda game, *a: {"cargo": {"tires": (3.0, 1, 0)}, "avg": 2.0, "fuel": .5, "wear": .1, "pay": .4}
        cr._tables.clear()
        cm.buy(boss, "tires", 30, den["id"])
        lot, s = db.one("SELECT * FROM cargo_lots"), cm.process()
        cr.SAME = 9999
        rows = cr.best(s, limit=9999)
        cr.SAME = same
        check({r["how"] for r in rows} == {"send", "run", "haul"} and all(r["profit"] > 0 and r["g"]["kind"] == "dry" and r["km"] == far[r["city"].split(":")[1]] for r in rows)
              and [r["profit"] for r in rows] == sorted((r["profit"] for r in rows), reverse=True), f"all three kinds, best first, only what the storage takes ({len(rows)})")
        check(not any("reno" in r["city"] for r in rows) and all(al[r["city"]]["stores"]["dry"] for r in rows), "no city without a known distance, or where nobody takes the cargo")
        by = {h: next(r for r in rows if r["how"] == h and r["g"]["key"] == "tires") for h in ("send", "run", "haul")}
        a = by["send"]
        n, there, m = a["tons"], cm.city_price("tires", a["city"], s), cm.price("tires", s["day"], s["seed"])
        check(abs(a["cargo"] - n * (there * .94 - cm.worth(lot, s))) < .02 and abs(a["freight"] - a["km"] * 2) < .02 and a["cost"] == 0 and abs(a["profit"] - a["cargo"] - a["freight"]) < .02, "from storage: what it brings over selling it there, and the freight after fuel, wear and pay")
        a = by["run"]
        check(abs(a["cargo"] - (n * cm.city_price("tires", a["city"], s) * .94 - n * cm.order_price(m, n))) < .02 and a["cost"] == round(n * cm.order_price(m, n), 2), "bought on the market: sold there less what it cost")
        a = by["haul"]
        check(abs(a["cargo"] - (n * m * .94 - n * cm.order_price(cm.city_price("tires", a["city"], s), n))) < .02 and a["dst"]["city"] == "Denver", "bought elsewhere: worth in storage less what it cost")
        few = cr.best(s)
        check(len(few) <= 20 and max(sum(1 for r in few if (r["how"], r["g"]["key"]) == k) for k in {(r["how"], r["g"]["key"]) for r in few}) <= 3, "a short list, not one cargo all over")
        near, per = cr.best(s, "tires", 400, limit=9999), cr.best(s, by="km")
        check(near and all(r["km"] <= 400 and r["g"]["key"] == "tires" for r in near) and [r["per_km"] for r in per] == sorted((r["per_km"] for r in per), reverse=True), "one cargo, short trips, or the best per mile")
        pg = look("?cargo=tires&longest=500&by=km")
        check("mi</td>" in pg and " per mi" in pg and "Buy and post" in pg and "Post the load" in pg and "Mia" in pg and look("?cargo=x&longest=-1&by=y").count("<tr data-how") == len(few), "the page, in miles, and nonsense is ignored")
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        pg = d.get("/cargo-market/routes").get_data(as_text=True)
        check("<tr data-how" in pg and "/cargo-market/start" not in pg and dpost("/cargo-market/start", {"how": "send", "ref": lot["id"]}).status_code in (302, 403)
              and dpost("/cargo-market/assign", {"contract": "1"}).status_code in (302, 403) and not db.one("SELECT 1 FROM cargo_orders"), "a driver can look, not trade or assign")

        form = lambda r, **k: dict({"how": r["how"], "ref": r["lot"] or r["g"]["key"], "tons": r["tons"], "place": r["place"], "city": r["city"]}, **k)  # noqa: E731
        heard = lambda who: [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? ORDER BY id", (who,))]  # noqa: E731
        compliance.holds = lambda uid, game: ["CDL suspended"] if uid == mia else []
        m0 = cash()
        post("/cargo-market/start", form(by["run"], driver=mia))
        check(cash() == m0 and not db.one("SELECT 1 FROM cargo_orders") and db.val("SELECT COUNT(*) FROM cargo_lots") == 1, "a driver who can't be given loads: nothing is bought")
        compliance.holds = lambda uid, game: []
        post("/cargo-market/start", form(by["run"], driver=mia))
        o, k = db.one("SELECT * FROM cargo_orders"), db.q("SELECT * FROM contracts")
        check(o["sale"] == 1 and abs(cash() - m0 + by["run"]["cost"]) < .02 and len(k) == 1 and (k[0]["status"], k[0]["assigned_user_id"]) == ("assigned", mia) and "New dispatch" in heard(mia)[-1]
              and db.q("SELECT id, tons FROM cargo_lots") == [{"id": lot["id"], "tons": 30}], "bought, posted and given to Mia in one go; what was in storage stays")
        post("/cargo-market/start", form(by["send"]))
        k2 = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
        check(db.one("SELECT tons FROM cargo_lots")["tons"] == 30 - by["send"]["tons"] and k2["status"] == "open" and k2["assigned_user_id"] is None, "from storage, open to everyone")
        m0 = cash()
        post("/cargo-market/start", form(by["haul"], driver=boss))
        k3 = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
        check(abs(cash() - m0 + by["haul"]["cost"]) < .02 and k3["destination_city"] == "Denver" and k3["assigned_user_id"] == boss, "bought there, to storage")
        m0, n0 = cash(), db.val("SELECT COUNT(*) FROM contracts")
        bad = [post("/cargo-market/start", x).status_code for x in (form(by["run"], how="x"), form(by["send"], ref="x"), form(by["run"], driver="x"), form(by["run"], driver="9999"))]
        for x in (form(by["run"], city="ats:denver"), form(by["run"], city="ats:nowhere"), form(by["run"], city="ets2:lyon"), form(by["run"], tons="nan"), form(by["run"], place="99"), form(by["send"], ref="9999")):
            post("/cargo-market/start", x)
        check(bad == [400] * 4 and cash() == m0 and db.val("SELECT COUNT(*) FROM contracts") == n0, "made-up routes buy nothing")

        who = lambda i: (lambda r: (r["status"], r["assigned_user_id"]))(db.one("SELECT * FROM contracts WHERE id=?", (i,)))  # noqa: E731
        check(f'aria-label="Driver for load #{k2["id"]}"' in page(), "the Cargo Market page has a driver list for each load")
        post("/cargo-market/assign", {"contract": k2["id"], "driver": mia})
        check(who(k2["id"]) == ("assigned", mia) and str(k2["id"]) in heard(mia)[-1], "given to Mia")
        post("/cargo-market/assign", {"contract": k2["id"], "driver": boss})
        check(who(k2["id"]) == ("assigned", boss) and "isn't yours any more" in heard(mia)[-1], "moved to someone else, and Mia hears of it")
        post("/cargo-market/assign", {"contract": k2["id"], "driver": ""})
        check(who(k2["id"]) == ("open", None), "open to everyone again")
        compliance.holds = lambda uid, game: ["CDL suspended"]
        check(contracts.assign(k2["id"], mia, boss) == (False, "Mia can't be given a load: CDL suspended. Pick someone else, or leave the load open.") and who(k2["id"]) == ("open", None), "not to a driver who can't take it")
        compliance.holds = lambda uid, game: []
        j = db.insert("jobs", user_id=mia, status="in_progress", contract_id=k[0]["id"], cargo_mass=20000, started_at=1)
        db.update("contracts", k[0]["id"], job_id=j)
        check(not contracts.assign(k[0]["id"], boss, boss)[0] and who(k[0]["id"]) == ("assigned", mia), "nor once it's on the road")
        db.ex("DELETE FROM jobs WHERE id=?", (j,))
        other = db.insert("contracts", title="x", game="ats", destination_city="Reno", created_by=boss, created_at=1)
        check([post("/cargo-market/assign", {"contract": x, "driver": mia}).status_code for x in ("x", "99999", other)] == [400] * 3, "only the company's own cargo")
        nextload.rates = lambda game, *a: {"cargo": {}, "avg": None, "fuel": .01, "wear": 0.0, "pay": .4}
        check(all(abs(r["freight"] + r["km"] * .01) < .02 for r in cr.best(cm.state())) and "is counted once your company has delivered loads" in look(), "without any deliveries only fuel and wear count")
        db.set_setting("cargo_market_on", "0")
        check({r["how"] for r in cr.best(cm.state(), limit=9999)} <= {"send"} and not cr.start(boss, "run", "tires", 20, den["id"], by["run"]["city"])[0], "turned off: only what's in storage")
        db.set_setting("cargo_market_on", "1")
    finally:
        distance.Table, nextload.rates, compliance.holds = real
        cr.SAME = same
        cr._tables.clear()
    check(c.get("/cargo-market/routes").status_code == 200, "with the real distances too")


def main():
    folder = tempfile.mkdtemp(prefix="fmp-cargo-")
    was = cm.price, cm.offered
    try:
        c, post = bt.setup(bt.open_company(folder), "Cargo Freight", "CF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        cash = lambda: round(economy.balance(), 2)  # noqa: E731
        page = lambda: c.get("/cargo-market").get_data(as_text=True)  # noqa: E731

        def days(n, who=boss):
            db.ex("UPDATE users SET game_age=game_age+? WHERE id=?", (n * 1440, who))
            return cm.process()

        print("The game's cargoes")
        with open(os.path.join(os.path.dirname(cm.__file__), "cargo_list.json"), encoding="utf-8") as f:
            real = json.load(f)
        for g in ("ats", "ets2"):
            have = {x["id"] for x in real[g]}
            check(set(cm.GAME_CARGO) == set(cm.GOODS) and all(cm.GAME_CARGO[k][g] and set(cm.GAME_CARGO[k][g]) <= have for k in cm.GOODS), f"every market cargo is a real {g.upper()} cargo")

        print("Prices")
        seed = cm.state()["seed"]
        one = [cm.price("fruit", d, "x") for d in range(200)]
        cm._walks.clear()
        check(one == [cm.price("fruit", d, "x") for d in range(199, -1, -1)][::-1] and len(set(one)) > 100, "they change by the day, and are the same whenever they're asked")
        check(one != [cm.price("fruit", d, "y") for d in range(200)], "every company has its own")
        lv = [cm._walk(f"s{i}", k, d)[0] for i in range(12) for k in cm.GOODS for d in range(300)]
        check(0.45 < min(lv) < 0.85 and 1.2 < max(lv) < 1.9 and 0.96 < sum(lv) / len(lv) < 1.05, f"around the usual price ({min(lv):.2f} to {max(lv):.2f})")
        nw = [cm._walk(f"s{i}", k, d)[1] for i in range(12) for k in cm.GOODS for d in range(300)]
        check(35 < sum(map(abs, nw)) / len(cm.GOODS) < 100 and {-1, 1} <= set(nw), "news now and then, good and bad")
        of = [cm.offered("flour", d, "x") for d in range(200)]
        check(40 <= min(of) < 45 and 115 < max(of) <= 120, "40 to 120 tons of flour a day")

        cm.offered = lambda k, d, s=None: 60
        prices = {}
        cm.price = lambda k, d, s=None: float(prices.get(k, cm.GOODS[k]["usual"]))

        print("Cities")
        al = cm.cities()
        den = al["ats:denver"]
        check(den["label"] == "Denver, Colorado" and den["company"] == "Venture" and "ets2:lyon" in al and "ats:carlsbad" not in al, "both games' cities, with who rents out storage, none without a company")
        n_st = {g: sum(1 for x in al.values() if x["game"] == g and x["company"]) for g in cm.STORES}
        check(n_st["ats"] > 180 and n_st["ets2"] > 180 and not al["ats:houston"]["company"], f"storage in many of them, not all ({n_st})")
        names = {g: {x["id"] for x in real["companies"][g]} for g in cm.STORES}
        check(all(set(cm.STORES[g]) <= names[g] for g in cm.STORES), "every storage company is a real one")
        n_st = {f"{g} {k}": sum(1 for x in al.values() if x["game"] == g and x["stores"][k]) for g in cm.STORES for k in cm.SPECIAL}
        check(all(set(cm.SPECIAL[k][g]) <= names[g] for g in cm.STORES for k in cm.SPECIAL) and min(n_st.values()) > 60, f"and so is every one with tanks or bulk storage ({n_st})")
        check(all(x["stores"]["dry"] == x["stores"]["cold"] == x["company"] for x in al.values()), "a warehouse has both dry and cold")
        db.insert("map_depots", game="ats", company_id="ven_whs", city_id="atlanta", company="Venture", city="Atlanta", region="Georgia")
        check(cm.cities()["ats:atlanta"]["label"] == "Atlanta, Georgia" and cm.cities()["ats:atlanta"]["company"] == "Venture", "a map mod's city too")
        for x in ("denver", "atlanta"):
            db.ex("INSERT INTO map_cities(game, city_id) VALUES ('ats', ?)", (x,))
        check([k for k in cm.cities() if k.startswith("ats")] == ["ats:denver", "ats:atlanta"], "a scanned save: only the cities it has")
        db.ex("DELETE FROM map_cities")
        s = dict(cm.state(), seed="x")
        lv = [[cm.city_level(k, c_, d, "x") for d in range(60)] for k in ("flour", "meat") for c_ in list(al)[:150]]
        flat = [v for r in lv for v in r]
        check(min(flat) >= 0.92 and max(flat) <= 1.08 and 0.99 < sum(flat) / len(flat) < 1.01, f"city prices within 8% of the market's ({min(flat):.2f} to {max(flat):.2f})")
        check(max(abs(a - b) for r in lv for a, b in zip(r, r[1:])) < 0.05 and all(len(set(r)) > 5 for r in lv) and cm.city_level("flour", "ats:denver", 7, "x") != cm.city_level("flour", "ats:denver", 7, "y"), "they drift from day to day, each company its own")
        b = cm.city_board(s, "flour", al)
        check(len(b["low"]) == len(b["high"]) == 8 and b["low"][0]["price"] < 350 < b["high"][0]["price"] and b["low"][0]["price"] == cm.city_price("flour", b["low"][0]["key"], s), "the cheapest and the dearest for a cargo")
        check(cm.CITY_MOST * 2 < 0.2, "a gap of 16% at most between two cities")

        print("Storage")
        check('href="/cargo-market"' in page() and "None rented yet" in page(), "in the menu, nothing rented")
        db.set_setting("cargo_market_on", "0")
        check(not cm.buy(boss, "flour", 1)[0] and not cm.rent(boss, "dry")[0] and 'id="cm-off"' in page() and 'href="/cargo-market"' not in c.get("/").get_data(as_text=True), "off: no renting or buying")
        db.set_setting("cargo_market_on", "1")
        m0 = cash()
        check("Rent dry storage first" in cm.buy(boss, "flour", 1)[1] and cash() == m0, "nowhere to put it")
        check("Pick a city" in cm.rent(boss, "dry")[1] and cm.rent(boss, "dry", "ats:denver")[0] and cash() == m0 - 80 and cm.state()["dry"] == 1, "a dry unit: the first day is paid")
        check(not cm.rent(boss, "warm")[0] and not cm.give_up(boss, "cold")[0], "only what there is")

        print("Buying")
        r_ = cm.buy(boss, "flour", 10)
        check(r_[0] and "off" not in r_[1] and cash() == m0 - 80 - 3500 and cm.used("dry") == 10, "10 metric tons of flour at 350: the full price")
        r_ = cm.buy(boss, "flour", 11)
        check(r_[0] and "5% off for buying over 22,046 lb" in r_[1] and cash() == m0 - 3580 - 3657.5, "11 tons: 5% off all of them")
        check(all(cm.order_price(p, n) >= p * (1 - cm.FEE) for p in (350, 8000) for n in (1, 10, 11, 800)), "buying in bulk to sell at once never pays")
        check("only 85,980 lb" in cm.buy(boss, "flour", 40)[1] and cm.buy(boss, "flour", 39)[0] and "No flour left" in cm.buy(boss, "flour", 1)[1], "60 for sale today, no more")
        check(not cm.buy(boss, "fruit", 1)[0] and not cm.buy(boss, "lumber", 21)[0] and cm.buy(boss, "lumber", 20)[0], "fruit needs cold storage, and the unit holds 80")
        check(not cm.buy(boss, "gold", 1)[0] and not any(cm.buy(boss, "steel", v)[0] for v in ("", "x", 0, -2, "nan", "inf", None, 9999)), "nonsense is turned away")
        check(not cm.give_up(boss, "dry")[0], "a unit in use can't be given up")
        cm.rent(boss, "dry")
        prices["electronics"] = 9e6
        check("doesn't have" in cm.buy(boss, "electronics", 1)[1], "no money, no cargo")

        check("Nobody rents out" in cm.rent(boss, "dry", "ats:houston")[1] and "Pick a city" in cm.rent(boss, "dry", "ats:nowhere")[1], "only where someone rents it out")
        check(cm.rent(boss, "dry", "ats:atlanta")[0] and "Pick the city" in cm.buy(boss, "steel", 1)[1], "a second city: which one has to be picked")
        atl = next(p for p in cm.places() if p["city"] == "Atlanta")
        prices.pop("electronics", None)
        check(cm.buy(boss, "steel", 1, atl["id"])[0] and cm.used("dry", atl["id"]) == 1 and "Atlanta" in page() and "stored in Atlanta" in db.val("SELECT description FROM ledger WHERE category='cargo stock' ORDER BY id DESC"), "cargo stays in its own city")
        check(not cm.buy(boss, "steel", 1, "x")[0] and not cm.buy(boss, "steel", 1, 999)[0] and not cm.give_up(boss, "dry", atl["id"])[0], "no made-up place, and one in use stays")
        cm.sell(boss, db.val("SELECT id FROM cargo_lots WHERE place=?", (atl["id"],)), 1)
        check(cm.give_up(boss, "dry", atl["id"])[0] and [p["city"] for p in cm.places()] == ["Denver"], "empty, it can go")
        pg = c.get("/cargo-market?cargo=meat&city=ats:reno").get_data(as_text=True)
        check("Cheapest for frozen meat" in pg and 'id="cm-one-city"' in pg and "Reno, Nevada" in pg and c.get("/cargo-market?cargo=zz&city=zz").status_code == 200, "the page shows a cargo's best cities and one city's prices")

        print("Time")
        m0 = cash()
        db.ex("UPDATE users SET game_age=game_age+50000 WHERE id=?", (mia,))
        check(cm.process()["day"] == 0 and cash() == m0, "another driver's clock doesn't move the market")
        s = days(3)
        check(s["day"] == 3 and cash() == m0 - 3 * 160 and cm.process() and cash() == m0 - 480, "3 game days: 3 days' rent for 2 units, once")
        check(cm.buy(boss, "flour", 20)[0] and cm.used("dry") == 100, "a new day, new cargo for sale")
        db.ex("UPDATE users SET role='driver' WHERE id=?", (boss,))
        db.ex("UPDATE users SET role='owner' WHERE id=?", (mia,))
        m0 = cash()
        check(cm.process()["day"] == 3 and cash() == m0 and days(1, mia)["day"] == 4, "a new Owner with another clock: no jump, then theirs counts")
        db.ex("UPDATE users SET role='driver' WHERE id=?", (mia,))
        db.ex("UPDATE users SET role='owner' WHERE id=?", (boss,))
        cm.process()

        print("Selling")
        lot = db.one("SELECT * FROM cargo_lots WHERE good='flour' ORDER BY id")
        prices["flour"] = 500.0
        m0 = cash()
        check(cm.worth(lot, cm.state()) == 470 and cm.sell(boss, lot["id"], 4)[0] and cash() == m0 + 1880 and db.one("SELECT tons FROM cargo_lots WHERE id=?", (lot["id"],))["tons"] == 6, "4 of 10 tons, less the 6% fee")
        rows = {r["category"]: r["amount"] for r in db.q("SELECT category, amount FROM ledger ORDER BY id DESC LIMIT 2")}
        check(rows == {"cargo stock": 1400.0, "cargo trading": 480.0}, f"the books: 1,400 back, 480 made ({rows})")
        check(not cm.sell(boss, lot["id"], 7)[0] and not cm.sell(boss, 999, 1)[0], "not more than there is")
        prices["lumber"] = 500.0
        lum = db.one("SELECT * FROM cargo_lots WHERE good='lumber'")
        check("lost" in cm.sell(boss, lum["id"], 20)[1] and not db.one("SELECT 1 FROM cargo_lots WHERE good='lumber'"), "sold at a loss, and gone")
        got = []
        lot = db.one("SELECT * FROM cargo_lots WHERE good='flour' ORDER BY id")
        n0 = db.val("SELECT COUNT(*) FROM cargo_trades WHERE kind='sell'")
        ts = [threading.Thread(target=lambda: got.append(cm.sell(boss, lot["id"], lot["tons"])[0])) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(got.count(True) == 1 and db.val("SELECT COUNT(*) FROM cargo_trades WHERE kind='sell'") == n0 + 1, "six clicks at once sell it once")

        print("Cold storage")
        cm.rent(boss, "cold")
        check(cm.buy(boss, "fruit", 40)[0] and cm.used("cold") == 40, "fruit in cold storage")
        lot = db.one("SELECT * FROM cargo_lots WHERE good='fruit'")
        told = lambda: [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? AND link='/cargo-market' ORDER BY id", (boss,))]  # noqa: E731
        val = lambda: cm.worth(db.one("SELECT * FROM cargo_lots WHERE id=?", (lot["id"],)), cm.state())  # noqa: E731
        days(9)
        check(val() == 1034 and not told() and "Fresh 6 more days<" in page(), "9 game days in one evening: as fresh as it was")
        wait(5)
        check(val() == 1034 and not told() and "Fresh 1 more day<" in page(), "5 real days: still fresh")
        wait(1)
        check(val() == 1034 and len(told()) == 1 and "Last fresh day" in page() and "loses worth from" in page(), "the 6th: a warning, once")
        import datetime
        import time
        from fmpro import calview
        day = lambda n: datetime.date.today() + datetime.timedelta(days=n)  # noqa: E731
        ev = {e["iso"]: e["spoil"] for e in calview.schedule()["events"] if e["spoil"]}
        check(ev == {day(1).isoformat(): ["🍎 Fresh fruit in Denver starts to lose its worth"], day(10).isoformat(): ["🍎 Fresh fruit in Denver is thrown away"]}, f"both dates are on the Schedule calendar, next month's too, and only cargo it bought ({ev})")
        dash = c.get("/").get_data(as_text=True)
        check("cal-ev-spoil" in dash and "Cargo spoils" in dash and f'cal-ev-date">{calview.short_date(day(10))}<' in dash, "the dashboard shows them")
        old = calview.schedule((day(0).replace(day=1) - datetime.timedelta(days=62)).isoformat())
        check(not old["spoils"], "not months before")
        cm.buy(boss, "steel", 1), db.insert("cargo_lots", place=lot["place"], good="fruit", tons=1, price=1, since=lot["since"] - 6 * 86400, created_at=time.time())
        check({e["iso"]: e["spoil"] for e in calview.schedule()["events"] if e["spoil"]} == ev, "cargo that keeps isn't there, and two lots of the same are there once")
        db.ex("DELETE FROM cargo_lots WHERE good='fruit' AND price=1"), db.ex("DELETE FROM cargo_lots WHERE good='steel'")
        wait(3)
        check(cm.quality("fruit", 9) == 0.7 and val() == 723.8 and len(told()) == 1 and "70% of its worth left" in page(), "3 days later: 70% of its worth")
        m0 = cash()
        wait(7)
        check(not db.one("SELECT 1 FROM cargo_lots WHERE good='fruit'") and cash() == m0 and "41,800 lost" in told()[-1] and "Spoiled" in page(), "10 days past fresh: thrown away, and no money leaves the account")
        check(cm.quality("steel", 5000) == 1, "steel keeps")

        print("The rest of the company's money")
        check(all(k in savemoney.KEPT for k in ("cargo stock", "cargo trading", "storage rent")) and "cargo stock" in cashflow.SKIP and "cargo stock" in reports.TRANSFERS and "cargo stock" in taxes.NOT_PROFIT
              and income.kind_of("cargo stock") == "stock" and income.kind_of("cargo trading") == "earned", "stock is money moved, trading is profit or loss")
        b0, m0 = shares.book_value(), cash()
        cm.buy(boss, "steel", 10)
        check(abs(b0 - shares.book_value() - 16000 * .06) < .01 and bankruptcy.money()["cargo"] == cm.stock_value() > 15000, "cargo counts in what the company is worth, and in a bankruptcy")
        want = round(bankruptcy.money()["balance"] + cm.stock_value(), 2)
        bankruptcy._cash_in(None)
        s = cm.state()
        check(cash() == want and not db.one("SELECT 1 FROM cargo_lots") and s["dry"] == s["cold"] == 0, "filing sells it all and gives up the storage")

        tanks(c, post, boss, cash, page, days)
        print("The page")
        db.set_setting("units", "metric")
        check("rented" in post("/cargo-market/rent", {"kind": "dry", "city": "ats:denver"}).headers.get("Location", "") or cm.state()["dry"] == 1, "rent")
        at = cm.places()[0]["id"]
        post("/cargo-market/buy", {"good": "food", "tons": "20"})
        lot = db.one("SELECT * FROM cargo_lots")
        pg = page()
        check(lot["tons"] == 20 and 'id="cm-stock"' in pg and pg.count("data-good=") == len(cm.GOODS) and "Packaged food" in pg and "<svg" in pg and "$22,800" in pg and "$22,560" in pg and "over 10.0 t" in pg and "Per metric ton today" in pg and "20.0 t" in pg and "new prices in about 24 game hours" in pg, "bought on the page, with every cargo and its price line")
        check(post("/cargo-market/sell", {"lot": "x", "tons": "1"}).status_code == 400, "a made-up lot")
        post("/cargo-market/drop", {"kind": "dry", "place": at})
        check(cm.state()["dry"] == 1, "a unit in use stays")
        post("/cargo-market/sell", {"lot": lot["id"], "tons": "20"})
        post("/cargo-market/drop", {"kind": "dry", "place": at})
        check(cm.state()["dry"] == 0 and not cm.places() and not db.one("SELECT 1 FROM cargo_lots"), "sold, and the unit given up")
        db.set_setting("units", "imperial")

        print("Pounds, like in Dispatch")
        post("/cargo-market/rent", {"kind": "dry", "city": "ats:denver"})
        m0 = cash()
        post("/cargo-market/buy", {"good": "food", "tons": "44,000"})
        lot = db.one("SELECT * FROM cargo_lots")
        pg = page()
        check(abs(lot["tons"] - 19.958064) < 1e-5 and cash() == m0 - round(lot["tons"] * 1140, 2), "44,000 lb bought: 19.96 metric tons, at the over-10-tons price")
        check("44,000 lb" in pg and 'value="44000"' in pg and "Per 1,000 lb today" in pg and "$544" in pg and "$517 over 22,046 lb" in pg and "metric ton" not in pg[pg.index('id="cm-storage"'):], "the page is in pounds, prices for 1,000 lb")
        led = db.val("SELECT description FROM ledger WHERE category='cargo stock' ORDER BY id DESC")
        check("bought 44,000 lb of packaged food, stored in Denver" in led, "and so are the books")
        post("/cargo-market/buy", {"good": "lumber", "tons": "132277"})
        check(db.val("SELECT tons FROM cargo_lots WHERE good='lumber'") == 60 and "None" in page(), "all there is, though 60 tons is a hair over 132,277 lb")
        post("/cargo-market/sell", {"lot": lot["id"], "tons": "20000"})
        left = db.one("SELECT tons FROM cargo_lots WHERE id=?", (lot["id"],))["tons"]
        check(abs(left * 1000 / 0.45359237 - 24000) < 0.01 and "24,000 lb" in page(), "20,000 lb sold, 24,000 left")
        post("/cargo-market/sell", {"lot": lot["id"], "tons": "24001"})
        check(db.one("SELECT tons FROM cargo_lots WHERE id=?", (lot["id"],))["tons"] == left, "a pound more than there is: no")
        post("/cargo-market/sell", {"lot": lot["id"], "tons": "24000"})
        post("/cargo-market/sell", {"lot": db.val("SELECT id FROM cargo_lots"), "tons": "132277"})
        check(not db.one("SELECT 1 FROM cargo_lots") and cm.used("dry") == 0, "all of it sold, with no crumbs left behind")
        n0 = db.val("SELECT COUNT(*) FROM cargo_trades")
        for v in ("", "abc", "-5", "0", "nan", "9e99"):
            post("/cargo-market/buy", {"good": "food", "tons": v})
        check(db.val("SELECT COUNT(*) FROM cargo_trades") == n0, "nonsense is turned away")
        post("/cargo-market/drop", {"kind": "dry", "place": cm.places()[0]["id"]})
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        pg = d.get("/cargo-market").get_data(as_text=True)
        check(d.get("/cargo-market").status_code == 200 and "/cargo-market/buy" not in pg and "Managers and the Owner buy and sell" in pg, "a driver can look")
        dpost("/cargo-market/rent", {"kind": "dry", "city": "ats:denver"})
        check(cm.state()["dry"] == 0, "but not spend")
        check('name="cargo_market_on"' in c.get("/settings?tab=economy").get_data(as_text=True), "the switch in Settings")
        haul(c, post, boss, cash, page, days, told)
        routes(c, post, boss, mia, cash, page)
        cm.price, cm.offered = was
        check(c.get("/cargo-market").status_code == 200 and cm.state()["seed"] == seed, "with the real prices too")
    finally:
        cm.price, cm.offered = was
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
