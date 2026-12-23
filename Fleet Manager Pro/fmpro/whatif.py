"""What-if planner: try buying a truck, hiring a driver, taking a loan or opening a garage (or several at once) and see
what it does to the 4-week cash forecast, the monthly profit and the credit score. Nothing is changed or saved.

  * money out or in today: the truck or garage price, the loan money;
  * every week after: truck insurance for the new truck (when the company has a policy for that game), garage upkeep,
    the loan instalment, and what a new driver adds: the company's average trading profit per driver a week (freight
    in, less fuel, pay, repairs and tolls, over the last four weeks). A new driver needs a truck: a new one, or one
    with no driver;
  * the monthly profit counts the running costs and a loan's interest, not the truck or garage price (that money
    buys something the company keeps) or the loan's repayment.
"""
import time

from flask import Blueprint, render_template, request

from . import db
from .auth import login_required

bp = Blueprint("whatif", __name__)
DAY = 86400
WEEK = 7 * DAY
GAMES = {"ats": "ATS", "ets2": "ETS2"}


def _f(name, lo, hi, default=0.0):
    try:
        v = float(request.args.get(name, "") or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def per_driver(now=None):
    """(the company's trading profit per driver a week, drivers who delivered in the last four weeks)."""
    from . import cashflow
    now = now or time.time()
    inc, other, days = cashflow._history(now)
    if not days:
        return 0.0, 0
    n = db.val("SELECT COUNT(DISTINCT user_id) FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at)>=?",
               (now - days * DAY,), 0) or 0
    return round((inc - other) / max(1, n), 2), n


def idle_trucks():
    return db.val("SELECT COUNT(*) FROM trucks WHERE status='active' AND assigned_user_id IS NULL "
                  "AND COALESCE(quick_job, 0)=0", (), 0) or 0


def plan(s, now=None):
    """s: {"truck": bool, "truck_price", "truck_game", "driver": bool, "loan": bool, "loan_plan", "loan_amount",
    "garage": bool, "garage_size", "garage_game"}. Returns the baseline and the scenario side by side."""
    from . import cashflow, credit, economy, insurance
    from .pages import GARAGE_SIZES
    now = now or time.time()
    items, notes = [], []          # items: (what, today, weekly)  money in +, out -
    sc0 = credit.score(now)
    owed_new = 0.0
    if s.get("truck"):
        g = s["truck_game"]
        prem = insurance.premium(g)
        items.append((f"Buy a truck ({GAMES[g]})", -s["truck_price"], -prem))
        if not prem:
            notes.append(f"No truck insurance policy is in force for {GAMES[g]}, so the new truck adds no premium.")
    if s.get("driver"):
        each, n = per_driver(now)
        if s.get("truck") or idle_trucks():
            items.append(("Hire a driver", 0.0, each))
            notes.append(f"A new driver is counted as earning the company's average: {db.setting('currency', '$')}"
                         f"{each:,.2f} a week of trading profit per driver ({n} driver{'s' if n != 1 else ''} delivered "
                         "in the last four weeks).")
        else:
            items.append(("Hire a driver", 0.0, 0.0))
            notes.append("Every truck already has a driver: a new driver earns nothing until you buy a truck for them.")
    elif s.get("truck") and not idle_trucks():
        notes.append("Nobody is free to drive the new truck: tick Hire a driver to count what it would earn.")
    if s.get("loan"):
        p = economy.LOAN_PLANS[s["loan_plan"]]
        apr = credit.apr(p["apr"], sc0)
        r, n = apr / 100 / 52, p["weeks"]
        amt = s["loan_amount"]
        inst = amt * r / (1 - (1 + r) ** -n) if r > 0 else amt / n
        owed_new = inst * n
        items.append((f"{p['name']} loan at {apr:g}%", amt, -inst))
        if amt > sc0["limit"]:
            notes.append(f"With a credit score of {sc0['score']} the bank lends at most "
                         f"{db.setting('currency', '$')}{sc0['limit']:,.0f} on one loan.")
        if (db.val("SELECT COUNT(*) FROM loans WHERE status='active'", (), 0) or 0) >= 3:
            notes.append("The company already has 3 loans: the bank won't lend more until one is paid off.")
        s["loan_inst"], s["loan_interest"] = round(inst, 2), round(owed_new - amt, 2)
    if s.get("garage"):
        _slots, price, upkeep = GARAGE_SIZES[s["garage_size"]]
        items.append((f"Open a {s['garage_size']} garage ({GAMES[s['garage_game']]})", -price, -upkeep))
    today = round(sum(i[1] for i in items), 2)
    weekly = round(sum(i[2] for i in items), 2)
    # a loan's repayment isn't a cost for the profit: only its interest is
    weekly_profit = weekly
    if s.get("loan"):
        weekly_profit += s["loan_inst"] - s["loan_interest"] / economy.LOAN_PLANS[s["loan_plan"]]["weeks"]
    base = cashflow.forecast(4, now)
    weeks = []
    for i, w in enumerate(base["weeks"]):
        # the first loan instalment is due a week after it's taken: every week of the forecast pays one
        weeks.append({"end": w["end"], "base": w["balance"], "new": round(w["balance"] + today + weekly * (i + 1), 2)})
    inc, other, _days = cashflow._history(now)
    from . import terminals
    fixed = sum(v for k, v in cashflow._scheduled(now, now + 4 * WEEK).items() if k != "Terminal rent") / 4
    fixed += terminals.weekly_rent()       # monthly: four weeks can hold no 1st of the month, or one
    month = 52 / 12
    base_month = round((inc - other - fixed) * month, 2)
    sc1 = credit.score(now, extra_owed=owed_new, balance_delta=today)
    new_low = min([base["balance"] + today] + [w["new"] for w in weeks])
    short = next((w for w in weeks if w["new"] < 0), None)
    if base["balance"] + today < 0:
        short = {"end": now, "new": round(base["balance"] + today, 2), "now": True}
    return {"lines": items, "today": today, "weekly": weekly, "notes": notes, "weeks": weeks,
            "balance": base["balance"], "base_end": weeks[-1]["base"] if weeks else base["balance"],
            "new_end": weeks[-1]["new"] if weeks else base["balance"] + today,
            "base_low": base["low"], "new_low": round(new_low, 2), "short": short,
            "base_month": base_month, "new_month": round(base_month + weekly_profit * month, 2),
            "month_delta": round(weekly_profit * month, 2), "score0": sc0, "score1": sc1}


@bp.route("/what-if")
@login_required(role="admin")
def page():
    from . import breakeven, economy
    from .pages import GARAGE_SIZES
    avg_price = db.val("SELECT AVG(purchase_price) FROM trucks WHERE status='active' AND purchase_price>0", (), 0) or 0
    s = {"truck": request.args.get("truck") == "1", "driver": request.args.get("driver") == "1",
         "loan": request.args.get("loan") == "1", "garage": request.args.get("garage") == "1",
         "truck_price": round(_f("truck_price", 0, 5_000_000, round(avg_price or 150000, -3))),
         "truck_game": request.args.get("truck_game") if request.args.get("truck_game") in GAMES else "ats",
         "loan_plan": request.args.get("loan_plan") if request.args.get("loan_plan") in economy.LOAN_PLANS else "standard",
         "loan_amount": round(_f("loan_amount", 0, 5_000_000, 100000)),
         "garage_size": request.args.get("garage_size") if request.args.get("garage_size") in GARAGE_SIZES else "small",
         "garage_game": request.args.get("garage_game") if request.args.get("garage_game") in GAMES else "ats"}
    asked = s["truck"] or s["driver"] or s["loan"] or s["garage"]
    result = plan(s) if asked else None
    be = [breakeven.info(g) for g in GAMES
          if db.val("SELECT 1 FROM jobs WHERE status='delivered' AND COALESCE(NULLIF(game, ''), 'ats')=? LIMIT 1", (g,))]
    return render_template("what_if.html", s=s, r=result, asked=asked, games=GAMES, plans=economy.LOAN_PLANS,
                           sizes=GARAGE_SIZES, be=be)
