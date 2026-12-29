"""Terminal upgrades: buildings a terminal (terminals.py) can have next to its garage. Off until the Owner turns them on.

* Each kind (KINDS) has LEVELS levels. Level n costs n times its price in Settings, paid once. What was paid is kept, and
  terminal_building_upkeep % of it is added to the terminal's rent every month, from the next month on.
* Fuel island: company trucks that fill up in the terminal's city, and the crew's loads that leave from there, pay less
  for fuel. It takes nothing off litres of a fuel contract, or off what a driver pays past their fuel card.
* Driver lounge: the crew based there is in a better mood (crewlife.reasons); members based there earn more XP on loads.
* Truck wash and inspection bay: crew trucks based there break down less.
* Sales office: more terminal bonus on loads that start or end in that city.
* Security gate: less cargo of the crew's loads from there is damaged, and members' parked loads from there are stolen less.
* What each one brought in is kept in terminal_gains: money where there is some, else how often, or how much XP.
* The levels (a garage counts as one) make the terminal's rank: RANKS.
* Turned off, they do nothing and cost nothing. A closed terminal's buildings are gone with it, like its garage."""
import logging
import random
import time

from . import bank, db

log = logging.getLogger("fmpro.finance")
rng = random.Random()                                      # nosec B311  # a game's luck, not security
LEVELS = 3
NEAR = 4000                                                # game metres from a city's middle that still count as in it
# key: (icon, name, price in Settings, % a level, what a level does)
KINDS = {
    "fuel": ("⛽", "Fuel island", "terminal_fuel_price", 5, "{n}% cheaper fuel for company trucks that fill up in this city, and for crew loads that leave from here"),
    "lounge": ("🛋️", "Driver lounge", "terminal_lounge_price", 2, "{n}% more XP on loads for members based here, and a better mood for the crew"),
    "wash": ("🧽", "Truck wash and inspection bay", "terminal_wash_price", 15, "{n}% fewer breakdowns for crew trucks based here"),
    "sales": ("📞", "Sales office", "terminal_sales_price", 1, "{n}% of the load's pay on top of the terminal bonus, for loads that start or end in this city"),
    "gate": ("🛡️", "Security gate", "terminal_gate_price", 20, "{n}% fewer damaged crew loads and cargo thefts, for loads that leave from here"),
}
RANKS = ((12, "Hub"), (7, "Branch"), (3, "Depot"), (0, "Yard"))      # from this many levels
SCHEMA = """
CREATE TABLE IF NOT EXISTS terminal_buildings (
    terminal_id INTEGER NOT NULL, kind TEXT NOT NULL, level INTEGER NOT NULL DEFAULT 1, paid REAL NOT NULL DEFAULT 0, built_at REAL NOT NULL,
    PRIMARY KEY (terminal_id, kind));
CREATE TABLE IF NOT EXISTS terminal_gains (
    id INTEGER PRIMARY KEY, terminal_id INTEGER NOT NULL, kind TEXT NOT NULL, what TEXT NOT NULL DEFAULT '', amount REAL NOT NULL DEFAULT 0, n INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_terminal_gains ON terminal_gains(terminal_id, kind, created_at);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    have = {r[1] for r in c.execute("PRAGMA table_info(terminal_requests)")}
    for col, decl in (("building", "TEXT NOT NULL DEFAULT ''"), ("level", "INTEGER NOT NULL DEFAULT 0")):
        if col not in have:
            c.execute(f"ALTER TABLE terminal_requests ADD COLUMN {col} {decl}")
    c.commit()


def on():
    from . import terminals
    return db.setting("terminal_buildings_on", "0") == "1" and terminals.on()


# ------------------------------------------------------------------------------------------------ what a terminal has
def level(tid, kind):
    """The level of a building at an open terminal; 0 for none, or while they're off."""
    if not tid or not on():
        return 0
    return db.val("""SELECT b.level FROM terminal_buildings b JOIN terminals t ON t.id=b.terminal_id
                     WHERE b.terminal_id=? AND b.kind=? AND t.status='open'""", (tid, kind), 0) or 0


def share(tid, kind):
    """What a building there does now, as a share (0.1 for 10%)."""
    return level(tid, kind) * KINDS[kind][3] / 100


def price(kind, lv):
    return round(max(0.0, db.setting_f(KINDS[kind][2], 10000)) * lv, 2)


def upkeep_pct():
    return max(0.0, min(100.0, db.setting_f("terminal_building_upkeep", 3)))


def upkeep(tid):
    """What a terminal's buildings add to its rent a month."""
    if not tid or not on():
        return 0.0
    return round((db.val("SELECT SUM(paid) FROM terminal_buildings WHERE terminal_id=?", (tid,), 0) or 0) * upkeep_pct() / 100, 2)


def rank(t):
    """(its rank's name, its levels, how many more for the next rank or 0)."""
    n = (db.val("SELECT SUM(level) FROM terminal_buildings WHERE terminal_id=?", (t["id"],), 0) or 0) + (1 if t.get("garage") else 0)
    name = next(r for least, r in RANKS if n >= least)
    return name, n, min((least - n for least, _r in RANKS if least > n), default=0)


def effect(kind, lv):
    return KINDS[kind][4].format(n=KINDS[kind][3] * lv)


def rows(tid):
    """Every building for a terminal's page: what it has, what the next level does and costs, what it brought in."""
    have = {r["kind"]: r for r in db.q("SELECT * FROM terminal_buildings WHERE terminal_id=?", (tid,))}
    got = {r["kind"]: r for r in db.q("SELECT kind, SUM(amount) amount, SUM(n) n FROM terminal_gains WHERE terminal_id=? GROUP BY kind", (tid,))}
    out = []
    for k, (icon, name, _set, _step, _what) in KINDS.items():
        b, g = have.get(k) or {}, got.get(k) or {}
        lv = b.get("level") or 0
        out.append({"key": k, "icon": icon, "name": name, "level": lv, "paid": b.get("paid") or 0, "now": effect(k, lv) if lv else "",
                    "next": effect(k, lv + 1) if lv < LEVELS else "", "price": price(k, lv + 1) if lv < LEVELS else 0,
                    "gained": round(g.get("amount") or 0, 2), "times": g.get("n") or 0})
    return out


# ------------------------------------------------------------------------------------------------ building
def plan(tid, kind, want=None):
    """(why the next level can't be built or "", the terminal, the level it would be, its cost), money aside. want: the
    level somebody asked for."""
    t = db.one("SELECT * FROM terminals WHERE id=? AND status='open'", (tid or 0,))
    if kind not in KINDS:
        return "Pick a building.", t, 0, 0.0
    if not t:
        return "That terminal isn't open.", None, 0, 0.0
    if not on():
        return "Terminal upgrades are off in Settings.", t, 0, 0.0
    name, lv = KINDS[kind][1], level(tid, kind)
    if lv >= LEVELS:
        return f"{t['name']} already has the best {name.lower()}.", t, lv, 0.0
    if want and lv >= want:
        return f"{t['name']} already has a level {lv} {name.lower()}.", t, want, 0.0
    return "", t, lv + 1, price(kind, lv + 1)


def build(tid, kind, uid, told=None, want=None, now=None):
    """Build a building, or its next level. told: a member who hears about it another way. Returns (ok, message)."""
    from . import economy, reports
    now = now or time.time()
    with bank.lock:
        why, t, lv, cost = plan(tid, kind, want)
        if why:
            return False, why
        name = KINDS[kind][1]
        if economy.balance() < cost:
            return False, f"A level {lv} {name.lower()} costs {reports.money_txt(cost)}, more than the company has."
        c = db.conn()
        cur = c.execute("""INSERT INTO terminal_buildings(terminal_id, kind, level, paid, built_at) VALUES (?,?,?,?,?)
                           ON CONFLICT(terminal_id, kind) DO UPDATE SET level=excluded.level, paid=paid+excluded.paid, built_at=excluded.built_at
                           WHERE level=excluded.level-1""", (tid, kind, lv, cost, now))
        c.commit()
        if cur.rowcount != 1:                              # another click got there first
            return False, f"{t['name']} already has a level {lv} {name.lower()}."
        if cost:
            economy.post("terminal building", -cost, f"{name}, level {lv}: {t['name']} ({t['city']})")
    db.audit(uid, "terminal building", f"{t['name']}: {name}, level {lv}")
    if t["manager_id"] and t["manager_id"] not in (uid, told):
        db.notify(t["manager_id"], f"🏗️ {t['name']} has a level {lv} {name.lower()} now.", f"/terminals/{tid}", "info")
    return True, f"{t['name']} has a level {lv} {name.lower()} now. It adds {reports.money_txt(round(cost * upkeep_pct() / 100, 2))} a month to the rent."


# ------------------------------------------------------------------------------------------------ what they do
def gained(tid, kind, amount=0.0, n=1, what="", now=None):
    return db.insert("terminal_gains", terminal_id=tid, kind=kind, what=what, amount=round(amount or 0, 2), n=n, created_at=now or time.time())


def fuel_saved(tid, start, end):
    """What the island took off the members' fill-ups in a month. The crew's loads aren't in a terminal's result either."""
    return round(db.val("SELECT SUM(amount) FROM terminal_gains WHERE terminal_id=? AND kind='fuel' AND what='' AND created_at>=? AND created_at<?", (tid, start, end), 0) or 0, 2)


def _from(game, city):
    """The open terminal a load leaves from. Crew loads say "Denver, Colorado", others "Denver"."""
    from . import terminals
    city = city or ""
    return terminals.at_city(game, city) or (terminals.at_city(game, city.split(",")[0]) if "," in city else None)


def on_fill(uid, litres, cost, game, x, z, now=None, job_id=None, undo=None):
    """A company truck filled up: the island in that city pays part of it back. cost: what the company paid at the pump."""
    if cost <= 0 or x is None or z is None or not on():
        return 0.0
    from . import growth, nextload, terminals, units
    city = nextload._city_at(game or "ats", x, z, NEAR)
    t = terminals.at_city(game, city) if city else None
    amt = round(cost * share(t["id"], "fuel"), 2) if t else 0.0
    if amt < .01:
        return 0.0
    g = gained(t["id"], "fuel", amt, now=now)
    i = growth.post("fuel savings", amt, f"Fuel island at {t['name']}: {units.vol(litres, game)}", now, job_id=job_id)
    if undo is not None:
        undo["ledger"].append(i)
        undo["terminal_gains"].append(g)
    return amt


def crew_fuel(game, src, fuel):
    """(what a crew load from there pays for its fuel, what the island takes off)."""
    if not fuel or not on():
        return fuel, 0.0
    t = _from(game, src)
    off = round(fuel * share(t["id"], "fuel"), 2) if t else 0.0
    return round(fuel - off, 2), off


def crew_saved(trip, part=1.0):
    """A crew load that had cheaper fuel is over (or part of it, when it was given back)."""
    amt = round((trip.get("fuel_saved") or 0) * part, 2)
    t = _from(trip["game"], trip["src"]) if amt >= .01 else None
    if t:
        gained(t["id"], "fuel", amt, what="crew")


def _home(uid):
    return db.val("SELECT terminal_id FROM users WHERE id=?", (uid or 0,))


def xp_share(uid):
    return share(_home(uid), "lounge") if on() else 0.0


def on_xp(job, xp):
    """Keep how much of a load's XP the lounge gave."""
    s = xp_share(job.get("user_id"))
    extra = xp - int(round(xp / (1 + s), 6)) if s and xp else 0
    if extra > 0:
        gained(_home(job["user_id"]), "lounge", n=extra)


def mood(truck_id):
    """What the lounge adds to a crew driver's mood a week."""
    return level(db.val("SELECT terminal_id FROM trucks WHERE id=?", (truck_id or 0,)), "lounge") if on() else 0


def spared(truck, load, what):
    """True when the bay or the gate kept this trouble (crewlife.trouble's columns) from happening to a crew load."""
    if not on():
        return False
    if what["trouble"] == "breakdown":
        tid, kind, worth = truck.get("terminal_id"), "wash", what["cost"]
    elif what["trouble"] == "damage":
        t = _from(truck.get("game") or "ats", load["src"])
        tid, kind, worth = t["id"] if t else None, "gate", what["damage"] * (load["pay"] or 0)
    else:
        return False
    odds = share(tid, kind)
    if not odds or rng.random() >= odds:
        return False
    gained(tid, kind, worth)
    return True


def guarded(job_id, worth):
    """True when the gate of the terminal a member's load left from kept it from being stolen."""
    job = db.one("SELECT game, source_city FROM jobs WHERE id=?", (job_id or 0,)) if on() else None
    t = _from(job["game"] or "ats", job["source_city"]) if job else None
    odds = share(t["id"], "gate") if t else 0
    if not odds or rng.random() >= odds:
        return False
    gained(t["id"], "gate", worth)
    return True
