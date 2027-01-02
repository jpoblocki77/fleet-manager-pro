"""Research on a rival company (rivals.py): a paid report of how it does, with an evaluation and what to do about it.

* A report is a snapshot: its money, how long that lasts, its hold on its home region and what pushing it back or buying it
  takes. It keeps the figures of its day, so a later one shows what changed.
* The forecast runs the rival's own weekly business (rivals.week) with the average growth, and without loads of ours.
* Hidden problems aren't in it: those come from due diligence, before a bid (mergers.py).
"""
import json
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db
from .auth import login_required, user

bp = Blueprint("rivalresearch", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_reports (
    id INTEGER PRIMARY KEY, rival_id INTEGER NOT NULL, user_id INTEGER, paid REAL NOT NULL DEFAULT 0, data TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS rival_reports_rival ON rival_reports(rival_id, id);
"""
AHEAD = 12                 # weeks the forecast looks ahead
SOON = 6                   # broke within this many weeks: worth waiting for
OLD = 28 * 86400           # a report older than this says so
LEVELS = ((60, "High"), (35, "Medium"), (0, "Low"))


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def fee():
    return max(0.0, db.setting_f("rival_research_fee", 1500))


def _loads_below(share, mark):
    """Loads from its home region that take a rival's share under a mark (0: it's there already)."""
    from . import rivals
    return math.floor(round((share - mark) / rivals.PUSH, 6)) + 1 if share >= mark else 0


def forecast(r, sites):
    """(weeks until it's out of money or None, its share and trucks then or after AHEAD weeks)."""
    from . import rivals
    share, cash, fleet = r["share"], r["cash"], r["fleet"]
    for n in range(1, AHEAD + 1):
        share = min(rivals.SHARE_MAX, share + sum(rivals.DRIFT) / 2)
        cash += fleet * (rivals.WEEK_REV * share - rivals.WEEK_COST)
        if cash > rivals.TRUCK_PRICE * 1.5 and fleet < 60:
            fleet, cash = fleet + 1, cash - rivals.TRUCK_PRICE
        cash += sites
        if cash < 0:
            return n, share, fleet
    return None, share, fleet


def study(r, now=None):
    """Everything a report says about a rival, as figures."""
    from . import industries, mergers, rivals, rivalshares, rivalsites
    now = now or time.time()
    fleet, share = r["fleet"], r["share"]
    mine = rivalsites.of(r["id"])
    sites = sum(industries.price(x["kind"]) for x in mine) * rivalsites.WEEKLY if industries.enabled() else 0.0
    income, costs = fleet * rivals.WEEK_REV * share, fleet * rivals.WEEK_COST
    net = income + sites - costs
    broke, then, trucks = forecast(r, sites)
    even = max(0.0, (costs - sites) / (fleet * rivals.WEEK_REV)) if fleet else 0.0
    have = rivalshares.holding(r["id"])[0]
    need = max(0, round(rivalshares.SHARES * rivalshares.NEED) - have)
    lawyers = rivalshares.lawyer_fee(r)
    d = {"share": round(share, 4), "fleet": fleet, "cash": round(r["cash"], 2), "income": round(income, 2), "sites": round(sites, 2), "costs": round(costs, 2), "net": round(net, 2),
         "broke": broke, "then": round(then, 4), "trucks": trucks, "even": round(even, 4), "places": len(mine),
         "offers": round(1 - rivals.weight_at(share), 3), "pay": round(1 - rivals.premium_at(share), 3),
         "loads": rivals._our_loads(r["game"], r["home"], now - 4 * rivals.WEEK, now), "hold": math.ceil(sum(rivals.DRIFT) / 2 / rivals.PUSH),
         "weaken": _loads_below(share, rivals.DOMINATES), "starve": _loads_below(share, even) if even > rivals.SHARE_MIN else None,
         "value": mergers.valuation(r), "have": have, "need": need, "lawyers": lawyers,
         "hostile": round(rivalshares.span(rivalshares.base(r), have, need) + lawyers, 2),
         "friendly": rivalshares.rest(r, mergers.asking(r)) if mergers.on() else None, "later": rivalshares.rest(r, rivals.buyout_price(r)),
         "slow": r["id"] in rivals.held_up()}
    money = min(40, broke * 3) if broke else 40 if net < 0 else min(100, 50 + 50 * net / costs) if costs else 50
    hold, size = min(100, share / rivals.SHARE_MAX * 100), min(100, fleet / 60 * 100)
    d["marks"] = {"money": round(money), "hold": round(hold), "size": round(size)}
    d["threat"] = round(.5 * hold + .3 * money + .2 * size)
    d["level"] = next(name for least, name in LEVELS if d["threat"] >= least)
    d["good"] = [k for k, yes in (("earns", net > 0), ("holds", share >= rivals.DOMINATES), ("big", fleet >= 25), ("sites", sites > 0), ("grows", not broke and trucks > fleet)) if yes]
    d["bad"] = [k for k, yes in (("broke", broke), ("loses", net < 0 and not broke), ("thin", net >= 0 and d["starve"] and d["starve"] <= 5), ("small", fleet <= 10), ("slow", d["slow"])) if yes]
    d["advice"] = ("takeover" if not need else "wait" if broke and broke <= SOON else "push" if share >= rivals.DOMINATES else "starve" if net > 0 and d["starve"] else "watch")
    return d


def order(rid, uid, last=None):
    """Pay for a report on a rival. last: the newest report on the page, so a second click doesn't pay twice. Returns (ok, message)."""
    from . import economy, reports, rivals
    with bank.lock:
        r, price = db.one("SELECT * FROM rivals WHERE id=?", (rid,)), fee()
        if not rivals.on():
            return False, "Rival companies are off in Settings."
        if not r or r["status"] != "active":
            return False, "Only a rival that is still trading can be researched."
        if last is not None and last != (db.val("SELECT MAX(id) FROM rival_reports WHERE rival_id=?", (rid,), 0) or 0):
            return False, "There's a newer report on this rival already."
        if economy.balance() < price:
            return False, f"Research costs {reports.money_txt(price)}; the company doesn't have it."
        db.insert("rival_reports", rival_id=rid, user_id=uid, paid=price, data=json.dumps(study(r)), created_at=time.time())
        if price:
            economy.post("rival research", -price, f"Research on {r['name']}")
        db.audit(uid, "rival research", f"{r['name']} for {price:.2f}")
    return True, f"The report on {r['name']} is ready."


def _open(row):
    return dict(row, d=json.loads(row["data"]), old=time.time() - row["created_at"] > OLD)


def latest():
    """{rival id: its newest report}"""
    return {x["rival_id"]: _open(x) for x in db.q("SELECT * FROM rival_reports WHERE id IN (SELECT MAX(id) FROM rival_reports GROUP BY rival_id)")}


@bp.route("/rivals/<int:rid>/research")
@login_required
def research(rid):
    from . import economy, rivals, rivalsites
    r = db.one("SELECT * FROM rivals WHERE id=?", (rid,))
    if not r:
        abort(404)
    rows = [_open(x) for x in db.q("SELECT p.*, u.display_name who FROM rival_reports p LEFT JOIN users u ON u.id=p.user_id WHERE p.rival_id=? ORDER BY p.id DESC LIMIT 20", (rid,))]
    pick = request.args.get("report", "")
    at = next((i for i, x in enumerate(rows) if str(x["id"]) == pick), 0)
    return render_template("rival_research.html", r=r, rows=rows, x=rows[at] if rows else None, before=rows[at + 1] if len(rows) > at + 1 else None, fee=fee(), balance=economy.balance(), on=rivals.on(),
                           sites=rivalsites.of(rid), dominates=rivals.DOMINATES, AHEAD=AHEAD)


@bp.route("/rivals/<int:rid>/research", methods=["POST"])
@login_required(role="admin")
def research_order(rid):
    if not db.val("SELECT 1 FROM rivals WHERE id=?", (rid,)):
        abort(404)
    last = request.form.get("last", "")
    ok, msg = order(rid, user()["id"], int(last) if last.isdecimal() and len(last) < 12 else None)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("rivalresearch.research", rid=rid))
