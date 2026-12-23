"""Work anniversaries and career milestones: N years with the company, 100/250/500/1000 loads, distance in the
company's units, revenue earned. Each one is celebrated once (a notice, and a Discord post under the achievement
setting). On the first run everything already passed is marked quietly, so an upgrade doesn't flood anyone."""
import datetime as _dt
import logging
import time

from . import db, units

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_milestones (
    user_id INTEGER NOT NULL, code TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (user_id, code));
"""
LOADS = (100, 250, 500, 1000)
DIST = (10_000, 50_000, 100_000, 250_000)          # in the company's units (mi or km)
REVENUE = (1_000_000, 5_000_000)
MI = units.KM_PER_MI


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()
    if db.setting("milestones_backfilled") != "1":
        for u in db.q("SELECT id FROM users WHERE status!='removed'"):
            check(u["id"], quiet=True)
            anniversaries(quiet=True, only=u["id"])
        db.set_setting("milestones_backfilled", "1")


def _imperial():
    return db.setting("units", "imperial") == "imperial"


def _unit():
    return "mi" if _imperial() else "km"


def _totals(uid):
    r = db.one("""SELECT COUNT(*) loads, COALESCE(SUM(driven_km),0) km, COALESCE(SUM(revenue),0) revenue
                  FROM jobs WHERE user_id=? AND status='delivered'""", (uid,))
    return r["loads"], r["km"] / MI if _imperial() else r["km"], r["revenue"]


def _mark(uid, code, now=None):
    """True when this milestone is new for that member (and now recorded)."""
    cur = db.conn().execute("INSERT OR IGNORE INTO user_milestones(user_id, code, at) VALUES (?,?,?)",
                            (uid, code, now or time.time()))
    db.conn().commit()
    return cur.rowcount == 1


def _money(v):
    cur = db.setting("currency", "$") or "$"
    return f"{cur}{v / 1e6:g}M"


def due(uid):
    """[(code, text)] for every milestone this member has reached."""
    loads, dist, rev = _totals(uid)
    out = [(f"loads_{n}", f"{n:,} loads") for n in LOADS if loads >= n]
    out += [(f"dist_{n}_{_unit()}", f"{n:,} {_unit()}") for n in DIST if dist >= n]
    out += [(f"rev_{n}", f"{_money(n)} in revenue") for n in REVENUE if rev >= n]
    return out


def check(uid, quiet=False, now=None):
    """After a delivery: celebrate milestones reached for the first time. Returns the texts."""
    u = db.one("SELECT id, display_name, status FROM users WHERE id=?", (uid,))
    if not u or u["status"] == "removed":
        return []
    new = [text for code, text in due(uid) if _mark(uid, code, now)]
    if new and not quiet:
        for text in new:
            db.notify(uid, f"🎉 Milestone: you just passed {text}!", f"/drivers/{uid}", "success")
        from . import economy
        economy.webhook("achievement", f"🎉 **{u['display_name']}** just passed {' and '.join(new)}!")
    return new


def _years(created, today):
    d = _dt.date.fromtimestamp(created)
    n = today.year - d.year
    same_day = (today.month, today.day) == (d.month, d.day) or (
        d.month == 2 and d.day == 29 and today.month == 3 and today.day == 1 and not _leap(today.year))
    return n if n >= 1 and same_day else 0


def _leap(y):
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


def anniversaries(quiet=False, only=None, today=None):
    """Once a day: members whose hire date is today N years ago. Returns [(uid, years)] celebrated."""
    today = today or _dt.date.today()
    rows = db.q("SELECT id, display_name, created_at FROM users WHERE status!='removed'" + (" AND id=?" if only else ""),  # nosec B608  # fixed fragment, ? placeholder
                (only,) if only else ())
    company = db.setting("company_name") or "the company"
    done = []
    for u in rows:
        if quiet:                                            # mark every past anniversary
            first = _dt.date.fromtimestamp(u["created_at"] or time.time())
            for n in range(1, today.year - first.year + 1):
                try:
                    passed = first.replace(year=first.year + n) <= today
                except ValueError:                           # 29 Feb
                    passed = _dt.date(first.year + n, 3, 1) <= today
                if passed:
                    _mark(u["id"], f"anniv_{n}")
            continue
        n = _years(u["created_at"] or time.time(), today)
        if not n or not _mark(u["id"], f"anniv_{n}"):
            continue
        done.append((u["id"], n))
        yrs = f"{n} year{'' if n == 1 else 's'}"
        db.notify(u["id"], f"🎉 {yrs} with {company} today! Thanks for driving with us.", f"/drivers/{u['id']}", "success")
        for m in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed' AND id!=?", (u["id"],)):
            db.notify(m["id"], f"🎉 {u['display_name']} has been with {company} for {yrs} today.", f"/drivers/{u['id']}", "info")
        from . import economy
        economy.webhook("achievement", f"🎉 **{u['display_name']}** has been with {company} for {yrs} today!")
    return done


def daily(today=None):
    """From the background loop: anniversaries, once per local day."""
    today = today or _dt.date.today()
    if db.setting("milestones_day") == today.isoformat():
        return []
    db.set_setting("milestones_day", today.isoformat())
    try:
        return anniversaries(today=today)
    except Exception:  # noqa: BLE001  # a greeting must never stop the background loop
        logging.getLogger(__name__).exception("anniversary check failed")
        return []


def celebrations(today=None):
    """For the dashboard: anniversaries in the next 7 days and milestones reached in the last 7."""
    today = today or _dt.date.today()
    out = []
    for u in db.q("SELECT id, display_name, created_at FROM users WHERE status!='removed' AND created_at IS NOT NULL"):
        for ahead in range(0, 8):
            day = today + _dt.timedelta(days=ahead)
            n = _years(u["created_at"], day)
            if n:
                out.append({"user_id": u["id"], "name": u["display_name"], "icon": "🎂",
                            "text": f"{n} year{'' if n == 1 else 's'} with the company",
                            "when": "today" if ahead == 0 else "tomorrow" if ahead == 1 else f"{day:%a %d %b}", "sort": ahead})
                break
    since = time.time() - 7 * 86400
    for r in db.q("""SELECT m.user_id, m.code, m.at, u.display_name FROM user_milestones m JOIN users u ON u.id=m.user_id
                     WHERE m.at>=? AND m.code NOT LIKE 'anniv_%' AND u.status!='removed' ORDER BY m.at DESC LIMIT 10""", (since,)):
        out.append({"user_id": r["user_id"], "name": r["display_name"], "icon": "🏁", "text": "passed " + _code_text(r["code"]),
                    "when": time.strftime("%a %d %b", time.localtime(r["at"])), "sort": -1})
    return sorted(out, key=lambda c: c["sort"])[:10]


def _code_text(code):
    kind, _, rest = code.partition("_")
    if kind == "loads":
        return f"{int(rest):,} loads"
    if kind == "dist":
        n, _, unit = rest.partition("_")
        return f"{int(n):,} {unit}"
    if kind == "rev":
        return f"{_money(int(rest))} in revenue"
    return code
