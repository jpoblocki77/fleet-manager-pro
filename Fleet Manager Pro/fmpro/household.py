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

SCHEMA = """
CREATE TABLE IF NOT EXISTS household_choices (
    user_id INTEGER NOT NULL REFERENCES users(id), item TEXT NOT NULL, choice TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (user_id, item));
CREATE TABLE IF NOT EXISTS household_bills (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), next_due REAL NOT NULL);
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
    return {k: got[k] if got.get(k) in {o[0] for o in opts} else opts[0][0] for k, _, opts in ITEMS}


def bills(uid):
    """[{item, name, option, cost}] this week, scaled, and the total."""
    s, p, out = scale(), picks(uid), []
    for k, name, opts in ITEMS:
        o = next(o for o in opts if o[0] == p[k])
        out.append({"item": k, "name": name, "option": o[1], "cost": round(o[2] * s, 2)})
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


def weekly_pay(uid, now=None):
    """The member's average pay a week over the last 4 weeks."""
    now = now or time.time()
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account='driver' AND user_id=? AND category='payday' "
                        "AND created_at>=?", (uid, now - 28 * 86400), 0.0) / 4, 2)


def next_due(uid):
    return db.val("SELECT next_due FROM household_bills WHERE user_id=?", (uid,)) or bank.next_payday()


def process(now=None):
    """Friday's household bills, taken after payday and loan instalments. Returns the members charged."""
    now = now or time.time()
    charged = []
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
    for uid in charged:
        if bank.balance(uid) < 0:
            db.notify(uid, "Your household bills took your bank account below zero. Your next pay covers it.",
                      "/household", "warning")
        log.info("household bills: member #%s charged", uid)
    return charged
