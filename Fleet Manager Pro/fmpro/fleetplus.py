"""Profit and loss per truck, service reminders and the weekly Discord recap.

Profit and loss per truck: what each truck earned (freight revenue on its loads) against everything it cost - fuel
on its loads and while driving empty, tolls, fines, ferries and trains, driver pay, repairs and services, and its
lease payments - with the cost and profit per mile, and how much of its price it has paid back.

Service reminders: each truck has a service interval (Fleet > Edit truck). From the kilometres it has done in the last
30 days we work out when the next service is due. The Dashboard lists trucks due now or soon, with a one-click
"Log service", and the Owner, Managers and the truck's driver get one notification when a truck becomes due soon and
another when it is due (checked after every delivery).

Truck value: what a dealer pays for a truck today. It starts from the higher of what you paid and the game dealer's
new price, loses 15% when it leaves the dealer, half its value every 800,000 km and 10% a year, never falls below 15%,
and the dealer takes the cost of repairing its wear off the offer. Selling a truck fills in that offer.

Keep or replace: per owned truck, the signs that it is time to trade it in - over 1,000,000 km, worth under 30% of its
price, repairs per km over 1.5x the fleet's, or losing money on its loads over the last 90 days. Two signs or more:
replace; one: watch.

Weekly Discord recap: when switched on (Settings > Discord), the week in review (Reports) is posted to Discord once a
week on the chosen day, from 9:00 local time, with any records the week broke.
"""
import datetime as dt
import logging
import re
import threading
import time

from . import db

log = logging.getLogger(__name__)
DAY = 86400
KM = "COALESCE(NULLIF(j.driven_km, 0), j.planned_km, 0)"
WHEN = "COALESCE(j.finished_at, j.started_at)"
LEASE_RX = re.compile(r"^Lease #(\d+)\b")
SOON_SHARE = 0.10                 # within the last 10% of the interval ...
SOON_DAYS = 7                     # ... or, at the recent pace, within a week
WEAR_SOON = 0.10                  # a part this worn: repair soon (a roadside inspection already writes it up) ...
WEAR_DUE = 0.25                   # ... this worn: repair now (an inspection puts the truck out of service)
WEAR_PARTS = (("wear_engine", "engine"), ("wear_transmission", "transmission"), ("wear_cabin", "cabin"),
              ("wear_chassis", "chassis"), ("wear_wheels", "wheels"))
RECAP_HOUR = 9


# ------------------------------------------------------------------------------------------- profit and loss
def _fuel_price():
    from .analysis import _fuel_price as fp
    return fp() or 0.0


def _lease_costs(since=0):
    """Lease payments (down payment, weekly, buyout, fees) per truck id."""
    owner = {r["id"]: r["truck_id"] for r in db.q("SELECT id, truck_id FROM leases")}
    out = {}
    for r in db.q("""SELECT description, amount FROM ledger WHERE account='company' AND category LIKE 'lease%'
                     AND created_at >= ?""", (since,)):
        m = LEASE_RX.match(r["description"] or "")
        tid = owner.get(int(m.group(1))) if m else None
        if tid:
            out[tid] = out.get(tid, 0.0) + -(r["amount"] or 0)
    return out


def fleet_pnl(since=0, truck_id=None):
    """Profit and loss per truck since a time: [{id, brand, model, plate, status, purchase_price, loads, km, revenue,
    costs: [(label, amount)], cost, profit, per_km: {revenue, cost, profit}, payback}], most profitable first."""
    where, args = ("AND t.id=?", (truck_id,)) if truck_id else ("", ())
    trucks = db.q(f"SELECT t.id, t.brand, t.model, t.plate, t.status, t.purchase_price FROM trucks t WHERE 1=1 {where}",  # nosec B608
                  args)
    jobs = {r["t"]: r for r in db.q(f"""
        SELECT j.truck_id t, COUNT(*) n, SUM({KM}) km, SUM(COALESCE(NULLIF(j.revenue, 0), j.income, 0)) revenue,
               SUM(j.fuel_cost) fuel, SUM(j.tolls) tolls, SUM(j.fines - COALESCE(j.driver_fines, 0)) fines,
               SUM(j.ferry + j.train) ferry, SUM(j.driver_pay) pay
        FROM jobs j WHERE j.status='delivered' AND j.truck_id IS NOT NULL AND {WHEN} >= ? GROUP BY j.truck_id""",  # nosec B608
        (since,))}
    upkeep = {r["t"]: r["c"] or 0 for r in db.q(
        "SELECT truck_id t, SUM(cost) c FROM maintenance WHERE truck_id IS NOT NULL AND created_at >= ? GROUP BY truck_id",
        (since,))}
    day0 = time.strftime("%Y-%m-%d", time.localtime(since)) if since else "0000-00-00"
    empty = {r["t"]: r for r in db.q("""SELECT truck_id t, SUM(km) km, SUM(litres) l FROM empty_driving WHERE day >= ?
                                         GROUP BY truck_id""", (day0,))}
    lease = _lease_costs(since)
    from . import crewreport
    crew = crewreport.by_truck(since, time.time() + 1)        # the crew's loads aren't in the logbook
    price = _fuel_price()
    out = []
    for t in trucks:
        j = jobs.get(t["id"]) or {}
        e, c = empty.get(t["id"]) or {}, crew.get(t["id"]) or {}
        costs = [("Fuel on loads", (j.get("fuel") or 0) + c.get("fuel", 0)), ("Fuel driving empty", (e.get("l") or 0) * price),
                 ("Tolls", j.get("tolls") or 0), ("Fines", (j.get("fines") or 0) + c.get("fines", 0)), ("Ferries and trains", j.get("ferry") or 0),
                 ("Driver pay", (j.get("pay") or 0) + c.get("wage", 0)), ("Breakdowns on the road", c.get("repairs", 0)), ("Repairs and services", upkeep.get(t["id"], 0)),
                 ("Lease", lease.get(t["id"], 0))]
        costs = [(k, round(v, 2)) for k, v in costs]
        revenue = round((j.get("revenue") or 0) + c.get("pay", 0), 2)
        if not truck_id and not revenue and not any(v for _k, v in costs) and t["status"] in ("sold", "returned"):
            continue
        cost = round(sum(v for _k, v in costs), 2)
        loaded, bare = (j.get("km") or 0) + c.get("km", 0) - c.get("empty", 0), (e.get("km") or 0) + c.get("empty", 0)
        km = loaded + bare
        per = (lambda v: v / km) if km > 0 else (lambda v: None)
        out.append(dict(t, loads=(j.get("n") or 0) + c.get("loads", 0), crew_loads=c.get("loads", 0), own_loads=c.get("own", 0), km=round(km, 1), loaded_km=round(loaded, 1),
                        empty_km=round(bare, 1), revenue=revenue, costs=costs, cost=cost,
                        profit=round(revenue - cost, 2),
                        per_km={"revenue": per(revenue), "cost": per(cost), "profit": per(revenue - cost)},
                        payback=((revenue - cost) / t["purchase_price"]) if t["purchase_price"] else None))
    out.sort(key=lambda r: -r["profit"])
    return out


def truck_pnl(truck_id, since=0):
    rows = fleet_pnl(since, truck_id)
    return rows[0] if rows else None


# ------------------------------------------------------------------------------------------- truck value
VALUE_DRIVE_OFF = 0.85            # worth 15% less the moment it leaves the dealer
VALUE_HALF_KM = 800_000           # loses half its value every 800,000 km (about 500,000 mi)
VALUE_PER_YEAR = 0.90             # and 10% a year
VALUE_FLOOR = 0.15                # never less than 15% of its price (the parts are worth that)
REPLACE_KM = 1_000_000            # keep or replace: high mileage
REPLACE_SHARE = 0.30              # ... worth under 30% of its price
REPAIR_RATIO = 1.5                # ... repairs per km 1.5x the fleet's
REPLACE_DAYS = 90                 # ... looked at over the last 90 days


def truck_value(t, now=None):
    """What a dealer pays for a truck today: {base, base_from ('paid' / 'dealer'), new, gross, repair, offer, share,
    km, years}, or None when it isn't the company's to sell (leased, quick job, sold) or no price is known."""
    if not t or t.get("leased") or t.get("quick_job") or t.get("status") in ("sold", "returned"):
        return None
    from .economy import repair_price
    from .ops import dealer_price
    new = dealer_price(t["brand"], t["model"]) or 0
    paid = t.get("purchase_price") or 0
    base = max(paid, new)
    if base <= 0:
        return None
    now = now or time.time()
    km = max(0.0, t.get("odometer") or 0)
    years = max(0.0, (now - (t.get("created_at") or now)) / (365 * DAY))
    gross = max(base * VALUE_DRIVE_OFF * 0.5 ** (km / VALUE_HALF_KM) * VALUE_PER_YEAR ** years, base * VALUE_FLOOR)
    repair = repair_price(t["id"]) if t.get("id") else 0.0
    offer = max(0.0, round((gross - repair) / 100) * 100)
    return {"base": round(base, 2), "base_from": "paid" if paid >= new else "dealer", "new": new, "gross": round(gross, 2),
            "repair": round(repair, 2), "offer": offer, "share": offer / base, "km": km, "years": round(years, 2)}


def replacement(now=None):
    """Keep or replace, per owned truck, worst first: [{id, brand, model, plate, odometer, value, verdict
    ('replace' / 'watch' / 'keep'), reasons: [(code, number)], upkeep_km, fleet_upkeep_km, loads, profit}].
    Reason codes: 'km' (odometer), 'value' (share of its price), 'repairs' (x the fleet's), 'losing' (profit)."""
    now = now or time.time()
    since = now - REPLACE_DAYS * DAY
    trucks = db.q("""SELECT * FROM trucks WHERE status NOT IN ('sold','returned') AND COALESCE(leased,0)=0
                     AND COALESCE(quick_job,0)=0 ORDER BY brand, model""")
    pnl = {r["id"]: r for r in fleet_pnl(since)}
    upkeep = {r["t"]: r["c"] or 0 for r in db.q(
        "SELECT truck_id t, SUM(cost) c FROM maintenance WHERE truck_id IS NOT NULL AND created_at >= ? GROUP BY truck_id",
        (since,))}
    used = [(upkeep.get(t["id"], 0), (pnl.get(t["id"]) or {}).get("km") or 0) for t in trucks]
    tot_km = sum(k for _c, k in used if k > 0)
    fleet_rate = sum(c for c, k in used if k > 0) / tot_km if tot_km else None
    out = []
    for t in trucks:
        v = truck_value(t, now)
        p = pnl.get(t["id"]) or {}
        km = p.get("km") or 0
        rate = upkeep.get(t["id"], 0) / km if km > 0 else None
        reasons = []
        if (t["odometer"] or 0) >= REPLACE_KM:
            reasons.append(("km", t["odometer"]))
        if v and v["share"] < REPLACE_SHARE:
            reasons.append(("value", v["share"]))
        if rate and fleet_rate and len([1 for _c, k in used if k > 0]) >= 2 and rate > fleet_rate * REPAIR_RATIO:
            reasons.append(("repairs", rate / fleet_rate))
        if (p.get("loads") or 0) >= 3 and (p.get("profit") or 0) < 0:
            reasons.append(("losing", p["profit"]))
        verdict = "replace" if len(reasons) >= 2 else "watch" if reasons else "keep"
        out.append({"id": t["id"], "brand": t["brand"], "model": t["model"], "plate": t["plate"], "odometer": t["odometer"] or 0,
                    "value": v, "verdict": verdict, "reasons": reasons, "upkeep_km": rate, "fleet_upkeep_km": fleet_rate,
                    "loads": p.get("loads") or 0, "profit": p.get("profit") or 0})
    rank = {"replace": 0, "watch": 1, "keep": 2}
    out.sort(key=lambda r: (rank[r["verdict"]], -len(r["reasons"]), -(r["odometer"])))
    return out


def truck_outlook(truck_id):
    return next((r for r in replacement() if r["id"] == truck_id), None)


# ------------------------------------------------------------------------------------------- service reminders
def _km_per_day(now):
    """Kilometres per day per truck over the last 30 days (loads, driving empty and the crew)."""
    out = {}
    for r in db.q(f"""SELECT j.truck_id t, SUM({KM}) km FROM jobs j WHERE j.status='delivered' AND j.truck_id IS NOT NULL
                      AND {WHEN} >= ? GROUP BY j.truck_id""", (now - 30 * DAY,)):  # nosec B608
        out[r["t"]] = (r["km"] or 0) / 30
    day0 = time.strftime("%Y-%m-%d", time.localtime(now - 30 * DAY))
    for r in db.q("SELECT truck_id t, SUM(km) km FROM empty_driving WHERE day >= ? GROUP BY truck_id", (day0,)):
        out[r["t"]] = out.get(r["t"], 0) + (r["km"] or 0) / 30
    for r in db.q("SELECT truck_id t, SUM(km) km FROM crew_trips WHERE status!='going' AND done_at>=? GROUP BY truck_id", (now - 30 * DAY,)):
        out[r["t"]] = out.get(r["t"], 0) + (r["km"] or 0) / 30
    return out


def _status(left, interval, days):
    if left <= 0:
        return "due"
    if left <= interval * SOON_SHARE or (days is not None and days <= SOON_DAYS):
        return "soon"
    return "ok"


def _wear_status(wear):
    soon = db.setting_f("wear_soon_pct", WEAR_SOON * 100) / 100
    return "due" if wear >= WEAR_DUE else "soon" if wear >= min(soon, WEAR_DUE) else "ok"


def service_outlook(now=None, truck_id=None):
    """Every truck in the fleet with its service state: [{id, brand, model, plate, odometer, interval, since, left,
    per_day, days, km_status, wear, wear_part, wear_status, status ('due' / 'soon' / 'ok')}], the most urgent first.
    km_status: the service interval; wear_status: the most worn part, as the game reports it (wear: 0-1); status:
    the worse of the two."""
    now = now or time.time()
    where, args = ("AND id=?", (truck_id,)) if truck_id else ("", ())
    pace = _km_per_day(now)
    out = []
    order = {"due": 0, "soon": 1, "ok": 2}
    for t in db.q(f"""SELECT id, brand, model, plate, odometer, last_service_odo, service_interval_km, assigned_user_id,
                             {",".join(c for c, _ in WEAR_PARTS)} FROM trucks WHERE status NOT IN ('sold','returned') AND COALESCE(quick_job,0)=0 {where}""", args):  # nosec B608
        interval = t["service_interval_km"] or 50000
        since = max(0.0, (t["odometer"] or 0) - (t["last_service_odo"] or 0))
        left = interval - since
        per_day = pace.get(t["id"], 0)
        days = (max(0.0, left) / per_day) if per_day > 1 else None
        km_status = _status(left, interval, days)
        wear, part = max(((t[c] or 0.0), name) for c, name in WEAR_PARTS)
        wear_status = _wear_status(wear)
        out.append(dict(t, interval=interval, since=since, left=left, per_day=per_day, days=days, km_status=km_status,
                        wear=wear, wear_part=part, wear_status=wear_status,
                        status=min(km_status, wear_status, key=order.get)))
    out.sort(key=lambda r: (order[r["status"]], r["left"]))
    return out


def check_service(truck_id, now=None):
    """After a delivery: tell the Owner, Managers and the truck's driver once when the truck's service becomes due
    soon, and once more when it is due; the same for a part worn far enough to need a repair (told again after the
    next repair if it wears that far again)."""
    if not truck_id:
        return
    rows = service_outlook(now, truck_id)
    if not rows:
        return
    t = rows[0]
    # created_at too: a deleted truck's id is reused by the next one, which mustn't inherit its "already told" stamp
    row = db.one("SELECT last_service_odo, created_at FROM trucks WHERE id=?", (truck_id,))
    made = round((row and row["created_at"]) or 0)
    name = f"{t['brand']} {t['model']}" + (f" ({t['plate']})" if t["plate"] else "")
    texts = []
    if t["km_status"] != "ok":
        key = f"svc_note_{truck_id}"
        stamp = f"{made}:{round((row and row['last_service_odo']) or 0)}:{t['km_status']}"
        if db.setting(key, "") != stamp:
            db.set_setting(key, stamp)
            if t["km_status"] == "due":
                texts.append(f"Service due: {name} has gone past its service interval. Log the service in Fleet "
                             "when it's done.")
            else:
                texts.append(f"Service soon: {name} is near its next service" + (
                    f" (about {max(1, round(t['days']))} days at its recent pace)." if t["days"] is not None else "."))
    key = f"wear_note_{truck_id}"
    if t["wear_status"] == "ok":
        if db.setting(key, ""):
            db.set_setting(key, "")                            # repaired: tell them again next time it wears down
    else:
        stamp = f"{made}:{t['wear_status']}"
        if db.setting(key, "") != stamp:
            db.set_setting(key, stamp)
            pct = round(t["wear"] * 100)
            if t["wear_status"] == "due":
                texts.append(f"Repair now: {name}'s {t['wear_part']} is {pct}% worn. A roadside inspection puts it "
                             "out of service from 25%. Repair it at a service station in the game.")
            else:
                texts.append(f"Repair soon: {name}'s {t['wear_part']} is {pct}% worn. Repair it at a service station "
                             "in the game before it reaches 25%.")
    if not texts:
        return
    who = {r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status='active'")}
    if t["assigned_user_id"]:
        who.add(t["assigned_user_id"])
    for uid in who:
        for text in texts:
            db.notify(uid, text, f"/fleet/truck/{truck_id}", kind="warn")


# ------------------------------------------------------------------------------------------- weekly Discord recap
def recap_slot(now=None, day=None):
    """The most recent posting time (the chosen weekday at 9:00 local) at or before now."""
    now = now or time.time()
    day = int(db.setting("weekly_recap_day", "0") or 0) if day is None else day
    d = dt.datetime.fromtimestamp(now)
    slot = d.replace(hour=RECAP_HOUR, minute=0, second=0, microsecond=0) - dt.timedelta(days=(d.weekday() - day) % 7)
    if slot > d:
        slot -= dt.timedelta(days=7)
    return slot.timestamp()


def recap_due(now=None):
    if db.setting("weekly_recap", "0") != "1" or not (db.setting("discord_webhook", "") or "").startswith("https://"):
        return False
    return db.setting_f("weekly_recap_last", 0) < recap_slot(now)


def post_recap(now=None):
    """Post the week in review to Discord now (returns the text)."""
    from . import economy, reports
    now = now or time.time()
    text = reports.digest(now=now)
    db.set_setting("weekly_recap_last", now)
    economy.webhook("report", text)
    db.audit(None, "weekly recap posted", "")
    return text


def start_weekly_recap(check_every=900):
    def run():
        time.sleep(90)
        while True:
            try:
                if recap_due():
                    post_recap()
            except Exception:
                log.exception("weekly recap failed")
            time.sleep(check_every)
    threading.Thread(target=run, name="weekly-recap", daemon=True).start()
