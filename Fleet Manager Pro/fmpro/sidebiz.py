"""Side businesses: a member's own food truck, laundromat, car wash or storage units, bought and run from My Bank.
Nothing to do with the trucking company. Off until the Owner turns it on (Settings, Economy).

* Every Friday, after payday, each one pays its sales less its running costs. Sales go up and down by the kind's spread,
  and now and then a week is slow. The numbers are set so one earns its price back in about a year on average.
* Now and then something breaks: it sells half as much until the owner pays for the repair. Only one thing at a time,
  and not for Fridays made up after the program was closed, so nobody loses weeks they couldn't see.
* Two upgrades each, at UPGRADE_SHARE of its price, raise sales for good.
* It sells for RESALE of its price and UPGRADE_RESALE of what the upgrades cost, less a repair that isn't done.
* A member owns up to MOST at once. Prices follow "Household costs x" and are written on the business when it's bought,
  so changing that setting later never makes a profit.

Turning it off stops new purchases; what they own carries on. The money is on the ledger as "side business" (paid) and
"side income" (earned, and sales); a driver's linked save game keeps both (savemoney.DRIVER_KEPT).
"""
import json
import logging
import random
import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("sidebiz", __name__)
DAY = 86400

# price, usual sales a week, running costs a week, sales up or down by, chance of a slow week, chance something breaks,
# extra sales for each upgrade
KINDS = {
    "food": {"name": "Food truck", "icon": "🌮", "about": "Cheap to start. Sales swing a lot.", "price": 25_000, "sales": 1_500,
             "costs": 780, "spread": .35, "slow": .18, "breaks": .08, "boost": .08,
             "upgrades": ("Bigger grill", "Second serving window"), "faults": ("The fryer quit", "The generator died", "The fridge stopped cooling")},
    "laundry": {"name": "Laundromat", "icon": "🧺", "about": "Steady, with a machine to fix now and then.", "price": 60_000, "sales": 2_600,
                "costs": 1_180, "spread": .15, "slow": .12, "breaks": .07, "boost": .11,
                "upgrades": ("High-speed dryers", "Card payments"), "faults": ("Two washers broke down", "The water heater failed", "A dryer caught fire")},
    "wash": {"name": "Car wash", "icon": "🚿", "about": "Good money in dry weeks, slow in the rain.", "price": 90_000, "sales": 4_100,
             "costs": 1_750, "spread": .30, "slow": .20, "breaks": .07, "boost": .11,
             "upgrades": ("Soft-touch brushes", "Vacuum station"), "faults": ("The conveyor jammed", "A water pump burst", "The brushes wore out")},
    "storage": {"name": "Storage units", "icon": "📦", "about": "Costs the most. Pays about the same every week.", "price": 150_000, "sales": 4_300,
                "costs": 1_250, "spread": .06, "slow": .05, "breaks": .03, "boost": .16,
                "upgrades": ("Climate control", "Security gates"), "faults": ("The roof leaks", "The gate motor burned out", "A pipe burst")},
}
MOST = 2
SLOW = 0.55                              # a slow week's sales
BROKEN = 0.5                             # and those while something is broken
FAULT = (0.02, 0.06)                     # a repair, of the price
UPGRADE_SHARE, RESALE, UPGRADE_RESALE = 0.2, 0.85, 0.6
KEEP_WEEKS = 12                          # weeks shown on the page

SCHEMA = """
CREATE TABLE IF NOT EXISTS side_businesses (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL,
    price REAL NOT NULL, sales REAL NOT NULL, costs REAL NOT NULL, level INTEGER NOT NULL DEFAULT 0,
    upgrades_paid REAL NOT NULL DEFAULT 0, repairs_paid REAL NOT NULL DEFAULT 0, earned REAL NOT NULL DEFAULT 0,
    weeks TEXT NOT NULL DEFAULT '[]', fault TEXT NOT NULL DEFAULT '', fault_cost REAL NOT NULL DEFAULT 0,
    seed TEXT NOT NULL, next_due REAL NOT NULL, status TEXT NOT NULL DEFAULT 'owned', created_at REAL NOT NULL,
    sold_at REAL, sold_for REAL);
CREATE INDEX IF NOT EXISTS ix_side_businesses ON side_businesses(user_id, status);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("side_business_on", "0") == "1"


def _cur(v):
    return f"{'-' if v < 0 else ''}{db.setting('currency', '$')}{abs(v):,.2f}"


def _scale():
    from . import household
    return max(0.05, household.scale())


def usual(kind, sales, costs, level=0):
    """What a week makes on average, before repairs."""
    k = KINDS[kind]
    return round(sales * (1 + k["boost"] * level) * (1 - k["slow"] * (1 - SLOW)) - costs, 2)


def offers():
    s = _scale()
    return [{"kind": key, "name": k["name"], "icon": k["icon"], "about": k["about"], "price": round(k["price"] * s, 2),
             "week": round(usual(key, k["sales"] * s, k["costs"] * s), -1 if s >= 0.5 else 2)} for key, k in KINDS.items()]


def owned(uid):
    return db.q("SELECT * FROM side_businesses WHERE user_id=? AND status='owned' ORDER BY id", (uid,))


def upgrade_cost(row):
    return round(row["price"] * UPGRADE_SHARE, 2)


def value(row):
    """What it sells for today."""
    return round(max(0.0, row["price"] * RESALE + row["upgrades_paid"] * UPGRADE_RESALE - row["fault_cost"]), 2)


def week(row, due):
    """(sales, slow?) for the week ending on the Friday due: settled by the business's own seed, so it's never drawn twice."""
    k = KINDS[row["kind"]]
    rnd = random.Random(f"{row['seed']}:{time.strftime('%Y-%m-%d', time.localtime(due))}")
    slow = rnd.random() < k["slow"]
    sales = row["sales"] * (1 + k["boost"] * row["level"]) * rnd.uniform(1 - k["spread"], 1 + k["spread"])
    return round(sales * (SLOW if slow else 1) * (BROKEN if row["fault"] else 1), 2), slow


def _dress(r):
    from . import nightschool
    k = KINDS[r["kind"]]
    weeks = json.loads(r["weeks"] or "[]")
    top = max([abs(w["net"]) for w in weeks] or [1]) or 1
    return dict(r, name=k["name"], icon=k["icon"], value=value(r), week=round(usual(r["kind"], r["sales"], r["costs"], r["level"]) * nightschool.business_factor(r["user_id"]), 2),
                put_in=round(r["price"] + r["upgrades_paid"] + r["repairs_paid"], 2), upgrades=k["upgrades"][:r["level"]],
                next_upgrade=k["upgrades"][r["level"]] if r["level"] < len(k["upgrades"]) else None, upgrade_cost=upgrade_cost(r),
                boost=round(k["boost"] * 100), history=[dict(w, pct=round(abs(w["net"]) / top * 100)) for w in weeks],
                paid_back=round(min(100.0, max(0.0, (r["earned"] - r["repairs_paid"]) / (r["price"] + r["upgrades_paid"]) * 100))))


def info(uid):
    rows = [_dress(r) for r in owned(uid)]
    return {"rows": rows, "room": max(0, MOST - len(rows)), "week": round(sum(r["week"] for r in rows), 2),
            "earned": round(sum(r["earned"] for r in rows), 2), "worth": round(sum(r["value"] for r in rows), 2),
            "broken": [r["name"] for r in rows if r["fault"]]}


def buy(uid, kind):
    """Returns (ok, message)."""
    from .house import _take
    if not enabled():
        return False, "Side businesses are turned off in this company."
    if kind not in KINDS:
        return False, "Pick one of the businesses for sale."
    with bank.lock:
        k, s, now = KINDS[kind], _scale(), time.time()
        price = round(k["price"] * s, 2)
        if len(owned(uid)) >= MOST:
            return False, f"You already run {MOST} businesses. Sell one first."
        short = _take(uid, price, "side business")
        if short:
            return False, f"Not enough money: it costs {_cur(price)} and your bank account and savings are {_cur(short)} short."
        due = bank.next_payday(now + 3 * DAY)              # not for a day or two before Friday
        bid = db.insert("side_businesses", user_id=uid, kind=kind, price=price, sales=round(k["sales"] * s, 2),
                        costs=round(k["costs"] * s, 2), seed=secrets.token_hex(8), next_due=due, created_at=now)
        economy.post("side business", -price, f"{k['name']} #{bid} bought", account="driver", user_id=uid)
        db.audit(uid, "side business", f"#{bid} bought: {k['name']}, {price:.2f}")
    log.info("member #%s bought a side business: %s", uid, kind)
    return True, f"The {k['name'].lower()} is yours for {_cur(price)}. Its first money comes in on {time.strftime('%A, %b %d', time.localtime(due))}."


def _mine(uid, bid):
    return db.one("SELECT * FROM side_businesses WHERE id=? AND user_id=? AND status='owned'", (bid, uid))


def upgrade(uid, bid):
    """Returns (ok, message)."""
    from .house import _take
    with bank.lock:
        r = _mine(uid, bid)
        if not r:
            return False, "That business isn't yours."
        k = KINDS[r["kind"]]
        if r["level"] >= len(k["upgrades"]):
            return False, "It has every upgrade already."
        what, cost = k["upgrades"][r["level"]], upgrade_cost(r)
        short = _take(uid, cost, "side business")
        if short:
            return False, f"Not enough money: it costs {_cur(cost)} and your bank account and savings are {_cur(short)} short."
        economy.post("side business", -cost, f"{k['name']} #{bid}: {what.lower()}", account="driver", user_id=uid)
        db.update("side_businesses", bid, level=r["level"] + 1, upgrades_paid=round(r["upgrades_paid"] + cost, 2))
        db.audit(uid, "side business", f"#{bid} {what}: {cost:.2f}")
    return True, f"{what} added for {_cur(cost)}: about {round(k['boost'] * 100)}% more sales from now on."


def repair(uid, bid):
    """Returns (ok, message)."""
    from .house import _take
    with bank.lock:
        r = _mine(uid, bid)
        if not r:
            return False, "That business isn't yours."
        if not r["fault"]:
            return False, "Nothing is broken."
        cost, name = r["fault_cost"], KINDS[r["kind"]]["name"]
        short = _take(uid, cost, "side business")
        if short:
            return False, f"Not enough money: the repair costs {_cur(cost)} and your bank account and savings are {_cur(short)} short."
        economy.post("side business", -cost, f"{name} #{bid} repair: {r['fault'].lower()}", account="driver", user_id=uid)
        db.update("side_businesses", bid, fault="", fault_cost=0, repairs_paid=round(r["repairs_paid"] + cost, 2))
    return True, f"Fixed for {_cur(cost)}. The {name.lower()} is back to full sales."


def sell(uid, bid):
    """Returns (ok, message)."""
    with bank.lock:
        r = _mine(uid, bid)
        if not r:
            return False, "That business isn't yours."
        v, name = value(r), KINDS[r["kind"]]["name"]
        gain = round(v + r["earned"] - r["price"] - r["upgrades_paid"] - r["repairs_paid"], 2)
        economy.post("side income", v, f"{name} #{bid} sold", account="driver", user_id=uid)
        db.update("side_businesses", bid, status="sold", fault="", fault_cost=0, sold_at=time.time(), sold_for=v)
        db.audit(uid, "side business", f"#{bid} sold: {v:.2f}")
    return True, f"Sold the {name.lower()} for {_cur(v)}. " + (f"In all you made {_cur(gain)} on it." if gain > 0 else
                                                              f"In all you lost {_cur(-gain)} on it." if gain < 0 else "You broke even.")


def process(now=None):
    """Friday's money, after payday. Fridays missed while the program was closed are made up."""
    from . import nightschool
    now = now or time.time()
    with bank.lock:
        for r in db.q("SELECT b.* FROM side_businesses b JOIN users u ON u.id=b.user_id WHERE b.status='owned' AND b.next_due<=? "
                      "AND u.status!='removed' ORDER BY b.id", (now,)):
            k, due, weeks, total = KINDS[r["kind"]], r["next_due"], json.loads(r["weeks"] or "[]"), 0.0
            while due <= now:
                sales, slow = week(r, due)
                net = round(sales - r["costs"], 2)
                more = round(net * (nightschool.business_factor(r["user_id"], due) - 1), 2) if net > 0 else 0.0
                net = round(net + more, 2)
                economy.post("side income" if net > 0 else "side business", net,
                             f"{k['name']} #{r['id']}: sales {_cur(sales)}, costs {_cur(r['costs'])}{f', business course +{_cur(more)}' if more else ''} (week of {time.strftime('%b %d', time.localtime(due))})",
                             account="driver", user_id=r["user_id"])
                weeks.append({"t": due, "sales": sales, "net": net, "slow": slow, "broken": bool(r["fault"])})
                total, last, due = round(total + net, 2), due, bank.next_payday(due)
            new = {}
            rnd = random.Random(f"{r['seed']}:fault:{time.strftime('%Y-%m-%d', time.localtime(last))}")
            if not r["fault"] and rnd.random() < k["breaks"]:
                new = {"fault": rnd.choice(k["faults"]), "fault_cost": round(r["price"] * rnd.uniform(*FAULT), 2)}
                db.notify(r["user_id"], f"{new['fault']} at your {k['name'].lower()}. It sells half as much until you fix it: {_cur(new['fault_cost'])}.",
                          "/side-business", "warning")
            db.update("side_businesses", r["id"], next_due=due, weeks=json.dumps(weeks[-KEEP_WEEKS:]), earned=round(r["earned"] + total, 2), **new)


# ------------------------------------------------------------------------------------------------------ pages
@bp.route("/side-business")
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
    past = db.q("SELECT * FROM side_businesses WHERE user_id=? AND status='sold' ORDER BY sold_at DESC LIMIT 20", (uid,))
    return render_template("side_business.html", who=who, mine=uid == me["id"], on=enabled(), b=info(uid), offers=offers(), most=MOST,
                           balance=bank.balance(uid), saved=savings.balance(uid), resale=round(RESALE * 100),
                           past=[dict(p, name=KINDS[p["kind"]]["name"], put_in=round(p["price"] + p["upgrades_paid"] + p["repairs_paid"], 2))
                                 for p in past])


def _done(result):
    flash(result[1], "success" if result[0] else "error")
    return redirect(url_for("sidebiz.page"))


@bp.route("/side-business/buy", methods=["POST"])
@login_required
def buy_view():
    bank.process()
    return _done(buy(user()["id"], request.form.get("kind", "")))


@bp.route("/side-business/<int:bid>/<any(upgrade, repair, sell):what>", methods=["POST"])
@login_required
def act_view(bid, what):
    bank.process()                                          # Fridays that are due come first, at the old sales
    return _done({"upgrade": upgrade, "repair": repair, "sell": sell}[what](user()["id"], bid))
