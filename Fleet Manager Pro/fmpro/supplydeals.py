"""Supply deals: a customer in a city takes so many tons of a cargo every week, for so many weeks, at a fixed price.

* Offers come up every game week (WEEK), first for what the company's own sites make. The price lies between the usual one
  and today's, plus a little (PLUS), without the market's fee. It stays the same for the whole deal.
* A deal names the storage its cargo comes from. Loads post themselves in Dispatch, one trailer at a time, like a supply
  run's: an order of the Cargo Market (cargomarket.move, cargo_orders.deal_id), paid at the deal's price when it's delivered.
* A week counts as full from ENOUGH of its tons. What's missing costs PENALTY of its price, and after STRIKES short weeks
  the customer ends the deal. What arrives after a week is over counts for the next one.
* A rival that makes the same cargo (rivalsites.py) wants the offer too, and takes it when the company waits too long. It
  also gets a deal a customer ended.
* All on the market's own clock. With Industries turned off, the deals wait: their days are moved along.
"""
import logging
import random
import time

from flask import Blueprint, abort, flash, redirect, request, url_for

from . import bank, cargomarket as cm, db, growth, industries, supplyruns
from .auth import login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("supplydeals", __name__)

WEEK, OFFERS, MOST, MOST_WEEKLY = 7, 5, 6, 5       # game days, offers a week, deals at once, trailers a week for one deal
WEEKS = (4, 6, 8)
PLUS = (.05, .15)
ENOUGH, PENALTY, STRIKES = .9, .25, 2
WAITS = (2, 5)                           # game days until a rival takes an offer it wants
WARN = 2                                 # days before a week ends that the managers hear it's behind
NEAR = 1300                              # km: offers come from cities this near to the company's storage, when there are any
SCHEMA = """
CREATE TABLE IF NOT EXISTS supply_deals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL DEFAULT 'offer', good TEXT NOT NULL, game TEXT NOT NULL, city_id TEXT NOT NULL, city TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '', tons REAL NOT NULL, price REAL NOT NULL, weeks INTEGER NOT NULL,
    day INTEGER NOT NULL, due INTEGER NOT NULL DEFAULT 0, week INTEGER NOT NULL DEFAULT 0, got REAL NOT NULL DEFAULT 0, short INTEGER NOT NULL DEFAULT 0,
    warned INTEGER NOT NULL DEFAULT 0, total REAL NOT NULL DEFAULT 0, paid REAL NOT NULL DEFAULT 0, fined REAL NOT NULL DEFAULT 0,
    from_id TEXT NOT NULL DEFAULT '', loads INTEGER NOT NULL DEFAULT 1, driver TEXT NOT NULL DEFAULT '',
    rival_id INTEGER, until INTEGER NOT NULL DEFAULT 0, user_id INTEGER, created_at REAL NOT NULL);
"""
# status: offer, active, done (every week is over), lost (the customer or the company ended it), taken (by a rival)


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "deal_id" not in {r[1] for r in c.execute("PRAGMA table_info(cargo_orders)")}:
        c.execute("ALTER TABLE cargo_orders ADD COLUMN deal_id INTEGER NOT NULL DEFAULT 0")
    c.commit()


def _name(d):
    return f"{cm.GOODS[d['good']]['name'].lower()} for {d['company'] or 'the customer'} in {d['city']}"


def _get(did, status="active"):
    return db.one("SELECT * FROM supply_deals WHERE id=? AND status=?", (did, status))


def left(d):
    """Tons still to deliver this week. Nothing once the week counts as full."""
    return 0.0 if d["got"] >= d["tons"] * ENOUGH - cm.CRUMB else round(d["tons"] - d["got"], 6)


def fine(d):
    """What this week costs if nothing more arrives."""
    return round(left(d) * d["price"] * PENALTY, 2)


def end_fee(d):
    return round(d["tons"] * d["price"] * PENALTY, 2)


# ------------------------------------------------------------------------------------------------ offers
def _makes():
    """{(cargo, game): tons a game day} of the company's own sites, those that aren't used up again next door left out."""
    out = {}
    for x in db.q("SELECT kind, good, size, game FROM industry_sites WHERE off=0"):
        if x["kind"] in industries.SITES:
            key = (x["good"], x["game"])
            out[key] = out.get(key, 0) + industries.rate(x["kind"], x["good"], x["size"])
    return out


def _new(s, good, game, day, rng, all_, here):
    """One more offer, when a city can be found for it."""
    from . import cargoroutes, rivalsites
    g = cm.GOODS[good]
    had = {(r["game"], r["city_id"]) for r in db.q("SELECT game, city_id FROM supply_deals WHERE good=? AND status IN ('offer','active')", (good,))}
    had |= {(p["game"], p["city_id"]) for p in here}
    could = [c for c in all_.values() if c["game"] == game and c["stores"][g["kind"]] and (c["game"], c["city_id"]) not in had]
    ours = [p for p in here if p["game"] == game and cm.room(p, g["kind"])] or [p for p in here if p["game"] == game]
    rng.shuffle(could)
    pick = None
    if ours and could:
        try:
            table = cargoroutes._table(game)
            km = lambda c: min((table.km(p["city_id"], c["city_id"])[0] or 1e9) for p in ours)  # noqa: E731
            some = [(km(c), c) for c in could[:40]]
            pick = next((c for d, c in some if d <= NEAR), None) or min(some, key=lambda x: x[0])[1]
        except Exception:  # noqa: BLE001  # cities the map doesn't know: any will do
            log.debug("supply deals: no distances", exc_info=True)
    pick = pick or (could[0] if could else None)
    if not pick:
        return False
    each = cm.trailer_tons(good, game)
    most = max(1, min(MOST_WEEKLY, int(day * WEEK * .6 / each))) if day else 3
    usual, now = g["usual"], cm.price(good, s["day"], s["seed"])
    rivals_ = rivalsites.makers(good, game)
    wants = rng.choice(rivals_) if rivals_ else None
    db.insert("supply_deals", good=good, game=game, city_id=pick["city_id"], city=pick["city"], region=pick["region"], company=pick["stores"][g["kind"]], tons=round(rng.randint(1, most) * each, 3),
              price=round((usual + now) / 2 * (1 + rng.uniform(*PLUS)), 2), weeks=rng.choice(WEEKS), day=s["day"], rival_id=wants["id"] if wants else None, until=s["day"] + rng.randint(*WAITS) if wants else 0, created_at=time.time())
    return True


def _offers(s):
    """New offers every week, and one right away for a cargo the company has just begun to make."""
    week, makes = s["day"] // WEEK, _makes()
    had = db.setting("supply_deals_seen", "").split("|")
    fresh = had[0] != str(week)
    if fresh:
        db.ex("DELETE FROM supply_deals WHERE status IN ('offer','taken')")
    known = set() if fresh else set(had[1:])
    new = [k for k in makes if ":".join(k) not in known]
    if not fresh and not new:
        return
    db.set_setting("supply_deals_seen", "|".join([str(week), *sorted(known | {":".join(k) for k in makes})]))
    all_, here = cm.cities(), cm.places()
    rng = random.Random(f"{s['seed']}:deals:{week}:{','.join(':'.join(k) for k in new) if not fresh else ''}")  # nosec B311  # game randomness, not security
    rng.shuffle(new)
    n = sum(_new(s, good, game, makes[good, game], rng, all_, here) for good, game in new[:OFFERS - 1 if fresh else OFFERS])
    if not fresh:
        return
    held = {k for p in here for k in cm.RENT if cm.room(p, k)}
    more = [k for k in cm.GOODS if not any(k == g for g, _ in makes)]
    rng.shuffle(more)
    more.sort(key=lambda k: cm.GOODS[k]["kind"] not in held)
    games = [g for g in cm.games() if any(c["game"] == g for c in all_.values())]
    for good in more:
        if n >= OFFERS or not games:
            break
        n += _new(s, good, rng.choice(games), 0, rng, all_, here)


# ------------------------------------------------------------------------------------------------ the weeks
def process(s):
    """The days that began, and the loads that are due. Called by cargomarket.process(), which holds the lock."""
    last = int(db.setting("supply_deals_day", "") or s["day"])
    if last != s["day"] or not db.setting("supply_deals_day", ""):
        db.set_setting("supply_deals_day", str(s["day"]))
    if not industries.enabled():
        if s["day"] != last:
            db.ex("UPDATE supply_deals SET due=due+? WHERE status='active'", (s["day"] - last,))
        return
    from . import rivalsites
    for d in db.q("SELECT * FROM supply_deals WHERE status='offer' AND until>0 AND until<=?", (s["day"],)):
        r = db.one("SELECT * FROM rivals WHERE id=? AND status='active'", (d["rival_id"],))
        db.update("supply_deals", d["id"], **({"status": "taken"} if r else {"until": 0, "rival_id": None}))
        if r:
            rivalsites.earns(r, d["tons"] * d["price"] * d["weeks"])
    _offers(s)
    for d in db.q("SELECT * FROM supply_deals WHERE status='active' ORDER BY id"):
        while d and s["day"] >= d["due"]:
            d = _week_over(d, s)
        if d and not d["warned"] and left(d) and d["due"] - s["day"] <= WARN:
            db.update("supply_deals", d["id"], warned=1)
            growth.notify_admins(f"The supply deal for {_name(d)} still needs {cm._wt(left(d), d['game'])} in the next {d['due'] - s['day']} game day{'' if d['due'] - s['day'] == 1 else 's'}, or it costs {cm._cur(fine(d))}.", "/industries", "warning")


def _week_over(d, s):
    """Settle a week. Returns the deal as it goes on, None when it's over."""
    from . import rivalsites
    miss, cost, c = left(d), fine(d), db.conn()
    week, short = d["week"] + 1, d["short"] + (1 if miss else 0)
    status = "lost" if short >= STRIKES else "done" if week >= d["weeks"] else "active"
    with c:
        c.execute("UPDATE supply_deals SET week=?, short=?, got=0, warned=0, due=due+?, fined=ROUND(fined+?, 2), status=? WHERE id=?", (week, short, WEEK, cost, status, d["id"]))
        cm._line(c, "deal penalty", -cost, f"Supply deal: {cm._wt(miss, d['game'])} of {_name(d)} missing in week {week}", time.time())
    if status == "lost":
        r = rivalsites.steps_in(d)
        growth.notify_admins(f"The customer ended the supply deal for {_name(d)} after {STRIKES} short weeks. The last one cost {cm._cur(cost)}." + (f" {r['name']} has it now." if r else ""), "/industries", "error")
    elif miss:
        growth.notify_admins(f"Week {week} of the supply deal for {_name(d)} was {cm._wt(miss, d['game'])} short, which cost {cm._cur(cost)}." + (" One more short week and the customer ends it." if status == "active" else " The deal is over."), "/industries", "warning")
    elif status == "done":
        growth.notify_admins(f"The supply deal for {_name(d)} is done: {d['weeks']} weeks, {cm._cur(d['paid'])} paid.", "/industries", "success")
    if status != "active":
        _call_off(d)
        return None
    return _get(d["id"])


def takes(o):
    """(deal, tons it still wants) for an order that arrived (cargomarket._sold), (None, 0) when the deal is over."""
    d = _get(o["deal_id"]) if o["deal_id"] else None
    return (d, max(0.0, round(d["tons"] - d["got"], 6))) if d else (None, 0)


def delivered(c, d, tons, amount):
    """So much of a deal's cargo arrived, inside cargomarket._sold()'s transaction."""
    c.execute("UPDATE supply_deals SET got=ROUND(got+?, 6), total=ROUND(total+?, 6), paid=ROUND(paid+?, 2) WHERE id=?", (tons, tons, amount, d["id"]))


# ------------------------------------------------------------------------------------------------ its loads
def _out(d):
    return db.q("SELECT * FROM cargo_orders WHERE deal_id=? ORDER BY id", (d["id"],))


def _next(d):
    """(tons of the next load, from where, why there's none now). why: gone, full, held, coming, busy, cargo, or ""."""
    kind, src = cm.GOODS[d["good"]]["kind"], supplyruns._at(d["game"], d["from_id"])
    if not src or not cm.room(src, kind):
        return 0, src, "gone"
    if not left(d):
        return 0, src, "full"
    out = _out(d)
    if any(o["paused"] for o in out):
        return 0, src, "held"
    want = round(left(d) - sum(o["tons"] for o in out), 6)
    if want <= d["tons"] * (1 - ENOUGH):
        return 0, src, "coming"
    if len(out) >= d["loads"]:
        return 0, src, "busy"
    n = min(cm.trailer_tons(d["good"], d["game"]), want, cm.room(src, kind))
    if supplyruns._stock(src["id"], d["good"]) < n - cm.CRUMB:
        return 0, src, "cargo"
    return n, src, ""


def post():
    """Post the loads that are due. Called by supplyruns.process() before its own: a promise goes first."""
    for d in db.q("SELECT * FROM supply_deals WHERE status='active' ORDER BY due, id"):
        for _ in range(d["loads"]):
            n, src, why = _next(d)
            if why:
                break
            to = {"city_id": d["city_id"], "city": d["city"], "region": d["region"], "company": d["company"]}
            supplyruns._give(d, cm.move(d["user_id"], src, None, d["good"], n, deal=dict(to, id=d["id"])), "supply deal")


def _call_off(d):
    """The loads nobody drives yet go back into storage. One on the road is sold at the city's own price."""
    return supplyruns._put_all_back(_out(d))


# ------------------------------------------------------------------------------------------------ signing them
def sources(d, here=None):
    """The company's storage a deal's cargo could come from, the ones that make it first, then those with the most of it, then the nearest."""
    kind = cm.GOODS[d["good"]]["kind"]
    rows = [dict(p, have=supplyruns._stock(p["id"], d["good"])) for p in (here or cm.places()) if p["game"] == d["game"] and p["city_id"] != d["city_id"] and cm.room(p, kind)]
    makes = {(x["game"], x["city_id"]) for x in db.q("SELECT game, city_id FROM industry_sites WHERE good=?", (d["good"],))}
    return sorted(rows, key=lambda p: ((p["game"], p["city_id"]) not in makes, -p["have"], supplyruns._km(d["game"], p["city_id"], d["city_id"]) or 1e9))


def _how(d, from_id, loads, driver):
    """Why a deal can't be supplied this way, None when it can."""
    from . import contracts, crewloads
    if not 1 <= loads <= supplyruns.MOST_AT_ONCE:
        return f"Pick 1 to {supplyruns.MOST_AT_ONCE} loads at once."
    if from_id not in {p["city_id"] for p in sources(d)}:
        return f"Pick storage for {cm.GOODS[d['good']]['name'].lower()} in another city."
    return contracts.refusal(driver, d["game"]) if crewloads.picked(driver) else None


def sign(uid, did, from_id, loads=1, driver=""):
    """Returns (ok, message)."""
    if not industries.enabled():
        return False, "Industries is turned off in this company."
    with bank.lock:
        s = cm.process()
        d = _get(did, "offer")
        if not d:
            return False, "That offer is gone."
        no = _how(d, from_id, loads, driver)
        if no:
            return False, no
        if db.val("SELECT COUNT(*) FROM supply_deals WHERE status='active'", (), 0) >= MOST:
            return False, f"{MOST} supply deals at once is the most."
        db.update("supply_deals", did, status="active", due=s["day"] + WEEK, from_id=from_id, loads=loads, driver=str(driver or ""), rival_id=None, until=0, user_id=uid, day=s["day"])
        db.audit(uid, "supply deal", f"signed {_name(d)}: {d['tons']:.1f} t a week for {d['weeks']} weeks at {d['price']:.2f}")
        cm.process()
    return True, f"The deal is signed: {cm._wt(d['tons'])} of {_name(d)} every 7 game days, for {d['weeks']} weeks. Its loads post themselves in Dispatch."


def change(uid, did, from_id, loads, driver):
    with bank.lock:
        cm.process()
        d = _get(did)
        if not d:
            return False, "That deal is over."
        no = _how(d, from_id, loads, driver)
        if no:
            return False, no
        db.update("supply_deals", did, from_id=from_id, loads=loads, driver=str(driver or ""))
        _call_off(d)                                     # those nobody drives are posted again the new way
        db.audit(uid, "supply deal", f"changed the loads of {_name(d)}")
        cm.process()
    return True, f"The loads of the deal for {_name(d)} are changed."


def end(uid, did):
    from . import rivalsites
    with bank.lock:
        cm.process()
        d = _get(did)
        if not d:
            return False, "That deal is over."
        fee, c = end_fee(d), db.conn()
        with c:
            c.execute("UPDATE supply_deals SET status='lost', fined=ROUND(fined+?, 2) WHERE id=?", (fee, did))
            cm._line(c, "deal penalty", -fee, f"Supply deal: ended early, {_name(d)}", time.time())
        _call_off(d)
        r = rivalsites.steps_in(d)
        db.audit(uid, "supply deal", f"ended {_name(d)} for {fee:.2f}")
    return True, f"The deal for {_name(d)} is ended. That cost {cm._cur(fee)}." + (f" {r['name']} has it now." if r else "")


# ------------------------------------------------------------------------------------------------ page
def rows(s):
    """The deals that run, for the Industries page."""
    out = []
    for d in db.q("SELECT * FROM supply_deals WHERE status='active' ORDER BY due, id"):
        out.append(dict(d, g=cm.GOODS[d["good"]], left=left(d), fine=fine(d), end=end_fee(d), days=d["due"] - s["day"], why=_next(d)[2], src=(supplyruns._at(d["game"], d["from_id"]) or {}).get("city"),
                        who=supplyruns._who(d["driver"]), orders=[x for o in _out(d) for x in cm._order_loads(o["id"])], sources=sources(d), done=min(100, round(d["got"] / d["tons"] * 100))))
    return out


def offers(s):
    out, here = [], cm.places()
    for d in db.q("SELECT d.*, r.name rival FROM supply_deals d LEFT JOIN rivals r ON r.id=d.rival_id WHERE d.status IN ('offer','taken') ORDER BY d.status, d.id"):
        now = cm.price(d["good"], s["day"], s["seed"]) * (1 - cm.FEE)
        src = sources(d, here)
        out.append(dict(d, g=cm.GOODS[d["good"]], worth=round(d["tons"] * d["price"], 2), against=round((d["price"] / now - 1) * 100), fine=end_fee(d), sources=src, days=d["until"] - s["day"],
                        trailers=max(1, round(d["tons"] / cm.trailer_tons(d["good"], d["game"]))), km=supplyruns._km(d["game"], src[0]["city_id"], d["city_id"]) if src else None))
    return out


def _form():
    from . import cargoroutes
    v, loads = request.form.get("deal", ""), request.form.get("loads", "1")
    if not (v.isdecimal() and len(v) < 13 and loads.isdecimal() and len(loads) < 3):
        abort(400)
    return int(v), request.form.get("from", ""), int(loads), cargoroutes._driver() or ""


@bp.route("/industries/deals/<any(sign, change, end):what>", methods=["POST"])
@login_required(role="admin")
def act_view(what):
    did, src, loads, driver = _form()
    ok, text = end(user()["id"], did) if what == "end" else (sign if what == "sign" else change)(user()["id"], did, src, loads, driver)
    flash(text, "success" if ok else "error")
    return redirect(url_for("industries.page") + "#ind-deals")
