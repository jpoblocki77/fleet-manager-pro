"""Closing a dispatch contract by hand, and the warning when a load is too light for one.

A contract normally closes itself: the tracker links the load at pickup and economy.settle_job() pays the bonus at the
delivery. When that link was missed (a minimum weight set too high, the app off at pickup), Complete on the Dispatch
page used to close the contract without paying. It now finds the delivery and pays the bonus, once."""
import time

from . import db, economy, units


def paid(contract_id):
    """Whether this contract's bonus is already in the ledger."""
    return bool(db.val("SELECT 1 FROM ledger WHERE category='contract bonus' AND description LIKE ? LIMIT 1",
                       (f"Contract #{int(contract_id)} bonus%",)))


def delivery_for(c):
    """The first unclaimed delivery that did this contract's work after it was posted, or None. The minimum weight is
    left out on purpose: a dispatcher who completes the contract by hand accepts the load as it was."""
    return db.one("SELECT * FROM jobs WHERE status IN ('delivered','pending_review') AND contract_id IS NULL "
                  "AND COALESCE(game,'ats')=? AND started_at>=? AND (? IS NULL OR user_id=?) "
                  "AND destination_city=? COLLATE NOCASE AND (?='' OR source_city=? COLLATE NOCASE) "
                  "AND (?='' OR cargo=? COLLATE NOCASE OR (?!='' AND cargo_id=?)) "
                  "AND (?='' OR source_company=? COLLATE NOCASE) AND (?='' OR destination_company=? COLLATE NOCASE) "
                  "AND NOT EXISTS (SELECT 1 FROM ledger l WHERE l.job_id=jobs.id AND l.category='contract bonus') "
                  "ORDER BY started_at, id LIMIT 1",
                  (c["game"] or "ats", c["created_at"], c["assigned_user_id"], c["assigned_user_id"],
                   c["destination_city"], *[c["source_city"] or ""] * 2,
                   *[c["cargo"] or ""] * 2, *[c["cargo_id"] or ""] * 2,
                   *[c["source_company"] or ""] * 2, *[c["destination_company"] or ""] * 2))


def complete(c, by):
    """Close contract ``c`` by hand and pay its bonus if a delivery earned it. Returns (message, kind) for the page."""
    cid, now = c["id"], time.time()
    bonus = round(c["bonus"] or 0, 2)
    money = f"{db.setting('currency', '$')}{bonus:,.2f}"
    linked = db.one("SELECT id, status FROM jobs WHERE id=?", (c["job_id"],)) if c["job_id"] else None
    if linked and linked["status"] not in ("in_progress", "pending_review", "delivered"):
        linked = None                                    # that load was cancelled or abandoned: look for another
    job = None if linked or paid(cid) else delivery_for(c)
    if not job:
        db.update("contracts", cid, status="completed", completed_at=now)
        if paid(cid):
            return f"Contract #{cid} completed. Its bonus was already paid.", "success"
        if linked and linked["status"] != "delivered":
            return f"Contract #{cid} completed. Its bonus is paid when job #{linked['id']} is delivered and approved.", "success"
        if linked or not bonus:
            return f"Contract #{cid} completed.", "success"
        return (f"Contract #{cid} completed, but no matching delivery was found, so its {money} bonus was not paid. "
                "Reopen it if the load is still to be driven."), "warn"
    held = job["status"] == "pending_review"             # settle_job() pays the bonus when a manager approves the job
    extra_xp = 0 if held else max(0, economy.job_xp({**job, "contract_id": cid}) - economy.job_xp(job))
    conn = db.conn()
    with conn:                                           # all of it or none of it
        taken = conn.execute("UPDATE jobs SET contract_id=? WHERE id=? AND contract_id IS NULL AND status=?",
                             (cid, job["id"], job["status"])).rowcount
        if taken:
            conn.execute("UPDATE contracts SET status='completed', completed_at=?, job_id=? WHERE id=?", (now, job["id"], cid))
            if not held and bonus:
                conn.execute("INSERT INTO ledger(account, category, amount, description, job_id, created_at) "
                             "VALUES('company', 'contract bonus', ?, ?, ?, ?)",
                             (bonus, f"Contract #{cid} bonus", job["id"], now))
            if not held:
                conn.execute("UPDATE jobs SET profit=ROUND(COALESCE(profit,0)+?, 2), xp=COALESCE(xp,0)+? WHERE id=?",
                             (bonus, extra_xp, job["id"]))
    if not taken:                                        # a double click, or the job changed in between
        return f"Job #{job['id']} just changed. Check contract #{cid} and try again.", "error"
    if extra_xp:
        economy.add_xp(job["user_id"], extra_xp, f"contract #{cid}, job #{job['id']}")
    db.audit(by, "contract completed by hand", f"#{cid}, job #{job['id']}, bonus {bonus:.2f}" + (" on approval" if held else ""))
    if held:
        return f"Contract #{cid} completed with job #{job['id']}. Its bonus is paid when that job is approved.", "success"
    return f"Contract #{cid} completed with job #{job['id']}" + (f": {money} bonus paid." if bonus else "."), "success"


def too_light(c, job_id, user_id, kg):
    """Tell the driver at pickup that this load would do a contract's work but is under its minimum weight."""
    bonus = f"{db.setting('currency', '$')}{c['bonus'] or 0:,.0f}"
    db.notify(user_id, f"Job #{job_id} is too light for contract #{c['id']}: {units.mass(kg, c['game'])}, and the minimum is "
                       f"{units.mass(c['min_mass_t'] * 1000, c['game'])}. Its {bonus} bonus won't be paid unless a dispatcher "
                       "clicks Done on the contract after the delivery.", "/dispatch", "warn")
