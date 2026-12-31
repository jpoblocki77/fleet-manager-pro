"""What happens to the crew (crew.py) on the road and at work.

On the road (Settings: crew_trouble)
* Some loads meet trouble: a breakdown, a delay, damaged cargo or a ticket. ODDS go by skill; careful drivers meet less,
  and a worn truck breaks down more.
* It's decided when they set off (trouble) but shown, and paid for, only when it happens (happen). A delay moves the arrival.
* A late load pays LATE less, damaged cargo pays less by its damage. The company's own cargo loses the damaged part instead.

At work
* A worn-out truck goes to the Repair Shop by itself (to_shop; Settings: crew_shop), when the shop has a mechanic.
* A course (train) takes COURSE days and makes them a level better, for a wage that goes with it.
* Mood (0-100) moves once a week (week): their wage against Settings, the days they work (Settings: crew_workdays), trouble
  and standing without a truck. Under QUITS they say so, and leave a week later unless it gets better.
* Rivals make good drivers an offer now and then (poach). Match it in OFFER days, or they may go; a happy one often stays."""
import random
import time

from . import bank, db

HOUR, DAY = 3600, 86400
WEEK = 7 * DAY
rng = random.Random()                                      # nosec B311  # a game's luck, not security
ODDS = {1: .22, 2: .15, 3: .11, 4: .08, 5: .05}            # of trouble on a load
KINDS = {"breakdown": 30, "late": 30, "damage": 20, "ticket": 20}
WHAT = {"breakdown": "Broke down", "late": "Delayed", "damage": "Cargo damaged", "ticket": "Got a ticket"}
WHY = {"breakdown": ("a blown tire", "an engine fault", "a coolant leak", "a brake fault"), "late": ("a road closure", "heavy traffic", "bad weather", "a long wait at the loading dock"),
       "damage": ("the cargo shifted", "hard braking", "a bump at the dock"), "ticket": ("speeding", "a light that was out", "logbook mistakes")}
LATE = .15
COURSE, TOP = 3, 5
START, HAPPY, FINE, QUITS = 70, 65, 45, 25                 # mood
OFFER, SETTLED = 4, 2 * WEEK                               # days to answer; nobody asks someone hired this recently


def init():
    c = db.conn()
    for table, cols in (("crew_trips", {"trouble": "TEXT NOT NULL DEFAULT ''", "why": "TEXT NOT NULL DEFAULT ''", "trouble_at": "REAL", "happened": "INTEGER NOT NULL DEFAULT 0",
                                        "delay": "REAL NOT NULL DEFAULT 0", "cost": "REAL NOT NULL DEFAULT 0", "damage": "REAL NOT NULL DEFAULT 0", "lost": "REAL NOT NULL DEFAULT 0", "late": "INTEGER NOT NULL DEFAULT 0"}),
                        ("crew", {"mood": f"REAL NOT NULL DEFAULT {START}", "streak": "INTEGER NOT NULL DEFAULT 0", "course": "REAL NOT NULL DEFAULT 0", "notice_at": "REAL NOT NULL DEFAULT 0",
                                  "offer_by": "TEXT NOT NULL DEFAULT ''", "offer_wage": "REAL NOT NULL DEFAULT 0", "offer_until": "REAL NOT NULL DEFAULT 0"})):
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def _tell(text, kind="info"):
    from . import crew
    crew._tell(text, kind)


def _usual(skill):
    from . import crew
    return db.setting_f("crew_wage", 1500) * crew.PAY[skill]


# ------------------------------------------------------------------------------------------------ on the road
def trouble(d, truck, load, start, hours, times=1.0, hard=1, blame=""):
    """What will go wrong on a load that takes hours, as crew_trips columns; {} for most. times, hard, blame: a world event makes it
    likelier and dearer (eventcrew.on_load)."""
    from . import crewtrips
    if db.setting("crew_trouble", "1") != "1":
        return {}
    worn = max(truck[c] or 0 for c in crewtrips.WEAR)
    p = dict(KINDS, breakdown=KINDS["breakdown"] * (1 + 6 * worn))      # nearly three times as many with a part 25% worn
    odds = ODDS[d["skill"]] * (.6 if d["strength"] == "careful" else 1) * sum(p.values()) / sum(KINDS.values())
    if rng.random() >= min(.85, odds * times):
        return {}
    kind = rng.choices(list(p), weights=list(p.values()))[0]
    out = {"trouble": kind, "why": rng.choice(WHY[kind]), "trouble_at": start + hours * HOUR * rng.uniform(.2, .85)}
    if kind == "breakdown":
        out.update(delay=round(rng.uniform(3, 9), 1), cost=float(round(rng.uniform(200, 700), -1)))
    elif kind == "late":
        out.update(delay=round(rng.uniform(2, 6), 1))
    elif kind == "ticket":
        out.update(cost=float(round(rng.uniform(120, 350), -1)))
    else:
        out.update(damage=round(rng.uniform(.04, .2), 2))
    if blame and kind in ("late", "damage"):
        out["why"] = blame
    if hard > 1:
        out.update({k: round(out[k] * hard, 2) for k in ("cost", "damage") if k in out})
    from . import buildings
    return {} if buildings.spared(truck, load, out) else out      # the bay or the gate at their terminal


def happen(t):
    """The trouble of a load on the way comes: its cost is paid and a delay moves the arrival."""
    from . import economy
    with bank.lock:
        if not db.val("SELECT 1 FROM crew_trips WHERE id=? AND status='going' AND happened=0", (t["id"],)):
            return
        db.update("crew_trips", t["id"], happened=1, arrive_at=t["arrive_at"] + t["delay"] * HOUR)
        economy.post("crew repairs" if t["trouble"] == "breakdown" else "crew fines", -t["cost"], f"{t['name']}: {t['why']}, {t['src']} → {t['dst']}")
    if t["contract_id"]:
        more = f" They arrive about {t['delay']:g} hours later." if t["delay"] else f" {t['damage'] * 100:.0f}% of it is damaged." if t["damage"] else ""
        _tell(f"⚠️ {t['name']}, on the way with load #{t['contract_id']} to {t['dst']}: {WHAT[t['trouble']].lower()} ({t['why']}).{more}", "warn")


def result(t):
    """What a load that just arrived pays after a delay or damage, as crew_trips columns."""
    from . import crewtrips
    late = t["happened"] and t["trouble"] == "late"
    if t["happened"] and t["delay"] and t["contract_id"]:  # a contract is late by its own deadline, when it has one
        limit = db.val("SELECT deadline_h FROM contracts WHERE id=?", (t["contract_id"],))
        late = crewtrips.hours(t["km"] - t["empty_km"]) + t["delay"] > limit if limit else late
    lost = round(t["pay"] * ((LATE if late else 0) + (t["damage"] if t["happened"] else 0)), 2)
    return {"pay": round(t["pay"] - lost, 2), "lost": lost, "late": int(bool(late))}


def untold(t):
    """A load given back before its trouble came: there was none."""
    return {} if t["happened"] else {"trouble": "", "why": "", "delay": 0, "cost": 0, "damage": 0}


def rest_days():
    """Days off after every six or five loads in a row (0: they work every day)."""
    return 7 - min(7, max(5, int(db.setting_f("crew_workdays", 6))))


def worked(d, free_at):
    """A load is done: (loads in a row, when they're free again) with the days off they get."""
    off, n = rest_days(), (d["streak"] or 0) + 1
    return (0, free_at + off * DAY) if off and n >= 7 - off else (n, free_at)


# ------------------------------------------------------------------------------------------------ the truck
def to_shop(d, truck):
    """A worn-out truck goes to the shop by itself, or the managers hear of it once. Returns why they wait now."""
    from . import crew, shop
    ok, text = False, ""
    if db.setting("crew_shop", "1") == "1" and shop.on() and shop.mechanics():
        ok, text = shop.send(truck["id"], None)
    if ok:
        _tell(f"🔧 {d['name']} brought the {crew._name(truck)} to the Repair Shop: {text.split(' is in the shop: ')[-1]}")
        return "shop"
    if d["wait"] != "worn":
        _tell(f"🔧 {d['name']}'s {crew._name(truck)} is worn out, so they wait for it to be repaired. {text}".strip(), "warn")
    return "worn"


# ------------------------------------------------------------------------------------------------ courses
def price(skill):
    """What a course from this level costs: more for every level."""
    return round(db.setting_f("crew_wage", 1500) * .8 * skill, -1)


def train(uid, cid, now=None):
    from . import crew, crewtrips, economy, reports
    now = now or time.time()
    with bank.lock:
        d = crew._driver(cid)
        if not crew.on():
            return False, "The crew is off in Settings."
        if not d:
            return False, "That driver isn't in the crew any more."
        if d["course"]:
            return False, f"{d['name']} already has a course."
        if d["skill"] >= TOP:
            return False, f"{d['name']} is a {crew.SKILLS[TOP]} already. There's nothing left to learn."
        cost = price(d["skill"])
        if economy.balance() < cost:
            return False, f"The course costs {reports.money_txt(cost)}, more than the company has."
        economy.post("crew training", -cost, f"Course for {d['name']}")
        db.update("crew", d["id"], course=-1)
        going = crewtrips.current(d["id"])
        if not going:
            begin(d["id"], now)
        db.audit(uid, "crew training", f"{d['name']}: level {d['skill']} to {d['skill'] + 1}")
    return True, f"{d['name']} goes on a {COURSE}-day course{' when their load is in' if going else ' now'} and comes back a {crew.SKILLS[d['skill'] + 1]} driver. It cost {reports.money_txt(cost)}, and their wage goes up with it."


def begin(cid, now):
    """A booked course starts, now that they have no load."""
    db.ex("UPDATE crew SET course=?, free_at=MAX(free_at,?) WHERE id=? AND course<0", (now + COURSE * DAY, now + COURSE * DAY, cid))


def finish(d, now):
    """Back from a course that's over: a level better, with the wage that goes with it. Returns the driver as they are now."""
    from . import crew, reports
    with bank.lock:
        d = crew._driver(d["id"])
        if not d or not 0 < d["course"] <= now:
            return d
        lv = min(TOP, d["skill"] + 1)
        wage = round(d["wage"] * crew.PAY[lv] / crew.PAY[d["skill"]], -1)
        db.update("crew", d["id"], skill=lv, wage=wage, course=0, mood=min(100, d["mood"] + 5))
    _tell(f"🎓 {d['name']} is back from the course: a {crew.SKILLS[lv]} driver now, for {reports.money_txt(wage)} a week.", "success")
    return crew._driver(d["id"])


# ------------------------------------------------------------------------------------------------ mood
def reasons(d, since):
    """[(how much it moves their mood a week, why)]."""
    fair = d["wage"] / (_usual(d["skill"]) or 1) if d["wage"] else 1
    out = [(6, "Paid well") if fair >= 1.08 else (0, "") if fair >= .9 else (-8, "Paid under the usual wage") if fair >= .8 else (-14, "Paid far under the usual wage")]
    if not d["truck_id"]:
        out.append((-5, "No truck"))
    else:
        out.append({0: (-6, "No days off"), 2: (4, "Two days off a week")}.get(rest_days(), (0, "")))
        from . import buildings
        out.append((buildings.mood(d["truck_id"]), "A driver lounge at their terminal"))
    bad = db.val("SELECT COUNT(*) FROM crew_trips WHERE crew_id=? AND happened=1 AND trouble_at>=?", (d["id"], since), 0)
    out.append((-min(3, bad), "Trouble on the road") if bad else (0, ""))
    return [(n, why) for n, why in out if n]


def feel(d):
    """(how they feel, why) for the page."""
    m = d["mood"]
    word = "Happy" if m >= HAPPY else "Content" if m >= FINE else "Unhappy" if m >= QUITS else "Wants to leave"
    return word, [why for _n, why in sorted(reasons(d, time.time() - WEEK))]


def week(d, weeks):
    """Full weeks went by: their mood moves, and settles around START when nothing's wrong."""
    m = d["mood"]
    push = sum(n for n, _why in reasons(d, d["paid_to"]))
    for _ in range(int(min(weeks, 60))):
        m = min(100.0, max(0.0, m + push + (START - m) * .2))
    db.update("crew", d["id"], mood=round(m, 1))


def raise_wage(uid, cid):
    """10% more a week."""
    from . import crew, reports
    with bank.lock:
        d = crew._driver(cid)
        if not d:
            return False, "That driver isn't in the crew any more."
        if d["wage"] >= 2 * _usual(d["skill"]) > 0:
            return False, f"{d['name']} earns twice the usual wage already."
        wage = max(d["wage"] + 10, round(d["wage"] * 1.1, -1))
        db.update("crew", d["id"], wage=wage, mood=min(100, d["mood"] + 12))
        db.audit(uid, "crew raise", f"{d['name']}: {d['wage']:.2f} to {wage:.2f} a week")
    return True, f"{d['name']} gets {reports.money_txt(wage)} a week now, from their next payday."


# ------------------------------------------------------------------------------------------------ leaving
def _gone(d, now, text):
    from . import crew
    with bank.lock:
        if not crew._driver(d["id"]) or not crew.let_go(None, d["id"], now)[0]:
            return
    _tell(text + (" Their truck is free now." if d["truck_id"] else ""), "warn")


def poach(now):
    """Once a week, a rival may make one good driver an offer."""
    from . import crew, reports, rivals
    wk = rivals.week_key(now)
    if db.setting("crew_poach_week", "") == wk:
        return
    db.set_setting("crew_poach_week", wk)
    if not rivals.on() or any(d["offer_by"] for d in crew.drivers()):
        return
    names = [r["name"] for r in rivals.active()]
    for d in sorted(crew.drivers(), key=lambda _d: rng.random()) if names else []:
        if d["hired_at"] > now - SETTLED or d["course"] or d["skill"] < 2:
            continue
        if rng.random() < .02 * d["skill"] + max(0, START - d["mood"]) / 200:
            by, wage = rng.choice(names), round(d["wage"] * rng.uniform(1.1, 1.3), -1)
            db.update("crew", d["id"], offer_by=by, offer_wage=wage, offer_until=now + OFFER * DAY)
            _tell(f"💼 {by} offered {d['name']} {reports.money_txt(wage)} a week. Match it on the Crew page by {time.strftime('%a %b %d', time.localtime(now + OFFER * DAY))}, or they may leave.", "warn")
            return


def leaves(d):
    """The chance that a driver takes an offer nobody matched."""
    return min(.95, max(.15, (100 - d["mood"]) / 70))


def match(uid, cid, now=None):
    from . import crew, reports
    now = now or time.time()
    with bank.lock:
        d = crew._driver(cid)
        if not d or not d["offer_by"] or d["offer_until"] <= now:
            return False, "There's no offer to match any more."
        db.update("crew", d["id"], wage=max(d["wage"], d["offer_wage"]), mood=min(100, d["mood"] + 10), offer_by="", offer_wage=0, offer_until=0)
        db.audit(uid, "crew offer matched", f"{d['name']}: {d['offer_wage']:.2f} a week")
    return True, f"{d['name']} stays, for {reports.money_txt(max(d['wage'], d['offer_wage']))} a week."


def process(now):
    """Once a round, after the driving: courses, offers and people who want to go. Nobody leaves in the middle of a load."""
    from . import crew, crewtrips
    for d in crew.drivers():
        if 0 < d["course"] <= now:
            d = finish(d, now)
        if not d or crewtrips.current(d["id"]):
            continue
        if d["offer_by"] and d["offer_until"] <= now:
            if rng.random() < leaves(d):
                _gone(d, now, f"💼 {d['name']} took the offer and drives for {d['offer_by']} now.")
                continue
            db.update("crew", d["id"], offer_by="", offer_wage=0, offer_until=0)
            _tell(f"💼 {d['name']} turned {d['offer_by']} down and stays.", "success")
        if d["mood"] >= QUITS:
            if d["notice_at"]:
                db.update("crew", d["id"], notice_at=0)
                _tell(f"🙂 {d['name']} feels better about the job and stays.", "success")
        elif not d["notice_at"]:
            db.update("crew", d["id"], notice_at=now)
            why = [w.lower() for n, w in sorted(reasons(d, time.time() - WEEK)) if n < 0]
            _tell(f"🙁 {d['name']} wants to leave{': ' + ', '.join(why) if why else ''}. Give them a raise on the Crew page, or they're gone in a week.", "warn")
        elif now >= d["notice_at"] + WEEK:
            _gone(d, now, f"🚪 {d['name']} quit.")
    poach(now)


def resume(off):
    """The crew was off for this many seconds: courses, offers and notices go on from where they stood."""
    for col in ("course", "offer_until", "notice_at"):
        db.ex(f"UPDATE crew SET {col}={col}+? WHERE left_at IS NULL AND {col}>0", (off,))      # nosec B608  # fixed names
    db.ex("UPDATE crew_trips SET trouble_at=trouble_at+? WHERE status='going'", (off,))
