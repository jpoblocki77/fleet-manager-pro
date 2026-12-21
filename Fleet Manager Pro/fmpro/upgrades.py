"""Dispatch office upgrades and truck upgrades: things the company buys that pay for themselves over time.

Office (company-wide):
  * Second dispatcher: a set-up fee, then a weekly wage. Load brokers keep up to 5 offers open per game, not 3.
  * Load board subscription: a weekly fee. Brokers look at the lanes of the last 90 days (not 30) and offer every hour.
  * Route-planning software: bought once. 3% less fuel on every company truck.
Truck (one truck at a time):
  * Aero kit: 4% less fuel.  * APU: 6% less fuel.  * Tire program: repairs 10% cheaper.

Fuel savings (these, and eco-driving from training.py) are paid back at each company fill-up as a "fuel savings" credit:
the "fuel" line keeps the pump price, which is what the game charged, and the credit is Fleet Manager Pro's own money
(kept on top of a linked save). Every saving is also recorded by source (upgrade_savings), so the page shows how far
each upgrade has paid for itself.

Ledger categories (kept on top of a linked save): "office upgrade" (set-up and one-off purchases), "office costs" (the
weekly fees), "truck upgrade", "fuel savings".
"""
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, growth, units
from .auth import login_required, user

bp = Blueprint("upgrades", __name__)
log = logging.getLogger("fmpro.finance")

# key: (name, set-up price, weekly price, what it does)
OFFICE = {
    "dispatcher": ("Second dispatcher", 15000.0, 600.0, "Brokers keep up to 5 offers open per game instead of 3."),
    "loadboard": ("Load board subscription", 0.0, 250.0,
                  "Brokers look at the lanes of the last 90 days (not 30) and make an offer every hour."),
    "routing": ("Route-planning software", 8000.0, 0.0, "3% less fuel for every company truck."),
}
# key: (name, price, fuel cut, repair cut)
TRUCK = {
    "aero": ("Aero kit", 3500.0, 0.04, 0.0),
    "apu": ("APU (auxiliary power unit)", 9000.0, 0.06, 0.0),
    "tires": ("Tire program", 2500.0, 0.0, 0.10),
}
ROUTING_CUT = 0.03
TNAME = "brand || ' ' || model || CASE WHEN COALESCE(plate,'')!='' THEN ' (' || plate || ')' ELSE '' END"
SOURCES = {"eco": "Eco-driving", "routing": "Route-planning software", "aero": "Aero kit", "apu": "APU",
           "tires": "Tire program", "defensive": "Defensive driving", "contract": "Fuel contract",
           "reserve": "Insurance discount"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS office_upgrades (
    key TEXT PRIMARY KEY, bought_at REAL NOT NULL, cost REAL NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
    ended_at REAL);
CREATE TABLE IF NOT EXISTS truck_upgrades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, truck_id INTEGER NOT NULL, kind TEXT NOT NULL, cost REAL NOT NULL,
    bought_at REAL NOT NULL, UNIQUE(truck_id, kind));
CREATE TABLE IF NOT EXISTS upgrade_savings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, truck_id INTEGER, user_id INTEGER, amount REAL NOT NULL,
    created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_upgrade_savings ON upgrade_savings(source, truck_id);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("growth_on", "1") != "0"


def office(key):
    return on() and bool(db.val("SELECT active FROM office_upgrades WHERE key=?", (key,), 0))


def max_open(default):
    return 5 if office("dispatcher") else default


def history_days(default):
    return 90 if office("loadboard") else default


def offer_every(default):
    return min(default, 1) if office("loadboard") else default


def truck_has(truck_id, kind):
    return bool(truck_id) and on() and bool(db.val("SELECT 1 FROM truck_upgrades WHERE truck_id=? AND kind=?",
                                                   (truck_id, kind)))


def driver_truck(uid):
    return db.val("SELECT id FROM trucks WHERE assigned_user_id=? AND status='active' ORDER BY id LIMIT 1", (uid,))


def record_saving(source, amount, now=None, truck_id=None, user_id=None):
    amount = round(amount or 0, 2)
    if amount >= 0.01:
        return db.insert("upgrade_savings", source=source, truck_id=truck_id, user_id=user_id, amount=amount,
                         created_at=now or time.time())
    return None


def saved(source, truck_id=None):
    if truck_id:
        return round(db.val("SELECT SUM(amount) FROM upgrade_savings WHERE source=? AND truck_id=?", (source, truck_id),
                            0.0) or 0.0, 2)
    return round(db.val("SELECT SUM(amount) FROM upgrade_savings WHERE source=?", (source,), 0.0) or 0.0, 2)


# ------------------------------------------------------------------------------------------- fuel and repairs
def fuel_cuts(uid, truck_id=None):
    """{source: share} of the fuel this driver's fill-ups save."""
    from . import training
    if not on():
        return {}
    truck_id = truck_id or driver_truck(uid)
    out = {}
    if training.has(uid, "eco"):
        out["eco"] = training.ECO_CUT
    if office("routing"):
        out["routing"] = ROUTING_CUT
    for k in ("aero", "apu"):
        if truck_has(truck_id, k):
            out[k] = TRUCK[k][2]
    return out


def on_fill(uid, kind, litres, price, cost, game, now=None, job_id=None, undo=None):
    """A company fill-up: pay back what the upgrades saved (and the fuel contract's litres, fuelcontracts.py). Returns
    the credit."""
    if kind != "fuel" or cost <= 0:
        return 0.0
    now = now or time.time()
    truck_id = driver_truck(uid)
    cuts = fuel_cuts(uid, truck_id)
    left, total = cost, 0.0
    for source, share in cuts.items():           # each cut applies to what the ones before it left
        s = round(left * share, 2)
        left -= s
        total += s
        i = record_saving(source, s, now, truck_id, uid)
        if undo is not None:
            undo["upgrade_savings"].append(i)
    if total >= 0.01:
        names = ", ".join(SOURCES[s] for s in cuts)
        i = growth.post("fuel savings", total, f"Fuel savings ({names}) {(game or 'ats').upper()}: {units.vol(litres, game)}", now, job_id=job_id)
        if undo is not None:
            undo["ledger"].append(i)
    return round(total, 2)


def repair_factor(truck_id):
    return 1.0 - TRUCK["tires"][3] if truck_has(truck_id, "tires") else 1.0


def repaired(truck_id, cost, now=None):
    """A repair was charged at the tire program's price: record what it saved."""
    f = repair_factor(truck_id)
    if f < 1.0 and cost:
        record_saving("tires", cost / f - cost, now, truck_id)


# ------------------------------------------------------------------------------------------- buying
def buy_office(key, now=None):
    now = now or time.time()
    if key not in OFFICE:
        return False, "Pick an upgrade."
    name, setup, weekly, _d = OFFICE[key]
    if office(key):
        return False, f"The office already has {name}."
    cur = growth.cur()
    if setup and growth.company_cash() < setup:
        return False, f"The company account doesn't have {cur}{setup:,.0f} for {name}."
    db.ex("INSERT INTO office_upgrades(key, bought_at, cost, active) VALUES (?,?,?,1) ON CONFLICT(key) DO UPDATE SET "
          "bought_at=excluded.bought_at, cost=excluded.cost, active=1, ended_at=NULL", (key, now, setup))
    growth.post("office upgrade", -setup, f"{name}: set-up", now)
    if weekly:
        weeks_key = f"office_week_{key}"
        from . import bank
        db.set_setting(weeks_key, str(bank.last_payday(now)))   # the first weekly fee is next Friday's
    return True, f"Bought {name}" + (f" for {cur}{setup:,.0f}" if setup else "") + \
        (f"; {cur}{weekly:,.0f} a week from next Friday" if weekly else "") + "."


def cancel_office(key, now=None):
    now = now or time.time()
    if key not in OFFICE or not office(key):
        return False, "That isn't running."
    process(now)                                                 # the weeks up to now are paid first
    db.ex("UPDATE office_upgrades SET active=0, ended_at=? WHERE key=?", (now, key))
    return True, f"{OFFICE[key][0]} stopped."


def buy_truck(truck_id, kind, now=None):
    now = now or time.time()
    if kind not in TRUCK:
        return False, "Pick an upgrade."
    t = db.one(f"SELECT id, {TNAME} name, quick_job FROM trucks WHERE id=? AND status='active'",  # nosec B608  # fixed text
               (truck_id,))
    if not t:
        return False, "Pick a truck."
    if t["quick_job"]:
        return False, "That's a quick-job truck: it's the game's, not the company's."
    name, cost, _f, _r = TRUCK[kind]
    if truck_has(truck_id, kind):
        return False, f"{t['name']} already has {name}."
    cur = growth.cur()
    if growth.company_cash() < cost:
        return False, f"The company account doesn't have {cur}{cost:,.0f} for {name}."
    db.insert("truck_upgrades", truck_id=truck_id, kind=kind, cost=cost, bought_at=now)
    growth.post("truck upgrade", -cost, f"{name}: {t['name']}", now)
    return True, f"{t['name']} has {name} now ({cur}{cost:,.0f})."


def process(now=None):
    """The weekly fees of the office upgrades that are running, from the payday chain."""
    now = now or time.time()
    total = 0.0
    for key, (name, _s, weekly, _d) in OFFICE.items():
        if not weekly or not office(key):
            continue
        for week in growth.weeks_due(f"office_week_{key}", now):
            when = time.strftime("%b %d", time.localtime(week))
            growth.post("office costs", -weekly, f"{name} (week of {when})", week)
            total += weekly
    return round(total, 2)


def weekly_costs():
    return round(sum(o[2] for k, o in OFFICE.items() if o[2] and office(k)), 2)


# ------------------------------------------------------------------------------------------- page
@bp.route("/upgrades")
@login_required
def page():
    now = time.time()
    rows = {r["key"]: r for r in db.q("SELECT * FROM office_upgrades")}
    off = []
    for k, (name, setup, weekly, what) in OFFICE.items():
        r = rows.get(k)
        paid = db.val("SELECT -SUM(amount) FROM ledger WHERE category='office costs' AND description LIKE ?",
                      (name + " (week%",), 0.0) or 0.0
        off.append({"key": k, "name": name, "setup": setup, "weekly": weekly, "what": what, "on": office(k),
                    "since": r["bought_at"] if r else None, "paid": round((r["cost"] if r else 0) + paid, 2),
                    "saved": saved(k) if k == "routing" else None})
    trucks = db.q(f"SELECT id, {TNAME} name, game FROM trucks WHERE status='active' AND COALESCE(quick_job,0)=0 "  # nosec B608  # fixed text
                  "ORDER BY name")
    have = {(r["truck_id"], r["kind"]) for r in db.q("SELECT truck_id, kind FROM truck_upgrades")}
    fitted = db.q(f"SELECT u.*, {TNAME.replace('brand', 't.brand').replace('model', 't.model').replace('plate', 't.plate')} truck FROM"  # nosec B608  # fixed text
                  " truck_upgrades u LEFT JOIN trucks t ON t.id=u.truck_id "
                  "ORDER BY u.bought_at DESC")
    for f in fitted:
        f["saved"] = saved(f["kind"], f["truck_id"])
        f["label"] = TRUCK.get(f["kind"], (f["kind"],))[0]
    return render_template("upgrades.html", office=off, truck_kinds=TRUCK, trucks=trucks, have=have, fitted=fitted,
                           on=on(), weekly=weekly_costs(), now=now)


@bp.route("/upgrades/office/<key>", methods=["POST"])
@login_required(role="admin")
def office_view(key):
    ok, msg = cancel_office(key) if request.form.get("stop") else buy_office(key)
    if ok:
        db.audit(user()["id"], "office upgrade", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("upgrades.page"))


@bp.route("/upgrades/truck", methods=["POST"])
@login_required(role="admin")
def truck_view():
    try:
        tid = int(request.form.get("truck_id") or 0)
    except ValueError:
        tid = 0
    ok, msg = buy_truck(tid, request.form.get("kind"))
    if ok:
        db.audit(user()["id"], "truck upgrade", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("upgrades.page"))
