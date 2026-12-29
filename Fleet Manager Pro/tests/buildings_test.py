"""Terminal upgrades: buildings, levels, ranks, requests, and what each building does (buildings.py).

    python tests/buildings_test.py
"""
import os
import random
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, buildings as bd, cashflow, crewlife, crewtrips as ct, db, economy, fuel_prices, nextload, reports, roadside, savemoney, terminals  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-buildings-")
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Yard Freight", "YF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        for u in ("mia", "max"):
            auth.create_user(u, u.title(), "preview12", "driver")
        mia, mx = (db.val("SELECT id FROM users WHERE username=?", (u,)) for u in ("mia", "max"))
        m, mpost = bt.client(app)
        mpost("/login", {"username": "mia", "password": "preview12"})
        x, xpost = bt.client(app)
        xpost("/login", {"username": "max", "password": "preview12"})
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        page = lambda u, who=c: who.get(u).get_data(as_text=True)  # noqa: E731
        T = lambda: db.one("SELECT * FROM terminals WHERE id=?", (den,))  # noqa: E731
        economy.post("capital", 1e6, "test")
        for city, boss_of in (("Denver", mia), ("Reno", None)):
            assert terminals.open_terminal("ats", city, city + " Yard", 5, boss_of, boss)[0]
        den, reno = (db.val("SELECT id FROM terminals WHERE city=?", (n,)) for n in ("Denver", "Reno"))
        url = f"/terminals/{den}"

        print("Off")
        before = economy.balance()
        check(db.setting("terminal_buildings_on") == "0" and "terminal-buildings" not in page(url) and "Add garage" in page(url), "off to start, and the page is as it was")
        r = post(url + "/build", {"building": "fuel", "level": "1"})
        check(r.status_code == 302 and economy.balance() == before and not db.val("SELECT COUNT(*) FROM terminal_buildings"), "nothing can be built while it's off")

        print("Building")
        db.set_setting("terminal_buildings_on", "1")
        pg = page(url)
        check(all(f'data-kind="{k}"' in pg for k in (*bd.KINDS, "garage")) and ">Add garage<" not in pg and bd.rank(T())[0] == "Yard", "five buildings and the garage in one list, rank Yard")
        rent = terminals.rent_of(T())
        post(url + "/build", {"building": "fuel", "level": "1"})
        check(bd.level(den, "fuel") == 1 and led("terminal building") == -3000 and terminals.rent_of(T()) == rent + 90, "a level is paid, and 3% of it goes on the rent")
        post(url + "/build", {"building": "fuel", "level": "1"})
        check(bd.level(den, "fuel") == 1 and led("terminal building") == -3000, "the same button twice pays once")
        for lv in (2, 3):
            post(url + "/build", {"building": "fuel", "level": str(lv)})
        check(bd.level(den, "fuel") == 3 and led("terminal building") == -18000 and not bd.build(den, "fuel", boss)[0], "level 2 costs twice as much, level 3 three times, and there's no level 4")
        check(bd.rank(T())[0] == "Depot" and ">Depot<" in page("/terminals") and bd.rank(dict(T(), garage=1))[1] == 4, "three levels make it a Depot, and a garage counts")
        check([bd.RANKS[i][1] for i in range(4)] == ["Hub", "Branch", "Depot", "Yard"] and bd.LEVELS * 5 + 1 >= bd.RANKS[0][0], "every rank can be reached")
        for bad in ({"building": "nope"}, {"building": ""}, {"building": "wash", "level": "x"}, {}):
            code = post(url + "/build", bad).status_code
            check(code == 302, f"bad input is answered ({bad})")
        db.ex("DELETE FROM terminal_buildings WHERE kind='wash'")
        check(post("/terminals/9999/build", {"building": "fuel"}).status_code == 404 and mpost(url + "/build", {"building": "gate"}).status_code == 403
              and c.post(url + "/build", data={"building": "gate"}).status_code == 400, "an unknown terminal, a driver and a missing token are refused")
        db.set_setting("terminal_gate_price", "99999999")
        check("more than the company has" in bd.build(den, "gate", boss)[1] and "disabled" in page(url), "not without the money")
        db.set_setting("terminal_gate_price", "1000")

        print("Rent and forecast")
        month = reports.month_key()
        db.ex("DELETE FROM terminal_rent WHERE terminal_id=?", (den,))
        r0, u0 = led("terminal rent"), led("terminal upkeep")
        due = [a for _w, t, a in terminals.rent_due(time.time(), time.time() + 1) if t["id"] == den]
        terminals._charge(T(), month, time.time())
        check(round(led("terminal rent") - r0, 2) == -rent and round(led("terminal upkeep") - u0, 2) == -540 and due == [rent + 540], "rent and upkeep are two lines, and the forecast has both")
        check(terminals.pnl(den)["rent"] == rent + 540 and "terminal upkeep" in cashflow.SCHEDULED and "terminal building" in cashflow.SKIP and {"terminal building", "terminal upkeep"} <= set(savemoney.KEPT),
              "the terminal's result has it, and a linked save keeps it")

        print("Fuel island")
        xy = {n.lower(): p for n, p in nextload._names("ats")[3].items()}
        spot, far = xy["denver"], xy["reno"]
        sav = led("fuel savings")
        fuel_prices.book(mx, "fuel", 400, "ats", spot[0] + 300, spot[1], from_pct=10, to_pct=90, game_t=5000)
        cost = db.val("SELECT cost FROM fuel_fills ORDER BY id DESC LIMIT 1")
        got = round(led("fuel savings") - sav, 2)
        check(got == round(cost * .15, 2) and terminals.pnl(den)["fuel_saved"] == got, f"15% back on a fill-up in Denver ({got} of {cost}), in the terminal's result")
        fuel_prices.book(mx, "fuel", 400, "ats", far[0], far[1])
        fuel_prices.book(mx, "adblue", 40, "ats", spot[0], spot[1])
        check(round(led("fuel savings") - sav, 2) == got, "nothing in another city, or on AdBlue")
        fuel_prices.undo_fill(db.one("SELECT * FROM fuel_fills WHERE kind='fuel' ORDER BY id LIMIT 1"))
        check(led("fuel savings") == sav and terminals.pnl(den)["fuel_saved"] == 0, "loading an older save takes it back")
        check(bd.crew_fuel("ats", "Denver, Colorado", 100) == (85.0, 15.0) and bd.crew_fuel("ats", "Reno, Nevada", 100) == (100, 0.0), "a crew load from there pays less for fuel")
        bd.crew_saved({"game": "ats", "src": "Denver, Colorado", "fuel_saved": 6.0}, .5)
        check([b for b in bd.rows(den) if b["key"] == "fuel"][0]["gained"] == 3 and terminals.pnl(den)["fuel_saved"] == 0, "it shows as brought in, not in the terminal's result")

        print("Driver lounge")
        db.ex("UPDATE users SET terminal_id=? WHERE id=?", (den, mia))
        n = [0]

        def load(uid, src="Tulsa", dst="Dallas", pay=10000):
            n[0] += 1
            i = db.insert("jobs", user_id=uid, status="delivered", game="ats", source="manual", source_city=src, destination_city=dst, cargo="Steel", income=pay, revenue=pay, planned_km=1000,
                          driven_km=1000, cargo_mass=10000, started_at=time.time() - 50, finished_at=time.time())
            economy.settle_job(i)
            return db.one("SELECT * FROM jobs WHERE id=?", (i,))
        plain = load(mia)["xp"]
        for lv in (1, 2, 3):
            assert bd.build(den, "lounge", boss)[0]
        more, other = load(mia)["xp"], load(mx)["xp"]
        check(abs(more - plain * 1.06) <= 1 and other == plain, f"6% more XP for a member based there ({plain} to {more}), not for others")
        check([b for b in bd.rows(den) if b["key"] == "lounge"][0]["times"] in (more - plain, more - plain + 1, more - plain - 1), "and the page counts it")
        tr = db.insert("trucks", brand="Volvo", model="VNL", plate="C1", game="ats", status="active", terminal_id=den, purchase_price=1, created_at=time.time())
        d = {"id": 1, "skill": 2, "strength": "", "wage": crewlife._usual(2), "truck_id": tr}
        check((3, "A driver lounge at their terminal") in crewlife.reasons(d, 0), "the crew's mood goes up by 3 a week")

        print("Sales office")
        b0 = led("terminal bonus")
        load(mx, "Denver", "Tulsa")
        check(round(led("terminal bonus") - b0, 2) == 500, "the usual 5% without one")
        for lv in (1, 2):
            assert bd.build(reno, "sales", boss)[0]
        load(mx, "Denver", "Reno")
        check(round(led("terminal bonus") - b0, 2) == 1200 and [b for b in bd.rows(reno) if b["key"] == "sales"][0]["gained"] == 200, "7% with level 2, at whichever end has the better office")

        print("Bay and gate")
        for k in ("wash", "gate"):
            for lv in (1, 2, 3):
                assert bd.build(den, k, boss)[0]
        check(bd.rank(T())[0] == "Hub", "twelve levels make it a Hub")
        truck = db.one("SELECT * FROM trucks WHERE id=?", (tr,))
        truck.update({w: 0 for w in ct.WEAR})
        hit = {}
        for on in ("0", "1"):
            db.set_setting("terminal_buildings_on", on)
            crewlife.rng, bd.rng = random.Random(3), random.Random(4)
            tally = {}
            for _ in range(20000):
                k = crewlife.trouble(dict(d, skill=1), truck, {"src": "Denver, Colorado", "pay": 1000}, 0, 10).get("trouble", "none")
                tally[k] = tally.get(k, 0) + 1
            hit[on] = tally
        a, b = hit["0"], hit["1"]
        check(.48 < b["breakdown"] / a["breakdown"] < .62 and .33 < b["damage"] / a["damage"] < .48 and b["late"] == a["late"] and b["ticket"] == a["ticket"],
              f"45% fewer breakdowns and 60% less damage, the rest as before ({a} / {b})")
        rows = {r["key"]: r for r in bd.rows(den)}
        check(rows["wash"]["times"] == a["breakdown"] - b["breakdown"] and rows["gate"]["gained"] > 0 and "breakdowns avoided" in page(url), "what was avoided is counted")
        job = db.insert("jobs", user_id=mx, status="active", game="ats", source_city="Denver", destination_city="Tulsa", cargo="Steel", income=8000, started_at=time.time())
        bd.rng = random.Random(1)
        safe = sum(roadside._guarded(job, {"job_income": 8000}) for _ in range(1000))
        check(550 < safe < 650 and not roadside._guarded(None, {}), f"the gate stops 60% of thefts from members' loads ({safe} of 1000)")

        print("Requests")
        db.ex("DELETE FROM terminal_buildings WHERE kind IN ('gate','wash')")
        check('Ask for it' in page(url, m) and "Ask for it" not in page(url, x) and ">Brought in</span>" not in page(url, x), "the branch manager can ask; another driver sees no money")
        mpost(url + "/request", {"kind": "building", "building": "gate"})
        mpost(url + "/request", {"kind": "building", "building": "gate"})
        q = db.q("SELECT * FROM terminal_requests")
        check(len(q) == 1 and q[0]["level"] == 1 and ">asked<" in page(url, m) and "Security gate, level 1, at Denver Yard" in page("/terminals"), "asked once, and the Owner sees it")
        check(xpost(url + "/request", {"kind": "building", "building": "gate"}).status_code == 403, "nobody else can ask")
        bal = economy.balance()
        assert bd.build(den, "gate", boss)[0]
        post(f"/terminals/requests/{q[0]['id']}/approve", {})
        check(bd.level(den, "gate") == 1 and economy.balance() == bal - 1000 and db.val("SELECT status FROM terminal_requests") == "pending", "a level somebody built meanwhile isn't paid for again")
        post(f"/terminals/requests/{q[0]['id']}/decline", {"reason": "Built already"})
        mpost(url + "/request", {"kind": "building", "building": "gate"})
        rid = db.val("SELECT MAX(id) FROM terminal_requests")
        check(mpost(f"/terminals/requests/{rid}/approve", {}).status_code == 403, "the branch manager can't approve it")
        post(f"/terminals/requests/{rid}/approve", {})
        check(bd.level(den, "gate") == 2 and db.val("SELECT status FROM terminal_requests WHERE id=?", (rid,)) == "approved", "approving builds it")

        print("Settings, languages, off and closed")
        sp = page("/settings/recruitment") + page("/settings?tab=recruitment")
        keys = ["terminal_buildings_on", "terminal_building_upkeep", *(k[2] for k in bd.KINDS.values())]
        check(all(f'name="{k}"' in sp for k in keys), "every price is in Settings")
        for lang, word in (("de", "Tankinsel"), ("pl", "Stacja paliw"), ("es", "Isla de combustible"), ("fr", "Îlot de carburant")):
            db.ex("UPDATE users SET lang=? WHERE id=?", (lang, boss))
            pg = page(url)
            card = pg.split('id="terminal-buildings"')[1].split('id="terminal-months"')[0]
            left = [w for w in ("Fuel island", "Next level", "fewer breakdowns", "cheaper fuel", "Upgrade ·", "Brought in", ">Hub<", ">Branch<", "Ranks", "Security gate") if w in card]
            check(word in card and not left, f"the card is in {lang} {left}")
        db.ex("UPDATE users SET lang='en' WHERE id=?", (boss,))
        db.set_setting("terminal_buildings_on", "0")
        check(terminals.rent_of(T()) == rent and bd.level(den, "fuel") == 0 and bd.xp_share(mia) == 0 and "terminal-buildings" not in page(url), "turned off, they cost and do nothing")
        db.set_setting("terminal_buildings_on", "1")
        check(bd.level(den, "fuel") == 3, "and they're back when it's on again")
        post(url + "/close", {})
        check(bd.level(den, "fuel") == 0 and page(url).count("terminal-buildings") == 0 and not bd.build(den, "fuel", boss)[0], "a closed terminal's buildings are gone")
        led_sum = db.val("SELECT SUM(paid) FROM terminal_buildings", (), 0)
        check(led_sum > 0, "their cost is still on record")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("\n" + (f"{len(FAILS)} FAILED: {FAILS}" if FAILS else "ALL PASSED"))
    return bool(FAILS)


if __name__ == "__main__":
    sys.exit(main())
