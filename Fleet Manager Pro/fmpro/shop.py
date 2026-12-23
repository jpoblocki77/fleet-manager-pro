"""In-house repair shop: the company hires mechanics and keeps a stock of parts kits (one kit fixes 1% of wear).
A truck sent to the shop is off the road (status 'maintenance') until a mechanic has finished it. Each mechanic works
on one truck at a time and fixes RATE % of wear an hour. The repair costs only the parts, which is cheaper than the
dealer's rate, but mechanics are paid every week whether the shop is busy or not.

Wear comes from the game, so a finished shop repair leaves a credit on the truck: when the driver next repairs it in
the game, the telemetry takes that much off the bill (see absorb()).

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
    id INTEGER PRIMARY KEY, truck_id INTEGER NOT NULL, wear_pct REAL NOT NULL, kits INTEGER NOT NULL,
    cost REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'queued', mechanic_id INTEGER, prev_status TEXT,
    parts_warned INTEGER NOT NULL DEFAULT 0, created_by INTEGER, created_at REAL NOT NULL, started_at REAL,
    done_at REAL);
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
    qcols = {r[1] for r in c.execute("PRAGMA table_info(repair_queue)")}
    if "garage_pct" not in qcols:
        c.execute("ALTER TABLE repair_queue ADD COLUMN garage_pct REAL NOT NULL DEFAULT 0")
    if "speed" not in qcols:
        c.execute("ALTER TABLE repair_queue ADD COLUMN speed REAL NOT NULL DEFAULT 1")
    mcols = {r[1] for r in c.execute("PRAGMA table_info(mechanics)")}
    for col, decl in (("level", "INTEGER NOT NULL DEFAULT 2"), ("specialty", "TEXT NOT NULL DEFAULT ''"),
                      ("training_until", "REAL"), ("trained", "INTEGER NOT NULL DEFAULT 0")):
        if col not in mcols:
            c.execute(f"ALTER TABLE mechanics ADD COLUMN {col} {decl}")
    c.commit()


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
    """The truck's most worn part (a SPECIALTIES key), or '' with no wear."""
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
        return False, f"{m['name']} is working on a truck. Train them when it's done."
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
        return False, f"{m['name']} is working on a truck. Let them finish first."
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
    pct = wear_pct(t)
    if pct < 1:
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


def cancel(qid, uid):
    r = db.one("SELECT * FROM repair_queue WHERE id=? AND status='queued'", (qid,))
    if not r:
        return False, "Only a truck still waiting in the queue can be taken out."
    db.update("repair_queue", qid, status="cancelled", done_at=time.time())
    db.update("trucks", r["truck_id"], status=r["prev_status"] if r["prev_status"] in ("active",) else "active")
    db.audit(uid, "truck out of shop", f"truck #{r['truck_id']}")
    return True, "The truck is back on the road, unrepaired."


def _finish(r, now):
    t = db.one("SELECT * FROM trucks WHERE id=?", (r["truck_id"],)) or {}
    db.update("repair_queue", r["id"], status="done", done_at=now)
    db.ex("UPDATE trucks SET status='active', wear_engine=0, wear_transmission=0, wear_cabin=0, wear_chassis=0, "
          "wear_wheels=0, shop_credit=COALESCE(shop_credit,0)+? WHERE id=? AND status='maintenance'",
          (r["wear_pct"], r["truck_id"]))
    db.insert("maintenance", truck_id=r["truck_id"], kind="repair", cost=0, odometer=t.get("odometer"),
              notes=f"In-house shop: {r['wear_pct']:.1f}% wear, {r['kits']} parts kits "
                    f"({db.setting('currency', '$')}{r['cost']:,.2f}, paid when bought)",
              user_id=r["created_by"], auto=1, created_at=now)
    label = f"{t.get('brand', '')} {t.get('model', '')} ({t.get('plate', '')})".strip()
    if t.get("assigned_user_id"):
        db.notify(t["assigned_user_id"], f"✅ Your {label} is out of the shop and back on the road. Repair it in the "
                                         f"game too: that repair is free.", "/fleet", "success")
    _staff_notify(f"✅ The shop finished the {label}.", "success")


def process(now=None):
    """From the background loop (and after each change): finish trucks whose time is up, start waiting ones while
    there are free mechanics and parts, and pay mechanics once a week."""
    if not on():
        return
    now = now or time.time()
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
                _staff_notify(f"🔧 The shop needs {r['kits']} parts kits for truck #{r['truck_id']} and has "
                              f"{kits()}. Buy more on the Repair Shop page.", "warning")
            break                                  # first come, first served: don't let a smaller job jump ahead
        truck = db.one("SELECT * FROM trucks WHERE id=?", (r["truck_id"],)) or {}
        m = max(free, key=lambda x: (speed_for(x, truck), -x["id"]))      # the fastest free mechanic for this truck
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


CREDIT_CAT = "shop repair credit"


def absorb(truck_id, drop_pct, user_id=None):
    """An in-game repair of drop_pct % wear was seen: take what the shop already fixed off it. Returns the % left to
    bill.

    The game still charged its own price for that part, out of the bank of the save it was played in. When that save
    is linked (the company's profile, or the driver's own), the part the shop had already done is booked back at the
    dealer rate as a "shop repair credit": it's kept on top of the save (savemoney.KEPT), so it goes into the
    Fleet Manager Pro Fees Received slot."""
    credit = db.val("SELECT shop_credit FROM trucks WHERE id=?", (truck_id,), 0) or 0
    if credit <= 0:
        return drop_pct
    used = min(credit, drop_pct)
    db.ex("UPDATE trucks SET shop_credit=? WHERE id=?", (round(credit - used, 2), truck_id))
    if user_id and used > 0:
        try:
            from . import economy, savemoney
            payer = savemoney.repair_payer(user_id)
            amount = round(used * db.setting_f("repair_cost_per_pct", 40), 2)
            if payer and amount > 0:
                t = db.one("SELECT brand, model, plate FROM trucks WHERE id=?", (truck_id,)) or {}
                economy.post(CREDIT_CAT, amount, f"Game repair the company shop had done: {used:.1f}% wear on "
                                                 f"{t.get('brand', '')} {t.get('model', '')} ({t.get('plate', '')})",
                             account=payer[0], user_id=payer[1])
        except Exception:                          # the repair itself is already handled; never break telemetry
            import logging
            logging.getLogger("fmpro.shop").exception("shop repair credit")
    return round(drop_pct - used, 4)


def tile():
    """Dashboard tile: the shop's queue, or None when the shop is off or empty."""
    if not on():
        return None
    rows = db.q("""SELECT q.*, t.brand, t.model, t.plate FROM repair_queue q JOIN trucks t ON t.id=q.truck_id
                   WHERE q.status IN ('queued','working') ORDER BY q.status DESC, q.created_at""")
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
    rows = db.q("""SELECT q.*, t.brand, t.model, t.plate, m.name mechanic FROM repair_queue q
                   JOIN trucks t ON t.id=q.truck_id LEFT JOIN mechanics m ON m.id=q.mechanic_id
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
            t["pct"] = wear_pct(t)
            trucks.append(t)
    from . import economy
    dealer = db.setting_f("repair_cost_per_pct", 40)
    mechs = mechanics()
    working = {r["mechanic_id"] for r in rows if r["status"] == "working"}
    for m in mechs:
        m["speed"] = speed_for(m)
        m["busy"] = m["id"] in working
        m["next_cost"] = train_cost(m["level"]) if int(m["level"] or 2) < 5 else None
    return render_template("shop.html", rows=rows, trucks=trucks, mechanics=mechs, kits=kits(), on=on(),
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
