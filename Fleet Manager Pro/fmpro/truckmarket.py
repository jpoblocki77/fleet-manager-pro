"""The used truck marketplace: the company lists one of its own trucks at a price, and a driver buys it with their own
money to become an owner-operator with it.

A listed truck has trucks.market_price set. Buying it: the price comes out of the driver's bank account (savings make up
what it lacks), the company is paid (category "truck market sale", kept on top of the save) and the truck leaves the
fleet as sold. The driver gets an owner-operator truck (oo_trucks, how 'buy'), so from then on they keep a share of
each load and pay their own fuel and repairs, like a truck bought on My Bank. Owner-operators must be on (Settings).
"""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import login_required, user

bp = Blueprint("truckmarket", __name__)


def init():
    have = {r["name"] for r in db.q("PRAGMA table_info(trucks)")}
    if "market_price" not in have:
        db.conn().execute("ALTER TABLE trucks ADD COLUMN market_price REAL")


def listed():
    return db.q("""SELECT t.*, g.city garage FROM trucks t LEFT JOIN garages g ON g.id=t.garage_id
                   WHERE t.market_price IS NOT NULL AND t.status NOT IN ('sold','returned') ORDER BY t.market_price""")


def can_list(t):
    """A truck the company owns outright (not leased, not a quick-job truck, not gone)."""
    return bool(t) and t["status"] not in ("sold", "returned") and not t.get("leased") and not t.get("quick_job")


def list_truck(tid, price):
    t = db.one("SELECT * FROM trucks WHERE id=?", (tid,))
    if not can_list(t):
        return False, "Only a truck the company owns outright can be listed."
    try:
        price = round(float(price or 0), 2)
    except (TypeError, ValueError):
        price = 0.0
    if not 1 <= price <= 1e8:
        return False, "Enter a price for the truck."
    db.update("trucks", tid, market_price=price)
    return True, f"The {t['brand']} {t['model']} is listed on the Truck Market."


def unlist(tid):
    db.ex("UPDATE trucks SET market_price=NULL WHERE id=?", (tid,))


def buy(uid, tid):
    """A driver buys a listed truck. Returns (ok, message)."""
    from . import bank, economy, owneroperator, savings
    cur = db.setting("currency", "$")
    if not owneroperator.allowed(uid):
        return False, "Owner-operators are turned off in this company, so drivers can't own trucks."
    with bank.lock:
        t = db.one("SELECT * FROM trucks WHERE id=?", (tid,))
        if not can_list(t) or t.get("market_price") is None:
            return False, "That truck isn't for sale any more."
        if owneroperator.active(uid):
            return False, "You already have your own truck."
        price = t["market_price"]
        have = bank.balance(uid) + max(0.0, savings.balance(uid))
        if have < price:
            return False, (f"Not enough money: it costs {cur}{price:,.2f} and your bank account and savings have "
                           f"{cur}{have:,.2f}.")
        if not savings.cover(uid, price, "own truck"):
            return False, "Not enough money in your bank account and savings."
        name = f"{t['brand']} {t['model']}" + (f" ({t['plate']})" if t["plate"] else "")
        now = time.time()
        oid = db.insert("oo_trucks", user_id=uid, kind="own", how="buy", price=price, truck_name=name[:100],
                        next_due=bank.next_payday(now + 3 * 86400), started_at=now)
        economy.post("own truck", -price, f"Own truck #{oid}: {name}, bought from the company", account="driver", user_id=uid)
        economy.post("truck market sale", price, f"Sold {name} to {economy.user_name(uid)} on the Truck Market")
        db.update("trucks", tid, status="sold", market_price=None, assigned_user_id=None)
        db.audit(uid, "truck market", f"bought #{tid} {name} for {price:.2f}")
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed' AND id!=?", (uid,)):
        db.notify(r["id"], f"{economy.user_name(uid)} bought the {name} on the Truck Market for {cur}{price:,.2f}.", "/truck-market")
    return True, f"The {name} is yours for {cur}{price:,.2f}. You're an owner-operator now."


@bp.route("/truck-market")
@login_required
def page():
    from . import owneroperator
    me = user()
    mine = owneroperator.active(me["id"])
    own = []
    if perms.has("markets"):
        own = [t for t in db.q("SELECT * FROM trucks WHERE market_price IS NULL AND status NOT IN ('sold','returned') "
                               "ORDER BY brand, model") if can_list(t)]
    return render_template("truck_market.html", trucks=listed(), on=owneroperator.allowed(me["id"]), mine=mine, own=own)


@bp.route("/truck-market/list", methods=["POST"])
@login_required(role="admin")
def list_view():
    tid = request.form.get("truck", "")
    ok, msg = list_truck(int(tid), request.form.get("price")) if tid.isdecimal() else (False, "Pick a truck.")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("truckmarket.page"))


@bp.route("/truck-market/<int:tid>/unlist", methods=["POST"])
@login_required(role="admin")
def unlist_view(tid):
    unlist(tid)
    flash("Taken off the Truck Market.", "success")
    return redirect(url_for("truckmarket.page"))


@bp.route("/truck-market/<int:tid>/buy", methods=["POST"])
@login_required
def buy_view(tid):
    if not db.one("SELECT id FROM trucks WHERE id=?", (tid,)):
        abort(404)
    ok, msg = buy(user()["id"], tid)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("truckmarket.page"))
