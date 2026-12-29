"""Medical cards: every member needs a valid medical exam, booked and paid for on the Medical Card page. Off until the
Owner turns it on (Settings, Compliance).

* The exam is a row in medical_exams, the same list as on Driver Records, so an exam a manager typed in counts too.
* Most exams give a full card, good for FULL_DAYS of game time (the driver's own clock, gametime.py). Some give a SHORT
  one: the driver comes back for a follow-up at half price. Nobody fails for good.
* When it's turned on, and for a new member, there are GRACE real days before a card is needed. Reminders go out 14 and 3
  days before the card (or the grace) ends, and when it has ended.
* Without a card, with "Hold back" on, a driver can't claim contracts, and loads they START are held for a manager like
  those of a driver without a licence (cdl.py). A load under way is never touched.
* The driver pays, less what their medical insurance (Household) covers, or the company does.
"""
import logging
import secrets
import time

from flask import Blueprint, flash, redirect, render_template, url_for

from . import bank, db, drivers, economy, gametime, linked
from .auth import can, login_required, user

log = logging.getLogger("fmpro.medcard")
bp = Blueprint("medcard", __name__)
DAY = 86400
FULL_DAYS, SHORT_DAYS = 365, 182           # game days a card is good for
GRACE = 14                              # days to book the first exam
RENEW = 30                              # a full card can be renewed this many game days before it ends
RECHECK_DAYS = 30                       # a short card's follow-up can be booked after this many game days
SHORT_PCT = 20                          # exams that give a short card
SHORT = "Short card: follow-up needed"
CLINIC, FULL = "DOT clinic", "Full card"
COVERED = {"silver": 50, "gold": 80}    # percent of the exam the medical insurance pays
STAGES = (0, 3, 14)                     # days before the end a reminder goes out (0: it has ended)
_rand = secrets.SystemRandom()

SCHEMA = """
CREATE TABLE IF NOT EXISTS medcard_told (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), deadline REAL NOT NULL, stage INTEGER NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("medcard_on", "0") == "1"


def company_pays():
    return db.setting("medcard_company", "0") == "1"


def _since():
    """When cards began to be needed (kept from the first look after it was turned on)."""
    t = db.setting_f("medcard_since", 0)
    if not t and enabled():
        t = time.time()
        db.set_setting("medcard_since", str(t))
    return t or time.time()


def card(uid):
    """The exam that lasts longest, or None."""
    return next(iter(drivers.get_medicals(uid)), None)


def grace_end(uid):
    """The end of the first days without a card, a real date."""
    joined = db.val("SELECT created_at FROM users WHERE id=?", (uid,)) or 0
    return max(_since(), joined) + GRACE * DAY


def days_left(uid):
    """Days until this member needs a new exam: game days on their card, or real days of the first ones without it."""
    c, first = card(uid), drivers._days_until(grace_end(uid))
    return max(c["days"], first) if c else first


def blocked(uid):
    """True when this driver may not be dispatched or paid without a manager: the card ran out and the company cares."""
    return enabled() and db.setting("medcard_block", "0") == "1" and days_left(uid) < 0


def hold_text(uid):
    """One line for the dispatch holds, or None."""
    return "No valid medical card: book an exam on the Medical Card page" if blocked(uid) else None


def info(uid):
    """Everything the page needs: the card, whether an exam can be booked now, and what it costs."""
    from . import household, nightschool
    c, left = card(uid), days_left(uid)
    ends = c["days"] if c else None
    valid, short = ends is not None and ends >= 0, bool(c and c["result"] == SHORT)
    opens = None                                            # game days until the next exam can be booked, if not now
    if valid:
        opens = ends - (SHORT_DAYS - RECHECK_DAYS if short else RENEW)
        opens = opens if opens > 0 else None
    price = max(0.0, db.setting_f("medcard_cost", 120)) * (0.5 if short else 1) * nightschool.less(uid, "health", nightschool.HEALTH_OFF)
    plan = household.picks(uid)["medical"]
    covered = 0 if company_pays() else COVERED.get(plan, 0)
    return {"card": c, "valid": valid, "short": short, "ends": ends, "left": left, "deadline": grace_end(uid), "opens": opens,
            "can_book": not opens, "price": round(price, 2), "covered": covered, "pays": round(price * (100 - covered) / 100, 2),
            "plan": household.option_name("medical", plan), "company": company_pays(), "blocked": blocked(uid)}


def book(uid):
    """Take the exam now. Returns (ok, message)."""
    from . import creditcard, savings
    cur = db.setting("currency", "$")
    if not enabled():
        return False, "Medical cards are turned off in this company."
    with bank.lock:
        i, now = info(uid), time.time()
        if not i["can_book"]:
            return False, f"Your card is still good. You can book the next exam {gametime.when(i['opens'])}."
        what = "Medical card follow-up" if i["short"] else "Medical card exam"
        if i["pays"] and i["company"]:
            if economy.balance() < i["pays"]:
                return False, f"The company pays for exams, and its account doesn't have the {cur}{i['pays']:,.2f} right now."
            economy.post("medical exam", -i["pays"], f"{what}: {economy.user_name(uid)}")
        elif i["pays"]:
            have = bank.balance(uid) + max(0.0, savings.balance(uid))
            if creditcard.charge(uid, i["pays"], "medical", what):
                pass                                          # on their credit card
            elif have + 0.001 < i["pays"] or not savings.cover(uid, i["pays"], "medical exam"):
                return False, f"Not enough money: the exam takes {cur}{i['pays']:,.2f} and your bank account and savings have {cur}{max(0.0, have):,.2f}."
            economy.post("medical exam", -i["pays"], what, account="driver", user_id=uid)
        short = _rand.random() * 100 < SHORT_PCT
        rest = i["card"]["left_min"] / 1440 if i["valid"] else 0
        good = SHORT_DAYS if short else FULL_DAYS + (0 if i["short"] else rest)                     # renewed early: no days lost
        if short and i["valid"]:
            good = max(good, rest + 1)                                                               # never a worse card than before
        drivers.add_medical(uid, now, now + good * DAY, CLINIC, SHORT if short else FULL, share=True)
        good = card(uid)["days"]
        db.audit(uid, "medical exam", ("short card" if short else "full card") + f", {i['pays']:.2f}")
    if short:
        return True, (f"Your blood pressure was high, so this is a short card, good for {good} game days. Book the cheaper "
                      f"follow-up after {RECHECK_DAYS} game days.")
    return True, f"You passed. Your medical card is good for {good} game days."


def process(now=None):
    """Reminders 14 and 3 days before a card (or the first days without one) ends, and once when it has ended."""
    from . import cdl
    if not enabled():
        db.ex("DELETE FROM medcard_told")
        if db.setting("medcard_since", ""):
            db.set_setting("medcard_since", "")             # on again: everyone gets the first days again
        return
    hold = db.setting("medcard_block", "0") == "1"
    told = {r["user_id"]: r for r in db.q("SELECT * FROM medcard_told")}
    for u in db.q("SELECT id FROM users WHERE status='active' AND username!='former-drivers'"):
        uid = u["id"]
        c, left = card(uid), days_left(uid)
        on_card = bool(c and c["days"] == left)
        end = (c["expires_age"] or c["expiry_date"]) if on_card else grace_end(uid)
        stage = next((s for s in STAGES if (left < 0 if s == 0 else left <= s)), None)
        was = told.get(uid)
        if stage is None or uid in cdl.SIMULATED or (was and abs(was["deadline"] - end) < 1 and was["stage"] <= stage):
            continue
        db.ex("INSERT INTO medcard_told(user_id, deadline, stage) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
              "deadline=excluded.deadline, stage=excluded.stage", (uid, end, stage))
        if stage == 0:
            text = "You need a new medical card." + (" Loads you start now are held for a manager until you have one." if hold else "")
        elif on_card:
            text = f"Your medical card runs out {gametime.when(left)}. Book an exam."
        else:
            text = f"You need a medical card within {left} day{'' if left == 1 else 's'}. Book an exam." if left else "You need a medical card by the end of today. Book an exam."
        db.notify(uid, text, "/medical-card", "error" if stage == 0 else "warning")


@bp.route("/medical-card")
@login_required
def page():
    me, team = user(), []
    if can("admin"):
        team = [dict(m, i=info(m["id"])) for m in db.q("SELECT id, display_name FROM users WHERE status='active' AND "
                                                       "username!='former-drivers' ORDER BY display_name COLLATE NOCASE")]
    return render_template("medical_card.html", on=enabled(), linked_to=linked.status(me["id"], "medical"), i=info(me["id"]), team=team, balance=bank.balance(me["id"]),
                           hold=db.setting("medcard_block", "0") == "1", full=FULL_DAYS, short=SHORT_DAYS,
                           exams=drivers.get_medicals(me["id"])[:10])


@bp.route("/medical-card/book", methods=["POST"])
@login_required
def book_view():
    ok, msg = book(user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("medcard.page"))
