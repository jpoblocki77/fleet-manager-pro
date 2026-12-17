"""Driver expense claims: a driver claims back money they spent for the company (a meal on the road, a parking fee,
a part bought on the way). A Manager or the Owner approves or rejects it; an approved claim is paid with the next pay
(wages, "Expense claim ...") and booked on the company as "expense claim". Nobody decides their own claim.
"""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import login_required, user

bp = Blueprint("expclaims", __name__)

CATEGORIES = ("meals", "parking", "lodging", "parts", "tools", "other")
MAX_AMOUNT = 10000
MAX_PENDING = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS expense_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, category TEXT NOT NULL, amount REAL NOT NULL,
    note TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL,
    decided_by INTEGER, decided_at REAL, reason TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS expense_claims_user ON expense_claims(user_id, status);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def submit(uid, category, amount, note):
    """Returns (ok, message)."""
    if category not in CATEGORIES:
        return False, "Pick what the money was spent on."
    try:
        amount = round(float(amount or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0
    if not 0.01 <= amount <= MAX_AMOUNT:
        return False, f"Enter an amount up to {db.setting('currency', '$')}{MAX_AMOUNT:,}."
    if db.val("SELECT COUNT(*) FROM expense_claims WHERE user_id=? AND status='pending'", (uid,), 0) >= MAX_PENDING:
        return False, f"You already have {MAX_PENDING} claims waiting. Wait for those to be decided first."
    note = (note or "").strip()[:200]
    cid = db.insert("expense_claims", user_id=uid, category=category, amount=amount, note=note, status="pending",
                    created_at=time.time())
    from . import economy, growth
    cur = db.setting("currency", "$")
    from . import terminals
    branch = db.val("""SELECT t.manager_id FROM users u JOIN terminals t ON t.id=u.terminal_id
                       WHERE u.id=? AND t.status='open'""", (uid,)) if terminals.on() else None
    for a in set(growth.admins()) | ({branch} if branch else set()):
        if a != uid:
            db.notify(a, f"Expense claim from {economy.user_name(uid)}: {cur}{amount:,.2f} ({category}).",
                      "/expense-claims", "info")
    return True, "Claim sent. It's paid with your next pay once it's approved."


def _is_owner(uid):
    return db.val("SELECT role FROM users WHERE id=?", (uid,)) == "owner"


def decide(cid, approve, by, reason=""):
    """Returns (ok, message). Pays an approved claim once."""
    from . import bank, economy
    with bank.lock:
        c = db.one("SELECT * FROM expense_claims WHERE id=?", (cid,))
        if not c or c["status"] != "pending":
            return False, "That claim has already been decided."
        if c["user_id"] == by and not _is_owner(by):     # the Owner may decide their own; nobody else may
            return False, "You can't decide your own claim."
        reason = (reason or "").strip()[:200]
        db.ex("UPDATE expense_claims SET status=?, decided_by=?, decided_at=?, reason=? WHERE id=? AND status='pending'",
              ("approved" if approve else "rejected", by, time.time(), reason, cid))
        cur = db.setting("currency", "$")
        if approve:
            bank.earn(c["user_id"], c["amount"], f"Expense claim #{cid} ({c['category']})")
            economy.post("expense claim", -c["amount"],
                         f"Expense claim #{cid} ({economy.user_name(c['user_id'])}, {c['category']})")
            db.notify(c["user_id"], f"Your expense claim of {cur}{c['amount']:,.2f} was approved; it's paid with your "
                      "next pay.", "/expense-claims", "success")
        else:
            db.notify(c["user_id"], f"Your expense claim of {cur}{c['amount']:,.2f} was rejected"
                      + (f": {reason}" if reason else "."), "/expense-claims", "warn")
    db.audit(by, "expense claim " + ("approved" if approve else "rejected"), f"#{cid} {c['amount']:.2f}")
    return True, "Claim approved: it's paid with the next pay." if approve else "Claim rejected."


@bp.route("/expense-claims")
@login_required
def page():
    me = user()
    mine = db.q("SELECT * FROM expense_claims WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (me["id"],))
    pending, branch = [], False
    if perms.has("expense_claims"):
        pending = db.q("""SELECT c.*, u.display_name FROM expense_claims c JOIN users u ON u.id=c.user_id
                          WHERE c.status='pending' ORDER BY c.created_at""")
    else:
        from . import terminals          # a branch manager sees their own drivers' claims
        pending = terminals.waiting_for(me["id"])["claims"] if terminals.on() else []
        branch = bool(terminals.on() and terminals.managed_by(me["id"]))
    return render_template("expense_claims.html", mine=mine, pending=pending, categories=CATEGORIES, me=me,
                           branch=branch)


@bp.route("/expense-claims", methods=["POST"])
@login_required
def submit_route():
    ok, msg = submit(user()["id"], request.form.get("category"), request.form.get("amount"), request.form.get("note"))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("expclaims.page"))


def _decide(cid, approve):
    c = db.one("SELECT user_id FROM expense_claims WHERE id=?", (cid,))
    if not c:
        abort(404)
    if c["user_id"] == user()["id"] and not _is_owner(c["user_id"]):
        abort(403)
    ok, msg = decide(cid, approve, user()["id"], request.form.get("reason"))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("expclaims.page"))


@bp.route("/expense-claims/<int:cid>/approve", methods=["POST"])
@login_required(role="admin")
def approve(cid):
    return _decide(cid, True)


@bp.route("/expense-claims/approve-all", methods=["POST"])
@login_required(role="owner")
def approve_all():
    """The Owner approves every waiting claim at once, their own included."""
    me = user()["id"]
    done, total = 0, 0.0
    for c in db.q("SELECT id, amount FROM expense_claims WHERE status='pending' ORDER BY created_at"):
        ok, _ = decide(c["id"], True, me)
        if ok:
            done, total = done + 1, total + c["amount"]
    cur = db.setting("currency", "$")
    flash(f"Approved {done} claim{'' if done == 1 else 's'} ({cur}{total:,.2f}); each is paid with that person's next pay."
          if done else "There were no claims waiting.", "success" if done else "info")
    return redirect(url_for("expclaims.page"))


@bp.route("/expense-claims/<int:cid>/reject", methods=["POST"])
@login_required(role="admin")
def reject(cid):
    return _decide(cid, False)
