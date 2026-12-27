"""Credit cards: a member's own card from My Bank. Off until the Owner turns it on (Settings, Economy).

* Their driver credit score (drivercredit.py) sets the limit and the interest: TERMS, looked up each time, so a better
  score helps at once. Limits follow "Household costs x", like the prices of what goes on the card.
* They choose what goes on it (USES). It's used when there's room for the whole amount; otherwise the bank account pays
  as before. The yearly income tax isn't a tick: its page has a button that puts all of it, or what fits, on the card.
* A statement comes every STATEMENT_WEEKS Fridays, due GRACE_WEEKS Fridays later. Paid in full by then, it costs
  nothing. What's left of it is charged four weeks' interest. Paying at least the minimum raises the credit score;
  less is a missed payment: a late fee, a lower score, and nothing new goes on the card until the missed part is paid.
* Autopay takes the whole statement on the due date, or only the minimum when that's chosen or all there's money for.
  Fridays missed while the program was closed are made up in order.

On the ledger a purchase stays what it is ("vacation", "hobby"...) and the same amount comes back as "credit card", so
the bank account doesn't change; "card payment" is money going to the card. Interest and fees go on the card, not the
bank account. A driver's linked save game keeps both (savemoney.DRIVER_KEPT). Turning cards off stops new purchases;
what's owed carries on.
"""
import logging
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, drivercredit, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.bank")
bp = Blueprint("creditcard", __name__)

USES = (("vacation", "Vacations"), ("hobby", "My Garage"), ("household", "Household bills"), ("vehicle", "Inspections and registration"),
        ("medical", "Medical card exams"), ("school", "Night school"), ("family", "Family and pets"), ("show", "Truck shows"))
TERMS = {"excellent": (10_000, 14.9), "very_good": (6_000, 17.9), "good": (3_000, 20.9), "fair": (1_200, 24.9), "poor": (500, 29.9)}
LOWEST = 500                            # the credit score a new card takes
STATEMENT_WEEKS, GRACE_WEEKS = 4, 2
MIN_SHARE, MIN_PAY, LATE_FEE = 0.05, 25, 35
AUTOPAY = (("full", "The whole statement"), ("min", "Only the minimum"), ("off", "Off: I'll pay it myself"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS credit_cards (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), balance REAL NOT NULL DEFAULT 0, uses TEXT NOT NULL DEFAULT '',
    autopay TEXT NOT NULL DEFAULT 'full', statement REAL NOT NULL DEFAULT 0, min_due REAL NOT NULL DEFAULT 0,
    paid REAL NOT NULL DEFAULT 0, due_at REAL, past_due REAL NOT NULL DEFAULT 0, next_statement REAL NOT NULL,
    reminded INTEGER NOT NULL DEFAULT 0, opened_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS credit_card_lines (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, text TEXT NOT NULL,
    amount REAL NOT NULL, ref TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_credit_card_lines ON credit_card_lines(user_id, created_at);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def enabled():
    return db.setting("credit_card_on", "0") == "1"


def _cur(v):
    return f"{'-' if v < 0 else ''}{db.setting('currency', '$')}{abs(v):,.2f}"


def _scale():
    from . import household
    return max(0.05, household.scale())


def _fridays(t, n):
    for _ in range(n):
        t = bank.next_payday(t)
    return t


def _day(t):
    return time.strftime("%b %d", time.localtime(t))


def terms(uid):
    """(limit, interest a year) for this member's credit score today."""
    limit, apr = TERMS[drivercredit.band(drivercredit.score(uid))["key"]]
    return round(limit * _scale(), 2), apr


def card(uid):
    return db.one("SELECT * FROM credit_cards WHERE user_id=?", (uid,))


def _line(uid, kind, text, amount, ref=""):
    db.insert("credit_card_lines", user_id=uid, kind=kind, text=text, amount=round(amount, 2), ref=ref, created_at=time.time())


def _open(c):
    """What's left to pay of the current statement: (all of it, the minimum)."""
    if not c["due_at"]:
        return 0.0, 0.0
    left = round(max(0.0, min(c["statement"] - c["paid"], c["balance"])), 2)
    return left, round(min(left, max(0.0, c["min_due"] - c["paid"])), 2)


# ------------------------------------------------------------------------------------------------ paying with it
def can(uid, amount, use):
    """Would this go on the card?"""
    if amount <= 0 or not enabled():
        return False
    c = card(uid)
    return bool(c and use in c["uses"].split(",") and c["past_due"] < 0.01 and c["balance"] + amount <= terms(uid)[0] + 0.001)


def charge(uid, amount, use, text, ref=""):
    """Put a purchase on the card, when it may and there's room: the bank account gets the amount, for the purchase that
    follows to take. Call with bank.lock held. Returns True when it did."""
    if not can(uid, amount, use):
        return False
    put(uid, amount, use, text, ref)
    return True


def room(uid):
    """What can still go on the card now: 0 without one, or while a missed payment holds it."""
    c = card(uid) if enabled() else None
    return round(max(0.0, terms(uid)[0] - c["balance"]), 2) if c and c["past_due"] < 0.01 else 0.0


def put(uid, amount, use, text, ref=""):
    """The charge itself, once it's known to fit. Call with bank.lock held."""
    amount = round(amount, 2)
    db.ex("UPDATE credit_cards SET balance=ROUND(balance+?,2) WHERE user_id=?", (amount, uid))
    _line(uid, use, text, amount, ref)
    economy.post("credit card", amount, f"On your credit card: {text}", account="driver", user_id=uid)


def refund(uid, ref, amount):
    """A purchase made with the card was given back: the money goes back on the card, as far as it's owed. Call with
    bank.lock held, after the refund is in the bank account. Returns what went to the card."""
    c = card(uid)
    if not c or not db.val("SELECT 1 FROM credit_card_lines WHERE user_id=? AND ref=? AND amount>0", (uid, ref)):
        return 0.0
    back = round(min(amount, max(0.0, c["balance"])), 2)
    if back:
        _credit(uid, back)
        _line(uid, "refund", "Refund", -back, ref)
        economy.post("credit card", -back, "Refund to your credit card", account="driver", user_id=uid)
    return back


def _credit(uid, amount):
    """Take amount off what's owed: it counts toward the statement and anything missed."""
    db.ex("UPDATE credit_cards SET balance=ROUND(balance-?,2), paid=ROUND(paid+?,2), past_due=ROUND(MAX(0,past_due-?),2) WHERE user_id=?",
          (amount, amount, amount, uid))


# ------------------------------------------------------------------------------------------------ the member's choices
def apply(uid):
    """Open a card. Returns (ok, message)."""
    if not enabled():
        return False, "Credit cards are turned off in this company."
    with bank.lock:
        if card(uid):
            return False, "You already have a card."
        s = drivercredit.score(uid)
        if s < LOWEST:
            return False, f"Your credit score is {s}. A card takes {LOWEST} or more: pay loans on time and end your weeks in the black to raise it."
        now = time.time()
        db.insert("credit_cards", user_id=uid, uses=",".join(k for k, _ in USES), next_statement=_fridays(now, STATEMENT_WEEKS), opened_at=now)
        limit, apr = terms(uid)
        db.audit(uid, "credit card", f"opened: limit {limit:.2f}, {apr}%")
    return True, f"Approved! Your card has a {_cur(limit)} limit. Pay each statement in full and it costs you nothing."


def save(uid, uses, autopay):
    if not card(uid):
        return False, "You don't have a card."
    picked = ",".join(k for k, _ in USES if k in uses)
    db.ex("UPDATE credit_cards SET uses=?, autopay=? WHERE user_id=?", (picked, autopay if autopay in dict(AUTOPAY) else "full", uid))
    return True, "Card choices saved."


def pay(uid, amount, text="Payment"):
    """Pay some of it from the bank account, savings making up what it lacks. Returns (ok, message)."""
    from .house import _take
    with bank.lock:
        c = card(uid)
        if not c:
            return False, "You don't have a card."
        amount = round(min(float(amount or 0), c["balance"]), 2)
        if amount < 0.01:
            return False, "Nothing is owed on the card." if c["balance"] < 0.01 else "Type an amount to pay."
        short = _take(uid, amount, "credit card")
        if short:
            return False, f"Not enough money: your bank account and savings are {_cur(short)} short."
        economy.post("card payment", -amount, f"Credit card: {text.lower()}", account="driver", user_id=uid)
        _credit(uid, amount)
        _line(uid, "payment", text, -amount)
        left = card(uid)["balance"]
    return True, f"{_cur(amount)} paid. " + (f"{_cur(left)} still on the card." if left > 0.01 else "Nothing is left on the card.")


def close(uid):
    with bank.lock:
        c = card(uid)
        if not c:
            return False, "You don't have a card."
        if c["balance"] > 0.01:
            return False, f"Pay off the {_cur(c['balance'])} you owe first."
        db.ex("DELETE FROM credit_cards WHERE user_id=?", (uid,))
        db.audit(uid, "credit card", "closed")
    return True, "Your card is closed."


# ------------------------------------------------------------------------------------------------ statements
def _due(c, now):
    """The due date has come: autopay, then interest on what's left of the statement and how it counts."""
    uid = c["user_id"]
    left, least = _open(c)
    if left and c["autopay"] != "off":
        for want in ((left, least) if c["autopay"] == "full" else (least,)):
            if want and pay(uid, want, "Autopay")[0]:
                break
        c = card(uid)
        left, least = _open(c)
    fee = missed = 0.0
    if least > 0.01:
        missed, fee = least, round(LATE_FEE * _scale(), 2)
        _line(uid, "fee", "Late fee", fee)
    interest = round(left * terms(uid)[1] / 100 * STATEMENT_WEEKS / 52, 2)
    if interest:
        _line(uid, "interest", f"Interest on {_cur(left)}", interest)
    db.ex("UPDATE credit_cards SET balance=ROUND(balance+?,2), past_due=?, due_at=NULL, statement=0, min_due=0, paid=0 WHERE user_id=?",
          (fee + interest, missed, uid))
    drivercredit.mark(uid, "card_missed" if missed else "card_paid", now=now)
    if missed:
        db.notify(uid, f"You missed a credit card payment. A {_cur(fee)} late fee was added, and the card is on hold until you pay {_cur(missed)}.",
                  "/credit-card", "warning")


def _statement(c, at):
    uid, bal = c["user_id"], c["balance"]
    nxt = _fridays(at, STATEMENT_WEEKS)
    if bal < 0.01:
        db.ex("UPDATE credit_cards SET next_statement=? WHERE user_id=?", (nxt, uid))
        return
    least = round(min(bal, max(MIN_PAY * _scale(), bal * MIN_SHARE) + c["past_due"]), 2)
    due = _fridays(at, GRACE_WEEKS)
    db.ex("UPDATE credit_cards SET statement=?, min_due=?, paid=0, due_at=?, next_statement=?, reminded=0 WHERE user_id=?",
          (bal, least, due, nxt, uid))
    how = {"full": "Autopay pays it then.", "min": "Autopay pays the minimum then."}.get(c["autopay"], f"Pay at least {_cur(least)} by then.")
    db.notify(uid, f"Your credit card statement is {_cur(bal)}, due {_day(due)}. {how}", "/credit-card", "info")


def process(now=None):
    """Statements and due dates, in order, and a reminder three days before a payment that isn't automatic."""
    now = now or time.time()
    with bank.lock:
        for r in db.q("SELECT c.user_id FROM credit_cards c JOIN users u ON u.id=c.user_id WHERE (c.next_statement<=? OR c.due_at<=?) "
                      "AND u.status!='removed'", (now, now)):
            while True:
                c = card(r["user_id"])
                if c["due_at"] and c["due_at"] <= min(now, c["next_statement"]):
                    _due(c, now)
                elif c["next_statement"] <= now:
                    _statement(c, c["next_statement"])
                else:
                    break
        for c in db.q("SELECT c.* FROM credit_cards c JOIN users u ON u.id=c.user_id WHERE c.autopay='off' AND c.reminded=0 AND c.due_at<=? "
                      "AND u.status!='removed'", (now + 3 * 86400,)):
            least = _open(c)[1]
            db.ex("UPDATE credit_cards SET reminded=1 WHERE user_id=?", (c["user_id"],))
            if least:
                db.notify(c["user_id"], f"Your credit card payment is due {_day(c['due_at'])}: at least {_cur(least)}.", "/credit-card", "warning")


# ------------------------------------------------------------------------------------------------ page
def info(uid):
    """Everything the page and My Bank show, or None without a card."""
    c = card(uid)
    if not c:
        return None
    limit, apr = terms(uid)
    left, least = _open(c)
    return dict(c, limit=limit, apr=apr, room=round(max(0.0, limit - c["balance"]), 2), left=left, least=max(least, c["past_due"]),
                pct=round(min(100.0, max(0.0, c["balance"]) / limit * 100)), picked=c["uses"].split(","), hold=c["past_due"] > 0.01,
                interest=round(max(0.0, left - least) * apr / 100 * STATEMENT_WEEKS / 52, 2))


@bp.route("/credit-card")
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
    limit, apr = terms(uid)
    return render_template("credit_card.html", who=who, mine=uid == me["id"], on=enabled(), c=info(uid), uses=USES, autopays=AUTOPAY,
                           limit=limit, apr=apr, score=drivercredit.score(uid), lowest=LOWEST, balance=bank.balance(uid), saved=savings.balance(uid),
                           late=round(LATE_FEE * _scale(), 2), weeks=STATEMENT_WEEKS, grace=GRACE_WEEKS, number=bank.number(uid),
                           lines=db.q("SELECT * FROM credit_card_lines WHERE user_id=? ORDER BY created_at DESC, id DESC LIMIT 30", (uid,)))


def _done(result):
    flash(result[1], "success" if result[0] else "error")
    return redirect(url_for("creditcard.page"))


@bp.route("/credit-card/apply", methods=["POST"])
@login_required
def apply_view():
    return _done(apply(user()["id"]))


@bp.route("/credit-card/save", methods=["POST"])
@login_required
def save_view():
    return _done(save(user()["id"], request.form.getlist("uses"), request.form.get("autopay", "")))


@bp.route("/credit-card/pay", methods=["POST"])
@login_required
def pay_view():
    from .pages import num
    bank.process()
    uid, how = user()["id"], request.form.get("how", "")
    c = info(uid)
    amount = {"all": c["balance"], "statement": c["left"], "min": c["least"]}.get(how) if c else 0
    return _done(pay(uid, num("amount", 0, 1e7) if amount is None else amount))


@bp.route("/credit-card/close", methods=["POST"])
@login_required
def close_view():
    return _done(close(user()["id"]))
