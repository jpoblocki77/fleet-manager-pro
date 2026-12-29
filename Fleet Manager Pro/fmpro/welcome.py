"""Welcome checklist for new members: connect the game, sign the handbook (when there is one), set up your bank
and deliver a first load. It shows on the dashboard until it's done; finishing it pays welcome_xp XP once.
Members who had already delivered a load when this arrived are marked done quietly (no XP, no notice).
Anyone with the Welcome checklist permission (Settings > Roles) sees who is stuck on which step at /welcome.

The Owner chooses the steps there: which built-in steps are on (setting welcome_steps, a comma list of BUILTIN keys)
and up to MAX_CUSTOM steps of their own (setting welcome_custom, JSON [{id, label, link}]), which a member ticks off
themselves on the dashboard (welcome_ticks), plus the XP (welcome_xp). A checklist with no steps is not shown."""
import json
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import login_required, user

bp = Blueprint("welcome", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS welcome_done (user_id INTEGER PRIMARY KEY, at REAL NOT NULL, quiet INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS welcome_ticks (
    user_id INTEGER NOT NULL, step_id INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY (user_id, step_id));
"""

BUILTIN = {"game": "Connect your game", "handbook": "Read and sign the company handbook", "bank": "Set up your bank",
           "load": "Deliver your first load"}
MAX_CUSTOM = 6
LABEL_LEN = 80
LINK_LEN = 200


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


def enabled():
    """The built-in step keys that are on."""
    v = db.setting("welcome_steps", "")
    if not v:
        return list(BUILTIN)
    return [k for k in BUILTIN if k in v.split(",")]


def custom():
    try:
        raw = json.loads(db.setting("welcome_custom", "") or "[]")
    except ValueError:
        return []
    return [c for c in raw if isinstance(c, dict) and isinstance(c.get("id"), int) and c.get("label")][:MAX_CUSTOM]


def safe_link(link):
    """A step's link: a page in the app ("/bank") or an https:// address; anything else is dropped."""
    link = (link or "").strip()[:LINK_LEN]
    if link.startswith("/") and not link.startswith("//") and "\\" not in link:
        return link
    if link.lower().startswith("https://") and " " not in link:
        return link
    return ""


def _has(sql, args):
    return bool(db.val(sql, args, 0))


def steps(uid):
    """[{key, label, done, link, help}] for this member."""
    from . import handbook
    on, out = enabled(), []
    if "game" in on:
        out.append({"key": "game", "label": BUILTIN["game"], "link": "/drivers/connect",
                    "help": "Link the tracker or your game save so your loads come in by themselves.",
                    "done": _has("SELECT 1 FROM jobs WHERE user_id=? AND source='telemetry' LIMIT 1", (uid,))
                    or _has("SELECT 1 FROM save_links WHERE user_id=?", (uid,))})
    if "handbook" in on and handbook.current():
        out.append({"key": "handbook", "label": BUILTIN["handbook"], "link": "/handbook",
                    "help": "The company's rules, in one page.", "done": handbook.signed(uid)})
    if "bank" in on:
        out.append({"key": "bank", "label": BUILTIN["bank"], "link": "/bank",
                    "help": "Choose how much of your pay goes to savings, or pick your household.",
                    "done": _has("SELECT 1 FROM savings_prefs WHERE user_id=?", (uid,))
                    or _has("SELECT 1 FROM household_choices WHERE user_id=? LIMIT 1", (uid,))})
    if "load" in on:
        out.append({"key": "load", "label": BUILTIN["load"], "link": "/next-load",
                    "help": "Pick a load and get driving.",
                    "done": _has("SELECT 1 FROM jobs WHERE user_id=? AND status='delivered' LIMIT 1", (uid,))})
    ticked = {r["step_id"] for r in db.q("SELECT step_id FROM welcome_ticks WHERE user_id=?", (uid,))}
    for c in custom():
        out.append({"key": f"c{c['id']}", "custom": c["id"], "label": c["label"], "link": c.get("link") or "",
                    "help": "Tick it off when you've done it.", "done": c["id"] in ticked})
    return out


def done(uid):
    return _has("SELECT 1 FROM welcome_done WHERE user_id=?", (uid,))


def check(uid):
    """Mark the checklist finished (and pay the XP, once) when every step is done. Returns True when it just finished."""
    if not uid or done(uid):
        return False
    s = steps(uid)
    if not s or not all(x["done"] for x in s):
        return False
    cur = db.conn().execute("INSERT OR IGNORE INTO welcome_done(user_id, at) VALUES(?,?)", (uid, time.time()))
    db.conn().commit()
    if not cur.rowcount:
        return False
    from . import economy
    n = xp()
    if n:
        economy.add_xp(uid, n, "welcome checklist", key="welcome")
    db.notify(uid, "🎉 Welcome checklist done" + (f": +{n:,} XP" if n else "") + ". You're all set!", "/", "welcome")
    return True


def card(uid=None):
    """The dashboard card: None once finished."""
    uid = uid or (user() or {}).get("id")
    if not uid or done(uid):
        return None
    s = steps(uid)
    if not s:
        return None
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
    return render_template("welcome.html", rows=rows, finished=finished, BUILTIN=BUILTIN, on=enabled(),
                           custom=custom(), MAX_CUSTOM=MAX_CUSTOM, owner=user()["role"] == "owner")


@bp.route("/welcome/tick/<int:sid>", methods=["POST"])
@login_required
def tick(sid):
    """A member ticks off one of the Owner's own steps."""
    me = user()
    if sid not in {c["id"] for c in custom()}:
        abort(404)
    db.conn().execute("INSERT OR IGNORE INTO welcome_ticks(user_id, step_id, at) VALUES(?,?,?)", (me["id"], sid, time.time()))
    db.conn().commit()
    check(me["id"])
    return redirect(url_for("pages.dashboard") + "#welcome-card")


@bp.route("/welcome/setup", methods=["POST"])
@login_required(role="owner")
def setup():
    """The Owner's checklist: built-in steps on or off, their own steps, and the XP."""
    f = request.form
    db.set_setting("welcome_steps", ",".join(k for k in BUILTIN if f.get(f"on_{k}") == "1") or "-")
    old = {c["label"]: c["id"] for c in custom()}
    next_id = max([c["id"] for c in custom()] + [int(db.setting("welcome_custom_last", "0") or 0)]) + 1
    new = []
    for i in range(MAX_CUSTOM):
        label = (f.get(f"label_{i}") or "").strip()[:LABEL_LEN]
        if not label or label in {c["label"] for c in new}:
            continue
        sid = old.get(label)
        if sid is None:
            sid, next_id = next_id, next_id + 1
        new.append({"id": sid, "label": label, "link": safe_link(f.get(f"link_{i}"))})
    db.set_setting("welcome_custom", json.dumps(new))
    db.set_setting("welcome_custom_last", str(max([c["id"] for c in new] + [next_id - 1])))
    try:
        db.set_setting("welcome_xp", str(max(0, min(100000, int(float(f.get("xp") or 0))))))
    except ValueError:
        pass
    db.audit(user()["id"], "edit welcome checklist", f"{len(enabled())} built-in, {len(new)} own steps")
    flash("Welcome checklist saved.", "success")
    return redirect(url_for("welcome.status") + "#setup")
