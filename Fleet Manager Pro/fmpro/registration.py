"""Truck registration and permits (2.2.22).

Registration: every truck the company keeps has to be registered every registration_days (default 365), for
registration_fee (default 1,500). The first one is due a full period after the truck joined the fleet, or after this
rule arrived (setting registration_since), so trucks that were already old don't all turn expired on the update. An
expired registration is a violation at roadside inspections, fined registration_fine (default 750).

Overweight permits: a permit_fee (default 400) permit lets a truck carry heavy loads for permit_days (default 30).
With a valid permit, weigh stations and roadside inspections don't fine the truck for an overweight load.

Both are booked to the ledger ("registration", "permits") and listed on the Registration & Permits page.
"""
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db
from .auth import login_required, user

SCHEMA = """
CREATE TABLE IF NOT EXISTS truck_permits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    truck_id INTEGER NOT NULL,
    kind TEXT NOT NULL,              -- 'registration' or 'overweight'
    cost REAL NOT NULL DEFAULT 0,
    starts REAL NOT NULL,
    expires REAL NOT NULL,
    created_by INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_truck_permits ON truck_permits(truck_id, kind, expires);
"""

SOON_DAYS = 30
KINDS = {"registration": "registration", "overweight": "overweight permit"}

bp = Blueprint("registration", __name__)


def init():
    db.conn().executescript(SCHEMA)
    if not db.setting("registration_since", ""):
        db.set_setting("registration_since", str(round(time.time())))


def on():
    return db.setting("registration_on", "1") != "0"


def reg_days():
    return max(1.0, db.setting_f("registration_days", 365))


def reg_fee():
    return max(0.0, db.setting_f("registration_fee", 1500))


def reg_fine():
    return max(0.0, db.setting_f("registration_fine", 750))


def permit_days():
    return max(1.0, db.setting_f("permit_days", 30))


def permit_fee():
    return max(0.0, db.setting_f("permit_fee", 400))


def _kept(t):
    return bool(t) and t.get("status") not in ("sold", "returned") and not t.get("quick_job")


def last_expiry(truck_id, kind):
    return db.val("SELECT MAX(expires) FROM truck_permits WHERE truck_id=? AND kind=?", (truck_id, kind), None)


def reg_status(t, now=None):
    """{'due': timestamp, 'days': days left (negative = expired), 'state': 'ok'|'soon'|'expired'} or None when the rule
    is off or the truck isn't one the company keeps."""
    if not on() or not _kept(t):
        return None
    due = last_expiry(t["id"], "registration")
    if due is None:
        start = max(t.get("created_at") or 0, db.setting_f("registration_since", 0)) or time.time()
        due = start + reg_days() * 86400
    days = (due - (now or time.time())) / 86400
    state = "expired" if days < 0 else "soon" if days <= SOON_DAYS else "ok"
    return {"due": due, "days": int(days // 1) if days < 0 else int(days), "state": state}


def expired(truck_id, now=None):
    if not truck_id:
        return False
    s = reg_status(db.one("SELECT * FROM trucks WHERE id=?", (truck_id,)), now)
    return bool(s and s["state"] == "expired")


def permit_until(truck_id, now=None):
    """When the truck's overweight permit runs out, or None when it has no valid one."""
    if not truck_id:
        return None
    until = db.val("SELECT MAX(expires) FROM truck_permits WHERE truck_id=? AND kind='overweight' AND starts<=?",
                   (truck_id, now or time.time()), None)
    return until if until and until > (now or time.time()) else None


def has_permit(truck_id, now=None):
    return bool(on() and permit_until(truck_id, now))


def _buy(truck_id, kind, uid, now=None):
    from . import bank, economy, reports
    now = now or time.time()
    t = db.one("SELECT * FROM trucks WHERE id=?", (truck_id,))
    if not _kept(t):
        return False, "That truck isn't one the company keeps."
    if kind == "registration":
        fee, days = reg_fee(), reg_days()
        s = reg_status(t, now)
        start = max(now, s["due"]) if s and s["state"] != "expired" else now   # renewing early adds on to the end
        if s and s["days"] > SOON_DAYS + 30:
            return False, f"This truck's registration runs until {time.strftime('%b %d, %Y', time.localtime(s['due']))}: renew it nearer the time."
    else:
        fee, days = permit_fee(), permit_days()
        start = max(now, permit_until(truck_id, now) or now)
    with bank.lock:
        if fee and economy.balance() < fee:
            return False, f"It costs {reports.money_txt(fee)}, more than the company has."
        expires = start + days * 86400
        db.insert("truck_permits", truck_id=truck_id, kind=kind, cost=fee, starts=start, expires=expires,
                  created_by=uid, created_at=now)
        label = f"{t['brand']} {t['model']} ({t['plate']})"
        if fee:
            economy.post("registration" if kind == "registration" else "permits", -fee,
                         f"{KINDS[kind].capitalize()} for the {label}")
    db.audit(uid, KINDS[kind], f"truck #{truck_id} until {time.strftime('%Y-%m-%d', time.localtime(expires))}")
    return True, (f"The {label}'s {KINDS[kind]} runs until {time.strftime('%b %d, %Y', time.localtime(expires))}"
                  + (f": {reports.money_txt(fee)} paid." if fee else "."))


def renew(truck_id, uid, now=None):
    return _buy(truck_id, "registration", uid, now)


def buy_permit(truck_id, uid, now=None):
    return _buy(truck_id, "overweight", uid, now)


def rows(now=None):
    now = now or time.time()
    out = []
    for t in db.q("SELECT * FROM trucks WHERE status NOT IN ('sold','returned') AND COALESCE(quick_job,0)=0 "
                  "ORDER BY brand, model"):
        t["reg"] = reg_status(t, now)
        t["permit"] = permit_until(t["id"], now)
        out.append(t)
    return out


def remind(now=None):
    """Daily, from the background loop: tell the Owner and Managers once about registrations running out soon."""
    if not on():
        return
    now = now or time.time()
    due = [t for t in rows(now) if t["reg"] and t["reg"]["state"] != "ok"]
    key = ",".join(f"{t['id']}:{t['reg']['state']}" for t in due)
    if not due or key == db.setting("registration_reminded", ""):
        return
    db.set_setting("registration_reminded", key)
    n_exp = sum(1 for t in due if t["reg"]["state"] == "expired")
    text = (f"📄 {n_exp} truck registration(s) have expired and {len(due) - n_exp} run out within {SOON_DAYS} days. "
            "Renew them on the Registration & Permits page." if n_exp else
            f"📄 {len(due)} truck registration(s) run out within {SOON_DAYS} days. Renew them on the Registration & Permits page.")
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(r["id"], text, "/registration", "warning" if n_exp else "info")


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/registration")
@login_required
def page():
    now = time.time()
    return render_template("registration.html", trucks=rows(now), on=on(), fee=reg_fee(), days=reg_days(),
                           fine=reg_fine(), pfee=permit_fee(), pdays=permit_days(), soon_days=SOON_DAYS,
                           spent=db.val("SELECT COALESCE(-SUM(amount),0) FROM ledger WHERE category IN "
                                        "('registration','permits') AND created_at>=?", (now - 365 * 86400,), 0))


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("registration.page"))


@bp.route("/registration/<int:tid>/renew", methods=["POST"])
@login_required(role="admin")
def renew_view(tid):
    if not db.val("SELECT 1 FROM trucks WHERE id=?", (tid,)):
        abort(404)
    return _back(*renew(tid, user()["id"]))


@bp.route("/registration/<int:tid>/permit", methods=["POST"])
@login_required(role="admin")
def permit_view(tid):
    if not db.val("SELECT 1 FROM trucks WHERE id=?", (tid,)):
        abort(404)
    return _back(*buy_permit(tid, user()["id"]))


@bp.route("/registration/renew-due", methods=["POST"])
@login_required(role="admin")
def renew_due_view():
    done, failed = 0, None
    for t in rows():
        if t["reg"] and t["reg"]["state"] != "ok":
            ok, msg = renew(t["id"], user()["id"])
            if ok:
                done += 1
            else:
                failed = msg
                break
    if failed:
        return _back(False, f"Renewed {done}, then stopped: {failed}")
    return _back(bool(done), f"Renewed {done} registration(s)." if done else "No registration is due.")
