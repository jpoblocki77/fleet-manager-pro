"""Customer contracts: a company you haul for a lot offers a standing deal.

A customer you've hauled for at least twice in the last 60 days (loads from them or to them) offers a contract:
so many loads a week for 4 or 8 weeks. Every load for them that arrives on time with at most 2% cargo damage earns a
bonus on top of the freight (10-20% of what it paid); at the end of each contract week, every load short of the
weekly number costs a penalty. Offers stay open for 7 days. Ending a contract early costs one full week's penalties.

Best Next Load adds the bonus to jobs in your save that are for a customer you have a contract with.

Reputation: every company the company hauls from or to has a reputation with it, 0 to 100, starting at 50. A load that
arrives on time and damage-free raises it (+2); a late one or a damaged one lowers it (-5 each). Poor (below 30): that
customer offers no contracts. Good (60+): +3% on its contracts' bonus. Trusted (80+): +6%, always 8-week contracts,
and it offers the lane again as soon as a contract finishes. Shown on Customer Contracts, the Dispatch Board and Best
Next Load.

Renewal: in a contract's last week the customer offers to renew it. The new bonus depends on how reliable you were
with them: the share of loads on time and clean, minus 2 points for every week you fell short. Accept it, counter
once (they agree when the ask is at most their offer plus their standing's bonus, at least 2 points), or walk away.
A renewal accepted runs on from the day the old contract finishes. A week short also costs reputation (-3).
"""
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, perms
from .auth import game_sql, login_required, user

log = logging.getLogger(__name__)
bp = Blueprint("customers", __name__)

DAY = 86400
WEEK = 7 * DAY
HISTORY_DAYS = 60
MIN_LOADS = 2              # loads in the last 60 days before a customer offers a contract
OFFER_DAYS = 7
MAX_OFFERS = 3
MAX_ACTIVE = 5
CLEAN_DAMAGE = 0.02        # at most 2% cargo damage counts as damage-free
SIDES = {"from": "loads from them", "to": "loads to them", "either": "loads from or to them"}
REP_START, REP_CLEAN, REP_LATE, REP_DAMAGED = 50, 2, -5, -5
REP_MISSED = -3            # a contract week that ended short
RENEW_MIN, RENEW_MAX = 5, 30
# (from score, key, name, contract bonus added)
TIERS = [(80, "trusted", "Trusted", 6), (60, "good", "Good", 3), (30, "fair", "Fair", 0), (0, "poor", "Poor", 0)]

SCHEMA = """
CREATE TABLE IF NOT EXISTS customer_rep (
    game TEXT NOT NULL, company TEXT NOT NULL COLLATE NOCASE, score INTEGER NOT NULL DEFAULT 50,
    loads INTEGER NOT NULL DEFAULT 0, late INTEGER NOT NULL DEFAULT 0, damaged INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL, PRIMARY KEY (game, company));
CREATE TABLE IF NOT EXISTS customer_rep_jobs (job_id INTEGER PRIMARY KEY);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def tier(score):
    """{key, name, bonus, score} for a reputation score."""
    for low, key, name, bonus in TIERS:
        if score >= low:
            return {"key": key, "name": name, "bonus": bonus, "score": int(score)}
    return {"key": "poor", "name": "Poor", "bonus": 0, "score": int(score)}


def reputation(game, company):
    return tier(db.val("SELECT score FROM customer_rep WHERE game=? AND company=?", (game or "ats", company or ""),
                       REP_START))


def reps(game=None):
    """{(game, company lower): tier + loads, late, damaged} for every customer with a reputation (one game, or all)."""
    rows = db.q("SELECT * FROM customer_rep" + (" WHERE game=?" if game else ""), (game,) if game else ())  # nosec B608  # fixed fragment, ? placeholder
    return {(r["game"], r["company"].lower()): dict(tier(r["score"]), loads=r["loads"], late=r["late"],
                                                       damaged=r["damaged"]) for r in rows}


def rep_of(table, game, company):
    """The tier for a company out of reps(), or None when there's no history with it."""
    return table.get((game or "ats", (company or "").lower())) if company else None


def rate(job, now=None):
    """A delivered load moves its shipper's and receiver's reputation. Each load counts once."""
    from .ops import _timing
    now = now or time.time()
    if not job.get("id") or db.val("SELECT 1 FROM customer_rep_jobs WHERE job_id=?", (job["id"],)):
        return
    db.ex("INSERT OR IGNORE INTO customer_rep_jobs(job_id) VALUES (?)", (job["id"],))
    late = _timing(job)[0] == "late"
    damaged = (job.get("cargo_damage") or 0) > CLEAN_DAMAGE
    delta = REP_CLEAN if not (late or damaged) else (REP_LATE if late else 0) + (REP_DAMAGED if damaged else 0)
    game = job.get("game") or "ats"
    seen = set()
    for co in (job.get("source_company"), job.get("destination_company")):
        if not co or co.lower() in seen:
            continue
        seen.add(co.lower())
        db.ex("INSERT INTO customer_rep(game, company, score, loads, late, damaged, updated_at) VALUES (?,?,?,1,?,?,?) "
              "ON CONFLICT(game, company) DO UPDATE SET score=MAX(0, MIN(100, score + ?)), loads=loads+1, "
              "late=late+excluded.late, damaged=damaged+excluded.damaged, updated_at=excluded.updated_at",
              (game, co, max(0, min(100, REP_START + delta)), int(late), int(damaged), now, delta))


def _match_sql(side):
    if side == "from":
        return "source_company=? COLLATE NOCASE"
    if side == "to":
        return "destination_company=? COLLATE NOCASE"
    return "(source_company=? COLLATE NOCASE OR destination_company=? COLLATE NOCASE)"


def _matches(deal, job):
    co = (deal["company"] or "").lower()
    src, dst = (job.get("source_company") or "").lower(), (job.get("destination_company") or "").lower()
    if (job.get("game") or "ats") != deal["game"]:
        return False
    if deal["side"] == "from":
        hit = src == co
    elif deal["side"] == "to":
        hit = dst == co
    else:
        hit = co in (src, dst)
    return hit and (not deal["cargo"] or (job.get("cargo") or "").lower() == deal["cargo"].lower())


# ------------------------------------------------------------------------------------------- offers
def make_offers(now=None):
    """New offers from the customers you haul for most, up to MAX_OFFERS open at a time. Old offers expire."""
    now = now or time.time()
    db.ex("UPDATE customer_deals SET status='expired', ended_at=? WHERE status='offer' AND offered_at < ?",
          (now, now - OFFER_DAYS * DAY))
    open_ = db.val("SELECT COUNT(*) FROM customer_deals WHERE status='offer'", (), 0)
    from . import companyrep
    most = companyrep.max_offers(MAX_OFFERS)      # the company's delivery reputation: more offers, or just one
    if open_ >= most:
        return 0
    table = reps()
    taken = {(r["game"], r["company"].lower()) for r in db.q(
        "SELECT game, company, status FROM customer_deals WHERE status IN ('offer','active') OR "
        "(status IN ('declined','expired','ended','done') AND COALESCE(ended_at, offered_at) >= ?)", (now - 14 * DAY,))
        if not (r["status"] == "done" and (rep_of(table, r["game"], r["company"]) or {}).get("key") == "trusted")}
    since = now - HISTORY_DAYS * DAY
    rows = db.q("""SELECT game, co, side, COUNT(*) n, SUM(rev) rev FROM (
                     SELECT game, source_company co, 'from' side, COALESCE(NULLIF(revenue,0), income, 0) rev FROM jobs
                       WHERE status='delivered' AND source_company!='' AND COALESCE(finished_at, started_at) >= ?
                     UNION ALL
                     SELECT game, destination_company co, 'to' side, COALESCE(NULLIF(revenue,0), income, 0) rev FROM jobs
                       WHERE status='delivered' AND destination_company!='' AND COALESCE(finished_at, started_at) >= ?)
                   GROUP BY game, co COLLATE NOCASE HAVING COUNT(*) >= ? ORDER BY SUM(rev) DESC""",
                (since, since, MIN_LOADS))
    made = 0
    for r in rows:
        if open_ + made >= most:
            break
        game = r["game"] or "ats"
        if (game, r["co"].lower()) in taken:
            continue
        t = rep_of(table, game, r["co"]) or tier(REP_START)
        if t["key"] == "poor":                  # a customer you've let down doesn't offer a contract
            continue
        sides = {s["side"] for s in db.q(
            "SELECT DISTINCT CASE WHEN source_company=? COLLATE NOCASE THEN 'from' ELSE 'to' END side FROM jobs "
            "WHERE status='delivered' AND (source_company=? COLLATE NOCASE OR destination_company=? COLLATE NOCASE) "
            "AND COALESCE(finished_at, started_at) >= ?", (r["co"], r["co"], r["co"], since))}
        side = sides.pop() if len(sides) == 1 else "either"
        per_week = r["n"] / (HISTORY_DAYS / 7)
        loads = max(1, min(5, round(per_week * 1.2 + 0.5)))
        avg = (r["rev"] or 0) / r["n"]
        bonus = max(5, 10 + (5 if loads >= 3 else 0) + (5 if r["n"] >= 8 else 0) + t["bonus"] + companyrep.offer_bonus(game))
        penalty = max(500, round(avg * 0.25 / 100) * 100)
        weeks = 12 if t["key"] == "trusted" and r["n"] >= 10 else 8 if r["n"] >= 6 or t["key"] == "trusted" else 4
        db.insert("customer_deals", game=game, company=r["co"], side=side, loads_per_week=loads, weeks=weeks,
                  bonus_pct=bonus, penalty=penalty, status="offer", offered_at=now, created_at=now)
        taken.add((game, r["co"].lower()))
        made += 1
    return made


def accept(deal_id, now=None):
    now = now or time.time()
    d = db.one("SELECT * FROM customer_deals WHERE id=? AND status='offer'", (deal_id,))
    if not d:
        return "That offer isn't open any more."
    if db.val("SELECT COUNT(*) FROM customer_deals WHERE status='active'", (), 0) >= MAX_ACTIVE:
        return f"You already have {MAX_ACTIVE} customer contracts running."
    db.update("customer_deals", deal_id, status="active", started_at=now, week_start=now, week_no=0, loads_this_week=0)
    return None


def end_early(deal_id, now=None):
    """Ending a running contract early costs one full week's penalties. Returns what it cost, or None."""
    from .economy import post
    now = now or time.time()
    d = db.one("SELECT * FROM customer_deals WHERE id=? AND status='active'", (deal_id,))
    if not d:
        return None
    fee = round(d["penalty"] * d["loads_per_week"], 2)
    post("customer penalty", -fee, f"Customer contract #{deal_id} with {d['company']} ended early")
    db.update("customer_deals", deal_id, status="ended", ended_at=now, penalties=round((d["penalties"] or 0) + fee, 2))
    return fee


# ------------------------------------------------------------------------------------------- loads and weeks
def count_job(job, now=None):
    """A delivered load: if it's for a customer with a running contract, count it and pay the bonus when it was on
    time and damage-free. Returns the bonus paid (0 when none). Each load counts once."""
    from .economy import post
    from .ops import _timing
    now = now or time.time()
    if db.val("SELECT 1 FROM customer_loads WHERE job_id=?", (job["id"],)):
        return 0.0
    deal = next((d for d in db.q("SELECT * FROM customer_deals WHERE status='active' ORDER BY id") if _matches(d, job)), None)
    if not deal:
        return 0.0
    on_time = _timing(job)[0] != "late"
    clean = on_time and (job.get("cargo_damage") or 0) <= CLEAN_DAMAGE
    revenue = job.get("revenue") or job.get("income") or 0
    bonus = round(revenue * deal["bonus_pct"] / 100, 2) if clean else 0.0
    db.insert("customer_loads", deal_id=deal["id"], job_id=job["id"], clean=1 if clean else 0, late=0 if on_time else 1,
              bonus=bonus, created_at=now)
    db.update("customer_deals", deal["id"], loads_this_week=(deal["loads_this_week"] or 0) + 1,
              loads_total=(deal["loads_total"] or 0) + 1, clean_total=(deal["clean_total"] or 0) + (1 if clean else 0),
              bonus_paid=round((deal["bonus_paid"] or 0) + bonus, 2))
    if bonus:
        post("customer bonus", bonus, f"{deal['company']} contract #{deal['id']}: on time, damage-free", job_id=job["id"])
    return bonus


def process(now=None):
    """Close each contract week that has ended: a penalty for every load short of the weekly number."""
    from .economy import post
    now = now or time.time()
    for d in db.q("SELECT * FROM customer_deals WHERE status='active' AND week_start + ? <= ?", (WEEK, now)):
        start, week, done, pen, total = d["week_start"], d["week_no"], d["loads_this_week"] or 0, d["penalties"] or 0, 0.0
        missed = d.get("missed_weeks") or 0
        status = "active"
        while start + WEEK <= now and status == "active":
            short = max(0, d["loads_per_week"] - done)
            if short:
                missed += 1
                _bump_rep(d["game"], d["company"], REP_MISSED, now)
                fee = round(short * d["penalty"], 2)
                post("customer penalty", -fee, f"Customer contract #{d['id']} with {d['company']}: week {week + 1}, "
                                               f"{short} load{'s' if short != 1 else ''} short")
                pen += fee
                total += fee
            week, start, done = week + 1, start + WEEK, 0
            if week >= d["weeks"]:
                status = "done"
        db.update("customer_deals", d["id"], week_start=start, week_no=week, loads_this_week=done,
                  penalties=round(pen, 2), status=status, ended_at=start if status == "done" else None, missed_weeks=missed)
        if status == "done" and d.get("renewal") == "accepted":
            _start_renewal(dict(d, missed_weeks=missed), start, now)
        if status == "done":
            for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
                db.notify(m["id"], f"The contract with {d['company']} has finished: {d['loads_total'] or 0} loads, "
                                   f"bonuses {d['bonus_paid'] or 0:,.0f}, penalties {pen:,.0f}.", "/customers", "info")
    for d in db.q("SELECT * FROM customer_deals WHERE status='active' AND COALESCE(renewal,'')='' AND week_no >= weeks - 1"):
        offer_renewal(d, now)
    make_offers(now)


# ------------------------------------------------------------------------------------------- renewals
def _bump_rep(game, company, delta, now):
    db.ex("INSERT INTO customer_rep(game, company, score, loads, late, damaged, updated_at) VALUES (?,?,?,0,0,0,?) "
          "ON CONFLICT(game, company) DO UPDATE SET score=MAX(0, MIN(100, score + ?)), updated_at=excluded.updated_at",
          (game or "ats", company, max(0, min(100, REP_START + delta)), now, delta))


def renewal_terms(d):
    """(bonus %, weeks) the customer offers to renew at: the old bonus moved by how reliable you were with them."""
    loads = d.get("loads_total") or 0
    clean_rate = (d.get("clean_total") or 0) / loads if loads else 0.5
    t = reputation(d["game"], d["company"])
    pct = d["bonus_pct"] + round((clean_rate - 0.8) * 10) - 2 * (d.get("missed_weeks") or 0)
    pct = max(RENEW_MIN, min(RENEW_MAX, pct))
    weeks = 12 if t["key"] == "trusted" else d["weeks"]
    return float(pct), int(weeks)


def offer_renewal(d, now=None):
    """The customer's renewal offer, made once in a contract's last week. Poor standing: no renewal."""
    if d.get("renewal") or d["status"] != "active":
        return False
    if reputation(d["game"], d["company"])["key"] == "poor":
        db.update("customer_deals", d["id"], renewal="refused")
        return False
    pct, weeks = renewal_terms(d)
    db.update("customer_deals", d["id"], renewal="offered", renew_bonus_pct=pct, renew_weeks=weeks, renew_counters=0)
    for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
        db.notify(m["id"], f"{d['company']} offers to renew its contract for {weeks} weeks at +{pct:g}%. "
                           "Accept, counter or walk away before it ends.", "/customers#cc-active", "info")
    return True


def respond_renewal(deal_id, action, ask=None):
    """accept / counter (with ask, in %) / walk. Returns (ok, message)."""
    d = db.one("SELECT * FROM customer_deals WHERE id=? AND status='active'", (deal_id,))
    if not d or d.get("renewal") not in ("offered", "countered"):
        return False, "There's no renewal offer open on that contract."
    if action == "accept":
        db.update("customer_deals", deal_id, renewal="accepted")
        return True, f"Renewal agreed: {d['renew_weeks']} more weeks at +{d['renew_bonus_pct']:g}% from when this one ends."
    if action == "walk":
        db.update("customer_deals", deal_id, renewal="walked")
        return True, f"You told {d['company']} you won't renew. The contract runs to its end."
    if action == "counter":
        if (d.get("renew_counters") or 0) >= 1:
            return False, "You've already countered once. Accept their offer or walk away."
        try:
            ask = float(ask)
        except (TypeError, ValueError):
            return False, "Give the bonus you want, in %."
        if not RENEW_MIN <= ask <= RENEW_MAX:
            return False, f"Ask between {RENEW_MIN}% and {RENEW_MAX}%."
        room = max(2, reputation(d["game"], d["company"])["bonus"])
        if ask <= d["renew_bonus_pct"] + room:
            db.update("customer_deals", deal_id, renewal="accepted", renew_bonus_pct=round(ask, 1), renew_counters=1)
            return True, f"{d['company']} agrees: +{ask:g}% for {d['renew_weeks']} more weeks."
        db.update("customer_deals", deal_id, renewal="countered", renew_counters=1)
        return True, f"{d['company']} holds at +{d['renew_bonus_pct']:g}%. Accept it or walk away."
    return False, "Unknown answer."


def _start_renewal(d, start, now):
    db.insert("customer_deals", game=d["game"], company=d["company"], side=d["side"], cargo=d["cargo"] or "",
              loads_per_week=d["loads_per_week"], weeks=d["renew_weeks"] or d["weeks"], bonus_pct=d["renew_bonus_pct"],
              penalty=d["penalty"], status="active", week_start=start, week_no=0, loads_this_week=0,
              offered_at=now, started_at=start, created_at=now, renew_of=d["id"])


def due_this_week(game=None):
    """Running contracts with loads still owed this week, the soonest week end first."""
    rows = db.q("SELECT * FROM customer_deals WHERE status='active'" + (" AND game=?" if game else "") +  # nosec B608  # fixed fragment, ? placeholder
                " ORDER BY week_start", (game,) if game else ())
    out = []
    for d in rows:
        d["left"] = max(0, d["loads_per_week"] - (d["loads_this_week"] or 0))
        d["week_ends"] = d["week_start"] + WEEK
        d["side_text"] = SIDES.get(d["side"], SIDES["either"])
        out.append(d)
    return out


def running(game):
    """The running contracts in a game (for Best Next Load)."""
    return db.q("SELECT * FROM customer_deals WHERE status='active' AND game=?", (game,))


def bonus_for(deals, from_company, to_company, cargo):
    """The running contract a save job would count for, or None."""
    job = {"source_company": from_company, "destination_company": to_company, "cargo": cargo}
    return next((d for d in deals if _matches(d, dict(job, game=d["game"]))), None)


# ------------------------------------------------------------------------------------------- page
@bp.route("/customers")
@login_required
def page():
    if perms.has("loads"):
        make_offers()
    gw, ga = game_sql()                # ATS only / ETS2 only in the top bar: just that game's customers
    dw, _ = game_sql("d.game")
    deals = db.q("SELECT * FROM customer_deals WHERE status IN ('offer','active')" + gw + " ORDER BY status='offer', id",
                 ga)  # nosec B608  # game_sql() is a fixed fragment
    now = time.time()
    for d in deals:
        if d["status"] == "active":
            d["week_ends"] = d["week_start"] + WEEK
            d["left"] = max(0, d["loads_per_week"] - (d["loads_this_week"] or 0))
        else:
            d["expires"] = d["offered_at"] + OFFER_DAYS * DAY
        d["side_text"] = SIDES.get(d["side"], SIDES["either"])
    table = reps()
    for d in deals:
        d["rep"] = rep_of(table, d["game"], d["company"]) or tier(REP_START)
    rep_rows = db.q("SELECT * FROM customer_rep WHERE 1=1" + gw +
                    " ORDER BY score DESC, loads DESC, company COLLATE NOCASE LIMIT 50", ga)  # nosec B608
    for r in rep_rows:
        r["tier"] = tier(r["score"])
    past = db.q("SELECT * FROM customer_deals WHERE status IN ('done','ended')" + gw + " ORDER BY ended_at DESC LIMIT 20",
                ga)  # nosec B608
    loads = db.q("""SELECT l.*, j.source_city, j.destination_city, j.cargo, j.finished_at, d.company FROM customer_loads l
                    JOIN jobs j ON j.id=l.job_id JOIN customer_deals d ON d.id=l.deal_id WHERE 1=1""" + dw +
                " ORDER BY l.created_at DESC LIMIT 20", ga)  # nosec B608
    return render_template("customers.html", deals=deals, past=past, loads=loads, now=now, sides=SIDES, renew_max=RENEW_MAX,
                           clean=CLEAN_DAMAGE, max_active=MAX_ACTIVE,
                           reps=rep_rows)


@bp.route("/customers/<int:did>/accept", methods=["POST"])
@login_required(role="admin")
def accept_view(did):
    err = accept(did)
    d = db.one("SELECT company FROM customer_deals WHERE id=?", (did,))
    if err:
        flash(err, "error")
    else:
        db.audit(user()["id"], "customer contract", f"#{did} with {d['company']} accepted")
        flash(f"Contract with {d['company']} signed. Its first week starts now.", "success")
    return redirect(url_for("customers.page"))


@bp.route("/customers/<int:did>/renew", methods=["POST"])
@login_required
def renew_view(did):
    if not perms.has("loads"):
        return "Forbidden", 403
    action = request.form.get("action", "")
    ok, msg = respond_renewal(did, action, request.form.get("ask"))
    if ok:
        db.audit(user()["id"], "customer contract", f"#{did} renewal: {action}")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("customers.page") + "#cc-active")


@bp.route("/customers/<int:did>/decline", methods=["POST"])
@login_required(role="admin")
def decline_view(did):
    db.ex("UPDATE customer_deals SET status='declined', ended_at=? WHERE id=? AND status='offer'", (time.time(), did))
    flash("Offer declined.", "success")
    return redirect(url_for("customers.page"))


@bp.route("/customers/<int:did>/end", methods=["POST"])
@login_required(role="owner")
def end_view(did):
    fee = end_early(did)
    if fee is None:
        flash("That contract isn't running.", "error")
    else:
        cur = db.setting("currency", "$") or "$"
        db.audit(user()["id"], "customer contract", f"#{did} ended early, {fee:.2f}")
        flash(f"Contract ended. Ending early cost {cur}{fee:,.2f}.", "success")
    return redirect(url_for("customers.page"))
