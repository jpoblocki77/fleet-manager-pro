"""Annual inspections of the company's trucks and trailers: each needs a passed one every inspection_due_days (default
365; 0 = off) of game time (gametime.py), counted from its last passed inspection, or from when it joined the fleet.

An inspection fails when a part is worn 25% or more (what the company's shop already fixed doesn't count), or a truck
has a defect on a driver's report that isn't repaired. It is paid for either way. Passed ones are maintenance of kind
"inspection", failed ones of kind "failed inspection", which never count. Without a passed one from the last
inspection_due_days a registration can't be renewed (registration.py).

Who pays for inspections and registrations: with registration_driver_pays on (the default) the driver, from their own
bank account and then their savings: the one the truck is assigned to, or who last pulled the trailer. The company pays
for one without a driver, and for all of them with the setting off.

Fleet and the truck's page flag one that's due within 30 days or overdue. At a roadside inspection an overdue truck or
trailer is a violation, fined inspection_overdue_fine (default 500) on top of anything else found.
The settings annual_insp_since and trailer_insp_since say when this rule arrived: gametime.backfill used them to give
those that were already old a full period.
"""
import math
import time

from . import db, gametime

SOON_DAYS = 30
FAIL_AT = 0.25                    # a part this worn fails
FAILED = "failed inspection"
TRUCK_PARTS = (("wear_engine", "engine"), ("wear_transmission", "transmission"), ("wear_cabin", "cabin"),
               ("wear_chassis", "chassis"), ("wear_wheels", "tires"))
TRAILER_PARTS = (("wear_chassis", "chassis"), ("wear_wheels", "tires"), ("wear_body", "body"))
TABLES = {"truck": "trucks", "trailer": "trailers"}


def init():
    for key in ("annual_insp_since", "trailer_insp_since"):
        if not db.setting(key, ""):
            db.set_setting(key, str(round(time.time())))


def interval_days():
    return max(0.0, db.setting_f("inspection_due_days", 365))


def kept(kind, t):
    """Whether it's one the company keeps: not sold, returned, or lent by the game for a job."""
    if not t or t.get("status") in ("sold", "returned"):
        return False
    if kind == "truck":
        return not t.get("quick_job")
    return t.get("owner_user_id") is None and bool(t.get("owned", 1) or t.get("leased"))


def row(kind, vid):
    return db.one(f"SELECT * FROM {TABLES[kind]} WHERE id=?", (vid or 0,))  # nosec B608  # fixed table names


def label(kind, t):
    if kind == "trailer":
        from . import trailer_wear
        return trailer_wear.label(t)
    return f"{t['brand']} {t['model']}" + (f" ({t['plate']})" if t.get("plate") else "")


def last_done(vid, kind="truck"):
    """The vehicle's game_age at its last passed inspection, or None."""
    return db.val(f"SELECT MAX(COALESCE(m.game_age, v.game_age-(?-m.created_at)/60.0)) FROM maintenance m JOIN {TABLES[kind]} v ON v.id=m.{kind}_id "  # nosec B608  # fixed names
                  f"WHERE m.{kind}_id=? AND m.kind='inspection'", (time.time(), vid), None)


def passed_days(vid, kind="truck"):
    """Game days until its last passed inspection stops counting (1 or more), or None when there is none that still counts."""
    last, t = last_done(vid, kind), row(kind, vid)
    left = (last - t["game_age"]) / gametime.DAY + interval_days() if last is not None else 0
    return max(1, math.ceil(left)) if left > 0 else None


def status(t, now=None, kind="truck"):
    """{'days': game days left (negative = overdue), 'when': that in words, 'state': 'ok'|'soon'|'overdue'} or None when the
    rule is off or it isn't one the company keeps (sold, returned, lent for a quick job)."""
    iv = interval_days()
    if iv <= 0 or not kept(kind, t):
        return None
    since = last_done(t["id"], kind)
    days = iv - (t["game_age"] - (t["insp_from"] if since is None else since)) / gametime.DAY
    state = "overdue" if days < 0 else "soon" if days <= SOON_DAYS else "ok"
    days = math.floor(days)
    return {"days": days, "when": gametime.when(days), "state": state}


def overdue(vid, now=None, kind="truck"):
    if not vid:
        return False
    s = status(row(kind, vid), now, kind)
    return bool(s and s["state"] == "overdue")


def fine():
    return max(0.0, db.setting_f("inspection_overdue_fine", 500))


# ------------------------------------------------------------------------------------------------ having one done
def price(kind):
    if kind == "trailer":
        return round(max(0.0, db.setting_f("trailer_inspection_price", 75)), 2)
    from . import maint_schedule
    return maint_schedule.price(None, "inspection")


def payer(kind, t):
    """The id of the driver who pays for this one's inspection and registration, or None when the company does."""
    if not t or db.setting("registration_driver_pays", "1") == "0":
        return None
    return db.val("SELECT id FROM users WHERE id=? AND status='active'",
                  (t.get("assigned_user_id" if kind == "truck" else "wear_user") or 0,), None)


def cant_pay(kind, t, fee, what):
    """Why the fee can't be paid (a sentence starting with what), or None when it can."""
    from . import bank, creditcard, economy, reports, savings
    who = payer(kind, t)
    if not fee:
        return None
    if who is None:
        return f"{what} costs {reports.money_txt(fee)}, more than the company has." if economy.balance() + 0.001 < fee else None
    have = bank.balance(who) + max(0.0, savings.balance(who))
    if have + 0.001 >= fee or creditcard.can(who, fee, "vehicle"):
        return None
    return f"{what} costs {reports.money_txt(fee)}, more than {economy.user_name(who)} has in their bank account and savings."


def charge(kind, t, fee, what, by):
    """Take the fee for "inspection" or "registration" from whoever pays. Call with bank.lock held, after cant_pay."""
    from . import creditcard, economy, reports, savings
    who = payer(kind, t)
    text = f"{what.capitalize()} of the {label(kind, t)}" + (" trailer" if kind == "trailer" else "")
    if not fee:
        return
    if who is None:
        economy.post("maintenance" if what == "inspection" else "registration", -fee, text)
        return
    on_card = creditcard.charge(who, fee, "vehicle", text)
    if not on_card:
        savings.cover(who, fee, f"vehicle {what}")
    economy.post(f"vehicle {what}", -fee, text, account="driver", user_id=who)
    if who != by:
        db.notify(who, f"{text}: {reports.money_txt(fee)} {'went on your credit card' if on_card else 'came out of your bank account'}.", "/registration", "info")


def problems(kind, t):
    """What would fail it today: ["tires 31% worn", ...], empty when it would pass."""
    from . import compliance, shop, trailer_wear
    parts = TRUCK_PARTS if kind == "truck" else TRAILER_PARTS
    shown, left = ((shop.wear_pct(t), shop.wear_left(t)) if kind == "truck" else (trailer_wear.game_pct(t), trailer_wear.pct(t)))
    share = left / shown if shown else 0          # the shop's work isn't known part by part: taken off each alike
    out = []
    for col, name in parts:
        worn = (t.get(col) or 0) * share
        if worn >= FAIL_AT - 1e-9:
            out.append(f"{name} {worn * 100:.0f}% worn")
    if kind == "truck":
        for d in compliance.open_defects(t["id"])[:3]:
            out.append(f"defects not repaired: {(d['defects'] or '')[:60]}")
    return out


def inspect(kind, vid, uid, now=None):
    """Have a truck or trailer inspected and pay for it. Returns (True passed / False failed / None not done, message)."""
    from . import bank, economy, maint_schedule, reports
    now = now or time.time()
    t = row(kind, vid)
    if not kept(kind, t):
        return None, f"That {kind} isn't one the company keeps."
    name = label(kind, t)
    if db.val(f"SELECT 1 FROM repair_queue WHERE {kind}_id=? AND status IN ('queued','working')", (vid,)):  # nosec B608  # 'truck' or 'trailer'
        return None, f"The {name} is in the Repair Shop. Have it inspected when it's done."
    with bank.lock:
        fee = price(kind)
        short = cant_pay(kind, t, fee, f"The {name}'s inspection")
        if short:
            return None, short
        who = payer(kind, t)
        if kind == "truck":
            bad = maint_schedule.record(vid, "inspection", "", uid)["failed"]
        else:
            bad = problems(kind, t)
            db.insert("maintenance", trailer_id=vid, kind=FAILED if bad else "inspection", cost=0 if who else fee,
                      driver_paid=fee if who else 0,
                      notes=("Failed: " + "; ".join(bad))[:500] if bad else "", user_id=uid, created_at=now, game_age=t["game_age"])
            charge(kind, t, fee, "inspection", uid)
    db.audit(uid, "inspection", f"{kind} #{vid} {'failed' if bad else 'passed'}")
    paid = f" {reports.money_txt(fee)} paid by {economy.user_name(who) if who else 'the company'}." if fee else ""
    if bad:
        return False, f"The {name} failed its inspection: {'; '.join(bad)}. Repair it, then have it inspected again.{paid}"
    return True, f"The {name} passed its inspection.{paid}"
