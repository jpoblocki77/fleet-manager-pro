"""The Talk to Dispatch page (Driving > Talk to Dispatch): pick the button and microphone, switch it on, see what was heard.

The microphone and the button are this PC's, so everything here works only in a browser on this PC, for the driver
whose truck this PC tracks or for a Manager. Nobody on the network can listen in."""
from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for

from . import talk, talksetup
from .auth import can, login_required, user
from .i18n import tr

bp = Blueprint("talk", __name__)


def _button(b):
    name = talk.button_name(b)
    return tr("Wheel button {0}").format(name.rsplit(" ", 1)[1]) if b.startswith("joy:") and name else name


def _voice(c):
    """The voice in use: a Piper voice's name, or 'windows'."""
    v = talk.voice_file(c)
    return v[1].replace("\\", "/").rsplit("/", 1)[1][:-5] if v else "windows"


def _mine():
    from .pages import _from_this_pc
    from .telemetry.service import local_user
    return _from_this_pc() and (local_user() == user()["id"] or can("admin"))


@bp.route("/talk")
@login_required
def page():
    return _show(request.args.get("who"))


def _show(who=None, name="", text=""):
    """The page, with one personality open in the editor ("new" for an empty one)."""
    c, mine = talk.cfg(), _mine()
    exe, model = talk.tools(c["folder"]) if mine else (None, None)
    people = talk.people()
    if who != "new":
        who = who if talk.exists(who) else c["persona"] if talk.exists(c["persona"]) else "dispatch"
        name, text = people[who]["name"] if who in people else "", talk.who_is(who)
    return render_template("talk.html", who=who, who_text=text, who_name=name, name_max=talk.NAME_MAX, people=people, who_own=who in talk.PERSONAS and text != talk.who_is(who, True), who_max=talk.WHO_MAX, c=c, mine=mine, button=_button(c["button"]), mics=talk.mics() if mine else [],
                           voices=sorted(talk.piper(c["folder"])[1]) if mine else [], voice=_voice(c) if mine else "", have_exe=bool(exe), have_model=bool(model), models=talk.models(c) if mine else None, st=talk.status(),
                           easy=talksetup.choices(c) if mine else None, samples="https://rhasspy.github.io/piper-samples/")


@bp.route("/talk/status")
@login_required
def status():
    if not _mine():
        abort(403)
    s = talk.status()
    if s["problem"]:
        s["problem"] = tr(s["problem"])
    return jsonify(s)


@bp.route("/talk/setup")
@login_required
def setup_status():
    if not _mine():
        abort(403)
    s = talksetup.status()
    if s["problem"]:
        s["problem"] = tr(s["problem"][0]).format(*s["problem"][1:])
    return jsonify(s)


@bp.route("/talk", methods=["POST"])
@login_required
def save():
    if not _mine():
        abort(403)
    f, c = request.form, talk.cfg()
    act = f.get("action")
    if act == "off":
        talk.stop()
        talk.save(on="0")
        flash("Talk to Dispatch is off. The microphone isn't used.", "success")
    elif act == "learn":
        talk.stop()                                     # the old button must not start a recording meanwhile
        b = talk.learn()
        if b:
            talk.save(button=b)
            flash(tr("Talk button: {0}").format(_button(b)), "success")
        else:
            flash("No button was pressed. Try again and press it within 10 seconds.", "error")
        if c["on"] == "1":
            talk.start(current_app._get_current_object())
    elif act == "setup":
        why = talksetup.start(current_app._get_current_object(), f.get("pick_voice", ""), f.get("pick_model", ""))
        if why:
            flash(why, "error")
        return redirect(url_for("talk.page") + "#easy")
    elif act == "setup-stop":
        talksetup.cancel()
        return redirect(url_for("talk.page") + "#easy")
    elif act == "forget":
        talk.forget()
        flash("New conversation started.", "success")
    elif act == "create":
        key, why = talk.create(f.get("name"), f.get("text"))
        if why:                                         # show what was typed again
            flash(why, "error")
            return _show("new", f.get("name", "")[:talk.NAME_MAX], f.get("text", "")[:talk.WHO_MAX])
        flash("Personality created. Pick it under Who answers to talk to it.", "success")
        return redirect(url_for("talk.page", who=key) + "#who")
    elif act == "delete":
        was = talk.cfg()["persona"]
        talk.remove(f.get("who"))
        if talk.cfg()["persona"] != was:
            talk.forget()
            if c["on"] == "1":
                talk.start(current_app._get_current_object())
        flash("Personality deleted.", "success")
        return redirect(url_for("talk.page") + "#who")
    elif act in ("rewrite", "original"):
        who = f.get("who")
        if who in talk.people() and act == "rewrite":
            key, why = talk.create(f.get("name"), f.get("text"), who)
            if key:
                talk.forget()
            flash(why or "Personality saved. It talks that way from the next answer.", "error" if why else "success")
            return redirect(url_for("talk.page", who=who) + "#who")
        if who not in talk.PERSONAS:
            abort(400)
        own = talk.rewrite(who, f.get("text", "") if act == "rewrite" else "")
        talk.forget()                                   # or it goes on in the old style, from what it said before
        flash("Personality saved. It talks that way from the next answer." if own else "The original personality is back.", "success")
        return redirect(url_for("talk.page", who=who) + "#who")
    elif act in ("save", "on", "try"):
        mic, model, port = f.get("mic", ""), f.get("model", "").strip()[:80], f.get("port", "")
        try:
            volume = max(10, min(100, int(f.get("volume", "100"))))
        except ValueError:
            volume = 100
        voice = f.get("voice", "")
        if voice != "windows" and voice not in talk.piper(c["folder"])[1]:
            voice = c["voice"]
        talk.save(persona=f["persona"] if talk.exists(f.get("persona")) else c["persona"], voice=voice, mic=mic if mic in talk.mics() else "", model=model or c["model"], folder=f.get("folder", "").strip().strip('"')[:300],
                  port=port if port.isdecimal() and 0 < int(port) < 65536 else c["port"], volume=volume, beep="1" if f.get("beep") == "1" else "0",
                  wiki="1" if f.get("wiki") == "1" else "0",
                  speak=f["speak"] if f.get("speak") in talk.LEVELS else c["speak"])
        new = talk.cfg()
        if c["on"] == "1" and (new["model"], new["port"]) != (c["model"], c["port"]):
            talk.stop()
            talk.unload(c)
        if act == "on" or c["on"] == "1":
            why = talk.start(current_app._get_current_object())
            talk.save(on="0" if why else "1")
            if why or act != "try":
                flash(why or "Talk to Dispatch is on. Hold your button, ask, and let go.", "error" if why else "success")
        elif act == "save":
            flash("Saved.", "success")
        if act == "try":
            talk.try_voice(talk.cfg())
            flash("Saved. You should hear the voice now.", "success")
    return redirect(url_for("talk.page"))
