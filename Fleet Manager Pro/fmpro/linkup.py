"""What two companies linked with a join code share about their fleets and business (2.2.67): the condition and papers of trucks
and trailers both have, a driver's time off, Dispatch loads, cargo for sale, and a chat. It goes over linked.py's queue.

Everything but the chat is sent as it stands now, not as what happened, when it changed and once a day, so something missed
or late puts itself right.

* Vehicles and time off are the driver's: they go to all of the driver's companies, like their inspections (linked.share).
* Loads, cargo for sale and the chat are between two companies: they go straight to one of them (to) and never further.
  Which companies those are is learned from "hello" (link_peers), so an older version is never sent any of it.
* A load or cargo offered belongs to the company that posted it, and only that company decides who gets it: another one asks,
  and nobody hauls or pays for good before the answer. Whoever hauls the load gets its bonus, nobody else.
* What was done or bought in the other company is never charged here.
* A building project can be hauled together (joint.py): its loads go only to the companies that joined it.
* World Events happen in all of them, with one relief goal (jointevents.py).
"""
import datetime
import hashlib
import json
import logging
import re
import threading
import time

from flask import Blueprint, abort, flash, redirect, request, url_for

from . import bank, db
from .auth import can, login_required, user

log = logging.getLogger("fmpro.linked")
bp = Blueprint("linkup", __name__)

DAY = 86400
KINDS = ("hello", "vehicle", "timeoff", "load", "loadask", "offer", "offerask", "chat", "project", "projectask", "event", "eventask")
DIRECT = ("hello", "load", "loadask", "offer", "offerask", "chat", "project", "projectask", "event", "eventask")       # between two companies: never passed on
ACCEPT = {"load": "loads_link_accept", "loadask": "loads_link_accept", "offer": "trade_link_accept", "offerask": "trade_link_accept",
          "chat": "chat_link_accept", "timeoff": "timeoff_link_accept", "project": "projects_link_accept", "projectask": "projects_link_accept",
          "event": "events_link_accept", "eventask": "events_link_accept"}
PAPERS, WEAR = "papers_link_accept", "wear_link_accept"
LOG_ROWS, NEAR = 30, 120            # rows of maintenance history sent for one vehicle; seconds: the same work told twice
VEHICLES_EVERY = 60                 # seconds between two looks at the vehicles
GONE_DAYS, ANSWER_DAYS = 3, 8       # days without a word: an offered load or cargo is taken off / what was paid is given back
CHAT_KEEP, CHAT_LEN, CHAT_BURST = 300, 1000, 30
PRICE_MOST = 2                      # x the usual price: the most cargo can be offered for
INSPECTED = ("inspection", "failed inspection")
_loads, _vehicles = threading.RLock(), threading.Lock()
_next = {"vehicles": 0.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS link_peers (src TEXT PRIMARY KEY, company TEXT NOT NULL DEFAULT '', uid INTEGER, link_id TEXT, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS link_sent (slot TEXT NOT NULL, dest TEXT NOT NULL, digest TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (slot, dest));
CREATE TABLE IF NOT EXISTS link_dropped (uuid TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS link_chat (id INTEGER PRIMARY KEY, uuid TEXT NOT NULL UNIQUE, src TEXT NOT NULL, mine INTEGER NOT NULL, author TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_link_chat ON link_chat(src, id);
CREATE TABLE IF NOT EXISTS link_offers (id INTEGER PRIMARY KEY, uuid TEXT NOT NULL UNIQUE, side TEXT NOT NULL, src TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '',
    good TEXT NOT NULL, tons REAL NOT NULL, total REAL NOT NULL, game TEXT NOT NULL, city_id TEXT NOT NULL, city TEXT NOT NULL, region TEXT NOT NULL DEFAULT '',
    since REAL NOT NULL, state TEXT NOT NULL DEFAULT 'open', place INTEGER, price REAL NOT NULL DEFAULT 0, warned INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER, created_at REAL NOT NULL, seen_at REAL NOT NULL);
"""
# link_offers.state   out (ours): open, sold, off        in (another company's): open, asked (paid, waiting for the answer), bought, gone


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    adds = {"contracts": ("link_uuid", "link_from", "link_src", "link_state", "link_taken", "link_by", "link_project"),
            "maintenance": ("link_uuid", "link_from"), "truck_permits": ("link_uuid", "link_from"),
            "trailer_permits": ("link_uuid", "link_from"), "time_off": ("link_uuid", "link_from", "link_src")}
    for table, cols in adds.items():
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for col in cols:
            if col not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")  # nosec B608  # fixed names
    for table, col in (("contracts", "link_at"), ("maintenance", "link_fix")):
        if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} REAL NOT NULL DEFAULT 0")  # nosec B608  # fixed names
    c.commit()


def accepts(kind):
    if kind == "hello":
        return True
    if kind == "vehicle":
        return db.setting(PAPERS, "1") == "1" or db.setting(WEAR, "1") == "1"
    return db.setting(ACCEPT[kind], "1") == "1"


# ------------------------------------------------------------------------------------------------ the companies, and sending
def peers():
    """The companies this one is linked to directly that can share, by name: [{src, company, uid, link_id}]."""
    return db.q("SELECT * FROM link_peers ORDER BY company COLLATE NOCASE, src")


def peer(src):
    return db.one("SELECT * FROM link_peers WHERE src=?", (str(src or ""),))


def _packet(kind, uuid, **data):
    from . import linked
    return dict(data, v=1, kind=kind, uuid=uuid, at=time.time(), game=data.get("game") or "ats", abs=None,
                company=(db.setting("company_name") or "")[:60], truck={}, src=linked.source())


def to(x, kind, uuid=None, **data):
    """Line something up for one company (a link_peers row)."""
    from . import linked, relay
    p = _packet(kind, uuid or linked.new_id(), to=x["src"], **data)
    if x["link_id"]:
        linked._queue("send", x["link_id"], p)
        linked._wake.set()
    else:
        for l in relay.links_for(x["uid"]):
            linked._queue("give", l["link_id"], p)


def _due(slot, dest, digest, now, daily=True):
    """Whether this changed since it last went there, or a day has passed; from now on it has been sent."""
    digest = hashlib.sha256(json.dumps(digest, sort_keys=True).encode()).hexdigest()[:16]
    r = db.one("SELECT digest, at FROM link_sent WHERE slot=? AND dest=?", (slot, dest))
    if r and r["digest"] == digest and not (daily and now - r["at"] > DAY):
        return False
    db.ex("INSERT OR REPLACE INTO link_sent(slot, dest, digest, at) VALUES (?,?,?,?)", (slot, dest, digest, now))
    return True


def _again(slot, dest):
    """Send it once more at the next look: someone asked."""
    db.ex("DELETE FROM link_sent WHERE slot=? AND dest=?", (slot, dest))


def sync(now=None):
    """Every few seconds: tell the linked companies what changed here."""
    from . import relay
    now, d = now or time.time(), relay.load()
    if db.setting("initialized") != "1" or not (d["joined"] or d["links"] or db.val(
            "SELECT 1 FROM link_peers UNION ALL SELECT 1 FROM link_offers WHERE state IN ('open','asked') "
            "UNION ALL SELECT 1 FROM contracts WHERE link_from!='' AND status IN ('open','assigned') UNION ALL SELECT 1 FROM big_joint WHERE state IN ('open','joined','left') "
            "UNION ALL SELECT 1 FROM big_project_partners WHERE state!='off' UNION ALL SELECT 1 FROM event_news LIMIT 1")):
        return
    _hello(d, now)
    from . import joint, jointevents
    for part, kind in ((lambda _d, t: joint.sync(t), "project"), (lambda _d, t: jointevents.sync(t), "event"), (_sync_loads, "load"), (_sync_offers, "offer"), (_sync_time_off, "timeoff"), (_sync_vehicles, "vehicle")):
        try:
            if accepts(kind) or kind in ("offer", "project", "load", "event"):        # an offer that's paid for is still seen through; loads look for themselves
                part(d, now)
        except Exception:  # noqa: BLE001  # one of them never stops the others
            log.exception("%s could not be shared with the linked companies", kind)


def _hello(d, now):
    from . import linked
    joined, uids = {e["link_id"] for e in d["joined"]}, {v["uid"] for v in d["links"].values()}
    for x in peers():
        if x["link_id"] not in joined if x["link_id"] else x["uid"] not in uids:        # the link has ended
            db.ex("DELETE FROM link_peers WHERE src=?", (x["src"],))
            db.ex("DELETE FROM link_sent WHERE dest=?", (x["src"],))
    for side, lid in [("send", k) for k in joined] + [("give", k) for k in d["links"]]:
        if _due("hello", lid, [db.setting("company_name") or ""], now):
            linked._queue(side, lid, _packet("hello", linked.new_id(), slot="hello"))


def _users(d):
    """The members here who have other companies: this PC's driver when it joined one, and every driver with a link."""
    from .telemetry.service import local_user
    me = local_user()
    return sorted(({me} if me and d["joined"] else set()) | {v["uid"] for v in d["links"].values()})


# ------------------------------------------------------------------------------------------------ receiving
def _num(x, lo, hi):
    n = float(x)
    if not lo <= n <= hi:                    # nan fails this too
        raise ValueError
    return n


def _id(x, empty=False):
    from . import linked
    x = str(x or "")
    if not (linked.UUID.match(x) or (empty and not x)):
        raise ValueError
    return x


def _src(x, empty=False):
    x = str(x or "")
    if not (re.match(r"^[0-9a-f]{12}$", x) or (empty and not x)):
        raise ValueError
    return x


def _key(x):
    x = str(x or "")
    if not re.match(r"^[a-z0-9_.]{0,64}$", x):
        raise ValueError
    return x


def clean(p, out, text):
    """The fields of a report of one of these kinds, checked one by one. Raises, or returns None, when it isn't one."""
    kind, now = p["kind"], time.time()
    out["kind"] = kind
    if kind in DIRECT and kind != "hello":
        out["to"] = _src(p["to"])
    if kind == "vehicle":
        if p["what"] not in ("truck", "trailer"):
            return None
        v = p["vehicle"]
        out.update(what=p["what"], vehicle={k: text(v.get(k), 80) for k in ("id", "plate", "brand", "name")}, seen=min(now, _num(p.get("seen") or 0, 0, 1e11)),
                   odo=_num(p.get("odo") or 0, 0, 1e8), wear=[_num(x, 0, 1) for x in p["wear"]] if p.get("wear") is not None else None)
        if out["wear"] is not None and len(out["wear"]) != (5 if p["what"] == "truck" else 3):
            return None
        r = p.get("reg")
        out["reg"] = {"uuid": _id(r["uuid"]), "at": min(now, _num(r["at"], 0, 1e11)), "left": _num(r["left"], 0, 5000 * 1440)} if r else None
        out["permits"] = [{"uuid": _id(x["uuid"]), "at": min(now, _num(x["at"], 0, 1e11)), "starts": _num(x["starts"], 0, 1e11), "expires": _num(x["expires"], 0, now + 1100 * DAY)}
                          for x in (p.get("permits") or [])[:10]]
        out["log"] = []
        for x in (p.get("log") or [])[:LOG_ROWS + 1]:
            if not re.match(r"^[a-z ]{1,30}$", str(x["kind"])):
                return None
            out["log"].append({"uuid": _id(x["uuid"]), "kind": x["kind"], "at": min(now, _num(x["at"], 0, 1e11)), "odo": _num(x.get("odo") or 0, 0, 1e8),
                               "ago": _num(x["ago"], 0, 1e8) if x.get("ago") is not None else None, "note": text(x.get("note"), 300), "fix": _num(x.get("fix") or 0, 0, 500)})
    elif kind == "timeoff":
        out["days"] = []
        for x in p["days"][:60]:
            a, b = datetime.date.fromisoformat(str(x["start"])), datetime.date.fromisoformat(str(x["end"]))
            if not 0 <= (b - a).days <= 366:
                return None
            out["days"].append({"uuid": _id(x["uuid"]), "start": a.isoformat(), "end": b.isoformat()})
    elif kind == "load":
        if p["state"] not in ("open", "taken", "done", "off"):
            return None
        f = p["load"]
        out.update(ref=_id(p["ref"]), state=p["state"], by=_src(p.get("by"), True), project=_id(p.get("project"), True), load={
            **{k: text(f.get(k), n) for k, n in (("title", 100), ("source_city", 64), ("destination_city", 64), ("cargo", 64), ("source_company", 64),
                                                 ("destination_company", 64), ("notes", 1000))},
            **{k: _key(f.get(k)) for k in ("cargo_id", "source_city_id", "destination_city_id")},
            "min_mass_t": _num(f.get("min_mass_t") or 0, 0, 1000), "bonus": round(_num(f.get("bonus") or 0, 0, 1e7), 2),
            "deadline_h": _num(f["deadline_h"], 0, 24 * 90) if f.get("deadline_h") else None,
            "priority": f.get("priority") if f.get("priority") in ("low", "normal", "high", "urgent") else "normal"})
        if not out["load"]["destination_city"]:
            return None
        out["load"]["title"] = out["load"]["title"] or "Load"
    elif kind == "loadask":
        if p["act"] not in ("claim", "release", "done"):
            return None
        out.update(ref=_id(p["ref"]), act=p["act"])
    elif kind == "offer":
        from . import cargomarket
        g = cargomarket.GOODS[p["good"]]
        if p["state"] not in ("open", "sold", "off"):
            return None
        out.update(ref=_id(p["ref"]), state=p["state"], by=_src(p.get("by"), True), good=g["key"], tons=round(_num(p["tons"], 0.0004, 1000), 6),
                   city_id=_key(p["city_id"]), city=text(p["city"], 64), region=text(p.get("region"), 64), since=min(now, _num(p["since"], 0, 1e11)))
        out["total"] = round(_num(p["total"], 0, PRICE_MOST * g["usual"] * out["tons"] + 1), 2)
        if not out["city_id"] or not out["city"]:
            return None
    elif kind == "offerask":
        out["ref"] = _id(p["ref"])
    elif kind in ("project", "projectask"):
        from . import joint
        return joint.clean(p, out, text, _num, _id, _key)
    elif kind in ("event", "eventask"):
        from . import jointevents
        return jointevents.clean(p, out, text, _num, _id, _key)
    elif kind == "chat":
        out.update(author=text(p.get("author"), 60), body=str(p["body"]).strip()[:CHAT_LEN])
        if not out["body"]:
            return None
    return out


def take(uid, p, link=None):
    """Something arrived for this company: from this driver's PC, or (link) from a company this PC joined."""
    from . import linked
    kind = p["kind"]
    if p["src"] == linked.source() or (kind in DIRECT and kind != "hello" and p["to"] != linked.source()):
        return "off"
    if kind == "hello":
        return _take_hello(uid, p, link)
    if kind in DIRECT and not peer(p["src"]):
        _take_hello(uid, p, link)                    # it knows this company, so it can share
    if not accepts(kind) and kind not in ("offer", "offerask", "load", "loadask", "project", "projectask", "event", "eventask"):       # these look for themselves
        return "off"
    if kind in ("project", "projectask"):
        from . import joint
        return joint.take(p)
    if kind in ("event", "eventask"):
        from . import jointevents
        return jointevents.take(p)
    return {"vehicle": _take_vehicle, "timeoff": _take_time_off, "load": _take_load, "loadask": _take_loadask, "offer": _take_offer,
            "offerask": _take_offerask, "chat": _take_chat}[kind](uid, p)


def _take_hello(uid, p, link):
    from . import relay
    had, now = peer(p["src"]), time.time()
    if had and (had["uid"], had["link_id"]) != (uid, link):
        d = relay.load()
        if had["link_id"] in {e["link_id"] for e in d["joined"]} if had["link_id"] else had["uid"] != uid and had["uid"] in {v["uid"] for v in d["links"].values()}:
            return "off"                                       # known over another link that still works: nobody takes its place
    db.ex("INSERT INTO link_peers(src, company, uid, link_id, at) VALUES (?,?,?,?,?) ON CONFLICT(src) DO UPDATE SET "
          "company=excluded.company, uid=excluded.uid, link_id=excluded.link_id, at=excluded.at",
          (p["src"], p["company"] or "A linked company", uid, link, now))
    if not had or now - had["at"] > DAY:                       # it may have been an older version when it last heard from here
        for lid in [link] if link else [l["link_id"] for l in relay.links_for(uid)]:
            _again("hello", lid)
    return "saved"


# ------------------------------------------------------------------------------------------------ trucks and trailers
def _same(a, b):
    return " ".join((a or "").split()).lower() == " ".join((b or "").split()).lower()


def find_trailer(t):
    """This company's own row for a trailer {id, plate}: the plate, spaces aside, and the game's kind of trailer."""
    if not (t.get("plate") or "").strip():
        return None
    rows = [r for r in db.q("SELECT id, game_trailer_id, plate FROM trailers WHERE status NOT IN ('sold','returned') AND owner_user_id IS NULL AND COALESCE(plate,'')!='' ORDER BY id")
            if _same(r["plate"], t["plate"])]
    exact = [r for r in rows if r["game_trailer_id"] and r["game_trailer_id"] == t.get("id")]
    rows = exact or [r for r in rows if not r["game_trailer_id"] or not t.get("id")]
    return rows[0]["id"] if len(rows) == 1 else None


def trailer_ids(tid):
    t = db.one("SELECT game_trailer_id, plate, brand, name FROM trailers WHERE id=?", (tid,))
    return {"id": t["game_trailer_id"] or "", "plate": " ".join((t["plate"] or "").split()), "brand": t["brand"] or "", "name": t["name"] or ""} if t else {}


def uses(uid, what, vid):
    """May this driver pass on what's done to it? They run the company, or it's one they use here."""
    from . import linked
    if what == "truck":
        return linked._drives(uid, vid)
    return bool(db.val("SELECT 1 FROM users WHERE id=? AND role IN ('owner','admin')", (uid,)) or db.val("SELECT 1 FROM trailers WHERE id=? AND wear_user=?", (vid, uid)))


def _wear_cols(what):
    from . import shop, trailer_wear
    return shop.WEAR_COLS if what == "truck" else trailer_wear.COLS


def _mark_id(table, r):
    from . import linked
    if not r["link_uuid"]:
        r["link_uuid"] = linked.new_id()
        db.ex(f"UPDATE {table} SET link_uuid=? WHERE id=?", (r["link_uuid"], r["id"]))  # nosec B608  # fixed names
    return r["link_uuid"]


def _vehicle(what, t, now):
    """How one truck or trailer stands here: (what is sent, what of it counts as a change)."""
    from . import annualinsp
    ids = {"id": t["game_truck_id"] or "", "plate": t["plate"] or "", "brand": t["brand"] or "", "name": t["model"] or ""} if what == "truck" else trailer_ids(t["id"])
    d = {"what": what, "vehicle": ids, "seen": t["last_seen"] or 0, "odo": t.get("odometer") or 0, "wear": None, "reg": None, "permits": [], "log": []}
    kinds = []
    if db.setting(PAPERS, "1") == "1":
        r = db.one(f"SELECT * FROM {what}_permits WHERE {what}_id=? AND kind='registration' AND link_from='' ORDER BY COALESCE(expires_age, 0) DESC, id DESC LIMIT 1", (t["id"],))  # nosec B608  # 'truck' or 'trailer'
        left = (r["expires_age"] - t["game_age"] if r["expires_age"] is not None else (r["expires"] - now) / 60) if r else 0
        if left > 0:
            d["reg"] = {"uuid": _mark_id(f"{what}_permits", r), "at": r["created_at"], "left": left}
        if what == "truck":
            d["permits"] = [{"uuid": _mark_id("truck_permits", x), "at": x["created_at"], "starts": x["starts"], "expires": x["expires"]} for x in
                            db.q("SELECT * FROM truck_permits WHERE truck_id=? AND kind='overweight' AND link_from='' AND expires>? ORDER BY expires DESC LIMIT 10", (t["id"], now))]
        kinds.append("kind IN ('inspection','failed inspection')")
    if db.setting(WEAR, "1") == "1":
        if what == "truck" or t["wear_user"] is not None:
            d["wear"] = [round(min(1.0, max(0.0, t[c] or 0)), 4) for c in _wear_cols(what)]
        kinds.append("kind NOT IN ('inspection','failed inspection')")
    # what the game itself repaired is noticed by every company on its own; the shop's work isn't
    rows = db.q(f"SELECT * FROM maintenance WHERE {what}_id=? AND link_from='' AND (auto=0 OR link_fix>0) AND ({' OR '.join(kinds)}) ORDER BY created_at DESC, id DESC LIMIT ?", (t["id"], LOG_ROWS))  # nosec B608  # fixed texts
    last = db.one(f"SELECT * FROM maintenance WHERE {what}_id=? AND link_from='' AND kind='inspection' ORDER BY created_at DESC LIMIT 1", (t["id"],))  # nosec B608  # as above
    if last and db.setting(PAPERS, "1") == "1" and last["id"] not in {r["id"] for r in rows}:
        rows.append(last)
    for r in rows:
        note = re.sub(r"^Work order #\d+: ", "", r["notes"] or "")
        if r["link_fix"]:
            note = note.split(",")[0]                            # not what the parts cost
        d["log"].append({"uuid": _mark_id("maintenance", r), "kind": r["kind"], "at": r["created_at"], "odo": r["odometer"] or 0, "note": re.sub(r" ?Warranty paid \S+", "", note)[:300],
                         "ago": max(0.0, t["game_age"] - r["game_age"]) if r["game_age"] is not None else None, "fix": r["link_fix"] or 0})
    change = [ids, [round(x, 2) for x in d["wear"] or []], d["reg"] and d["reg"]["uuid"], [x["uuid"] for x in d["permits"]], [x["uuid"] for x in d["log"]], annualinsp.kept(what, t)]
    return d, change


def _sync_vehicles(d, now):
    from . import annualinsp, linked
    if now < _next["vehicles"]:
        return
    _next["vehicles"] = now + VEHICLES_EVERY
    links = sorted([e["link_id"] for e in d["joined"]] + list(d["links"]))
    for what in ("truck", "trailer"):
        for t in db.q(f"SELECT * FROM {what}s WHERE status NOT IN ('sold','returned')"):  # nosec B608  # 'truck' or 'trailer'
            if not annualinsp.kept(what, t) or not (t["plate"] or "").strip():
                continue
            who = [u for u in _users(d) if uses(u, what, t["id"])]
            if not who:
                continue
            data, change = _vehicle(what, t, now)
            slot = f"{what}:{t['id']}"
            r = db.one("SELECT at FROM link_sent WHERE slot=? AND dest='*'", (slot,))
            papers = [change[2:], links, who]                    # these at once; the wear, which grows all the time, now and then
            if _due(slot + ":papers", "*", papers, now) or ((not r or now - r["at"] > 600) and _due(slot, "*", change[:2], now)):
                _due(slot, "*", change[:2], now)
                mid = linked.new_id()
                for u in who:
                    linked.share(u, "vehicle", mid, None, t.get("game") or t.get("wear_game") or "ats", None, slot=slot, **data)


def _own_name(what, t):
    from . import annualinsp
    return annualinsp.label(what, t) + (" trailer" if what == "trailer" else "")


def _take_vehicle(uid, p):
    from . import annualinsp, linked, registration
    what = p["what"]
    vid = linked._find_truck(dict(p["vehicle"], model=p["vehicle"]["name"])) if what == "truck" else find_trailer(p["vehicle"])
    if not vid or not uses(uid, what, vid) or not annualinsp.kept(what, annualinsp.row(what, vid)):
        return "off"
    with _vehicles:
        t, now, col = annualinsp.row(what, vid), time.time(), what + "_id"
        name, told = _own_name(what, t), []
        if db.setting(PAPERS, "1") == "1" and registration.on():
            table = what + "_permits"
            new = lambda u: not db.val(f"SELECT 1 FROM {table} WHERE link_uuid=?", (u,))  # noqa: E731  # nosec B608  # fixed names
            r = p["reg"]
            if r and new(r["uuid"]):
                s = registration.reg_status(t, now, what)
                left = min(r["left"], (registration.reg_days() + 60) * 1440)          # this company's own period counts
                if left > max(0, s["due"] - t["game_age"]) + 1440:
                    db.insert(table, kind="registration", cost=0, starts=r["at"], expires=now + left * 60, expires_age=t["game_age"] + left, created_by=None,
                              created_at=r["at"], link_uuid=r["uuid"], link_from=p["company"], **{col: vid})
                    told.append((r["at"], f"{p['company']} registered your {name}. You pay nothing."))
            for x in p["permits"] if what == "truck" else []:
                if new(x["uuid"]) and x["expires"] > now and 0 < x["expires"] - x["starts"] <= 400 * DAY:
                    db.insert(table, kind="overweight", cost=0, starts=x["starts"], expires=x["expires"], created_by=None, created_at=x["at"],
                              link_uuid=x["uuid"], link_from=p["company"], **{col: vid})
                    told.append((x["at"], f"{p['company']} bought an overweight permit for your {name}. You pay nothing."))
        for x in sorted(p["log"], key=lambda x: x["at"]):
            if db.setting(PAPERS if x["kind"] in INSPECTED else WEAR, "1") != "1" or logged(what, vid, x["kind"], x["at"], x["uuid"]):
                continue
            db.insert("maintenance", kind=x["kind"], cost=0, odometer=(min(x["odo"], t["odometer"] or 0) or None) if what == "truck" else None, notes=x["note"],
                      user_id=None, created_at=x["at"], game_age=max(0.0, t["game_age"] - x["ago"]) if x["ago"] is not None else None,
                      link_uuid=x["uuid"], link_from=p["company"], **{col: vid})
            if x["kind"] == "service" and what == "truck":
                db.ex("UPDATE trucks SET last_service_odo=MAX(COALESCE(last_service_odo,0), ?) WHERE id=?", (min(x["odo"], t["odometer"] or 0), vid))
            if x["fix"] > 0 and not db.val(f"SELECT 1 FROM maintenance WHERE {col}=? AND auto=1 AND link_fix=0 AND kind='repair' AND created_at>?", (vid, x["at"])):  # nosec B608  # fixed names
                _fixed(what, vid, x["fix"])                       # their shop did it, and the game hasn't been repaired since
            if x["kind"] == "inspection":
                told.append((x["at"], f"Your {name} passed its inspection in {p['company']}. You pay nothing."))
        if p["wear"] is not None and db.setting(WEAR, "1") == "1":
            _worn(what, annualinsp.row(what, vid), p)
    for at, text in told:
        if now - at < DAY:
            db.notify_staff(text, "/registration")
    return "saved"


def logged(what, vid, kind, at, uuid=""):
    """Whether this work is in the vehicle's history already: by its id, or told in another way (a work order) just then."""
    return bool(db.val(f"SELECT 1 FROM maintenance WHERE {what}_id=? AND ((?!='' AND link_uuid=?) OR (kind=? AND ABS(created_at-?)<?))",  # nosec B608  # fixed names
                       (vid, uuid, uuid, kind, at, NEAR)))


def _fixed(what, vid, pct):
    """Another company's shop fixed this much of its wear: the game's own repair of it is free here too."""
    t = db.one(f"SELECT * FROM {what}s WHERE id=?", (vid,))  # nosec B608  # 'truck' or 'trailer'
    shown = sum(t[c] or 0 for c in _wear_cols(what)) * 100
    db.ex(f"UPDATE {what}s SET shop_credit=? WHERE id=?", (round(min(shown, (t["shop_credit"] or 0) + pct), 2), vid))  # nosec B608  # as above


def _worn(what, t, p):
    """Wear and distance it got while this company was offline. Wear that went down is left for the tracker to notice: that's
    a repair, with a bill."""
    if p["seen"] <= (t["last_seen"] or 0) + 60 or (what == "trailer" and t["wear_user"] is None):
        return
    cols = _wear_cols(what)
    if sum(p["wear"]) > sum(t[c] or 0 for c in cols):
        db.update(what + "s", t["id"], **dict(zip(cols, p["wear"])), **({"wear": max(p["wear"])} if what == "trailer" else {}))
    if what == "truck" and p["odo"] > (t["odometer"] or 0):
        db.update("trucks", t["id"], odometer=p["odo"])


# ------------------------------------------------------------------------------------------------ time off
def _sync_time_off(d, now):
    from . import linked, timeoff
    links = sorted([e["link_id"] for e in d["joined"]] + list(d["links"]))
    for uid in _users(d):
        rows = db.q("SELECT * FROM time_off WHERE user_id=? AND link_from='' AND end_day>=? ORDER BY start_day LIMIT 60", (uid, timeoff.today()))
        slot = f"timeoff:{uid}"
        if not rows and not db.val("SELECT 1 FROM link_sent WHERE slot=?", (slot,)):
            continue
        days = [{"uuid": _mark_id("time_off", r), "start": r["start_day"], "end": r["end_day"]} for r in rows]       # never the note: that's for its own company
        if _due(slot, "*", [days, links], now):
            linked.share(uid, "timeoff", linked.new_id(), None, "ats", None, slot=slot, days=days)


def _take_time_off(uid, p):
    from . import timeoff
    today = timeoff.today()
    have = {r["link_uuid"]: r for r in db.q("SELECT * FROM time_off WHERE user_id=? AND link_src=? AND end_day>=?", (uid, p["src"], today))}
    want = {x["uuid"]: x for x in p["days"] if x["end"] >= today}
    for u in have.keys() - want.keys():
        db.ex("DELETE FROM time_off WHERE id=?", (have[u]["id"],))
    name = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "")
    for u in want.keys() - have.keys():
        x = want[u]
        if db.val("SELECT 1 FROM link_dropped WHERE uuid=?", (u,)) or db.val("SELECT 1 FROM time_off WHERE user_id=? AND start_day<=? AND end_day>=?", (uid, x["start"], x["end"])):
            continue
        db.insert("time_off", user_id=uid, start_day=x["start"], end_day=x["end"], note="", created_by=None, created_at=p["at"], link_uuid=u, link_from=p["company"], link_src=p["src"])
        db.notify_staff(f"{name} booked time off in {p['company']}: {timeoff.nice(x['start'])} to {timeoff.nice(x['end'])}. It counts here too.", f"/drivers/{uid}#time-off")
    return "saved"


def dropped(uuid):
    """A company took another one's time off out of its own books: it doesn't come back with the next message."""
    db.ex("INSERT OR REPLACE INTO link_dropped(uuid, at) VALUES (?,?)", (uuid, time.time()))
    db.ex("DELETE FROM link_dropped WHERE at<?", (time.time() - 400 * DAY,))


# ------------------------------------------------------------------------------------------------ Dispatch loads
LOAD_FIELDS = ("title", "source_city", "destination_city", "cargo", "cargo_id", "source_company", "destination_company", "source_city_id",
               "destination_city_id", "min_mass_t", "bonus", "priority", "deadline_h", "notes")


def share_load(cid, on, uid):
    """Offer an open contract to the linked companies, or stop. Returns (ok, message)."""
    from . import bigprojects, linked
    with _loads:
        c = db.one("SELECT * FROM contracts WHERE id=?", (cid,))
        if not c or c["link_from"]:
            return False, "That load can't be shared."
        if c["link_project"] or db.val("SELECT 1 FROM big_project_loads WHERE contract_id=? AND done=0", (cid,)):
            return False, "That load is for a project. Share the whole project on its page instead."
        if not on:
            if c["link_by"]:
                return False, f"{c['link_taken']} has taken load #{cid}. Cancel it first if they shouldn't haul it."
            db.update("contracts", cid, link_state="off")
            return True, f"Load #{cid} is only for your own drivers again."
        if not accepts("load"):
            return False, "Sharing loads is turned off in Settings, under Compliance."
        if not peers():
            return False, "No linked company can take loads yet. It needs a join code between you, and this version of Fleet Manager Pro on both PCs."
        if c["status"] != "open":
            return False, "Only an open load can be shared."
        if bigprojects.running(cid) or db.val("SELECT 1 FROM cargo_loads WHERE contract_id=? AND state='open'", (cid,)):
            return False, "That load hauls the company's own cargo, so it stays here."
        db.update("contracts", cid, link_state="", link_uuid=c["link_uuid"] or linked.new_id())
        db.audit(uid, "load shared", f"#{cid}")
    names = ", ".join(x["company"] for x in peers())
    return True, f"Load #{cid} is offered to {names} too. The first to claim it hauls it and gets the bonus."


def _load_state(c):
    from . import linked
    if c["link_state"] == "off" or c["status"] == "cancelled":
        return "off", ""
    if c["status"] == "open":
        return "open", ""
    return ("done" if c["status"] == "completed" else "taken"), c["link_by"] or linked.source()


def _state_for(x, c):
    """How a load of ours stands for one company: (state, by, its fields). One of a joint project is only there for those who joined."""
    from . import joint
    (state, by), f = _load_state(c), {k: c[k] for k in LOAD_FIELDS}
    if c["link_project"]:
        f["bonus"] = joint.load_pay(c)
        if state == "open" and not joint.may(c, x["src"]):
            state = "off"
    elif not accepts("load") and state == "open":
        state = "off"
    return state, by, f


def _tell_load(x, c, now):
    """Tell one company how a load of ours stands, if it hasn't heard."""
    state, by, f = _state_for(x, c)
    slot = "load:" + c["link_uuid"]
    if state != "open" and c["link_by"] != x["src"] and not db.val("SELECT 1 FROM link_sent WHERE slot=? AND dest=?", (slot, x["src"])):
        return                                                       # it never saw it
    if _due(slot, x["src"], [state, by, f], now, daily=state in ("open", "taken")):
        to(x, "load", game=c["game"] or "ats", slot=slot, ref=c["link_uuid"], state=state, by=by, project=c["link_project"], load=f)


def _sync_loads(d, now):
    with _loads:
        for c in db.q("SELECT * FROM contracts WHERE link_uuid!='' AND link_from=''"):
            if not c["link_project"] and not accepts("load"):
                continue
            for x in peers():
                _tell_load(x, c, now)
        for c in db.q("SELECT * FROM contracts WHERE link_from!='' AND (link_state IN ('','asked','ok') OR status IN ('open','assigned'))"):
            if c["link_project"] or accepts("load"):
                _follow(c, now)


def _follow(c, now):
    """A load of another company's: tell it what happened to it here."""
    x, was, st = peer(c["link_src"]), c["link_state"], c["status"]
    ask = lambda act: to(x, "loadask", ref=c["link_uuid"], act=act) if x else None  # noqa: E731
    if st == "assigned" and was == "":
        ask("claim")
        db.update("contracts", c["id"], link_state="asked", link_at=now)
    elif st == "open" and was in ("asked", "ok"):
        ask("release")
        db.update("contracts", c["id"], link_state="")
    elif st == "cancelled" and was in ("asked", "ok"):
        ask("release")
        db.update("contracts", c["id"], link_state="gone")
    elif st == "completed" and was == "ok":
        if c["link_project"]:                                            # a project only counts what was really brought
            from . import bigprojects
            how = bigprojects.brought(c)
            if how == "review":
                return
            if how == "no":
                ask("release")
                db.update("contracts", c["id"], status="cancelled", link_state="gone")
                return
        ask("done")
        db.update("contracts", c["id"], link_state="sent")
    elif st in ("open", "assigned") and was != "ok" and (now - c["link_at"] > GONE_DAYS * DAY or not x):
        _lose(c, "gone", f"Load #{c['id']} from {c['link_from']} was taken off Dispatch: that company hasn't been heard from.")


def _on_road(c):
    return bool(c["job_id"] and db.val("SELECT 1 FROM jobs WHERE id=? AND status='in_progress'", (c["job_id"],))
                or db.val("SELECT 1 FROM crew_trips WHERE contract_id=? AND status='going'", (c["id"],)))


def _lose(c, state, text):
    db.update("contracts", c["id"], status="cancelled", link_state=state, crew_id=None)
    if c["assigned_user_id"]:
        db.notify(c["assigned_user_id"], text, "/dispatch", "warn")
    elif c["status"] == "assigned":
        db.notify_staff(text, "/dispatch", "warn")


def _take_load(uid, p):
    from . import linked
    now, me = time.time(), linked.source()
    with _loads:
        c = db.one("SELECT * FROM contracts WHERE link_uuid=? AND link_src=?", (p["ref"], p["src"]))
        f = dict(p["load"], game=p["game"])
        if not p["project"] and not accepts("load"):
            return "off"
        if not c and p["project"]:
            if p["state"] == "open" and db.val("SELECT 1 FROM big_joint WHERE uuid=? AND src=? AND state='joined'", (p["project"], p["src"])):
                db.insert("contracts", **f, status="open", created_at=now, link_uuid=p["ref"], link_from=p["company"], link_src=p["src"], link_at=p["at"], link_project=p["project"])
            return "saved"
        if not c:
            if p["state"] == "open":
                cid = db.insert("contracts", **f, status="open", created_at=now, link_uuid=p["ref"], link_from=p["company"], link_src=p["src"], link_at=p["at"])
                db.notify_staff(f"{p['company']} shares a load: {f['source_city'] or 'any city'} to {f['destination_city']} (contract #{cid}).", "/dispatch")
            return "saved"
        if p["at"] < c["link_at"] and c["link_state"] != "asked":
            return "have"                                               # an older message, late
        db.update("contracts", c["id"], link_at=p["at"])
        lost = f"Load #{c['id']} to {c['destination_city']} is gone: {c['link_from']} gave it to someone else or took it back."
        if p["state"] == "open" and c["link_project"] and not db.val("SELECT 1 FROM big_joint WHERE uuid=? AND state='joined'", (c["link_project"],)):
            pass                                                        # we left that project
        elif p["state"] == "open":
            if c["link_state"] in ("lost", "gone") and c["status"] == "cancelled":
                db.update("contracts", c["id"], **f, status="open", link_state="", assigned_user_id=None, completed_at=None)
            elif c["status"] == "open" and not c["link_state"]:
                db.update("contracts", c["id"], **f)
            elif c["link_state"] == "ok" and c["status"] == "assigned" and not _on_road(c):       # taken back there, and open again
                db.update("contracts", c["id"], status="open", link_state="", assigned_user_id=None, crew_id=None)
        elif p["state"] == "taken" and p["by"] == me:
            if c["link_state"] == "asked":
                db.update("contracts", c["id"], link_state="ok", **({"bonus": f["bonus"]} if c["link_project"] else {}))
                if c["assigned_user_id"]:
                    db.notify(c["assigned_user_id"], f"{c['link_from']} confirmed load #{c['id']} to {c['destination_city']}. You can haul it now.", "/dispatch", "success")
        elif c["status"] in ("open", "assigned") and not (_on_road(c) and c["link_state"] == "ok"):
            _lose(c, "lost", lost)
    return "saved"


def _take_loadask(uid, p):
    now = time.time()
    with _loads:
        c, x = db.one("SELECT * FROM contracts WHERE link_uuid=? AND link_from=''", (p["ref"],)), peer(p["src"])
        if not c or not x:
            return "off"
        from . import joint
        mine, job = c["link_by"] == p["src"], bool(c["link_project"])
        if not job and not accepts("load"):
            return "off"
        if p["act"] == "claim" and c["status"] == "open" and c["link_state"] != "off" and (not job or joint.may(c, p["src"])):
            if db.conn().execute("UPDATE contracts SET status='assigned', assigned_user_id=NULL, link_taken=?, link_by=? WHERE id=? AND status='open'", (p["company"], p["src"], c["id"])).rowcount:
                if job:
                    joint.claimed(c)
                else:
                    db.notify_staff(f"{p['company']} took load #{c['id']} to {c['destination_city']}.", "/dispatch")
            db.conn().commit()
        elif p["act"] == "release" and mine and c["status"] == "assigned":
            db.update("contracts", c["id"], status="open", link_taken="", link_by="")
            db.notify_staff(f"{p['company']} gave load #{c['id']} to {c['destination_city']} back. It's open again.", "/dispatch")
        elif p["act"] == "done" and mine and (c["status"] == "assigned" or (job and c["status"] == "cancelled" and joint.counts(c))):
            db.update("contracts", c["id"], status="completed", completed_at=now)
            db.notify_staff(f"{p['company']} delivered load #{c['id']} to {c['destination_city']}.", "/dispatch", "success")
        _again("load:" + c["link_uuid"], p["src"])                       # whatever happened, they hear how it stands
        for y in peers():
            _tell_load(y, dict(db.one("SELECT * FROM contracts WHERE id=?", (c["id"],))), now)
        if p["act"] == "claim" and db.val("SELECT 1 FROM link_sent WHERE slot=? AND dest=?", ("load:" + c["link_uuid"], p["src"])) is None:
            state, by, f = _state_for(x, dict(db.one("SELECT * FROM contracts WHERE id=?", (c["id"],))))      # refused, and closed long ago: say so all the same
            to(x, "load", game=c["game"] or "ats", ref=c["link_uuid"], state=state, by=by, project=c["link_project"], load=f)
    return "saved"


def load_refusal(c, action):
    """Why a dispatcher can't do this with a load that's shared, as text, else None."""
    if c["link_by"] and c["status"] == "assigned" and action in ("complete", "crew", "assign", "game"):
        return f"{c['link_taken']} has taken load #{c['id']}. Cancel it first if they shouldn't haul it."
    if c["link_from"]:
        if action == "reopen":
            return f"Load #{c['id']} is {c['link_from']}'s: only they can open it again."
        if action in ("complete", "game") and c["link_state"] != "ok":
            return f"{c['link_from']} hasn't confirmed load #{c['id']} yet." if c["link_state"] == "asked" else "Claim the load first."
    return None


# ------------------------------------------------------------------------------------------------ cargo for sale
def _lot_back(r, now):
    """Cargo that was offered goes back into its storage. Its room was kept."""
    c = db.conn()
    with c:
        if c.execute("UPDATE link_offers SET state='off', seen_at=? WHERE id=? AND state='open'", (now, r["id"])).rowcount:
            same = c.execute("SELECT id FROM cargo_lots WHERE place=? AND good=? AND price=? AND since=?", (r["place"], r["good"], r["price"], r["since"])).fetchone()
            if same:
                c.execute("UPDATE cargo_lots SET tons=ROUND(tons+?, 6) WHERE id=?", (r["tons"], same[0]))
            else:
                c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, warned, user_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                          (r["place"], r["good"], r["tons"], r["price"], r["since"], r["warned"], r["user_id"], now))


def offer(uid, lot_id, tons, total, slack=0.0):
    """Offer cargo out of storage to the linked companies for one price. Returns (ok, message)."""
    from . import cargomarket as cm, linked
    n = cm._count(tons)
    try:
        total = round(_num(str(total).replace(",", "").strip() or "x", 0, 1e12), 2)
    except ValueError:
        return False, "Type the price for all of it."
    if not accepts("offer"):
        return False, "Trading cargo with linked companies is turned off in Settings, under Compliance."
    if not peers():
        return False, "No linked company can buy cargo yet. It needs a join code between you, and this version of Fleet Manager Pro on both PCs."
    with bank.lock:
        cm.process()
        lot = db.one("SELECT * FROM cargo_lots WHERE id=?", (lot_id,))
        if not lot:
            return False, "That cargo isn't in storage any more."
        if not n or n > lot["tons"] + slack:
            return False, f"There's {cm._wt(lot['tons'])} of it. Pick that or less."
        if lot["tons"] - n <= max(slack, cm.CRUMB):
            n = lot["tons"]
        g, at = cm.GOODS[lot["good"]], db.one("SELECT * FROM cargo_storage WHERE id=?", (lot["place"],))
        most = round(PRICE_MOST * g["usual"] * n, 2)
        if total > most:
            return False, f"That's too much for it: {cm._cur(most)} is the most for {cm._wt(n)} of {g['name'].lower()}."
        now, c = time.time(), db.conn()
        with c:
            if n == lot["tons"]:
                c.execute("DELETE FROM cargo_lots WHERE id=?", (lot["id"],))
            else:
                c.execute("UPDATE cargo_lots SET tons=? WHERE id=?", (round(lot["tons"] - n, 6), lot["id"]))
            c.execute("INSERT INTO link_offers(uuid, side, good, tons, total, game, city_id, city, region, since, place, price, warned, user_id, created_at, seen_at) "
                      "VALUES (?,'out',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (linked.new_id(), lot["good"], n, total, at["game"], at["city_id"], at["city"], at["region"], lot["since"], at["id"], lot["price"], lot["warned"], uid, now, now))
    return True, f"{cm._wt(n)} of {g['name'].lower()} in {at['city']} is offered to {', '.join(x['company'] for x in peers())} for {cm._cur(total)}."


def withdraw(uid, oid):
    from . import cargomarket as cm
    with bank.lock:
        r = db.one("SELECT * FROM link_offers WHERE id=? AND side='out' AND state='open'", (oid,))
        if not r:
            return False, "That cargo isn't for sale any more."
        _lot_back(r, time.time())
    return True, f"{cm._wt(r['tons'])} of {cm.GOODS[r['good']]['name'].lower()} is back in storage in {r['city']}."


def accept(uid, oid, place=None):
    """Buy what a linked company offers: paid now, and given back if somebody else was first. Returns (ok, message)."""
    from . import cargomarket as cm, growth
    if not cm.enabled() or not accepts("offer"):
        return False, "The Cargo Market is turned off in this company." if not cm.enabled() else "Trading cargo with linked companies is turned off in Settings, under Compliance."
    with bank.lock:
        cm.process()
        r = db.one("SELECT * FROM link_offers WHERE id=? AND side='in' AND state='open'", (oid,))
        x = r and peer(r["src"])
        if not r or not x:
            return False, "That cargo isn't for sale any more."
        g = cm.GOODS[r["good"]]
        rows = [p for p in cm.places() if p["game"] == r["game"] and cm.room(p, g["kind"])]
        at = next((p for p in rows if str(p["id"]) == str(place)), None) if place else rows[0] if len(rows) == 1 else None
        if not at:
            return False, "Pick the city to store it in." if rows else f"Rent {cm.KIND_NAMES[g['kind']].lower()} first."
        free = round(cm.room(at, g["kind"]) - cm.used(g["kind"], at["id"]) - cm.coming(g["kind"], at["id"]), 6)
        if r["tons"] > free + 1e-6:
            return False, f"Not enough {cm.KIND_NAMES[g['kind']].lower()} in {at['city']}: there's room for {cm._wt(max(0, free))}. Rent more first."
        if growth.company_cash() < r["total"]:
            return False, f"The company account doesn't have {cm._cur(r['total'])}."
        now, c = time.time(), db.conn()
        with c:
            c.execute("UPDATE link_offers SET state='asked', place=?, user_id=?, seen_at=? WHERE id=?", (at["id"], uid, now, r["id"]))
            cm._line(c, "cargo stock", -r["total"], f"Cargo Market: bought {cm._wt(r['tons'], r['game'])} of {g['name'].lower()} from {r['company']}", now)
        to(x, "offerask", ref=r["uuid"])
    return True, f"Asked {r['company']} for {cm._wt(r['tons'])} of {g['name'].lower()} and paid {cm._cur(r['total'])}. It's yours when their PC answers. If somebody else was first, the money comes back."


def _pay_back(r, text):
    from . import cargomarket as cm
    now, c = time.time(), db.conn()
    with c:
        if c.execute("UPDATE link_offers SET state='gone' WHERE id=? AND state='asked'", (r["id"],)).rowcount:
            cm._line(c, "cargo stock", r["total"], f"Cargo Market: {r['company']} couldn't sell {cm._wt(r['tons'], r['game'])} of {cm.GOODS[r['good']]['name'].lower()}", now)
            cm.growth.notify_admins(text, "/cargo-market", "warning")


def _bought(r):
    """The seller said yes: it's in storage, or waits in the seller's city to be hauled there."""
    from . import cargomarket as cm
    g, at, now, c, oid = cm.GOODS[r["good"]], db.one("SELECT * FROM cargo_storage WHERE id=?", (r["place"],)), time.time(), db.conn(), None
    s, p = cm.state(), r["total"] / r["tons"]
    if not at:
        return _pay_back(r, f"The storage for the {g['name'].lower()} from {r['company']} is gone, so the money came back.")
    here = at["game"] == r["game"] and at["city_id"] == r["city_id"]
    with c:
        if not c.execute("UPDATE link_offers SET state='bought' WHERE id=? AND state='asked'", (r["id"],)).rowcount:
            return None
        if here:
            c.execute("INSERT INTO cargo_lots(place, good, tons, price, since, user_id, created_at) VALUES (?,?,?,?,?,?,?)", (at["id"], r["good"], r["tons"], p, r["since"], r["user_id"], now))
        else:
            store = (cm.cities().get(f"{r['game']}:{r['city_id']}") or {"stores": {}})["stores"].get(g["kind"], "")
            oid = c.execute("INSERT INTO cargo_orders(good, tons, price, since, game, city_id, city, region, company, place, user_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (r["good"], r["tons"], p, r["since"], r["game"], r["city_id"], r["city"], r["region"], store, at["id"], r["user_id"], now)).lastrowid
        # "linkbuy", not "buy": it doesn't use up what the market itself has for sale today
        cm._trade(c, "linkbuy", r["good"], r["tons"], round(p, 2), -r["total"], 0, s["day"], r["city"], r["user_id"], now)
    if oid:
        cm.make_loads(r["user_id"], oid)
    cm.growth.notify_admins(f"{cm._wt(r['tons'], r['game'])} of {g['name'].lower()} from {r['company']} is yours. " +
                            (f"It's in storage in {at['city']}." if here else f"Its loads from {r['city']} to {at['city']} are waiting in Dispatch."), "/cargo-market", "success")
    return None


def _tell_offer(x, r, now):
    slot = "offer:" + r["uuid"]
    if r["state"] != "open" and not db.val("SELECT 1 FROM link_sent WHERE slot=? AND dest=?", (slot, x["src"])):
        return
    if _due(slot, x["src"], [r["state"], r["src"], r["tons"], r["total"]], now, daily=r["state"] == "open" or now - r["seen_at"] < ANSWER_DAYS * DAY):
        to(x, "offer", game=r["game"], slot=slot, ref=r["uuid"], state=r["state"], by=r["src"] if r["state"] == "sold" else "",
           **{k: r[k] for k in ("good", "tons", "total", "city_id", "city", "region", "since")})


def _sync_offers(d, now):
    from . import cargomarket as cm
    with bank.lock:
        for r in db.q("SELECT * FROM link_offers WHERE side='out'"):
            if r["state"] == "open" and (cm.quality(r["good"], cm.age(r)) <= 0 or not accepts("offer") or not peers()):
                _lot_back(r, now)                                        # spoiled: thrown away from storage like the rest
                r = dict(r, state="off")
            if r["state"] == "open" or now - r["seen_at"] < 30 * DAY:
                for x in peers():
                    _tell_offer(x, r, now)
        for r in db.q("SELECT * FROM link_offers WHERE side='in' AND state IN ('open','asked')"):
            if r["state"] == "open" and (now - r["seen_at"] > GONE_DAYS * DAY or not peer(r["src"]) or not accepts("offer")):
                db.update("link_offers", r["id"], state="gone")
            elif r["state"] == "asked" and (now - r["seen_at"] > ANSWER_DAYS * DAY or not peer(r["src"])):
                _pay_back(r, f"{r['company']} never answered about the {cm.GOODS[r['good']]['name'].lower()}, so the money came back.")


def _take_offer(uid, p):
    from . import cargomarket as cm, linked
    now, me = time.time(), linked.source()
    with bank.lock:
        r = db.one("SELECT * FROM link_offers WHERE uuid=? AND src=? AND side='in'", (p["ref"], p["src"]))
        if not r:
            if p["state"] == "open" and accepts("offer") and cm.enabled():
                db.insert("link_offers", uuid=p["ref"], side="in", src=p["src"], company=p["company"], state="open", created_at=now, seen_at=now,
                          **{k: p[k] for k in ("good", "tons", "total", "game", "city_id", "city", "region", "since")})
                g = cm.GOODS[p["good"]]
                cm.growth.notify_admins(f"{p['company']} offers {cm._wt(p['tons'], p['game'])} of {g['name'].lower()} in {p['city']} for {cm._cur(p['total'])}.", "/cargo-market#cm-offers", "info")
            return "saved"
        if p["state"] == "open":
            if r["state"] == "open":
                db.update("link_offers", r["id"], seen_at=now)
        elif p["state"] == "sold" and p["by"] == me and r["state"] == "asked":
            _bought(r)
        elif r["state"] == "asked" and not (p["state"] == "sold" and p["by"] == me):
            _pay_back(r, f"{r['company']} had already sold or taken back the {cm.GOODS[r['good']]['name'].lower()}. The money came back.")
        elif r["state"] == "open":
            db.update("link_offers", r["id"], state="gone")
    return "saved"


def _take_offerask(uid, p):
    from . import cargomarket as cm
    now = time.time()
    with bank.lock:
        r, x = db.one("SELECT * FROM link_offers WHERE uuid=? AND side='out'", (p["ref"],)), peer(p["src"])
        if not r or not x:
            return "off"
        if r["state"] == "open":
            g, c, s = cm.GOODS[r["good"]], db.conn(), cm.state()
            cost = round(r["price"] * r["tons"], 2)
            text = f"Cargo Market: sold {cm._wt(r['tons'], r['game'])} of {g['name'].lower()} to {p['company']}"
            with c:
                c.execute("UPDATE link_offers SET state='sold', src=?, company=?, seen_at=? WHERE id=?", (p["src"], p["company"], now, r["id"]))
                cm._trade(c, "sell", r["good"], r["tons"], round(r["total"] / r["tons"], 2), r["total"], round(r["total"] - cost, 2), s["day"], r["city"], r["user_id"], now)
                cm._line(c, "cargo stock", cost, text, now)
                cm._line(c, "cargo trading", r["total"] - cost, text, now)
            gain = r["total"] - cost
            cm.growth.notify_admins(f"{p['company']} bought your {g['name'].lower()} in {r['city']} for {cm._cur(r['total'])}: {cm._cur(abs(gain))} {'made' if gain >= 0 else 'lost'}.", "/cargo-market", "success")
        _again("offer:" + r["uuid"], p["src"])
        r = db.one("SELECT * FROM link_offers WHERE id=?", (r["id"],))
        to(x, "offer", game=r["game"], ref=r["uuid"], state=r["state"], by=r["src"] if r["state"] == "sold" else "",
           **{k: r[k] for k in ("good", "tons", "total", "city_id", "city", "region", "since")})
        _due("offer:" + r["uuid"], x["src"], [r["state"], r["src"], r["tons"], r["total"]], now)
    return "saved"


def held_tons(kind, place, sale=None):
    """Tons of a kind one storage place keeps room for: offered out of it (sale=1), or paid for and not here yet (sale=0)."""
    from . import cargomarket as cm
    return sum(r["tons"] for r in db.q("SELECT good, tons, side FROM link_offers WHERE place=? AND (side='out' AND state='open' OR side='in' AND state='asked')", (place,))
               if cm.GOODS[r["good"]]["kind"] == kind and sale in (None, int(r["side"] == "out")))


def stock_value(s):
    """What's offered and not sold, and what's paid for and not here yet."""
    from . import cargomarket as cm
    return sum(cm.worth(r, s) * r["tons"] if r["side"] == "out" else r["total"] for r in
               db.q("SELECT * FROM link_offers WHERE side='out' AND state='open' OR side='in' AND state='asked'"))


def close_offers(now=None):
    """Bankruptcy: what's offered goes back into storage first, to be sold with the rest; what was only paid for comes back."""
    for r in db.q("SELECT * FROM link_offers WHERE side='out' AND state='open'"):
        _lot_back(r, now or time.time())
    for r in db.q("SELECT * FROM link_offers WHERE side='in' AND state='asked'"):
        _pay_back(r, f"The cargo from {r['company']} was called off, and the money came back.")


def offers(s):
    """For the Cargo Market page: {'ours': [...], 'theirs': [...]}, newest first."""
    from . import cargomarket as cm
    out = {"ours": [], "theirs": []}
    for r in db.q("SELECT * FROM link_offers WHERE state IN ('open','asked') ORDER BY id DESC"):
        g, old = cm.GOODS[r["good"]], cm.age(r)
        out["ours" if r["side"] == "out" else "theirs"].append(dict(
            r, g=g, age=old, **cm._keeps(r, g, old), market=round(cm.price(r["good"], s["day"], s["seed"]) * cm.quality(r["good"], old) * r["tons"], 2),
            places=[p for p in cm.places() if p["game"] == r["game"] and cm.room(p, g["kind"])], room=cm.KIND_NAMES[g["kind"]]))
    return out


# ------------------------------------------------------------------------------------------------ the chat
def say(me, src, body):
    """A member writes to a linked company. False when there's no such company."""
    from . import linked
    x = peer(src)
    body = (body or "").strip()[:CHAT_LEN]
    if not x or not accepts("chat"):
        return False
    if body:
        uuid = linked.new_id()
        db.insert("link_chat", uuid=uuid, src=src, mine=1, author=me["display_name"][:60], body=body, read=1, created_at=time.time())
        to(x, "chat", uuid, author=me["display_name"], body=body)
        _trim(src)
    return True


def _trim(src):
    db.ex("DELETE FROM link_chat WHERE src=? AND id NOT IN (SELECT id FROM link_chat WHERE src=? ORDER BY id DESC LIMIT ?)", (src, src, CHAT_KEEP))


def _take_chat(uid, p):
    if db.val("SELECT 1 FROM link_chat WHERE uuid=?", (p["uuid"],)):
        return "have"
    if db.val("SELECT COUNT(*) FROM link_chat WHERE src=? AND mine=0 AND created_at>?", (p["src"], time.time() - 60), 0) >= CHAT_BURST:
        return "off"                                                      # a flood: nobody types that fast
    quiet = not db.val("SELECT 1 FROM link_chat WHERE src=? AND mine=0 AND read=0", (p["src"],))
    db.ex("INSERT OR IGNORE INTO link_chat(uuid, src, mine, author, body, read, created_at) VALUES (?,?,0,?,?,0,?)", (p["uuid"], p["src"], p["author"], p["body"], p["at"]))
    _trim(p["src"])
    if quiet:                                                             # one notification until somebody has read it
        db.notify_staff(f"New message from {p['company']}", f"/messages?company={p['src']}")
    return "saved"


def chats():
    """The linked companies for the Messages page, with how many of their messages nobody has read."""
    if not accepts("chat"):
        return []
    return [dict(x, unread=db.val("SELECT COUNT(*) FROM link_chat WHERE src=? AND mine=0 AND read=0", (x["src"],), 0)) for x in peers()]


def chat(src):
    """The latest messages with a company, oldest first; they count as read now."""
    db.ex("UPDATE link_chat SET read=1 WHERE src=? AND read=0", (src,))
    return db.q("SELECT * FROM link_chat WHERE src=? ORDER BY id DESC LIMIT 200", (src,))[::-1]


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/dispatch/linked/<int:cid>/<any(share, unshare):what>", methods=["POST"])
@login_required(role="dispatcher")
def share_view(cid, what):
    ok, text = share_load(cid, what == "share", user()["id"])
    flash(text, "success" if ok else "error")
    return redirect(url_for("pages.dispatch"))


@bp.route("/cargo-market/<any(offer, withdraw, accept):what>", methods=["POST"])
@login_required(role="admin")
def offer_view(what):
    from . import cargomarket
    f, uid = request.form, user()["id"]
    ref = f.get("lot" if what == "offer" else "offer", "")
    if not (ref.isdecimal() and len(ref) < 13) or not can("admin"):
        abort(400)
    ok, text = (offer(uid, int(ref), cargomarket._typed(f.get("tons")), f.get("total", ""), cargomarket._unit()["slack"]) if what == "offer"
                else withdraw(uid, int(ref)) if what == "withdraw" else accept(uid, int(ref), f.get("place")))
    flash(text, "success" if ok else "error")
    return redirect(url_for("cargomarket.page") + "#cm-offers")
