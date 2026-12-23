"""The used trailer marketplace, the Truck Market's twin: the company lists one of its own trailers at a price, and an
owner-operator buys it with their own money.

A listed trailer has trailers.market_price set. Buying it: the price comes out of the driver's bank account (savings make
up what it lacks), the company is paid (category "trailer market sale", kept on top of the save) and the trailer leaves
the fleet as sold, with trailers.owner_user_id naming the driver who owns it now. Only owner-operators (a driver with
their own truck) can buy, so owner-operators must be on (Settings).
"""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import login_required, user

bp = Blueprint("trailermarket", __name__)


def init():
    have = {r["name"] for r in db.q("PRAGMA table_info(trailers)")}
    if "market_price" not in have:
        db.conn().execute("ALTER TABLE trailers ADD COLUMN market_price REAL")
    if "owner_user_id" not in have:
        db.conn().execute("ALTER TABLE trailers ADD COLUMN owner_user_id INTEGER")
    if "sold_price" not in have:
        db.conn().execute("ALTER TABLE trailers ADD COLUMN sold_price REAL")


def _name(t):
    return (" ".join(x for x in (t.get("brand") or "", t["name"]) if x).strip()
            + (f" ({t['plate']})" if t.get("plate") else ""))


def listed():
    return db.q("""SELECT t.*, g.city garage FROM trailers t LEFT JOIN garages g ON g.id=t.garage_id
                   WHERE t.market_price IS NOT NULL AND t.status NOT IN ('sold','returned') ORDER BY t.market_price""")


def can_list(t):
    """A trailer the company owns outright (not leased, not gone)."""
    return (bool(t) and t["status"] not in ("sold", "returned") and not t.get("leased")
            and t.get("owned", 1) not in (0, "0"))


def list_trailer(tid, price):
    t = db.one("SELECT * FROM trailers WHERE id=?", (tid,))
    if not can_list(t):
        return False, "Only a trailer the company owns outright can be listed."
    try:
        price = round(float(price or 0), 2)
    except (TypeError, ValueError):
        price = 0.0
    if not 1 <= price <= 1e8:
        return False, "Enter a price for the trailer."
    db.update("trailers", tid, market_price=price)
    return True, f"The {_name(t)} is listed on the Trailer Market."


def unlist(tid):
    db.ex("UPDATE trailers SET market_price=NULL WHERE id=?", (tid,))


def owned_by(uid):
    return db.q("SELECT * FROM trailers WHERE owner_user_id=? ORDER BY name", (uid,))


def buy(uid, tid):
    """An owner-operator buys a listed trailer. Returns (ok, message)."""
    from . import bank, economy, owneroperator, savings
    cur = db.setting("currency", "$")
    if not owneroperator.allowed(uid):
        return False, "Owner-operators are turned off in this company, so drivers can't own trailers."
    with bank.lock:
        t = db.one("SELECT * FROM trailers WHERE id=?", (tid,))
        if not can_list(t) or t.get("market_price") is None:
            return False, "That trailer isn't for sale any more."
        if not owneroperator.active(uid):
            return False, "Trailers are sold to owner-operators: get your own truck first (Truck Market or My Bank)."
        price = t["market_price"]
        have = bank.balance(uid) + max(0.0, savings.balance(uid))
        if have < price:
            return False, (f"Not enough money: it costs {cur}{price:,.2f} and your bank account and savings have "
                           f"{cur}{have:,.2f}.")
        if not savings.cover(uid, price, "own trailer"):
            return False, "Not enough money in your bank account and savings."
        name = _name(t)
        economy.post("own trailer", -price, f"Own trailer: {name}, bought from the company", account="driver", user_id=uid)
        economy.post("trailer market sale", price, f"Sold {name} to {economy.user_name(uid)} on the Trailer Market")
        db.update("trailers", tid, status="sold", market_price=None, owner_user_id=uid, sold_price=price,
                  last_seen=time.time())
        db.audit(uid, "trailer market", f"bought #{tid} {name} for {price:.2f}")
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed' AND id!=?", (uid,)):
        db.notify(r["id"], f"{economy.user_name(uid)} bought the {name} on the Trailer Market for {cur}{price:,.2f}.",
                  "/trailer-market")
    return True, f"The {name} is yours for {cur}{price:,.2f}."


@bp.route("/trailer-market")
@login_required
def page():
    from . import owneroperator
    me = user()
    own = []
    if perms.has("markets"):
        own = [t for t in db.q("SELECT * FROM trailers WHERE market_price IS NULL AND status NOT IN ('sold','returned') "
                               "ORDER BY name") if can_list(t)]
    return render_template("trailer_market.html", trailers=listed(), on=owneroperator.allowed(me["id"]),
                           oo=owneroperator.active(me["id"]), mine=owned_by(me["id"]), own=own)


@bp.route("/trailer-market/list", methods=["POST"])
@login_required(role="admin")
def list_view():
    tid = request.form.get("trailer", "")
    ok, msg = list_trailer(int(tid), request.form.get("price")) if tid.isdecimal() else (False, "Pick a trailer.")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("trailermarket.page"))


@bp.route("/trailer-market/<int:tid>/unlist", methods=["POST"])
@login_required(role="admin")
def unlist_view(tid):
    unlist(tid)
    flash("Taken off the Trailer Market.", "success")
    return redirect(url_for("trailermarket.page"))


@bp.route("/trailer-market/<int:tid>/buy", methods=["POST"])
@login_required
def buy_view(tid):
    if not db.one("SELECT id FROM trailers WHERE id=?", (tid,)):
        abort(404)
    ok, msg = buy(user()["id"], tid)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("trailermarket.page"))
