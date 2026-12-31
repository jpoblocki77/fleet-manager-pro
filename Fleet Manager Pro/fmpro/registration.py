"""Truck and trailer registration, and permits (2.2.22; trailers and yearly inspections 2.2.45).

Registration: every truck and trailer the company keeps has to be registered every registration_days (default 365)
of game time (gametime.py), for
registration_fee (default 1,500) or trailer_registration_fee (300). The first one is due a full period after it joined
the fleet, or after this rule arrived (settings registration_since and trailer_reg_since, see gametime.backfill). An expired registration is a violation at roadside inspections, fined
registration_fine (750) or trailer_registration_fine (400). Trailers the game lends for a load aren't the company's.

A registration is only sold with a passed inspection from the last inspection_due_days (annualinsp.py; 0 = not needed).

With registration_block on, a driver whose truck (the one they last drove) or trailer (the one they last pulled) has
expired can't be given a load on Dispatch. Off, Dispatch only warns.

Overweight permits: a permit_fee (default 400) permit lets a truck carry heavy loads for permit_days (default 30) real days.
With a valid permit, weigh stations and roadside inspections don't fine the truck for an overweight load.

Registrations and inspections are paid by the driver, or by the company (annualinsp.payer); permits by the company.
The company's are booked to its ledger ("registration", "permits"), the driver's to theirs ("vehicle registration").
All are listed on the Registration & Permits page.
"""
import json
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import annualinsp, db, gametime
from .auth import can, login_required, user

SCHEMA = """
CREATE TABLE IF NOT EXISTS truck_permits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    truck_id INTEGER NOT NULL,
    kind TEXT NOT NULL,              -- 'registration' or 'overweight'
    cost REAL NOT NULL DEFAULT 0,
    starts REAL NOT NULL,
    expires REAL NOT NULL,
    created_by INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_truck_permits ON truck_permits(truck_id, kind, expires);
CREATE TABLE IF NOT EXISTS trailer_permits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trailer_id INTEGER NOT NULL,
    kind TEXT NOT NULL,              -- 'registration'
    cost REAL NOT NULL DEFAULT 0,
    starts REAL NOT NULL,
    expires REAL NOT NULL,
    created_by INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trailer_permits ON trailer_permits(trailer_id, kind, expires);
"""

SOON_DAYS = 30
KINDS = {"registration": "registration", "overweight": "overweight permit"}

bp = Blueprint("registration", __name__)


def init():
    db.conn().executescript(SCHEMA)
    for key in ("registration_since", "trailer_reg_since"):
        if not db.setting(key, ""):
            db.set_setting(key, str(round(time.time())))


def on():
    return db.setting("registration_on", "1") != "0"


def reg_days():
    return max(1.0, db.setting_f("registration_days", 365))


def reg_fee(what="truck"):
    return max(0.0, db.setting_f("registration_fee", 1500) if what == "truck" else db.setting_f("trailer_registration_fee", 300))


def reg_fine(what="truck"):
    return max(0.0, db.setting_f("registration_fine", 750) if what == "truck" else db.setting_f("trailer_registration_fine", 400))


def permit_days():
    return max(1.0, db.setting_f("permit_days", 30))


def permit_fee():
    return max(0.0, db.setting_f("permit_fee", 400))


def last_expiry(vid, what="truck"):
    """The vehicle's game_age when its last registration runs out, or None."""
    return db.val(f"SELECT MAX(COALESCE(p.expires_age, v.game_age+(p.expires-?)/60.0)) FROM {what}_permits p JOIN {what}s v ON v.id=p.{what}_id "  # nosec B608  # 'truck' or 'trailer'
                  f"WHERE p.{what}_id=? AND p.kind='registration'", (time.time(), vid), None)


def reg_status(t, now=None, what="truck"):
    """{'due': the game_age it runs out at, 'days': game days left (negative = expired), 'when': that in words, 'state': 'ok'|'soon'|'expired'} or None when the rule
    is off or it isn't one the company keeps."""
    if not on() or not annualinsp.kept(what, t):
        return None
    due = last_expiry(t["id"], what)
    if due is None:
        due = t["reg_from"] + reg_days() * gametime.DAY
    days = (due - t["game_age"]) / gametime.DAY
    state = "expired" if days < 0 else "soon" if days <= SOON_DAYS else "ok"
    days = math.floor(days)
    return {"due": due, "days": days, "when": gametime.when(days), "state": state}


def expired(vid, now=None, what="truck"):
    if not vid:
        return False
    s = reg_status(annualinsp.row(what, vid), now, what)
    return bool(s and s["state"] == "expired")


def needs_inspection(vid, now=None, what="truck"):
    """True when it can't be registered yet: no passed inspection that still counts."""
    return annualinsp.interval_days() > 0 and not annualinsp.passed_days(vid, what)


def permit_until(truck_id, now=None):
    """When the truck's overweight permit runs out, or None when it has no valid one."""
    if not truck_id:
        return None
    until = db.val("SELECT MAX(expires) FROM truck_permits WHERE truck_id=? AND kind='overweight' AND starts<=?",
                   (truck_id, now or time.time()), None)
    return until if until and until > (now or time.time()) else None


def has_permit(truck_id, now=None):
    return bool(on() and permit_until(truck_id, now))


def _buy(vid, kind, uid, now=None, what="truck"):
    from . import bank, economy, reports
    now = now or time.time()
    t = annualinsp.row(what, vid)
    if not annualinsp.kept(what, t):
        return False, f"That {what} isn't one the company keeps."
    label = annualinsp.label(what, t)
    with bank.lock:                                       # read and paid together: two clicks never pay twice
        if kind == "registration":
            fee, days = reg_fee(what), reg_days()
            s = reg_status(t, now, what)
            until = max(t["game_age"], s["due"] if s else 0) + days * gametime.DAY   # renewing early adds on to the end
            start = now
            if s and s["days"] > SOON_DAYS + 30:
                return False, (f"This {what}'s registration runs out {s['when']}: "
                               "renew it nearer the time.")
            if needs_inspection(vid, now, what):
                return False, f"The {label} needs a passed inspection before it can be registered."
        else:
            fee, days, until = permit_fee(), permit_days(), None
            start = max(now, permit_until(vid, now) or now)
        who = annualinsp.payer(what, t) if kind == "registration" else None
        short = (annualinsp.cant_pay(what, t, fee, f"The {label}'s registration") if kind == "registration" else
                 f"It costs {reports.money_txt(fee)}, more than the company has." if fee and economy.balance() < fee else None)
        if short:
            return False, short
        expires = start + days * 86400
        db.insert(f"{what}_permits", kind=kind, cost=fee, starts=start, expires=expires, expires_age=until,
                  created_by=uid, created_at=now, **{f"{what}_id": vid})
        if kind == "registration":
            annualinsp.charge(what, t, fee, "registration", uid)
        elif fee:
            economy.post("permits", -fee, f"{KINDS[kind].capitalize()} for the {label}")
    runs = (f"runs out {gametime.when(math.floor((until - t['game_age']) / gametime.DAY))}" if until is not None
            else f"runs until {time.strftime('%b %d, %Y', time.localtime(expires))}")
    db.audit(uid, KINDS[kind], f"{what} #{vid} {runs}")
    return True, (f"The {label}'s {KINDS[kind]} {runs}"
                  + (f": {reports.money_txt(fee)} paid by {economy.user_name(who) if who else 'the company'}." if fee else "."))


def renew(vid, uid, now=None, what="truck"):
    return _buy(vid, "registration", uid, now, what)


def buy_permit(truck_id, uid, now=None):
    return _buy(truck_id, "overweight", uid, now)


def rows(now=None, what="truck"):
    """The company's trucks or trailers with reg (reg_status), insp (annualinsp.status), passed (game days its
    last inspection still counts), permit, label, and due: something needs doing."""
    from . import economy
    now = now or time.time()
    out = []
    for t in db.q("SELECT * FROM trucks ORDER BY brand, model" if what == "truck" else "SELECT * FROM trailers ORDER BY name"):
        if not annualinsp.kept(what, t):
            continue
        t["reg"] = reg_status(t, now, what)
        t["insp"] = annualinsp.status(t, now, what)
        t["passed"] = annualinsp.passed_days(t["id"], what)
        t["permit"] = permit_until(t["id"], now) if what == "truck" else None
        t["label"] = annualinsp.label(what, t)
        t["payer"] = annualinsp.payer(what, t)
        t["payer_name"] = economy.user_name(t["payer"]) if t["payer"] else None
        t["reg_due"] = bool(t["reg"] and t["reg"]["state"] != "ok")
        # an inspection is wanted when its year is nearly up, or a registration that's due waits for one
        t["insp_due"] = bool(t["insp"] and (t["insp"]["state"] != "ok" or (t["reg_due"] and not t["passed"])))
        t["due"] = t["reg_due"] or t["insp_due"]
        out.append(t)
    return out


def all_rows(now=None):
    return [(w, t) for w in ("truck", "trailer") for t in rows(now, w)]


def cost_due(items):
    """What inspecting and renewing all that's due costs, when everything passes."""
    return round(sum((annualinsp.price(w) if t["insp_due"] else 0) + (reg_fee(w) if t["reg_due"] else 0) for w, t in items), 2)


def do_due(uid, now=None):
    """Inspect and renew everything that's due. Returns {inspected, renewed, failed: [message], stopped: message or None}."""
    r = {"inspected": 0, "renewed": 0, "failed": [], "stopped": None}
    for what, t in all_rows(now):
        if t["insp_due"]:
            ok, msg = annualinsp.inspect(what, t["id"], uid, now)
            if ok is None and t["payer"] is None and "more than the company has" in msg:
                r["stopped"] = msg
                break
            if not ok:
                r["failed"].append(msg)
                continue
            r["inspected"] += 1
        if t["reg_due"]:
            ok, msg = renew(t["id"], uid, now, what)
            if not ok and t["payer"] is None and "more than the company has" in msg:
                r["stopped"] = msg
                break
            if not ok:                               # this driver can't pay: carry on with the others
                r["failed"].append(msg)
                continue
            r["renewed"] += 1
    return r


def dispatch_notes(uid, game=None, now=None):
    """What's expired on the truck this driver last drove and the trailer they last pulled, one line each."""
    if not on():
        return []
    out = []
    t = db.one("SELECT * FROM trucks WHERE assigned_user_id=? AND status NOT IN ('sold','returned') AND COALESCE(quick_job,0)=0 "
               "AND (? IS NULL OR game IS NULL OR game='' OR game=?) ORDER BY COALESCE(last_seen,0) DESC, id DESC LIMIT 1",
               (uid, game, game))
    r = db.one("SELECT * FROM trailers WHERE wear_user=? AND status NOT IN ('sold','returned') "
               "AND (? IS NULL OR COALESCE(wear_game,'')='' OR wear_game=?) ORDER BY COALESCE(last_seen,0) DESC, id DESC LIMIT 1",
               (uid, game, game))
    for what, v in (("truck", t), ("trailer", r)):
        s = reg_status(v, now, what) if v else None
        if s and s["state"] == "expired":
            out.append(f"The registration of the {annualinsp.label(what, v)}{' trailer' if what == 'trailer' else ''} has expired: "
                       "renew it on Registration & Permits")
    return out


def blocking():
    return on() and db.setting("registration_block", "0") == "1"


def holds(uid, game=None):
    """dispatch_notes when they stop a driver being given a load, else []."""
    return dispatch_notes(uid, game) if blocking() else []


def remind(now=None):
    """Daily, from the background loop: tell the Owner and Managers once about what has run out or runs out soon."""
    if not on():
        return
    now = now or time.time()
    due = [(w, t) for w, t in all_rows(now) if t["due"]]
    _remind_drivers(due)
    key = ",".join(f"{'t' if w == 'trailer' else ''}{t['id']}:{t['reg']['state'] if t['reg'] else ''}"
                   f"{':' + t['insp']['state'] if t['insp'] and t['insp']['state'] != 'ok' else ''}" for w, t in due)
    if not due or key == db.setting("registration_reminded", ""):
        return
    db.set_setting("registration_reminded", key)
    n_exp = sum(1 for _w, t in due if t["reg"] and t["reg"]["state"] == "expired")
    n_soon = sum(1 for _w, t in due if t["reg"] and t["reg"]["state"] == "soon")
    n_insp = sum(1 for _w, t in due if t["insp_due"])
    said = [f"{n} {text}" for n, text in ((n_exp, "registration(s) have expired"),
                                          (n_soon, f"registration(s) run out within {SOON_DAYS} game days"),
                                          (n_insp, "truck(s) and trailer(s) need their yearly inspection")) if n]
    text = f"📄 {', '.join(said)}. See to them on the Registration & Permits page."
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(r["id"], text, "/registration", "warning" if n_exp else "info")


def _remind_drivers(due):
    """Tell each driver who pays, once per change, what of theirs is due. Managers get the list in remind()."""
    try:
        told = json.loads(db.setting("registration_told", "") or "{}")
    except ValueError:
        told = {}
    mine = {}
    for w, t in due:
        if t["payer"]:
            mine.setdefault(str(t["payer"]), []).append((w, t))
    keys = {}
    for uid, items in mine.items():
        keys[uid] = ",".join(f"{w}{t['id']}:{t['reg']['state']}:{int(t['insp_due'])}" for w, t in items)
        if keys[uid] != told.get(uid):
            db.notify(int(uid), "📄 Your " + ", ".join(t["label"] for _w, t in items) + (" need" if len(items) > 1 else " needs")
                      + " a yearly inspection or a new registration. See to it on Registration & Permits.", "/registration", "warning")
    if keys != told:
        db.set_setting("registration_told", json.dumps(keys))


def history(limit=20):
    """The latest registrations, permits and inspections: [{at, what, name, cost, until}]."""
    out = []
    for w in ("truck", "trailer"):
        for p in db.q(f"SELECT v.*, p.kind pkind, p.expires, p.created_at at, p.cost paid, p.link_from FROM {w}_permits p JOIN {w}s v ON v.id=p.{w}_id "  # nosec B608  # 'truck' or 'trailer'
                      "ORDER BY p.created_at DESC LIMIT ?", (limit,)):
            out.append({"at": p["at"], "what": KINDS[p["pkind"]].capitalize(), "name": annualinsp.label(w, p), "cost": p["paid"],
                        "until": p["expires"] if p["pkind"] == "overweight" else None, "bad": False, "note": "", "link_from": p["link_from"]})
        for m in db.q(f"SELECT m.kind mkind, m.cost+COALESCE(m.driver_paid,0) mcost, m.notes mnotes, m.created_at at, m.link_from, v.* FROM maintenance m JOIN {w}s v ON v.id=m.{w}_id "  # nosec B608  # as above
                      "WHERE m.kind IN ('inspection', ?) ORDER BY m.created_at DESC LIMIT ?", (annualinsp.FAILED, limit)):
            bad = m["mkind"] == annualinsp.FAILED
            out.append({"at": m["at"], "what": "Inspection failed" if bad else "Inspection passed", "name": annualinsp.label(w, m),
                        "cost": m["mcost"], "until": None, "bad": bad, "note": m["mnotes"] if bad else "", "link_from": m["link_from"]})
    return sorted(out, key=lambda r: -r["at"])[:limit]


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/registration")
@login_required
def page():
    now = time.time()
    items = {w: rows(now, w) for w in ("truck", "trailer")}
    due = [(w, t) for w in items for t in items[w] if t["due"]]
    return render_template("registration.html", items=items, on=on(), days=reg_days(), insp_days=annualinsp.interval_days(),
                           fee={w: reg_fee(w) for w in items}, fine={w: reg_fine(w) for w in items},
                           insp_fee={w: annualinsp.price(w) for w in items}, pfee=permit_fee(), pdays=permit_days(),
                           soon_days=SOON_DAYS, due=due, cost_due=cost_due(due), blocking=blocking(), history=history(),
                           spent=db.val("SELECT COALESCE(-SUM(amount),0) FROM ledger WHERE category IN ('registration','permits',"
                                        "'vehicle registration') AND created_at>=?", (now - 365 * 86400,), 0),
                           driver_pays=db.setting("registration_driver_pays", "1") != "0")


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("registration.page"))


def _must(what, vid):
    """The vehicle exists, and this member may see to it: a Manager, or the driver who pays for it."""
    t = annualinsp.row(what, vid)
    if not can("admin") and not (t and annualinsp.payer(what, t) == user()["id"]):
        abort(403)
    if not t:
        abort(404)


@bp.route("/registration/<int:tid>/renew", methods=["POST"])
@login_required
def renew_view(tid):
    _must("truck", tid)
    return _back(*renew(tid, user()["id"]))


@bp.route("/registration/trailer/<int:tid>/renew", methods=["POST"])
@login_required
def renew_trailer_view(tid):
    _must("trailer", tid)
    return _back(*renew(tid, user()["id"], what="trailer"))


@bp.route("/registration/<int:tid>/inspect", methods=["POST"])
@login_required
def inspect_view(tid):
    _must("truck", tid)
    return _back(*annualinsp.inspect("truck", tid, user()["id"]))


@bp.route("/registration/trailer/<int:tid>/inspect", methods=["POST"])
@login_required
def inspect_trailer_view(tid):
    _must("trailer", tid)
    return _back(*annualinsp.inspect("trailer", tid, user()["id"]))


@bp.route("/registration/<int:tid>/permit", methods=["POST"])
@login_required(role="admin")
def permit_view(tid):
    _must("truck", tid)
    return _back(*buy_permit(tid, user()["id"]))


@bp.route("/registration/renew-due", methods=["POST"])
@login_required(role="admin")
def renew_due_view():
    r = do_due(user()["id"])
    for msg in r["failed"]:
        flash(msg, "error")
    did = f"{r['inspected']} inspection(s) passed and {r['renewed']} registration(s) renewed"
    if r["stopped"]:
        return _back(False, f"{did}, then stopped: {r['stopped']}")
    if not (r["inspected"] or r["renewed"] or r["failed"]):
        return _back(False, "Nothing is due.")
    return _back(not r["failed"], did + (f"; {len(r['failed'])} still to see to." if r["failed"] else "."))
