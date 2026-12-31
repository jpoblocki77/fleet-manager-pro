"""Big Projects, step 4: the crew hauls, the site buys from the company's storage, the Fleet Map and the wall (fmpro/bigprojects.py).

    python tests/projectsite_test.py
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
from fmpro import auth, bigprojects as bp, cargomarket as cm, crew, crewloads, crewtrips as ct, db, economy, gametime, i18n, terminals  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-site-")
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Site Freight", "SF")
        boss, now, rng = db.val("SELECT id FROM users WHERE role='owner'"), time.time(), random.Random(7)
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        d, dpost = bt.client(app)
        dpost("/login", {"username": "mia", "password": "preview12"})
        for k, v in (("crew_trouble", "0"), ("crew_on", "1"), ("terminals_on", "1"), ("cargo_market_on", "1"), ("bigprojects_on", "1")):
            db.set_setting(k, v)
        db.set_setting("bigprojects_day", str(cm.state()["day"]))      # no offers in between
        economy.post("capital", 1e6, "test")
        assert terminals.open_terminal("ats", "Denver", "Denver Yard", 9, None, boss, any_city=True)[0]
        home = terminals.open_terminals("ats")[0]["id"]
        one = lambda pid: db.one("SELECT * FROM big_projects WHERE id=?", (pid,))  # noqa: E731
        lines = lambda pid: db.q("SELECT * FROM big_project_lines WHERE project_id=? ORDER BY stage, id", (pid,))  # noqa: E731
        here = lambda pid, now_=None: [x for x in bp._loads(pid) if x["now"] != "off" and now_ in (None, x["now"])]  # noqa: E731
        page = lambda url, who=c: " ".join(who.get(url).get_data(as_text=True).split())  # noqa: E731
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731

        def driver(name, game="ats"):
            t = db.insert("trucks", brand="Volvo", model="VNL", plate=name, game=game, status="active", terminal_id=home, purchase_price=1, created_at=now)
            return db.insert("crew", name=name, skill=2, strength="", wage=700, truck_id=t, hired_at=now, paid_to=now, free_at=now)

        def win(kind, game="ats", days=40):
            db.ex("UPDATE big_projects SET status='returned' WHERE status IN ('open','won')")      # a kind that's under way comes up last
            for _ in range(200):
                pid = bp.post(game, cm.state()["minute"], rng, bp.KINDS[kind][0])
                if pid and one(pid)["kind"] == kind:
                    break
                if pid:
                    db.update("big_projects", pid, status="missed")
            db.update("big_projects", pid, status="won", winner="us", our_bid=9000, win_bid=9000, days=days, start_min=cm.state()["minute"])
            bp.process(rng)
            return pid

        def job(cid, status="delivered", kg=20000, damage=0, who=boss):
            k = db.one("SELECT * FROM contracts WHERE id=?", (cid,))
            j = db.insert("jobs", user_id=who, game=k["game"], status=status, cargo=k["cargo"], cargo_id=k["cargo_id"], cargo_mass=kg, cargo_damage=damage, contract_id=cid, source_city=k["source_city"], destination_city=k["destination_city"],
                          started_at=now, finished_at=None if status == "in_progress" else now)
            db.update("contracts", cid, status="assigned" if status == "in_progress" else "completed", assigned_user_id=who, job_id=j)
            return j

        def round_():
            cm.process()
            bp.process(rng)

        print("The crew")
        pid = win("warehouse")
        bo, eu = driver("Bo"), driver("Eu", "ets2")
        html = page(f"/projects/{pid}")
        check('id="bp-crew"' in html and f'name="crew" value="{bo}"' in html and f'name="crew" value="{eu}"' not in html, "the page lists the crew with a truck in the project's game")
        check('id="bp-crew"' not in page(f"/projects/{pid}", d) and dpost(f"/projects/{pid}/crew", {"crew": str(bo)}).status_code == 403, "a driver can't pick them")
        round_()
        check(not any(x["crew_id"] for x in here(pid)), "nobody is picked by itself")
        post(f"/projects/{pid}/crew", {"crew": [str(bo), str(eu), "999", "x"]})
        mine = [x for x in here(pid) if x["crew_id"] == bo]
        check(one(pid)["crew"] == str(bo) and len(mine) == 1 and mine[0]["now"] == "moving" and len(here(pid, "waiting")) == 3, "the picked one sets off with a load, and three still wait for everyone else")
        round_()
        check(len([x for x in here(pid) if x["crew_id"] == bo]) == 1, "never more than one at a time")
        check("Bo</td>" in page(f"/projects/{pid}").replace('<div class="small muted">Crew</div>', "") and "On the road" in page(f"/projects/{pid}"), "the page shows who has it")
        t = ct.current(bo)
        crew.process(t["arrive_at"] + 1)
        round_()
        check(sum(x["done"] for x in lines(pid)) == 1 and led("crew freight") == t["pay"] > 0, "delivered: it counts, and pays its freight")
        mine = [x for x in here(pid) if x["crew_id"] == bo]
        check(len(mine) == 1 and mine[0]["now"] == "claimed", "the next one is theirs already, for after their rest")
        post(f"/projects/{pid}/crew", {})
        check(one(pid)["crew"] == "" and not any(x["crew_id"] for x in here(pid)), "taken off the project, their waiting load is open to everyone again")
        db.update("contracts", here(pid, "waiting")[0]["contract_id"], game_slot="x")
        db.ex("UPDATE contracts SET game_slot='x' WHERE status='open'")
        post(f"/projects/{pid}/crew", {"crew": str(bo)})
        check(not any(x["crew_id"] for x in here(pid)), "a load somebody has in their game isn't given away")
        db.ex("UPDATE contracts SET game_slot=NULL")
        db.set_setting("crew_on", "0")
        round_()
        check(not any(x["crew_id"] for x in here(pid)) and 'id="bp-crew"' not in page(f"/projects/{pid}"), "with the crew off, nothing is given to them")
        db.set_setting("crew_on", "1")

        print("Cargo from the company's storage")
        check('id="bp-own"' in page(f"/projects/{pid}") and "You have no dry storage in another city" in page(f"/projects/{pid}"), "without storage the page says what it takes")
        post(f"/projects/{pid}/crew", {})
        for x in here(pid):
            db.update("contracts", x["contract_id"], status="cancelled")
        db.update("big_projects", pid, status="returned")
        pid = win("houses")
        db.ex("UPDATE big_project_lines SET done=loads WHERE project_id=? AND stage=0", (pid,))
        round_()
        line = next(x for x in lines(pid) if x["cargo_id"] == "lumber")
        spot = next(v for v in cm.cities().values() if v["game"] == "ats" and v["stores"]["dry"] and v["city_id"] not in (one(pid)["city_id"], line["from_city_id"]) and (bp._km("ats", v["city_id"], one(pid)["city_id"]) or 0) > 200 and bp._km("ats", "denver", v["city_id"]))
        db.insert("cargo_storage", game="ats", city_id=spot["city_id"], city=spot["city"], region=spot["region"], company=spot["stores"]["dry"], dry=1)
        db.insert("cargo_storage", game="ats", city_id=one(pid)["city_id"], city=one(pid)["city"], company="Depot", dry=1)
        place = db.val("SELECT id FROM cargo_storage WHERE city_id=?", (spot["city_id"],))
        db.insert("cargo_lots", place=place, good="lumber", tons=50, price=500, since=now, created_at=now)
        stock = lambda: round(sum(r["tons"] for r in db.q("SELECT tons FROM cargo_lots WHERE good='lumber'")), 3)  # noqa: E731
        orders = lambda: db.q("SELECT * FROM cargo_orders WHERE project_line!=0 ORDER BY id")  # noqa: E731
        own = lambda: [x for x in here(pid) if x["own"]]  # noqa: E731
        total = lambda: round(stock() + sum(o["tons"] for o in orders()), 3)  # noqa: E731
        html = page(f"/projects/{pid}")
        check(f'<option value="{spot["city_id"]}">' in html and f'<option value="{one(pid)["city_id"]}">' not in html, "it offers storage in another city, not in the project's own")
        check('id="bp-own"' not in page(f"/projects/{pid}", d) and dpost(f"/projects/{pid}/own", {"line": line["id"], "from": spot["city_id"]}).status_code == 403, "a driver can't change it")
        post(f"/projects/{pid}/own", {"line": line["id"], "from": "nowhere"})
        roof = next(x for x in lines(pid) if x["cargo_id"] == "roof_tiles")
        post(f"/projects/{pid}/own", {"line": roof["id"], "from": spot["city_id"]})
        check(not db.val("SELECT 1 FROM big_project_lines WHERE own_from!=''") and post(f"/projects/{pid}/own", {"line": "x"}).status_code == 400, "a storage that isn't there, or cargo the market doesn't have, is refused")
        db.update("big_projects", pid, at_once=6)
        post(f"/projects/{pid}/own", {"line": line["id"], "from": spot["city_id"]})
        x = own()[0]
        k = db.one("SELECT * FROM contracts WHERE id=?", (x["contract_id"],))
        check(len(own()) == min(2, line["loads"]) and total() == 50 and stock() == 50 - 20 * len(own()), "its loads come out of storage, one trailer each, as long as there's a full one")
        check(any(y["line_id"] == line["id"] and not y["own"] for y in here(pid)) or line["loads"] <= 2, "the supplier sends the rest")
        check((k["source_city_id"], k["cargo_id"], k["destination_company"], k["title"]) == (spot["city_id"], "lumber", line["to_company"], bp.title(one(pid))) and "From your own storage" in page("/dispatch") and "Your storage</div>" in page(f"/projects/{pid}"), "the load is the cargo the site asked for, from our city to the same company")
        n_loads = len(here(pid))
        round_()
        check(len(here(pid)) == n_loads and total() == 50, "looking again changes nothing")
        check(">project</a>" in page("/cargo-market"), "the Cargo Market says it's for a project")

        s, cash = cm.state(), led("cargo trading")
        price = round(cm.city_price("lumber", f"ats:{one(pid)['city_id']}", s) * 1.05, 2)
        before = next(y for y in lines(pid) if y["id"] == line["id"])["done"]
        job(x["contract_id"], kg=18000)
        round_()
        check(next(y for y in lines(pid) if y["id"] == line["id"])["done"] == before + 1 and total() == 32, "delivered: it counts for the project, and what didn't fit on the trailer is back in storage")
        check(abs(led("cargo trading") - cash - 18 * (price - 500)) < .02 and led("cargo stock") == 9000, "the site paid 5% over the city's price, without a fee")
        round_()
        check(abs(led("cargo trading") - cash - 18 * (price - 500)) < .02, "once")

        x = own()[0]
        post(f"/dispatch/{x['contract_id']}/cancel")
        round_()
        check(total() == 32 and x["contract_id"] not in [y["contract_id"] for y in here(pid)], "cancelled in Dispatch: the cargo is safe, and the load is posted again")
        post(f"/dispatch/{x['contract_id']}/reopen")
        round_()
        check(total() == 32 and all(bp._own_order(y["contract_id"]) for y in own()) and x["contract_id"] not in [y["contract_id"] for y in here(pid)], "opened again without its cargo: it's called off")
        x = own()[0]
        j = job(x["contract_id"], "in_progress")
        db.update("contracts", x["contract_id"], status="cancelled")
        round_()
        check(total() == 32 and [y["now"] for y in here(pid) if y["contract_id"] == x["contract_id"]] == ["moving"] and bp._own_order(x["contract_id"]), "cancelled while it's on the road: it stays on the trailer")
        db.update("jobs", j, status="delivered", finished_at=now, cargo_damage=.5)
        db.update("contracts", x["contract_id"], status="completed")
        got, n = led("cargo trading"), bp._own_order(x["contract_id"])["tons"]      # a trailer is what the last ones carried
        round_()
        check(total() == round(32 - n, 3) and abs(led("cargo trading") - got - n / 2 * (price - 1000)) < .02, "delivered half damaged: only the good half is paid")
        db.ex("UPDATE cargo_lots SET tons=12")
        db.ex("UPDATE big_project_lines SET loads=done+2 WHERE id=?", (line["id"],))
        for y in own():
            bp._drop(y)
        db.ex("UPDATE cargo_lots SET tons=12")
        round_()
        check("so the supplier sends the loads for now" in page(f"/projects/{pid}") and not own() and here(pid), "less than a full trailer left: the supplier takes over, and the page says so")

        db.ex("UPDATE cargo_lots SET tons=200")
        db.ex("UPDATE big_project_lines SET done=0, loads=9 WHERE id=?", (line["id"],))
        db.update("big_projects", pid, at_once=10)
        for y in here(pid, "waiting"):
            bp._drop(y)
        round_()
        full = total()
        check(len(own()) >= 3, "with cargo again, its loads come from storage again")
        post(f"/projects/{pid}/crew", {"crew": str(bo)})
        db.ex("UPDATE contracts SET crew_id=NULL, status='open' WHERE crew_id=? AND status='assigned'", (bo,))
        ct.stop(crew._driver(bo))
        db.update("crew", bo, free_at=now, at_key="", at_name="")
        ok, text = crewloads.give(next(y for y in own() if y["now"] == "waiting")["contract_id"], bo, boss)
        t = ct.current(bo)
        check(ok and t is not None, f"the crew can take one: {text}")
        had, freight = total(), led("crew freight")
        crew.process(t["arrive_at"] + 1)
        round_()
        check(t["pay"] == 0 and t["tons"] > 10 and abs(total() - had + t["tons"]) < .01 and led("crew freight") == freight, "the crew hauls it too: the site pays for the cargo, and there's no freight")
        post(f"/projects/{pid}/crew", {})
        post(f"/projects/{pid}/own", {"line": line["id"], "from": ""})
        check(not [y for y in own() if y["now"] == "waiting"] and stock() == total() == round(had - t["tons"], 3), "back to the supplier: what waited is in storage again")
        post(f"/projects/{pid}/own", {"line": line["id"], "from": spot["city_id"]})
        cid = own()[0]["contract_id"]
        j = job(cid, "in_progress")
        db.ex("UPDATE big_projects SET start_min=start_min-? WHERE id=?", (60 * gametime.DAY, pid))
        round_()
        check(one(pid)["status"] == "failed" and len(orders()) == 1 and total() == round(had - t["tons"], 3), "a project that's lost: the waiting cargo is back, the trailer on the road goes on")
        got, n = led("cargo trading"), orders()[0]["tons"]
        db.update("jobs", j, status="delivered", finished_at=now)
        db.update("contracts", cid, status="completed")
        round_()
        plain = cm.sale_price("lumber", 0, f"ats:{one(pid)['city_id']}", cm.state())
        check(not orders() and abs(led("cargo trading") - got - n * (plain - 500)) < .02, "what arrives after that sells at the city's own price")
        pid = win("warehouse", "ets2")
        x = next(y for y in lines(pid) if y["cargo_id"] == "metal_beams")
        check(bp.OWN[("ets2", "metal_beams")] == "steel" and not bp.own_sources(one(pid), x), "in ETS2 it's beams, and storage in the other game doesn't count")
        check(set(bp.OWN) == {("ats", "lumber"), ("ats", "wire_rod"), ("ets2", "lumber"), ("ets2", "metal_beams")}, "lumber and steel, in both games")

        print("The Fleet Map")
        pid = win("warehouse")
        live, pins = bp.on_map("ats")
        check([p["id"] for p in live] == [pid] and len(pins) == 1 and "0/" in pins[0]["text"] and pins[0]["x"], "the site is on the map, with what's delivered")
        html = page("/map?game=ats", d)
        check('id="map-projects"><' in html and f'href="/projects/{pid}"' in html and "let sitePins = [{" in html, "everyone sees it on the Fleet Map")
        r = c.get("/projects/map?game=ats").get_json()
        check(r["pins"] == pins and f'data-project="{pid}"' in r["html"], "and it stays up to date")

        print("The wall")
        check('id="bp-wall"' not in page("/projects"), "nothing hangs there before one is finished")
        db.ex("UPDATE big_project_lines SET done=loads WHERE project_id=?", (pid,))
        k = db.insert("contracts", title="x", game="ats", source_city="a", destination_city="b", status="open", created_at=now)
        for who in (mia, mia, boss):
            k = db.insert("contracts", title="x", game="ats", source_city="a", destination_city="b", status="open", created_at=now)
            job(k, who=who)
            db.insert("big_project_loads", contract_id=k, project_id=pid, line_id=lines(pid)[0]["id"], done=1)
        round_()
        html = page("/projects")
        check(one(pid)["status"] == "done" and 'id="bp-wall"' in html and "Finished early" in html and "Most loads: Mia (2)" in html and "Paid $9,450" in html, "a finished project hangs on the wall, with who brought the most")
        live, pins = bp.on_map("ats")
        check(not live and len(pins) == 1 and pins[0]["text"] == bp.KINDS["warehouse"][1] and 'id="map-projects" hidden' in page("/map?game=ats"), "on the map only its icon is left")
        check(page("/projects").count(f'href="/projects/{pid}"') == 1, "and it isn't in the list of earlier ones too")

        print("Languages")
        pid = win("houses")
        db.ex("UPDATE big_project_lines SET own_from=? WHERE project_id=? AND cargo_id='lumber'", (spot["city_id"], pid))
        said = [bp.set_crew(pid, {bo}, boss)[1], bp.set_crew(pid, set(), boss)[1], bp.set_crew(999, set(), boss)[1], bp.set_own(pid, next(y["id"] for y in lines(pid) if y["cargo_id"] == "lumber"), spot["city_id"], boss)[1],
                bp.set_own(pid, next(y["id"] for y in lines(pid) if y["cargo_id"] == "lumber"), "", boss)[1], bp.set_own(pid, lines(pid)[0]["id"], "zz", boss)[1]]
        for lang in ("de", "pl", "es", "fr"):
            db.ex("UPDATE users SET lang=? WHERE id=?", (lang, boss))
            text = page("/projects") + page(f"/projects/{pid}") + page("/map?game=ats") + page("/dispatch")
            left = [w for w in ("Finished projects", "Most loads", "Finished early", "Pick who hauls", "Cargo from your storage", "The site also buys", "Supplier in", "Your storage in", "loads left", "A full trailer", "being built", "Not enough in storage", "They drive in real time", "All projects") if w in text]
            check(not left and all(i18n.tr(t, lang) != t for t in said), f"everything is in {lang} {left or ''} {[t for t in said if i18n.tr(t, lang) == t] or ''}")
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
