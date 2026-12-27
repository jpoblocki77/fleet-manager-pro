"""A driver's own credit score, 300 to 850, starting at 670 (Good: a loan plan's own interest). Loan instalments paid while the bank account stays in the
black, paying a loan off and weeks that end in the black raise it; an instalment that takes the account below zero and
a week that ends below zero lower it. It sets a personal loan's interest and how much can be borrowed, and whether the
bank backs an owner-operator's truck. The company has its own credit score on the Finance page (economy.py); this one
is each driver's.
"""
import logging
import time

from . import bank, db

log = logging.getLogger("fmpro.bank")
START, LOW, HIGH = 670, 300, 850
# (from score, key, name, interest added to a loan plan's, the most a personal loan can be, may buy or lease a truck)
BANDS = [
    (800, "excellent", "Excellent", -2.0, 25_000, True),
    (740, "very_good", "Very good", -1.0, 25_000, True),
    (670, "good", "Good", 0.0, 15_000, True),
    (580, "fair", "Fair", 3.0, 8_000, True),
    (LOW, "poor", "Poor", 6.0, 2_000, False),
]
MARKS = {
    "paid": (3, "Loan instalment paid"),
    "paid_short": (-10, "Loan instalment took the account below zero"),
    "payoff": (10, "Loan paid off early"),
    "paid_off": (15, "Loan paid in full"),
    "below_zero": (-15, "Week ended below zero"),
    "black_week": (2, "Week ended in the black"),
    "oo_paid": (2, "Truck payment paid"),
    "oo_short": (-10, "Truck payment took the account below zero"),
    "savings": (2, "Kept money in savings"),
    "home_paid": (2, "Mortgage payment paid"),
    "home_short": (-10, "Mortgage payment took the account below zero"),
    "home_paid_off": (15, "Mortgage paid in full"),
    "card_paid": (4, "Credit card paid on time"),
    "card_missed": (-20, "Credit card payment missed"),
    "tax_missed": (-20, "Income tax not paid in time"),
}
MIN_APR = 0.9

SCHEMA = """
CREATE TABLE IF NOT EXISTS driver_credit (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), score INTEGER NOT NULL, week REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS driver_credit_marks (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), delta INTEGER NOT NULL, reason TEXT NOT NULL,
    score INTEGER NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_driver_credit_marks ON driver_credit_marks(user_id, created_at);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def score(uid):
    return int(db.val("SELECT score FROM driver_credit WHERE user_id=?", (uid,), START) or START)


def band(s):
    """{key, name, apr, limit, oo, from, to} for a score."""
    for i, (low, key, name, apr, limit, oo) in enumerate(BANDS):
        if s >= low:
            return {"key": key, "name": name, "apr": apr, "limit": limit, "oo": oo, "from": low,
                    "to": BANDS[i - 1][0] - 1 if i else HIGH}
    low, key, name, apr, limit, oo = BANDS[-1]
    return {"key": key, "name": name, "apr": apr, "limit": limit, "oo": oo, "from": low, "to": BANDS[-2][0] - 1}


def info(uid, marks=8):
    """The driver's score, its band, where it sits on the 300-850 scale (pct) and the latest changes."""
    s = score(uid)
    b = band(s)
    return dict(b, score=s, pct=round((s - LOW) / (HIGH - LOW) * 100, 1),
                marks=db.q("SELECT delta, reason, score, created_at FROM driver_credit_marks WHERE user_id=? "
                           "ORDER BY created_at DESC, id DESC LIMIT ?", (uid, marks)))


def apr(uid, base):
    """A loan's interest for this driver: the plan's, plus or minus their credit band's, less a money course they passed."""
    from . import nightschool
    return round(max(MIN_APR, base + band(score(uid))["apr"] - nightschool.apr_off(uid)), 2)


def limit(uid):
    return band(score(uid))["limit"]


def mark(uid, kind, note="", now=None):
    """Move the driver's score for something that happened (MARKS). Returns the new score."""
    from . import cdl
    if uid in cdl.SIMULATED:
        return score(uid)
    now = now or time.time()
    delta, reason = MARKS[kind]
    with bank.lock:
        old = score(uid)
        new = max(LOW, min(HIGH, old + delta))
        db.ex("INSERT INTO driver_credit(user_id, score, week, updated_at) VALUES (?,?,?,?) ON CONFLICT(user_id) "
              "DO UPDATE SET score=excluded.score, updated_at=excluded.updated_at", (uid, new, bank.last_payday(now), now))
        db.insert("driver_credit_marks", user_id=uid, delta=new - old, reason=reason + (f" ({note})" if note else ""),
                  score=new, created_at=now)
    if band(old)["key"] != band(new)["key"]:
        db.notify(uid, f"Your credit score is now {new}: {band(new)['name']}.", "/bank#credit",
                  "success" if new > old else "warning")
    return new


def process(now=None):
    """Once a week, after payday and the bills: a week that ended below zero lowers the score, one with pay that
    ended in the black raises it. A driver seen for the first time starts from the next week."""
    now = now or time.time()
    cut = bank.last_payday(now)
    with bank.lock:
        db.ex("INSERT OR IGNORE INTO driver_credit(user_id, score, week, updated_at) SELECT id, ?, ?, ? FROM users "
              "WHERE status='active' AND username!='former-drivers'", (START, cut, now))
        due = db.q("SELECT c.user_id, c.week FROM driver_credit c JOIN users u ON u.id=c.user_id WHERE c.week<? "
                   "AND u.status='active' AND u.username!='former-drivers'", (cut,))
        for r in due:
            db.ex("UPDATE driver_credit SET week=? WHERE user_id=?", (cut, r["user_id"]))
    for r in due:
        uid = r["user_id"]
        if bank.balance(uid) < 0:
            mark(uid, "below_zero", now=now)
        elif db.val("SELECT COUNT(*) FROM ledger WHERE account='driver' AND user_id=? AND category='payday' AND "
                    "created_at>?", (uid, r["week"]), 0):
            mark(uid, "black_week", now=now)
