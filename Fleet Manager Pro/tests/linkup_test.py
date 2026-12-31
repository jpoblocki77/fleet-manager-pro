"""What linked companies share (linkup.py): trailers' work orders, papers, wear and history, time off, Dispatch loads, a chat and
cargo for sale. Three real copies running, like linked_test.py: the driver's own company here, and two they joined with a code.

    python tests/linkup_test.py
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["FMP_RELAY_NO_AGENT"] = "1"

from buyout_test import open_company, setup  # noqa: E402
from linked_test import Copy, truck  # noqa: E402
from fmpro import annualinsp, bank, cargomarket as cm, contracts, db, economy, linked, linkup as lk, maint_schedule, registration, relay, shop, timeoff  # noqa: E402
from fmpro.telemetry import reader, service  # noqa: E402

FAILS = []
MODS = "from fmpro import annualinsp, bank, cargomarket as cm, contracts, db, economy, linked, linkup as lk, maint_schedule, registration, relay, shop, timeoff, buyout_merge"


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def add_trailer(plate, user, gid="vehicle.scs.box"):
    return db.insert("trailers", name="Box", brand="SCS", plate=plate, game_trailer_id=gid, status="active", wear_user=user, wear_game="ats", created_at=time.time(), last_seen=time.time())


ft = [0]


def drive(uid, cid, odo):
    """A contract's load driven in the game, as this company's tracker sees it. Returns the job's id and its contract."""
    k = db.one("SELECT * FROM contracts WHERE id=?", (cid,))
    tr = service.JobTracker(uid)

    def feed(v):
        ft[0] += 1
        tr.feed(reader.parse(reader.pack(dict(v, render_time=ft[0], simulated_time=ft[0]))))
    v = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.volvo.vnl", "truck_brand": "Volvo", "truck_name": "VNL", "license_plate": "ABC-1",
         "truck_wheel_count": 6, "fuel_capacity": 900.0, "fuel": 700.0, "odometer": odo, "x": 100.0, "z": 200.0, "game_time_abs": int(5000 + odo)}
    feed(v)
    v.update(on_job=True, cargo=k["cargo"], cargo_id=k["cargo_id"], cargo_mass=20000, source_city=k["source_city"], source_city_id=k["source_city_id"], source_company=k["source_company"],
             destination_city=k["destination_city"], destination_city_id=k["destination_city_id"], destination_company=k["destination_company"], job_income=4000, planned_distance_km=0,
             job_market="freight_market", cargo_loaded=True, job_starting_time=int(5000 + odo))
    feed(v)
    jid = tr.job_id
    v.update(on_job=False, odometer=odo + 3, cargo="", cargo_mass=0, job_delivered=True, job_delivered_revenue=4000, job_delivered_earned_xp=10, job_delivered_distance_km=3.0,
             job_finished_time=int(5010 + odo))
    feed(v)
    return db.val("SELECT contract_id FROM jobs WHERE id=?", (jid,))


def main():
    from e2e_test import start_licence_server
    srv, lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC = 1000
    tmp = tempfile.mkdtemp(prefix="fmp-linkup-own-")
    a, b = Copy("Alpha Freight"), Copy("Bravo Lines")
    app = open_company(tmp)
    try:
        with app.app_context():
            c, post_ = setup(app, "Dans Own", "DAN")
            from flask import g

            def post(url, data=None):
                g.pop("user", None)
                return post_(url, data)

            def get(url):
                g.pop("user", None)
                return c.get(url).get_data(as_text=True)
            post("/login", {"username": "boss", "password": "secret12"})
            me = db.val("SELECT id FROM users WHERE username='boss'")
            tid = truck(me)
            helpers = f"import sys\nsys.path.insert(0, {HERE!r})\n{MODS}\nimport linkup_test as T\ndef one(q, *a): return db.one(q, a)\ndef val(q, *a): return db.val(q, a)\n"
            for x in (a, b):
                x.run = lambda code, x=x: x.do(f"exec({code!r})")
                x.run(helpers)
                x.do("db.set_setting('hos_enabled', '0')")
                code = x.do("__import__('re').search('code=([A-Z0-9-]+)', web('/relay/invite/%d' % dan).headers['Location']).group(1)")
                for _ in range(60):
                    try:
                        relay.join(code)
                        break
                    except Exception:  # noqa: BLE001  # its first check-in with the server
                        time.sleep(0.5)
            db.set_setting("hos_enabled", "0")

            def sync(n=2):
                """Every copy looks at what changed, and the driver's PC carries it round."""
                for _ in range(n):
                    for x in (a, b):
                        x.run("lk._next['vehicles'] = 0; linked.pump()")
                    lk._next["vehicles"] = 0
                    with linked._lock:
                        linked._fetch.clear()
                    for j in relay.load()["joined"]:
                        linked.poke(j["link_id"])
                    db.ex("UPDATE link_reports SET next_at=0")          # a company's PC that was away a moment ago isn't waited for
                    linked.pump(time.time() + 1)

            print("Which companies can share")
            for _ in range(40):
                sync(1)
                if len(lk.peers()) == 2 and a.do("lk.peers()") and b.do("lk.peers()"):
                    break
                time.sleep(0.25)
            check([x["company"] for x in lk.peers()] == ["Alpha Freight", "Bravo Lines"], f"this PC knows both companies {[x['company'] for x in lk.peers()]}")
            check(a.do("[x['company'] for x in lk.peers()]") == ["Dans Own"], "each of them knows this one, and not each other")
            asrc, bsrc = (next(x["src"] for x in lk.peers() if x["company"].startswith(n)) for n in ("Alpha", "Bravo"))

            print("Trailers: work orders")
            tr = add_trailer("  AUE-S06", me)
            at, bt = a.do("T.add_trailer('AUE-S06', dan)"), b.do("T.add_trailer('AUE-S06', None)")
            other = a.do("T.add_trailer('AUE-S06', dan, 'vehicle.mod.tank')")
            wid = maint_schedule.create_work_order(None, "Wash it", job_type="wash", trailer_id=tr)
            sync()
            w = a.do("one('SELECT trailer_id, truck_id, status, link_from FROM work_orders')")
            check(w == {"trailer_id": at, "truck_id": None, "status": "open", "link_from": "Dans Own"} and other != at, f"it's on the same trailer there, spaces in the plate aside {w}")
            check(b.do("val('SELECT COUNT(*) FROM work_orders')") == 0, "not where the driver doesn't use that trailer")
            spent = "val(\"SELECT COALESCE(SUM(amount),0) FROM ledger WHERE category='maintenance'\")"
            was = a.do(spent)
            maint_schedule.complete_work_order(wid)
            sync()
            w = a.do("one('SELECT status, link_done FROM work_orders')")
            n = a.do(f"val('SELECT COUNT(*) FROM maintenance WHERE trailer_id={at}')")
            check(w == {"status": "done", "link_done": "Dans Own"} and a.do(spent) == was and n == 1, f"done here, done there once and for free {w} {n}")
            sync()
            check(db.val("SELECT COUNT(*) FROM maintenance WHERE trailer_id=?", (tr,)) == 1 == a.do("val('SELECT COUNT(*) FROM maintenance')"), "and it doesn't come back")
            b.do(f"db.update('trailers', {bt}, wear_user=dan)")

            print("Registrations, yearly inspections and overweight permits")
            db.set_setting("registration_driver_pays", "0")
            economy.post("adjustment", 500_000, "test")
            for t, k in ((tid, "trucks"), (tr, "trailers")):
                db.update(k, t, game_age=1000, reg_from=1000 - 364 * 1440, insp_from=1000 - 364 * 1440)
            for x, t in ((a, at), (b, bt)):
                x.run(f"db.update('trucks', tid, game_age=77, reg_from=77-366*1440, insp_from=77-366*1440); db.update('trailers', {t}, game_age=77, reg_from=77-366*1440)")
            check(a.do("registration.expired(tid)") and b.do("annualinsp.overdue(tid)"), "expired and overdue in the other companies")
            money = "economy.balance()"
            was = [a.do(money), b.do(money)]
            check(annualinsp.inspect("truck", tid, me)[0] and annualinsp.inspect("trailer", tr, me)[0], "inspected here")
            check(registration.renew(tid, me)[0] and registration.renew(tr, me, what="trailer")[0] and registration.buy_permit(tid, me)[0], "registered here, with a permit")
            sync()
            for x, n, t in ((a, "Alpha", at), (b, "Bravo", bt)):
                left = x.do("registration.reg_status(one('SELECT * FROM trucks WHERE id=?', tid))['days']")
                check(364 <= left <= 367 and not x.do(f"registration.expired({t}, what='trailer')"), f"{n}: truck and trailer are registered for as long as here ({left})")
                check(not x.do("annualinsp.overdue(tid)") and x.do("registration.has_permit(tid)"), f"{n}: the inspection and the permit count")
            check([a.do(money), b.do(money)] == was, "and they paid nothing")
            check("Paid for in Dans Own" in a.do("page('/registration')"), "the page says where it was paid")
            n = a.do("val('SELECT COUNT(*) FROM truck_permits')")
            db.ex("DELETE FROM link_sent")
            sync()
            check(a.do("val('SELECT COUNT(*) FROM truck_permits')") == n == db.val("SELECT COUNT(*) FROM truck_permits"), "sent again, it isn't saved again, and nothing comes back")
            a.do("db.set_setting('papers_link_accept', '0')")
            registration.buy_permit(tid, me)
            sync()
            check(a.do("val('SELECT COUNT(*) FROM truck_permits')") == n and b.do("val('SELECT COUNT(*) FROM truck_permits')") == n + 1, "turned off in one company, it keeps to itself")

            print("Wear and repair history")
            db.update("trucks", tid, wear_engine=.2, wear_wheels=.1, odometer=9000, last_seen=time.time(), last_service_odo=0)
            for x in (a, b):
                x.run("db.update('trucks', tid, wear_engine=.05, odometer=5000, last_seen=time.time()-5000, last_service_odo=0)")
            sync()
            check(a.do("val('SELECT wear_engine FROM trucks WHERE id=?', tid)") == .05, "wear isn't sent every minute")
            db.ex("UPDATE link_sent SET at=at-700")
            sync()
            d = a.do("one('SELECT wear_engine, wear_wheels, odometer FROM trucks WHERE id=?', tid)")
            check(d == {"wear_engine": .2, "wear_wheels": .1, "odometer": 9000}, f"wear a company missed while it was off is caught up {d}")
            maint_schedule.record(tid, "service", "Oil", me)
            sync()
            d = a.do("one(\"SELECT cost, link_from, notes FROM maintenance WHERE kind='service'\")")
            check(d == {"cost": 0, "link_from": "Dans Own", "notes": "Oil"} and a.do("val('SELECT last_service_odo FROM trucks WHERE id=?', tid)") == 9000, f"a service counts there: the countdown starts again {d}")
            check("Done in Dans Own" in a.do("page('/fleet/truck/%d' % tid)"), "the truck's page says where it was done")
            shop.on() or db.set_setting("shop_on", "1")
            q = db.insert("repair_queue", truck_id=tid, wear_pct=30, kits=30, cost=600, status="working", prev_status="active", created_at=time.time(), started_at=1)
            db.update("trucks", tid, status="maintenance")
            shop._finish(db.one("SELECT * FROM repair_queue WHERE id=?", (q,)), time.time())
            sync()
            d = a.do("one('SELECT * FROM trucks WHERE id=?', tid)")
            check(d["shop_credit"] == 30 and a.do("shop.wear_left(one('SELECT * FROM trucks WHERE id=?', tid))") == 0, f"what this shop fixed isn't charged for there again {d['shop_credit']}")
            note = a.do("val(\"SELECT notes FROM maintenance WHERE kind='repair'\")")
            check(note == "In-house shop: 30.0% wear", f"without what the parts cost: {note}")
            sync()
            check(a.do("val('SELECT shop_credit FROM trucks WHERE id=?', tid)") == 30, "and only once")
            db.update("trucks", tid, wear_engine=0, wear_wheels=0, last_seen=time.time() + 900)
            sync()
            check(a.do("val('SELECT wear_engine FROM trucks WHERE id=?', tid)") == .2, "wear that's gone is left for that company's own tracker to notice")

            print("Time off")
            day = lambda n: (datetime.date.today() + datetime.timedelta(days=n)).isoformat()  # noqa: E731
            timeoff.add(me, day(0), day(3), "Doctor", me)
            a.do(f"timeoff.add(dan, {day(10)!r}, {day(12)!r}, 'Fishing', dan)")
            sync(3)
            rows = b.do("db.q('SELECT start_day, note, link_from FROM time_off WHERE user_id=? ORDER BY start_day', (dan,))")
            check(rows == [{"start_day": day(0), "note": "", "link_from": "Dans Own"}, {"start_day": day(10), "note": "", "link_from": "Alpha Freight"}], f"it counts in all of them, without the note {rows}")
            check(a.do("timeoff.refusal(dan)") and [r["link_from"] for r in timeoff.upcoming(me)] == ["", "Alpha Freight"], "no loads there while they're off")
            x_ = timeoff.upcoming(me)[1]["id"]
            check("still booked in Alpha Freight" in timeoff.remove(x_, me, True)[1], "another company's can be taken out of one's own books")
            db.ex("DELETE FROM link_sent"), a.do("db.ex('DELETE FROM link_sent')")
            sync(3)
            check(len(timeoff.upcoming(me)) == 1 and a.do("len(timeoff.upcoming(dan))") == 2, "and stays out, while it's booked there")
            timeoff.remove(timeoff.upcoming(me)[0]["id"], me)
            sync()
            check(a.do("[r['link_from'] for r in timeoff.upcoming(dan)]") == [""] and b.do("len(timeoff.upcoming(dan))") == 1, "called off where it was booked, it's gone everywhere")

            print("Dispatch loads")
            db.ex("DELETE FROM time_off"), a.do("db.ex('DELETE FROM time_off')"), b.do("db.ex('DELETE FROM time_off')")
            load = {"source_city": "Elko", "source_city_id": "elko", "destination_city": "Reno", "destination_city_id": "reno", "cargo": "Gravel", "cargo_id": "gravel"}
            new = lambda **k: db.insert("contracts", **{**load, "title": "Gravel run", "game": "ats", "bonus": 1500, "deadline_h": 24, "created_at": time.time(), "status": "open", **k})  # noqa: E731
            k1 = new()
            page = get("/dispatch")
            check(f"/dispatch/linked/{k1}/share" in page and 'name="share"' in page, "an open load can be shared, also when it's posted")
            post(f"/dispatch/linked/{k1}/share")
            sync()
            q = "one('SELECT * FROM contracts ORDER BY id DESC LIMIT 1')"
            d = a.do(q)
            check((d["status"], d["bonus"], d["deadline_h"], d["link_from"], d["destination_city_id"]) == ("open", 1500, 24, "Dans Own", "reno") and b.do(q)["title"] == "Gravel run", "both companies see it, whole")
            check("From Dans Own" in a.do("page('/dispatch')"), "their Dispatch says whose it is")
            check(a.do(f"T.drive(dan, {d['id']}, 20000.0)") is None, "driving it without claiming it isn't enough")
            check(a.do(f"contracts.assign({d['id']}, dan, dan)")[0], "a driver there can have it")
            a.do("lk.sync()")
            check(a.do(q)["link_state"] == "asked" and "Waiting for Dans Own to confirm" in a.do("page('/dispatch')"), "claimed there, it waits for this company's answer")
            check(a.do(f"T.drive(dan, {d['id']}, 21000.0)") is None, "and isn't theirs before that")
            b.do(f"contracts.assign({b.do(q)['id']}, dan, dan)")
            sync(3)
            x_, y_, mine = a.do(q), b.do(q), db.one("SELECT * FROM contracts WHERE id=?", (k1,))
            got = [n for n, s in (("Alpha Freight", x_), ("Bravo Lines", y_)) if s["link_state"] == "ok"]
            check(got == [mine["link_taken"]] and sorted((x_["status"], y_["status"])) == ["assigned", "cancelled"], f"claimed by two at once, one gets it {got} {x_['status']} {y_['status']}")
            win, lose = (a, b) if x_["link_state"] == "ok" else (b, a)
            check(mine["status"] == "assigned" and mine["link_taken"] in get("/dispatch") and f"/dispatch/{k1}/complete" not in get("/dispatch"), "here it says who has it")
            check(contracts.assign(k1, me, me)[0] is False and "has taken load" in contracts.assign(k1, me, me)[1], "so it can't be given to anyone here")
            check(f'data-togame="{k1}"' not in get("/dispatch") and lk.load_refusal(mine, "game"), "and can't be sent into the game here")
            check(drive(me, k1, 30000.0) is None, "and the same trip, seen by this company too, brings no bonus here")
            bonus = "val(\"SELECT COALESCE(SUM(amount),0) FROM ledger WHERE category='contract bonus'\")"
            x_ = win.do(f"T.drive(dan, {win.do(q)['id']}, 30000.0)")
            y_ = win.do("db.q('SELECT category, amount, description FROM ledger ORDER BY id DESC LIMIT 6')")
            check(x_ == win.do(q)["id"] and win.do(bonus) == 1500, f"hauled there, that company gets the bonus {x_} {win.do(q)} {y_}")
            sync()
            check(db.val("SELECT status FROM contracts WHERE id=?", (k1,)) == "completed" and not db.val("SELECT 1 FROM ledger WHERE category='contract bonus'") and not lose.do(bonus), "nobody else does")

            k2 = new(title="Second")
            lk.share_load(k2, True, me)
            sync()
            web = f"web('/dispatch/{a.do(q)['id']}/%s')"
            a.do(web % "claim")
            sync(3)
            check(a.do(q)["link_state"] == "ok" and b.do(q)["status"] == "cancelled", "taken by one, it's off the other's list")
            a.do(web % "release")
            sync(3)
            check(db.val("SELECT status FROM contracts WHERE id=?", (k2,)) == "open" and a.do(q)["status"] == b.do(q)["status"] == "open", "given back, it's open for all again")
            db.update("contracts", k2, status="assigned", assigned_user_id=me)
            a.do(web % "claim")
            sync(3)
            check(a.do(q)["status"] == "cancelled" and a.do("val(\"SELECT COUNT(*) FROM notifications WHERE text LIKE '%gave it to someone else%'\")") == 1, "claimed here first: they're told it's gone")
            db.update("contracts", k2, status="open", assigned_user_id=None)
            sync()
            check(a.do(q)["status"] == "open", "and it's back when it's open again")
            check(lk.share_load(k2, False, me)[0], "sharing stopped")
            sync()
            check(a.do(q)["status"] == b.do(q)["status"] == "cancelled", "it's gone there")
            k3 = a.do("db.insert('contracts', title='From Alpha', game='ats', destination_city='Boise', bonus=700, created_at=time.time(), status='open')")
            check(a.do(f"lk.share_load({k3}, True, dan)")[0], "the other way round")
            sync()
            mine = db.one("SELECT * FROM contracts WHERE title='From Alpha'")
            check(mine and mine["link_from"] == "Alpha Freight" and not b.do("val(\"SELECT 1 FROM contracts WHERE title='From Alpha'\")"), "this company sees Alpha's load, and Bravo, which isn't linked to Alpha, doesn't")
            post(f"/dispatch/{mine['id']}/claim")
            sync(3)
            check(db.val("SELECT link_state FROM contracts WHERE id=?", (mine["id"],)) == "ok" and a.do(f"val('SELECT link_taken FROM contracts WHERE id={k3}')") == "Dans Own", "claimed and confirmed over the code from this side too")
            db.update("contracts", mine["id"], link_at=1), db.update("contracts", k2, status="cancelled")
            sync()
            check(db.val("SELECT status FROM contracts WHERE id=?", (mine["id"],)) == "assigned", "what's confirmed stays, however long it takes")

            print("Chat")
            post("/messages", {"company": asrc, "body": "Hello <b>Alpha</b>"})
            sync()
            check(a.do("db.q('SELECT author, body, mine FROM link_chat')") == [{"author": "DAN Boss", "body": "Hello <b>Alpha</b>", "mine": 0}], "a message arrives")
            check(b.do("val('SELECT COUNT(*) FROM link_chat')") == 0, "only where it was sent")
            own = linked.source()
            page = a.do(f"page('/messages?company={own}')")
            check("Hello &lt;b&gt;Alpha" in page and "DAN Boss" in page and "Linked companies" in page, "it's on their Messages page, as plain text")
            check(a.do("val('SELECT COUNT(*) FROM link_chat WHERE read=0')") == 0, "and read now")
            a.do(f"web('/messages', {{'company': {own!r}, 'body': 'Hi back'}})")
            sync()
            page = get("/messages")
            check('<span class="pill" style="margin-left:auto">1</span>' in page, "the answer is counted as new here")
            check("Hi back" in get(f"/messages?company={asrc}") and "Hi back" not in get(f"/messages?company={bsrc}"), "in the right conversation")
            check(post("/messages", {"company": "000000000000", "body": "x"}).status_code == 404, "nobody can write to a company that isn't linked")

            print("Cargo for sale")
            for x in (lambda s: exec(s, dict(globals(), dan=me)), a.run, b.run):  # nosec B102  # the test's own lines
                x("cm.price = lambda key, day, seed=None: float(cm.GOODS[key]['usual'])\ncm.offered = lambda key, day, seed=None: 200\neconomy.post('adjustment', 1_000_000, 'test')\ndb.set_setting('cargo_market_on', '1')")
            cm.rent(me, "dry", "ats:denver")
            check(cm.buy(me, "tires", 20)[0] and "id=\"cm-offer\"" in get("/cargo-market"), "there's cargo in storage, and it can be offered")
            lot = db.one("SELECT * FROM cargo_lots")
            check(not lk.offer(me, lot["id"], 10, 999_999)[0], "not for a silly price")
            value = cm.stock_value()
            ok, text = lk.offer(me, lot["id"], 10, 20_000)
            check(ok and db.val("SELECT tons FROM cargo_lots") == 10 and cm.coming("dry", lot["place"]) == 10 and abs(cm.stock_value() - value) < 1, f"offered: out of the lot, but its room and worth stay: {text}")
            sync()
            o = a.do("one('SELECT * FROM link_offers')")
            check((o["good"], o["tons"], o["total"], o["city"], o["company"], o["state"]) == ("tires", 10, 20_000, "Denver", "Dans Own", "open"), "the others see it")
            check("Rent dry storage first" in a.do("page('/cargo-market')") and not a.do(f"lk.accept(dan, {o['id']})")[0], "a buyer needs storage for it")
            x_ = a.do("cm.rent(dan, 'dry', next(k for k, v in cm.cities().items() if v['stores']['dry'] and k.startswith('ats:') and k != 'ats:denver'))")
            check(x_[0], f"storage in another city {x_}"), b.do("cm.rent(dan, 'dry', 'ats:denver')")
            was, cash = [a.do(money), b.do(money)], economy.balance()
            x_ = a.do(f"lk.accept(dan, {o['id']})")
            check(x_[0] and a.do(money) == was[0] - 20_000 and a.do("cm.coming('dry', cm.places()[0]['id'])") == 10, f"bought: paid at once, and its room is kept {x_} {was} {a.do(money)} {a.do('cm.places()')}")
            check(b.do("lk.accept(dan, val('SELECT id FROM link_offers'))")[0] and "Paid, waiting" in b.do("page('/cargo-market')"), "by two companies at the same time")
            sync(3)
            states = [a.do("val('SELECT state FROM link_offers')"), b.do("val('SELECT state FROM link_offers')")]
            check(sorted(states) == ["bought", "gone"], f"one gets it {states}")
            i = states.index("bought")
            now_ = [a.do(money), b.do(money)]
            check(now_[i] == was[i] - 20_000 and now_[1 - i] == was[1 - i], f"and only that one pays {was} {now_}")
            check(economy.balance() == cash + 20_000 and db.val("SELECT gain FROM cargo_trades WHERE kind='sell'") == round(20_000 - 10 * lot["price"], 2), "this company is paid once, with the profit in its books")
            if i == 0:
                d = a.do("one('SELECT tons, city, price, since FROM cargo_orders')")
                check(d and (d["tons"], d["city"], d["price"]) == (10, "Denver", 2000) and a.do("val(\"SELECT COUNT(*) FROM contracts WHERE title LIKE 'Our tires%'\")") == 1, f"its loads to the buyer's storage wait in Dispatch {d}")
            else:
                d = b.do("one('SELECT tons, price, since FROM cargo_lots')")
                check(d and (d["tons"], d["price"]) == (10, 2000), f"in the same city it's in storage right away {d}")
            check(d and abs(d["since"] - lot["since"]) < 0.01, "as old as it was")
            check(lk.offer(me, db.val("SELECT id FROM cargo_lots"), 10, 20_000)[0], "the rest is offered too")
            sync()
            n = "one('SELECT * FROM link_offers ORDER BY id DESC LIMIT 1')"
            check(b.do(n)["state"] == "open", "and shows there")
            b.do(f"lk.accept(dan, {b.do(n)['id']})")
            cash_b = b.do(money)
            check(lk.withdraw(me, db.val("SELECT id FROM link_offers WHERE state='open'"))[0] and db.val("SELECT tons FROM cargo_lots") == 10, "taken back into storage here")
            sync(3)
            check(b.do(n)["state"] == "gone" and b.do(money) == cash_b + 20_000, "whoever had just paid for it gets the money back")
            lk.offer(me, db.val("SELECT id FROM cargo_lots"), 10, 20_000)
            with bank.lock:
                lk.close_offers()
            check(db.val("SELECT tons FROM cargo_lots") == 10 and not db.val("SELECT 1 FROM link_offers WHERE state='open'"), "a bankrupt company's offers are closed")

            print("What isn't one of these is refused")
            hello = {"v": 1, "uuid": linked.new_id(), "at": time.time(), "game": "ats", "company": "X", "src": "a" * 12, "to": own, "kind": "chat", "author": "x", "body": "hi"}
            check(linked._clean(hello), "a good one is one")
            of = dict(hello, kind="offer", ref=linked.new_id(), state="open", good="tires", tons=10, total=20_000, city_id="reno", city="Reno", since=time.time())
            ld = dict(hello, kind="load", ref=linked.new_id(), state="open", load={"destination_city": "Reno", "bonus": 5})
            v = dict(hello, kind="vehicle", what="truck", vehicle={"id": "x", "plate": "y"}, wear=[0, 0, 0, 0, 0], log=[], permits=[], reg=None)
            check(linked._clean(of) and linked._clean(ld) and linked._clean(v), "so are these")
            for bad, what in ((dict(hello, body=""), "an empty message"), (dict(hello, to="me"), "one for nobody"), (dict(of, total=1e9), "a price out of this world"), (dict(of, good="gold"), "cargo there isn't"),
                              (dict(of, tons=-5), "less than nothing"), (dict(of, tons=float("nan")), "no number"), (dict(ld, load={"destination_city": "Reno", "bonus": 1e12}), "a bonus out of this world"),
                              (dict(ld, load=None), "a load without one"), (dict(v, wear=[5, 0, 0, 0, 0]), "wear over all"), (dict(v, vehicle="x"), "a truck that's a word"),
                              (dict(hello, kind="timeoff", days=[{"uuid": linked.new_id(), "start": "2026-01-05", "end": "2026-01-01"}]), "days that run backwards")):
                check(linked._clean(bad) is None, f"refused: {what}")
            check(lk.take(me, linked._clean(dict(hello, to="b" * 12))) == "off", "a message for another company is left alone")
            check(json.loads(json.dumps(linked.status(me))) and not any(x["note"] == "refused" for x in linked.status(me)), "none of it shows as an inspection that waits")
            page = get("/settings?tab=compliance")
            check(all(f'name="{k}"' in page for k in ("papers_link_accept", "wear_link_accept", "timeoff_link_accept", "loads_link_accept", "trade_link_accept", "chat_link_accept")), "every one has its setting")

            print("After leaving")
            for j in relay.load()["joined"]:
                relay.leave(j["link_id"])
            lk.offer(me, db.val("SELECT id FROM cargo_lots"), 5, 5_000)
            sync(1)
            check(not lk.peers() and db.val("SELECT SUM(tons) FROM cargo_lots") == 10 and not db.val("SELECT 1 FROM link_offers WHERE state IN ('open','asked')"), "no companies, and what was offered is back in storage")
            check("/dispatch/linked/" not in get("/dispatch") and 'name="share"' not in get("/dispatch") and "Linked companies" not in get("/messages") and 'id="cm-offers"' not in get("/cargo-market"), "and the pages don't offer it any more")
    finally:
        a.close()
        b.close()
    db.close_all()
    shutil.rmtree(tmp, ignore_errors=True)
    print()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED")
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
