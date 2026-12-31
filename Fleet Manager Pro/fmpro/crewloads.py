"""Dispatch contracts and Cargo Market loads for the crew (crew.py).

* A dispatcher gives a contract to a crew driver: contracts.crew_id, status assigned, no member. Members can't claim it, and
  the tracker leaves it alone (telemetry/service.py).
* They take it as their next load (crewtrips._drive), ahead of what they'd find themselves: empty to the pickup city, then
  loaded to the destination. Fuel, km and wear count for all of it, pay only for the loaded km, and the bonus comes on top.
* The company's own cargo pays no freight: it's sold, or put in storage, when it arrives (cargomarket._follow, by way of job()).
* A load they can't bring in time, or that has no known way, can't be given to them. One given back is open to everyone again."""
import time

from . import bank, crewtrips, db


def choices():
    """The crew drivers a load can be given to: [{id, name, game}]."""
    if db.setting("crew_on") != "1":
        return []
    return db.q("SELECT c.id, c.name, COALESCE(t.game,'ats') game FROM crew c JOIN trucks t ON t.id=c.truck_id WHERE c.left_at IS NULL ORDER BY c.name, c.id")


def picked(value):
    """The crew driver's id in a form's "crew:5", else None."""
    v = str(value or "")
    return int(v[5:]) if v.startswith("crew:") and v[5:].isdecimal() and len(v) < 15 else None


def refusal(crew_id, game):
    """Why a crew driver can't be given a load in this game, or None."""
    d = next((x for x in choices() if x["id"] == crew_id), None)
    if not d:
        return "That crew driver has no truck, or isn't in the crew any more."
    if d["game"] != (game or "ats"):
        return f"{d['name']}'s truck is in {d['game'].upper()}, and this load is in {(game or 'ats').upper()}."
    return None


def _order(cid):
    return db.one("SELECT o.* FROM cargo_loads l JOIN cargo_orders o ON o.id=l.order_id WHERE l.contract_id=? AND l.state='open'", (cid,))


def plan(c, d, truck, w, now):
    """A contract as a crew trip, like crewtrips.find()'s, or None when there's no known way."""
    from . import cargomarket, cargoroutes, distance
    game = c["game"] or "ats"
    table, home = cargoroutes._table(game), w.home(game, truck["city"], truck["region"]) if truck["city"] else None
    here = d["at_key"] or home
    try:
        src = distance.find(game, f"{c['source_city_id'] or ''}|{c['source_city']}", table.known) if c["source_city"] else here
        dst = distance.find(game, f"{c['destination_city_id'] or ''}|{c['destination_city']}", table.known)
    except distance.Unknown:
        return None
    if not here or not src or src == dst:
        return None
    empty, km = table.km(here, src)[0], table.km(src, dst)[0]
    if empty is None or not km:
        return None
    o = _order(c["id"])
    kind = cargomarket.GOODS[o["good"]]["kind"] if o else next((g["kind"] for g in cargomarket.GOODS.values() if g["name"].lower() == (c["cargo"] or "").lower()), "")
    pays, litres = w.money(game, now)
    careful, total = d["strength"] == "careful", km + empty
    label = lambda k: distance.label_of(k, table.known)  # noqa: E731
    return {"ends": (src, dst), "src": label(src), "dst": label(dst), "dst_key": "" if dst == home else dst, "cargo": c["cargo"] or "Any cargo", "km": round(total, 1), "empty_km": round(empty, 1),
            "contract_id": c["id"], "tons": min(o["tons"], cargomarket.trailer_tons(o["good"], game)) if o else 0,
            "pay": 0.0 if o else float(round(km * pays * crewtrips.SKILL[d["skill"]] * (crewtrips.MATCH if kind in crewtrips.KINDS.get(d["strength"], ()) else 1), -1)),
            "fuel": round(total * litres * (.95 if careful else 1) * db.setting_f("fuel_price", 1.25), 2),
            "wear": round(total / 1000 * crewtrips.CARE[d["skill"]] * (.6 if careful else 1), 4)}


def next_for(d, truck, w, now):
    """(the first load given to a driver that they can take now, when it was given), or (None, 0)."""
    for c in db.q("SELECT * FROM contracts WHERE crew_id=? AND status='assigned' AND (link_from='' OR link_state='ok') AND COALESCE(game,'ats')=? ORDER BY crew_at, id", (d["id"], truck["game"] or "ats")):
        load = plan(c, d, truck, w, now)
        if load:
            return load, c["crew_at"] or 0
    return None, 0


def still(cid, crew_id):
    return bool(db.val("SELECT 1 FROM contracts WHERE id=? AND crew_id=? AND status='assigned'", (cid, crew_id)))


def under_way(cid):
    """The crew trip that's hauling a contract now, or None."""
    return db.one("SELECT * FROM crew_trips WHERE contract_id=? AND status='going'", (cid,))


def give(cid, crew_id, by):
    """Give a waiting contract to a crew driver. Returns (ok, message)."""
    from . import linkup
    now = time.time()
    with bank.lock:
        c = db.one("SELECT c.*, j.status job FROM contracts c LEFT JOIN jobs j ON j.id=c.job_id WHERE c.id=?", (cid,))
        if not c or c["status"] not in ("open", "assigned"):
            return False, "That load isn't waiting any more."
        if linkup.load_refusal(c, "crew"):
            return False, linkup.load_refusal(c, "crew")
        if c["job"] == "in_progress" or under_way(cid):
            return False, f"Load #{cid} is on the road already."
        no = refusal(crew_id, c["game"])
        if no:
            return False, no
        d = db.one("SELECT * FROM crew WHERE id=?", (crew_id,))
        if c["crew_id"] == crew_id:
            return True, f"Nothing changed on load #{cid}."
        truck, why = crewtrips._blocked(d["truck_id"])
        if why == "home":
            return False, f"{d['name']}'s truck has no home terminal. Give it one first."
        load = plan(c, d, truck, crewtrips.World(), now)
        if not load:
            return False, f"{d['name']} knows no way for load #{cid}. Check its cities on the Distance page."
        if c["deadline_h"] and crewtrips.hours(load["km"] - load["empty_km"]) > c["deadline_h"]:
            return False, f"{d['name']} needs about {crewtrips.hours(load['km'] - load['empty_km']):.0f} hours for load #{cid}, and its deadline is {c['deadline_h']:g}. Give it to a member, or post it with more time."
        had = c["assigned_user_id"] if c["status"] == "assigned" else None
        db.update("contracts", cid, crew_id=crew_id, crew_at=now, assigned_user_id=None, status="assigned")
        db.audit(by, "crew load", f"#{cid}: {d['name']}")
    if had and had != by:
        db.notify(had, f"Contract #{cid} to {c['destination_city']} isn't yours any more.", "/dispatch", "info")
    crewtrips._drive(crew_id, now, crewtrips.World())
    going = under_way(cid)
    if going:
        return True, f"{d['name']} is on the way with load #{cid} and arrives {time.strftime('%b %d at %H:%M', time.localtime(going['arrive_at']))}."
    return True, f"{d['name']} hauls load #{cid} as soon as they're free." + ({"worn": " Their truck is worn out: have it repaired first.", "shop": " Their truck is in the shop now.", "truck": " Their truck is off the road now."}.get(why, ""))


def release(cid):
    """A crew driver's waiting load is open to everyone again. Returns (ok, message)."""
    with bank.lock:
        t = under_way(cid)
        if t:
            return False, f"{t['name']} is on the road with load #{cid}. Take their truck back on the Crew page to call it off."
        db.ex("UPDATE contracts SET crew_id=NULL, status='open' WHERE id=? AND crew_id IS NOT NULL AND status='assigned'", (cid,))
    return True, f"Load #{cid} is open to everyone."


def loosen():
    """Loads of drivers who left, or whose truck is in the other game now, are open to everyone again."""
    db.ex("""UPDATE contracts SET crew_id=NULL, status='open' WHERE status='assigned' AND crew_id IS NOT NULL
             AND id NOT IN (SELECT contract_id FROM crew_trips WHERE status='going' AND contract_id IS NOT NULL)
             AND NOT EXISTS (SELECT 1 FROM crew c LEFT JOIN trucks t ON t.id=c.truck_id WHERE c.id=contracts.crew_id AND c.left_at IS NULL
                             AND (t.id IS NULL OR COALESCE(t.game,'ats')=COALESCE(contracts.game,'ats')))""")


def arrived(t):
    """A trip with a contract is there: the contract is done and its bonus paid, once."""
    from . import contracts, economy
    c = db.one("SELECT * FROM contracts WHERE id=?", (t["contract_id"],))
    if not c or c["status"] != "assigned" or c["crew_id"] != t["crew_id"]:
        return
    db.update("contracts", c["id"], status="completed", completed_at=t["arrive_at"])
    if c["bonus"] and not contracts.paid(c["id"]):
        economy.post("contract bonus", round(c["bonus"], 2), f"Contract #{c['id']} bonus, {t['name']}")


def job(cid):
    """A delivered crew trip in the shape cargomarket._arrive() reads a job in, or None."""
    t = db.one("SELECT * FROM crew_trips WHERE contract_id=? AND status='delivered' ORDER BY id DESC LIMIT 1", (cid,))
    return {"id": cid, "cargo_mass": t["tons"] * 1000, "cargo_damage": t["damage"], "user_id": None} if t else None
