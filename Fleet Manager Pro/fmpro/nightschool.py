"""Night school: a member pays for a course from My Bank, studies for a month, passes an exam and keeps a perk for
good. Off until the Owner turns it on (Settings, Economy).

* One course at a time, and the exam opens after DAYS days: game days on the member's own clock (gametime.py), or real
  days if those are over first. The study notes are on the page.
* The exam is ASKED multiple-choice questions out of the course's own, and PASS of them have to be right. A failed exam
  can be taken again, with other questions, for RETAKE.
* Perks: diesel, DIESEL_OFF % off repairs of the truck they drive (economy.repair_price) and off work in My Garage;
  business, BUSINESS_MORE % more from each week a side business makes money; money, MONEY_APR points less interest on new
  loans, mortgages and truck leases (drivercredit.apr); cooking, FOOD_OFF % off the food bill (household.bills); handyman,
  HOME_OFF % off the member's part of a surprise at home, and health, HEALTH_OFF % off one at the doctor's
  (surprises.hit) and off medical card exams (medcard.info); travel, TRIP_OFF % off vacations (vacations.price);
  detailing, SHINE_OFF % off detailing and chrome (truckshow.py); taxes, TAX_OFF % less income tax (taxes.process).
* Prices follow "Household costs x". They can go on a credit card. Dropping out pays nothing back.

Turning it off stops new courses; one under way can be finished, and perks stay. On the ledger it's "tuition", which a
driver's linked save game keeps (savemoney.DRIVER_KEPT).
"""
import logging
import math
import random
import secrets
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, economy, gametime
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("nightschool", __name__)
DAYS, DAY = 30, 86400
ASKED, PASS, RETAKE = 5, 4, 200
DIESEL_OFF, BUSINESS_MORE, MONEY_APR = 5, 10, 1.0
FOOD_OFF, HOME_OFF, HEALTH_OFF, TRIP_OFF, SHINE_OFF, TAX_OFF = 20, 50, 50, 15, 25, 10

# questions: (question, the right answer, two wrong ones, the study note it comes from)
COURSES = {
    "diesel": {"name": "Diesel mechanic", "icon": "🔧", "price": 2_500,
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
    "business": {"name": "Running a business", "icon": "📊", "price": 3_000, "needs": ("side_business_on", "side businesses"),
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
    "money": {"name": "Money management", "icon": "💵", "price": 1_500,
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
    "cooking": {"name": "Home cooking", "icon": "🍳", "price": 800, "perk": f"{FOOD_OFF}% off your weekly food bill", "needs": ("household_bills", "household bills"), "questions": (
        ("How hot should chicken be inside before you eat it?", "165 °F (74 °C)", ("100 °F (38 °C)", "120 °F (49 °C)"),
         "Chicken is safe to eat at 165 °F (74 °C) inside. Check the thickest part with a thermometer."),
        ("What's the safest way to thaw frozen meat?", "In the fridge", ("On the counter all day", "In a hot truck cab"),
         "Thaw meat in the fridge. On the counter the outside gets warm enough for germs to grow while the middle is still frozen."),
        ("Why use a separate cutting board for raw meat?", "To keep its germs off other food", ("To keep the knife sharp", "To make it cook faster"),
         "Raw meat carries germs. Give it its own board so they don't get on food you eat raw."),
        ("What usually saves the most on groceries?", "Planning meals before you shop", ("Shopping while hungry", "Buying single portions"),
         "Plan the week's meals and shop from a list. You buy less that you don't need and throw less away."),
        ("How soon should leftovers go in the fridge?", "Within two hours", ("The next morning", "After six hours"),
         "Put leftovers in the fridge within two hours, sooner on a hot day."),
        ("A pan of oil catches fire. What do you do?", "Put a lid on it and turn off the heat", ("Pour water on it", "Carry it outside"),
         "Never pour water on burning oil. Put a lid on the pan, turn off the heat and leave it to cool."),
        ("What does simmering mean?", "Cooking just below a boil", ("Frying in deep oil", "Cooking at full boil"),
         "A simmer is just below a boil, with small bubbles. It's how soups and stews turn tender."),
        ("What does the unit price on a shelf tag tell you?", "What it costs per pound or ounce", ("What the store paid", "When it goes bad"),
         "The unit price is the cost for each pound or ounce. Use it to compare big and small packs."),
    )},
    "handyman": {"name": "Home repair", "icon": "🔨", "price": 1_200, "perk": f"Rainy-day repairs at home cost you {HOME_OFF}% less", "needs": ("surprises_on", "rainy-day surprises"), "questions": (
        ("A pipe bursts. What do you do first?", "Shut off the main water valve", ("Call the insurance company", "Mop the floor"),
         "Know where your main water valve is. When a pipe bursts, shut it off first and clean up after."),
        ("What should you do before working on a wall outlet?", "Turn off its breaker and test it", ("Put on sunglasses", "Unplug the TV"),
         "Before you touch any wiring, turn off the breaker and test that the power is really off."),
        ("Why change a furnace filter?", "A dirty one makes it work harder", ("It adds heat", "It keeps the pipes dry"),
         "A dirty filter makes the furnace work harder, use more energy and wear out sooner. Change it every few months."),
        ("How do you find a stud in a wall?", "With a stud finder", ("By painting the wall", "With a tire gauge"),
         "A stud finder shows where the wood behind the wall is. Hang heavy things from a stud, not from drywall alone."),
        ("A breaker keeps tripping. What does it usually mean?", "Too much is running on that circuit", ("The bulb is too dim", "The house is too cold"),
         "A breaker that keeps tripping usually means too much is plugged into one circuit. Never swap in a bigger breaker."),
        ("How do you keep pipes from freezing?", "Insulate them and keep some heat on", ("Leave the windows open", "Turn off the heat"),
         "Insulate pipes in cold spots and keep some heat on in winter, even while you're on the road."),
        ("What stops a small roof leak from getting expensive?", "Fixing it soon", ("Painting the ceiling", "Waiting for summer"),
         "Water spreads and rots wood. Fix a small roof leak soon and it stays a small bill."),
        ("What is caulk for?", "Sealing gaps against water and air", ("Holding up shelves", "Cleaning tools"),
         "Caulk seals the gaps around tubs, sinks and windows, which keeps water and drafts out."),
    )},
    "health": {"name": "Health and fitness", "icon": "💪", "price": 600, "perk": f"{HEALTH_OFF}% off medical card exams and your part of surprise doctor's bills", "needs": ("medcard_on", "medical cards"), "questions": (
        ("What does high blood pressure usually feel like?", "Nothing at all", ("A runny nose", "Sore feet"),
         "High blood pressure usually has no symptoms, so the only way to know is to have it checked."),
        ("What's a good way to stay fit on the road?", "Walk at every stop", ("Sleep less", "Skip breakfast and lunch"),
         "Walk around at every stop. A few short walks a day add up, and they help you stay alert."),
        ("How much sleep do most adults need?", "At least 7 hours", ("About 4 hours", "3 hours and a nap"),
         "Most adults need at least 7 hours of sleep. Tired driving can be as dangerous as drunk driving."),
        ("What's a warning sign of sleep apnea?", "Loud snoring and being tired all day", ("Being thirsty after a run", "Cold hands"),
         "Loud snoring and being tired all day can mean sleep apnea. It can be treated, so see a doctor."),
        ("Which drink is the best everyday choice?", "Water", ("Energy drinks", "Soda"),
         "Water is the best everyday drink. Soda and energy drinks add a lot of sugar."),
        ("How do you lift a heavy box?", "Bend your knees and keep it close", ("Bend your back and twist", "Hold it at arm's length"),
         "Bend your knees, keep the load close and don't twist. Your legs should do the work, not your back."),
        ("What should you do about chest pain that doesn't go away?", "Call for emergency help", ("Drive on to the next stop", "Take a nap"),
         "Chest pain that doesn't go away can be a heart attack. Stop and call for emergency help right away."),
        ("What does too much salt tend to do?", "Raise your blood pressure", ("Lower your weight", "Improve your eyesight"),
         "Too much salt tends to raise blood pressure. Truck stop and fast food is often full of it."),
    )},
    "travel": {"name": "Travel planning", "icon": "🧳", "price": 1_000, "perk": f"{TRIP_OFF}% off every vacation", "needs": ("vacations_on", "vacations"), "questions": (
        ("When is a trip usually cheapest?", "Outside the busy season", ("On a holiday weekend", "In the busiest week"),
         "Prices drop outside the busy season. The weeks just before and after it often have good weather too."),
        ("What should you check first for a trip abroad?", "Whether your passport is still valid", ("The hotel's towels", "Your truck's oil"),
         "Check your passport first. Many countries want it to be valid for months after your trip."),
        ("How do you compare two hotel prices fairly?", "Add in the taxes and fees", ("Look only at the photos", "Pick the first one"),
         "The advertised price often leaves out taxes and fees. Add them in before you compare."),
        ("What does trip insurance usually pay for?", "Canceling because you got sick", ("Changing your mind about the color", "Souvenirs"),
         "Trip insurance usually pays if you have to cancel because of illness. Read what it covers before you buy."),
        ("What should go in your carry-on, not your checked bag?", "Your medicine", ("A big bottle of shampoo", "A pocket knife"),
         "Keep medicine and papers with you. A checked bag can be late or lost."),
        ("How do you avoid high exchange fees abroad?", "Use a card without foreign fees", ("Change money at the airport", "Carry all of it in cash"),
         "Airport exchange desks tend to be expensive. A card without foreign fees usually costs less."),
        ("Why leave a copy of your plans with someone at home?", "So they can find you if something goes wrong", ("To get a discount", "To skip the lines"),
         "Leave a copy of your plans with someone at home, so they know where you are if something goes wrong."),
        ("What's a good rule for packing?", "Lay it out, then leave some behind", ("Pack for every kind of weather", "Pack the night after you leave"),
         "Lay out what you think you need, then leave some of it behind. A lighter bag is easier and avoids bag fees."),
    )},
    "detailing": {"name": "Detailing and paint", "icon": "✨", "price": 1_200, "perk": f"{SHINE_OFF}% off detailing, chrome and custom paint for truck shows", "needs": ("truck_show_on", "truck shows"), "questions": (
        ("What do you do first when washing a truck?", "Rinse off the loose dirt", ("Wax it", "Polish the chrome"),
         "Rinse first. Rubbing loose dirt into the paint is what makes most scratches."),
        ("Why wash in the shade?", "Soap dries into spots in the sun", ("The water is wetter", "Paint fades in the shade"),
         "In the sun, soap and water dry before you can rinse them and leave spots."),
        ("What does wax do?", "Protects the paint", ("Hides dents", "Makes the engine quieter"),
         "Wax puts a thin layer over the paint that protects it from sun, water and dirt."),
        ("What's the best cloth for drying paint?", "Clean microfiber", ("An old newspaper", "A scrub pad"),
         "Dry with clean microfiber. Rough or dirty cloths leave swirl marks."),
        ("What makes paint stick well?", "Clean, sanded metal", ("Wax under the paint", "A wet surface"),
         "Paint only sticks to a clean, sanded surface. Most of a good paint job is the work before the paint."),
        ("Why put on several thin coats?", "Thick coats run and sag", ("It uses more paint", "Thin coats never dry"),
         "Several thin coats look better than one thick one, which runs and sags."),
        ("What does clear coat do?", "Protects the color and adds shine", ("Changes the color", "Stops the horn squeaking"),
         "Clear coat goes on last. It protects the color under it and gives it the shine."),
        ("What do you need when spraying paint?", "A proper mask and fresh air", ("A closed room", "A space heater nearby"),
         "Paint fumes are bad for you and can catch fire. Wear a proper mask, let in fresh air and keep flames away."),
    )},
    "taxes": {"name": "Taxes made simple", "icon": "🧾", "price": 2_000, "perk": f"{TAX_OFF}% less income tax", "needs": ("income_tax_pct", "income tax"), "questions": (
        ("What is a tax deduction?", "An amount taken off your taxed income", ("A fine for paying late", "A second tax"),
         "A deduction lowers the income you're taxed on. A credit is better still: it comes straight off the tax."),
        ("Why keep your receipts?", "To prove your deductions", ("To pay less at the pump", "To get a new card"),
         "Keep your receipts. If the tax office asks, they prove what you took off."),
        ("What does withholding mean?", "Tax taken out before you're paid", ("Pay held back as a punishment", "Savings with interest"),
         "Withholding is tax taken out of each payday, so you don't owe it all at once."),
        ("A big refund every year means what?", "Too much was taken out of your pay", ("You earned nothing", "You paid too little"),
         "A big refund means too much was taken out all year. You lent that money without earning any interest."),
        ("What happens if you file late and owe tax?", "Penalties and interest are added", ("The tax is canceled", "You get a bigger refund"),
         "File on time even if you can't pay it all. Filing late adds penalties, and unpaid tax earns interest for the tax office."),
        ("What's the difference between gross and net pay?", "Net is what's left after deductions", ("Gross is what's left after tax", "They're the same"),
         "Gross pay is what you earned. Net pay is what's left after tax and other deductions."),
        ("How does money put into a retirement account usually help?", "It lowers the income taxed now", ("It raises your tax now", "It's never taxed at all"),
         "Money put into many retirement accounts isn't taxed until you take it out, so you pay less tax now."),
        ("In a graduated tax, what does a higher bracket apply to?", "Only the income above its line", ("All of your income", "Only your savings"),
         "In a graduated tax, the higher rate is only for the income above the line. A raise never leaves you with less."),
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
    c = db.conn()
    c.executescript(SCHEMA)
    if "start_age" not in {r[1] for r in c.execute("PRAGMA table_info(night_courses)")}:
        # before 2.2.51 a course took 4 to 6 real weeks: one under way becomes a month, and the days it has had count
        c.execute("ALTER TABLE night_courses ADD COLUMN start_age REAL")
        age = "game_age" if "game_age" in {r[1] for r in c.execute("PRAGMA table_info(users)")} else "0"      # gametime.init comes later
        c.execute(f"UPDATE night_courses SET start_age=(SELECT {age} FROM users u WHERE u.id=night_courses.user_id)-MAX(0, ?-started_at)/60.0, "  # nosec B608  # fixed text
                  "ends_at=MIN(ends_at, started_at+?) WHERE status='studying'", (time.time(), DAYS * DAY))
    c.commit()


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


def less(uid, course, pct, at=None):
    """What a price is multiplied by: pct % off for a member who passed the course."""
    return 1 - pct / 100 if has(uid, course, at) else 1.0


# ------------------------------------------------------------------------------------------------ studying
def current(uid):
    return db.one("SELECT c.*, u.game_age FROM night_courses c JOIN users u ON u.id=c.user_id WHERE c.user_id=? AND c.status='studying' ORDER BY c.id DESC LIMIT 1", (uid,))


def _studied(c):
    """Game days since the course began."""
    return max(0.0, (c["game_age"] - c["start_age"]) / gametime.DAY) if c["start_age"] is not None else 0.0


def ready(c, now=None):
    return c["ends_at"] <= (now or time.time()) or _studied(c) >= DAYS


def opens(c):
    """When the exam opens, while it hasn't: 'in 12 game days, or on Jan 26 at the latest'."""
    left = max(1, math.ceil(DAYS - _studied(c)))
    return f"in {left} game day{'' if left == 1 else 's'}, or on {time.strftime('%A, %b %d', time.localtime(c['ends_at']))} at the latest"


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
        ends = now + DAYS * DAY
        cid = db.insert("night_courses", user_id=uid, course=course, price=price, seed=secrets.token_hex(8), started_at=now, ends_at=ends,
                        start_age=db.val("SELECT game_age FROM users WHERE id=?", (uid,), 0.0))
        db.audit(uid, "night school", f"#{cid} started: {k['name']}, {price:.2f}")
    log.info("member #%s started a course: %s", uid, course)
    return True, f"You're enrolled in {k['name']} for {_cur(price)}. The exam opens {opens(current(uid))}."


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
    if not ready(c, now):
        return f"The exam opens {opens(c)}."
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
        from . import linked
        linked.share_record(uid, "night_courses", c["id"])
        db.audit(uid, "night school", f"#{c['id']} passed: {k['name']}, {got} of {ASKED}")
    return True, f"You passed with {got} of {ASKED}! From now on: {k['perk']}."


def process(now=None):
    """Tell members whose course has ended that the exam is open."""
    now = now or time.time()
    for c in db.q("SELECT c.* FROM night_courses c JOIN users u ON u.id=c.user_id WHERE c.status='studying' AND c.told=0 AND (c.ends_at<=? OR u.game_age>=c.start_age+?) "
                  "AND u.status='active'", (now, DAYS * gametime.DAY)):
        db.update("night_courses", c["id"], told=1)
        db.notify(c["user_id"], f"Your {COURSES[c['course']]['name']} course is over. The exam is open.", "/night-school", "info")


# ------------------------------------------------------------------------------------------------ pages
def _off(k):
    """What the perk works on, when that's turned off in this company; or ''."""
    key, what = k.get("needs", ("", ""))
    if key == "income_tax_pct":
        from . import taxes
        return "" if taxes.income_rate() > 0 else what
    return what if key and db.setting_f(key, 0) <= 0 else ""


def taken(uid):
    """The member's courses for their driver records: the one under way first, then the passed ones, newest first. Ones dropped aren't there."""
    return [dict(r, name=COURSES[r["course"]]["name"], icon=COURSES[r["course"]]["icon"], perk=COURSES[r["course"]]["perk"])
            for r in db.q("SELECT * FROM night_courses WHERE user_id=? AND status IN ('studying','passed') ORDER BY status='passed', closed_at DESC, id DESC", (uid,))
            if r["course"] in COURSES]


def info(uid, now=None):
    now = now or time.time()
    c = current(uid)
    if c:
        k = COURSES[c["course"]]
        c = dict(c, name=k["name"], icon=k["icon"], perk=k["perk"], notes=[q[3] for q in k["questions"]], ready=ready(c, now), opens=opens(c),
                 pct=round(min(100.0, max(0.0, _studied(c) / DAYS * 100, (now - c["started_at"]) / max(1.0, c["ends_at"] - c["started_at"]) * 100))))
    done = [dict(r, name=COURSES[r["course"]]["name"], icon=COURSES[r["course"]]["icon"], perk=COURSES[r["course"]]["perk"])
            for r in db.q("SELECT * FROM night_courses WHERE user_id=? AND status='passed' ORDER BY closed_at", (uid,))]
    have = {r["course"] for r in done}
    return {"now": c, "passed": done, "offers": [dict(name=k["name"], icon=k["icon"], perk=k["perk"], key=key, price=_price(k["price"]), off=_off(k))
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
                           saved=savings.balance(uid), again=_price(RETAKE), asked=ASKED, need=PASS, exam=None, days=DAYS)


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
