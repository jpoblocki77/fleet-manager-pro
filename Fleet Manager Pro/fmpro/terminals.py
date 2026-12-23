"""Regional terminals (branch offices): yards the company rents in cities. Each has a number of parking slots, a
monthly rent and a branch manager. Trucks and drivers get a home terminal (a truck only while its terminal has a free
slot). A load that starts or ends in a terminal's city earns a terminal bonus (local customers know the yard), and
each terminal has its own profit and loss for the month: the loads of its trucks and drivers, its bonuses and its
rent. Rent is charged on opening for that month, then at the start of every month by the background loop.

Branch offices 2.0: a terminal can add a garage (trucks based there spend less time in the repair shop; its upkeep is
added to the rent), the Owner can set monthly targets (loads, net result), the best terminal of the month is the
branch of the month (its drivers get XP), trucks can be transferred between terminals for a fee, and a terminal's
manager can approve the jobs and expense claims of the drivers based at their terminal, even as a Driver."""
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import can, login_required, user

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
CREATE TABLE IF NOT EXISTS terminal_winners (
    month TEXT PRIMARY KEY, terminal_id INTEGER, loads INTEGER NOT NULL DEFAULT 0, net REAL NOT NULL DEFAULT 0,
    drivers INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0, decided_at REAL NOT NULL);
"""
NEW_COLS = (("garage", "INTEGER NOT NULL DEFAULT 0"), ("target_loads", "INTEGER NOT NULL DEFAULT 0"),
            ("target_net", "REAL NOT NULL DEFAULT 0"))
SLOTS_MIN, SLOTS_MAX = 2, 50
MAX_OPEN = 12                 # terminals open at once


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table in ("trucks", "users"):
        if "terminal_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN terminal_id INTEGER")  # nosec B608  # fixed names
    have = {r[1] for r in c.execute("PRAGMA table_info(terminals)")}
    for col, decl in NEW_COLS:
        if col not in have:
            c.execute(f"ALTER TABLE terminals ADD COLUMN {col} {decl}")  # nosec B608  # fixed names
    c.commit()


def on():
    return db.setting("terminals_on", "1") == "1"


def rent_of(t):
    """A terminal's monthly rent: its slots x the rent per slot in Settings, plus the garage's upkeep."""
    garage = garage_upkeep() if t.get("garage") else 0
    return round((t["slots"] or 0) * db.setting_f("terminal_rent_per_slot", 250) + garage, 2)


def garage_fee():
    return db.setting_f("terminal_garage_fee", 15000)


def garage_upkeep():
    return db.setting_f("terminal_garage_upkeep", 500)


def garage_parts_pct():
    """How many % fewer parts kits a shop repair uses on a truck based at a terminal with a garage."""
    return max(0.0, min(50.0, db.setting_f("terminal_garage_parts_pct", 10)))


def garage_pct():
    """How much shorter a shop repair is for a truck based at a terminal with a garage (%)."""
    return max(0.0, min(90.0, db.setting_f("terminal_garage_pct", 25)))


def transfer_cost():
    return db.setting_f("terminal_transfer_cost", 1500)


def win_xp():
    return int(db.setting_f("terminal_win_xp", 250))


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


def edit(tid, name, slots, manager_id, uid, target_loads=None, target_net=None):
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
    targets = {}
    for key, raw, top in (("target_loads", target_loads, 10000), ("target_net", target_net, 1e9)):
        if raw is None:
            continue
        try:
            v = float(raw or 0)
        except (TypeError, ValueError):
            return False, "Targets must be numbers (0 = no target)."
        if not 0 <= v <= top:
            return False, "Targets must be 0 or more."
        targets[key] = int(v) if key == "target_loads" else round(v, 2)
    db.update("terminals", tid, name=(name or "").strip()[:60] or t["name"], slots=slots, manager_id=manager_id,
              **targets)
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


def add_garage(tid, uid):
    """Build a garage at a terminal: pays the fee; its upkeep joins the rent from next month."""
    from . import economy, reports
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
    if not t:
        return False, "That terminal isn't open."
    if t.get("garage"):
        return False, f"{t['name']} already has a garage."
    fee = garage_fee()
    if economy.balance() < fee:
        return False, f"A garage costs {reports.money_txt(fee)}."
    cur = db.conn().execute("UPDATE terminals SET garage=1 WHERE id=? AND COALESCE(garage,0)=0", (tid,))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, f"{t['name']} already has a garage."
    if fee:
        economy.post("terminal garage", -fee, f"Garage at {t['name']} ({t['city']})")
    db.audit(uid, "terminal garage", t["name"])
    if t["manager_id"] and t["manager_id"] != uid:
        db.notify(t["manager_id"], f"🔧 {t['name']} has its own garage now.", "/terminals", "info")
    return True, (f"{t['name']} has a garage. Its trucks spend {garage_pct():.0f}% less time in the repair shop and use "
                  f"{garage_parts_pct():.0f}% fewer parts kits; "
                  f"upkeep is {reports.money_txt(garage_upkeep())} a month.")


def garage_for_truck(truck):
    """The open terminal with a garage this truck is based at, or None."""
    tid = (truck or {}).get("terminal_id")
    if not tid:
        return None
    return db.one("SELECT * FROM terminals WHERE id=? AND status='open' AND COALESCE(garage,0)=1", (tid,))


def transfer(truck_id, to_tid, uid, now=None):
    """Move a truck from its terminal to another one's free slot, for the transfer cost (double between regions)."""
    from . import economy, reports
    now = now or time.time()
    truck = db.one("SELECT * FROM trucks WHERE id=? AND status!='sold'", (truck_id,))
    if not truck:
        return False, "That truck isn't in the fleet."
    src = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (truck.get("terminal_id") or 0,))
    if not src:
        return False, "That truck has no home terminal. Give it one under Home terminals instead."
    dst = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (to_tid,))
    if not dst:
        return False, "Pick an open terminal to move it to."
    if dst["id"] == src["id"]:
        return False, f"It's already based at {src['name']}."
    if truck.get("game") and truck["game"] != dst["game"]:
        return False, f"{dst['name']} is in the other game."
    if used_slots(dst["id"]) >= dst["slots"]:
        return False, f"{dst['name']} has no free parking slot ({dst['slots']} used)."
    cost = transfer_cost() * (1 if (src["region"] or "") == (dst["region"] or "") else 2)
    cost = round(max(0.0, cost), 2)
    if cost and economy.balance() < cost:
        return False, f"The transfer costs {reports.money_txt(cost)}."
    db.ex("UPDATE trucks SET terminal_id=? WHERE id=?", (dst["id"], truck_id))
    label = f"{truck['brand']} {truck['model']}" + (f" ({truck['plate']})" if truck.get("plate") else "")
    if cost:
        economy.post("terminal transfer", -cost, f"Moved {label}: {src['name']} -> {dst['name']}")
    db.audit(uid, "truck transfer", f"truck #{truck_id}: {src['name']} -> {dst['name']}, {cost:.2f}")
    for mid, text in ((src["manager_id"], f"🚚 {label} left {src['name']} for {dst['name']}."),
                      (dst["manager_id"], f"🚚 {label} joins {dst['name']} from {src['name']}.")):
        if mid and mid != uid:
            db.notify(mid, text, "/terminals", "info")
    return True, f"{label} moved to {dst['name']}" + (f" for {reports.money_txt(cost)}." if cost else ".")


# ------------------------------------------------------------------------------------------------ branch managers
def managed_by(uid):
    """The open terminals this member manages."""
    if not uid:
        return []
    return db.q("SELECT * FROM terminals WHERE status='open' AND manager_id=? ORDER BY name", (uid,))


def manages(uid, member_id):
    """True when uid manages the open terminal the member is based at (never for themself)."""
    if not uid or not member_id or uid == member_id or not on():
        return False
    return bool(db.val("""SELECT 1 FROM users u JOIN terminals t ON t.id=u.terminal_id
                          WHERE u.id=? AND t.status='open' AND t.manager_id=?""", (member_id, uid)))


def manages_job(uid, job):
    """True when uid manages the terminal a job counts for (its truck's terminal, else its driver's)."""
    if not uid or not job or job.get("user_id") == uid or not on():
        return False
    return bool(db.val("""SELECT 1 FROM jobs j LEFT JOIN trucks k ON k.id=j.truck_id LEFT JOIN users u ON u.id=j.user_id
                          JOIN terminals t ON t.id=COALESCE(k.terminal_id, u.terminal_id)
                          WHERE j.id=? AND t.status='open' AND t.manager_id=?""", (job["id"], uid)))


def waiting_manager(jid):
    """The branch manager to tell about a job waiting for review (not the job's own driver), or None."""
    if not on():
        return None
    r = db.one("""SELECT t.manager_id m, j.user_id u FROM jobs j LEFT JOIN trucks k ON k.id=j.truck_id
                  LEFT JOIN users u ON u.id=j.user_id JOIN terminals t ON t.id=COALESCE(k.terminal_id, u.terminal_id)
                  WHERE j.id=? AND t.status='open'""", (jid,))
    if not r or not r["m"] or r["m"] == r["u"]:
        return None
    if db.val("SELECT 1 FROM users WHERE id=? AND role IN ('admin','owner')", (r["m"],)):
        return None                       # already told as a Manager
    return r["m"]


def may(rule, view_args, form, uid):
    """For auth.allowed: a branch manager may approve or reject their own drivers' jobs and expense claims on these
    Manager-level routes, whatever their role."""
    view_args = view_args or {}
    if rule == "/jobs/<int:jid>/review":
        if (form or {}).get("action") not in ("approve", "reject"):
            return False
        j = db.one("SELECT id, user_id FROM jobs WHERE id=?", (view_args.get("jid"),))
        return manages_job(uid, j)
    if rule in ("/expense-claims/<int:cid>/approve", "/expense-claims/<int:cid>/reject"):
        c = db.one("SELECT user_id FROM expense_claims WHERE id=?", (view_args.get("cid"),))
        return bool(c) and manages(uid, c["user_id"])
    return False


def waiting_for(uid):
    """What waits for this branch manager: their terminals' jobs to review and expense claims to decide."""
    if not managed_by(uid):
        return {"jobs": [], "claims": []}
    jobs = db.q("""SELECT j.id, j.source_city, j.destination_city, j.cargo, j.user_id, u2.display_name driver
                   FROM jobs j LEFT JOIN trucks k ON k.id=j.truck_id LEFT JOIN users u ON u.id=j.user_id
                   LEFT JOIN users u2 ON u2.id=j.user_id
                   JOIN terminals t ON t.id=COALESCE(k.terminal_id, u.terminal_id)
                   WHERE j.status='pending_review' AND t.status='open' AND t.manager_id=? AND j.user_id!=?
                   ORDER BY j.id LIMIT 50""", (uid, uid))
    claims = db.q("""SELECT c.*, u.display_name FROM expense_claims c JOIN users u ON u.id=c.user_id
                     JOIN terminals t ON t.id=u.terminal_id
                     WHERE c.status='pending' AND t.status='open' AND t.manager_id=? AND c.user_id!=?
                     ORDER BY c.created_at LIMIT 50""", (uid, uid))
    return {"jobs": jobs, "claims": claims}


# ------------------------------------------------------------------------------------------------ goals
def target_met(t, p):
    """Did the terminal reach its targets this month? (No target = met.)"""
    return (not t.get("target_loads") or p["loads"] >= t["target_loads"]) and \
           (not t.get("target_net") or p["net"] >= t["target_net"])


def standings(month=None):
    """This month's terminals, best first: those on target before those that aren't, then by net result."""
    rows = []
    for t in open_terminals():
        p = pnl(t["id"], month)
        t["pnl"] = p
        t["met"] = target_met(t, p)
        rows.append(t)
    rows.sort(key=lambda r: (not r["met"], -r["pnl"]["net"], -r["pnl"]["loads"], r["id"]))
    return rows


def close_month(month, now=None):
    """Branch of the month: the terminal on target with the best net result, once it had a load. Its drivers who
    delivered that month get the XP. Runs once per month. Returns the winning terminal or None."""
    from . import economy, reports
    now = now or time.time()
    if len(open_terminals()) < 2 or db.val("SELECT 1 FROM terminal_winners WHERE month=?", (month,)):
        return None
    # only terminals that were open for that month (they paid its rent) take part
    rows = [r for r in standings(month)
            if db.val("SELECT 1 FROM terminal_rent WHERE terminal_id=? AND month=?", (r["id"], month))]
    best = rows[0] if rows and rows[0]["met"] and rows[0]["pnl"]["loads"] > 0 else None
    start, end, label = reports.month_bounds(month)
    drivers = []
    if best:
        drivers = [r["id"] for r in db.q(
            """SELECT u.id FROM users u WHERE u.terminal_id=? AND u.status!='removed' AND EXISTS (
               SELECT 1 FROM jobs j WHERE j.user_id=u.id AND j.status='delivered' AND j.finished_at>=? AND j.finished_at<?)""",
            (best["id"], start, end))]
    cur = db.conn().execute(
        "INSERT OR IGNORE INTO terminal_winners(month, terminal_id, loads, net, drivers, xp, decided_at) VALUES "
        "(?,?,?,?,?,?,?)", (month, best["id"] if best else None, best["pnl"]["loads"] if best else 0,
                            best["pnl"]["net"] if best else 0, len(drivers), win_xp() if best else 0, now))
    db.conn().commit()
    if cur.rowcount != 1 or not best:
        return None
    for d in drivers:
        economy.add_xp(d, win_xp(), f"Branch of the month: {best['name']} ({label})")
        db.notify(d, f"🏆 {best['name']} is the branch of the month for {label}! +{win_xp()} XP.", "/terminals",
                  "success")
    if best["manager_id"] and best["manager_id"] not in drivers:
        db.notify(best["manager_id"], f"🏆 Your terminal {best['name']} is the branch of the month for {label}.",
                  "/terminals", "success")
    economy.webhook("achievement", f"🏆 Branch of the month for {label}: {best['name']} ({best['city']}), "
                                   f"{best['pnl']['loads']} loads.")
    return best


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
    prev = reports.prev_month(month)
    closed = db.setting("terminals_closed_month", "")
    if closed != prev:
        db.set_setting("terminals_closed_month", prev)
    if closed and closed != prev:       # the first run after an update only notes the month: no surprise XP
        try:
            close_month(prev, now)
        except Exception:   # noqa: BLE001  # the standings must never stop the rent
            import logging
            logging.getLogger(__name__).exception("branch of the month")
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
    # garage: shop hours saved on this terminal's trucks (repairs finished this month)
    saved, kits_saved = 0.0, 0
    for q in db.q("""SELECT q.wear_pct, q.garage_pct, q.kits FROM repair_queue q JOIN trucks k ON k.id=q.truck_id
                     WHERE k.terminal_id=? AND q.status='done' AND q.garage_pct>0 AND q.done_at>=? AND q.done_at<?""",
                  (tid, start, end)):
        from . import shop
        saved += shop.hours_for(q["wear_pct"]) - shop.hours_for(q["wear_pct"], q["garage_pct"])
        kits_saved += max(0, math.ceil(q["wear_pct"]) - (q["kits"] or 0))
    return {"loads": r.get("n") or 0, "revenue": round(r.get("rev") or 0, 2), "profit": round(profit, 2),
            "bonus": round(bonus, 2), "rent": round(rent, 2), "net": round(profit + bonus - rent, 2),
            "garage_hours": round(saved, 1), "garage_kits": kits_saved}


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/terminals")
@login_required
def page():
    from . import reports
    month = reports.month_key()
    me = user()
    see_all = perms.has("finance") or can("admin")
    rows = []
    for t in db.q("SELECT t.*, u.display_name manager FROM terminals t LEFT JOIN users u ON u.id=t.manager_id "
                  "WHERE t.status='open' ORDER BY t.game, t.name"):
        t["used"] = used_slots(t["id"])
        t["rent"] = rent_of(t)
        t["pnl"] = pnl(t["id"], month)
        t["drivers"] = db.val("SELECT COUNT(*) FROM users WHERE terminal_id=? AND status!='removed'", (t["id"],), 0)
        t["met"] = target_met(t, t["pnl"])
        t["mine"] = t["manager_id"] == me["id"]
        t["see_money"] = see_all or t["mine"]       # a branch manager sees only their own terminal's money
        rows.append(t)
    ranked = sorted(rows, key=lambda r: (not r["met"], -r["pnl"]["net"], -r["pnl"]["loads"], r["id"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    winners = db.q("""SELECT w.*, t.name, t.city FROM terminal_winners w LEFT JOIN terminals t ON t.id=w.terminal_id
                      WHERE w.terminal_id IS NOT NULL ORDER BY w.month DESC LIMIT 6""")
    for w in winners:
        w["label"] = reports.month_bounds(w["month"])[2]
    trucks = db.q("SELECT id, brand, model, plate, game, terminal_id FROM trucks WHERE status NOT IN ('sold') "
                  "AND COALESCE(quick_job,0)=0 ORDER BY brand, model")
    members = db.q("SELECT id, display_name, username, role, terminal_id FROM users WHERE status!='removed' "
                   "ORDER BY display_name")
    return render_template("terminals.html", terminals=rows, standings=ranked, winners=winners, trucks=trucks,
                           members=members, on=on(), waiting=waiting_for(me["id"]), see_all=see_all,
                           garage=dict(fee=garage_fee(), upkeep=garage_upkeep(), pct=garage_pct(), parts=garage_parts_pct()),
                           transfer_cost=transfer_cost(), win_xp=win_xp(),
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
    return _back(*edit(tid, f.get("name"), f.get("slots"), f.get("manager_id"), user()["id"],
                       f.get("target_loads"), f.get("target_net")))


@bp.route("/terminals/<int:tid>/garage", methods=["POST"])
@login_required(role="admin")
def garage_view(tid):
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    return _back(*add_garage(tid, user()["id"]))


@bp.route("/terminals/transfer", methods=["POST"])
@login_required(role="admin")
def transfer_view():
    f = request.form
    try:
        truck, tid = int(f.get("truck_id") or 0), int(f.get("terminal_id") or 0)
    except ValueError:
        return _back(False, "Pick a truck and the terminal to move it to.")
    return _back(*transfer(truck, tid, user()["id"]))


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


def map_pins(game, uid):
    """The Fleet Map's terminal pins for one game: [{name, city, trucks, net, colour}]. The net (and its green/red) is
    shown only to someone who may see that terminal's money: finance, an admin, or its own branch manager."""
    if not on():
        return []
    see_all = perms.has("finance") or can("admin")
    out = []
    for t in db.q("SELECT * FROM terminals WHERE status='open' AND game=? ORDER BY id", (game,)):
        trucks = db.val("SELECT COUNT(*) FROM trucks WHERE terminal_id=?", (t["id"],), 0)
        mine = see_all or t["manager_id"] == uid
        net = pnl(t["id"])["net"] if mine else None
        out.append({"name": t["name"], "city": t["city"], "trucks": trucks, "net": net,
                    "colour": "#8fa8cc" if net is None else ("#2fb67c" if net >= 0 else "#e23552")})
    return out
