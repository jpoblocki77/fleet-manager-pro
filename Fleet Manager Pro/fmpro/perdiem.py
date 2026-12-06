"""Per diem: a daily allowance for the days a driver spends away from home, paid by the company on payday, not taxed.

A day counts as away when the last place the driver was seen in it (household.note_where, while driving) is outside
the state or country of their home city (Household page). Drivers without a home city get none: the company doesn't
know where home is. Settings → Economy: per_diem, the amount per day (0 turns it off). Paid with payday every Friday
(category "per diem", company → the driver's bank account), at most 7 days a week; income tax only looks at pay.
"""
import datetime as dt
import logging
import time

from . import db

log = logging.getLogger("fmpro.bank")

SCHEMA = """
CREATE TABLE IF NOT EXISTS perdiem_days (
    user_id INTEGER NOT NULL, day TEXT NOT NULL, game TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY (user_id, day));
CREATE TABLE IF NOT EXISTS perdiem_weeks (user_id INTEGER PRIMARY KEY, week REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def rate():
    return max(0.0, min(10000.0, db.setting_f("per_diem", 0.0)))


def note(uid, game, state, now=None):
    """The driver is in state now: the last such note of a day is where the day ended."""
    now = now or time.time()
    day = dt.date.fromtimestamp(now).isoformat()
    db.ex("INSERT INTO perdiem_days(user_id, day, game, state, at) VALUES (?,?,?,?,?) ON CONFLICT(user_id, day) DO "
          "UPDATE SET game=excluded.game, state=excluded.state, at=excluded.at", (uid, day, game, state, now))


def away_days(uid, a, b):
    """The days in [a, b) (timestamps; whole days by date) the driver ended away from home: [(day, state)]."""
    from . import household
    da, db_ = dt.date.fromtimestamp(a).isoformat(), dt.date.fromtimestamp(b).isoformat()
    homes = {}
    out = []
    for r in db.q("SELECT day, game, state FROM perdiem_days WHERE user_id=? AND day>=? AND day<? ORDER BY day",
                  (uid, da, db_)):
        if r["game"] not in homes:
            homes[r["game"]] = household.home_states(uid, r["game"])
        if homes[r["game"]] and r["state"] not in homes[r["game"]]:
            out.append((r["day"], r["state"]))
    return out


def by_payday(uid):
    """{payday timestamp: per diem paid} for a driver."""
    return {r["created_at"]: r["amount"] for r in db.q(
        "SELECT created_at, SUM(amount) amount FROM ledger WHERE account='driver' AND category='per diem' AND user_id=? "
        "GROUP BY created_at", (uid,))}


def year_total(uid, year):
    a, b = dt.datetime(year, 1, 1).timestamp(), dt.datetime(year + 1, 1, 1).timestamp()
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account='driver' AND category='per diem' AND user_id=? "
                        "AND created_at>=? AND created_at<?", (uid, a, b), 0.0) or 0.0, 2)


def process(now=None):
    """On payday: pay each driver the per diem for the away days since the last payday they were paid for (the days
    before the payday's date; the payday's own day counts next week). Returns the total paid."""
    from . import bank
    now = now or time.time()
    cut = bank.last_payday(now)
    per = rate()
    cur = db.setting("currency", "$")
    total, paid = 0.0, []
    with bank.lock:
        db.ex("INSERT OR IGNORE INTO perdiem_weeks(user_id, week) SELECT DISTINCT user_id, ? FROM perdiem_days", (cut,))
        due = db.q("SELECT w.user_id, w.week FROM perdiem_weeks w JOIN users u ON u.id=w.user_id WHERE w.week<? AND "
                   "u.status='active'", (cut,))
        for r in due:
            uid = r["user_id"]
            db.ex("UPDATE perdiem_weeks SET week=? WHERE user_id=?", (cut, uid))
            if per <= 0:
                continue
            days = away_days(uid, r["week"], cut)
            weeks = max(1, round((cut - r["week"]) / (7 * 86400)))
            n = min(len(days), 7 * weeks)
            amount = round(n * per, 2)
            if amount < 0.01:
                continue
            text = f"Per diem: {n} day{'s' if n != 1 else ''} away from home at {cur}{per:,.2f}"
            c = db.conn()
            with c:
                for account, v in (("company", -amount), ("driver", amount)):
                    c.execute("INSERT INTO ledger(account, user_id, category, amount, description, created_at) "
                              "VALUES (?,?,?,?,?,?)", (account, uid, "per diem", v, text, cut))
            total += amount
            paid.append((uid, amount, n))
    for uid, amount, n in paid:
        db.notify(uid, f"Per diem: {cur}{amount:,.2f} for {n} day{'s' if n != 1 else ''} away from home.", "/bank", "success")
        log.info("per diem: driver #%s %.2f for %s days", uid, amount, n)
    return round(total, 2)
