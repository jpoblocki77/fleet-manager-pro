"""Welcome checklist for new members: connect the game, sign the handbook (when there is one), set up your bank
and deliver a first load. It shows on the dashboard until it's done; finishing it pays welcome_xp XP once.
Members who had already delivered a load when this arrived are marked done quietly (no XP, no notice).
Anyone with the Welcome checklist permission (Settings > Roles) sees who is stuck on which step at /welcome."""
import time

from flask import Blueprint, abort, render_template

from . import db, perms
from .auth import login_required, user

bp = Blueprint("welcome", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS welcome_done (user_id INTEGER PRIMARY KEY, at REAL NOT NULL, quiet INTEGER NOT NULL DEFAULT 0);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()
    if db.setting("welcome_backfilled") != "1":
        now = time.time()
        db.conn().execute("INSERT OR IGNORE INTO welcome_done(user_id, at, quiet) SELECT DISTINCT user_id, ?, 1 FROM jobs "
                          "WHERE status='delivered' AND user_id IS NOT NULL", (now,))
        db.conn().commit()
        db.set_setting("welcome_backfilled", "1")


def xp():
    try:
        return max(0, min(100000, int(float(db.setting("welcome_xp", "250") or 0))))
    except ValueError:
        return 250


def _has(sql, args):
    return bool(db.val(sql, args, 0))


def steps(uid):
    """[{key, label, done, link, help}] for this member."""
    from . import handbook
    out = [{"key": "game", "label": "Connect your game", "link": "/drivers/connect",
            "help": "Link the tracker or your game save so your loads come in by themselves.",
            "done": _has("SELECT 1 FROM jobs WHERE user_id=? AND source='telemetry' LIMIT 1", (uid,))
            or _has("SELECT 1 FROM save_links WHERE user_id=?", (uid,))}]
    if handbook.current():
        out.append({"key": "handbook", "label": "Read and sign the company handbook", "link": "/handbook",
                    "help": "The company's rules, in one page.", "done": handbook.signed(uid)})
    out.append({"key": "bank", "label": "Set up your bank", "link": "/bank",
                "help": "Choose how much of your pay goes to savings, or pick your household.",
                "done": _has("SELECT 1 FROM savings_prefs WHERE user_id=?", (uid,))
                or _has("SELECT 1 FROM household_choices WHERE user_id=? LIMIT 1", (uid,))})
    out.append({"key": "load", "label": "Deliver your first load", "link": "/next-load",
                "help": "Pick a load and get driving.",
                "done": _has("SELECT 1 FROM jobs WHERE user_id=? AND status='delivered' LIMIT 1", (uid,))})
    return out


def done(uid):
    return _has("SELECT 1 FROM welcome_done WHERE user_id=?", (uid,))


def check(uid):
    """Mark the checklist finished (and pay the XP, once) when every step is done. Returns True when it just finished."""
    if not uid or done(uid):
        return False
    if not all(s["done"] for s in steps(uid)):
        return False
    cur = db.conn().execute("INSERT OR IGNORE INTO welcome_done(user_id, at) VALUES(?,?)", (uid, time.time()))
    db.conn().commit()
    if not cur.rowcount:
        return False
    from . import economy
    n = xp()
    if n:
        economy.add_xp(uid, n, "welcome checklist")
    db.notify(uid, "🎉 Welcome checklist done" + (f": +{n:,} XP" if n else "") + ". You're all set!", "/", "welcome")
    return True


def card(uid=None):
    """The dashboard card: None once finished."""
    uid = uid or (user() or {}).get("id")
    if not uid or done(uid):
        return None
    s = steps(uid)
    if all(x["done"] for x in s):
        check(uid)
        return None
    return {"steps": s, "done": sum(1 for x in s if x["done"]), "total": len(s), "xp": xp()}


@bp.route("/welcome")
@login_required
def status():
    if not perms.has("welcome_status"):
        abort(403)
    rows = []
    for u in db.q("SELECT id, display_name, color, created_at FROM users WHERE status='active' AND id NOT IN "
                  "(SELECT user_id FROM welcome_done) ORDER BY created_at DESC"):
        s = steps(u["id"])
        rows.append({**dict(u), "steps": s, "next": next((x["label"] for x in s if not x["done"]), "")})
    finished = db.q("SELECT w.user_id, w.at, u.display_name, u.color FROM welcome_done w JOIN users u ON u.id=w.user_id "
                    "WHERE w.quiet=0 ORDER BY w.at DESC LIMIT 20")
    return render_template("welcome.html", rows=rows, finished=finished)
