"""Finish a load by hand: delivered in the game, but the app still shows it in progress (the app or the game was
closed on the results screen, the telemetry dropped out, another PC...).

The pay and distance come from the driver's save when the delivery is in its profit log: then it's paid like any
tracked delivery. Otherwise the driver says what the game paid, and a manager approves it before it's paid. A manager
finishing it is paid at once."""
import logging
import re
import time
import unicodedata

from flask import current_app

from . import db, economy, savegame, savemoney

log = logging.getLogger(__name__)

LOG_UNITS = {"economy", "player", "driver_player", "profit_log", "profit_log_entry"}


def _key(s):
    """'Dodge City' / 'dodge_city' / 'city.dodge_city' / 'München' -> 'dodgecity' / 'munchen'."""
    s = unicodedata.normalize("NFKD", str(s or "").split(".")[-1]).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def player_log(text):
    """The player's own profit log in a save: [{revenue, distance, on_job, cargo, from, to, day}], tokens as keys."""
    units = savemoney.parse_units(text, LOG_UNITS)
    econ = next((f for t, f in units.values() if t == "economy"), None)
    if econ is None:
        return []
    player = units.get(econ.get("player"), ("", {}))[1]
    for did in savemoney.arr(player, "drivers"):
        typ, df = units.get(did, ("", {})) if did and did != "null" else ("", {})
        if typ != "driver_player":
            continue
        lg = units.get(df.get("profit_log"), ("", {}))[1]
        out = []
        for eid in savemoney.arr(lg, "stats_data"):
            e = units.get(eid, ("", {}))[1]
            if e:
                out.append({"revenue": savemoney.num(e.get("revenue")), "distance": savemoney.num(e.get("distance")),
                            "on_job": (e.get("distance_on_job") or "").strip() == "true",
                            "cargo": _key((e.get("cargo") or "").strip().strip('"')),
                            "from": _key((e.get("source_city") or "").strip().strip('"')),
                            "to": _key((e.get("destination_city") or "").strip().strip('"')),
                            "day": savemoney.num(e.get("timestamp_day"))})
        return out
    return []


def _city_keys(game, name):
    """Every way the save may name a city: its game id (from the bundled list) and its name."""
    keys = {_key(name)}
    try:
        from .nextload import _lists
        keys |= {_key(c["id"]) for c in _lists()[0].get("cities", {}).get(game, [])
                 if (c.get("name") or "").lower() == (name or "").lower()}
    except Exception:  # nosec B110  # noqa: BLE001  # without the list the name alone is matched
        pass
    return keys - {""}


def match(job, entries):
    """The delivery in the save's log that is this job: {"revenue", "km" (None when the log has no distance), "day"},
    or None. Same cargo, pickup and destination city, paid on or after the day the job started."""
    cargo = {_key(job["cargo_id"]), _key(job["cargo"])} - {""}
    src, dst = _city_keys(job["game"], job["source_city"]), _city_keys(job["game"], job["destination_city"])
    if not src or not dst:
        return None
    start = int(job["game_time_start"]) // 1440 - 1 if job["game_time_start"] else None

    def same(e):
        return e["from"] in src and e["to"] in dst and (not cargo or not e["cargo"] or e["cargo"] in cargo)

    paid = [e for e in entries if e["revenue"] > 0 and same(e) and (start is None or e["day"] >= start)]
    if not paid:
        return None
    pay = max(paid, key=lambda e: e["day"])          # the newest; the last in the log on the same day
    pay = [e for e in paid if e["day"] == pay["day"]][-1]
    km = sum(e["distance"] for e in entries if same(e) and e["on_job"] and e["distance"] > 0
             and (start is None or start <= e["day"]) and e["day"] <= pay["day"])
    return {"revenue": float(pay["revenue"]), "km": float(km) or None, "day": int(pay["day"]), "n": len(paid)}


def save_for(job, local):
    """The newest save of the driver's linked profile (the company's for the owner). On the PC the game runs on, for
    the driver's own job, the newest profile there when nothing is linked. None when there's none."""
    owner = db.val("SELECT role FROM users WHERE id=?", (job["user_id"],)) == "owner"
    link = next((l for l in savemoney.links() if l["game"] == job["game"] and
                 (l["user_id"] == job["user_id"] or (owner and l["account"] == "company"))), None)
    pdir = link["profile"] if link else ""
    if not pdir and local:
        profs = savemoney.profiles(job["game"], current_app.config.get("SAVE_DIRS"))
        pdir = profs[0]["dir"] if profs else ""
    return savemoney.newest_save(pdir) if pdir else None


def _read_log(s, cache=None):
    """The player's profit log in save s (cached by path and time when a cache dict is given)."""
    key = (s["path"], s["mtime"])
    if cache is not None and key in cache:
        return cache[key]
    entries = player_log(savegame.read_sii(s["path"], binary=True, units=LOG_UNITS))
    if cache is not None:
        cache[key] = entries
    return entries


def lookup(job, local, cache=None):
    """(match or None, the save looked at or None). A save that can't be read counts as no match."""
    s = save_for(job, local)
    if not s:
        return None, None
    try:
        m = match(job, _read_log(s, cache))
        if m and job["status"] == "abandoned" and m["n"] <= _taken(job):
            m = None                                 # a later load of the same run already took that pay
        return m, s
    except Exception:  # noqa: BLE001  # a damaged or locked save just means typing the pay in
        log.info("finish by hand: couldn't read %s", s["path"], exc_info=True)
        return None, s


def still_running(job):
    """The game is running this very load right now (live telemetry): then it's delivered in the game, not here."""
    from .telemetry.service import HUB
    e = HUB.get(job["user_id"])
    f = (e["frame"].get("values") or {}) if e else {}
    return bool(f.get("on_job")) and f.get("game") == job["game"] and bool(job["game_time_start"]) \
        and f.get("job_starting_time") == job["game_time_start"]


def _release(job):
    """The tracker lets go of the load, so a late result from the game can't book it a second time."""
    from .telemetry.service import HUB
    t = HUB.trackers.get(job["user_id"])
    if t:
        with t.lock:
            if t.job_id == job["id"]:
                t.job_id, t.off_job_since = None, None


def _hand_back(job, now):
    """A quick job's truck goes back to the game, as when the tracker sees the load end."""
    if job["truck_id"] and db.val("SELECT quick_job FROM trucks WHERE id=? AND status NOT IN ('sold','returned')",
                                  (job["truck_id"],)):
        db.update("trucks", job["truck_id"], status="returned", assigned_user_id=None, last_seen=now)


def deliver(jid, by, manager, revenue, km, from_save, auto=False, reopen=False):
    """Mark an in-progress load delivered. revenue/km: what it paid and how far it went (km None keeps what the
    tracker saw, else the planned distance). Paid at once when a manager does it or the pay came from the save
    (unless every job needs approval, or the pay is far above the offer); otherwise held for a manager.
    auto: the app found it in the save by itself (by is None then). reopen: the load may also be one the tracker
    closed as abandoned (it lost sight of it) that the save shows was delivered.
    Returns "paid", "held", or None when the load isn't in progress (any more)."""
    from . import bank
    ok = ("in_progress", "abandoned") if reopen else ("in_progress",)
    _FOUND.clear()                          # what the save still owes has changed
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j or j["status"] not in ok:
        return None
    _release(j)
    now = time.time()
    with bank.lock:                         # a double click must not pay it twice
        if db.val("SELECT status FROM jobs WHERE id=?", (jid,)) not in ok:
            return None
        if km is None:
            km = j["driven_km"] or j["planned_km"] or 0
        from . import multidrop
        too_much = bool(j["income"]) and revenue > j["income"] * 2 + 1000
        if from_save:                       # the save's delivery is the last stop; the ones before were paid on the way
            revenue += multidrop.paid(jid)
        db.update("jobs", jid, status="delivered", revenue=round(revenue, 2), driven_km=round(km, 2),
                  finished_at=now, reviewed_by=by if manager else None)
        who = economy.user_name(by)
        if auto and j["status"] == "abandoned":
            detail = "Found delivered in the save after it was closed as abandoned"
        elif j["status"] == "abandoned":
            detail = f"Marked delivered by {who} from the save, after it was closed as abandoned"
        elif auto:
            detail = "Found delivered in the save (the app missed the delivery)"
        else:
            detail = f"Marked delivered by {who} (pay from the save)" if from_save else f"Marked delivered by {who}"
        db.insert("job_events", job_id=jid, user_id=j["user_id"], kind="delivered", amount=round(revenue, 2),
                  detail=detail, created_at=now)
        if j["contract_id"] and j["status"] == "abandoned":     # its contract only if nothing else took it since
            db.ex("UPDATE contracts SET status='completed', completed_at=?, job_id=? WHERE id=? "
                  "AND (job_id=? OR (job_id IS NULL AND status='open'))", (now, jid, j["contract_id"], jid))
        elif j["contract_id"]:
            db.update("contracts", j["contract_id"], status="completed", completed_at=now, job_id=jid)
        hold = not manager and (not from_save or too_much or db.setting("require_manual_approval") == "1")
        if hold:
            db.update("jobs", jid, status="pending_review",
                      flags=",".join(sorted({f for f in (j["flags"] or "").split(",") if f} | ({"revenue"} if too_much else set()))))
        else:
            economy.settle_job(jid)
    _hand_back(j, now)
    from .telemetry.service import local_user
    if from_save and j["user_id"] == local_user():
        from . import offloads
        offloads.share(jid)                 # the companies joined with a code missed this delivery too
    db.audit(by, "mark job delivered", f"#{jid}" + (" found in the save" if auto else " from the save" if from_save else ""))
    if hold:
        name = economy.user_name(j["user_id"])
        for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
            db.notify(m["id"], f"Load #{jid} by {name} was found delivered in the save and is waiting for approval."
                      if auto else f"Load #{jid} by {name} was marked delivered by hand and is waiting for approval.",
                      f"/jobs/{jid}", "warning")
        return "held"
    if auto:
        db.notify(j["user_id"], f"Load #{jid} was delivered while the app wasn't watching: it's paid from your save.",
                  f"/jobs/{jid}", "success")
    elif by != j["user_id"]:
        db.notify(j["user_id"], f"Your load #{jid} was marked delivered by {who}.", f"/jobs/{jid}", "success")
    return "paid"


def drop(jid, by):
    """It wasn't delivered: close the load without pay (no penalty: the game's is unknown). Its contract opens
    again. Returns False when the load isn't in progress (any more)."""
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j or j["status"] != "in_progress":
        return False
    from . import bank
    _release(j)
    now = time.time()
    with bank.lock:
        if db.val("SELECT status FROM jobs WHERE id=?", (jid,)) != "in_progress":
            return False
        db.update("jobs", jid, status="abandoned", finished_at=now)
    db.insert("job_events", job_id=jid, user_id=j["user_id"], kind="abandoned", amount=0,
              detail=f"Closed by {economy.user_name(by)}: not delivered", created_at=now)
    db.ex("UPDATE contracts SET status='open', job_id=NULL WHERE job_id=?", (jid,))
    _hand_back(j, now)
    db.audit(by, "close job not delivered", f"#{jid}")
    return True


def confirm_lost(jid, by):
    """A load the tracker closed as abandoned really wasn't delivered: say so in its history, so Check abandoned loads,
    the Dashboard and the save watcher stop asking about it. Returns False when it isn't such a load."""
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j or j["status"] != "abandoned" or db.val(
            "SELECT 1 FROM job_events WHERE job_id=? AND kind IN ('abandoned','cancelled')", (jid,)):
        return False
    db.insert("job_events", job_id=jid, user_id=j["user_id"], kind="abandoned", amount=0,
              detail=f"Checked by {economy.user_name(by)}: not delivered in the game", created_at=time.time())
    db.audit(by, "confirm job not delivered", f"#{jid}")
    _FOUND.clear()
    return True


# ---------------------------------------------------------------------------------- by itself, and the Dashboard
AUTO_EVERY = 60          # seconds between looks
AUTO_AFTER = 120         # a load started this recently isn't looked for yet
REOPEN_DAYS = 7          # a load the tracker closed as abandoned is looked for in the save this long
STUCK_AFTER = 3600       # the Dashboard asks about a load in progress this long (that the game isn't running now)
_auto = {"t": 0.0, "seen": {}}


def _taken(job):
    """How many of this driver's other loads of the same cargo on the same route ended on or after the day this one
    started: the game's log holds their pay too, so a match has to have more pays than these."""
    if not job["game_time_start"]:
        return 0
    since = (int(job["game_time_start"]) // 1440 - 1) * 1440
    return db.val("SELECT COUNT(*) FROM jobs WHERE user_id=? AND id!=? AND COALESCE(game,'ats')=? "
                  "AND status NOT IN ('in_progress','cancelled','abandoned') AND source_city=? AND destination_city=? "
                  "AND COALESCE(cargo_id,'')=? AND COALESCE(game_time_end, game_time_start, 0)>=?",
                  (job["user_id"], job["id"], job["game"] or "ats", job["source_city"], job["destination_city"],
                   job["cargo_id"] or "", since), 0)


def watch(force=False):
    """The telemetry loop calls this every few seconds: a load still in progress here that the game isn't running,
    whose delivery is in a save written after it started, is finished from the save (as Look in the save would). So is
    a load the tracker closed as abandoned in the last REOPEN_DAYS days (it lost sight of it: the game started another
    job, or the job vanished), but never one a person closed or the game cancelled. Once per load and save. Returns
    the ids finished. Never raises."""
    if not force and time.time() - _auto["t"] < AUTO_EVERY:
        return []
    _auto["t"] = time.time()
    done = []
    try:
        from .nextload import _APP
        from .telemetry.service import local_user
        if not _APP:
            return []
        with _APP[-1].app_context():
            here, now, cache = local_user(), time.time(), {}
            for j in db.q("SELECT * FROM jobs WHERE started_at<? AND (status='in_progress' OR (status='abandoned' "
                          "AND finished_at>? AND NOT EXISTS (SELECT 1 FROM job_events e WHERE e.job_id=jobs.id "
                          "AND e.kind IN ('abandoned','cancelled')))) ORDER BY id",
                          (now - AUTO_AFTER, now - REOPEN_DAYS * 86400)):
                if j["status"] == "in_progress" and still_running(j):
                    continue
                s = save_for(j, j["user_id"] == here)
                if not s or s["mtime"] <= j["started_at"] or _auto["seen"].get(j["id"]) == (s["path"], s["mtime"]):
                    continue
                _auto["seen"][j["id"]] = (s["path"], s["mtime"])
                try:
                    m = match(j, _read_log(s, cache))
                except Exception:  # noqa: BLE001  # a locked or damaged save: try the next one
                    log.info("finish from the save: couldn't read %s", s["path"], exc_info=True)
                    continue
                if not m or m["n"] <= _taken(j):
                    continue
                r = deliver(j["id"], None, False, m["revenue"], m["km"], True, auto=True, reopen=True)
                if r:
                    log.info("load #%s found delivered in %s: %s", j["id"], s["path"], r)
                    done.append(j["id"])
    except Exception:  # noqa: BLE001  # the telemetry loop must keep going
        log.exception("finishing loads from the save failed")
    return done


SCAN_DAYS = 90           # Check abandoned loads looks this far back
SCAN_MAX = 100           # and at most this many loads


def abandoned(uid=None):
    """Loads the tracker closed as abandoned in the last SCAN_DAYS days (newest first): the driver's own, or everyone's
    when uid is None. Never one a person closed as not delivered or the game cancelled."""
    sql = ("SELECT jobs.*, u.display_name FROM jobs JOIN users u ON u.id=jobs.user_id WHERE jobs.status='abandoned' "
           "AND jobs.finished_at>? AND NOT EXISTS (SELECT 1 FROM job_events e "
           "WHERE e.job_id=jobs.id AND e.kind IN ('abandoned','cancelled'))")
    args = [time.time() - SCAN_DAYS * 86400]
    if uid is not None:
        sql += " AND jobs.user_id=?"
        args.append(uid)
    return db.q(sql + " ORDER BY COALESCE(jobs.game_time_start, 0) DESC, jobs.id DESC LIMIT ?",
                tuple(args) + (SCAN_MAX,))


FOUND_TTL = 300                     # a found() answer is kept 5 minutes: the Logbook and Dashboard ask often
_FOUND = {}


def found(uid, local_uid, fresh=False):
    """scan(abandoned(uid), local_uid), kept for FOUND_TTL seconds while the abandoned loads stay the same (fresh:
    look again now). Any delivery forgets it."""
    key = (uid, local_uid)
    lost = abandoned(uid)
    ids = tuple(j["id"] for j in lost)
    hit = _FOUND.get(key)
    if hit and not fresh and hit[1] == ids and time.time() - hit[0] < FOUND_TTL:
        return hit[2]
    res = scan(lost, local_uid) if lost else []
    _FOUND[key] = (time.time(), ids, res)
    return res


def scan(jobs, local_uid):
    """Look for each of these abandoned loads (newest first) in its driver's save: [(job, match, save)] for those the
    save shows delivered. Two loads of the same run never share one pay: a newer one takes it first, as paying them
    in this order would. local_uid: the driver playing on this PC (None when the request isn't from it)."""
    cache, used, found = {}, {}, []
    for j in jobs:
        m, s = lookup(j, j["user_id"] == local_uid, cache)
        if not m:
            continue
        key = (j["user_id"], j["game"] or "ats", j["source_city"], j["destination_city"], j["cargo_id"] or "")
        if m["n"] <= _taken(j) + used.get(key, 0):
            continue
        used[key] = used.get(key, 0) + 1
        found.append((j, m, s))
    return found


def stuck(uid):
    """The driver's loads in progress for over STUCK_AFTER that the game isn't running right now (oldest first)."""
    rows = db.q("SELECT * FROM jobs WHERE user_id=? AND status='in_progress' AND started_at<? ORDER BY started_at",
                (uid, time.time() - STUCK_AFTER))
    return [j for j in rows if not still_running(j)]
