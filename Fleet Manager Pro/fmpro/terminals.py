"""Regional terminals (branch offices): yards the company rents in cities. Each has a number of parking slots, a
monthly rent and a branch manager. Trucks and drivers get a home terminal (a truck only while its terminal has a free
slot). A load that starts or ends in a terminal's city earns a terminal bonus (local customers know the yard), and
each terminal has its own profit and loss for the month: the loads of its trucks and drivers, its bonuses and its
rent. Rent is charged on opening for that month, then at the start of every month by the background loop."""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("terminals", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS terminals (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, city TEXT NOT NULL, region TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL, slots INTEGER NOT NULL DEFAULT 10, manager_id INTEGER, status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL, closed_at REAL);
CREATE TABLE IF NOT EXISTS terminal_rent (
    terminal_id INTEGER NOT NULL, month TEXT NOT NULL, amount REAL NOT NULL, paid_at REAL NOT NULL,
    PRIMARY KEY (terminal_id, month));
CREATE TABLE IF NOT EXISTS terminal_bonuses (
    job_id INTEGER PRIMARY KEY, terminal_id INTEGER NOT NULL, amount REAL NOT NULL, created_at REAL NOT NULL);
"""
SLOTS_MIN, SLOTS_MAX = 2, 50
MAX_OPEN = 12                 # terminals open at once


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table in ("trucks", "users"):
        if "terminal_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN terminal_id INTEGER")  # nosec B608  # fixed names
    c.commit()


def on():
    return db.setting("terminals_on", "1") == "1"


def rent_of(t):
    """A terminal's monthly rent: its slots x the rent per slot in Settings."""
    return round((t["slots"] or 0) * db.setting_f("terminal_rent_per_slot", 250), 2)


def open_fee():
    return db.setting_f("terminal_open_fee", 20000)


def bonus_pct():
    return db.setting_f("terminal_bonus_pct", 5)


def open_terminals(game=None):
    if game:
        return db.q("SELECT * FROM terminals WHERE status='open' AND game=? ORDER BY name", (game,))
    return db.q("SELECT * FROM terminals WHERE status='open' ORDER BY game, name")


def at_city(game, city):
    """The open terminal in this city (same game), or None."""
    if not city:
        return None
    return db.one("SELECT * FROM terminals WHERE status='open' AND game=? AND LOWER(city)=LOWER(?)",
                  (game or "ats", city.strip()))


def used_slots(tid):
    return db.val("SELECT COUNT(*) FROM trucks WHERE terminal_id=? AND status!='sold'", (tid,), 0) or 0


def _staff():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'")]


# ------------------------------------------------------------------------------------------------ actions
def open_terminal(game, city, name, slots, manager_id, uid, now=None):
    """Open a terminal: pays the opening fee and this month's rent. Returns (ok, message)."""
    from . import economy, reports, rivals
    now = now or time.time()
    game = game if game in ("ats", "ets2") else "ats"
    city = (city or "").strip()[:60]
    name = (name or "").strip()[:60] or f"{city} Terminal"
    if not city:
        return False, "Type the city the terminal is in."
    if at_city(game, city):
        return False, f"There's already a terminal in {city}."
    if len(open_terminals()) >= MAX_OPEN:
        return False, f"The company can run {MAX_OPEN} terminals at most."
    try:
        slots = int(slots)
    except (TypeError, ValueError):
        return False, "Parking slots must be a whole number."
    if not SLOTS_MIN <= slots <= SLOTS_MAX:
        return False, f"A terminal has {SLOTS_MIN} to {SLOTS_MAX} parking slots."
    manager_id = _member(manager_id)
    t = {"slots": slots}
    cost = round(open_fee() + rent_of(t), 2)
    if economy.balance() < cost:
        return False, f"Opening it costs {reports.money_txt(cost)} (fee and the first month's rent)."
    tid = db.insert("terminals", game=game, city=city, region=rivals.region_of(game, city), name=name, slots=slots,
                    manager_id=manager_id, status="open", created_at=now)
    if open_fee():
        economy.post("terminal fee", -open_fee(), f"Opened {name} ({city})")
    _charge(db.one("SELECT * FROM terminals WHERE id=?", (tid,)), reports.month_key(now), now)
    db.audit(uid, "terminal opened", f"{name} in {city} ({game}), {slots} slots")
    if manager_id and manager_id != uid:
        db.notify(manager_id, f"🏢 You manage the new {name} terminal in {city}.", "/terminals", "info")
    return True, f"{name} is open. It costs {reports.money_txt(rent_of(t))} a month."


def _member(raw):
    try:
        mid = int(raw or 0)
    except (TypeError, ValueError):
        return None
    if mid and db.val("SELECT 1 FROM users WHERE id=? AND status!='removed'", (mid,)):
        return mid
    return None


def edit(tid, name, slots, manager_id, uid):
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
    if not t:
        return False, "That terminal isn't open."
    try:
        slots = int(slots)
    except (TypeError, ValueError):
        return False, "Parking slots must be a whole number."
    if not SLOTS_MIN <= slots <= SLOTS_MAX:
        return False, f"A terminal has {SLOTS_MIN} to {SLOTS_MAX} parking slots."
    if slots < used_slots(tid):
        return False, f"{used_slots(tid)} trucks are based there; move some before cutting the slots."
    manager_id = _member(manager_id)
    db.update("terminals", tid, name=(name or "").strip()[:60] or t["name"], slots=slots, manager_id=manager_id)
    if manager_id and manager_id != t["manager_id"] and manager_id != uid:
        db.notify(manager_id, f"🏢 You now manage the {t['name']} terminal in {t['city']}.", "/terminals", "info")
    db.audit(uid, "terminal changed", f"{t['name']}: {slots} slots")
    return True, "Saved. The new rent applies from next month."


def close(tid, uid, now=None):
    now = now or time.time()
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
    if not t:
        return False, "That terminal isn't open."
    db.update("terminals", tid, status="closed", closed_at=now)
    db.ex("UPDATE trucks SET terminal_id=NULL WHERE terminal_id=?", (tid,))
    db.ex("UPDATE users SET terminal_id=NULL WHERE terminal_id=?", (tid,))
    db.audit(uid, "terminal closed", t["name"])
    return True, f"{t['name']} is closed. Its trucks and drivers have no home terminal now."


def assign(kind, item_id, tid, uid):
    """Give a truck or a driver a home terminal (tid 0 = none). Returns (ok, message)."""
    table = {"truck": "trucks", "driver": "users"}.get(kind)
    if not table:
        return False, "Pick a truck or a driver."
    row = db.one(f"SELECT * FROM {table} WHERE id=?", (item_id,))  # nosec B608  # fixed table names
    if not row or (kind == "driver" and row.get("status") == "removed"):
        return False, f"That {kind} doesn't exist."
    if tid:
        t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
        if not t:
            return False, "That terminal isn't open."
        if kind == "truck" and row.get("terminal_id") != tid and used_slots(tid) >= t["slots"]:
            return False, f"{t['name']} has no free parking slot ({t['slots']} used)."
    db.ex(f"UPDATE {table} SET terminal_id=? WHERE id=?", (tid or None, item_id))  # nosec B608
    db.audit(uid, "home terminal", f"{kind} #{item_id} -> {tid or 'none'}")
    return True, "Home terminal saved."


# ------------------------------------------------------------------------------------------------ money
def _charge(t, month, now):
    """This month's rent for one terminal, once."""
    from . import economy
    if db.val("SELECT 1 FROM terminal_rent WHERE terminal_id=? AND month=?", (t["id"], month)):
        return 0.0
    amt = rent_of(t)
    db.ex("INSERT INTO terminal_rent(terminal_id, month, amount, paid_at) VALUES (?,?,?,?)", (t["id"], month, amt, now))
    if amt:
        economy.post("terminal rent", -amt, f"Rent {t['name']} ({month})")
    return amt


def process(now=None):
    """From the background loop: each open terminal's rent once a month; last month's results to its manager."""
    if not on():
        return 0
    from . import reports
    now = now or time.time()
    month = reports.month_key(now)
    n = 0
    for t in open_terminals():
        if _charge(t, month, now):
            n += 1
            prev = reports.prev_month(month)
            if t["manager_id"] and db.val("SELECT 1 FROM terminal_rent WHERE terminal_id=? AND month=?", (t["id"], prev)):
                p = pnl(t["id"], prev)
                db.notify(t["manager_id"], f"🏢 {t['name']} in {reports.month_bounds(prev)[2]}: {p['loads']} loads, "
                                           f"{reports.money_txt(p['net'])} after rent.", "/terminals", "info")
    return n


def on_delivery(job):
    """A load that starts or ends at a terminal's city: the terminal bonus. Returns the amount booked."""
    if not on() or not job or not bonus_pct():
        return 0.0
    if db.val("SELECT 1 FROM terminal_bonuses WHERE job_id=?", (job["id"],)):
        return 0.0
    game = job.get("game") or "ats"
    t = at_city(game, job.get("source_city")) or at_city(game, job.get("destination_city"))
    if not t:
        return 0.0
    revenue = job.get("revenue") or job.get("income") or 0
    amt = round(revenue * bonus_pct() / 100, 2)
    if amt <= 0:
        return 0.0
    from . import economy
    db.ex("INSERT INTO terminal_bonuses(job_id, terminal_id, amount, created_at) VALUES (?,?,?,?)",
          (job["id"], t["id"], amt, time.time()))
    economy.post("terminal bonus", amt, f"{t['name']} bonus, job #{job['id']}", job_id=job["id"])
    return amt


def pnl(tid, month=None):
    """A terminal's month: its trucks' (or, for a truck with no terminal, its drivers') loads, revenue, profit, the
    bonuses earned at its yard and its rent."""
    from . import reports
    month = month or reports.month_key()
    start, end, _label = reports.month_bounds(month)
    r = db.one("""SELECT COUNT(*) n, SUM(COALESCE(NULLIF(j.revenue,0), j.income, 0)) rev, SUM(COALESCE(j.profit,0)) pr
                  FROM jobs j LEFT JOIN trucks t ON t.id=j.truck_id LEFT JOIN users u ON u.id=j.user_id
                  WHERE j.status='delivered' AND j.finished_at>=? AND j.finished_at<?
                  AND COALESCE(t.terminal_id, u.terminal_id)=?""", (start, end, tid)) or {}
    bonus = db.val("SELECT SUM(amount) FROM terminal_bonuses WHERE terminal_id=? AND created_at>=? AND created_at<?",
                   (tid, start, end), 0) or 0
    rent = db.val("SELECT amount FROM terminal_rent WHERE terminal_id=? AND month=?", (tid, month), 0) or 0
    profit = r.get("pr") or 0
    return {"loads": r.get("n") or 0, "revenue": round(r.get("rev") or 0, 2), "profit": round(profit, 2),
            "bonus": round(bonus, 2), "rent": round(rent, 2), "net": round(profit + bonus - rent, 2)}


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/terminals")
@login_required
def page():
    from . import reports
    month = reports.month_key()
    rows = []
    for t in db.q("SELECT t.*, u.display_name manager FROM terminals t LEFT JOIN users u ON u.id=t.manager_id "
                  "WHERE t.status='open' ORDER BY t.game, t.name"):
        t["used"] = used_slots(t["id"])
        t["rent"] = rent_of(t)
        t["pnl"] = pnl(t["id"], month)
        t["drivers"] = db.val("SELECT COUNT(*) FROM users WHERE terminal_id=? AND status!='removed'", (t["id"],), 0)
        rows.append(t)
    trucks = db.q("SELECT id, brand, model, plate, game, terminal_id FROM trucks WHERE status NOT IN ('sold') "
                  "AND COALESCE(quick_job,0)=0 ORDER BY brand, model")
    members = db.q("SELECT id, display_name, username, role, terminal_id FROM users WHERE status!='removed' "
                   "ORDER BY display_name")
    return render_template("terminals.html", terminals=rows, trucks=trucks, members=members, on=on(),
                           month=reports.month_bounds(month)[2], fee=open_fee(), per_slot=db.setting_f(
                               "terminal_rent_per_slot", 250), pct=bonus_pct(), max_open=MAX_OPEN,
                           smin=SLOTS_MIN, smax=SLOTS_MAX)


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("terminals.page"))


@bp.route("/terminals/new", methods=["POST"])
@login_required(role="admin")
def new():
    f = request.form
    return _back(*open_terminal(f.get("game"), f.get("city"), f.get("name"), f.get("slots"), f.get("manager_id"),
                                user()["id"]))


@bp.route("/terminals/<int:tid>/edit", methods=["POST"])
@login_required(role="admin")
def edit_view(tid):
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    f = request.form
    return _back(*edit(tid, f.get("name"), f.get("slots"), f.get("manager_id"), user()["id"]))


@bp.route("/terminals/<int:tid>/close", methods=["POST"])
@login_required(role="admin")
def close_view(tid):
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    return _back(*close(tid, user()["id"]))


@bp.route("/terminals/assign", methods=["POST"])
@login_required(role="admin")
def assign_view():
    f = request.form
    try:
        item, tid = int(f.get("id") or 0), int(f.get("terminal_id") or 0)
    except ValueError:
        return _back(False, "Pick a truck or driver and a terminal.")
    return _back(*assign(f.get("kind"), item, tid, user()["id"]))
