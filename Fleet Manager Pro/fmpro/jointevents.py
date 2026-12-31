"""Shared World Events: companies linked with a join code get the same events and bring relief to one goal together
(worldevents.py and relief.py, over linkup.py's messages).

* Whoever's event comes first tells the companies it's linked to directly ("event"). Each of them takes it as soon as it has none of
  that size going on (waiting()), so none of them makes one of its own meanwhile. It's never passed on any further.
* Two that were made at the same moment: the one nobody else has yet, and the higher number, comes to nothing (_gives_way).
* Every company runs its copy on its own game clock, from its warning to its end, as nobody's clock runs like another's. What
  the crew does, the rivals, the rebuilding and the prices are each company's own.
* The goal is the company's that made the event: the usual one, and SHARE more for each company that helps (MOST_HELP at the most).
  It's settled once the first of them has begun hauling. Everyone hauls the loads in their own Dispatch and tells how many got
  there ("eventask"), and hears back what the others brought.
* Whoever brought at least one load gets the usual bonus for the goal, even if their own time was up by then (relief.py).
* A company whose event only begins after the others reached the goal has a goal of its own (relief.joint = -1).
"""
import json
import logging
import math
import time

from . import cargomarket as cm, db

log = logging.getLogger("fmpro.linked")

SETTING = "events_link_accept"
SHARE, MOST_HELP = .5, 4
FRESH, KEEP = 2, 30                 # days: news older than this isn't taken any more; how long the counts of an event still go around
SCHEMA = """
CREATE TABLE IF NOT EXISTS event_links (uuid TEXT NOT NULL, src TEXT NOT NULL, company TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'on',
    helps INTEGER NOT NULL DEFAULT 0, begun INTEGER NOT NULL DEFAULT 0, loads INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL, PRIMARY KEY (uuid, src));
CREATE TABLE IF NOT EXISTS event_news (uuid TEXT PRIMARY KEY, src TEXT NOT NULL, company TEXT NOT NULL DEFAULT '', game TEXT NOT NULL, state TEXT NOT NULL,
    data TEXT NOT NULL, said_at REAL NOT NULL, seen_at REAL NOT NULL);
"""
# event_links: the companies that have an event of ours. state: on, left
# event_news: how the events of others stand, taken or not. state: warning, on, late (too late to take it)


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    have = {r[1] for r in c.execute("PRAGMA table_info(world_events)")}
    for col, kind in (("link_src", "TEXT NOT NULL DEFAULT ''"), ("link_from", "TEXT NOT NULL DEFAULT ''"), ("link_goal", "INTEGER NOT NULL DEFAULT 0")):
        if col not in have:                                # link_src: whose event it is, '' for our own
            c.execute(f"ALTER TABLE world_events ADD COLUMN {col} {kind}")
    c.commit()


def on():
    from . import worldevents
    return worldevents.on() and db.setting(SETTING, "1") == "1"


def _links(e):
    return db.q("SELECT * FROM event_links WHERE uuid=? ORDER BY company COLLATE NOCASE, src", (e["uuid"],))


def _own_loads(e):
    """What this company brought towards the shared goal."""
    r = db.one("SELECT done, joint FROM relief WHERE event_id=?", (e["id"],))
    return r["done"] if r and r["joint"] >= 0 else 0


def _helps(e):
    """Whether this company brings relief for it."""
    from . import relief
    return bool(relief.on() and relief.base(e) and db.val("SELECT joint FROM relief WHERE event_id=?", (e["id"],), 0) >= 0)


def _goal(e):
    """The goal for an event of ours. It moves with who helps until somebody has begun."""
    from . import relief
    base, rows = relief.base(e), _links(e)
    if not base:
        return 0
    if e["link_goal"] and (e["stage"] != "warning" or any(r["begun"] or r["loads"] for r in rows)):
        return e["link_goal"]
    n = max(1, _helps(e) + sum(r["helps"] and r["state"] == "on" for r in rows))
    goal = math.ceil(base * (1 + SHARE * (min(n, MOST_HELP) - 1)))
    if goal != e["link_goal"]:
        db.update("world_events", e["id"], link_goal=goal)
        e["link_goal"] = goal
    return goal


def shared(e):
    """How an event stands with the linked companies, or None while it's only ours: {goal, others (loads they brought),
    firms: [(company, loads)]}. goal is 0 for one that needs no relief."""
    if not e["link_src"]:
        rows = [r for r in _links(e) if r["state"] == "on" or r["loads"]]
        return {"goal": _goal(e), "others": sum(r["loads"] for r in rows), "firms": [(r["company"], r["loads"]) for r in rows]} if rows else None
    n = db.one("SELECT data FROM event_news WHERE uuid=? AND src=?", (e["uuid"], e["link_src"]))
    d = json.loads(n["data"]) if n else None
    return {"goal": d["goal"], "others": sum(f["loads"] for f in d["firms"]), "firms": [(f["company"], f["loads"]) for f in d["firms"]]} if d else None


# ------------------------------------------------------------------------------------------------ taking another company's event
def _gives_way(e, n):
    """Whether our own event goes for theirs: made at the same moment, and nobody has ours yet."""
    if e["link_src"] or e["stage"] != "warning" or _links(e):
        return False
    return n["state"] == "on" or json.loads(n["data"])["fixed"] or n["uuid"] < e["uuid"]


def _here(game, d):
    """The places of an event that this company's map has: (places, city id), or None."""
    from . import worldevents as we
    if d["city_id"]:
        c = cm.cities().get(f"{game}:{d['city_id']}")
        return ([c["city"], c["region"]], d["city_id"]) if c and c["region"] else None
    regions = we._by_region(game)
    places = [p for p in d["places"] if p in regions]
    return (places, "") if places else None


def waiting(game, big, minute):
    """Take a linked company's event when there's room for one. Returns its id here, or None. Under the bank's lock."""
    from . import linkup, worldevents as we
    if not on():
        return None
    for n in sorted(db.q("SELECT * FROM event_news WHERE game=? AND state IN ('warning','on') AND seen_at>? AND uuid NOT IN (SELECT uuid FROM world_events)", (game, time.time() - FRESH * 86400)),
                    key=lambda n: (n["state"] != "on", n["uuid"])):
        d = json.loads(n["data"])
        if we.KINDS[d["kind"]]["big"] != big or not linkup.peer(n["src"]) or (d["goal"] and sum(f["loads"] for f in d["firms"]) >= d["goal"]):
            continue
        at, mine = _here(game, d), db.one("SELECT * FROM world_events WHERE game=? AND big=? AND stage IN ('warning','on','recovery')", (game, big))
        if not at or (mine and not _gives_way(mine, n)):
            continue
        if mine:
            db.update("world_events", mine["id"], stage="calm", strength=0, start_min=minute)
            we._tell(dict(mine, stage="calm"), "calm")
        start = minute + max(1.0, d["starts"]) * we.DAY                          # a day ahead at least: a day's prices never change once they're there
        end = start + d["lasts"] * we.DAY
        return db.insert("world_events", uuid=n["uuid"], game=game, kind=d["kind"], big=int(big), places=json.dumps(at[0]), city_id=at[1], forecast=d["forecast"], strength=d["strength"],
                         said_min=minute, start_min=start, end_min=end, over_min=end + d["after"] * we.DAY, created_at=time.time(), link_src=n["src"], link_from=n["company"])
    return None


# ------------------------------------------------------------------------------------------------ telling each other
def sync(now):
    from . import bank
    with bank.lock:
        _sync_ours(now)
        _sync_theirs(now)


def _sync_ours(now):
    from . import linkup, worldevents as we
    peers, minute = {x["src"]: x for x in linkup.peers()}, None
    for e in db.q("SELECT * FROM world_events WHERE link_src='' AND created_at>? AND (stage IN ('warning','on') OR 'event:' || uuid IN (SELECT slot FROM link_sent))", (now - KEEP * 86400,)):
        slot = "event:" + e["uuid"]
        for r in _links(e):
            if r["src"] not in peers and r["state"] == "on":                     # that link has ended: what they brought stays
                db.ex("UPDATE event_links SET state='left', helps=0 WHERE uuid=? AND src=?", (e["uuid"], r["src"]))
        rows = {r["src"]: r for r in _links(e)}
        for src, x in peers.items():
            told = db.val("SELECT 1 FROM link_sent WHERE slot=? AND dest=?", (slot, src))
            if not on():
                if told and linkup._due(slot, src, ["off"], now, daily=False):
                    linkup.to(x, "event", game=e["game"], slot=slot, ref=e["uuid"], state="off")
                continue
            state = e["stage"] if e["stage"] in ("warning", "on") else "late"
            if state == "late" and not told:
                continue
            others = [r for s, r in rows.items() if s != src and (r["state"] == "on" or r["loads"])]
            firms = [{"company": (db.setting("company_name") or "")[:60], "loads": _own_loads(e)}] + [{"company": r["company"][:60], "loads": r["loads"]} for r in others][:20]
            goal, fixed = _goal(e), bool(others)
            if linkup._due(slot, src, [state, goal, fixed, firms], now):
                minute = cm.state()["minute"] if minute is None else minute
                linkup.to(x, "event", game=e["game"], slot=slot, ref=e["uuid"], state=state, event={
                    "kind": e["kind"], "places": json.loads(e["places"]), "city_id": e["city_id"], "forecast": e["forecast"], "strength": e["strength"], "goal": goal, "fixed": fixed, "firms": firms,
                    "starts": round(max(0.0, e["start_min"] - minute) / we.DAY, 3), "lasts": round((e["end_min"] - e["start_min"]) / we.DAY, 3), "after": round((e["over_min"] - e["end_min"]) / we.DAY, 3)})


def _sync_theirs(now):
    from . import linkup
    db.ex("DELETE FROM event_news WHERE seen_at<?", (now - KEEP * 86400,))
    for n in db.q("SELECT * FROM event_news"):
        if not linkup.peer(n["src"]):                                             # the link has ended: it's only ours from here on
            db.ex("DELETE FROM event_news WHERE uuid=?", (n["uuid"],))
    for e in db.q("SELECT * FROM world_events WHERE link_src!='' AND created_at>?", (now - KEEP * 86400,)):
        x, slot = linkup.peer(e["link_src"]), "eventask:" + e["uuid"]
        if not x:
            continue
        if not on():
            if db.val("SELECT 1 FROM link_sent WHERE slot=? AND dest=?", (slot, x["src"])) and linkup._due(slot, x["src"], ["left"], now, daily=False):
                linkup.to(x, "eventask", slot=slot, ref=e["uuid"], state="left", helps=False, begun=False, loads=_own_loads(e))
            db.ex("DELETE FROM event_news WHERE uuid=?", (e["uuid"],))
            continue
        begun = bool(db.val("SELECT 1 FROM relief WHERE event_id=? AND joint>=0 AND status!='none'", (e["id"],)))
        how = {"helps": _helps(e), "begun": begun, "loads": _own_loads(e)}
        if linkup._due(slot, x["src"], how, now):
            linkup.to(x, "eventask", slot=slot, ref=e["uuid"], state="on", **how)


def clean(p, out, text, num, ident, key):
    """The fields of an "event" or "eventask" message, checked one by one (linkup.clean)."""
    from . import worldevents as we
    out["ref"] = ident(p["ref"])
    if p["kind"] == "eventask":
        if p["state"] not in ("on", "left"):
            return None
        out.update(state=p["state"], helps=p.get("helps") is True, begun=p.get("begun") is True, loads=int(num(p["loads"], 0, 100)))
        return out
    if p["game"] not in ("ats", "ets2") or p["state"] not in ("warning", "on", "late", "off"):
        return None
    out["state"] = p["state"]
    if p["state"] == "off":
        return out
    f = p["event"]
    if f["kind"] not in we.KINDS or not isinstance(f["places"], list) or not 1 <= len(f["places"]) <= 3:
        return None
    forecast = int(num(f["forecast"], 1, 3))
    out["event"] = {"kind": f["kind"], "places": [text(x, 64) for x in f["places"]], "city_id": key(f.get("city_id")), "forecast": forecast, "strength": int(num(f["strength"], 0, forecast)),
                    "goal": int(num(f["goal"], 0, 100)), "fixed": f.get("fixed") is True, "starts": num(f["starts"], 0, 5), "lasts": num(f["lasts"], .5, 20), "after": num(f["after"], .5, 10),
                    "firms": [{"company": text(x.get("company"), 60), "loads": int(num(x["loads"], 0, 100))} for x in f["firms"][:21]]}
    return out if bool(out["event"]["city_id"]) == (we.KINDS[f["kind"]]["where"] != "area") else None


def take(p):
    from . import bank, linkup
    now = time.time()
    with bank.lock:
        if p["kind"] == "eventask":
            e = db.one("SELECT * FROM world_events WHERE uuid=? AND link_src=''", (p["ref"],))
            if not e or not linkup.peer(p["src"]):
                return "off"
            r = db.one("SELECT * FROM event_links WHERE uuid=? AND src=?", (p["ref"], p["src"]))
            if r and p["at"] < r["at"]:
                return "have"
            db.ex("INSERT OR REPLACE INTO event_links(uuid, src, company, state, helps, begun, loads, at) VALUES (?,?,?,?,?,?,?,?)",
                  (p["ref"], p["src"], p["company"] or "A linked company", p["state"], int(p["helps"]), int(p["begun"]), p["loads"], p["at"]))
            return "saved"
        had = db.one("SELECT * FROM event_news WHERE uuid=?", (p["ref"],))
        if had and had["src"] != p["src"] or db.val("SELECT 1 FROM world_events WHERE uuid=? AND link_src!=?", (p["ref"], p["src"])):
            return "off"
        if had and p["at"] < had["said_at"]:
            return "have"
        if p["state"] == "off":
            db.ex("DELETE FROM event_news WHERE uuid=?", (p["ref"],))
            return "saved"
        if not on():
            return "off"
        db.ex("INSERT OR REPLACE INTO event_news(uuid, src, company, game, state, data, said_at, seen_at) VALUES (?,?,?,?,?,?,?,?)",
              (p["ref"], p["src"], p["company"] or "A linked company", p["game"], p["state"], json.dumps(p["event"]), p["at"], now))
    return "saved"
