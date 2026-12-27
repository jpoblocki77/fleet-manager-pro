"""The Money page (moneypage.py): what the company and a member have, in and out, the next bills: a throw-away company.

    python tests/money_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import auth, bank, cashflow, crew, db, economy, moneycal, moneypage as mp, perms, reports, rivals, shop  # noqa: E402

FAILS = []
DAY = 86400


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-money-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Money Freight", "MF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        mia = auth.create_user("mia", "Mia", "preview12", "driver")
        d, dpost = bt.client(c.application)
        dpost("/login", {"username": "mia", "password": "preview12"})
        page = lambda who=c: who.get("/money").get_data(as_text=True)  # noqa: E731
        now = time.time()
        start = reports.month_bounds(reports.month_key())[0]

        def led(account, cat, amount, at=now, uid=None):
            db.insert("ledger", account=account, user_id=uid, category=cat, amount=amount, description="t", created_at=at)

        print("Who sees what")
        h, m = page(), page(d)
        check('id="money-company"' in h and 'id="money-mine"' in h, "the Owner sees the company and their own")
        check('id="money-company"' not in m and 'id="money-mine"' in m and "The company" not in m, "a driver sees only their own")
        check(h.count('href="/money"') == 1 and m.count('href="/money"') == 1 and 'href="/money" class="active"' in h.split('data-grp="finance"')[1].split("</details>")[0]
              and 'href="/money" class="active"' in m.split('data-grp="mymoney"')[1].split("</details>")[0], "once in the menu: under Company Money, or under My Money for a driver")
        led("driver", "bonus", 7777 - bank.balance(mia), uid=mia)
        check("7,777" in page(d) and "7,777" not in page(), "nobody sees another member's money")
        db.set_setting("perm_finance", "driver")
        check("driver" in perms.GRID_ROLES and 'id="money-company"' in page(d) and page(d).count('href="/money"') == 1, "the company's half follows Settings, Roles")
        db.set_setting("perm_finance", "admin")

        print("In and out")
        was = dict(mp.months(mp._company)[0][1])
        led("company", "freight", 1000)
        led("company", "repairs", -300)
        led("company", "loan", 50000)
        led("company", "investment", -200)
        led("company", "freight", 400, start - DAY)
        got = mp.months(mp._company)
        check(round(got[0][1]["in"] - was["in"], 2) == 1000 and round(got[0][1]["out"] - was["out"], 2) == 300, "a loan and an investment aren't income or a cost")
        check(got[1][1]["in"] >= 400 and "so far" in got[0][0] and "so far" not in got[1][0], "last month is on its own line")
        old = mp.months(lambda a, b: mp._mine(boss, a, b))[0][1]
        for cat, n in (("payday", 900), ("savings", -500), ("credit card", 60), ("household", -60), ("personal loan", 2000), ("card payment", -60), ("retirement", -90)):
            led("driver", cat, n, uid=boss)
        r = mp.months(lambda a, b: mp._mine(boss, a, b))[0][1]
        r = {k: round(r[k] - old[k], 2) for k in r}
        check(r == {"in": 900, "out": 60, "left": 840}, f"your own: what the card bought counts once, moves don't ({r})")

        print("What there is")
        db.insert("ledger", account="reserve", category="reserve", amount=1500, description="t", created_at=now)
        db.insert("loans", lender="Test Bank", principal=5000, apr=5, weeks=10, installment=500, balance=5000, payments_made=0, next_due=now + 2 * DAY, status="active", created_at=now)
        x, y = mp.company(), mp.mine(boss)
        check(x["balance"] == economy.balance() and x["aside"] == 1500 and x["owed"] == 5000, "the company's account, what's set aside and what it owes")
        check(y["balance"] == bank.balance(boss) and y["owed"] == 0 and y["payday"] > now, "your account and the next payday")

        print("Bills")
        names = [b["name"] for b in x["bills"]]
        check("Loan instalment · Test Bank" in names and len(x["bills"]) <= mp.NEXT and all(b["amount"] > 0 for b in x["bills"]) and x["total"] >= 500 * 4, "the company's next bills, with the total for 30 days")
        fri = bank.next_payday()
        db.insert("personal_loans", user_id=boss, principal=300, apr=5, weeks=3, installment=100, balance=250, payments_made=0, next_due=fri, created_at=now)
        db.insert("income_tax_years", user_id=boss, started_at=1, start_age=0, status="due", ended_at=2, gross=1000, rate=18, tax=180, due_at=now + 4 * DAY)
        b = mp.my_bills(boss, now, now + 30 * DAY)
        loan = [e for e in b if e["name"].startswith("Loan")]
        check([e["amount"] for e in loan] == [100, 100, 50] and loan[1]["t"] == bank.next_payday(fri) and all(e["auto"] for e in loan), "a loan's payments, week by week, until it's paid")
        tax = next(e for e in b if e["name"] == "Income tax")
        check(tax["amount"] == 180 and not tax["auto"] and "not paid automatically" in page(), "income tax has to be paid by hand, and says so")
        check([e["t"] for e in b] == sorted(e["t"] for e in b) and not mp.my_bills(mia, now, now) and not any(e["name"] == "Income tax" for e in mp.my_bills(mia, now, now + 30 * DAY)), "by date, and only your own")
        db.set_setting("household_bills", "1")
        house = [e for e in mp.my_bills(boss, now, now + 30 * DAY) if e["name"] == "Household bills"]
        db.set_setting("household_bills", "0")
        check(len(house) >= 4 and not [e for e in mp.my_bills(boss, now, now + 30 * DAY) if e["name"] == "Household bills"], "household bills every Friday, only while they're on")
        for auto, want, by_self in (("full", 400, True), ("min", 25, True), ("off", 25, False)):
            db.ex("INSERT OR REPLACE INTO credit_cards(user_id, balance, autopay, statement, min_due, paid, due_at, next_statement, opened_at) VALUES (?,?,?,?,?,0,?,?,?)", (boss, 450, auto, 400, 25, now + 3 * DAY, now + 20 * DAY, now))
            e = next((e for e in mp.my_bills(boss, now, now + 30 * DAY) if e["name"] == "Credit card"), {})
            check(e.get("amount") == want and e.get("auto") is by_self, f"the credit card with autopay {auto}: {want}")
        check(mp.mine(boss)["owed"] == 700, "the card and the loan are what you owe")
        db.ex("UPDATE credit_cards SET due_at=NULL, statement=0, min_due=0, past_due=25 WHERE user_id=?", (boss,))
        b = mp.my_bills(boss, now, now + 30 * DAY)
        check(b[0]["name"] == "Credit card" and b[0]["late"] and "Overdue" in page(), "a missed payment is first, as overdue")

        print("The Bills page")
        bills = lambda who=c, q="": who.get("/bills" + q).get_data(as_text=True)  # noqa: E731
        h, m = bills(), bills(d)
        check('id="bills-company"' in h and 'id="bills-mine"' in h and 'id="calendar"' in h, "the company's bills, your own and the calendar")
        check('id="bills-mine"' in m and 'id="bills-company"' not in m and 'id="calendar"' not in m and "Test Bank" not in m and m.count('href="/bills"') >= 1, "a driver sees only their own")
        check(c.get("/money-calendar?days=90").status_code == 200 and d.get("/money-calendar").status_code == 403 and 'id="bills-company"' in c.get("/money-calendar").get_data(as_text=True), "the old address still works, for the same people")
        check(h.index("Overdue") < h.index("Income tax") and 'class="bill late"' in h, "overdue is first")
        db.ex("DELETE FROM credit_cards")
        db.ex("INSERT INTO credit_cards(user_id, balance, autopay, statement, min_due, due_at, next_statement, opened_at) VALUES (?,450,'off',400,25,?,?,?)", (boss, now + 3 * DAY, now + 20 * DAY, now))
        led("driver", "bonus", 5000 - bank.balance(boss), uid=boss)
        post("/bills/pay", {"what": "card"})
        check(db.val("SELECT balance FROM credit_cards WHERE user_id=?", (boss,)) == 425 and bank.balance(boss) == 4975, "Pay pays the credit card's bill")
        post("/bills/pay", {"what": "card"})
        check(bank.balance(boss) == 4975, "pressing it twice pays once")
        yid, lid = db.val("SELECT id FROM income_tax_years WHERE status='due'"), db.val("SELECT id FROM personal_loans")
        dpost("/bills/pay", {"what": "tax", "id": yid})
        dpost("/bills/pay", {"what": "loan", "id": lid})
        check(db.val("SELECT status FROM income_tax_years WHERE id=?", (yid,)) == "due" and db.val("SELECT status FROM personal_loans WHERE id=?", (lid,)) == "active", "nobody pays another member's bill")
        r = post("/bills/pay", {"what": "tax", "id": yid, "days": "60"})
        check(db.val("SELECT status FROM income_tax_years WHERE id=?", (yid,)) == "paid" and bank.balance(boss) == 4795 and r.headers["Location"].endswith("/bills?days=60"), "income tax, and back to the same list")
        have = bank.balance(boss)
        off = economy.payoff_amount(db.one("SELECT * FROM personal_loans WHERE id=?", (lid,)))
        post("/bills/pay", {"what": "loan", "id": lid})
        check(db.val("SELECT status FROM personal_loans WHERE id=?", (lid,)) == "paid" and bank.balance(boss) == round(have - off, 2), "a loan is paid off")
        cid = db.val("SELECT id FROM loans WHERE lender='Test Bank'")
        check(dpost("/bills/pay", {"what": "company", "id": cid}).status_code == 403 and dpost("/bills/pay", {"what": "x"}).status_code == 400
              and c.post("/bills/pay", data={"what": "company", "id": cid}).status_code in (400, 403) and db.val("SELECT status FROM loans WHERE id=?", (cid,)) == "active", "only the Owner pays off a company loan, and only with the form's token")
        led("company", "other", 90000)
        have = economy.balance()
        post("/bills/pay", {"what": "company", "id": cid})
        check(db.val("SELECT status FROM loans WHERE id=?", (cid,)) == "paid" and have - 5001 <= economy.balance() < have, "a company loan is paid off")

        led("company", "freight", 500000)
        year = time.localtime(now).tm_year
        t = [e for e in moneycal.events(now, reports.month_bounds(f"{year + 1}-01")[1]) if e["kind"] == "tax" and "estimate" in e["name"]]
        check(len(t) == 1 and t[0]["hand"] == "later" and "File and pay" not in bills(q="?days=90"), "this year's company tax isn't called automatic, or due yet")
        led("company", "freight", 80000, time.mktime((year - 1, 6, 1, 12, 0, 0, 0, 0, -1)))
        check("Due now" in bills() and "File and pay" in bills(), "last year's is due now, with a way to file it")

        print("Wages")
        base = {k: v for k, v in cashflow._scheduled(now, now + 14 * DAY).items() if "ages" in k}
        db.set_setting("crew_on", "1")
        db.insert("crew", name="Ray Test", skill=3, wage=700, hired_at=now - 9 * DAY, paid_to=now - 2 * DAY)
        db.insert("mechanics", name="Mo", wage=900, level=2, hired_at=now)
        db.set_setting("shop_wages_week", rivals.week_key(now))
        ev = [e for e in moneycal.events(now, now + 14 * DAY) if e["kind"] == "wages"]
        check([round((e["t"] - now) / DAY) for e in ev if "Ray Test" in e["name"]] == [5, 12] and all(e["amount"] == -700 for e in ev if "Ray" in e["name"]), "a crew driver's wages, on the days they're paid")
        mon = [e for e in ev if e["name"] == "Mechanics' wages"]
        check(len(mon) == 2 and all(time.localtime(e["t"])[3:7] == (0, 0, 0, 0) for e in mon), "the mechanics' on Mondays")
        db.set_setting("shop_wages_week", "")
        check(len(shop.wages_due(now, now + 14 * DAY)) == 3, "and now when this week's aren't paid yet")
        f = cashflow._scheduled(now, now + 14 * DAY)
        check(not base and f["Crew wages"] == 1400 and f["Mechanics' wages"] == 1800, "the cash forecast has them too")
        was = cashflow._history(now)
        for cat in ("crew wages", "mechanic wages", "office costs"):
            led("company", cat, -5000, now - 60)
        check(cashflow._history(now) == was, "and doesn't count them again in the weekly average")
        db.set_setting("crew_on", "0")
        check(not crew.wages_due(now, now + 14 * DAY) and "Ray Test" not in bills(), "none while the crew is off")

        print("Heading below zero")
        check('id="money-short"' not in page(), "no warning while there's enough")
        led("company", "other", -(economy.balance() - 700))
        check("heading below zero on" in page() or "is below zero" in page(), "a warning with the date when there isn't")
        led("company", "other", -economy.balance() - 50)
        check("The company account is below zero" in page() and 'id="money-short"' not in page(d), "and once it is; drivers don't see it")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
