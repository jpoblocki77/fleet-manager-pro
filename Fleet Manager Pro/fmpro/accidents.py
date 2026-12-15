"""Accident reports: a driver writes up what happened on a load (where, what, how bad, whose fault). A delivery
with a lot of cargo damage or truck wear (accident_damage_pct, default 10%; 0 turns the nudge off) asks the driver
to file one. Anyone with the Accident reports permission (Settings > Roles) reviews them, but never their own, except
the Owner, who has no one above them to review theirs.
Drivers see their own reports; reviewers see everyone's. A cargo claim on the same load is linked.

The reviewer decides whether the driver was at fault (driver_fault). With accident_safety on (default), that load
counts as an unsafe load in the Safety score (Leaderboard, Driver of the Month). With accident_charge_pct above 0
(default 0 = off), the driver also pays that share of the estimated repair (the load's truck wear x the repair rate
in Settings), once, from their bank account to the company."""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import game_sql, login_required, user

bp = Blueprint("accidents", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS accident_reports (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, job_id INTEGER, truck_id INTEGER, happened_at REAL NOT NULL,
    location TEXT, what TEXT NOT NULL, damage_pct REAL NOT NULL DEFAULT 0, at_fault TEXT NOT NULL DEFAULT 'unsure',
    status TEXT NOT NULL DEFAULT 'open', reviewer_id INTEGER, review_note TEXT, reviewed_at REAL,
    created_at REAL NOT NULL, driver_fault INTEGER NOT NULL DEFAULT 0, charged REAL);
CREATE INDEX IF NOT EXISTS accident_reports_user ON accident_reports(user_id, created_at);
"""

FAULT = {"me": "My fault", "other": "Someone else's fault", "unsure": "Not sure"}
STATUS = {"open": "Waiting for review", "reviewed": "Reviewed", "dismissed": "Dismissed"}


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(accident_reports)")}
    for col, decl in (("driver_fault", "INTEGER NOT NULL DEFAULT 0"), ("charged", "REAL")):
        if col not in cols:
            c.execute(f"ALTER TABLE accident_reports ADD COLUMN {col} {decl}")
    c.commit()


def charge_pct():
    try:
        return max(0.0, min(100.0, float(db.setting("accident_charge_pct", "0") or 0)))
    except ValueError:
        return 0.0


def repair_estimate(a):
    """What the damage on this report's load costs to repair: the load's truck wear (else the reported damage) x the
    repair rate in Settings."""
    job = db.one("SELECT truck_wear_start, truck_wear_end FROM jobs WHERE id=?", (a["job_id"],)) if a["job_id"] else None
    wear = max(0.0, (job["truck_wear_end"] or 0) - (job["truck_wear_start"] or 0)) * 100 if job else 0.0
    return round((wear or (a["damage_pct"] or 0)) * db.setting_f("repair_cost_per_pct", 40), 2)


def charge_amount(a):
    return round(repair_estimate(a) * charge_pct() / 100, 2)


def _charge(a, reviewer):
    """Charge the at-fault driver their share of the repair, once. Returns the amount (0 when nothing was charged)."""
    from . import cdl, economy
    amt = charge_amount(a)
    if amt <= 0 or a["user_id"] in cdl.SIMULATED:
        return 0.0
    cur = db.conn().execute("UPDATE accident_reports SET charged=? WHERE id=? AND charged IS NULL", (amt, a["id"]))
    db.conn().commit()
    if not cur.rowcount:
        return 0.0
    what = f"Accident report #{a['id']}: your share of the repair"
    economy.post("accident charge", -amt, what, account="driver", user_id=a["user_id"], job_id=a["job_id"])
    economy.post("accident charge", amt, f"Accident report #{a['id']} repair share ({economy.user_name(a['user_id'])})",
                 job_id=a["job_id"])
    db.audit(reviewer, "accident charge", f"#{a['id']} {amt:.2f}")
    return amt


def threshold():
    try:
        return max(0.0, min(100.0, float(db.setting("accident_damage_pct", "10") or 0)))
    except ValueError:
        return 10.0


def job_damage(job):
    """The worse of cargo damage and the truck wear added on this load, in percent."""
    wear = max(0.0, (job["truck_wear_end"] or 0) - (job["truck_wear_start"] or 0)) if job["truck_wear_end"] is not None else 0.0
    return round(max(job["cargo_damage"] or 0, wear) * 100, 1)


def on_delivery(job):
    """settle_job hook: a rough load asks the driver for a report."""
    t = threshold()
    if not t or not job or not job["user_id"]:
        return
    job = db.one("SELECT * FROM jobs WHERE id=?", (job["id"],)) or job
    d = job_damage(job)
    if d < t or db.val("SELECT 1 FROM accident_reports WHERE job_id=?", (job["id"],), 0):
        return
    db.notify(job["user_id"], f"⚠️ Load #{job['id']} came in with {d:.0f}% damage. Please file an accident report.",
              f"/accidents/new?job={job['id']}", "warning")


def recent_count(uid, days=90):
    return db.val("SELECT COUNT(*) FROM accident_reports WHERE user_id=? AND created_at>? AND status<>'dismissed'",
                  (uid, time.time() - days * 86400), 0)


def can_review(a, me):
    """Reviewers can't review their own report, except the Owner, who has no one above them."""
    return a["user_id"] != me["id"] or me["role"] == "owner"


def _reviewers():
    return perms.holders("accidents")


@bp.route("/accidents")
@login_required
def page():
    me = user()
    see_all = perms.has("accidents")
    where, args = ("", ()) if see_all else ("WHERE a.user_id=?", (me["id"],))
    rows = db.q("SELECT a.*, u.display_name, u.color, r.display_name AS reviewer, j.source_city, j.destination_city, "
                "c.id AS claim_id, c.amount AS claim_amount FROM accident_reports a "
                "JOIN users u ON u.id=a.user_id LEFT JOIN users r ON r.id=a.reviewer_id "
                "LEFT JOIN jobs j ON j.id=a.job_id LEFT JOIN cargo_claims c ON c.job_id=a.job_id "
                f"{where} ORDER BY a.status='open' DESC, a.created_at DESC LIMIT 300", args)  # nosec B608  # fixed text
    return render_template("accidents.html", rows=rows, see_all=see_all, FAULT=FAULT, STATUS=STATUS, me=me,
                           charge_pct=charge_pct(), charge_amount=charge_amount, can_review=can_review,
                           safety_on=db.setting("accident_safety", "1") == "1")


@bp.route("/accidents/new", methods=["GET", "POST"])
@login_required
def new():
    me = user()
    gw, ga = game_sql()                # ATS only / ETS2 only in the top bar: just that game's loads to pick from
    jobs = db.q("SELECT id, source_city, destination_city, finished_at, truck_id, cargo_damage, truck_wear_start, "
                "truck_wear_end FROM jobs WHERE user_id=? AND status IN ('delivered','pending_review')" + gw +
                " ORDER BY finished_at DESC LIMIT 30", (me["id"],) + ga)  # nosec B608  # game_sql() is a fixed fragment
    if request.method == "GET":
        try:
            pick = int(request.args.get("job", "0"))
        except ValueError:
            pick = 0
        return render_template("accident_new.html", jobs=jobs, pick=pick, FAULT=FAULT, job_damage=job_damage)
    f = request.form
    what = (f.get("what") or "").strip()[:2000]
    if not what:
        flash("Say what happened.", "error")
        return redirect(url_for("accidents.new"))
    job = None
    if f.get("job"):
        try:
            job = db.one("SELECT * FROM jobs WHERE id=? AND user_id=?", (int(f.get("job")), me["id"]))
        except ValueError:
            job = None
        if not job:
            abort(400)
        if db.val("SELECT 1 FROM accident_reports WHERE job_id=?", (job["id"],), 0):
            flash("There's already a report for that load.", "error")
            return redirect(url_for("accidents.page"))
    try:
        dmg = max(0.0, min(100.0, float(f.get("damage_pct") or 0)))
    except ValueError:
        dmg = 0.0
    if job and not f.get("damage_pct"):
        dmg = job_damage(job)
    fault = f.get("at_fault") if f.get("at_fault") in FAULT else "unsure"
    now = time.time()
    aid = db.insert("accident_reports", user_id=me["id"], job_id=job["id"] if job else None,
                    truck_id=job["truck_id"] if job else None,
                    happened_at=(job["finished_at"] or now) if job else now,
                    location=(f.get("location") or "").strip()[:120], what=what, damage_pct=dmg, at_fault=fault,
                    created_at=now)
    db.audit(me["id"], "file accident report", f"#{aid}")
    for uid in _reviewers():
        if uid != me["id"]:
            db.notify(uid, f"⚠️ {me['display_name']} filed an accident report" + (f" for load #{job['id']}" if job else "") + ".",
                      f"/accidents#acc-{aid}", "warning")
    flash("Report filed. A manager will look at it.", "success")
    return redirect(url_for("accidents.page") + f"#acc-{aid}")


@bp.route("/accidents/<int:aid>/review", methods=["POST"])
@login_required
def review(aid):
    if not perms.has("accidents"):
        abort(403)
    a = db.one("SELECT * FROM accident_reports WHERE id=?", (aid,)) or abort(404)
    me = user()
    if not can_review(a, me):
        flash("Someone else has to review your own report.", "error")
        return redirect(url_for("accidents.page") + f"#acc-{aid}")
    st = request.form.get("status")
    if st not in ("reviewed", "dismissed"):
        abort(400)
    note = (request.form.get("note") or "").strip()[:500]
    fault = 1 if st == "reviewed" and request.form.get("fault") == "1" else 0
    db.update("accident_reports", aid, status=st, reviewer_id=me["id"], review_note=note, reviewed_at=time.time(),
              driver_fault=fault)
    db.audit(me["id"], "review accident report", f"#{aid} {st}" + (" driver at fault" if fault else ""))
    charged = _charge(a, me["id"]) if fault and charge_pct() else 0.0
    msg = f"Your accident report #{aid} was {STATUS[st].lower()}"
    if fault:
        msg += ": you were found at fault"
        if charged:
            msg += f", and {db.setting('currency', '$')}{charged:,.2f} of the repair comes out of your bank account"
    db.notify(a["user_id"], msg + (f". {note[:100]}" if note else "."), f"/accidents#acc-{aid}", "info")
    flash("Saved.", "success")
    return redirect(url_for("accidents.page") + f"#acc-{aid}")
