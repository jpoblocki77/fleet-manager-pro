"""Household bills: each member picks where they live, their insurance, food and so on, 4 options each. When the
Owner turns it on (Settings, Economy), the week's bills come out of the member's own bank account every Friday, right
after payday and loan instalments. A member who hasn't picked pays the cheapest option. Fridays missed while the
program was closed are made up; turning it off and on again starts afresh from the next Friday."""
import logging
import time

from . import bank, db, economy

log = logging.getLogger("fmpro.bank")

# key, name, [(option key, name, weekly cost)] cheapest first. The names are for the bank statement: the page's own
# words (and their translations) are in templates/household.html.
ITEMS = [
    ("home", "Home", [
        ("room", "Room in a shared house", 120),
        ("apartment", "Apartment", 300),
        ("condo", "Condo", 450),
        ("house", "House", 650)]),
    ("home_insurance", "Home insurance", [
        ("basic", "Basic", 8),
        ("standard", "Standard", 15),
        ("full", "Full", 35),
        ("premium", "Premium", 60)]),
    ("medical", "Medical insurance", [
        ("catastrophic", "Catastrophic", 60),
        ("bronze", "Bronze", 95),
        ("silver", "Silver", 130),
        ("gold", "Gold", 175)]),
    ("food", "Food", [
        ("budget", "Budget", 60),
        ("home_cooking", "Home cooking", 110),
        ("eat_out", "Eat out sometimes", 170),
        ("diners", "Diners every day", 260)]),
    ("car", "Car", [
        ("bus", "Bus pass", 15),
        ("used", "Used compact", 70),
        ("sedan", "New sedan", 140),
        ("pickup", "Pickup truck", 190)]),
    ("car_insurance", "Car insurance", [
        ("liability", "Liability", 20),
        ("standard", "Standard", 35),
        ("full", "Full coverage", 55),
        ("premium", "Premium", 80)]),
    ("utilities", "Utilities", [
        ("low", "Careful", 40),
        ("normal", "Normal", 60),
        ("comfy", "Comfortable", 85),
        ("high", "Never think about it", 120)]),
    ("phone", "Phone and internet", [
        ("prepaid", "Prepaid phone", 15),
        ("basic", "Phone and basic internet", 25),
        ("fast", "Unlimited phone and fast internet", 40),
        ("max", "Everything unlimited", 60)]),
]
BY_KEY = {k: (name, opts) for k, name, opts in ITEMS}
MAKE_UP = 52            # at most a year of missed Fridays at once
# A serious accident: the medical bill by the medical plan, and the car insurance's deductible (scaled like the bills)
CRASH_MEDICAL = {"catastrophic": 3000, "bronze": 1500, "silver": 600, "gold": 100}
CRASH_DEDUCTIBLE = {"liability": 1000, "standard": 500, "full": 250, "premium": 0}
CRASH_GAP = 600         # one accident's bills per 10 minutes at most
WHERE_EVERY = 300       # how often (seconds) the driver's state is noted while driving
GAMES = ("ats", "ets2")
_crashed, _where_t = {}, {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS household_choices (
    user_id INTEGER NOT NULL REFERENCES users(id), item TEXT NOT NULL, choice TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (user_id, item));
CREATE TABLE IF NOT EXISTS household_bills (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), next_due REAL NOT NULL);
CREATE TABLE IF NOT EXISTS household_where (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), game TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("household_bills", "0") == "1"


def scale():
    return max(0.0, min(10.0, db.setting_f("household_scale", 1.0)))


def picks(uid):
    """{item: option key}: what the member picked, the cheapest where they haven't."""
    got = {r["item"]: r["choice"] for r in db.q("SELECT item, choice FROM household_choices WHERE user_id=?", (uid,))}
    p = {k: got[k] if got.get(k) in {o[0] for o in opts} else opts[0][0] for k, _, opts in ITEMS}
    if p["home"] == "room":
        from . import family
        if family.needs_space(uid):
            p["home"] = "apartment"                         # a family doesn't fit in a shared house
    return p


def saved_pick(uid, item):
    """What the member picked themself, the cheapest when they haven't."""
    return db.val("SELECT choice FROM household_choices WHERE user_id=? AND item=?", (uid, item)) or BY_KEY[item][1][0][0]


def owns_home(uid):
    from . import house
    return bool(house.lives_in(uid))


def bills(uid):
    """[{item, name, option, cost}] this week, scaled, and the total."""
    from . import family, house, nightschool
    s, p, out, own = scale(), picks(uid), [], house.lives_in(uid)
    for k, name, opts in ITEMS:
        o = next(o for o in opts if o[0] == p[k])
        if k == "home" and own:
            o = ("own", house.name(own), 0)                 # their own home: the mortgage takes the bill's place
        if k == "food" and nightschool.has(uid, "cooking"):
            o = (o[0], f"{o[1]}, {nightschool.FOOD_OFF}% off from the cooking course", o[2] * nightschool.less(uid, "cooking", nightschool.FOOD_OFF))
        out.append({"item": k, "name": name, "option": o[1], "cost": round(o[2] * s, 2)})
    out += family.bill_lines(uid, s)                        # the pets, partner and kids
    return out, round(sum(b["cost"] for b in out), 2)


def choose(uid, form):
    """Save the member's picks from a form ({item: option key}); unknown keys are ignored. Returns how many changed."""
    now, p, n = time.time(), picks(uid), 0
    for k, (_, opts) in BY_KEY.items():
        v = form.get(k)
        if v in {o[0] for o in opts} and v != p[k]:
            db.ex("INSERT INTO household_choices(user_id, item, choice, updated_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(user_id, item) DO UPDATE SET choice=excluded.choice, updated_at=excluded.updated_at",
                  (uid, k, v, now))
            n += 1
    if n:
        db.audit(uid, "household", f"{n} choice{'s' if n != 1 else ''} changed")
    return n


def option_name(item, key):
    return next((o[1] for o in BY_KEY[item][1] if o[0] == key), key)


def home_bonus():
    """The home-time bonus a week (Settings, Economy), paid on payday when your last drive ended in your home state."""
    return max(0.0, min(10000.0, db.setting_f("household_home_bonus", 100.0)))


# ------------------------------------------------------------------------------------------------ where you live
def city(uid, game):
    """The city the member lives in, in this game, or ""."""
    return (db.val("SELECT choice FROM household_choices WHERE user_id=? AND item=?", (uid, f"city_{game}")) or "").strip()


def cities(game):
    """The game's city names, sorted."""
    from . import nextload
    return sorted({n for n in nextload._names(game)[0].values() if n}, key=str.lower)


def set_city(uid, game, name):
    """Save where the member lives (a city of the game, any case; "" clears it). Returns True when it changed,
    False when unchanged, None when the name isn't a city of the game."""
    if game not in GAMES:
        return None
    name = (name or "").strip()[:80]
    if name:
        known = {c.lower(): c for c in cities(game)}
        if name.lower() not in known:
            return None
        name = known[name.lower()]
    if name == city(uid, game):
        return False
    if name:
        db.ex("INSERT INTO household_choices(user_id, item, choice, updated_at) VALUES (?,?,?,?) "
              "ON CONFLICT(user_id, item) DO UPDATE SET choice=excluded.choice, updated_at=excluded.updated_at",
              (uid, f"city_{game}", name, time.time()))
    else:
        db.ex("DELETE FROM household_choices WHERE user_id=? AND item=?", (uid, f"city_{game}"))
    db.audit(uid, "household", f"lives in {name or 'nowhere set'} ({game.upper()})")
    return True


def home_states(uid, game):
    """The state(s) (ETS2: country) the member's home city is in, as a set; empty when no city is set."""
    c = city(uid, game).lower()
    if not c:
        return set()
    from . import nextload
    return nextload.my_state(game, uid, c, "save")


def note_where(uid, game, x, z, now=None, force=False):
    """Note the state the driver is in (every WHERE_EVERY seconds while driving, and when the game closes)."""
    now = now or time.time()
    if game not in GAMES or (not force and 0 <= now - _where_t.get(uid, 0) < WHERE_EVERY):
        return
    _where_t[uid] = now
    from . import fuel_prices
    try:
        st = fuel_prices.state_at(game, float(x), float(z))
    except (TypeError, ValueError):
        return
    if st:
        db.ex("INSERT INTO household_where(user_id, game, state, at) VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE "
              "SET game=excluded.game, state=excluded.state, at=excluded.at", (uid, game, st, now))
        from . import perdiem
        perdiem.note(uid, game, st, now)                # where each day ended, for the per diem


def at_home(uid, since):
    """(game, state) when the member's last drive, since then, ended in their home state; else None."""
    w = db.one("SELECT game, state, at FROM household_where WHERE user_id=?", (uid,))
    if not w or w["at"] < since or w["state"] not in home_states(uid, w["game"]):
        return None
    return w["game"], w["state"]


# ------------------------------------------------------------------------------------------------ accidents
def crash_costs(uid):
    """(medical bill, car insurance deductible) a serious accident costs this member, scaled."""
    p, s = picks(uid), scale()
    return round(CRASH_MEDICAL.get(p["medical"], 0) * s, 2), round(CRASH_DEDUCTIBLE.get(p["car_insurance"], 0) * s, 2)


def crash(uid, detail, job_id=None, now=None):
    """A serious accident: the medical bill and the car insurance's deductible come out of the member's own bank
    account, when Drivers pay household bills is on. Returns what was taken."""
    now = now or time.time()
    from . import cdl
    if not enabled() or uid in cdl.SIMULATED or 0 <= now - _crashed.get(uid, -CRASH_GAP) < CRASH_GAP:
        return 0.0
    _crashed[uid] = now
    p, (med, ded) = picks(uid), crash_costs(uid)
    with bank.lock:
        if med >= 0.01:
            economy.post("household", -med, f"Medical bill after a serious accident ({detail}), "
                         f"{option_name('medical', p['medical'])} plan", account="driver", user_id=uid, job_id=job_id)
        if ded >= 0.01:
            economy.post("household", -ded, f"Car insurance deductible after a serious accident, "
                         f"{option_name('car_insurance', p['car_insurance'])}", account="driver", user_id=uid, job_id=job_id)
    total = round(med + ded, 2)
    if total >= 0.01:
        cur = db.setting("currency", "$")
        db.notify(uid, f"Serious accident: a medical bill of {cur}{med:,.2f} and a car insurance deductible of "
                       f"{cur}{ded:,.2f} came out of your bank account.", "/household", "warning")
        log.info("driver #%s: serious accident bills %.2f (%s)", uid, total, detail)
    return total


def weekly_pay(uid, now=None):
    """The member's average pay a week over the last 4 weeks."""
    now = now or time.time()
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account='driver' AND user_id=? AND category='payday' "
                        "AND created_at>=?", (uid, now - 28 * 86400), 0.0) / 4, 2)


def next_due(uid):
    return db.val("SELECT next_due FROM household_bills WHERE user_id=?", (uid,)) or bank.next_payday()


def process(now=None):
    """Friday's household bills, taken after payday and loan instalments, and the home time bonus for a member whose
    last drive in the past week ended in their home state. Returns the members charged."""
    now = now or time.time()
    from . import family
    charged, homed, base = [], [], round(home_bonus(), 2)
    with bank.lock:
        if not enabled():
            db.ex("DELETE FROM household_bills")            # on again: starts from the next Friday, nothing made up
            return charged
        from . import cdl
        db.ex("INSERT OR IGNORE INTO household_bills(user_id, next_due) SELECT id, ? FROM users "
              "WHERE status='active' AND username!='former-drivers'", (bank.next_payday(now),))
        for r in db.q("SELECT b.user_id, b.next_due FROM household_bills b JOIN users u ON u.id=b.user_id "
                      "WHERE b.next_due<=? AND u.status='active' AND u.username!='former-drivers' ORDER BY b.user_id",
                      (now,)):
            uid, due, weeks = r["user_id"], r["next_due"], 0
            while due <= now and weeks < MAKE_UP:
                if uid not in cdl.SIMULATED:
                    rows, _ = bills(uid)
                    when = time.strftime("%b %d", time.localtime(due))
                    from . import creditcard
                    creditcard.charge(uid, round(sum(b["cost"] for b in rows if b["cost"] >= 0.01), 2), "household",
                                      f"Household bills (week of {when})")
                    for b in rows:
                        if b["cost"] >= 0.01:
                            economy.post("household", -b["cost"], f"{b['name']}: {b['option']} (week of {when})",
                                         account="driver", user_id=uid)
                    weeks += 1
                due = bank.next_payday(due)
            if due <= now:                                   # more than MAKE_UP missed: the rest is let go
                due = bank.next_payday(now)
            db.ex("UPDATE household_bills SET next_due=? WHERE user_id=?", (due, uid))
            if weeks:
                charged.append(uid)
                home = at_home(uid, now - 7 * 86400) if base >= 0.01 else None
                if home:                                     # once, however many Fridays were made up
                    more = family.home_pct(uid)              # someone was waiting
                    bonus = round(base * (1 + more / 100), 2)
                    text = f"Home time bonus: last drive ended at home ({home[1]}{f', family +{more}%' if more else ''})"
                    economy.post("home time", -bonus, f"{text} ({economy.user_name(uid)})")
                    economy.post("home time", bonus, text, account="driver", user_id=uid)
                    homed.append((uid, bonus))
    for uid, bonus in homed:
        cur = db.setting("currency", "$")
        db.notify(uid, f"Home time bonus: {cur}{bonus:,.2f} for ending the week at home.", "/household", "success")
    for uid in charged:
        if bank.balance(uid) < 0:
            db.notify(uid, "Your household bills took your bank account below zero. Your next pay covers it.",
                      "/household", "warning")
        log.info("household bills: member #%s charged", uid)
    return charged
