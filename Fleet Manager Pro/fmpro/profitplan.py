"""Profit Planner: what each truck and trailer has earned, what the next 12 months look like if it goes on like that, and
whether to keep, repair, sell or replace it. It only advises: nothing here buys, sells, repairs or books anything.

It builds on the truck's own page: the same profit and loss (fleetplus.fleet_pnl), dealer value (truck_value) and signs
that it's time to replace it (replacement). What's added is its share of the insurance and garage, the upkeep to come
from the maintenance plans, the value it will lose, the time it stood still for work, and the trailers.

The next 12 months: what it earned a day over the last 90 days (or since it joined) times 365, less a year's upkeep.
Upkeep on a maintenance plan costs what the plan says; the rest (repairs, mostly) goes on as it has. Upgrades are bought
once, so they aren't repeated.

A load is tied to the company trailer that hauled it from the version that brought this page in, so a trailer's figures
start then. The same loads count for the truck: the two are never added together."""
import time

from flask import Blueprint, render_template

from . import db
from .auth import game_scope, login_required

bp = Blueprint("profitplan", __name__)
DAY = 86400
WINDOW = 90
MIN_LOADS, MIN_DAYS = 3, 14          # fewer loads or days than this is too little to judge by
UNUSED_DAYS = 30                     # this long without a load: it isn't being used
VERDICTS = {"sell": ("Sell it", "bad"), "return": ("Return it", "bad"), "replace": ("Replace it", "bad"), "repair": ("Repair it", "warn"),
            "unused": ("Not being used", "warn"), "keep": ("Keep it", "ok"), "early": ("Too early to say", ""), "hired": ("Hired driver", "")}
RANK = {k: i for i, k in enumerate(VERDICTS)}


def init():
    c = db.conn()
    if "trailer_id" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:
        c.execute("ALTER TABLE jobs ADD COLUMN trailer_id INTEGER")
    c.execute("CREATE INDEX IF NOT EXISTS ix_jobs_trailer ON jobs(trailer_id)")
    c.commit()
    if not db.setting("trailer_loads_since", ""):
        db.set_setting("trailer_loads_since", str(round(time.time())))


# ------------------------------------------------------------------------------------------------ the parts
def _upkeep(kind, since):
    """{vehicle id: {kind of work: what the company paid since}}. A failed inspection cost the same as a passed one."""
    out = {}
    for r in db.q(f"SELECT {kind}_id v, kind, SUM(cost) c FROM maintenance WHERE {kind}_id IS NOT NULL AND created_at>=? GROUP BY 1, 2", (since,)):  # nosec B608  # 'truck' or 'trailer'
        k = "inspection" if r["kind"] == "failed inspection" else r["kind"]
        mine = out.setdefault(r["v"], {})
        mine[k] = mine.get(k, 0.0) + (r["c"] or 0)
    return out


def _planned():
    """{(vehicle kind, id): {kind of work: a year's cost}} from the active maintenance plans."""
    from . import maint_plans
    out = {}
    for r in maint_plans.forecast()[1]:
        mine = out.setdefault((r["kind"], r["id"]), {})
        mine[r["type"]] = mine.get(r["type"], 0.0) + r["year"]
    return out


def _year_upkeep(spent, planned, days):
    """A year's upkeep: the planned work, and the rest at the pace it has had."""
    rest = sum(c for k, c in spent.items() if k != "upgrade" and k not in planned)
    return sum(planned.values()) + rest * 365 / days


def _down(kind, since, now):
    """{vehicle id: days it stood still for work}, two work orders at once counted once."""
    out, end = {}, {}
    for r in db.q(f"SELECT {kind}_id v, started_at a, COALESCE(NULLIF(ended_at,0), ?) b FROM downtime_records WHERE {kind}_id IS NOT NULL "  # nosec B608  # 'truck' or 'trailer'
                  "AND COALESCE(NULLIF(ended_at,0), ?)>? ORDER BY 1, 2", (now, now, since)):
        a = max(r["a"], since, end.get(r["v"], 0))
        if r["b"] > a:
            out[r["v"]] = out.get(r["v"], 0.0) + (r["b"] - a) / DAY
            end[r["v"]] = r["b"]
    return out


def _leases(table, col):
    """{vehicle id: {"id", "week", "year": what's left to pay in the next 12 months}}."""
    return {r[col]: {"id": r["id"], "week": r["payment"], "year": r["payment"] * min(52, max(0, r["weeks"] - r["payments_made"]))}
            for r in db.q(f"SELECT * FROM {table} WHERE status IN ('active','matured')")}  # nosec B608  # fixed table names


def _hired_plates():
    """Plates of the trucks the game's hired drivers use: their loads aren't in the logbook, so no verdict."""
    from . import savemoney
    try:
        link = next((x for x in savemoney.links() if x["account"] == "company"), None)
        d = savemoney.save_details(link) if link else {}
    except Exception:  # noqa: BLE001  # the page never fails over the save
        return set()
    return {(t.get("plate") or "").replace(" ", "").upper() for t in (d or {}).get("trucks", []) if t.get("driver")} - {""}


def _money(v):
    from .reports import money_txt
    return money_txt(v)


# ------------------------------------------------------------------------------------------------ trucks
def trucks(now=None, game=None):
    from . import fleetplus, insurance, maint_plans
    now = now or time.time()
    since = now - WINDOW * DAY
    pnl = {r["id"]: r for r in fleetplus.fleet_pnl(since)}
    signs = {r["id"]: r for r in fleetplus.replacement(now)}
    spent, planned, down, leases, hired = _upkeep("truck", since), _planned(), _down("truck", since, now), _leases("leases", "truck_id"), _hired_plates()
    garage = {r["id"]: (r["upkeep_per_week"] or 0) / max(1, r["n"]) for r in db.q(
        "SELECT g.id, g.upkeep_per_week, (SELECT COUNT(*) FROM trucks WHERE garage_id=g.id AND status='active') n FROM garages g")}
    going = {r["truck_id"] for r in db.q("SELECT truck_id FROM crew_trips WHERE status='going'")}
    crew = {r["truck_id"]: r["name"] for r in db.q("SELECT truck_id, name FROM crew WHERE left_at IS NULL AND truck_id IS NOT NULL")}
    out = []
    for t in maint_plans.fleet()["truck"].values():
        tgame = t["game"] or "ats"
        if game and tgame != game:
            continue
        p, lease = pnl[t["id"]], leases.get(t["id"])
        days = min(float(WINDOW), max(1.0, (now - (t["created_at"] or 0)) / DAY))
        costs = dict(p["costs"])
        upkeep, leased = costs.pop("Repairs and services"), costs.pop("Lease")
        running = sum(costs.values())
        fixed = insurance.premium(tgame) + garage.get(t["garage_id"], 0.0)
        margin = p["revenue"] - running                      # what the loads left before upkeep, lease, insurance and garage
        lost_days = min(days, down.get(t["id"], 0.0))
        year = {"margin": margin * 365 / days, "fixed": fixed * 52, "lease": lease["year"] if lease else 0.0,
                "upkeep": _year_upkeep(spent.get(t["id"], {}), planned.get(("truck", t["id"]), {}), days)}
        ahead = year["margin"] - year["fixed"] - year["lease"] - year["upkeep"]
        value, fall = fleetplus.truck_value(t, now), 0.0
        if value:
            later = fleetplus.truck_value(dict(t, odometer=(t["odometer"] or 0) + p["km"] * 365 / days), now + 365 * DAY)
            fall = max(0.0, value["gross"] - later["gross"])
        worn, part = max(((t[c] or 0.0), n) for c, n in fleetplus.WEAR_PARTS)
        r = {"kind": "truck", "id": t["id"], "name": maint_plans.label("truck", t), "game": tgame, "days": days, "loads": p["loads"], "km": p["km"],
             "revenue": p["revenue"], "running": running, "upkeep": upkeep, "lease_paid": leased, "fixed": fixed * days / 7,
             "profit": margin - upkeep - leased - fixed * days / 7, "year": year, "ahead": ahead, "fall": fall, "after": ahead - fall,
             "value": value, "lease": lease, "down": lost_days, "lost": max(0.0, margin) / max(1.0, days - lost_days) * lost_days,
             "repair": value["repair"] if value else None, "driver": t["assigned_user_id"], "crew": crew.get(t["id"]), "going": t["id"] in going, "own": p["own_loads"]}
        r["verdict"], r["why"] = _judge_truck(r, t, signs.get(t["id"]), worn, part, (t["plate"] or "").replace(" ", "").upper() in hired)
        out.append(r)
    out.sort(key=lambda r: (RANK[r["verdict"]], r["after"]))
    return out


def _judge_truck(r, t, sign, worn, part, hired):
    from . import fleetplus, units
    if hired:
        return "hired", "One of the game's hired drivers uses it, and their loads aren't in your logbook. Insights shows what they earn."
    if r["own"] and r["after"] < 0:
        return "early", f"{r['own']} of its {r['loads']} loads {'was' if r['own'] == 1 else 'were'} your own cargo, which pays no freight. What the cargo made isn't in these figures, so there's no advice."
    must_fix = worn >= fleetplus.WEAR_DUE
    fix = f"Its {part} is {worn * 100:.0f}% worn; a roadside inspection takes it off the road from {fleetplus.WEAR_DUE * 100:.0f}%."
    if not r["loads"] and r["days"] >= UNUSED_DAYS and not r["going"]:
        cost = r["year"]["fixed"] + r["year"]["lease"]
        text = f"No loads in the last {r['days']:.0f} days." + (f" Standing still costs {_money(cost)} a year." if cost >= 1 else "")
        return "unused", text + (" Return it, or put it to work." if r["lease"] else f" {r['crew']} from the crew has it: see why they aren't driving, or sell it." if r["crew"] else " Sell it, or put it to work." if r["driver"] else " Give it a driver, or sell it.")
    if r["loads"] < MIN_LOADS or r["days"] < MIN_DAYS:
        if must_fix:
            return "repair", fix
        return "early", f"{r['loads']} load{'' if r['loads'] == 1 else 's'} in {r['days']:.0f} day{'' if round(r['days']) == 1 else 's'}. It takes {MIN_LOADS} loads and {MIN_DAYS} days to judge."
    if r["after"] < 0:
        if r["lease"]:
            return "return", f"At this pace it loses {_money(-r['after'])} over the next 12 months with its lease paid. Check the early return fee first."
        return "sell", f"At this pace it's {_money(-r['after'])} down in 12 months" + (
            f", counting the {_money(r['fall'])} of value it loses." if r["fall"] >= 1 else ".") + (
            f" A dealer pays {_money(r['value']['offer'])} today." if r["value"] else "")
    if sign and sign["verdict"] == "replace":
        words = {"km": lambda n: f"it's over {units.dist(fleetplus.REPLACE_KM)}", "value": lambda n: f"it's worth {n * 100:.0f}% of its price",
                 "repairs": lambda n: f"its repairs cost {n:.1f}x the fleet's", "losing": lambda n: "it lost money on its loads"}
        text = " and ".join(words[c](n) for c, n in sign["reasons"][:2])
        new = (r["value"] or {}).get("new")
        return "replace", f"It still earns, but {text}." + (f" A new one is {_money(max(0, new - r['value']['offer']))} after trading this one in." if new else "")
    if must_fix:
        return "repair", fix + " It's worth keeping."
    return "keep", f"At this pace it makes {_money(r['ahead'])} over the next 12 months" + (f" and loses {_money(r['fall'])} of its value." if r["fall"] >= 1 else ".")


# ------------------------------------------------------------------------------------------------ trailers
def trailers(now=None):
    from . import annualinsp, maint_plans, trailer_wear
    now = now or time.time()
    counted = db.setting_f("trailer_loads_since", now)
    since = max(now - WINDOW * DAY, counted)
    loads = {r["v"]: r for r in db.q("SELECT trailer_id v, COUNT(*) n, SUM(COALESCE(NULLIF(revenue,0), income, 0)) revenue, SUM(profit) profit, "
                                     "SUM(COALESCE(NULLIF(driven_km,0), planned_km, 0)) km FROM jobs WHERE status='delivered' AND trailer_id IS NOT NULL "
                                     "AND COALESCE(finished_at, started_at)>=? GROUP BY trailer_id", (since,))}
    spent, planned, down, leases = _upkeep("trailer", since), _planned(), _down("trailer", since, now), _leases("trailer_leases", "trailer_id")
    out = []
    for t in maint_plans.fleet()["trailer"].values():
        j, lease = loads.get(t["id"]) or {}, leases.get(t["id"])
        days = min(float(WINDOW), max(1.0, (now - max(since, t["created_at"] or 0)) / DAY))
        margin, mine = j.get("profit") or 0.0, spent.get(t["id"], {})
        upkeep, rent = sum(mine.values()), (lease["week"] * days / 7 if lease else 0.0)
        year = {"margin": margin * 365 / days, "fixed": 0.0, "lease": lease["year"] if lease else 0.0,
                "upkeep": _year_upkeep(mine, planned.get(("trailer", t["id"]), {}), days)}
        ahead, lost_days = year["margin"] - year["lease"] - year["upkeep"], min(days, down.get(t["id"], 0.0))
        r = {"kind": "trailer", "id": t["id"], "name": maint_plans.label("trailer", t), "days": days, "loads": j.get("n") or 0, "km": j.get("km") or 0,
             "revenue": j.get("revenue") or 0.0, "margin": margin, "upkeep": upkeep, "lease_paid": rent, "profit": margin - upkeep - rent, "year": year,
             "ahead": ahead, "down": lost_days, "lost": max(0.0, margin) / max(1.0, days - lost_days) * lost_days, "lease": lease,
             "linked": t["wear_user"] is not None, "repair": trailer_wear.pct(t) * trailer_wear.rate() if t["wear_user"] is not None else None}
        r["verdict"], r["why"] = _judge_trailer(r, annualinsp.problems("trailer", t) if r["linked"] else [])
        out.append(r)
    out.sort(key=lambda r: (RANK[r["verdict"]], r["ahead"]))
    return out, counted


def _judge_trailer(r, bad):
    fix = f"Its {', '.join(bad)}: it would fail an inspection. The repair costs {_money(r['repair'])}." if bad else ""
    if not r["linked"]:
        return "early", "It hasn't been hooked up in the game yet, so its loads and wear aren't known. Fleet & Garages shows how to link it."
    if not r["loads"] and r["days"] >= UNUSED_DAYS:
        return "unused", f"No loads in {r['days']:.0f} days." + (f" Its lease costs {_money(r['year']['lease'])} over the next 12 months. Return it, or put it to work."
                                                               if r["lease"] else " Sell it, or put it to work.")
    if r["loads"] < MIN_LOADS or r["days"] < MIN_DAYS:
        if bad:
            return "repair", fix
        return "early", f"{r['loads']} load{'' if r['loads'] == 1 else 's'} in {r['days']:.0f} day{'' if round(r['days']) == 1 else 's'}. It takes {MIN_LOADS} loads and {MIN_DAYS} days to judge."
    if r["ahead"] < 0:
        return ("return" if r["lease"] else "sell"), f"At this pace its loads fall {_money(-r['ahead'])} short of what it costs over the next 12 months."
    if bad:
        return "repair", fix + " It's worth keeping."
    return "keep", f"At this pace its loads make {_money(r['ahead'])} over the next 12 months after its own costs."


# ------------------------------------------------------------------------------------------------ the page
@bp.route("/profit-planner")
@login_required(role="dispatcher")
def page():
    now = time.time()
    rows = trucks(now, game_scope())
    hauled, counted = trailers(now)
    judged = [r for r in rows if r["verdict"] not in ("early", "hired")]
    return render_template("profitplan.html", trucks=rows, trailers=hauled, counted=counted, verdicts=VERDICTS, window=WINDOW,
                           profit=sum(r["profit"] for r in rows if r["verdict"] != "hired"), ahead=sum(r["ahead"] for r in judged), judged=len(judged),
                           upkeep=sum(r["year"]["upkeep"] for r in judged) + sum(r["year"]["upkeep"] for r in hauled if r["verdict"] != "early"),
                           lost=sum(r["lost"] for r in rows), down=sum(r["down"] for r in rows))
