"""Terminal costs and a linked save game: the next save must not hand the money back (savemoney.COSTS).

    python tests/terminalsave_test.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import buildings, db, economy, reports, savemoney, terminals  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Game:
    """A made-up game profile. Call it with an amount: the game saves with that in the bank, and the company is matched to it."""

    def __init__(self, folder):
        self.prof = os.path.join(folder, "profile")
        self.sii = os.path.join(self.prof, "save", "autosave", "game.sii")
        os.makedirs(os.path.dirname(self.sii))
        self.t = 0

    def __call__(self, bank):
        self.t = max(self.t + 10, time.time())
        with open(self.sii, "w", encoding="utf-8", newline="") as f:
            f.write("\r\n".join(["SiiNunit", "{", "economy : _nameless.e1 {", " bank: _nameless.b1", " game_time: 5000", "}", "",
                                 "bank : _nameless.b1 {", f" money_account: {bank}", "}", "", "}", ""]))
        os.utime(self.sii, (self.t, self.t))
        assert savemoney.sync(savemoney.links()[0], force=True), savemoney._errors
        return round(economy.balance(), 2)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-terminalsave-")
    try:
        bt.setup(bt.open_company(folder), "Yard Freight", "YF")
        db.set_setting("fees_paid_auto", "0")
        db.set_setting("fees_received_auto", "0")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        game_saves = Game(folder)
        prof = game_saves.prof

        economy.post("capital", 500000, "test")
        for city in ("Denver", "Reno"):         # opened before the link
            assert terminals.open_terminal("ats", city, city, 5, None, boss)[0]
        den, reno = (db.val("SELECT id FROM terminals WHERE city=?", (n,)) for n in ("Denver", "Reno"))
        time.sleep(.05)
        savemoney.link_company("ats", prof)
        time.sleep(.05)
        check(game_saves(400000) == 400000, "linked: the company has what the game's bank has")

        T = lambda i: db.one("SELECT * FROM terminals WHERE id=?", (i,))  # noqa: E731
        left = 400000.0

        def costs(name, do):
            nonlocal left
            was = economy.balance()
            do()
            cost = round(was - economy.balance(), 2)
            assert cost > 0, name
            now = game_saves(400000)
            left -= cost
            check(now == round(left, 2), f"{name}: ${cost:,.0f} stays paid after the next save (${now:,.0f}, should be ${left:,.0f})")
            left = now                      # each kind is told on its own

        costs("opening a terminal", lambda: terminals.open_terminal("ats", "Tulsa", "Tulsa", 5, None, boss))
        def rent(tid):                      # its month is paid at opening: as if the next one is due
            db.ex("DELETE FROM terminal_rent WHERE terminal_id=?", (tid,))
            terminals._charge(T(tid), reports.month_key(), time.time())

        costs("a month's rent", lambda: rent(den))
        costs("a garage", lambda: terminals.add_garage(den, boss))
        tr = db.insert("trucks", brand="Volvo", model="VNL", plate="C1", game="ats", status="active", terminal_id=den, purchase_price=1, created_at=time.time())
        costs("moving a truck", lambda: economy.post("terminal transfer", -500, f"Moved {tr}"))
        db.set_setting("terminal_buildings_on", "1")
        costs("a building", lambda: buildings.build(den, "fuel", boss))
        check(game_saves(410000) == round(left + 10000, 2), "money made in the game still comes in, once")
        owed = savemoney.fees_owed(savemoney.links()[0])
        check(owed == round(410000 - economy.balance(), 2) and owed > 0, f"the Fees paid slot takes them out of the game's bank (${owed:,.0f})")

        print("An update doesn't bill old costs")
        before = economy.balance()
        db.ex("DELETE FROM settings WHERE key='save_costs_from'")
        time.sleep(.05)
        db.close_all()
        bt.open_company(folder)             # the first start of the new version
        start = db.setting_f("save_costs_from", 0)
        old = -(db.val("SELECT SUM(amount) FROM ledger WHERE category IN ('terminal fee','terminal rent','terminal garage','terminal transfer') AND created_at>?",
                       (savemoney.linked_at(savemoney.links()[0]),), 0) or 0)
        now = game_saves(410000)
        check(start > 0 and old > 0 and now == round(before + old, 2) and now <= 410000, "costs from before the update aren't taken a second time")
        bt.open_company(folder)
        check(db.setting_f("save_costs_from", 0) == start, "and the date stays the same at the next start")
        rent(reno)
        check(game_saves(410000) == round(now - terminals.rent_of(T(reno)), 2), "rent after the update stays paid")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("\n" + (f"{len(FAILS)} FAILED: {FAILS}" if FAILS else "ALL PASSED"))
    return bool(FAILS)


if __name__ == "__main__":
    sys.exit(main())
