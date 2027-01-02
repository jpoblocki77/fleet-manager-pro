"""Driver Management: certifications, medical exams, training records, and scorecards."""
import datetime
import math
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS certifications (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL, issued_at REAL NOT NULL, expires_at REAL,
    notes TEXT DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_certs_user ON certifications(user_id);
CREATE INDEX IF NOT EXISTS ix_certs_expires ON certifications(expires_at);

CREATE TABLE IF NOT EXISTS medical_exams (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    exam_date REAL NOT NULL, expiry_date REAL NOT NULL,
    examiner TEXT DEFAULT '', result TEXT DEFAULT '', notes TEXT DEFAULT '',
    created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_medicals_user ON medical_exams(user_id);
CREATE INDEX IF NOT EXISTS ix_medicals_expiry ON medical_exams(expiry_date);

CREATE TABLE IF NOT EXISTS training_records (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    course TEXT NOT NULL, completed_at REAL NOT NULL,
    score REAL, notes TEXT DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_training_user ON training_records(user_id);

CREATE TABLE IF NOT EXISTS driver_scorecards (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    period TEXT NOT NULL, ontime_pct REAL NOT NULL,
    damage_pct REAL NOT NULL, avg_revenue_per_km REAL NOT NULL,
    speeding_violations INTEGER NOT NULL DEFAULT 0, hos_violations INTEGER NOT NULL DEFAULT 0,
    computed_at REAL NOT NULL,
    UNIQUE(user_id, period));
CREATE INDEX IF NOT EXISTS ix_scorecards_user ON driver_scorecards(user_id);
CREATE INDEX IF NOT EXISTS ix_scorecards_period ON driver_scorecards(period);
"""

CERT_KINDS = ["HazMat", "Tanker", "Doubles", "Triples", "Passenger", "School"]
PERIODS = ["week", "month", "year"]


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def _now():
    return time.time()


# ------------------------------------------------------------------------------------------------ certifications
def add_cert(user_id, kind, issued_at, expires_at, notes="", share=False):
    """Add a certification record."""
    if kind not in CERT_KINDS:
        raise ValueError(f"Invalid cert kind: {kind}")
    rid = db.insert("certifications", user_id=user_id, kind=kind,
                    issued_at=issued_at, expires_at=expires_at, notes=notes or "", created_at=_now())
    if share:
        _share(user_id, "certifications", rid)
    return rid


def _share(user_id, table, rid):
    from . import linked
    linked.share_record(user_id, table, rid)


def delete_record(kind, record_id, user_id, share=False):
    """Delete one of a member's records: kind is cert, medical or training. share: also from the companies it was sent to."""
    table = {"cert": "certifications", "medical": "medical_exams", "training": "training_records"}[kind]
    if share:
        from . import linked
        linked.share_gone(user_id, table, record_id)
    db.ex(f"DELETE FROM {table} WHERE id=? AND user_id=?", (record_id, user_id))  # nosec B608  # fixed table names


def get_certs(user_id):
    """All certifications for a user."""
    return list(db.q("SELECT * FROM certifications WHERE user_id=? ORDER BY expires_at", (user_id,)))


def expiring_certs(days=30):
    """Certifications that ran out or will within N days. Not one that has been renewed (the same kind, valid longer)."""
    return list(db.q("""SELECT c.*, u.display_name
                        FROM certifications c
                        JOIN users u ON c.user_id = u.id
                        WHERE u.status='active' AND c.expires_at IS NOT NULL AND c.expires_at <= ?
                        AND NOT EXISTS (SELECT 1 FROM certifications n WHERE n.user_id=c.user_id AND n.kind=c.kind AND n.id!=c.id
                                        AND (n.expires_at IS NULL OR n.expires_at>c.expires_at
                                             OR (n.expires_at=c.expires_at AND n.id>c.id)))
                        ORDER BY c.expires_at""", (_now() + days * 86400,)))


# ------------------------------------------------------------------------------------------------ medical exams
def add_medical(user_id, exam_date, expiry_date, examiner="", result="", notes="", link=None, share=False):
    """Add a medical exam record. link: (its id in every company, the company it was done in); share: send it to the driver's
    other companies (linked.py). The days from now to expiry_date are counted in game time (gametime.py)."""
    from . import linked
    age, link = db.val("SELECT game_age FROM users WHERE id=?", (user_id,)) or 0, link or (linked.new_id(), None)
    if share:
        linked.share(user_id, "medical", link[0], None, "ats", None, left=round((expiry_date - _now()) / 60), exam_date=exam_date,
                     examiner=examiner or "", result=result or "")
    return db.insert("medical_exams", user_id=user_id, exam_date=exam_date, expires_age=age + round((expiry_date - _now()) / 60),
                     expiry_date=expiry_date, examiner=examiner or "", result=result or "",
                     notes=notes or "", created_at=_now(), link_uuid=link[0], link_from=link[1])


def get_medicals(user_id):
    """All medical exams for a user, the longest-lasting first, each with the game days it has left."""
    return [dict(r, days=game_days(r["left_min"])) for r in db.q(f"SELECT m.*, {LEFT} left_min FROM medical_exams m JOIN users u ON u.id=m.user_id "  # nosec B608  # fixed text
                                                                 "WHERE m.user_id=? ORDER BY left_min DESC, m.id DESC", (user_id,))]


# game minutes an exam has left; one that came from an older version (a merge) still has only its date
LEFT = "COALESCE(m.expires_age-u.game_age, (m.expiry_date-strftime('%s','now'))/60.0)"


def game_days(minutes):
    """Whole game days left: 0 on the last one, negative once it has run out."""
    return math.floor(minutes / 1440)


def expiring_medicals(days=30):
    """Members whose medical ran out or will within N game days: their longest-lasting exam counts."""
    return list(db.q(f"""SELECT m.user_id, MAX({LEFT}) left_min, u.display_name
                        FROM medical_exams m
                        JOIN users u ON m.user_id = u.id
                        WHERE u.status='active' GROUP BY m.user_id HAVING left_min < ?
                        ORDER BY left_min""", ((days + 1) * 1440,)))  # nosec B608  # fixed text


def expiring(days=30):
    """Certifications and medicals together, soonest first: [{user_id, display_name, what, until, days}]. A medical has
    no date in until: its days are game days."""
    rows = [{"user_id": r["user_id"], "display_name": r["display_name"], "what": r["kind"], "until": r["expires_at"],
             "days": _days_until(r["expires_at"])} for r in expiring_certs(days)]
    rows += [{"user_id": r["user_id"], "display_name": r["display_name"], "what": "Medical", "until": None,
              "days": game_days(r["left_min"])} for r in expiring_medicals(days)]
    from . import training
    if training.on():                                  # the company's courses: each member's last certificate of a kind
        rows += [{"user_id": r["user_id"], "display_name": r["display_name"], "what": training.COURSES[r["course"]][0], "until": r["until"],
                  "days": _days_until(r["until"])}
                 for r in db.q("""SELECT t.user_id, t.course, MAX(t.expires_at) until, u.display_name FROM training t JOIN users u ON u.id=t.user_id
                                  WHERE u.status='active' GROUP BY t.user_id, t.course HAVING until <= ?""", (_now() + days * 86400,)) if r["course"] in training.COURSES]
    return sorted(rows, key=lambda r: r["days"])


# ------------------------------------------------------------------------------------------------ training
def add_training(user_id, course, completed_at, score=None, notes="", share=False):
    """Add a training record."""
    rid = db.insert("training_records", user_id=user_id, course=course,
                    completed_at=completed_at, score=score, notes=notes or "", created_at=_now())
    if share:
        _share(user_id, "training_records", rid)
    return rid


def get_training(user_id):
    """All training records for a user."""
    return list(db.q("SELECT * FROM training_records WHERE user_id=? ORDER BY completed_at DESC", (user_id,)))


# ------------------------------------------------------------------------------------------------ scorecards
def compute_scorecard(user_id, period):
    """Compute a scorecard for a user over a period.
    Returns dict with ontime_pct, damage_pct, avg_revenue_per_km, speeding_violations, hos_violations.
    """
    now = _now()
    if period == "week":
        since = now - 7 * 86400
    elif period == "month":
        since = now - 30 * 86400
    elif period == "year":
        since = now - 365 * 86400
    else:
        raise ValueError(f"Invalid period: {period}")

    # Get delivered jobs in the period
    jobs = list(db.q("""SELECT game_time_end, game_time_deadline,
                               cargo_damage, driven_km, revenue, income
                        FROM jobs
                        WHERE user_id=? AND status='delivered' AND finished_at>=?
                        ORDER BY finished_at""", (user_id, since)))

    total = len(jobs)
    ontime = 0
    total_damage = 0
    total_revenue = 0
    total_km = 0

    for job in jobs:
        # both are the game's own clock, in game minutes; a job without one of them counts as on time
        deadline = job.get("game_time_deadline")
        if not deadline or not job["game_time_end"] or job["game_time_end"] <= deadline:
            ontime += 1

        total_damage += job.get("cargo_damage") or 0
        total_revenue += job.get("revenue") or job.get("income") or 0
        total_km += job.get("driven_km") or 0

    # Get violations in the period (all speeding subtypes)
    speeding = db.val("SELECT COUNT(*) FROM licence_points WHERE user_id=? AND code IN ('speeding','speeding_camera','speeding_time') AND created_at>=?",
                      (user_id, since), 0)
    hos = db.val("SELECT COUNT(*) FROM hos_violations WHERE user_id=? AND created_at>=?",
                 (user_id, since), 0)

    return {
        "period": period,
        "ontime_pct": round(ontime / total * 100, 1) if total else 0,
        "damage_pct": round(total_damage / total * 100, 2) if total else 0,
        "avg_revenue_per_km": round(total_revenue / total_km, 2) if total_km else 0,
        "speeding_violations": speeding,
        "hos_violations": hos,
        "computed_at": now,
        "jobs": total
    }


def get_latest_scorecard(user_id, period="month"):
    """Get the most recent scorecard for a user, or compute a new one."""
    existing = db.one("SELECT * FROM driver_scorecards WHERE user_id=? AND period=? ORDER BY computed_at DESC LIMIT 1",
                      (user_id, period))
    if existing:
        # Return cached if less than 1 hour old
        if _now() - existing["computed_at"] < 3600:
            return existing
    # Compute fresh
    computed = compute_scorecard(user_id, period)
    db.ex("DELETE FROM driver_scorecards WHERE user_id=? AND period=?", (user_id, period))     # one row per period
    db.insert("driver_scorecards", user_id=user_id, period=period,
              ontime_pct=computed["ontime_pct"], damage_pct=computed["damage_pct"],
              avg_revenue_per_km=computed["avg_revenue_per_km"],
              speeding_violations=computed["speeding_violations"],
              hos_violations=computed["hos_violations"], computed_at=computed["computed_at"])
    return computed


def scorecard_all(period="month"):
    """Compute scorecards for all active drivers, returns list sorted by ontime_pct desc."""
    all_drivers = list(db.q("SELECT id, display_name FROM users WHERE status='active' ORDER BY display_name"))
    results = []
    for d in all_drivers:
        sc = compute_scorecard(d["id"], period)
        sc["display_name"] = d["display_name"]
        sc["user_id"] = d["id"]
        results.append(sc)
    results.sort(key=lambda x: (x["jobs"] > 0, x["ontime_pct"]), reverse=True)       # no loads: no score, so last
    return results


def _format_date(ts):
    """Format a timestamp as YYYY-MM-DD."""
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _days_until(ts):
    """Whole days until a date on this PC's calendar: 0 on the day itself, negative once it's past."""
    if not ts:
        return None
    return (datetime.date.fromtimestamp(ts) - datetime.date.fromtimestamp(_now())).days
