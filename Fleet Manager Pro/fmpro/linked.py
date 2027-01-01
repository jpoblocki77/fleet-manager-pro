"""What belongs to the driver counts in every company they joined with a code (2.2.62): pre/post-trip reports (DVIR),
roadside inspections, the licence and its points (cdl.py), Hours of Service (compliance.py) and medical cards. So do work
orders on a truck two of their companies have: the one that finishes the work pays (share_work, _take_work). It goes over
the encrypted join-code links (relay.py); the licence server only passes sealed data on.

One table, `link_reports`, holds what still has to go somewhere:
  send   this PC's driver did it (or a company gave it back, below): post it to a company this PC joined
  give   it happened here, in the Owner's copy, to a driver who joined with a code: their PC collects it, keeps it in
         their own company and sends it to the other companies they joined
Every report has its own id, so it is never saved twice, and what comes in is never passed on by the company that got it.
"""
import hashlib
import json
import logging
import re
import threading
import time
import uuid as _uuid

from . import db, linkup, offloads

log = logging.getLogger("fmpro.linked")

PACE = 0.1                          # seconds between two sends: the licence server allows 20 requests a second on a link
PART, DONE = 1, 2                   # first contact with a company: made, but its licences are off so far / all of it
KEEP = 7 * 86400                    # a report that can't be delivered is given up after this
FRESH = 600                         # seconds: a report this new is also dated by the receiver's own logbook clock
RETRY, RETRY_LATER = 15, 600        # seconds between tries: company offline / it refused (an older version)
UUID = re.compile(r"^[0-9a-f]{32}$")
REFS = 8                            # companies that can each have made the same work order themselves
SEVERITY = ("warning", "violation", "oos")
_wake = threading.Event()
_fetch = {}                         # link_id -> when to collect what that company holds for this PC's driver
_lock, _taking = threading.Lock(), threading.RLock()
_started = [False]


def init():
    db.conn().executescript("""CREATE TABLE IF NOT EXISTS link_reports (
        id INTEGER PRIMARY KEY, side TEXT NOT NULL, link_id TEXT NOT NULL, uuid TEXT NOT NULL, payload TEXT NOT NULL,
        created_at REAL NOT NULL, next_at REAL NOT NULL DEFAULT 0, note TEXT DEFAULT '', UNIQUE(side, link_id, uuid));""")
    for table in ("dvirs", "inspections", "medical_exams", "hos_logs", "licence_points",
                  "certifications", "training_records", "training", "night_courses"):
        have = {r[1] for r in db.conn().execute(f"PRAGMA table_info({table})")}
        for col in ("link_uuid", "link_from"):      # the report's id in every company, and the company it was done in
            if col not in have:
                db.conn().execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")  # nosec B608  # fixed names
    have = {r[1] for r in db.conn().execute("PRAGMA table_info(licence_points)")}
    for col in ("link_refs", "link_key"):
        if col not in have:
            db.conn().execute(f"ALTER TABLE licence_points ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")  # nosec B608
    db.conn().executescript("""CREATE TABLE IF NOT EXISTS link_seen (uuid TEXT PRIMARY KEY, at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS link_xp (user_id INTEGER NOT NULL, key TEXT NOT NULL, amount INTEGER NOT NULL, at REAL NOT NULL,
            PRIMARY KEY (user_id, key));
        CREATE TABLE IF NOT EXISTS link_state (link_id TEXT PRIMARY KEY, synced INTEGER NOT NULL DEFAULT 0,
            next_at REAL NOT NULL DEFAULT 0, hours TEXT NOT NULL DEFAULT '{}', hours_at REAL NOT NULL DEFAULT 0);""")
    db.conn().commit()
    linkup.init()
    from . import offasks
    offasks.init()


ACCEPT = {"dvir": "inspect_link_accept", "roadside": "inspect_link_accept", "licence": "licence_link_accept",
          "hos": "hos_link_accept", "hours": "hos_link_accept", "medical": "medical_link_accept", "record": "records_link_accept",
          "gone": "records_link_accept", "xp": "xp_link_accept", "work": "work_link_accept", "job": "jobs_link_accept"}          # linkup.py has its own


def accepts(kind):
    """The Owner's settings: what another company sends counts here."""
    if kind in linkup.KINDS:
        return linkup.accepts(kind)
    return db.setting(ACCEPT[kind], "1") == "1"


def source():
    """A short name for this company that says nothing about it, the same every time."""
    from . import online_id
    return hashlib.sha256(("link:" + (online_id.company_id() or db.setting("company_name") or "")).encode()).hexdigest()[:12]


def is_linked(uid):
    """Does this driver have other companies, joined with a code from here or into here?"""
    from . import relay
    from .telemetry.service import local_user
    d = relay.load()
    return bool(uid == local_user() and d["joined"]) or any(v["uid"] == uid for v in d["links"].values())


def new_id():
    return _uuid.uuid4().hex


# ------------------------------------------------------------------------------------------------ sending
def _truck(tid):
    t = db.one("SELECT game_truck_id, plate, brand, model FROM trucks WHERE id=?", (tid,)) if tid else None
    return {"id": t["game_truck_id"] or "", "plate": t["plate"] or "", "brand": t["brand"] or "",
            "model": t["model"] or ""} if t else {}


def _queue(side, link_id, p, next_at=0):
    if p.get("slot"):                               # the whole of something as it stands: what still waits of it is old news
        db.ex("DELETE FROM link_reports WHERE side=? AND link_id=? AND payload LIKE ? AND payload LIKE ?",
              (side, link_id, f'%"slot": "{p["slot"]}"%', f'%"src": "{p["src"]}"%'))
    db.ex("INSERT OR IGNORE INTO link_reports(side, link_id, uuid, payload, created_at, next_at) VALUES (?,?,?,?,?,?)",
          (side, link_id, p["uuid"], json.dumps(p), time.time(), next_at))


def share(uid, kind, uuid, truck_id, game, game_abs, at=None, **data):
    """An inspection was just done in this company: line it up for the driver's other companies. Never breaks the caller.
    Returns the names of the companies this PC sends it to."""
    try:
        from . import relay
        from .telemetry.service import local_user
        p = dict(data, v=1, kind=kind, uuid=uuid, at=at or time.time(), game=game, abs=int(game_abs) if game_abs else None,
                 company=(db.setting("company_name") or "")[:60], truck=_truck(truck_id))
        p["src"], names = source(), []
        if not accepts(kind):
            return []                               # this company keeps to itself, both ways
        if uid == local_user():
            for e in relay.load()["joined"]:
                _queue("send", e["link_id"], p)
                names.append(e.get("company") or "")
        for l in relay.links_for(uid):
            _queue("give", l["link_id"], p)
        if names:
            _wake.set()
        return names
    except Exception:  # noqa: BLE001  # sharing must never cost the driver the report itself
        log.exception("inspection could not be lined up for the driver's other companies")
        return []


def _drives(uid, truck_id):
    """May this driver pass on work done on this truck? It's theirs, they've hauled with it here, or they run the company."""
    return bool(db.val("SELECT 1 FROM users WHERE id=? AND role IN ('owner','admin')", (uid,))
                or db.val("SELECT 1 FROM trucks WHERE id=? AND assigned_user_id=?", (truck_id, uid))
                or db.val("SELECT 1 FROM jobs WHERE truck_id=? AND user_id=? LIMIT 1", (truck_id, uid)))


def share_work(wo_id, failed=False):
    """A work order was made, started, finished or cancelled here: tell the other companies that have the truck. It always
    goes whole, so one that arrives late or was missed doesn't matter. A trailer's goes with "trailer" and no truck: an older
    version finds no such truck and leaves it alone."""
    try:
        from . import relay
        from .telemetry.service import local_user
        w, d = db.one("SELECT * FROM work_orders WHERE id=?", (wo_id,)), relay.load()
        t = db.one("SELECT game, plate, odometer FROM trucks WHERE id=?", (w["truck_id"],)) if w and w["truck_id"] else None
        tr = db.one("SELECT wear_game game, plate, 0 odometer FROM trailers WHERE id=?", (w["trailer_id"],)) if w and w["trailer_id"] else None
        what, vid, t = ("trailer", w["trailer_id"], tr) if tr else ("truck", w and w["truck_id"], t)
        if not t or not (t["plate"] or "").strip() or not accepts("work") or not (d["joined"] or d["links"]):
            return
        if not w["link_refs"]:
            w["link_refs"] = new_id()
            db.update("work_orders", wo_id, link_refs=w["link_refs"])
        mid, me = new_id(), local_user()
        for uid in ({me} if me and d["joined"] else set()) | {v["uid"] for v in d["links"].values()}:
            if uid == me or linkup.uses(uid, what, vid):
                share(uid, "work", mid, w["truck_id"], t["game"] or "ats", None, refs=w["link_refs"].split(","), status=w["status"],
                      work=w["kind"], job_type=w["job_type"], notes=w["notes"] or "", due_odometer=w["due_odometer"] or 0,
                      due_date=w["due_date"] or 0, odometer=t["odometer"] or 0, failed=bool(failed), **({"trailer": linkup.trailer_ids(vid)} if tr else {}))
    except Exception:  # noqa: BLE001  # sharing must never cost the company the work order itself
        log.exception("work order could not be lined up for the other companies")


def held(link_id):
    """Is something waiting here for the driver on that link? (Asked with every answer, so it stays one quick look.)"""
    return bool(db.val("SELECT 1 FROM link_reports WHERE side='give' AND link_id=? LIMIT 1", (link_id,)))


def collect(link_ids):
    out = []
    for lid in link_ids:
        out += [json.loads(r["payload"]) for r in
                db.q("SELECT payload FROM link_reports WHERE side='give' AND link_id=? ORDER BY id LIMIT 20", (lid,))]
    return out


def collected(link_ids, uuids):
    for lid in link_ids:
        for u in uuids[:50]:
            db.ex("DELETE FROM link_reports WHERE side='give' AND link_id=? AND uuid=?", (lid, str(u)))


# ------------------------------------------------------------------------------------------------ receiving
def _clean(p):
    """Rebuild a report from another PC with only known fields and types, or None when it isn't one."""
    if not isinstance(p, dict) or not UUID.match(str(p.get("uuid", ""))) or p.get("game") not in ("ats", "ets2"):
        return None
    now = time.time()
    text = lambda x, n: " ".join(str(x if x is not None else "").split())[:n]  # noqa: E731
    try:
        out = {"uuid": p["uuid"], "game": p["game"], "at": min(now, float(p.get("at") or 0)), "company": text(p.get("company"), 60),
               "abs": int(p["abs"]) if p.get("abs") is not None else None}
    except (TypeError, ValueError, OverflowError):
        return None
    if not out["at"] > now - (offloads.KEEP if p.get("kind") == "job" else KEEP) or (out["abs"] is not None and not 0 < out["abs"] < 2 ** 32):
        return None
    t = p.get("truck") if isinstance(p.get("truck"), dict) else {}
    out["truck"] = {k: text(t.get(k), 80) for k in ("id", "plate", "brand", "model")}
    from . import compliance
    out["src"] = str(p.get("src", ""))
    if not re.match(r"^[0-9a-f]{12}$", out["src"]):
        return None
    if p.get("kind") == "job":
        try:
            return offloads.clean(p, out, text)
        except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
            return None
    if p.get("kind") in ("licence", "hos", "hours", "medical", "state", "record", "gone", "xp", "work", *linkup.KINDS):
        try:
            return linkup.clean(p, out, text) if p["kind"] in linkup.KINDS else _clean_more(p, out, text)
        except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
            return None
    if p.get("kind") == "dvir":
        items = p.get("items")
        if p.get("trip") not in ("pre", "post") or not isinstance(items, dict):
            return None
        out.update(kind="dvir", trip=p["trip"], items={})
        for key, _l, _h in compliance.DVIR_ITEMS:
            i = items.get(key)
            if i is None and key not in compliance.DVIR_FIRST:      # not on this kind of report, or an older version sent it
                continue
            if not isinstance(i, dict) or i.get("state") not in compliance.dvir_states(key):
                return None
            out["items"][key] = {"state": i["state"], "note": text(i.get("note"), 200)}
        return out
    if p.get("kind") == "roadside":
        fs, job = p.get("findings"), p.get("job") if isinstance(p.get("job"), dict) else {}
        if p.get("level") not in (1, 2, 3) or not isinstance(fs, list) or len(fs) > 30:
            return None
        out.update(kind="roadside", level=p["level"], where=text(p.get("where"), 120), findings=[])
        for f in fs:
            if not isinstance(f, dict) or not re.match(r"^[A-Z-]{1,20}$", str(f.get("code", ""))) or f.get("severity") not in SEVERITY:
                return None
            try:
                fine = float(f.get("fine") or 0)
            except (TypeError, ValueError):
                return None
            if not 0 <= fine <= 1e6:
                return None
            out["findings"].append({"code": f["code"], "text": text(f.get("text"), 200), "severity": f["severity"], "fine": fine})
        try:
            out["job"] = {"start": int(job.get("start") or 0), "to": text(job.get("to"), 80)}
        except (TypeError, ValueError, OverflowError):
            return None
        return out
    return None


def now_plus(years):
    return time.time() + years * 366 * 86400


def _whole(x, lo, hi):
    n = int(x)
    if not lo <= n <= hi:
        raise ValueError
    return n


def _clean_more(p, out, text):
    from . import cdl, compliance
    kind, act = p["kind"], p.get("act")
    out.update(kind=kind, act=act)
    if kind == "licence":
        if act == "points":
            if p["code"] not in cdl.OFFENCES or not UUID.match(str(p["ref"])) or (p.get("key") and not UUID.match(str(p["key"]))):
                return None
            out.update(code=p["code"], points=_whole(p["points"], 1, 4), detail=text(p.get("detail"), 160), key=p.get("key") or "", uuid=p["ref"])
        elif act == "undo":
            if not UUID.match(str(p["ref"])):
                return None
            out["ref"] = p["ref"]
        elif act == "issue":
            out["how"] = text(p.get("how"), 80)
        elif act == "test":
            out["on"] = bool(p.get("on"))
        elif act not in ("clear", "suspend"):
            return None
    elif kind == "hos":
        if not out["abs"] or p.get("status") not in ("off", "sleeper", "on") or act not in ("status", "rest"):
            return None
        out["status"] = p["status"]
        if act == "rest":
            if out["status"] == "on":
                return None
            out["length"] = _whole(p["length"], 10, 5 * 1440)
            out["target"] = _whole(p["target"], 1, 2 ** 32) if p.get("target") else None
    elif kind == "hours":
        out["lines"] = []
        for status, a, b, sim, uuid in p["lines"][:600]:
            a, b, sim = _whole(a, -2 ** 32, 2 ** 32), _whole(b, -2 ** 32, 2 ** 32), _whole(sim, 0, 5 * 1440)
            if status not in compliance.STATUSES or not 0 < b - a <= 14 * 1440 or (sim and (not UUID.match(str(uuid)) or status not in compliance.REST)):
                return None
            out["lines"].append([status, a, b, sim, uuid if sim else ""])
    elif kind == "medical":
        out.update(_exam(p, text))
    elif kind == "record":
        out.update(_record(p, text))
    elif kind == "gone":
        if p["table"] not in RECORDS and p["table"] != "medical_exams" or not UUID.match(str(p["ref"])):
            return None
        out.update(table=p["table"], ref=p["ref"])
    elif kind == "work":
        from . import maint_schedule
        refs = p["refs"][:REFS]
        if (not refs or not all(UUID.match(str(r)) for r in refs) or p["status"] not in ("open", "in_progress", "done", "cancelled")
                or p["job_type"] not in maint_schedule.TYPES or not text(p["work"], 80)):
            return None
        out.update(refs=refs, status=p["status"], job_type=p["job_type"], work=text(p["work"], 80), notes=text(p.get("notes"), 300), failed=p.get("failed") is True)
        r = p.get("trailer")
        out["trailer"] = {k: text(r.get(k), 80) for k in ("id", "plate", "brand", "name")} if r else None
        for key, top in (("due_odometer", 1e8), ("odometer", 1e8), ("due_date", now_plus(50))):
            out[key] = float(p.get(key) or 0)
            if not 0 <= out[key] <= top:
                return None
    elif kind == "xp":
        out.update(amount=_whole(p["amount"], -20000, 20000), key=text(p.get("key"), 300))
    else:
        out["xp"] = _whole(p.get("xp") or 0, 0, 10 ** 9)
        out["records"] = [dict(_record(r, text), uuid=r["uuid"]) for r in (p.get("records") or [])[:200] if UUID.match(str(r.get("uuid")))]
        s, m = p.get("licence"), p.get("medical")
        out["licence"] = out["medical"] = None
        if s:
            if s["status"] not in ("none", "valid", "suspended"):
                return None
            out["licence"] = {"status": s["status"], "used": _whole(s["used"], 0, cdl.MAX_POINTS), "how": text(s.get("how"), 80),
                              "tick_at": min(time.time(), float(s["tick_at"])) if s.get("tick_at") else None}
        if m:
            if not UUID.match(str(m["uuid"])):
                return None
            out["medical"] = dict(_exam(m, text), uuid=m["uuid"])
    return out


RECORDS = {"certifications": ("kind", "issued_at", "expires_at", "notes"), "training_records": ("course", "completed_at", "score", "notes"),
           "training": ("course", "taken_at", "expires_at"), "night_courses": ("course", "closed_at")}


def _record(r, text):
    """One certification, training record, paid course or passed night school course, checked field by field."""
    from . import drivers, nightschool, training
    table, row, now = r["table"], {}, time.time()
    for col in RECORDS[table]:
        v = r["row"].get(col)
        if col in ("notes", "kind", "course"):
            row[col] = text(v, 200)
        elif v is None and col in ("score", "expires_at"):
            row[col] = None
        else:
            row[col] = float(v)
            if not 0 <= row[col] <= (100 if col == "score" else now + 50 * 366 * 86400):
                raise ValueError
    known = {"certifications": drivers.CERT_KINDS, "training": training.COURSES, "night_courses": nightschool.COURSES}.get(table)
    name = row.get("kind") or row.get("course")
    if not name or (known and name not in known) or (table == "training" and row["expires_at"] is None):
        raise ValueError
    return {"table": table, "row": row}


def _exam(m, text):
    return {"left": _whole(m["left"], 1, 3650 * 1440), "exam_date": min(time.time(), max(0.0, float(m["exam_date"]))),
            "examiner": text(m.get("examiner"), 80), "result": text(m.get("result"), 80)}


def state(uid, own=False):
    """This driver's licence and medical card here, for when their companies are first linked. own: this is their own copy
    (they're the Owner), where an exam or licence they typed in for themselves counts for nobody else."""
    from . import cdl, drivers, medcard
    c = next((m for m in drivers.get_medicals(uid) if m["left_min"] >= 1 and (not own or m["examiner"] == medcard.CLINIC or m["link_from"])), None)
    if c and not c["link_uuid"]:
        c["link_uuid"] = new_id()
        db.ex("UPDATE medical_exams SET link_uuid=? WHERE id=?", (c["link_uuid"], c["id"]))
    return {"licence": cdl.linked_state(uid, own) if accepts("licence") else None, "company": (db.setting("company_name") or "")[:60],
            "src": source(), "medical": {"uuid": c["link_uuid"], "left": int(c["left_min"]), "exam_date": c["exam_date"],
                                         "examiner": c["examiner"], "result": c["result"]} if c and accepts("medical") else None,
            "xp": db.val("SELECT xp FROM users WHERE id=?", (uid,), 0) if accepts("xp") else 0,
            "records": _records(uid, own) if accepts("record") else []}


def _records(uid, own=False):
    out = []
    for table in RECORDS:
        typed = table in ("certifications", "training_records")
        for r in db.q(f"SELECT * FROM {table} WHERE user_id=?" + (" AND status='passed'" if table == "night_courses" else ""), (uid,)):  # nosec B608  # fixed names
            if not (own and typed and not r["link_from"]):
                out.append(_as_record(table, r))
    return out[-200:]


def _as_record(table, r):
    if not r["link_uuid"]:
        r["link_uuid"] = new_id()
        db.ex(f"UPDATE {table} SET link_uuid=? WHERE id=?", (r["link_uuid"], r["id"]))  # nosec B608  # fixed names
    return {"table": table, "uuid": r["link_uuid"], "row": {c: r[c] for c in RECORDS[table]}}


def share_record(uid, table, rid):
    """A certificate, record or passed course was just added here: the driver's other companies get it too."""
    if is_linked(uid):
        d = _as_record(table, db.one(f"SELECT * FROM {table} WHERE id=?", (rid,)))  # nosec B608  # fixed names
        share(uid, "record", d["uuid"], None, "ats", None, table=table, row=d["row"])


def share_gone(uid, table, rid):
    r = db.one(f"SELECT link_uuid, link_from FROM {table} WHERE id=? AND user_id=?", (rid, uid))  # nosec B608  # fixed names
    if r and r["link_uuid"] and not r["link_from"]:             # only the company it's from takes it back everywhere
        share(uid, "gone", new_id(), None, "ats", None, table=table, ref=r["link_uuid"])


def _take_record(uid, r, company):
    table, row = r["table"], r["row"]
    if db.val(f"SELECT 1 FROM {table} WHERE user_id=? AND link_uuid=?", (uid, r["uuid"])):  # nosec B608  # fixed names
        return
    same = " AND ".join(f"{c} IS ?" for c in RECORDS[table] if c != "notes")
    if db.val(f"SELECT 1 FROM {table} WHERE user_id=? AND {same}", (uid, *(v for c, v in row.items() if c != "notes"))):  # nosec B608
        return                                                  # typed in by hand in both
    now, extra = time.time(), {}
    if table == "night_courses":
        mine = db.one("SELECT id, status FROM night_courses WHERE user_id=? AND course=? AND status IN ('studying','passed')", (uid, row["course"]))
        if mine:
            if mine["status"] == "studying":
                db.update("night_courses", mine["id"], status="passed", closed_at=now, link_uuid=r["uuid"], link_from=company)
            return
        extra = {"price": 0, "seed": "", "status": "passed", "started_at": row["closed_at"], "ends_at": row["closed_at"]}
    elif table == "training":
        extra = {"cost": 0}
    else:
        extra = {"created_at": now}
    db.insert(table, user_id=uid, link_uuid=r["uuid"], link_from=company, **row, **extra)


# ---- XP: a load or an achievement has the same key in every company, and counts once, for the most any of them gives
def _keyed(uid, key, amount):
    """How much of `amount` is still to be added for this key."""
    had = db.val("SELECT amount FROM link_xp WHERE user_id=? AND key=?", (uid, key), 0) or 0
    if amount > had:
        db.ex("INSERT INTO link_xp(user_id, key, amount, at) VALUES (?,?,?,?) ON CONFLICT(user_id, key) DO UPDATE SET amount=excluded.amount",
              (uid, key, amount, time.time()))
    return max(0, amount - had)


def earned(uid, amount, key=None):
    """XP was just given here: tell the driver's other companies. Returns how much of it is new for this one."""
    if not is_linked(uid) or not accepts("xp"):
        return amount
    if not key:
        # a prize of this company. In their own one-driver company a driver wins every one of them, so those stay there
        if db.val("SELECT role FROM users WHERE id=?", (uid,)) != "owner":
            share(uid, "xp", new_id(), None, "ats", None, amount=amount)
        return amount
    share(uid, "xp", new_id(), None, "ats", None, amount=amount, key=key)
    with _taking:
        return _keyed(uid, key, amount)


def _give_xp(uid, amount):
    from . import economy
    if not amount:
        return
    was = db.val("SELECT xp FROM users WHERE id=?", (uid,), 0)
    db.ex("UPDATE users SET xp=MAX(0, xp+?) WHERE id=?", (amount, uid))
    lv = economy.level_for(was + amount)
    if lv > economy.level_for(was):
        db.notify(uid, f"Level up! You reached level {lv} ({economy.rank_for(lv)['name']}).", "/profile", "success")


def _take_exam(uid, m, company):
    from . import drivers
    if not accepts("medical") or db.val("SELECT 1 FROM medical_exams WHERE user_id=? AND link_uuid=?", (uid, m["uuid"])):
        return
    drivers.add_medical(uid, m["exam_date"], time.time() + m["left"] * 60, m["examiner"], m["result"], link=(m["uuid"], company))


def _take_more(uid, p):
    """The kinds that aren't a report of their own: the licence, the logbook, a medical card, and the first exchange."""
    from . import cdl, compliance
    from .telemetry.service import HUB
    kind = p["kind"]
    if kind == "state":
        if p["licence"] and accepts("licence") and cdl.enabled():
            cdl.linked_merge(uid, p["licence"], p["company"])
        if p["medical"]:
            _take_exam(uid, p["medical"], p["company"])
        if accepts("record"):
            for r in p["records"]:
                _take_record(uid, r, p["company"])
        if accepts("xp"):                               # both counted the same loads until now: the higher total, not the sum
            _give_xp(uid, max(0, p["xp"] - (db.val("SELECT xp FROM users WHERE id=?", (uid,), 0) or 0)))
        return "saved"
    if not accepts(kind) or (kind == "licence" and not cdl.enabled()) or (kind in ("hos", "hours") and db.setting("hos_enabled") != "1"):
        return "off"
    if kind == "work":
        return _take_work(uid, p)
    if kind == "licence":
        cdl.linked_act(uid, p)
    elif kind == "medical":
        _take_exam(uid, p, p["company"])
    elif kind == "record":
        _take_record(uid, p, p["company"])
    elif kind == "gone":
        db.ex(f"DELETE FROM {p['table']} WHERE user_id=? AND link_uuid=? AND link_from=?", (uid, p["ref"], p["company"]))  # nosec B608  # fixed names
    elif kind == "xp":
        _give_xp(uid, _keyed(uid, p["key"], p["amount"]) if p["key"] else p["amount"])
    elif kind == "hours":
        compliance.fill_gaps(uid, p["game"], p["lines"], p["company"])
    elif p["act"] == "rest":
        compliance.add_rest(uid, p["game"], p["status"], p["abs"], p["length"], p["length"], p["uuid"], p["company"], p["target"])
    else:
        gm, last = compliance.to_log(uid, p["game"], p["abs"]), compliance.last_game_min(uid, p["game"])
        if last is not None and last < gm - 5:              # it missed what came before: that arrives with the hours
            db.insert("hos_logs", user_id=uid, status=p["status"], start_min=gm, end_min=gm, auto=0, note=f"Set in {p['company']}",
                      created_at=time.time(), game=p["game"], link_from=p["company"])
            HUB.tracker(uid).hos.status = None
        elif last is None or last <= gm + 5:                # nothing newer in this logbook
            compliance.set_status(uid, p["status"], max(gm, last or gm), f"Set in {p['company']}", p["game"])
            HUB.tracker(uid).hos.status = None
    return "saved"


def _take_work(uid, p):
    """A work order from another company, on a truck or trailer this company has too. Finished there: it's done here at no charge."""
    from . import maint_plans, maint_schedule
    what = "trailer" if p["trailer"] else "truck"
    tid, col = linkup.find_trailer(p["trailer"]) if p["trailer"] else _find_truck(p["truck"]), what + "_id"
    if not tid or (what == "truck" and db.val("SELECT COALESCE(quick_job,0) FROM trucks WHERE id=?", (tid,))) or not linkup.uses(uid, what, tid):
        return "off"
    new, now = p["status"], time.time()
    with maint_plans.lock:
        rows = db.q(f"SELECT * FROM work_orders WHERE {col}=? ORDER BY id DESC", (tid,))  # nosec B608  # 'truck_id' or 'trailer_id'
        w = next((r for r in rows if set(r["link_refs"].split(",")) & set(p["refs"])), None)
        if not w and new != "cancelled":            # both made one for the same work, such as two plans: they become one
            w = next((r for r in reversed(rows) if r["status"] in ("open", "in_progress") and r["link_from"] != p["company"] and r["job_type"] == p["job_type"]
                      and (p["job_type"] != "other" or r["kind"].strip().lower() == p["work"].lower())), None)
        fresh = not w
        if fresh:
            if new == "cancelled":
                return "saved"
            wid = db.insert("work_orders", **{col: tid}, job_type=p["job_type"], kind=p["work"], due_odometer=p["due_odometer"], due_date=p["due_date"],
                            notes=p["notes"], created_at=p["at"], link_refs=",".join(p["refs"]), link_from=p["company"])
            w = db.one("SELECT * FROM work_orders WHERE id=?", (wid,))
        else:
            mine = [r for r in w["link_refs"].split(",") if r]
            db.update("work_orders", w["id"], link_refs=",".join((mine + [r for r in p["refs"] if r not in mine])[:REFS]))
        name = db.one("SELECT brand, model FROM trucks WHERE id=?", (tid,)) if what == "truck" else None
        name = f"{name['brand']} {name['model']}".strip() if name else linkup._own_name(what, db.one("SELECT * FROM trailers WHERE id=?", (tid,)))
        if new == "done" and w["status"] != "done":
            maint_schedule.done_elsewhere(w, p["company"], p["odometer"], p["failed"], p["at"], uid)
            db.notify_staff(f"{p['company']} finished a work order on your {name}: {w['kind']}. You pay nothing.", "/maintenance/workorders")
        elif new == "in_progress" and w["status"] == "open":
            maint_schedule.begin(w["id"], min(now, p["at"]))
        elif new == "cancelled" and w["status"] in ("open", "in_progress") and not w["plan_id"]:       # a plan here still wants it done
            maint_schedule.cancel_work_order(w["id"], tell=False)
        if fresh and new in ("open", "in_progress"):
            db.notify_staff(f"New work order from {p['company']} for your {name}: {p['work']}.", "/maintenance/workorders")
    return "saved"


def _find_truck(t):
    """This company's own row for the truck in the report."""
    live = "status NOT IN ('sold','returned')"
    r = db.one(f"SELECT id FROM trucks WHERE game_truck_id=? AND plate=? AND {live}", (t["id"], t["plate"])) if t["id"] else None  # nosec B608
    if not r and t["plate"]:
        same = db.q(f"SELECT id FROM trucks WHERE plate=? AND lower(brand)=lower(?) AND {live}", (t["plate"], t["brand"]))  # nosec B608
        r = same[0] if len(same) == 1 else None
    return r["id"] if r else None


def take(uid, p, link=None):
    """Save another company's report for this driver here. Returns 'saved', 'have' (already), 'off' (this company wants
    its own), 'wait' (the truck isn't known here yet: try again in a moment) or 'bad'. link: the joined company it's from."""
    if isinstance(p, dict) and p.get("kind") in linkup.KINDS:       # these have locks of their own, some of them the bank's
        p = _clean(p)
        if not p:
            return "bad"
        if db.val("SELECT 1 FROM link_seen WHERE uuid=?", (p["uuid"],)):
            return "have"
        got = linkup.take(uid, p, link)
        db.ex("INSERT OR IGNORE INTO link_seen(uuid, at) VALUES (?,?)", (p["uuid"], time.time()))
        return got
    if isinstance(p, dict) and p.get("kind") == "job":              # so does a load
        p = _clean(p)
        return offloads.take(uid, p) if p else "bad"
    with _taking:                                   # one at a time: the same thing can arrive twice at once
        return _take(uid, p)


def _take(uid, p):
    from . import compliance
    from .telemetry.service import HUB
    p = _clean(p)
    if not p:
        return "bad"
    if p["kind"] not in ("dvir", "roadside"):
        mark = p["uuid"]
        if db.val("SELECT 1 FROM link_seen WHERE uuid=?", (mark,)):
            return "have"
        got = _take_more(uid, p)
        db.ex("INSERT OR IGNORE INTO link_seen(uuid, at) VALUES (?,?)", (mark, time.time()))
        return got
    table = "dvirs" if p["kind"] == "dvir" else "inspections"
    if db.val(f"SELECT 1 FROM {table} WHERE link_uuid=?", (p["uuid"],)):  # nosec B608  # fixed names
        return "have"
    if not accepts(p["kind"]) or db.setting("dvir_required" if p["kind"] == "dvir" else "inspections_enabled") != "1":
        return "off"
    age = time.time() - p["at"]
    tid = _find_truck(p["truck"])
    if not tid and p["truck"]["id"] and age < 120 and db.setting("auto_create_trucks") == "1":
        return "wait"                               # its first telemetry adds the truck
    gm = compliance.to_log(uid, p["game"], p["abs"]) if p["abs"] else None
    if gm is None and age < FRESH:
        gm = compliance.last_game_min(uid, p["game"])
    if p["kind"] == "dvir":
        compliance.save_dvir(uid, p["trip"], p["game"], p["items"], tid, gm, link=(p["uuid"], p["company"]), at=p["at"])
        compliance.forgive_pretrip(uid, p["game"])
        return "saved"
    j = db.one("SELECT id FROM jobs WHERE user_id=? AND COALESCE(game,'ats')=? AND game_time_start=? AND destination_city=? "
               "ORDER BY id DESC LIMIT 1", (uid, p["game"], p["job"]["start"], p["job"]["to"])) if p["job"]["start"] else None
    jid = j["id"] if j else None
    if jid and db.val("SELECT 1 FROM inspections WHERE job_id=?", (jid,)):
        return "have"                           # this company's inspector was first on this load
    tr = HUB.trackers.get(uid)
    if tr and jid and tr.job_id == jid:
        tr.inspect_at = None                    # one stop per load
    compliance.settle_inspection(uid, p["game"], gm, p["level"], compliance.own_fines(p["findings"], uid, jid, p["game"]),
                                 jid, tid, p["where"], link=(p["uuid"], p["company"]), at=p["at"])
    return "saved"


# ------------------------------------------------------------------------------------------------ the driver's PC: worker
def poke(link_id, wait=0):
    """That company said it holds something for this PC's driver."""
    with _lock:
        _fetch.setdefault(link_id, time.time() + wait)
    _wake.set()


def _call(relay, e, method, path, data=None):
    for again in (False, True):
        if again or not e.get("token"):
            relay._hello(e)                         # not known yet (that PC was off when joining), or changed there
        r = relay.call(e, method, path, [("Content-Type", "application/json"), ("X-Agent-Token", e.get("token") or "")],
                       json.dumps(data).encode() if data is not None else b"")
        if r["s"] != 401:
            break
    return r["s"], json.loads(r["b"]) if r["s"] in (200, 409) else {}


def _collect_from(relay, e, joined):
    from .telemetry.service import local_user
    st, d = _call(relay, e, "GET", "/relay/linked")
    if st != 200:
        return
    done, uid = [], local_user()
    for p in d.get("items") or []:
        c = _clean(p)
        if c:
            for o in joined:
                if o["link_id"] != e["link_id"] and c["kind"] not in linkup.DIRECT:
                    _queue("send", o["link_id"], p)
            got = take(uid, p, e["link_id"]) if uid and db.setting("initialized") == "1" else "off"
            if got == "wait":
                poke(e["link_id"], RETRY)
                continue
        done.append(str(p.get("uuid", ""))[:40] if isinstance(p, dict) else "")
    if done:
        _call(relay, e, "POST", "/relay/linked/ack", {"uuids": done})


def pump(now=None):
    """One round: collect what companies hold for this driver, then send what is due. Returns how many were delivered."""
    from . import licensing, relay
    now = now or time.time()
    try:
        linkup.sync(now)
    except Exception:  # noqa: BLE001  # inspections still go out
        log.exception("what linked companies share could not be lined up")
    joined = relay.load()["joined"]
    by = {e["link_id"]: e for e in joined}
    with _lock:
        due = [k for k, t in _fetch.items() if t <= now]
        for k in due:
            del _fetch[k]
    for lid in due:
        if lid in by:
            try:
                _collect_from(relay, by[lid], joined)
            except relay.Ended:
                relay.drop_ended(by[lid])
            except (relay.Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError) as ex:
                log.info("couldn't collect from %s: %s", by[lid].get("company"), ex)
                poke(lid, RETRY)
    db.ex("DELETE FROM link_reports WHERE created_at<? AND (created_at<? OR payload NOT LIKE ?)",
          (now - KEEP, now - offloads.KEEP, '%"kind": "job"%'))
    db.ex("DELETE FROM link_seen WHERE at<?", (now - offloads.KEEP - 86400,))
    sent, offline = 0, set()
    for r in db.q("SELECT * FROM link_reports WHERE side='send' AND next_at<=? ORDER BY id LIMIT 50", (now,)):
        e = by.get(r["link_id"])
        if not e:
            db.ex("DELETE FROM link_reports WHERE id=?", (r["id"],))        # left that company
            continue
        if e["link_id"] in offline:
            continue
        wait, note = RETRY, "offline"
        if sent:
            time.sleep(PACE)
        try:
            st, d = _call(relay, e, "POST", "/relay/linked", json.loads(r["payload"]))
            if st == 200:
                db.ex("DELETE FROM link_reports WHERE id=?", (r["id"],))
                sent += 1
                log.info("inspection %s to %s: %s", r["uuid"][:8], e.get("company"), d.get("result"))
                continue
            if st not in (401, 409):
                wait, note = 3600 if '"kind": "job"' in r["payload"] else RETRY_LATER, "refused"
            else:
                note = ""
        except relay.Ended:
            relay.drop_ended(e)
            db.ex("DELETE FROM link_reports WHERE side='send' AND link_id=?", (e["link_id"],))
            offline.add(e["link_id"])
            continue
        except (relay.Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError) as ex:
            log.info("%s can't be reached: %s", e.get("company"), ex)
            offline.add(e["link_id"])
            if now - r["created_at"] > 1800:
                wait = 60
        db.ex("UPDATE link_reports SET next_at=?, note=? WHERE side='send' AND link_id=? AND (id=? OR ?='offline')",
              (now + wait, note, e["link_id"], r["id"], note))
    if joined and db.setting("initialized") == "1":
        _first_contact(relay, licensing, joined, now)
        _send_hours(relay, licensing, joined, now)
    return sent


def _row(link_id):
    db.ex("INSERT OR IGNORE INTO link_state(link_id) VALUES (?)", (link_id,))
    return db.one("SELECT * FROM link_state WHERE link_id=?", (link_id,))


def _first_contact(relay, licensing, joined, now):
    """A company joined since the last look: every company, this one too, hears of the licence and medical card in the others."""
    from .telemetry.service import local_user
    fresh = [e for e in joined if _row(e["link_id"])["synced"] != DONE and _row(e["link_id"])["next_at"] <= now]
    never = {e["link_id"] for e in fresh if not _row(e["link_id"])["synced"]}
    uid = local_user()
    if not fresh or not uid:
        return
    states, new = [(None, state(uid, own=True))], []
    for e in joined:
        try:
            st, d = _call(relay, e, "GET", "/relay/linked/state")
            if st == 200:
                states.append((e, d))
                new += [e] if e in fresh else []
                continue
            wait = RETRY_LATER
        except relay.Ended:
            relay.drop_ended(e)
            continue
        except (relay.Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError):
            wait = 60
        db.ex("UPDATE link_state SET next_at=? WHERE link_id=?", (now + wait, e["link_id"]))
    if not new:
        return
    for to, _s in states:
        for frm, s in states:
            if (to is None) == (frm is None) and to is frm or not isinstance(s, dict):
                continue
            p = {"v": 1, "kind": "state", "uuid": new_id(), "at": time.time(), "game": "ats", "company": s.get("company"), "src": s.get("src"),
                 "licence": s.get("licence"), "medical": s.get("medical"), "xp": s.get("xp") if {to and to["link_id"], frm and frm["link_id"]} & never else 0,
                 "records": s.get("records")}
            if to is None:
                take(uid, p)
            else:
                _queue("send", to["link_id"], p)
    for e in new:                                   # a company that has licences off is asked again later: it may turn them on
        on = next(s for x, s in states if x is e).get("licence")
        db.ex("UPDATE link_state SET synced=?, next_at=? WHERE link_id=?", (DONE if on else PART, now + 6 * 3600, e["link_id"]))
    _wake.set()


def _send_hours(relay, licensing, joined, now):
    """Every couple of minutes: the new lines of the logbook on this PC, which sees all the driving. A company only takes
    what its own logbook is missing."""
    from . import compliance
    from .telemetry.service import local_user
    uid = local_user()
    if not uid or db.setting("hos_enabled") != "1" or not accepts("hos"):
        return
    for e in joined:
        r = _row(e["link_id"])
        if now - r["hours_at"] < 120:
            continue
        sent, done = json.loads(r["hours"]), {}
        try:
            for game in ("ats", "ets2"):
                lines = compliance.raw_lines(uid, game)
                top = max((x[2] for x in lines), default=0)
                since = sent.get(game, -2 ** 40)
                if top < since - 60:
                    since = -2 ** 40                         # another profile or an older save: its clock is behind
                new = [x for x in lines if x[2] > since][-600:]
                if not new:
                    continue
                p = {"v": 1, "kind": "hours", "uuid": new_id(), "at": time.time(), "game": game, "company": (db.setting("company_name") or "")[:60],
                     "src": source(), "lines": new}
                st, _d = _call(relay, e, "POST", "/relay/linked", p)
                if st == 200:
                    done[game] = top
        except relay.Ended:
            relay.drop_ended(e)
            continue
        except (relay.Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError):
            pass
        db.ex("UPDATE link_state SET hours=?, hours_at=? WHERE link_id=?", (json.dumps(dict(sent, **done)), now, e["link_id"]))


def status(uid, kind="dvir"):
    """For the driver's pages: the other companies this goes to, and which ones it still waits for. None: nobody."""
    from . import relay
    from .telemetry.service import local_user
    if uid != local_user() or not accepts(kind):
        return None
    joined = relay.load()["joined"]
    if not joined:
        return None
    wait = {r["link_id"]: r["note"] for r in db.q("SELECT link_id, MAX(note) note FROM link_reports WHERE side='send' " + " AND payload NOT LIKE ?" * (1 + len(linkup.KINDS)) + " GROUP BY link_id", [f'%"kind": "{k}"%' for k in ("work", *linkup.KINDS)])}  # nosec B608  # only ? marks
    return [{"company": e.get("company") or "", "waiting": e["link_id"] in wait, "note": wait.get(e["link_id"], "")} for e in joined]


def start(app):
    if _started[0]:
        return
    _started[0] = True

    def loop():
        while True:
            _wake.wait(5)
            _wake.clear()
            try:
                with app.app_context():
                    pump()
            except Exception:  # noqa: BLE001  # try again next round
                log.exception("sending inspections to the driver's other companies failed")
                time.sleep(5)
    threading.Thread(target=loop, daemon=True, name="linked-inspections").start()
