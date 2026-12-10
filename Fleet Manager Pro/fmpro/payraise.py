"""Pay raises: a Manager changes a driver's pay rate by a percentage, with a reason, and the change is kept.

The new rate becomes the driver's own pay per km (users.pay_per_km, as on the profile's edit form). Each change is a row
in pay_raises, shown on the profile to the driver and to Managers, with what it costs the company a week at the
distance the driver has driven lately. A cut is allowed too (down to -50%), so the history tells the whole story.
"""
import time

from flask import Blueprint, abort, flash, redirect, request, url_for

from . import db
from .auth import can, login_required, role_level, user

bp = Blueprint("payraise", __name__)
WEEK = 7 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_raises (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, old_rate REAL NOT NULL, new_rate REAL NOT NULL,
    reason TEXT DEFAULT '', by_id INTEGER, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_pay_raises ON pay_raises(user_id, created_at);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def history(uid):
    """[{old_rate, new_rate, pct, reason, by_name, created_at}] newest first."""
    rows = db.q("SELECT r.*, u.display_name by_name FROM pay_raises r LEFT JOIN users u ON u.id=r.by_id "
                "WHERE r.user_id=? ORDER BY r.created_at DESC, r.id DESC LIMIT 50", (uid,))
    return [dict(r, pct=(r["new_rate"] / r["old_rate"] - 1) * 100 if r["old_rate"] else None) for r in rows]


def weekly_km(uid, now=None):
    """Average km a week over the last 4 weeks of delivered loads."""
    now = now or time.time()
    km = db.val("SELECT SUM(COALESCE(NULLIF(driven_km,0), planned_km)) FROM jobs WHERE user_id=? AND status='delivered' "
                "AND COALESCE(finished_at, started_at)>=?", (uid, now - 4 * WEEK), 0) or 0
    return km / 4


def weekly_cost(uid, old_rate, new_rate, now=None):
    """What the change costs (or saves, below zero) the company a week."""
    return round((new_rate - old_rate) * weekly_km(uid, now), 2)


def give(by, uid, pct, reason=""):
    """Change uid's pay by pct percent. Returns (ok, message)."""
    from . import economy
    from .roles import pay_rate
    try:
        pct = round(float(pct), 2)
    except (TypeError, ValueError):
        return False, "Enter the change as a percentage."
    if not (-50 <= pct <= 100) or abs(pct) < 0.01:
        return False, "A pay change is between -50% and +100%, and not 0."
    p = db.one("SELECT id, status FROM users WHERE id=?", (uid,))
    if not p or p["status"] == "removed":
        return False, "That member isn't on the team."
    old = pay_rate(uid)
    if old <= 0:
        return False, "This driver has no pay rate to raise. Set one on their profile first."
    new = round(min(100.0, old * (1 + pct / 100)), 4)
    reason = (reason or "").strip()[:200]
    db.update("users", uid, pay_per_km=new)
    db.insert("pay_raises", user_id=uid, old_rate=old, new_rate=new, reason=reason, by_id=by, created_at=time.time())
    word = "raise" if pct > 0 else "pay cut"
    db.notify(uid, f"{'💵 ' if pct > 0 else ''}You got a {abs(pct):g}% {word} from {economy.user_name(by)}"
                   + (f": {reason}" if reason else "."), f"/drivers/{uid}#pay-history")
    db.audit(by, "pay change", f"user #{uid} {old:.4f} -> {new:.4f} ({pct:+g}%)")
    return True, f"Pay changed by {pct:+g}% for {economy.user_name(uid)}."


@bp.route("/drivers/<int:uid>/raise", methods=["POST"])
@login_required(role="admin")
def raise_view(uid):
    me = user()
    p = db.one("SELECT id, role FROM users WHERE id=?", (uid,)) or abort(404)
    if p["id"] == me["id"] or not (me["role"] == "owner" or role_level(me["role"]) > role_level(p["role"])):
        abort(403)                          # not your own pay, and only for someone you outrank
    ok, msg = give(me["id"], uid, request.form.get("pct"), request.form.get("reason", ""))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.driver_profile", uid=uid) + "#pay-history")


def visible(uid):
    """The driver themself and Managers see the pay history."""
    return user()["id"] == uid or can("admin")
