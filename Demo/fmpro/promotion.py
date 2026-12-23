"""Trainee -> Driver promotion. The rules live in Settings; a trainee who meets them is marked "Ready for
promotion" and the Owner and Managers are told once. The role only changes when a Manager presses Promote."""
import logging
import time

from . import db

DEFAULTS = {"promote_on": "1", "promote_loads": "10", "promote_damage_free": "1", "promote_max_points": "3"}


def init():
    have = {r["name"] for r in db.q("PRAGMA table_info(users)")}
    if "promo_ready_at" not in have:
        db.conn().execute("ALTER TABLE users ADD COLUMN promo_ready_at REAL")
        db.conn().commit()


def enabled():
    return db.setting("promote_on", "1") == "1"


def rules():
    return {"loads": int(max(1, min(1000, db.setting_f("promote_loads", 10)))),
            "damage_free": db.setting("promote_damage_free", "1") == "1",
            "max_points": int(max(0, min(12, db.setting_f("promote_max_points", 3))))}


def progress(uid):
    """{"loads", "need", "points", "max_points", "points_ok", "ready", "pct", "damage_free"} for one member."""
    from . import cdl, streaks
    r = rules()
    jobs = db.q("SELECT cargo_damage, fines FROM jobs WHERE user_id=? AND status='delivered'", (uid,))
    loads = sum(1 for j in jobs if not r["damage_free"] or (j["cargo_damage"] or 0) < streaks.DAMAGE_LIMIT)
    points = None
    if cdl.enabled():
        try:
            points = cdl.info(uid)["used"]
        except Exception:  # noqa: BLE001  # a licence lookup must never break a page
            logging.getLogger(__name__).exception("licence points for user #%s", uid)
    points_ok = points is None or points <= r["max_points"]
    return {"loads": loads, "need": r["loads"], "points": points, "max_points": r["max_points"], "points_ok": points_ok,
            "damage_free": r["damage_free"], "ready": loads >= r["loads"] and points_ok,
            "pct": min(100, round(loads / r["loads"] * 100))}


def check(uid):
    """After each delivery: mark a trainee ready and tell the Owner and Managers, once. Returns True when newly ready."""
    if not enabled():
        return False
    u = db.one("SELECT id, role, display_name, promo_ready_at FROM users WHERE id=?", (uid,))
    if not u or u["role"] != "trainee" or u["promo_ready_at"]:
        return False
    if not progress(uid)["ready"]:
        return False
    db.ex("UPDATE users SET promo_ready_at=? WHERE id=? AND promo_ready_at IS NULL", (time.time(), uid))
    for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
        db.notify(m["id"], f"{u['display_name']} is ready for promotion to Driver.", f"/drivers/{uid}#promotion", "success")
    from . import economy
    economy.webhook("event", f"🎓 **{u['display_name']}** has met the rules to become a Driver - a Manager can promote them now.")
    return True


def promote(uid, by, custom_role_id=None):
    """Make a trainee a Driver (or a Driver-level custom role). Returns (ok, message)."""
    from . import economy, roles
    u = db.one("SELECT id, role, display_name FROM users WHERE id=?", (uid,))
    if not u or u["role"] != "trainee":
        return False, "Only trainees can be promoted to Driver."
    cr = None
    if custom_role_id:
        cr = roles.get(custom_role_id)
        if not cr or cr["base"] != "driver":
            return False, "Pick a role on the Driver level."
    db.ex("UPDATE users SET role='driver', custom_role_id=? WHERE id=?", (cr["id"] if cr else None, uid))
    label = cr["name"] if cr else "Driver"
    db.audit(by, "promoted", f"{u['display_name']} (#{uid}) trainee -> {label}")
    db.notify(uid, f"Congratulations, you've been promoted to {label}! 🎉", f"/drivers/{uid}", "success")
    economy.webhook("event", f"🎉 **{u['display_name']}** has been promoted to **{label}**!")
    return True, f"{u['display_name']} is now a {label}."
