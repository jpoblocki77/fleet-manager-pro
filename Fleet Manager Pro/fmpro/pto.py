"""Paid time off: drivers earn paid days by the hours they drive, and spend them on booked time off.

Settings: pto_hours (hours of driving that earn one paid day; 0 = off), pto_day_pay (what a paid day pays) and
pto_since (when earning began, set the first time the module runs so nobody gets back pay for older loads).
A driver's balance is the whole days earned since pto_since less the days already used. Booking time off with "Use paid
days" reserves as many whole days of that stretch as the balance allows (pto_used, one row per stretch). The days are
paid once the stretch has started, at the next bank run: as wages ("Paid time off", on the next pay stub) and as
"paid time off" on the company. Removing time off that hasn't been paid frees its days. Owner-operators get none.
"""
import datetime as _dt
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS pto_used (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, time_off_id INTEGER UNIQUE, days INTEGER NOT NULL,
    amount REAL, paid_at REAL, created_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()
    if not db.setting("pto_since", ""):
        db.set_setting("pto_since", str(round(time.time())))


def hours_per_day():
    return max(0.0, db.setting_f("pto_hours", 0))


def on():
    return hours_per_day() > 0


def day_pay():
    return round(max(0.0, db.setting_f("pto_day_pay", 200)), 2)


def eligible(uid):
    from . import owneroperator
    return not owneroperator.active(uid)


def hours(uid):
    since = db.setting_f("pto_since", 0)
    s = db.val("SELECT SUM(driving_s) FROM jobs WHERE user_id=? AND status='delivered' "
               "AND COALESCE(finished_at, started_at)>=?", (uid, since), 0) or 0
    return s / 3600


def earned(uid):
    h = hours_per_day()
    return int(hours(uid) // h) if h > 0 else 0


def used(uid):
    return int(db.val("SELECT SUM(days) FROM pto_used WHERE user_id=?", (uid,), 0) or 0)


def balance(uid):
    """Whole paid days the driver can still book (0 when paid time off is off or they're an owner-operator)."""
    if not on() or not eligible(uid):
        return 0
    return max(0, earned(uid) - used(uid))


def next_in(uid):
    """Hours of driving until the next paid day is earned."""
    h = hours_per_day()
    return round(h - hours(uid) % h, 1) if h > 0 else 0


def days_of(row):
    a, b = _dt.date.fromisoformat(row["start_day"]), _dt.date.fromisoformat(row["end_day"])
    return (b - a).days + 1


def reserve(uid, toid):
    """Put paid days on a booked stretch of time off. Returns the days reserved."""
    r = db.one("SELECT * FROM time_off WHERE id=? AND user_id=?", (toid, uid))
    if not r or db.val("SELECT 1 FROM pto_used WHERE time_off_id=?", (toid,)):
        return 0
    days = min(balance(uid), days_of(r))
    if days <= 0:
        return 0
    db.insert("pto_used", user_id=uid, time_off_id=toid, days=days, created_at=time.time())
    return days


def for_stretch(toid):
    return db.one("SELECT * FROM pto_used WHERE time_off_id=?", (toid,))


def release(toid):
    """Time off removed: unpaid days go back to the balance; paid ones stay used."""
    db.ex("DELETE FROM pto_used WHERE time_off_id=? AND paid_at IS NULL", (toid,))


def process(now=None):
    """Pay the reserved days of every stretch that has started. Returns the number of stretches paid."""
    from . import bank, economy
    day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    rows = db.q("""SELECT p.*, o.start_day, o.end_day FROM pto_used p JOIN time_off o ON o.id=p.time_off_id
                   WHERE p.paid_at IS NULL AND o.start_day<=?""", (day,))
    cur = db.setting("currency", "$")
    paid = 0
    for r in rows:
        amount = round(r["days"] * day_pay(), 2)
        db.ex("UPDATE pto_used SET paid_at=?, amount=? WHERE id=? AND paid_at IS NULL", (time.time(), amount, r["id"]))
        if amount > 0:
            what = f"{r['days']} paid day{'s' if r['days'] != 1 else ''} off from {r['start_day']}"
            bank.earn(r["user_id"], amount, f"Paid time off: {what}")
            economy.post("paid time off", -amount, f"Paid time off ({economy.user_name(r['user_id'])}): {what}")
            db.notify(r["user_id"], f"{what}: {cur}{amount:,.2f} goes on your next pay.", "/bank", "success")
        paid += 1
    return paid
