"""Truck shows (truckshow.py): a throw-away company.

    python tests/truckshow_test.py
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, bank, creditcard, db, economy, savemoney, truckshow as ts  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-show-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Show Freight", "SF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        u = auth.create_user("mia", "Mia", "preview12", "driver")
        bank.process()
        now = time.time()

        def money(v, who=u):
            economy.post("earnings", v - bank.balance(who), "test", account="driver", user_id=who)

        def truck(who, plate, **k):
            return db.insert("trucks", brand="Kenworth", model="W900", plate=plate, status="active", game="ats", assigned_user_id=who, created_at=now, **k)

        def page(url="/truck-show"):
            return c.get(url).get_data(as_text=True)
        entry = lambda who=u: db.one("SELECT * FROM show_entries WHERE user_id=? ORDER BY id DESC", (who,))  # noqa: E731

        print("The calendar")
        at = lambda *a: dt.datetime(*a).timestamp()  # noqa: E731
        check(ts.next_show(at(2027, 1, 1))["at"] == at(2027, 1, 2, 12), "the first Saturday, noon")
        check(ts.next_show(at(2027, 1, 2, 12))["at"] == at(2027, 2, 6, 12) and ts.next_show(at(2026, 12, 25))["at"] == at(2027, 1, 2, 12), "then next month's, over New Year too")
        check(ts.next_show(at(2027, 5, 1, 11))["at"] == at(2027, 5, 1, 12), "a month that starts on a Saturday")
        shows, t = [], at(2027, 1, 1)
        for _ in range(12):
            s = ts.next_show(t)
            shows.append(s["city"])
            t = s["at"]
        check(len(set(shows)) == 12, "a different city every month of the year")

        print("Entering")
        t1 = truck(u, "MIA1", wear_engine=.05, wear_wheels=.05)
        truck(u, "QUICK", quick_job=1)
        truck(boss, "BOSS1")
        money(100)
        check(not ts.enter(u, f"truck-{t1}")[0] and not ts.chrome(u, f"truck-{t1}")[0] and 'id="sh-off"' in page() and 'href="/truck-show"' not in page("/bank"), "off to start")
        db.set_setting("truck_show_on", "1")
        check("short" in ts.enter(u, f"truck-{t1}")[1] and not entry(), "no money, no entry")
        money(5000)
        check([v["label"] for v in ts.vehicles(u)] == ["Kenworth W900 (MIA1)"], "only a truck they drive, never a quick job's")
        check(not ts.enter(u, "truck-9999")[0] and not ts.enter(boss, f"truck-{t1}")[0] and not ts.detail(u)[0], "not somebody else's")
        check(ts.enter(u, f"truck-{t1}")[0] and bank.balance(u) == 4750 and not ts.enter(u, f"truck-{t1}")[0], "entered for $250, once")
        check(ts._of(u, f"truck-{t1}")["condition"] == 32 and ts.info(u)["now"]["points"] == 32, "10% wear in all: 32 of 40 for condition")
        check(ts.detail(u)[0] and not ts.detail(u)[0] and bank.balance(u) == 4600 and ts.info(u)["now"]["points"] == 44, "detailing: $150, 12 points")
        check([ts.chrome(u, f"truck-{t1}")[0] for _ in range(4)] == [True, True, True, False] and bank.balance(u) == 1100 and ts.info(u)["now"]["points"] == 62, "three steps of chrome, $3,500, 18 points")
        db.update("trucks", t1, wear_engine=0, wear_wheels=0)
        check(ts.info(u)["now"]["points"] == 70, "a repair before the show counts")
        check(ts.withdraw(u)[0] and bank.balance(u) == 1350 and not ts.info(u)["now"] and not ts.withdraw(u)[0], "withdrawn: the entry fee is back, once")

        print("Judging")
        ts.enter(u, f"truck-{t1}")
        ts.process()
        check(entry()["status"] == "entered", "not before the day")
        money(5000, boss)
        t2 = db.val("SELECT id FROM trucks WHERE plate='BOSS1'")
        ts.enter(boss, f"truck-{t2}")
        when = entry()["show_at"]
        b, bb = bank.balance(u), bank.balance(boss)
        ts.process(when + 5)
        ts.process(when + 5)
        e, e2 = entry(), entry(boss)
        table = json.loads(e["results"])
        check(e["status"] == e2["status"] == "judged" and e["entrants"] == 11 and len(table) == 11 and e["results"] == e2["results"], "both judged in the same show, with nine others")
        check([r["score"] for r in table] == sorted((r["score"] for r in table), reverse=True) and table[e["place"] - 1]["who"] == "Mia" and table[e["place"] - 1]["id"] == e["id"], "the best first")
        check(58 <= e["score"] <= 88 and 40 <= e2["score"] <= 70, f"70 points sure less no detailing, and up to 30 for luck ({e['score']}, {e2['score']})")
        prize = {1: 2000, 2: 1000, 3: 500}
        check(e["prize"] == prize.get(e["place"], 0) and bank.balance(u) == b + e["prize"] and bank.balance(boss) == bb + e2["prize"], f"paid once by place ({e['place']} and {e2['place']})")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE link='/truck-show'") == 2, "each told once")

        print("Winning, and losing the truck")
        real, ts._rivals = ts._rivals, lambda at: [{"who": f"R{i}", "score": 1.0 * i} for i in range(9)]
        try:
            for want, amount in ((1, 2000),):
                b = bank.balance(u)
                ts.enter(u, f"truck-{t1}")
                ts.process(entry()["show_at"] + 1)
                e = entry()
                check(e["place"] == want and bank.balance(u) == b - 250 + amount, "first place pays $2,000")
            i = ts.info(u)
            check(i["trophies"][0]["medal"] == "🥇" and "You won $2,000.00" in db.val("SELECT text FROM notifications WHERE user_id=? ORDER BY id DESC", (u,)), "with a gold trophy")
            check('id="sh-trophies"' in page(f"/truck-show?driver={u}"), "on the page")
            b = bank.balance(u)
            ts.enter(u, f"truck-{t1}")
            db.update("trucks", t1, assigned_user_id=boss)
            check("any more" in page(f"/truck-show?driver={u}"), "the page says when the truck is gone")
            ts.process(entry()["show_at"] + 1)
            check(entry()["status"] == "withdrawn" and bank.balance(u) == b, "a truck that's gone by then: the fee comes back")
            check(next(v for v in ts.vehicles(boss) if v["id"] == t1)["chrome"] == 3, "the chrome stays on the truck")
        finally:
            ts._rivals = real

        print("My Garage, the card and turning it off")
        h = db.insert("hobby_vehicles", user_id=u, kind="muscle", name="1969 fastback", price=1, usual=1, parts=1, worth=1, insurance=0, stage=3, seed="x", created_at=now)
        check(not ts.vehicles(u), "an unfinished project can't be entered")
        db.update("hobby_vehicles", h, stage=4)
        db.set_setting("credit_card_on", "1")
        creditcard.apply(u)
        b = bank.balance(u)
        check(ts.enter(u, f"hobby-{h}")[0] and ts.info(u)["now"]["points"] == 40 and creditcard.card(u)["balance"] == 250 and bank.balance(u) == b, "a finished one can, on the credit card")
        ts.chrome(u, f"hobby-{h}")
        check(db.val("SELECT chrome FROM hobby_vehicles WHERE id=?", (h,)) == 1 and creditcard.card(u)["balance"] == 750, "chrome for it too")
        ts.withdraw(u)
        check(creditcard.card(u)["balance"] == 500 and bank.balance(u) == b, "withdrawn: the fee goes back on the card")
        ts.enter(u, f"hobby-{h}")
        db.set_setting("truck_show_on", "0")
        ts.process(entry()["show_at"] + 1)
        check(entry()["status"] == "judged" and not ts.enter(u, f"hobby-{h}")[0], "turned off: an entry is still judged, no new ones")
        db.set_setting("truck_show_on", "1")

        print("The page")
        check('id="sh-next"' in page() and 'id="truck-show"' in page("/bank"), "the next show, and on My Bank")
        check("is in the" in (post("/truck-show/enter", {"vehicle": f"truck-{t2}"}), page())[1] and 'id="sh-now"' in page(), "entered on the page")
        check("Detailing booked" in (post("/truck-show/detail"), page())[1], "detailed there")
        check("Polished wheels added" in (post("/truck-show/chrome", {"vehicle": f"truck-{t2}"}), page())[1], "chrome there")
        check("out of the show" in (post("/truck-show/withdraw"), page())[1], "and withdrawn there")
        check({"truck show", "show prize"} <= set(savemoney.DRIVER_KEPT), "a linked save game keeps the money")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
