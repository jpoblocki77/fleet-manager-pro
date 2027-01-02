"""Regional terminals (branch offices): yards the company rents in cities. Each has a number of parking slots, a
monthly rent and a branch manager. Trucks and drivers get a home terminal (a truck only while its terminal has a free
slot). A load that starts or ends in a terminal's city earns a terminal bonus (local customers know the yard), and
each terminal has its own profit and loss for the month: the loads of its trucks and drivers, its bonuses and its
rent. Rent is charged on opening for that month, then at the start of every month by the background loop.

Branch offices 2.0: a terminal can add a garage (trucks based there spend less time in the repair shop; its upkeep is
added to the rent), the Owner can set monthly targets (loads, net result), the best terminal of the month is the
branch of the month (its drivers get XP), trucks can be transferred between terminals for a fee, and a terminal's
manager can approve the jobs and expense claims of the drivers based at their terminal, even as a Driver.

A branch manager can also ask for a garage or for a truck to move to or from their terminal. The Owner or a Manager
approves or declines; money, parking slots and where the truck is are all checked again when it's approved.

Terminal upgrades (buildings with levels, and the rank they give a terminal) are in buildings.py."""
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import can, game_scope, login_required, user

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
CREATE TABLE IF NOT EXISTS terminal_requests (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, terminal_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    truck_id INTEGER, from_id INTEGER, to_id INTEGER, note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL, decided_by INTEGER, decided_at REAL,
    reason TEXT NOT NULL DEFAULT '');
"""
NEW_COLS = (("garage", "INTEGER NOT NULL DEFAULT 0"), ("target_loads", "INTEGER NOT NULL DEFAULT 0"),
            ("target_net", "REAL NOT NULL DEFAULT 0"),
            ("loss_warned", "TEXT NOT NULL DEFAULT ''"))        # the last month its loss warning was about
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
    if "last_terminal_id" not in {r[1] for r in c.execute("PRAGMA table_info(trucks)")}:
        c.execute("ALTER TABLE trucks ADD COLUMN last_terminal_id INTEGER")      # the yard it was taken off (see assign)
    c.commit()
    from . import buildings
    buildings.init()
    if "terminal_id" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:
        _add_job_terminals(c)


def _add_job_terminals(c):
    """Each delivered load remembers the terminal it counted for, so moving a truck or driver later doesn't move their
    history. Loads from before this existed get the terminal their truck (else driver) is based at now, if the
    terminal was open by then. The column and the old loads go in together, or not at all."""
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute("ALTER TABLE jobs ADD COLUMN terminal_id INTEGER")
        c.execute("""UPDATE jobs SET terminal_id=(
                       SELECT t.id FROM terminals t WHERE t.created_at<=jobs.finished_at AND t.id=COALESCE(
                         (SELECT terminal_id FROM trucks WHERE id=jobs.truck_id),
                         (SELECT terminal_id FROM users WHERE id=jobs.user_id)))
                     WHERE status='delivered'""")
        c.commit()
    except Exception:
        c.rollback()
        raise


def on():
    return db.setting("terminals_on", "1") == "1"


def rent_of(t):
    """A terminal's monthly rent: its slots x the rent per slot in Settings, plus the upkeep of its garage and buildings."""
    from . import buildings
    garage = (garage_upkeep() if t.get("garage") else 0) + buildings.upkeep(t.get("id"))
    return round((t["slots"] or 0) * db.setting_f("terminal_rent_per_slot", 250) + garage, 2)


def slot_fee():
    """What each parking slot added to an open terminal costs."""
    return max(0.0, db.setting_f("terminal_slot_fee", 1000))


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
    """The open terminal in this city (same game), or None. Accents don't matter: Malmo is Malmö."""
    from .fuel_prices import _fold
    want = _fold((city or "").strip())
    if not want:
        return None
    return next((t for t in open_terminals(game or "ats") if _fold(t["city"].strip()) == want), None)


def known_cities(game):
    """{folded name: name} of the cities loads really name: the game's own, plus any the company has been to (map mods)."""
    from . import household
    from .fuel_prices import _fold
    out = {_fold(r["name"]): r["name"] for r in db.q("SELECT DISTINCT name FROM city_visits WHERE game=?", (game,)) if r["name"]}
    out.update({_fold(n): n for n in household.cities(game)})
    return out


def _did_you_mean(city, known):
    import difflib
    from .fuel_prices import _fold
    key = _fold(city)
    near = [k for k in known if k.startswith(key + " ")] or difflib.get_close_matches(key, known, 1, 0.8)
    return f" Did you mean {known[near[0]]}?" if near else ""


GONE = ("sold", "returned")      # trucks that left the fleet: they take no parking slot


def used_slots(tid):
    return db.val("SELECT COUNT(*) FROM trucks WHERE terminal_id=? AND status NOT IN ('sold','returned')", (tid,), 0) or 0


def _staff():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'")]


# ------------------------------------------------------------------------------------------------ actions
def open_terminal(game, city, name, slots, manager_id, uid, now=None, any_city=False):
    """Open a terminal: pays the opening fee and this month's rent. A city the game doesn't have is refused unless
    any_city (a map mod): no load would ever name it. Returns (ok, message)."""
    from . import economy, reports, rivals
    now = now or time.time()
    game = game if game in ("ats", "ets2") else "ats"
    city = (city or "").strip()[:60]
    if not city:
        return False, "Type the city the terminal is in."
    from .fuel_prices import _fold
    known = known_cities(game)
    if _fold(city) in known:
        city = known[_fold(city)]                 # the game's own spelling, as its loads have it
    elif not any_city:
        return False, (f"{city} isn't a city in {game.upper()}, so no load would earn its bonus.{_did_you_mean(city, known)} "
                       "If it's from a map mod, tick \"Open it anyway\".")
    name = (name or "").strip()[:60] or f"{city} Terminal"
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
    if slots > t["slots"]:
        from . import reports
        return False, f"More parking slots are bought with Add parking slots, for {reports.money_txt(slot_fee())} each."
    if slots < t["slots"] and slots < used_slots(tid):     # a hired truck that came back may have overfilled it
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
    db.ex("UPDATE trucks SET last_terminal_id=NULL WHERE last_terminal_id=?", (tid,))
    db.ex("UPDATE users SET terminal_id=NULL WHERE terminal_id=?", (tid,))
    for r in db.q("SELECT * FROM terminal_requests WHERE status='pending' AND ? IN (terminal_id, from_id, to_id)", (tid,)):
        db.update("terminal_requests", r["id"], status="closed", decided_by=uid, decided_at=now)
        if r["user_id"] != uid:
            db.notify(r["user_id"], f"🏢 {t['name']} closed, so your request won't go ahead.", "/terminals", "info")
    db.audit(uid, "terminal closed", t["name"])
    return True, f"{t['name']} is closed. Its trucks and drivers have no home terminal now."


def _move_cost(src, dst):
    """What moving a truck between two terminals costs: double between regions."""
    return round(max(0.0, transfer_cost() * (1 if (src["region"] or "") == (dst["region"] or "") else 2)), 2)


def _truck_name(truck):
    return f"{truck['brand']} {truck['model']}" + (f" ({truck['plate']})" if truck.get("plate") else "")


def _other_game(truck, t):
    return bool(truck.get("game")) and truck["game"] != t["game"]


def assign(kind, item_id, tid, uid):
    """Give a truck or a driver a home terminal (tid 0 = none). Returns (ok, message). A truck that has one moves with
    transfer(); one taken off its terminal pays the same when it's then based at another."""
    table = {"truck": "trucks", "driver": "users"}.get(kind)
    if not table:
        return False, "Pick a truck or a driver."
    row = db.one(f"SELECT * FROM {table} WHERE id=?", (item_id,))  # nosec B608  # fixed table names
    if not row or (kind == "driver" and row.get("status") == "removed"):
        return False, f"That {kind} doesn't exist."
    t = None
    if tid:
        t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
        if not t:
            return False, "That terminal isn't open."
    if kind == "truck":
        return _assign_truck(row, t, uid)
    db.ex("UPDATE users SET terminal_id=? WHERE id=?", (tid or None, item_id))
    db.audit(uid, "home terminal", f"{kind} #{item_id} -> {tid or 'none'}")
    return True, "Home terminal saved."


def _assign_truck(truck, t, uid):
    from . import economy, reports
    if truck["status"] in GONE:
        return False, "That truck isn't in the fleet."
    now_at = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (truck.get("terminal_id") or 0,))
    if t is None:
        if now_at:
            db.update("trucks", truck["id"], terminal_id=None, last_terminal_id=now_at["id"])
            db.audit(uid, "home terminal", f"truck #{truck['id']} -> none")
        return True, "Home terminal saved."
    if now_at and now_at["id"] == t["id"]:
        return True, "Home terminal saved."
    if now_at:
        return False, f"{_truck_name(truck)} is based at {now_at['name']}. Move it with Transfer a truck."
    if _other_game(truck, t):
        return False, f"{t['name']} is in the other game."
    if used_slots(t["id"]) >= t["slots"]:
        return False, f"{t['name']} has no free parking slot ({t['slots']} used)."
    last = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (truck.get("last_terminal_id") or 0,))
    cost = _move_cost(last, t) if last and last["id"] != t["id"] else 0.0
    if cost and economy.balance() < cost:
        return False, f"Moving it from {last['name']} costs {reports.money_txt(cost)}."
    db.update("trucks", truck["id"], terminal_id=t["id"], last_terminal_id=None)
    if cost:
        economy.post("terminal transfer", -cost, f"Moved {_truck_name(truck)}: {last['name']} -> {t['name']}")
    db.audit(uid, "home terminal", f"truck #{truck['id']} -> {t['id']}" + (f", {cost:.2f}" if cost else ""))
    return True, "Home terminal saved." + (f" Moving it from {last['name']} cost {reports.money_txt(cost)}." if cost else "")


def expand(tid, add, uid, have=None):
    """Add parking slots to an open terminal, for a fee each; the rent follows from next month. have: the slots it had
    on the page, so a second click doesn't pay twice."""
    from . import economy, reports
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
    if not t:
        return False, "That terminal isn't open."
    try:
        add = int(add)
    except (TypeError, ValueError):
        return False, "Parking slots must be a whole number."
    if have is not None and have != t["slots"]:
        return False, f"{t['name']} has {t['slots']} parking slots now. Look again before adding more."
    if add < 1 or t["slots"] + add > SLOTS_MAX:
        return False, f"A terminal has {SLOTS_MIN} to {SLOTS_MAX} parking slots."
    fee = round(add * slot_fee(), 2)
    if economy.balance() < fee:
        return False, f"{add} more parking slots cost {reports.money_txt(fee)}, and the company account doesn't have that."
    cur = db.conn().execute("UPDATE terminals SET slots=slots+? WHERE id=? AND slots=? AND status='open'", (add, tid, t["slots"]))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, "That terminal just changed. Try again."
    if fee:
        economy.post("terminal parking", -fee, f"{add} parking slots at {t['name']} ({t['city']})")
    db.audit(uid, "terminal parking", f"{t['name']}: {t['slots']} to {t['slots'] + add} slots, {fee:.2f}")
    if t["manager_id"] and t["manager_id"] != uid:
        db.notify(t["manager_id"], f"{t['name']} has {t['slots'] + add} parking slots now.", f"/terminals/{tid}", "info")
    return True, f"{t['name']} has {t['slots'] + add} parking slots now. {reports.money_txt(fee)} was paid, and the rent goes up from next month."


def _garage_plan(tid):
    """(why a garage can't be built there or "", the terminal, its cost), money aside."""
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid,))
    if not t:
        return "That terminal isn't open.", None, 0.0
    return (f"{t['name']} already has a garage." if t.get("garage") else ""), t, garage_fee()


def add_garage(tid, uid, told=None):
    """Build a garage at a terminal: pays the fee; its upkeep joins the rent from next month. told: a member who hears
    about it another way."""
    from . import economy, reports
    why, t, fee = _garage_plan(tid)
    if why:
        return False, why
    if economy.balance() < fee:
        return False, f"A garage costs {reports.money_txt(fee)}."
    cur = db.conn().execute("UPDATE terminals SET garage=1 WHERE id=? AND COALESCE(garage,0)=0", (tid,))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, f"{t['name']} already has a garage."
    if fee:
        economy.post("terminal garage", -fee, f"Garage at {t['name']} ({t['city']})")
    db.audit(uid, "terminal garage", t["name"])
    if t["manager_id"] and t["manager_id"] not in (uid, told):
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


def _transfer_plan(truck_id, to_tid):
    """(why the truck can't move there or "", truck, from, to, cost), money aside."""
    truck = db.one("SELECT * FROM trucks WHERE id=? AND status NOT IN ('sold','returned')", (truck_id or 0,))
    if not truck:
        return "That truck isn't in the fleet.", None, None, None, 0.0
    src = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (truck.get("terminal_id") or 0,))
    if not src:
        return "That truck has no home terminal. Give it one under Home terminals instead.", truck, None, None, 0.0
    dst = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (to_tid or 0,))
    if not dst:
        return "Pick an open terminal to move it to.", truck, src, None, 0.0
    why = ""
    if dst["id"] == src["id"]:
        why = f"It's already based at {src['name']}."
    elif _other_game(truck, dst):
        why = f"{dst['name']} is in the other game."
    elif used_slots(dst["id"]) >= dst["slots"]:
        why = f"{dst['name']} has no free parking slot ({dst['slots']} used)."
    return why, truck, src, dst, _move_cost(src, dst)


def transfer(truck_id, to_tid, uid, now=None, told=None):
    """Move a truck from its terminal to another one's free slot, for the transfer cost (double between regions).
    told: a member who hears about it another way."""
    from . import economy, reports
    why, truck, src, dst, cost = _transfer_plan(truck_id, to_tid)
    if why:
        return False, why
    if cost and economy.balance() < cost:
        return False, f"The transfer costs {reports.money_txt(cost)}."
    db.ex("UPDATE trucks SET terminal_id=? WHERE id=?", (dst["id"], truck_id))
    label = _truck_name(truck)
    if cost:
        economy.post("terminal transfer", -cost, f"Moved {label}: {src['name']} -> {dst['name']}")
    db.audit(uid, "truck transfer", f"truck #{truck_id}: {src['name']} -> {dst['name']}, {cost:.2f}")
    for mid, text in ((src["manager_id"], f"🚚 {label} left {src['name']} for {dst['name']}."),
                      (dst["manager_id"], f"🚚 {label} joins {dst['name']} from {src['name']}.")):
        if mid and mid not in (uid, told):
            db.notify(mid, text, "/terminals", "info")
    return True, f"{label} moved to {dst['name']}" + (f" for {reports.money_txt(cost)}." if cost else ".")


# ------------------------------------------------------------------------------------------------ requests
def ask(kind, tid, uid, truck_id=None, to_tid=None, note="", now=None, building=""):
    """A branch manager asks for a garage or a building (buildings.py) at their terminal, or for a truck to move from or to it. Nothing is paid or
    moved until the Owner or a Manager approves. Returns (ok, message)."""
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open' AND manager_id=?", (tid, uid))
    if not t:
        return False, "Only the branch manager of an open terminal can ask."
    if not on():
        return False, "Terminals are off in Settings."
    row = {"kind": kind, "terminal_id": tid, "user_id": uid, "note": (note or "").strip()[:200]}
    if kind == "garage":
        why = _garage_plan(tid)[0]
        what = f"a garage at {t['name']}"
        same = db.val("SELECT 1 FROM terminal_requests WHERE status='pending' AND kind='garage' AND terminal_id=?", (tid,))
    elif kind == "building":
        from . import buildings
        why, _t, lv, _cost = buildings.plan(tid, building)
        if not why:
            row.update(building=building, level=lv)
            what = f"a level {lv} {buildings.KINDS[building][1].lower()} at {t['name']}"
        same = db.val("SELECT 1 FROM terminal_requests WHERE status='pending' AND kind='building' AND terminal_id=? AND building=?", (tid, building))
    elif kind == "transfer":
        why, truck, src, dst, _cost = _transfer_plan(truck_id, to_tid)
        if not why and tid not in (src["id"], dst["id"]):
            why = f"Pick a truck based at {t['name']}, or one to bring there."
        if not why:
            row.update(truck_id=truck["id"], from_id=src["id"], to_id=dst["id"])
            what = f"{_truck_name(truck)} to move from {src['name']} to {dst['name']}"
        same = db.val("SELECT 1 FROM terminal_requests WHERE status='pending' AND kind='transfer' AND truck_id=?", (truck_id,))
    else:
        return False, "Ask for a garage, a building or a truck transfer."
    if why:
        return False, why
    if same:
        return False, "There's already a request for that waiting."
    db.insert("terminal_requests", created_at=now or time.time(), **row)
    who = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "")
    db.audit(uid, "terminal request", what)
    db.notify_staff(f"🏢 {who} asks for {what}.", "/terminals#branch-requests", "info")
    return True, f"Sent: you asked for {what}. The Owner or a Manager decides."


def _look(r):
    """Fill in a request for a page: what it asks for, what it costs now, and why it can't go ahead as things are."""
    from . import economy, reports
    names = {t["id"]: t["name"] for t in db.q("SELECT id, name FROM terminals")}
    r["terminal"] = names.get(r["terminal_id"], "")
    if r["kind"] == "garage":
        r["what"] = f"A garage at {r['terminal']}"
        r["problem"], _t, r["cost"] = _garage_plan(r["terminal_id"])
    elif r["kind"] == "building":
        from . import buildings
        r["what"] = f"{buildings.KINDS.get(r['building'], ('', 'Building'))[1]}, level {r['level']}, at {r['terminal']}"
        r["problem"], _t, _lv, r["cost"] = buildings.plan(r["terminal_id"], r["building"], r["level"])
    else:
        truck = db.one("SELECT * FROM trucks WHERE id=?", (r["truck_id"] or 0,))
        r["what"] = (f"{_truck_name(truck) if truck else 'A truck that is gone'}: {names.get(r['from_id'], '?')} → "
                     f"{names.get(r['to_id'], '?')}")
        r["problem"], _k, src, _d, r["cost"] = _transfer_plan(r["truck_id"], r["to_id"])
        if src and src["id"] != r["from_id"] and src["id"] != r["to_id"]:
            r["problem"] = f"The truck is based at {src['name']} now."
    if not r["problem"] and economy.balance() < r["cost"]:
        r["problem"] = f"It costs {reports.money_txt(r['cost'])}, more than the company has."
    return r


REQUESTS = """SELECT r.*, u.display_name who, d.display_name decider FROM terminal_requests r
              LEFT JOIN users u ON u.id=r.user_id LEFT JOIN users d ON d.id=r.decided_by """


def pending_requests():
    """Every request waiting for the Owner or a Manager, oldest first."""
    return [_look(r) for r in db.q(REQUESTS + "WHERE r.status='pending' ORDER BY r.created_at, r.id")]


def requests_of(tid, limit=10):
    """One terminal's own requests, newest first."""
    return [_look(r) for r in db.q(REQUESTS + "WHERE r.terminal_id=? ORDER BY r.created_at DESC, r.id DESC LIMIT ?", (tid, limit))]


def _settle(r, status, uid, reason="", now=None):
    """Move a waiting request to its answer. False when someone else got there first."""
    c = db.conn()
    cur = c.execute("UPDATE terminal_requests SET status=?, decided_by=?, decided_at=?, reason=? WHERE id=? AND status='pending'",
                    (status, uid, now or time.time(), (reason or "").strip()[:200], r["id"]))
    c.commit()
    return cur.rowcount == 1


def decide(rid, approve, uid, reason="", now=None):
    """The Owner or a Manager answers a request. Approving does it there and then, at today's cost and only if it still
    can be done; if not, the request keeps waiting. Returns (ok, message)."""
    r = db.one("SELECT * FROM terminal_requests WHERE id=? AND status='pending'", (rid,))
    if not r:
        return False, "That request isn't waiting any more."
    _look(r)
    if not approve:
        if not _settle(r, "declined", uid, reason, now):
            return False, "That request isn't waiting any more."
        why = (reason or "").strip()[:200]
        db.audit(uid, "terminal request declined", r["what"])
        if r["user_id"] != uid:
            db.notify(r["user_id"], f"❌ Declined: {r['what']}." + (f" {why}" if why else ""), f"/terminals/{r['terminal_id']}", "warning")
        return True, f"Declined: {r['what']}."
    if r["problem"]:
        return False, f"Can't approve it now. {r['problem']}"
    if not _settle(r, "approved", uid, now=now):               # first, so two clicks can't pay twice
        return False, "That request isn't waiting any more."
    ok = False
    try:
        from . import buildings
        ok, msg = add_garage(r["terminal_id"], uid, told=r["user_id"]) if r["kind"] == "garage" else \
            buildings.build(r["terminal_id"], r["building"], uid, told=r["user_id"], want=r["level"], now=now) if r["kind"] == "building" else \
            transfer(r["truck_id"], r["to_id"], uid, now, told=r["user_id"])
    finally:
        if not ok:
            db.update("terminal_requests", rid, status="pending", decided_by=None, decided_at=None)
    if ok:
        db.audit(uid, "terminal request approved", r["what"])
        if r["user_id"] != uid:
            db.notify(r["user_id"], f"✅ Approved: {r['what']}.", f"/terminals/{r['terminal_id']}", "success")
    return ok, msg


def withdraw(rid, uid):
    r = db.one("SELECT * FROM terminal_requests WHERE id=? AND user_id=?", (rid, uid))
    if not r or not _settle(r, "withdrawn", uid):
        return False, "That request isn't waiting any more."
    return True, "Request withdrawn."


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


LOSS_MONTHS = 2


def losing_months(t, month):
    """The full months in a row, up to and including this one, that a terminal ended below zero, oldest first:
    [(month, net)]. The month it opened isn't a full one, unless that was right at its start."""
    from . import reports
    out = []
    while len(out) < 24 and reports.month_bounds(month)[0] >= t["created_at"]:
        net = pnl(t["id"], month)["net"]
        if net >= 0:
            break
        out.append((month, net))
        month = reports.prev_month(month)
    return out[::-1]


def warn_losses(month):
    """Once a month, for the month that just ended: a terminal with two full months in a row at a loss gets one message
    to its branch manager and the Owner, and no more until it has had a better month. Returns how many it warned about."""
    from . import reports
    n = 0
    for t in open_terminals():
        lost = losing_months(t, month)
        if len(lost) < LOSS_MONTHS or t["loss_warned"] >= lost[0][0]:      # already told about this run of losses
            continue
        db.update("terminals", t["id"], loss_warned=month)
        two = " and ".join(f"{reports.money_txt(net)} in {reports.month_bounds(m)[2].split()[0]}" for m, net in lost[-LOSS_MONTHS:])
        people = {r["id"] for r in db.q("SELECT id FROM users WHERE role='owner' AND status!='removed'")} | {t["manager_id"]}
        for uid in people - {None, 0}:
            db.notify(uid, f"📉 {t['name']} has lost money {len(lost)} months in a row after rent"
                           f"{': ' if len(lost) == LOSS_MONTHS else ', most recently '}{two}.",
                      f"/terminals/{t['id']}", "warning")
        n += 1
    return n


# ------------------------------------------------------------------------------------------------ money
def _charge(t, month, now):
    """This month's rent for one terminal, once."""
    from . import economy
    if db.val("SELECT 1 FROM terminal_rent WHERE terminal_id=? AND month=?", (t["id"], month)):
        return 0.0
    amt = rent_of(t)
    db.ex("INSERT INTO terminal_rent(terminal_id, month, amount, paid_at) VALUES (?,?,?,?)", (t["id"], month, amt, now))
    from . import buildings
    extra = min(amt, buildings.upkeep(t["id"]))             # a line of its own
    if amt - extra >= 0.01:
        economy.post("terminal rent", -round(amt - extra, 2), f"Rent {t['name']} ({month})")
    if extra:
        economy.post("terminal upkeep", -extra, f"Buildings {t['name']} ({month})")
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
        try:
            warn_losses(prev)
        except Exception:   # noqa: BLE001  # nor may the warnings
            import logging
            logging.getLogger(__name__).exception("terminal loss warning")
    for t in open_terminals():
        if _charge(t, month, now):
            n += 1
            prev = reports.prev_month(month)
            if t["manager_id"] and db.val("SELECT 1 FROM terminal_rent WHERE terminal_id=? AND month=?", (t["id"], prev)):
                p = pnl(t["id"], prev)
                db.notify(t["manager_id"], f"🏢 {t['name']} in {reports.month_bounds(prev)[2]}: {p['loads']} loads, "
                                           f"{reports.money_txt(p['net'])} after rent.", "/terminals", "info")
    return n


def _stamp(job):
    """Keep the terminal a delivered load counts for: its truck's, else its driver's, as they are now."""
    if job:
        db.ex("""UPDATE jobs SET terminal_id=COALESCE((SELECT terminal_id FROM trucks WHERE id=jobs.truck_id),
                                                      (SELECT terminal_id FROM users WHERE id=jobs.user_id))
                 WHERE id=? AND terminal_id IS NULL""", (job["id"],))


def on_delivery(job):
    """A load that starts or ends at a terminal's city: the terminal bonus. Returns the amount booked. Every load
    also keeps the terminal it counts for, bonus or not."""
    _stamp(job)
    if not on() or not job or not bonus_pct():
        return 0.0
    if db.val("SELECT 1 FROM terminal_bonuses WHERE job_id=?", (job["id"],)):
        return 0.0
    game = job.get("game") or "ats"
    from . import buildings
    ends = [x for x in (at_city(game, job.get("source_city")), at_city(game, job.get("destination_city"))) if x]
    if not ends:
        return 0.0
    t = max(ends, key=lambda x: buildings.level(x["id"], "sales"))        # the better sales office; the first one when they're the same
    revenue = job.get("revenue") or job.get("income") or 0
    more = round(revenue * buildings.share(t["id"], "sales"), 2)
    amt = round(revenue * bonus_pct() / 100, 2) + more
    amt = round(amt, 2)
    if amt <= 0:
        return 0.0
    from . import economy
    db.ex("INSERT INTO terminal_bonuses(job_id, terminal_id, amount, created_at) VALUES (?,?,?,?)",
          (job["id"], t["id"], amt, time.time()))
    economy.post("terminal bonus", amt, f"{t['name']} bonus, job #{job['id']}", job_id=job["id"])
    if more > 0:
        buildings.gained(t["id"], "sales", more)
    return amt


def pnl(tid, month=None):
    """A terminal's month: the loads delivered by the trucks (or, for a truck with no terminal, the drivers) based there
    at the time, their revenue and profit, the bonuses earned at its yard, what its fuel island saved and its rent."""
    from . import buildings, reports
    month = month or reports.month_key()
    start, end, _label = reports.month_bounds(month)
    r = db.one("""SELECT COUNT(*) n, SUM(COALESCE(NULLIF(j.revenue,0), j.income, 0)) rev, SUM(COALESCE(j.profit,0)) pr
                  FROM jobs j WHERE j.status='delivered' AND j.finished_at>=? AND j.finished_at<?
                  AND j.terminal_id=?""", (start, end, tid)) or {}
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
    fuel = buildings.fuel_saved(tid, start, end)
    return {"loads": r.get("n") or 0, "fuel_saved": fuel, "revenue": round(r.get("rev") or 0, 2), "profit": round(profit, 2),
            "bonus": round(bonus, 2), "rent": round(rent, 2), "net": round(profit + bonus + fuel - rent, 2),
            "garage_hours": round(saved, 1), "garage_kits": kits_saved}


def history(t, months=12):
    """A terminal's profit and loss month by month, oldest first: the last `months` it was open in."""
    from . import reports
    first = reports.month_key(t["created_at"])
    month = reports.month_key(t["closed_at"] if t["status"] != "open" and t["closed_at"] else None)
    out = []
    while month >= first and len(out) < months:
        out.append(dict(pnl(t["id"], month), month=month, label=reports.month_bounds(month)[2]))
        month = reports.prev_month(month)
    return out[::-1]


def rent_due(a, b):
    """The rents that fall due before b, oldest first: [(when, terminal, amount)]. Rent is due on the 1st; this
    month's is there too while it's unpaid (dated the 1st, so before a)."""
    from . import reports
    if not on():
        return []
    out, month, rented = [], reports.month_key(a), open_terminals()
    while reports.month_bounds(month)[0] < b:
        paid = {r["terminal_id"] for r in db.q("SELECT terminal_id FROM terminal_rent WHERE month=?", (month,))}
        out += [(reports.month_bounds(month)[0], t, rent_of(t)) for t in rented if t["id"] not in paid]
        month = reports.next_month(month)
    return out


def weekly_rent():
    """All terminals' rent as an average week."""
    return round(sum(rent_of(t) for t in open_terminals()) * 12 / 52, 2) if on() else 0.0


SUGGEST_DAYS, SUGGEST_SLOTS = 90, 10


def suggestions(game=None, now=None, limit=5):
    """The cities without a terminal that the company delivered to or from most in the last 90 days: [{game, city,
    region, loads, bonus, rent, net}]. bonus: what a terminal there would have added at today's rate. A load pays one
    bonus, so one that starts or ends at a terminal the company has already adds nothing."""
    from . import rivals
    from .fuel_prices import _fold
    now = now or time.time()
    have = {(t["game"], _fold(t["city"].strip())) for t in open_terminals()}
    out = {}
    for j in db.q("""SELECT COALESCE(NULLIF(game,''),'ats') game, source_city, destination_city,
                     COALESCE(NULLIF(revenue,0), income, 0) rev FROM jobs
                     WHERE status='delivered' AND finished_at>=? AND finished_at<=?""", (now - SUGGEST_DAYS * 86400, now)):
        if game and j["game"] != game:
            continue
        ends = {(j["game"], _fold(c.strip())): c.strip() for c in (j["source_city"], j["destination_city"]) if c and c.strip()}
        earns = 0 if have & set(ends) else max(0, round(j["rev"] * bonus_pct() / 100, 2))
        for key, city in ends.items():
            if key not in have:
                r = out.setdefault(key, {"game": key[0], "city": city, "loads": 0, "bonus": 0.0})
                r["loads"] += 1
                r["bonus"] += earns
    rent = round(rent_of({"slots": SUGGEST_SLOTS}) * SUGGEST_DAYS * 12 / 365, 2)
    best = sorted(out.values(), key=lambda r: (-r["loads"], -r["bonus"], r["city"]))[:limit]
    for r in best:
        r.update(region=rivals.region_of(r["game"], r["city"]), bonus=round(r["bonus"], 2), rent=rent, net=round(r["bonus"] - rent, 2))
    return best


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/terminals")
@login_required
def page():
    from . import buildings, reports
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
        t["grade"] = buildings.rank(t) if buildings.on() else None
        t["see_money"] = see_all or t["mine"]       # a branch manager sees only their own terminal's money
        rows.append(t)
    ranked = sorted(rows, key=lambda r: (not r["met"], -r["pnl"]["net"], -r["pnl"]["loads"], r["id"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    winners = db.q("""SELECT w.*, t.name, t.city FROM terminal_winners w LEFT JOIN terminals t ON t.id=w.terminal_id
                      WHERE w.terminal_id IS NOT NULL ORDER BY w.month DESC LIMIT 6""")
    for w in winners:
        w["label"] = reports.month_bounds(w["month"])[2]
    trucks = db.q("SELECT id, brand, model, plate, game, terminal_id FROM trucks WHERE status NOT IN ('sold','returned') "
                  "AND COALESCE(quick_job,0)=0 ORDER BY brand, model")
    members = db.q("SELECT id, display_name, username, role, terminal_id FROM users WHERE status!='removed' "
                   "ORDER BY display_name")
    return render_template("terminals.html", terminals=rows, standings=ranked, winners=winners, trucks=trucks,
                           members=members, on=on(), cities={g: sorted(known_cities(g).values(), key=str.lower) for g in ("ats", "ets2")}, waiting=waiting_for(me["id"]), see_all=see_all,
                           requests=pending_requests() if can("admin") else [],
                           closed=db.q("SELECT id, name, city, closed_at FROM terminals WHERE status!='open' ORDER BY closed_at DESC, id DESC LIMIT 30"),
                           suggested=suggestions(game_scope()) if can("admin") and on() else [], s_days=SUGGEST_DAYS, s_slots=SUGGEST_SLOTS,
                           pick={"city": request.args.get("city", "")[:60], "game": request.args.get("game", "")},
                           garage=dict(upkeep=garage_upkeep(), pct=garage_pct(), parts=garage_parts_pct()),
                           transfer_cost=transfer_cost(), win_xp=win_xp(),
                           month=reports.month_bounds(month)[2], fee=open_fee(), per_slot=db.setting_f(
                               "terminal_rent_per_slot", 250), pct=bonus_pct(), max_open=MAX_OPEN,
                           smin=SLOTS_MIN, smax=SLOTS_MAX)


@bp.route("/terminals/<int:tid>")
@login_required
def detail(tid):
    """One terminal: its trucks, drivers and recent loads, its last 12 months, and (Managers) changing it."""
    from . import buildings, economy, reports
    t = db.one("SELECT t.*, u.display_name manager FROM terminals t LEFT JOIN users u ON u.id=t.manager_id WHERE t.id=?",
               (tid,)) or abort(404)
    month = reports.month_key()
    start, end, label = reports.month_bounds(month)
    see_money = perms.has("finance") or can("admin") or (t["status"] == "open" and t["manager_id"] == user()["id"])
    t["used"], t["rent"], t["pnl"] = used_slots(tid), rent_of(t), pnl(tid, month)
    t["met"] = target_met(t, t["pnl"])
    done = "j.status='delivered' AND j.terminal_id=? AND j.finished_at>=? AND j.finished_at<?"
    trucks = db.q(f"""SELECT k.*, u.display_name driver, (SELECT COUNT(*) FROM jobs j WHERE j.truck_id=k.id AND {done}) loads
                      FROM trucks k LEFT JOIN users u ON u.id=k.assigned_user_id
                      WHERE k.terminal_id=? AND k.status NOT IN ('sold','returned') ORDER BY k.brand, k.model""",  # nosec B608  # fixed text
                  (tid, start, end, tid))
    drivers = db.q(f"""SELECT u.id, u.display_name, u.color, (SELECT COUNT(*) FROM jobs j WHERE j.user_id=u.id AND {done}) loads
                       FROM users u WHERE u.terminal_id=? AND u.status!='removed' ORDER BY u.display_name""",  # nosec B608  # fixed text
                   (tid, start, end, tid))
    jobs = db.q("""SELECT j.*, u.display_name driver FROM jobs j LEFT JOIN users u ON u.id=j.user_id
                   WHERE j.status='delivered' AND j.terminal_id=? ORDER BY j.finished_at DESC LIMIT 20""", (tid,))
    months = history(t)
    chart = [{"label": m["label"].split()[0][:3] + " " + m["month"][2:4], "earned": round(m["profit"] + m["bonus"] + m["fuel_saved"], 2),
              "rent": m["rent"], "net": m["net"]} for m in months] if see_money else []
    wins = [reports.month_bounds(w["month"])[2] for w in
            db.q("SELECT month FROM terminal_winners WHERE terminal_id=? ORDER BY month DESC LIMIT 12", (tid,))]
    members = db.q("SELECT id, display_name FROM users WHERE status!='removed' ORDER BY display_name") if can("admin") else []
    mine = t["status"] == "open" and t["manager_id"] == user()["id"]
    built = buildings.rows(tid) if buildings.on() and t["status"] == "open" else []
    waits = {r["building"] for r in db.q("SELECT building FROM terminal_requests WHERE status='pending' AND kind='building' AND terminal_id=?", (tid,))}
    asks = {"on": mine and on() and not can("admin"), "others": [], "bring": []}      # a Manager just does it
    if asks["on"]:
        asks["others"] = [dict(o, free=max(0, o["slots"] - used_slots(o["id"]))) for o in open_terminals(t["game"]) if o["id"] != tid]
        asks["bring"] = db.q("""SELECT k.id, k.brand, k.model, k.plate, o.name terminal FROM trucks k JOIN terminals o ON o.id=k.terminal_id
                                WHERE o.status='open' AND o.game=? AND o.id!=? AND k.status NOT IN ('sold','returned')
                                AND COALESCE(k.quick_job,0)=0 ORDER BY o.name, k.brand, k.model""", (t["game"], tid))
        asks["send"] = [k for k in trucks if not k.get("quick_job")]
    return render_template("terminal.html", t=t, month=label, see_money=see_money, trucks=trucks, drivers=drivers, jobs=jobs,
                           months=months, chart=chart, wins=wins, members=members, smin=SLOTS_MIN, smax=SLOTS_MAX, slot_fee=slot_fee(), per_slot=db.setting_f("terminal_rent_per_slot", 250),
                           asks=asks, requests=requests_of(tid) if mine or can("admin") else [], transfer_cost=transfer_cost(),
                           garage=dict(fee=garage_fee(), upkeep=garage_upkeep(), pct=garage_pct(), parts=garage_parts_pct()),
                           built=built, waits=waits, island=any(m["fuel_saved"] for m in months), grade=buildings.rank(t) if built else None, LEVELS=buildings.LEVELS, RANKS=buildings.RANKS[::-1],
                           upkeep=buildings.upkeep(tid), upkeep_pct=buildings.upkeep_pct(), cash=economy.balance() if can("admin") else 0)


def _back(ok, msg, tid=None):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("terminals.detail", tid=tid) if tid else url_for("terminals.page"))


@bp.route("/terminals/new", methods=["POST"])
@login_required(role="admin")
def new():
    f = request.form
    return _back(*open_terminal(f.get("game"), f.get("city"), f.get("name"), f.get("slots"), f.get("manager_id"),
                                user()["id"], any_city=f.get("any_city") == "1"))


@bp.route("/terminals/<int:tid>/edit", methods=["POST"])
@login_required(role="admin")
def edit_view(tid):
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    f = request.form
    return _back(*edit(tid, f.get("name"), f.get("slots"), f.get("manager_id"), user()["id"],
                       f.get("target_loads"), f.get("target_net")), tid=tid)


@bp.route("/terminals/<int:tid>/garage", methods=["POST"])
@login_required(role="admin")
def garage_view(tid):
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    return _back(*add_garage(tid, user()["id"]), tid=tid)


@bp.route("/terminals/<int:tid>/expand", methods=["POST"])
@login_required(role="admin")
def expand_view(tid):
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    have = request.form.get("have", "")
    return _back(*expand(tid, request.form.get("add"), user()["id"], have=int(have) if have.isdecimal() and len(have) < 4 else None), tid=tid)


@bp.route("/terminals/<int:tid>/build", methods=["POST"])
@login_required(role="admin")
def build_view(tid):
    from . import buildings
    if not db.val("SELECT 1 FROM terminals WHERE id=?", (tid,)):
        abort(404)
    f = request.form                                       # level: the one on the button, so a second click builds nothing more
    want = int(f["level"]) if f.get("level", "").isdecimal() and len(f["level"]) < 3 else None
    return _back(*buildings.build(tid, f.get("building"), user()["id"], want=want), tid=tid)


@bp.route("/terminals/transfer", methods=["POST"])
@login_required(role="admin")
def transfer_view():
    f = request.form
    try:
        truck, tid = int(f.get("truck_id") or 0), int(f.get("terminal_id") or 0)
    except ValueError:
        return _back(False, "Pick a truck and the terminal to move it to.")
    return _back(*transfer(truck, tid, user()["id"]))


@bp.route("/terminals/<int:tid>/request", methods=["POST"])
@login_required
def request_view(tid):
    f = request.form
    if not db.val("SELECT 1 FROM terminals WHERE id=? AND manager_id=?", (tid, user()["id"])):
        abort(403)
    try:
        truck, to = int(f.get("truck_id") or 0), int(f.get("to_id") or 0)
    except ValueError:
        return _back(False, "Pick a truck and the terminal to move it to.", tid)
    return _back(*ask(f.get("kind"), tid, user()["id"], truck, to, f.get("note"), building=f.get("building") or ""), tid=tid)


@bp.route("/terminals/requests/<int:rid>/<any(approve,decline):answer>", methods=["POST"])
@login_required(role="admin")
def decide_view(rid, answer):
    if not db.val("SELECT 1 FROM terminal_requests WHERE id=?", (rid,)):
        abort(404)
    return _back(*decide(rid, answer == "approve", user()["id"], request.form.get("reason")))


@bp.route("/terminals/requests/<int:rid>/withdraw", methods=["POST"])
@login_required
def withdraw_view(rid):
    r = db.one("SELECT * FROM terminal_requests WHERE id=? AND user_id=?", (rid, user()["id"])) or abort(404)
    return _back(*withdraw(rid, user()["id"]), tid=r["terminal_id"])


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
        trucks = used_slots(t["id"])
        mine = see_all or t["manager_id"] == uid
        net = pnl(t["id"])["net"] if mine else None
        out.append({"name": t["name"], "city": t["city"], "trucks": trucks, "net": net,
                    "colour": "#8fa8cc" if net is None else ("#2fb67c" if net >= 0 else "#e23552")})
    return out
