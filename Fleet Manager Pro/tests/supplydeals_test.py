"""Weekly supply deals (supplydeals.py) and the sites of rival companies (rivalsites.py): a throw-away company.

    python tests/supplydeals_test.py
"""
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
from fmpro import auth, cargomarket as cm, db, economy, income, industries as ind, mergers, rivals, rivalshares as rs, rivalsites as rv, savemoney, supplydeals as sd, supplyruns as sr  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-deals-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Deal Freight", "DF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        auth.create_user("mia", "Mia", "preview12", "driver")
        page = lambda who=c, u="/industries": who.get(u).get_data(as_text=True)  # noqa: E731
        cash = lambda: round(economy.balance(), 2)  # noqa: E731
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        told = lambda t: db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?", (boss, f"%{t}%"))  # noqa: E731
        stock = lambda good: round(db.val("SELECT SUM(tons) FROM cargo_lots WHERE good=?", (good,), 0) or 0, 4)  # noqa: E731
        deal = lambda i: db.one("SELECT * FROM supply_deals WHERE id=?", (i,))  # noqa: E731
        opened = lambda: db.q("SELECT * FROM contracts WHERE status IN ('open','assigned') ORDER BY id")  # noqa: E731

        def days(n):
            db.ex("UPDATE users SET game_age=game_age+? WHERE id=?", (n * 1440, boss))
            return cm.process()

        def deliver(cid, tons=20, damage=0):
            k, t = db.one("SELECT * FROM contracts WHERE id=?", (cid,)), time.time()
            j = db.insert("jobs", user_id=boss, game=k["game"], cargo=k["cargo"], cargo_id=k["cargo_id"], source_city=k["source_city"], destination_city=k["destination_city"],
                          status="delivered", started_at=t, finished_at=t, cargo_mass=tons * 1000, cargo_damage=damage)
            db.update("contracts", cid, status="completed", job_id=j)
            cm.process()

        def offer(**k):
            to = al[there]
            return db.insert("supply_deals", **dict(dict(good="wheat", game="ats", city_id=to["city_id"], city=to["city"], region=to["region"], company=to["stores"]["silo"], tons=40, price=300, weeks=4, day=0, created_at=time.time()), **k))

        print("Offers")
        db.set_setting("rivals_on", "0")
        al = {k: x for k, x in cm.cities().items() if x["game"] == "ats"}
        db.insert("trucks", brand="A", model="B", game="ats", status="active", created_at=time.time())
        days(1)
        check(not db.val("SELECT COUNT(*) FROM supply_deals") and 'id="ind-deals"' not in page(), "none while Industries is off")
        db.set_setting("industries_on", "1"), db.set_setting("industries_seasons", "0"), db.set_setting("industries_breakdowns", "0")
        economy.post("adjustment", 9_000_000, "test money")
        s = cm.process()
        rows = db.q("SELECT * FROM supply_deals")
        check(len(rows) == sd.OFFERS and page().count("data-offer=") == sd.OFFERS and "You need" in page(), "five offers, and what's needed for them")
        home, there, third = [k for k, x in al.items() if x["stores"]["silo"]][:3]
        farm = al[home]["city_id"]
        assert ind.buy(boss, "grain", home, "wheat")[0]
        cm.process()
        w = db.q("SELECT * FROM supply_deals WHERE good='wheat'")
        check(len(w) >= 1 and w[-1]["city_id"] != farm and w[-1]["tons"] <= ind.rate("grain", "wheat") * 7 * .6 + .01, "a new farm brings an offer for its wheat, for no more than it can make")
        n = db.val("SELECT COUNT(*) FROM supply_deals")
        cm.process(), days(1)
        check(db.val("SELECT COUNT(*) FROM supply_deals") == n, "the same ones all week")
        for d in db.q("SELECT * FROM supply_deals"):
            usual, now = cm.GOODS[d["good"]]["usual"], cm.price(d["good"], d["day"], s["seed"])
            if not 1.05 <= d["price"] / ((usual + now) / 2) <= 1.15:
                check(False, f"price of {d['good']}")
        ids = {r["id"] for r in db.q("SELECT id FROM supply_deals")}
        days(7 - cm.process()["day"] % 7)
        new = {r["id"] for r in db.q("SELECT id FROM supply_deals")}
        check(not ids & new and len(new) == sd.OFFERS and db.val("SELECT COUNT(*) FROM supply_deals WHERE good='wheat'") == 1, "new ones the next week, one of them for the wheat")

        print("Signing")
        db.ex("DELETE FROM supply_deals"), db.ex("DELETE FROM cargo_lots")
        did = offer()
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        for what in ("sign", "change", "end"):
            dpost(f"/industries/deals/{what}", {"deal": did, "from": farm})
        check(deal(did)["status"] == "offer" and "Sign the deal" not in page(d) and 'id="ind-deals"' in page(d), "a driver sees offers but can't sign")
        check(not sd.sign(boss, did, "nowhere")[0] and not sd.sign(boss, did, farm, 9)[0] and not sd.sign(boss, 999, farm)[0], "only from the company's own storage")
        check(c.post("/industries/deals/sign", data={"deal": "x"}).status_code in (400, 403) and post("/industries/deals/sign", {"deal": "x"}).status_code == 400, "and only a real one")
        post("/industries/deals/sign", {"deal": did, "from": farm, "loads": "2"})
        day0 = cm.process()["day"]
        check(deal(did)["status"] == "active" and deal(did)["due"] == day0 + 7 and not opened() and "have a full load of it yet" in page(), "signed: seven days to go, nothing to haul yet")
        days(2)
        k = opened()
        check(len(k) == 1 and k[0]["destination_company"] == al[there]["stores"]["silo"] and "supply deal" in k[0]["notes"] and f"Load #{k[0]['id']}" in page() and "supply deal</a>" in page(u="/cargo-market"), "the farm's first full trailer goes to the customer")
        n0 = cm.trailer_tons("wheat", "ats")

        print("Delivering")
        b0 = cash()
        deliver(k[0]["id"], n0)
        check(deal(did)["got"] == n0 and cash() == round(b0 + n0 * 300, 2) and led("supply deals") == round(n0 * 300, 2) and led("cargo trading") == 0, f"{n0} t at the deal's price, without a fee")
        days(2)
        k = opened()
        check(len(k) == 1, "then the rest of the week")
        deliver(k[0]["id"], n0, .1)
        got = deal(did)["got"]
        check(abs(got - min(40, n0 * 1.9)) < .01 and not opened() and "Week is full" in page(), f"damaged cargo doesn't count, but from 90% the week is full ({got} t)")
        days(3)
        x = deal(did)
        check(x["week"] == 1 and not x["short"] and not x["got"] and x["due"] == day0 + 14 and led("deal penalty") == 0, "the next week starts, without a penalty")
        check(savemoney and "supply deals" in savemoney.EARNED and "deal penalty" in savemoney.KEPT and page(u="/income") and page(u="/finance") and page(u="/expenses"), "the money pages know it")

        print("Short weeks")
        for k in opened():
            cid = k["id"]
        n_out = db.val("SELECT SUM(tons) FROM cargo_orders WHERE deal_id=?", (did,), 0)
        check(0 < n_out <= 40, "loads for the new week are posted")
        days(5)
        check(told("still needs") == 1, "two days before the end the managers are told")
        b0 = led("deal penalty")
        days(2)
        x = deal(did)
        check(x["short"] == 1 and led("deal penalty") == b0 - 3000 and told("was") >= 1 and "one more ends it" in page(), "an empty week costs a quarter: $3,000")
        moving = db.insert("jobs", user_id=boss, game="ats", cargo="x", source_city="a", destination_city="b", status="in_progress", started_at=time.time(), cargo_mass=20_000)
        db.update("contracts", cid, status="assigned", assigned_user_id=boss, job_id=moving)
        have, out = stock("wheat"), db.val("SELECT SUM(tons) FROM cargo_orders WHERE deal_id=?", (did,), 0)
        days(7)
        check(deal(did)["status"] == "lost" and led("deal penalty") == b0 - 6000 and told("ended the supply deal") == 1, "a second one ends the deal")
        check(db.val("SELECT COUNT(*) FROM cargo_orders WHERE deal_id=?", (did,)) == 1 and len(opened()) == 1 and out and stock("wheat") >= have, "the load on the road goes on, the others are back in storage")
        db.update("jobs", moving, status="delivered", finished_at=time.time())
        db.update("contracts", cid, status="completed")
        t0, p0 = led("cargo trading"), led("supply deals")
        cm.process()
        check(led("supply deals") == p0 and led("cargo trading") > t0 and not db.val("SELECT COUNT(*) FROM cargo_orders"), "and sells at the city's own price")

        print("Changing, ending, turned off")
        did = offer(weeks=1)
        assert sd.sign(boss, did, farm)[0]
        assert opened()
        day = cm.process()["day"]
        db.set_setting("industries_on", "0")
        days(20)
        check(deal(did)["due"] == day + 27 and deal(did)["status"] == "active" and "Waiting while Industries is off" in page(), "turned off, a deal waits")
        db.set_setting("industries_on", "1")
        cm.rent(boss, "silo", third)
        post("/industries/deals/change", {"deal": did, "from": al[third]["city_id"], "loads": "3"})
        x = deal(did)
        check(x["from_id"] == al[third]["city_id"] and x["loads"] == 3 and not opened(), "its cargo can come from somewhere else")
        full = db.one("SELECT id FROM cargo_storage WHERE city_id=?", (al[third]["city_id"],))["id"]
        db.insert("cargo_lots", place=full, good="wheat", tons=79, price=200, since=time.time(), created_at=time.time())
        cm.process()
        k = opened()
        check(len(k) == 2, "two loads at once for 40 t")
        g0 = led("supply deals")
        for y in k:
            deliver(y["id"], db.val("SELECT o.tons FROM cargo_orders o JOIN cargo_loads l ON l.order_id=o.id WHERE l.contract_id=?", (y["id"],)))
        check(abs(led("supply deals") - g0 - 40 * 100) < 1 and deal(did)["got"] == 40, "bought cargo: only what was made on it is earned")
        days(7)
        check(deal(did)["status"] == "done" and told("is done") == 1, "after its last week it's done")
        did = offer()
        assert sd.sign(boss, did, al[third]["city_id"])[0]
        have, b0 = stock("wheat") + db.val("SELECT SUM(tons) FROM cargo_orders", (), 0), cash()
        post("/industries/deals/end", {"deal": did})
        check(deal(did)["status"] == "lost" and cash() == b0 - 3000 and abs(stock("wheat") - have) < .01 and not opened(), "ended early for $3,000, the cargo is back")
        ids = [offer() for _ in range(sd.MOST + 1)]
        check([sd.sign(boss, i, farm)[0] for i in ids] == [True] * sd.MOST + [False], "six at once at most")
        first = opened()[0]["id"] if opened() else None
        if first:
            db.update("contracts", first, status="cancelled")
            cm.process()
            check("A load was called off" in page(), "a load called off holds its deal up")
        x = db.one("SELECT * FROM industry_sites")
        check(not ind.sell(boss, x["id"])[0], "a yard with cargo for a deal can't be sold")
        cm.liquidate(), ind.liquidate()
        check(not db.val("SELECT COUNT(*) FROM supply_deals WHERE status='active'") and not db.val("SELECT COUNT(*) FROM cargo_orders"), "a bankruptcy ends them")
        db.ex("DELETE FROM supply_deals")

        print("Rivals with sites")
        db.set_setting("rivals_on", "1")
        db.ex("DELETE FROM rivals")
        rival = lambda name, **k: db.insert("rivals", **dict(dict(game="ats", name=name, home="Nevada", fleet=12, cash=100_000, share=.3, created_at=time.time()), **k))  # noqa: E731
        first = [rival(f"Rival {i}", home=("Nevada", "Texas", "Utah")[i % 3]) for i in range(24)]
        held = rival("Held Lines")
        assert rs.buy(boss, held, 100)[0]
        db.set_setting("industries_on", "0")
        check(rv.process() == 0, "none while Industries is off")
        db.set_setting("industries_on", "1")
        n = rv.process()
        each = [len(rv.of(i)) for i in first]
        check(n == sum(each) and set(each) == {0, 1, 2} and not rv.of(held), f"rivals have none to two to begin with ({n} for 24), but none jumps in worth while the company owns part of it")
        check(rv.process() == 0, "once")
        far = [x for x in db.q("SELECT x.*, r.home FROM rival_sites x JOIN rivals r ON r.id=x.rival_id") if x["region"] and x["region"] != x["home"]]
        check(len(far) < n / 2, f"most stand in their home region ({n - len(far)} of {n})")
        check(len({(x["kind"], x["city_id"]) for x in db.q("SELECT * FROM rival_sites")}) == n, "never two of a kind in a city")
        one = next(i for i in first if rv.of(i))
        r = db.one("SELECT * FROM rivals WHERE id=?", (one,))
        with_ = mergers.valuation(r)
        saved = db.q("SELECT * FROM rival_sites WHERE rival_id=?", (one,))
        rv.gone(one)
        check(abs(with_ - mergers.valuation(r) - sum(ind.price(x["kind"]) * .7 for x in saved)) < 101, "they count in what it's worth")
        for x in saved:
            db.insert("rival_sites", **{k: v for k, v in x.items() if k != "id"})
        check(saved[0]["city"] in page(u="/rivals") and saved[0]["city"] in page(u="/mergers"), "and show on both pages")

        print("Rivals and deals")
        db.ex("DELETE FROM rival_sites")
        db.insert("rival_sites", rival_id=one, kind="grain", good="wheat", game="ats", city_id=al[third]["city_id"], city=al[third]["city"], created_at=0)
        day = cm.process()["day"]
        did = offer(rival_id=one, until=day + 2)
        check("wants it too" in page() and "in 2 game days" in page(), "an offer a rival wants says so")
        c0 = db.val("SELECT cash FROM rivals WHERE id=?", (one,))
        db.set_setting("supply_deals_seen", f"{(day + 2) // 7}")
        days(2)
        check(deal(did)["status"] == "taken" and not sd.sign(boss, did, farm)[0] and "took this one" in page() and db.val("SELECT cash FROM rivals WHERE id=?", (one,)) == c0 + 4800, "wait too long and it's gone")
        assert ind.buy(boss, "grain", home, "wheat")[0]
        did = offer()
        assert sd.sign(boss, did, farm)[0]
        check("has it now" in sd.end(boss, did)[1], "a customer that's dropped goes to the rival")

        print("A rival's week")
        rng = random.Random(3)
        check(abs(rv.week(r, 0, rng, 0) - 4000) < 1, "a farm brings $4,000 a week")
        check(rv.week(r, -50_000, rng, 0) > 0 and not rv.of(one) and rivals.week_key(), "it sells sites before it goes broke")
        db.ex("UPDATE rivals SET cash=5000000 WHERE id=?", (one,))
        tries, usual, rv.BUYS = 0, rv.BUYS, 1
        r = db.one("SELECT * FROM rivals WHERE id=?", (one,))
        cash_ = 5_000_000
        for _ in range(5):
            cash_ = rv.week(r, cash_, rng, 0)
        rv.BUYS = usual
        check(len(rv.of(one)) == rv.MOST and cash_ < 5_000_000 and told(f"{r['name']} bought a") == 3, "one with money buys up to three")
        db.set_setting("rivals_last_week", str(time.time() - 8 * 86400))
        check(rivals.process() >= 1, "and its week runs")

        print("Buying a rival with sites")
        for how, share in (("bid", .7), ("takeover", .7), ("buyout", .4)):
            db.ex("DELETE FROM rival_sites"), db.ex("DELETE FROM industry_sites"), db.ex("DELETE FROM cargo_lots"), db.ex("DELETE FROM supply_deals"), db.ex("DELETE FROM cargo_orders"), cm.tidy()
            economy.post("adjustment", 9_000_000, "test money")
            i = rival(f"Buy {how}", sited=1)
            assert ind.buy(boss, "grain", home, "wheat")[0]
            for kind, city in (("grain", home), ("grain", there), ("mill", third) if ind.stands(al[third], "mill") else ("grain", third)):
                db.insert("rival_sites", rival_id=i, kind=kind, good=ind.SITES[kind]["goods"][0], game="ats", city_id=al[city]["city_id"], city=al[city]["city"], created_at=0)
            r, sale = db.one("SELECT * FROM rivals WHERE id=?", (i,)), led("site sale")
            if how == "bid":
                ok, text = mergers.bid(i, boss, mergers.asking(r))
            elif how == "takeover":
                assert rs.buy(boss, i, 6000)[0]
                ok, text = rs.takeover(boss, i)
            else:
                worth = rivals.buyout_price(r)
                rows, _ = rv.of(i), db.update("rivals", i, status="broke", broke_at=time.time())
                check(worth == round(12 * 60_000 * .4 + sum(ind.price(x["kind"]) for x in rows) * .4, -2), "a broke rival's price has its sites in it")
                ok, text = rivals.buy(i, boss)
            mine = db.q("SELECT * FROM industry_sites ORDER BY id")
            check(ok and len(mine) == 3 and mine[1]["paid"] == round(200_000 * share, 2) and "are yours too" in text and led("site sale") == sale + 200_000 * share * .7 and not rv.of(i), f"{how}: two of its sites join, the one the company has already is sold")
            check(page().count("data-site=") == 3 and "sold for" in text, "and they're on the page")
        days(1)
        check(stock("wheat") > 0, "they work from the next day on")
        broke = rival("Gone Lines", status="broke", broke_at=time.time() - 40 * 86400)
        db.insert("rival_sites", rival_id=broke, kind="grain", good="wheat", game="ats", city_id="x", city="X", created_at=0)
        rivals.week()
        check(not rv.of(broke), "a rival that closes has none left")

        print("A pretend half year with deals")
        db.ex("DELETE FROM rivals"), db.ex("DELETE FROM industry_sites"), db.ex("DELETE FROM cargo_lots"), db.ex("DELETE FROM supply_deals"), cm.tidy()
        db.ex("DELETE FROM ledger WHERE category IN ('supply deals','cargo trading','deal penalty','site costs')")
        assert ind.buy(boss, "grain", home, "wheat")[0]
        t0, tons = time.time(), 0
        for _ in range(180):
            days(1)
            for o in db.q("SELECT id FROM supply_deals WHERE status='offer' AND good='wheat'"):
                sd.sign(boss, o["id"], farm, 5)
            for y in opened():
                n = db.val("SELECT o.tons FROM cargo_orders o JOIN cargo_loads l ON l.order_id=o.id WHERE l.contract_id=? AND l.state='open'", (y["id"],))
                if n:
                    deliver(y["id"], n)
        got = db.one("SELECT SUM(total) t, SUM(paid) p, SUM(fined) f, COUNT(*) n FROM supply_deals WHERE status!='offer'")
        per = got["p"] / got["t"] / (cm.GOODS["wheat"]["usual"] * (1 - cm.FEE))
        print(f"       {got['n']} deals, {got['t']:.0f} t, {per:.2f} times what the market usually pays, {got['f'] or 0:,.0f} in penalties ({time.time() - t0:.1f} s)")
        check(1.05 < per < 1.35, "a deal pays 5 to 35% more than the market")
        check(not re.search(r"\\bNone\\b", page()), "and the page is clean")
        assert income and sr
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
