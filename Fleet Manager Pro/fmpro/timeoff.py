"""Driver time off: dated stretches (company-local days, YYYY-MM-DD) when a member is away.
Dispatch won't give them loads while they're off. The manual "On leave" status is separate and untouched."""
import datetime as _dt
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS time_off (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, start_day TEXT NOT NULL, end_day TEXT NOT NULL,
    note TEXT DEFAULT '', created_by INTEGER, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS time_off_user ON time_off(user_id, end_day);
"""
MAX_DAYS = 60


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def today():
    return time.strftime("%Y-%m-%d")


def _day(s):
    try:
        return _dt.date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def nice(day):
    d = _day(day)
    return f"{d:%a %d %b}" if d else day


def add(uid, start, end, note, by):
    """Returns (ok, message)."""
    a, b = _day(start), _day(end or start)
    if not a or not b:
        return False, "Pick a start and an end date."
    if b < a:
        return False, "The end date can't be before the start date."
    if (b - a).days + 1 > MAX_DAYS:
        return False, f"A stretch of time off can be at most {MAX_DAYS} days."
    if b < _dt.date.today():
        return False, "That time off is already over."
    if db.val("SELECT 1 FROM time_off WHERE user_id=? AND start_day<=? AND end_day>=?", (uid, b.isoformat(), a.isoformat())):
        return False, "That overlaps time off that's already booked."
    note = (note or "").strip()[:200]
    db.insert("time_off", user_id=uid, start_day=a.isoformat(), end_day=b.isoformat(), note=note,
              created_by=by, created_at=time.time())
    name = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "")
    db.audit(by, "time off", f"{name} (#{uid}) off {a.isoformat()} to {b.isoformat()}")
    return True, f"Time off booked: {nice(a.isoformat())} to {nice(b.isoformat())}."


def remove(toid, by, admin=False):
    r = db.one("SELECT * FROM time_off WHERE id=?", (toid,))
    if not r or (r["user_id"] != by and not admin):
        return False, "Not found."
    if r["link_from"]:                                       # another company's (linkup.py): it stays booked there
        from . import linkup
        linkup.dropped(r["link_uuid"])
    db.ex("DELETE FROM time_off WHERE id=?", (toid,))
    db.audit(by, "time off removed", f"#{r['user_id']} {r['start_day']} to {r['end_day']}")
    from . import vacations
    back = vacations.time_off_removed(toid, by)              # it was a trip that hasn't started: paid back
    if back is not None:
        return True, f"Time off removed and the vacation cancelled. {db.setting('currency', '$')}{back:,.2f} was paid back."
    if r["link_from"]:
        return True, f"Time off removed here. It's still booked in {r['link_from']}."
    return True, "Time off removed."


def off_on(uid, day=None):
    """The time-off row covering that day (default today), or None."""
    day = day or today()
    return db.one("SELECT * FROM time_off WHERE user_id=? AND start_day<=? AND end_day>=? ORDER BY end_day DESC LIMIT 1",
                  (uid, day, day))


def is_off(uid, day=None):
    return off_on(uid, day) is not None


def refusal(uid):
    """'X is on time off until <date>' when off today, else None."""
    r = off_on(uid)
    if not r:
        return None
    name = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "This member")
    return f"{name} is on time off until {nice(r['end_day'])}."


def upcoming(uid):
    return db.q("SELECT * FROM time_off WHERE user_id=? AND end_day>=? ORDER BY start_day", (uid, today()))


def off_ids(day=None):
    day = day or today()
    return {r["user_id"] for r in db.q("SELECT user_id FROM time_off WHERE start_day<=? AND end_day>=?", (day, day))}


def week():
    """Members off today or in the next 7 days, for the dashboard."""
    t = today()
    until = (_dt.date.today() + _dt.timedelta(days=7)).isoformat()
    rows = db.q("""SELECT o.*, u.display_name FROM time_off o JOIN users u ON u.id=o.user_id
                   WHERE u.status!='removed' AND o.end_day>=? AND o.start_day<=? ORDER BY o.start_day, u.display_name""",
                (t, until))
    for r in rows:
        r["now"] = r["start_day"] <= t
        r["from_nice"], r["to_nice"] = nice(r["start_day"]), nice(r["end_day"])
    return rows
