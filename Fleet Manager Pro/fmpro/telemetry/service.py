"""Live telemetry hub: local sampler (DLL shared memory or built-in simulator),
remote agents, and the job tracker that turns frames into logbook entries."""
import json
import logging
import math
import threading
import time
import urllib.request

from .. import bank, cdl, compliance, db, economy, fuel_prices, insurance, multidrop, tracelog
from . import fluids, reader

jlog = logging.getLogger("fmpro.jobs")
from .demo import Simulator

EVENT_KINDS = {  # flag -> (kind, amount key, ledger category, detail builder)
    "fined": ("fine", "fine_amount", "fines", lambda v: v["fine_offence"] or "offence"),
    "tollgate": ("toll", "toll_amount", "tolls", lambda v: "Toll gate"),
    "ferry": ("ferry", "ferry_amount", "ferry", lambda v: f"{v['ferry_source_name']} → {v['ferry_target_name']}"),
    "train": ("train", "train_amount", "train", lambda v: f"{v['train_source_name']} → {v['train_target_name']}"),
    "refuel_paid": ("refuel", "refuel_amount", "fuel", lambda v: f"{v['refuel_amount']:.0f} L"),
}
JOB_COL = {"fine": "fines", "toll": "tolls", "ferry": "ferry", "train": "train"}


def delivered_sig(v):
    """Fingerprint of the last delivery. The plugin leaves its event flags set after an event, so a
    delivery is recognised by its data (start/finish game time, revenue), not by the flag edge."""
    return (bool(v["job_delivered"]), v["job_starting_time"], v["job_finished_time"],
            v["job_delivered_revenue"], v["job_delivered_earned_xp"])


def cancelled_sig(v):
    return (bool(v["job_cancelled"]), v["job_starting_time"], v["job_finished_time"], v["job_cancelled_penalty"])


class JobTracker:
    """Per-driver state machine fed with decoded frames."""

    def __init__(self, user_id):
        self.user_id = user_id
        self.job_id = None
        self.prev = None
        self.sig = {}
        self.last_t = None
        self.last_fuel = None
        self.last_pt = None
        self.last_pt_t = 0
        self.off_job_since = None
        self.last_wear = None
        self.shop_wear = {}          # the truck's wear and shop credit (shop.follow)
        self.trailer = {}            # the trailer hooked up now (trailer_wear.track)
        self.game_age = {}           # the in-game clock last counted (gametime.advance)
        self.pending_refuel = None
        self.fuel_hist = []          # (time, litres) over the last 2 minutes, same truck only
        self.fuel_truck = None
        self.fuel_new = False        # another truck: its level isn't known until it has driven
        self.adblue = fuel_prices.AdBlueMeter(user_id)
        self.refuel_start = None     # (time, truck, litres) when the game's "refuel started" flag rose
        self.reloaded = None         # when an older save was loaded: its fill-ups are checked once the levels settle
        self.truck_id = None
        self.lock = threading.Lock()
        self.hos = compliance.HosTracker(user_id)
        self.cdl = cdl.Watcher(user_id)
        self.remote = False          # frames come from a remote agent (another PC)
        self._road = None            # last road point remembered for the map (x, z, time)
        self._road_today = 0         # road squares this driver added in the last 24 h (refreshed every 10 min)
        self._pickup = None          # (game, city, x, z) of the current job's pickup
        self.seen_idle = False       # saw the truck without a job since connecting (so a new job is seen from its start)
        self.jumps = 0               # position jumps without a ferry/train during the current job
        self._pos = None
        self.inspect_at = None       # fraction of the route where a planned roadside inspection happens
        self.pretrip_due = None      # (job id, when the load started, its game-minute, game): pre-trip report still to come
        self._pretrip_t = 0
        self.trip = None             # the Multi Drop Plugin's trip with this frame (multidrop.py)
        self._trip_seen = None

    # ------------------------------------------------------------ entry point
    def feed(self, frame):
        with self.lock:
            if frame is None:
                self.flush()
                self._empty_flush()
                self.prev, self.last_t = None, None
                self._licence(self.cdl.reset)
                self.adblue.reset()
                return
            v, trailers = frame["values"], frame.get("trailers", [])
            self.remote = frame.get("source") == "agent"
            if not v["on_job"]:
                self.seen_idle = True
            self.demo = bool(frame.get("demo"))
            now = time.time()
            self.trip = frame.get("multidrop")
            # Switched to the other game: that game's open job waits (it isn't abandoned); switching back resumes it.
            if self.job_id and v["game"] in ("ats", "ets2") and v["game"] != self._job_game():
                self.flush()
                self.job_id, self.off_job_since = None, None
                self._pos = None                 # the other game's map: positions aren't comparable
            first = self.prev is None
            if first:  # don't replay events that were already flagged before we connected
                for flag, (kind, amt, *_r) in EVENT_KINDS.items():
                    self.sig[kind] = (v[flag], v[amt])
                self.sig["delivered"] = delivered_sig(v)
                self.sig["cancelled"] = cancelled_sig(v)
                v = self._reconcile(v)
            if not v["paused"]:
                self._truck(v, now)
                try:
                    from .. import trailer_wear
                    trailer_wear.track(self.trailer, self.user_id, v, trailers, now)
                except Exception:  # noqa: BLE001  # a trailer's wear must never stop the tracker
                    jlog.exception("driver #%s: trailer wear check failed", self.user_id)
                try:
                    from .. import gametime
                    if not self.demo:
                        gametime.advance(self.game_age, self.user_id, v)
                except Exception:  # noqa: BLE001  # nor may a registration's clock
                    jlog.exception("driver #%s: game time count failed", self.user_id)
                self.hos.demo = self.demo
                self.hos.feed(v, self.truck_id, self.job_id)
                try:
                    from .. import fuelalerts
                    fuelalerts.check(self.user_id, v.get("game"), v.get("x") or 0, v.get("z") or 0, now)
                except Exception:  # noqa: BLE001  # an alert must never stop the tracker
                    jlog.exception("driver #%s: diesel alert check failed", self.user_id)
                self._remember_road(v, now)
                if v["on_job"] and not self.job_id:
                    self._start(v, trailers, resume=True)
                if self.job_id and v["on_job"]:
                    self._track(v, now)
                if not self.job_id and not v["on_job"]:
                    self._empty(v, now)
                else:
                    self._empty_flush()
            # A swapped truck shows the old truck's level for a while, then leaps to its own: the size of the tank
            # is part of which truck it is, and its level only counts once it has driven.
            truck = self._fuel_id(v)
            same_truck = truck == self.fuel_truck
            if not same_truck:
                self.fuel_new = self.fuel_truck is not None
                self.fuel_truck, self.fuel_hist = truck, []
            elif self.prev and v["game_time_abs"] < self.prev["game_time_abs"]:    # an older save was loaded
                self.fuel_hist, self.refuel_start = [], None
                self.reloaded = now
            if self.reloaded and not same_truck:
                self.reloaded = None
            elif self.reloaded and now - self.reloaded >= 3 and v["fuel"] > 0.5 and v["game_time_abs"] > 0:
                self.reloaded = None         # the save has loaded: take back the fill-ups it doesn't have
                cap, acap = v["fuel_capacity"], v["adblue_capacity"]
                fuel_prices.rewind(self.user_id, v["game"], v["game_time_abs"], v["fuel"] / cap * 100 if cap else None,
                                   v["adblue"] / acap * 100 if acap else None, now)
            elif self.reloaded and now - self.reloaded > 60:
                self.reloaded = None
            if abs(v["speed"]) > 2:
                self.fuel_new = False
            if self.fuel_new:
                self.fuel_hist, self.refuel_start = [], None
            self.adblue.feed(v, now, self.job_id, same_truck and not self.fuel_new)
            # While a save loads the game reports an empty tank for a moment, then the real level. Keep those
            # 0 L readings out, or a refuel event raised on load would look like a fill from empty.
            self.fuel_hist = [(t, f) for t, f in self.fuel_hist if now - t < 120] +                 ([(now, v["fuel"])] if v["fuel"] > 0.5 else [])
            # The game raises "refuel" when the pump starts and "refuel_paid" only when the driver closes the
            # pump screen, which can be minutes later - long after the 2-minute history forgot the low level.
            if v.get("refuel") and not (self.prev or {}).get("refuel") and v["fuel"] > 0.5 and not self.fuel_new:
                self.refuel_start = (now, truck, min(f for _t, f in self.fuel_hist))
            self._licence(self.cdl.feed, v, self.job_id, now, self.demo)
            if not first:
                self._events(v)
            self._confirm_refuel(v, now)
            self._drops(v, now)
            self._finish(v, now)
            self.prev = v
            self.last_t = None if v["paused"] else now

    def _empty(self, v, now):
        """Driving with no load: kilometres and the fuel burned, per truck, kept by the day (Insights: fuel by load
        weight, empty miles). Jumps (a teleport, a save loading) and refuels between two frames aren't counted."""
        e = getattr(self, "_mt", None)
        if not self.truck_id:
            return
        if e is None or e["truck"] != self.truck_id:
            self._empty_flush()
            self._mt = {"truck": self.truck_id, "odo": v["odometer"], "fuel": v["fuel"], "km": 0.0, "l": 0.0, "t": now}
            return
        d = v["odometer"] - e["odo"]
        if 0 < d < 2:
            e["km"] += d
        f = e["fuel"] - v["fuel"]
        if 0 < f < 2:
            e["l"] += f
        e["odo"], e["fuel"] = v["odometer"], v["fuel"]
        if now - e["t"] >= 30:
            self._empty_flush(keep=True)

    def _empty_flush(self, keep=False):
        e = getattr(self, "_mt", None)
        if e is None:
            return
        if e["km"] > 0.01:
            try:
                from .. import analysis
                analysis.record_empty(self.user_id, e["truck"], e["km"], e["l"])
            except Exception:  # noqa: BLE001  # never stop the tracker over a statistic
                jlog.exception("driver #%s: couldn't record empty driving", self.user_id)
        e["km"], e["l"], e["t"] = 0.0, 0.0, time.time()
        if not keep:
            self._mt = None

    @staticmethod
    def _fuel_id(v):
        return v["truck_id"], v["license_plate"], v["fuel_capacity"]

    def _licence(self, fn, *args):
        """The licence and drivers test run on the side: a fault there must never stop jobs from being tracked."""
        try:
            fn(*args)
        except Exception:  # noqa: BLE001
            if time.time() - getattr(self, "_licence_err", 0) > 60:
                self._licence_err = time.time()
                jlog.exception("driver #%s: licence tracking failed", self.user_id)

    def _job_game(self):
        if getattr(self, "_jg", (None, None))[0] != self.job_id:
            self._jg = (self.job_id, db.val("SELECT COALESCE(game,'ats') FROM jobs WHERE id=?", (self.job_id,)))
        return self._jg[1]

    def _reconcile(self, v):
        """The job was delivered/cancelled while we weren't watching (app restarted, game closed on the
        results screen...): if the plugin's last result belongs to our open job, settle it now."""
        if v["on_job"] or not v["job_starting_time"]:
            return v
        row = db.one("SELECT id FROM jobs WHERE user_id=? AND status='in_progress' AND game_time_start=? "
                     "AND COALESCE(game,'ats')=? ORDER BY id DESC LIMIT 1", (self.user_id, v["job_starting_time"], v["game"]))
        if not row:
            return v
        self.job_id = row["id"]
        if not (v["job_delivered"] or v["job_cancelled"]) and (v["job_finished_time"] or 0) >= v["job_starting_time"]:
            # the event flag has already cleared (game paused on the results screen, flags reset...), but the
            # plugin still holds the job's result: a delivery has revenue, a cancellation a penalty
            if v["job_delivered_revenue"] > 0 and not v["job_cancelled_penalty"]:
                v = dict(v, job_delivered=True)
            elif v["job_cancelled_penalty"] > 0 and not v["job_delivered_revenue"]:
                v = dict(v, job_cancelled=True)
        if v["job_delivered"]:
            self.sig["delivered"] = None
        elif v["job_cancelled"]:
            self.sig["cancelled"] = None
        return v

    # ------------------------------------------------------------ pieces
    def _truck(self, v, now):
        if not v["truck_id"]:
            return
        plate = v["license_plate"]
        key = (v["truck_id"], plate)
        # a quick job always comes with the game's own truck: the company never owns, repairs or sells it
        quick = bool(v["on_job"]) and v["job_market"] == "quick_job"
        if key == getattr(self, "_truck_key", None) and self._truck_row:
            row = self._truck_row
        else:
            row = db.one("SELECT * FROM trucks WHERE game_truck_id=? AND plate=? AND status NOT IN ('sold','returned')", key)
        if not row:
            lent = db.one("SELECT * FROM trucks WHERE game_truck_id=? AND plate=? AND quick_job=1 AND status='returned' "
                          "ORDER BY id DESC LIMIT 1", key)
            if lent and not quick:
                return                      # the borrowed truck still on screen after its quick job: not a new truck
            if lent:                        # lent again (a quick job picked up after a restart)
                db.update("trucks", lent["id"], status="active", assigned_user_id=self.user_id, last_seen=now)
                row = db.one("SELECT * FROM trucks WHERE id=?", (lent["id"],))
        if not row and db.setting("auto_create_trucks") == "1":
            tid = db.insert("trucks", game_truck_id=v["truck_id"], brand=v["truck_brand"] or v["truck_brand_id"],
                            model=v["truck_name"] or v["truck_id"], plate=plate,
                            plate_country=v["license_plate_country"], odometer=v["odometer"],
                            fuel_capacity=v["fuel_capacity"], assigned_user_id=self.user_id, game=v["game"],
                            auto_detected=1, quick_job=int(quick), created_at=now, last_seen=now)
            row = db.one("SELECT * FROM trucks WHERE id=?", (tid,))
            jlog.info("driver #%s: new %s added to the fleet #%s %s %s (%s)", self.user_id,
                      "quick-job truck" if quick else "truck", tid, v["truck_brand"], v["truck_name"], plate)
            if quick:
                db.notify(self.user_id, f"Quick-job truck: {v['truck_brand']} {v['truck_name']} ({plate}). The game lends it "
                                        f"for this job, so it isn't charged for repairs and can't be sold.", f"/fleet/truck/{tid}")
            else:
                db.notify(self.user_id, f"New truck detected: {v['truck_brand']} {v['truck_name']} ({plate})", f"/fleet/truck/{tid}")
        if not row:
            return
        if quick and not row.get("quick_job"):  # a truck first seen a moment before its quick job had loaded
            db.update("trucks", row["id"], quick_job=1)
            row = dict(row, quick_job=1)
        self._truck_key, self._truck_row = key, row
        self.truck_id = row["id"]
        wear = [v["wear_engine"], v["wear_transmission"], v["wear_cabin"], v["wear_chassis"], v["wear_wheels"]]
        from .. import crewtrips
        if not hasattr(self, "_tw") or now - self._tw > 5:  # throttle DB writes
            self._tw = now
            db.update("trucks", row["id"], odometer=v["odometer"], wear_engine=wear[0], wear_transmission=wear[1],
                      wear_cabin=wear[2], wear_chassis=wear[3], wear_wheels=wear[4], last_seen=now)
            crewtrips.seen(row["id"])
        if key != getattr(self, "_wear_key", None):
            # another truck (a quick job's, or the driver switched): its wear is not a repair of the last one
            self._wear_key, self.last_wear = key, None
        if not row.get("quick_job"):
            from .. import shop
            try:
                shop.follow(self.shop_wear, row["id"], self.user_id, v.get("game_time_abs") or 0, sum(wear) * 100, now)
            except Exception:  # noqa: BLE001  # the shop's credit must never stop the tracker
                jlog.exception("driver #%s: shop credit check failed", self.user_id)
        # in-game repair: wear drops noticeably (a quick-job truck is the game's: it repairs it for free)
        if self.last_wear and sum(self.last_wear) - sum(wear) > 0.01 and not row.get("quick_job"):
            drop = sum(self.last_wear) - sum(wear)
            self.shop_wear["wrote"] = 0             # remember the new level with the next frame
            drop = shop.absorb(row["id"], drop * 100, self.user_id) / 100   # what the company's own shop already fixed is free
            from .. import nightschool             # a driver who passed the mechanic course pays less
            bill = round(drop * 100 * db.setting_f("repair_cost_per_pct", 40) * nightschool.repair_factor(self.user_id), 2)
            cost, covered = insurance.claim(v.get("game") or row.get("game"), bill)   # the policy pays its part
            from .. import warranty
            cost, under = warranty.cover(row["id"], cost)                             # then the truck's warranty
            note = f"In-game repair detected ({drop * 100:.1f}% wear removed)" + \
                (f". Warranty paid {db.setting('currency', '$')}{under:,.2f}." if under else "")
            db.insert("maintenance", truck_id=row["id"], kind="repair", cost=cost, bill=bill, insured=covered,
                      odometer=v["odometer"], notes=note,
                      user_id=self.user_id, auto=1, created_at=now)
            from .. import owneroperator
            if owneroperator.active(self.user_id):      # an owner-operator pays for repairs to their own truck
                economy.post("repairs", -cost, f"Repair {row['brand']} {row['model']} ({row['plate']}) - own truck",
                             account="driver", user_id=self.user_id)
            elif db.setting("auto_charge_repairs") == "1":
                economy.post("repairs", -cost, f"Repair {row['brand']} {row['model']} ({row['plate']})")
        self.last_wear = wear

    def _start(self, v, trailers, resume=False):
        now = time.time()
        if resume:
            row = db.one("SELECT * FROM jobs WHERE user_id=? AND status='in_progress' AND cargo_id=? "
                         "AND destination_city=? AND source_city=? AND (game_time_start=? OR ?=0) "
                         "AND COALESCE(game,'ats')=? ORDER BY id DESC LIMIT 1",
                         (self.user_id, v["cargo_id"], v["destination_city"], v["source_city"],
                          v["job_starting_time"], v["job_starting_time"], v["game"]))
            if not row and self.trip and v["job_starting_time"]:     # a multidrop trip's cargo may have changed at a stop
                row = db.one("SELECT * FROM jobs WHERE user_id=? AND status='in_progress' AND source_city=? AND game_time_start=? "
                             "AND COALESCE(game,'ats')=? ORDER BY id DESC LIMIT 1", (self.user_id, v["source_city"], v["job_starting_time"], v["game"]))
                row = row if row and multidrop.belongs(row, self.trip) else None
            if row:
                self.job_id = row["id"]
                jlog.info("driver #%s: picked up open job #%s again (%s %s -> %s)", self.user_id, row["id"], v["cargo"],
                          v["source_city"], v["destination_city"])
                self.last_fuel = v["fuel"]
                self._pos = None                 # picked up again: don't measure a jump from where we were before
                return
        # an older unfinished job in THIS game is abandoned (a job open in the other game keeps waiting)
        for old in db.q("SELECT id FROM jobs WHERE user_id=? AND status='in_progress' AND COALESCE(game,'ats')=?",
                        (self.user_id, v["game"])):
            db.update("jobs", old["id"], status="abandoned", finished_at=now)
            db.insert("job_events", job_id=old["id"], user_id=self.user_id, kind="lost", amount=0, created_at=now,
                      detail=f"Closed as abandoned by the tracker: another job started in the game "
                             f"({v['cargo']}, {v['source_city']} to {v['destination_city']}). If it was delivered, "
                             "it's found in the save and paid.")
        unlicensed = cdl.blocked(self.user_id) and not self.demo and not cdl.active_test(self.user_id)
        from .. import medcard
        no_card = medcard.blocked(self.user_id) and not self.demo and not cdl.active_test(self.user_id)
        trailer = next((t for t in trailers if t.get("attached")), None)
        contract = find_contract(self.user_id, v)
        light = contract if contract and not contract["heavy_enough"] else None     # right load, under the minimum weight
        contract = None if light else contract
        self.job_id = db.insert(
            "jobs", user_id=self.user_id, truck_id=self.truck_id, game=v["game"], source="telemetry",
            status="in_progress", source_city=v["source_city"], source_company=v["source_company"],
            destination_city=v["destination_city"], destination_company=v["destination_company"],
            source_city_id=v["source_city_id"], destination_city_id=v["destination_city_id"],
            cargo=v["cargo"], cargo_id=v["cargo_id"], cargo_mass=v["cargo_mass"], unit_count=v["unit_count"],
            market=v["job_market"], special=int(v["special_job"]),
            trailer_name=(trailer or {}).get("name", "") or (trailer or {}).get("body_type", ""),
            planned_km=v["planned_distance_km"], odo_start=v["odometer"], odo_end=v["odometer"],
            income=v["job_income"], truck_wear_start=max(v["wear_engine"], v["wear_transmission"], v["wear_cabin"],
                                                         v["wear_chassis"], v["wear_wheels"]),
            game_time_start=v["job_starting_time"] or v["game_time_abs"], game_time_deadline=v["job_delivery_time_abs"] or None,
            contract_id=contract["id"] if contract else None,
            flags=",".join((["joined-late"] if not self.seen_idle else []) + (["no-licence"] if unlicensed else [])
                           + (["no-medical-card"] if no_card else [])),
            started_at=now)
        jlog.info("driver #%s: job #%s STARTED in %s: %s (%.1f t) %s, %s -> %s, %s; pays %s; %.0f km planned; truck #%s; "
                  "contract %s%s", self.user_id, self.job_id, v["game"].upper(), v["cargo"], v["cargo_mass"] / 1000,
                  v["source_company"], v["source_city"], v["destination_city"], v["destination_company"], v["job_income"],
                  v["planned_distance_km"], self.truck_id, contract["id"] if contract else "none",
                  "" if self.seen_idle else " (joined mid-job: flagged joined-late)")
        if contract:
            db.update("contracts", contract["id"], status="assigned", assigned_user_id=self.user_id, job_id=self.job_id)
        elif light:
            from .. import contracts
            contracts.too_light(light, self.job_id, self.user_id, v["cargo_mass"])
        self.last_fuel = v["fuel"]
        self.last_pt = None
        self.jumps, self._pos = 0, None
        # picked up here (not joined mid-route): this is where the source city is. Kept until the delivery
        # passes the anti-cheat checks, so a faked trip can't move a city on the map.
        self._pickup = (v["game"], v["source_city"], v["x"], v["z"]) if self.seen_idle else None
        db.insert("job_events", job_id=self.job_id, user_id=self.user_id, kind="started",
                  detail=f"{v['cargo']} {v['source_city']} → {v['destination_city']}", x=v["x"], z=v["z"],
                  created_at=now)
        self._compliance_at_start(v)

    ROAD_CELL = 400      # one remembered point per 400 m square: driving the same road again adds nothing
    ROAD_DAILY_CAP = 4000   # new road squares one driver can add per day (a long day of real driving is ~1,500)

    def _remember_road(self, v, now):
        """Builds the Fleet Map's road layer from where trucks actually drive (on a job or not).
        Telemetry can come from a tampered agent, so only physically plausible movement is learned:
        no jumps (teleports) unless a ferry/train moved the truck, and a daily cap per driver."""
        if getattr(self, "demo", False) or v["game"] not in ("ats", "ets2") or abs(v["speed"]) < 2:
            return
        x, z = v["x"], v["z"]
        if not (abs(x) < 3e6 and abs(z) < 3e6):
            return
        if self._road:
            moved, dt = math.hypot(x - self._road[0], z - self._road[1]), now - self._road[2]
            if moved < 250 or dt < 1:
                return
            # trucks cover at most ~60 m of map per real second; anything far beyond that was not driven
            if moved > 3000 + 80 * dt and not (v["ferry"] or v["train"]):
                self._road = (x, z, now)
                return
        if now - getattr(self, "_road_cap_t", 0) > 600:          # re-count at most every 10 minutes
            self._road_cap_t = now
            self._road_today = db.val("SELECT COUNT(*) FROM road_points WHERE user_id=? AND t>?",
                                      (self.user_id, now - 86400), 0)
        if self._road_today >= self.ROAD_DAILY_CAP:
            return
        self._road = (x, z, now)
        self._road_today += 1
        c = self.ROAD_CELL
        db.ex("INSERT OR IGNORE INTO road_points(game, cx, cz, x, z, user_id, t) VALUES (?,?,?,?,?,?,?)",
              (v["game"], int(x // c), int(z // c), round(x, 1), round(z, 1), self.user_id, now))

    def _remember_place(self, game, name, x, z):
        """A pickup or delivery tells us where that city really is in the game world."""
        if getattr(self, "demo", False) or not name or game not in ("ats", "ets2") or (not x and not z):
            return
        row = db.one("SELECT id, x, z, visits FROM map_places WHERE game=? AND name=?", (game, name))
        if row:
            n = min(row["visits"], 50)
            db.update("map_places", row["id"], x=(row["x"] * n + x) / (n + 1), z=(row["z"] * n + z) / (n + 1),
                      visits=row["visits"] + 1, updated_at=time.time())
        else:
            db.insert("map_places", game=game, name=name[:64], x=x, z=z, updated_at=time.time())

    def _compliance_at_start(self, v):
        """Pre-trip DVIR and out-of-service defects are checked when a load is picked up."""
        g = v["game"] if v["game"] in ("ats", "ets2") else "ats"
        gm = compliance.log_min(self.user_id, g, v["game_time_abs"]) or None    # on the logbook clock
        self.pretrip_due = None
        if db.setting("dvir_required") == "1" and not compliance.has_pretrip(self.user_id, self.truck_id, g):
            if compliance.pretrip_grace() > 0:
                self.pretrip_due = (self.job_id, time.time(), gm, g)    # a report filed in the next few minutes still counts
            else:
                self._pretrip_missed(gm, g)
        if compliance.open_defects(self.truck_id):
            compliance.record_violation(self.user_id, "DEFECT-OOS", f"job{self.job_id}", gm,
                                        compliance.RULE_TEXT["DEFECT-OOS"], fine=db.setting_f("oos_fine", 1500),
                                        job_id=self.job_id, game=g)
        self.inspect_at = compliance.plan_inspection()
        try:
            from .. import roadside
            roadside.plan(self, v)              # weigh station, theft and breakdown odds for this load
        except Exception:  # noqa: BLE001
            jlog.exception("driver #%s: roadside planning failed", self.user_id)

    def _pretrip_missed(self, gm, g):
        compliance.record_violation(self.user_id, "DVIR-PRE", f"job{self.job_id}", gm,
                                    compliance.RULE_TEXT["DVIR-PRE"], fine=db.setting_f("dvir_fine", 250),
                                    job_id=self.job_id, game=g)

    def _check_pretrip(self, now):
        """The grace period after a load starts: a pre-trip report filed in it counts; after it, the fine."""
        job, start, gm, g = self.pretrip_due
        if job != self.job_id or db.setting("dvir_required") != "1":   # another load, or DVIR turned off
            self.pretrip_due = None
            return
        if now - self._pretrip_t < 3:               # at most every 3 s
            return
        self._pretrip_t = now
        grace = compliance.pretrip_grace()
        if compliance.has_pretrip(self.user_id, self.truck_id, g, start, grace=grace):
            self.pretrip_due = None
            return
        if now >= start + grace * 60:
            self.pretrip_due = None
            self._pretrip_missed(gm, g)

    def _load_acc(self):
        j = db.one("SELECT odo_start, max_speed, speeding_s, driving_s, fuel_used, cargo_damage, driven_km "
                   "FROM jobs WHERE id=?", (self.job_id,))
        if not j:
            return None
        self.acc = {k: (j[k] or 0) for k in j}
        self.acc["odo_start"] = j["odo_start"]
        avg = db.val("SELECT avg_speed FROM jobs WHERE id=?", (self.job_id,), 0) or 0
        self.acc["moving_km"] = avg * self.acc["driving_s"] / 3600
        self.acc_job, self.acc_flush = self.job_id, 0
        return self.acc

    def flush(self, odo=None):
        if not self.job_id or getattr(self, "acc_job", None) != self.job_id:
            return
        a = self.acc
        upd = {k: a[k] for k in ("max_speed", "speeding_s", "driving_s", "fuel_used", "cargo_damage", "driven_km")}
        # from the speedometer: the game's odometer runs on map scale, so odometer/time overstates speed
        upd["avg_speed"] = round(a["moving_km"] / (a["driving_s"] / 3600), 1) if a["driving_s"] > 30 else 0
        if odo is not None:
            upd["odo_end"] = odo
        from .. import trailer_wear
        own = trailer_wear.hooked(self.trailer)      # the company's own trailer hauling it, for the Profit Planner
        if own:
            upd["trailer_id"] = own
        db.update("jobs", self.job_id, **upd)

    def _track(self, v, now):
        dt = min(2.0, now - self.last_t) if self.last_t else 0
        a = self.acc if getattr(self, "acc_job", None) == self.job_id else self._load_acc()
        if a is None:
            self.job_id = None
            return
        kmh = abs(v["speed_kmh"])
        # the truck can't move kilometres between two frames unless a ferry/train (or the game's own
        # teleport) moved it; count unexplained jumps for the anti-cheat review
        if self._pos and now - self._pos[2] < 5 and not (v["ferry"] or v["train"]):
            if math.hypot(v["x"] - self._pos[0], v["z"] - self._pos[1]) > 2500:
                self.jumps += 1
        self._pos = (v["x"], v["z"], now)
        a["max_speed"] = max(a["max_speed"], kmh)
        a["cargo_damage"] = max(a["cargo_damage"], v["cargo_damage"])
        if a["odo_start"] is not None and v["odometer"] >= a["odo_start"]:
            a["driven_km"] = round(v["odometer"] - a["odo_start"], 2)
        if kmh > 2:
            a["driving_s"] += dt
            a["moving_km"] += kmh * dt / 3600
            if now - getattr(self, "_tol_t", 0) > 10:  # re-read the setting at most every 10 s
                self._tol, self._tol_t = db.setting_f("speeding_tolerance_kmh", 5), now
            if v["speed_limit_kmh"] > 1 and kmh > v["speed_limit_kmh"] + self._tol:
                a["speeding_s"] += dt
        if self.last_fuel is not None and v["fuel"] < self.last_fuel:
            a["fuel_used"] = round(a["fuel_used"] + (self.last_fuel - v["fuel"]), 3)
        self.last_fuel = v["fuel"]
        if now - self.acc_flush >= 2:
            self.acc_flush = now
            self.flush(v["odometer"])
        if self.pretrip_due:
            self._check_pretrip(now)
        # planned roadside inspection: at the first stop after that point of the route
        if (self.inspect_at is not None and v["planned_distance_km"] and abs(v["speed"]) < 0.5
                and a["driven_km"] >= self.inspect_at * v["planned_distance_km"]):
            self.inspect_at = None
            from .. import trailer_wear
            compliance.inspect(self.user_id, v, self.job_id, self.truck_id, trailer_id=trailer_wear.hooked(self.trailer),
                               share=not getattr(self, "demo", False))
        # route trail point every ~500 m or 60 s
        x, z = v["x"], v["z"]
        if (self.last_pt is None or math.hypot(x - self.last_pt[0], z - self.last_pt[1]) > 500
                or now - self.last_pt_t > 60):
            db.ex("INSERT INTO job_points(job_id, t, x, z, speed) VALUES (?,?,?,?,?)",
                  (self.job_id, now, x, z, round(kmh, 1)))
            self.last_pt, self.last_pt_t = (x, z), now
        try:                                    # 2.2.07: driving moments for the scorecard, roadside events
            from .. import roadside, scorecard
            scorecard.watch(self, v, now, getattr(self, "_tol", 5.0))
            roadside.watch(self, v, now, a)
        except Exception:  # noqa: BLE001  # a scorecard or roadside failure must never stop a load being tracked
            jlog.exception("driver #%s: scorecard / roadside check failed", self.user_id)

    def _events(self, v):
        now = time.time()
        for flag, (kind, amt_key, category, detail) in EVENT_KINDS.items():
            sig = (v[flag], v[amt_key])
            if v[flag] and sig != self.sig.get(kind):
                amount = float(v[amt_key])
                if kind == "refuel":
                    # The game also raises this event when a job or truck is loaded, without any fuel
                    # being added. Only book it once the tank level actually rises.
                    base = min((f for _t, f in self.fuel_hist), default=v["fuel"])
                    rs = self.refuel_start
                    if rs and rs[1] == self._fuel_id(v) and now - rs[0] < 1800:
                        base = min(base, rs[2])
                    self.refuel_start = None
                    self.pending_refuel = {"t": now, "litres": amount, "base": base, "truck": self._fuel_id(v),
                                           "game": v["game"], "x": v["x"], "z": v["z"],
                                           "job_id": self.job_id}
                    self.sig[kind] = sig
                    continue
                book_event(self.user_id, kind, amount, detail(v), self.job_id, v["x"], v["z"], now,
                           licence=lambda: self._licence(self.cdl.fine, v, self.job_id, now, self.demo))
            self.sig[kind] = sig

    def _confirm_refuel(self, v, now):
        p = self.pending_refuel
        if not p:
            return
        if self._fuel_id(v) != p["truck"] or now - p["t"] > 120:
            self.pending_refuel = None      # truck swapped / nothing happened: phantom event
            jlog.debug("driver #%s: refuel event ignored (the tank didn't fill - the game raises it on load too)",
                       self.user_id)
            return
        if v["fuel"] > 0.5:                 # a 0 L reading is a save loading, not an empty tank
            p["base"] = min(p["base"], v["fuel"])
        if v["fuel"] - p["base"] >= max(1.0, 0.5 * p["litres"]):
            self.pending_refuel = None
            cap = v["fuel_capacity"]
            fuel_prices.book(self.user_id, "fuel", p["litres"], p["game"], p["x"], p["z"], p["job_id"],
                             round(p["base"] / cap * 100) if cap else None, round(v["fuel"] / cap * 100) if cap else None,
                             v["game_time_abs"])

    def _drops(self, v, now):
        """The Multi Drop Plugin's stops done on this job."""
        if not self.job_id or not self.trip:
            return
        seen = (self.job_id, self.trip["done"], tuple(s["pay"] for s in self.trip["stops"]),
                round((now - self.trip["age"]) / 60))         # when it was logged: the same trip taken again is another
        if seen == self._trip_seen:
            return
        try:
            multidrop.follow(db.one("SELECT id, user_id, started_at FROM jobs WHERE id=?", (self.job_id,)), self.trip, v["x"], v["z"], now)
            self._trip_seen = seen
        except Exception:  # noqa: BLE001  # a stop must never stop the tracker
            jlog.exception("driver #%s: multidrop stop not recorded", self.user_id)

    def _finish(self, v, now):
        dsig = delivered_sig(v)
        if v["job_delivered"] and dsig != self.sig.get("delivered"):
            if self.job_id:
                self.flush(v["odometer"])
                stops = multidrop.paid(self.job_id)          # the game's result only has what the last stop paid
                db.update("jobs", self.job_id, status="delivered", revenue=round(v["job_delivered_revenue"] + stops, 2),
                          game_xp=v["job_delivered_earned_xp"], cargo_damage=v["job_delivered_cargo_damage"],
                          driven_km=round(v["job_delivered_distance_km"], 2) or None,
                          autopark=int(v["job_delivered_autopark_used"]),
                          autoload=int(v["job_delivered_autoload_used"]),
                          truck_wear_end=max(v["wear_engine"], v["wear_transmission"], v["wear_cabin"],
                                             v["wear_chassis"], v["wear_wheels"]),
                          game_time_end=v["job_finished_time"] or v["game_time_abs"], finished_at=now)
                self._fix_km()
                if stops and not self.remote:                # the offer may only have been the last stop's
                    db.ex("UPDATE jobs SET income=MAX(income, revenue) WHERE id=? AND income>0 AND revenue>income*2+1000", (self.job_id,))
                db.insert("job_events", job_id=self.job_id, user_id=self.user_id, kind="delivered",
                          amount=v["job_delivered_revenue"], detail="Last stop delivered" if stops else "Delivered", x=v["x"], z=v["z"], created_at=now)
                self._close_contract()
                dest = db.val("SELECT destination_city FROM jobs WHERE id=?", (self.job_id,))
                problems = self._flag_check(self.job_id)
                if not problems and not v["paused"]:
                    if getattr(self, "_pickup", None):
                        self._remember_place(*self._pickup)
                    self._remember_place(v["game"], dest, v["x"], v["z"])
                    if not getattr(self, "demo", False):
                        try:
                            from .. import explore
                            src = db.val("SELECT source_city FROM jobs WHERE id=?", (self.job_id,))
                            for city in (src, dest):
                                explore.visit(v["game"], city, self.user_id)
                        except Exception:
                            jlog.exception("driver #%s: couldn't record the cities visited", self.user_id)
                self._pickup = None
                hold_all = self.remote and db.setting("agent_jobs_need_approval") == "1"
                jlog.info("driver #%s: job #%s DELIVERED: revenue %s, xp %s, cargo damage %.1f%%, %.1f km, autopark %s, "
                          "autoload %s; anti-cheat: %s%s", self.user_id, self.job_id, v["job_delivered_revenue"],
                          v["job_delivered_earned_xp"], v["job_delivered_cargo_damage"] * 100,
                          v["job_delivered_distance_km"], v["job_delivered_autopark_used"],
                          v["job_delivered_autoload_used"], ", ".join(problems) if problems else "passed",
                          " - held for review" if problems or hold_all else " - paid")
                pay_or_hold(self.job_id, self.user_id, problems, hold_all)
                self._share_load()
                self._hand_back(now)
                self.job_id = None
        self.sig["delivered"] = dsig

        csig = cancelled_sig(v)
        if v["job_cancelled"] and csig != self.sig.get("cancelled"):
            if self.job_id:
                self.flush(v["odometer"])
                pen = float(v["job_cancelled_penalty"])
                db.update("jobs", self.job_id, status="cancelled", penalty=pen, finished_at=now,
                          game_time_end=v["job_finished_time"] or v["game_time_abs"])
                book_cancel(self.job_id, self.user_id, pen, now)
                jlog.info("driver #%s: job #%s CANCELLED in the game, penalty %.2f", self.user_id, self.job_id, pen)
                self._share_load()
                self._hand_back(now)
                self.job_id = None
        self.sig["cancelled"] = csig

        # job vanished without an event (e.g. profile change) - abandon after 15 s
        if self.job_id and not v["on_job"] and not v["paused"]:
            self.off_job_since = self.off_job_since or now
            if now - self.off_job_since > 15:
                self.flush()
                db.update("jobs", self.job_id, status="abandoned", finished_at=now)
                db.insert("job_events", job_id=self.job_id, user_id=self.user_id, kind="lost", amount=0, created_at=now,
                          detail="Closed as abandoned by the tracker: the job was gone from the game for 15 s without "
                                 "a delivery or cancel (a profile change?). If it was delivered, it's found in the "
                                 "save and paid.")
                jlog.info("driver #%s: job #%s ABANDONED (gone from the game for 15 s without a delivery or cancel)",
                          self.user_id, self.job_id)
                self._hand_back(now)
                self.job_id = None
        else:
            self.off_job_since = None

    def _hand_back(self, now):
        """A quick job ended: its truck goes back to the game, so it leaves the fleet (shown as returned)."""
        tid = db.val("SELECT truck_id FROM jobs WHERE id=?", (self.job_id,))
        if tid and db.val("SELECT quick_job FROM trucks WHERE id=? AND status NOT IN ('sold','returned')", (tid,)):
            db.update("trucks", tid, status="returned", assigned_user_id=None, last_seen=now)
            self._truck_key = self._truck_row = None
            jlog.info("driver #%s: quick-job truck #%s handed back to the game", self.user_id, tid)

    def _fix_km(self):
        db.ex("UPDATE jobs SET driven_km = COALESCE(driven_km, MAX(0, odo_end - odo_start)) WHERE id=?", (self.job_id,))

    def _close_contract(self):
        j = db.one("SELECT contract_id FROM jobs WHERE id=?", (self.job_id,))
        if j and j["contract_id"]:
            db.update("contracts", j["contract_id"], status="completed", completed_at=time.time(), job_id=self.job_id)

    def _flag_check(self, job_id):
        """check_load with what this tracker saw of the drive."""
        if getattr(self, "demo", False):  # the simulator compresses time, so speed checks don't apply
            flags = [f for f in (db.val("SELECT flags FROM jobs WHERE id=?", (job_id,)) or "").split(",") if f]
            db.update("jobs", job_id, flags=",".join(sorted(set(flags + ["demo"]))))
            return []
        a = self.acc if getattr(self, "acc_job", None) == job_id else {}
        return check_load(job_id, a.get("moving_km", 0), a.get("driven_km", 0), self.jumps)

    def _share_load(self):
        """This PC's own driver finished a load: the companies joined with a code may have missed it (offloads.py)."""
        if not self.remote and not getattr(self, "demo", False):
            from .. import offloads
            offloads.share(self.job_id)


def find_contract(uid, v, before=None):
    """The Dispatch contract this load does for this driver, or None. before: only one that was there by then."""
    return db.one("SELECT *, cargo_mass_ok(?, min_mass_t) heavy_enough FROM contracts WHERE status IN ('open','assigned') AND "
                  "(assigned_user_id IS NULL OR assigned_user_id=?) AND crew_id IS NULL "
                  "AND created_at<=? AND link_by='' AND (link_from='' OR (link_state='ok' AND status='assigned')) "      # a linked company's: only once it's this one's
                  "AND (destination_city=? COLLATE NOCASE OR (COALESCE(destination_city_id,'')!='' AND destination_city_id=?)) "
                  "AND (source_city='' OR source_city=? COLLATE NOCASE "
                  "     OR (COALESCE(source_city_id,'')!='' AND source_city_id=?)) "
                  "AND (cargo='' OR cargo=? COLLATE NOCASE OR (cargo_id!='' AND cargo_id=?)) "
                  "AND game=? "
                  "AND (COALESCE(source_company,'')='' OR source_company=? COLLATE NOCASE) "
                  "AND (COALESCE(destination_company,'')='' OR destination_company=? COLLATE NOCASE) "
                  "ORDER BY heavy_enough DESC, (COALESCE(source_company,'')!='') + (COALESCE(destination_company,'')!='') "
                  "+ (cargo!='') DESC, id LIMIT 1",
                  (v["cargo_mass"], uid, before or 1e12, v["destination_city"], v["destination_city_id"].split(".")[-1].lower(),
                   v["source_city"], v["source_city_id"].split(".")[-1].lower(), v["cargo"],
                   v["cargo_id"].split(".")[-1].lower(), v["game"],
                   v["source_company"], v["destination_company"])) \
        if _has_mass_fn() else None


def book_event(uid, kind, amount, detail, job_id, x, z, at, licence=None):
    """A fine, toll, ferry or train on the road: the logbook line, who pays, and the load's own total."""
    category = next(c for k, _a, c, _d in EVENT_KINDS.values() if k == kind)
    db.insert("job_events", job_id=job_id, user_id=uid, kind=kind, amount=amount, detail=detail, x=x, z=z, created_at=at)
    if kind == "fine" and licence:
        licence()
    jlog.info("driver #%s: %s %.2f - %s (job #%s)", uid, kind, amount, detail, job_id)
    if kind == "fine":
        bank.fine(uid, category, amount, f"Fine: {cdl.OFFENCES[detail][2] if detail in cdl.OFFENCES else detail}", job_id)
    else:
        economy.post(category, -amount, f"{kind.title()}: {detail} ({economy.user_name(uid)})", job_id=job_id)
    if job_id and kind in JOB_COL:
        col = JOB_COL[kind]
        db.ex(f"UPDATE jobs SET {col} = {col} + ? WHERE id=?", (amount, job_id))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter


def pay_or_hold(job_id, uid, problems, hold_all, reason="remote driver"):
    """Pay a delivered load, or keep it for a manager when something about it is off or every remote load is checked."""
    if not problems and not hold_all:
        return economy.settle_job(job_id)
    db.update("jobs", job_id, status="pending_review")                 # nothing is paid until a manager has looked at it
    why = ", ".join(problems) if problems else reason
    for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
        db.notify(m["id"], f"Delivery #{job_id} by {economy.user_name(uid)} is held for review ({why}).", f"/jobs/{job_id}", "warning")
    db.notify(uid, f"Your delivery #{job_id} is waiting for a manager's approval.", f"/jobs/{job_id}", "warning")


def book_cancel(job_id, uid, pen, at):
    db.insert("job_events", job_id=job_id, user_id=uid, kind="cancelled", amount=pen, detail="Job cancelled", created_at=at)
    economy.post("cancellation", -pen, f"Cancelled job #{job_id}", job_id=job_id)
    stops = multidrop.paid(job_id)
    if stops:                                                # the game paid those before it was cancelled
        economy.post("freight", stops, f"Stops delivered before job #{job_id} was cancelled", job_id=job_id)
    db.ex("UPDATE contracts SET status='open', job_id=NULL WHERE job_id=?", (job_id,))


def check_load(job_id, moving, odo, jumps=0):
    """Anti-cheat. The server can't see the game, so it checks that what the driver's PC reported is
    physically plausible. Returns the problems found; a job with problems isn't paid until a manager
    approves it."""
    j = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    flags = [f for f in (j["flags"] or "").split(",") if f]
    late = "joined-late" in flags
    if jumps:
        flags.append("teleport")
    # the odometer runs on map scale (about 20x the speedometer); far more than that was edited in
    if odo > moving * 30 + 5:
        flags.append("odometer")
    # delivered, but almost none of the drive was seen by the tracker
    if j["planned_km"] and moving < max(0.2, j["planned_km"] / 25 * 0.2):
        flags.append("unobserved")
    # faster than any truck could cover the route (130 km/h on a 1:20 map = 2,600 km/h of map distance)
    hours = ((j["finished_at"] or 0) - j["started_at"]) / 3600
    if not late and j["planned_km"] and hours > 0 and j["planned_km"] / hours > 3500:
        flags.append("too-fast")
    if j["avg_speed"] and j["avg_speed"] > 150:
        flags.append("avg-speed")
    if j["max_speed"] and j["max_speed"] > 200:
        flags.append("top-speed")
    if j["income"] and j["revenue"] > j["income"] * 2 + 1000:
        flags.append("revenue")
    if j["planned_km"] and j["driven_km"] is not None and j["driven_km"] < j["planned_km"] * 0.3 \
            and "joined-late" not in flags:
        flags.append("short-distance")
    if flags:
        db.update("jobs", job_id, flags=",".join(sorted(set(flags))))
    return sorted(set(flags) - {"joined-late", "demo"})


_mass_fn_ready = threading.local()


def _has_mass_fn():
    c = db.conn()
    if not getattr(_mass_fn_ready, "ok", False) or getattr(_mass_fn_ready, "c", None) is not c:
        c.create_function("cargo_mass_ok", 2, lambda kg, min_t: 1 if (kg or 0) + 0.5 >= (min_t or 0) * 1000 else 0)   # 0.5 kg: the game shows rounded pounds
        _mass_fn_ready.ok, _mass_fn_ready.c = True, c
    return True


class Hub:
    """Holds the latest frame for every driver and routes frames to trackers."""

    def __init__(self):
        self.live = {}        # user_id -> {"frame":..., "t":..., "source":...}
        self.trackers = {}
        self.lock = threading.Lock()
        self._local_status = "starting"
        self.sampler = None
        self.wanted = False                   # this copy reads the game on this PC (not the tests' throwaway apps)
        self.restarts = 0

    @property
    def local_status(self):
        return self._local_status

    @local_status.setter
    def local_status(self, new):          # every change of the game connection goes into the debug log
        tracelog.TELEMETRY.status(self._local_status, new)
        self._local_status = new

    def tracker(self, uid):
        with self.lock:
            if uid not in self.trackers:
                self.trackers[uid] = JobTracker(uid)
            return self.trackers[uid]

    def ingest(self, uid, frame, source):
        if not uid:
            return
        if frame is not None:
            frame["source"] = source
        tracelog.TELEMETRY.frame(uid, frame, source)
        self.tracker(uid).feed(frame)
        with self.lock:
            if frame is None:
                if uid in self.live and self.live[uid]["source"] == source:
                    # replace the entry, never change it in place: a page may be reading the old one right now
                    self.live[uid] = dict(self.live[uid], frame=None)
                return
            self.live[uid] = {"frame": frame, "t": time.time(), "source": source}
        fluids.record(uid, frame)

    def get(self, uid):
        """The driver's latest entry as a private copy (frame is never None in it), or None when not live."""
        e = self.live.get(uid)
        if not e:
            return None
        e = dict(e)                                   # one consistent snapshot, whatever the sampler does next
        if not e["frame"] or time.time() - e["t"] > 15:
            return None
        return e

    def all_live(self):
        now = time.time()
        out = {}
        for u, e in list(self.live.items()):
            e = dict(e)
            if e["frame"] and now - e["t"] < 15:
                out[u] = e
        return out

    def start_local(self):
        self.wanted = True
        if self.sampler:
            return
        self.sampler = LocalSampler(self)
        self.sampler.start()

    STUCK = 60                                # seconds without a round of the sampler's loop: it's hung
    FAILING = 30                              # seconds of nothing but errors

    def tracker_problem(self, now=None):
        """Why the tracker (the thread that reads the game and logs jobs) isn't working, or None when it is:
        'stopped' (the thread ended), 'stuck' (it stopped going round) or 'failing' (every round ends in an error)."""
        if not self.wanted:
            return None
        now = now or time.time()
        s = self.sampler
        if s is None or not s.is_alive():
            return {"kind": "stopped", "detail": (s.died if s else "") or ""}
        if now - s.beat > self.STUCK:
            return {"kind": "stuck", "detail": f"no activity for {int(now - s.beat)} s"}
        if s.error_since and now - s.error_since > self.FAILING:
            return {"kind": "failing", "detail": self._local_status[7:] if self._local_status.startswith("error: ") else ""}
        return None

    def restart_local(self):
        """Start a fresh tracker. The old one is told to stop (a hung one ends when it comes round again)."""
        old = self.sampler
        if old is not None:
            old.halt.set()
        self.restarts += 1
        self.sampler = None
        self.local_status = "restarting"
        self.start_local()


def local_user():
    uid = db.setting("telemetry_user_id", "")
    if uid and str(uid).isdigit():
        return int(uid)
    return db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")


class LocalSampler(threading.Thread):
    """Polls the DLL shared memory (or simulator) at 10 Hz."""

    def __init__(self, hub, hz=10):
        super().__init__(daemon=True, name="telemetry")
        self.hub, self.hz = hub, hz
        self.mem = reader.SharedMemory()
        self.sim = None
        self.halt = threading.Event()
        self.raw = None
        self.frames = 0
        self.beat = time.time()               # every round of the loop: a hung tracker shows as stuck
        self.error_since = None               # the first error of a run of errors
        self.died = ""

    def run(self):
        try:
            self._loop()
        except BaseException as e:            # the loop catches everything else; this is the last word
            self.died = f"{type(e).__name__}: {e}"
            raise

    def _loop(self):
        last_sim, stale_since, last_upkeep, last_pay = None, None, 0, 0
        while not self.halt.is_set():
            self.beat = time.time()
            try:
                if time.time() - last_pay > 20:                 # payday: Friday noon
                    last_pay = time.time()
                    bank.process()
                from .. import savemoney
                savemoney.process()                             # a new save: match the linked accounts to it
                from .. import nextload
                nextload.watch()                                # ... and tell the driver about a great load in it
                from .. import job_finish
                job_finish.watch()                              # ... and finish a load it shows delivered
                if time.time() - last_upkeep > 300:
                    last_upkeep = time.time()
                    economy.process_loans()
                    from .. import customers, leasing, trailer_leasing
                    customers.process()
                    from .. import brokers, invoices
                    invoices.process()                          # customers and brokers paying their invoices
                    brokers.process()                           # new broker offers; ones that ran out
                    leasing.process()
                    trailer_leasing.process()
                    cdl.process()
                    economy.process_upkeep()
                    try:
                        from .. import owneroperator
                        owneroperator.nudge()                   # owning a truck kept paying more: say so
                    except Exception:  # noqa: BLE001  # never stop the tracker over it
                        logging.getLogger(__name__).exception("owner-operator nudge")
                    from .. import dotm, handbook, milestones, profitshare, polls
                    for name, fn in (("driver of the month", dotm.process), ("anniversaries", milestones.daily),
                                     ("profit share", profitshare.process), ("polls", polls.process),
                                     ("handbook reminders", handbook.remind)):
                        try:
                            fn()
                        except Exception:  # noqa: BLE001  # never stop the tracker over it
                            logging.getLogger(__name__).exception(name)
                    from .. import bigprojects, budget, cargomarket, crew, market, medcard, registration, rivals, seasons, shop, tenders, terminals, weather, worldevents
                    for name, fn in (("budget alerts", budget.process), ("season close", seasons.process),
                                     ("rivals", rivals.process), ("terminals", terminals.process),
                                     ("tenders", tenders.process), ("repair shop", shop.process), ("registration", registration.remind),
                                     ("medical cards", medcard.process),
                                     ("weather", weather.process), ("market", market.process),
                                     ("crew", crew.process), ("cargo market", cargomarket.process), ("big projects", bigprojects.process),
                                     ("world events", worldevents.process)):
                        try:
                            fn()
                        except Exception:  # noqa: BLE001  # never stop the tracker over it
                            logging.getLogger(__name__).exception(name)
                    from .. import maint_plans, mergers, newsletter, roadside, shares
                    for name, fn in (("safety rating", roadside.process), ("rival offers", mergers.process),
                                     ("share price", shares.process), ("newsletter", newsletter.process),
                                     ("maintenance plans", maint_plans.sweep)):
                        try:
                            fn()
                        except Exception:  # noqa: BLE001  # never stop the tracker over it
                            logging.getLogger(__name__).exception(name)
                mode = db.setting("telemetry_mode", "auto")
                uid = local_user()
                if mode == "off" or not uid:
                    self.hub.local_status = "telemetry off" if mode == "off" else "waiting for setup"
                    self._idle(uid)
                    continue
                if mode == "demo":
                    self.sim = self.sim or Simulator()
                    buf = self.sim.step()
                    self.hub.local_status = "DEMO simulator running (no game needed)"
                else:
                    self.sim = None
                    if not self.mem.is_open and not self.mem.open():
                        self.hub.local_status = "waiting for game — scs-telemetry.dll not loaded"
                        self._idle(uid, 2)
                        continue
                    buf = self.mem.read()
                frame = reader.parse(buf)
                frame["demo"] = mode == "demo"
                v = frame["values"]
                now = time.time()
                # The mapping outlives the game while any other app keeps a handle open, so watch the
                # clocks: render time keeps ticking every frame (even paused) while the game is alive.
                clocks = (v["render_time"], v["simulated_time"], v["time"])
                if clocks == last_sim:
                    stale_since = stale_since or now
                else:
                    stale_since = None
                last_sim = clocks
                if not v["sdk_active"] or (stale_since and now - stale_since > 6):
                    self.hub.local_status = "game not running (no live data from scs-telemetry.dll)"
                    if stale_since and now - stale_since > 30:
                        self.mem.close()
                    self._idle(uid, 1)
                    continue
                if mode != "demo":
                    self.hub.local_status = (f"connected — {v['game'].upper()}{' (paused)' if v['paused'] else ''}, "
                                             f"SDK {v['game_version_major']}.{v['game_version_minor']}, "
                                             f"plugin rev {v['plugin_revision']}")
                self.raw = buf
                self.frames += 1
                if mode != "demo":
                    multidrop.attach(frame)
                self.hub.ingest(uid, frame, "local")
                self.error_since = None
            except Exception as e:  # never let the sampler die
                self.error_since = self.error_since or time.time()
                self.hub.local_status = f"error: {e}"
                self.mem.close()
                self.halt.wait(2)
                continue
            self.halt.wait(1.0 / self.hz)

    def _idle(self, uid, wait=3):
        self.error_since = None                           # a round that ended normally (no game, or telemetry off)
        if uid:
            self.hub.ingest(uid, None, "local")
        self.halt.wait(wait)


HUB = Hub()


def _agent_connection(server, pin):
    """An HTTP(S) connection to the server. With a pin, the server's certificate must match it exactly
    (self-made LAN certificate); without one, normal certificate checks apply."""
    import hashlib
    import http.client
    import ssl
    import urllib.parse
    u = urllib.parse.urlsplit(server)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=8), u
    if pin:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE      # trust comes from the pin
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    else:
        ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=8, context=ctx)
    conn.connect()
    if pin:
        seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if seen != pin.strip().lower().replace(":", ""):
            conn.close()
            raise ConnectionError("the server's certificate doesn't match --pin (wrong server, or it was "
                                  "re-created: copy the new fingerprint from your profile page)")
    return conn, u


AGENT_GIVE_UP = 3            # refused this many times in a row (about 30 s): the token is gone for good, stop
AGENT_MAX_COMPANIES = 8     # companies one PC can drive for at once
AGENT_PORT = 8757            # this PC only: a second connection file hands its company to the agent already running


def _agent_target(msg):
    """A company another connection file on this PC handed over: (server, token, pin), or None if it's malformed."""
    if not isinstance(msg, dict):
        return None
    server, token, pin = (str(msg.get(k) or "").strip() for k in ("server", "token", "pin"))
    if not server.startswith(("http://", "https://")) or len(server) > 300 or not token or len(token) > 200 or len(pin) > 128:
        return None
    return server.rstrip("/"), token, pin


def _hand_over(server, token, pin):
    """Give this company to the agent already running on this PC. Its answer ('added' / 'already'), or None."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=3) as s:
            s.sendall(json.dumps({"server": server, "token": token, "pin": pin}).encode() + b"\n")
            return s.recv(64).decode("ascii", "replace").strip() or None
    except OSError:
        return None


def run_agent(server, token, pin="", join=True):
    """Remote driver: read the local DLL and stream frames to one or more Fleet Manager Pro servers. A driver in
    several companies runs each connection file: later ones hand their company to the first window and close (join)."""
    import socket
    import urllib.parse
    server = server.rstrip("/")
    listener = None
    if join:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):    # Windows: never share the port with a second window
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(("127.0.0.1", AGENT_PORT))
            listener.listen(8)
        except OSError:
            listener.close()
            listener = None
            answer = _hand_over(server, token, pin)
            if answer in ("added", "already"):
                print("[agent] Fleet Manager Pro is already sending your truck from another window - "
                      + ("it now sends to this company too." if answer == "added" else "this company is already in it.")
                      + " You can close this window; leave the other one open while you drive.")
                return
    mem = reader.SharedMemory()
    cond, stop = threading.Condition(), threading.Event()
    latest = {"seq": 0, "body": None}
    targets, tlock = [], threading.Lock()

    def sender(t):
        conn, refused, seen = None, 0, 0
        while not stop.is_set():
            with cond:
                cond.wait_for(lambda: latest["seq"] != seen or stop.is_set(), timeout=1)
                if stop.is_set() or latest["seq"] == seen:
                    continue
                seen, body = latest["seq"], latest["body"]
            say = t["say"]
            try:
                if conn is None:
                    conn, _u = _agent_connection(t["server"], t["pin"])
                conn.request("POST", "/api/agent/frame", body=body,
                             headers={"Content-Type": "application/json", "X-Agent-Token": t["token"]})
                r = conn.getresponse()
                r.read()
                if r.status == 401:
                    refused += 1
                    if refused >= AGENT_GIVE_UP:
                        print(f"[agent] {say}this connection no longer works: you left the company, or its owner made a "
                              "new token for you. Stopping it. You can delete its connection file; ask the owner for a "
                              "new one if you're still a member.")
                        t["done"] = True
                        return
                    print(f"[agent] {say}the server refused the token - copy the current one from your profile page")
                    time.sleep(10)
                    continue
                refused = 0
                if r.status >= 400:
                    print(f"[agent] {say}server answered {r.status}")
                    time.sleep(3)
            except Exception as e:
                print(f"[agent] {say}{e}")
                try:
                    if conn:
                        conn.close()
                except Exception as e2:
                    logging.getLogger(__name__).debug("agent connection close failed: %s", e2)
                conn = None
                time.sleep(3)

    def add(srv, tok, pn):
        with tlock:
            if any(t["server"] == srv and t["token"] == tok and not t["done"] for t in targets):
                return "already"
            if sum(not t["done"] for t in targets) >= AGENT_MAX_COMPANIES:
                return "full"
            t = {"server": srv, "token": tok, "pin": pn, "done": False, "say": ""}
            targets.append(t)
            if len(targets) > 1:                       # name each company's server in messages once there are two
                for x in targets:
                    x["say"] = f"{urllib.parse.urlsplit(x['server']).hostname}: "
        if srv.startswith("http://") and not any(h in srv for h in ("//127.0.0.1", "//localhost")):
            print(f"[agent] WARNING: {srv} is http:// - not encrypted, so your token crosses the network in the clear. "
                  "Use the https:// address and --pin from your profile page.")
        print(f"[agent] streaming telemetry to {srv}  (Ctrl+C to stop)")
        threading.Thread(target=sender, args=(t,), daemon=True, name="agent-send").start()
        return "added"

    def accept():
        while not stop.is_set():
            try:
                c, _a = listener.accept()
            except OSError:
                return
            try:
                c.settimeout(3)
                data = b""
                while b"\n" not in data and len(data) < 4096:
                    part = c.recv(1024)
                    if not part:
                        break
                    data += part
                try:
                    tgt = _agent_target(json.loads(data.split(b"\n")[0] or b"null"))
                except ValueError:
                    tgt = None
                c.sendall((add(*tgt) if tgt else "bad").encode() + b"\n")
            except OSError:
                pass
            finally:
                c.close()

    add(server, token, pin)
    if listener:
        threading.Thread(target=accept, daemon=True, name="agent-join").start()
    last_sent, last_flags = 0, None
    flag_keys = [k for k, g, *_ in reader.FIELDS if g == "flags"] + \
                ["fine_amount", "toll_amount", "ferry_amount", "train_amount", "refuel_amount"]
    try:
        while True:
            with tlock:
                if all(t["done"] for t in targets):
                    return
            try:
                if not mem.is_open and not mem.open():
                    print("[agent] waiting for game (scs-telemetry.dll)…")
                    time.sleep(3)
                    continue
                frame = reader.parse(mem.read())
                if not frame["values"]["sdk_active"]:
                    time.sleep(1)
                    continue
                flags = tuple(frame["values"][k] for k in flag_keys)
                if flags != last_flags or time.time() - last_sent >= 0.5:
                    last_flags, last_sent = flags, time.time()
                    multidrop.attach(frame)
                    body = json.dumps({"frame": {"values": frame["values"], "trailers": frame["trailers"],
                                                 "substances": frame["substances"], "multidrop": frame.get("multidrop")}}).encode()
                    with cond:
                        latest["seq"] += 1
                        latest["body"] = body
                        cond.notify_all()
                time.sleep(0.1)
            except Exception as e:
                print(f"[agent] {e}")
                time.sleep(3)
    except KeyboardInterrupt:
        return
    finally:
        stop.set()
        with cond:
            cond.notify_all()
        if listener:
            listener.close()
