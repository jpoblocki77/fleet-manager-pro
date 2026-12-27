"""Bank page: a driver's own account, next pay, pay slips and statement. Managers can look at drivers they outrank."""
import math

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db, drivercredit, owneroperator, personal_loans
from .auth import can, login_required, role_level, user

bp = Blueprint("bank", __name__)


def may_see(target):
    """A bank account is private: its owner, and a Manager who outranks them (the Owner sees all)."""
    me = user()
    return me["id"] == target["id"] or (can("admin") and (me["role"] == "owner"
                                                          or role_level(me["role"]) > role_level(target["role"])))


@bp.route("/bank")
@login_required
def page():
    bank.process()
    me, pick = user(), request.args.get("driver", "")
    people = []
    if can("admin"):
        people = [m for m in db.q("SELECT id, display_name, color, role FROM users WHERE status!='removed' ORDER BY "
                                  "display_name COLLATE NOCASE") if may_see(m)]
    who = me
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not may_see(who):
            abort(403)
    for p in people:
        p["balance"], p["pending"] = bank.balance(p["id"]), bank.pending(p["id"])
    uid = who["id"]
    from . import savemoney
    shared = savemoney.shared_info()
    return render_template("bank.html", who=who, shared=shared if shared and shared["uid"] == uid else None, mine=uid == me["id"], number=bank.number(uid), balance=bank.balance(uid),
                           pending=bank.pending(uid), waiting=bank.waiting(uid), payday=bank.next_payday(),
                           rows=bank.statement(uid), stubs=bank.stubs(uid), people=people,
                           loans=personal_loans.loans(uid), lending=personal_loans.enabled(), PL=personal_loans,
                           hh=_household(uid), credit=drivercredit.info(uid), rates=personal_loans.rates(uid),
                           max_loan=personal_loans.max_loan(uid), oo=owneroperator.card(uid), sav=_savings(uid))


def _savings(uid):
    from . import savings
    info = savings.week_info(uid)
    info["rows"] = db.q("SELECT category, amount, description, created_at FROM ledger WHERE account='savings' AND "
                        "user_id=? ORDER BY created_at DESC, id DESC LIMIT 8", (uid,))
    return info


def _household(uid):
    from . import creditcard, family, house, household, mygarage, nightschool, sidebiz, truckshow, vacations, yearlytax
    return {"total": household.bills(uid)[1], "on": household.enabled(), "due": household.next_due(uid),
            "house": house.info(uid), "homes_on": house.enabled(),
            "trip": next(iter(vacations.booked(uid)), None), "trips_on": vacations.enabled(),
            "garage": mygarage.info(uid), "garage_on": mygarage.enabled(),
            "biz": sidebiz.info(uid), "biz_on": sidebiz.enabled(),
            "card": creditcard.info(uid), "card_on": creditcard.enabled(),
            "school": nightschool.info(uid), "school_on": nightschool.enabled(),
            "family": family.info(uid), "family_on": family.enabled(),
            "show": truckshow.info(uid), "show_on": truckshow.enabled(),
            "tax": yearlytax.info(uid)}


@bp.route("/household", methods=["GET", "POST"])
@login_required
def household_page():
    """Household bills: a member picks 4-option home, insurance, food, car... A Manager may look, read only."""
    from . import household
    me = user()
    if request.method == "POST":
        n = household.choose(me["id"], request.form)
        for g in household.GAMES:
            if f"city_{g}" in request.form:
                got = household.set_city(me["id"], g, request.form.get(f"city_{g}", ""))
                if got is None:
                    flash(f"{request.form.get(f'city_{g}', '').strip()[:80]} isn't a city in {g.upper()}: "
                          f"where you live there wasn't changed.", "error")
                n += bool(got)
        flash("Saved. Your next household bills use these." if n else "Nothing changed.", "success" if n else "info")
        return redirect(url_for("bank.household_page"))
    bank.process()
    who, pick = me, request.args.get("driver", "")
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not may_see(who):
            abort(403)
    from . import family, house, surprises
    uid, s = who["id"], household.scale()
    _, total = household.bills(uid)
    cost = {k: {o[0]: round(o[2] * s, 2) for o in opts} for k, _, opts in household.ITEMS}
    crash = {"medical": {k: round(v * s, 2) for k, v in household.CRASH_MEDICAL.items()},
             "car_insurance": {k: round(v * s, 2) for k, v in household.CRASH_DEDUCTIBLE.items()}}
    return render_template("household.html", sur=surprises.info(uid), fam=family.info(uid), own=house.lives_in(uid), mortgage=house.payment(uid), homes_on=house.enabled(), who=who, mine=uid == me["id"], P=household.picks(uid), C=cost,
                           total=total, pay=household.weekly_pay(uid), on=household.enabled(),
                           due=household.next_due(uid), balance=bank.balance(uid), crash=crash,
                           city={g: household.city(uid, g) for g in household.GAMES},
                           cities={g: household.cities(g) for g in household.GAMES}, bonus=household.home_bonus())


def _done(ok, text):
    flash(text, "loan-success" if ok else "loan-error")       # loan-*: shown on the loans card, by the buttons
    return redirect(url_for("bank.page") + "#loans")


@bp.route("/bank/loan", methods=["POST"])
@login_required
def borrow():
    try:
        v = float(request.form.get("amount", "").replace(",", "").strip())
    except ValueError:
        v = 0.0
    return _done(*personal_loans.take(user()["id"], request.form.get("plan", ""), v if math.isfinite(v) else 0.0))


@bp.route("/bank/loan/<int:lid>/payoff", methods=["POST"])
@login_required
def loan_payoff(lid):
    return _done(*personal_loans.payoff(user()["id"], lid))


def _sav(ok, text):
    if request.form.get("back") == "money":
        flash(text, "success" if ok else "error")
        return redirect(url_for("moneypage.page"))
    flash(text, "sav-success" if ok else "sav-error")         # sav-*: shown on the Savings card
    return redirect(url_for("bank.page") + "#savings")


def _amount(name="amount"):
    try:
        v = float(request.form.get(name, "").replace(",", "").strip())
    except ValueError:
        return 0.0
    return v if math.isfinite(v) else 0.0


@bp.route("/bank/savings", methods=["POST"])
@login_required
def savings_move():
    from . import savings
    uid, what = user()["id"], request.form.get("do", "")
    if what == "deposit":
        return _sav(*savings.deposit(uid, _amount()))
    if what == "withdraw":
        return _sav(*savings.withdraw(uid, _amount()))
    if what == "goal":
        return _sav(*savings.set_goal(uid, _amount(), request.form.get("name", "")))
    if what == "auto":
        pct = savings.set_auto(uid, max(0.0, _amount("pct")))
        return _sav(True, f"{pct:g}% of each payday now goes to savings." if pct else "Automatic savings is off.")
    abort(400)


def _oo(ok, text):
    flash(text, "oo-success" if ok else "oo-error")           # oo-*: shown on the Your own truck card
    return redirect(url_for("bank.page") + "#own-truck")


@bp.route("/bank/own-truck", methods=["POST"])
@login_required
def own_truck():
    return _oo(*owneroperator.start(user()["id"], request.form.get("kind", ""), request.form.get("how", "")))


@bp.route("/bank/own-truck/end", methods=["POST"])
@login_required
def own_truck_end():
    return _oo(*owneroperator.end(user()["id"]))


@bp.route("/bank/tax-summary")
@login_required
def tax_summary():
    """A driver's printable yearly tax summary: pay, income tax withheld, and what was paid in."""
    import time
    from . import taxes
    me, pick = user(), request.args.get("driver", "")
    who = db.one("SELECT id, display_name, role FROM users WHERE id=?", (me["id"],))
    if pick.isdecimal() and int(pick[:9]) != me["id"]:
        who = db.one("SELECT id, display_name, role FROM users WHERE id=? AND status!='removed'", (int(pick[:9]),)) or abort(404)
        if not may_see(who):
            abort(403)
    years = taxes.years(who["id"])
    y = request.args.get("year", "")
    year = int(y) if y.isdecimal() and int(y) in years else years[0]
    return render_template("tax_summary.html", r=taxes.summary(who["id"], year), who=who, years=years,
                           number=bank.number(who["id"]), company=db.setting("company_name", "") or "Fleet Manager Pro",
                           rate_now=taxes.rate_for(who["id"]), made=time.time())
