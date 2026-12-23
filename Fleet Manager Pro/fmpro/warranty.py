"""Truck warranties: pay once, and the truck's repair bills are covered for a set number of months.

  * Price: warranty_pct (Settings, default 6%) of what the truck is worth today (fleetplus.truck_value's gross value).
  * Term: warranty_months (default 12) from when it's bought.
  * Cover: repairs (by hand on the Fleet page, or an in-game repair the tracker notices) after the insurance has paid
    its part, up to COVER_X times the warranty's price over the term. Services, tyres and the like aren't repairs.
  * Only a truck the company owns: not a leased, quick-job, sold or returned truck. One warranty at a time per truck.
The purchase is booked as "warranty" (kept on top of the save, savemoney.KEPT); what it pays out isn't booked at all:
the company simply pays that much less for the repair, and the maintenance record says so.
"""
import time

from flask import Blueprint, flash, redirect, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("warranty", __name__)
MONTH = 30.44 * 86400
COVER_X = 5                     # a warranty covers repairs up to 5x what it cost

SCHEMA = """
CREATE TABLE IF NOT EXISTS truck_warranties (
    id INTEGER PRIMARY KEY, truck_id INTEGER NOT NULL, price REAL NOT NULL, cover REAL NOT NULL,
    paid_out REAL DEFAULT 0, claims INTEGER DEFAULT 0, starts_at REAL NOT NULL, ends_at REAL NOT NULL, by_id INTEGER);
CREATE INDEX IF NOT EXISTS ix_truck_warranties ON truck_warranties(truck_id, ends_at);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def pct():
    return max(0.0, db.setting_f("warranty_pct", 6))


def months():
    return max(1, int(db.setting_f("warranty_months", 12)))


def active(tid, now=None):
    """The truck's warranty in force now, with 'left' (cover left), or None."""
    if not tid:
        return None
    now = now or time.time()
    w = db.one("SELECT * FROM truck_warranties WHERE truck_id=? AND starts_at<=? AND ends_at>? ORDER BY id DESC LIMIT 1",
               (tid, now, now))
    return dict(w, left=round(max(0.0, w["cover"] - w["paid_out"]), 2)) if w else None


def last(tid):
    return db.one("SELECT * FROM truck_warranties WHERE truck_id=? ORDER BY id DESC LIMIT 1", (tid,)) if tid else None


def quote(t):
    """{price, cover, months} for a warranty on truck row t, or None when it can't have one."""
    from . import fleetplus
    if not t or (t.get("status") or "") in ("sold", "returned"):
        return None
    v = fleetplus.truck_value(dict(t))
    if not v or pct() <= 0:
        return None
    price = round(v["gross"] * pct() / 100, 2)
    return {"price": price, "cover": round(price * COVER_X, 2), "months": months()} if price >= 1 else None


def buy(tid, by, now=None):
    """Buy a warranty for truck tid. Returns (ok, message)."""
    from . import bank, economy
    t = db.one("SELECT * FROM trucks WHERE id=?", (tid,))
    q = quote(t)
    cur = db.setting("currency", "$")
    if not q:
        return False, "This truck can't have a warranty: only trucks the company owns can."
    now = now or time.time()
    if active(tid, now):
        return False, "This truck already has a warranty."
    with bank.lock:
        bal = economy.balance()
        if q["price"] > bal + 0.005:
            return False, f"A warranty costs {cur}{q['price']:,.2f} and the company has {cur}{max(0.0, bal):,.2f}."
        db.insert("truck_warranties", truck_id=tid, price=q["price"], cover=q["cover"], starts_at=now,
                  ends_at=now + q["months"] * MONTH, by_id=by)
        economy.post("warranty", -q["price"], f"{q['months']}-month warranty {t['brand']} {t['model']} ({t['plate']})")
    db.audit(by, "truck warranty", f"truck #{tid} {q['price']:.2f}")
    return True, (f"Warranty bought for {cur}{q['price']:,.2f}: repairs on this truck are covered for {q['months']} "
                  f"months, up to {cur}{q['cover']:,.0f}.")


def cover(tid, cost, now=None):
    """A repair bill the company would pay (after insurance): returns (company pays, warranty pays)."""
    cost = round(max(float(cost or 0), 0.0), 2)
    w = active(tid, now)
    if not w or cost <= 0 or w["left"] <= 0:
        return cost, 0.0
    paid = round(min(cost, w["left"]), 2)
    db.ex("UPDATE truck_warranties SET paid_out=paid_out+?, claims=claims+1 WHERE id=?", (paid, w["id"]))
    return round(cost - paid, 2), paid


@bp.route("/fleet/truck/<int:tid>/warranty", methods=["POST"])
@login_required(role="admin")
def buy_view(tid):
    ok, msg = buy(tid, user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.truck_detail", tid=tid) + "#warranty")
