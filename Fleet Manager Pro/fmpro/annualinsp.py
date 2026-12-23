"""Annual truck inspections: every truck needs an inspection (logged in Fleet as maintenance of kind "inspection")
every inspection_due_days (default 365; 0 = off), counted from its last inspection, or from when it joined the fleet.

Fleet and the truck's page flag a truck that's due within 30 days or overdue. At a roadside inspection an overdue
truck is a violation, fined inspection_overdue_fine (default 500) on top of anything else found.
The clock starts no earlier than when this rule arrived (setting annual_insp_since), so trucks that were already old
don't all turn overdue at once on the update.
"""
import time

from . import db

SOON_DAYS = 30


def init():
    if not db.setting("annual_insp_since", ""):
        db.set_setting("annual_insp_since", str(round(time.time())))


def interval_days():
    return max(0.0, db.setting_f("inspection_due_days", 365))


def last_done(truck_id):
    return db.val("SELECT MAX(created_at) FROM maintenance WHERE truck_id=? AND kind='inspection'", (truck_id,), None)


def status(t, now=None):
    """{'due': timestamp, 'days': days left (negative = overdue), 'state': 'ok'|'soon'|'overdue'} or None when the
    rule is off or the truck isn't one the company keeps (sold, returned, lent for a quick job)."""
    if not t:
        return None
    iv = interval_days()
    if iv <= 0 or t.get("status") in ("sold", "returned") or t.get("quick_job"):
        return None
    since = last_done(t["id"]) or max(t.get("created_at") or 0, db.setting_f("annual_insp_since", 0)) or time.time()
    due = since + iv * 86400
    days = (due - (now or time.time())) / 86400
    state = "overdue" if days < 0 else "soon" if days <= SOON_DAYS else "ok"
    return {"due": due, "days": int(days // 1) if days < 0 else int(days), "state": state}


def overdue(truck_id, now=None):
    if not truck_id:
        return False
    t = db.one("SELECT * FROM trucks WHERE id=?", (truck_id,))
    s = status(t, now)
    return bool(s and s["state"] == "overdue")


def fine():
    return max(0.0, db.setting_f("inspection_overdue_fine", 500))
