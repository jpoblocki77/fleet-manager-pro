"""In-house repair shop: the company hires mechanics and keeps a stock of parts kits (one kit fixes 1% of wear).
A truck sent to the shop is off the road (status 'maintenance') until a mechanic has finished it. Each mechanic works
on one truck at a time and fixes RATE % of wear an hour. The repair costs only the parts, which is cheaper than the
dealer's rate, but mechanics are paid every week whether the shop is busy or not.

Wear comes from the game, so a finished shop repair leaves a credit on the truck: when the driver next repairs it in
the game, the telemetry takes that much off the bill (see absorb())."""
import math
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
"""
RATE = 5.0                    # % of wear one mechanic fixes an hour
MAX_MECHANICS = 10
MAX_BUY = 5000                # kits in one order
WEAR_COLS = ("wear_engine", "wear_transmission", "wear_cabin", "wear_chassis", "wear_wheels")


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    c.execute("INSERT OR IGNORE INTO parts_stock(id, kits, updated_at) VALUES (1, 0, ?)", (time.time(),))
    if "shop_credit" not in {r[1] for r in c.execute("PRAGMA table_info(trucks)")}:
        c.execute("ALTER TABLE trucks ADD COLUMN shop_credit REAL DEFAULT 0")
    c.commit()


def on():
    return db.setting("shop_on", "1") == "1"


def kit_price():
    return db.setting_f("shop_parts_price", 20)


def wage():
    return db.setting_f("mechanic_wage", 900)


def kits():
    return int(db.val("SELECT kits FROM parts_stock WHERE id=1", (), 0) or 0)


def mechanics():
    return db.q("SELECT * FROM mechanics WHERE fired_at IS NULL ORDER BY id")


def wear_pct(truck):
    return round(sum(truck.get(c) or 0 for c in WEAR_COLS) * 100, 1)


def hours_for(pct):
    return round(pct / RATE, 1)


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
def hire(name, uid):
    from . import reports
    name = (name or "").strip()[:40]
    if not name:
        return False, "Type the mechanic's name."
    if len(mechanics()) >= MAX_MECHANICS:
        return False, f"The shop has room for {MAX_MECHANICS} mechanics."
    db.insert("mechanics", name=name, wage=wage(), hired_at=time.time())
    db.audit(uid, "mechanic hired", name)
    return True, f"{name} is hired at {reports.money_txt(wage())} a week."


def fire(mid, uid):
    m = db.one("SELECT * FROM mechanics WHERE id=? AND fired_at IS NULL", (mid,))
    if not m:
        return False, "That mechanic doesn't work here."
    if db.val("SELECT 1 FROM repair_queue WHERE mechanic_id=? AND status='working'", (mid,)):
        return False, f"{m['name']} is working on a truck. Let them finish first."
    db.update("mechanics", mid, fired_at=time.time())
    db.audit(uid, "mechanic let go", m["name"])
    return True, f"{m['name']} has left the shop."


def buy_parts(qty, uid):
    from . import economy, reports
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        return False, "Type how many kits to buy."
    if not 1 <= qty <= MAX_BUY:
        return False, f"Buy 1 to {MAX_BUY} kits at a time."
    cost = round(qty * kit_price(), 2)
    if economy.balance() < cost:
        return False, f"{qty} kits cost {reports.money_txt(cost)}, more than the company has."
    db.ex("UPDATE parts_stock SET kits=kits+?, updated_at=? WHERE id=1", (qty, time.time()))
    if cost:
        economy.post("shop parts", -cost, f"{qty} parts kits for the repair shop")
    db.audit(uid, "shop parts", f"{qty} kits")
    return True, f"Bought {qty} parts kits for {reports.money_txt(cost)}."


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
    n = math.ceil(pct)
    db.insert("repair_queue", truck_id=truck_id, wear_pct=pct, kits=n, cost=round(n * kit_price(), 2),
              status="queued", prev_status=t["status"], created_by=uid, created_at=now)
    db.update("trucks", truck_id, status="maintenance")
    if t.get("assigned_user_id") and t["assigned_user_id"] != uid:
        db.notify(t["assigned_user_id"], f"🔧 Your {t['brand']} {t['model']} ({t['plate']}) went into the company "
                                         f"shop for {pct:.0f}% wear. It's off the road until it's fixed.", "/shop", "info")
    db.audit(uid, "truck to shop", f"truck #{truck_id}, {pct:.0f}% wear")
    process(now)
    return True, f"{t['brand']} {t['model']} is in the shop: about {hours_for(pct)} hours of work, {n} kits."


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
        if now >= (r["started_at"] or now) + hours_for(r["wear_pct"]) * 3600:
            _finish(r, now)
    busy = {r["mechanic_id"] for r in db.q("SELECT mechanic_id FROM repair_queue WHERE status='working'")}
    free = [m for m in mechanics() if m["id"] not in busy]
    for r in db.q("SELECT * FROM repair_queue WHERE status='queued' ORDER BY created_at"):
        if not free:
            break
        if not _take_kits(r["kits"]):
            if not r["parts_warned"]:
                db.update("repair_queue", r["id"], parts_warned=1)
                _staff_notify(f"🔧 The shop needs {r['kits']} parts kits for truck #{r['truck_id']} and has "
                              f"{kits()}. Buy more on the Repair Shop page.", "warning")
            break                                  # first come, first served: don't let a smaller job jump ahead
        m = free.pop(0)
        db.update("repair_queue", r["id"], status="working", mechanic_id=m["id"], started_at=now)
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


def absorb(truck_id, drop_pct):
    """An in-game repair of drop_pct % wear was seen: take what the shop already fixed off it. Returns the % left to
    bill."""
    credit = db.val("SELECT shop_credit FROM trucks WHERE id=?", (truck_id,), 0) or 0
    if credit <= 0:
        return drop_pct
    used = min(credit, drop_pct)
    db.ex("UPDATE trucks SET shop_credit=? WHERE id=?", (round(credit - used, 2), truck_id))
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
            r["left_h"] = max(0.0, round(((r["started_at"] or now) + hours_for(r["wear_pct"]) * 3600 - now) / 3600, 1))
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
        r["hours"] = hours_for(r["wear_pct"])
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
    return render_template("shop.html", rows=rows, trucks=trucks, mechanics=mechanics(), kits=kits(), on=on(),
                           price=kit_price(), wage=wage(), dealer=dealer, rate=RATE, max_mech=MAX_MECHANICS,
                           repair_price=economy.repair_price)


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("shop.page"))


@bp.route("/shop/hire", methods=["POST"])
@login_required(role="admin")
def hire_view():
    return _back(*hire(request.form.get("name"), user()["id"]))


@bp.route("/shop/mechanics/<int:mid>/fire", methods=["POST"])
@login_required(role="admin")
def fire_view(mid):
    return _back(*fire(mid, user()["id"]))


@bp.route("/shop/parts", methods=["POST"])
@login_required(role="admin")
def parts_view():
    return _back(*buy_parts(request.form.get("qty"), user()["id"]))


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
