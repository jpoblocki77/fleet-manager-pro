"""Shares in rival companies and the hostile takeover (rivalshares.py): a throw-away company.

    python tests/rivalshares_test.py
"""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, bankruptcy, cashflow, db, economy, income, mergers, reports, rivals, rivalshares as rs, savemoney, shares, taxes  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-rshares-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Share Freight", "SF")
        app = c.application
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        auth.create_user("mia", "Mia", "preview12", "driver"), auth.create_user("max", "Max", "preview12", "admin")
        cash = lambda: round(economy.balance(), 2)  # noqa: E731
        page = lambda who=c: who.get("/rivals").get_data(as_text=True)  # noqa: E731
        led = lambda cat: round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)  # noqa: E731
        trucks = lambda: db.val("SELECT COUNT(*) FROM trucks")  # noqa: E731
        status = lambda i: db.val("SELECT status FROM rivals WHERE id=?", (i,))  # noqa: E731

        def rival(name, **k):
            i = db.insert("rivals", **dict(dict(game="ats", name=name, home="Nevada", fleet=12, cash=100_000, share=.3, created_at=time.time()), **k))
            return db.one("SELECT * FROM rivals WHERE id=?", (i,))

        db.ex("DELETE FROM rivals")
        r, b, q = rival("Iron Lines"), rival("Blue Cargo", fleet=4, home="Utah"), rival("Red Haulage", game="ets2", home="France")
        rid = r["id"]
        print("Prices")
        p = rs.base(r)
        check(p == rs.base(r) and abs(p * rs.SHARES / mergers.valuation(r) - 1) <= rs.NOISE and rs.base(r, time.time() + 7 * 86400) != p, "what the company is worth over its shares, with noise that's fixed for the week")
        check(rs.base(dict(r, fleet=30)) > p and rs.base(dict(r, share=.05)) < p, "a bigger fleet makes it dearer, less of the market cheaper")
        check(abs(rs.span(p, 0, 6000) - rs.span(p, 0, 2500) - rs.span(p, 2500, 3500)) < .01 and abs(rs.span(p, 0, 10000) - p * 15000) < .01, "in one go or in steps costs the same, and all of it 1.5 times its worth")

        print("Trading")
        economy.post("adjustment", -cash(), "test: an empty account")
        check(not rs.buy(boss, rid, 100)[0] and not rs.holding(rid)[0], "not without the money")
        economy.post("capital", 20_000_000, "test money")
        m0, w0 = cash(), shares.book_value()
        ok, text = rs.buy(boss, rid, "1,000")
        cost = round(rs.span(p, 0, 1000), 2)
        check(ok and rs.holding(rid) == (1000, cost) and cash() == round(m0 - cost, 2) and "10.0%" in text and led("rival shares") == -cost, f"1,000 shares ({text})")
        check(abs(w0 - shares.book_value() - cost * rs.FEE) < .02 and bankruptcy.money()["rivals"] == rs.value() == rs.worth(r), "they count in what the company is worth, less the selling cost")
        check(not any(rs.buy(boss, rid, x)[0] for x in (0, -5, "x", "1.5", None, 9001, 10 ** 9)) and not rs.buy(boss, 999, 1)[0] and not any(rs.sell(boss, rid, x)[0] for x in (0, 1001, "x")) and not rs.sell(boss, b["id"], 1)[0], "nonsense, and more than there is, is turned away")
        m0 = cash()
        ok, text = rs.sell(boss, rid, 400)
        got = round(rs.span(p, 600, 400) * .98, 2)
        check(ok and cash() == round(m0 + got, 2) and rs.holding(rid) == (600, round(cost * .6, 2)) and abs(led("share trading") - (got - cost * .4)) < .02, "400 sold: what came in, and what was made on them")
        m0 = cash()
        rs.buy(boss, rid, 3000), rs.sell(boss, rid, 3000)
        check(cash() < m0, "buying and selling at once loses the fee")
        rs.sell(boss, rid, 600)
        check(rs.holding(rid) == (0, 0.0) and led("rival shares") == 0 and not db.one("SELECT 1 FROM rival_shares"), "all sold: nothing left over in the books")
        got = []
        ts = [threading.Thread(target=lambda: got.append(rs.buy(boss, b["id"], 4000)[0])) for _ in range(5)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(got.count(True) == 2 and rs.holding(b["id"])[0] == 8000, "five clicks at once can't buy more than all of it")
        rs.sell(boss, b["id"], 8000)
        check("rival shares" in reports.TRANSFERS and "rival shares" in taxes.NOT_PROFIT and "rival shares" in cashflow.SKIP and all(k in savemoney.KEPT for k in ("rival shares", "share trading", "lawyer fees"))
              and income.kind_of("rival shares") == "shares" and income.kind_of("share trading") == "earned", "shares are money moved, trading is profit or loss")

        print("The page")
        rs.buy(boss, rid, 2500)
        db.insert("rival_history", rival_id=rid, week=rivals.week_key(time.time() - 7 * 86400), share=.3, fleet=12, cash=100_000)
        pg = page()
        check('id="rival-shares"' in pg and "25.0%" in pg and "Lawyers would cost" in pg and "% in a week" in pg and 'value="sell"' in pg and "/takeover" not in pg, "what's owned, the change in a week, and what the lawyers would cost")
        d, dpost = bt.client(app)
        dpost("/login", {"username": "mia", "password": "preview12"})
        a, apost = bt.client(app)
        apost("/login", {"username": "max", "password": "preview12"})
        check('id="rival-shares"' in page(d) and "/shares" not in page(d).split('id="rival-shares"')[1].split("</table>")[0] and dpost(f"/rivals/{rid}/shares", {"what": "buy", "shares": 10}).status_code in (302, 403) and rs.holding(rid)[0] == 2500, "a driver can look, not trade")
        apost(f"/rivals/{rid}/shares", {"what": "buy", "shares": "3499"})
        check(rs.holding(rid)[0] == 5999, "a manager can")
        check([post(x, {"what": w, "shares": 1}).status_code for x, w in ((f"/rivals/{rid}/shares", "x"), ("/rivals/999/shares", "buy"), ("/rivals/999/takeover", "x"))] == [404] * 3, "made-up ones are turned away")

        print("The takeover")
        n0, m0, held = trucks(), cash(), rivals.squeeze("ats", "Reno")
        ok, text = rs.takeover(boss, rid)
        check(not ok and "59.9%" in text and "needs 1 more share." in text and "60.0%" not in page() + c.get("/mergers").get_data(as_text=True) and "1 more share needed" in page() and status(rid) == "active" and cash() == m0, f"not with one share too few ({text})")
        one = rs.buy(boss, rid, 1)[1]
        check("Bought 1 share of" in one and "60.0%" in one and "enough for a hostile takeover" in one and rs.part(rid) == rs.NEED, "one more: 60%")
        check(f"/rivals/{rid}/takeover" in page() and f"/rivals/{rid}/takeover" not in page(a), "the Owner gets the button, a manager doesn't")
        apost(f"/rivals/{rid}/takeover", {})
        check(status(rid) == "active", "nor can they do it")
        fee, paid, b0 = rs.lawyer_fee(r), rs.holding(rid)[1], economy.balance()
        check(fee == round(mergers.valuation(r) * .05, -2) and rs.lawyer_fee(dict(r, fleet=1, share=.02, cash=0)) == 10_000, "the lawyers: 5% of its worth, 10,000 at least")
        economy.post("adjustment", -(cash() - fee + 1), "test")
        check("lawyers cost" in rs.takeover(boss, rid)[1] and status(rid) == "active", "not without money for them")
        economy.post("adjustment", b0 - cash(), "test")
        m0 = cash()
        post(f"/rivals/{rid}/takeover", {})
        check(status(rid) == "bought" and cash() == round(m0 - fee, 2) and trucks() == n0 + 10 and led("lawyer fees") == -fee, "taken over for the lawyers' fee alone, 10 trucks join")
        check(rs.holding(rid) == (0, 0.0) and led("rival shares") == 0 and led("rival acquisition") == -paid, "what the shares cost is now what the company cost")
        check(not rs.takeover(boss, rid)[0] and trucks() == n0 + 10 and not rs.buy(boss, rid, 1)[0] and held == .3 and rivals.squeeze("ats", "Reno") == 0, "once, and its hold on Nevada is gone")
        check("Hostile" in c.get("/mergers").get_data(as_text=True), "it's among the bids on Mergers")

        print("Friendly deals and broke rivals")
        rs.buy(boss, q["id"], 2500)
        paid, m0, ask = rs.holding(q["id"])[1], cash(), mergers.asking(q)
        ok, text = mergers.bid(q["id"], boss, ask)
        check(ok and cash() == round(m0 - ask * .75 - mergers.hidden_cost(q) - mergers.integration_cost(q), 2) and not rs.holding(q["id"])[0], "a friendly bid pays only for the 75% not owned yet")
        x, y = rival("Gone Freight", fleet=5), rival("Broke Express", fleet=5)
        rs.buy(boss, x["id"], 7000), rs.buy(boss, y["id"], 5000), rs.buy(boss, b["id"], 1000)
        db.ex("UPDATE rivals SET status='broke', broke_at=? WHERE id IN (?,?)", (time.time(), x["id"], y["id"]))
        check(rs.value() == rs.worth(db.one("SELECT * FROM rivals WHERE id=?", (b["id"],))) and not rs.sell(boss, x["id"], 1)[0] and not rs.buy(boss, x["id"], 1)[0] and "Not traded" in page(), "a broke rival's shares can't be traded and count for nothing")
        m0 = cash()
        check(rivals.buy(y["id"], boss)[0] and cash() == m0 - 60_000 and not rs.holding(y["id"])[0], "with half its shares, buying out a broke rival costs half")
        paid, t0, m0 = rs.holding(x["id"])[1], led("share trading"), cash()
        rivals.week(time.time() + 5 * rivals.WEEK)
        check(status(x["id"]) == "closed" and not rs.holding(x["id"])[0] and abs(led("share trading") - t0 + paid) < .01 and cash() == m0
              and any("worth nothing" in n["text"] for n in db.q("SELECT text FROM notifications WHERE user_id=?", (boss,))), "closed for good: its shares are lost, and the Owner hears of it")
        z = rival("Broke Lines")
        rs.buy(boss, z["id"], 6000)
        db.ex("UPDATE rivals SET status='broke', broke_at=? WHERE id=?", (time.time(), z["id"]))
        check(rs.takeover(boss, z["id"])[0], "one that went broke with 60% owned can still be taken over")

        print("Bankruptcy, and off")
        want = round(cash() + rs.value(), 2)
        rs.liquidate()
        check(abs(cash() - want) < .02 and rs.value() == 0 and not db.one("SELECT 1 FROM rival_shares"), "a bankruptcy sells them all")
        rs.buy(boss, b["id"], 100)
        db.set_setting("rivals_on", "0")
        check(not rs.buy(boss, b["id"], 1)[0] and c.get("/rivals").status_code == 200 and rs.sell(boss, b["id"], 100)[0], "rivals off: no buying, selling still works")

        print("How many there are")
        db.set_setting("rivals_on", "1")
        db.ex("DELETE FROM rivals")
        db.ex("DELETE FROM settings WHERE key IN ('rivals_count','rivals_counted')")
        here = lambda g="ats": db.val("SELECT COUNT(*) FROM rivals WHERE game=? AND status IN ('active','broke')", (g,))  # noqa: E731
        rivals.process()
        check(here() == here("ets2") == 4, "four a game to begin with")
        gone = db.val("SELECT id FROM rivals WHERE game='ats' LIMIT 1")
        db.update("rivals", gone, status="bought")
        rivals.process()
        check(here() == 3, "one that was bought isn't replaced by itself")
        post("/settings", {"tab": "company", "rivals_count": "10"})
        rivals.process()
        rivals.process()
        check(here() == here("ets2") == 10 and db.val("SELECT COUNT(DISTINCT name) FROM rivals WHERE game='ats'") == 11 and db.val("SELECT COUNT(DISTINCT home) FROM rivals WHERE game='ats' AND status='active'") >= 8, "set to 10: new ones join up to ten, once, each with its own name and mostly its own region")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%new rival companies%'", (boss,)) == 1 and c.get("/rivals").status_code == 200, "the managers hear of it, and the page opens")
        post("/settings", {"tab": "company", "rivals_count": "11"})
        check(db.setting_f("rivals_count", 0) <= 10, "never more than ten")
        db.set_setting("rivals_count", "3")
        rivals.process()
        check(here() == 10, "a lower number takes nobody away")
        db.ex("DELETE FROM settings WHERE key='rivals_counted'")
        db.set_setting("rivals_count", "8")
        db.ex("DELETE FROM rivals WHERE id IN (SELECT id FROM rivals WHERE game='ats' ORDER BY id DESC LIMIT 6)")
        rivals.process()
        check(here() == 8, "a company from before this change can raise it right away")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
