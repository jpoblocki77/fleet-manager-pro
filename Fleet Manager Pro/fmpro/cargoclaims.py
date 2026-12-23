"""Cargo damage claims: past a damage threshold the customer bills the company for the damaged goods, on top of what
the game already took off the pay.

Settings: cargo_claim_pct (the damage %, from which a claim is made; 0 = off), cargo_claim_x (the claim is the load's
offered pay x damage x this, default 1) and cargo_claim_driver_pct (the driver's share of a claim, charged to their
bank account like a fine; 0 = the company pays it all). One claim per load (cargo_claims.job_id is unique). The company
part is booked as "cargo claim" and the driver's part on their own account under the same category.
"""
import logging
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS cargo_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL UNIQUE, user_id INTEGER, damage REAL NOT NULL,
    amount REAL NOT NULL, driver_share REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def threshold():
    return max(0.0, db.setting_f("cargo_claim_pct", 0))


def quote(job):
    """(claim, driver share) this load would bring: (0, 0) when claims are off or the damage is under the threshold."""
    th = threshold()
    dmg = float(job.get("cargo_damage") or 0)
    offered = float(job.get("income") or job.get("revenue") or 0)
    if th <= 0 or dmg <= 0 or dmg * 100 < th or offered <= 0:
        return 0.0, 0.0
    amount = round(offered * min(dmg, 1.0) * max(0.0, db.setting_f("cargo_claim_x", 1)), 2)
    if amount <= 0:
        return 0.0, 0.0
    from . import bank
    pct = min(100.0, max(0.0, db.setting_f("cargo_claim_driver_pct", 0)))
    share = round(amount * pct / 100, 2) if bank.driver_pays(job["user_id"]) else 0.0
    return amount, share


def on_delivery(job):
    """Book the claim for a delivered load. Returns what the company itself pays (for the load's profit)."""
    if db.val("SELECT 1 FROM cargo_claims WHERE job_id=?", (job["id"],)):
        return 0.0
    amount, share = quote(job)
    if not amount:
        return 0.0
    from . import economy
    cur = db.setting("currency", "$")
    what = f"{job.get('cargo') or 'cargo'}, {float(job['cargo_damage']) * 100:.0f}% damaged"
    db.insert("cargo_claims", job_id=job["id"], user_id=job["user_id"], damage=float(job["cargo_damage"]),
              amount=amount, driver_share=share, created_at=time.time())
    try:
        from . import companyrep
        companyrep.on_claim(job, amount)                # 2.2.22: claims lower the delivery reputation
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("reputation update failed for the claim on job #%s", job["id"])
    company = round(amount - share, 2)
    if company:
        economy.post("cargo claim", -company, f"Cargo claim job #{job['id']} ({what})", job_id=job["id"])
    if share:
        economy.post("cargo claim", -share, f"Your share of the cargo claim for job #{job['id']} ({what})",
                     account="driver", user_id=job["user_id"], job_id=job["id"])
    db.notify(job["user_id"], f"The customer claimed {cur}{amount:,.2f} for damaged cargo on job #{job['id']}"
              + (f"; {cur}{share:,.2f} comes out of your bank account." if share else "."), f"/jobs/{job['id']}", "warn")
    from . import growth
    for uid in growth.admins():
        if uid != job["user_id"]:
            db.notify(uid, f"Cargo claim: {cur}{amount:,.2f} for job #{job['id']} ({what}).", f"/jobs/{job['id']}", "warn")
    return company


def for_job(job_id):
    return db.one("SELECT * FROM cargo_claims WHERE job_id=?", (job_id,))
