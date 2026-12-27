"""Removing things for good: sold / returned trucks, sold trailers, and fired members.

Money history never changes: ledger lines keep their amounts and descriptions, deliveries stay in the logbook.
What goes is the row itself (and, for a fired member, everything personal), so the lists stay tidy.
"""
import secrets
import time

from flask import Blueprint, abort, flash, redirect, request, url_for
from werkzeug.security import generate_password_hash

from . import db
from .auth import leave_farewell, login_required, user

bp = Blueprint("cleanup", __name__)
FORMER_USERNAME = "former-drivers"
GONE_TRUCK = ("sold", "returned")
# a fired member's own records - deleted with them
PERSONAL = [("messages", "from_id"), ("messages", "to_id"), ("notifications", "user_id"), ("user_achievements", "user_id"),
            ("event_rsvps", "user_id"), ("hos_logs", "user_id"), ("hos_violations", "user_id"), ("dvirs", "user_id"),
            ("inspections", "user_id"), ("fluid_samples", "user_id"), ("licences", "user_id"), ("licence_points", "user_id"),
            ("licence_tests", "user_id"), ("personal_loans", "user_id"), ("fuel_fills", "user_id"),
            ("household_choices", "user_id"), ("household_bills", "user_id"), ("household_where", "user_id"),
            ("driver_credit", "user_id"), ("driver_credit_marks", "user_id"), ("tax_paid", "user_id"), ("income_tax_years", "user_id"),
            ("oo_trucks", "user_id"), ("homes", "user_id"), ("vacations", "user_id"), ("surprises", "user_id"), ("surprise_draws", "user_id"),
            ("hobby_vehicles", "user_id"), ("hobby_bills", "user_id"), ("side_businesses", "user_id"), ("game_clocks", "user_id"),
            ("credit_cards", "user_id"), ("credit_card_lines", "user_id"), ("night_courses", "user_id"), ("family_members", "user_id"), ("show_entries", "user_id"),
            ("medcard_told", "user_id"),
            ("empty_driving", "user_id"), ("reset_codes", "user_id"), ("certifications", "user_id"),
            ("medical_exams", "user_id"), ("training_records", "user_id"), ("driver_scorecards", "user_id"),
            ("terminal_requests", "user_id"), ("career_moves", "user_id")]
# company records that must keep a driver: handed to the "Former driver" placeholder
KEEP_WITH_FORMER = [("jobs", "user_id"), ("job_events", "user_id"), ("job_emissions", "user_id"), ("ledger", "user_id"), ("ledger", "driver_id")]


def _tables(c):
    return [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]


def _columns(c, table):
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


# rows that must name a truck (the column can't be empty): moved to truck 0, "a truck that's gone", so the company's
# totals keep them. The day's row of each driver is merged with one already there.
TO_GONE = {("empty_driving", "truck_id"): """INSERT INTO empty_driving(user_id, truck_id, day, km, litres)
                   SELECT user_id, 0, day, km, litres FROM empty_driving WHERE truck_id IN ({marks})
                   ON CONFLICT(user_id, truck_id, day) DO UPDATE SET km=km+excluded.km, litres=litres+excluded.litres"""}


def _detach(c, column, ids, skip=()):
    """Set `column` to NULL wherever it points at one of `ids` (every table that has that column). Where the column
    can't be empty, the rows go to "a truck that's gone" (TO_GONE), or keep the old number."""
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    for t in _tables(c):
        if t in skip:
            continue
        info = {r[1]: r[3] for r in c.execute(f"PRAGMA table_info({t})")}           # column -> NOT NULL
        if column not in info:
            continue
        if not info[column]:
            c.execute(f"UPDATE {t} SET {column}=NULL WHERE {column} IN ({marks})", tuple(ids))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        elif (t, column) in TO_GONE:
            c.execute(TO_GONE[(t, column)].format(marks=marks), tuple(ids))  # nosec B608  # fixed text; every value is a ? parameter
            c.execute(f"DELETE FROM {t} WHERE {column} IN ({marks})", tuple(ids))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter


def delete_trucks(ids):
    """Delete sold / returned trucks. Their jobs, maintenance, leases and ledger lines stay (unlinked)."""
    ids = [r["id"] for r in db.q("SELECT id FROM trucks WHERE status IN ('sold','returned') AND id IN (%s)"  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
                                 % ",".join("?" * len(ids)), tuple(ids))] if ids else []
    if ids:
        c = db.conn()
        with c:
            _detach(c, "truck_id", ids)
            c.execute("DELETE FROM trucks WHERE id IN (%s)" % ",".join("?" * len(ids)), tuple(ids))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    return len(ids)


def delete_trailers(ids):
    ids = [r["id"] for r in db.q("SELECT id FROM trailers WHERE status IN ('sold','returned') AND id IN (%s)" % ",".join("?" * len(ids)),  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
                                 tuple(ids))] if ids else []
    if ids:
        c = db.conn()
        with c:
            _detach(c, "trailer_id", ids)
            c.execute("DELETE FROM trailers WHERE id IN (%s)" % ",".join("?" * len(ids)), tuple(ids))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    return len(ids)


def former_user_id():
    """The placeholder that keeps fired members' deliveries and pay in the books. It can never sign in."""
    fid = db.val("SELECT id FROM users WHERE username=?", (FORMER_USERNAME,))
    if not fid:
        fid = db.insert("users", username=FORMER_USERNAME, display_name="Former driver", role="driver", status="removed",
                        password_hash=generate_password_hash(secrets.token_urlsafe(32)), color="#6b7a90",
                        created_at=time.time())
    return fid


def purge_member(uid):
    """Delete a member and everything personal; hand their deliveries and pay to 'Former driver'. Returns their name."""
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not u or u["role"] == "owner" or u["username"] == FORMER_USERNAME:
        return None
    fid = former_user_id()
    c = db.conn()
    with c:
        for t, col in PERSONAL:
            if t in _tables(c) and col in _columns(c, t):
                c.execute(f"DELETE FROM {t} WHERE {col}=?", (uid,))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        for t, col in KEEP_WITH_FORMER:
            if t in _tables(c) and col in _columns(c, t):
                c.execute(f"UPDATE {t} SET {col}=? WHERE {col}=?", (fid, uid))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        # contracts they had claimed go back on the board
        c.execute("UPDATE contracts SET status='open', assigned_user_id=NULL WHERE assigned_user_id=? AND status='assigned'", (uid,))
        # any other reference to them (assigned truck, reviewer, author, creator...) is cleared
        for t in _tables(c):
            if t == "users":
                continue
            for r in c.execute(f"PRAGMA foreign_key_list({t})").fetchall():
                if r[2] == "users":
                    c.execute(f"UPDATE {t} SET {r[3]}=NULL WHERE {r[3]}=?", (uid,))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        if "user_id" in _columns(c, "road_points"):
            c.execute("UPDATE road_points SET user_id=NULL WHERE user_id=?", (uid,))
        c.execute("DELETE FROM login_failures WHERE username=? COLLATE NOCASE", (u["username"],))
        c.execute("DELETE FROM users WHERE id=?", (uid,))
    return u["display_name"]


# one player's driving and money records, deleted by "Delete their records" (the account itself stays)
RECORDS = [("expense_claims", "user_id"), ("fuel_fills", "user_id"), ("fuel_alert_sent", "user_id"),
           ("empty_driving", "user_id"), ("hos_logs", "user_id"), ("hos_violations", "user_id"), ("dvirs", "user_id"),
           ("inspections", "user_id"), ("licence_points", "user_id"), ("accident_reports", "user_id"),
           ("cargo_claims", "user_id"), ("city_visits", "user_id"), ("play_sessions", "user_id"), ("rest_saves", "user_id"),
           ("nl_estimates", "user_id"), ("perdiem_days", "user_id"), ("perdiem_weeks", "user_id"), ("tax_paid", "user_id"), ("income_tax_years", "user_id"),
           ("household_bills", "user_id"), ("homes", "user_id"), ("vacations", "user_id"), ("hobby_vehicles", "user_id"), ("side_businesses", "user_id"), ("credit_cards", "user_id"), ("night_courses", "user_id"), ("family_members", "user_id"), ("show_entries", "user_id"), ("surprises", "user_id"), ("personal_loans", "user_id"), ("pto_used", "user_id"), ("perk_paid", "user_id"),
           ("retire_paid", "user_id"), ("profit_share_lines", "user_id"), ("weather_pay", "user_id"), ("job_emissions", "user_id"),
           ("user_milestones", "user_id"), ("user_achievements", "user_id"), ("season_awards", "user_id"),
           ("driver_scorecards", "user_id"), ("ledger", "user_id"), ("ledger", "driver_id")]
# kept, just no longer linked to them: truck services they logged, map roads they drove
RECORDS_UNLINK = [("maintenance", "user_id"), ("road_points", "user_id")]


def delete_records(uid, by=None):
    """Delete ONE player's loads, expenses, fuel, logs, pay and other money lines (not their account, messages or
    settings), and reset their XP. Loads still being driven are left alone. The company account doesn't move: one
    "adjustment" line puts back whatever the deleted lines had added or taken away. Returns a summary dict or None."""
    from . import economy
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return None
    before = economy.balance()
    c = db.conn()
    with c:
        tables = _tables(c)
        jobs = [r[0] for r in c.execute("SELECT id FROM jobs WHERE user_id=? AND status!='in_progress'", (uid,))]
        lines = c.execute("SELECT COUNT(*) FROM ledger WHERE user_id=? OR driver_id=?", (uid, uid)).fetchone()[0] \
            if "driver_id" in _columns(c, "ledger") else c.execute("SELECT COUNT(*) FROM ledger WHERE user_id=?", (uid,)).fetchone()[0]
        for i in range(0, len(jobs), 500):                      # everything tied to those loads
            part = jobs[i:i + 500]
            marks = ",".join("?" * len(part))
            for t in tables:
                if t == "jobs":
                    continue
                info = {r[1]: r[3] or r[5] for r in c.execute(f"PRAGMA table_info({t})")}  # NOT NULL or part of the key
                if "job_id" not in info:
                    continue
                if t == "ledger" or info["job_id"]:
                    c.execute(f"DELETE FROM {t} WHERE job_id IN ({marks})", tuple(part))  # nosec B608  # table/column names come from the schema; every value is a ? parameter
                else:
                    c.execute(f"UPDATE {t} SET job_id=NULL WHERE job_id IN ({marks})", tuple(part))  # nosec B608  # table/column names come from the schema; every value is a ? parameter
            c.execute(f"DELETE FROM jobs WHERE id IN ({marks})", tuple(part))  # nosec B608  # fixed text; every value is a ? parameter
        for t, col in RECORDS:
            if t in tables and col in _columns(c, t):
                c.execute(f"DELETE FROM {t} WHERE {col}=?", (uid,))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        for t, col in RECORDS_UNLINK:
            if t in tables and col in _columns(c, t):
                c.execute(f"UPDATE {t} SET {col}=NULL WHERE {col}=?", (uid,))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        c.execute("UPDATE users SET xp=0 WHERE id=?", (uid,))
    diff = round(before - economy.balance(), 2)
    if diff:
        db.insert("ledger", account="company", category="adjustment", amount=diff,
                  description=f"Deleted {u['display_name']}'s records (company balance kept)", created_at=time.time())
    return {"name": u["display_name"], "loads": len(jobs), "lines": lines, "adjustment": diff}


def former_members():
    return db.q("SELECT id, display_name FROM users WHERE status='removed' AND username!=? AND role!='owner'", (FORMER_USERNAME,))


# ------------------------------------------------------------------ routes
def _back():
    """Where a delete returns to: the Trucks page when it came from there, else Fleet & Garages (never a free URL)."""
    return url_for("pages.trucks_page") if request.form.get("back") == "trucks" else url_for("pages.fleet")


@bp.route("/fleet/truck/<int:tid>/delete", methods=["POST"])
@login_required(role="admin")
def truck_delete(tid):
    t = db.one("SELECT * FROM trucks WHERE id=?", (tid,)) or abort(404)
    if t["status"] not in GONE_TRUCK:
        flash("Only sold or returned trucks can be deleted from the list. Sell it first.", "error")
        return redirect(url_for("pages.truck_detail", tid=tid))
    delete_trucks([tid])
    db.audit(user()["id"], "truck deleted", f"#{tid} {t['brand']} {t['model']} ({t['status']})")
    flash(f"{t['brand']} {t['model']} deleted from the fleet list. Its jobs and ledger lines are kept.", "success")
    return redirect(_back())


@bp.route("/fleet/trailer/<int:tid>/delete", methods=["POST"])
@login_required(role="admin")
def trailer_delete(tid):
    t = db.one("SELECT * FROM trailers WHERE id=?", (tid,)) or abort(404)
    if t["status"] not in ("sold", "returned"):
        flash("Only sold or returned trailers can be deleted from the list. Sell it first.", "error")
        return redirect(url_for("pages.fleet"))
    delete_trailers([tid])
    db.audit(user()["id"], "trailer deleted", f"#{tid} {t['name']}")
    flash(f"Trailer {t['name']} deleted from the list.", "success")
    return redirect(url_for("pages.fleet"))


@bp.route("/fleet/clear-sold", methods=["POST"])
@login_required(role="admin")
def clear_sold():
    only = request.form.get("only")
    if only in ("returned", "sold"):        # 2.2.12: just the trucks handed back (lease ended, quick job), or just the sold ones
        n = delete_trucks([r["id"] for r in db.q("SELECT id FROM trucks WHERE status=?", (only,))])
        db.audit(user()["id"], f"{only} trucks cleared", f"{n} truck(s)")
        flash(f"Deleted {n} {only} truck(s) from the lists. Their jobs and ledger lines are kept.", "success")
        return redirect(_back())
    trucks = delete_trucks([r["id"] for r in db.q("SELECT id FROM trucks WHERE status IN ('sold','returned')")])
    trailers = delete_trailers([r["id"] for r in db.q("SELECT id FROM trailers WHERE status IN ('sold','returned')")])
    db.audit(user()["id"], "sold items cleared", f"{trucks} truck(s), {trailers} trailer(s)")
    flash(f"Deleted {trucks} sold/returned truck(s) and {trailers} sold trailer(s) from the lists. "
          "Their jobs and ledger lines are kept.", "success")
    return redirect(_back())


@bp.route("/drivers/<int:uid>/fire", methods=["POST"])
@bp.route("/drivers/<int:uid>/remove", methods=["POST"])
@login_required(role="admin")
def fire(uid):
    me = user()
    p = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not p or p["role"] == "owner" or uid == me["id"] or p["username"] == FORMER_USERNAME:
        abort(403)
    if p["role"] == "admin" and me["role"] != "owner":
        abort(403)                                   # only the owner fires managers
    if request.form.get("confirm", "").strip().lower() != (p["display_name"] or "").strip().lower():
        flash(f"Type {p['display_name']} exactly to confirm firing them.", "error")
        return redirect(url_for("pages.driver_profile", uid=uid))
    told = f"You were fired from {db.setting('company_name', '') or 'the company'} by {me['display_name']}."
    leave_farewell(p, told)                          # their open page, overlay and sign-in page still tell them
    db.notify(uid, told, "/drivers", "warning")      # a Windows notification, if they're the driver at this PC
    purge_member(uid)
    db.audit(me["id"], "member fired", f"member #{uid} ({p['role']}) deleted")
    db.notify_staff(f"{p['display_name']} was fired by {me['display_name']}.", "/drivers", "warning")
    flash(f"{p['display_name']} has been fired and deleted. Their deliveries and pay stay in the books as \"Former driver\".",
          "success")
    return redirect(url_for("pages.drivers"))


@bp.route("/account/leave", methods=["POST"])
@login_required
def leave():
    """A member leaves the company for good, from their own profile: the same clean removal as being fired (account
    and everything personal deleted, deliveries and pay kept as "Former driver", their agent token stops working),
    confirmed with their own password. The Owner is the company, so they can't leave it."""
    from flask import session
    from werkzeug.security import check_password_hash
    me = user()
    if me["role"] == "owner" or me["username"] == FORMER_USERNAME:
        abort(403)
    if not check_password_hash(me["password_hash"] or "", request.form.get("password", "")):
        flash("That password isn't right, so you're still a member.", "error")
        return redirect(url_for("pages.profile") + "#leave")
    company = db.setting("company_name", "") or "the company"
    name = purge_member(me["id"])
    if not name:
        abort(403)
    db.audit(None, "member left", f"member #{me['id']} ({me['role']}) left and was deleted")
    db.notify_staff(f"{name} left the company. Their deliveries and pay stay in the books as \"Former driver\".",
                    "/drivers", "info")
    session.clear()
    flash(f"You've left {company}. Your account and personal records are deleted. If you sent your game from your own "
          "PC, its connection window closes by itself; you can delete the connection file.", "success")
    return redirect(url_for("auth.login"))


@bp.route("/drivers/purge-former", methods=["POST"])
@login_required(role="admin")
def purge_former():
    if user()["role"] != "owner":
        abort(403)
    n = sum(1 for m in former_members() if purge_member(m["id"]))
    db.audit(user()["id"], "former members deleted", f"{n} member(s)")
    flash(f"Deleted {n} former member(s). Their deliveries and pay stay in the books as \"Former driver\".", "success")
    return redirect(url_for("pages.drivers"))


@bp.route("/drivers/<int:uid>/delete-records", methods=["POST"])
@login_required(role="admin")
def records_delete(uid):
    """The Owner deletes ONE player's loads, expenses and other records (typed name to confirm). Never everyone."""
    me = user()
    if me["role"] != "owner":
        abort(403)
    p = db.one("SELECT * FROM users WHERE id=?", (uid,)) or abort(404)
    back = url_for("pages.drivers") if p["username"] == FORMER_USERNAME else url_for("pages.driver_profile", uid=uid)
    if request.form.get("confirm", "").strip().lower() != (p["display_name"] or "").strip().lower():
        flash(f"Type {p['display_name']} exactly to confirm deleting their records.", "error")
        return redirect(back)
    r = delete_records(uid)
    db.audit(me["id"], "player records deleted",
             f"member #{uid}: {r['loads']} load(s), {r['lines']} money line(s), adjustment {r['adjustment']:.2f}")
    flash(f"Deleted {r['name']}'s records: {r['loads']} load(s) and {r['lines']} money line(s), with their fuel, logs, "
          "expenses and XP. The company balance is unchanged. Their account is kept.", "success")
    return redirect(back)
