"""Compliance pages: ELD logbook, DVIR, roadside inspections, violations."""
import datetime as _dt
import json
import time

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from . import compliance, db, economy, linked
from .auth import can, login_required, user
from .i18n import tr, tr_word
from .telemetry.service import HUB

bp = Blueprint("comp", __name__)


def _uid_arg():
    a = request.args.get("driver", "") or request.args.get("user", "")
    if a.isdecimal() and db.val("SELECT id FROM users WHERE id=?", (int(a),)):
        return int(a)
    return user()["id"]


def _live_values(uid):
    e = HUB.get(uid)
    return e["frame"]["values"] if e else None


def _live_trailers(uid):
    e = HUB.get(uid)
    return e["frame"].get("trailers") or [] if e else []


def _live_truck(v):
    """The company's own row for the truck the game says is being driven, or None."""
    if not v or not v.get("truck_id"):
        return None
    return db.one("SELECT * FROM trucks WHERE game_truck_id=? AND plate=? AND status NOT IN ('sold','returned')",
                  (v["truck_id"], v["license_plate"]))


def _game(uid):
    """Which game's logbook: ?game=, else the game being driven, else the top-bar choice, else the default."""
    from .auth import game_scope
    a = request.args.get("game", "") if request else ""
    if a in ("ats", "ets2"):
        return a
    v = _live_values(uid)
    if v and v["game"] in ("ats", "ets2"):
        return v["game"]
    return game_scope() or db.setting("default_game", "ats")


DOW = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def game_clock(uid, game=None):
    """(game, in-game minute) for the dashboard calendar: the game's own clock (telemetry game_time_abs) while it's
    being driven, else the latest in-game minute this driver's jobs recorded in that game. None when there's none."""
    game = game or _game(uid)
    v = _live_values(uid)
    if v and v["game"] == game and v.get("game_time_abs"):
        return game, int(v["game_time_abs"])
    m = db.val("SELECT MAX(MAX(COALESCE(game_time_end, 0)), MAX(COALESCE(game_time_start, 0))) FROM jobs "
               "WHERE user_id=? AND COALESCE(game,'ats')=?", (uid, game))
    return (game, int(m)) if m else None


GAME_EPOCH = _dt.date(2024, 1, 1)   # a Monday, like in-game day 0: the save's first day is Jan. 1


def load_deadlines(uid, game, now_min):
    """This driver's load deadlines in this game, soonest first: the game's own for the load under way, and its dispatch
    contract's; for the Owner also the running projects' and the world events' dates (those have "event": starts or ends). {min (in-game), what, by, url, late}; min is None for a contract whose load isn't picked up yet, with
    hours (they start at the pickup)."""
    from . import contracts
    now = contracts._clock(uid, game, {}) or now_min
    out = []
    j = db.one("SELECT id, cargo, destination_city, game_time_deadline FROM jobs WHERE user_id=? AND status='in_progress' AND COALESCE(game,'ats')=? "
               "ORDER BY id DESC LIMIT 1", (uid, game))
    if j and j["game_time_deadline"]:
        out.append({"min": int(j["game_time_deadline"]), "what": f"{j['cargo'] or 'Load'} to {j['destination_city']}", "by": "the game", "url": f"/jobs/{j['id']}"})
    for c in db.q("SELECT c.id, c.cargo, c.destination_city, c.deadline_h, j.game_time_start s FROM contracts c LEFT JOIN jobs j ON j.id=c.job_id "
                  "AND j.status='in_progress' WHERE c.status='assigned' AND c.assigned_user_id=? AND COALESCE(c.game,'ats')=? AND c.deadline_h>0 "
                  "ORDER BY c.id", (uid, game)):
        out.append({"min": int(c["s"] + c["deadline_h"] * 60) if c["s"] else None, "hours": c["deadline_h"],
                    "what": f"{c['cargo'] or 'Load'} to {c['destination_city']}", "by": f"contract #{c['id']}", "url": "/dispatch"})
    if db.val("SELECT role FROM users WHERE id=?", (uid,)) == "owner":      # projects run on the Owner's clock: another driver's calendar shows another date
        from . import bigprojects, worldevents
        out += [{"min": int(now_min + p["to_go"] * 1440), "what": bigprojects.title(p), "by": "the project", "url": f"/projects/{p['id']}"} for p in bigprojects.under_way(game)]
        out += worldevents.dates(game, now_min)
    for d in out:
        d["late"] = d["min"] is not None and d["min"] < now
    return sorted(out, key=lambda d: (d["min"] is None, d["min"] or 0))


def game_calendar(uid, game=None):
    """The in-game calendar. The game has days of the week but no dates, so the save's first day (in-game day 0, a
    Monday) is counted as Jan. 1 and every in-game day after it gets a date ("Sept. 25"), weekday kept. Three weeks
    (last, this, next), Monday first, nothing before the first day. None when no in-game time is known yet.
    {game, live, weekday, weekday_name, date, month, day, time, weeks: [[{d, date, day, today, past, first, due}]],
    due: load_deadlines() with their date}"""
    from .calview import short_date
    gc = game_clock(uid, game)
    if not gc:
        return None
    game, m = gc
    day0 = m // 1440
    wd = day0 % 7
    first = day0 - wd - 7
    due = load_deadlines(uid, game, m)
    for x in due:
        if x["min"] is not None:
            t = x["min"]
            x["when"] = f"{DOW[t // 1440 % 7][:3]}, {short_date(GAME_EPOCH + _dt.timedelta(days=t // 1440))}"
            x["time"] = f"{(t % 1440) // 60:02d}:{t % 60:02d}"
    weeks = []
    for w in range(3):
        row = []
        for n in range(first + 7 * w, first + 7 * w + 7):
            dt = GAME_EPOCH + _dt.timedelta(days=n) if n >= 0 else None
            row.append({"day": n + 1 if dt else None, "d": dt.day if dt else None, "date": short_date(dt) if dt else "",
                        "today": n == day0, "past": n < day0, "first": bool(dt and dt.day == 1),
                        "due": [x for x in due if x["min"] is not None and x["min"] // 1440 == n]})
        if any(c["day"] for c in row):
            weeks.append(row)
    today = GAME_EPOCH + _dt.timedelta(days=day0)
    v = _live_values(uid)
    return {"game": game, "live": bool(v and v["game"] == game and v.get("game_time_abs")), "weekday": wd,
            "weekday_name": DOW[wd], "date": short_date(today), "month": today.strftime("%B"), "day": day0 + 1,
            "time": f"{(m % 1440) // 60:02d}:{m % 60:02d}", "weeks": weeks, "due": due}


def _now_min(uid, game=None):
    game = game or _game(uid)
    v = _live_values(uid)
    if v and v["game"] == game and v.get("game_time_abs"):
        return compliance.log_min(uid, game, v["game_time_abs"])
    return compliance.last_game_min(uid, game)


@bp.route("/compliance")
@login_required
def page():
    uid = _uid_arg()
    who = db.one("SELECT id, display_name, color FROM users WHERE id=?", (uid,))
    tab = request.args.get("tab", "logbook")
    game = _game(uid)
    now_min = _now_min(uid, game)
    ctx = {"tab": tab, "who": who, "linked_to": linked.status(uid, {"logbook": "hos"}.get(tab, "dvir")) if tab in ("logbook", "dvir", "inspections") and uid == user()["id"] else None, "drivers": db.q("SELECT id, display_name FROM users WHERE status!='removed' ORDER BY display_name"),
           "game": game, "now_min": now_min, "STATUSES": compliance.STATUSES, "RULESETS": compliance.RULESETS,
           "live": bool(_live_values(uid)), "on": switches()}
    if tab == "logbook":
        c = compliance.clocks(uid, now_min, game) if now_min else None
        day = request.args.get("day", "")
        day = int(day) if day.lstrip("-").isdecimal() else ((now_min or 0) // 1440)
        start, end = day * 1440, day * 1440 + 1440
        segs = db.q("SELECT * FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND COALESCE(end_min,start_min) >= ? "
                    "AND start_min < ? ORDER BY start_min, id", (uid, game, start, end))
        bars, totals = [], {k: 0 for k in compliance.STATUSES}
        for s in segs:
            a, b = max(s["start_min"], start), min(s["end_min"] or s["start_min"], end, now_min or end)
            if b > a:
                bars.append({"status": s["status"], "a": a - start, "b": b - start, "note": s["note"], "auto": s["auto"],
                             "sim": bool(s["sim_rest"])})
                totals[s["status"]] += b - a
        viol = db.q("SELECT * FROM hos_violations WHERE user_id=? AND COALESCE(game,'ats')=? AND game_min BETWEEN ? AND ? "
                    "ORDER BY game_min", (uid, game, start, end))
        ctx.update(clocks=c, day=day, bars=bars, totals=totals, segs=segs, day_viol=viol,
                   holds=compliance.holds(uid, game))
        if request.args.get("part") == "log":              # the page's own refresh, every 15 seconds
            return render_template("_eld_log.html", **ctx) if c else ""
    elif tab == "dvir":
        truck = db.one("SELECT * FROM trucks WHERE assigned_user_id=? AND status NOT IN ('sold','returned') ORDER BY last_seen DESC", (uid,))
        live = _live_values(uid)
        # the truck in the game, else the one they last hauled with in this game, else their own: with the game closed, the
        # assigned one can be a truck they haven't driven for weeks
        truck = _live_truck(live) or db.one("""SELECT t.* FROM jobs j JOIN trucks t ON t.id=j.truck_id WHERE j.user_id=? AND COALESCE(j.game,'ats')=?
                                               AND t.status NOT IN ('sold','returned') ORDER BY j.id DESC LIMIT 1""", (uid, game)) or truck
        trucks = db.q("SELECT * FROM trucks WHERE status NOT IN ('sold','returned') ORDER BY brand")
        from . import trailer_wear
        tracker = HUB.trackers.get(uid) if live else None
        trailer = trailer_wear.hooked(tracker.trailer) if tracker else None
        driving = _live_truck(live)
        before = compliance.pretrip_wear(uid, driving["id"], game) if driving else None
        ctx.update(groups=compliance.DVIR_GROUPS, soft=compliance.DVIR_SOFT, truck=truck,
                   hints=compliance.telemetry_hints(live, _live_trailers(uid), before), trucks=trucks,
                   papers={t: [tr(x) for x in compliance.paper_problems(uid, t or None, trailer)] for t in [0] + [t["id"] for t in trucks]},
                   rows=db.q("""SELECT d.*, u.display_name, t.brand, t.model, t.plate FROM dvirs d
                                JOIN users u ON u.id=d.user_id LEFT JOIN trucks t ON t.id=d.truck_id
                                ORDER BY d.created_at DESC LIMIT 60"""),
                   pretrip_ok=compliance.has_pretrip(uid, truck["id"] if truck else None, game))
        for r in ctx["rows"]:
            r["reminders"] = compliance.dvir_reminders(json.loads(r["items"]))
    elif tab == "inspections":
        rows = db.q("""SELECT i.*, u.display_name, u.color, t.brand, t.model, t.plate FROM inspections i
                       JOIN users u ON u.id=i.user_id LEFT JOIN trucks t ON t.id=i.truck_id
                       ORDER BY i.created_at DESC LIMIT 100""")
        for r in rows:
            r["findings"] = json.loads(r["findings"])
        stats = db.one("""SELECT COUNT(*) n, SUM(result='passed') passed, SUM(result='oos') oos, COALESCE(SUM(fine),0) fines
                          FROM inspections""")
        ctx.update(rows=rows, stats=stats)
    elif tab == "violations":
        ctx.update(rows=db.q("""SELECT v.*, u.display_name, u.color FROM hos_violations v JOIN users u ON u.id=v.user_id
                                ORDER BY v.created_at DESC LIMIT 200"""))
    return render_template("compliance.html", **ctx)


SWITCHES = (("hos_enabled", "Hours of Service (ELD logbook)"), ("dvir_required", "DVIR pre-trip inspections"),
            ("inspections_enabled", "Roadside inspections"))


def switches():
    return {k: db.setting(k, "1") == "1" for k, _ in SWITCHES}


@bp.route("/compliance/switches", methods=["POST"])
@login_required(role="admin")
def set_switches():
    """Turn Hours of Service, DVIR and roadside inspections on or off (the same switches as Settings > Compliance)."""
    was = switches()
    for k, _ in SWITCHES:
        db.set_setting(k, "1" if request.form.get(k) == "1" else "0")
    now = switches()
    changed = [(k, label) for k, label in SWITCHES if now[k] != was[k]]
    for k, label in changed:
        flash(f"Turned on: {label}." if now[k] else f"Turned off: {label}.", "success")
    if changed:
        db.audit(user()["id"], "settings", "compliance")
    else:
        flash("Nothing changed.", "info")
    return redirect(url_for("comp.page", tab=request.form.get("tab") or None))


@bp.route("/compliance/status", methods=["POST"])
@login_required
def set_status():
    st = request.form.get("status")
    if st not in ("off", "sleeper", "on"):
        abort(400)
    uid = user()["id"]
    v = _live_values(uid)
    if v and abs(v["speed"]) > 1.5:
        flash("You can't change duty status while the truck is moving.", "error")
    else:
        game = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else _game(uid)
        gm = _now_min(uid, game)
        if gm is None:
            flash("No game time yet — drive with telemetry first so the logbook knows the in-game clock.", "error")
        else:
            compliance.set_status(uid, st, gm, request.form.get("note", "")[:120], game)
            HUB.tracker(uid).hos.status = None      # let the live tracker pick the new row up
            raw = v["game_time_abs"] if v and v["game"] == game and v.get("game_time_abs") else gm - compliance.log_offset(uid, game)
            linked.share(uid, "hos", linked.new_id(), None, game, raw, act="status", status=st)
            flash(f"Duty status: {compliance.STATUSES[st]}.", "success")
    return redirect(url_for("comp.page", tab="logbook", game=request.form.get("game") or None))


@bp.route("/compliance/simulate", methods=["POST"])
@login_required
def simulate():
    kind = request.form.get("kind")
    if kind not in ("break", "sleeper", "restart"):
        abort(400)
    uid = user()["id"]
    game = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else _game(uid)
    v = _live_values(uid)
    gm = _now_min(uid, game)
    if v and v["game"] == game and abs(v["speed"]) > 1.5:
        flash("Stop the truck first: a break can't be taken while it's moving.", "error")
    elif gm is None:
        flash("No game time yet — drive with telemetry first so the logbook knows the in-game clock.", "error")
    else:
        before = compliance.log_offset(uid, game)
        length = compliance.simulate_rest(uid, kind, gm, game)
        what = {"break": f"{length}-minute break", "sleeper": f"{length // 60}-hour sleeper berth"}.get(
            kind, f"{length // 60}-hour restart")
        db.audit(uid, "simulated rest", f"{what} ({game.upper()})")
        flash(f"Simulated a {what}: it's in your logbook as {'sleeper-berth' if kind == 'sleeper' else 'off-duty'} "
              f"time, and your logbook clock has moved on by {length // 60}h {length % 60:02d}m."
              + {"restart": " Driving, window and cycle clocks are reset.",
                 "sleeper": " Your driving and on-duty window clocks are reset, and so is the break clock."}.get(
                  kind, " The break clock is reset."), "success")
        _rest_into_game(uid, game, kind, length, v)
        line = db.one("SELECT id, status, link_uuid FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND sim_rest>0 "
                      "ORDER BY id DESC LIMIT 1", (uid, game))
        if line:                                        # their other companies get the same rest, at the same game minute
            saved = db.val("SELECT target FROM rest_saves WHERE log_id=? AND status IN ('pending','preparing')", (line["id"],))
            raw = v["game_time_abs"] if v and v["game"] == game and v.get("game_time_abs") else gm - before
            linked.share(uid, "hos", line["link_uuid"], None, game, raw, act="rest", status=line["status"], length=length, target=saved)
    return redirect(url_for("comp.page", tab="logbook", game=request.form.get("game") or None))


def _rest_into_game(uid, game, kind, length, v):
    """Write the simulated rest into the game's save too (restsave.py), and load it there when the game runs here."""
    from flask import current_app
    from . import restsave, savegame
    if request.form.get("save", "1") != "1":
        return
    log_id = db.val("SELECT MAX(id) FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND sim_rest > 0",
                    (uid, game))
    live = v["game_time_abs"] if v and v["game"] == game and v.get("game_time_abs") else None
    try:
        r = restsave.write(uid, game, log_id, length, kind, live, current_app.config.get("DATA_DIR"),
                           autoload=request.form.get("autoload") == "1")
    except (restsave.RestError, savegame.SaveError) as e:
        flash(f"The game's own clock didn't move: {e}", "info")
        return
    except OSError as e:
        flash(f"Couldn't write the rest save ({e.strerror or e}).", "error")
        return
    t, src = restsave.TITLE, r["source"]
    if r["reason"] == "quicksave":
        msg = ("Switch back to the game: Fleet Manager Pro quick-saves there, makes the rest save from it and loads it "
               f"(Quick load), so the game's clock moves on {length // 60}h {length % 60:02d}m from exactly where you "
               "are. If nothing happens, you get a notification saying what to do.")
    elif r["auto"]:
        msg = ("Switch back to the game: Fleet Manager Pro loads the rest save there by itself (Quick load), and the "
               f"game's clock moves on {length // 60}h {length % 60:02d}m. If nothing happens, load \"{t}\" from the "
               "game's Load menu.")
    elif r["reason"] == "behind" and r["behind"] > 0:
        msg = (f"The rest save is made from \"{src}\", {r['behind'] // 60}h {r['behind'] % 60:02d}m of game time "
               f"behind where you are, so it isn't loaded by itself. To use it anyway, load \"{t}\" from the game's "
               "Load menu. Next time, quick-save in the game right before you simulate.")
    elif r["reason"] == "behind":
        msg = (f"The rest save is made from \"{src}\", {-r['behind'] // 60}h {-r['behind'] % 60:02d}m of game time "
               f"ahead of where you are, so it isn't loaded by itself. To use it anyway, load \"{t}\" from the "
               "game's Load menu.")
    else:
        msg = f"To move the game's clock on too, load \"{t}\" from the game's Load menu (made from \"{src}\")."
    flash(msg, "success" if r["auto"] else "info")


@bp.route("/compliance/dvir", methods=["POST"])
@login_required
def dvir_submit():
    uid = user()["id"]
    kind = request.form.get("kind") if request.form.get("kind") in ("pre", "post") else "pre"
    tid = request.form.get("truck_id", "")
    tid = int(tid) if tid.isdecimal() and db.val("SELECT id FROM trucks WHERE id=?", (int(tid),)) else None
    items, defects = {}, []
    for key, label, _hint in compliance.dvir_items(kind):
        state = request.form.get(f"item_{key}")
        if state not in compliance.dvir_states(key):
            flash("Mark every item, then submit the report.", "error")
            return redirect(url_for("comp.page", tab="dvir"))
        note = request.form.get(f"note_{key}", "").strip()[:200]
        items[key] = {"state": state, "note": note}
        if state == "defect":
            defects.append(f"{label}{': ' + note if note else ''}")
    if request.form.get("signed") != "1":
        flash("Sign the report to submit it.", "error")
        return redirect(url_for("comp.page", tab="dvir"))
    v = _live_values(uid)
    game = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else _game(uid)
    gm = _now_min(uid, game)
    # The load is checked against the truck in the game. A clean pre-trip saved under another truck (two of the same
    # model look alike in the list) would get its driver fined, so it goes to the truck being driven.
    driven = _live_truck(v) if kind == "pre" and v and v["game"] == game else None
    note = ""
    if driven and driven["id"] != tid:
        name = f"{driven['brand']} {driven['model']} {driven['plate']}".strip()
        if defects:                                      # a defect stays with the truck it was reported on
            note = f" You're driving the {name}, which still needs its own pre-trip."
        else:
            tid = driven["id"]
            note = f" It was saved for the {name}, the truck you're driving."
    uuid, live = linked.new_id(), v if v and v["game"] == game else None
    compliance.save_dvir(uid, kind, game, items, tid, gm, (v or {}).get("odometer"),
                         (v or {}).get("source_city" if kind == "pre" else "destination_city", ""), (uuid, None),
                         wear=compliance.wear_now(live, _live_trailers(uid)) if driven and driven["id"] == tid else None)
    simulated = live and getattr(HUB.trackers.get(uid), "demo", False)
    names = [] if simulated else linked.share(uid, "dvir", uuid, tid, game, (live or {}).get("game_time_abs"), trip=kind, items=items)
    if names:
        note += f" It's also on its way to {', '.join(names)}."
    if defects and tid:
        flash(f"{'Pre' if kind == 'pre' else 'Post'}-trip report saved with {len(defects)} defect(s). "
              "The truck is on a maintenance hold until a manager marks it repaired." + note, "error")
    else:
        flash(f"{'Pre' if kind == 'pre' else 'Post'}-trip report saved — no defects. Drive safe!" + note, "success")
    return redirect(url_for("comp.page", tab="dvir"))


@bp.route("/compliance/dvir/<int:did>/repair", methods=["POST"])
@login_required(role="admin")
def dvir_repair(did):
    d = db.one("SELECT * FROM dvirs WHERE id=? AND status='defects'", (did,))
    if not d:
        abort(404)
    cost = economy.dvir_repair_price(d["defects"])     # Settings > Economy; a cost sent with the form is never used
    if d["truck_id"] and db.val("SELECT quick_job FROM trucks WHERE id=?", (d["truck_id"],)):
        cost = 0.0                                     # a quick job's truck: the game fixes it
    db.update("dvirs", did, status="repaired", repaired_at=time.time(), repaired_by=user()["id"])
    if d["truck_id"]:
        db.insert("maintenance", truck_id=d["truck_id"], kind="repair", cost=cost,
                  odometer=db.val("SELECT odometer FROM trucks WHERE id=?", (d["truck_id"],)),
                  notes=f"DVIR #{did} defects repaired: {d['defects'][:200]}", user_id=user()["id"], created_at=time.time())
        if not db.val("SELECT COUNT(*) FROM dvirs WHERE truck_id=? AND status='defects'", (d["truck_id"],), 0):
            db.update("trucks", d["truck_id"], status="active")
        if cost:
            economy.post("maintenance", -cost, f"DVIR #{did} repair")
    db.notify(d["user_id"], f"Defects on DVIR #{did} were repaired — the truck is back in service.", "/compliance?tab=dvir", "success")
    flash("Marked repaired; the truck is back in service.", "success")
    return redirect(url_for("comp.page", tab="dvir"))


@bp.route("/compliance/inspect", methods=["POST"])
@login_required(role="dispatcher")
def inspect_now():
    uid = request.form.get("driver", "")
    uid = int(uid) if uid.isdecimal() else user()["id"]
    v = _live_values(uid)
    if not v:
        flash("That driver has no live telemetry — the inspection needs the truck's current data.", "error")
        return redirect(url_for("comp.page", tab="inspections"))
    from . import trailer_wear
    tr = HUB.tracker(uid)
    lvl = request.form.get("level", "")
    compliance.inspect(uid, v, tr.job_id, tr.truck_id, int(lvl) if lvl in ("1", "2", "3") else None,
                       trailer_wear.hooked(getattr(tr, "trailer", None)))
    return redirect(url_for("comp.page", tab="inspections"))


@bp.route("/api/hos")
@login_required
def api_hos():
    a = request.args.get("user", "")
    uid = int(a) if a.isdecimal() else user()["id"]
    game = _game(uid)
    c = compliance.clocks(uid, _now_min(uid, game), game)
    return jsonify(clocks=c, holds=[tr(x) for x in compliance.holds(uid, game)], statuses={k: tr_word(x) for k, x in compliance.STATUSES.items()})
