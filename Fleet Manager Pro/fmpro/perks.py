"""Driver perks and bonuses, paid by the company into the driver's pay (bank.earn: it reaches My Bank on payday,
with income tax like the rest of the pay).

  * Safety bonus (weekly): every driver who delivered a load in the week and had no HOS violation, no roadside
    inspection fine and no fines on a load gets perk_safety_bonus. Checked in the payday chain for the week just ended.
  * Sign-on bonus: perk_signon_bonus, once, after a new driver's first delivered load. Only drivers who joined after
    the bonus was switched on get it.
  * Holiday bonus: an Admin pays every active driver the same amount at once.

The company's side is "driver bonus" on the ledger. A linked save doesn't hand it back (savemoney.STAFF).
"""
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, growth
from .auth import login_required, user

bp = Blueprint("perks", __name__)
log = logging.getLogger("fmpro.bank")
WEEK = 7 * 86400
MAX_BONUS = 100000.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS perk_paid (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, week REAL NOT NULL DEFAULT 0,
    amount REAL NOT NULL, note TEXT DEFAULT '', created_at REAL NOT NULL, UNIQUE(user_id, kind, week));
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("growth_on", "1") != "0"


def safety_amount():
    return round(max(0.0, min(MAX_BONUS, db.setting_f("perk_safety_bonus", 0.0))), 2)


def signon_amount():
    return round(max(0.0, min(MAX_BONUS, db.setting_f("perk_signon_bonus", 0.0))), 2)


def set_amounts(safety, signon, now=None):
    now = now or time.time()
    try:
        safety = round(max(0.0, min(MAX_BONUS, float(safety or 0))), 2)
        signon = round(max(0.0, min(MAX_BONUS, float(signon or 0))), 2)
    except ValueError:
        return False, "Enter the amounts as numbers."
    if signon and not signon_amount():
        db.set_setting("perk_signon_since", str(now))          # only drivers who join from now on
    db.set_setting("perk_safety_bonus", str(safety))
    db.set_setting("perk_signon_bonus", str(signon))
    return True, "Bonuses saved."


def _pay(uid, kind, amount, text, week=0.0, now=None):
    """Pay a bonus once (per kind and week). Returns True when paid."""
    from . import bank
    now = now or time.time()
    try:
        db.insert("perk_paid", user_id=uid, kind=kind, week=week, amount=amount, note=text, created_at=now)
    except Exception:  # already paid
        return False
    name = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "")
    growth.post("driver bonus", -amount, f"{text}: {name}", now)
    bank.earn(uid, amount, text)
    db.notify(uid, f"{text}: {growth.cur()}{amount:,.2f}, paid with your next payday.", "/bank", "success")
    return True


def clean_week(uid, a, b):
    """Did the driver deliver a load between a and b with no violation, inspection fine or load fine?"""
    if not db.val("SELECT 1 FROM jobs WHERE user_id=? AND status='delivered' AND COALESCE(finished_at, started_at)>? "
                  "AND COALESCE(finished_at, started_at)<=? LIMIT 1", (uid, a, b)):
        return False
    if db.val("SELECT 1 FROM hos_violations WHERE user_id=? AND created_at>? AND created_at<=? LIMIT 1", (uid, a, b)):
        return False
    if db.val("SELECT 1 FROM inspections WHERE user_id=? AND fine>0 AND created_at>? AND created_at<=? LIMIT 1", (uid, a, b)):
        return False
    return not db.val("SELECT 1 FROM jobs WHERE user_id=? AND COALESCE(fines,0)>0 AND COALESCE(finished_at, started_at)>? "
                      "AND COALESCE(finished_at, started_at)<=? LIMIT 1", (uid, a, b))


def process(now=None):
    """The safety bonus for each week that ended since the last run (from the payday chain). Returns the drivers paid."""
    now = now or time.time()
    weeks = growth.weeks_due("perk_safety_week", now)
    amount = safety_amount()
    if not on() or not amount:
        return []
    paid = []
    for week in weeks:
        when = time.strftime("%b %d", time.localtime(week))
        for d in growth.drivers():
            if clean_week(d["id"], week - WEEK, week) and _pay(d["id"], "safety", amount,
                                                               f"Safety bonus, week to {when}", week, now):
                paid.append(d["id"])
    if paid:
        log.info("safety bonus paid to %s drivers", len(paid))
    return paid


def on_delivery(job, now=None):
    """After a delivered load: a new driver's sign-on bonus, once."""
    uid = job.get("user_id")
    amount = signon_amount()
    if not on() or not uid or not amount:
        return False
    since = db.setting_f("perk_signon_since", 0.0)
    joined = db.val("SELECT created_at FROM users WHERE id=?", (uid,), 0) or 0
    if not since or joined < since:
        return False
    return _pay(uid, "signon", amount, "Sign-on bonus", 0.0, now)


def holiday(amount, note="", now=None):
    now = now or time.time()
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "Enter the bonus for each driver."
    if not 1 <= amount <= MAX_BONUS:
        return False, "Enter the bonus for each driver."
    people = growth.drivers()
    total = amount * len(people)
    cur = growth.cur()
    if not people:
        return False, "There are no active drivers."
    if growth.company_cash() < total:
        return False, f"The company account doesn't have {cur}{total:,.0f} for it."
    text = (note or "").strip()[:60] or "Holiday bonus"
    n = sum(1 for d in people if _pay(d["id"], "holiday", amount, text, now, now))
    return True, f"{text}: {cur}{amount:,.0f} to {n} driver{'s' if n != 1 else ''} ({cur}{amount * n:,.0f})."


# ------------------------------------------------------------------------------------------- page
@bp.route("/perks")
@login_required
def page():
    now = time.time()
    hist = db.q("SELECT p.*, u.display_name FROM perk_paid p LEFT JOIN users u ON u.id=p.user_id ORDER BY p.created_at "
                "DESC LIMIT 40")
    year = db.q("SELECT kind, COUNT(*) n, SUM(amount) total FROM perk_paid WHERE created_at>? GROUP BY kind",
                (now - 365 * 86400,))
    return render_template("perks.html", safety=safety_amount(), signon=signon_amount(), hist=hist,
                           year={r["kind"]: r for r in year}, on=on(), drivers=len(growth.drivers()), now=now)


@bp.route("/perks/settings", methods=["POST"])
@login_required(role="admin")
def settings_view():
    ok, msg = set_amounts(request.form.get("safety"), request.form.get("signon"))
    if ok:
        db.audit(user()["id"], "driver bonuses", f"safety {request.form.get('safety')}, sign-on {request.form.get('signon')}")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("perks.page"))


@bp.route("/perks/holiday", methods=["POST"])
@login_required(role="admin")
def holiday_view():
    ok, msg = holiday(request.form.get("amount"), request.form.get("note"))
    if ok:
        db.audit(user()["id"], "holiday bonus", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("perks.page"))
