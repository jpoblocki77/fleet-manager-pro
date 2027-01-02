"""Talk to Dispatch speaks up first: what just happened on the road, as one plain sentence each.

look() is asked about once a second while the game runs. Fines, deliveries, refuels and inspections are read from the
records the tracker has just written, so what's said always matches the logbook. Crashes, low fuel, a deadline that
slips, the hours and arriving in a city come from the live readings. Anything that was already so when listening
started isn't news. Nothing here writes to the database or talks to the AI."""
import logging
import random
import time

from . import db, units

log = logging.getLogger("fmpro.talk")

IMPORTANT = {"crash", "fine", "violation", "inspection_fine", "delivered", "fuel", "late", "hours"}
URGENT = {"crash", "fine", "violation", "inspection_fine", "delivered"}        # said even right after something else
LOW_KM, LOW_PCT = 160, 12                                  # range or tank under which fuel is worth a word
IN_TOWN, STAY = 2000, 8                                    # metres on the game's map from a city's middle; seconds there before it counts
AGAIN = 3600                                               # real seconds before the same city is news again
CLEAN = 2700                                               # real seconds of driving without trouble
HIT = 1.0                                                  # percent of new damage that's a crash


_TRUCKER = (
    "Tell a very short story from your own past: terrible weather on some road, long ago.",
    "Tell a very short story from your own past about a strange person at a truck stop.",
    "Tell a very short story from your own past: a breakdown in the middle of nowhere.",
    "Tell a very short story from your own past about the worst dispatcher or customer you ever had.",
    "Get nostalgic about an old truck you once drove.",
    "Grumble about your knees, your back or the coffee you brought.",
    "Share a strong opinion about something truckers argue about.",
    "Tell an embarrassing mistake of your own from your first year on the road.",
    "Say something about the load or the trip, from the TRUCK READINGS.",
    "Admit, in your own roundabout way, that the driver isn't half bad.",
    "Tell a very short story about the strangest load you ever hauled.",
    "Complain about the price of something at truck stops, without a number.")
_DISPATCH = (
    "Check in with a friendly word about how the trip is coming along, from the TRUCK READINGS.",
    "Say something about the load they're hauling, from the TRUCK READINGS.",
    "Say something encouraging about a long day behind the wheel.",
    "Remind them kindly to stretch and drink some water at the next stop.",
    "Mention how things stand with the hours or the deadline, from the TRUCK READINGS.",
    "Say something light about a day at the dispatch desk, without naming anyone or anything that happened.")


_ANYONE = _DISPATCH[:5] + (                              # for a personality the driver made: nobody knows who that is
    "Tell a very short made-up story from your own past that fits who you are.",
    "Share a strong opinion that fits who you are, about nothing in particular.",
    "Say something about long roads, the way only you would.",
    "Say something about the load or the trip, from the TRUCK READINGS, the way only you would.")


def topics(persona):
    """Things to make small talk about, for ever: all of them in a mixed order before any comes back."""
    known = _DISPATCH if persona == "dispatch" else _TRUCKER if persona in ("joe", "jackson") else _ANYONE
    while True:
        yield from random.sample(known, len(known))


def cruising(v):
    """Rolling along, so there's time for small talk."""
    return bool(v) and not v.get("paused") and abs(_no(v, "speed_kmh")) > 40


def _money(n):
    from .talkfacts import _cur
    return _cur(n)


def _no(v, k):
    x = v.get(k)
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


class Watch:
    """What one driver's trip looked like a moment ago."""

    def __init__(self, uid):
        self.uid = uid
        self.ev = db.val("SELECT MAX(id) FROM job_events WHERE user_id=?", (uid,), 0) or 0
        self.led = db.val("SELECT MAX(id) FROM ledger", (), 0) or 0
        self.prev, self.low, self.late, self.tired = None, None, None, None
        self.town, self.near, self.seen = None, (None, 0), {}
        self.good, self.at = 0.0, 0.0

    # -- the records
    def _tally(self, job_id):
        r = db.one("SELECT COUNT(*) n, SUM(amount) a FROM job_events WHERE job_id=? AND kind IN ('fine','violation')", (job_id,)) if job_id else None
        return f" That makes {r['n']} on this trip, {_money(r['a'])} in all." if r and r["n"] > 1 else ""

    def _records(self, truck):
        from . import cdl
        out = []
        for e in db.q("SELECT * FROM job_events WHERE user_id=? AND id>? ORDER BY id LIMIT 20", (self.uid, self.ev)):
            self.ev = e["id"]
            kind, d, a = e["kind"], (e["detail"] or "").strip(), e["amount"] or 0
            if time.time() - e["created_at"] > 120:        # sent in late, or booked for an older load
                continue
            if kind == "fine":
                out.append(("fine", f"The driver was fined {_money(a)}: {cdl.OFFENCES[d][2] if d in cdl.OFFENCES else d.replace('_', ' ') or 'an offence'}.{self._tally(e['job_id'])}"))
            elif kind == "violation":
                out.append(("violation", f"The company fined the driver {_money(a)}: {d.partition(':')[2].strip() or d}.{self._tally(e['job_id'])}"))
            elif kind == "inspection":
                out.append(("inspection_fine" if a else "inspection", f"{d}." + (f" It cost {_money(a)}." if a else " No fine.")))
            elif kind == "weigh":
                out.append(("inspection_fine" if a else "weigh", f"Weigh station: {d}." + (f" It cost {_money(a)}." if a else "")))
            elif kind in ("refuel", "adblue"):
                out.append(("refuel", f"The driver just filled up{' AdBlue' if kind == 'adblue' else ''}: {d}, for {_money(a)}."))
            elif kind in ("ferry", "train"):
                out.append(("ferry", f"The truck just took the {kind} ({d}) for {_money(a)}."))
            elif kind == "delivered":
                out.append(("delivered", self._delivered(e)))
        for r in db.q("SELECT id, category, amount, description, truck_id FROM ledger WHERE id>? ORDER BY id LIMIT 50", (self.led,)):
            self.led = r["id"]
            if truck and r["truck_id"] == truck and r["category"] in ("repairs", "maintenance") and (r["amount"] or 0) < 0:
                out.append(("repair", f"The shop's bill for the driver's truck: {_money(-r['amount'])}, {r['category']}."))
        return out

    def _delivered(self, e):
        j = db.one("SELECT * FROM jobs WHERE id=?", (e["job_id"],)) if e["job_id"] else None
        if not j:
            return f"A load was just delivered for {_money(e['amount'])}."
        out = f"The {j['cargo']} from {j['source_city']} to {j['destination_city']} was just delivered for {_money(j['revenue'] or e['amount'])}"
        if j["game_time_deadline"] and j["game_time_end"]:
            from .talk import spoken_time
            over = j["game_time_end"] - j["game_time_deadline"]
            out += f", LATE by {spoken_time(over)}" if over > 0 else ", on time"
        hurt = (j["cargo_damage"] or 0) * 100
        out += f", with {hurt:.1f} percent of the cargo damaged." if hurt >= 0.1 else ", with the cargo in perfect shape."
        n = db.val("SELECT COUNT(*) FROM job_events WHERE job_id=? AND kind IN ('fine','violation')", (j["id"],), 0)
        return out + (f" It took {n} fine{'' if n == 1 else 's'}, {_money(j['fines'])}." if n else " No fines on the whole trip.")

    # -- the live readings
    def _crash(self, v, same):
        if not same:
            return []
        p = self.prev
        truck = max([(_no(v, k) - _no(p, k)) * 100 for k in ("wear_engine", "wear_transmission", "wear_cabin", "wear_chassis", "wear_wheels")]
                    + [_no(v, "truck_damage_pct") - _no(p, "truck_damage_pct")])
        load = (_no(v, "cargo_damage") - _no(p, "cargo_damage")) * 100 if v.get("cargo") == p.get("cargo") else 0
        if max(truck, load) < HIT or max(truck, load) > 95:
            return []
        out = f"CRASH: the truck just hit something. New truck damage: {max(0, truck):.0f} percent, {_no(v, 'truck_damage_pct'):.0f} percent in all."
        if load >= HIT:
            out += f" The cargo took damage too, {_no(v, 'cargo_damage') * 100:.0f} percent in all."
        return [("crash", out + " What it hit, and whose fault it was, isn't known.")]

    def _warnings(self, v, hud):
        from .auth import units_for
        from .talk import spoken_time
        us, out = units_for(v.get("game")), []
        rng, pct = _no(v, "fuel_range"), _no(v, "fuel_pct")
        low = 0 < rng < LOW_KM or 0 < pct < LOW_PCT
        if low and self.low is False:
            out.append(("fuel", f"Fuel is getting low: {pct:.0f} percent left, about {units.dist(rng, us, 0)} of range."))
        if low or rng > LOW_KM * 1.5 and pct > LOW_PCT * 1.5:
            self.low = low
        drive = _no(v, "navigation_time") / 60
        if v.get("on_job") and v.get("job_delivery_time_abs") and drive > 0:
            spare = _no(v, "delivery_eta_min") - drive
            if spare < 0 and self.late is False:
                out.append(("late", f"At this rate the load will be late by about {spoken_time(-spare)}."))
            if spare < 0 or spare > 20:
                self.late = spare < 0
        else:
            self.late = None
        h = (hud or {}).get("hos") or {}
        left = [x for x in (h.get("break_left"), h.get("available")) if isinstance(x, (int, float))]
        if left:
            m = min(left)
            if 0 < m <= 30 and self.tired is False:
                out.append(("hours", f"Only {spoken_time(m)} of legal driving left before the driver has to " + ("take a break." if h.get("break_left") == m else "stop and sleep.")))
            if m <= 30 or m > 60:
                self.tired = m <= 30
        return out

    def _city(self, v, now):
        from . import nextload
        x, z = v.get("x"), v.get("z")
        if not isinstance(x, (int, float)) or not isinstance(z, (int, float)) or not (x or z):
            return []
        here = nextload._city_at(v["game"], x, z, IN_TOWN) if v.get("game") in ("ats", "ets2") else None
        if here != self.near[0]:
            self.near = (here, now)
        if self.at == 0 or here is None or here == self.town or now - self.near[1] < STAY:
            self.town = here if self.at == 0 else self.town
            return []
        self.town = here
        last, self.seen[here] = self.seen.get(here, 0), now
        return [("city", here)] if now - last > AGAIN else []

    def look(self, v, hud=None, now=None, truck=None):
        """[(kind, sentence)] since the last look, the most pressing first. For a city the sentence is its name."""
        now = now or time.time()
        p = self.prev
        same = bool(p) and now - self.at < 5 and all(p.get(k) == v.get(k) for k in ("game", "truck_id", "license_plate"))
        out = self._crash(v, same) + self._records(truck)
        if not v.get("paused"):
            out += self._warnings(v, hud) + self._city(v, now)
            if same and abs(_no(v, "speed_kmh")) > 20:
                self.good += min(2.0, now - self.at)
        if any(k in URGENT - {"delivered"} for k, _ in out):
            self.good = 0
        elif self.good > CLEAN:
            self.good = 0
            out.append(("clean", f"The driver has been driving for {CLEAN // 60} real minutes without a crash or a ticket."))
        self.prev, self.at = dict(v), now
        return sorted(out, key=lambda e: e[0] not in URGENT)
