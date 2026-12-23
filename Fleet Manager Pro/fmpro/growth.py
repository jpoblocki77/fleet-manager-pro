"""Shared helpers for the ways the company spends its money on growing: training, marketing, sponsorships, office and
truck upgrades, fuel contracts, driver perks, investments and the emergency reserve.

The save game: everything these features charge or pay is Fleet Manager Pro's own money, which the game never sees, so
the ledger categories are kept on top of a linked save (savemoney KEPT) and settled into it from the Save game page.
"""
import time

from . import db

MAKE_UP = 8                 # at most this many missed weeks are charged at once (the PC was off for a while)


def cur():
    return db.setting("currency", "$") or "$"


def post(category, amount, description, now=None, account="company", user_id=None, job_id=None):
    """A ledger line at a given time (economy.post always uses now)."""
    amount = round(float(amount or 0), 2)
    if not amount:
        return None
    return db.insert("ledger", account=account, user_id=user_id, category=category, amount=amount,
                     description=description, job_id=job_id, created_at=now or time.time())


def drivers():
    """Every active member who drives for the company."""
    return db.q("SELECT id, display_name, role, created_at FROM users WHERE status='active' AND "
                "username!='former-drivers' ORDER BY display_name COLLATE NOCASE")


def weeks_due(key, now=None):
    """The paydays that passed since the last run under this key, oldest first (at most MAKE_UP). The first run only
    remembers the latest payday, so nothing is charged for the time before a feature was used."""
    from . import bank
    now = now or time.time()
    cut = bank.last_payday(now)
    last = db.setting(key, "")
    if not last:
        db.set_setting(key, str(cut))
        return []
    try:
        week = float(last)
    except ValueError:
        week = cut
    out = []
    while week < cut and len(out) < MAKE_UP:
        week = bank.next_payday(week + 60)
        if week > cut:
            break
        out.append(week)
    db.set_setting(key, str(cut))
    return out


def admins():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status='active'")]


def notify_admins(text, link, kind="info"):
    for uid in admins():
        db.notify(uid, text, link, kind)


def company_cash():
    from . import economy
    return economy.balance("company")
