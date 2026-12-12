"""The dashboard's Schedule calendar: this month (real dates, company-local) with who is off (time_off) and the days
load brokers have to pay their invoices by (invoices kind='broker', still open). Brokers' invoices are money, so only
the Owner and Managers see them, like the Invoices page."""
import calendar
import datetime as _dt
import time

from . import db, timeoff

DOW = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# month names written the short way, like "Sept. 25" (the short months are written out whole)
MON = ("Jan.", "Feb.", "March", "April", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec.")


def short_date(d):
    """A date as "Sept. 25"."""
    return f"{MON[d.month - 1]} {d.day}"


def _local_day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def schedule(day=None, money=False):
    """{title, today, weekday, weeks: [[{d, iso, today, other, off: [names], due: [{payer, amount, id}]}]], events}."""
    t = _dt.date.fromisoformat(day or timeoff.today())
    days = calendar.Calendar(0).monthdatescalendar(t.year, t.month)
    first, last = days[0][0].isoformat(), days[-1][-1].isoformat()
    off, due = {}, {}
    for r in db.q("""SELECT o.start_day, o.end_day, o.note, u.display_name FROM time_off o JOIN users u ON u.id=o.user_id
                     WHERE u.status!='removed' AND o.end_day>=? AND o.start_day<=? ORDER BY o.start_day, u.display_name""",
                  (first, last)):
        d = max(_dt.date.fromisoformat(r["start_day"]), days[0][0])
        end = min(_dt.date.fromisoformat(r["end_day"]), days[-1][-1])
        while d <= end:
            off.setdefault(d.isoformat(), []).append(r["display_name"])
            d += _dt.timedelta(days=1)
    if money:
        lo = time.mktime(days[0][0].timetuple())
        hi = time.mktime((days[-1][-1] + _dt.timedelta(days=1)).timetuple())
        for r in db.q("SELECT id, payer, amount, due_at FROM invoices WHERE kind='broker' AND status='open' "
                      "AND due_at>=? AND due_at<? ORDER BY due_at", (lo, hi)):
            due.setdefault(_local_day(r["due_at"]), []).append({"id": r["id"], "payer": r["payer"], "amount": r["amount"]})
    weeks = [[{"d": x.day, "date": short_date(x), "iso": x.isoformat(), "today": x == t, "other": x.month != t.month,
               "off": off.get(x.isoformat(), []), "due": due.get(x.isoformat(), [])} for x in w] for w in days]
    events = [c for w in weeks for c in w if not c["other"] and c["iso"] >= t.isoformat() and (c["off"] or c["due"])]
    return {"title": t.strftime("%B %Y"), "today": t.strftime("%A, ") + short_date(t), "weekday": t.weekday(),
            "weeks": weeks, "events": events, "money": money}
