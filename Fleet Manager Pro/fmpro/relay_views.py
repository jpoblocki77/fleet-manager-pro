"""Pages for connecting drivers with a join code (2.2.16): the Owner's card on Connect a driver, and Join a company
on the driver's own copy. The tunnel itself is in relay.py."""
import hmac
import zlib

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from . import db, licensing, linked, offasks, offcopy, relay
from .auth import login_required, user

bp = Blueprint("relay", __name__)


def _back(uid=None):
    return redirect(url_for("pages.drivers_connect", driver=uid) + "#join-code")


def _member(uid):
    from .pages import _manages
    r = db.q("SELECT id, display_name, role, status FROM users WHERE id=? AND status!='removed'", (uid,))
    if not r or not _manages(r[0]):
        abort(404)
    return r[0]


def card(pick):
    """What the Connect a driver page shows in its Join code card."""
    uid = pick["id"] if pick else None
    return {"owner": user()["role"] == "owner", "on": relay.enabled(), "links": relay.links_for(uid) if uid else [],
            "pending": relay.pending_for(uid) if uid else [], "code": request.args.get("code", "")}


@bp.route("/relay/switch", methods=["POST"])
@login_required(role="admin")
def switch():
    if user()["role"] != "owner":
        abort(403)
    on = request.form.get("on") == "1"
    db.set_setting("relay_on", "1" if on else "0")
    db.audit(user()["id"], "join codes " + ("on" if on else "off"))
    flash("Drivers can now join with a code." if on else "Join codes are off; drivers who joined that way can't reach "
          "the company until you turn it back on.", "success")
    return _back()


@bp.route("/relay/invite/<int:uid>", methods=["POST"])
@login_required(role="admin")
def invite(uid):
    m = _member(uid)
    if not relay.enabled():
        flash("Turn on Connect with a join code first.", "error")
        return _back(uid)
    try:
        code, _exp = relay.invite(uid, db.setting("company_name") or "")
    except (licensing.ServerRefused, ConnectionError) as e:
        flash(f"Couldn't make a join code: {getattr(e, 'message', e)}", "error")
        return _back(uid)
    db.audit(user()["id"], "join code made", m["display_name"])
    return redirect(url_for("pages.drivers_connect", driver=uid, code=code) + "#join-code")


@bp.route("/relay/disconnect/<link_id>", methods=["POST"])
@login_required(role="admin")
def disconnect(link_id):
    l = next((x for x in relay.links_for() if x["link_id"] == link_id), None)
    if not l:
        abort(404)
    m = _member(l["uid"])
    relay.disconnect(link_id)
    db.audit(user()["id"], "join-code link removed", m["display_name"])
    flash(f"{m['display_name']}'s PC is disconnected.", "success")
    return _back(l["uid"])


@bp.route("/relay/hello")
def hello():
    """Asked once through the tunnel right after a driver joins: the company's name and that driver's agent token."""
    uid = request.environ.get("fmpro.relay_user")
    if uid is None:
        abort(404)
    r = db.q("SELECT agent_token FROM users WHERE id=? AND status IN ('active','on_leave')", (uid,))
    if not r:
        abort(403)
    return jsonify(company=db.setting("company_name") or "", token=r[0]["agent_token"] or "")


def _agent():
    """The driver a tunnelled request belongs to, proven with their agent token too: a web page open on the driver's PC
    can reach the company window's address, but doesn't know the token."""
    uid = request.environ.get("fmpro.relay_user")
    if uid is None:
        abort(404)
    sent = request.headers.get("X-Agent-Token", "")
    have = db.val("SELECT agent_token FROM users WHERE id=? AND status IN ('active','on_leave')", (uid,)) or ""
    if not have or not hmac.compare_digest(sent.encode(), have.encode()):
        abort(401)
    return uid


@bp.route("/relay/linked", methods=["POST"])
def linked_in():
    """An inspection the driver did in another company (linked.py)."""
    uid = _agent()
    got = linked.take(uid, request.get_json(silent=True))
    if got == "bad":
        abort(400)
    return jsonify(result=got), 409 if got == "wait" else 200


@bp.route("/relay/linked")
def linked_out():
    """Inspections done in this company, for the driver's own PC to keep and pass on."""
    uid = _agent()
    return jsonify(items=linked.collect([l["link_id"] for l in relay.links_for(uid)]))


@bp.route("/relay/linked/state")
def linked_state():
    """This driver's licence and medical card here, for when their companies are first linked."""
    return jsonify(linked.state(_agent()))


@bp.route("/relay/linked/ack", methods=["POST"])
def linked_ack():
    uid = _agent()
    ids = (request.get_json(silent=True) or {}).get("uuids")
    linked.collected([l["link_id"] for l in relay.links_for(uid)], ids if isinstance(ids, list) else [])
    return jsonify(ok=True)


@bp.route("/relay/copy")
def copy_out():
    """This driver's main pages, for the offline copy their own PC keeps (offcopy.py): the list, or one of them."""
    uid = _agent()
    if not offcopy.on():
        return jsonify(off=True), 409
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not hmac.compare_digest(request.headers.get("X-FMP-Grant", "").encode(), offcopy.grant(u).encode()):
        return jsonify(gone=True), 410              # the password changed since they signed in
    have, p = offcopy.pages(uid), request.args.get("p")
    if p is None:
        return jsonify(pages=have, uid=uid, game=offcopy.game(u))
    if p not in have and p not in offcopy.NOTES.values():
        abort(404)
    html = offcopy.render(current_app._get_current_object(), uid, p)
    return Response(zlib.compress(html, 6), mimetype="application/octet-stream") if html else ("", 204)


@bp.route("/relay/ask", methods=["POST"])
def ask_in():
    """Something the driver asked for in the offline copy (offasks.py)."""
    uid = _agent()
    got = offasks.take(current_app._get_current_object(), uid, request.get_json(silent=True))
    if not got:
        abort(400)
    return jsonify(got)


@bp.route("/relay/asks/<int:aid>/cancel", methods=["POST"])
@login_required
def ask_cancel(aid):
    if offasks.cancel(aid):
        flash("Request taken back.", "success")
    else:
        flash("That request has already been sent.", "error")
    return redirect(url_for("relay.join"))


@bp.route("/relay/copy/note/<kind>")
@login_required
def copy_note(kind):
    if kind not in offcopy.NOTES or not request.environ.get("fmpro.copy"):
        abort(404)
    return render_template("offline_note.html", kind=kind)


@bp.after_app_request
def _may_copy(resp):
    """Tells the driver's own PC that this browser is signed in as its driver, so it may keep an offline copy."""
    uid = request.environ.get("fmpro.relay_user")
    if uid is not None and request.method == "GET" and resp.status_code == 200 and resp.mimetype == "text/html":
        u = user()
        if u and u["id"] == uid:
            resp.headers["X-FMP-Copy"] = f"{offcopy.grant(u)};{int(session.permanent)}" if offcopy.on() else "off"
    return resp


@bp.route("/relay/join", methods=["GET", "POST"])
@login_required
def join():
    if request.method == "POST":
        if request.form.get("leave"):
            relay.leave(request.form["leave"])
            db.audit(user()["id"], "left a company joined by code")
            flash("Left. That company's window is closed on this PC.", "success")
            return redirect(url_for("relay.join"))
        try:
            e = relay.join(request.form.get("code", ""))
        except licensing.ServerRefused as ex:
            flash(ex.message, "error")
            return redirect(url_for("relay.join"))
        except relay.Offline:
            flash("The code worked, but the company's PC is offline right now. Its window opens once it's back.", "warn")
            return redirect(url_for("relay.join"))
        except (ConnectionError, OSError, StopIteration) as ex:
            flash(f"Couldn't join: {ex}", "error")
            return redirect(url_for("relay.join"))
        db.audit(user()["id"], "joined a company by code", e["company"])
        flash(f"Joined {e['company']}. Open it below and sign in with the login they gave you.", "success")
        return redirect(url_for("relay.join"))
    waiting = dict((r["link_id"], r["n"]) for r in db.q("SELECT link_id, COUNT(*) n FROM link_reports WHERE side='send' AND "
                                                       "payload LIKE '%\"kind\": \"job\"%' GROUP BY link_id"))
    return render_template("relay_join.html", companies=[dict(c, waiting=waiting.get(c["link_id"], 0), copied=offcopy.made(c["link_id"]), asks=offasks.listed(c["link_id"])) for c in relay.joined()])
