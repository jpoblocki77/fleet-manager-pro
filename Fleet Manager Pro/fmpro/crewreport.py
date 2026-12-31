"""How the crew is doing: where they are on the Fleet Map, what each driver and truck leaves, and the daily summary.

* A driver's result is what their loads paid, less fuel, trouble on the road and their wage for the same days. Wages are
  counted by the day here; the ledger has them on payday. Contract bonuses aren't in it.
* A truck gets the same loads and wages in its own profit and loss (fleetplus.fleet_pnl), so the Profit Planner can judge
  it. Own cargo pays no freight: a driver or truck that hauled some is never called a loser for it.
* None of this is in the Logbook, on a leaderboard or in the members' figures.
* On the map a truck is on the straight line between its cities, as far along as its trip is. Nothing here is live."""
import datetime as dt
import logging
import math
import time

from . import db

log = logging.getLogger("fmpro.crew")
DAY = 86400
WEEK = 7 * DAY
HOUR_OF_DAY = 7                                            # the summary comes from 7:00, or when the program is opened after that
SCHEMA = """
CREATE TABLE IF NOT EXISTS crew_wages (
    id INTEGER PRIMARY KEY, crew_id INTEGER NOT NULL, truck_id INTEGER, amount REAL NOT NULL, from_at REAL NOT NULL, to_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_crew_wages ON crew_wages(to_at);
"""


def init():
    """The wages paid from now on are kept per driver and truck; those paid before are read back from the ledger once."""
    c = db.conn()
    new = not c.execute("SELECT 1 FROM sqlite_master WHERE name='crew_wages'").fetchone()
    c.executescript(SCHEMA)
    if not new or not c.execute("SELECT 1 FROM sqlite_master WHERE name='ledger'").fetchone():
        return
    for at, text, amount in c.execute("SELECT created_at, description, amount FROM ledger WHERE category='crew wages' AND account='company'").fetchall():
        name = (text or "").rsplit(", ", 1)[0]
        d = c.execute("SELECT id, truck_id, wage, hired_at FROM crew WHERE name=? AND hired_at<=? ORDER BY hired_at DESC LIMIT 1", (name, at)).fetchone()
        if d and d[2] > 0 and amount < 0:
            trip = c.execute("SELECT truck_id FROM crew_trips WHERE crew_id=? AND started_at<=? ORDER BY started_at DESC LIMIT 1", (d[0], at)).fetchone()
            c.execute("INSERT INTO crew_wages(crew_id, truck_id, amount, from_at, to_at) VALUES (?,?,?,?,?)",
                      (d[0], trip[0] if trip else d[1], -amount, max(d[3], at + amount / d[2] * WEEK), at))


# ------------------------------------------------------------------------------------------------ wages by the day
def _truck_of(d):
    """The truck a driver's wage since their last payday belongs to: the one they have, or had."""
    return d["truck_id"] or db.val("SELECT truck_id FROM crew_trips WHERE crew_id=? AND COALESCE(done_at, arrive_at)>=? ORDER BY started_at DESC LIMIT 1", (d["id"], d["paid_to"]))


def paid(d, amount, a, b):
    """A driver was paid for [a, b)."""
    if amount > 0 and b > a:
        db.insert("crew_wages", crew_id=d["id"], truck_id=_truck_of(d), amount=amount, from_at=a, to_at=b)


def wages(start, end, now=None):
    """[(crew id, truck id or None, amount)]: the wages for the days in [start, end), those not paid yet included."""
    from . import crew
    out = []
    for w in db.q("SELECT * FROM crew_wages WHERE to_at>? AND from_at<?", (start, end)):
        part = (min(end, w["to_at"]) - max(start, w["from_at"])) / max(1.0, w["to_at"] - w["from_at"])
        out.append((w["crew_id"], w["truck_id"], w["amount"] * min(1.0, part)))
    end = min(end, now or time.time())
    for d in crew.drivers() if crew.on() else []:
        days = end - max(start, d["paid_to"])
        if days > 0:
            out.append((d["id"], _truck_of(d), d["wage"] * days / WEEK))
    return out


# ------------------------------------------------------------------------------------------------ results
LOADS = """COUNT(CASE WHEN status='delivered' THEN 1 END) loads, COUNT(CASE WHEN status='delivered' AND tons>0 THEN 1 END) own, SUM(km) km, SUM(empty_km) empty,
           SUM(pay) pay, SUM(fuel) fuel, SUM(CASE WHEN trouble='breakdown' THEN cost ELSE 0 END) repairs, SUM(CASE WHEN trouble!='breakdown' THEN cost ELSE 0 END) fines"""


def by_truck(start, end, now=None):
    """{truck id: {loads, own, km, empty, pay, fuel, repairs, fines, wage}} of the crew's loads that ended in [start, end)."""
    zero = {"loads": 0, "own": 0, "km": 0.0, "empty": 0.0, "pay": 0.0, "fuel": 0.0, "repairs": 0.0, "fines": 0.0, "wage": 0.0}
    out = {r["truck_id"]: dict(zero, **{k: r[k] or 0 for k in zero if k != "wage"}) for r in db.q(
        f"SELECT truck_id, {LOADS} FROM crew_trips WHERE status!='going' AND done_at>=? AND done_at<? GROUP BY truck_id", (start, end))}      # nosec B608  # fixed text
    for _cid, tid, amount in wages(start, end, now):
        if tid:
            out.setdefault(tid, dict(zero))["wage"] += amount
    return out


def results(start, end, now=None):
    """What every driver left in [start, end), best first: [{id, name, truck_id, here, new, loads, own, km, pay, fuel, trouble, wage, net}]."""
    out = {r["crew_id"]: r for r in db.q(
        f"SELECT crew_id, {LOADS} FROM crew_trips WHERE status!='going' AND done_at>=? AND done_at<? GROUP BY crew_id", (start, end))}      # nosec B608  # fixed text
    pay = {}
    for cid, _tid, amount in wages(start, end, now):
        pay[cid] = pay.get(cid, 0.0) + amount
    rows = []
    for d in db.q("SELECT * FROM crew"):
        r = out.get(d["id"]) or {}
        if not r and not pay.get(d["id"]):
            continue
        trouble = (r.get("repairs") or 0) + (r.get("fines") or 0)
        row = {"id": d["id"], "name": d["name"], "truck_id": d["truck_id"], "here": d["left_at"] is None, "new": d["hired_at"] > start, "loads": r.get("loads") or 0,
               "own": r.get("own") or 0, "km": r.get("km") or 0.0, "pay": r.get("pay") or 0.0, "fuel": r.get("fuel") or 0.0, "trouble": trouble, "wage": pay.get(d["id"], 0.0)}
        row["net"] = round(row["pay"] - row["fuel"] - trouble - row["wage"], 2)
        rows.append(row)
    return sorted(rows, key=lambda r: -r["net"])


def total(start, end, now=None):
    """The crew's figures for a report, with the drivers, or None when there was no crew in [start, end)."""
    rows = results(start, end, now)
    if not rows:
        return None
    return dict({k: round(sum(r[k] for r in rows), 2) for k in ("loads", "own", "km", "pay", "fuel", "trouble", "wage", "net")}, drivers=rows)


def poor_trucks(now=None, game=None):
    """The crew's trucks the Profit Planner wouldn't keep: [{id, name, advice, why}]."""
    from . import profitplan
    mine = {r["truck_id"] for r in db.q("SELECT truck_id FROM crew WHERE left_at IS NULL AND truck_id IS NOT NULL")}
    return [{"id": r["id"], "name": r["name"], "advice": profitplan.VERDICTS[r["verdict"]][0], "why": r["why"]}
            for r in (profitplan.trucks(now, game) if mine else []) if r["id"] in mine and r["verdict"] in ("sell", "return", "replace", "unused")]


# ------------------------------------------------------------------------------------------------ the daily summary
def _midnight(day):
    return dt.datetime.combine(day, dt.time()).timestamp()


def _few(names, n=3):
    return ", ".join(names[:n]) + (f", +{len(names) - n}" if len(names) > n else "")


def summary(first, today, now):
    """What happened from the day `first` up to today, in a few sentences, or "" when there's no crew."""
    from .reports import money_txt
    start, end = _midnight(first), _midnight(today)
    t = total(start, end, now)
    if not t:
        return ""
    days = (today - first).days
    when = "yesterday" if days == 1 else f"last {days} days"
    n = t["loads"]
    text = (f"📋 Crew, {when}: {n} load{'' if n == 1 else 's'} came in, {money_txt(t['net'])} left after fuel, trouble and wages." if n
            else f"📋 Crew, {when}: no loads came in, and {money_txt(t['wage'])} went to wages.")
    week = [r for r in results(end - WEEK, end, now) if r["here"]]
    best = [r for r in week if r["net"] > 0][:1]
    lost = [r for r in reversed(week) if r["net"] < 0 and not r["new"] and not r["own"]]
    top, down = "".join(f"{r['name']} ({money_txt(r['net'])})" for r in best), _few([f"{r['name']} ({money_txt(r['net'])})" for r in lost])
    if top:                                                # whole sentences, so each can be translated (i18n.py)
        text += f" Made the most in 7 days: {top}."
    if down:
        text += f" Lost money in 7 days: {down}."
    try:
        poor = poor_trucks(now)
    except Exception:  # noqa: BLE001  # the summary comes without them
        log.exception("crew: truck advice")
        poor = []
    if poor:
        text += f" Trucks not worth keeping as they are: {_few([p['name'] for p in poor])}."
    return text


def daily(now=None):
    """From the crew's background loop: the days since the last summary, once a day. Returns the text it sent."""
    from . import crew
    now = now or time.time()
    here = dt.datetime.fromtimestamp(now)
    today, last = here.date(), db.setting("crew_summary_day", "")
    if last == today.isoformat() or (last and here.hour < HOUR_OF_DAY):
        return ""
    db.set_setting("crew_summary_day", today.isoformat())
    try:
        first = dt.date.fromisoformat(last)
    except ValueError:
        return ""                                          # the first day: there's nothing to look back on yet
    if first >= today or db.setting("crew_daily", "1") != "1":
        return ""
    text = summary(max(first, today - dt.timedelta(days=7)), today, now)
    if text:
        crew._tell(text)
    return text


# ------------------------------------------------------------------------------------------------ the Fleet Map
def _along(points, legs, part):
    """(x, z, heading 0-1 the way the game gives it, the point it's heading for) after this part of the legs' km."""
    left = sum(legs) * min(1.0, max(0.0, part))
    for i, km in enumerate(legs):
        if left <= km or i == len(legs) - 1:
            (ax, az), (bx, bz) = points[i], points[i + 1]
            f = min(1.0, left / km) if km > 0 else 1.0
            return ax + (bx - ax) * f, az + (bz - az) * f, (-math.atan2(bx - ax, -(bz - az)) / (2 * math.pi)) % 1.0, i + 1
        left -= km


def on_map(game, now=None):
    """Every crew driver with a truck of this game: {id, name, truck, state ('driving' / 'waiting'), text, and x, z, heading and way (the
    points still ahead) while they drive between cities the map knows}."""
    from . import cargoroutes, crew, crewlife, crewtrips, distance
    now = now or time.time()
    if not crew.on():
        return []
    rows = db.q("""SELECT c.*, t.brand, t.model, t.plate, x.city, x.region FROM crew c JOIN trucks t ON t.id=c.truck_id LEFT JOIN terminals x ON x.id=t.terminal_id AND x.status='open'
                   WHERE c.left_at IS NULL AND COALESCE(NULLIF(t.game,''),'ats')=? ORDER BY c.name""", (game,))
    if not rows:
        return []
    table, w, out = cargoroutes._table(game), crewtrips.World(), []

    def key(text):
        try:
            return distance.find(game, text, table.known)
        except distance.Unknown:
            return None
    for d in rows:
        t, r = crewtrips.current(d["id"]), {"id": f"crew{d['id']}", "name": d["name"], "truck": crew._name(d), "state": "waiting"}
        out.append(r)
        home = w.home(game, d["city"], d["region"]) if d["city"] else None
        if not t:
            why = crewtrips.waiting(d)
            r["text"] = {"course": "On a course", "worn": "Waiting: the truck is worn out", "shop": "The truck is in the shop", "home": "The truck has no home terminal",
                         "truck": "The truck is off the road", "none": "Found no load", "event": "Parked until the event is over"}.get(why) or ("Resting" if why == "rest" else "Looking for a load") + f" in {d['at_name'] or d['city'] or '?'}"
            continue
        part = (now - t["started_at"]) / max(1.0, t["arrive_at"] - t["started_at"])
        hours = max(0.0, t["arrive_at"] - now) / 3600
        r.update(state="driving", cargo=t["cargo"], src=t["src"], dst=t["dst"], contract=t["contract_id"], part=round(min(1.0, max(0.0, part)), 3),
                 text=("Arriving now" if hours <= 0 else "Arrives in under an hour" if hours < 1 else f"Arrives in about {hours:.0f} hour{'' if round(hours) == 1 else 's'}"),
                 trouble=f"{crewlife.WHAT[t['trouble']]}: {t['why']}" if t["happened"] else "")
        keys, legs = [key(t["src"]), key(t["dst"]) or t["dst_key"] or home], [t["km"] - t["empty_km"]]
        start = d["at_key"] or home
        if t["empty_km"] >= 1 and start and start != keys[0]:
            keys, legs = [start] + keys, [t["empty_km"]] + legs
        spots = [table.xy.get(k) for k in keys]
        if all(spots):
            x, z, heading, ahead = _along(spots, legs, part)
            r.update(x=round(x), z=round(z), heading=round(heading, 4), way=[{"x": round(p[0]), "z": round(p[1])} for p in spots[ahead:]])
    return out
