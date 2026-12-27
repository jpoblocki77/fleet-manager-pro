"""Rainy-day surprises: about once a month something goes wrong at home, with the car or at the doctor's, and the member
pays their part of it from My Bank. Off until the Owner turns it on (Settings, Economy).

* Drawn on Fridays after the bills, never two within two weeks. Fridays missed while the program was closed aren't made
  up: at most one surprise waits. Only members who were paid in the last four weeks get any.
* The insurance picked on the Household page sets the member's share of the cost, and the most they pay in a year is the
  limit in Settings; the insurance pays the rest.
* A furnace, a roof or a pipe is the landlord's problem unless they live in a home of their own (house.py). No car, no
  car trouble. Costs follow "Household costs x".
"""
import logging
import secrets
import time

from . import bank, db, economy

log = logging.getLogger("fmpro.bank")
DAY = 86400
CHANCE, GAP = 0.3, 13.5 * DAY           # a Friday's chance once two weeks have passed: about one every 4 weeks
YEAR = 365 * DAY
_rand = secrets.SystemRandom()

# key, which insurance pays, what happened, cost from, cost to, needs (own: a home of their own, car: a car)
EVENTS = [
    ("furnace", "home_insurance", "The furnace quit", 1800, 4200, "own"),
    ("roof", "home_insurance", "The roof leaked", 1200, 3800, "own"),
    ("pipe", "home_insurance", "A pipe burst", 900, 2600, "own"),
    ("break_in", "home_insurance", "Someone broke in and took the TV", 300, 1200, ""),
    ("fridge", "home_insurance", "A power surge killed the fridge", 400, 1100, ""),
    ("bumper", "car_insurance", "A fender bender in the parking lot", 500, 1900, "car"),
    ("windshield", "car_insurance", "A rock cracked your car's windshield", 250, 480, "car"),
    ("hail", "car_insurance", "Hail dented your car", 600, 2200, "car"),
    ("dentist", "medical", "The dentist found a bad tooth", 250, 1200, ""),
    ("er", "medical", "A trip to the emergency room", 700, 3500, ""),
    ("glasses", "medical", "You need new glasses", 150, 450, ""),
]
# the member's share of the cost in percent, by the insurance they picked
SHARE = {
    "home_insurance": {"basic": 80, "standard": 50, "full": 25, "premium": 10},
    "car_insurance": {"liability": 100, "standard": 70, "full": 30, "premium": 10},
    "medical": {"catastrophic": 90, "bronze": 60, "silver": 35, "gold": 10},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS surprises (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, cost REAL NOT NULL,
    paid REAL NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_surprises ON surprises(user_id, created_at);
CREATE TABLE IF NOT EXISTS surprise_draws (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), next_due REAL NOT NULL, last_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("surprises_on", "0") == "1"


def limit():
    """The most a member pays for surprises in a year."""
    return max(0.0, db.setting_f("surprises_limit", 4000))


def year_paid(uid, now=None):
    return round(db.val("SELECT SUM(paid) FROM surprises WHERE user_id=? AND created_at>?", (uid, (now or time.time()) - YEAR), 0.0) or 0.0, 2)


def possible(uid):
    """The events that can happen to this member, by how they live."""
    from . import house, household
    has = {"": True, "own": bool(house.lives_in(uid)), "car": household.picks(uid)["car"] != "bus"}
    return [e for e in EVENTS if has[e[5]]]


def hit(uid, kind=None, now=None):
    """Something goes wrong: the member's share comes out of their bank account. Returns the surprises row."""
    from . import household
    now, cur = now or time.time(), db.setting("currency", "$")
    events = [e for e in possible(uid) if kind in (None, e[0])]
    if not events:
        return None
    key, ins, text, low, high, _needs = _rand.choice(events)
    cost = round(_rand.uniform(low, high) * household.scale(), -1)
    if cost < 1:
        return None
    pick = household.picks(uid)[ins]
    plan = f"{household.option_name(ins, pick)} {household.BY_KEY[ins][0].lower()}"
    with bank.lock:
        share, room = cost * SHARE[ins][pick] / 100, max(0.0, limit() - year_paid(uid, now))
        paid = round(min(share * _skill(uid, ins), room), 2)
        saved = round(min(share, room) - paid, 2)
        sid = db.insert("surprises", user_id=uid, kind=key, cost=cost, paid=paid, created_at=now)
        economy.post("surprise", -paid, f"{text}: your part of {cur}{cost:,.2f} ({plan})", account="driver", user_id=uid)
        left = bank.balance(uid)
    covered = round(cost - paid - saved, 2)
    msg = f"{text}: {cur}{cost:,.2f}. " + (f"Your {plan} paid {cur}{covered:,.2f}" if covered else f"Your {plan} doesn't cover it")
    msg += f"; what you learned at night school saved you {cur}{saved:,.2f}" if saved else ""
    msg += f"; {cur}{paid:,.2f} came out of your bank account." if paid else "."
    db.notify(uid, msg + (" That took it below zero." if paid and left < 0 else ""), "/household#hh-surprises", "warning")
    log.info("member #%s: surprise %s, %.2f of %.2f", uid, key, paid, cost)
    return db.one("SELECT * FROM surprises WHERE id=?", (sid,))


def _skill(uid, ins):
    """What the member's part is multiplied by, for what they learned at night school."""
    from . import nightschool
    course = {"home_insurance": ("handyman", nightschool.HOME_OFF), "medical": ("health", nightschool.HEALTH_OFF)}.get(ins)
    return nightschool.less(uid, *course) if course else 1.0


def info(uid):
    """What the Household page shows."""
    from . import household
    p, names = household.picks(uid), {e[0]: e[2] for e in EVENTS}
    return {"on": enabled(), "limit": limit(), "year": year_paid(uid),
            "shares": [{"name": household.BY_KEY[k][0], "plan": household.option_name(k, p[k]), "pct": round(SHARE[k][p[k]] * _skill(uid, k))} for k in SHARE],
            "rows": [dict(r, text=names.get(r["kind"], r["kind"])) for r in
                     db.q("SELECT * FROM surprises WHERE user_id=? ORDER BY id DESC LIMIT 12", (uid,))]}


def process(now=None):
    """Friday's draw, after the bills. Returns the members something happened to."""
    from . import cdl
    now, out = now or time.time(), []
    with bank.lock:
        if not enabled():
            db.ex("DELETE FROM surprise_draws")             # on again: starts afresh, two quiet weeks first
            return out
        db.ex("INSERT OR IGNORE INTO surprise_draws(user_id, next_due, last_at) SELECT id, ?, ? FROM users "
              "WHERE status='active' AND username!='former-drivers'", (bank.next_payday(now), now))
        for r in db.q("SELECT d.* FROM surprise_draws d JOIN users u ON u.id=d.user_id WHERE d.next_due<=? AND u.status='active'",
                      (now,)):
            uid = r["user_id"]
            db.ex("UPDATE surprise_draws SET next_due=? WHERE user_id=?", (bank.next_payday(now), uid))
            if uid in cdl.SIMULATED or now - r["last_at"] < GAP or _rand.random() >= CHANCE:
                continue
            if not db.val("SELECT 1 FROM ledger WHERE account='driver' AND user_id=? AND category='payday' AND created_at>?",
                          (uid, now - 28 * DAY)):
                continue                                    # not driving: nothing goes wrong either
            if hit(uid, now=now):
                db.ex("UPDATE surprise_draws SET last_at=? WHERE user_id=?", (now, uid))
                out.append(uid)
    return out
