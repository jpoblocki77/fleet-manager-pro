"""Overtime pay: driving hours past a weekly limit are paid at a higher rate.

Settings: overtime_hours (the weekly limit, 0 = no overtime) and overtime_pct (how much more an hour past it pays,
default 50%). The pay week is the one the bank pays out on (from the last payday). When a load takes the driver past
the limit, the part of its pay earned past it gets the extra on top, as its own line on the pay stub ("Overtime for
..."), booked as "overtime" on the company. Owner-operators keep a share of each load instead, so they get none.
"""
from . import db


def limit_h():
    return max(0.0, db.setting_f("overtime_hours", 0))


def pct():
    return max(0.0, db.setting_f("overtime_pct", 50))


def hours_before(uid, job_id, now=None):
    """Hours driven this pay week on the driver's other delivered loads."""
    from . import bank
    since = bank.last_payday(now)
    s = db.val("SELECT SUM(driving_s) FROM jobs WHERE user_id=? AND id!=? AND status='delivered' "
               "AND COALESCE(finished_at, started_at)>=?", (uid, job_id, since), 0) or 0
    return s / 3600


def extra(job, driver_pay, now=None):
    """(overtime hours, extra pay) for this load: (0, 0) when it's within the limit or overtime is off."""
    lim, p = limit_h(), pct()
    job_h = (job.get("driving_s") or 0) / 3600
    if lim <= 0 or p <= 0 or job_h <= 0 or driver_pay <= 0:
        return 0.0, 0.0
    before = hours_before(job["user_id"], job["id"], now)
    over = min(job_h, max(0.0, before + job_h - lim))
    if over <= 0:
        return 0.0, 0.0
    return round(over, 2), round(driver_pay * over / job_h * p / 100, 2)
