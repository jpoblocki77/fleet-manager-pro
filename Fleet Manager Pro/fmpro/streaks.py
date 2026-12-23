"""Damage-free streaks: delivered loads in a row with cargo damage under 1% and no fines.

Worked out from the jobs table, so nothing extra is stored and old loads count too. The company record
(best run by anyone) is kept in two settings only so its Discord post goes out once per new record."""
from . import db

DAMAGE_LIMIT = 0.01          # cargo_damage is a fraction: 0.01 = 1%
NOTICE_FROM = 10             # a run this long that ends gets a notice


def _clean(j):
    return (j["cargo_damage"] or 0) < DAMAGE_LIMIT and not (j["fines"] or 0)


def _loads(uid):
    return db.q("""SELECT id, cargo_damage, fines FROM jobs WHERE user_id=? AND status='delivered'
                   ORDER BY COALESCE(finished_at, started_at, 0), id""", (uid,))


def runs(uid):
    """(current, best) for one driver."""
    cur = best = 0
    for j in _loads(uid):
        cur = cur + 1 if _clean(j) else 0
        best = max(best, cur)
    return cur, best


def current(uid):
    return runs(uid)[0]


def best(uid):
    return runs(uid)[1]


def on_delivery(job):
    """After a load is paid: tell the driver when a long run just ended; post a new company record once."""
    uid = job["user_id"]
    loads = _loads(uid)
    if not loads:
        return
    cur, start = 0, None
    for j in loads:
        if _clean(j):
            cur, start = cur + 1, start if cur else j["id"]
        else:
            cur, start = 0, None
    if not cur and len(loads) > 1:
        ended = 0
        for j in reversed(loads[:-1]):
            if not _clean(j):
                break
            ended += 1
        if ended >= NOTICE_FROM:
            db.notify(uid, f"Your clean run ended at {ended} loads. Start a new one on the next load!", f"/drivers/{uid}", "info")
    record_n = int(db.setting_f("streak_record", 0) or 0)
    if cur >= NOTICE_FROM and cur > record_n:
        db.set_setting("streak_record", str(cur))
        db.set_setting("streak_record_uid", str(uid))
        if db.setting("streak_record_run") != str(start):       # one post per run, not one per load while it grows
            db.set_setting("streak_record_run", str(start))
            from . import economy
            db.notify(uid, f"New company record: {cur} clean loads in a row!", f"/drivers/{uid}", "success")
            economy.webhook("achievement", f"🏁 New company record: **{cur}** clean loads in a row by **{economy.user_name(uid)}**!")


def record():
    """(length, user_id) of the company's best run, worked out fresh (used for the setting's first value)."""
    best_n, best_u = 0, None
    for r in db.q("SELECT DISTINCT user_id FROM jobs WHERE status='delivered' AND user_id IS NOT NULL"):
        b = best(r["user_id"])
        if b > best_n:
            best_n, best_u = b, r["user_id"]
    return best_n, best_u


def init():
    if db.setting("streak_record") is None or db.setting("streak_record") == "":
        n, u = record()                       # existing companies: today's best run is the record, nothing is posted
        db.set_setting("streak_record", str(n))
        db.set_setting("streak_record_uid", str(u or ""))
