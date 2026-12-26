"""Career paths: a ladder of steps for the company's drivers. Each step has goals, and reaching one can come with a pay
raise, trucks that are kept for that step, and the brokers' special (hazmat and oversize) loads.

The app only says who has met the goals for their next step. Nobody moves up until the Owner or a Manager approves it,
and the raise is an ordinary pay raise (payraise.py) that whoever approves can leave out. A trainee starts on the ladder
once they've been promoted to Driver (promotion.py). The level and rank from XP are separate and stay as they are.

Goals for a step: loads delivered and safe distance (loads with under 1% damage and no fines), counted from the driver's
first load; on-time share and average damage over their last 30 loads, so a bad start can be driven off; penalty points
now; and courses and certifications they hold now. A goal of 0 isn't asked for. Neither are points while the licence
system is off, nor courses while Company Growth is off.

A kept truck can't be given to a driver below its step on the Fleet page. The game itself can't be stopped from letting
somebody drive one."""
import logging
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, units
from .auth import can, login_required, role_level, user

bp = Blueprint("careers", __name__)
log = logging.getLogger(__name__)
LAST = 30                    # on time and damage look at this many of the latest loads
MAX_STEPS = 8
MI = 1.609344

SCHEMA = """
CREATE TABLE IF NOT EXISTS career_ranks (
    step INTEGER PRIMARY KEY, name TEXT NOT NULL, loads INTEGER NOT NULL DEFAULT 0, safe_km REAL NOT NULL DEFAULT 0,
    ontime_pct REAL NOT NULL DEFAULT 0, damage_pct REAL NOT NULL DEFAULT 0, max_points INTEGER NOT NULL DEFAULT 0,
    courses TEXT NOT NULL DEFAULT '', certs TEXT NOT NULL DEFAULT '', raise_pct REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS career_moves (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, from_name TEXT NOT NULL, to_name TEXT NOT NULL, up INTEGER NOT NULL DEFAULT 1,
    raise_pct REAL NOT NULL DEFAULT 0, by_id INTEGER, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_career_moves ON career_moves(user_id, created_at);
"""
#          name, loads, safe miles, on time %, damage % at most (0: not asked), points at most (0: not asked), courses, raise %
START = (("Company Driver", 0, 0, 0, 0, 0, "", 0), ("Experienced Driver", 20, 5000, 90, 3, 6, "", 3),
         ("Specialist", 60, 20000, 93, 2, 4, "defensive", 5), ("Lead Driver", 150, 60000, 95, 1.5, 3, "defensive,eco", 5),
         ("Master Driver", 350, 150000, 97, 1, 2, "defensive,eco", 7))


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table, col in (("users", "career_step INTEGER NOT NULL DEFAULT 1"), ("users", "career_told INTEGER NOT NULL DEFAULT 0"),
                       ("trucks", "career_step INTEGER NOT NULL DEFAULT 0")):
        if col.split()[0] not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    c.commit()
    if not db.val("SELECT COUNT(*) FROM career_ranks", (), 0):
        for i, (name, loads, miles, ontime, damage, points, courses, pay) in enumerate(START, 1):
            db.insert("career_ranks", step=i, name=name, loads=loads, safe_km=miles * MI, ontime_pct=ontime, damage_pct=damage,
                      max_points=points, courses=courses, raise_pct=pay)


def on():
    return db.setting("careers_on", "1") != "0"


def ladder():
    """The steps, first to last, with courses and certs as lists."""
    return [dict(r, courses=[x for x in r["courses"].split(",") if x], certs=[x for x in r["certs"].split(",") if x])
            for r in db.q("SELECT * FROM career_ranks ORDER BY step")]


def step_of(u, steps):
    return min(max(1, u["career_step"] or 1), len(steps))


# ------------------------------------------------------------------------------------------------ how far along
def stats(uid):
    """{"loads", "safe_km", "ontime", "damage" (percent, over the last loads), "points" (None: licences are off)}"""
    from . import cdl, streaks
    from .ops import _timing
    jobs = db.q("SELECT cargo_damage, fines, driven_km, planned_km, game_time_deadline, game_time_end, finished_at FROM jobs "
                "WHERE user_id=? AND status='delivered' ORDER BY COALESCE(finished_at, started_at) DESC, id DESC", (uid,))
    last = jobs[:LAST]
    points = None
    if cdl.enabled():
        try:
            points = cdl.info(uid)["used"]
        except Exception:  # noqa: BLE001  # a licence lookup must never break a page
            log.exception("licence points for user #%s", uid)
    return {"loads": len(jobs), "points": points,
            "safe_km": sum(j["driven_km"] or j["planned_km"] or 0 for j in jobs if (j["cargo_damage"] or 0) < streaks.DAMAGE_LIMIT and not j["fines"]),
            "ontime": sum(_timing(j)[0] != "late" for j in last) * 100 / len(last) if last else 0.0,
            "damage": sum(j["cargo_damage"] or 0 for j in last) * 100 / len(last) if last else 0.0}


def goals(rank, uid, s):
    """[{"what", "have", "need", "ok", "pct"}] for reaching a step."""
    from . import drivers, training
    out = []

    def add(what, have, need, ok, pct=None):
        out.append({"what": what, "have": have, "need": need, "ok": bool(ok), "pct": 100 if ok else min(99, int(pct or 0))})
    if rank["loads"]:
        add("Loads delivered", f"{s['loads']:,}", f"{rank['loads']:,}", s["loads"] >= rank["loads"], s["loads"] * 100 / rank["loads"])
    if rank["safe_km"]:
        add("Safe distance", units.dist(s["safe_km"]), units.dist(rank["safe_km"]), s["safe_km"] >= rank["safe_km"] - 0.5, s["safe_km"] * 100 / rank["safe_km"])
    if rank["ontime_pct"]:
        add(f"On time, last {LAST} loads", f"{s['ontime']:.0f}%" if s["loads"] else "—", f"{rank['ontime_pct']:g}% or more",
            s["loads"] and s["ontime"] >= rank["ontime_pct"], s["ontime"] * 100 / rank["ontime_pct"])
    if rank["damage_pct"]:
        add(f"Average damage, last {LAST} loads", f"{s['damage']:.1f}%" if s["loads"] else "—", f"{rank['damage_pct']:g}% or less",
            s["loads"] and s["damage"] <= rank["damage_pct"], rank["damage_pct"] * 100 / s["damage"] if s["loads"] and s["damage"] else 0)
    if rank["max_points"] and s["points"] is not None:
        add("Penalty points", str(s["points"]), f"{rank['max_points']} or fewer", s["points"] <= rank["max_points"])
    if training.on():
        for k in rank["courses"]:
            if k in training.COURSES:
                has = training.has(uid, k)
                add(training.COURSES[k][0], "Held" if has else "Not yet", "Course", has)
    if rank["certs"]:
        held = {r["kind"] for r in drivers.get_certs(uid) if not r["expires_at"] or drivers._days_until(r["expires_at"]) >= 0}
        for k in rank["certs"]:
            add(k, "Held" if k in held else "Not yet", "Certification", k in held)
    return out


def progress(u, steps=None):
    """Where a member is: {"step", "rank", "next" (None at the top), "goals", "ready", "pct"}."""
    steps = steps or ladder()
    n = step_of(u, steps)
    nxt = steps[n] if n < len(steps) else None
    g = goals(nxt, u["id"], stats(u["id"])) if nxt else []
    return {"step": n, "rank": steps[n - 1], "next": nxt, "goals": g, "ready": bool(nxt) and all(x["ok"] for x in g),
            "pct": round(sum(x["pct"] for x in g) / len(g)) if g else 100}


def members():
    return db.q("SELECT id, display_name, role, career_step, color FROM users WHERE status='active' AND role!='trainee' ORDER BY display_name COLLATE NOCASE")


def of(uid):
    """progress() for one member, or None when they aren't on the ladder."""
    u = db.one("SELECT id, role, career_step, status FROM users WHERE id=?", (uid,))
    return progress(u) if on() and u and u["role"] != "trainee" and u["status"] == "active" else None


def check(uid):
    """After each delivery: tell the driver, the Owner and the Managers once that the next step's goals are met."""
    if not on():
        return False
    u = db.one("SELECT id, role, display_name, career_step, career_told FROM users WHERE id=? AND status='active'", (uid,))
    if not u or u["role"] == "trainee":
        return False
    p = progress(u)
    if not p["ready"] or u["career_told"] >= p["step"] + 1:
        return False
    db.update("users", uid, career_told=p["step"] + 1)
    staff = {r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'")}
    for i in staff:
        db.notify(i, f"{u['display_name']} has met the goals for {p['next']['name']}. Approve it on Career Paths.", "/careers", "success")
    if uid not in staff:
        db.notify(uid, f"You've met the goals for {p['next']['name']}! A Manager can approve it now.", "/careers", "success")
    return True


# ------------------------------------------------------------------------------------------------ what a step opens
def special_from():
    return int(db.setting_f("career_special_step", 0))


def special_ok(uid):
    """Whether this member's step lets them deliver the brokers' special loads."""
    need = special_from() if on() else 0
    return need <= 1 or (db.val("SELECT career_step FROM users WHERE id=?", (uid or 0,), 1) or 1) >= need


def truck_block(uid, t):
    """Why this truck can't be given to this member (a sentence), or None when it can."""
    need = (t.get("career_step") or 0) if on() and t else 0
    if need <= 1:
        return None
    u, steps = db.one("SELECT display_name, career_step FROM users WHERE id=?", (uid,)), ladder()
    need = min(need, len(steps))
    if not u or step_of(u, steps) >= need:
        return None
    return f"The {t['brand']} {t['model']} is kept for {steps[need - 1]['name']} and up, and {u['display_name']} is {steps[step_of(u, steps) - 1]['name']}."


# ------------------------------------------------------------------------------------------------ moving up
def may_decide(me, person):
    """The Owner for anyone; a Manager for someone they outrank, never for themself."""
    return me["role"] == "owner" or (can("admin") and me["id"] != person["id"] and role_level(me["role"]) > role_level(person["role"]))


def _move(uid, old, new):
    c = db.conn()
    cur = c.execute("UPDATE users SET career_step=?, career_told=? WHERE id=? AND career_step=?", (new, new, uid, old))
    c.commit()
    return cur.rowcount == 1                                # False: somebody else just moved them


def promote(uid, by, with_raise=True):
    """Move a member who has met the goals up one step. Returns (ok, message)."""
    from . import economy, payraise
    u = db.one("SELECT id, role, display_name, career_step FROM users WHERE id=? AND status='active' AND role!='trainee'", (uid,))
    if not u:
        return False, "That member isn't on the ladder."
    p = progress(u)
    if not p["next"]:
        return False, f"{u['display_name']} is already at the top."
    if not p["ready"]:
        return False, f"{u['display_name']} hasn't met every goal for {p['next']['name']} yet."
    if not _move(uid, u["career_step"], p["step"] + 1):
        return False, f"{u['display_name']} was just moved. Look again."
    pct, extra = p["next"]["raise_pct"] if with_raise else 0, ""
    if pct:
        ok, msg = payraise.give(by, uid, pct, f"Reached {p['next']['name']}")
        extra = f" with a {pct:g}% raise" if ok else f", but without the raise: {msg}"
        pct = pct if ok else 0
    db.insert("career_moves", user_id=uid, from_name=p["rank"]["name"], to_name=p["next"]["name"], up=1, raise_pct=pct, by_id=by, created_at=time.time())
    db.audit(by, "career step", f"{u['display_name']} (#{uid}) {p['rank']['name']} -> {p['next']['name']}{extra}")
    db.notify(uid, f"🎉 Congratulations, you're now {p['next']['name']}!", "/careers", "success")
    economy.webhook("event", f"🎉 **{u['display_name']}** has reached **{p['next']['name']}**!")
    return True, f"{u['display_name']} is now {p['next']['name']}{extra}" + ("" if extra.endswith(".") else ".")


def place(uid, by, step):
    """Put a member on a step by hand, up or down, without a raise: for drivers who were here before the ladder was."""
    steps = ladder()
    u = db.one("SELECT id, display_name, career_step FROM users WHERE id=? AND status='active' AND role!='trainee'", (uid,))
    if not u or not step or not 1 <= step <= len(steps):
        return False, "Pick a member and a step."
    old = step_of(u, steps)
    if old == step:
        return False, f"{u['display_name']} is already on that step."
    if not _move(uid, u["career_step"], step):
        return False, f"{u['display_name']} was just moved. Look again."
    a, b = steps[old - 1]["name"], steps[step - 1]["name"]
    db.insert("career_moves", user_id=uid, from_name=a, to_name=b, up=int(step > old), by_id=by, created_at=time.time())
    db.audit(by, "career step", f"{u['display_name']} (#{uid}) placed: {a} -> {b}")
    db.notify(uid, f"You're now {b} on the career ladder.", "/careers")
    return True, f"{u['display_name']} is now {b}. Their pay hasn't changed."


# ------------------------------------------------------------------------------------------------ pages
def _back(ok, msg, anchor=""):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("careers.page") + anchor)


@bp.route("/careers")
@login_required
def page():
    from . import drivers, payraise, training
    from .roles import pay_rate
    me, steps, admin = user(), ladder(), can("admin")
    if not on() and not admin:
        abort(404)
    team = []
    if admin and on():
        for u in members():
            p = progress(u, steps)
            rate = pay_rate(u["id"])
            up = rate * (p["next"]["raise_pct"] if p["next"] else 0) / 100
            team.append(dict(u, p=p, mine=may_decide(me, u), costs=payraise.weekly_cost(u["id"], rate, rate + up) if p["ready"] and up else 0))
        team.sort(key=lambda r: (not r["p"]["ready"], -r["p"]["step"], -r["p"]["pct"]))
    where = "" if admin else " WHERE m.user_id=?"
    moves = db.q("SELECT m.*, u.display_name, b.display_name by_name FROM career_moves m JOIN users u ON u.id=m.user_id LEFT JOIN users b ON b.id=m.by_id"
                 + where + " ORDER BY m.created_at DESC, m.id DESC LIMIT 30", () if admin else (me["id"],))
    trucks = db.q("SELECT t.id, t.brand, t.model, t.plate, t.career_step, u.display_name driver FROM trucks t LEFT JOIN users u ON u.id=t.assigned_user_id "
                  "WHERE t.status NOT IN ('sold','returned') AND COALESCE(t.quick_job,0)=0 ORDER BY t.career_step DESC, t.brand, t.model")
    return render_template("careers.html", steps=steps, mine=of(me["id"]), team=team, moves=moves, trucks=trucks, active=on(), special=special_from(),
                           courses={k: v[0] for k, v in training.COURSES.items()}, courses_on=training.on(), cert_kinds=drivers.CERT_KINDS, max_steps=MAX_STEPS, last=LAST)


@bp.route("/careers/<int:uid>/promote", methods=["POST"])
@login_required(role="admin")
def promote_view(uid):
    u = db.one("SELECT id, role FROM users WHERE id=?", (uid,)) or abort(404)
    if not may_decide(user(), u):
        abort(403)
    return _back(*promote(uid, user()["id"], request.form.get("raise") == "1"))


@bp.route("/careers/place", methods=["POST"])
@login_required(role="admin")
def place_view():
    uid = request.form.get("user_id", type=int) or 0
    u = db.one("SELECT id, role FROM users WHERE id=?", (uid,))
    if not u:
        return _back(False, "Pick a member and a step.")
    if not may_decide(user(), u):
        abort(403)
    return _back(*place(uid, user()["id"], request.form.get("step", type=int)))


def _num(name, hi):
    from .maint_views import _number
    return min(float(hi), _number(name))


@bp.route("/careers/step/save", methods=["POST"])
@login_required(role="admin")
def save_step():
    from . import drivers, training
    f, step = request.form, request.form.get("step", type=int)
    if not db.val("SELECT 1 FROM career_ranks WHERE step=?", (step,)):
        abort(404)
    name = f.get("name", "").strip()[:40]
    if not name:
        return _back(False, "Give the step a name.", "#ladder")
    row = {"name": name}
    if step > 1:                                             # everyone starts on the first: nothing to reach
        row.update(loads=int(_num("loads", 100000)), safe_km=min(1e8, units.km_from(_num("safe_dist", 1e8))), ontime_pct=_num("ontime_pct", 100),
                   damage_pct=_num("damage_pct", 100), max_points=int(_num("max_points", 12)), raise_pct=_num("raise_pct", 50),
                   courses=",".join(k for k in training.COURSES if k in f.getlist("courses")),
                   certs=",".join(k for k in drivers.CERT_KINDS if k in f.getlist("certs")))
        if not any(row[k] for k in ("loads", "safe_km", "ontime_pct", "damage_pct", "max_points", "courses", "certs")):
            return _back(False, "Give the step at least one goal.", "#ladder")
    db.ex(f"UPDATE career_ranks SET {', '.join(k + '=?' for k in row)} WHERE step=?", (*row.values(), step))  # nosec B608  # fixed column names
    db.ex("UPDATE users SET career_told=0 WHERE career_step=?", (step - 1,))        # new goals: say so again when they're met
    db.audit(user()["id"], "career ladder", f"step {step} {name} saved")
    return _back(True, f"{name} saved.", "#ladder")


@bp.route("/careers/step/add", methods=["POST"])
@login_required(role="admin")
def add_step():
    steps = ladder()
    if len(steps) >= MAX_STEPS:
        return _back(False, f"A ladder has {MAX_STEPS} steps at most.", "#ladder")
    top = steps[-1]
    db.insert("career_ranks", step=len(steps) + 1, name=f"Step {len(steps) + 1}", loads=max(20, top["loads"] * 2), safe_km=max(8000, top["safe_km"] * 2),
              ontime_pct=top["ontime_pct"], damage_pct=top["damage_pct"], max_points=top["max_points"], courses=",".join(top["courses"]),
              certs=",".join(top["certs"]), raise_pct=top["raise_pct"])
    db.audit(user()["id"], "career ladder", f"step {len(steps) + 1} added")
    return _back(True, "Step added at the top. Name it and set its goals.", "#ladder")


@bp.route("/careers/step/remove", methods=["POST"])
@login_required(role="admin")
def remove_step():
    steps = ladder()
    n = len(steps)
    if n <= 2:
        return _back(False, "A ladder needs at least two steps.", "#ladder")
    if db.val("SELECT 1 FROM users WHERE career_step>=? AND status!='removed'", (n,)):
        return _back(False, f"Somebody is {steps[-1]['name']}. Move them to another step first.", "#ladder")
    db.ex("DELETE FROM career_ranks WHERE step=?", (n,))
    db.ex("UPDATE trucks SET career_step=? WHERE career_step>=?", (n - 1, n))
    if special_from() >= n:
        db.set_setting("career_special_step", str(n - 1))
    db.audit(user()["id"], "career ladder", f"step {n} {steps[-1]['name']} removed")
    return _back(True, f"{steps[-1]['name']} removed.", "#ladder")


@bp.route("/careers/truck", methods=["POST"])
@login_required(role="admin")
def keep_truck():
    t = db.one("SELECT * FROM trucks WHERE id=? AND status NOT IN ('sold','returned')", (request.form.get("truck_id", type=int) or 0,))
    step, steps = request.form.get("step", type=int), ladder()
    if not t or step is None or not 0 <= step <= len(steps):
        return _back(False, "Pick a truck and a step.", "#unlocks")
    step = 0 if step == 1 else step
    db.update("trucks", t["id"], career_step=step)
    db.audit(user()["id"], "career truck", f"#{t['id']} {t['brand']} {t['model']} kept for step {step}")
    return _back(True, f"The {t['brand']} {t['model']} is " + (f"kept for {steps[step - 1]['name']} and up. Its driver stays, whatever their step." if step else "open to everyone."), "#unlocks")


@bp.route("/careers/options", methods=["POST"])
@login_required(role="admin")
def options():
    if "special_step" in request.form:
        step = request.form.get("special_step", type=int)
        if step is None or not 0 <= step <= len(ladder()):
            return _back(False, "Pick a step.", "#unlocks")
        db.set_setting("career_special_step", str(step))
        return _back(True, "Saved.", "#unlocks")
    db.set_setting("careers_on", "0" if on() else "1")
    db.audit(user()["id"], "career paths", "on" if on() else "off")
    return _back(True, "Career paths are on." if on() else "Career paths are off. Everyone keeps their step for when you turn it back on.")
