"""Research on rival companies and its evaluation (rivalresearch.py): a throw-away company.

    python tests/rivalresearch_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, cashflow, db, economy, mergers, rivalresearch as rr, rivals, rivalshares as rs, savemoney  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-research-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Study Freight", "SF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        auth.create_user("mia", "Mia", "preview12", "driver")
        mia, mpost = bt.client(c.application)
        mpost("/login", {"username": "mia", "password": "preview12"})
        cash = lambda: round(economy.balance(), 2)  # noqa: E731
        count = lambda: db.val("SELECT COUNT(*) FROM rival_reports", (), 0)  # noqa: E731
        page = lambda url, who=c: " ".join(who.get(url).get_data(as_text=True).split())  # noqa: E731

        def rival(name, **k):
            i = db.insert("rivals", **dict(dict(game="ats", name=name, home="Nevada", fleet=10, cash=100_000, share=.3, sited=1, created_at=time.time()), **k))
            return db.one("SELECT * FROM rivals WHERE id=?", (i,))

        db.ex("DELETE FROM rivals")
        r = rival("Iron Lines")

        print("the figures")
        d = rr.study(r)
        check((d["income"], d["costs"], d["net"]) == (27000, 18000, 9000) and round(d["even"], 4) == .2, "10 trucks at 30%: $27,000 in, $18,000 out, and even at 20%")
        check(d["weaken"] == 1 and d["starve"] == 11 and d["hold"] == 2, "1 load takes it under 30%, 11 under 20%, and 2 a week hold it")
        x = dict(r, share=.3)
        check(all(round(x["share"] - n * rivals.PUSH, 6) < m <= round(x["share"] - (n - 1) * rivals.PUSH, 6) for n, m in ((1, .3), (11, .2))), "and not one load less would do")
        check(d["pay"] == .1 and d["offers"] == .3 and rr.study(dict(r, share=.29))["pay"] == 0, "brokers pay less from 30% up")
        check(d["marks"] == {"money": 75, "hold": 50, "size": 17} and d["threat"] == 51 and d["level"] == "Medium", f"its marks: {d['marks']}, {d['threat']}")
        check(d["hostile"] == round(rs.span(rs.base(r), 0, 6000) + rs.lawyer_fee(r), 2) and d["friendly"] == mergers.asking(r) and d["later"] == rivals.buyout_price(r), "what buying it costs, each way")
        poor = rival("Blue Cargo", share=.05, cash=5_000, home="Utah")
        p = rr.study(poor)
        week = poor["cash"] + 10 * (rivals.WEEK_REV * (.05 + .0175) - rivals.WEEK_COST)
        check(week < 0 and p["broke"] == 1 and p["advice"] == "wait" and "broke" in p["bad"] and p["level"] == "Low", "one with no money left is broke next week: wait for it")
        big = rr.study(rival("Red Haulage", share=.55, fleet=50, cash=900_000, home="Texas"))
        check(big["level"] == "High" and big["advice"] == "push" and {"earns", "holds", "big", "grows"} <= set(big["good"]) and big["trucks"] > 50 and not big["broke"], "a big one is a high threat: push it back")
        check(rr.study(dict(r, share=.25))["advice"] == "starve" and rr.study(dict(r, share=.19, cash=900_000))["advice"] == "watch", "a middling one: put it under pressure; a weak one with money: leave it")
        check(rr.study(dict(r, fleet=0))["net"] == 0, "no trucks at all breaks nothing")

        print("ordering it")
        url, m0 = f"/rivals/{r['id']}/research", cash()
        check("No research on this rival yet" in page(url) and f'href="{url}"' in page("/rivals"), "nothing yet, and the Rivals page leads to it")
        check(mpost(url, {"last": "0"}).status_code == 403 and c.post(url, data={"last": "0"}).status_code == 400 and not count(), "a driver can't order it, and it needs the CSRF token")
        db.set_setting("rival_research_fee", str(m0 + 1)), post(url, {"last": "0"})
        check(not count() and cash() == m0, "not without the money")
        db.set_setting("rival_research_fee", "1500")
        post(url, {"last": "0"}), post(url, {"last": "0"})
        check(count() == 1 and cash() == m0 - 1500 and db.val("SELECT SUM(amount) FROM ledger WHERE category='rival research'") == -1500, "it costs $1,500, and a second click pays nothing")
        check("rival research" in savemoney.KEPT and "rival research" in cashflow.SKIP, "a linked save keeps the cost, and the forecast doesn't repeat it")
        html = page(url)
        check('data-advice="push"' in html and "51 / 100" in html and "$9,000" in html and 'id="research-change"' not in html, "the report has the evaluation and what to do")
        check("51 / 100" in page(url, mia) and "Pay $1,500" not in page(url, mia), "a driver can read it, without the button")
        check(">Medium</span>" in page("/rivals"), "the Rivals page shows the threat")
        db.update("rivals", r["id"], share=.2, fleet=8)
        check("51 / 100" in page(url), "a report keeps the figures of its day")
        first = db.val("SELECT MAX(id) FROM rival_reports")
        post(url, {"last": str(first)})
        html = page(url)
        check(count() == 2 and 'id="research-change"' in html and "-10.0%" in html and "<td class=\"num\">-2</td>" in html, "a second one says what changed")
        check("51 / 100" in page(f"{url}?report={first}") and c.get(f"{url}?report=abc").status_code == 200, "and the old one can still be opened")
        db.ex("UPDATE rival_reports SET created_at=created_at-?", (29 * 86400,))
        check("over 4 weeks old" in page(url), "an old one says so")
        db.update("rivals", r["id"], status="bought")
        n = count()
        check(not rr.order(r["id"], boss)[0] and count() == n and "trading any more" in page(url) and c.get("/rivals").status_code == 200, "a bought one can't be researched, and its reports stay")
        check(c.get("/rivals/99999/research").status_code == 404 and post("/rivals/99999/research", {}).status_code == 404, "no such rival")
        db.set_setting("rivals_on", "0")
        check(not rr.order(poor["id"], boss)[0], "and none while rivals are off")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
