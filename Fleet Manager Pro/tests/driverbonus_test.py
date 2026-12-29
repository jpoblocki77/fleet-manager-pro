"""What the company pays a driver on top of their loads, when the driver's My Bank follows their own linked save game:
the next save must not take it away again, and must not count ordinary pay twice (savemoney.staff_paid).

    python tests/driverbonus_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from terminalsave_test import Game  # noqa: E402
from fmpro import auth, bank, db, economy, savemoney  # noqa: E402

FAILS = []
DAY = 86400
# how each is booked: (name, the company's category, what the driver's pay slip says, on a load)
PAID = (("profit share", "profit share", "Profit share December 2026", False),
        ("season bonus", "season bonus", "Season 2026 Q4 bonus: Loads #1", False),
        ("referral bonus", "referral bonus", "Referral bonus: Bob", False),
        ("fuel-efficiency bonus", "fuel bonus", "Fuel-efficiency bonus for Tulsa → Dallas (7.1 vs fleet 6.5 mpg)", True),
        ("safe-trip bonus", "safe trip bonus", "Safe-trip bonus, job #1 (drive score 98)", True),
        ("paid days off", "paid time off", "Paid time off: 2 paid days off from 2026-12-01", False),
        ("expense claim", "expense claim", "Expense claim #4 (tolls)", False))


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-driverbonus-")
    try:
        bt.setup(bt.open_company(folder), "Bonus Freight", "BF")
        for k in ("fees_paid_auto", "fees_received_auto", "household_bills", "income_tax_pct"):
            db.set_setting(k, "0")
        for u in ("mia", "max"):
            auth.create_user(u, u.title(), "preview12", "driver")
        mia, mx = (db.val("SELECT id FROM users WHERE username=?", (u,)) for u in ("mia", "max"))
        economy.post("capital", 900000, "test")
        bank.open_accounts()
        saves = Game(folder)
        friday = bank.last_payday()
        since = friday - 10 * DAY
        db.ex("UPDATE ledger SET created_at=?", (since - DAY,))
        savemoney.link_driver(mia, "ats", saves.prof)
        db.ex("UPDATE save_links SET created_at=?", (since,))
        db.set_setting("save_costs_from", since)
        link = lambda: next(x for x in savemoney.links() if x["user_id"] == mia)  # noqa: E731
        his = lambda: economy.balance("driver", mia)  # noqa: E731

        def payday(*lines):
            """These are earned last week and paid on Friday, then the game saves with 50,000 in the bank."""
            for text, amount, job in lines:
                i = bank.earn(mia, amount, text, job)
                db.ex("UPDATE ledger SET created_at=? WHERE id=?", (friday - DAY, i))
            was = his()
            bank.process()
            assert round(his() - was, 2) == round(sum(a for _t, a, _j in lines), 2)
            saves(50000)
            return his()

        code = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fmpro")
        for f, text in (("profitshare", 'f"Profit share {'), ("seasons", 'f"{label} bonus: {'), ("referral", 'f"Referral bonus: {'), ("scorecard", 'f"Safe-trip bonus, job #{'),
                        ("fuelbonus", 'f"Fuel-efficiency bonus for {'), ("pto", 'f"Paid time off: {'), ("expclaims", 'f"Expense claim #{')):
            with open(os.path.join(code, f + ".py"), encoding="utf-8") as fh:
                assert any("bank.earn(" in x and text in x for x in fh), f"{f}.py words its pay slip differently: change savemoney.PAY_EXTRAS too"

        print("A driver with a linked save of their own")
        saves(50000)
        check(his() == 50000, "My Bank is what the game's bank has")
        job = db.insert("jobs", user_id=mia, status="delivered", game="ats", source="manual", cargo="Steel", started_at=since, finished_at=friday - DAY)
        check(payday(("Pay for Tulsa → Dallas", 900, job), ("Overtime for Tulsa → Dallas (2 h)", 90, job)) == 50000,
              "ordinary pay isn't added: the game paid the load itself")
        want = 50000
        for i, (name, _cat, text, load) in enumerate(PAID, 1):
            owed = savemoney.earned_owed(link())
            got, want = payday((text, 100 * i, job if load else None)), want + 100 * i
            check(got == want, f"{name}: ${100 * i:,} is still there after the next save (${got:,.0f}, should be ${want:,.0f})")
            check(round(savemoney.earned_owed(link()) - owed, 2) == 100 * i, f"{name}: and it's on its way into the game's bank")
            want = got
        i = bank.earn(mia, 60, "Profit share party")        # a holiday bonus can have any name
        db.insert("perk_paid", user_id=mia, kind="holiday", week=1, amount=60, note="Profit share party", created_at=friday - DAY)
        db.ex("UPDATE ledger SET created_at=? WHERE id=?", (friday - DAY, i))
        bank.process()
        saves(50000)
        check(his() == want + 60, f"a holiday bonus named like a profit share counts once (${his():,.0f}, should be ${want + 60:,.0f})")
        base = his()
        co = economy.balance()
        economy.post("home time", -250, "Home time bonus (Mia)")
        economy.post("home time", 250, "Home time bonus", account="driver", user_id=mia)
        saves(50000)
        check(his() == base + 250 and economy.balance() == co - 250, f"home time bonus: still there (${his():,.0f}, should be ${base + 250:,.0f})")
        for name, cat, amount in (("per diem", "per diem", 150), ("their share of an accident repair", "accident charge", -200)):
            was, co = his(), economy.balance()
            economy.post(cat, -amount, name)
            economy.post(cat, amount, name, account="driver", user_id=mia)
            saves(50000)
            check(his() == was + amount and economy.balance() == co - amount, f"{name}: {amount:+} is still there (${his():,.0f}, should be ${was + amount:,.0f})")
        i = bank.earn(mia, 777, "Profit share January 2027")
        now = his()
        saves(50000)
        check(his() == now and savemoney.manual_since(link(), since, time.time() + 9) == round(now - 50000, 2), "a bonus that waits for payday isn't counted yet")
        db.ex("DELETE FROM ledger WHERE id=?", (i,))
        db.set_setting("save_costs_from", time.time())
        time.sleep(.02)
        saves(50000)
        check(his() == 50060, "bonuses from before the update aren't added afterwards")

        print("A driver sharing the company's save")
        other = Game(tempfile.mkdtemp(dir=folder))
        savemoney.link_company("ats", other.prof)
        savemoney.link_driver(mx, "ats", other.prof)
        time.sleep(.05)
        other(400000)
        both = lambda: round(economy.balance() + savemoney.driver_total(mx), 2)  # noqa: E731
        total = both()
        for name, cat, text, load in PAID:
            economy.post(cat, -100, text)
            bank.earn(mx, 100, text, job if load else None)
            c, owed = economy.balance(), savemoney.fees_owed(savemoney.links()[0])
            other(400000)
            check(economy.balance() == c and both() == total and savemoney.fees_owed(savemoney.links()[0]) == owed == 0, f"{name}: the company pays it once")
        economy.post("home time", -100, "Home time bonus")
        economy.post("home time", 100, "Home time bonus", account="driver", user_id=mx)
        other(400000)
        check(both() == total, "home time bonus: the company pays it once")
        for name, amount in (("per diem", 150), ("accident charge", -200)):
            economy.post(name, -amount, name)
            economy.post(name, amount, name, account="driver", user_id=mx)
            other(400000)
            check(both() == total, f"{name}: it only moves between the two")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("\n" + (f"{len(FAILS)} FAILED: {FAILS}" if FAILS else "ALL PASSED"))
    return bool(FAILS)


if __name__ == "__main__":
    sys.exit(main())
