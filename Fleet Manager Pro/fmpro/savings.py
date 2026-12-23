"""A driver's savings account in My Bank.

Money moves freely between the bank account (checking) and savings. Savings earns a little interest, paid every
Friday after payday (Settings → Economy: savings_apr, a yearly rate). A driver can have a share of each payday moved to
savings by itself: it comes out after the week's bills, and never takes the bank account below zero. Keeping at least
savings_credit_min in savings at a payday nudges the credit score up. When there isn't enough in the bank account to
buy or put a down payment on an own truck, savings makes up the difference.

On the ledger savings is account 'savings'. A move is two lines (category "savings"): one out of one account, one into
the other, so the driver's total money doesn't change. The save game sync counts savings as the driver's money.
"""
import logging
import time

from . import db

log = logging.getLogger("fmpro.bank")
MAX_AUTO = 50.0          # % of a payday at most

SCHEMA = """
CREATE TABLE IF NOT EXISTS savings_prefs (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), auto_pct REAL NOT NULL DEFAULT 0, week REAL NOT NULL DEFAULT 0);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def balance(uid):
    from . import economy
    return economy.balance("savings", uid)


def apr():
    return max(0.0, min(20.0, db.setting_f("savings_apr", 2.0)))


def credit_min():
    return max(0.0, db.setting_f("savings_credit_min", 1000.0))


def auto_pct(uid):
    return db.val("SELECT auto_pct FROM savings_prefs WHERE user_id=?", (uid,), 0.0) or 0.0


def set_auto(uid, pct):
    from . import bank
    pct = round(max(0.0, min(MAX_AUTO, float(pct))), 1)
    db.ex("INSERT INTO savings_prefs(user_id, auto_pct, week) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
          "auto_pct=excluded.auto_pct", (uid, pct, bank.last_payday()))      # from the next payday on
    return pct


def _move(uid, amount, into_savings, text):
    from . import economy
    a, b = ("driver", "savings") if into_savings else ("savings", "driver")
    economy.post("savings", -amount, text, account=a, user_id=uid)
    economy.post("savings", amount, text, account=b, user_id=uid)


def deposit(uid, amount):
    """Bank account → savings. Returns (ok, message)."""
    from . import bank
    cur = db.setting("currency", "$")
    amount = round(float(amount or 0), 2)
    if amount < 0.01:
        return False, "Enter an amount to move."
    with bank.lock:
        have = bank.balance(uid)
        if amount > have + 0.001:
            return False, f"Your bank account has {cur}{max(0.0, have):,.2f}."
        _move(uid, amount, True, "Moved to savings")
    return True, f"{cur}{amount:,.2f} moved to savings."


def withdraw(uid, amount):
    """Savings → bank account. Returns (ok, message)."""
    from . import bank
    cur = db.setting("currency", "$")
    amount = round(float(amount or 0), 2)
    if amount < 0.01:
        return False, "Enter an amount to move."
    with bank.lock:
        have = balance(uid)
        if amount > have + 0.001:
            return False, f"Your savings hold {cur}{have:,.2f}."
        _move(uid, amount, False, "Moved from savings")
    return True, f"{cur}{amount:,.2f} moved to your bank account."


def cover(uid, need, why):
    """Make sure the bank account holds need, moving the shortfall from savings. Call with bank.lock held.
    Returns True when the bank account now holds enough."""
    from . import bank
    short = round(need - bank.balance(uid), 2)
    if short <= 0:
        return True
    if balance(uid) + 0.001 < short:
        return False
    _move(uid, short, False, f"From savings: {why}")
    return True


def week_info(uid, now=None):
    """{"balance", "apr", "auto_pct", "interest_week" (what this balance earns in a week), "credit_min"}."""
    b = balance(uid)
    return {"balance": b, "apr": apr(), "auto_pct": auto_pct(uid), "interest_week": round(max(0.0, b) * apr() / 100 / 52, 2),
            "credit_min": credit_min()}


def process(now=None):
    """Once a week, after payday and the bills: move each driver's automatic share of that payday to savings, pay
    interest on savings, and nudge the credit score of drivers keeping savings_credit_min. Paydays missed while the
    program was closed aren't made up here: the interest for one week is paid once."""
    from . import bank, drivercredit, economy
    now = now or time.time()
    cut = bank.last_payday(now)
    rate = apr()
    cur = db.setting("currency", "$")
    marked = []
    with bank.lock:
        db.ex("INSERT OR IGNORE INTO savings_prefs(user_id, auto_pct, week) SELECT DISTINCT user_id, 0, ? FROM ledger "
              "WHERE account='savings' AND user_id IS NOT NULL", (cut,))
        due = db.q("SELECT user_id, auto_pct, week FROM savings_prefs WHERE week<?", (cut,))
        for r in due:
            uid = r["user_id"]
            db.ex("UPDATE savings_prefs SET week=? WHERE user_id=?", (cut, uid))
            if r["auto_pct"] > 0:
                pay = db.val("SELECT SUM(amount) FROM ledger WHERE account='driver' AND user_id=? AND category='payday' "
                             "AND amount>0 AND created_at>? AND created_at<=?", (uid, r["week"], cut), 0.0) or 0.0
                tax = db.val("SELECT SUM(tax) FROM tax_paid WHERE user_id=? AND created_at>? AND created_at<=?",
                             (uid, r["week"], cut), 0.0) or 0.0
                share = round(min(max(0.0, pay - tax) * r["auto_pct"] / 100, max(0.0, bank.balance(uid))), 2)
                if share >= 0.01:
                    _move(uid, share, True, f"Automatic savings ({r['auto_pct']:g}% of payday)")
            b = balance(uid)
            interest = round(max(0.0, b) * rate / 100 / 52, 2)
            if interest >= 0.01:
                economy.post("savings interest", interest, f"Interest {rate:g}% a year", account="savings", user_id=uid)
            if b >= credit_min() > 0 or (credit_min() == 0 and b > 0):
                marked.append(uid)
    for uid in marked:
        drivercredit.mark(uid, "savings", f"{cur}{balance(uid):,.0f}", now=now)
    return len(due)
