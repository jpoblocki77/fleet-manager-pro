"""Compliance: ELD / Hours of Service, DVIR (pre/post-trip inspections) and roadside (DOT) inspections.

All clocks run on GAME time (telemetry `game_time_abs`, minutes), like a real ELD would inside the game world:
sleeping in-game fast-forwards the clock and counts as rest.
"""
import logging
import json
import re
import secrets
import time

from . import bank, cdl, db, economy, units

_rng = secrets.SystemRandom()   # game dice; the OS generator, not the predictable random module

# ------------------------------------------------------------------------------------------------ rules
RULESETS = {
    "us70": {"label": "US FMCSA 70-hour / 8-day", "drive": 11 * 60, "window": 14 * 60, "break_after": 8 * 60,
             "break_len": 30, "reset": 10 * 60, "cycle": 70 * 60, "cycle_days": 8, "restart": 34 * 60},
    "us60": {"label": "US FMCSA 60-hour / 7-day", "drive": 11 * 60, "window": 14 * 60, "break_after": 8 * 60,
             "break_len": 30, "reset": 10 * 60, "cycle": 60 * 60, "cycle_days": 7, "restart": 34 * 60},
    "eu": {"label": "EU 561/2006 (simplified)", "drive": 9 * 60, "window": 13 * 60, "break_after": 270,
           "break_len": 45, "reset": 11 * 60, "reset_min": 9 * 60, "cycle": 56 * 60, "cycle_days": 7, "restart": 45 * 60},
}
STATUSES = {"off": "Off duty", "sleeper": "Sleeper berth", "driving": "Driving", "on": "On duty (not driving)"}
REST = ("off", "sleeper")
WORK = ("on", "driving")


def ruleset_for(game):
    key = db.setting("hos_rules_ets2" if game == "ets2" else "hos_rules_ats", "eu" if game == "ets2" else "us70")
    return key if key in RULESETS else "us70"


def _segments(uid, since, now, game="ats"):
    rows = db.q("SELECT status, start_min, COALESCE(end_min, start_min) end_min FROM hos_logs "
                "WHERE user_id=? AND COALESCE(game,'ats')=? AND COALESCE(end_min, start_min) >= ? AND start_min <= ? "
                "ORDER BY start_min, id", (uid, game, since, now))
    out = []
    for r in rows:
        s, e = max(r["start_min"], since), min(max(r["end_min"], r["start_min"]), now)
        if e > s:
            out.append((r["status"], s, e))
    return out


def _gaps_as_off(segs, since, now):
    """Time with no log at all (game closed, other profile) is treated as off duty."""
    out, t = [], since
    for st, s, e in segs:
        if s > t:
            out.append(("off", t, s))
        out.append((st, max(s, t), e))
        t = max(t, e)
    if now > t:
        out.append(("off", t, now))
    return [x for x in out if x[2] > x[1]]


def _last_rest_end(segs, length):
    """End of the most recent consecutive rest (off/sleeper) period lasting >= length minutes."""
    run_start = run_end = None
    best = None
    for st, s, e in segs:
        if st in REST:
            if run_end is not None and s <= run_end:
                run_end = e
            else:
                run_start, run_end = s, e
            if run_end - run_start >= length:
                best = run_end
        else:
            run_start = run_end = None
    return best


def clocks(uid, now_min=None, game="ats"):
    """Current HOS clocks for a driver, in minutes."""
    rules = RULESETS[ruleset_for(game)]
    if now_min is None:
        now_min = last_game_min(uid, game)
    if now_min is None:
        return None
    lookback = rules["cycle_days"] * 1440 + rules["restart"]
    segs = _gaps_as_off(_segments(uid, now_min - lookback, now_min, game), now_min - lookback, now_min)

    # simulated rests are real off-duty lines in the logbook now; only the zero-length markers made before 1.4.7
    # need counting here, as a rest of that length ending at that minute
    sims = db.q("SELECT start_min, sim_rest FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND sim_rest > 0 "
                "AND COALESCE(end_min, start_min) <= start_min AND start_min BETWEEN ? AND ?",
                (uid, game, now_min - lookback, now_min))

    def rest_end(segments, length):
        real = _last_rest_end(segments, length)
        sim = max((s["start_min"] for s in sims if s["sim_rest"] >= length), default=None)
        return max((x for x in (real, sim) if x is not None), default=None)

    # a daily rest resets the drive and window clocks; EU rules also accept a reduced daily rest (9 h)
    reset_end = rest_end(segs, rules.get("reset_min", rules["reset"])) or (now_min - lookback)
    after = [x for x in segs if x[2] > reset_end]
    drive = sum(min(e, now_min) - max(s, reset_end) for st, s, e in after if st == "driving")
    work_starts = [max(s, reset_end) for st, s, e in after if st in WORK]
    window_used = now_min - work_starts[0] if work_starts else 0

    brk = rest_end([("off" if st != "driving" else st, s, e) for st, s, e in segs], rules["break_len"])
    brk = max(brk or reset_end, reset_end)
    since_break = sum(e - max(s, brk) for st, s, e in segs if st == "driving" and e > brk)

    cyc_from = now_min - rules["cycle_days"] * 1440
    restart = rest_end(segs, rules["restart"])
    if restart and restart > cyc_from:
        cyc_from = restart
    if game == "ets2" or ruleset_for(game) == "eu":
        cycle_used = sum(e - max(s, cyc_from) for st, s, e in segs if st == "driving" and e > cyc_from)
    else:
        cycle_used = sum(e - max(s, cyc_from) for st, s, e in segs if st in WORK and e > cyc_from)

    def clock(used, limit):
        return {"used": int(used), "limit": limit, "left": int(limit - used), "pct": min(100, round(used / limit * 100, 1)),
                "over": used > limit}

    c = {"rules": ruleset_for(game), "rules_label": rules["label"], "now_min": now_min,
         "drive": clock(drive, rules["drive"]), "window": clock(window_used, rules["window"]),
         "break": clock(since_break, rules["break_after"]), "cycle": clock(cycle_used, rules["cycle"]),
         "reset_key": reset_end, "break_key": brk, "cycle_key": cyc_from, "break_len": rules["break_len"],
         "reset_len": rules["reset"], "restart_len": rules["restart"]}
    c["available"] = max(0, min(c["drive"]["left"], c["window"]["left"], c["cycle"]["left"]))
    c["out_of_hours"] = c["available"] <= 0
    cur = db.one("SELECT status, start_min FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? "
                 "AND (COALESCE(sim_rest,0)=0 OR COALESCE(end_min, start_min) > start_min) "   # skip pre-1.4.7 markers
                 "ORDER BY start_min DESC, id DESC LIMIT 1", (uid, game))
    c["status"] = cur["status"] if cur else "off"
    c["status_since"] = cur["start_min"] if cur else None
    return c


def last_game_min(uid, game="ats"):
    """The driver's latest in-game minute in that game's logbook (each game has its own clock)."""
    return db.val("SELECT MAX(COALESCE(end_min, start_min)) FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=?",
                  (uid, game))


# The logbook keeps its own clock: the in-game minute plus every simulated rest the driver has taken (the Simulate
# buttons write a real off-duty line of that length, so the time after it moves on by the same amount). A logbook
# reset clears those lines, and with them the extra time.
EPOCH = [0]          # bumped whenever simulated rests or the logbook change, so live trackers re-read the offset


def log_offset(uid, game="ats"):
    """Minutes of simulated rest in this driver's logbook for that game (added to the game clock)."""
    return int(db.val("SELECT COALESCE(SUM(sim_rest), 0) FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? "
                      "AND sim_rest > 0 AND COALESCE(end_min, start_min) > start_min", (uid, game), 0) or 0)


def log_min(uid, game, game_min):
    """An in-game minute (telemetry game_time_abs) on this driver's logbook clock."""
    return game_min + log_offset(uid, game) if game_min else game_min


# ---- one logbook for every company a driver joined with a code (linked.py). Companies swap minutes on the GAME's clock:
# each company's own logbook clock can be further on, by the simulated rests in it.
def _rests(uid, game):
    return db.q("SELECT start_min, sim_rest FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND sim_rest > 0 "
                "AND COALESCE(end_min, start_min) > start_min ORDER BY start_min, id", (uid, game))


def to_log(uid, game, raw, end=False):
    """A game minute, also one from before later rests, on this driver's logbook clock. end: it's where a line ends, so a
    rest that starts right there comes after it."""
    off = 0
    for s in _rests(uid, game):
        at = s["start_min"] - off
        if raw < at or (end and raw == at):
            break
        off += s["sim_rest"]
    return raw + off


def raw_lines(uid, game, days=9):
    """This driver's own logbook of the last days for their other companies: [status, from, to, simulated rest, its id] in
    game minutes. Without the line still being written, off-duty time (a gap counts as that) and the simulator's driving."""
    last = last_game_min(uid, game)
    if last is None:
        return []
    out, off = [], 0
    rows = db.q("SELECT * FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND COALESCE(end_min, start_min) > start_min "
                "ORDER BY start_min, id", (uid, game))
    for r in rows:
        sim, a = r["sim_rest"] or 0, r["start_min"] - off
        if sim:
            off += sim
        if r["end_min"] < last - days * 1440 or (r["link_uuid"] or "") == "demo" or (r is rows[-1] and not sim):
            continue
        if sim or r["status"] != "off":
            out.append([r["status"], a, a + r["end_min"] - r["start_min"], sim, (r["link_uuid"] or "") if sim else ""])
    return out


def add_rest(uid, game, status, raw, length, sim, uuid, company, target=None):
    """A rest simulated in another company goes into this logbook at the same moment. target: the game minute its rest save
    loads at, when one was made, so the game's jump isn't counted as a second rest."""
    if db.val("SELECT 1 FROM hos_logs WHERE user_id=? AND link_uuid=?", (uid, uuid)):
        return
    rules = RULESETS[ruleset_for(game)]
    for need in (rules["restart"], rules["reset"], rules["break_len"]):
        if length >= need * .65:                                 # this company's rules may ask for a longer one
            sim, length = sim + max(0, need - length), max(length, need)
            break
    gm = to_log(uid, game, raw)
    last = last_game_min(uid, game)
    if last is not None and gm < last <= gm + 15:
        gm = last                                               # a line written in the moments before the news came
    for r in db.q("SELECT * FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND COALESCE(end_min, start_min) > ?", (uid, game, gm)):
        if r["start_min"] >= gm:                                # late news: what came after the rest moves on
            db.update("hos_logs", r["id"], start_min=r["start_min"] + length, end_min=r["end_min"] + length)
        else:
            db.update("hos_logs", r["id"], end_min=gm)
            db.insert("hos_logs", user_id=uid, status=r["status"], start_min=gm + length, end_min=r["end_min"] + length, truck_id=r["truck_id"],
                      auto=r["auto"], note=r["note"], created_at=r["created_at"], game=game)
    log_id = db.insert("hos_logs", user_id=uid, status=status, start_min=gm, end_min=gm + length, auto=0, sim_rest=sim, game=game,
                       note=f"Simulated rest ({company})"[:200], created_at=time.time(), link_uuid=uuid, link_from=company)
    if target:
        db.ex("UPDATE rest_saves SET status='replaced' WHERE user_id=? AND game=? AND status='pending'", (uid, game))
        db.insert("rest_saves", user_id=uid, game=game, log_id=log_id, target=target, slot="", source=company, status="pending",
                  created_at=time.time())
    logbook_changed()


def fill_gaps(uid, game, lines, company):
    """Driving this company missed (its PC was off): put it where this logbook has nothing. Returns the minutes added."""
    added = 0
    for status, a, b, sim, uuid in lines:
        if sim:
            add_rest(uid, game, status, a, b - a, sim, uuid, company)
            continue
        a, b = to_log(uid, game, a), to_log(uid, game, b, end=True)
        have = db.q("SELECT start_min, end_min FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? AND start_min < ? "
                    "AND COALESCE(end_min, start_min) > ? ORDER BY start_min", (uid, game, b, a))
        for h in have + [{"start_min": b, "end_min": b}]:
            if h["start_min"] - a >= 3:
                db.insert("hos_logs", user_id=uid, status=status, start_min=a, end_min=h["start_min"], auto=1, game=game,
                          note=f"From {company}"[:200], created_at=time.time(), link_from=company)
                added += h["start_min"] - a
            a = max(a, h["end_min"])
    return added


def logbook_changed():
    EPOCH[0] += 1


# ------------------------------------------------------------------------------------------------ violations
RULE_TEXT = {
    "HOS-DRIVE": "Drove beyond the {h} driving limit",
    "HOS-WINDOW": "Drove after the {h} on-duty window expired",
    "HOS-BREAK": "Drove more than {h} without a {b}-minute break",
    "HOS-CYCLE": "Drove over the {h} cycle limit",
    "DVIR-PRE": "Started a load without a pre-trip inspection (DVIR) in the last 24 hours",
    "DEFECT-OOS": "Drove a truck with unrepaired DVIR defects (out of service)",
}


def _h(m):
    return f"{m // 60} h" if m % 60 == 0 else f"{m / 60:.1f} h"


WARN_AHEAD = 60   # game-minutes before an HOS limit that the logbook warns the driver (shown on the overlay + bell)


def _warn_near_limit(uid, game, key, period, text):
    """One 'approaching a limit' alert for the in-game overlay (and the notifications bell). The period key is tied
    to the current rest / break / cycle, so each warning fires once per driving stint and re-arms after a rest."""
    link = f"/compliance?near={game}:{key}:{period}"
    if db.val("SELECT 1 FROM notifications WHERE user_id=? AND link=? LIMIT 1", (uid, link)):
        return
    db.notify(uid, text, link, "warning")


def record_violation(uid, rule, period_key, game_min, detail="", fine=None, job_id=None, game="ats"):
    """Store a violation once per period; charge the fine (driver or company, see bank.fine). Returns True if new."""
    fine = db.setting_f("hos_fine", 500) if fine is None else fine
    from . import training
    fine = training.cut_fine(uid, fine)            # defensive driving: 25% off
    try:
        db.ex("INSERT INTO hos_violations(user_id, rule, detail, game_min, period_key, fine, created_at, game) "
              "VALUES (?,?,?,?,?,?,?,?)", (uid, rule, detail, game_min, f"{game}:{period_key}", fine, time.time(), game))
    except Exception:   # already recorded for this period
        return False
    if fine:
        bank.fine(uid, "compliance fine", fine, f"{rule}: {detail}", job_id)
    if job_id:
        db.insert("job_events", job_id=job_id, user_id=uid, kind="violation", amount=fine, detail=f"{rule}: {detail}",
                  created_at=time.time())
        db.ex("UPDATE jobs SET fines = fines + ? WHERE id=?", (fine, job_id))
    db.notify(uid, f"Compliance violation {rule}: {detail}", "/compliance?tab=violations", "error")
    if fine:
        cdl.company_fine(uid, "oos" if rule == "DEFECT-OOS" else "compliance", f"{rule}: {detail}", job_id, game, fine)
    return True


def check_hos(uid, game, now_min, job_id=None):
    rv = lambda *a, **k: record_violation(*a, game=game, **k)
    if db.setting("hos_enabled") != "1":
        return
    c = clocks(uid, now_min, game)
    if not c:
        return
    r = RULESETS[c["rules"]]
    if c["drive"]["over"]:
        rv(uid, "HOS-DRIVE", f"d{c['reset_key']}", now_min, RULE_TEXT["HOS-DRIVE"].format(h=_h(r["drive"])), job_id=job_id)
    if c["window"]["over"]:
        rv(uid, "HOS-WINDOW", f"w{c['reset_key']}", now_min, RULE_TEXT["HOS-WINDOW"].format(h=_h(r["window"])), job_id=job_id)
    if c["break"]["over"]:
        rv(uid, "HOS-BREAK", f"b{c['break_key']}", now_min,
                         RULE_TEXT["HOS-BREAK"].format(h=_h(r["break_after"]), b=r["break_len"]), job_id=job_id)
    if c["cycle"]["over"]:
        rv(uid, "HOS-CYCLE", f"c{c['cycle_key'] // 1440}", now_min, RULE_TEXT["HOS-CYCLE"].format(h=_h(r["cycle"])), job_id=job_id)

    # 1 hour (WARN_AHEAD) before a limit: one heads-up pushed to the overlay and the bell, once per driving stint per limit.
    near = (
        ("drive",  f"d{c['reset_key']}",          f"{c['drive']['left']} min of driving time left — find a rest stop."),
        ("window", f"w{c['reset_key']}",          f"{c['window']['left']} min left in your on-duty window — plan to park."),
        ("break",  f"b{c['break_key']}",          f"Break due in {c['break']['left']} min — a {r['break_len']}-minute break is coming up."),
        ("cycle",  f"c{c['cycle_key'] // 1440}",  f"{c['cycle']['left']} min left in your weekly cycle."),
    )
    for key, period, text in near:
        if 0 < c[key]["left"] <= WARN_AHEAD and not c[key]["over"]:
            _warn_near_limit(uid, game, key, period, text)


# ------------------------------------------------------------------------------------------------ duty status tracker
class HosTracker:
    """Turns telemetry into ELD duty-status segments for one driver."""

    def __init__(self, uid):
        self.uid = uid
        self.row = None          # open hos_logs row id
        self.status = None
        self.last_min = None
        self.cand, self.cand_since = None, None
        self.last_write = 0
        self.last_check = 0
        self.last_raw = self.raw_game = None   # the game's own clock at the last frame (rest saves, restsave.py)

    @staticmethod
    def derive(v):
        if abs(v["speed"]) > 1.5:
            return "driving"
        if v["engine_enabled"] or (v["on_job"] and not v["parking_brake"]):
            return "on"
        return "off"

    def _open(self, status, start, v, auto=1, truck_id=None, note=""):
        if self.row:
            db.update("hos_logs", self.row, end_min=start)
        loc = v.get("destination_city") if status == "driving" and v.get("on_job") else ""
        self.row = db.insert("hos_logs", user_id=self.uid, status=status, start_min=start, end_min=start,
                             truck_id=truck_id, location=loc or "", auto=auto, created_at=time.time(), game=self.game,
                             note=note, link_uuid="demo" if getattr(self, "demo", False) else None)
        self.status = status

    def _rest_loaded(self, game, raw):
        """A rest save (restsave.py) waiting to be loaded, and this game minute is it being loaded: settle it."""
        from . import restsave
        if getattr(self, "pend_key", None) != (EPOCH[0], game):
            self.pend_key, self.pend = (EPOCH[0], game), restsave.pending(self.uid, game)
        last = self.last_raw if getattr(self, "raw_game", None) == game else None
        if self.pend and restsave.matches(self.pend, raw, last):
            restsave.loaded(self.pend, raw)                      # bumps EPOCH: the logbook clock is re-read below
            self.pend = None

    def feed(self, v, truck_id=None, job_id=None):
        if db.setting("hos_enabled") != "1":
            return
        gm = v["game_time_abs"]
        if not gm or v["paused"] or v.get("game") not in ("ats", "ets2"):
            return
        self._rest_loaded(v["game"], gm)
        self.last_raw, self.raw_game = gm, v["game"]             # the game's own clock, before the logbook's offset
        if v["game"] != getattr(self, "game", None) or getattr(self, "epoch", None) != EPOCH[0]:
            # switched game (that game's own logbook and clock), or a simulated rest / reset changed the logbook
            self.game = v["game"]
            self.epoch = EPOCH[0]
            self.offset = log_offset(self.uid, self.game)
            self.row = self.status = self.last_min = None
            self.cand = None
            self.last_write = self.last_check = 0
        gm += self.offset                                    # the logbook's own clock (see log_offset)
        if self.status is None:                              # (re)connect: continue the last segment if it fits
            last = db.one("SELECT * FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? "
                          "AND COALESCE(sim_rest,0)=0 ORDER BY start_min DESC, id DESC LIMIT 1", (self.uid, self.game))
            if last and 0 <= gm - (last["end_min"] or last["start_min"]) <= 10:
                self.row, self.status = last["id"], last["status"]
                self.last_min = last["end_min"] or last["start_min"]
        if self.last_min is not None and gm < self.last_min - 5:     # other profile / older save: new log line
            self.row, self.status = None, None
            self.last_min = None
        want = self.derive(v)
        if self.last_min is not None and gm - self.last_min >= 30 and want != "driving":
            # time jumped while stopped: the driver slept (ATS/ETS2 sleep skips hours)
            slept = gm - self.last_min
            self._open("sleeper", self.last_min, v, truck_id=truck_id,
                       note=f"Slept in the game ({slept // 60}h {slept % 60:02d}m)")
            db.update("hos_logs", self.row, end_min=gm)
            self._open(want, gm, v, truck_id=truck_id)
            self.cand = None
        elif self.status is None:
            self._open(want, gm, v, truck_id=truck_id)
        elif want != self.status:
            if self.cand != want:
                self.cand, self.cand_since = want, gm
            # debounce: driving starts after 1 game minute, stops being driving after 3
            need = 1 if want == "driving" else 3
            if gm - self.cand_since >= need:
                start = self.cand_since if want == "driving" else gm
                self._open(want, start, v, truck_id=truck_id)
                self.cand = None
        else:
            self.cand = None
        self.last_min = gm
        if self.row and (gm - self.last_write >= 2 or gm < self.last_write):
            db.update("hos_logs", self.row, end_min=gm)
            self.last_write = gm
        if self.status == "driving" and gm - self.last_check >= 1:
            self.last_check = gm
            check_hos(self.uid, v.get("game", "ats"), gm, job_id)


def set_status(uid, status, game_min, note="", game="ats"):
    """Manual duty-status change from the logbook page (e.g. off duty at home)."""
    open_row = db.one("SELECT id FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? "
                      "AND COALESCE(sim_rest,0)=0 ORDER BY start_min DESC, id DESC LIMIT 1", (uid, game))
    if open_row:
        db.update("hos_logs", open_row["id"], end_min=game_min)
    db.insert("hos_logs", user_id=uid, status=status, start_min=game_min, end_min=game_min, auto=0, note=note,
              created_at=time.time(), game=game)


def simulate_rest(uid, kind, game_min, game="ats"):
    """Take a break (kind 'break'), a full sleeper-berth rest (kind 'sleeper', 10 h US / 11 h EU) or a cycle restart
    (kind 'restart', e.g. 34 h) right now without waiting it out in the game: an off-duty (sleeper-berth for 'sleeper')
    line of that length goes into the logbook (it shows on the graph like any rest) and
    the driver's logbook clock moves on by the same amount, so what they drive next comes after the rest.
    game_min is on the logbook clock. Returns the simulated length in minutes."""
    rules = RULESETS[ruleset_for(game)]
    length = {"break": rules["break_len"], "sleeper": rules["reset"]}.get(kind, rules["restart"])
    label = {"break": f"{length}-min break", "sleeper": f"{length // 60}-hour sleeper berth"}.get(kind, f"{length // 60}-hour restart")
    last = db.val("SELECT MAX(COALESCE(end_min, start_min)) FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=?",
                  (uid, game))
    if last is not None and last > game_min:
        game_min = last                                     # never overlap what's already logged
    open_row = db.one("SELECT id, end_min FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')=? "
                      "AND COALESCE(sim_rest,0)=0 ORDER BY start_min DESC, id DESC LIMIT 1", (uid, game))
    if open_row and (open_row["end_min"] or 0) < game_min:
        db.update("hos_logs", open_row["id"], end_min=game_min)  # the open line ends where the rest starts
    db.insert("hos_logs", user_id=uid, status="sleeper" if kind == "sleeper" else "off", start_min=game_min, end_min=game_min + length, auto=0,
              note=f"Simulated {label}", sim_rest=length, created_at=time.time(), game=game, link_uuid=secrets.token_hex(16))
    logbook_changed()
    return length


# ------------------------------------------------------------------------------------------------ DVIR
# (header, the kind of report it's on or '' for both, [(key, label, what to look at)])
DVIR_GROUPS = [
    ("Engine and drivetrain", "", [
        ("engine", "Engine: oil, belts & hoses", "Oil level and pressure, belts tight, no leaks under the truck"),
        ("cooling", "Cooling system", "Coolant level, radiator clear, temperature gauge normal"),
        ("transmission", "Transmission & clutch", "Shifts cleanly, no slipping, no leaks"),
        ("battery", "Battery & gauges", "Voltage normal, no warning lamps, cables tight"),
        ("fluids", "Fuel & DEF/AdBlue", "Enough for the trip, caps on, tanks not leaking"),
    ]),
    ("Outside the truck", "", [
        ("brakes", "Service & parking brakes", "Air pressure builds, no leaks, parking brake holds"),
        ("tires", "Tires, wheels & lug nuts", "Tread depth, inflation, no cuts or loose lugs"),
        ("lights", "Lights & reflectors", "Headlights, marker, brake, turn signals, reflective tape"),
        ("steering", "Steering & suspension", "No excessive play, springs and mounts intact"),
        ("exhaust", "Exhaust & frame", "No leaks or loose parts, no cracks in the frame"),
    ]),
    ("Inside the cab", "", [
        ("cab", "Mirrors, wipers, horn & windshield", "Clean and adjusted, no cracks in view"),
        ("gear", "Emergency gear", "Fire extinguisher charged, warning triangles, spare fuses"),
    ]),
    ("Trailer and load", "", [
        ("coupling", "Coupling: fifth wheel, kingpin, locking jaws", "Jaws locked, no gap, release handle set"),
        ("air", "Air lines & glad hands", "Seals intact, lines not chafed or tangled"),
        ("trailer", "Trailer body, tires & landing gear", "No holes or bent rails, tires sound, landing gear up"),
        ("cargo", "Cargo securement, doors & seal", "Straps/chains tight, doors latched, seal number matches"),
    ]),
    ("Papers", "pre", [
        ("papers", "Registration, inspections, licence & medical card", "In the cab and not expired"),
    ]),
    ("End of the trip", "post", [
        ("damage", "New damage since the pre-trip", "Walk around it: dents, scrapes, new leaks or noises"),
        ("parked", "Parked properly", "Parking brake set, engine off, lights off"),
    ]),
]
DVIR_ITEMS = [i for _title, _kind, items in DVIR_GROUPS for i in items]
DVIR_ONLY = {i[0]: kind for _title, kind, items in DVIR_GROUPS for i in items if kind}
DVIR_SOFT = {"fluids", "papers", "parked"}       # a reminder on the report ("note"): no defect, no hold, no repair
DVIR_FIRST = {"brakes", "tires", "lights", "coupling", "air", "steering", "cab", "cargo"}   # all a version before 2.2.69 sends
WEAR_PARTS = (("wear_engine", "Engine"), ("wear_transmission", "Transmission"), ("wear_chassis", "Chassis"), ("wear_wheels", "Wheel"),
              ("wear_cabin", "Cabin"))


def dvir_items(kind):
    """The checks on a pre-trip ("pre") or post-trip ("post") report."""
    return [i for i in DVIR_ITEMS if DVIR_ONLY.get(i[0], kind) == kind]


def dvir_states(key):
    """What can be marked on this check."""
    return ("ok", "note" if key in DVIR_SOFT else "defect")


def own_trailer(v, trailers):
    """The trailer hooked up in this telemetry frame, or None: one that comes with a freight-market or quick job is the
    game's, so its wear isn't this company's to fix."""
    if not v or (v.get("on_job") and v.get("job_market") != "cargo_market"):
        return None
    return next((t for t in trailers or [] if t.get("attached")), None)


def wear_now(v, trailers=()):
    """The wear to remember with a pre-trip, for the post-trip's "New damage": {part: share, "trailer": [which, share]}."""
    if not v:
        return {}
    out = {k: round(v.get(k) or 0, 4) for k, _name in WEAR_PARTS}
    t = own_trailer(v, trailers)
    if t:
        out["trailer"] = [f"{t.get('id') or ''}|{t.get('license_plate') or ''}", _trailer_wear(t)]
    return out


def _trailer_wear(t):
    return round(max(t.get(k) or 0 for k in ("wear_chassis", "wear_wheels", "wear_body")), 4)


NEW_DAMAGE = 0.03                                # less than this between two reports is ordinary wear


def telemetry_hints(v, trailers=(), before=None):
    """What the game's own readings say about each check: {key: [text, ...]}. before: the pre-trip's wear_now()."""
    hints = {}
    if not v:
        return hints

    def add(key, text):
        hints.setdefault(key, []).append(text)
    if v.get("wear_wheels", 0) > 0.1:
        add("tires", f"Wheel wear {v['wear_wheels'] * 100:.0f}%")
    if v.get("wear_chassis", 0) > 0.1:
        add("steering", f"Chassis wear {v['wear_chassis'] * 100:.0f}%")
    if v.get("wear_cabin", 0) > 0.1:
        add("cab", f"Cabin wear {v['wear_cabin'] * 100:.0f}%")
    if v.get("air_pressure_warning"):
        add("brakes", "Low air pressure warning is on")
    if v.get("cargo_damage", 0) > 0.03:
        add("cargo", f"Cargo damage {v['cargo_damage'] * 100:.1f}%")
    if v.get("wear_engine", 0) > 0.1:
        add("engine", f"Engine wear {v['wear_engine'] * 100:.0f}%")
    if v.get("oil_pressure_warning") and v.get("engine_enabled"):       # with the engine off there's never any pressure
        add("engine", "Low oil pressure warning is on")
    if v.get("water_temperature_warning"):
        add("cooling", "Engine temperature warning is on")
    if v.get("wear_transmission", 0) > 0.1:
        add("transmission", f"Transmission wear {v['wear_transmission'] * 100:.0f}%")
    if v.get("battery_voltage_warning") and v.get("engine_enabled"):
        add("battery", "Battery voltage warning is on")
    for level, size, warn, name in (("fuel", "fuel_capacity", "fuel_warning", "Fuel"), ("adblue", "adblue_capacity", "adblue_warning", "DEF/AdBlue")):
        full = (v.get(level) or 0) / v[size] if v.get(size) else None
        if full is not None and (full < 0.15 or v.get(warn)):
            add("fluids", f"{name} is at {full * 100:.0f}%")
    t = own_trailer(v, trailers)
    if t and _trailer_wear(t) > 0.1:
        add("trailer", f"Trailer wear {_trailer_wear(t) * 100:.0f}%")
    for k, name in WEAR_PARTS if before else ():
        up = (v.get(k) or 0) - before.get(k, 1)
        if up >= NEW_DAMAGE:
            add("damage", f"{name} wear is up {up * 100:.0f}% since the pre-trip")
    was, now = (before or {}).get("trailer"), wear_now(v, trailers).get("trailer")
    if was and now and was[0] == now[0] and now[1] - was[1] >= NEW_DAMAGE:
        add("damage", f"Trailer wear is up {(now[1] - was[1]) * 100:.0f}% since the pre-trip")
    if "parking_brake" in v and not v["parking_brake"]:
        add("parked", "The parking brake is off")
    if v.get("engine_enabled"):
        add("parked", "The engine is still running")
    if any(v.get(k) for k in ("lights_parking", "lights_beam_low", "lights_beam_high")):
        add("parked", "The lights are still on")
    return hints


def pretrip_wear(uid, truck_id, game):
    """wear_now() of this driver's last pre-trip on this truck, within a week, or None."""
    r = truck_id and db.one("SELECT wear FROM dvirs WHERE user_id=? AND truck_id=? AND kind='pre' AND COALESCE(game,'ats')=? AND created_at>? "
                            "ORDER BY created_at DESC LIMIT 1", (uid, truck_id, game, time.time() - 7 * 86400))
    try:
        got = json.loads(r["wear"]) if r and r["wear"] else None
    except ValueError:
        got = None
    return got if isinstance(got, dict) else None


def paper_problems(uid, truck_id=None, trailer_id=None):
    """What has run out, from the company's own records (only the rules that are turned on)."""
    from . import annualinsp, cdl, medcard, registration
    out = []
    if registration.expired(truck_id):
        out.append("The truck's registration has expired")
    if annualinsp.overdue(truck_id):
        out.append("The truck's yearly inspection is overdue")
    if registration.expired(trailer_id, what="trailer"):
        out.append("The trailer's registration has expired")
    if annualinsp.overdue(trailer_id, kind="trailer"):
        out.append("The trailer's yearly inspection is overdue")
    if cdl.enabled() and not cdl.licensed(uid):
        out.append("No valid driver's licence")
    if medcard.enabled() and medcard.days_left(uid) < 0:
        out.append("No valid medical card")
    return out


def dvir_reminders(items):
    """[(label, note)] of a saved report's reminders."""
    if not isinstance(items, dict):
        return []
    return [(label, items[key].get("note") or "") for key, label, _h in DVIR_ITEMS
            if isinstance(items.get(key), dict) and items[key].get("state") == "note"]


def open_defects(truck_id):
    if not truck_id:
        return []
    return db.q("SELECT * FROM dvirs WHERE truck_id=? AND status='defects' ORDER BY created_at DESC", (truck_id,))


def save_dvir(uid, kind, game, items, truck_id, gm, odometer=None, location="", link=None, at=None, wear=None):
    """Save a signed pre/post-trip report. link: (id shared by every company, the company it was done in or None).
    Returns (report id, its defects); defects put the truck on hold and tell the managers."""
    defects = [label + (": " + items[key]["note"].replace(";", ",") if items[key]["note"] else "") for key, label, _h in DVIR_ITEMS
               if key in items and items[key]["state"] == "defect"]
    did = db.insert("dvirs", user_id=uid, truck_id=truck_id, kind=kind, game=game, items=json.dumps(items),
                    defects="; ".join(defects), status="defects" if defects else "ok", odometer=odometer, game_min=gm,
                    location=location, created_at=at or time.time(), link_uuid=link and link[0], link_from=link and link[1],
                    wear=json.dumps(wear) if wear else "")
    if defects and truck_id:
        db.update("trucks", truck_id, status="maintenance")
        for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner')"):
            db.notify(m["id"], f"DVIR #{did}: {len(defects)} defect(s) reported — truck on maintenance hold.",
                      "/compliance?tab=dvir", "warning")
    return did, defects


def forgive_pretrip(uid, game):
    """A report done in time in another company can arrive after this one fined its driver for not having it: take the
    fine back, with the points it cost. The same rule decides as when the load started (at least 5 minutes of grace: the
    two PCs' clocks can differ)."""
    for v in db.q("SELECT * FROM hos_violations WHERE user_id=? AND rule='DVIR-PRE' AND COALESCE(game,'ats')=? AND created_at>?",
                  (uid, game, time.time() - 7 * 86400)):
        m = re.search(r"job(\d+)$", v["period_key"] or "")
        j = db.one("SELECT id, truck_id, started_at FROM jobs WHERE id=?", (int(m[1]),)) if m else None
        if not j or not j["started_at"] or not has_pretrip(uid, j["truck_id"], game, j["started_at"], grace=max(5, pretrip_grace())):
            continue
        db.ex("DELETE FROM hos_violations WHERE id=?", (v["id"],))
        for r in db.q("SELECT * FROM ledger WHERE job_id=? AND amount<0 AND description LIKE '%DVIR-PRE:%'", (j["id"],)):
            economy.post(r["category"], -r["amount"], "Refunded: the pre-trip was done in another company", account=r["account"],
                         user_id=r["user_id"], job_id=j["id"])
            if r["account"] == "driver" and r["category"] == "compliance fine":
                db.ex("UPDATE jobs SET driver_fines = MAX(0, COALESCE(driver_fines, 0) + ?) WHERE id=?", (r["amount"], j["id"]))
        db.ex("UPDATE jobs SET fines = MAX(0, fines - ?) WHERE id=?", (v["fine"] or 0, j["id"]))
        db.ex("DELETE FROM job_events WHERE job_id=? AND kind='violation' AND detail LIKE 'DVIR-PRE:%'", (j["id"],))
        cdl.unfine(uid, j["id"], "DVIR-PRE:")
        db.notify(uid, "Your pre-trip report arrived from another company, so the fine for not having one was taken back.",
                  "/compliance?tab=dvir", "success")


def pretrip_grace():
    """Real minutes after a load starts in which a pre-trip report still counts. Quick jobs start with the truck
    already on the road, so there is no chance to inspect it before the load (Settings > Compliance, default 15)."""
    return max(0.0, min(db.setting_f("dvir_grace_min", 15), 1440.0))


def has_pretrip(uid, truck_id, game="ats", at=None, grace=0):
    """Did this driver do a pre-trip on the truck in the 24 real hours before `at` (now), or up to `grace` real minutes
    after it? A clean one saved for another truck of the same model counts too: they look alike in the list, and it's
    easy to pick the wrong one. Reported defects only count for the truck they were found on."""
    at = at or time.time()
    return bool(db.val("""SELECT id FROM dvirs WHERE user_id=? AND kind='pre' AND COALESCE(game,'ats')=? AND created_at BETWEEN ? AND ?
                          AND (? IS NULL OR truck_id=? OR (status!='defects' AND truck_id IN (
                               SELECT b.id FROM trucks a JOIN trucks b ON b.game_truck_id=a.game_truck_id
                               WHERE a.id=? AND a.game_truck_id!='')))""",
                       (uid, game, at - 86400, at + grace * 60, truck_id, truck_id, truck_id)))


def in_grace(job_id):
    """Is this load still so new that its driver has time to file the pre-trip?"""
    start = db.val("SELECT started_at FROM jobs WHERE id=?", (job_id,)) if job_id else None
    return bool(start and time.time() < start + pretrip_grace() * 60)


# ------------------------------------------------------------------------------------------------ roadside inspection
def plan_inspection():
    """Called when a job starts: decide whether (and where along the route) a roadside inspection happens."""
    if db.setting("inspections_enabled") != "1":
        return None
    if _rng.random() * 100 >= db.setting_f("inspection_chance_pct", 15):
        return None
    return _rng.uniform(0.2, 0.8)


def inspect(uid, v, job_id=None, truck_id=None, level=None, trailer_id=None, share=True):
    """Roadside inspection at the current position. trailer_id: the company trailer hooked up, if it is one of the
    company's own. share: the driver's other companies get it too (linked.py). Returns the inspection row id."""
    game = v.get("game", "ats")
    level = level or _rng.choices([1, 2, 3], weights=[20, 30, 50])[0]
    findings = []

    def add(code, text, severity, fine):
        findings.append({"code": code, "text": text, "severity": severity, "fine": fine})

    gm = log_min(uid, game, v.get("game_time_abs")) or last_game_min(uid, game)
    hos_fine = db.setting_f("hos_fine", 500)
    # Level 1-3: driver credentials and hours
    hos_on = db.setting("hos_enabled") == "1"            # Hours of Service off: hours aren't checked
    c = clocks(uid, gm, game) if gm and hos_on else None
    if c and c["out_of_hours"]:
        add("HOS-OOS", f"Over hours - placed out of service until a {_h(c['reset_len'])} rest", "oos",
            db.setting_f("oos_fine", 1500))
    elif c and c["break"]["over"]:
        add("HOS-BREAK", f"No {c['break_len']}-minute break after {_h(c['break']['limit'])} of driving", "violation", hos_fine)
    recent = db.val("SELECT COUNT(*) FROM hos_violations WHERE user_id=? AND rule LIKE 'HOS-%' AND COALESCE(game,'ats')=? "
                    "AND game_min>=?", (uid, game, (gm or 0) - 8 * 1440), 0) if gm and hos_on else 0
    if recent:
        add("HOS-LOG", f"{recent} HOS violation(s) in the last 8 days of the log", "warning", 0)
    if db.setting("dvir_required") == "1" and not has_pretrip(uid, truck_id, game) and not in_grace(job_id):
        if job_id and db.val("SELECT id FROM hos_violations WHERE user_id=? AND rule='DVIR-PRE' AND period_key IN (?, ?)",
                             (uid, f"job{job_id}", f"{game}:job{job_id}")):
            add("DVIR", "No pre-trip inspection report for this truck (already fined when the load started)", "warning", 0)
        else:
            add("DVIR", "No pre-trip inspection report for this truck in the last 24 hours", "violation",
                db.setting_f("dvir_fine", 250))
    # Level 1-2: the vehicle
    if level <= 2:
        defects = open_defects(truck_id)
        if defects:
            add("DEFECT", f"Unrepaired defects reported on a DVIR ({defects[0]['defects'][:80]})", "oos",
                db.setting_f("oos_fine", 1500))
        worst = max(v.get("wear_engine", 0), v.get("wear_transmission", 0), v.get("wear_chassis", 0),
                    v.get("wear_wheels", 0), v.get("wear_cabin", 0))
        if worst > 0.25:
            add("EQUIP-OOS", f"Vehicle condition critical ({worst * 100:.0f}% wear)", "oos", db.setting_f("oos_fine", 1500))
        elif worst > 0.10:
            add("EQUIP", f"Vehicle needs repair ({worst * 100:.0f}% wear)", "warning", 0)
        if v.get("wear_wheels", 0) > 0.15:
            add("TIRES", "Worn tires", "violation", 250)
        if v.get("air_pressure_warning"):
            add("BRAKES", "Low air pressure", "oos", db.setting_f("oos_fine", 1500))
        from . import annualinsp
        if annualinsp.overdue(truck_id):
            add("ANNUAL", "Annual inspection overdue", "violation", annualinsp.fine())
        from . import registration
        if registration.expired(truck_id):
            add("REG", "Truck registration expired", "violation", registration.reg_fine())
        if annualinsp.overdue(trailer_id, kind="trailer"):
            add("TRL-ANNUAL", "Trailer's annual inspection overdue", "violation", annualinsp.fine())
        if registration.expired(trailer_id, what="trailer"):
            add("TRL-REG", "Trailer registration expired", "violation", registration.reg_fine("trailer"))
    # Level 1: the load
    if level == 1 and v.get("on_job"):
        limit = 25000 if game == "ets2" else 20400   # kg of cargo before a standard rig goes over 40 t / 80,000 lb
        from . import registration
        if v.get("cargo_mass", 0) > limit and not v.get("special_job") and not registration.has_permit(truck_id):
            over = v["cargo_mass"] - limit
            add("WEIGHT", f"Overweight by about {units.mass(over, game)} without a permit",
                "violation", round(500 + over * 0.1))
        if v.get("cargo_damage", 0) > 0.05:
            add("SECURE", f"Load securement: cargo damaged {v['cargo_damage'] * 100:.0f}%", "warning", 0)

    where = v.get("destination_city") and f"en route to {v['destination_city']}" or ""
    from . import linked
    uuid = linked.new_id()
    iid = settle_inspection(uid, game, gm, level, findings, job_id, truck_id, where, (v.get("x"), v.get("z")), (uuid, None))
    if share:
        linked.share(uid, "roadside", uuid, truck_id, game, v.get("game_time_abs"), level=level, findings=findings, where=where,
                     job={"start": v.get("job_starting_time") if job_id else 0, "to": v.get("destination_city") or ""})
    return iid


def own_fines(findings, uid, job_id, game):
    """Another company's findings with this company's own prices. A missing pre-trip it already fined isn't fined again."""
    from . import annualinsp, registration
    oos, hos = db.setting_f("oos_fine", 1500), db.setting_f("hos_fine", 500)
    price = {"HOS-OOS": oos, "DEFECT": oos, "EQUIP-OOS": oos, "BRAKES": oos, "HOS-BREAK": hos, "DVIR": db.setting_f("dvir_fine", 250),
             "ANNUAL": annualinsp.fine(), "TRL-ANNUAL": annualinsp.fine(), "REG": registration.reg_fine(),
             "TRL-REG": registration.reg_fine("trailer")}
    out = [dict(f, fine=price.get(f["code"], f["fine"]) if f["fine"] else 0) for f in findings]
    if job_id and db.val("SELECT id FROM hos_violations WHERE user_id=? AND rule='DVIR-PRE' AND period_key IN (?, ?)",
                         (uid, f"job{job_id}", f"{game}:job{job_id}")):
        out = [dict(f, fine=0, severity="warning") if f["code"] == "DVIR" else f for f in out]
    return out


def settle_inspection(uid, game, gm, level, findings, job_id, truck_id, where, at_xy=(None, None), link=None, at=None):
    """Book a roadside inspection: the record, the fine, the reputation, the hold and the points. Returns its row id."""
    result = "oos" if any(f["severity"] == "oos" for f in findings) else \
        "violation" if any(f["severity"] == "violation" for f in findings) else \
        "warning" if findings else "passed"
    fine = sum(f["fine"] for f in findings)
    if fine:
        from . import training
        fine = training.cut_fine(uid, fine)        # defensive driving: 25% off
    iid = db.insert("inspections", user_id=uid, truck_id=truck_id, job_id=job_id, level=level, result=result,
                    findings=json.dumps(findings), fine=fine, game_min=gm, location=where, created_at=at or time.time(),
                    link_uuid=link and link[0], link_from=link and link[1])
    if fine:
        bank.fine(uid, "inspection fine", fine, f"Roadside inspection #{iid}", job_id)
    try:
        from . import companyrep
        companyrep.on_inspection(game, result)          # 2.2.22: inspections move the delivery reputation
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("reputation update failed for inspection #%s", iid)
    if job_id:
        db.insert("job_events", job_id=job_id, user_id=uid, kind="inspection", amount=fine,
                  detail=f"Level {level} roadside inspection: {result.upper()}", x=at_xy[0], z=at_xy[1],
                  created_at=time.time())
        if fine:
            db.ex("UPDATE jobs SET fines = fines + ? WHERE id=?", (fine, job_id))
    if any(f["code"] in ("DEFECT", "EQUIP-OOS", "BRAKES") for f in findings) and truck_id:
        db.update("trucks", truck_id, status="maintenance")
    text = {"passed": "passed - clean inspection", "warning": "passed with warnings", "violation": "violations found",
            "oos": "OUT OF SERVICE"}[result]
    db.notify(uid, f"Level {level} roadside inspection: {text}", f"/compliance?tab=inspections",
              "success" if result == "passed" else "error")
    economy.webhook("event", f"🚔 {economy.user_name(uid)} — Level {level} roadside inspection: **{text}**"
                             + (f" (fines {db.setting('currency', '$')}{fine:,.0f})" if fine else ""))
    if fine:
        cdl.company_fine(uid, "oos" if result == "oos" else "compliance", f"Roadside inspection #{iid}", job_id, game, fine,
                         key=link[0] if link else "", at=at)
    return iid


def holds(uid, game="ats"):
    """Reasons a driver can't be dispatched right now."""
    from . import medcard, registration
    out = [t for t in (cdl.hold_text(uid), medcard.hold_text(uid)) if t] + registration.holds(uid, game)
    if db.setting("hos_enabled") == "1":
        c = clocks(uid, None, game)
        if c and c["out_of_hours"]:
            out.append(f"Out of hours — needs a {_h(c['reset_len'])} rest")
    for t in db.q("SELECT * FROM trucks WHERE assigned_user_id=? AND status='maintenance'", (uid,)):
        out.append(f"{t['brand']} {t['model']} ({t['plate']}) is on a maintenance hold")
    return out
