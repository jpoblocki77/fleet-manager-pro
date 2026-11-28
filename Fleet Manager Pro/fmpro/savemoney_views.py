"""Save game page: link game profiles on this PC to the company account and drivers' My Bank, see what the save
says about the business, and the adjustments made to match it."""
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from . import db, savemoney
from .auth import login_required, user

bp = Blueprint("saves", __name__)


def _profiles():
    base = current_app.config.get("SAVE_DIRS")
    out = {}
    for g in savemoney.GAMES:
        try:
            out[g] = savemoney.profiles(g, base)
        except OSError:
            out[g] = []
    return out


def _valid(game, profile_dir, profiles):
    return game in savemoney.GAMES and any(p["dir"] == profile_dir for p in profiles.get(game, []))


@bp.route("/savegame")
@login_required(role="admin")
def page():
    profiles = _profiles()
    st = savemoney.status()
    company = next((x for x in st if x["account"] == "company"), None)
    info = savemoney.save_details(company) if company and request.args.get("details", "1") != "0" else None
    drivers = db.q("SELECT id, display_name FROM users WHERE status!='removed' AND username!='former-drivers' "
                   "ORDER BY display_name COLLATE NOCASE")
    adj = db.q("""SELECT l.*, u.display_name FROM ledger l LEFT JOIN users u ON u.id=l.user_id WHERE l.category=?
                  ORDER BY l.created_at DESC, l.id DESC LIMIT 40""", (savemoney.CATEGORY,))
    return render_template("savegame.html", st=st, company=company, info=info, profiles=profiles, drivers=drivers,
                           adj=adj, linked={x["user_id"]: x for x in st if x["account"] == "driver"})


@bp.route("/savegame/company", methods=["POST"])
@login_required(role="owner")
def company():
    game, prof = request.form.get("game", ""), request.form.get("profile", "")
    back = redirect(url_for("saves.page"))
    if request.form.get("off") == "1" or not prof:
        savemoney.link_company(None, None)
        db.audit(user()["id"], "save game", "company account no longer follows a save")
        flash("The company account no longer follows a save game.", "success")
        return back
    if not _valid(game, prof, _profiles()):
        abort(400)
    savemoney.link_company(game, prof)
    db.audit(user()["id"], "save game", f"company account follows {game} profile {prof}")
    link = next(x for x in savemoney.links() if x["key"] == "company")
    r = savemoney.sync(link, force=True)
    flash(_said(link, r), "success" if r else "error")
    return back


@bp.route("/savegame/driver", methods=["POST"])
@login_required(role="owner")
def driver():
    uid = request.form.get("user_id", "")
    if not uid.isdecimal() or not db.one("SELECT 1 FROM users WHERE id=? AND status!='removed'", (int(uid[:9]),)):
        abort(400)
    uid = int(uid[:9])
    game, prof = request.form.get("game", ""), request.form.get("profile", "")
    back = redirect(url_for("saves.page") + "#drivers")
    if not prof:
        savemoney.link_driver(uid, None, None)
        db.audit(user()["id"], "save game", f"driver #{uid}'s bank no longer follows a save")
        flash("That driver's bank no longer follows a save game.", "success")
        return back
    if not _valid(game, prof, _profiles()):
        abort(400)
    try:
        savemoney.link_driver(uid, game, prof)
    except ValueError as e:
        flash(str(e), "error")
        return back
    db.audit(user()["id"], "save game", f"driver #{uid}'s bank follows {game} profile {prof}")
    link = next(x for x in savemoney.links() if x["key"] == f"driver:{uid}")
    r = savemoney.sync(link, force=True)
    flash(_said(link, r), "success" if r else "error")
    return back


@bp.route("/savegame/check", methods=["POST"])
@login_required(role="admin")
def check():
    done = savemoney.process(force=True)
    n = sum(1 for _l, r in done if abs(r["diff"]) >= 0.005)
    errs = [x for x in savemoney.status() if x["error"]]
    if errs:
        flash("; ".join(f"{x['label']}: {x['error']}" for x in errs), "error")
    flash(f"Checked {len(done)} save{'s' if len(done) != 1 else ''}: "
          + (f"{n} account{'s' if n != 1 else ''} matched to the game." if n else "everything already matches."), "success")
    return redirect(url_for("saves.page"))


def _said(link, r):
    if not r:
        return f"Linked, but the save couldn't be read: {savemoney._errors.get(link['key']) or 'no saves yet'}."
    cur = db.setting("currency", "$") or "$"
    what = "The company account" if link["account"] == "company" else f"{link['label']}'s bank"
    if abs(r["diff"]) < 0.005:
        return f"Linked. {what} already matches the save ({cur}{r['bank']:,.0f})."
    return (f"Linked. {what} now matches the save \"{r['slot']}\": {cur}{r['bank']:,.0f} "
            f"({'+' if r['diff'] > 0 else '-'}{cur}{abs(r['diff']):,.2f} adjustment).")

