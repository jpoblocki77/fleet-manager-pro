"""The crew: computer-run drivers who work for the company in trucks nobody else drives.

They aren't members (no login, no Logbook, no leaderboard) and not the drivers hired in the game, which live in the save.

* POOL applicants a week. Each has a skill (1-5), a wage they want and at most one strength.
* The crew can be START drivers, PER_TERMINAL more for every open terminal after the first, MOST at the most.
* A driver needs a truck of the company's own that no member, no other crew driver and none of the game's hired drivers
  uses. Their home is that truck's terminal; a truck without one is given one on the way.
* Wages: every driver is paid for each full week since they were hired, and for the days worked when they leave. Nothing
  runs up while the crew is off in Settings.

* They find loads by themselves (crewtrips.py). Trouble on the road, courses, mood, quitting and rivals' offers are in
  crewlife.py. How they're doing (the Fleet Map, results, the daily summary) is in crewreport.py.

A truck that's sold, returned or given to a member is taken off its crew driver by tidy()."""
import logging
import random
import time

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from . import bank, crewlife, crewreport, crewtrips, db
from .i18n import tr, tr_word
from .auth import can, game_scope, game_sql, login_required, user

log = logging.getLogger("fmpro.crew")
bp = Blueprint("crew", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS crew (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, skill INTEGER NOT NULL, strength TEXT NOT NULL DEFAULT '', wage REAL NOT NULL,
    truck_id INTEGER, hired_at REAL NOT NULL, paid_to REAL NOT NULL, left_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS crew_truck ON crew(truck_id) WHERE left_at IS NULL AND truck_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS crew_pool (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, skill INTEGER NOT NULL, strength TEXT NOT NULL DEFAULT '', ask REAL NOT NULL);
"""
DAY = 86400
WEEK = 7 * DAY
POOL = 8
ROWS = 25                                                   # recent loads on the page
START, PER_TERMINAL, MOST = 3, 2, 15
SKILLS = {1: "Trainee", 2: "Driver", 3: "Skilled", 4: "Senior", 5: "Road master"}
PAY = {1: 0.8, 2: 1.0, 3: 1.25, 4: 1.5, 5: 1.8}            # x the wage in Settings, which is a level-2 driver's
STRENGTHS = {"long": "Long trips", "tank": "Tankers", "cold": "Cold cargo", "careful": "Careful driving"}


def init():
    db.conn().executescript(SCHEMA)
    crewtrips.init()
    crewreport.init()
    db.conn().commit()


def on():
    return db.setting("crew_on", "0") == "1"


def drivers():
    return db.q("SELECT * FROM crew WHERE left_at IS NULL ORDER BY hired_at, id")


def _driver(cid):
    return db.one("SELECT * FROM crew WHERE id=? AND left_at IS NULL", (cid,))


def room():
    """How many crew drivers the company can have."""
    from . import terminals
    n = len(terminals.open_terminals()) if terminals.on() else 0
    return min(MOST, START + PER_TERMINAL * max(0, n - 1))


def _tell(text, kind="info"):
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(r["id"], text, "/crew", kind)


# ------------------------------------------------------------------------------------------------ hiring
def pool(now=None):
    """This week's applicants (a new list every week). They ask for a wage by their skill, some a little more or less."""
    from . import rivals, shop
    wk = rivals.week_key(now)
    with bank.lock:
        if db.setting("crew_pool_week", "") != wk:
            rng = random.Random()                    # nosec B311  # game applicants, not security
            taken = {r["name"] for r in db.q("SELECT name FROM crew WHERE left_at IS NULL UNION SELECT name FROM mechanics WHERE fired_at IS NULL")}
            names = [n for n in (f"{a} {b}" for a in shop._FIRST for b in shop._LAST) if n not in taken]
            skills = [1, 2, 3] + rng.choices((1, 2, 3, 4, 5), weights=(25, 32, 25, 13, 5), k=POOL - 3)
            strong = list(STRENGTHS) + rng.choices([*STRENGTHS, "", ""], k=POOL - len(STRENGTHS))
            rng.shuffle(strong)
            db.ex("DELETE FROM crew_pool")
            for name, skill, s in zip(rng.sample(names, POOL), skills, strong):
                db.insert("crew_pool", name=name, skill=skill, strength=s, ask=round(PAY[skill] * rng.uniform(.92, 1.1), 3))
            db.set_setting("crew_pool_week", wk)
    base = db.setting_f("crew_wage", 1500)
    return [dict(c, wage=round(base * c["ask"], -1)) for c in db.q("SELECT * FROM crew_pool ORDER BY skill DESC, id")]


def hire(uid, cand, now=None):
    from . import bankruptcy, reports
    now = now or time.time()
    with bank.lock:
        if not on():
            return False, "The crew is off in Settings."
        c = next((x for x in pool(now) if str(x["id"]) == str(cand or "")), None)
        if not c:
            return False, "Pick someone from this week's list."
        if len(drivers()) >= room():
            return False, f"The crew is full with {room()} drivers. Every terminal after the first makes room for {PER_TERMINAL} more."
        if bankruptcy.blocked("hire a crew driver"):
            return False, bankruptcy.blocked("hire a crew driver")
        db.insert("crew", name=c["name"], skill=c["skill"], strength=c["strength"], wage=c["wage"], hired_at=now, paid_to=now)
        db.ex("DELETE FROM crew_pool WHERE id=?", (c["id"],))
        db.audit(uid, "crew hired", f"{c['name']} (skill {c['skill']}) for {c['wage']:.2f} a week")
    return True, f"{c['name']} joined the crew for {reports.money_txt(c['wage'])} a week. Give them a truck next."


def let_go(uid, cid, now=None):
    from . import crewloads, reports
    now = now or time.time()
    with bank.lock:
        d = _driver(cid)
        if not d:
            return False, "That driver isn't in the crew any more."
        owed = _pay(d, now, last=True)
        dropped = crewtrips.stop(d, now)
        db.update("crew", d["id"], left_at=now, truck_id=None)
        crewloads.loosen()
        db.audit(uid, "crew let go", d["name"])
    return True, f"{d['name']} left the crew." + (f" The days since their last payday cost {reports.money_txt(owed)}." if owed else "") + dropped


# ------------------------------------------------------------------------------------------------ trucks
def _name(t):
    return f"{t['brand']} {t['model']}" + (f" ({t['plate']})" if t["plate"] else "")


def free_trucks():
    """The company's trucks a crew driver can have, with their terminal's name (None: it has no terminal yet)."""
    from . import profitplan
    used = profitplan._hired_plates()
    rows = db.q("""SELECT t.*, x.name home, x.id home_id FROM trucks t LEFT JOIN terminals x ON x.id=t.terminal_id AND x.status='open'
                   WHERE t.status='active' AND t.assigned_user_id IS NULL AND COALESCE(t.quick_job,0)=0
                   AND t.id NOT IN (SELECT truck_id FROM crew WHERE left_at IS NULL AND truck_id IS NOT NULL)
                   ORDER BY x.name IS NULL, x.name, t.brand, t.model, t.id""")
    return [dict(t, label=_name(t)) for t in rows if (t["plate"] or "").replace(" ", "").upper() not in used]


def give(uid, cid, truck_id, tid=0):
    """Give a crew driver a truck. One with no terminal goes to terminal tid."""
    from . import terminals
    with bank.lock:
        d = _driver(cid)
        if not on():
            return False, "The crew is off in Settings."
        if not d:
            return False, "That driver isn't in the crew any more."
        t = next((x for x in free_trucks() if str(x["id"]) == str(truck_id or "")), None)
        if not t:
            return False, "Pick a truck nobody else drives."
        note = ""
        if not t["home_id"]:
            home = next((x for x in terminals.open_terminals() if str(x["id"]) == str(tid or "")), None)
            if not home:
                return False, f"The {t['label']} has no home terminal yet. Pick one for it." if terminals.open_terminals() else "Crew drivers work from a terminal. Open one first."
            ok, note = terminals.assign("truck", t["id"], home["id"], uid)
            if not ok:
                return False, note
            note, t["home"] = note.replace("Home terminal saved.", ""), home["name"]
        note += crewtrips.stop(d)
        db.update("crew", d["id"], truck_id=t["id"], at_key="", at_name="", wait="", free_at=max(d["free_at"], time.time()))
        db.audit(uid, "crew truck", f"{d['name']}: truck #{t['id']}")
    return True, f"{d['name']} drives the {t['label']} from {t['home']} now, and looks for a load in the next few minutes.{note}"


def take(uid, cid):
    with bank.lock:
        d = _driver(cid)
        if not d or not d["truck_id"]:
            return False, "That driver has no truck."
        dropped = crewtrips.stop(d)
        db.update("crew", d["id"], truck_id=None)
        db.audit(uid, "crew truck", f"{d['name']}: none")
    return True, f"{d['name']} has no truck now.{dropped}"


def tidy():
    """A truck that left the fleet, or that a member drives now, isn't the crew driver's any more."""
    from . import crewloads
    crewloads.loosen()
    with bank.lock:
        for r in db.q("""SELECT c.id, c.name, t.brand, t.model, t.plate, t.status FROM crew c LEFT JOIN trucks t ON t.id=c.truck_id
                         WHERE c.left_at IS NULL AND c.truck_id IS NOT NULL
                         AND (t.id IS NULL OR t.status IN ('sold','returned') OR t.assigned_user_id IS NOT NULL)"""):
            dropped = crewtrips.stop(_driver(r["id"]))
            db.update("crew", r["id"], truck_id=None)
            what = "is gone" if not r["brand"] else f"({_name(r)}) " + ("left the fleet" if r["status"] in ("sold", "returned") else "has another driver now")
            _tell(f"🚚 {r['name']}'s truck {what}. Give them another one.{dropped}", "warn")


# ------------------------------------------------------------------------------------------------ wages
def _pay(d, now, last=False):
    """Pay a driver's full weeks up to now; the days of a week that isn't over too when it's their last. Returns the amount."""
    from . import economy
    weeks = max(0.0, (now - d["paid_to"]) / WEEK)
    weeks = weeks if last else int(weeks)
    amount = round(d["wage"] * weeks, 2)
    if weeks and not last:
        crewlife.week(d, weeks)
    if weeks:
        crewreport.paid(d, amount, d["paid_to"], d["paid_to"] + weeks * WEEK)
        db.update("crew", d["id"], paid_to=d["paid_to"] + weeks * WEEK)
        economy.post("crew wages", -amount, f"{d['name']}, " + ("last days" if last else "1 week" if weeks == 1 else f"{weeks} weeks"))
    return amount


def wages_due(a, b):
    """[(when, driver, amount)] of the weekly wages in [a, b), with any already late."""
    out = []
    for d in drivers() if on() else []:
        t = d["paid_to"] + WEEK
        while t < b:
            out.append((t, d, d["wage"]))
            t += WEEK
    return out


def process(now=None):
    """From the background loop."""
    now = now or time.time()
    if not on():
        db.ex("UPDATE crew SET paid_to=? WHERE left_at IS NULL AND paid_to<?", (now, now))      # nothing runs up while it's off
        crewtrips.pause(now)
        return
    crewtrips.resume(now)
    tidy()
    crewtrips.process(now)
    with bank.lock:
        for d in drivers():
            _pay(d, now)
    crewlife.process(now)
    crewreport.daily(now)


# ------------------------------------------------------------------------------------------------ page
@bp.route("/crew")
@login_required
def page():
    from . import eventcrew, terminals, worldevents
    tidy()
    gw, ga = game_sql("t.game")                     # with one game picked, the drivers in the other one's trucks are left out
    rows = db.q("""SELECT c.*, t.brand, t.model, t.plate, t.status truck_status, t.game, x.name home, x.city FROM crew c
                   LEFT JOIN trucks t ON t.id=c.truck_id LEFT JOIN terminals x ON x.id=t.terminal_id AND x.status='open'
                   WHERE c.left_at IS NULL AND (c.truck_id IS NULL OR (1=1""" + gw + ")) ORDER BY c.hired_at, c.id", ga)      # nosec B608  # fixed text
    for r in rows:
        r["label"] = _name(r) if r["brand"] else ""
        r["payday"] = r["paid_to"] + WEEK
        r["trip"], r["wait"] = crewtrips.current(r["id"]), crewtrips.waiting(r)
        r["event"] = eventcrew.on_trip(r["trip"])
        r["given"] = db.q("SELECT id, cargo, destination_city FROM contracts WHERE crew_id=? AND status='assigned' AND id!=? ORDER BY crew_at, id", (r["id"], (r["trip"] or {}).get("contract_id") or 0))
        r["week"] = crewtrips.made(r["id"])
        r["feel"], r["why"] = crewlife.feel(r)
        r["train"] = crewlife.price(r["skill"]) if r["skill"] < crewlife.TOP and not r["course"] else 0
    boss = user()["role"] in ("owner", "admin") and on()
    events = [dict(e, crew_view=v) for e in worldevents.live(game_scope() or None) for v in [eventcrew.of(e)] if v and v["options"]] if on() else []
    everyone, see = drivers(), can("dispatcher")
    days = 30 if request.args.get("days") == "30" else 7
    result = crewreport.total(time.time() - days * DAY, time.time() + 1) if see else None
    return render_template("crew.html", rows=rows, events=events, on=on(), pool=pool() if boss else [], trucks=free_trucks() if boss else [], homes=terminals.open_terminals(),
                           total=len(everyone), room=room(), wages=sum(d["wage"] for d in everyone), idle=sum(1 for d in everyone if not d["truck_id"]), made=sum(crewtrips.made(d["id"]) for d in everyone), trips=crewtrips.recent(ROWS), now=time.time(),
                           result=result, days=days, poor=crewreport.poor_trucks(game=game_scope()) if see and on() else [], SKILLS=SKILLS, STRENGTHS=STRENGTHS, PER_TERMINAL=PER_TERMINAL, MOST=MOST, WHAT=crewlife.WHAT, COURSE=crewlife.COURSE, LATE=crewlife.LATE)


@bp.route("/crew/map")
@login_required
def map_view():
    """The crew's trucks for the Fleet Map (every 30 seconds while it's open)."""
    game = request.args.get("game")
    if game not in ("ats", "ets2"):
        game = game_scope() or db.setting("default_game", "ats")
    rows = crewreport.on_map(game)
    for r in rows:                                         # drawn by a script, so it's translated here
        r["text"], r["cargo"] = tr(r["text"]), tr_word(r.get("cargo", ""))
        r["trouble"] = ": ".join(tr_word(x) for x in r.get("trouble", "").split(": ", 1))
    return jsonify(crew=rows)


@bp.route("/crew/<any(hire, truck, take, leave, train, raise, match):what>", methods=["POST"])
@login_required(role="admin")
def act_view(what):
    f, uid = request.form, user()["id"]
    if what == "hire":
        ok, msg = hire(uid, f.get("cand"))
    else:
        cid = f.get("driver") or ""
        if not cid.isdecimal() or not db.val("SELECT 1 FROM crew WHERE id=?", (cid[:9],)):
            abort(404)
        ok, msg = give(uid, cid, f.get("truck"), f.get("home")) if what == "truck" else {"take": take, "leave": let_go, "train": crewlife.train, "raise": crewlife.raise_wage, "match": crewlife.match}[what](uid, cid)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("crew.page"))
