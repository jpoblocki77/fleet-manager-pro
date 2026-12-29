"""Buy another player's company (2.2.14).

Each company lives in its own copy of the app, so the two copies meet through the Fleet Manager server:
- A company that is "Open to buyout offers" (Settings) sends its valuation with its sync; the server lists it.
- A buyer types its company ID on /buyout, sees the price and offers. The buyer's copy makes a one-time X25519 key
  pair and keeps the private half; the server only ever sees the public half.
- The seller's Owner accepts (retyping the company name). The seller's copy seals a copy of its database to the
  buyer's key (the server can't read it), uploads it and locks itself: "Sale pending".
- The buyer's copy downloads it, unseals it and merges it with the payment in one transaction
  (buyout_merge.merge). Only then does it tell the server "done"; on any failure nothing is charged, the server is
  told "failed" and the seller unlocks.
- The seller's copy then books the sale, shows "Sold to X" with a Join link and stays read-only (backups, the move
  file and signing in/out still work).
"""
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import base64

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, economy, licensing, online_id, units
from .auth import login_required, user

bp = Blueprint("buyout", __name__)
log = logging.getLogger("fmpro.buyout")

OID_RX = re.compile(r"^[a-f0-9]{24}$")
CID_RX = re.compile(r"^FMC-[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$")
BUSY_EVERY = 90                      # seconds between syncs while an offer is in flight
IDLE_EVERY = 10 * 60
_lock = threading.Lock()
_work = threading.Lock()             # one upload or import at a time
# what a sold or sale-pending copy still lets you do
LOCK_OPEN = {"auth.set_language", "servermsg.seen", "auth.login", "auth.logout", "auth.agree", "auth.activate", "auth.setup", "insights.backup_now",
             "insights.auto_backup", "insights.backup_delete", "insights.offsite_save", "insights.offsite_decrypt",
             "i18n.set_lang"}


def state():
    """"" (trading), "pending" (accepted an offer; the package is on its way) or "sold"."""
    s = db.setting("buyout_state", "") or ""
    return s if s in ("pending", "sold") else ""


def _owners():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role='owner' AND status!='removed'")]


def _managers():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'")]


def _tell(ids, text, kind="info"):
    for uid in ids:
        db.notify(uid, text, "/buyout", kind)


def _call(path, timeout=12, **fields):
    return licensing._post("/v1/buyout/" + path, online_id.body(product=licensing.PRODUCT, **fields), timeout=timeout)


def _listing():
    if db.setting("buyout_open") != "1" or state() or not online_id.company_id():
        return None
    from .buyout_merge import valuation
    v = valuation()
    return {"company": db.setting("company_name", "") or "", "price": v["price"],
            "detail": dict(v, currency=db.setting("currency", "$"))}


def _json(key):
    try:
        v = json.loads(db.setting(key, "") or "[]")
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def inbox():
    return _json("buyout_inbox")


def mine():
    return _json("buyout_mine")


def _priv(oid):
    return db.setting(f"buyout_priv_{oid}", "") or ""


def _forget(oid):
    db.ex("DELETE FROM settings WHERE key IN (?, ?)", (f"buyout_priv_{oid}", f"buyout_merged_{oid}"))


# ------------------------------------------------------------------ sync
def sync():
    """Send the listing, collect offers, and move any sale along. Returns an error message or None."""
    if not online_id.company_id():
        return None
    with _lock:
        try:
            d = _call("sync", listing=_listing())
        except licensing.ServerRefused as e:
            db.set_setting("buyout_error", e.message[:300])
            return e.message
        except ConnectionError as e:
            db.set_setting("buyout_error", str(e)[:300])
            return str(e)
        db.set_setting("buyout_error", "")
        db.set_setting("buyout_synced", str(time.time()))
        old_in = {o.get("id"): o.get("status") for o in inbox()}
        old_mine = {o.get("id"): o.get("status") for o in mine()}
        got_in = [o for o in d.get("inbox") or [] if isinstance(o, dict) and OID_RX.match(str(o.get("id") or ""))]
        got_mine = [o for o in d.get("mine") or [] if isinstance(o, dict) and OID_RX.match(str(o.get("id") or ""))]
        db.set_setting("buyout_inbox", json.dumps(got_in))
        db.set_setting("buyout_mine", json.dumps(got_mine))
    # as the seller
    for o in got_in:
        if o["status"] == "open" and o["id"] not in old_in:
            _tell(_owners(), f"{o.get('buyer_name') or 'A company'} offers {_money(o['price'])} to buy your company. "
                             "Only the Owner can accept.")
        if db.setting("buyout_offer") == o["id"]:
            _seller_progress(o)
    # as the buyer
    for o in got_mine:
        was = old_mine.get(o["id"])
        if o["status"] == "ready" and _priv(o["id"]):
            _bg(import_offer, (o,))
        elif o["status"] in ("declined", "withdrawn", "lapsed") and was != o["status"]:
            _forget(o["id"])
            _tell(_managers(), f"Your offer for {o.get('seller_name') or 'a company'} was {o['status']}.")
        elif o["status"] == "accepted" and was == "open":
            _tell(_managers(), f"{o.get('seller_name') or 'A company'} accepted your offer of {_money(o['price'])}. "
                               "Its company is on its way.")
        elif o["status"] in ("done", "failed"):
            _forget(o["id"])
    return None


def _money(v):
    return f"{db.setting('currency', '$')}{float(v or 0):,.0f}"


def _seller_progress(o):
    st = o["status"]
    if st == "accepted" and state() == "pending" and not db.setting(f"buyout_sent_{o['id']}"):
        _bg(send_package, (o,))
    elif st == "done" and state() != "sold":
        economy.post(f"sold to {o.get('buyer_name') or 'a player'}"[:80], float(o["price"]),
                     f"Sold the company to {o.get('buyer_name') or 'another company'} (a player's company).")
        db.set_setting("buyout_state", "sold")
        db.set_setting("buyout_sold_to", (o.get("buyer_name") or "")[:64])
        db.set_setting("buyout_sold_at", str(time.time()))
        db.set_setting("buyout_open", "0")
        _tell([r["id"] for r in db.q("SELECT id FROM users WHERE status!='removed'")],
              f"The company was sold to {o.get('buyer_name') or 'another company'}. Your account is now in theirs.")
    if st == "done" and o.get("join_url"):
        db.set_setting("buyout_join_url", str(o["join_url"])[:200])
    if st in ("failed", "lapsed", "withdrawn", "declined") and state() == "pending":
        db.set_setting("buyout_state", "")
        db.set_setting("buyout_offer", "")
        _tell(_owners(), f"The sale to {o.get('buyer_name') or 'the buyer'} didn't go through ({st}"
                         f"{': ' + o['note'] if o.get('note') else ''}). The company is unlocked; nothing changed.",
              "warn")


def send_package(o):
    """Seller: seal a copy of the database to the buyer's key and upload it."""
    from . import buyout_merge as bm
    if not _work.acquire(blocking=False):
        return
    try:
        blob = bm.seal(bm.snapshot(), o["buyer_pub"], o["id"])
        if len(blob) > bm.MAX_PACKAGE:
            raise ValueError("The company database is too large to send (over 36 MB packed).")
        _call("upload", timeout=180, offer_id=o["id"], package=base64.b64encode(blob).decode())
        db.set_setting(f"buyout_sent_{o['id']}", "1")
    except Exception as e:                               # back out: the buyer never gets a half-sent company
        log.warning("buyout package not sent: %s", e)
        try:
            _call("cancel", offer_id=o["id"], **{"as": "seller"})
        except Exception:
            pass
        db.set_setting("buyout_state", "")
        db.set_setting("buyout_offer", "")
        _tell(_owners(), f"Couldn't send the company to {o.get('buyer_name') or 'the buyer'}: {e}. "
                         "The sale was called off and the company is unlocked.", "warn")
    finally:
        _work.release()


def import_offer(o):
    """Buyer: download, unseal, check and merge the company, paying for it in the same transaction."""
    from . import buyout_merge as bm
    oid = o["id"]
    if not _work.acquire(blocking=False):
        return
    tmp = tempfile.mkdtemp(prefix="fmp-buyout-")
    try:
        if db.setting(f"buyout_merged_{oid}") == "1":    # merged already; only the "done" didn't get through
            _call("done", offer_id=oid, ok=True)
            _forget(oid)
            return
        price = float(o["price"])
        try:
            from . import bankruptcy
            if bankruptcy.blocked("buy another company"):
                raise ValueError(bankruptcy.blocked("buy another company"))
            if economy.balance() < price:
                raise ValueError(f"the company account can't cover {_money(price)}")
            d = _call("download", timeout=180, offer_id=oid)
            blob = base64.b64decode(d.get("package") or "", validate=True)
            path = os.path.join(tmp, "company.db")
            with open(path, "wb") as fh:
                fh.write(bm.unseal(blob, _priv(oid), oid))
            got = bm.merge(path, price, o.get("seller_name") or "a company", marker=f"buyout_merged_{oid}")
        except Exception as e:
            log.warning("buyout import failed: %s", e)
            try:
                _call("done", offer_id=oid, ok=False, note=str(e)[:200])
            except Exception:
                pass
            _forget(oid)
            _tell(_managers(), f"Buying {o.get('seller_name') or 'the company'} failed: {e}. Nothing was charged.",
                  "warn")
            return
        try:
            bm.archive(path, o.get("seller") or "company")
        except OSError as e:
            log.warning("couldn't keep the bought company's database: %s", e)
        db.audit(None, "buyout", f"bought {o.get('seller_name')} for {price:.0f}: {got['members']} members, "
                                 f"{got['trucks']} trucks, {got['jobs']} jobs")
        _tell(_managers(), f"You bought {o.get('seller_name') or 'the company'} for {_money(price)}: "
                           f"{got['members']} members, {got['trucks']} trucks and {got['jobs']} jobs joined. "
                           + (f"Its cargo, {units.mass(got['cargo'] * 1000)}, is in your storage on the Cargo Market page. " if got.get("cargo") else "")
                           + (f"Its {got['sites']} sites that make cargo are on the Industries page. " if got.get("sites", 0) > 1
                              else "Its site that makes cargo is on the Industries page. " if got.get("sites") else "") +
                           "Its managers are drivers now; promote them on the Drivers page.", "success")
        try:
            _call("done", offer_id=oid, ok=True)
            _forget(oid)
        except Exception as e:                           # told on the next sync (see the top of this function)
            log.warning("buyout done not sent yet: %s", e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _work.release()


def _bg(fn, args):
    threading.Thread(target=fn, args=args, daemon=True, name="buyout-" + fn.__name__).start()


def start():
    def loop():
        stop = threading.Event()
        stop.wait(45)
        while True:
            try:
                sync()
            except Exception as e:
                log.warning("buyout sync failed: %s", e)
            busy = state() == "pending" or any(o.get("status") in ("open", "accepted", "ready") for o in mine())
            stop.wait(BUSY_EVERY if busy else IDLE_EVERY)
    threading.Thread(target=loop, daemon=True, name="buyout").start()


# ------------------------------------------------------------------ the lock on a sold company
def install(app):
    @app.before_request
    def _sold_lock():
        if request.method != "POST" or not state():
            return None
        ep = request.endpoint or ""
        if ep in LOCK_OPEN or ep.startswith("buyout.") or ep.startswith("move."):
            return None
        msg = ("This company was sold; it's read-only now." if state() == "sold"
               else "A sale of this company is pending; it's read-only until it completes or is called off.")
        if request.path.startswith("/api/"):
            return {"ok": False, "error": msg}, 423
        flash(msg, "warn")
        return redirect(url_for("buyout.page"))

    @app.context_processor
    def _sold_banner():
        return {"buyout_state": state(), "buyout_sold_to": db.setting("buyout_sold_to", "") if state() else ""}


# ------------------------------------------------------------------ pages
@bp.route("/buyout")
@login_required(role="admin")
def page():
    return _render()


def _render(found=None, target=""):
    return render_template("buyout.html", inbox=inbox(), mine=mine(), state=state(), found=found, target=target,
                           cid=online_id.company_id(), listing_on=db.setting("buyout_open") == "1",
                           balance=economy.balance(), error=db.setting("buyout_error", ""),
                           join_url=db.setting("buyout_join_url", ""), sold_to=db.setting("buyout_sold_to", ""),
                           synced=float(db.setting("buyout_synced", "0") or 0), now=time.time())


def _target(src=None):
    t = re.sub(r"\s+", "", (src or request.form).get("target", "")).upper()
    if not CID_RX.match(t):
        flash("That isn't a company ID. It looks like FMC-XXXX-XXXX-XXXX-XXXX.", "error")
        return None
    return t


@bp.route("/buyout/lookup", methods=["GET", "POST"])
@login_required(role="owner")
def lookup():
    t = _target(request.args if request.method == "GET" else None)   # the VTC Finder links here with ?target=
    if not t:
        return redirect(url_for("buyout.page"))
    try:
        found = _call("lookup", target=t)
    except licensing.ServerRefused as e:
        flash(e.message, "error")
        return redirect(url_for("buyout.page"))
    except ConnectionError as e:
        flash(f"Couldn't reach the Fleet Manager server: {e}", "error")
        return redirect(url_for("buyout.page"))
    return _render(found=found, target=t)


@bp.route("/buyout/offer", methods=["POST"])
@login_required(role="owner")
def offer():
    from .buyout_merge import new_keypair
    t = _target()
    if not t:
        return redirect(url_for("buyout.page"))
    if state():
        flash("This company is being sold; it can't buy another.", "error")
        return redirect(url_for("buyout.page"))
    from . import bankruptcy
    if bankruptcy.blocked("buy another company"):
        flash(bankruptcy.blocked("buy another company"), "error")
        return redirect(url_for("buyout.page"))
    try:
        seen = float(request.form.get("price") or 0)
    except ValueError:
        seen = 0
    priv, pub = new_keypair()
    try:
        d = _call("offer", target=t, pub=pub, company=db.setting("company_name", "") or "")
    except licensing.ServerRefused as e:
        flash(e.message, "error")
        return redirect(url_for("buyout.page"))
    except ConnectionError as e:
        flash(f"Couldn't reach the Fleet Manager server: {e}", "error")
        return redirect(url_for("buyout.page"))
    oid = str(d.get("offer_id") or "")
    if not OID_RX.match(oid):
        abort(502)
    db.set_setting(f"buyout_priv_{oid}", priv)
    if abs(float(d.get("price") or 0) - seen) > 0.5:
        flash(f"The price changed to {_money(d.get('price'))} since you looked; that is the offer made. "
              "Withdraw it below if that's too much.", "warn")
    if economy.balance() < float(d.get("price") or 0):
        flash("The company account doesn't cover that price yet. It has to when the company arrives, "
              "or the purchase fails (nothing is charged).", "warn")
    db.audit(user()["id"], "buyout offer", f"{d.get('company')} for {d.get('price')}")
    flash(f"Offer sent to {d.get('company')}. It lapses in 7 days if their Owner doesn't answer.", "success")
    sync()
    return redirect(url_for("buyout.page"))


@bp.route("/buyout/<oid>/withdraw", methods=["POST"])
@login_required(role="owner")
def withdraw(oid):
    if not OID_RX.match(oid):
        abort(404)
    try:
        _call("cancel", offer_id=oid, **{"as": "buyer"})
        _forget(oid)
        flash("Offer withdrawn.", "success")
    except (licensing.ServerRefused, ConnectionError) as e:
        flash(getattr(e, "message", str(e)), "error")
    sync()
    return redirect(url_for("buyout.page"))


@bp.route("/buyout/<oid>/answer", methods=["POST"])
@login_required(role="owner")
def answer(oid):
    o = next((x for x in inbox() if x.get("id") == oid), None)
    if not OID_RX.match(oid) or not o:
        abort(404)
    accept = request.form.get("accept") == "1"
    name = db.setting("company_name", "") or ""
    if accept:
        if state():
            flash("A sale is already under way.", "error")
            return redirect(url_for("buyout.page"))
        if request.form.get("confirm", "").strip().casefold() != name.strip().casefold() or not name.strip():
            flash("Type the company name exactly to accept: it is sold with all its members, trucks and history, "
                  "and this copy becomes read-only.", "error")
            return redirect(url_for("buyout.page"))
    try:
        _call("answer", offer_id=oid, accept=accept)
    except (licensing.ServerRefused, ConnectionError) as e:
        flash(getattr(e, "message", str(e)), "error")
        return redirect(url_for("buyout.page"))
    db.audit(user()["id"], "buyout " + ("accepted" if accept else "declined"),
             f"{o.get('buyer_name')} for {o.get('price')}")
    if accept:
        db.set_setting("buyout_state", "pending")
        db.set_setting("buyout_offer", oid)
        db.set_setting("buyout_open", "0")
        flash("Accepted. The company is being sent to the buyer; this copy is read-only until it's done.", "success")
        _bg(send_package, (dict(o, status="accepted"),))
    else:
        flash("Declined.", "success")
    sync()
    return redirect(url_for("buyout.page"))


@bp.route("/buyout/check", methods=["POST"])
@login_required(role="admin")
def check():
    err = sync()
    flash(err or "Checked with the Fleet Manager server.", "error" if err else "success")
    return redirect(url_for("buyout.page"))
