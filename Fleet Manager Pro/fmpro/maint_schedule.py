"""Maintenance: work orders, downtime and parts, and paying for work on a truck or a trailer.

record() is the one place maintenance is logged and paid, for Record maintenance on Fleet & Garages and for a finished
work order alike."""
import datetime
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS maint_plans (
    id INTEGER PRIMARY KEY, truck_id INTEGER REFERENCES trucks(id), kind TEXT NOT NULL,
    interval_km REAL DEFAULT 0, interval_days REAL DEFAULT 0, est_cost REAL DEFAULT 0,
    notes TEXT DEFAULT '', active INTEGER DEFAULT 1, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY, truck_id INTEGER REFERENCES trucks(id), plan_id INTEGER REFERENCES maint_plans(id),
    kind TEXT NOT NULL, status TEXT DEFAULT 'open',
    due_odometer REAL DEFAULT 0, due_date REAL DEFAULT 0,
    started_at REAL DEFAULT 0, completed_at REAL DEFAULT 0,
    actual_cost REAL DEFAULT 0, mechanic TEXT DEFAULT '', notes TEXT DEFAULT '',
    created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS parts_inventory (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, part_number TEXT DEFAULT '',
    qty_on_hand REAL DEFAULT 0, reorder_point REAL DEFAULT 1, unit_cost REAL DEFAULT 0,
    supplier TEXT DEFAULT '', notes TEXT DEFAULT '', updated_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS work_order_parts (
    work_order_id INTEGER REFERENCES work_orders(id), part_id INTEGER REFERENCES parts_inventory(id),
    qty_used REAL DEFAULT 0, PRIMARY KEY (work_order_id, part_id));

CREATE TABLE IF NOT EXISTS downtime_records (
    id INTEGER PRIMARY KEY, truck_id INTEGER REFERENCES trucks(id), reason TEXT DEFAULT '',
    work_order_id INTEGER REFERENCES work_orders(id), started_at REAL NOT NULL,
    ended_at REAL DEFAULT 0, notes TEXT DEFAULT '');
"""


MAINT_PRICES = {"service": 800, "tyres": 2400, "inspection": 150, "upgrade": 0, "wash": 40}   # defaults; Settings > Economy
# what a work order can be: "other" costs what's typed when it's done, the rest have their price in Settings > Economy
TYPES = {"service": "Service", "repair": "Repair", "tyres": "Tyres", "inspection": "Inspection", "upgrade": "Upgrade",
         "wash": "Wash", "other": "Something else"}


def init():
    """Create the maintenance scheduler tables."""
    c = db.conn()
    c.executescript(SCHEMA)
    if "job_type" not in {r[1] for r in c.execute("PRAGMA table_info(work_orders)")}:
        c.execute("ALTER TABLE work_orders ADD COLUMN job_type TEXT NOT NULL DEFAULT 'other'")
    for col in ("link_refs", "link_from", "link_done"):      # shared (linked.py): its ids in every company, who made it, who finished and paid
        if col not in {r[1] for r in c.execute("PRAGMA table_info(work_orders)")}:
            c.execute(f"ALTER TABLE work_orders ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")  # nosec B608  # fixed names
    for table in ("work_orders", "downtime_records"):        # work on a trailer: trailer_id is set and truck_id isn't
        if "trailer_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN trailer_id INTEGER REFERENCES trailers(id)")
    c.commit()


# ------------------------------------------------------------------------------------------------ paying for it
def price(truck_id, kind, trailer_id=None):
    """What a kind of maintenance costs today, before insurance and warranty. A repair: the truck's wear x the rate.
    A trailer has its own repair rate and inspection price in Settings; the rest costs the same as a truck's."""
    from . import economy
    if trailer_id and kind == "inspection":
        from . import annualinsp
        return annualinsp.price("trailer")
    if trailer_id and kind not in MAINT_PRICES:
        from . import trailer_wear
        t = db.one("SELECT * FROM trailers WHERE id=?", (trailer_id,))
        return round(trailer_wear.pct(t) * trailer_wear.rate(), 2) if t and t["wear_user"] is not None else 0.0
    if kind in MAINT_PRICES:
        return round(db.setting_f("maint_price_" + kind, MAINT_PRICES[kind]), 2)
    return economy.repair_price(truck_id)


def trailer_problem(trailer_id, kind):
    """Why this work can't be done on a trailer now (a sentence), or None when it can."""
    from . import annualinsp, trailer_wear
    t = annualinsp.row("trailer", trailer_id)
    if not annualinsp.kept("trailer", t):
        return "That trailer isn't in the fleet any more."
    if kind == "repair" and t["wear_user"] is None:
        return (f"The {trailer_wear.label(t)} trailer's wear isn't known yet. Hook it up in the game with no job, or on a "
                "Cargo Market job, for about 20 seconds first.")
    if kind in ("repair", "inspection") and db.val("SELECT 1 FROM repair_queue WHERE trailer_id=? AND status IN ('queued','working')", (trailer_id,)):
        return f"The {trailer_wear.label(t)} trailer is in the Repair Shop. Try again when it's done."
    if kind == "inspection":
        return annualinsp.cant_pay("trailer", t, annualinsp.price("trailer"), "The inspection")
    return None


def _record_trailer(trailer_id, kind, notes, uid, cost):
    """record() for a trailer. The company's insurance and warranties are for trucks, so they don't pay toward it."""
    from . import annualinsp, economy, trailer_wear
    t = db.one("SELECT * FROM trailers WHERE id=?", (trailer_id,))
    cost = round(float(cost or 0), 2) if kind == "other" else price(None, kind, trailer_id)
    failed = annualinsp.problems("trailer", t) if kind == "inspection" else []
    if failed:
        notes = ((notes + " " if notes else "") + "Failed: " + "; ".join(failed))[:500]
    driver = cost if kind == "inspection" and annualinsp.payer("trailer", t) else 0.0
    db.insert("maintenance", trailer_id=trailer_id, kind=annualinsp.FAILED if failed else kind, cost=cost - driver,
              driver_paid=driver, notes=notes, user_id=uid, created_at=time.time(), game_age=t["game_age"])
    if kind == "inspection":
        annualinsp.charge("trailer", t, cost, "inspection", uid)
    elif cost:
        economy.post("maintenance", -cost, f"{'Maintenance' if kind == 'other' else kind.title()} — {trailer_wear.label(t)} trailer")
    return {"cost": cost - driver, "insured": 0.0, "warranty": 0.0, "failed": failed, "driver": driver}


def record(truck_id, kind, notes="", uid=None, cost=None, trailer_id=None):
    """Log maintenance on a truck (None: no truck) and pay for it from the company account. A repair is paid by the
    company's insurance and the truck's warranty first; a service resets the truck's countdown. `cost` is only for
    kind "other", which has no set price. Returns {"cost": what the company paid, "insured", "warranty",
    "driver": what the truck's
    driver paid instead (an inspection, see annualinsp.payer), "failed": why an inspection didn't pass}.
    With trailer_id the work is on that trailer instead (check trailer_problem first)."""
    if trailer_id:
        return _record_trailer(trailer_id, kind, notes, uid, cost)
    from . import economy
    cost = round(float(cost or 0), 2) if kind == "other" else price(truck_id, kind)
    failed = []
    if kind == "inspection" and truck_id:          # a worn-out truck doesn't pass, and a failed one never counts
        from . import annualinsp
        t = db.one("SELECT * FROM trucks WHERE id=?", (truck_id,))
        failed = annualinsp.problems("truck", t) if annualinsp.kept("truck", t) else []
        if failed:
            notes = ((notes + " " if notes else "") + "Failed: " + "; ".join(failed))[:500]
    bill, covered, under = None, 0.0, 0.0
    if kind == "repair":
        from . import insurance, upgrades, warranty
        if truck_id:
            upgrades.repaired(truck_id, cost)      # what the tire program took off
        bill = cost                                # the company's insurance pays its part of a repair
        cost, covered = insurance.claim(db.val("SELECT game FROM trucks WHERE id=?", (truck_id,)) if truck_id else None, bill)
        if truck_id:                               # then the truck's warranty pays what's left, up to its cover
            cost, under = warranty.cover(truck_id, cost)
            if under:
                notes = (notes + " " if notes else "") + f"Warranty paid {db.setting('currency', '$')}{under:,.2f}."
    odo = db.val("SELECT odometer FROM trucks WHERE id=?", (truck_id,), 0) if truck_id else 0
    driver = 0.0
    if kind == "inspection" and truck_id and cost and annualinsp.payer("truck", t):
        annualinsp.charge("truck", t, cost, "inspection", uid)
        cost, driver = 0.0, cost
    db.insert("maintenance", truck_id=truck_id, kind="failed inspection" if failed else kind, cost=cost, driver_paid=driver, bill=bill, insured=covered, odometer=odo,
              notes=notes, user_id=uid, created_at=time.time(),
              game_age=db.val("SELECT game_age FROM trucks WHERE id=?", (truck_id or 0,), None))
    if truck_id and kind == "repair":
        from . import crewtrips
        crewtrips.repaired(truck_id)
    if truck_id and kind == "service":
        db.ex("UPDATE trucks SET last_service_odo=odometer WHERE id=?", (truck_id,))
    if cost:
        name = "Maintenance" if kind == "other" else kind.title()
        economy.post("maintenance", -cost, f"{name} — truck #{truck_id}" if truck_id else name)
    return {"cost": cost, "insured": covered, "warranty": under, "failed": failed, "driver": driver}


def due_soon(days=14):
    """Return trucks with a work order due within N days or N*avg_km_per_day km.
    Estimates daily km from odometer / days since created_at.
    Returns list of dicts with truck info + work order info."""
    now = time.time()
    day_seconds = days * 86400

    # Get trucks with their daily km rate
    trucks = db.q("""
        SELECT id, brand, model, odometer, created_at, last_service_odo, service_interval_km
        FROM trucks WHERE status='active'
    """)

    results = []
    for truck in trucks:
        truck_id = truck["id"]
        odo = truck["odometer"] or 0
        created_at = truck["created_at"] or now
        days_owned = max(1, (now - created_at) / 86400)
        avg_km_per_day = odo / days_owned if days_owned > 0 else 0

        # Find open work orders due soon (by date or km)
        due_odometer_threshold = odo + (avg_km_per_day * days)
        due_date_threshold = now + day_seconds

        wos = db.q("""
            SELECT * FROM work_orders
            WHERE truck_id=? AND status IN ('open', 'in_progress')
            AND (due_date > 0 AND due_date <= ? OR due_odometer > 0 AND due_odometer <= ?)
            ORDER BY due_date, due_odometer
        """, (truck_id, due_date_threshold, due_odometer_threshold))

        for wo in wos:
            # Determine which threshold triggered
            by_date = wo["due_date"] and wo["due_date"] <= due_date_threshold
            by_km = wo["due_odometer"] and wo["due_odometer"] <= due_odometer_threshold

            if by_date or by_km:
                results.append({
                    "truck": truck,
                    "work_order": wo,
                    "due_by_date": by_date,
                    "due_by_km": by_km,
                    "avg_km_per_day": avg_km_per_day,
                    "km_until_due": (wo["due_odometer"] or 0) - odo if wo["due_odometer"] else None,
                    "days_until_due": (wo["due_date"] - now) / 86400 if wo["due_date"] else None,
                })

    return results


def overdue():
    """Return work orders past due_date or past due_odometer vs current truck odometer."""
    now = time.time()

    wos = db.q("""
        SELECT wo.*, t.brand, t.model, t.odometer
        FROM work_orders wo
        JOIN trucks t ON t.id = wo.truck_id
        WHERE wo.status IN ('open', 'in_progress')
        AND t.status NOT IN ('sold', 'returned')
        AND (wo.due_date > 0 AND wo.due_date < ? OR wo.due_odometer > 0 AND wo.due_odometer < t.odometer)
        ORDER BY wo.due_date, wo.due_odometer
    """, (now - 86400,))             # due dates are midnight: the whole day still counts

    return wos


def days_left(due_date, now=None):
    """Whole days until a due date on this PC's calendar: 0 today, negative when it's past."""
    today = datetime.date.fromtimestamp(now or time.time())
    return (datetime.date.fromtimestamp(due_date) - today).days


def _end_downtime(wo_id, note, now):
    db.ex("""UPDATE downtime_records SET ended_at=?, notes=TRIM(COALESCE(notes,'') || ?)
             WHERE work_order_id=? AND COALESCE(ended_at,0)=0""", (now, f" [{note}]", wo_id))


def start_work_order(wo_id):
    """Start an open work order: the truck's or trailer's downtime counts from now. False when it isn't open (two clicks)."""
    from . import linked
    started = begin(wo_id, time.time())
    if started:
        linked.share_work(wo_id)
    return started


def begin(wo_id, now):
    c = db.conn()
    cur = c.execute("UPDATE work_orders SET status='in_progress', started_at=? WHERE id=? AND status='open'", (now, wo_id))
    c.commit()
    if cur.rowcount != 1:
        return False
    wo = db.one("SELECT * FROM work_orders WHERE id=?", (wo_id,))
    db.insert("downtime_records", truck_id=wo["truck_id"], trailer_id=wo["trailer_id"], reason=wo["kind"], work_order_id=wo_id, started_at=now)
    return True


def cancel_work_order(wo_id, tell=True):
    """Cancel a work order that won't be done; downtime it had started ends now.
    tell=False: another company cancelled it and knows already."""
    from . import linked, maint_plans
    now = time.time()
    with maint_plans.lock:
        db.update("work_orders", wo_id, status="cancelled", completed_at=now)
        _end_downtime(wo_id, "work order cancelled", now)
        maint_plans.skip(db.one("SELECT * FROM work_orders WHERE id=?", (wo_id,)), now)      # a plan's: not made again until next time
    if tell:
        linked.share_work(wo_id)


def create_work_order(truck_id, kind, due_odometer=None, due_date=None, plan_id=None, notes="", job_type="other", trailer_id=None):
    """Insert a work order and return its id. job_type: one of TYPES, it decides what finishing it costs."""
    from . import linked
    wid = db.insert("work_orders",
                     truck_id=truck_id,
                     trailer_id=trailer_id,
                     job_type=job_type if job_type in TYPES else "other",
                     plan_id=plan_id,
                     kind=kind,
                     due_odometer=due_odometer or 0,
                     due_date=due_date or 0,
                     notes=notes,
                     created_at=time.time())
    linked.share_work(wid)
    return wid


def complete_work_order(wo_id, actual_cost=0, notes="", uid=None):
    """Finish a work order: end its downtime, log the maintenance and pay for it (see record). actual_cost is only used
    for "other" work. Returns record()'s result, or None when it was already finished (two clicks never pay twice)."""
    from . import maint_plans
    with maint_plans.lock:                       # a plan never sees it finished but not logged yet, and makes another
        return _complete(wo_id, actual_cost, notes, uid)


def _complete(wo_id, actual_cost, notes, uid):
    now = time.time()
    c = db.conn()
    cur = c.execute("UPDATE work_orders SET status='done', completed_at=? WHERE id=? AND status IN ('open','in_progress')",
                    (now, wo_id))
    c.commit()
    if cur.rowcount != 1:
        return None
    wo = db.one("SELECT * FROM work_orders WHERE id=?", (wo_id,))
    _end_downtime(wo_id, "work order completed", now)
    text = f"Work order #{wo_id}: " + ". ".join(n for n in (wo["kind"], wo["notes"], notes) if n)
    paid = record(wo["truck_id"], wo["job_type"], text[:500], uid, cost=actual_cost, trailer_id=wo["trailer_id"])
    db.update("work_orders", wo_id, actual_cost=paid["cost"], done_odometer=db.val("SELECT odometer FROM trucks WHERE id=?", (wo["truck_id"] or 0,), None), notes=" | ".join(n for n in (wo["notes"], notes) if n))
    from . import linked
    linked.share_work(wo_id, failed=bool(paid["failed"]))
    return paid


def done_elsewhere(wo, company, odometer, failed, at, uid):
    """Another company that has this truck or trailer finished this work order and paid for it (linked.py): it counts here too, at no
    charge. A service restarts the countdown from where the truck was when it was done. Call it with maint_plans.lock."""
    from . import annualinsp, linkup
    what = "trailer" if wo["trailer_id"] else "truck"
    vid, now = wo[what + "_id"], time.time()
    t = db.one("SELECT 0 odometer, game_age FROM trailers WHERE id=?" if wo["trailer_id"] else "SELECT odometer, game_age FROM trucks WHERE id=?", (vid,))
    at, here = min(now, at), t["odometer"] or 0
    odo = min(here, odometer) if odometer else here
    db.update("work_orders", wo["id"], status="done", completed_at=at, done_odometer=odo, actual_cost=0, link_done=company)
    _end_downtime(wo["id"], "work order completed", max(at, wo["started_at"] or 0))
    kind = annualinsp.FAILED if failed and wo["job_type"] == "inspection" else wo["job_type"]
    if not linkup.logged(what, vid, kind, at):                 # it may have come with the vehicle's history already
        db.insert("maintenance", truck_id=wo["truck_id"], trailer_id=wo["trailer_id"], kind=kind, cost=0, odometer=odo or None, user_id=uid, created_at=at,
                  game_age=t["game_age"], link_from=company, notes=f"Work order #{wo['id']}: {wo['kind']}. Done and paid for in {company}."[:500])
    if kind == "service" and what == "truck":
        db.ex("UPDATE trucks SET last_service_odo=MAX(COALESCE(last_service_odo,0), ?) WHERE id=?", (odo, wo["truck_id"]))


def downtime_days(truck_id):
    """Total days a truck has been in downtime (completed + ongoing)."""
    records = db.q("""
        SELECT started_at, ended_at FROM downtime_records
        WHERE truck_id=? AND started_at > 0
    """, (truck_id,))

    total_seconds = 0
    now = time.time()

    for rec in records:
        ended = rec["ended_at"] or now
        total_seconds += ended - rec["started_at"]

    return total_seconds / 86400  # convert to days
