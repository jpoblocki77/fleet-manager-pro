"""Vacations: a member pays for a trip from My Bank. It books their time off, and they bring home a souvenir. Off until
the Owner turns it on (Settings, Economy).

* The trip is ordinary time off (timeoff.py) with a note, so dispatch, the calendar and paid days off (pto.py) treat it
  like any other. Prices follow "Household costs x".
* Cancelled before its first day, all the money comes back, also when the time off is removed on the driver's page
  (timeoff.remove calls time_off_removed). Once it has started nothing comes back.
* The souvenir is theirs the day after the trip ends. It's on this page and on their driver page.

Turning it off stops new bookings; trips already booked carry on and can still be cancelled. The money is on the ledger
as "vacation"; a driver's linked save game keeps it (savemoney.DRIVER_KEPT).
"""
import datetime as _dt
import logging
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy, timeoff
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("vacations", __name__)

# key, name, days, price before "Household costs x", souvenir
TRIPS = [("camping", "Camping by a lake", 2, 280, "A carved wooden bear"),
         ("park", "National park", 4, 850, "A snow globe with a tiny mountain"),
         ("beach", "Week at the beach", 7, 2300, "A jar of seashells"),
         ("cruise", "Caribbean cruise", 7, 3600, "A captain's hat"),
         ("europe", "Tour of Europe", 10, 6200, "A cuckoo clock")]
BY_KEY = {t[0]: t for t in TRIPS}
AHEAD = 180                             # days ahead a trip can start

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacations (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), trip TEXT NOT NULL, price REAL NOT NULL,
    start_day TEXT NOT NULL, end_day TEXT NOT NULL, time_off_id INTEGER, status TEXT NOT NULL DEFAULT 'booked',
    created_at REAL NOT NULL, closed_at REAL);
CREATE INDEX IF NOT EXISTS ix_vacations ON vacations(user_id, status);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("vacations_on", "0") == "1"


def _cur(v):
    return f"{db.setting('currency', '$')}{v:,.2f}"


def price(trip, uid=None):
    from . import household, nightschool
    return round(BY_KEY[trip][3] * household.scale() * nightschool.less(uid, "travel", nightschool.TRIP_OFF), 2)


def _dress(r):
    t = BY_KEY.get(r["trip"])
    return dict(r, name=t[1] if t else r["trip"], souvenir=t[4] if t else "", from_nice=timeoff.nice(r["start_day"]),
                to_nice=timeoff.nice(r["end_day"]), started=r["start_day"] <= timeoff.today())


def booked(uid):
    """Trips booked or under way, the next one first."""
    return [_dress(r) for r in db.q("SELECT * FROM vacations WHERE user_id=? AND status='booked' AND end_day>=? ORDER BY start_day",
                                    (uid, timeoff.today()))]


def souvenirs(uid):
    """What they brought home, newest first."""
    return [_dress(r) for r in db.q("SELECT * FROM vacations WHERE user_id=? AND status!='cancelled' AND end_day<? "
                                    "ORDER BY end_day DESC LIMIT 60", (uid, timeoff.today()))]


def book(uid, trip, start, use_pto=False):
    """Pay for a trip and book the time off. Returns (ok, message)."""
    from . import creditcard, pto, savings
    if not enabled():
        return False, "Vacations are turned off in this company."
    try:
        a = _dt.date.fromisoformat((start or "").strip())
    except ValueError:
        a = None
    if trip not in BY_KEY or not a:
        return False, "Pick a trip and the day it starts."
    today = _dt.date.today()
    if a <= today:
        return False, "The first day has to be tomorrow or later."
    if (a - today).days > AHEAD:
        return False, f"A trip can start at most {AHEAD} days from now."
    _, name, days, _, _ = BY_KEY[trip]
    b = a + _dt.timedelta(days=days - 1)
    with bank.lock:
        cost = price(trip, uid)
        have = round(bank.balance(uid) + max(0.0, savings.balance(uid)), 2)
        on_card = creditcard.can(uid, cost, "vacation")
        if have + 0.001 < cost and not on_card:
            return False, f"Not enough money: it takes {_cur(cost)} and your bank account and savings are {_cur(cost - have)} short."
        ok, msg = timeoff.add(uid, a.isoformat(), b.isoformat(), f"Vacation: {name}", uid)
        if not ok:
            return False, msg
        toid = db.val("SELECT id FROM time_off WHERE user_id=? AND start_day=? ORDER BY id DESC LIMIT 1", (uid, a.isoformat()))
        if cost and not on_card and not savings.cover(uid, cost, "vacation"):
            timeoff.remove(toid, uid)
            return False, "Your savings couldn't be moved to pay for it. Nothing was booked."
        vid = db.insert("vacations", user_id=uid, trip=trip, price=cost, start_day=a.isoformat(), end_day=b.isoformat(),
                        time_off_id=toid, created_at=time.time())
        if cost:
            if on_card:
                creditcard.charge(uid, cost, "vacation", f"Vacation: {name}", f"vacation:{vid}")
            economy.post("vacation", -cost, f"Vacation #{vid}: {name}", account="driver", user_id=uid)
        db.audit(uid, "vacation", f"#{vid} booked: {trip}, {a.isoformat()} to {b.isoformat()}, {cost:.2f}")
        paid = pto.reserve(uid, toid) if use_pto else 0
    log.info("member #%s booked a vacation: %s from %s", uid, trip, a)
    return True, (f"Booked: {name}, {timeoff.nice(a.isoformat())} to {timeoff.nice(b.isoformat())}, for {_cur(cost)}. Your time off is in."
                  + (f" {paid} paid day{'s' if paid != 1 else ''} used." if paid else ""))


def _refund(r):
    """Cancel a trip that hasn't started: the money goes back. Returns what came back, or None if it's too late."""
    with bank.lock:
        if r["start_day"] <= timeoff.today() or not db.val("SELECT 1 FROM vacations WHERE id=? AND status='booked'", (r["id"],)):
            return None
        db.ex("UPDATE vacations SET status='cancelled', closed_at=? WHERE id=?", (time.time(), r["id"]))
        if r["price"]:
            economy.post("vacation", r["price"], f"Vacation #{r['id']} cancelled: refund", account="driver", user_id=r["user_id"])
            from . import creditcard
            creditcard.refund(r["user_id"], f"vacation:{r['id']}", r["price"])     # paid by card: back on the card
        db.audit(r["user_id"], "vacation", f"#{r['id']} cancelled: {r['price']:.2f} back")
    return r["price"]


def time_off_removed(toid, by):
    """A stretch of time off was removed: if it was a trip that hasn't started, it's cancelled. Returns what came back."""
    r = db.one("SELECT * FROM vacations WHERE time_off_id=? AND status='booked'", (toid,))
    back = _refund(r) if r else None
    if back is not None and by != r["user_id"]:
        db.notify(r["user_id"], f"Your vacation from {timeoff.nice(r['start_day'])} was cancelled. {_cur(back)} is back in your bank account.",
                  "/vacations", "warning")
    return back


def cancel(uid, vid):
    """Returns (ok, message)."""
    from . import pto
    with bank.lock:
        r = db.one("SELECT * FROM vacations WHERE id=? AND user_id=? AND status='booked'", (vid, uid))
        if not r:
            return False, "That trip isn't booked."
        if r["start_day"] <= timeoff.today():
            return False, "It has already started, so it can't be cancelled."
        if db.val("SELECT 1 FROM time_off WHERE id=? AND user_id=?", (r["time_off_id"], uid)):
            timeoff.remove(r["time_off_id"], uid)               # refunds it: time_off_removed
            pto.release(r["time_off_id"])
        else:
            _refund(r)
    return True, f"Cancelled. {_cur(r['price'])} is back where you paid it from, and the time off is removed."


def process(now=None):
    """Trips that have ended: say what they brought home, once."""
    day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    for r in db.q("SELECT v.* FROM vacations v JOIN users u ON u.id=v.user_id WHERE v.status='booked' AND v.end_day<? "
                  "AND u.status!='removed'", (day,)):
        db.ex("UPDATE vacations SET status='done', closed_at=? WHERE id=?", (time.time(), r["id"]))
        t = BY_KEY.get(r["trip"])
        if t:
            db.notify(r["user_id"], f"Welcome back from your vacation! You brought home a souvenir: {t[4][0].lower() + t[4][1:]}.",
                      "/vacations#va-shelf", "success")


# ------------------------------------------------------------------------------------------------------ pages
@bp.route("/vacations")
@login_required
def page():
    from . import bank_views, pto, savings
    bank.process()
    who = me = user()
    pick = request.args.get("driver", "")
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not bank_views.may_see(who):
            abort(403)
    uid, today = who["id"], _dt.date.today()
    return render_template(
        "vacations.html", who=who, mine=uid == me["id"], on=enabled(), trips=[(t[0], t[1], t[2], price(t[0], uid)) for t in TRIPS],
        booked=booked(uid), shelf=souvenirs(uid), balance=bank.balance(uid), saved=savings.balance(uid), pto_days=pto.balance(uid),
        first=(today + _dt.timedelta(days=1)).isoformat(), last=(today + _dt.timedelta(days=AHEAD)).isoformat())


@bp.route("/vacations/book", methods=["POST"])
@login_required
def book_view():
    ok, msg = book(user()["id"], request.form.get("trip", ""), request.form.get("start_day", ""), request.form.get("use_pto") == "1")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("vacations.page"))


@bp.route("/vacations/<int:vid>/cancel", methods=["POST"])
@login_required
def cancel_view(vid):
    ok, msg = cancel(user()["id"], vid)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("vacations.page"))
