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
    except Exception:  # noqa: BLE001  # without the list the name alone is matched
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
    return {"revenue": float(pay["revenue"]), "km": float(km) or None, "day": int(pay["day"])}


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


def lookup(job, local):
    """(match or None, the save looked at or None). A save that can't be read counts as no match."""
    s = save_for(job, local)
    if not s:
        return None, None
    try:
        return match(job, player_log(savegame.read_sii(s["path"], binary=True, units=LOG_UNITS))), s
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


def deliver(jid, by, manager, revenue, km, from_save):
    """Mark an in-progress load delivered. revenue/km: what it paid and how far it went (km None keeps what the
    tracker saw, else the planned distance). Paid at once when a manager does it or the pay came from the save
    (unless every job needs approval, or the pay is far above the offer); otherwise held for a manager.
    Returns "paid", "held", or None when the load isn't in progress (any more)."""
    from . import bank
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j or j["status"] != "in_progress":
        return None
    _release(j)
    now = time.time()
    with bank.lock:                         # a double click must not pay it twice
        if db.val("SELECT status FROM jobs WHERE id=?", (jid,)) != "in_progress":
            return None
        if km is None:
            km = j["driven_km"] or j["planned_km"] or 0
        db.update("jobs", jid, status="delivered", revenue=round(revenue, 2), driven_km=round(km, 2),
                  finished_at=now, reviewed_by=by if manager else None)
        who = economy.user_name(by)
        db.insert("job_events", job_id=jid, user_id=j["user_id"], kind="delivered", amount=round(revenue, 2),
                  detail=f"Marked delivered by {who} (pay from the save)" if from_save else f"Marked delivered by {who}",
                  created_at=now)
        if j["contract_id"]:
            db.update("contracts", j["contract_id"], status="completed", completed_at=now, job_id=jid)
        too_much = bool(j["income"]) and revenue > j["income"] * 2 + 1000
        hold = not manager and (not from_save or too_much or db.setting("require_manual_approval") == "1")
        if hold:
            db.update("jobs", jid, status="pending_review",
                      flags=",".join(sorted({f for f in (j["flags"] or "").split(",") if f} | ({"revenue"} if too_much else set()))))
        else:
            economy.settle_job(jid)
    _hand_back(j, now)
    db.audit(by, "mark job delivered", f"#{jid}" + (" from the save" if from_save else ""))
    if hold:
        for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
            db.notify(m["id"], f"Load #{jid} by {economy.user_name(j['user_id'])} was marked delivered by hand and is "
                               f"waiting for approval.", f"/jobs/{jid}", "warning")
        return "held"
    if by != j["user_id"]:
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
