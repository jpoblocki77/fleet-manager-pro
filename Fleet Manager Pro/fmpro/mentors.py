"""Mentors: a Manager pairs a trainee with an experienced member. Each clean load the trainee delivers
(cargo damage under 1%, no fines) gives the mentor XP, once per load, until the trainee is promoted."""
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS mentor_bonus (
    job_id INTEGER PRIMARY KEY, mentor_id INTEGER NOT NULL, trainee_id INTEGER NOT NULL, xp INTEGER NOT NULL,
    created_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    have = {r["name"] for r in db.q("PRAGMA table_info(users)")}
    if "mentor_id" not in have:
        db.conn().execute("ALTER TABLE users ADD COLUMN mentor_id INTEGER")
    db.conn().commit()


def xp_per_load():
    return int(max(0, min(10000, db.setting_f("mentor_xp", 100))))


def candidates():
    """Members who can mentor: drivers and above, still with the company."""
    return db.q("""SELECT id, display_name FROM users WHERE role IN ('driver','dispatcher','admin','owner')
                   AND status!='removed' AND username!='former-drivers' ORDER BY display_name COLLATE NOCASE""")


def assign(trainee_id, mentor_id, by):
    """Pair (or with mentor_id None, unpair). Returns (ok, message)."""
    t = db.one("SELECT id, role, display_name, mentor_id FROM users WHERE id=?", (trainee_id,))
    if not t:
        return False, "No such member."
    if mentor_id is None:
        db.ex("UPDATE users SET mentor_id=NULL WHERE id=?", (trainee_id,))
        db.audit(by, "mentor removed", f"{t['display_name']} (#{trainee_id})")
        return True, f"{t['display_name']} no longer has a mentor."
    if t["role"] != "trainee":
        return False, "Only trainees get a mentor."
    if mentor_id == trainee_id:
        return False, "Nobody can mentor themselves."
    m = db.one("SELECT id, display_name FROM users WHERE id=? AND role IN ('driver','dispatcher','admin','owner') "
               "AND status!='removed'", (mentor_id,))
    if not m:
        return False, "A mentor must be a Driver or above."
    db.ex("UPDATE users SET mentor_id=? WHERE id=?", (mentor_id, trainee_id))
    db.audit(by, "mentor", f"{m['display_name']} mentors {t['display_name']} (#{trainee_id})")
    db.notify(mentor_id, f"You're now mentoring {t['display_name']}. You earn XP for each clean load they deliver.",
              f"/drivers/{trainee_id}", "info")
    db.notify(trainee_id, f"{m['display_name']} is your mentor now - ask them anything!", f"/drivers/{mentor_id}", "info")
    return True, f"{m['display_name']} now mentors {t['display_name']}."


def on_delivery(job):
    """After a trainee's load is paid: XP for their mentor, once per load. Returns the XP given."""
    from . import economy, streaks
    u = db.one("SELECT role, mentor_id, display_name FROM users WHERE id=?", (job["user_id"],))
    if not u or u["role"] != "trainee" or not u["mentor_id"] or u["mentor_id"] == job["user_id"]:
        return 0
    if (job["cargo_damage"] or 0) >= streaks.DAMAGE_LIMIT or (job["fines"] or 0):
        return 0
    xp = xp_per_load()
    if not xp:
        return 0
    cur = db.conn().execute("INSERT OR IGNORE INTO mentor_bonus(job_id, mentor_id, trainee_id, xp, created_at) "
                            "VALUES (?,?,?,?,?)", (job["id"], u["mentor_id"], job["user_id"], xp, time.time()))
    db.conn().commit()
    if not cur.rowcount:
        return 0
    economy.add_xp(u["mentor_id"], xp, f"mentoring #{job['id']}")
    db.notify(u["mentor_id"], f"+{xp} XP: {u['display_name']} delivered a clean load (#{job['id']}).",
              f"/drivers/{job['user_id']}", "success")
    return xp


def mentees(mentor_id):
    """A mentor's trainees, now and before, with their loads, average damage and promotion progress."""
    from . import promotion
    rows = db.q("""SELECT u.id, u.display_name, u.role,
                   (SELECT COUNT(*) FROM jobs j WHERE j.user_id=u.id AND j.status='delivered') loads,
                   (SELECT AVG(COALESCE(cargo_damage,0)) FROM jobs j WHERE j.user_id=u.id AND j.status='delivered') dmg,
                   (SELECT COALESCE(SUM(xp),0) FROM mentor_bonus b WHERE b.trainee_id=u.id AND b.mentor_id=?) xp
                   FROM users u WHERE u.mentor_id=? AND u.status!='removed' ORDER BY u.display_name COLLATE NOCASE""",
                (mentor_id, mentor_id))
    for r in rows:
        r["promo"] = promotion.progress(r["id"]) if r["role"] == "trainee" else None
    return rows
