"""Loads driven while a company's PC was off (2.2.72), for drivers who joined it with a code.

A company's own tracker only sees a load while its PC is on. The driver's PC tracks every load for the driver's own
company, so when one ends there, the whole record (route, times, pay, damage, every toll, fine and fill-up) goes into
linked.py's queue for each company they joined, and waits there until that company answers.

The company decides what is new to it: a load it saw to the end is left alone, one it saw a part of is completed, one
it never saw is added. Tolls, fines and fill-ups it has already booked are not booked again. From there the load goes
through the same checks, holds and pay as a live one (telemetry/service.py)."""
import logging
import re
import threading
import time

from . import db

log = logging.getLogger("fmpro.linked")

KEEP = 30 * 86400              # a load that can't be delivered to the company is given up after this
FIRST = 45                     # seconds: the company's own tracker books what it saw before the record arrives
ROAD = ("fine", "toll", "ferry", "train")
TEXT = ("source_city", "source_company", "destination_city", "destination_company", "cargo", "cargo_id", "source_city_id",
        "destination_city_id", "market", "trailer_name")
NUMBERS = {"cargo_mass": 1e7, "unit_count": 1e5, "planned_km": 1e5, "driven_km": 2e5, "odo_start": 1e8, "odo_end": 1e8, "income": 1e8,
           "revenue": 1e8, "penalty": 1e8, "fuel_used": 1e5, "cargo_damage": 1, "truck_wear_start": 1, "truck_wear_end": 1,
           "max_speed": 1000, "avg_speed": 1000, "speeding_s": 1e7, "driving_s": 1e7, "game_xp": 1e6}
CLOCKS = ("game_time_start", "game_time_deadline", "game_time_end")
WHOLE = ("unit_count", "game_xp")
SENT_FLAGS = ("joined-late", "teleport")              # what only the driver's PC could see; the rest is worked out again here
PARTLY = {"unobserved", "odometer", "short-distance"}      # why a load seen only in part is held
_taking = threading.Lock()


# ------------------------------------------------------------------------------------------------ the driver's PC
def record(job_id):
    """A finished load as it goes to the other companies, or None when there is nothing to send."""
    from . import linked
    j = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not j or j["status"] not in ("delivered", "pending_review", "cancelled") or j["source"] != "telemetry" or not j["finished_at"]:
        return None
    have = {k: j[k] for k in (*TEXT, *NUMBERS, *CLOCKS)}
    events = [[e["kind"], e["amount"] or 0, e["detail"] or "", e["x"] or 0, e["z"] or 0, e["created_at"]] for e in
              db.q(f"SELECT * FROM job_events WHERE job_id=? AND kind IN ({','.join('?' * (len(ROAD) + 1))}) ORDER BY id LIMIT 300",  # nosec B608  # only ? marks
                   (job_id, *ROAD, "drop"))]
    fills = []
    for f in db.q("SELECT * FROM fuel_fills WHERE job_id=? ORDER BY id LIMIT 60", (job_id,)):
        at = db.one("SELECT x, z FROM job_events WHERE job_id=? AND created_at=? AND kind=?",
                    (job_id, f["t"], "refuel" if f["kind"] == "fuel" else "adblue")) or {"x": 0, "z": 0}
        fills.append([f["kind"], f["litres"], at["x"] or 0, at["z"] or 0, f["from_pct"], f["to_pct"], f["game_t"]])
    flags = [x for x in (j["flags"] or "").split(",") if x in SENT_FLAGS]
    return {"v": 1, "kind": "job", "uuid": linked.new_id(), "at": j["finished_at"], "game": j["game"] or "ats", "abs": None,
            "company": (db.setting("company_name") or "")[:60], "src": linked.source(), "truck": linked._truck(j["truck_id"]),
            "start": j["started_at"], "result": "cancelled" if j["status"] == "cancelled" else "delivered", "job": have,
            "special": bool(j["special"]), "autopark": bool(j["autopark"]), "autoload": bool(j["autoload"]), "flags": flags,
            "events": events, "fills": fills}


def share(job_id):
    """A load ended on this PC: line it up for every company joined with a code. Never breaks the tracker."""
    try:
        from . import linked, relay
        joined = relay.load()["joined"]
        if not job_id or not joined:
            return 0
        p = record(job_id)
        if not p:
            return 0
        for e in joined:
            linked._queue("send", e["link_id"], p, next_at=time.time() + FIRST)
        return len(joined)
    except Exception:  # noqa: BLE001  # sharing must never cost the driver the load itself
        log.exception("load could not be lined up for the driver's other companies")
        return 0


# ------------------------------------------------------------------------------------------------ the company
def _num(x, top, low=0.0):
    n = float(x or 0)
    if not low <= n <= top:                     # not true for NaN either
        raise ValueError
    return n


def clean(p, out, text):
    """linked._clean's part for a load: only known fields, each in range."""
    j, now = p["job"], time.time()
    if p.get("result") not in ("delivered", "cancelled"):
        return None
    job = {k: text(j.get(k), 120) for k in TEXT}
    for k, top in NUMBERS.items():
        job[k] = _num(j.get(k), top)
        if k in WHOLE:
            job[k] = int(job[k])
    for k in CLOCKS:
        job[k] = int(_num(j.get(k), 2 ** 32)) or None
    start = _num(p.get("start"), now + 86400)
    if not job["destination_city"] or not out["at"] - 30 * 86400 < start:
        return None
    out.update(kind="job", result=p["result"], job=job, start=min(start, out["at"]), special=int(p.get("special") is True),
               autopark=int(p.get("autopark") is True), autoload=int(p.get("autoload") is True),
               flags=[f for f in SENT_FLAGS if f in p["flags"]], events=[], fills=[])
    for kind, amount, detail, x, z, at in p["events"][:300]:
        if kind not in (*ROAD, "drop"):
            return None
        out["events"].append({"kind": kind, "amount": _num(amount, 1e7), "detail": text(detail, 160), "x": _num(x, 1e7, -1e7),
                              "z": _num(z, 1e7, -1e7), "at": min(out["at"], _num(at, now + 86400))})
    for kind, litres, x, z, a, b, gt in p["fills"][:60]:
        if kind not in ("fuel", "adblue"):
            return None
        out["fills"].append({"kind": kind, "litres": _num(litres, 5000), "x": _num(x, 1e7, -1e7), "z": _num(z, 1e7, -1e7),
                             "from": None if a is None else _num(a, 200), "to": None if b is None else _num(b, 200),
                             "game_t": int(_num(gt, 2 ** 32)) or None})
    return out


def _find(uid, p):
    """This company's own row for the load: ('done', row), ('part', row) or ('new', None)."""
    j = p["job"]
    if j["game_time_start"]:
        rows = db.q("SELECT * FROM jobs WHERE user_id=? AND COALESCE(game,'ats')=? AND game_time_start=? AND source='telemetry' ORDER BY id DESC",
                    (uid, p["game"], j["game_time_start"]))
    else:
        rows = db.q("SELECT * FROM jobs WHERE user_id=? AND COALESCE(game,'ats')=? AND cargo_id=? AND destination_city=? AND source_city=? "
                    "AND source='telemetry' AND ABS(started_at-?)<43200 ORDER BY id DESC",
                    (uid, p["game"], j["cargo_id"], j["destination_city"], j["source_city"], p["start"]))
    # the same load driven again from an older save ends at another time in the game
    ended = [r for r in rows if r["status"] not in ("in_progress", "abandoned")
             and (not r["game_time_end"] or not j["game_time_end"] or r["game_time_end"] == j["game_time_end"])]
    for r in ended:
        held = {f for f in (r["flags"] or "").split(",") if f} - {"joined-late"}
        if r["status"] == "pending_review" and not r["reviewed_by"] and held and held <= PARTLY and p["result"] == "delivered":
            return "part", r                    # held only because this PC missed some of the drive
        return "done", r
    still = next((r for r in rows if r["status"] in ("in_progress", "abandoned")), None)
    return ("part", still) if still else ("new", None)


def _truck_for(uid, p):
    from . import linked
    t, tid = p["truck"], linked._find_truck(p["truck"])
    quick = p["job"]["market"] == "quick_job"
    if tid or not t["id"] or db.setting("auto_create_trucks") != "1":
        return tid
    return db.insert("trucks", game_truck_id=t["id"], brand=t["brand"] or t["id"], model=t["model"] or t["id"], plate=t["plate"],
                     odometer=p["job"]["odo_end"], assigned_user_id=None if quick else uid, game=p["game"], auto_detected=1,
                     quick_job=int(quick), status="returned" if quick else "active", created_at=time.time(), last_seen=p["at"])


def _missing(have, sent, same):
    """What was sent and isn't here yet, each one here counted once."""
    left, out = list(have), []
    for s in sent:
        hit = next((h for h in left if same(h, s)), None)
        if hit is None:
            out.append(s)
        else:
            left.remove(hit)
    return out


def _book(uid, jid, p):
    """The tolls, fines, ferries and fill-ups this company hasn't booked for the load yet."""
    from . import fuel_prices
    from .telemetry import service
    have = db.q("SELECT kind, amount FROM job_events WHERE job_id=?", (jid,))
    for e in _missing(have, p["events"], lambda h, s: h["kind"] == s["kind"] and abs((h["amount"] or 0) - s["amount"]) < 0.01):
        if e["kind"] == "drop":                 # a multidrop stop's pay is part of the load's own pay
            db.insert("job_events", job_id=jid, user_id=uid, kind="drop", amount=e["amount"], detail=e["detail"], x=e["x"], z=e["z"],
                      created_at=e["at"])
        else:                                   # licence points come with the licence itself (linked.py)
            service.book_event(uid, e["kind"], e["amount"], e["detail"], jid, e["x"], e["z"], e["at"])
    have = db.q("SELECT kind, litres FROM fuel_fills WHERE job_id=?", (jid,))
    near = lambda h, s: h["kind"] == s["kind"] and abs(h["litres"] - s["litres"]) <= max(1, s["litres"] * 0.1)  # noqa: E731
    for f in _missing(have, p["fills"], near):
        fuel_prices.book(uid, f["kind"], f["litres"], p["game"], f["x"], f["z"], jid, f["from"], f["to"], f["game_t"])


def _flags(uid, old, p):
    """What to keep or add before the checks run again on the whole drive."""
    from . import cdl, medcard
    was = {f for f in (old["flags"] or "").split(",") if f} if old else set()
    keep = was & {"no-licence", "no-medical-card"}
    if not old:
        keep |= ({"no-licence"} if cdl.blocked(uid) else set()) | ({"no-medical-card"} if medcard.blocked(uid) else set())
    if "teleport" in p["flags"]:
        keep.add("teleport")
    if "joined-late" in p["flags"] and (not old or "joined-late" in was):
        keep.add("joined-late")
    return ",".join(sorted(keep))


def take(uid, p):
    """A load this driver finished, from their own PC. Returns 'saved', 'have', 'wait' (it's live here right now) or 'off'."""
    from . import bank, linked
    with _taking, bank.lock:                    # the same record can arrive twice at once, and it must be paid once
        if db.val("SELECT 1 FROM link_seen WHERE uuid=?", (p["uuid"],)):
            return "have"
        got = _take(uid, p) if linked.accepts("job") else "off"
        if got != "wait":
            db.ex("INSERT OR IGNORE INTO link_seen(uuid, at) VALUES (?,?)", (p["uuid"], time.time()))
        return got


def _take(uid, p):
    from . import contracts, economy, job_finish
    from .telemetry import service
    what, old = _find(uid, p)
    if what == "done":
        return "have"
    if old and job_finish.still_running(old):
        return "wait"
    now, j = time.time(), dict(p["job"])
    if old:
        job_finish._release(old)
    tid = old["truck_id"] if old and old["truck_id"] else _truck_for(uid, p)
    row = {k: v for k, v in j.items() if k not in ("penalty", "revenue")}
    row.update(truck_id=tid, flags=_flags(uid, old, p), started_at=min(p["start"], old["started_at"]) if old else p["start"], finished_at=p["at"],
               special=p["special"], autopark=p["autopark"], autoload=p["autoload"], came_in=now, status="in_progress")
    light = None
    if old:
        jid = old["id"]
        db.update("jobs", jid, **row)
        contract = old["contract_id"]
    else:
        c = service.find_contract(uid, dict(j, game=p["game"]), before=p["start"]) if p["result"] == "delivered" else None
        light, c = (c, None) if c and not c["heavy_enough"] else (None, c)
        contract = c["id"] if c else None
        jid = db.insert("jobs", user_id=uid, source="telemetry", game=p["game"], contract_id=contract, **row)
        db.insert("job_events", job_id=jid, user_id=uid, kind="started", detail=f"{j['cargo']} {j['source_city']} → {j['destination_city']}", created_at=p["start"])
    _book(uid, jid, p)
    name = economy.user_name(uid)
    if p["result"] == "cancelled":
        db.update("jobs", jid, status="cancelled", penalty=j["penalty"])
        service.book_cancel(jid, uid, j["penalty"], p["at"])
        job_finish._hand_back(dict(row, id=jid), now)
        log.info("driver #%s: load #%s was cancelled while this PC was off", uid, jid)
        return "saved"
    db.update("jobs", jid, status="delivered", revenue=j["revenue"])
    if not db.val("SELECT 1 FROM job_events WHERE job_id=? AND kind='delivered'", (jid,)):
        db.insert("job_events", job_id=jid, user_id=uid, kind="delivered", amount=j["revenue"], detail="Delivered. Sent in later by the driver's PC",
                  created_at=p["at"])
    if contract:                                # only if nobody else has taken or finished it since
        db.ex("UPDATE contracts SET status='completed', completed_at=?, job_id=?, assigned_user_id=? WHERE id=? AND (job_id=? OR job_id IS NULL) "
              "AND status IN ('open','assigned')", (p["at"], jid, uid, contract, jid))
        if not db.val("SELECT 1 FROM contracts WHERE id=? AND job_id=?", (contract, jid)):
            db.update("jobs", jid, contract_id=None)
    if light:
        contracts.too_light(light, jid, uid, j["cargo_mass"])
    problems = service.check_load(jid, j["avg_speed"] * j["driving_s"] / 3600, j["driven_km"])
    hold = db.setting("jobs_link_hold") == "1"
    held = bool(problems) or hold or db.setting("agent_jobs_need_approval") == "1"
    if not (old and old["status"] == "pending_review" and held):        # its managers were told already
        service.pay_or_hold(jid, uid, problems, held, "driven while this PC was off" if hold else "remote driver")
    else:
        db.update("jobs", jid, status="pending_review")
    job_finish._hand_back(dict(row, id=jid), now)
    if not held:
        for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
            db.notify(m["id"], f"{name} delivered {j['cargo']} to {j['destination_city']} while this PC couldn't see it. Load #{jid} has now come in and is paid.",
                      f"/jobs/{jid}", "success")
    log.info("driver #%s: load #%s (%s, %s -> %s) came in from the driver's PC: %s%s", uid, jid, j["cargo"], j["source_city"],
             j["destination_city"], "completed" if old else "added", ", held for review" if held else ", paid")
    return "saved"
