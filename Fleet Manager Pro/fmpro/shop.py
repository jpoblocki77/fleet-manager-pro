"""In-house repair shop: the company hires mechanics and keeps a stock of parts kits (one kit fixes 1% of wear).
A truck sent to the shop is off the road (status 'maintenance') until a mechanic has finished it. Each mechanic works
on one truck at a time and fixes RATE % of wear an hour. The repair costs only the parts, which is cheaper than the
dealer's rate, but mechanics are paid every week whether the shop is busy or not.

Wear comes from the game, so a finished shop repair leaves a credit on the truck: when the driver next repairs it in
the game, the telemetry takes that much off the bill (see absorb()).

Trailers go through the same queue (repair_queue.trailer_id instead of truck_id), with the same mechanics and kits.
Their wear comes from trailer_wear.py; absorb_trailer() refunds the game's repair afterwards.

Mechanics are hired from a pool of candidates that changes every week. Each has a level (1-5: how fast they work,
LEVEL_SPEED; their wage follows it) and may have a specialty: they're SPEC_BONUS faster on a truck whose most worn
part is theirs. A waiting truck goes to the fastest free mechanic for it. The company can send a mechanic on a
training course (they're away for a few days) to go up a level.

Automatic reorder (2.2.22): with shop_reorder_at above 0, whenever the stock falls below it (or a waiting truck needs
more kits than there are), the shop buys shop_reorder_qty kits (at least enough for that truck) at the bulk price, if
the company can pay. When it can't, the Owner and Managers are told once a day."""
import math
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("shop", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS mechanics (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, wage REAL NOT NULL, hired_at REAL NOT NULL, fired_at REAL);
CREATE TABLE IF NOT EXISTS parts_stock (
    id INTEGER PRIMARY KEY CHECK (id = 1), kits INTEGER NOT NULL DEFAULT 0, updated_at REAL);
CREATE TABLE IF NOT EXISTS repair_queue (
    id INTEGER PRIMARY KEY, truck_id INTEGER, wear_pct REAL NOT NULL, kits INTEGER NOT NULL,
    cost REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'queued', mechanic_id INTEGER, prev_status TEXT,
    parts_warned INTEGER NOT NULL DEFAULT 0, created_by INTEGER, created_at REAL NOT NULL, started_at REAL,
    done_at REAL, garage_pct REAL NOT NULL DEFAULT 0, speed REAL NOT NULL DEFAULT 1, trailer_id INTEGER,
    credited REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mechanic_pool (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, level INTEGER NOT NULL, specialty TEXT NOT NULL DEFAULT '',
    week TEXT NOT NULL, created_at REAL NOT NULL);
"""
RATE = 5.0                    # % of wear one mechanic fixes an hour
MAX_MECHANICS = 10
MAX_BUY = 5000                # kits in one order
WEAR_COLS = ("wear_engine", "wear_transmission", "wear_cabin", "wear_chassis", "wear_wheels")
LEVEL_SPEED = {1: 0.8, 2: 1.0, 3: 1.2, 4: 1.4, 5: 1.6}         # x RATE; level 2 is the standard mechanic
LEVEL_NAMES = {1: "Apprentice", 2: "Mechanic", 3: "Skilled", 4: "Senior", 5: "Master"}
SPECIALTIES = {"engine": "Engines", "transmission": "Transmissions", "cabin": "Cabins", "chassis": "Chassis",
               "wheels": "Wheels & tyres"}
SPEC_BONUS = 1.25
POOL_SIZE = 10
_FIRST = ("Alex", "Sam", "Jordan", "Casey", "Riley", "Morgan", "Jamie", "Taylor", "Drew", "Robin", "Pat", "Kim",
          "Lee", "Chris", "Dana", "Jesse", "Avery", "Quinn", "Toni", "Mo", "Ray", "Sky", "Frankie", "Cody")
_LAST = ("Walker", "Novak", "Garcia", "Okafor", "Lindqvist", "Brennan", "Kowalski", "Moreau", "Tanaka", "Silva",
         "Fischer", "Murphy", "Rossi", "Haddad", "Jensen", "Duarte", "Kaminski", "Byrne", "Varga", "Hughes")


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    c.execute("INSERT OR IGNORE INTO parts_stock(id, kits, updated_at) VALUES (1, 0, ?)", (time.time(),))
    if "shop_credit" not in {r[1] for r in c.execute("PRAGMA table_info(trucks)")}:
        c.execute("ALTER TABLE trucks ADD COLUMN shop_credit REAL DEFAULT 0")
    tcols = {r[1] for r in c.execute("PRAGMA table_info(trucks)")}
    for col, decl in (("game_wear", "REAL"), ("game_wear_time", "REAL"), ("game_wear_user", "INTEGER")):    # follow()
        if col not in tcols:
            c.execute(f"ALTER TABLE trucks ADD COLUMN {col} {decl}")
    qcols = {r[1] for r in c.execute("PRAGMA table_info(repair_queue)")}
    if "garage_pct" not in qcols:
        c.execute("ALTER TABLE repair_queue ADD COLUMN garage_pct REAL NOT NULL DEFAULT 0")
    if "speed" not in qcols:
        c.execute("ALTER TABLE repair_queue ADD COLUMN speed REAL NOT NULL DEFAULT 1")
    if "trailer_id" not in qcols:
        c.execute("ALTER TABLE repair_queue ADD COLUMN trailer_id INTEGER")
    if "credited" not in qcols:                 # % of a repair refunded before the shop had finished it
        c.execute("ALTER TABLE repair_queue ADD COLUMN credited REAL NOT NULL DEFAULT 0")
    c.commit()
    if any(r[1] == "truck_id" and r[3] for r in c.execute("PRAGMA table_info(repair_queue)")):
        _allow_no_truck(c)
    from . import trailer_wear
    trailer_wear.init()
    mcols = {r[1] for r in c.execute("PRAGMA table_info(mechanics)")}
    for col, decl in (("level", "INTEGER NOT NULL DEFAULT 2"), ("specialty", "TEXT NOT NULL DEFAULT ''"),
                      ("training_until", "REAL"), ("trained", "INTEGER NOT NULL DEFAULT 0")):
        if col not in mcols:
            c.execute(f"ALTER TABLE mechanics ADD COLUMN {col} {decl}")
    c.commit()


def _allow_no_truck(c):
    """An older repair_queue insists on a truck: make it again without that (every row is kept), for trailers."""
    sql = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS repair_queue"):SCHEMA.index("CREATE TABLE IF NOT EXISTS mechanic_pool")]
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DROP TABLE IF EXISTS repair_queue_new")
        c.execute(sql.replace("repair_queue", "repair_queue_new").strip().rstrip(";"))
        cols = ",".join(r[1] for r in c.execute("PRAGMA table_info(repair_queue_new)"))
        c.execute(f"INSERT INTO repair_queue_new({cols}) SELECT {cols} FROM repair_queue")  # nosec B608  # our own column names
        c.execute("DROP TABLE repair_queue")
        c.execute("ALTER TABLE repair_queue_new RENAME TO repair_queue")
        c.commit()
    except Exception:
        c.rollback()
        raise


def on():
    return db.setting("shop_on", "1") == "1"


def kit_price():
    return db.setting_f("shop_parts_price", 20)


BULK_DEFAULTS = ((50, 10), (100, 15), (250, 20))       # (kits in one order, % off)


def bulk_tiers():
    """Bulk-buy discounts, smallest order first: [(kits, pct)] (a tier with 0 kits or 0% is left out)."""
    out = []
    for i, (dq, dp) in enumerate(BULK_DEFAULTS, 1):
        q = int(db.setting_f(f"shop_bulk{i}_qty", dq))
        p = max(0.0, min(75.0, db.setting_f(f"shop_bulk{i}_pct", dp)))
        if q > 0 and p > 0:
            out.append((q, p))
    return sorted(out)


def bulk_pct(qty):
    """The % off an order of qty kits: the best tier it reaches."""
    return max([p for q, p in bulk_tiers() if qty >= q], default=0.0)


def parts_cost(qty):
    """What qty kits cost in one order, after any bulk discount."""
    return round(qty * kit_price() * (1 - bulk_pct(qty) / 100), 2)


def wage():
    return db.setting_f("mechanic_wage", 900)


def level_wage(level):
    """The weekly wage for a mechanic of this level: the Settings wage is a level-2 mechanic's."""
    return round(wage() * LEVEL_SPEED.get(int(level or 2), 1.0), 2)


def train_cost(level):
    """A course from this level to the next."""
    return round(db.setting_f("mechanic_train_cost", 2500) * int(level or 1), 2)


def train_days():
    return max(0.5, min(30.0, db.setting_f("mechanic_train_days", 2)))


def top_part(truck):
    """The truck's or trailer's most worn part (a SPECIALTIES key), or '' with no wear or a trailer's body."""
    if "body_type" in truck:
        parts = {p: truck.get("wear_" + p) or 0 for p in ("chassis", "wheels", "body")}
        top = max(parts, key=parts.get)
        return top if parts[top] > 0 and top in SPECIALTIES else ""
    best = max(WEAR_COLS, key=lambda c: truck.get(c) or 0)
    return best[5:] if (truck.get(best) or 0) > 0 else ""


def speed_for(m, truck=None):
    """How fast a mechanic works (x RATE), on this truck if given."""
    sp = LEVEL_SPEED.get(int(m.get("level") or 2), 1.0)
    if truck is not None and m.get("specialty") and m["specialty"] == top_part(truck):
        sp *= SPEC_BONUS
    return round(sp, 3)


def kits():
    return int(db.val("SELECT kits FROM parts_stock WHERE id=1", (), 0) or 0)


def mechanics():
    return db.q("SELECT * FROM mechanics WHERE fired_at IS NULL ORDER BY id")


def wear_pct(truck):
    return round(sum(truck.get(c) or 0 for c in WEAR_COLS) * 100, 1)


def wear_left(truck):
    """The wear still to fix: the game's, less what the shop has already fixed (the game shows that until it's repaired
    there too)."""
    return round(max(0.0, wear_pct(truck) - (truck.get("shop_credit") or 0)), 1)


def hours_for(pct, garage_pct=0, speed=1.0):
    """Hours of work for pct % wear; a truck based at a terminal with a garage takes garage_pct % less, and a faster
    mechanic (speed x RATE) less again."""
    return round(pct / (RATE * max(0.1, speed or 1.0)) * (1 - max(0.0, min(90.0, garage_pct or 0)) / 100), 1)


def hours_of(r):
    """A repair_queue row's hours of work (at the speed of the mechanic on it; a standard one while it waits)."""
    return hours_for(r["wear_pct"], r.get("garage_pct") or 0, r.get("speed") or 1.0)


def _take_kits(n):
    """Take n kits from stock if there are that many (atomic). True when taken."""
    c = db.conn()
    cur = c.execute("UPDATE parts_stock SET kits=kits-?, updated_at=? WHERE id=1 AND kits>=?", (n, time.time(), n))
    c.commit()
    return cur.rowcount == 1


def _staff_notify(text, kind="info"):
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(r["id"], text, "/shop", kind)


# ------------------------------------------------------------------------------------------------ actions
def pool(now=None):
    """This week's candidates for a job in the shop (made afresh each week)."""
    from . import rivals
    now = now or time.time()
    wk = rivals.week_key(now)
    if db.setting("shop_pool_week", "") != wk:
        db.set_setting("shop_pool_week", wk)
        db.ex("DELETE FROM mechanic_pool")
        taken = {r["name"] for r in mechanics()}
        rng = random.Random()                      # nosec B311 - game candidates, not security
        levels = [1, 2, 3, 4] + rng.choices((1, 2, 3, 4, 5), weights=(25, 30, 25, 15, 5), k=POOL_SIZE - 4)
        specs = list(SPECIALTIES) + rng.choices(list(SPECIALTIES) + [""], k=POOL_SIZE - len(SPECIALTIES))
        rng.shuffle(levels)
        rng.shuffle(specs)                         # every week: each level 1-4 and each specialty at least once
        for level, spec in zip(levels, specs):
            name = f"{rng.choice(_FIRST)} {rng.choice(_LAST)}"
            for _ in range(20):
                if name not in taken:
                    break
                name = f"{rng.choice(_FIRST)} {rng.choice(_LAST)}"
            taken.add(name)
            db.insert("mechanic_pool", name=name, level=level, specialty=spec, week=wk, created_at=now)
    out = db.q("SELECT * FROM mechanic_pool ORDER BY level DESC, id")
    for c in out:
        c["wage"] = level_wage(c["level"])
        c["speed"] = LEVEL_SPEED[c["level"]]
    return out


def hire(cand_id, uid):
    from . import reports
    try:
        cand_id = int(cand_id or 0)
    except (TypeError, ValueError):
        cand_id = 0
    c = db.one("SELECT * FROM mechanic_pool WHERE id=?", (cand_id,)) if cand_id else None
    if not c:
        return False, "Pick a candidate from this week's list."
    if len(mechanics()) >= MAX_MECHANICS:
        return False, f"The shop has room for {MAX_MECHANICS} mechanics."
    w = level_wage(c["level"])
    db.insert("mechanics", name=c["name"], wage=w, level=c["level"], specialty=c["specialty"], hired_at=time.time())
    db.ex("DELETE FROM mechanic_pool WHERE id=?", (c["id"],))
    db.audit(uid, "mechanic hired", f"{c['name']} (level {c['level']})")
    return True, f"{c['name']} ({LEVEL_NAMES[c['level']]}) is hired at {reports.money_txt(w)} a week."


def train(mid, uid, now=None):
    """Send a mechanic on a course: paid now, away for train_days(), then one level up (and paid to match)."""
    from . import economy, reports
    now = now or time.time()
    m = db.one("SELECT * FROM mechanics WHERE id=? AND fired_at IS NULL", (mid,))
    if not m:
        return False, "That mechanic doesn't work here."
    if m["training_until"]:
        return False, f"{m['name']} is already on a course."
    if int(m["level"] or 2) >= 5:
        return False, f"{m['name']} is already a Master mechanic."
    if db.val("SELECT 1 FROM repair_queue WHERE mechanic_id=? AND status='working'", (mid,)):
        return False, f"{m['name']} is working on a repair. Train them when it's done."
    cost = train_cost(m["level"])
    if economy.balance() < cost:
        return False, f"The course costs {reports.money_txt(cost)}, more than the company has."
    if cost:
        economy.post("mechanic training", -cost, f"Training course for {m['name']}")
    db.update("mechanics", mid, training_until=now + train_days() * 86400)
    db.audit(uid, "mechanic training", f"{m['name']} level {m['level']} to {int(m['level']) + 1}")
    return True, (f"{m['name']} is on a {train_days():g}-day course ({reports.money_txt(cost)}). They come back a "
                  f"{LEVEL_NAMES[int(m['level']) + 1]}, {int(LEVEL_SPEED[int(m['level']) + 1] * 100)}% speed.")


def _trained(now):
    """Mechanics back from a course: one level up, and the wage that goes with it."""
    for m in db.q("SELECT * FROM mechanics WHERE fired_at IS NULL AND training_until IS NOT NULL AND training_until<=?",
                  (now,)):
        lv = min(5, int(m["level"] or 2) + 1)
        new_wage = max(m["wage"] or 0, round((m["wage"] or 0) * LEVEL_SPEED[lv] / LEVEL_SPEED[lv - 1], 2))
        db.update("mechanics", m["id"], level=lv, wage=new_wage, training_until=None, trained=(m["trained"] or 0) + 1)
        _staff_notify(f"🎓 {m['name']} finished the course and is now a {LEVEL_NAMES[lv]} mechanic "
                      f"({int(LEVEL_SPEED[lv] * 100)}% speed).", "success")


def fire(mid, uid):
    m = db.one("SELECT * FROM mechanics WHERE id=? AND fired_at IS NULL", (mid,))
    if not m:
        return False, "That mechanic doesn't work here."
    if db.val("SELECT 1 FROM repair_queue WHERE mechanic_id=? AND status='working'", (mid,)):
        return False, f"{m['name']} is working on a repair. Let them finish first."
    db.update("mechanics", mid, fired_at=time.time())
    db.audit(uid, "mechanic let go", m["name"])
    return True, f"{m['name']} has left the shop."


def reorder_at():
    return max(0, int(db.setting_f("shop_reorder_at", 0)))


def reorder_qty():
    return min(MAX_BUY, max(1, int(db.setting_f("shop_reorder_qty", 50))))


def auto_reorder(need=0, now=None):
    """Buy kits by themselves when the stock is low (or a waiting truck needs more). True when it bought."""
    at = reorder_at()
    have = kits()
    if at <= 0 or (have >= at and have >= need):
        return False
    qty = min(MAX_BUY, max(reorder_qty(), need - have))
    ok, msg = buy_parts(qty, None)
    now = now or time.time()
    if ok:
        _staff_notify(f"📦 The shop reordered parts by itself: {msg}", "info")
        return True
    if now - db.setting_f("shop_reorder_warned", 0) > 86400:
        db.set_setting("shop_reorder_warned", str(round(now)))
        _staff_notify(f"📦 The shop is low on parts ({have} kits) and couldn't reorder {qty}: {msg}", "warning")
    return False


def buy_parts(qty, uid):
    from . import economy, reports
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        return False, "Type how many kits to buy."
    if not 1 <= qty <= MAX_BUY:
        return False, f"Buy 1 to {MAX_BUY} kits at a time."
    off = bulk_pct(qty)
    cost = parts_cost(qty)
    if economy.balance() < cost:
        return False, f"{qty} kits cost {reports.money_txt(cost)}, more than the company has."
    db.ex("UPDATE parts_stock SET kits=kits+?, updated_at=? WHERE id=1", (qty, time.time()))
    if cost:
        economy.post("shop parts", -cost, f"{qty} parts kits for the repair shop"
                     + (f" ({off:g}% bulk discount)" if off else ""))
    db.audit(uid, "shop parts", f"{qty} kits" + (f", {off:g}% off" if off else ""))
    saved = round(qty * kit_price() - cost, 2)
    return True, (f"Bought {qty} parts kits for {reports.money_txt(cost)}"
                  + (f": {off:g}% bulk discount, you saved {reports.money_txt(saved)}." if off else "."))


def send(truck_id, uid, now=None):
    """Send a truck to the shop: it's off the road until it's done."""
    now = now or time.time()
    t = db.one("SELECT * FROM trucks WHERE id=?", (truck_id,))
    if not t or t["status"] == "sold":
        return False, "That truck isn't in the fleet."
    if t.get("quick_job"):
        return False, "That's a quick-job truck: the game repairs it."
    if db.val("SELECT 1 FROM repair_queue WHERE truck_id=? AND status IN ('queued','working')", (truck_id,)):
        return False, "That truck is already in the shop."
    from . import crewtrips
    away = crewtrips.out(truck_id)
    if away:
        return False, away
    pct = wear_left(t)
    if pct < 1:
        if wear_pct(t) >= 1:
            return False, "The shop has already fixed that truck's wear. Repair it in the game: that part is refunded when the save is linked."
        return False, "That truck has less than 1% wear; there's nothing to fix."
    from . import terminals
    garage = terminals.garage_for_truck(t) if terminals.on() else None
    gpct = terminals.garage_pct() if garage else 0
    ppct = terminals.garage_parts_pct() if garage else 0
    n = max(1, math.ceil(pct * (1 - ppct / 100)))         # a garage terminal's trucks use fewer parts kits
    db.insert("repair_queue", truck_id=truck_id, wear_pct=pct, kits=n, cost=round(n * kit_price(), 2),
              status="queued", prev_status=t["status"], created_by=uid, created_at=now, garage_pct=gpct)
    db.update("trucks", truck_id, status="maintenance")
    if t.get("assigned_user_id") and t["assigned_user_id"] != uid:
        db.notify(t["assigned_user_id"], f"🔧 Your {t['brand']} {t['model']} ({t['plate']}) went into the company "
                                         f"shop for {pct:.0f}% wear. It's off the road until it's fixed.", "/shop", "info")
    db.audit(uid, "truck to shop", f"truck #{truck_id}, {pct:.0f}% wear")
    process(now)
    extra = (f" ({gpct:.0f}% quicker, {ppct:.0f}% fewer kits at the {garage['name']} garage)" if garage and (gpct or ppct)
             else "")
    return True, f"{t['brand']} {t['model']} is in the shop: about {hours_for(pct, gpct)} hours of work{extra}, {n} kits."


def send_trailer(trailer_id, uid, now=None):
    """Send one of the company's trailers to the shop: off the road until it's done."""
    from . import trailer_wear
    now = now or time.time()
    t = db.one("SELECT * FROM trailers WHERE id=?", (trailer_id,))
    if not t or t["status"] in ("sold", "returned"):
        return False, "That trailer isn't in the fleet."
    if t.get("market_price") is not None:
        return False, "That trailer is for sale. Take it off the Trailer Market first."
    if db.val("SELECT 1 FROM repair_queue WHERE trailer_id=? AND status IN ('queued','working')", (trailer_id,)):
        return False, "That trailer is already in the shop."
    pct = trailer_wear.pct(t)
    if pct < 1:
        if t["wear_user"] is None:
            return False, "That trailer's wear isn't known yet: hook it up in the game for a moment first."
        return False, "That trailer has less than 1% wear left to fix."
    n = max(1, math.ceil(pct))
    db.insert("repair_queue", trailer_id=trailer_id, wear_pct=pct, kits=n, cost=round(n * kit_price(), 2),
              status="queued", prev_status=t["status"], created_by=uid, created_at=now)
    db.update("trailers", trailer_id, status="maintenance")
    if t["wear_user"] and t["wear_user"] != uid:
        db.notify(t["wear_user"], f"🔧 The {trailer_wear.label(t)} trailer went into the company shop for {pct:.0f}% wear. "
                                  f"It's off the road until it's fixed.", "/shop", "info")
    db.audit(uid, "trailer to shop", f"trailer #{trailer_id}, {pct:.0f}% wear")
    process(now)
    return True, f"The {trailer_wear.label(t)} trailer is in the shop: about {hours_for(pct)} hours of work, {n} kits."


def _in_queue(r):
    """(the truck's or trailer's row, what to call it) for a repair_queue row."""
    from . import trailer_wear
    if r["trailer_id"]:
        t = db.one("SELECT * FROM trailers WHERE id=?", (r["trailer_id"],)) or {}
        return t, trailer_wear.label(t) + " trailer"
    t = db.one("SELECT * FROM trucks WHERE id=?", (r["truck_id"],)) or {}
    return t, f"{t.get('brand', '')} {t.get('model', '')} ({t.get('plate', '')})".strip()


def cancel(qid, uid):
    r = db.one("SELECT * FROM repair_queue WHERE id=? AND status='queued'", (qid,))
    if not r:
        return False, "Only a truck or trailer still waiting in the queue can be taken out."
    db.update("repair_queue", qid, status="cancelled", done_at=time.time())
    if r["trailer_id"]:
        db.ex("UPDATE trailers SET status='active' WHERE id=? AND status='maintenance'", (r["trailer_id"],))
        db.audit(uid, "trailer out of shop", f"trailer #{r['trailer_id']}")
        return True, "The trailer is back on the road, unrepaired."
    db.update("trucks", r["truck_id"], status=r["prev_status"] if r["prev_status"] in ("active",) else "active")
    db.audit(uid, "truck out of shop", f"truck #{r['truck_id']}")
    return True, "The truck is back on the road, unrepaired."


def _finish_trailer(r, now):
    t, label = _in_queue(r)
    db.update("repair_queue", r["id"], status="done", done_at=now)
    db.ex("UPDATE trailers SET status=CASE status WHEN 'maintenance' THEN 'active' ELSE status END, "
          "shop_credit=COALESCE(shop_credit,0)+? WHERE id=?", (fixed := max(0.0, round(r["wear_pct"] - r["credited"], 2)), r["trailer_id"]))
    db.insert("maintenance", trailer_id=r["trailer_id"], kind="repair", cost=0,
              notes=f"In-house shop: {r['wear_pct']:.1f}% trailer wear, {r['kits']} parts kits "
                    f"({db.setting('currency', '$')}{r['cost']:,.2f}, paid when bought)",
              user_id=r["created_by"], auto=1, created_at=now, link_fix=fixed)
    if t.get("wear_user"):
        db.notify(t["wear_user"], f"✅ The {label} is out of the shop and back on the road."
                  + ("" if r["credited"] >= r["wear_pct"] else " Repair it in the game too: that repair is refunded."),
                  "/fleet", "success")
    _staff_notify(f"✅ The shop finished the {label}.", "success")


def _finish(r, now):
    if r["trailer_id"]:
        return _finish_trailer(r, now)
    t = db.one("SELECT * FROM trucks WHERE id=?", (r["truck_id"],)) or {}
    db.update("repair_queue", r["id"], status="done", done_at=now)
    db.ex("UPDATE trucks SET status='active', wear_engine=0, wear_transmission=0, wear_cabin=0, wear_chassis=0, "
          "wear_wheels=0, crew_wear=0, shop_credit=COALESCE(shop_credit,0)+? WHERE id=? AND status='maintenance'",
          (fixed := max(0.0, round(r["wear_pct"] - r["credited"] - (t.get("crew_wear") or 0), 2)), r["truck_id"]))      # the game never charges for wear a crew driver made
    db.insert("maintenance", truck_id=r["truck_id"], kind="repair", cost=0, odometer=t.get("odometer"),
              notes=f"In-house shop: {r['wear_pct']:.1f}% wear, {r['kits']} parts kits "
                    f"({db.setting('currency', '$')}{r['cost']:,.2f}, paid when bought)",
              user_id=r["created_by"], auto=1, created_at=now, link_fix=fixed)
    label = f"{t.get('brand', '')} {t.get('model', '')} ({t.get('plate', '')})".strip()
    if t.get("assigned_user_id"):
        db.notify(t["assigned_user_id"], f"✅ Your {label} is out of the shop and back on the road. Repair it in the "
                                         f"game too: that repair is refunded.", "/fleet", "success")
    _staff_notify(f"✅ The shop finished the {label}.", "success")


def process(now=None):
    """From the background loop (and after each change): finish trucks whose time is up, start waiting ones while
    there are free mechanics and parts, and pay mechanics once a week."""
    if not on():
        return
    now = now or time.time()
    db.ex("UPDATE repair_queue SET status='cancelled', done_at=? WHERE status IN ('queued','working') AND trailer_id IS NOT NULL "
          "AND trailer_id NOT IN (SELECT id FROM trailers WHERE status NOT IN ('sold','returned'))", (now,))   # sold meanwhile
    for r in db.q("SELECT * FROM repair_queue WHERE status='working'"):
        if now >= (r["started_at"] or now) + hours_of(r) * 3600:
            _finish(r, now)
    _trained(now)
    busy = {r["mechanic_id"] for r in db.q("SELECT mechanic_id FROM repair_queue WHERE status='working'")}
    free = [m for m in mechanics() if m["id"] not in busy and not m["training_until"]]
    for r in db.q("SELECT * FROM repair_queue WHERE status='queued' ORDER BY created_at"):
        if not free:
            break
        if not _take_kits(r["kits"]) and not (auto_reorder(r["kits"], now) and _take_kits(r["kits"])):
            if not r["parts_warned"]:
                db.update("repair_queue", r["id"], parts_warned=1)
                what = f"the {_in_queue(r)[1]}" if r["trailer_id"] else f"truck #{r['truck_id']}"
                _staff_notify(f"🔧 The shop needs {r['kits']} parts kits for {what} and has "
                              f"{kits()}. Buy more on the Repair Shop page.", "warning")
            break                                  # first come, first served: don't let a smaller job jump ahead
        truck = _in_queue(r)[0]
        m = max(free, key=lambda x: (speed_for(x, truck), -x["id"]))      # the fastest free mechanic for this one
        free.remove(m)
        db.update("repair_queue", r["id"], status="working", mechanic_id=m["id"], started_at=now,
                  speed=speed_for(m, truck))
    auto_reorder(now=now)
    _pay(now)


def _pay(now):
    from . import economy, rivals
    wk = rivals.week_key(now)
    if db.setting("shop_wages_week", "") == wk:
        return
    db.set_setting("shop_wages_week", wk)
    total = round(sum(m["wage"] or 0 for m in mechanics()), 2)
    if total:
        economy.post("mechanic wages", -total, f"Repair shop wages, week {wk}")


def wages_due(a, b):
    """[(when, amount)] of the mechanics' wages in [a, b): each Monday, and now when this week's aren't paid yet."""
    import datetime as dt
    from . import rivals
    total = round(sum(m["wage"] or 0 for m in mechanics()), 2) if on() else 0
    if not total:
        return []
    out = [] if db.setting("shop_wages_week", "") == rivals.week_key(a) else [(a, total)]
    day = dt.date.fromtimestamp(a)
    day += dt.timedelta(days=7 - day.weekday())
    while (t := dt.datetime.combine(day, dt.time()).timestamp()) < b:
        out.append((t, total))
        day += dt.timedelta(days=7)
    return out


CREDIT_CAT = "shop repair credit"


def absorb(truck_id, drop_pct, user_id=None):
    """An in-game repair of drop_pct % wear was seen: take what the shop already fixed off it. Returns the % left to
    bill.

    The game still charged its own price for that part, out of the bank of the save it was played in. When that save
    is linked (the company's profile, or the driver's own), the part the shop had already done is booked back at the
    dealer rate as a "shop repair credit": it's kept on top of the save (savemoney.KEPT), so it goes into the
    Fleet Manager Pro Fees Received slot."""
    t = db.one("SELECT * FROM trucks WHERE id=?", (truck_id,))
    if not t:
        return drop_pct
    return _absorb("truck", t, drop_pct, user_id, db.setting_f("repair_cost_per_pct", 40),
                   f"{t['brand']} {t['model']} ({t['plate']})")


def absorb_trailer(trailer_id, drop_pct, user_id=None):
    """absorb() for a trailer."""
    from . import trailer_wear
    t = db.one("SELECT * FROM trailers WHERE id=?", (trailer_id,))
    if not t:
        return drop_pct
    return _absorb("trailer", t, drop_pct, user_id, trailer_wear.rate(), "trailer " + trailer_wear.label(t))


def _absorb(kind, t, drop, user_id, rate, what):
    """The shop's finished work on it is used up first. A repair the shop is still working on counts too: its parts are
    already used, so the game's charge for the same wear is refunded now. One only waiting shrinks to what the game left
    unfixed, or is taken out when that's nothing."""
    table, col = ("trailers", "trailer_id") if kind == "trailer" else ("trucks", "truck_id")
    used = min(max(0.0, t["shop_credit"] or 0), drop)
    if used > 0:
        db.ex(f"UPDATE {table} SET shop_credit=? WHERE id=?", (round(t["shop_credit"] - used, 2), t["id"]))  # nosec B608  # one of two fixed names
    r = db.one(f"SELECT * FROM repair_queue WHERE {col}=? AND status IN ('queued','working')", (t["id"],))  # nosec B608  # one of two fixed names
    if r and r["status"] == "working":
        more = min(max(0.0, r["wear_pct"] - r["credited"]), drop - used)
        db.update("repair_queue", r["id"], credited=round(r["credited"] + more, 2))
        used += more
    elif r and drop > used:
        left = round(r["wear_pct"] - (drop - used), 1)
        if left < 1:
            cancel(r["id"], user_id)
        else:
            n = max(1, math.ceil(r["kits"] * left / r["wear_pct"]))
            db.update("repair_queue", r["id"], wear_pct=left, kits=n, cost=round(n * kit_price(), 2))
    _refund(user_id, used, rate, what)
    return round(drop - used, 4)


CONFIRM, STALE = 5, 60         # seconds: see follow()


def follow(st, truck_id, uid, clock, total, now):
    """Each frame of a company truck: keep its shop credit true to the game. st: a dict the driver's tracker keeps.
    total: the wear the game shows (% summed), clock: the game's own time.

    What the game last showed is kept on the truck, so a repair made while Fleet Manager Pro was closed is still
    refunded (it must last CONFIRM seconds: the game shows zeros for a moment while a save loads; an older save, whose
    clock is behind, isn't a repair). Credit for more wear than the game has shown for STALE seconds is dropped: that
    wear is gone, and it would hide new wear."""
    if st.get("truck") != truck_id:
        st.clear()
        st["truck"] = truck_id
    if clock <= 0 or (now - st.get("wrote", 0) < 5 and "low" not in st):
        return
    t = db.one("SELECT * FROM trucks WHERE id=?", (truck_id,))
    if not t:
        return
    if not st.get("base"):
        drop = round((t["game_wear"] or 0) - total, 2)
        if drop > 1 and t["game_wear_user"] == uid and (t["game_wear_time"] or 0) <= clock:
            if now - st.setdefault("low", now) < CONFIRM:
                return
            left = absorb(truck_id, drop, uid)
            if left < drop:
                db.insert("maintenance", truck_id=truck_id, kind="repair", cost=0, odometer=t["odometer"], user_id=uid,
                          notes=f"In-game repair made while Fleet Manager Pro was closed. The company shop had already "
                                f"fixed {drop - left:.1f}% of it.", auto=1, created_at=now)
        st["base"] = True
        st.pop("low", None)
    st["wrote"] = now
    db.update("trucks", truck_id, game_wear=round(total, 2), game_wear_time=clock, game_wear_user=uid)
    credit = db.val("SELECT shop_credit FROM trucks WHERE id=?", (truck_id,), 0) or 0
    if credit <= total + 0.1:
        st.pop("over", None)
    elif now - st.setdefault("over", now) >= STALE:
        db.update("trucks", truck_id, shop_credit=round(total, 2))
        st.pop("over", None)


def _refund(user_id, used, rate, what):
    """Book back what the game charged for used % of wear the shop had already fixed, to whoever's save paid it."""
    if not user_id or used <= 0:
        return
    try:
        from . import economy, savemoney
        payer = savemoney.repair_payer(user_id)
        amount = round(used * rate, 2)
        if payer and amount > 0:
            economy.post(CREDIT_CAT, amount, f"Game repair the company shop had done: {used:.1f}% wear on {what}",
                         account=payer[0], user_id=payer[1])
    except Exception:                              # the repair itself is already handled; never break telemetry
        import logging
        logging.getLogger("fmpro.shop").exception("shop repair credit")


def tile():
    """Dashboard tile: the shop's queue, or None when the shop is off or empty."""
    if not on():
        return None
    rows = db.q("""SELECT q.*, COALESCE(t.brand, tr.brand, '') brand, COALESCE(t.model, tr.name) model,
                   COALESCE(t.plate, tr.plate, '') plate FROM repair_queue q LEFT JOIN trucks t ON t.id=q.truck_id LEFT JOIN trailers tr ON tr.id=q.trailer_id
                   WHERE q.status IN ('queued','working') AND COALESCE(t.id, tr.id) IS NOT NULL ORDER BY q.status DESC, q.created_at""")
    if not rows and not mechanics():
        return None
    now = time.time()
    for r in rows:
        if r["status"] == "working":
            r["left_h"] = max(0.0, round(((r["started_at"] or now) + hours_of(r) * 3600 - now) / 3600, 1))
    return {"rows": rows, "mechanics": len(mechanics()), "kits": kits()}


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/shop")
@login_required
def page():
    process()
    rows = db.q("""SELECT q.*, COALESCE(t.brand, tr.brand, '') brand, COALESCE(t.model, tr.name) model,
                   COALESCE(t.plate, tr.plate, '') plate, m.name mechanic FROM repair_queue q
                   LEFT JOIN trucks t ON t.id=q.truck_id LEFT JOIN trailers tr ON tr.id=q.trailer_id LEFT JOIN mechanics m ON m.id=q.mechanic_id
                   WHERE COALESCE(t.id, tr.id) IS NOT NULL
                   ORDER BY CASE q.status WHEN 'working' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, q.created_at DESC
                   LIMIT 40""")
    now = time.time()
    for r in rows:
        r["hours"] = hours_of(r)
        if r["status"] == "working":
            r["left_h"] = max(0.0, round(((r["started_at"] or now) + r["hours"] * 3600 - now) / 3600, 1))
    in_shop = {r["truck_id"] for r in rows if r["status"] in ("queued", "working")}
    trucks = []
    for t in db.q("SELECT * FROM trucks WHERE status='active' AND COALESCE(quick_job,0)=0 ORDER BY brand, model"):
        if t["id"] not in in_shop:
            t["pct"] = wear_left(t)
            t["fixed"] = t["pct"] < 1 <= wear_pct(t)
            trucks.append(t)
    from . import economy, trailer_wear
    trailers = db.q("SELECT * FROM trailers WHERE status='active' AND market_price IS NULL ORDER BY name, id")
    for t in trailers:
        t["pct"], t["seen"] = trailer_wear.pct(t), t["wear_user"] is not None
        t["label"], t["dealer"] = trailer_wear.label(t), round(t["pct"] * trailer_wear.rate(), 2)
    dealer = db.setting_f("repair_cost_per_pct", 40)
    mechs = mechanics()
    working = {r["mechanic_id"] for r in rows if r["status"] == "working"}
    for m in mechs:
        m["speed"] = speed_for(m)
        m["busy"] = m["id"] in working
        m["next_cost"] = train_cost(m["level"]) if int(m["level"] or 2) < 5 else None
    return render_template("shop.html", rows=rows, trucks=trucks, trailers=trailers, mechanics=mechs, kits=kits(), on=on(),
                           price=kit_price(), wage=wage(), dealer=dealer, rate=RATE, max_mech=MAX_MECHANICS,
                           repair_price=economy.repair_price, pool=pool(now), bulk=bulk_tiers(), level_names=LEVEL_NAMES,
                           specialties=SPECIALTIES, spec_bonus=SPEC_BONUS, train_days=train_days(),
                           reorder_at=reorder_at(), reorder_qty=reorder_qty())


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("shop.page"))


@bp.route("/shop/hire", methods=["POST"])
@login_required(role="admin")
def hire_view():
    return _back(*hire(request.form.get("cand"), user()["id"]))


@bp.route("/shop/mechanics/<int:mid>/train", methods=["POST"])
@login_required(role="admin")
def train_view(mid):
    return _back(*train(mid, user()["id"]))


@bp.route("/shop/mechanics/<int:mid>/fire", methods=["POST"])
@login_required(role="admin")
def fire_view(mid):
    return _back(*fire(mid, user()["id"]))


@bp.route("/shop/parts", methods=["POST"])
@login_required(role="admin")
def parts_view():
    return _back(*buy_parts(request.form.get("qty"), user()["id"]))


@bp.route("/shop/reorder", methods=["POST"])
@login_required(role="admin")
def reorder_view():
    try:
        at = max(0, min(MAX_BUY, int(request.form.get("at") or 0)))
        qty = max(1, min(MAX_BUY, int(request.form.get("qty") or 50)))
    except ValueError:
        return _back(False, "Type whole numbers of kits.")
    db.set_setting("shop_reorder_at", str(at))
    db.set_setting("shop_reorder_qty", str(qty))
    db.audit(user()["id"], "shop reorder", f"below {at}, buy {qty}")
    process()
    return _back(True, f"The shop buys {qty} kits by itself whenever it has fewer than {at}." if at
                 else "Automatic parts reorder is off.")


@bp.route("/shop/send", methods=["POST"])
@login_required(role="admin")
def send_view():
    if "trailer_id" in request.form:
        tid = request.form.get("trailer_id", "")
        return _back(*send_trailer(int(tid), user()["id"])) if tid.isdecimal() and int(tid) else _back(False, "Pick a trailer.")
    try:
        tid = int(request.form.get("truck_id") or 0)
    except ValueError:
        tid = 0
    if not tid:
        return _back(False, "Pick a truck.")
    return _back(*send(tid, user()["id"]))


@bp.route("/shop/<int:qid>/cancel", methods=["POST"])
@login_required(role="admin")
def cancel_view(qid):
    if not db.val("SELECT 1 FROM repair_queue WHERE id=?", (qid,)):
        abort(404)
    return _back(*cancel(qid, user()["id"]))
