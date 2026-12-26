"""Family and pets (family.py): a throw-away company.

    python tests/family_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, bank, creditcard, db, economy, family as fm, household as hh, savemoney  # noqa: E402

FAILS = []
WEEK = 7 * 86400


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-family-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Family Freight", "FF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        u = auth.create_user("mia", "Mia", "preview12", "driver")
        bank.process()

        def money(v, who=u):
            economy.post("earnings", v - bank.balance(who), "test", account="driver", user_id=who)

        def page(url="/family"):
            return c.get(url).get_data(as_text=True)
        told = lambda: [r["text"] for r in db.q("SELECT text FROM notifications WHERE user_id=? AND link='/family' ORDER BY id", (u,))]  # noqa: E731
        kid = lambda name: db.one("SELECT * FROM family_members WHERE name=?", (name,))  # noqa: E731
        job = {"user_id": u, "driven_km": 1000, "cargo_mass": 20000, "score": 100}

        print("Off to start")
        check(not fm.enabled() and not fm.adopt(u, "dog", "Rex")[0] and not fm.marry(u, "Sam")[0] and not fm.have_baby(u, "Lou")[0], "nobody joins while it's off")
        check('id="fm-off"' in page() and 'href="/family"' not in page("/bank"), "and the menu doesn't show it")
        db.set_setting("family_on", "1")
        db.set_setting("household_bills", "1")
        xp0, bills0 = economy.job_xp(job), hh.bills(u)[1]
        check(fm.info(u)["rows"] == [] and hh.picks(u)["home"] == "room", "on: nothing changes by itself")

        print("Pets")
        money(100)
        check("short" in fm.adopt(u, "dog", "Rex")[1] and not fm.at_home(u), "no money, no dog")
        money(20000)
        check(not fm.adopt(u, "horse", "Ed")[0] and not fm.adopt(u, "dog", "   ")[0], "a dog or a cat, with a name")
        check(fm.adopt(u, "dog", "  Rex   the dog ")[0] and bank.balance(u) == 19700 and fm.at_home(u)[0]["name"] == "Rex the dog", "a dog for $300")
        check(economy.job_xp(job) == int(xp0 * 1.02 + 1e-6) and economy.job_xp(dict(job, user_id=boss)) == xp0, f"2% more XP, only for them ({xp0} -> {economy.job_xp(job)})")
        check(hh.bills(u)[1] == bills0 + 20, "$20 a week on the household bills")
        check(fm.adopt(u, "cat", "Tom")[0] and fm.xp_pct(u) == 3 and not fm.adopt(u, "cat", "Third")[0] and hh.bills(u)[1] == bills0 + 32, "a cat too, and two is the most")
        tom = kid("Tom")["id"]
        check(not fm.leave(boss, tom)[0] and fm.leave(u, tom)[0] and fm.xp_pct(u) == 2, "rehomed by its own driver only")
        fm.adopt(u, "dog", "Max")
        check(fm.xp_pct(u) == 2, "two dogs give no more than one")

        print("Marriage and kids")
        check("married first" in fm.have_baby(u, "Lou")[1], "no baby before the wedding")
        b = bank.balance(u)
        check(fm.marry(u, "Sam")[0] and bank.balance(u) == b - 8000 and not fm.marry(u, "Pat")[0], "a wedding for $8,000, one partner")
        check(hh.picks(u)["home"] == "apartment" and hh.saved_pick(u, "home") == "room" and hh.bills(u)[1] == bills0 + 40 + 60 + 180, "two don't fit in a shared house: billed as an apartment")
        check(fm.home_pct(u) == 50, "someone waiting at home: 50% more")
        check(fm.baby_cost(u) == (1500, 0), "the cheapest medical plan pays nothing for a baby")
        hh.choose(u, {"medical": "gold"})
        check(fm.baby_cost(u) == (300, 80), "gold pays 80%")
        bills1 = hh.bills(u)[1]
        check(fm.have_baby(u, "Lou")[0] and not fm.have_baby(u, "Two")[0] and hh.bills(u)[1] == bills1 and fm.home_pct(u) == 50, "one on the way at a time; it costs nothing yet")
        check("Due " in page(f"/family?driver={u}"), "the due date is on the page")
        fm.process()
        check(not told(), "nothing to tell yet")
        lou = kid("Lou")

        def older(weeks):
            db.update("family_members", lou["id"], joined_at=time.time() - weeks * WEEK - 60)
        older(0)
        fm.process()
        fm.process()
        check(told() == ["Lou is born! Congratulations."] and hh.bills(u)[1] == bills1 + 40 and fm.home_pct(u) == 75, "born: told once, $40 a week, and 25% more at home")
        b = bank.balance(u)
        older(4)
        fm.process()
        fm.process()
        check(told()[-1] == "Happy birthday! Lou is 1 today. The party cost $50.00." and bank.balance(u) == b - 50, "a birthday every four weeks, one party")
        older(4 * 6)
        fm.process()
        check(bank.balance(u) == b - 100 and "Lou is 6 today" in told()[-1] and hh.bills(u)[1] == bills1 + 35, "after a long break only the latest birthday; school age is cheaper")
        older(4 * 13)
        check(hh.bills(u)[1] == bills1 + 60, "teenagers cost more")
        db.set_setting("household_bills", "0")
        b = bank.balance(u)
        fm.process()
        check("Lou is 13 today" in told()[-1] and "party" not in told()[-1] and bank.balance(u) == b, "household bills off: no party to pay")
        db.set_setting("household_bills", "1")

        print("Friday")
        db.ex("INSERT INTO household_bills(user_id, next_due) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET next_due=excluded.next_due", (u, bank.last_payday()))
        real, hh.at_home = hh.at_home, lambda uid, since: ("ats", "Texas") if uid == u else None
        money(5000)
        week = hh.bills(u)[1]
        try:
            hh.process()
        finally:
            hh.at_home = real
        got = db.one("SELECT amount, description FROM ledger WHERE category='home time' AND account='driver' AND user_id=?", (u,))
        check(got and got["amount"] == 175 and "family +75%" in got["description"], "the home time bonus: $100 and 75% more")
        check(bank.balance(u) == round(5000 - week + 175, 2) and db.val("SELECT SUM(amount) FROM ledger WHERE category='home time'") == 0, "the company pays it, and the week's bills include everyone")
        lines = [r["description"] for r in db.q("SELECT description FROM ledger WHERE user_id=? AND category='household'", (u,))]
        check(any(d.startswith("Family: Sam, Lou") for d in lines) and any(d.startswith("Pets: Rex the dog, Max") for d in lines), "by name on the statement")

        print("Growing up, divorce and the card")
        older(4 * 18)
        fm.process()
        check("moved out" in told()[-1] and fm.info(u)["kids"] == 0 and fm.home_pct(u) == 50, "at 18 they move out")
        money(1000)
        sam = kid("Sam")["id"]
        check("short" in fm.leave(u, sam)[1] and fm.info(u)["married"], "a divorce has to be paid for")
        money(5000)
        fm.have_baby(u, "Kim")
        check(not fm.leave(u, kid("Kim")["id"])[0], "kids aren't given away")
        check(fm.leave(u, sam)[0] and bank.balance(u) == 700 and fm.info(u)["kids"] == 1 and hh.picks(u)["home"] == "apartment", "divorced for $4,000: the kids stay")
        db.set_setting("credit_card_on", "1")
        db.ex("UPDATE driver_credit SET score=820 WHERE user_id=?", (u,))
        creditcard.apply(u)
        check(fm.marry(u, "Pat")[0] and creditcard.card(u)["balance"] == 8000 and bank.balance(u) == 700, "married again, on the credit card")
        db.set_setting("family_on", "0")
        check(fm.xp_pct(u) == 2 and fm.info(u)["married"] and not fm.have_baby(u, "No")[0], "turned off: the family stays, nobody new")
        db.set_setting("family_on", "1")

        print("The page")
        money(30000, boss)
        go = lambda what, **f: (post(f"/family/{what}", f), page())[1]  # noqa: E731
        check('id="fm-adopt"' in page() and 'id="fm-marry"' in page() and 'id="fm-baby"' not in page() and 'id="family"' in page("/bank"), "a pet or a wedding first; it's on My Bank")
        t = go("adopt", kind="dog", name="<b>Bo</b>")
        check("&lt;b&gt;Bo&lt;/b&gt;" in t and "<b>Bo</b>" not in t, "a name is only ever text")
        check("are married" in go("marry", name="Alex") and 'id="fm-baby"' in page(), "married on the page")
        check("on the way" in go("baby", name="Joe") and 'id="fm-baby"' not in page(), "and a baby")
        t = page("/household")
        check('id="hh-family"' in t and "var s=80.0" in t, "the Household page counts them in")
        check("has a new home" in go(f"{db.val('SELECT id FROM family_members WHERE user_id=? AND kind=?', (boss, 'dog'))}/leave"), "rehomed on the page")
        check("family" in savemoney.DRIVER_KEPT, "a linked save game keeps the money")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
