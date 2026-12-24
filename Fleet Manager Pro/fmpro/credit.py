"""The company's credit score: what the bank charges on a new loan, and how much it lends.

A score from 300 to 850, worked out fresh whenever it is shown:

    start                       690   (a new company with no history is "Good")
    profit margin, 90 days      up to +/-100   (margin -50% .. +50% on delivered loads)
    loads with fines, 90 days   up to -100     (the share of loads that picked up a fine)
    missed instalments, 1 year  -60 each, up to -240 (an instalment that left the company account overdrawn)
    loans paid off              +20 each, up to +80
    debt                        up to -100     (what is still owed on loans, against 90 days of revenue)
    overdrawn right now         -50
    bankruptcy                  -120, or -180 when the company closed out, fading to nothing over 104 weeks

The band sets the rate on top of a plan's own rate, and the most a new loan can be. Loans already taken keep their
rate. Fleet Manager Pro's bank loans only: the game's own loans (in your save) aren't scored.
"""
import time

from . import db

DAY = 86400
START = 690
LOW, HIGH = 300, 850
# (lowest score, name, added to the plan's rate in % points, most one new loan can be)
BANDS = [(800, "Excellent", -2.0, 5_000_000), (740, "Very good", -1.0, 3_000_000), (670, "Good", 0.0, 1_500_000),
         (580, "Fair", 2.5, 750_000), (LOW, "Poor", 6.0, 250_000)]
MIN_APR = 1.9
MISSED_POINTS, MISSED_MAX = 60, 240
PAID_POINTS, PAID_MAX = 20, 80


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def band(score):
    """(name, rate change in % points, most one new loan can be) for a score."""
    for low, name, add, limit in BANDS:
        if score >= low:
            return name, add, limit
    return BANDS[-1][1:]


def note_instalment(loan_id, balance_after, now=None):
    """Called after each instalment: one that leaves the company account overdrawn counts as missed."""
    if balance_after < 0:
        db.insert("credit_marks", kind="missed", loan_id=loan_id, amount=round(balance_after, 2),
                  created_at=now or time.time())


def score(now=None, extra_owed=0.0, balance_delta=0.0):
    """{score, band, add, limit, factors: [(code, points, number)], thin} - `thin` when there is no recent history.
    Factor codes: 'start', 'margin' (margin), 'fines' (share of loads), 'missed' (count), 'paid' (count), 'debt'
    (owed / 90-day revenue), 'overdrawn' (balance), 'bankruptcy' (when it was filed). extra_owed and balance_delta score a what-if: a new loan's
    balance owed, and money in or out of the account, without changing anything."""
    now = now or time.time()
    since = now - 90 * DAY
    j = db.one("""SELECT COUNT(*) n, COALESCE(SUM(revenue),0) rev, COALESCE(SUM(profit),0) profit,
                  COALESCE(SUM(CASE WHEN COALESCE(fines,0) > 0 THEN 1 ELSE 0 END),0) fined
                  FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at) >= ?""", (since,))
    factors = [("start", START, None)]
    if j["n"] and j["rev"] > 0:
        margin = j["profit"] / j["rev"]
        factors.append(("margin", round(_clamp(margin, -0.5, 0.5) * 200), margin))
    if j["n"]:
        share = j["fined"] / j["n"]
        factors.append(("fines", -round(share * 100), share))
    missed = db.val("SELECT COUNT(*) FROM credit_marks WHERE kind='missed' AND created_at >= ?", (now - 365 * DAY,), 0)
    if missed:
        factors.append(("missed", -min(MISSED_MAX, missed * MISSED_POINTS), missed))
    paid = db.val("SELECT COUNT(*) FROM loans WHERE status='paid'", (), 0)
    if paid:
        factors.append(("paid", min(PAID_MAX, paid * PAID_POINTS), paid))
    owed = (db.val("SELECT SUM(balance) FROM loans WHERE status='active'", (), 0) or 0) + max(0.0, extra_owed)
    if owed > 0:
        ratio = owed / j["rev"] if j["rev"] > 0 else None
        factors.append(("debt", -round(_clamp(ratio * 40, 0, 100)) if ratio is not None else -100, ratio))
    from .economy import balance
    bal = balance() + balance_delta
    if bal < 0:
        factors.append(("overdrawn", -50, bal))
    from . import bankruptcy
    clean = band(int(_clamp(sum(p for _c, p, _n in factors), LOW, HIGH)))[1]     # the rate change without a bankruptcy
    hit = bankruptcy.credit_hit(now)
    if hit:
        factors.append(("bankruptcy", -hit[0], hit[1]))
    s = int(_clamp(sum(p for _c, p, _n in factors), LOW, HIGH))
    name, add, limit = band(s)
    return {"score": s, "band": name, "add": add, "add_clean": clean, "limit": limit, "factors": factors, "thin": not j["n"]}


def apr(plan_apr, sc=None):
    """A plan's rate for this company today."""
    from . import bankruptcy
    sc = sc if sc is not None else score()
    # the points a bankruptcy adds, or the dearer band it put the company in: whichever is more, never both
    add = max(sc["add"], sc.get("add_clean", sc["add"]) + bankruptcy.extra_apr())
    return round(max(MIN_APR, plan_apr + add), 2)
