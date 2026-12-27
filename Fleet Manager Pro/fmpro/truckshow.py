"""Truck shows: once a month a member enters the truck they drive, or a vehicle they restored in My Garage, and
competes for prize money and trophies. Off until the Owner turns it on (Settings, Economy).

* A show is on the first Saturday of every month at noon. Everyone in the company who enters is judged together with
  RIVALS made-up entrants, who are the same for all of them (_rivals).
* Points: up to CONDITION for how little wear it has when it's judged, DETAIL for having it detailed for this show,
  CHROME_EACH for each chrome step it has, and up to LUCK for what the judges like that day. The best three win PRIZES.
* Chrome stays on the vehicle (trucks.chrome, hobby_vehicles.chrome), whoever drives it and until it's sold.
* Withdrawing before the show gives the entry fee back, and so does losing the vehicle before it's judged.

Prices and prizes follow "Household costs x" and can go on a credit card. Turning it off stops new entries; one
already in is still judged. On the ledger it's "truck show" and "show prize", which a driver's linked save game keeps
(savemoney.DRIVER_KEPT).
"""
import datetime as dt
import json
import logging
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("truckshow", __name__)

ENTRY, DETAILING, PRIZES = 250, 150, (2_000, 1_000, 500)
CHROME = (("Polished wheels", 500), ("Chrome trim", 1_000), ("Custom paint", 2_000))
CONDITION, DETAIL, CHROME_EACH, LUCK = 40, 12, 6, 30        # 100 points in all
WORN_OUT = 50                            # this much wear, summed over its parts, and the condition is worth nothing
RIVALS, RIVAL_MEAN, RIVAL_SPREAD = 9, 68, 10
MEDALS = ("🥇", "🥈", "🥉")
CITIES = {"ats": ("Las Vegas", "Dallas", "Denver", "Phoenix", "Salt Lake City", "Portland", "Albuquerque", "Reno", "Boise", "Tulsa", "Omaha", "Houston"),
          "ets2": ("Berlin", "Paris", "Milano", "Rotterdam", "Wien", "Lyon", "Hamburg", "Praha", "Bruxelles", "Manchester", "Zürich", "Göteborg")}
WHO = ("Big Earl", "Dusty Rhodes", "Lena Cross", "Hank Miller", "Rosa Vega", "Smokey Joe", "Ingrid Falk", "Tex Barlow", "Mabel Stone", "Otto Brandt",
       "Wild Bill Harper", "Nadia Petrov", "Red Sawyer", "Carla Boone", "Mack Dalton", "Greta Lind")

SCHEMA = """
CREATE TABLE IF NOT EXISTS show_entries (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), truck_id INTEGER REFERENCES trucks(id),
    hobby_id INTEGER REFERENCES hobby_vehicles(id), label TEXT NOT NULL, show_at REAL NOT NULL, city TEXT NOT NULL,
    fee REAL NOT NULL, detail REAL, status TEXT NOT NULL DEFAULT 'entered', score REAL, place INTEGER, entrants INTEGER,
    prize REAL NOT NULL DEFAULT 0, results TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, closed_at REAL);
CREATE INDEX IF NOT EXISTS ix_show_entries ON show_entries(user_id, status);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table in ("trucks", "hobby_vehicles"):
        if "chrome" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:  # nosec B608  # fixed names
            c.execute(f"ALTER TABLE {table} ADD COLUMN chrome INTEGER NOT NULL DEFAULT 0")  # nosec B608  # fixed names
    c.commit()


def enabled():
    return db.setting("truck_show_on", "0") == "1"


def _cur(v):
    return f"{db.setting('currency', '$')}{v:,.2f}"


def _price(v):
    from . import household
    return round(v * max(0.05, household.scale()), 2)


def _shine(uid, v):
    """The price of detailing or chrome for this member: less once they've passed the course."""
    from . import nightschool
    return round(_price(v) * nightschool.less(uid, "detailing", nightschool.SHINE_OFF), 2)


# ------------------------------------------------------------------------------------------------ the show and its entrants
def next_show(now=None):
    """{"at", "city"} of the next show: the first Saturday of the month, noon."""
    t = dt.datetime.fromtimestamp(now or time.time())
    y, m = t.year, t.month
    while True:
        first = dt.datetime(y, m, 1, 12)
        at = first + dt.timedelta(days=(5 - first.weekday()) % 7)
        if at > t:
            cities = CITIES["ets2" if db.setting("default_game", "ats") == "ets2" else "ats"]
            return {"at": at.timestamp(), "city": cities[(y * 12 + m) * 5 % len(cities)]}
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def _day(at):
    return time.strftime("%Y-%m-%d", time.localtime(at))


def _rivals(at):
    rnd = random.Random(f"show:{_day(at)}")
    return [{"who": w, "score": round(min(97.0, max(30.0, rnd.gauss(RIVAL_MEAN, RIVAL_SPREAD))), 1)} for w in rnd.sample(WHO, RIVALS)]


def vehicles(uid):
    """What this member can enter: [{"key", "kind", "id", "label", "chrome", "condition"}]"""
    from . import mygarage
    out = [dict(kind="truck", id=t["id"], label=f"{t['brand']} {t['model']} ({t['plate']})", chrome=t["chrome"], condition=_condition(t))
           for t in db.q("SELECT * FROM trucks WHERE assigned_user_id=? AND status='active' AND COALESCE(quick_job,0)=0 ORDER BY id", (uid,))]
    out += [dict(kind="hobby", id=h["id"], label=h["name"], chrome=h["chrome"], condition=float(CONDITION)) for h in mygarage.finished(uid)]
    for v in out:
        v["key"] = f"{v['kind']}-{v['id']}"
        v["next"] = {"name": CHROME[v["chrome"]][0], "cost": _shine(uid, CHROME[v["chrome"]][1])} if v["chrome"] < len(CHROME) else None
        v["has"] = [n for n, _ in CHROME[:v["chrome"]]]
    return out


def _condition(truck):
    from . import shop
    return round(CONDITION * max(0.0, 1 - shop.wear_left(truck) / WORN_OUT), 1)


def _of(uid, key):
    return next((v for v in vehicles(uid) if v["key"] == key), None)


def _entry_vehicle(e):
    return _of(e["user_id"], f"truck-{e['truck_id']}" if e["truck_id"] else f"hobby-{e['hobby_id']}")


def points(v, detailed):
    """The points it's sure of today, before the judges' taste."""
    return round(v["condition"] + (DETAIL if detailed else 0) + CHROME_EACH * v["chrome"], 1)


def current(uid):
    return db.one("SELECT * FROM show_entries WHERE user_id=? AND status='entered' ORDER BY show_at LIMIT 1", (uid,))


# ------------------------------------------------------------------------------------------------ getting ready
def _pay(uid, amount, text, ref=""):
    """Take it from the card, bank account or savings. Returns why it can't, or None. Call with bank.lock held."""
    from .house import _take
    short = _take(uid, amount, "truck show", "show", text, ref)
    if short:
        return f"Not enough money: it costs {_cur(amount)} and your bank account and savings are {_cur(short)} short."
    if amount:
        economy.post("truck show", -amount, text, account="driver", user_id=uid)
    return None


def _give_back(e, why):
    from . import creditcard
    economy.post("truck show", e["fee"], f"Truck show #{e['id']}: entry fee back, {why}", account="driver", user_id=e["user_id"])
    creditcard.refund(e["user_id"], f"show:{e['id']}", e["fee"])
    db.update("show_entries", e["id"], status="withdrawn", closed_at=time.time())


def enter(uid, key):
    """Returns (ok, message)."""
    if not enabled():
        return False, "Truck shows are turned off in this company."
    with bank.lock:
        if current(uid):
            return False, "You're already in the next show."
        v = _of(uid, key)
        if not v:
            return False, "Pick a truck you drive, or a vehicle you've finished restoring."
        s, fee, now = next_show(), _price(ENTRY), time.time()
        eid = db.insert("show_entries", user_id=uid, truck_id=v["id"] if v["kind"] == "truck" else None, hobby_id=v["id"] if v["kind"] == "hobby" else None,
                        label=v["label"], show_at=s["at"], city=s["city"], fee=fee, created_at=now)
        why = _pay(uid, fee, f"Truck show in {s['city']}: {v['label']}", f"show:{eid}")
        if why:
            db.ex("DELETE FROM show_entries WHERE id=?", (eid,))
            return False, why
    return True, f"The {v['label']} is in the {s['city']} show on {time.strftime('%A, %b %d', time.localtime(s['at']))}."


def detail(uid):
    with bank.lock:
        e = current(uid)
        if not e:
            return False, "Enter a show first."
        if e["detail"] is not None:
            return False, "It's already booked for detailing."
        cost = _shine(uid, DETAILING)
        why = _pay(uid, cost, f"Detailing for the {e['city']} show: {e['label']}")
        if why:
            return False, why
        db.update("show_entries", e["id"], detail=cost)
    return True, f"Detailing booked for {_cur(cost)}: {DETAIL} more points."


def chrome(uid, key):
    if not enabled():
        return False, "Truck shows are turned off in this company."
    with bank.lock:
        v = _of(uid, key)
        if not v:
            return False, "That isn't your vehicle."
        if not v["next"]:
            return False, "It has everything already."
        why = _pay(uid, v["next"]["cost"], f"{v['next']['name']}: {v['label']}")
        if why:
            return False, why
        db.update("trucks" if v["kind"] == "truck" else "hobby_vehicles", v["id"], chrome=v["chrome"] + 1)
        db.audit(uid, "truck show", f"{v['key']} {v['next']['name']}: {v['next']['cost']:.2f}")
    return True, f"{v['next']['name']} added to the {v['label']} for {_cur(v['next']['cost'])}: {CHROME_EACH} more points at every show."


def withdraw(uid):
    with bank.lock:
        e = current(uid)
        if not e or e["show_at"] <= time.time():
            return False, "You're not in a show."
        _give_back(e, "withdrawn")
    return True, f"You're out of the show. Your {_cur(e['fee'])} entry fee is back where you paid it from."


# ------------------------------------------------------------------------------------------------ judging
def process(now=None):
    """Judge the shows whose day has come, everyone in the company who entered the same one together."""
    now = now or time.time()
    with bank.lock:
        due = db.q("SELECT e.*, u.display_name FROM show_entries e JOIN users u ON u.id=e.user_id WHERE e.status='entered' AND e.show_at<=? "
                   "ORDER BY e.show_at, e.id", (now,))
        for at in sorted({e["show_at"] for e in due}):
            field = _rivals(at)
            for e in [e for e in due if e["show_at"] == at]:
                v = _entry_vehicle(e)
                if not v:
                    _give_back(e, "the vehicle is gone")
                    db.notify(e["user_id"], f"The {e['label']} couldn't be at the {e['city']} show: it isn't yours any more. Your entry fee is back.", "/truck-show", "warning")
                    continue
                luck = random.Random(f"show:{_day(at)}:{e['id']}:{e['created_at']}").uniform(0, LUCK)
                field.append({"who": e["display_name"], "score": round(points(v, e["detail"] is not None) + luck, 1), "entry": e, "what": e["label"]})
            field.sort(key=lambda f: -f["score"])
            table = [{"who": f["who"], "score": f["score"], "what": f.get("what", ""), "id": f["entry"]["id"] if "entry" in f else None} for f in field]
            for i, f in enumerate(field, 1):
                e = f.get("entry")
                if not e:
                    continue
                prize = _price(PRIZES[i - 1]) if i <= len(PRIZES) else 0.0
                db.update("show_entries", e["id"], status="judged", score=f["score"], place=i, entrants=len(field), prize=prize,
                          results=json.dumps(table), closed_at=now)
                if prize:
                    economy.post("show prize", prize, f"Truck show in {e['city']}: {_nth(i)} place, {e['label']}", account="driver", user_id=e["user_id"])
                db.notify(e["user_id"], f"{MEDALS[i - 1] + ' ' if prize else ''}Your {e['label']} came {_nth(i)} of {len(field)} at the {e['city']} truck show."
                          + (f" You won {_cur(prize)}!" if prize else ""), "/truck-show", "success" if prize else "info")


def _nth(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ------------------------------------------------------------------------------------------------ page
def info(uid):
    e = current(uid)
    if e:
        v = _entry_vehicle(e)
        e = dict(e, vehicle=v, points=points(v, e["detail"] is not None) if v else 0)
    past = [dict(p, nth=_nth(p["place"]), medal=MEDALS[p["place"] - 1] if p["place"] <= len(MEDALS) else "", table=json.loads(p["results"] or "[]"))
            for p in db.q("SELECT * FROM show_entries WHERE user_id=? AND status='judged' ORDER BY show_at DESC, id DESC LIMIT 24", (uid,))]
    return {"now": e, "past": past, "trophies": [p for p in past if p["medal"]], "won": round(sum(p["prize"] for p in past), 2)}


@bp.route("/truck-show")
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
    return render_template("truck_show.html", who=who, mine=uid == me["id"], on=enabled(), s=info(uid), show=next_show(), cars=vehicles(uid),
                           fee=_price(ENTRY), detailing=_shine(uid, DETAILING), prizes=[_price(p) for p in PRIZES], P={"condition": CONDITION, "detail": DETAIL,
                           "chrome": CHROME_EACH, "luck": LUCK, "steps": len(CHROME)}, medals=MEDALS, rivals=RIVALS, balance=bank.balance(uid), saved=savings.balance(uid))


@bp.route("/truck-show/<any(enter, detail, chrome, withdraw):what>", methods=["POST"])
@login_required
def act_view(what):
    bank.process()                                       # a show whose time has come is judged first
    uid, key = user()["id"], request.form.get("vehicle", "")
    ok, text = enter(uid, key) if what == "enter" else chrome(uid, key) if what == "chrome" else detail(uid) if what == "detail" else withdraw(uid)
    flash(text, "success" if ok else "error")
    return redirect(url_for("truckshow.page"))
