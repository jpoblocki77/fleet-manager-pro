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
from fmpro import auth, bank, cashflow, crew, db, economy, moneycal, moneypage as mp, perms, reports, rivals, savings, shop  # noqa: E402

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
        check(mp._costs([]) == [] and mp._costs([(x, n) for x, n in zip("abcdef", (10, 50, 20, 5, 10, 5))])[-1] == ("Everything else", 10, 10), "the four biggest costs, and the rest together")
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
        check(any(x[0] == "Household" for x in r["costs"]) and not any(x[0] in ("Savings", "Card payment") for x in r["costs"]) and "Where it went this month" in page(), "where your money went")
        r = {k: round(r[k] - old[k], 2) for k in ("in", "out", "left")}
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

        print("One line a bill")
        g = mp.grouped(moneycal.bills(moneycal.calendar(30)))
        t = [e for e in g if "Test Bank" in e["name"]]
        check(len(t) == 1 and t[0]["amount"] == 500 and t[0]["times"] in (4, 5) and t[0]["total"] == 500 * t[0]["times"] and round((t[0]["next"] - t[0]["t"]) / DAY) == 7 and t[0]["loan"], "a weekly loan is one line: this payment, the next date and the total")
        w = [{"t": now + n * DAY, "name": f"Crew wages · {x}", "amount": 100, "late": False, "key": "crew", "note": "a week"} for n, x in ((1, "A"), (1, "B"), (2, "C"), (8, "A"))]
        e, = mp.grouped(w)
        check((e["name"], e["amount"], e["times"], e["total"]) == ("Crew wages · 3 drivers", 200, 3, 400), "the crew is one line too")
        two = [{"t": now, "name": "X", "amount": 5, "late": True}, {"t": now + DAY, "name": "X", "amount": 7, "late": False}]
        check([x["amount"] for x in mp.grouped(two)] == [5, 7] and mp.grouped([]) == [], "an overdue one stays apart")
        led("driver", "bonus", 1000 - bank.balance(mia), uid=mia)
        r = mp.runs_short(mia, [{"t": now + DAY, "name": "First", "amount": 600}, {"t": now + 40 * DAY, "name": "Second", "amount": 700}])
        led("wages", "earnings", 500, uid=mia)
        r2 = mp.runs_short(mia, [{"t": now + 60, "name": "First", "amount": 600}, {"t": now + 40 * DAY, "name": "Second", "amount": 700}])
        check(r["name"] == "Second" and r["short"] == 300 and r2 is None, "your account runs short on the first bill it can't cover; pay you already earned counts")
        led("driver", "bonus", 10 - bank.balance(boss), uid=boss)
        check('id="own-short"' in page() and 'id="own-short"' in c.get("/bills").get_data(as_text=True) and 'id="own-short"' not in page(d), "Money and Bills say so, only to you")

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
        check(post("/bills/pay", {"what": "tax", "id": 0, "back": "money"}).headers["Location"].endswith("/money") and 'action="/bills/pay"' in page(), "Pay works from Money too, and goes back there")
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
        check(len(t) == 1 and t[0]["hand"] == "later"
              and (time.localtime(start - DAY).tm_year < year or "File and pay" not in bills(q="?days=90")), "this year's company tax isn't called automatic, or due yet")
        led("company", "freight", 80000, time.mktime((year - 1, 6, 1, 12, 0, 0, 0, 0, -1)))
        check("Due now" in bills() and "File and pay" in bills(), "last year's is due now, with a way to file it")

        print("Savings, paid bills, pay all, the dashboard")
        led("driver", "bonus", 5000 - bank.balance(boss), uid=boss)
        r = post("/bank/savings", {"do": "deposit", "amount": "1200", "back": "money"})
        check(r.headers["Location"].endswith("/money") and savings.balance(boss) == 1200, "money goes to savings from the Money page")
        post("/bank/savings", {"do": "goal", "amount": "4800", "name": "A  boat", "back": "money"})
        have, g = savings.balance(boss), savings.goal(boss)
        check(g["name"] == "A boat" and g["left"] == 4800 - have and g["when"] > now and 'id="goal"' in page() and savings.goal(mia) is None, "a savings goal, with about when it's reached")
        savings.set_goal(boss, 100)
        check(savings.goal(boss)["pct"] == 100 and savings.goal(boss)["when"] is None and savings.set_auto(boss, 5) == 5 and savings.goal(boss), "a goal reached, and kept when the automatic share changes")
        savings.set_goal(boss, 0)
        check(savings.goal(boss) is None and 'id="goal"' not in page(), "and taken away")
        k = mp.chart(mp._company)
        check(len(k["labels"]) == 6 and k["in"][-1] == mp._company(start, now + DAY)["in"] and 'id="chart-company"' in page() and 'id="chart-company"' not in page(d), "six months, ending with this one")
        db.ex("DELETE FROM ledger WHERE account='driver' AND user_id=?", (mia,))
        for cat, what, n in (("household", "Home: flat", -200), ("household", "Food: basic", -100), ("house", "House #1: bought", -9000), ("house", "House #1: mortgage payment 1/9", -50), ("payday", "Payday", 900)):
            db.insert("ledger", account="driver", user_id=mia, category=cat, amount=n, description=what, created_at=now - 60)
        check(sorted((x["name"], x["amount"]) for x in mp.paid(mia)) == [("Household bills", 300), ("Mortgage", 50)] and "Paid in the last" in bills(d) and not mp.paid(mia, now=now + 40 * DAY), "paid bills, one line each; buying a house isn't one")
        check(any(x["name"] == "Loan" for x in mp.paid()), "and the company's")
        yid = db.insert("income_tax_years", user_id=boss, started_at=1, start_age=0, status="due", ended_at=2, gross=1000, rate=18, tax=180, due_at=now + 4 * DAY)
        db.ex("UPDATE credit_cards SET balance=400, statement=400, min_due=40, paid=0, past_due=0, due_at=? WHERE user_id=?", (now + 2 * DAY, boss))
        check("Pay all 2" in bills(), "two bills to pay by hand can be paid at once")
        have = bank.balance(boss)
        post("/bills/pay", {"what": "all", "days": "30"})
        check(bank.balance(boss) == have - 220 and db.val("SELECT status FROM income_tax_years WHERE id=?", (yid,)) == "paid" and 'id="pay-all"' not in bills(), "Pay all pays both")
        post("/bills/pay", {"what": "all", "days": "30"})
        check(bank.balance(boss) == have - 220, "and only once")
        dash = c.get("/").get_data(as_text=True)
        check('id="money-card"' in dash and 'id="money-card"' in d.get("/").get_data(as_text=True), "the money card on the dashboard")
        db.insert("personal_loans", user_id=mia, principal=900, apr=5, weeks=3, installment=900, balance=900, payments_made=0, next_due=now + 2 * DAY, created_at=now)
        told = lambda: db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%your bank account is%short%'", (mia,))  # noqa: E731
        db.ex("DELETE FROM notifications WHERE user_id=?", (mia,))
        led("driver", "bonus", 100 - bank.balance(mia), uid=mia)
        for h_ in (2, 4, 6):
            mp.remind(now + h_ * 3600)
        check(told() == 1 and "runs short on" in d.get("/").get_data(as_text=True), "a bill the account can't cover: told once, and shown on the dashboard")
        db.ex("DELETE FROM personal_loans WHERE user_id=?", (mia,))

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
