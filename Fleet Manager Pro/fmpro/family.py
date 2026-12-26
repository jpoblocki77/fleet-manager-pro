"""Family and pets: a member adopts a dog or a cat, gets married and has kids, paid from My Bank. Off until the Owner
turns it on (Settings, Economy).

* Everyone at home adds to the week's household bills (household.bills), so they only cost anything a week while
  "Drivers pay household bills" is on.
* A dog adds DOG_XP % and a cat CAT_XP % to the XP of every load (economy.job_xp), once each however many there are.
* Someone waiting at home makes the home-time bonus bigger: by HOME_PARTNER % married and HOME_KID % for each kid.
* A baby is born BABY_WEEKS after it's paid for; the medical insurance covers part (medcard.COVERED). Kids grow a year
  every YEAR_WEEKS real weeks. A birthday costs a party while household bills are on. At GROWN they move out.
* A family doesn't fit in a room in a shared house: it's billed as an apartment (household.picks).

Prices follow "Household costs x" and can go on a credit card. Turning it off stops anyone new joining; the family
stays. On the ledger it's "family", which a driver's linked save game keeps (savemoney.DRIVER_KEPT).
"""
import logging
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("family", __name__)
WEEK = 7 * 86400

PETS = {"dog": {"name": "Dog", "icon": "🐕", "price": 300, "week": 20}, "cat": {"name": "Cat", "icon": "🐈", "price": 200, "week": 12}}
MOST_PETS, MOST_KIDS = 2, 3
WEDDING, DIVORCE, BABY, PARTY = 8_000, 4_000, 1_500, 50
PARTNER_WEEK = 60
KID_WEEK = ((13, 60), (5, 35), (0, 40))      # from this age, a week
DOG_XP, CAT_XP, HOME_PARTNER, HOME_KID = 2, 1, 50, 25
BABY_WEEKS, YEAR_WEEKS, GROWN = 4, 4, 18

SCHEMA = """
CREATE TABLE IF NOT EXISTS family_members (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, name TEXT NOT NULL,
    price REAL NOT NULL DEFAULT 0, joined_at REAL NOT NULL, told_age INTEGER NOT NULL DEFAULT -1,
    status TEXT NOT NULL DEFAULT 'home', left_at REAL);
CREATE INDEX IF NOT EXISTS ix_family_members ON family_members(user_id, status);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("family_on", "0") == "1"


def _cur(v):
    return f"{db.setting('currency', '$')}{v:,.2f}"


def _price(v):
    from . import household
    return round(v * max(0.05, household.scale()), 2)


def _name(v):
    return " ".join((v or "").split())[:30]


def at_home(uid):
    """Everyone living there, the pets last. A kid whose joined_at is still to come is on the way."""
    return db.q("SELECT * FROM family_members WHERE user_id=? AND status='home' ORDER BY CASE kind WHEN 'partner' THEN 0 WHEN 'kid' THEN 1 "
                "ELSE 2 END, joined_at, id", (uid,))


def age(r, now=None):
    """A kid's age in years; -1 before it's born."""
    return math.floor(((now or time.time()) - r["joined_at"]) / (YEAR_WEEKS * WEEK)) if r["joined_at"] <= (now or time.time()) else -1


def week_cost(r, now=None):
    """What one of them costs a week, before "Household costs x"."""
    if r["kind"] in PETS:
        return PETS[r["kind"]]["week"]
    if r["kind"] == "partner":
        return PARTNER_WEEK
    a = age(r, now)
    return next(c for low, c in KID_WEEK if a >= low) if a >= 0 else 0


# ------------------------------------------------------------------------------------------------ what they change
def needs_space(uid):
    return bool(db.val("SELECT 1 FROM family_members WHERE user_id=? AND status='home' AND kind IN ('partner','kid')", (uid,)))


def bill_lines(uid, scale):
    """The family's lines on the week's household bills."""
    rows, out = at_home(uid), []
    for item, name, some in (("family", "Family", [r for r in rows if r["kind"] not in PETS]), ("pets", "Pets", [r for r in rows if r["kind"] in PETS])):
        cost = round(sum(week_cost(r) for r in some) * scale, 2)
        if cost:
            out.append({"item": item, "name": name, "option": ", ".join(r["name"] for r in some if week_cost(r)), "cost": cost})
    return out


def xp_pct(uid):
    have = {r["kind"] for r in db.q("SELECT DISTINCT kind FROM family_members WHERE user_id=? AND status='home'", (uid,))} if uid else set()
    return (DOG_XP if "dog" in have else 0) + (CAT_XP if "cat" in have else 0)


def home_pct(uid):
    """How much bigger the home-time bonus is, in percent."""
    rows = at_home(uid)
    return (HOME_PARTNER if any(r["kind"] == "partner" for r in rows) else 0) + HOME_KID * sum(r["kind"] == "kid" and age(r) >= 0 for r in rows)


# ------------------------------------------------------------------------------------------------ joining and leaving
def _pay(uid, amount, text):
    """Take it from the card, bank account or savings. Returns why it can't, or None. Call with bank.lock held."""
    from .house import _take
    short = _take(uid, amount, "family", "family", text)
    if short:
        return f"Not enough money: it costs {_cur(amount)} and your bank account and savings are {_cur(short)} short."
    if amount:
        economy.post("family", -amount, text, account="driver", user_id=uid)
    return None


def adopt(uid, kind, name):
    """Returns (ok, message)."""
    if not enabled():
        return False, "Family and pets are turned off in this company."
    name = _name(name)
    if kind not in PETS or not name:
        return False, "Pick a dog or a cat, and give it a name."
    with bank.lock:
        if sum(r["kind"] in PETS for r in at_home(uid)) >= MOST_PETS:
            return False, f"You already have {MOST_PETS} pets."
        cost = _price(PETS[kind]["price"])
        why = _pay(uid, cost, f"{PETS[kind]['name']} adopted: {name}")
        if why:
            return False, why
        db.insert("family_members", user_id=uid, kind=kind, name=name, price=cost, joined_at=time.time())
    return True, f"Welcome home, {name}!"


def marry(uid, name):
    """Returns (ok, message)."""
    if not enabled():
        return False, "Family and pets are turned off in this company."
    name = _name(name)
    if not name:
        return False, "Who are you marrying? Type a name."
    with bank.lock:
        if any(r["kind"] == "partner" for r in at_home(uid)):
            return False, "You're already married."
        cost = _price(WEDDING)
        why = _pay(uid, cost, f"Wedding: {name}")
        if why:
            return False, why
        db.insert("family_members", user_id=uid, kind="partner", name=name, price=cost, joined_at=time.time())
        db.audit(uid, "family", f"married, {cost:.2f}")
    return True, f"Congratulations! You and {name} are married."


def baby_cost(uid):
    """(what the member pays, what their medical insurance covers in percent)"""
    from . import household, medcard
    pct = medcard.COVERED.get(household.picks(uid)["medical"], 0)
    return round(_price(BABY) * (100 - pct) / 100, 2), pct


def have_baby(uid, name):
    """Returns (ok, message)."""
    if not enabled():
        return False, "Family and pets are turned off in this company."
    name = _name(name)
    if not name:
        return False, "Pick a name for the baby."
    with bank.lock:
        rows, now = at_home(uid), time.time()
        kids = [r for r in rows if r["kind"] == "kid"]
        if not any(r["kind"] == "partner" for r in rows):
            return False, "Get married first."
        if any(age(r, now) < 0 for r in kids):
            return False, "There's already a baby on the way."
        if len(kids) >= MOST_KIDS:
            return False, f"You already have {MOST_KIDS} kids at home."
        cost, _ = baby_cost(uid)
        why = _pay(uid, cost, f"Hospital for the baby: {name}")
        if why:
            return False, why
        born = now + BABY_WEEKS * WEEK
        db.insert("family_members", user_id=uid, kind="kid", name=name, price=cost, joined_at=born)
    return True, f"A baby is on the way! {name} is due {time.strftime('%A, %b %d', time.localtime(born))}."


def leave(uid, mid):
    """Rehome a pet, or divorce. Kids stay. Returns (ok, message)."""
    with bank.lock:
        r = db.one("SELECT * FROM family_members WHERE id=? AND user_id=? AND status='home' AND kind!='kid'", (mid, uid))
        if not r:
            return False, "They don't live with you."
        if r["kind"] == "partner":
            why = _pay(uid, _price(DIVORCE), f"Divorce: {r['name']}")
            if why:
                return False, why
            db.audit(uid, "family", "divorced")
        db.update("family_members", mid, status="left", left_at=time.time())
    return True, f"You and {r['name']} are divorced." if r["kind"] == "partner" else f"{r['name']} has a new home."


def process(now=None):
    """Births, birthdays and grown-up kids moving out. After the program was closed a while, only the latest birthday."""
    from . import household
    now = now or time.time()
    with bank.lock:
        for r in db.q("SELECT f.* FROM family_members f JOIN users u ON u.id=f.user_id WHERE f.kind='kid' AND f.status='home' AND f.joined_at<=? "
                      "AND u.status!='removed'", (now,)):
            a, uid = age(r, now), r["user_id"]
            if a <= r["told_age"]:
                continue
            if a >= GROWN:
                db.update("family_members", r["id"], status="left", left_at=now, told_age=a)
                text = f"{r['name']} is {GROWN} and has moved out. They grow up so fast!"
            else:
                db.update("family_members", r["id"], told_age=a)
                text = f"{r['name']} is born! Congratulations." if a == 0 else f"Happy birthday! {r['name']} is {a} today."
                if a and household.enabled():
                    cost = _price(PARTY)
                    economy.post("family", -cost, f"Birthday party: {r['name']} is {a}", account="driver", user_id=uid)
                    text += f" The party cost {_cur(cost)}."
            db.notify(uid, text, "/family", "success")


# ------------------------------------------------------------------------------------------------ page
def info(uid, now=None):
    from . import household
    now = now or time.time()
    s, rows = household.scale(), []
    for r in at_home(uid):
        a = age(r, now) if r["kind"] == "kid" else None
        rows.append(dict(r, age=a, week=round(week_cost(r, now) * s, 2), pet=r["kind"] in PETS,
                         icon=PETS[r["kind"]]["icon"] if r["kind"] in PETS else "💍" if r["kind"] == "partner" else "🍼" if a < 5 else "🧒" if a < 13 else "🧑",
                         birthday=r["joined_at"] + (a + 1) * YEAR_WEEKS * WEEK if r["kind"] == "kid" and a >= 0 else None))
    return {"rows": rows, "week": round(sum(r["week"] for r in rows), 2), "xp": xp_pct(uid), "home": home_pct(uid),
            "married": any(r["kind"] == "partner" for r in rows), "kids": sum(r["kind"] == "kid" for r in rows),
            "expecting": any(r["age"] == -1 for r in rows), "pets": sum(r["pet"] for r in rows)}


@bp.route("/family")
@login_required
def page():
    from . import bank_views, household, savings
    bank.process()
    who = me = user()
    pick = request.args.get("driver", "")
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not bank_views.may_see(who):
            abort(403)
    uid = who["id"]
    baby, covered = baby_cost(uid)
    s = household.scale()
    return render_template("family.html", who=who, mine=uid == me["id"], on=enabled(), f=info(uid), bills=household.enabled(),
                           pets=[dict(p, key=k, price=_price(p["price"]), week=round(p["week"] * s, 2)) for k, p in PETS.items()],
                           xp={"dog": DOG_XP, "cat": CAT_XP}, most_pets=MOST_PETS, most_kids=MOST_KIDS, wedding=_price(WEDDING), divorce=_price(DIVORCE),
                           baby=baby, covered=covered, partner_week=round(PARTNER_WEEK * s, 2), party=_price(PARTY), home_partner=HOME_PARTNER,
                           home_kid=HOME_KID, baby_weeks=BABY_WEEKS, year_weeks=YEAR_WEEKS, grown=GROWN, balance=bank.balance(uid),
                           saved=savings.balance(uid), bonus=household.home_bonus(), room=household.saved_pick(uid, "home") == "room" and not household.owns_home(uid))


def _done(result):
    flash(result[1], "success" if result[0] else "error")
    return redirect(url_for("family.page"))


@bp.route("/family/<any(adopt, marry, baby):what>", methods=["POST"])
@login_required
def join_view(what):
    uid, name = user()["id"], request.form.get("name", "")
    return _done(adopt(uid, request.form.get("kind", ""), name) if what == "adopt" else marry(uid, name) if what == "marry" else have_baby(uid, name))


@bp.route("/family/<int:mid>/leave", methods=["POST"])
@login_required
def leave_view(mid):
    return _done(leave(user()["id"], mid))
