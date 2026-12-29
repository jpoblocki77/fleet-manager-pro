"""Costs only Fleet Manager Pro knows about, and a linked save game: the next save must not hand the money back, nor
take it twice when a driver's My Bank shares the company's save (savemoney.COSTS and STAFF).

    python tests/savecosts_test.py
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
from fmpro import accidents, auth, bank, buyout, buyout_merge, db, economy, growth, household, perdiem, perks, profitshare, referral, rivals, savemoney, seasons, shop, tenders  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-savecosts-")
    try:
        bt.setup(bt.open_company(folder), "Cost Freight", "CF")
        for k in ("fees_paid_auto", "fees_received_auto"):
            db.set_setting(k, "0")
        db.set_setting("referral_on", "1")
        db.set_setting("referral_loads", "1")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        for u in ("mia", "max", "new1", "new2"):
            auth.create_user(u, u.title(), "preview12", "driver")
        uid = {r["username"]: r["id"] for r in db.q("SELECT id, username FROM users")}
        saves = Game(folder)
        economy.post("capital", 900000, "test")
        time.sleep(.05)
        savemoney.link_company("ats", saves.prof)
        time.sleep(.05)
        saves(900000)
        link = lambda: savemoney.links()[0]  # noqa: E731
        now = time.time()

        def stays(name, do, sign=-1, whole=0.0):
            """do() costs (or pays, sign=1) the company; it's still so after the next save. whole: the part that only
            moved to the driver sharing the save, so it's in the game's bank still."""
            was, owed = economy.balance(), savemoney.fees_owed(link())
            do()
            moved = round(economy.balance() - was, 2)
            assert moved * sign > 0, (name, moved)
            after = saves(900000)
            check(after == round(was + moved, 2), f"{name}: {moved:+,.0f} stays after the next save (${after:,.0f}, should be ${was + moved:,.0f})")
            check(round(savemoney.fees_owed(link()) - owed, 2) == round(-moved - whole, 2), f"{name}: the fees for the game's bank go with it")

        def tender(pay, penalty):
            return db.insert("tenders", game="ats", shipper="Acme", from_city="Tulsa", to_city="Dallas", km=1000, loads=2, weeks=1, est_rate=2,
                             penalty=penalty, status="active", created_at=now - 9, closes_at=now - 8, starts_at=now - 7, ends_at=now + 999, our_bid=pay)

        def topup():
            tender(5, 0)
            j = db.insert("jobs", user_id=uid["max"], status="delivered", game="ats", source="manual", source_city="Tulsa", destination_city="Dallas",
                          cargo="Steel", income=2000, revenue=2000, planned_km=1000, driven_km=1000, started_at=now - 5, finished_at=time.time())
            tenders.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (j,)))

        def refer(who, by):
            db.ex("UPDATE users SET referred_by=? WHERE id=?", (uid[by], uid[who]))
            db.insert("jobs", user_id=uid[who], status="delivered", game="ats", source="manual", cargo="Steel", income=1, started_at=now, finished_at=now)
            referral.on_delivery(uid[who])

        def share(month, *people):
            db.insert("profit_share_runs", month=month, profit=1, pct=1, pool=sum(a for _u, a in people), split="equal", status="pending", created_at=now)
            for u, a in people:
                db.insert("profit_share_lines", month=month, user_id=uid[u], basis=1, amount=a)
            assert profitshare.approve(month, boss) == len(people)

        def season(key, *people):
            db.insert("season_closes", season=key, closed_at=now, bonus_status="pending", bonus_total=1)
            for i, (u, a) in enumerate(people, 1):
                db.insert("season_awards", season=key, category="loads", place=i, user_id=uid[u], bonus=a)
            assert seasons.decide_bonus(key, True, boss)[0]

        def safety(*people):
            """A clean week with a load for each of them."""
            week = bank.last_payday()
            db.ex("DELETE FROM jobs WHERE finished_at BETWEEN ? AND ?", (week - 7 * 86400, week))
            for u in people:
                db.insert("jobs", user_id=uid[u], status="delivered", game="ats", source="manual", cargo="Steel", started_at=week - 9000, finished_at=week - 3600)
            db.ex("DELETE FROM perk_paid WHERE kind='safety'")
            db.set_setting("perk_safety_bonus", "150")
            db.set_setting("perk_safety_week", str(week - 7 * 86400))
            assert set(perks.process()) == {uid[u] for u in people}

        def signon(u):
            db.set_setting("perk_signon_bonus", "350")
            db.set_setting("perk_signon_since", "1")
            assert perks.on_delivery({"user_id": uid[u]})

        def crash(u):
            j = db.insert("jobs", user_id=uid[u], status="delivered", game="ats", source="manual", cargo="Steel", truck_wear_start=0, truck_wear_end=.1, started_at=1, finished_at=2)
            a = db.insert("accident_reports", user_id=uid[u], job_id=j, damage_pct=10, what="Hit a wall", happened_at=time.time(), created_at=time.time())
            return accidents._charge(db.one("SELECT * FROM accident_reports WHERE id=?", (a,)), boss)

        def away(u, days):
            """Days away from home, paid as if this payday were just now."""
            cut = bank.last_payday()
            db.ex("DELETE FROM perdiem_days")
            db.ex("DELETE FROM perdiem_weeks")
            for d in range(1, days + 1):
                perdiem.note(uid[u], "ats", "Nowhere", cut - d * 86400)
            db.insert("perdiem_weeks", user_id=uid[u], week=cut - 7 * 86400)
            homes, household.home_states = household.home_states, lambda *_a: {"Texas"}
            try:
                assert perdiem.process() == 50 * days
            finally:
                household.home_states = homes
            db.ex("UPDATE ledger SET created_at=? WHERE category='per diem' AND created_at=?", (time.time(), cut))

        def bought(name, price):
            """Buy a player's company (a copy of this one)."""
            path = os.path.join(folder, "theirs.db")
            with open(path, "wb") as fh:
                fh.write(buyout_merge.snapshot())
            buyout_merge.merge(path, price, name, boss)

        print("The company's save is linked")
        mech = db.insert("mechanics", name="Ann", wage=800, hired_at=now)
        db.set_setting("shop_wages_week", "")
        stays("repair shop wages", lambda: shop._pay(time.time()))
        stays("parts kits", lambda: shop.buy_parts(20, boss))
        stays("mechanic training", lambda: shop.train(mech, boss))
        stays("a tender's penalty", lambda: tenders._settle(db.one("SELECT * FROM tenders WHERE id=?", (tender(1, 700),)), now))
        stays("a tender's better rate", topup, sign=1)
        rid = db.insert("rivals", game="ats", name="Broke Bros", home="Reno", fleet=1, status="broke", created_at=now)
        stays("buying out a rival", lambda: rivals.buy(rid, boss))
        stays("a referral bonus", lambda: refer("new1", "mia"))
        stays("profit share", lambda: share("2026-01", ("mia", 300), ("max", 200)))
        stays("season bonuses", lambda: season("2026-Q1", ("mia", 400), ("max", 100)))
        stays("the holiday bonus", lambda: perks.holiday(120, "Winter party"))
        stays("the weekly safety bonus", lambda: safety("mia", "max"))
        stays("a sign-on bonus", lambda: signon("new1"))
        db.set_setting("per_diem", "50")
        db.set_setting("accident_charge_pct", "50")
        stays("per diem", lambda: away("mia", 3))
        stays("a driver's share of an accident repair", lambda: crash("mia"), sign=1)
        check(savemoney.earned_owed(link()) >= 3000 and "tender rate" in savemoney.EARNED, "the tender's extra pay is on its way into the game's bank")

        print("Max's My Bank shares the company's save")
        time.sleep(.05)
        savemoney.link_driver(uid["max"], "ats", saves.prof)
        time.sleep(.05)
        saves(900000)
        check(link().get("with") == uid["max"], "the two share it")
        his = lambda: savemoney.driver_total(uid["max"])  # noqa: E731
        had = his()
        stays("profit share", lambda: share("2026-02", ("mia", 300), ("max", 200)), whole=200)
        stays("season bonuses", lambda: season("2026-Q2", ("mia", 400), ("max", 100)), whole=100)
        stays("a referral bonus", lambda: refer("new2", "max"), whole=5000)
        assert uid["max"] in [d["id"] for d in growth.drivers()]
        stays("the holiday bonus", lambda: perks.holiday(120), whole=120)
        stays("a holiday bonus named like a profit share", lambda: perks.holiday(80, "Profit share party"), whole=80)
        stays("the weekly safety bonus", lambda: safety("mia", "max"), whole=150)
        stays("a sign-on bonus", lambda: signon("max"), whole=350)
        stays("per diem", lambda: away("max", 2), whole=100)
        stays("his share of an accident repair", lambda: crash("max"), sign=1, whole=-200)
        check(round(his() - had, 2) == 5900, "and he keeps what he got")
        bank.open_accounts()
        saves(900000)
        total, in_bank = economy.balance() + his(), economy.balance("driver", uid["max"])
        db.set_setting("perk_safety_bonus", "0")          # the week ahead isn't over
        bank.process(time.time() + 8 * 86400)
        db.ex("UPDATE ledger SET created_at=? WHERE category='payday'", (time.time(),))
        saves(900000)
        check(round(economy.balance() + his() - total, 2) == 0 and economy.balance("driver", uid["max"]) >= in_bank + 5800, "payday changes nothing for the two together")

        print("Companies sold between players")
        stays("selling the company", lambda: buyout._seller_progress({"id": "x", "status": "done", "price": 250000, "buyer_name": "Crimson"}), sign=1)
        db.set_setting("buyout_state", "")
        stays("buying a player's company", lambda: bought("Blue Ridge", 180000))
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("\n" + (f"{len(FAILS)} FAILED: {FAILS}" if FAILS else "ALL PASSED"))
    return bool(FAILS)


if __name__ == "__main__":
    sys.exit(main())
