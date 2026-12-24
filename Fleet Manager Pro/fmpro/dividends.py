"""Owner dividends: the Owner takes a share of the company's money as their own.

A dividend is two ledger lines (category "dividend"): out of the company account, into the Owner's own bank account
(account 'driver'), where it's theirs to spend, save or invest like pay. It's kept apart from wages: no income tax
here and it isn't on a pay stub. The company can't pay out more than it has. The save game sync keeps it on top of the
save (savemoney.KEPT), so the game's bank doesn't undo it.
"""
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("dividends", __name__)


def paid(since=0.0):
    """[{amount, description, created_at, display_name}] dividends paid since then, newest first."""
    return db.q("SELECT l.amount, l.description, l.created_at, u.display_name FROM ledger l LEFT JOIN users u ON "
                "u.id=l.user_id WHERE l.category='dividend' AND l.account='driver' AND l.created_at>=? "
                "ORDER BY l.created_at DESC, l.id DESC LIMIT 100", (since,))


def total(since=0.0):
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE category='dividend' AND account='driver' AND created_at>=?",
                        (since,), 0.0) or 0.0, 2)


def pay(uid, amount, note=""):
    """Pay the Owner (uid) a dividend from the company account. Returns (ok, message)."""
    from . import bank, economy
    cur = db.setting("currency", "$")
    try:
        amount = round(float(amount or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0
    if amount < 0.01:
        return False, "Enter an amount to pay out."
    from . import bankruptcy
    if bankruptcy.blocked("pay a dividend"):
        return False, bankruptcy.blocked("pay a dividend")
    note = (note or "").strip()[:80]
    with bank.lock:
        bal = economy.balance()
        if amount > bal + 0.005:
            return False, f"The company has {cur}{max(0.0, bal):,.2f}: a dividend can't take it below zero."
        text = "Owner dividend" + (f": {note}" if note else "")
        economy.post("dividend", -amount, text)
        economy.post("dividend", amount, text, account="driver", user_id=uid)
    db.audit(uid, "dividend", f"{amount:.2f}")
    return True, f"{cur}{amount:,.2f} paid from the company into your own bank account."


@bp.route("/dividends")
@login_required(role="owner")
def page():
    from . import economy, reports
    start, end, _ = reports.month_bounds(reports.month_key())
    year0 = time.mktime(time.struct_time((time.localtime().tm_year, 1, 1, 0, 0, 0, 0, 1, -1)))
    profit = reports.ledger_totals(start, end)["profit"]
    return render_template("dividends.html", rows=paid(), balance=economy.balance(), profit=profit,
                           month_total=total(start), year_total=total(year0))


@bp.route("/dividends/pay", methods=["POST"])
@login_required(role="owner")
def pay_view():
    ok, msg = pay(user()["id"], request.form.get("amount", "0"), request.form.get("note", ""))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("dividends.page"))
