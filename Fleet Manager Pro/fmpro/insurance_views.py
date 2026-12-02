"""Insurance page: the Owner sets the company's repair insurance per game, and Install mod puts it into the game's
mod folder on this PC. Any member can download the same mod for their own PC."""
from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for

from . import db, insurance, savemoney
from .auth import login_required, user

bp = Blueprint("insurance", __name__)
NAMES = {"ats": "American Truck Simulator", "ets2": "Euro Truck Simulator 2"}


def policy(game):
    """The saved policy for a game: (deductible, share 0..1, adjust); the game's defaults when none is saved."""
    raw = (db.setting(f"insurance_{game}", "") or "").split("|")
    try:
        return insurance.clean_policy(raw[0], float(raw[1]) * 100, raw[2] == "1")
    except (IndexError, ValueError, insurance.InsuranceError):
        ded, pct, adj = insurance.PRESETS["game"]
        return ded, pct / 100, adj


def _game():
    g = request.values.get("game", "")
    if g not in insurance.GAMES:
        abort(400)
    return g


def _bases():
    return current_app.config.get("SAVE_DIRS")


@bp.route("/insurance")
@login_required
def page():
    games = []
    from . import savegame
    links = savemoney.links()
    for g in insurance.GAMES:
        ded, share, adj = policy(g)
        saves, seen = [], set()
        for link in links:                         # what each linked profile's newest save has now
            if link.get("game") != g or link["profile"] in seen:
                continue
            seen.add(link["profile"])
            d = savemoney.save_details(link)
            if not d.get("error"):
                saves.append({"label": savegame._profile_name(link["profile"]), "deductible": d.get("deductible"),
                              "share": d.get("coinsurance"), "slot": d.get("slot")})
        games.append({"id": g, "name": NAMES[g], "ded": ded, "share": share, "adjust": adj,
                      "installed": insurance.installed(g, _bases()), "has_docs": bool(insurance.mod_dirs(g, _bases())),
                      "saves": saves})
    return render_template("insurance.html", games=games, presets=insurance.PRESETS)


def _form_policy():
    preset = request.form.get("preset", "")
    if preset:
        if preset not in insurance.PRESETS:
            abort(400)
        ded, pct, adj = insurance.PRESETS[preset]
        return insurance.clean_policy(ded, pct, adj)
    return insurance.clean_policy(request.form.get("deductible", ""), request.form.get("share", ""),
                                  request.form.get("adjust") == "1")


@bp.route("/insurance/install", methods=["POST"])
@login_required(role="owner")
def install():
    """Save the policy and write the mod into the game's mod folder(s) on this PC."""
    game = _game()
    back = redirect(url_for("insurance.page") + f"#{game}")
    try:
        ded, share, adj = _form_policy()
        data, _values = insurance.build_mod(game, ded, share, adj, db.setting("company_name", "") or "")
        paths = insurance.install(game, data, _bases())
        db.set_setting(f"insurance_{game}", f"{ded}|{share}|{int(adj)}")    # once it's in the game
    except insurance.InsuranceError as e:
        flash(str(e), "error")
        return back
    except OSError as e:
        flash(f"Couldn't write the mod ({e.strerror or e}).", "error")
        return back
    cur = db.setting("currency", "$") or "$"
    db.audit(user()["id"], "insurance", f"{game} mod installed: deductible {cur}{ded:,}, share {share * 100:g}%"
             + (", follows driving record" if adj else ", fixed"))
    flash(f"Installed the insurance mod for {NAMES[game]} ({paths[0]}). In the game open Mod Manager, enable "
          "\"Insurance\" and confirm. Start a new delivery for the change to show in the game.", "success")
    return back


@bp.route("/insurance/remove", methods=["POST"])
@login_required(role="owner")
def remove():
    game = _game()
    try:
        gone = insurance.remove(game, _bases())
    except OSError as e:
        flash(f"Couldn't remove the mod ({e.strerror or e}).", "error")
        return redirect(url_for("insurance.page") + f"#{game}")
    if gone:
        db.audit(user()["id"], "insurance", f"{game} mod removed")
        flash(f"Removed the insurance mod from {NAMES[game]}. The game goes back to its own insurance rules.", "success")
    else:
        flash("The insurance mod wasn't installed.", "info")
    return redirect(url_for("insurance.page") + f"#{game}")


@bp.route("/insurance/download/<game>")
@login_required
def download(game):
    """The company's mod as a file, for a driver to put in their own game's mod folder."""
    if game not in insurance.GAMES:
        abort(404)
    ded, share, adj = policy(game)
    data, _values = insurance.build_mod(game, ded, share, adj, db.setting("company_name", "") or "")
    return Response(data, mimetype="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{insurance.MOD_FILE}"', "Cache-Control": "no-store"})
