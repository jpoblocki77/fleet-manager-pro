"""Driver record pages: certifications, medical exams, training and a score from their loads. A driver sees their own;
Managers and the Owner see everyone's and fill them in."""
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import auth, db, drivers, nightschool, training
from .auth import can, login_required

bp = Blueprint("drivers", __name__)


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/drivers/records")
@login_required
def list_drivers():
    if not can("admin"):
        return redirect(url_for("drivers.driver_profile", uid=auth.user()["id"]))
    late = {}
    for r in drivers.expiring():
        late.setdefault(r["user_id"], []).append(r)
    rows = db.q(f"""SELECT u.id, u.display_name, u.color,
                   (SELECT COUNT(*) FROM certifications c WHERE c.user_id=u.id) certs,
                   (SELECT MAX({drivers.LEFT}) FROM medical_exams m WHERE m.user_id=u.id) medical,
                   (SELECT COUNT(*) FROM training_records t WHERE t.user_id=u.id)
                   + (SELECT COUNT(*) FROM night_courses n WHERE n.user_id=u.id AND n.status='passed')
                   + (SELECT COUNT(DISTINCT s.course) FROM training s WHERE s.user_id=u.id) courses
                   FROM users u WHERE u.status='active' ORDER BY u.display_name""")  # nosec B608  # fixed text
    for u in rows:
        u["medical"] = drivers.game_days(u["medical"]) if u["medical"] is not None else None
        u["late"] = late.get(u["id"], [])
    return render_template("driver_records.html", tab="records", rows=rows)


@bp.route("/drivers/<int:uid>/records")
@login_required
def driver_profile(uid):
    u = db.one("SELECT * FROM users WHERE id=?", (uid,)) or abort(404)
    if not can("admin") and auth.user()["id"] != uid:
        abort(403)
    certs, medicals = drivers.get_certs(uid), drivers.get_medicals(uid)
    for r in certs:
        r["days"] = drivers._days_until(r["expires_at"])
    safety = [dict(r, days=drivers._days_until(r["expires_at"])) for r in training.taken(uid)]
    return render_template("driver_records.html", tab="one", d=u, certs=certs, medicals=medicals, training=drivers.get_training(uid), safety=safety, night=nightschool.taken(uid), night_on=nightschool.enabled(),
                           score=drivers.compute_scorecard(uid, "month"), kinds=drivers.CERT_KINDS)


@bp.route("/drivers/scorecards")
@login_required(role="admin")
def fleet_scorecards():
    period = request.args.get("period", "month")
    period = period if period in drivers.PERIODS else "month"
    return render_template("driver_records.html", tab="scores", scores=drivers.scorecard_all(period), period=period, periods=drivers.PERIODS)


@bp.route("/drivers/expiring")
@login_required(role="admin")
def expiring():
    return render_template("driver_records.html", tab="expiring", items=drivers.expiring())


# ------------------------------------------------------------------------------------------------ actions
def _date(name):
    """A date typed in a form: its time, None when it's empty, False when it isn't a date."""
    s = request.form.get(name, "").strip()
    if not s:
        return None
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d"))
    except (ValueError, OverflowError):
        return False


def _text(name, size=200):
    return request.form.get(name, "").strip()[:size]


def _done(uid, msg, ok=True):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("drivers.driver_profile", uid=uid))


def _driver(uid):
    if not db.val("SELECT 1 FROM users WHERE id=?", (uid,)):
        abort(404)


@bp.route("/drivers/<int:uid>/cert/add", methods=["POST"])
@login_required(role="admin")
def add_cert(uid):
    _driver(uid)
    kind, issued, expires = request.form.get("kind"), _date("issued_at"), _date("expires_at")
    if kind not in drivers.CERT_KINDS:
        return _done(uid, "Pick a certification.", False)
    if not issued or expires is False or (expires and expires < issued):
        return _done(uid, "Enter a valid date, with the expiry after the issue date.", False)
    drivers.add_cert(uid, kind, issued, expires, _text("notes"), share=uid != auth.user()["id"])
    return _done(uid, "Certification added.")


@bp.route("/drivers/<int:uid>/<any(cert,medical,training):kind>/<int:rid>/delete", methods=["POST"])
@login_required(role="admin")
def delete_record(uid, kind, rid):
    _driver(uid)
    drivers.delete_record(kind, rid, uid, share=uid != auth.user()["id"])
    return _done(uid, "Record deleted.")


@bp.route("/drivers/<int:uid>/medical/add", methods=["POST"])
@login_required(role="admin")
def add_medical(uid):
    _driver(uid)
    exam, days = _date("exam_date"), request.form.get("days", "").strip()
    if not exam or not (days.isascii() and days.isdigit()) or not 1 <= int(days[:6]) <= 3650:
        return _done(uid, "Enter the exam's date, and for how many game days it's good (1 to 3650).", False)
    drivers.add_medical(uid, exam, time.time() + int(days) * 86400, _text("examiner", 80), _text("result", 80), _text("notes"),
                        share=uid != auth.user()["id"])
    return _done(uid, "Medical exam added.")


@bp.route("/drivers/<int:uid>/training/add", methods=["POST"])
@login_required(role="admin")
def add_training(uid):
    _driver(uid)
    course, when = _text("course", 120), _date("completed_at")
    if not course or not when:
        return _done(uid, "Give the course a name and a valid date.", False)
    score = request.form.get("score", type=float)
    if score is not None and not (math.isfinite(score) and 0 <= score <= 100):
        return _done(uid, "A score is 0 to 100.", False)
    drivers.add_training(uid, course, when, score, _text("notes"), share=uid != auth.user()["id"])
    return _done(uid, "Training added.")
