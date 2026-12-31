"""Company economy, progression and gamification rules."""
import json
import logging
import math
import threading
import time
import urllib.request

from . import db, units

# ------------------------------------------------------------------ levels & ranks
RANKS = [  # (min level, name, colour)
    (1, "Rookie", "#8a94a6"), (5, "Driver", "#4f7cc4"), (10, "Senior Driver", "#2f9e6f"),
    (20, "Road Captain", "#d9a400"), (35, "Veteran", "#e0662b"), (50, "Elite", "#c8102e"),
    (75, "Legend", "#a020a0"),
]


def level_for(xp):
    return int(math.sqrt(max(0, xp) / 150)) + 1


def xp_for_level(level):
    return int(150 * (level - 1) ** 2)


def rank_for(level):
    r = RANKS[0]
    for row in RANKS:
        if level >= row[0]:
            r = row
    return {"name": r[1], "color": r[2]}


def progress(xp):
    lv = level_for(xp)
    lo, hi = xp_for_level(lv), xp_for_level(lv + 1)
    return {"level": lv, "xp": xp, "next": hi, "pct": round((xp - lo) / max(1, hi - lo) * 100, 1),
            "rank": rank_for(lv)}


def add_xp(user_id, amount, reason="", key=None):
    """key: what the XP is for when the driver's other companies give it too (a load, an achievement), so it counts once."""
    if not amount:
        return
    from . import linked
    amount = linked.earned(user_id, int(amount), key)
    if not amount:
        return
    before = db.val("SELECT xp FROM users WHERE id=?", (user_id,), 0)
    db.ex("UPDATE users SET xp = MAX(0, xp + ?) WHERE id=?", (int(amount), user_id))
    lb, la = level_for(before), level_for(before + amount)
    if la > lb:
        db.notify(user_id, f"Level up! You reached level {la} ({rank_for(la)['name']}).", "/profile", "success")


def load_key(job, what="load"):
    """The same for this load in every company that saw it driven. None for one logged by hand or made by the simulator."""
    if not job.get("game_time_start") or "demo" in (job.get("flags") or ""):
        return None
    return "|".join(str(x) for x in (what, job.get("game") or "ats", job["game_time_start"], job.get("source_city"), job.get("destination_city")))


# ------------------------------------------------------------------ money
def balance(account="company", user_id=None):
    if account == "company":
        return round(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'", (), 0.0), 2)
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account=? AND user_id=?",
                        (account, user_id), 0.0), 2)


def post(category, amount, description="", account="company", user_id=None, job_id=None):
    if not amount:
        return None
    return db.insert("ledger", account=account, user_id=user_id, category=category,
                     amount=round(float(amount), 2), description=description, job_id=job_id,
                     created_at=time.time())


def score_job(job):
    """0-100 driving score: damage, fines, speeding and lateness cost points."""
    s = 100.0
    s -= min(40, job.get("cargo_damage", 0) * 100 * 2)
    s -= min(25, max(0, job.get("truck_wear_end", 0) - job.get("truck_wear_start", 0)) * 100 * 3)
    fines = db.val("SELECT COUNT(*) FROM job_events WHERE job_id=? AND kind='fine'", (job["id"],), 0)
    s -= min(30, fines * 8)
    if job.get("driving_s"):
        s -= min(25, job.get("speeding_s", 0) / job["driving_s"] * 100)
    if job.get("game_time_deadline") and job.get("game_time_end") and job["game_time_end"] > job["game_time_deadline"]:
        s -= 15
    return int(max(0, round(s)))


def job_xp(job):
    km = job.get("driven_km") or job.get("planned_km") or 0
    tonnes = (job.get("cargo_mass") or 0) / 1000
    base = km * db.setting_f("xp_per_km", 1.0) + tonnes * db.setting_f("xp_per_tonne", 2.0)
    mult = 0.5 + (job.get("score", 100) / 100)
    if job.get("special"):
        mult += 0.25
    if job.get("contract_id"):
        mult += 0.2
    from . import buildings, family
    # a dog or a cat along for the ride, and the lounge at their home terminal
    return int(base * mult * (1 + family.xp_pct(job.get("user_id")) / 100) * (1 + buildings.xp_share(job.get("user_id"))))


def _growth_bonuses(job):
    """Extra pay on a delivery from the 2.1.39 features; each books its own ledger line. A failure in one never
    stops the load being paid."""
    import importlib
    total = 0.0
    for name in ("terminals", "tenders", "weather", "market", "worldevents", "companyrep", "emissions"):
        try:
            total += importlib.import_module(f".{name}", __package__).on_delivery(job) or 0
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("%s bonus failed for job #%s", name, job.get("id"))
    return round(total, 2)


def settle_job(job_id):
    """Pay out a delivered job: company income, costs, driver pay, XP, achievements."""
    job = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job:
        return
    cur = db.setting("currency", "$")
    route = f"{job['source_city']} → {job['destination_city']}"
    km = job["driven_km"] or job["planned_km"] or 0
    revenue = job["revenue"] or job["income"] or 0
    from . import bank, fuel_prices
    fuel_cost = round(job["fuel_used"] * fuel_prices.last_paid(job["user_id"], job["game"]), 2)
    from .roles import pay_rate as _role_pay
    pay_rate = _role_pay(job["user_id"])
    driver_pay = round(km * pay_rate + revenue * db.setting_f("driver_commission_pct", 0) / 100, 2)
    from . import owneroperator
    own = owneroperator.active(job["user_id"])
    if own:             # an owner-operator: a share of the load's pay, and their own fuel (paid from their bank account)
        driver_pay = round(revenue * owneroperator.share() / 100, 2)
        fuel_cost = 0

    contract_bonus = 0
    if job["contract_id"]:
        contract_bonus = db.val("SELECT bonus FROM contracts WHERE id=?", (job["contract_id"],), 0)

    # The game pays the offer minus cargo damage (or lateness): book the offer as freight and the
    # deduction as its own expense, so the logbook and Expenses show the money lost to damage.
    offered = job["income"] or 0
    deduction = round(offered - revenue, 2) if job["source"] == "telemetry" and 0 < revenue < offered else 0
    if deduction:
        reason = db.deduction_reason(job)
        post("freight", offered, f"Delivery {route} ({job['cargo']})", job_id=job_id)
        db.insert("ledger", account="company", category=reason, amount=-deduction,
                  description=db._deduction_text(job, reason), job_id=job_id, truck_id=job["truck_id"],
                  driver_id=job["user_id"], created_at=time.time())
        db.update("jobs", job_id, deduction=deduction, deduction_reason=reason)
    else:
        post("freight", revenue, f"Delivery {route} ({job['cargo']})", job_id=job_id)
    if contract_bonus:
        post("contract bonus", contract_bonus, f"Contract #{job['contract_id']} bonus", job_id=job_id)
    from . import customers
    customers.rate(job)                                   # the shipper's and receiver's reputation
    contract_bonus += customers.count_job(job)            # a customer contract's bonus (on time, damage-free)
    from . import brokers, invoices
    invoices.issue_freight(job, revenue)                  # payment terms on: the shipper pays the invoice later
    contract_bonus += brokers.match(job)                  # a broker's load: its premium, invoiced on its terms
    contract_bonus += _growth_bonuses(job)                # terminal bonus, tender rate, hazard pay, market premium, reputation
    from . import perks
    perks.on_delivery(job)                                # a new driver's sign-on bonus, after the first load
    # Fuel is charged to the ledger when the driver actually refuels; fuel_cost here is the
    # job's share of fuel burnt, used for per-job profit only.
    post("driver pay", -driver_pay, f"Driver pay job #{job_id}" + (" (owner-operator share)" if own else ""),
         job_id=job_id)
    bank.earn(job["user_id"], driver_pay, f"Pay for {route}", job_id)      # reaches the driver's bank account on payday
    ot_pay = 0.0
    if not own:                                       # hours past the weekly limit pay more
        from . import overtime
        ot_h, ot_pay = overtime.extra(job, driver_pay)  # nosec B610  # overtime.extra(), not Django
        if ot_pay:
            post("overtime", -ot_pay, f"Overtime job #{job_id} ({ot_h:g} h)", job_id=job_id)
            bank.earn(job["user_id"], ot_pay, f"Overtime for {route} ({ot_h:g} h)", job_id)
    claim = fuel_bonus = 0.0
    try:
        from . import cargoclaims
        claim = cargoclaims.on_delivery(job)          # damage past the threshold: the customer bills the company
    except Exception:  # noqa: BLE001  # never stop a delivery being paid
        logging.getLogger(__name__).exception("cargo claim failed for job #%s", job_id)
    if not own:
        try:
            from . import fuelbonus
            fuel_bonus = fuelbonus.check(job)         # burnt less fuel than the fleet's average
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("fuel bonus failed for job #%s", job_id)

    profit = revenue + contract_bonus - fuel_cost - driver_pay - ot_pay - claim - fuel_bonus - job["tolls"] - (job["fines"] - (job["driver_fines"] or 0)) - job["ferry"] - job["train"]
    score = score_job(job)
    job.update(score=score)
    xp = job_xp(job)
    db.update("jobs", job_id, fuel_cost=fuel_cost, driver_pay=driver_pay, profit=round(profit, 2),
              score=score, xp=xp)
    add_xp(job["user_id"], xp, f"job #{job_id}", key=load_key(job))
    try:
        from . import buildings
        buildings.on_xp(job, xp)
    except Exception:  # noqa: BLE001  # never stop a delivery being paid
        logging.getLogger(__name__).exception("lounge XP failed for job #%s", job_id)
    check_achievements(job["user_id"])
    try:
        from . import streaks
        streaks.on_delivery(job)                         # a long clean run ended / a new company record
    except Exception:  # noqa: BLE001  # a notice must never stop a delivery being paid
        logging.getLogger(__name__).exception("streak check failed for job #%s", job_id)
    try:
        from . import mentors
        mentors.on_delivery(job)                         # XP for a trainee's mentor
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("mentor bonus failed for job #%s", job_id)
    try:
        from . import promotion
        promotion.check(job["user_id"])                  # a trainee who now meets the promotion rules
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("promotion check failed for job #%s", job_id)
    try:
        from . import careers
        careers.check(job["user_id"])                    # a driver who now meets the next career step's goals
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("career check failed for job #%s", job_id)
    try:
        from . import milestones
        milestones.check(job["user_id"])                 # 100th load, 50,000 miles ...
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("milestone check failed for job #%s", job_id)
    try:
        from . import referral
        referral.on_delivery(job["user_id"])             # the bonus for whoever referred this driver
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("referral bonus failed for job #%s", job_id)
    try:
        from . import welcome
        welcome.check(job["user_id"])                    # first load: the welcome checklist may be done
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("welcome checklist failed for job #%s", job_id)
    try:
        from . import accidents
        accidents.on_delivery(job)                       # a rough load: ask the driver for an accident report
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("accident check failed for job #%s", job_id)
    try:
        from . import trips
        trips.on_delivery(job)                           # ticks off a leg of the driver's planned trip
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("trip leg check failed for job #%s", job_id)
    try:
        from . import rivals
        rivals.on_delivery(job)                          # takes market share back from a rival in that region
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("rival share update failed for job #%s", job_id)
    for name in ("scorecard", "roadside"):                # 2.2.07: safe-trip bonus, safety-rating pay
        try:
            import importlib
            importlib.import_module(f"{__package__}.{name}").on_delivery(job)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("%s delivery hook failed for job #%s", name, job_id)
    if job["truck_id"]:
        db.ex("UPDATE trucks SET odometer = MAX(odometer, ?) WHERE id=?", (job["odo_end"] or 0, job["truck_id"]))
        try:
            from . import fleetplus
            fleetplus.check_service(job["truck_id"])       # service due soon / due: tell the Owner, Managers, driver
        except Exception:  # noqa: BLE001  # a reminder must never stop a delivery being paid
            import logging
            logging.getLogger(__name__).exception("service reminder check failed")
    webhook("delivery", f"**{user_name(job['user_id'])}** delivered **{job['cargo']}** "
                        f"{route} — " + units.dist(km, job["game"] or "ats")
                        + f", {cur}{revenue:,.0f}, score {score}")


def _version():
    from . import VERSION
    return VERSION


def user_name(uid):
    return db.val("SELECT display_name FROM users WHERE id=?", (uid,), "Unknown")


# ------------------------------------------------------------------ loans
LOAN_PLANS = {
    "starter": {"label": "Starter (12 weeks, 6.9%)", "name": "Starter", "weeks": 12, "apr": 6.9},
    "standard": {"label": "Standard (26 weeks, 8.9%)", "name": "Standard", "weeks": 26, "apr": 8.9},
    "expansion": {"label": "Expansion (52 weeks, 11.5%)", "name": "Expansion", "weeks": 52, "apr": 11.5},
}
WEEK = 7 * 86400


def take_loan(plan, principal, apr=None):
    """apr: the rate for this company today (credit.apr); the plan's own rate when not given."""
    p = LOAN_PLANS[plan]
    apr = p["apr"] if apr is None else apr
    r = apr / 100 / 52
    n = p["weeks"]
    inst = principal * r / (1 - (1 + r) ** -n) if r > 0 else principal / n
    lid = db.insert("loans", principal=principal, apr=apr, weeks=n, installment=round(inst, 2),
                    balance=round(inst * n, 2), next_due=time.time() + WEEK, created_at=time.time())
    post("loan", principal, f"Bank loan #{lid} ({p['name']}, {n} weeks, {apr:g}%)")
    return lid


def payoff_amount(loan, now=None):
    """What paying a loan off today costs: what's left of the money borrowed, plus interest for the days since the last
    instalment. Interest for the weeks still to come isn't charged (no penalty for paying early), and it is never more
    than the instalments left. Works for company loans and drivers' personal loans."""
    now = now or time.time()
    r = (loan["apr"] or 0) / 100 / 52
    k, inst, principal = loan["payments_made"], loan["installment"], loan["principal"]
    left = principal - inst * k if r <= 0 else principal * (1 + r) ** k - inst * ((1 + r) ** k - 1) / r
    start = max(loan["created_at"], loan["next_due"] - WEEK)       # the last instalment, or the day it was taken
    left *= 1 + r * min(1.0, max(0.0, (now - start) / WEEK))
    return round(max(0.0, min(left, loan["balance"])), 2)


def pay_off_loan(uid, lid):
    """Pay a company loan off today. Returns ("success" | "error" | "info", message)."""
    from . import bank
    with bank.lock:                     # paid off once, even when the button is pressed twice
        loan = db.one("SELECT * FROM loans WHERE id=? AND status='active'", (lid,))
        cur = db.setting("currency", "$")
        if not loan:
            return "info", "That loan is already paid off."
        amount, have = payoff_amount(loan), balance()
        if have < amount:
            return "error", (f"Not enough money to pay off loan #{lid}: it takes {cur}{amount:,.2f} and the company account "
                             f"has {cur}{have:,.2f} ({cur}{amount - have:,.2f} short).")
        saved = round(loan["balance"] - amount, 2)
        post("loan repayment", -amount, f"Loan #{lid} paid off early")
        db.update("loans", lid, balance=0, status="paid")
        db.audit(uid, "loan", f"#{lid} paid off early: {amount:.2f}, {saved:.2f} interest saved")
    return "success", f"Loan #{lid} paid off: {cur}{amount:,.2f}." + (f" Paying early saved {cur}{saved:,.2f} of interest." if saved >= 0.01 else "")


def with_payoff(loans, now=None):
    """Loan rows with `payoff` (today's pay-off amount) and `saves` (interest not charged) added to the active ones."""
    for loan in loans:
        if loan["status"] == "active":
            loan["payoff"] = payoff_amount(loan, now)
            loan["saves"] = round(loan["balance"] - loan["payoff"], 2)
    return loans


def process_loans(now=None):
    now = now or time.time()
    from . import bank
    with bank.lock:                     # never while the same loan is being paid off
        for loan in db.q("SELECT * FROM loans WHERE status='active' AND next_due <= ?", (now,)):
            pay = min(loan["installment"], loan["balance"])
            post("loan repayment", -pay, f"Loan #{loan['id']} instalment {loan['payments_made'] + 1}/{loan['weeks']}")
            bal = round(loan["balance"] - pay, 2)
            db.update("loans", loan["id"], balance=bal, payments_made=loan["payments_made"] + 1,
                      next_due=loan["next_due"] + WEEK, status="paid" if bal <= 0.01 else "active")
            from .credit import note_instalment
            note_instalment(loan["id"], balance(), loan["next_due"])


def process_upkeep(now=None):
    """Weekly garage upkeep (Dispolotse-style running costs)."""
    now = now or time.time()
    last = float(db.setting("last_upkeep", "0") or 0)
    if not last:
        db.set_setting("last_upkeep", now)
        return
    weeks = int((now - last) // WEEK)
    if weeks <= 0:
        return
    total = db.val("SELECT SUM(upkeep_per_week) FROM garages", (), 0) * weeks
    if total:
        post("garage upkeep", -total, f"Garage upkeep ({weeks} week{'s' if weeks > 1 else ''})")
    db.set_setting("last_upkeep", last + weeks * WEEK)


# ------------------------------------------------------------------ achievements
ACHIEVEMENTS = [
    # code, name, description, icon, sql returning a number, threshold
    ("first_job", "First Delivery", "Deliver your first load.", "🚚", "jobs", 1),
    ("jobs_10", "Getting Started", "Deliver 10 loads.", "📦", "jobs", 10),
    ("jobs_50", "Workhorse", "Deliver 50 loads.", "🏗️", "jobs", 50),
    ("jobs_250", "Freight Machine", "Deliver 250 loads.", "🏭", "jobs", 250),
    # {need} is filled in with the threshold in the viewer's units (ATS: mi / lb, ETS2: km / t); thresholds are km / kg
    ("km_1k", "Road Tested", "Drive {need} on jobs.", "🛣️", "km", 1000),
    ("km_10k", "Long Hauler", "Drive {need} on jobs.", "🗺️", "km", 10000),
    ("km_100k", "Million Mile Mindset", "Drive {need} on jobs.", "🌎", "km", 100000),
    ("heavy", "Heavy Hauler", "Deliver a load over {need}.", "🏋️", "max_mass", 30000),
    ("long_haul", "Cross Country", "Complete a single job over {need}.", "🧭", "max_km", 1500),
    ("perfect", "Flawless", "Deliver with a perfect 100 score.", "💎", "perfect", 1),
    ("perfect_10", "Precision Driver", "Ten perfect deliveries.", "🎯", "perfect", 10),
    ("earner", "Big Earner", "Earn {need} in freight revenue.", "💰", "revenue", 1_000_000),
    ("ferry", "Sea Legs", "Take a ferry while on a job.", "⛴️", "ferries", 1),
    ("train", "Rail Rider", "Take a train while on a job.", "🚆", "trains", 1),
    ("special", "Special Transport", "Deliver a special transport job.", "⚠️", "special", 1),
    ("convoy", "Convoy Crew", "Attend a company event.", "🚛", "events", 1),
    ("contract", "Dispatcher's Favourite", "Complete 5 dispatch contracts.", "📋", "contracts", 5),
    ("streak_10", "Clean Run", "Deliver 10 loads in a row with under 1% cargo damage and no fines.", "🧼", "streak_best", 10),
    ("streak_25", "Steady Hands", "Deliver 25 loads in a row with under 1% cargo damage and no fines.", "🤲", "streak_best", 25),
    ("streak_50", "Spotless", "Deliver 50 loads in a row with under 1% cargo damage and no fines.", "✨", "streak_best", 50),
    ("kudos_10", "Team Player", "Get 10 kudos from other members.", "👏", "kudos", 10),
    ("kudos_50", "Crowd Favourite", "Get 50 kudos from other members.", "🙌", "kudos", 50),
    ("dotm_1", "Driver of the Month", "Be voted Driver of the Month.", "🏆", "dotm", 1),
    ("season_1", "Podium Finish", "Finish in the top 3 of a season category.", "🥉", "season_podium", 1),
    ("season_gold", "Season Champion", "Win a season category.", "🥇", "season_gold", 1),
    ("storm_5", "Storm Chaser", "Deliver 5 loads through fog, snow or storms.", "⛈️", "hazard", 5),
    ("relief_3", "Helping Hand", "Deliver 3 relief loads for a world event.", "🚨", "relief", 3),
    ("relief_15", "Lifeline", "Deliver 15 relief loads for world events.", "🛟", "relief", 15),
]


def _metric(uid, m):
    if m == "streak_best":
        from . import streaks
        return streaks.best(uid)
    if m == "kudos":
        return db.val("SELECT COUNT(*) FROM kudos WHERE to_id=?", (uid,), 0) or 0
    if m == "dotm":
        return db.val("SELECT COUNT(*) FROM dotm_winners WHERE user_id=?", (uid,), 0) or 0
    if m == "relief":
        return db.val("SELECT COUNT(*) FROM relief_loads WHERE user_id=? AND done=1", (uid,), 0) or 0
    if m == "hazard":
        return db.val("SELECT COUNT(*) FROM weather_pay WHERE user_id=? AND kind IN ('fog','snow','storm')", (uid,), 0) or 0
    if m in ("season_podium", "season_gold"):
        return db.val("SELECT COUNT(*) FROM season_awards WHERE user_id=?" + (" AND place=1" if m == "season_gold" else ""),  # nosec B608  # fixed fragment
                      (uid,), 0) or 0
    D = "status='delivered' AND user_id=?"
    sql = {
        "jobs": f"SELECT COUNT(*) FROM jobs WHERE {D}",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "km": f"SELECT SUM(driven_km) FROM jobs WHERE {D}",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "max_mass": f"SELECT MAX(cargo_mass) FROM jobs WHERE {D}",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "max_km": f"SELECT MAX(driven_km) FROM jobs WHERE {D}",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "perfect": f"SELECT COUNT(*) FROM jobs WHERE {D} AND score>=100",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "revenue": f"SELECT SUM(revenue) FROM jobs WHERE {D}",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "ferries": "SELECT COUNT(*) FROM job_events WHERE kind='ferry' AND user_id=?",
        "trains": "SELECT COUNT(*) FROM job_events WHERE kind='train' AND user_id=?",
        "special": f"SELECT COUNT(*) FROM jobs WHERE {D} AND special=1",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "events": "SELECT COUNT(*) FROM event_rsvps WHERE attended=1 AND user_id=?",
        "contracts": "SELECT COUNT(*) FROM contracts WHERE status='completed' AND assigned_user_id=?",
    }[m]
    return db.val(sql, (uid,), 0) or 0


def check_achievements(uid):
    have = {r["code"] for r in db.q("SELECT code FROM user_achievements WHERE user_id=?", (uid,))}
    earned = []
    for code, name, _desc, icon, metric, need in ACHIEVEMENTS:
        if code in have:
            continue
        if _metric(uid, metric) >= need:
            db.ex("INSERT OR IGNORE INTO user_achievements(user_id, code, earned_at) VALUES (?,?,?)",
                  (uid, code, time.time()))
            add_xp(uid, 250, f"achievement {code}", key=f"achievement {code}")
            db.notify(uid, f"Achievement unlocked: {icon} {name} (+250 XP)", "/achievements", "success")
            earned.append(f"{icon} {name}")
    if earned:
        webhook("achievement", achievement_post_text(user_name(uid), earned))


def achievement_post_text(who, earned):
    """One Discord message for everything a driver earned at once (a big first delivery can earn several)."""
    if len(earned) == 1:
        return f"🏆 **{who}** earned the **{earned[0]}** achievement!"
    return f"🏆 **{who}** earned {len(earned)} achievements: " + ", ".join(f"**{e}**" for e in earned)


ACH_UNITS = {"km": "dist", "max_km": "dist", "max_mass": "mass", "revenue": "money"}   # how each metric is shown


def achievement_progress(uid):
    have = {r["code"]: r["earned_at"] for r in db.q("SELECT code, earned_at FROM user_achievements WHERE user_id=?", (uid,))}
    out = []
    for code, name, desc, icon, metric, need in ACHIEVEMENTS:
        cur = _metric(uid, metric)
        out.append({"code": code, "name": name, "description": desc, "icon": icon, "need": need,
                    "current": cur, "pct": min(100, round(cur / need * 100, 1)), "unit": ACH_UNITS.get(metric, ""),
                    "earned_at": have.get(code)})
    return out


# ------------------------------------------------------------------ Discord webhook
def webhook(kind, text):
    """Post to Discord. New driver applications ("application", "test_application") go to their own webhook when
    one is set (e.g. a staff-only channel), else to the company webhook."""
    url = db.setting("discord_webhook", "")
    if kind in ("application", "test_application"):
        url = db.setting("webhook_applications", "") or url
    if not url or not url.startswith("https://"):
        return
    if kind == "delivery" and db.setting("webhook_on_delivery") != "1":
        return
    if kind == "event" and db.setting("webhook_on_event") != "1":
        return
    if kind == "achievement" and db.setting("webhook_on_achievement", "1") != "1":
        return
    if kind == "application" and db.setting("webhook_on_application", "1") != "1":
        return
    name = db.setting("company_name") or "Fleet Manager Pro"

    def send():
        try:
            # no pings: names typed on the public Apply page could otherwise say @everyone
            body = json.dumps({"username": name, "content": text[:1900], "allowed_mentions": {"parse": []}}).encode()
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": f"FleetManagerPro/{_version()}"})
            urllib.request.urlopen(req, timeout=8).read()  # nosec B310  # url checked above: https:// only
        except Exception as e:
            logging.getLogger(__name__).warning("Discord webhook failed: %s", e)
    threading.Thread(target=send, daemon=True).start()


# ------------------------------------------------------------------ repair prices (Settings > Economy only)
WEAR_COLS = ("wear_engine", "wear_transmission", "wear_cabin", "wear_chassis", "wear_wheels")


def repair_price(truck_id):
    """A repair costs the truck's wear (% summed over its five parts), less what the company's shop has already fixed,
    x the repair rate in Settings."""
    t = db.one("SELECT quick_job, assigned_user_id, COALESCE(shop_credit,0) shop_credit, " + ",".join(WEAR_COLS) + " FROM trucks WHERE id=?", (truck_id,)) if truck_id else None  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    if not t or t["quick_job"]:                    # a quick job's truck is the game's: it pays its own repairs
        return 0.0
    from . import nightschool, upgrades
    return round(max(0.0, sum(t[c] or 0 for c in WEAR_COLS) * 100 - t["shop_credit"]) * db.setting_f("repair_cost_per_pct", 40)
                 * upgrades.repair_factor(truck_id)                # the tire program: 10% off
                 * nightschool.repair_factor(t["assigned_user_id"]), 2)   # its driver is a trained mechanic


def dvir_repair_price(defects):
    """Fixing the defects on an inspection report: a set price per defect from Settings."""
    n = len([x for x in (defects or "").split(";") if x.strip()])
    return round(max(n, 1) * db.setting_f("dvir_repair_per_defect", 250), 2)
