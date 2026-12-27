"""My Garage: a member's own hobby vehicles, bought, restored and sold from My Bank. Nothing to do with the company's
trucks, garages or repair shop. Off until the Owner turns it on (Settings, Economy).

* The ads change every Friday and are the same for everyone; a vehicle that's bought is gone. Prices follow "Household
  costs x" and are written on the vehicle when it's bought, so changing that setting later never makes a profit.
* Restoring takes four stages of STAGE_DAYS real days, each paid when it starts, one vehicle at a time. About one stage in five
  turns out to have a problem and costs PROBLEM times as much; that shows once the stage is next, before it's paid.
* A finished vehicle is worth its usual price give or take SPREAD. How it turned out is only known when it's finished.
  The numbers are set so restoring pays a little on average, far less than driving, and often loses.
* Room: a home of their own that they live in has SPOTS; without one, one rented storage spot. What no longer fits (the
  home was sold or rented out) stays in storage for a weekly fee. Insurance and storage come out on Fridays.

Turning it off stops new purchases; what they own carries on. The money is on the ledger as "hobby" (paid) and "hobby
sale"; a driver's linked save game keeps both (savemoney.DRIVER_KEPT).
"""
import logging
import random
import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("mygarage", __name__)
DAY, WEEK = 86400, 7 * 86400

# key: kind, usual price to buy, parts for all four stages, usual worth when finished, insurance a week, what the ads say
KINDS = {
    "bike": ("Motorcycle", 2_500, 2_000, 5_000, 5, ("1978 cruiser motorcycle", "1969 cafe racer", "1984 touring motorcycle")),
    "pickup": ("Pickup", 4_500, 4_000, 9_400, 10, ("1972 farm pickup", "1965 stepside pickup", "1986 square-body pickup")),
    "muscle": ("Muscle car", 14_000, 12_000, 28_200, 20, ("1969 fastback", "1970 big-block coupe", "1967 convertible")),
    "rig": ("Classic big rig", 22_000, 20_000, 45_500, 30, ("1979 cabover", "1974 long-nose conventional", "1985 sleeper tractor")),
}
ADS = ("bike", "bike", "pickup", "pickup", "muscle", "rig")     # this week's ads
STAGES = ("Engine", "Body", "Paint", "Interior")
STAGE_DAYS = 2
PROBLEM_CHANCE, PROBLEM = 0.2, 1.5
SPREAD = 0.25                           # a finished vehicle is worth this much more or less than usual
AD_SPREAD = 0.05                        # and an ad asks this much more or less
AS_FOUND = 0.8                          # what an untouched one sells for, of its usual price
WORTH = (0.0, 0.15, 0.35, 0.6, 1.0)     # how far each finished stage takes it from there to its usual worth
SPOTS = {"mobile": 1, "condo": 1, "family": 3, "ranch": 6}
STORAGE = 15                            # a week, for each vehicle in storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS hobby_vehicles (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, name TEXT NOT NULL,
    ad TEXT NOT NULL DEFAULT '', price REAL NOT NULL, usual REAL NOT NULL, parts REAL NOT NULL, worth REAL NOT NULL,
    insurance REAL NOT NULL, spent REAL NOT NULL DEFAULT 0, stage INTEGER NOT NULL DEFAULT 0, work_until REAL,
    seed TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'owned', created_at REAL NOT NULL, sold_at REAL, sold_for REAL);
CREATE INDEX IF NOT EXISTS ix_hobby_vehicles ON hobby_vehicles(user_id, status);
CREATE TABLE IF NOT EXISTS hobby_bills (user_id INTEGER PRIMARY KEY REFERENCES users(id), next_due REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()
    if db.setting("my_garage_days", "5") != str(STAGE_DAYS):          # a stage took 5 days before 2.2.52: one under way is shortened too
        db.ex("UPDATE hobby_vehicles SET work_until=work_until-? WHERE work_until IS NOT NULL",
              ((int(db.setting("my_garage_days", "5")) - STAGE_DAYS) * DAY,))
        db.set_setting("my_garage_days", str(STAGE_DAYS))


def enabled():
    return db.setting("my_garage_on", "0") == "1"


def _cur(v):
    return f"{'-' if v < 0 else ''}{db.setting('currency', '$')}{abs(v):,.2f}"


def _scale():
    from . import household
    return max(0.05, household.scale())


def ads(now=None):
    """This week's vehicles for sale: the same list for everyone until Friday's payday."""
    now = now or time.time()
    seed = db.setting("my_garage_seed", "")
    if not seed:
        seed = secrets.token_hex(8)
        db.set_setting("my_garage_seed", seed)
    until, s, out = bank.next_payday(now), _scale(), []
    week = time.strftime("%Y-%m-%d", time.localtime(until))
    taken = {r["ad"] for r in db.q("SELECT ad FROM hobby_vehicles WHERE ad LIKE ?", (week + ":%",))}
    rnd = random.Random(f"{seed}:{week}")
    names = {k: rnd.sample(v[5], len(v[5])) for k, v in KINDS.items()}
    for i, k in enumerate(ADS):
        ask = round(KINDS[k][1] * rnd.uniform(1 - AD_SPREAD, 1 + AD_SPREAD) * s, -1 if s >= 0.5 else 2)
        name = names[k].pop()
        ad = f"{week}:{i}"
        out.append({"ad": ad, "kind": k, "type": KINDS[k][0], "name": name, "price": ask, "usual": round(KINDS[k][1] * s, 2),
                    "parts": round(KINDS[k][2] * s, 2), "worth": round(KINDS[k][3] * s, 2), "insurance": round(KINDS[k][4] * s, 2),
                    "gone": ad in taken})
    return out


def problem(row, stage):
    """Does this stage (0 to 3) have a hidden problem? Settled when the vehicle was bought."""
    return random.Random(f"{row['seed']}:p{stage}").random() < PROBLEM_CHANCE


def stage_cost(row, stage):
    from . import nightschool
    return round(row["parts"] / len(STAGES) * (PROBLEM if problem(row, stage) else 1) * nightschool.repair_factor(row.get("user_id")), 2)


def value(row):
    """What it sells for today. Until it's finished nobody knows how well it turns out, so the usual worth counts."""
    start, n = row["usual"] * AS_FOUND, row["stage"]
    luck = random.Random(f"{row['seed']}:v").uniform(1 - SPREAD, 1 + SPREAD) if n >= len(STAGES) else 1
    return round(start + (row["worth"] * luck - start) * WORTH[n], 2)


def owned(uid):
    return db.q("SELECT * FROM hobby_vehicles WHERE user_id=? AND status='owned' ORDER BY id", (uid,))


def finished(uid):
    """Restored vehicles they still own, for the driver page."""
    return [r for r in owned(uid) if r["stage"] >= len(STAGES)]


def spots(uid):
    """Room at home; 0 without a home of their own that they live in."""
    from . import house
    h = house.lives_in(uid) and house.owned(uid)
    return SPOTS.get(h["kind"], 1) if h else 0


def weekly(uid):
    """Insurance and storage a week."""
    rows = owned(uid)
    return round(sum(r["insurance"] for r in rows) + max(0, len(rows) - spots(uid)) * STORAGE * _scale(), 2) if rows else 0.0


def _dress(r):
    n = r["stage"]
    v = dict(r, type=KINDS[r["kind"]][0] if r["kind"] in KINDS else r["kind"], done=n >= len(STAGES), value=value(r),
             put_in=round(r["price"] + r["spent"], 2), working=bool(r["work_until"]), now=STAGES[n] if n < len(STAGES) else "")
    part = min(1.0, max(0.0, 1 - (r["work_until"] - time.time()) / (STAGE_DAYS * DAY))) if v["working"] else 0
    v["bar"] = round((n + part) / len(STAGES) * 100)
    if not v["done"]:
        v["cost"], v["problem"] = stage_cost(r, n), problem(r, n)
    return v


def info(uid):
    rows, room = [_dress(r) for r in owned(uid)], spots(uid)
    return {"rows": rows, "spots": room, "room": max(0, (room or 1) - len(rows)), "stored": max(0, len(rows) - room), "weekly": weekly(uid),
            "busy": next((r["name"] for r in rows if r["working"]), None), "worth": round(sum(r["value"] for r in rows), 2)}


def buy(uid, ad):
    """Buy a vehicle from this week's ads. Returns (ok, message)."""
    from .house import _take
    if not enabled():
        return False, "My Garage is turned off in this company."
    with bank.lock:
        now = time.time()
        a = next((x for x in ads(now) if x["ad"] == ad), None)
        if not a:
            return False, "That ad is gone. Here are this week's."
        if a["gone"]:
            return False, "Someone already bought that one."
        have, room = len(owned(uid)), spots(uid)
        if have >= (room or 1):
            return False, ("Your garage is full. Sell one first, or move to a bigger home." if room else
                           "Your storage spot is taken. A home of your own has room for more.")
        short = _take(uid, a["price"], "hobby vehicle", "hobby", a["name"])
        if short:
            return False, f"Not enough money: it costs {_cur(a['price'])} and your bank account and savings are {_cur(short)} short."
        vid = db.insert("hobby_vehicles", user_id=uid, kind=a["kind"], name=a["name"], ad=ad, price=a["price"], usual=a["usual"],
                        parts=a["parts"], worth=a["worth"], insurance=a["insurance"], seed=secrets.token_hex(8), created_at=now)
        economy.post("hobby", -a["price"], f"My Garage #{vid}: {a['name']}", account="driver", user_id=uid)
        db.ex("INSERT OR IGNORE INTO hobby_bills(user_id, next_due) VALUES (?,?)", (uid, bank.next_payday(now + 3 * DAY)))
        db.audit(uid, "my garage", f"#{vid} bought: {a['name']}, {a['price']:.2f}")
    log.info("member #%s bought a hobby vehicle: %s", uid, a["kind"])
    return True, f"The {a['name']} is yours for {_cur(a['price'])}. Start with the engine when you're ready."


def _mine(uid, vid):
    return db.one("SELECT * FROM hobby_vehicles WHERE id=? AND user_id=? AND status='owned'", (vid, uid))


def work(uid, vid):
    """Pay for the next stage and start it. Returns (ok, message)."""
    from .house import _take
    with bank.lock:
        r, now = _mine(uid, vid), time.time()
        if not r:
            return False, "That vehicle isn't yours."
        if r["stage"] >= len(STAGES):
            return False, "It's already finished."
        busy = next((x for x in owned(uid) if x["work_until"]), None)
        if busy:
            return False, f"You're still working on the {busy['name']}. One vehicle at a time."
        cost, what = stage_cost(r, r["stage"]), STAGES[r["stage"]].lower()
        short = _take(uid, cost, "hobby vehicle", "hobby", f"{r['name']}, {what}")
        if short:
            return False, f"Not enough money: the {what} costs {_cur(cost)} and your bank account and savings are {_cur(short)} short."
        economy.post("hobby", -cost, f"My Garage #{vid}: {r['name']}, {what}", account="driver", user_id=uid)
        db.update("hobby_vehicles", vid, spent=round(r["spent"] + cost, 2), work_until=now + STAGE_DAYS * DAY)
        db.audit(uid, "my garage", f"#{vid} {what}: {cost:.2f}")
    return True, f"Work on the {what} has started: {_cur(cost)}. It's done in {STAGE_DAYS} real days."


def sell(uid, vid):
    """Returns (ok, message)."""
    with bank.lock:
        r = _mine(uid, vid)
        if not r:
            return False, "That vehicle isn't yours."
        if r["work_until"]:
            return False, "It's in pieces right now. You can sell it when this stage is done."
        v = value(r)
        gain = round(v - r["price"] - r["spent"], 2)
        economy.post("hobby sale", v, f"My Garage #{vid}: {r['name']} sold", account="driver", user_id=uid)
        db.update("hobby_vehicles", vid, status="sold", sold_at=time.time(), sold_for=v)
        db.audit(uid, "my garage", f"#{vid} sold: {v:.2f}")
    return True, f"Sold the {r['name']} for {_cur(v)}. " + (f"You made {_cur(gain)} on it." if gain > 0 else
                                                           f"You lost {_cur(-gain)} on it." if gain < 0 else "You broke even.")


def process(now=None):
    """Stages that are done, and Friday's insurance and storage. Fridays missed while the program was closed are made up."""
    now = now or time.time()
    with bank.lock:
        for r in db.q("SELECT h.* FROM hobby_vehicles h JOIN users u ON u.id=h.user_id WHERE h.status='owned' AND h.work_until<=? "
                      "AND u.status!='removed'", (now,)):
            n = r["stage"] + 1
            db.update("hobby_vehicles", r["id"], stage=n, work_until=None)
            r = dict(r, stage=n)
            if n >= len(STAGES):
                text = f"The {r['name']} is finished! It's worth {_cur(value(r))}, and you put {_cur(r['price'] + r['spent'])} into it."
            else:
                text = f"The {r['name']}: {STAGES[n - 1].lower()} done. Next: {STAGES[n].lower()}, {_cur(stage_cost(r, n))}" + (
                    ". It turned out to have a problem, so it costs more." if problem(r, n) else ".")
            db.notify(r["user_id"], text, "/my-garage", "success")
        for b in db.q("SELECT b.* FROM hobby_bills b JOIN users u ON u.id=b.user_id WHERE b.next_due<=? AND u.status!='removed'", (now,)):
            uid, due = b["user_id"], b["next_due"]
            cost = weekly(uid)
            if not cost and not owned(uid):
                db.ex("DELETE FROM hobby_bills WHERE user_id=?", (uid,))
                continue
            while due <= now:
                if cost:
                    economy.post("hobby", -cost, f"My Garage: insurance and storage (week of {time.strftime('%b %d', time.localtime(due))})",
                                 account="driver", user_id=uid)
                due = bank.next_payday(due)
            db.ex("UPDATE hobby_bills SET next_due=? WHERE user_id=?", (due, uid))


# ------------------------------------------------------------------------------------------------------ pages
@bp.route("/my-garage")
@login_required
def page():
    from . import bank_views, savings
    bank.process()
    who = me = user()
    pick = request.args.get("driver", "")
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not bank_views.may_see(who):
            abort(403)
    uid = who["id"]
    return render_template(
        "my_garage.html", who=who, mine=uid == me["id"], on=enabled(), g=info(uid), ads=ads() if enabled() else [], stages=STAGES,
        days=STAGE_DAYS, storage=round(STORAGE * _scale(), 2), until=bank.next_payday(), balance=bank.balance(uid), saved=savings.balance(uid),
        homes_on=db.setting("homes_on", "0") == "1",
        past=db.q("SELECT * FROM hobby_vehicles WHERE user_id=? AND status='sold' ORDER BY sold_at DESC LIMIT 20", (uid,)))


def _done(result):
    flash(result[1], "success" if result[0] else "error")
    return redirect(url_for("mygarage.page"))


@bp.route("/my-garage/buy", methods=["POST"])
@login_required
def buy_view():
    return _done(buy(user()["id"], request.form.get("ad", "")))


@bp.route("/my-garage/<int:vid>/work", methods=["POST"])
@login_required
def work_view(vid):
    return _done(work(user()["id"], vid))


@bp.route("/my-garage/<int:vid>/sell", methods=["POST"])
@login_required
def sell_view(vid):
    return _done(sell(user()["id"], vid))
