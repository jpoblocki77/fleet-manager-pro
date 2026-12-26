"""Night school: a member pays for a course from My Bank, studies for a few weeks, passes an exam and keeps a perk for
good. Off until the Owner turns it on (Settings, Economy).

* One course at a time. The weeks are real weeks and pass whether they play or not. The study notes are on the page.
* The exam is ASKED multiple-choice questions out of the course's own, and PASS of them have to be right. A failed exam
  can be taken again, with other questions, for RETAKE.
* Perks: diesel, DIESEL_OFF % off repairs of the truck they drive (economy.repair_price) and off work in My Garage;
  business, BUSINESS_MORE % more from each week a side business makes money; money, MONEY_APR points less interest on new
  loans, mortgages and truck leases (drivercredit.apr).
* Prices follow "Household costs x". They can go on a credit card. Dropping out pays nothing back.

Turning it off stops new courses; one under way can be finished, and perks stay. On the ledger it's "tuition", which a
driver's linked save game keeps (savemoney.DRIVER_KEPT).
"""
import logging
import random
import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("nightschool", __name__)
WEEK = 7 * 86400
ASKED, PASS, RETAKE = 5, 4, 200
DIESEL_OFF, BUSINESS_MORE, MONEY_APR = 5, 10, 1.0

# questions: (question, the right answer, two wrong ones, the study note it comes from)
COURSES = {
    "diesel": {"name": "Diesel mechanic", "icon": "🔧", "price": 2_500, "weeks": 6,
               "perk": f"{DIESEL_OFF}% off repairs of the truck you drive, and off work in My Garage", "questions": (
        ("What sets fire to the fuel in a diesel engine?", "The heat of squeezed air", ("A spark plug", "The alternator"),
         "A diesel has no spark plugs. It squeezes the air until it's hot enough to light the fuel."),
        ("What does a turbocharger do?", "Pushes more air into the engine", ("Cools the brakes", "Cleans the fuel"),
         "A turbocharger uses exhaust gas to push more air into the engine, which makes more power."),
        ("What does a clogged air filter cause?", "Less power and more fuel used", ("Better fuel economy", "Low tire pressure"),
         "A clogged air filter starves the engine: less power, more fuel used and darker smoke."),
        ("Engine oil looks milky. What's the likely cause?", "Coolant is getting into it", ("The oil is brand new", "The fuel tank is full"),
         "Milky engine oil usually means coolant is leaking into it. Stop driving and have it checked."),
        ("What does the diesel particulate filter catch?", "Soot from the exhaust", ("Water in the fuel", "Dust from the cab"),
         "The diesel particulate filter catches soot in the exhaust and burns it off now and then."),
        ("Where is diesel exhaust fluid used?", "In the exhaust, to cut pollution", ("In the fuel tank, for power", "In the radiator, for cooling"),
         "Diesel exhaust fluid is sprayed into the exhaust to cut pollution. It has its own tank and never goes in with the fuel."),
        ("A truck loses all its brake air. What do the spring brakes do?", "Come on by themselves", ("Stay off", "Switch to the battery"),
         "Air pressure holds the spring brakes off. When the air is gone, the springs put the brakes on."),
        ("A belt squeals when the engine starts. What should you check first?", "Whether it's loose or worn", ("The tire tread", "The headlights"),
         "A squealing belt is usually loose or worn. Fix it before it breaks and the engine overheats."),
    )},
    "business": {"name": "Running a business", "icon": "📊", "price": 3_000, "weeks": 6,
                 "perk": f"{BUSINESS_MORE}% more from your side businesses in weeks they make money", "questions": (
        ("What is profit?", "Sales less all the costs", ("All the money that comes in", "The money in the till"),
         "Profit is what's left of sales after every cost is paid."),
        ("Which of these is a fixed cost?", "Rent", ("Ingredients for each meal", "Card fees on each sale"),
         "Fixed costs, like rent, stay the same whether you sell a lot or nothing."),
        ("What does it mean to break even?", "Sales just cover the costs", ("Sales double", "All loans are paid off"),
         "You break even when sales just cover the costs: no profit and no loss."),
        ("You buy something for $60 and sell it for $100. What's the margin?", "40%", ("60%", "160%"),
         "Margin is the part of the selling price you keep. Buy for $75, sell for $100, and it's 25%."),
        ("What's the best way to get ready for slow weeks?", "Keep some cash aside", ("Spend last week's profit", "Stop doing repairs"),
         "Every business has slow weeks. Keep some cash aside so you can still pay the bills."),
        ("How can a business with a profit still run out of money?", "Its customers pay late", ("It sells too little stock", "Its costs are too low"),
         "Cash flow matters as much as profit. If customers pay late, a business with a profit can still run out of cash."),
        ("Why do businesses count depreciation?", "Equipment loses value as it ages", ("Prices always fall", "Taxes are paid monthly"),
         "Equipment loses value as it ages. Depreciation spreads that cost over the years it's used."),
        ("A machine breaks and sales drop by half. What usually costs least?", "Fixing it soon", ("Waiting for a better month", "Raising every price"),
         "A broken machine costs you sales every week. Fixing it soon is usually the cheapest choice."),
    )},
    "money": {"name": "Money management", "icon": "💵", "price": 1_500, "weeks": 4,
              "perk": f"{MONEY_APR:g} point less interest on new loans, mortgages and truck leases", "questions": (
        ("How do you use a credit card without paying interest?", "Pay the whole statement on time", ("Pay only the minimum", "Never open the statement"),
         "Pay the whole statement by its due date and the card costs you nothing."),
        ("What does the yearly rate on a loan tell you?", "What borrowing costs in a year", ("How long the loan lasts", "How much you earn"),
         "The yearly rate, or APR, is what borrowing costs in a year. Use it to compare loans."),
        ("Two loans have the same rate. Which costs less interest in all?", "The shorter one", ("The longer one", "They cost the same"),
         "At the same rate, a shorter loan has bigger payments but costs less interest in all."),
        ("What is compound interest?", "Interest earned on earlier interest", ("A fee for closing an account", "Interest paid only once"),
         "Compound interest is interest on your money and on the interest it already earned. It adds up over time."),
        ("What usually raises a credit score?", "Paying on time", ("Missing one payment", "Going below zero"),
         "Paying on time, every time, is the surest way to a better credit score."),
        ("What is an emergency fund for?", "Costs you didn't expect", ("Vacations", "Daily meals"),
         "An emergency fund is savings for costs you didn't expect, so you don't have to borrow."),
        ("What is a good first step in making a budget?", "List what comes in and goes out", ("Take out a loan", "Close your savings"),
         "A budget starts with a list of what comes in and what goes out."),
        ("What does a bigger down payment do?", "You borrow less and pay less interest", ("Raises your payments", "Makes the loan longer"),
         "A bigger down payment means you borrow less, so you pay less interest."),
    )},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS night_courses (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), course TEXT NOT NULL, price REAL NOT NULL,
    fees REAL NOT NULL DEFAULT 0, seed TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, retake INTEGER NOT NULL DEFAULT 0,
    told INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'studying', started_at REAL NOT NULL, ends_at REAL NOT NULL,
    closed_at REAL);
CREATE INDEX IF NOT EXISTS ix_night_courses ON night_courses(user_id, status);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("night_school_on", "0") == "1"


def _cur(v):
    return f"{db.setting('currency', '$')}{v:,.2f}"


def _price(v):
    from . import household
    return round(v * max(0.05, household.scale()), 2)


# ------------------------------------------------------------------------------------------------ the perks
def has(uid, course, at=None):
    """Has this member passed the course (by the time at)?"""
    return bool(uid and db.val("SELECT 1 FROM night_courses WHERE user_id=? AND course=? AND status='passed' AND closed_at<=?",
                               (uid, course, at or time.time() + 1)))


def repair_factor(uid):
    return 1 - DIESEL_OFF / 100 if has(uid, "diesel") else 1.0


def business_factor(uid, at=None):
    return 1 + BUSINESS_MORE / 100 if has(uid, "business", at) else 1.0


def apr_off(uid):
    return MONEY_APR if has(uid, "money") else 0.0


# ------------------------------------------------------------------------------------------------ studying
def current(uid):
    return db.one("SELECT * FROM night_courses WHERE user_id=? AND status='studying' ORDER BY id DESC LIMIT 1", (uid,))


def _pay(uid, amount, text):
    """Take it from the card, bank account or savings. Returns why it can't, or None. Call with bank.lock held."""
    from .house import _take
    short = _take(uid, amount, "night school", "school", text)
    if short:
        return f"Not enough money: it costs {_cur(amount)} and your bank account and savings are {_cur(short)} short."
    if amount:
        economy.post("tuition", -amount, text, account="driver", user_id=uid)
    return None


def enroll(uid, course):
    """Returns (ok, message)."""
    if not enabled():
        return False, "Night school is turned off in this company."
    if course not in COURSES:
        return False, "Pick one of the courses."
    k, now = COURSES[course], time.time()
    with bank.lock:
        if current(uid):
            return False, "You're already taking a course. Finish it first."
        if has(uid, course):
            return False, "You've already passed that course."
        price = _price(k["price"])
        why = _pay(uid, price, f"Night school: {k['name']}")
        if why:
            return False, why
        ends = now + k["weeks"] * WEEK
        cid = db.insert("night_courses", user_id=uid, course=course, price=price, seed=secrets.token_hex(8), started_at=now, ends_at=ends)
        db.audit(uid, "night school", f"#{cid} started: {k['name']}, {price:.2f}")
    log.info("member #%s started a course: %s", uid, course)
    return True, f"You're enrolled in {k['name']} for {_cur(price)}. The exam opens {time.strftime('%A, %b %d', time.localtime(ends))}."


def drop(uid):
    with bank.lock:
        c = current(uid)
        if not c:
            return False, "You're not taking a course."
        db.update("night_courses", c["id"], status="dropped", closed_at=time.time())
        db.audit(uid, "night school", f"#{c['id']} dropped")
    return True, f"You dropped out of {COURSES[c['course']]['name']}."


# ------------------------------------------------------------------------------------------------ the exam
def questions(c):
    """This try's questions: [{"q", "answers"}], and where the right answers are. The same until it's handed in."""
    rnd = random.Random(f"{c['seed']}:{c['tries']}")
    out, right = [], []
    for q, good, wrong, _ in rnd.sample(COURSES[c["course"]]["questions"], ASKED):
        answers = [good, *wrong]
        rnd.shuffle(answers)
        out.append({"q": q, "answers": answers})
        right.append(answers.index(good))
    return out, right


def cant_sit(c, now=None):
    """Why the exam can't be taken now, or None."""
    if not c:
        return "You're not taking a course."
    if c["ends_at"] > (now or time.time()):
        return f"The exam opens {time.strftime('%A, %b %d', time.localtime(c['ends_at']))}."
    return "Pay for another try first." if c["retake"] else None


def retake(uid):
    with bank.lock:
        c = current(uid)
        if not c or not c["retake"]:
            return False, "You don't need to pay for a try."
        fee = _price(RETAKE)
        why = _pay(uid, fee, f"Night school: {COURSES[c['course']]['name']}, exam again")
        if why:
            return False, why
        db.update("night_courses", c["id"], retake=0, fees=round(c["fees"] + fee, 2))
    return True, f"{_cur(fee)} paid. You can take the exam again."


def hand_in(uid, answers, tries):
    """Mark the exam. answers: the picks, in order; tries: which try the form was for. Returns (ok, message)."""
    with bank.lock:
        c = current(uid)
        why = cant_sit(c)
        if why:
            return False, why
        if tries != c["tries"]:
            return False, "That exam was already handed in."
        _, right = questions(c)
        got, k = sum(a == r for a, r in zip(answers, right)), COURSES[c["course"]]
        if got < PASS:
            db.update("night_courses", c["id"], tries=c["tries"] + 1, retake=1)
            return False, f"You got {got} of {ASKED}, and it takes {PASS}. Read the notes again, then take it again for {_cur(_price(RETAKE))}."
        db.update("night_courses", c["id"], tries=c["tries"] + 1, status="passed", closed_at=time.time())
        db.audit(uid, "night school", f"#{c['id']} passed: {k['name']}, {got} of {ASKED}")
    return True, f"You passed with {got} of {ASKED}! From now on: {k['perk']}."


def process(now=None):
    """Tell members whose course has ended that the exam is open."""
    now = now or time.time()
    for c in db.q("SELECT c.* FROM night_courses c JOIN users u ON u.id=c.user_id WHERE c.status='studying' AND c.told=0 AND c.ends_at<=? "
                  "AND u.status='active'", (now,)):
        db.update("night_courses", c["id"], told=1)
        db.notify(c["user_id"], f"Your {COURSES[c['course']]['name']} course is over. The exam is open.", "/night-school", "info")


# ------------------------------------------------------------------------------------------------ pages
def info(uid, now=None):
    now = now or time.time()
    c = current(uid)
    if c:
        k = COURSES[c["course"]]
        c = dict(c, name=k["name"], icon=k["icon"], perk=k["perk"], notes=[q[3] for q in k["questions"]], ready=c["ends_at"] <= now,
                 pct=round(min(100.0, max(0.0, (now - c["started_at"]) / max(1.0, c["ends_at"] - c["started_at"]) * 100))))
    done = [dict(r, name=COURSES[r["course"]]["name"], icon=COURSES[r["course"]]["icon"], perk=COURSES[r["course"]]["perk"])
            for r in db.q("SELECT * FROM night_courses WHERE user_id=? AND status='passed' ORDER BY closed_at", (uid,))]
    have = {r["course"] for r in done}
    return {"now": c, "passed": done, "offers": [dict(name=k["name"], icon=k["icon"], perk=k["perk"], weeks=k["weeks"], key=key, price=_price(k["price"]))
                                                 for key, k in COURSES.items() if key not in have]}


@bp.route("/night-school")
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
    return render_template("night_school.html", who=who, mine=uid == me["id"], on=enabled(), s=info(uid), balance=bank.balance(uid),
                           saved=savings.balance(uid), again=_price(RETAKE), asked=ASKED, need=PASS, exam=None)


@bp.route("/night-school/exam", methods=["GET", "POST"])
@login_required
def exam_view():
    uid = user()["id"]
    if request.method == "POST":
        picks = [int(v) if v in ("0", "1", "2") else -1 for v in (request.form.get(f"q{n}", "") for n in range(ASKED))]
        tries = request.form.get("tries", "")
        return _done(hand_in(uid, picks, int(tries[:6]) if tries.isdecimal() else -1))
    c = current(uid)
    why = cant_sit(c)
    if why:
        return _done((False, why))
    return render_template("night_school.html", who=user(), mine=True, on=enabled(), s=info(uid), asked=ASKED, need=PASS, exam=questions(c)[0],
                           again=_price(RETAKE))


def _done(result):
    flash(result[1], "success" if result[0] else "error")
    return redirect(url_for("nightschool.page"))


@bp.route("/night-school/<any(enroll, retake, drop):what>", methods=["POST"])
@login_required
def act_view(what):
    uid = user()["id"]
    return _done(enroll(uid, request.form.get("course", "")) if what == "enroll" else retake(uid) if what == "retake" else drop(uid))
