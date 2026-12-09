"""Referral bonus: every member has a personal Apply link (/apply?ref=CODE). An application that came through it
(or names a member under "Who referred you?") is marked on the Recruitment page; once the hired driver has
delivered a few loads, whoever referred them gets XP and a cash bonus on their next payday."""
import secrets
import time

from flask import Blueprint, abort, flash, redirect, request

from . import db
from .auth import login_required, user

bp = Blueprint("referral", __name__)
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def init():
    db.conn().execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_ref_code ON users(ref_code) WHERE ref_code IS NOT NULL")
    db.conn().commit()


def on():
    return db.setting("referral_on", "1") == "1"


def code_for(uid):
    """This member's referral code, made the first time it's asked for."""
    c = db.val("SELECT ref_code FROM users WHERE id=?", (uid,))
    if c:
        return c
    for _ in range(20):
        c = "".join(secrets.choice(ALPHABET) for _ in range(8))
        if not db.val("SELECT 1 FROM users WHERE ref_code=?", (c,)):
            db.ex("UPDATE users SET ref_code=? WHERE id=? AND ref_code IS NULL", (c, uid))
            return db.val("SELECT ref_code FROM users WHERE id=?", (uid,))
    return None


def link_for(uid):
    return f"/apply?ref={code_for(uid)}"


def by_code(code):
    """The active member with that code, or None (unknown codes are ignored)."""
    code = (code or "").strip().upper()[:16]
    if not code:
        return None
    return db.val("SELECT id FROM users WHERE ref_code=? AND status!='removed'", (code,))


def match_text(text):
    """A member whose display name or username is exactly the 'Who referred you?' text, ignoring case."""
    t = (text or "").strip().lstrip("@")
    if not t:
        return None
    rows = db.q("""SELECT id FROM users WHERE status!='removed'
                   AND (display_name=? COLLATE NOCASE OR username=? COLLATE NOCASE)""", (t, t))
    return rows[0]["id"] if len(rows) == 1 else None


def from_answers(answers_json):
    """The answer to a company question like "Who referred you?" on the online Apply page, or ''."""
    import json
    try:
        rows = json.loads(answers_json or "[]")
    except ValueError:
        return ""
    for q, ans in (r for r in rows if isinstance(r, list) and len(r) == 2):
        if "refer" in str(q).lower():
            return str(ans)[:64]
    return ""


def share_url(uid):
    """The link a member shares: the online Apply page when there is one, else this PC's own Apply page."""
    base = db.setting("recruit_url", "") or ""
    if base:
        return f"{base}{'&' if '?' in base else '?'}ref={code_for(uid)}"
    from flask import request as _rq
    return f"{_rq.host_url.rstrip('/')}{link_for(uid)}"


def for_application(code, text):
    """(referred_by id or None, cleaned text) for a new application."""
    if not on():
        return None, ""
    text = (text or "").strip()[:64]
    return by_code(code) or match_text(text), text


def loads(uid):
    return db.val("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status='delivered'", (uid,), 0)


def target():
    return max(1, int(db.setting_f("referral_loads", 5)))


def on_delivery(uid, now=None):
    """After each delivery: pay the referrer once the new driver reaches the target. Returns the amount or None."""
    if not on():
        return None
    u = db.one("SELECT id, display_name, referred_by, referral_paid_at FROM users WHERE id=?", (uid,))
    if not u or not u["referred_by"] or u["referral_paid_at"] or u["referred_by"] == uid:
        return None
    if loads(uid) < target():
        return None
    ref = db.one("SELECT id, display_name, status FROM users WHERE id=?", (u["referred_by"],))
    if not ref or ref["status"] == "removed":
        return None
    # claim it first, so two deliveries landing together can't both pay
    cur = db.conn().execute("UPDATE users SET referral_paid_at=? WHERE id=? AND referral_paid_at IS NULL",
                            (now or time.time(), uid))
    db.conn().commit()
    if cur.rowcount != 1:
        return None
    from . import bank, economy
    xp = int(db.setting_f("referral_xp", 500))
    cash = round(max(0.0, db.setting_f("referral_cash", 5000)), 2)
    if xp > 0:
        economy.add_xp(ref["id"], xp, f"referral: {u['display_name']}")
    if cash > 0:
        bank.earn(ref["id"], cash, f"Referral bonus: {u['display_name']}")
        economy.post("referral bonus", -cash, f"Referral bonus to {ref['display_name']} for {u['display_name']}")
    cur_sym = db.setting("currency", "$") or "$"
    what = " and ".join(x for x in ((f"{cur_sym}{cash:,.0f} on payday" if cash > 0 else ""),
                                    (f"{xp} XP" if xp > 0 else "")) if x) or "our thanks"
    db.notify(ref["id"], f"🤝 Referral bonus: {u['display_name']} has delivered {target()} loads. You get {what}.",
              f"/drivers/{uid}", "success")
    db.notify(uid, f"🤝 You've delivered {target()} loads, so {ref['display_name']} gets their referral bonus. Thanks!",
              f"/drivers/{ref['id']}", "info")
    db.audit(None, "referral bonus", f"{ref['display_name']} (#{ref['id']}) for {u['display_name']} (#{uid}): {cash:g}, {xp} XP")
    return cash


def referred(uid):
    """Members this one referred, with their progress."""
    rows = db.q("""SELECT id, display_name, color, referral_paid_at FROM users
                   WHERE referred_by=? AND status!='removed' ORDER BY created_at DESC""", (uid,))
    for r in rows:
        r["loads"] = loads(r["id"])
    return rows


@bp.route("/recruitment/<int:aid>/referrer", methods=["POST"])
@login_required(role="admin")
def set_referrer(aid):
    """A Manager corrects who referred an application."""
    if not db.val("SELECT 1 FROM applications WHERE id=?", (aid,)):
        abort(404)
    raw = request.form.get("referred_by", "")
    rid = None
    if raw:
        try:
            rid = int(raw)
        except ValueError:
            abort(400)
        if not db.val("SELECT 1 FROM users WHERE id=? AND status!='removed'", (rid,)):
            abort(400)
    db.update("applications", aid, referred_by=rid)
    db.audit(user()["id"], "application referrer", f"application #{aid}: {rid or 'nobody'}")
    flash("Referrer updated.", "success")
    return redirect("/recruitment")
