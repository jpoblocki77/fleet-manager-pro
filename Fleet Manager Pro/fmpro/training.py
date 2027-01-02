"""Safety and training courses: the company pays for a course, the driver holds the certificate until it runs out.

  * Defensive driving: that driver's HOS and roadside-inspection fines are 25% lower, and the company's truck insurance
    is up to 15% cheaper (by the share of its drivers who hold it).
  * Eco-driving: 5% less fuel for that driver (paid back as "fuel savings" at each fill-up, see upgrades.py).
  * Hazmat endorsement / Oversize & heavy haul: load brokers offer special loads at about 1.5x the usual premium, which
    only a driver who holds the certificate can deliver.

A course is charged to the company account (category "training", kept on top of a linked save).
"""
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, growth
from .auth import login_required, user

bp = Blueprint("training", __name__)
log = logging.getLogger("fmpro.finance")
DAY = 86400
RENEW_DAYS = 30             # a certificate can be renewed this close to running out
FINE_CUT = 0.25
INSURANCE_CUT = 0.15
ECO_CUT = 0.05
SPECIAL = ("hazmat", "heavy")

# key: (name, price, days it lasts, what it does)
COURSES = {
    "defensive": ("Defensive driving", 1500.0, 365,
                  "HOS and roadside-inspection fines 25% lower for this driver; trained drivers make the truck insurance "
                  "up to 15% cheaper."),
    "eco": ("Eco-driving", 1000.0, 365, "5% less fuel for this driver."),
    "hazmat": ("Hazmat endorsement", 2500.0, 730,
               "Brokers offer hazmat loads at about 1.5x the premium; only a driver with it can deliver them."),
    "heavy": ("Oversize & heavy haul", 2000.0, 730,
              "Brokers offer oversize loads at about 1.5x the premium; only a driver with it can deliver them."),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS training (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, course TEXT NOT NULL, cost REAL NOT NULL,
    taken_at REAL NOT NULL, expires_at REAL NOT NULL, by_user INTEGER);
CREATE INDEX IF NOT EXISTS ix_training_user ON training(user_id, course, expires_at);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("growth_on", "1") != "0"


def price(course):
    return round(max(0.0, db.setting_f(f"course_price_{course}", COURSES[course][1])), 2)


def has(uid, course, now=None):
    if not uid or not on():
        return False
    now = now or time.time()
    return bool(db.val("SELECT 1 FROM training WHERE user_id=? AND course=? AND expires_at>? LIMIT 1",
                       (uid, course, now)))


def expires(uid, course, now=None):
    now = now or time.time()
    return db.val("SELECT MAX(expires_at) FROM training WHERE user_id=? AND course=? AND expires_at>?",
                  (uid, course, now))


def taken(uid):
    """The member's courses for their driver records: each once, as it was last taken and valid until, newest first."""
    rows = db.q("SELECT * FROM training WHERE user_id=? ORDER BY expires_at DESC, id DESC", (uid,))
    last = {}
    for r in rows:
        if r["course"] in COURSES:
            last.setdefault(r["course"], dict(r, name=COURSES[r["course"]][0], perk=COURSES[r["course"]][3]))
    return sorted(last.values(), key=lambda r: -r["taken_at"])


def holders(course, now=None):
    now = now or time.time()
    return [r["user_id"] for r in db.q("SELECT DISTINCT t.user_id FROM training t JOIN users u ON u.id=t.user_id WHERE "
                                       "t.course=? AND t.expires_at>? AND u.status='active'", (course, now))]


def share(course, now=None):
    """The share (0..1) of the company's active drivers who hold the certificate."""
    n = len(growth.drivers())
    return min(1.0, len(holders(course, now)) / n) if n else 0.0


def fine_factor(uid, now=None):
    """What a driver's HOS or inspection fine is multiplied by."""
    return 1.0 - FINE_CUT if has(uid, "defensive", now) else 1.0


def insurance_factor(now=None):
    return round(1.0 - INSURANCE_CUT * share("defensive", now), 4) if on() else 1.0


def enroll(uid, course, by=None, now=None):
    """Put a driver through a course. Returns (ok, message)."""
    now = now or time.time()
    if course not in COURSES:
        return False, "Pick a course."
    who = db.one("SELECT id, display_name FROM users WHERE id=? AND status='active'", (uid,))
    if not who:
        return False, "Pick a driver."
    name, _p, days, _d = COURSES[course]
    left = expires(uid, course, now)
    if left and left - now > RENEW_DAYS * DAY:
        return False, f"{who['display_name']} already holds {name} (renewable in the last {RENEW_DAYS} days)."
    cost = price(course)
    cur = growth.cur()
    if cost and growth.company_cash() < cost:
        return False, f"The company account doesn't have {cur}{cost:,.0f} for the course."
    start = max(now, left or now)
    rid = db.insert("training", user_id=uid, course=course, cost=cost, taken_at=now, expires_at=start + days * DAY, by_user=by)
    from . import linked
    linked.share_record(uid, "training", rid)            # the certificate is the driver's: good in their other companies too
    growth.post("training", -cost, f"{name} course: {who['display_name']}", now)
    db.notify(uid, f"The company put you through {name}. The certificate is good for {days // 365} "
                   f"year{'s' if days >= 730 else ''}.", "/training", "success")
    log.info("training: %s took %s (%.2f)", uid, course, cost)
    return True, f"{who['display_name']} took {name} for {cur}{cost:,.0f}."


def spent(now=None, days=365):
    now = now or time.time()
    return round(db.val("SELECT SUM(cost) FROM training WHERE taken_at>?", (now - days * DAY,), 0.0) or 0.0, 2)


def fines_saved(now=None, days=365):
    """What defensive driving took off fines (recorded when each fine was charged)."""
    now = now or time.time()
    return round(db.val("SELECT SUM(amount) FROM upgrade_savings WHERE source='defensive' AND created_at>?",
                        (now - days * DAY,), 0.0) or 0.0, 2)


def cut_fine(uid, fine, now=None):
    """A fine after the driver's defensive-driving discount; the saving is recorded for the Training page."""
    f = fine_factor(uid, now)
    if f >= 1.0 or not fine:
        return fine
    new = round(fine * f, 2)
    from . import upgrades
    upgrades.record_saving("defensive", fine - new, now=now, user_id=uid)
    return new


# ------------------------------------------------------------------------------------------- page
@bp.route("/training")
@login_required
def page():
    now = time.time()
    people = []
    for d in growth.drivers():
        certs = {c: expires(d["id"], c, now) for c in COURSES}
        people.append(dict(d, certs=certs))
    hist = db.q("SELECT t.*, u.display_name FROM training t LEFT JOIN users u ON u.id=t.user_id ORDER BY t.taken_at DESC "
                "LIMIT 30")
    return render_template("training.html", courses=COURSES, prices={c: price(c) for c in COURSES}, people=people,
                           hist=hist, now=now, renew=RENEW_DAYS * DAY, on=on(), spent=spent(now),
                           saved=fines_saved(now), ins=round((1 - insurance_factor(now)) * 100, 1))


@bp.route("/training/enroll", methods=["POST"])
@login_required(role="admin")
def enroll_view():
    try:
        uid = int(request.form.get("user_id") or 0)
    except ValueError:
        uid = 0
    ok, msg = enroll(uid, request.form.get("course"), by=user()["id"])
    if ok:
        db.audit(user()["id"], "training", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("training.page"))
