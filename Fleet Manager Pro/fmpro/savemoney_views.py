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
                           adj=adj, linked={x["user_id"]: x for x in st if x["account"] == "driver"},
                           remind_at=db.setting_f("fees_remind_at", 1000),
                           fees_auto=db.setting("fees_received_auto", "1") == "1",
                           fees_paid_auto=db.setting("fees_paid_auto", "1") == "1",
                           balance_sync=db.setting("save_balance_sync", "1") == "1", auto_min=savemoney.AUTO_MIN)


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
    savemoney.link_driver(uid, game, prof)
    db.audit(user()["id"], "save game", f"driver #{uid}'s bank follows {game} profile {prof}")
    link = next(x for x in savemoney.links() if x["key"] == f"driver:{uid}")
    r = savemoney.sync(link, force=True)
    flash(_said(link, r), "success" if r else "error")
    return back


@bp.route("/savegame/fees", methods=["POST"])
@login_required(role="owner")
def fees():
    """Take Fleet Manager Pro's own fees out of the game's bank: write the Fees paid slot to load in the game."""
    from . import savegame
    key = request.form.get("key", "")
    link = next((x for x in savemoney.links() if x["key"] == key), None)
    if not link:
        abort(400)
    from .auth import safe_next
    back = redirect(safe_next(request.form.get("next"), url_for("saves.page") + ("" if key == "company" or link.get("shared") else "#drivers")))
    try:
        kind = request.form.get("kind")
        r = savemoney.pay_fees(link, kind if kind in ("receive", "pay") else None)
    except (savegame.SaveError, OSError) as e:
        flash(f"Couldn't write the save: {e}", "error")
        return back
    cur = db.setting("currency", "$") or "$"
    db.audit(user()["id"], "save game", f"fees {cur}{r['amount']:,} written into a save slot for {link['label']}")
    title, what = ((savemoney.FEES_TITLE, f"{cur}{r['amount']:,} in fees taken out of the bank") if r["amount"] > 0 else
                   (savemoney.SETTLE_TITLE, f"{cur}{-r['amount']:,} added to the bank"))
    flash(f"Wrote the save \"{title}\": your save \"{r['source']}\" with {what} "
          f"({cur}{r['before']:,} → {cur}{r['after']:,}). In the game open Load game and load it. "
          "Anything you did after that save is lost, so save in the game first if you've played on. Fleet Manager Pro "
          "notices at your next save that you've loaded it.", "success")
    return back


@bp.route("/savegame/fees/undo", methods=["POST"])
@login_required(role="owner")
def fees_undo():
    """The save that was taken as coming from the Fees paid slot didn't: keep the fees on top again."""
    from . import savegame
    key = request.form.get("key", "")
    link = next((x for x in savemoney.links() if x["key"] == key), None)
    if not link:
        abort(400)
    try:
        amount = savemoney.undo_paid(link)
    except savegame.SaveError as e:
        flash(str(e), "error")
        return redirect(url_for("saves.page"))
    cur = db.setting("currency", "$") or "$"
    db.audit(user()["id"], "save game", f"fees {cur}{amount:,.0f} for {link['label']}: not paid in the game after all")
    flash(f"Undone: the {cur}{amount:,.0f} in fees is kept on top of your save again, and the account was matched to "
          "your save. If its slot went to the Recycle Bin, write it again with the button.", "success")
    return redirect(url_for("saves.page") + ("" if key == "company" else "#drivers"))


@bp.route("/savegame/fees/remind", methods=["POST"])
@login_required(role="owner")
def fees_remind():
    """The amount of fees not in the game's bank at which the Dashboard reminds the Owner (0 = never)."""
    try:
        at = round(min(max(float(request.form.get("amount", "") or 0), 0.0), 1e9), 2)
    except ValueError:
        abort(400)
    db.set_setting("fees_remind_at", at)
    cur = db.setting("currency", "$") or "$"
    flash("The Dashboard won't remind you about fees." if not at else
          f"The Dashboard reminds you when fees not in the game's bank reach {cur}{at:,.0f}.", "success")
    return redirect(url_for("saves.page"))


@bp.route("/savegame/fees/auto", methods=["POST"])
@login_required(role="owner")
def fees_auto():
    """Turn a slot written by itself at every game save on or off: which=paid the Fees paid slot (once fees reach the
    reminder amount), otherwise the Fees Received slot."""
    on = request.form.get("on") == "1"
    if request.form.get("which") == "balance":
        db.set_setting("save_balance_sync", "1" if on else "0")
        db.audit(user()["id"], "save game", "balance matching " + ("on" if on else "off"))
        flash("The account's balance is matched to the save game again at every game save." if on else
              "The account's balance is no longer matched to the save game. The Fees paid and Fees Received saves "
              "still work.", "success")
    elif request.form.get("which") == "paid":
        db.set_setting("fees_paid_auto", "1" if on else "0")
        flash(f"At every game save, the slot \"{savemoney.FEES_TITLE}\" is written by itself once fees reach the "
              "reminder amount." if on else
              "The Fees paid save is only written when you press Take them out of the save.", "success")
    else:
        db.set_setting("fees_received_auto", "1" if on else "0")
        flash(f"At every game save, the slot \"{savemoney.SETTLE_TITLE}\" is written by itself when Fleet Manager Pro "
              "earned money the game never paid." if on else
              "The Fees Received save is only written when you press Put it in the save.", "success")
    return redirect(url_for("saves.page"))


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
    link = savemoney.main_link(link)
    if not r:
        return f"Linked, but the save couldn't be read: {savemoney._errors.get(link['key']) or 'no saves yet'}."
    cur = db.setting("currency", "$") or "$"
    what = "The company account" if link["account"] == "company" else f"{link['label']}'s bank"
    if link.get("with"):
        what = f"The company account and {link['with_label']}'s My Bank (sharing this save)"
    if abs(r["diff"]) < 0.005:
        return f"Linked. {what} already matches the save ({cur}{r['bank']:,.0f})."
    return (f"Linked. {what} now matches the save \"{r['slot']}\": {cur}{r['bank']:,.0f} "
            f"({'+' if r['diff'] > 0 else '-'}{cur}{abs(r['diff']):,.2f} adjustment).")

