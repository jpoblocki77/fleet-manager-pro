"""HTML pages."""
import hashlib
import logging
import math
import os
import re
import secrets
import shutil
import time

from flask import Blueprint, current_app, abort, flash, make_response, redirect, render_template, request, url_for

from . import RES, bank, db, economy, fleetplus, licensing, maint_schedule, online_id, perms, streaks, timeoff, updater, units
from .auth import PASSWORD_RULE, game_scope, game_sql, can, create_user, login_required, role_level, units_for, user, valid_password
from .maint_schedule import MAINT_PRICES
from .telemetry import layout
from .telemetry.reader import field_count
from .telemetry.service import HUB, local_user

bp = Blueprint("pages", __name__)

DAY = 86400


# ------------------------------------------------------------------ form helpers
def num(name, lo=0.0, hi=1e12, default=0.0, src=None):
    raw = (src or request.form).get(name, "")
    try:
        v = float(str(raw).replace(",", "").strip())
    except ValueError:
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return max(lo, min(hi, v))


def txt(name, maxlen=200, src=None):
    return str((src or request.form).get(name, "")).strip()[:maxlen]


KM_PER_MI, L_PER_GAL, KG_PER_LB = units.KM_PER_MI, units.L_PER_GAL, units.KG_PER_LB


def unit_num(name, kind, lo=0.0, hi=1e12, default=0.0):
    """A number typed in the form's units (hidden field 'units': imperial / metric), returned in metric:
    kind 'dist' -> km, 'vol' -> litres, 'mass' -> kg. Bounds are in metric."""
    v = num(name, 0, 1e12, None)
    if v is None:
        return default
    if request.form.get("units") == "imperial":
        v *= {"dist": KM_PER_MI, "vol": L_PER_GAL, "mass": KG_PER_LB}[kind]
    elif kind == "mass":
        v *= 1000                                    # metric weights are typed in tonnes
    return max(lo, min(hi, v))


MAX_CONTRACT_KG = 200000                             # heavier than any load in either game


def contract_min_mass(game):
    """(tonnes, error) for a contract's minimum weight, typed in the contract's own game's units: lb for ATS, t for
    ETS2. A weight no load can reach is refused, never cut down: such a contract could never match a job."""
    raw = txt("min_weight", 30).replace(",", "")
    if not raw:
        return 0.0, None
    imperial = units.imp(game)
    try:
        kg = float(raw) * (KG_PER_LB if imperial else 1000)
    except ValueError:
        kg = -1.0
    if not 0 <= kg <= MAX_CONTRACT_KG:               # also refuses nan and inf
        unit = "pounds (lb)" if imperial else "tonnes (t)"
        return 0.0, (f"The minimum weight for {game.upper()} is in {unit} and can be 0 to "
                     f"{units.mass(MAX_CONTRACT_KG, game)}. Leave it blank for any weight.")
    return kg / 1000, None


# standard garage prices: size -> (trucks, price, weekly upkeep)
GARAGE_SIZES = {"small": (1, 100000, 500), "medium": (3, 250000, 1500), "large": (5, 450000, 2500)}


def affordable(price, what):
    """Purchases can't take the company account below zero. Flashes why and returns False when they would."""
    bal = economy.balance()
    if price and price > bal + 0.005:
        cur = db.setting("currency", "$")
        flash(f"Not enough money for {what}: it costs {cur}{price:,.0f} and the company has {cur}{bal:,.0f}. "
              "Take a loan on Finance, sell something, or choose a cheaper option.", "error")
        return False
    return True


def opt_id(name, table):
    raw = request.form.get(name, "")
    if not str(raw).isdecimal():
        return None
    return int(raw) if db.val(f"SELECT id FROM {table} WHERE id=?", (int(raw),)) else None  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter


def back(default="pages.dashboard"):
    ref = request.referrer or ""
    return redirect(ref if ref.startswith(request.host_url) else url_for(default))


def period_start(period):
    now = time.time()
    return {"week": now - 7 * DAY, "month": now - 30 * DAY, "year": now - 365 * DAY}.get(period, 0)


def truck_sql(column="game"):
    """Trucks seen in the other game are hidden; trucks added by hand (no game recorded) always show."""
    g_ = game_scope()
    return (f" AND ({column} IS NULL OR {column}=?)", (g_,)) if g_ else ("", ())


_CARGO = None
_COMPANIES = None
_CITIES = None
_DEPOTS = {}
_RAW_LISTS = {}


def cargo_options():
    """Cargo for the contract form, per game: what this company has hauled (exactly as the game reported it,
    mods included) and the game's full cargo list. Each item is [cargo id, name]; the id is '' when several
    cargo variants share one name."""
    global _CARGO, _COMPANIES, _CITIES, _DEPOTS
    if _CARGO is None:
        import json
        try:
            with open(os.path.join(RES, "fmpro", "cargo_list.json"), encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = {}
        _CARGO = {}
        for g in ("ats", "ets2"):
            by_name = {}
            for c in raw.get(g, []):
                by_name.setdefault(c["name"], set()).add(c["id"])
            _CARGO[g] = sorted(([next(iter(ids)) if len(ids) == 1 else "", n] for n, ids in by_name.items()),
                               key=lambda x: x[1].lower())
        _RAW_LISTS.clear()
        _RAW_LISTS.update(raw)
        _COMPANIES = {g: sorted({c["name"] for c in raw.get("companies", {}).get(g, [])}, key=str.lower)
                      for g in ("ats", "ets2")}
        # {city id: [company names with a depot there]}, from the game's own files
        _DEPOTS = {}
        for g in ("ats", "ets2"):
            names = {c["id"]: c["name"] for c in raw.get("companies", {}).get(g, [])}
            _DEPOTS[g] = {city: sorted({names[x] for x in ids if x in names}, key=str.lower)
                          for city, ids in raw.get("depots", {}).get(g, {}).items()}
        # [city id, name the game reports, label shown in the list]
        _CITIES = {g: [[c["id"], c["name"],
                        c["name"] + (f" ({c['native']})" if c.get("native") else "") + (f", {c['country']}" if c.get("country") else "")]
                       for c in raw.get("cities", {}).get(g, [])] for g in ("ats", "ets2")}
    out = {}
    for g in ("ats", "ets2"):
        hauled = db.q("""SELECT cargo, MAX(cargo_id) cargo_id, COUNT(*) n FROM jobs WHERE game=? AND source='telemetry'
                         AND cargo != '' AND COALESCE(flags,'') NOT LIKE '%demo%' GROUP BY cargo COLLATE NOCASE
                         ORDER BY cargo COLLATE NOCASE""", (g,))
        seen = db.q("""SELECT name FROM (SELECT source_company name FROM jobs WHERE game=? AND source='telemetry'
                       AND COALESCE(flags,'') NOT LIKE '%demo%' UNION SELECT destination_company FROM jobs
                       WHERE game=? AND source='telemetry' AND COALESCE(flags,'') NOT LIKE '%demo%')
                       WHERE name != '' ORDER BY name COLLATE NOCASE""", (g, g))
        been = db.q("""SELECT name FROM (SELECT source_city name FROM jobs WHERE game=? AND source='telemetry'
                       AND COALESCE(flags,'') NOT LIKE '%demo%' UNION SELECT destination_city FROM jobs
                       WHERE game=? AND source='telemetry' AND COALESCE(flags,'') NOT LIKE '%demo%')
                       WHERE name != '' ORDER BY name COLLATE NOCASE""", (g, g))
        from . import companytypes, mapmods
        cities, companies, depots = mapmods.merge(g, _CITIES[g], _COMPANIES[g], _DEPOTS[g],
                                                  {c[0] for c in _CITIES[g]})
        types = companytypes.by_city(g, _RAW_LISTS)
        out[g] = {"hauled": [[h["cargo_id"] or "", h["cargo"]] for h in hauled], "all": _CARGO[g],
                  "modcargo": mapmods.cargo_rows(g),
                  "cities": cities, "been": [r["name"] for r in been],
                  "visited": [r["name"] for r in seen], "companies": companies, "depots": depots,
                  # the kinds of each company in "depots", in the same order (numbers: companytypes.KINDS)
                  "types": {city: [types.get(city, {}).get(n) or [len(companytypes.KINDS) - 1] for n in cos] for city, cos in depots.items()},
                  "mods": db.val("SELECT COUNT(*) FROM map_depots WHERE game=?", (g,), 0),
                  "mods_at": int(db.setting(f"map_mods_scanned_{g}", "0") or 0)}
    return out


def users_list():
    return db.q("SELECT id, display_name, role, color FROM users WHERE status!='removed' ORDER BY display_name")


# ------------------------------------------------------------------ dashboard
@bp.route("/")
@login_required
def dashboard():
    u = user()
    month = time.time() - 30 * DAY
    gc, ga = game_sql()
    gcj, _ = game_sql("j.game")
    tc, ta = truck_sql()
    stats = db.one("""SELECT COUNT(*) jobs, COALESCE(SUM(driven_km),0) km, COALESCE(SUM(revenue),0) revenue,
                      COALESCE(SUM(profit),0) profit, COALESCE(AVG(score),0) score, COALESCE(SUM(cargo_mass),0) mass
                      FROM jobs WHERE status='delivered' AND finished_at>=?""" + gc, (month,) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    mine = db.one("""SELECT COUNT(*) jobs, COALESCE(SUM(driven_km),0) km, COALESCE(SUM(revenue),0) revenue
                     FROM jobs WHERE status='delivered' AND user_id=?""" + gc, (u["id"],) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    daily = db.q(f"""SELECT strftime('%Y-%m-%d', finished_at, 'unixepoch', 'localtime') d, SUM(revenue) revenue,
                    SUM(driven_km) km, COUNT(*) n FROM jobs WHERE status='delivered' AND finished_at>=?{gc}
                    GROUP BY d ORDER BY d""", (time.time() - 14 * DAY,) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    recent = db.q("""SELECT j.*, u.display_name, u.color FROM jobs j JOIN users u ON u.id=j.user_id
                     WHERE 1=1""" + gcj + """ ORDER BY j.started_at DESC LIMIT 8""", ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    top = db.q(f"""SELECT u.id, u.display_name, u.color, SUM(j.driven_km) km, COUNT(*) n FROM jobs j
                  JOIN users u ON u.id=j.user_id WHERE j.status='delivered' AND j.finished_at>=?{gcj}
                  GROUP BY u.id ORDER BY km DESC LIMIT 5""", (month,) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    news = db.q("""SELECT a.*, u.display_name FROM announcements a LEFT JOIN users u ON u.id=a.author_id
                   ORDER BY a.pinned DESC, a.created_at DESC LIMIT 4""")
    upcoming = db.q("SELECT * FROM events WHERE start_at>=? AND status='scheduled'" + gc + " ORDER BY start_at LIMIT 3",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
                    (time.time() - 3600,) + ga)
    contracts = db.q("""SELECT * FROM contracts WHERE status IN ('open','assigned') AND
                        (assigned_user_id IS NULL OR assigned_user_id=?) AND crew_id IS NULL AND link_by=''""" + gc + """ ORDER BY created_at DESC LIMIT 200""",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
                     (u["id"],) + ga)
    from . import contracts as _contracts, moneypage
    _contracts.mark_due(contracts)
    contracts = _contracts.soonest(contracts)[:4]
    counts = {
        "drivers": db.val("SELECT COUNT(*) FROM users WHERE status='active'", (), 0),
        "trucks": db.val("SELECT COUNT(*) FROM trucks WHERE status NOT IN ('sold','returned')" + tc, ta, 0),  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "pending": db.val("SELECT COUNT(*) FROM jobs WHERE status='pending_review'" + gc, ga, 0),  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
        "apps": db.val("SELECT COUNT(*) FROM applications WHERE status='pending'", (), 0),
        "live": sum(1 for e in HUB.all_live().values() if not game_scope() or e["frame"]["values"]["game"] == game_scope()),
    }
    return render_template("dashboard.html", stats=stats, mine=mine, daily=daily, recent=recent, top=top,
                           news=news, upcoming=upcoming, contracts=contracts, counts=counts,
                           balance=economy.balance(), my_balance=economy.balance("driver", u["id"]), my_pending=economy.balance("wages", u["id"]),
                           prog=economy.progress(u["xp"]), autostart_prompt=_autostart_prompt(), fee_reminders=_fee_reminders(),
                           service=[t for t in fleetplus.service_outlook() if t["status"] != "ok"][:5] if can("admin") else [],
                           money=moneypage.card(u["id"], perms.has("finance")), nl_card=_is_local(), recovery_prompt=_recovery_prompt(u),
                           lan_failure=_lan_failure(), stuck=_stuck(u), lost_found=_lost_found(),
                           time_off_week=timeoff.week(), away=_away(u), contract_due=_contract_due(), **_month_goals())


def _away(u):
    """Dashboard: what came in from drivers' PCs after this one had been off (awaylist.py)."""
    from . import awaylist
    try:
        return awaylist.rows(u) if can("admin") else None
    except Exception:  # noqa: BLE001  # never break the Dashboard
        current_app.logger.exception("while you were away")
        return None


@bp.route("/dashboard/away/clear", methods=["POST"])
@login_required(role="admin")
def away_clear():
    from . import awaylist
    awaylist.clear(user()["id"], num("upto", 0, 1e11))
    return redirect(url_for("pages.dashboard"))


def _contract_due():
    from . import customers
    try:
        return customers.due_this_week(game_scope() or None)
    except Exception:              # the dashboard never fails over a side card
        logging.getLogger(__name__).exception("contract loads due")
        return []


def _month_goals():
    """Dashboard (and so the phone app, which opens on it): this month's targets from Reports, with progress bars."""
    from . import reports
    try:
        start, end, label = reports.month_bounds(reports.month_key())
        return {"goals": reports.target_status(start, end), "goals_month": label, "goals_pace": reports.month_progress()}
    except Exception:  # noqa: BLE001  # the goals card must never stop the dashboard opening
        logging.getLogger(__name__).exception("dashboard goals failed")
        return {"goals": [], "goals_month": "", "goals_pace": 0}


def _stuck(u):
    """Dashboard: the driver's own loads in progress for over an hour that the game isn't running."""
    from . import job_finish
    try:
        return job_finish.stuck(u["id"])[:3]
    except Exception:  # noqa: BLE001  # never break the Dashboard
        current_app.logger.exception("stuck loads")
        return []


def _lan_failure():
    """Dashboard (Owner and Managers): Let other PCs in is on but the door didn't open, and why."""
    if not can("admin"):
        return None
    from . import network
    return network.failure(current_app)


def _recovery_prompt(u):
    """Dashboard: ask the Owner and Managers to make recovery codes until they have some (or said "Later", for 30
    days). Nobody outranks the Owner, so without codes their only way back in is a code file on the host PC."""
    if not can("admin"):
        return None
    from .recovery import recovery_left
    if recovery_left(u["id"]):
        return None
    try:
        if float(db.setting(f"recovery_prompt_until_{u['id']}", "0") or 0) > time.time():
            return None
    except ValueError:
        pass
    return u["role"]


def _fee_reminders():
    """Dashboard: the save slots waiting to be loaded in the game, fees (maintenance, repairs, customer penalties, Fleet
    Manager Pro's fines, expenses entered by hand) that reached the amount to take them out of the game's bank, and money Fleet Manager Pro
    earned the game never paid (savemoney.reminders). The Owner only: the buttons write a save slot."""
    if not can("owner"):
        return []
    from . import savemoney
    try:
        return savemoney.reminders()
    except Exception:  # noqa: BLE001  # the Dashboard never fails over this
        return []


def _hired_trucks():
    """Fleet: the hired (AI) drivers' trucks in the company's save, most worn first. Managers and the Owner."""
    if not can("admin"):
        return []
    from . import savemoney
    try:
        link = next((x for x in savemoney.links() if x["account"] == "company"), None)
        if link and game_scope() and link["game"] != game_scope():
            return []                       # 2.2.12: the save is the other game's; ATS only / ETS2 only hides it
        d = savemoney.save_details(link) if link else None
    except Exception:  # noqa: BLE001  # the Fleet page never fails over the save
        return []
    if not d or d.get("error"):
        return []
    return sorted((t for t in d["trucks"] if t.get("driver")), key=lambda t: -t["worn"])


def _worn_at():
    from . import savemoney
    return db.setting_f("worn_truck_pct", savemoney.WORN_AT) or savemoney.WORN_AT


def _autostart_prompt():
    """Dashboard: offer auto start to the Owner, on the PC that runs Fleet Manager Pro, until it's on or hidden."""
    if os.name != "nt" or not can("owner") or db.setting("autostart_prompt_hidden", "") == "1" or not _from_this_pc():
        return False
    from . import autostart
    try:
        return not autostart.is_on(current_app.config["DATA_DIR"], current_app.config.get("AUTOSTART_REG"))
    except OSError:
        return False


# ------------------------------------------------------------------ live telemetry
@bp.route("/live")
@login_required
def live():
    return render_template("live.html", drivers=users_list(), me=local_user())


@bp.route("/codriver")
@login_required
def codriver():
    """Co-driver screen: big, always-awake readings for a tablet or phone beside the wheel."""
    return render_template("codriver.html")


@bp.route("/telemetry")
@login_required
def telemetry():
    groups = {}
    for key, group, kind, off, count in layout.FIELDS:
        groups.setdefault(group, []).append({"key": key, "kind": kind, "offset": off, "count": count,
                                             "unit": layout.UNITS.get(key, "")})
    return render_template("telemetry.html", groups=groups, order=layout.GROUP_ORDER,
                           trailer_fields=layout.TRAILER_FIELDS, total=field_count(), drivers=users_list())


@bp.route("/map")
@login_required
def live_map():
    scope = game_scope()
    game = scope or (request.args.get("game") if request.args.get("game") in ("ats", "ets2") else db.setting("default_game", "ats"))
    plan = _map_plan()
    from .reports import _units
    from . import terminals
    try:
        pins = terminals.map_pins(game, user()["id"])
    except Exception:
        logging.getLogger("fmpro").exception("terminal map pins")
        pins = []
    from . import bigprojects, worldevents
    sites, site_pins = bigprojects.on_map(game)
    return render_template("map.html", events=worldevents.live(game), areas=worldevents.on_map(game), projects=sites, site_pins=site_pins, drivers=users_list(), game=game, scope=scope, plan=plan,
                           plan_fuel=_plan_fuel(game, plan), unit=_units()[0], terminal_pins=pins)


@bp.route("/map/tank")
@login_required
def map_tank():
    """The Fleet Map's On your tank, again (every 30 seconds while the page is open): {html, fill}."""
    scope = game_scope()
    game = scope or (request.args.get("game") if request.args.get("game") in ("ats", "ets2") else db.setting("default_game", "ats"))
    pf = _plan_fuel(game, _map_plan())
    from .reports import _units
    return {"html": render_template("_plan_tank.html", plan_fuel=pf, unit=_units()[0]),
            "fill": pf["tank"]["fill"] if pf and pf.get("tank") else None}


def _plan_fuel(game, plan, step=4000, live=None):
    """Diesel along a planned route: [{state, price, near, x, z, km}] in the order driven (price per litre, km from the
    start of the route), the cheapest one, and where to fill up on the fuel in your tank ("tank", when you're driving
    this game now; `live` is the telemetry values, else yours). None where the game's prices aren't used."""
    from . import fuel_prices, nextload, savegame
    if len(plan) < 2 or game not in ("ats", "ets2") or db.setting("fuel_price_game", "1") != "1":
        return None
    prices = fuel_prices.prices(game)
    per_unit = savegame.MAP_SCALE[game] / 1000 * savegame.ROAD_FACTOR      # game metres -> road km (a typical detour)
    seen, km = {}, 0.0
    for a, b in zip(plan, plan[1:]):
        seg = math.hypot(b["x"] - a["x"], b["z"] - a["z"])
        n = max(1, min(200, int(seg / step)))
        for i in range(n + 1):
            x, z = a["x"] + (b["x"] - a["x"]) * i / n, a["z"] + (b["z"] - a["z"]) * i / n
            st = fuel_prices.state_at(game, x, z)
            if st and prices.get(st):
                seen.setdefault(st, []).append((x, z, km + seg * per_unit * i / n))
        km += seg * per_unit
    if not seen:
        return None
    states = []
    for st, pts in seen.items():                        # dicts keep the order the states were first reached
        x, z, _k = pts[len(pts) // 2]
        states.append({"state": st, "price": prices[st], "near": (nextload._city_at(game, x, z) or "").title(), "x": x, "z": z,
                       "km": round(pts[0][2])})
    cheapest = min(states, key=lambda s: s["price"])
    return {"states": states, "cheapest": cheapest, "total_km": round(km),
            "tank": _tank_plan(game, plan, seen, prices, km, per_unit, cheapest, live)}


def _tank_plan(game, plan, seen, prices, total, per_unit, cheapest, live=None):
    """Where to fill up on the route with the fuel in the tank now, keeping 15% in hand (as the Live Cockpit does):
    {range_km, reach_km, total_km, state: covers|stop|now, fill: {state, price, near, km, x, z}, low: {km, near},
    cheapest_reachable}, or None when you aren't driving this game."""
    from . import advisor, nextload, savegame
    u = user()
    if live is None:
        e = HUB.get(u["id"]) if u else None
        live = (e["frame"].get("values") or {}) if e else {}
    v = live or {}
    x0, z0 = v.get("x"), v.get("z")
    if v.get("game") != game or not isinstance(x0, (int, float)) or not isinstance(z0, (int, float)) or not (x0 or z0):
        return None
    lpk, _src = advisor._l_per_km(v, u["id"] if u else None, None)
    rng = v.get("fuel_range") or ((v.get("fuel") or 0) / lpk if lpk else 0)
    if not (isinstance(rng, (int, float)) and math.isfinite(rng) and 0 < rng < 1e5):
        return None
    # where the truck is on the route: the nearest point on it (it may be part way along, or not at the start yet)
    at, off, run = 0.0, None, 0.0
    for a, b in zip(plan, plan[1:]):
        dx, dz = b["x"] - a["x"], b["z"] - a["z"]
        seg2 = dx * dx + dz * dz
        t = max(0.0, min(1.0, ((x0 - a["x"]) * dx + (z0 - a["z"]) * dz) / seg2)) if seg2 else 0.0
        d = math.hypot(a["x"] + dx * t - x0, a["z"] + dz * t - z0)
        if off is None or d < off:
            off, at = d, run + math.sqrt(seg2) * t * per_unit
        run += math.sqrt(seg2) * per_unit
    reach = at + rng / advisor.MARGIN - off * per_unit        # how far along the route you get with 15% in hand
    out = {"range_km": round(rng), "reach_km": round(max(0.0, reach - at)), "total_km": round(total - at),
           "state": "covers", "fill": None, "low": None, "cheapest_reachable": True}
    if reach >= total:
        return out
    best, near = None, 60 / per_unit * savegame.ROAD_FACTOR   # name a town only within ~60 km (straight line)
    for st, pts in seen.items():
        ok = [p for p in pts if at - 1 <= p[2] <= reach]
        if ok and (best is None or prices[st] < best["price"]):
            x, z, k = ok[-1]                                  # the furthest you can go in that state before filling up
            best = {"state": st, "price": prices[st], "near": (nextload._city_at(game, x, z, near) or "").title(),
                    "km": round(max(0.0, k - at)), "x": x, "z": z}
    lx, lz, run = plan[-1]["x"], plan[-1]["z"], 0.0           # the point where the tank gets down to 15%
    for a, b in zip(plan, plan[1:]):
        seg = math.hypot(b["x"] - a["x"], b["z"] - a["z"]) * per_unit
        if seg and run + seg >= reach:
            t = max(0.0, (reach - run) / seg)
            lx, lz = a["x"] + (b["x"] - a["x"]) * t, a["z"] + (b["z"] - a["z"]) * t
            break
        run += seg
    out["low"] = {"km": round(max(0.0, reach - at)), "near": (nextload._city_at(game, lx, lz, near) or "").title()}
    if reach - at < 1 or not best:
        out["state"] = "now"
        return out
    out.update(state="stop", fill=best, cheapest_reachable=best["state"] == cheapest["state"])
    return out


def _map_plan():
    """A route to draw on the Fleet Map (from Best next load, Distance): ?route=x,z;x,z[;x,z]&names=A|B[|C]."""
    names = (request.args.get("names") or "").split("|")
    plan = []
    for i, part in enumerate((request.args.get("route") or "").split(";")[:6]):
        try:
            x, z = (float(v) for v in part.split(","))
        except ValueError:
            return []
        if not (math.isfinite(x) and math.isfinite(z) and abs(x) < 1e7 and abs(z) < 1e7):
            return []
        plan.append({"x": x, "z": z, "name": (names[i] if i < len(names) else "").strip()[:60]})
    return plan if len(plan) >= 2 else []


@bp.route("/overlay")
def overlay():
    token = request.args.get("key", "")
    if not user():
        if not token or not db.val("SELECT id FROM users WHERE agent_token=?", (token,)):
            return redirect(url_for("auth.login", next=request.full_path))
    if not user() and token:
        from flask import g
        from .auth import units_for
        g.units_override = units_for(db.val("SELECT game_pref FROM users WHERE agent_token=?", (token,)) or "both")
    return render_template("overlay.html", solid="solid" in request.args, key=token, sound=request.args.get("sound") == "1", **overlay_options(request.args))


OVERLAY_PARTS = {"brand": "Company & driver", "speed": "Speed & limit", "gear": "Gear & RPM", "trip": "Job & trip progress",
                 "deadline": "Deadline countdown", "fuel": "Fuel & AdBlue", "hos": "Hours of Service",
                 "damage": "Damage", "clock": "Game clock", "fields": "My chosen fields (from In-game overlay)",
                 "alerts": "Logbook alerts (pop-ups)"}
OVERLAY_LAYOUTS = {"bar": "Wide bar (bottom or top of the screen)", "stack": "Column (side of the screen)",
                   "compact": "Compact (speed, trip and deadline only)"}
OVERLAY_DEFAULT = ("brand", "speed", "gear", "trip", "deadline", "fuel", "hos", "damage", "alerts")


def overlay_options(args):
    """The overlay's look from its address: ?layout=bar|stack|compact&show=speed,trip,...&scale=1.2&solid"""
    layout = args.get("layout", "bar") if args.get("layout") in OVERLAY_LAYOUTS else "bar"
    show = [p for p in (args.get("show") or "").split(",") if p in OVERLAY_PARTS]
    if not show:
        show = ["speed", "trip", "deadline", "alerts"] if layout == "compact" else list(OVERLAY_DEFAULT)
    try:
        scale = min(2.0, max(0.5, float(args.get("scale", 1))))
    except ValueError:
        scale = 1.0
    return {"layout": layout, "show": show, "scale": scale}


@bp.route("/overlay/setup")
@login_required
def overlay_setup():
    from . import ingame, overlay_fields
    from .telemetry.service import local_user
    me = user()
    token = db.val("SELECT agent_token FROM users WHERE id=?", (me["id"],)) or ""
    local = local_user()
    groups = {}
    for k, (label, group, _kind) in overlay_fields.FIELDS.items():
        groups.setdefault(group, []).append((k, label))
    return render_template("overlay_setup.html", parts=OVERLAY_PARTS, layouts=OVERLAY_LAYOUTS,
                           default=OVERLAY_DEFAULT, token=token, cfg=overlay_fields.config(me["id"]),
                           field_groups=groups, corners=overlay_fields.CORNERS, hotkeys=overlay_fields.HOTKEYS,
                           ingame_running=ingame.running(), is_local=(local == me["id"]),
                           local_name=db.val("SELECT display_name FROM users WHERE id=?", (local,)) or "",
                           can_run=(local == me["id"] or can("admin")))


@bp.route("/overlay/ingame", methods=["POST"])
@login_required
def overlay_ingame():
    """Save my in-game overlay settings, or open / close the overlay window on this PC."""
    from flask import current_app
    from . import ingame, overlay_fields
    from .telemetry.service import local_user
    me, action = user(), request.form.get("action", "save")
    if action == "save":
        f = request.form
        overlay_fields.save(me["id"], {
            "fields": f.getlist("field"), "corner": f.get("corner"), "hotkey": f.get("hotkey"),
            "opacity": f.get("opacity"), "scale": f.get("scale"), "alerts": f.get("alerts") == "1",
            "hos_warnings": f.get("hos_warnings") == "1", "only_driving": f.get("only_driving") == "1",
            "autostart": f.get("autostart") == "1", "sounds": f.get("sounds") == "1", "volume": f.get("volume")})
        flash("In-game overlay settings saved. An open overlay picks them up within a second.", "success")
        return redirect(url_for("pages.overlay_setup") + "#ingame")
    local = local_user()
    if not (local == me["id"] or can("admin")):
        abort(403)
    if action == "start":
        key = db.val("SELECT agent_token FROM users WHERE id=?", (local,))
        why = ingame.start(ingame.local_port(current_app), key)
        flash(why or "In-game overlay opened. Press its hotkey in the game to hide or show it.", "error" if why else "success")
    elif action == "stop":
        ingame.stop()
        flash("In-game overlay closed.", "success")
    return redirect(url_for("pages.overlay_setup") + "#ingame")


# ------------------------------------------------------------------ jobs / logbook
@bp.route("/jobs")
@login_required
def jobs():
    a = request.args
    where, args = ["1=1"], []
    if a.get("driver", "").isdecimal():
        where.append("j.user_id=?"); args.append(int(a["driver"]))
    if a.get("status"):
        where.append("j.status=?"); args.append(a["status"])
    if a.get("q"):
        where.append("(j.cargo LIKE ? OR j.source_city LIKE ? OR j.destination_city LIKE ?)")
        args += [f"%{a['q']}%"] * 3
    if game_scope() or a.get("game"):
        where.append("j.game=?"); args.append(game_scope() or a["game"])
    page = max(1, int(a.get("page", "1")) if a.get("page", "1").isdecimal() else 1)
    total = db.val(f"SELECT COUNT(*) FROM jobs j WHERE {' AND '.join(where)}", tuple(args), 0)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    page = min(page, max(1, (total + 24) // 25))             # past the end: show the last page
    rows = db.q(f"""SELECT j.*, u.display_name, u.color FROM jobs j JOIN users u ON u.id=j.user_id
                    WHERE {' AND '.join(where)} ORDER BY j.started_at DESC LIMIT 25 OFFSET ?""",  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
                tuple(args) + ((page - 1) * 25,))
    from .ops import demo_counts
    from . import job_finish
    scope, local = _lost_scope()
    lost = len(job_finish.abandoned(scope))
    check = job_finish.found(scope, local, fresh=bool(a.get("check"))) if lost else []
    missing = None
    if a.get("check"):                       # the abandoned loads the save doesn't show delivered
        got = {j["id"] for j, _m, _s in check}
        missing = [j for j in job_finish.abandoned(scope) if j["id"] not in got]
    return render_template("jobs.html", rows=rows, total=total, page=page, pages=max(1, (total + 24) // 25),
                           drivers=users_list(), a=a, demo=demo_counts() if can("admin") else (0, 0),
                           lost=lost, check=check if a.get("check") else None, found_n=len(check),
                           missing=missing, scan_days=job_finish.SCAN_DAYS)


def _lost_scope():
    """Whose abandoned loads this person checks (None: everyone's, for Managers and the Owner), and the driver
    playing on this PC (None when the request isn't from it)."""
    return (None if can("dispatcher") else user()["id"]), (user()["id"] if _is_local() else None)


def _lost_found():
    """Dashboard: the abandoned loads the save shows delivered and not paid yet: (count, what they paid)."""
    from . import job_finish
    try:
        f = job_finish.found(*_lost_scope())
    except Exception:  # noqa: BLE001  # never break the Dashboard
        current_app.logger.exception("abandoned loads in the save")
        return None
    return (len(f), sum(m["revenue"] or 0 for _j, m, _s in f)) if f else None


@bp.route("/jobs/abandoned/pay", methods=["POST"])
@login_required
def jobs_abandoned_pay():
    """Pay the abandoned loads Check abandoned loads found in the save. Each is looked for again first (newest first,
    so two loads of one run can't both take the same pay)."""
    from . import job_finish as jf
    u = user()
    want = {int(i) for i in request.form.getlist("ids") if i.isdecimal()}
    mine = jf.abandoned(None if can("dispatcher") else u["id"])
    paid = held = 0
    for j in mine:
        if j["id"] not in want:
            continue
        found, _save = jf.lookup(j, _is_local() and j["user_id"] == u["id"])
        if not found:
            continue
        res = jf.deliver(j["id"], u["id"], can("admin"), found["revenue"], found["km"], True, reopen=True)
        paid += res == "paid"
        held += res == "held"
    if paid or held:
        flash(f"{paid} load(s) delivered and paid" + (f", {held} waiting for a manager's approval" if held else "")
              + ".", "success")
    else:
        flash("None of those loads were found in the save any more.", "error")
    return redirect(url_for("pages.jobs", check=1))


@bp.route("/jobs/abandoned/drop", methods=["POST"])
@login_required
def jobs_abandoned_drop():
    """Close the ticked abandoned loads as not delivered: they stop being asked about and looked for in the save."""
    from . import job_finish as jf
    u = user()
    want = {int(i) for i in request.form.getlist("lost") if i.isdecimal()}
    mine = {j["id"] for j in jf.abandoned(None if can("dispatcher") else u["id"])}
    n = sum(jf.confirm_lost(jid, u["id"]) for jid in want & mine)
    flash(f"{n} load(s) closed as not delivered." if n else "None of those loads could be closed.",
          "success" if n else "error")
    return redirect(url_for("pages.jobs", check=1))


@bp.route("/jobs/<int:jid>")
@login_required
def job_detail(jid):
    j = db.one("""SELECT j.*, u.display_name, u.color, t.brand truck_brand, t.model truck_model, t.plate truck_plate
                  FROM jobs j JOIN users u ON u.id=j.user_id LEFT JOIN trucks t ON t.id=j.truck_id WHERE j.id=?""", (jid,))
    if not j:
        abort(404)
    events = db.q("SELECT * FROM job_events WHERE job_id=? ORDER BY created_at", (jid,))
    points = db.q("SELECT t, x, z, speed FROM job_points WHERE job_id=? ORDER BY t", (jid,))
    fin = None
    if j["status"] in ("in_progress", "abandoned") and (j["user_id"] == user()["id"] or can("dispatcher")):
        from . import job_finish
        fin = {"running": j["status"] == "in_progress" and job_finish.still_running(j), "looked": False,
               "closed": j["status"] == "abandoned"}
        if fin["closed"] and any(e["kind"] in ("abandoned", "cancelled") for e in events):
            fin = None                       # a person said it wasn't delivered (or the game cancelled it)
        if request.args.get("save") and not fin["running"]:
            found, save = job_finish.lookup(j, _is_local() and j["user_id"] == user()["id"])
            fin |= {"looked": True, "match": found, "save": save}
    ep = None
    if j["status"] == "delivered":
        from . import episode
        from .auth import current_units
        pay_ok = j["user_id"] == user()["id"] or can("dispatcher")     # the money is the driver's and the dispatchers'
        cfg = episode.config(user()["id"])
        ep = {"cfg": cfg, "pay": pay_ok and request.args.get("pay") == "1", "pay_ok": pay_ok}
        ep["notes"] = episode.notes(j, cfg, current_units() == "imperial", db.setting("currency", "$") or "$", ep["pay"])
    from . import terminals
    branch_review = (j["status"] == "pending_review" and not perms.has("job_review")
                     and terminals.manages_job(user()["id"], j))
    from . import scorecard
    sc = {"moments": scorecard.moments(jid), "comments": scorecard.comments(jid), "KINDS": scorecard.KINDS}
    sc["counts"] = {k: sum(1 for m in sc["moments"] if m["kind"] == k) for k in scorecard.KINDS}
    sc["score"] = scorecard.drive_score(j, sc["counts"]) if j["status"] == "delivered" else None
    return render_template("job_detail.html", j=j, events=events, points=points, fin=fin, episode=ep,
                           branch_review=branch_review, sc=sc)


@bp.route("/jobs/episode-settings", methods=["POST"])
@login_required
def episode_settings():
    """Episode notes: this member's channel name and extra tags."""
    from . import episode
    from .auth import safe_next
    episode.save(user()["id"], {"channel": request.form.get("channel", ""), "tags": request.form.get("tags", "")})
    flash("Episode notes settings saved.", "success")
    return redirect(safe_next(request.form.get("next"), url_for("pages.jobs")))


@bp.route("/jobs/<int:jid>/finish", methods=["POST"])
@login_required
def job_finish(jid):
    """A load delivered in the game that the app still shows in progress: mark it delivered (pay from the save, or
    typed in), or close it as not delivered. A load closed as abandoned can still be paid from the save."""
    from . import job_finish as jf
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j:
        abort(404)
    u = user()
    if j["user_id"] != u["id"] and not can("dispatcher"):
        abort(403)
    back = redirect(url_for("pages.job_detail", jid=jid))
    how = request.form.get("how")
    closed = j["status"] == "abandoned"
    if j["status"] != "in_progress" and not (closed and how == "save"):
        flash("This load isn't in progress any more.", "error")
        return back
    if not closed and jf.still_running(j):
        flash("The game is running this load right now: deliver it there and it's recorded by itself.", "error")
        return back
    if how == "drop":
        if jf.drop(jid, u["id"]):
            flash(f"Load #{jid} closed as not delivered.", "success")
        return back
    if how == "save":
        found, _save = jf.lookup(j, _is_local() and j["user_id"] == u["id"])
        if not found:
            flash("This delivery isn't in the save. Save the game after delivering, or type in what it paid.", "error")
            return back
        res = jf.deliver(jid, u["id"], can("admin"), found["revenue"], found["km"], True, reopen=closed)
    elif how == "typed":
        res = jf.deliver(jid, u["id"], can("admin"), num("revenue", 0, 1e7),
                         unit_num("driven_km", "dist", 0, 20000, None), False)
    else:
        abort(400)
    if res == "paid":
        flash(f"Load #{jid} delivered and paid.", "success")
    elif res == "held":
        flash(f"Load #{jid} marked delivered: a manager approves it before it's paid.", "success")
    else:
        flash("This load isn't in progress any more.", "error")
    return back


@bp.route("/jobs/new", methods=["GET", "POST"])
@login_required
def job_new():
    if request.method == "POST":
        u = user()
        uid = opt_id("user_id", "users") if can("dispatcher") else u["id"]
        uid = uid or u["id"]
        km = num("driven_km", 0, 20000)
        if request.form.get("dist_unit") == "mi":
            km = min(20000, km * KM_PER_MI)
        now = time.time()
        from . import cdl, medcard
        held = [f for f, no in (("no-licence", cdl.blocked(uid)), ("no-medical-card", medcard.blocked(uid))) if no]
        needs_review = (db.setting("require_manual_approval") == "1" or bool(held)) and not can("admin")
        jid = db.insert("jobs", user_id=uid, truck_id=opt_id("truck_id", "trucks"), source="manual",
                        status="pending_review" if needs_review else "delivered", game=txt("game", 8) or "ats",
                        source_city=txt("source_city", 64), source_company=txt("source_company", 64),
                        destination_city=txt("destination_city", 64), destination_company=txt("destination_company", 64),
                        cargo=txt("cargo", 64), cargo_mass=unit_num("cargo_mass", "mass", 0, 200000) if "cargo_mass" in request.form
                        else num("cargo_mass_t", 0, 200) * 1000, planned_km=km,
                        driven_km=km, revenue=num("revenue", 0, 1e7), income=num("revenue", 0, 1e7),
                        fuel_used=unit_num("fuel_used", "vol", 0, 10000), tolls=num("tolls", 0, 1e5), fines=num("fines", 0, 1e6),
                        cargo_damage=num("cargo_damage_pct", 0, 100) / 100, notes=txt("notes", 1000), flags=",".join(held) if needs_review else "",
                        started_at=now, finished_at=now)
        if not needs_review:
            economy.settle_job(jid)
            flash("Job logged and paid.", "success")
        else:
            from . import terminals
            branch = terminals.waiting_manager(jid)
            for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner')") + ([{"id": branch}] if branch else []):
                db.notify(m["id"], f"Manual job #{jid} is waiting for approval.", f"/jobs/{jid}", "warning")
            flash("Job submitted — a manager will review it.", "success")
        return redirect(url_for("pages.job_detail", jid=jid))
    return render_template("job_new.html", drivers=users_list(),
                           trucks=db.q("SELECT * FROM trucks WHERE status NOT IN ('sold','returned') ORDER BY brand"))


@bp.route("/jobs/<int:jid>/review", methods=["POST"])
@login_required(role="admin")
def job_review(jid):
    j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j:
        abort(404)
    action = request.form.get("action")
    if action == "approve" and j["status"] == "pending_review":
        from . import bank
        with bank.lock:                 # a double click or two managers at once must not pay the job twice
            again = db.val("SELECT status FROM jobs WHERE id=?", (jid,)) == "pending_review"
            if again:
                db.update("jobs", jid, status="delivered", reviewed_by=user()["id"])
                economy.settle_job(jid)
        if again:
            db.notify(j["user_id"], f"Your job #{jid} was approved.", f"/jobs/{jid}", "success")
    elif action == "reject" and j["status"] == "pending_review":
        db.update("jobs", jid, status="rejected", reviewed_by=user()["id"])
        db.notify(j["user_id"], f"Your job #{jid} was rejected.", f"/jobs/{jid}", "error")
    elif action == "clear_flags":
        db.update("jobs", jid, flags="", reviewed_by=user()["id"])
    elif action == "delete":
        db.ex("DELETE FROM job_points WHERE job_id=?", (jid,))
        db.ex("DELETE FROM job_events WHERE job_id=?", (jid,))
        db.ex("UPDATE ledger SET job_id=NULL WHERE job_id=?", (jid,))
        for t_ in ("drive_moments", "drive_comments", "safe_trip_paid", "safety_paid"):   # 2.2.07: an id SQLite reuses starts clean
            db.ex(f"DELETE FROM {t_} WHERE job_id=?", (jid,))  # nosec B608  # table names are fixed in the code
        db.ex("UPDATE roadside_events SET job_id=NULL WHERE job_id=?", (jid,))   # kept: they count for the safety rating
        db.ex("UPDATE contracts SET job_id=NULL WHERE job_id=?", (jid,))
        db.ex("DELETE FROM jobs WHERE id=?", (jid,))
        db.audit(user()["id"], "delete job", f"#{jid}")
        flash(f"Job #{jid} deleted (ledger entries kept).", "success")
        return redirect(url_for("pages.jobs"))
    db.audit(user()["id"], f"job {action}", f"#{jid}")
    return redirect(url_for("pages.job_detail", jid=jid))


# ------------------------------------------------------------------ dispatch
@bp.route("/dispatch")
@login_required
def dispatch():
    rows = db.q(f"""SELECT c.*, u.display_name assignee, u.color, k.name crew, x.arrive_at crew_arrives FROM contracts c
                   LEFT JOIN users u ON u.id=c.assigned_user_id LEFT JOIN crew k ON k.id=c.crew_id
                   LEFT JOIN crew_trips x ON x.contract_id=c.id AND x.status='going'
                   WHERE 1=1{game_sql("c.game")[0]}
                   ORDER BY CASE c.status WHEN 'assigned' THEN 0 WHEN 'open' THEN 1 ELSE 2 END,
                   c.created_at DESC LIMIT 200""", game_sql()[1])  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    profiles = {}
    if _is_local():                                   # saves live on this PC: only offered to its own browser
        from . import savegame
        for g in ("ats", "ets2"):
            try:
                profiles[g] = savegame.list_profiles(g, current_app.config.get("SAVE_DIRS"))
            except OSError:
                profiles[g] = []
    from . import customers
    table = customers.reps()
    deals = {g: customers.running(g) for g in ("ats", "ets2")}
    for c in rows:
        c["rep_from"] = customers.rep_of(table, c["game"], c["source_company"])
        c["rep_to"] = customers.rep_of(table, c["game"], c["destination_company"])
        c["deal"] = customers.bonus_for(deals.get(c["game"], []), c["source_company"], c["destination_company"], c["cargo"]) \
            if (c["source_company"] or c["destination_company"]) else None
    from . import contracts, latecheck
    contracts.mark_due(rows)
    rows = [c for s in ("assigned", "open") for c in contracts.soonest([r for r in rows if r["status"] == s])] + [
        r for r in rows if r["status"] not in ("assigned", "open")]
    latecheck.mark(rows)
    from . import bigprojects, crewloads, distance, linkup, relief, worldevents
    distance.mark(rows)
    bigprojects.mark(rows)
    worldevents.mark(rows)
    relief.mark(rows)
    own = {r["contract_id"] for r in db.q("SELECT contract_id FROM cargo_loads WHERE state='open'")}
    for c in rows:
        c["own_cargo"] = c["id"] in own
    cargo = cargo_options()                              # loads the base lists too
    from . import companytypes
    types, kind_names = {g: companytypes.by_city(g, _RAW_LISTS) for g in ("ats", "ets2")}, companytypes.labels()
    for c in rows:                                       # what kind of place each contract's companies are
        for end, side in (("from", "source"), ("to", "destination")):
            kinds = companytypes.shown(types.get(c["game"], {}), c[side + "_city_id"], c[side + "_company"])
            c["kind_" + end] = ", ".join(kind_names[k] for k in kinds if companytypes.KINDS[k] != "other")
    return render_template("dispatch.html", rows=rows, drivers=users_list(), cargo=cargo, kinds=kind_names, off_ids=timeoff.off_ids(), crew=crewloads.choices(),
                           form_game=game_scope() or db.setting("default_game", "ats"), profiles=profiles, peers=linkup.peers() if linkup.accepts("load") else [])


@bp.route("/company-finder")
@login_required
def company_finder():
    """Every company depot in the game as a table: which cities a company is in, which companies a city has, and what kind
    of place each one is."""
    from . import companytypes
    co = cargo_options()
    rows = {}
    for g in ("ats", "ets2"):
        d = co.get(g) or {}
        cities = {c[0]: c for c in d.get("cities") or []}
        out = []
        for cid, names in (d.get("depots") or {}).items():
            c = cities.get(cid)
            label = c[2] if c else cid
            city, _, region = label.rpartition(", ") if c and label != c[1] and ", " in label else (label, "", "")
            out.extend([n, city, region, k, cid] for n, kinds in zip(names, d["types"][cid]) for k in kinds)
        out.sort(key=lambda r: (r[0].lower(), r[1].lower(), r[3]))
        rows[g] = out
    return render_template("company_finder.html", rows=rows, cargo=co, kinds=companytypes.labels(), kind_keys=companytypes.KINDS, local=_is_local(),
                           form_game=game_scope() or db.setting("default_game", "ats"))


@bp.route("/company-finder/type", methods=["POST"])
@login_required
def company_type():
    """The owner corrects what kind of place a company is, in one city or in all of them."""
    from . import companytypes
    if not can("owner"):
        abort(403)
    f = request.form
    game, was, kind = f.get("game", ""), f.get("was", ""), f.get("kind", "")
    if game not in ("ats", "ets2") or was not in companytypes.KINDS or (kind and kind not in companytypes.KINDS):
        abort(400)
    cargo_options()                                      # loads the base lists
    company, city = f.get("company", "")[:64], f.get("city_id", "")[:40]
    if companytypes.correct(game, _RAW_LISTS, city, company, was, kind, f.get("where") == "all", user()["id"]):
        db.audit(user()["id"], "company type changed", f"{game}: {company}, {was} to {kind or 'automatic'}"
                 + ("" if f.get("where") == "all" else f" in {city}"))
        flash("Company type saved.", "success")
    else:
        flash("That company isn't in the list any more. Nothing was changed.", "error")
    return redirect(url_for("pages.company_finder"))


def _is_local():
    import ipaddress
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


@bp.route("/dispatch/scan-mods", methods=["POST"])
@login_required
def dispatch_scan_mods():
    """Find the companies and cities map mods add, and the cargo cargo mods add, from the newest save of each game
    on this PC and the mods its profile has switched on."""
    from . import savegame, mapmods
    if not can("dispatcher"):
        abort(403)
    if not _is_local():
        flash("Scanning for map mods only works from a browser on the PC where the game is installed.", "error")
        return redirect(url_for("pages.company_finder"))
    cargo_options()                                      # loads the base lists
    said = []
    for g, label in (("ats", "ATS"), ("ets2", "ETS2")):
        try:
            profs = savegame.list_profiles(g, current_app.config.get("SAVE_DIRS"))
        except OSError:
            profs = []
        newest = max((s for p in profs for s in p["saves"]), key=lambda s: s["time"], default=None)
        if not newest:
            continue
        libs = current_app.config.get("STEAM_LIBRARIES")          # tests point this at a temp folder
        try:
            gdirs = ([os.path.join(x, "steamapps", "common", GAME_DIRS[g]) for x in libs] if libs is not None
                     else [d for gid, _f, d in _game_dirs() if gid == g])
            libs = _steam_libraries() if libs is None else libs
        except Exception:  # nosec B110  # no Steam found: the Documents mod folder only
            libs, gdirs = [], []
        prof_dir = os.path.dirname(os.path.dirname(newest["dir"]))
        names = mapmods.mod_names(g, prof_dir, libs, gdirs)
        try:
            n, cities, cos, named, n_cargo = mapmods.scan(g, os.path.join(newest["dir"], "game.sii"), _RAW_LISTS, names,
                                                              lambda ids: mapmods.mod_layouts(g, prof_dir, ids, libs))  # noqa: B023  # used at once
        except (savegame.SaveError, OSError, ValueError) as e:
            said.append(f"{label}: couldn't read the save ({e})")
            continue
        said.append((f"{label}: {n} map-mod depots ({cities} cities, {named} named from your mods; {cos} companies)" if n
                     else f"{label}: no map-mod depots (base game and DLC only)")
                    + (f", {n_cargo} mod cargo" if n_cargo else ", no mod cargo"))
    if not said:
        flash("No saves found on this PC. Load your profile in the game and save once, then scan again.", "error")
    else:
        db.audit(user()["id"], "map mods scanned", "; ".join(said)[:300])
        flash("Map mods scanned from your newest saves. " + "; ".join(said) + ".", "success")
    return redirect(url_for("pages.company_finder"))


def _contract_km(c):
    """The Distance page's km between a contract's cities, or None."""
    from . import distance
    row = dict(c)
    distance.mark([row])
    return row["km"]


@bp.route("/dispatch/<int:cid>/to-game", methods=["POST"])
@login_required
def dispatch_to_game(cid):
    """Write the contract into the game as a new save slot (see fmpro/savegame.py)."""
    from . import savegame
    c = db.one("SELECT * FROM contracts WHERE id=?", (cid,)) or abort(404)
    u = user()
    if not (can("dispatcher") or c["assigned_user_id"] == u["id"]):
        abort(403)
    if not _is_local():
        flash("Sending a contract to the game only works from a browser on the PC where the game is installed.", "error")
        return redirect(url_for("pages.dispatch"))
    from . import linkup
    if linkup.load_refusal(c, "game"):
        flash(linkup.load_refusal(c, "game"), "error")
        return redirect(url_for("pages.dispatch"))
    if c["crew_id"] and c["status"] == "assigned":
        flash("A crew driver has that load. Take it back first to drive it yourself.", "error")
        return redirect(url_for("pages.dispatch"))
    if c["status"] not in ("open", "assigned"):
        flash("Only open or assigned contracts can be sent to the game.", "error")
        return redirect(url_for("pages.dispatch"))
    from . import registration
    driver_ = c["assigned_user_id"] or u["id"]
    if registration.holds(driver_, c["game"]):
        flash("Dispatch blocked: " + "; ".join(registration.holds(driver_, c["game"])) + ".", "error")
        return redirect(url_for("pages.dispatch"))
    for note in registration.dispatch_notes(driver_, c["game"]):
        flash(note + ".", "warn")
    wanted = request.form.get("save", "")
    choices = {s["dir"]: (p, s) for p in savegame.list_profiles(c["game"], current_app.config.get("SAVE_DIRS"))
               for s in p["saves"][:8]}
    if wanted not in choices:
        flash("Pick one of your saves from the list.", "error")
        return redirect(url_for("pages.dispatch"))
    profile, save = choices[wanted]
    market = "cargo" if request.form.get("market") == "cargo" else "freight"
    lists, xy = savegame.load_static(RES)
    from . import mapmods
    lists = mapmods.for_save_writer(c["game"], lists)
    title = f"Fleet Manager Pro - Contract #{cid}"
    unit_kg = None
    if market == "cargo":
        # weight per unit from the fleet's own deliveries of this cargo; the save writer estimates if unknown
        row = db.one("SELECT AVG(cargo_mass * 1.0 / unit_count) AS kg FROM jobs "
                     "WHERE cargo_id=? AND cargo_mass>0 AND unit_count>0", (c["cargo_id"] or "",))
        unit_kg = row["kg"] if row and row["kg"] else None
    try:
        r = savegame.send_contract(c["game"], profile["dir"], save["dir"], c, lists, xy.get(c["game"], {}), title,
                                   market, unit_kg, _installed(c["game"]) if market == "cargo" else (), lambda: _contract_km(c))
    except savegame.SaveError as e:
        flash(f"Couldn't put contract #{cid} into the game: {e}", "error")
        return redirect(url_for("pages.dispatch"))
    except (OSError, ValueError) as e:
        flash(f"Couldn't write the save: {e}", "error")
        return redirect(url_for("pages.dispatch"))
    names = {(x["id"]): x["name"] for x in lists.get("companies", {}).get(c["game"], [])}
    cities = {(x["id"]): x["name"] for x in lists.get("cities", {}).get(c["game"], [])}
    src, dst = r["source"], r["target"]
    db.update("contracts", cid, game_slot=title, sent_at=time.time(),
              source_city_id=src[1], destination_city_id=dst[1],
              source_company=c["source_company"] or "", destination_company=c["destination_company"] or "")
    if c["status"] == "open" and not can("dispatcher"):
        db.update("contracts", cid, status="assigned", assigned_user_id=u["id"])
    db.audit(u["id"], "contract sent to game", f"#{cid} -> {profile['name']}" + (" (Cargo Market)" if market == "cargo" else ""))
    dist = units.dist(r['km'], c["game"])            # the contract's game: ATS in miles and pounds, ETS2 metric
    if market == "cargo":
        body = (r.get("body") or "your").replace("_", " ")
        kg = r.get("kg")
        weight = units.mass(kg, c["game"]) if kg else None
        flash(f"Contract #{cid} is in {c['game'].upper()} profile \"{profile['name']}\" as the save \"{title}\". "
              f"In the game: Load game, pick that save. The Cargo Market job is already running with the cargo loaded "
              f"on your own trailer: {r['units']} units of {r['cargo'].replace('_', ' ')}"
              + (f" ({weight})" if weight else " (weight estimated: this fleet hasn't hauled that cargo yet)")
              + f", from {names.get(src[0], src[0])} in {cities.get(src[1], src[1])} to {names.get(dst[0], dst[0])}, "
              f"{cities.get(dst[1], dst[1])} ({dist}). Drive straight to the delivery. Your other saves were not changed."
              + (f" Note: none of this save's jobs for that cargo use a {body} trailer like yours." if r.get("fits") is False else ""),
              "success")
        return redirect(url_for("pages.dispatch"))
    flash(f"Contract #{cid} is in {c['game'].upper()} profile \"{profile['name']}\" as the save \"{title}\". "
          f"In the game: Load game, pick that save, then open the freight market at "
          f"{names.get(src[0], src[0])} in {cities.get(src[1], src[1])}: the job to "
          f"{names.get(dst[0], dst[0])}, {cities.get(dst[1], dst[1])} ({dist}) is waiting there. "
          f"Take it within about {r['hours_to_take']} in-game hours"
          + (f" (it takes the place of the {r['replaces'].replace('_', ' ')} job there). " if r.get("replaces") else ". ")
          +
          f"Your other saves were not changed.", "success")
    return redirect(url_for("pages.dispatch"))


@bp.route("/dispatch/new", methods=["POST"])
@login_required(role="dispatcher")
def dispatch_new():
    def city(field):
        """(city id, city name) from the dropdown, or a typed name."""
        v = request.form.get(field + "_pick", "")
        if "|" in v:
            cid_, name = (x.strip()[:64] for x in v.split("|", 1))
            return (cid_ if re.fullmatch(r"[a-z0-9_]*", cid_) else ""), name
        return "", txt(field, 64)
    source_city_id, source_city = city("source_city")
    dest_id, dest = city("destination_city")
    if not dest:
        flash("Destination city is required.", "error")
        return redirect(url_for("pages.dispatch"))
    hours = num("deadline_hours", 0, 24 * 90)
    from . import contracts, crewloads
    crew_id = crewloads.picked(request.form.get("assigned_user_id"))
    assignee = None if crew_id else opt_id("assigned_user_id", "users")
    if assignee and timeoff.refusal(assignee):
        flash(timeoff.refusal(assignee) + " Leave the load open or pick someone else.", "error")
        return redirect(url_for("pages.dispatch"))
    from . import registration
    game_ = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else "ats"
    stop, expired_ = (registration.holds(assignee, game_), registration.dispatch_notes(assignee, game_)) if assignee else ([], [])
    if stop:
        flash("Dispatch blocked: " + "; ".join(stop) + ". Or leave the load open.", "error")
        return redirect(url_for("pages.dispatch"))
    pick = request.form.get("cargo_pick", "")
    cargo_id, cargo_name = "", ""
    if pick == "__other":
        cargo_name = txt("cargo", 64)
    elif "|" in pick:
        cargo_id, cargo_name = (x.strip()[:64] for x in pick.split("|", 1))
        if not re.fullmatch(r"[a-z0-9_.]*", cargo_id):
            cargo_id = ""
    elif not pick:
        cargo_name = txt("cargo", 64)          # older form / API callers
    game = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else "ats"

    def company(field):
        v = request.form.get(field + "_pick", "")
        return txt(field, 64) if v in ("__other", "") else v.strip()[:64]
    opts = cargo_options()[game]
    depots, all_cities = opts["depots"], opts["cities"]
    for which, label in (("source", "From"), ("destination", "To")):
        cid_, name_ = (source_city_id, source_city) if which == "source" else (dest_id, dest)
        if cid_ or not name_:
            continue
        same = [c for c in all_cities if c[1].lower() == name_.lower()]
        co = company(which + "_company").lower()
        if co and len(same) > 1:
            same = [c for c in same if co in {n.lower() for n in depots.get(c[0], [])}] or same
        if len(same) == 1:
            cid_ = same[0][0]
        elif len(same) > 1:
            flash(f"There is more than one {name_}: " + " / ".join(c[2] for c in same) +
                  f". Pick the right one in the {label} city list.", "error")
            return redirect(url_for("pages.dispatch"))
        if which == "source":
            source_city_id = cid_
        else:
            dest_id = cid_
    min_mass_t, problem = contract_min_mass(game)
    if problem:
        flash(problem, "error")
        return redirect(url_for("pages.dispatch"))
    picked = {}
    for field, city_id, city_name, label in (("source_company", source_city_id, source_city, "From"),
                                             ("destination_company", dest_id, dest, "To")):
        name = picked[field] = company(field)
        if not name:
            continue
        if not city_name:
            flash(f"Pick the {label} city first: only companies in that city can be chosen.", "error")
            return redirect(url_for("pages.dispatch"))
        if city_id in depots and name.lower() not in {n.lower() for n in depots[city_id]}:
            flash(f"{name} has no depot in {city_name}. Pick one of the companies listed for that city.", "error")
            return redirect(url_for("pages.dispatch"))
    cid = db.insert("contracts", source_company=picked["source_company"],
                    destination_company=picked["destination_company"], title=txt("title", 100) or f"Load to {dest}", game=game,
                    source_city=source_city, destination_city=dest, source_city_id=source_city_id,
                    destination_city_id=dest_id, cargo=cargo_name, cargo_id=cargo_id,
                    min_mass_t=min_mass_t, bonus=num("bonus", 0, 1e7),
                    priority=request.form.get("priority") if request.form.get("priority") in ("low", "normal", "high", "urgent") else "normal",
                    deadline_h=hours or None, assigned_user_id=assignee,
                    status="assigned" if assignee else "open", notes=txt("notes", 1000),
                    created_by=user()["id"], created_at=time.time())
    for note in expired_:
        flash(note + ".", "warn")
    if assignee:
        db.notify(assignee, f"New dispatch: {dest} — check Dispatch.", "/dispatch", "info")
    economy.webhook("event", f"📋 New contract #{cid}: **{cargo_name or 'any cargo'}** → **{dest}** "
                             f"(bonus {db.setting('currency', '$')}{num('bonus', 0, 1e7):,.0f})")
    if crew_id:
        ok, text = contracts.assign(cid, f"crew:{crew_id}", user()["id"])
        flash(f"Contract #{cid} posted. {text}" + ("" if ok else " It's open to everyone."), "success" if ok else "error")
        return redirect(url_for("pages.dispatch"))
    if request.form.get("share") == "1" and not assignee:
        from . import linkup
        ok, text = linkup.share_load(cid, True, user()["id"])
        flash(text, "success" if ok else "error")
    flash("Contract posted. Click Send to game on its row to put it into your game, in the freight market or as a "
          "Cargo Market job." if _is_local() else "Contract posted.", "success")
    return redirect(url_for("pages.dispatch"))


@bp.route("/dispatch/<int:cid>/<action>", methods=["POST"])
@login_required
def dispatch_action(cid, action):
    c = db.one("SELECT * FROM contracts WHERE id=?", (cid,))
    if not c:
        abort(404)
    u = user()
    from . import linkup
    if linkup.load_refusal(c, action):
        flash(linkup.load_refusal(c, action), "error")
        return redirect(url_for("pages.dispatch"))
    if action == "claim" and c["status"] == "open":
        from . import compliance
        hold = compliance.holds(u["id"], c["game"])
        if hold:
            flash("Dispatch blocked: " + "; ".join(hold), "error")
            return redirect(url_for("pages.dispatch"))
        if timeoff.refusal(u["id"]):
            flash("You're on time off, so you can't claim loads: " + timeoff.refusal(u["id"]), "error")
            return redirect(url_for("pages.dispatch"))
        db.update("contracts", cid, assigned_user_id=u["id"], status="assigned")
        if c["link_from"]:
            flash(f"Asked {c['link_from']} for load #{cid}. Wait for their answer before you pick it up.", "info")
        from . import registration
        for note in registration.dispatch_notes(u["id"], c["game"]):
            flash(note + ".", "warn")
    elif action == "release" and c["assigned_user_id"] == u["id"] and c["status"] == "assigned":
        db.update("contracts", cid, assigned_user_id=None, status="open")
    elif action == "crew" and can("dispatcher"):
        from . import contracts, crewloads
        pick = request.form.get("crew", "")
        if pick and not crewloads.picked(pick):
            abort(400)
        ok, text = contracts.assign(cid, pick or None, u["id"])
        flash(text, "success" if ok else "error")
    elif action in ("cancel", "reopen", "complete") and can("dispatcher"):
        from . import crewloads
        if crewloads.under_way(cid):
            flash(crewloads.release(cid)[1], "error")
            return redirect(url_for("pages.dispatch"))
        if action == "complete":
            from . import contracts
            flash(*contracts.complete(c, u["id"]))       # pays the bonus if a delivery earned it
        else:
            db.update("contracts", cid, status="cancelled" if action == "cancel" else "open", completed_at=None, deadline=None, crew_id=None,
                      **({"link_taken": "", "link_by": ""} if action == "reopen" else {}))
            from . import bigprojects, relief
            if action == "cancel" and relief.running(cid):
                flash("That's a relief load, so another one is posted in its place. To stop them, use Stop relief loads on the World Events page.", "info")
            if action == "cancel" and bigprojects.running(cid):
                flash("That load is for a project, so it goes back on the project's list and is posted again. To stop that, set the project's loads to 0 on its page.", "info")
    else:
        abort(403)
    return redirect(url_for("pages.dispatch"))


# ------------------------------------------------------------------ fleet


@bp.route("/fleet")
@login_required
def fleet():
    from . import trailer_wear
    trucks = db.q("""SELECT t.*, u.display_name driver, g.city garage, tm.name terminal,
                     (SELECT COUNT(*) FROM jobs WHERE truck_id=t.id AND status='delivered') jobs
                     FROM trucks t LEFT JOIN users u ON u.id=t.assigned_user_id LEFT JOIN garages g ON g.id=t.garage_id
                     LEFT JOIN terminals tm ON tm.id=t.terminal_id AND tm.status='open'
                     WHERE 1=1""" + truck_sql("t.game")[0] + """ ORDER BY t.status IN ('sold','returned'), t.brand, t.model""", truck_sql()[1])  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    trailers = db.q("""SELECT tr.*, g.city garage FROM trailers tr LEFT JOIN garages g ON g.id=tr.garage_id
                       ORDER BY tr.status IN ('sold','returned'), tr.name""")
    tleases = {r["trailer_id"]: r["id"] for r in db.q("SELECT id, trailer_id FROM trailer_leases WHERE status IN ('active','matured')")}
    for tr in trailers:
        tr["lease_id"] = tleases.get(tr["id"])
        tr["wear_left"] = trailer_wear.pct(tr) if tr["wear_user"] is not None else None
    t_spent = {r["trailer_id"]: r["s"] for r in db.q("SELECT trailer_id, SUM(cost) s FROM maintenance WHERE trailer_id IS NOT NULL GROUP BY trailer_id")}
    for tr in trailers:
        tr["maint_spent"], tr["repair_est"] = t_spent.get(tr["id"]) or 0, maint_schedule.price(None, "repair", tr["id"])
        tr["label"] = trailer_wear.label(tr)
    garages = db.q("""SELECT g.*, (SELECT COUNT(*) FROM trucks WHERE garage_id=g.id AND status NOT IN ('sold','returned')) used,
                      (SELECT COUNT(*) FROM users WHERE garage_id=g.id AND status!='removed') drivers,
                      (SELECT COUNT(*) FROM trailers WHERE garage_id=g.id AND status NOT IN ('sold','returned')) trailers_here
                      FROM garages g WHERE 1=1""" + game_sql("g.game")[0] + """ ORDER BY city""", game_sql()[1])  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    maint = db.q("""SELECT m.*, t.brand, t.model, t.plate, tr.name trailer, u.display_name FROM maintenance m
                    LEFT JOIN trucks t ON t.id=m.truck_id LEFT JOIN trailers tr ON tr.id=m.trailer_id LEFT JOIN users u ON u.id=m.user_id
                    ORDER BY m.created_at DESC LIMIT 15""")
    rate = db.setting_f("repair_cost_per_pct", 40)
    spent = {r["truck_id"]: r["s"] for r in db.q("SELECT truck_id, SUM(cost) s FROM maintenance GROUP BY truck_id")}
    leases = {r["truck_id"]: r["id"] for r in db.q("SELECT id, truck_id FROM leases WHERE status IN ('active','matured')")}
    from .ops import dealer_price
    for t in trucks:
        t["lease_id"] = leases.get(t["id"])
        t["new_price"] = dealer_price(t["brand"], t["model"]) or 0
        t["value"] = fleetplus.truck_value(t)                           # what a dealer pays for it today
        wear = [t["wear_engine"] or 0, t["wear_transmission"] or 0, t["wear_cabin"] or 0, t["wear_chassis"] or 0, t["wear_wheels"] or 0]
        t["since_service"] = max(0, (t["odometer"] or 0) - (t["last_service_odo"] or 0))
        t["service_due"] = not t.get("quick_job") and t["since_service"] >= (t["service_interval_km"] or 50000)
        t["wear_max"] = max(wear)
        t["wear_total"] = sum(wear) * 100                    # same measure the in-game repair charge uses
        t["repair_est"] = economy.repair_price(t["id"])
        t["maint_spent"] = spent.get(t["id"]) or 0
    maint_prices = {k: db.setting_f("maint_price_" + k, d) for k, d in MAINT_PRICES.items()}
    from .ops import garage_options, vehicle_options
    from . import fleetuse
    idle = fleetuse.idle(game=game_scope()) if can("dispatcher") else []
    trade_ins = []
    for t_ in db.q("SELECT * FROM trucks WHERE status NOT IN ('sold','returned') ORDER BY brand, model"):
        v_ = fleetplus.truck_value(t_)
        if v_:
            trade_ins.append({"id": t_["id"], "name": f"{t_['brand']} {t_['model']}" + (f" ({t_['plate']})" if t_["plate"] else ""),
                              "offer": v_["offer"]})
    return render_template("fleet.html", trade_ins=trade_ins, vehicles=vehicle_options(), trucks=trucks, trailers=trailers, garages=garages, maint=maint, idle=idle,
                           hired=_hired_trucks(), worn_at=_worn_at(),
                           drivers=users_list(), garage_list=garage_options(), garage_sizes=GARAGE_SIZES,
                           balance=economy.balance(), maint_prices=maint_prices, repair_rate=rate, trailer_rate=trailer_wear.rate(),
                           trailer_insp=maint_schedule.price(None, "inspection", -1),
                           form_game=game_scope() or db.setting("default_game", "ats"))


@bp.route("/trucks")
@login_required
def trucks_page():
    """Every truck in one list: the company's in both games (sold and returned ones last) and, for Managers and the
    Owner, the hired drivers' trucks from the save."""
    rows = db.q("""SELECT t.*, u.display_name driver, g.city garage, tm.name terminal,
                   (SELECT COUNT(*) FROM jobs WHERE truck_id=t.id AND status='delivered') jobs
                   FROM trucks t LEFT JOIN users u ON u.id=t.assigned_user_id LEFT JOIN garages g ON g.id=t.garage_id
                   LEFT JOIN terminals tm ON tm.id=t.terminal_id AND tm.status='open'
                   ORDER BY t.status IN ('sold','returned'), t.brand, t.model""")
    for t in rows:
        wear = [t["wear_engine"] or 0, t["wear_transmission"] or 0, t["wear_cabin"] or 0, t["wear_chassis"] or 0, t["wear_wheels"] or 0]
        t["wear_max"] = max(wear)
    return render_template("trucks.html", trucks=rows, hired=_hired_trucks(), worn_at=_worn_at())


@bp.route("/fleet/truck/<int:tid>")
@login_required
def truck_detail(tid):
    t = db.one("""SELECT t.*, u.display_name driver, g.city garage, tm.name terminal FROM trucks t
                  LEFT JOIN users u ON u.id=t.assigned_user_id LEFT JOIN garages g ON g.id=t.garage_id
                  LEFT JOIN terminals tm ON tm.id=t.terminal_id AND tm.status='open' WHERE t.id=?""", (tid,))
    if not t:
        abort(404)
    jobs_ = db.q("""SELECT j.*, u.display_name FROM jobs j JOIN users u ON u.id=j.user_id
                    WHERE truck_id=? ORDER BY started_at DESC LIMIT 30""", (tid,))
    maint = db.q("SELECT * FROM maintenance WHERE truck_id=? ORDER BY created_at DESC", (tid,))
    agg = db.one("""SELECT COUNT(*) n, COALESCE(SUM(driven_km),0) km, COALESCE(SUM(revenue),0) revenue,
                    COALESCE(SUM(fuel_used),0) fuel, COALESCE(SUM(tolls),0) tolls FROM jobs
                    WHERE truck_id=? AND status='delivered'""", (tid,))
    agg["maint"] = db.val("SELECT SUM(cost) FROM maintenance WHERE truck_id=?", (tid,), 0)
    from .ops import dealer_price
    lease = db.one("SELECT * FROM leases WHERE truck_id=? ORDER BY status NOT IN ('active','matured'), id DESC LIMIT 1", (tid,))
    period = request.args.get("pnl") if request.args.get("pnl") in ("30", "90", "365") else "all"
    pnl = fleetplus.truck_pnl(tid, time.time() - int(period) * DAY if period != "all" else 0)
    svc = (fleetplus.service_outlook(truck_id=tid) or [None])[0]
    return render_template("truck.html", new_price=dealer_price(t["brand"], t["model"]), t=t, lease=lease, jobs=jobs_, maint=maint, agg=agg, drivers=users_list(),
                           pnl=pnl, pnl_period=period, svc=svc, value=fleetplus.truck_value(t),
                           outlook=fleetplus.truck_outlook(tid) if t["status"] not in ("sold", "returned") else None,
                           garages=db.q("SELECT * FROM garages ORDER BY city"))


@bp.route("/fleet/truck/save", methods=["POST"])
@login_required(role="admin")
def truck_save():
    tid = request.form.get("id", "")
    cols = dict(brand=txt("brand", 64), model=txt("model", 64), plate=txt("plate", 32),
                plate_country=txt("plate_country", 64), garage_id=opt_id("garage_id", "garages"),
                assigned_user_id=opt_id("assigned_user_id", "users"),
                service_interval_km=unit_num("service_interval_km", "dist", 1000, 1e6, 50000), notes=txt("notes", 1000))
    if request.form.get("fuel_capacity", "").strip():
        cols["fuel_capacity"] = unit_num("fuel_capacity", "vol", 0, 5000)
    if not cols["brand"] or not cols["model"]:
        flash("Brand and model are required.", "error")
        return back("pages.fleet")
    if tid.isdecimal():
        was = db.one("SELECT * FROM trucks WHERE id=?", (int(tid),))
        if was and cols["assigned_user_id"] and cols["assigned_user_id"] != was["assigned_user_id"]:
            from . import careers
            kept = careers.truck_block(cols["assigned_user_id"], was)
            if kept:
                flash(kept + " Nothing was saved.", "error")
                return redirect(url_for("pages.truck_detail", tid=int(tid)))
        db.update("trucks", int(tid), **cols)
        flash("Truck updated.", "success")
        return redirect(url_for("pages.truck_detail", tid=int(tid)))
    price = num("purchase_price", 0, 1e8)
    trade, credit = None, 0.0
    if request.form.get("trade_in", "").isdecimal():
        trade = db.one("SELECT * FROM trucks WHERE id=?", (int(request.form["trade_in"]),))
        tv = fleetplus.truck_value(trade)
        if not tv:
            flash("That truck can't be traded in: it's leased, a quick-job truck, already gone, or has no known price.", "error")
            return back("pages.fleet")
        credit = tv["offer"]
    if not affordable(max(0.0, price - credit), f"the {cols['brand']} {cols['model']}"):
        return back("pages.fleet")
    new = db.insert("trucks", purchase_price=price, odometer=unit_num("odometer", "dist", 0, 1e8), created_at=time.time(), **cols)
    if price:
        economy.post("truck purchase", -price, f"Bought {cols['brand']} {cols['model']} ({cols['plate']})")
    if request.form.get("warranty") == "1":          # a warranty bought with the truck
        from . import warranty
        ok, msg = warranty.buy(new, user()["id"])
        flash(msg, "success" if ok else "error")
    if trade:
        db.update("trucks", trade["id"], status="sold", assigned_user_id=None, market_price=None)
        if credit:
            economy.post("truck sale", credit, f"Traded in {trade['brand']} {trade['model']} ({trade['plate']}) "
                         f"toward the {cols['brand']} {cols['model']}")
        db.audit(user()["id"], "truck traded in", f"#{trade['id']} {trade['brand']} {trade['model']} for {credit:,.0f}")
        cur = db.setting("currency", "$")
        flash(f"Truck added to the fleet. The {trade['brand']} {trade['model']} was traded in for {cur}{credit:,.0f}, "
              f"so it cost {cur}{max(0.0, price - credit):,.0f}" + (f" and {cur}{credit - price:,.0f} came back" if credit > price else "") + ".", "success")
        return redirect(url_for("pages.truck_detail", tid=new))
    flash("Truck added to the fleet.", "success")
    return redirect(url_for("pages.truck_detail", tid=new))


@bp.route("/fleet/truck/<int:tid>/sell", methods=["POST"])
@login_required(role="admin")
def truck_sell(tid):
    t = db.one("SELECT * FROM trucks WHERE id=?", (tid,))
    if not t or t["status"] in ("sold", "returned"):
        abort(404)
    if t.get("leased"):
        flash("This truck is leased: buy it out or return it from its lease page instead of selling it.", "error")
        return redirect(url_for("pages.truck_detail", tid=tid))
    if t.get("quick_job"):
        flash("This is a quick-job truck: the game lent it for one job, so it isn't yours to sell. "
              "Press Hand back to take it off the fleet list.", "error")
        return redirect(url_for("pages.truck_detail", tid=tid))
    offer = (fleetplus.truck_value(t) or {}).get("offer", 0)
    price = num("price", 0, 1e8, offer)
    db.update("trucks", tid, status="sold", assigned_user_id=None)
    if price:
        economy.post("truck sale", price, f"Sold {t['brand']} {t['model']} ({t['plate']})")
    db.audit(user()["id"], "truck sold", f"#{tid} {t['brand']} {t['model']} for {price:,.0f} (dealer offer {offer:,.0f})")
    flash("Truck sold.", "success")
    return redirect(url_for("pages.fleet"))


@bp.route("/fleet/truck/<int:tid>/hand-back", methods=["POST"])
@login_required(role="admin")
def truck_hand_back(tid):
    """A quick-job truck goes back to the game: off the fleet list, with no money either way."""
    t = db.one("SELECT * FROM trucks WHERE id=? AND quick_job=1 AND status NOT IN ('sold','returned')", (tid,)) or abort(404)
    db.update("trucks", tid, status="returned", assigned_user_id=None)
    db.audit(user()["id"], "quick-job truck handed back", f"#{tid} {t['brand']} {t['model']} ({t['plate']})")
    flash(f"{t['brand']} {t['model']} handed back to the game. It no longer counts as part of your fleet.", "success")
    return redirect(url_for("pages.fleet"))


@bp.route("/fleet/trailer/save", methods=["POST"])
@login_required(role="admin")
def trailer_save():
    name = txt("name", 64)
    from .ops import vehicle_options
    pick = request.form.get("body_type_pick", "")
    types = {tid: label for g in vehicle_options().values() for tid, label in g.get("trailer_types", [])}
    body = types.get(pick) or (txt("body_type", 64) if pick in ("", "__other") else "")
    if not name:
        flash("Trailer name is required.", "error")
        return redirect(url_for("pages.fleet"))
    price = num("purchase_price", 0, 1e8)
    if not affordable(price, f"the trailer {name}"):
        return redirect(url_for("pages.fleet"))
    db.insert("trailers", name=name, body_type=body, brand=txt("brand", 64), plate=txt("plate", 32),
              garage_id=opt_id("garage_id", "garages"), purchase_price=price, created_at=time.time())
    if price:
        economy.post("trailer purchase", -price, f"Bought trailer {name}")
    flash("Trailer added.", "success")
    return redirect(url_for("pages.fleet"))


@bp.route("/fleet/garage/save", methods=["POST"])
@login_required(role="admin")
def garage_save():
    from .ops import garage_options
    game = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else "ats"
    pick = request.form.get("city_pick", "")
    city_id, city = "", ""
    if "|" in pick:                                    # from the game's list of garage locations
        city_id, city = (x.strip()[:64] for x in pick.split("|", 1))
        known = {r[0]: r[1] for r in garage_options().get(game, [])}
        if city_id not in known:
            flash("Pick a garage location from the list for that game.", "error")
            return redirect(url_for("pages.fleet"))
        city = known[city_id]
    else:                                              # "Other": a modded map or an older form
        city = txt("city", 64)
    if not city:
        flash("Pick the garage's city.", "error")
        return redirect(url_for("pages.fleet"))
    size = request.form.get("size") if request.form.get("size") in ("small", "medium", "large") else "small"
    slots = GARAGE_SIZES[size][0]
    gid = request.form.get("id", "")
    if gid.isdecimal():                                  # edit
        g = db.one("SELECT * FROM garages WHERE id=?", (int(gid),)) or abort(404)
        used = db.val("SELECT COUNT(*) FROM trucks WHERE garage_id=? AND status NOT IN ('sold','returned')", (g["id"],), 0)
        if used > slots:
            flash(f"{used} trucks are based there; a {size} garage holds {slots}. Move trucks first.", "error")
            return redirect(url_for("pages.fleet"))
        dupe = db.val("SELECT id FROM garages WHERE game=? AND city_id=? AND city_id!='' AND id!=?", (game, city_id, g["id"]))
        if dupe:
            flash(f"You already have a garage in {city}.", "error")
            return redirect(url_for("pages.fleet"))
        db.update("garages", g["id"], city=city, city_id=city_id, game=game, size=size, slots=slots,
                  upkeep_per_week=num("upkeep_per_week", 0, 1e6, g["upkeep_per_week"]), notes=txt("notes", 300))
        db.audit(user()["id"], "garage edited", f"#{g['id']} {city} {size}")
        flash(f"Garage in {city} updated.", "success")
        return redirect(url_for("pages.fleet"))
    if city_id and db.val("SELECT id FROM garages WHERE game=? AND city_id=?", (game, city_id)):
        flash(f"You already have a garage in {city}. Edit it to change its size.", "error")
        return redirect(url_for("pages.fleet"))
    price = num("purchase_price", 0, 1e8, GARAGE_SIZES[size][1])
    if not affordable(price, f"a {size} garage in {city}"):
        return redirect(url_for("pages.fleet"))
    db.insert("garages", city=city, city_id=city_id, game=game, size=size, slots=slots, notes=txt("notes", 300),
              upkeep_per_week=num("upkeep_per_week", 0, 1e6, GARAGE_SIZES[size][2]), purchase_price=price, created_at=time.time())
    if price:
        economy.post("garage purchase", -price, f"{size.title()} garage in {city}")
    flash(f"Garage in {city} added.", "success")
    return redirect(url_for("pages.fleet"))


@bp.route("/fleet/maintenance", methods=["POST"])
@login_required(role="admin")
def maintenance_add():
    from . import maint_views
    trailer = maint_views.picked()[1]
    tid = None if trailer else maint_views.picked()[0]
    if tid and not db.val("SELECT 1 FROM trucks WHERE id=?", (tid,)):
        tid = None
    kind = request.form.get("kind") if request.form.get("kind") in ("service", "repair", "tyres", "inspection", "upgrade", "wash") else "service"
    if trailer:
        problem = maint_schedule.trailer_problem(trailer, kind)
        if problem:
            flash(problem, "error")
            return back("pages.fleet")
    if tid and db.val("SELECT quick_job FROM trucks WHERE id=?", (tid,)):
        flash("That's a quick-job truck: the game looks after it, so there's no maintenance to pay.", "error")
        return back("pages.fleet")
    # every price comes from Settings > Economy; a cost sent with the form is never used
    if kind == "inspection" and tid:
        from . import annualinsp
        short = annualinsp.cant_pay("truck", annualinsp.row("truck", tid), annualinsp.price("truck"), "The inspection")
        if short:
            flash(short, "error")
            return redirect(url_for("pages.fleet"))
    paid = maint_schedule.record(tid, kind, txt("notes", 500), user()["id"], trailer_id=trailer)
    if paid["failed"]:
        flash(f"The {'trailer' if trailer else 'truck'} failed its inspection: {'; '.join(paid['failed'])}. Repair it, then have it inspected again.", "error")
    else:
        flash("Maintenance recorded.", "success")
    return back("pages.fleet")


# ------------------------------------------------------------------ finance
@bp.route("/finance")
@login_required
def finance():
    period = request.args.get("period", "month")
    since = period_start(period)
    cats = db.q("""SELECT category, SUM(amount) total, COUNT(*) n FROM ledger WHERE account='company' AND created_at>=?
                   GROUP BY category ORDER BY total DESC""", (since,))
    income = sum(c["total"] for c in cats if c["total"] > 0)
    expense = sum(c["total"] for c in cats if c["total"] < 0)
    entries = db.q("""SELECT l.*, u.display_name FROM ledger l LEFT JOIN users u ON u.id=l.user_id
                      WHERE l.account='company' ORDER BY l.created_at DESC, l.id DESC LIMIT 60""")
    trend = db.q("""SELECT strftime('%Y-%m-%d', created_at, 'unixepoch', 'localtime') d,
                    SUM(CASE WHEN amount>0 THEN amount ELSE 0 END) inc, SUM(CASE WHEN amount<0 THEN -amount ELSE 0 END) exp
                    FROM ledger WHERE account='company' AND created_at>=? AND category NOT IN ('capital','loan','receivable',
                    'investment','reserve','reserve cover','bankruptcy settlement','bankruptcy sale')
                    GROUP BY d ORDER BY d""", (time.time() - 30 * DAY,))
    loans = economy.with_payoff(db.q("SELECT * FROM loans ORDER BY status='paid', created_at DESC"))
    payroll = db.q("""SELECT u.id, u.display_name, u.color, COALESCE(SUM(l.amount),0) earned FROM users u
                      LEFT JOIN ledger l ON l.user_id=u.id AND l.category='earnings' AND l.created_at>=?
                      WHERE u.status!='removed' GROUP BY u.id ORDER BY earned DESC""", (since,))
    from . import savemoney
    shared = savemoney.shared_info()
    if shared and not (can("owner") or user()["id"] == shared["uid"]):
        shared = None                                   # a My Bank is private: the Owner and that driver only
    from . import credit
    sc = credit.score() if perms.has("finance") else None
    from . import taxes
    tax_years = taxes.years()
    ty = request.args.get("tax_year", "")
    ty = int(ty) if ty.isdecimal() and int(ty) in tax_years else (tax_years[1] if len(tax_years) > 1 else tax_years[0])
    tax = taxes.year_return(ty) if perms.has("finance") else None
    from . import cashflow
    forecast = cashflow.forecast() if perms.has("finance") else None
    from . import bankruptcy
    return render_template("finance.html", bk=bankruptcy.card() if perms.has("finance") else None, no_loans=bankruptcy.loan_note(), dear=bankruptcy.extra_apr(), forecast=forecast, tax=tax, tax_years=tax_years, shared=shared, cats=cats, income=income, expense=expense, entries=entries,
                           credit=sc, bands=credit.BANDS, rates={k: credit.apr(p["apr"], sc) for k, p in economy.LOAN_PLANS.items()} if sc else {},
                           trend=trend, loans=loans, plans=economy.LOAN_PLANS, balance=economy.balance(),
                           period=period, payroll=payroll, payroll_due=bank.payroll())


@bp.route("/finance/entry", methods=["POST"])
@login_required(role="admin")
def finance_entry():
    amount = num("amount", 0, 1e9)
    if not amount:
        flash("Enter an amount greater than zero.", "error")
        return redirect(url_for("pages.finance"))
    if request.form.get("direction") != "income":
        amount = -amount
    cat = txt("category", 40).lower() or "other"
    db.insert("ledger", account="company", category=cat, amount=round(amount, 2), manual=1, entered_by=user()["id"],
              description=txt("description", 200) or "Manual entry", created_at=time.time())
    db.audit(user()["id"], "ledger entry", f"{cat} {amount}")
    cur = db.setting("currency", "$") or "$"
    flash(f"{'Income' if amount > 0 else 'Expense'} recorded: {cat} {cur}{abs(amount):,.2f}.", "success")
    return redirect(url_for("pages.finance"))


@bp.route("/finance/loan", methods=["POST"])
@login_required(role="owner")
def finance_loan():
    from . import bankruptcy, credit
    plan = request.form.get("plan")
    amount = num("amount", 0, 5_000_000)
    sc = credit.score()
    cur = db.setting("currency", "$") or "$"
    if plan not in economy.LOAN_PLANS or amount < 10_000:
        flash("Choose a plan and an amount of at least 10,000.", "error")
    elif bankruptcy.no_loans_until():
        flash(bankruptcy.loan_note(), "error")
    elif amount > sc["limit"]:
        flash(f"With a credit score of {sc['score']} ({sc['band']}) the bank lends at most {cur}{sc['limit']:,.0f} "
              "on one loan.", "error")
    else:
        from . import bank
        rate = credit.apr(economy.LOAN_PLANS[plan]["apr"], sc)
        with bank.lock:                 # the limit holds even when the form is sent twice at once
            full = db.val("SELECT COUNT(*) FROM loans WHERE status='active'", (), 0) >= 3
            if not full:
                economy.take_loan(plan, amount, rate)
        if full:
            flash("You already have 3 active loans.", "error")
        else:
            flash(f"Loan approved at {rate:g}% and paid into the company account.", "success")
    return redirect(url_for("pages.finance"))


@bp.route("/finance/loan/<int:lid>/payoff", methods=["POST"])
@login_required(role="owner")
def loan_payoff(lid):
    how, text = economy.pay_off_loan(user()["id"], lid)
    flash(text, "loan-" + how)                                       # loan-*: shown on the Loans card, by the button
    return redirect(url_for("pages.finance") + "#loans")


@bp.route("/finance/tax-return", methods=["POST"])
@login_required(role="owner")
def tax_return():
    from . import taxes
    year = request.form.get("year", "")
    if not year.isdecimal() or int(year) not in taxes.years():
        abort(400)
    ok, msg = taxes.file_return(int(year), user()["id"])
    flash(msg, "tax-success" if ok else "tax-error")    # tax-*: shown on the Taxes card
    return redirect(url_for("pages.finance", tax_year=year) + "#taxes")


@bp.route("/finance/fuel-tax")
@login_required(role="admin")
def fuel_tax():
    from . import ifta
    game = request.args.get("game", "ats")
    game = game if game in ifta.GAMES else "ats"
    qs = ifta.quarters(game)
    pick = request.args.get("q", "")
    try:
        y, q = (int(v) for v in pick.split("-"))
        if (y, q) not in qs:
            raise ValueError(pick)
    except ValueError:
        y, q = qs[0]
    return render_template("fuel_tax.html", r=ifta.quarter_report(game, y, q), quarters=qs, game=game)


@bp.route("/finance/fuel-tax/file", methods=["POST"])
@login_required(role="owner")
def fuel_tax_file():
    from . import ifta
    game, pick = request.form.get("game", ""), request.form.get("q", "")
    try:
        y, q = (int(v) for v in pick.split("-"))
    except ValueError:
        abort(400)
    if game not in ifta.GAMES or (y, q) not in ifta.quarters(game):
        abort(400)
    ok, msg = ifta.file_quarter(game, y, q, user()["id"])
    flash(msg, "ifta-success" if ok else "ifta-error")
    return redirect(url_for("pages.fuel_tax", game=game, q=pick))


# ------------------------------------------------------------------ drivers
@bp.route("/drivers")
@login_required
def drivers():
    rows = db.q(f"""SELECT u.*, d.name division, d.color division_color,
                   (SELECT name FROM terminals WHERE id=u.terminal_id AND status='open') terminal,
                   (SELECT city FROM garages WHERE id=u.garage_id) garage,
                   (SELECT COUNT(*) FROM jobs WHERE user_id=u.id AND status='delivered'{game_sql()[0]}) jobs,
                   (SELECT COALESCE(SUM(driven_km),0) FROM jobs WHERE user_id=u.id AND status='delivered'{game_sql()[0]}) km
                   FROM users u LEFT JOIN divisions d ON d.id=u.division_id WHERE u.status!='removed'
                   ORDER BY CASE u.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 WHEN 'dispatcher' THEN 2 ELSE 3 END,
                   u.display_name""", game_sql()[1] * 2)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    live = HUB.all_live()
    from . import compliance
    for r in rows:
        r["prog"] = economy.progress(r["xp"])
        r["online"] = r["id"] in live
        c = compliance.clocks(r["id"], None, db.setting("default_game", "ats")) if db.setting("hos_enabled") == "1" else None
        r["hours_left"] = c["available"] if c else None
        r["holds"] = compliance.holds(r["id"])
        r["oo"] = _oo_compare(r["id"], _oo_days()) if can("dispatcher") else None   # who'd be paid more lately
    oo_sort = can("dispatcher") and request.args.get("sort") == "oo"
    if oo_sort:                              # who'd gain most as an owner-operator first; those who are one, last
        rows.sort(key=lambda r: (not r["oo"] or bool(r["oo"]["own"]), -(r["oo"]["best"]["diff"] if r["oo"] else 0)))
    former = db.val("SELECT COUNT(*) FROM users WHERE status='removed' AND role!='owner' AND username!='former-drivers'", default=0)
    former_driver = db.one("""SELECT u.id, u.display_name, COUNT(j.id) n FROM users u JOIN jobs j ON j.user_id=u.id
                              WHERE u.username='former-drivers' GROUP BY u.id""")
    return render_template("drivers.html", rows=rows, divisions=db.q("SELECT * FROM divisions ORDER BY name"), former=former, former_driver=former_driver,
                           oo_days=_oo_days(), oo_sort=oo_sort)


@bp.route("/drivers/<int:uid>")
@login_required
def driver_profile(uid):
    from . import drivers as driver_records
    from . import mygarage, vacations
    from . import terminals
    p = db.one("""SELECT u.*, d.name division, tm.name terminal, tm.city terminal_city, g.city garage, g.game garage_game
                  FROM users u LEFT JOIN divisions d ON d.id=u.division_id
                  LEFT JOIN terminals tm ON tm.id=u.terminal_id AND tm.status='open' LEFT JOIN garages g ON g.id=u.garage_id
                  WHERE u.id=? AND u.status!='removed'""", (uid,))
    if not p:
        abort(404)
    st = db.one("""SELECT COUNT(*) jobs, COALESCE(SUM(driven_km),0) km, COALESCE(SUM(revenue),0) revenue,
                   COALESCE(AVG(score),0) score, COALESCE(SUM(cargo_mass),0) mass, COALESCE(SUM(fuel_used),0) fuel,
                   COALESCE(MAX(driven_km),0) longest, COALESCE(SUM(fines),0) fines
                   FROM jobs WHERE user_id=? AND status='delivered'""" + game_sql()[0], (uid,) + game_sql()[1])  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    gc, ga = game_sql()
    fav = db.q(f"""SELECT cargo, COUNT(*) n FROM jobs WHERE user_id=? AND status='delivered' AND cargo!=''{gc}
                  GROUP BY cargo ORDER BY n DESC LIMIT 5""", (uid,) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    cities = db.q(f"""SELECT destination_city c, COUNT(*) n FROM jobs WHERE user_id=? AND status='delivered'{gc}
                     GROUP BY c ORDER BY n DESC LIMIT 5""", (uid,) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    recent = db.q("SELECT * FROM jobs WHERE user_id=?" + gc + " ORDER BY started_at DESC LIMIT 10", (uid,) + ga)  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    ach = [a for a in economy.achievement_progress(uid) if a["earned_at"]]
    can_token = private = _manages(p)            # a bank account is private
    agent_line, agent_where = None, None
    if can_token:
        # Same line the Connect a Driver page and the downloaded file use: the saved internet address first,
        # this PC's home-network address otherwise. None while this PC isn't letting other PCs in.
        info = _connect_info()
        if info["public"]:
            agent_line, agent_where = agent_command(info, info["public"], p["agent_token"]), "internet"
        elif info["local"]:
            agent_line, agent_where = agent_command(info, info["local"][0], p["agent_token"]), "home"
    return render_template("driver.html", certs=driver_records.get_certs(uid), now_ts=time.time(), p=p, st=st, fav=fav, cities=cities, recent=recent, ach=ach,
                           prog=economy.progress(p["xp"]), wallet=bank.balance(uid) if private else None,
                           pending=bank.pending(uid) if private else 0, can_token=can_token,
                           agent_line=agent_line, agent_where=agent_where,
                           divisions=db.q("SELECT * FROM divisions ORDER BY name"), live=HUB.get(uid),
                           home_terminals=terminals.open_terminals() if db.setting("terminals_on", "1") != "0" else [],
                           home_garages=db.q("SELECT id, city, game FROM garages ORDER BY game, city"),
                           recovery_left=_recovery_left(uid) if uid == user()["id"] else None,
                           oo_cmp=_oo_compare(uid, _oo_days()) if private or can("dispatcher") else None,
                           oo_days=_oo_days(), streak=streaks.runs(uid), oo_contract=_oo_contract(uid), **_promo_ctx(uid), **_mentor_ctx(uid),
                           souvenirs=vacations.souvenirs(uid), restored=mygarage.finished(uid), time_off=timeoff.upcoming(uid), off_now=timeoff.off_on(uid), today=timeoff.today())


def _oo_days():
    """The company driver / owner-operator comparison looks back 30 days, or 90 with ?oo_days=90."""
    return 90 if request.args.get("oo_days") == "90" else 30


def _oo_compare(uid, days=30):
    from . import owneroperator
    c = owneroperator.compare(uid, days)
    return c and dict(c, on=owneroperator.allowed(uid), own=bool(owneroperator.active(uid)))


def _recovery_left(uid):
    from .recovery import recovery_left
    return recovery_left(uid)


@bp.route("/drivers/new", methods=["POST"])
@login_required(role="admin")
def driver_new():
    un, pw = txt("username", 32), request.form.get("password", "")
    from . import roles
    role, crole = roles.resolve(request.form.get("role", "driver"), can("owner")) or ("driver", None)
    if not re.fullmatch(r"[A-Za-z0-9_.\- ]{2,32}", un or ""):
        flash("Username: 2-32 letters, numbers, spaces, _ . -", "error")
    elif not valid_password(pw, un):
        flash(PASSWORD_RULE, "error")
    elif db.val("SELECT id FROM users WHERE username=?", (un,)):
        flash("That username is taken.", "error")
    else:
        color = txt("color", 7)
        uid = create_user(un, txt("display_name", 48), pw, role=role, division_id=opt_id("division_id", "divisions"),
                          color=color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#c8102e")
        if crole:
            db.update("users", uid, custom_role_id=crole)
        db.audit(user()["id"], "add member", un)
        from .auth import ROLE_LABELS
        db.notify_staff(f"{txt('display_name', 48) or un} was hired by {user()['display_name']} as {ROLE_LABELS[role]}.",
                        f"/drivers/{uid}", "success")
        flash(f"{un} added.", "success")
        return redirect(url_for("pages.driver_profile", uid=uid))
    return redirect(url_for("pages.drivers"))


@bp.route("/drivers/<int:uid>/edit", methods=["POST"])
@login_required
def driver_edit(uid):
    me = user()
    p = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not p:
        abort(404)
    is_self = me["id"] == uid
    manager = can("admin") and (role_level(me["role"]) > role_level(p["role"]) or me["role"] == "owner")
    if not (is_self or manager):
        abort(403)
    cols = dict(display_name=txt("display_name", 48) or p["display_name"], bio=txt("bio", 600),
                country=txt("country", 48), discord=txt("discord", 64), steam_id=txt("steam_id", 32),
                truckersmp_id=txt("truckersmp_id", 32))
    if "lang" in request.form:
        from .i18n import LANGS
        cols["lang"] = request.form["lang"] if request.form["lang"] in LANGS else ""
    color = txt("color", 7)
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        cols["color"] = color
    if manager and not is_self:
        from . import roles
        picked = roles.resolve(request.form.get("role", ""), me["role"] == "owner")
        if picked and (p["role"] != "admin" or me["role"] == "owner"):
            cols["role"], cols["custom_role_id"] = picked
        st = request.form.get("status", p["status"])
        if st in ("active", "on_leave", "inactive"):
            cols["status"] = st
        cols["division_id"] = opt_id("division_id", "divisions")
        if "garage_id" in request.form:                 # 2.2.07: home garage
            cols["garage_id"] = opt_id("garage_id", "garages")
        if "terminal_id" in request.form:               # 2.2.07: home terminal, same rules as the Terminals page
            tid = request.form.get("terminal_id", "")
            tid = int(tid) if tid.isdigit() else 0
            if tid != (p.get("terminal_id") or 0):
                from . import terminals
                ok, msg = terminals.assign("driver", uid, tid, me["id"])
                if not ok:
                    flash(msg, "error")
        rate = request.form.get("pay_per_km", "").strip()
        if not rate:
            cols["pay_per_km"] = None
        else:
            v = num("pay_per_km", 0, 1000)
            if request.form.get("units") == "imperial":     # typed per mile; stored per km
                old = p["pay_per_km"]
                shown = round(old * KM_PER_MI, 2) if old is not None else None
                v = old if shown is not None and abs(v - shown) < 1e-9 else v / KM_PER_MI   # unchanged keeps the exact rate
            cols["pay_per_km"] = max(0.0, min(100.0, v))
        if request.form.get("new_password"):
            if valid_password(request.form["new_password"], p["username"]):
                from werkzeug.security import generate_password_hash
                cols["password_hash"] = generate_password_hash(request.form["new_password"])
            else:
                flash("Password not changed. " + PASSWORD_RULE, "error")
    db.update("users", uid, **cols)
    flash("Profile saved.", "success")
    return redirect(url_for("pages.driver_profile", uid=uid))


def _manages(target):
    """True for the user themself, or a manager who outranks them (the owner outranks everyone)."""
    me = user()
    return me["id"] == target["id"] or (can("admin") and (me["role"] == "owner"
                                                         or role_level(me["role"]) > role_level(target["role"])))


@bp.route("/drivers/<int:uid>/token", methods=["POST"])
@login_required
def driver_token(uid):
    target = db.one("SELECT id, role FROM users WHERE id=?", (uid,)) or abort(404)
    if not _manages(target):
        abort(403)
    db.update("users", uid, agent_token=secrets.token_urlsafe(24))
    flash("New agent token generated — update it on that driver's PC.", "success")
    return redirect(url_for("pages.driver_profile", uid=uid))


# firing a member (/drivers/<id>/fire, old /remove) lives in cleanup.py


@bp.route("/profile")
@login_required
def profile():
    return driver_profile(user()["id"])


@bp.route("/divisions", methods=["POST"])
@login_required(role="admin")
def division_save():
    name = txt("name", 48)
    if request.form.get("delete", "").isdecimal():
        did = int(request.form["delete"])
        db.ex("UPDATE users SET division_id=NULL WHERE division_id=?", (did,))
        db.ex("DELETE FROM divisions WHERE id=?", (did,))
    elif name and not db.val("SELECT id FROM divisions WHERE name=?", (name,)):
        color = txt("color", 7)
        db.insert("divisions", name=name, description=txt("description", 200),
                  color=color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#c8102e")
    return redirect(url_for("pages.drivers"))


# ------------------------------------------------------------------ connect a remote driver
def _connect_info():
    """Everything the Connect a driver page needs to build an agent command: whether this PC accepts other PCs (LAN
    mode), its scheme / port / certificate fingerprint, its addresses on the home network and the internet address
    the owner typed in."""
    from . import AGENT_CMD, tlsfront
    from .tablet import lan_addresses
    lan = current_app.config.get("LAN")
    pin = tlsfront.fingerprint(current_app.config["DATA_DIR"]) if lan and lan.get("scheme") == "https" else None
    from . import network
    return {"switch": network.can_switch(current_app), "open": network.is_open(), "always": db.setting("lan_access", "0") == "1",
            "failure": network.failure(current_app),
            "lan": lan, "pin": pin, "local": lan_addresses(), "public": db.setting("public_address", "") or "",
            "auto": db.setting("public_address_auto", "0") == "1", "upnp_port": db.setting("upnp_port", "") or "",
            "agent_cmd": AGENT_CMD}


def agent_command(info, host, token):
    """The exact line a driver runs, or None while this PC isn't accepting other PCs."""
    lan = info["lan"]
    if not lan or not host or not token:
        return None
    line = f"{info['agent_cmd']} --server {lan['scheme']}://{host}:{lan['port']} --token {token}"
    return line + (f" --pin {info['pin']}" if info["pin"] else "")


def _connectable():
    me = user()
    rows = db.q("SELECT id, display_name, role, agent_token FROM users WHERE status!='removed' ORDER BY display_name")
    return [r for r in rows if _manages(r)] if me else []


@bp.route("/drivers/connect", methods=["GET", "POST"])
@login_required(role="admin")
def drivers_connect():
    """Walk the Owner or a Manager through letting a driver send their game from another PC over the internet."""
    if request.method == "POST":
        back = redirect(url_for("pages.drivers_connect", driver=request.args.get("driver") or None))
        action = request.form.get("action", "")
        if action in ("detect", "open", "close"):
            from . import upnp
            port = (current_app.config.get("LAN") or {}).get("port")
            try:
                if action == "close":
                    upnp.close_port(upnp.discover(), int(db.setting("upnp_port", "") or port or 8760))
                    db.set_setting("upnp_port", "")
                    db.audit(user()["id"], "router port closed", "")
                    flash("The router no longer forwards the port to this PC.", "success")
                    return back
                if action == "open" and not port:
                    flash("Do step 1 first: let other PCs in, then open the port.", "error")
                    return back
                r = upnp.detect_and_save(port, open_it=(action == "open"))
            except upnp.UPnPError as e:
                flash(str(e), "error")
                return back
            db.audit(user()["id"], "router asked", f"{r['ip']}{' port ' + str(port) + ' opened' if r['opened'] else ''}")
            msg = (f"Your internet address is {r['ip']}." if r["saved"] else
                   f"Your router reports {r['ip']}; your saved host name was kept.")
            if r["opened"]:
                msg += f" Port {port} on the router now goes to this PC ({r['local']}). It's re-opened each time Fleet Manager Pro starts."
            if r["nat2"]:
                flash(msg + " But that address is not reachable from the internet: your router is behind another router or "
                      "your provider shares one address between customers (CGNAT). Ask your provider for a public IP, or "
                      "open the port on the first router too.", "error")
            else:
                flash(msg, "success")
            return back
        raw = txt("public_address", 253).lower()
        raw = re.sub(r"^[a-z]+://", "", raw).split("/")[0]
        raw = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
        if not raw:
            db.set_setting("public_address", "")
            db.set_setting("public_address_auto", "0")
            flash("Internet address cleared.", "success")
        else:
            import ipaddress
            try:
                ipaddress.ip_address(raw)
                is_ip = True
            except ValueError:
                is_ip = False
            if not is_ip and not HOST_RX.match(raw):
                flash("That isn't an IP address or a host name.", "error")
                return redirect(url_for("pages.drivers_connect"))
            db.set_setting("public_address", raw)
            db.set_setting("public_address_auto", "0")         # typed by hand: start-up must not overwrite it
            added = allow_host(raw)
            db.audit(user()["id"], "public address", raw)
            flash("Internet address saved." + (f" {raw} was also added to the allowed host names (Settings, Telemetry tab)."
                                              if added else ""), "success")
        return back
    info = _connect_info()
    people = _connectable()
    pick = next((p for p in people if str(p["id"]) == request.args.get("driver", "")), None)
    pick = pick or next((p for p in people if p["role"] != "owner"), None) or (people[0] if people else None)
    cmds = {}
    if pick:
        token = pick["agent_token"]
        if info["public"]:
            cmds["internet"] = agent_command(info, info["public"], token)
        if info["local"]:
            cmds["home"] = agent_command(info, info["local"][0], token)
    from . import relay_views
    return render_template("drivers_connect.html", info=info, people=people, pick=pick, cmds=cmds,
                           port=(info["lan"] or {}).get("port") or 8760, jc=relay_views.card(pick))


@bp.route("/drivers/<int:uid>/agent.bat")
@login_required(role="admin")
def driver_agent_bat(uid):
    """A ready-to-run file for the driver: put it in their Fleet Manager Pro folder and double-click it."""
    p = db.one("SELECT id, display_name, role, agent_token FROM users WHERE id=? AND status!='removed'", (uid,))
    if not p or not _manages(p):
        abort(404)
    info = _connect_info()
    where = request.args.get("where", "internet")
    host = info["public"] if where == "internet" else (info["local"][0] if info["local"] else "")
    line = agent_command(info, host, p["agent_token"])
    if not line:
        flash("Let other PCs in and set the address first.", "error")
        return redirect(url_for("pages.drivers_connect", driver=uid))
    company = re.sub(r"[^A-Za-z0-9 _-]", "", db.setting("company_name", "") or "the company").strip() or "the company"
    body = ("@echo off\r\n"
            f"title Fleet Manager Pro - sending your game to {company}\r\n"
            'cd /d "%~dp0"\r\n'
            f"echo Sending your truck to {company}. Leave this window open while you drive.\r\n"
            "echo Driving for more than one company? Run each company's connection file too - they all send\r\n"
            "echo through the first window, so one game counts for every company.\r\n"
            f"{line}\r\n"
            "pause\r\n")
    db.audit(user()["id"], "agent file", f"#{uid} {where}")
    name = re.sub(r"[^A-Za-z0-9_-]", "", f"Connect-to-{company.replace(' ', '-')}")[:60] or "Connect"
    resp = current_app.response_class(body, mimetype="application/octet-stream")
    resp.headers["Content-Disposition"] = f'attachment; filename="{name}.bat"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------ recruitment
def _promo_ctx(uid):
    from . import promotion, roles
    u = db.one("SELECT role, promo_ready_at FROM users WHERE id=?", (uid,))
    if not u or u["role"] != "trainee":
        return {"promo": None}
    return {"promo": dict(promotion.progress(uid), on=promotion.enabled(), ready_at=u["promo_ready_at"]),
            "promo_roles": [r for r in roles.all_roles() if r["base"] == "driver"]}


def _mentor_ctx(uid):
    from . import mentors
    u = db.one("SELECT role, mentor_id FROM users WHERE id=?", (uid,))
    m = db.one("SELECT id, display_name FROM users WHERE id=?", (u["mentor_id"],)) if u and u["mentor_id"] else None
    return {"mentor": m, "mentees": mentors.mentees(uid), "mentor_xp": mentors.xp_per_load(),
            "mentor_choices": [c for c in mentors.candidates() if c["id"] != uid] if u and u["role"] == "trainee" else []}


@bp.route("/drivers/<int:uid>/time-off", methods=["POST"])
@login_required
def time_off_add(uid):
    me = user()
    if uid != me["id"] and not can("admin"):
        abort(403)
    if not db.val("SELECT 1 FROM users WHERE id=? AND status!='removed'", (uid,)):
        abort(404)
    ok, msg = timeoff.add(uid, request.form.get("start_day"), request.form.get("end_day"), request.form.get("note"), me["id"])
    if ok and request.form.get("use_pto") == "1":
        from . import pto
        toid = db.val("SELECT id FROM time_off WHERE user_id=? AND start_day=? ORDER BY id DESC LIMIT 1",
                      (uid, (request.form.get("start_day") or "").strip()[:10]))
        days = pto.reserve(uid, toid) if toid else 0
        if days:
            msg += f" {days} paid day{'s' if days != 1 else ''} used."
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.driver_profile", uid=uid) + "#time-off")


@bp.route("/time-off/<int:toid>/delete", methods=["POST"])
@login_required
def time_off_delete(toid):
    uid = db.val("SELECT user_id FROM time_off WHERE id=?", (toid,))
    ok, msg = timeoff.remove(toid, user()["id"], admin=can("admin"))
    if ok:
        from . import pto
        pto.release(toid)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.driver_profile", uid=uid) + "#time-off" if uid else url_for("pages.dashboard"))


@bp.route("/drivers/<int:uid>/mentor", methods=["POST"])
@login_required(role="admin")
def set_mentor(uid):
    from . import mentors
    mid = request.form.get("mentor_id", type=int)
    ok, msg = mentors.assign(uid, mid or None, user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.driver_profile", uid=uid) + "#mentor")


@bp.route("/drivers/<int:uid>/promote", methods=["POST"])
@login_required(role="admin")
def promote(uid):
    from . import promotion
    if uid == user()["id"]:
        abort(403)
    ok, msg = promotion.promote(uid, user()["id"], request.form.get("custom_role_id", type=int))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("pages.driver_profile", uid=uid))


def _oo_apply_open():
    from . import owneroperator
    return owneroperator.applications_open()     # shown even with owner-operators off: accepting one says how they're paid


def _oo_contract(uid):
    from . import owneroperator
    row = owneroperator.active(uid)
    return dict(row, weeks_default=owneroperator.contract_weeks()) if row and row["how"] == "contract" else None


@bp.route("/apply", methods=["GET", "POST"])
def apply():
    if db.setting("recruitment_open") != "1":
        return render_template("apply.html", closed=True)
    oo_open = _oo_apply_open()
    if oo_open:
        from . import owneroperator
        g = {"oo_open": True, "oo_share": owneroperator.share(), "oo_weeks": owneroperator.contract_weeks(),
             "oo_insurance": owneroperator.insurance()}
    else:
        g = {"oo_open": False}
    if request.method == "GET":
        return render_template("apply.html", **g)
    if request.method == "POST":
        name, contact = txt("name", 48), txt("contact", 100)
        if request.form.get("website"):  # honeypot
            return render_template("apply.html", done=True)
        if not name or not contact:
            return render_template("apply.html", error="Name and contact are required.", f=request.form, **g)
        kind = "owner_operator" if request.form.get("kind") == "owner_operator" and oo_open else "driver"
        oo_truck = txt("oo_truck", 100) if kind == "owner_operator" else ""
        if kind == "owner_operator" and not oo_truck:
            return render_template("apply.html", error="Tell us which truck you'd bring as an owner-operator.",
                                   f=request.form, **g)
        recent = db.val("SELECT COUNT(*) FROM applications WHERE created_at>?", (time.time() - 3600,), 0)
        if recent > 30:
            return render_template("apply.html", error="Too many applications right now, try later.", f=request.form, **g)
        age = int(num("age", 0, 120))
        from .recruit import MIN_AGE
        if age < MIN_AGE:
            return render_template("apply.html", error=f"You must be at least {MIN_AGE} to apply.", f=request.form, **g)
        from . import referral
        ref_id, ref_text = referral.for_application(request.form.get("ref", ""), request.form.get("referred_text", ""))
        db.insert("applications", name=name, contact=contact, discord=txt("discord", 64), age=age or None,
                  country=txt("country", 48), games=",".join(g for g in request.form.getlist("games") if g in ("ats", "ets2")),
                  experience=txt("experience", 1000), message=txt("message", 2000), created_at=time.time(),
                  kind=kind, oo_truck=oo_truck, referred_by=ref_id, referred_text=ref_text)
        what = "owner-operator application" if kind == "owner_operator" else "driver application"
        for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner')"):
            db.notify(m["id"], f"New {what} from {name}.", "/recruitment", "info")
        games_ = " / ".join(g.upper() for g in request.form.getlist("games") if g in ("ats", "ets2"))
        economy.webhook("application", f"📝 New {what} from **{name}**" + (f" ({games_})" if games_ else "")
                        + (f", bringing their own truck ({oo_truck})" if oo_truck else "")
                        + " - review it on the Recruitment page.")
        return render_template("apply.html", done=True, **g)


@bp.route("/recruitment")
@login_required(role="admin")
def recruitment():
    rows = db.q("""SELECT a.*, u.display_name reviewer, r.display_name referrer FROM applications a
                   LEFT JOIN users u ON u.id=a.reviewed_by LEFT JOIN users r ON r.id=a.referred_by
                   ORDER BY a.status='pending' DESC, a.created_at DESC""")
    from . import recruit
    for r in rows:
        r["answer_rows"] = recruit.answers_of(r["answers"])
    synced = float(db.setting("recruit_synced", "0") or 0)
    reviewed = sum(1 for r in rows if r["status"] in ("accepted", "rejected"))
    return render_template("recruitment.html", rows=rows, divisions=db.q("SELECT * FROM divisions ORDER BY name"),
                           reviewed=reviewed, referral_on=db.setting("referral_on", "1") == "1",
                           members=db.q("SELECT id, display_name FROM users WHERE status!='removed' ORDER BY display_name COLLATE NOCASE"),
                           apply_url=db.setting("recruit_url", ""), synced=synced or None,
                           sync_error=db.setting("recruit_error", ""))


@bp.route("/recruitment/sync", methods=["POST"])
@login_required(role="admin")
def recruitment_sync():
    from . import recruit
    new, err = recruit.sync()
    if err:
        flash(f"Couldn't reach the online Apply page: {err}", "error")
    else:
        flash(f"{new} new application{'s' if new != 1 else ''} collected." if new else "No new applications.", "success")
    return redirect(url_for("pages.recruitment"))


@bp.route("/recruitment/<int:aid>", methods=["POST"])
@login_required(role="admin")
def recruitment_review(aid):
    a = db.one("SELECT * FROM applications WHERE id=?", (aid,))
    if not a:
        abort(404)
    action = request.form.get("action")
    if action in ("accepted", "rejected", "interview", "pending"):
        db.update("applications", aid, status=action, notes=txt("notes", 1000), reviewed_by=user()["id"],
                  reviewed_at=time.time())
        if action == "accepted" and request.form.get("create_account") == "1":
            un = re.sub(r"[^A-Za-z0-9_.\-]", "", a["name"])[:24] or f"driver{aid}"
            base, n = un, 1
            while db.val("SELECT id FROM users WHERE username=?", (un,)):
                n += 1
                un = f"{base}{n}"
            pw = secrets.token_urlsafe(6)
            oo = a.get("kind") == "owner_operator"
            new_id = create_user(un, a["name"], pw, role="driver" if oo else "trainee",
                                 division_id=opt_id("division_id", "divisions"),
                                 discord=a["discord"] or "", country=a["country"] or "",
                                 referred_by=a.get("referred_by") or None)
            extra = ""
            db.notify_staff(f"{a['name']} was hired by {user()['display_name']}"
                            f"{' as an owner-operator' if oo else ''} (accepted application).",
                            f"/drivers/{new_id}", "success")
            if oo:
                from . import owneroperator
                owneroperator.hire(new_id, a.get("oo_truck") or "")
                weeks = owneroperator.contract_weeks()
                extra = (f" Hired as an owner-operator on contract ({weeks} weeks" if weeks else
                         " Hired as an owner-operator on contract (no end date") + \
                        f", {owneroperator.share():g}% of each load's pay)."
                if not owneroperator.enabled():
                    extra += " Owner-operators are turned off in Settings, so they're paid as a company driver until you turn them on."
            flash(f"Account created — username {un}, temporary password {pw} (shown once; send it to them).{extra}", "success")
        else:
            flash(f"Application marked {action}.", "success")
    return redirect(url_for("pages.recruitment"))


@bp.route("/recruitment/<int:aid>/delete", methods=["POST"])
@login_required(role="admin")
def recruitment_delete(aid):
    a = db.one("SELECT name, status FROM applications WHERE id=?", (aid,))
    if not a:
        abort(404)
    db.ex("DELETE FROM applications WHERE id=?", (aid,))
    db.audit(user()["id"], "application deleted", f"{a['name']} ({a['status']})")
    flash(f"Application from {a['name']} deleted.", "success")
    return redirect(url_for("pages.recruitment"))


@bp.route("/drivers/<int:uid>/oo-contract", methods=["POST"])
@login_required(role="admin")
def oo_contract(uid):
    """Renew or end an owner-operator's contract (Owner and Managers)."""
    from . import owneroperator
    row = owneroperator.active(uid)
    if not row or row["how"] != "contract":
        abort(404)
    if request.form.get("action") == "end":
        ok, msg = owneroperator.end(uid)
        db.audit(user()["id"], "owner-operator contract ended", f"user #{uid}")
        flash(msg.replace("Your", "Their").replace("You're", "They're") if ok else msg, "success" if ok else "error")
    else:
        weeks = int(num("weeks", 1, 520) or owneroperator.contract_weeks() or 26)
        start = max(time.time(), row["contract_until"] or time.time())
        until = start + weeks * 7 * 86400
        db.ex("UPDATE oo_trucks SET contract_until=?, contract_told=0 WHERE id=?", (until, row["id"]))
        db.audit(user()["id"], "owner-operator contract renewed", f"user #{uid} +{weeks} weeks")
        db.notify(uid, f"Your owner-operator contract was renewed until {time.strftime('%b %d, %Y', time.localtime(until))}.",
                  "/bank#own-truck", "success")
        flash(f"Contract renewed until {time.strftime('%b %d, %Y', time.localtime(until))}.", "success")
    return redirect(url_for("pages.driver_profile", uid=uid) + "#oo-contract")


@bp.route("/recruitment/banner/hide", methods=["POST"])
@login_required(role="admin")
def recruitment_banner_hide():
    """Hide the new-application banner for this manager until another application arrives."""
    upto = num("upto", 0, time.time())
    if upto > (user()["apps_seen"] or 0):
        db.update("users", user()["id"], apps_seen=upto)
    return redirect(url_for("pages.recruitment"))


CLEAR_WHICH = {"rejected": ("rejected",), "accepted": ("accepted",), "reviewed": ("accepted", "rejected")}


@bp.route("/recruitment/clear", methods=["POST"])
@login_required(role="admin")
def recruitment_clear():
    """Delete old, already-decided applications in one go. Pending and interview applications are never touched."""
    statuses = CLEAR_WHICH.get(request.form.get("which", ""))
    days = request.form.get("days", "")
    if not statuses or days not in ("0", "7", "30", "90"):
        abort(400)
    cutoff = time.time() - int(days) * 86400
    marks = ",".join("?" * len(statuses))
    where = f"status IN ({marks}) AND COALESCE(reviewed_at, created_at) <= ?"
    n = db.val(f"SELECT COUNT(*) FROM applications WHERE {where}", (*statuses, cutoff), 0)  # nosec B608  # only ? placeholders are built here
    db.ex(f"DELETE FROM applications WHERE {where}", (*statuses, cutoff))  # nosec B608  # only ? placeholders are built here
    if n:
        db.audit(user()["id"], "applications cleared", f"{n} {request.form['which']}, older than {days} days")
    flash(f"{n} old application{'s' if n != 1 else ''} deleted." if n else "No applications matched - nothing deleted.",
          "success" if n else "info")
    return redirect(url_for("pages.recruitment"))


# ------------------------------------------------------------------ events / convoys
@bp.route("/events")
@login_required
def events():
    now = time.time()
    rows = db.q(f"""SELECT e.*, u.display_name host,
                   (SELECT COUNT(*) FROM event_rsvps WHERE event_id=e.id AND status='going') going
                   FROM events e LEFT JOIN users u ON u.id=e.created_by WHERE 1=1{game_sql("e.game")[0]}
                   ORDER BY e.start_at >= ? DESC,
                   CASE WHEN e.start_at >= ? THEN e.start_at END ASC, e.start_at DESC""", game_sql()[1] + (now - 3 * 3600, now - 3 * 3600))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    mine = {r["event_id"]: r["status"] for r in db.q("SELECT * FROM event_rsvps WHERE user_id=?", (user()["id"],))}
    from . import calfeed
    cal_url = request.host_url.rstrip("/") + url_for("calfeed.feed", token=calfeed.token_for(user()["id"]))
    return render_template("events.html", rows=rows, mine=mine, cal_url=cal_url)


@bp.route("/events/<int:eid>")
@login_required
def event_detail(eid):
    e = db.one("SELECT e.*, u.display_name host FROM events e LEFT JOIN users u ON u.id=e.created_by WHERE e.id=?", (eid,))
    if not e:
        abort(404)
    rsvps = db.q("""SELECT r.*, u.display_name, u.color, u.xp FROM event_rsvps r JOIN users u ON u.id=r.user_id
                    WHERE r.event_id=? ORDER BY r.status, u.display_name""", (eid,))
    mine = next((r["status"] for r in rsvps if r["user_id"] == user()["id"]), None)
    return render_template("event.html", e=e, rsvps=rsvps, mine=mine, open_edit=request.args.get("edit") == "1")


EVENT_KINDS = ("convoy", "meeting", "training", "public", "race")


def _event_form():
    """Read and check the event form. Returns (fields, None) or (None, error message)."""
    title = txt("title", 100)
    try:
        start = time.mktime(time.strptime(txt("start_at", 32), "%Y-%m-%dT%H:%M"))
    except ValueError:
        return None, "Pick a date and time."
    if not title:
        return None, "Title is required."
    kind = request.form.get("kind") if request.form.get("kind") in EVENT_KINDS else "convoy"
    game = request.form.get("game") if request.form.get("game") in ("ats", "ets2") else "ats"
    return dict(title=title, kind=kind, game=game, description=txt("description", 3000), start_at=start,
                meetup=txt("meetup", 100), departure=txt("departure", 100), destination=txt("destination", 100),
                server=txt("server", 64), dlc=txt("dlc", 200), min_level=int(num("min_level", 0, 1000)),
                max_slots=int(num("max_slots", 0, 1000)), xp_reward=int(num("xp_reward", 0, 100000))), None


@bp.route("/events/save", methods=["POST"])
@login_required(role="dispatcher")
def event_save():
    f, err = _event_form()
    if err:
        flash(err, "error")
        return redirect(url_for("pages.events"))
    title, start = f["title"], f["start_at"]
    eid = db.insert("events", created_by=user()["id"], created_at=time.time(), **f)
    economy.webhook("event", f"📅 **{title}** — {time.strftime('%a %b %d %H:%M', time.localtime(start))} "
                             f"{txt('departure', 100)} → {txt('destination', 100)}")
    for m in db.q("SELECT id FROM users WHERE status='active'"):
        db.notify(m["id"], f"New event: {title}", f"/events/{eid}", "info")
    flash("Event created.", "success")
    return redirect(url_for("pages.event_detail", eid=eid))


@bp.route("/events/<int:eid>/edit", methods=["POST"])
@login_required(role="dispatcher")
def event_edit(eid):
    e = db.one("SELECT * FROM events WHERE id=?", (eid,))
    if not e:
        abort(404)
    f, err = _event_form()
    if err:
        flash(err, "error")
        return redirect(url_for("pages.event_detail", eid=eid, edit=1))
    changed = [k for k, v in f.items() if e.get(k) != v]
    if not changed:
        flash("Nothing changed.", "info")
        return redirect(url_for("pages.event_detail", eid=eid))
    db.update("events", eid, **f)
    db.audit(user()["id"], "event edited", f"#{eid}: " + ", ".join(changed))
    if any(k in changed for k in ("start_at", "meetup", "departure", "destination", "server", "game", "title")):
        for r in db.q("SELECT user_id FROM event_rsvps WHERE event_id=? AND status IN ('going','maybe')", (eid,)):
            db.notify(r["user_id"], f"Event updated: {f['title']} - check the time and route", f"/events/{eid}", "info")
    msg = "Event updated."
    if "xp_reward" in changed and e["status"] == "completed":
        msg += " XP already awarded for attendance isn't changed."
    flash(msg, "success")
    return redirect(url_for("pages.event_detail", eid=eid))


@bp.route("/events/<int:eid>/rsvp", methods=["POST"])
@login_required
def event_rsvp(eid):
    e = db.one("SELECT * FROM events WHERE id=?", (eid,))
    if not e:
        abort(404)
    st = request.form.get("status")
    if st not in ("going", "maybe", "not_going"):
        abort(400)
    if e["status"] != "scheduled":
        flash("This event is no longer taking sign-ups.", "error")
        return redirect(url_for("pages.event_detail", eid=eid))
    if st != "not_going" and e["min_level"] and economy.level_for(user()["xp"] or 0) < e["min_level"]:
        flash(f"This event needs level {e['min_level']} or higher.", "error")
        return redirect(url_for("pages.event_detail", eid=eid))
    if st == "going" and e["max_slots"]:
        going = db.val("SELECT COUNT(*) FROM event_rsvps WHERE event_id=? AND status='going' AND user_id!=?",
                       (eid, user()["id"]), 0)
        if going >= e["max_slots"]:
            flash("This event is full.", "error")
            return redirect(url_for("pages.event_detail", eid=eid))
    db.ex("""INSERT INTO event_rsvps(event_id, user_id, status, created_at) VALUES (?,?,?,?)
             ON CONFLICT(event_id, user_id) DO UPDATE SET status=excluded.status""", (eid, user()["id"], st, time.time()))
    return redirect(url_for("pages.event_detail", eid=eid))


@bp.route("/events/<int:eid>/manage", methods=["POST"])
@login_required(role="dispatcher")
def event_manage(eid):
    e = db.one("SELECT * FROM events WHERE id=?", (eid,))
    if not e:
        abort(404)
    action = request.form.get("action")
    if action == "complete":
        if e["status"] == "cancelled":
            flash("A cancelled event can't be completed.", "error")
            return redirect(url_for("pages.event_detail", eid=eid))
        attended = {int(x) for x in request.form.getlist("attended") if x.isdecimal()}
        for r in db.q("SELECT * FROM event_rsvps WHERE event_id=?", (eid,)):
            now_att = r["user_id"] in attended
            paid = r["xp_awarded"] or 0
            if now_att and not paid and e["xp_reward"]:          # pay once, whatever happens to the ticks later
                economy.add_xp(r["user_id"], e["xp_reward"], f"event {eid}")
                economy.check_achievements(r["user_id"])
                paid = e["xp_reward"]
            elif not now_att and paid:                          # ticked by mistake: take back exactly what was paid
                economy.add_xp(r["user_id"], -paid, f"event {eid} attendance removed")
                paid = 0
            db.ex("UPDATE event_rsvps SET attended=?, xp_awarded=? WHERE event_id=? AND user_id=?",
                  (int(now_att), paid, eid, r["user_id"]))
        db.update("events", eid, status="completed")
        db.audit(user()["id"], "event completed", f"#{eid}: {len(attended)} attended")
        flash("Attendance saved and XP awarded.", "success")
    elif action == "cancel":
        db.update("events", eid, status="cancelled")
        db.audit(user()["id"], "event cancelled", f"#{eid} {e['title']}")
    elif action == "delete":
        db.ex("DELETE FROM event_rsvps WHERE event_id=?", (eid,))
        db.ex("DELETE FROM events WHERE id=?", (eid,))
        db.audit(user()["id"], "event deleted", f"#{eid} {e['title']}")
        return redirect(url_for("pages.events"))
    return redirect(url_for("pages.event_detail", eid=eid))


# ------------------------------------------------------------------ leaderboard & achievements
METRICS = {
    "km": ("Distance", "SUM(j.driven_km)"), "revenue": ("Revenue", "SUM(j.revenue)"),
    "jobs": ("Deliveries", "COUNT(*)"), "mass": ("Tonnage", "SUM(j.cargo_mass)/1000.0"),
    "score": ("Avg. score", "AVG(j.score)"), "xp": ("XP earned", "SUM(j.xp)"),
    "realism": ("Realism", "SUM(j.driven_km * (j.score/100.0) * (j.score/100.0) * (1 - j.cargo_damage))"),
    # 0-100, weighted by distance: the share of driving time within the speed limit, times the cargo's condition;
    # a load with a fine counts half. So a long clean career outranks one short lucky trip on equal scores.
    "safety": ("Safety", "100.0 * SUM(j.driven_km * (1 - MIN(1.0, COALESCE(j.speeding_s / NULLIF(j.driving_s, 0), 0)))"
                         " * (1 - MIN(1.0, MAX(0.0, COALESCE(j.cargo_damage, 0))))"
                         " * (CASE WHEN COALESCE(j.fines, 0) > 0 THEN 0.5 ELSE 1 END)"
                         # a load whose accident report found the driver at fault counts as unsafe (accidents.py)
                         " * (CASE WHEN EXISTS (SELECT 1 FROM accident_reports ar WHERE ar.job_id=j.id AND ar.driver_fault=1)"
                         " AND COALESCE((SELECT value FROM settings WHERE key='accident_safety'), '1')='1' THEN 0 ELSE 1 END)"
                         ") / NULLIF(SUM(j.driven_km), 0)"),
}
GLOBAL_METRICS = {k: v for k, v in METRICS.items() if k != "safety"}   # the global board doesn't collect safety


@bp.route("/leaderboard")
@login_required
def leaderboard():
    metric = request.args.get("metric", "km")
    metric = metric if metric in METRICS else "km"
    period = request.args.get("period", "month")
    game = game_scope() or request.args.get("game", "")
    args = [period_start(period)]
    gsql = ""
    if game in ("ats", "ets2"):
        gsql = "AND j.game=?"
        args.append(game)
    rows = db.q(f"""SELECT u.id, u.display_name, u.color, u.xp, u.role, u.custom_role_id, {METRICS[metric][1]} value, COUNT(*) jobs,
                    SUM(j.driven_km) km FROM jobs j JOIN users u ON u.id=j.user_id
                    WHERE j.status='delivered' AND j.finished_at>=? {gsql} AND u.status!='removed'
                    GROUP BY u.id ORDER BY value DESC, km DESC LIMIT 50""", tuple(args))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
    for r in rows:
        r["prog"] = economy.progress(r["xp"])
    if request.args.get("view") == "global":
        from . import global_board
        metric = metric if metric in GLOBAL_METRICS else "km"
        companies, drivers = global_board.board(metric, period, game or "all")
        synced = float(db.setting("global_board_synced", "0") or 0)
        return render_template("leaderboard_global.html", companies=companies, drivers=drivers, metric=metric,
                               metrics=GLOBAL_METRICS, period=period, game=game, synced=synced or None,
                               error=db.setting("global_board_error", ""), joined=global_board.joined(),
                               share=db.setting("global_board_drivers", "0") == "1",
                               page_url=db.setting("global_board_url", ""))
    from . import kudos, reports
    kudos_top = kudos.top(reports.month_bounds(reports.month_key())[0])
    return render_template("leaderboard.html", rows=rows, metric=metric, metrics=METRICS, period=period, game=game,
                           kudos_top=kudos_top)


@bp.route("/leaderboard/global/sync", methods=["POST"])
@login_required
def leaderboard_global_sync():
    from . import global_board
    wait = global_board.manual_wait()
    if wait:
        flash(f"The global leaderboard was just updated. Try again in {wait} seconds.", "info")
        return redirect(url_for("pages.leaderboard", view="global"))
    err = global_board.sync()
    flash(f"Couldn't update the global leaderboard: {err}" if err else "Global leaderboard updated.",
          "error" if err else "success")
    return redirect(url_for("pages.leaderboard", view="global"))


@bp.route("/leaderboard/global/settings", methods=["POST"])
@login_required(role="admin")
def leaderboard_global_settings():
    from . import global_board
    join = request.form.get("global_board") == "1"
    share = join and request.form.get("global_board_drivers") == "1"
    db.set_setting("global_board", "1" if join else "0")
    db.set_setting("global_board_drivers", "1" if share else "0")
    db.audit(user()["id"], "global leaderboard", f"joined={join} drivers={share}")
    err = global_board.sync()        # leaving deletes the company's entry on the server straight away
    if err:
        flash(f"Saved, but the Fleet Manager server couldn't be reached ({err}). It is tried again every 10 minutes.", "error")
    else:
        flash("Your company is on the global leaderboard." if join else "Your company has left the global leaderboard.",
              "success")
    return redirect(url_for("pages.leaderboard", view="global"))


@bp.route("/achievements")
@login_required
def achievements():
    uid = request.args.get("user", "")
    uid = int(uid) if uid.isdecimal() else user()["id"]
    who = db.one("SELECT id, display_name FROM users WHERE id=?", (uid,)) or abort(404)
    holders = db.q("""SELECT code, COUNT(*) n FROM user_achievements GROUP BY code""")
    return render_template("achievements.html", items=economy.achievement_progress(uid), who=who,
                           holders={h["code"]: h["n"] for h in holders}, drivers=users_list(),
                           total=db.val("SELECT COUNT(*) FROM users WHERE status!='removed'", (), 1))


# ------------------------------------------------------------------ announcements / messages / notifications
@bp.route("/announcements", methods=["GET", "POST"])
@login_required
def announcements():
    if request.method == "POST":
        if not can("dispatcher"):
            abort(403)
        if request.form.get("delete", "").isdecimal():
            db.ex("DELETE FROM announcements WHERE id=?", (int(request.form["delete"]),))
        else:
            title, body = txt("title", 120), txt("body", 5000)
            if title and body:
                level = request.form.get("level") if request.form.get("level") in ("info", "important", "event") else "info"
                db.insert("announcements", title=title, body=body, pinned=int(request.form.get("pinned") == "1"),
                          level=level, author_id=user()["id"], created_at=time.time())
                economy.webhook("event", f"📢 **{title}**\n{body[:500]}")
        return redirect(url_for("pages.announcements"))
    rows = db.q("""SELECT a.*, u.display_name FROM announcements a LEFT JOIN users u ON u.id=a.author_id
                   ORDER BY a.pinned DESC, a.created_at DESC LIMIT 100""")
    return render_template("announcements.html", rows=rows)


@bp.route("/messages", methods=["GET", "POST"])
@login_required
def messages():
    from . import linkup
    me = user()
    if request.method == "POST":
        body = txt("body", 2000)
        to = request.form.get("to", "")
        if request.form.get("company"):            # to a linked company
            if not linkup.say(me, request.form["company"], body):
                abort(404)
            return redirect(url_for("pages.messages", company=request.form["company"]))
        if body:
            to_id = int(to) if to.isdecimal() and db.val("SELECT id FROM users WHERE id=? AND status!='removed'", (int(to),)) else None
            if to.isdecimal() and not to_id:
                abort(404)                         # never turn a private message to a missing member into a public one
            db.insert("messages", from_id=me["id"], to_id=to_id, body=body, created_at=request.environ.get("fmpro.asked_at") or time.time())
            if to_id:
                db.notify(to_id, f"New message from {me['display_name']}", f"/messages?with={me['id']}", "info")
        return redirect(url_for("pages.messages", **({"with": to} if to else {})))
    other = request.args.get("with", "")
    firm = linkup.peer(request.args.get("company")) if linkup.accepts("chat") else None
    if firm:
        return render_template("messages.html", rows=linkup.chat(firm["src"]), convs=_conversations(me), other=None, firm=firm, firms=linkup.chats())
    if other.isdecimal():
        other = int(other)
        rows = db.q("""SELECT m.*, u.display_name, u.color FROM messages m JOIN users u ON u.id=m.from_id
                       WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?) ORDER BY created_at DESC LIMIT 200""",
                    (me["id"], other, other, me["id"]))
        if not request.environ.get("fmpro.copy"):             # an offline copy being made isn't the driver reading it
            db.ex("UPDATE messages SET read=1 WHERE to_id=? AND from_id=?", (me["id"], other))
    else:
        other = None
        rows = db.q("""SELECT m.*, u.display_name, u.color FROM messages m JOIN users u ON u.id=m.from_id
                       WHERE to_id IS NULL ORDER BY created_at DESC LIMIT 200""")
    return render_template("messages.html", rows=list(reversed(rows)), convs=_conversations(me), other=other, firm=None, firms=linkup.chats())


def _conversations(me):
    return db.q("""SELECT u.id, u.display_name, u.color,
                   (SELECT COUNT(*) FROM messages WHERE from_id=u.id AND to_id=? AND read=0) unread
                   FROM users u WHERE u.id!=? AND u.status!='removed' ORDER BY unread DESC, u.display_name""",
                (me["id"], me["id"]))


@bp.route("/notifications/read", methods=["POST"])
@login_required
def notifications_read():
    db.ex("UPDATE notifications SET read=1 WHERE user_id=?", (user()["id"],))
    return back()


@bp.route("/notifications/<int:nid>/delete", methods=["POST"])
@login_required
def notification_delete(nid):
    """Delete one of your own notifications (someone else's id simply matches nothing)."""
    db.ex("DELETE FROM notifications WHERE id=? AND user_id=?", (nid, user()["id"]))
    if request.headers.get("X-CSRF"):
        return {"ok": True}
    return back()


@bp.route("/notifications/clear", methods=["POST"])
@login_required
def notifications_clear():
    """Delete all of your own notifications."""
    db.ex("DELETE FROM notifications WHERE user_id=?", (user()["id"],))
    if request.headers.get("X-CSRF"):
        return {"ok": True}
    flash("All notifications deleted.", "success")
    return back()


# ------------------------------------------------------------------ settings
# settings stored per metric unit but shown/typed in the viewer's units:
# key -> (imperial value per stored metric value, decimals shown, imperial label, metric label)
UNIT_SETTINGS = {
    "fuel_price": (L_PER_GAL, 2, "Diesel price per gallon", "Diesel price per litre"),
    "adblue_price": (L_PER_GAL, 2, "AdBlue / DEF price per gallon", "AdBlue price per litre"),
    "driver_pay_per_km": (KM_PER_MI, 2, "Driver pay per mile", "Driver pay per km"),
    "xp_per_km": (KM_PER_MI, 2, "XP per mile", "XP per km"),
    "xp_per_tonne": (0.90718474, 2, "XP per ton (2,000 lb)", "XP per tonne"),
    "speeding_tolerance_kmh": (1 / KM_PER_MI, 1, "Speeding tolerance (mph)", "Speeding tolerance (km/h)"),
    "licence_speed_over_kmh": (1 / KM_PER_MI, 1, "Speed allowed over the limit (mph)",
                               "Speed allowed over the limit (km/h)"),
    "nl_short_km": (1 / KM_PER_MI, 0, "Short load limit (mi)", "Short load limit (km)"),
    "fuel_bonus_min_km": (1 / KM_PER_MI, 0, "Fuel bonus: shortest load (mi)", "Fuel bonus: shortest load (km)"),
    "tender_base_rate": (KM_PER_MI, 3, "Tender rate when there's no history (per mile)",
                         "Tender rate when there's no history (per km)"),
}


def unit_settings_view(units):
    """{key: {label, value}} for the Economy tab, in the given units."""
    out = {}
    for key, (f, dec, imp_label, met_label) in UNIT_SETTINGS.items():
        v = db.setting_f(key)
        imp = units == "imperial"
        val = round(v * f if imp else v, dec)
        out[key] = {"label": imp_label if imp else met_label, "value": int(val) if dec == 0 else val}
    return out


SETTING_FIELDS = {
    "company_name": ("str", 64), "company_tag": ("str", 8), "company_motto": ("str", 120),
    "company_color": ("color", 7), "theme_navy": ("color", 7), "theme_accent": ("color", 7), "currency": ("str", 4), "units": ("choice", ("imperial", "metric")),
    "default_game": ("choice", ("ats", "ets2")), "language": ("choice", ("en", "de", "pl", "es", "fr")), "fuel_price": ("num", (0, 100)), "adblue_price": ("num", (0, 100)), "fuel_price_game": ("bool", None),
    "driver_pay_per_km": ("num", (0, 100)), "driver_commission_pct": ("num", (0, 100)),
    "xp_per_km": ("num", (0, 100)), "xp_per_tonne": ("num", (0, 100)), "speeding_tolerance_kmh": ("num", (0, 50)),
    "nl_short_km": ("num", (0, 10000)),
    "repair_cost_per_pct": ("num", (0, 100000)), "trailer_repair_cost_per_pct": ("num", (0, 100000)), "wear_soon_pct": ("num", (1, 25)), "worn_truck_pct": ("num", (1, 100)),
    "maint_price_service": ("num", (0, 1e6)), "maint_price_tyres": ("num", (0, 1e6)),
    "maint_price_inspection": ("num", (0, 1e6)), "maint_price_upgrade": ("num", (0, 1e6)), "maint_price_wash": ("num", (0, 1e6)),
    "dvir_repair_per_defect": ("num", (0, 1e6)),
    "industries_on": ("bool", None), "industries_price": ("num", (10, 1000)), "industries_seasons": ("bool", None), "industries_breakdowns": ("bool", None),
    "auto_create_trucks": ("bool", None), "auto_charge_repairs": ("bool", None),
    "trailer_registration_fee": ("num", (0, 1e6)), "trailer_registration_fine": ("num", (0, 1e6)), "trailer_inspection_price": ("num", (0, 1e6)), "crew_on": ("bool", None), "crew_wage": ("num", (0, 1e6)), "crew_pay": ("num", (10, 100)), "crew_trouble": ("bool", None), "crew_shop": ("bool", None), "crew_daily": ("bool", None), "crew_workdays": ("num", (5, 7)), "registration_block": ("bool", None), "registration_driver_pays": ("bool", None), "credit_card_on": ("bool", None), "night_school_on": ("bool", None), "family_on": ("bool", None), "truck_show_on": ("bool", None), "side_business_on": ("bool", None), "bankruptcy_on": ("bool", None), "bankruptcy_limit": ("num", (0, 1e8)), "personal_loans": ("bool", None), "bank_opening": ("num", (0, 1e6)), "drivers_pay_fines": ("bool", None), "household_bills": ("bool", None), "household_scale": ("num", (0, 10)), "household_home_bonus": ("num", (0, 10000)), "homes_on": ("bool", None), "vacations_on": ("bool", None), "my_garage_on": ("bool", None), "surprises_on": ("bool", None), "surprises_limit": ("num", (0, 1e6)), "owner_operators": ("bool", None), "oo_share": ("num", (40, 95)), "oo_apply": ("bool", None), "dotm_on": ("bool", None), "dotm_days": ("num", (1, 15)), "dotm_xp": ("num", (0, 100000)), "budget_alerts_on": ("bool", None), "seasons_on": ("bool", None), "season_xp": ("num", (0, 100000)), "season_bonus": ("num", (0, 1e7)), "trips_on": ("bool", None), "rivals_on": ("bool", None), "rivals_count": ("num", (3, 10)), "rival_research_fee": ("num", (0, 1e6)), "terminals_on": ("bool", None), "terminal_rent_per_slot": ("num", (0, 100000)), "terminal_open_fee": ("num", (0, 1e7)), "terminal_bonus_pct": ("num", (0, 50)), "terminal_slot_fee": ("num", (0, 1e7)), "terminal_garage_fee": ("num", (0, 1e7)), "terminal_garage_upkeep": ("num", (0, 1e6)), "terminal_garage_pct": ("num", (0, 90)), "terminal_garage_parts_pct": ("num", (0, 50)), "terminal_transfer_cost": ("num", (0, 1e6)), "terminal_win_xp": ("num", (0, 100000)), "terminal_buildings_on": ("bool", None), "terminal_fuel_price": ("num", (0, 1e7)), "terminal_lounge_price": ("num", (0, 1e7)), "terminal_wash_price": ("num", (0, 1e7)), "terminal_sales_price": ("num", (0, 1e7)), "terminal_gate_price": ("num", (0, 1e7)), "terminal_building_upkeep": ("num", (0, 100)), "bigprojects_on": ("bool", None), "world_events_on": ("bool", None), "world_relief_on": ("bool", None), "world_events_often": ("choice", ("rare", "normal", "often")), "tenders_on": ("bool", None), "tender_base_rate": ("num", (0.1, 20)), "tender_penalty": ("num", (0, 1e6)), "shop_on": ("bool", None), "mechanic_wage": ("num", (0, 100000)), "mechanic_train_cost": ("num", (0, 1e6)), "mechanic_train_days": ("num", (0.5, 30)), "shop_parts_price": ("num", (0, 10000)), "shop_bulk1_qty": ("num", (0, 5000)), "shop_bulk1_pct": ("num", (0, 75)), "shop_bulk2_qty": ("num", (0, 5000)), "shop_bulk2_pct": ("num", (0, 75)), "shop_bulk3_qty": ("num", (0, 5000)), "shop_bulk3_pct": ("num", (0, 75)), "shop_reorder_at": ("num", (0, 5000)), "shop_reorder_qty": ("num", (1, 5000)), "registration_on": ("bool", None), "registration_fee": ("num", (0, 1e6)), "registration_days": ("num", (30, 3650)), "registration_fine": ("num", (0, 1e6)), "permit_fee": ("num", (0, 1e6)), "permit_days": ("num", (1, 365)), "emissions_on": ("bool", None), "co2_target": ("num", (5, 500)), "green_bonus_pct": ("num", (0, 20)), "weather_on": ("bool", None), "hazard_pay_pct": ("num", (0, 50)), "hazard_xp": ("num", (0, 10000)), "market_on": ("bool", None), "delivery_rep_on": ("bool", None), "scorecard_on": ("bool", None), "safe_trip_bonus": ("num", (0, 1e6)), "safe_trip_min": ("num", (50, 100)), "roadside_on": ("bool", None), "weigh_chance_pct": ("num", (0, 100)), "breakdown_wear_pct": ("num", (0, 100)), "breakdown_chance_pct": ("num", (0, 100)), "theft_stop_min": ("num", (1, 600)), "theft_chance_pct": ("num", (0, 100)), "theft_loss_pct": ("num", (0, 100)), "tow_cost": ("num", (0, 1e6)), "safety_pay_on": ("bool", None), "safety_pay_good_pct": ("num", (0, 25)), "safety_pay_cond_pct": ("num", (0, 25)), "safety_pay_bad_pct": ("num", (0, 25)), "mergers_on": ("bool", None), "buyout_open": ("bool", None), "shares_on": ("bool", None), "newsletter_on": ("bool", None), "newsletter_discord": ("bool", None), "newsletter_hold_h": ("num", (0, 336)), "handbook_block": ("bool", None), "handbook_remind_days": ("num", (0, 60)), "accident_safety": ("bool", None), "accident_charge_pct": ("num", (0, 100)), "welcome_xp": ("num", (0, 100000)), "accident_damage_pct": ("num", (0, 100)), "referral_on": ("bool", None), "referral_loads": ("num", (1, 1000)), "referral_xp": ("num", (0, 100000)), "referral_cash": ("num", (0, 1e7)), "profit_share_on": ("bool", None), "profit_share_pct": ("num", (0, 50)), "profit_share_split": ("choice", ("loads", "revenue", "equal")), "oo_contract_weeks": ("num", (0, 520)), "promote_on": ("bool", None), "mentor_xp": ("num", (0, 10000)), "promote_loads": ("num", (1, 1000)), "promote_damage_free": ("bool", None), "promote_max_points": ("num", (0, 12)), "oo_insurance": ("num", (0, 10000)), "income_tax_pct": ("num", (0, 60)), "income_tax_yearly": ("bool", None), "company_tax_pct": ("num", (0, 60)), "truck_insurance_weekly": ("num", (0, 10000)), "per_diem": ("num", (0, 10000)), "invoice_terms": ("choice", ("0", "7", "15", "30", "60")), "invoice_factor_pct": ("num", (0, 20)), "invoice_late_fee": ("num", (0, 10000)), "retire_match_pct": ("num", (0, 200)), "retire_match_cap": ("num", (0, 15)), "retire_return": ("num", (0, 15)), "retire_vest_weeks": ("num", (0, 260)), "retire_free_years": ("num", (0, 50)), "fuel_card_limit": ("num", (0, 1e7)), "warranty_pct": ("num", (0, 50)), "warranty_months": ("num", (1, 120)), "overtime_hours": ("num", (0, 168)), "overtime_pct": ("num", (0, 200)), "cargo_claim_pct": ("num", (0, 100)), "cargo_claim_x": ("num", (0, 10)), "cargo_claim_driver_pct": ("num", (0, 100)), "pto_hours": ("num", (0, 1000)), "pto_day_pay": ("num", (0, 100000)), "inspection_due_days": ("num", (0, 3650)), "inspection_overdue_fine": ("num", (0, 100000)), "fuel_bonus": ("num", (0, 100000)), "fuel_bonus_min_km": ("num", (1, 10000)), "brokers_on": ("bool", None), "growth_on": ("bool", None), "cargo_market_on": ("bool", None), "reserve_target": ("num", (0, 1e8)), "pwa_on": ("bool", None), "push_on": ("bool", None), "push_contact": ("str", 120), "savings_apr": ("num", (0, 20)), "savings_credit_min": ("num", (0, 1e7)), "require_manual_approval": ("bool", None), "agent_jobs_need_approval": ("bool", None), "telemetry_mode": ("choice", ("auto", "demo", "off")),
    "discord_webhook": ("url", 300), "webhook_on_delivery": ("bool", None), "webhook_on_event": ("bool", None), "webhook_on_achievement": ("bool", None),
    "webhook_applications": ("url", 300), "webhook_on_application": ("bool", None),
    "weekly_recap": ("bool", None), "weekly_recap_day": ("choice", ("0", "1", "2", "3", "4", "5", "6")),
    "recruitment_open": ("bool", None), "recruitment_text": ("str", 1000),
    "hos_enabled": ("bool", None), "hos_rules_ats": ("choice", ("us70", "us60")), "hos_rules_ets2": ("choice", ("eu",)),
    "hos_fine": ("num", (0, 1e6)), "dvir_required": ("bool", None), "dvir_fine": ("num", (0, 1e6)), "dvir_grace_min": ("num", (0, 1440)), "inspect_link_accept": ("bool", None), "licence_link_accept": ("bool", None),
    "hos_link_accept": ("bool", None), "medical_link_accept": ("bool", None), "records_link_accept": ("bool", None), "xp_link_accept": ("bool", None), "work_link_accept": ("bool", None), "jobs_link_accept": ("bool", None), "jobs_link_hold": ("bool", None), "offline_copies": ("bool", None),
    "papers_link_accept": ("bool", None), "wear_link_accept": ("bool", None), "timeoff_link_accept": ("bool", None), "loads_link_accept": ("bool", None), "trade_link_accept": ("bool", None), "chat_link_accept": ("bool", None), "projects_link_accept": ("bool", None), "events_link_accept": ("bool", None),
    "fluid_alerts": ("bool", None), "inspections_enabled": ("bool", None), "inspection_chance_pct": ("num", (0, 100)), "oos_fine": ("num", (0, 1e6)),
    "licence_enabled": ("bool", None), "licence_block": ("bool", None), "licence_tickets": ("bool", None),
    "medcard_on": ("bool", None), "medcard_block": ("bool", None), "medcard_company": ("bool", None), "medcard_cost": ("num", (0, 10000)),
    "licence_fine": ("num", (0, 1e6)), "licence_speed_over_kmh": ("num", (0, 100)), "licence_speed_min": ("num", (1, 120)), "licence_retest_hours": ("num", (0, 720)),
    "allowed_hosts": ("hosts", 400),
}

HOST_RX = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")


def clean_hosts(raw):
    """'a.example.com, b.net' -> (['a.example.com', 'b.net'], [bad entries]). Accepts commas, spaces or new lines;
    strips http(s)://, a path or a :port someone pasted with it."""
    good, bad = [], []
    for part in re.split(r"[\s,;]+", (raw or "").strip().lower()):
        if not part:
            continue
        h = re.sub(r"^[a-z]+://", "", part).split("/")[0]
        h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
        if HOST_RX.match(h) and h not in good:
            good.append(h)
        elif h not in good:
            bad.append(part)
    return good, bad


def allow_host(host):
    """Add one host name to the allowed list (IP addresses never need it). True when it was added."""
    hosts, _ = clean_hosts(db.setting("allowed_hosts", ""))
    h = (host or "").strip().lower()
    try:
        import ipaddress
        ipaddress.ip_address(h)
        return False
    except ValueError:
        pass
    if not HOST_RX.match(h) or h in hosts:
        return False
    db.set_setting("allowed_hosts", ", ".join(hosts + [h]))
    return True


@bp.route("/settings/colours.css")
@login_required(role="admin")
def theme_preview():
    """Settings > Company live preview: the exact CSS that saving these two colours would give."""
    from . import theme
    resp = make_response(theme.css(request.args.get("navy", ""), request.args.get("accent", "")))
    resp.headers["Content-Type"] = "text/css; charset=utf-8"
    return resp


@bp.route("/settings", methods=["GET", "POST"])
@login_required(role="admin")
def settings():
    from . import settings_tools
    if request.method == "POST":
        section = request.form.get("section", "")
        before = db.all_settings()                         # for the change history (Settings > Changes & backup)
        recap_was = db.setting("weekly_recap", "0")
        for key, (kind, arg) in SETTING_FIELDS.items():
            if f"has_{key}" not in request.form and key not in request.form:
                continue
            if key == "units" and section != "company":   # other tabs post units only to say what they're typed in
                continue
            if kind == "bool":
                db.set_setting(key, "1" if request.form.get(key) == "1" else "0")
            elif kind == "num" and key in UNIT_SETTINGS and request.form.get("units") == "imperial":
                f, dec = UNIT_SETTINGS[key][:2]
                shown = round(db.setting_f(key) * f, dec)
                v = num(key, 0, 1e12, None)
                if v is not None and abs(v - shown) > 1e-9:   # unchanged fields keep their exact metric value
                    db.set_setting(key, max(arg[0], min(arg[1], v / f)))
            elif kind == "num":
                db.set_setting(key, num(key, arg[0], arg[1], db.setting_f(key)))
            elif kind == "choice":
                if request.form.get(key) in arg:
                    db.set_setting(key, request.form[key])
            elif kind == "color":
                if re.fullmatch(r"#[0-9a-fA-F]{6}", request.form.get(key, "")):
                    db.set_setting(key, request.form[key])
            elif kind == "url":
                v = txt(key, arg)
                if v == "" or v.startswith("https://"):
                    db.set_setting(key, v)
                else:
                    flash("Webhook URL must start with https://", "error")
            elif kind == "hosts":
                good, bad = clean_hosts(request.form.get(key, "")[:arg])
                db.set_setting(key, ", ".join(good))
                if bad:
                    flash("Left out (not a host name): " + ", ".join(bad[:5]), "error")
            else:
                db.set_setting(key, txt(key, arg))
        if recap_was != "1" and db.setting("weekly_recap", "0") == "1":
            db.set_setting("weekly_recap_last", time.time())   # the first recap goes out on the next posting day
        if "telemetry_user_id" in request.form:
            tu = opt_id("telemetry_user_id", "users")
            if tu:
                db.set_setting("telemetry_user_id", tu)
        if section == "company" and request.form.get("theme_reset") == "1":
            db.set_setting("theme_navy", "")
            db.set_setting("theme_accent", "")
        settings_tools.record(user()["id"], before)
        db.audit(user()["id"], "settings", section)
        flash("Settings saved.", "success")
        return redirect(url_for("pages.settings", tab=section or None))
    tab = request.args.get("tab", "company")
    tab = "about" if tab == "licence" else tab            # the old Licence tab (links in older guides)
    if tab == "data" and not can("owner"):
        abort(403)
    from .ops import CLEAR_CONFIRM, DISSOLVE_CONFIRM, data_counts, dissolved
    from .auth import current_units
    return render_template("settings.html", tab=tab, drivers=users_list(), uf=unit_settings_view(current_units()),
                           st=settings_tools.view(tab),
                           data_counts=data_counts() if tab == "data" else None, clear_confirm=CLEAR_CONFIRM, dissolve_confirm=DISSOLVE_CONFIRM,
                           dissolved=dissolved(), game_start=_game_start_view() if tab == "telemetry" else None,
                           autostart=_autostart_view() if tab == "autostart" and can("owner") else None,
                           about={"company_id": online_id.company_id(), "server": licensing.server_url()},
                           bot=_bot_view() if tab == "integrations" else None,
                           dlogin=_dlogin_view() if tab == "integrations" else None,
                           chat=_chat_view() if tab == "integrations" else None,
                           status=HUB.local_status, plugin=plugin_status(),
                           frames=HUB.sampler.frames if HUB.sampler else 0,
                           audit=db.q("""SELECT a.*, u.display_name FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
                                         ORDER BY a.created_at DESC LIMIT 50"""))


def _dlogin_view():
    from . import discord_login
    try:
        return discord_login.view()
    except Exception:
        logging.getLogger(__name__).exception("discord login view")
        return None


def _bot_view():
    from . import discord_bot
    return discord_bot.view()


def _chat_view():
    from . import stream_chat
    return stream_chat.view()


@bp.route("/settings/tray-notify", methods=["POST"])
@login_required(role="admin")
def tray_notify():
    on = request.form.get("on") == "1"
    db.set_setting("tray_notifications", "1" if on else "0")
    db.audit(user()["id"], "settings", f"Windows notifications {'on' if on else 'off'}")
    flash(f"Windows notifications are {'on' if on else 'off'}.", "success")
    return redirect(url_for("pages.settings", tab="about"))


@bp.route("/settings/stop", methods=["POST"])
@login_required(role="owner")
def stop_program():
    """Stop Fleet Manager Pro (it runs without a window). The page answers first, then the program ends."""
    stop = current_app.config.get("STOP")
    if not stop:
        flash("This copy wasn't started by the Fleet Manager Pro launcher, so it can't stop itself. Close its window.", "error")
        return redirect(url_for("pages.settings", tab="about"))
    db.audit(user()["id"], "stop", "Fleet Manager Pro stopped from Settings > About")
    import threading
    threading.Timer(1.5, stop).start()
    return render_template("stopped.html")


@bp.route("/settings/update", methods=["POST"])
@login_required(role="admin")
def update_action():
    action = request.form.get("action")
    if action == "check":
        st = updater.check()
        if st["available"]:
            flash(f"Update available: Fleet Manager Pro {st['version']}.", "success")
        elif st["error"]:
            flash(st["error"], "error")
        else:
            flash(f"You're on the latest version ({updater.current_version()}).", "success")
    elif action == "install":
        msg = updater.install_now()
        if msg is None:
            flash("Updating… Fleet Manager Pro will close and reopen in a few seconds.", "success")
        else:
            ok = msg.startswith("The update was downloaded")
            flash(msg, "success" if ok else "error")
    elif action in ("auto_on", "auto_off"):
        on = action == "auto_on"
        db.set_setting("auto_update", "1" if on else "0")
        db.audit(user()["id"], "automatic updates", "on" if on else "off")
        flash("Updates will now install automatically when nobody is driving." if on else
              "Automatic updates off: updates wait for you to click Update now.", "success")
        if on and updater.state()["available"]:
            res = updater.auto_install()
            if res == "installing":
                flash("Installing the waiting update… Fleet Manager Pro will close and reopen in a few seconds.", "success")
            elif res.startswith("busy"):
                flash(f"The waiting update will install once nobody is driving ({res[6:]}).", "success")
    return redirect(url_for("pages.updates"))


@bp.route("/updates")
@login_required(role="admin")
def updates():
    return render_template("updates.html")


@bp.route("/whats-new")
@login_required
def whats_new():
    """The release notes, newest first. Right after an update the browser opens here, and the versions this member
    hasn't seen yet are shown first as what's new in the update."""
    from . import whatsnew
    new = [v for v, _n in whatsnew.for_user(user())]
    return render_template("whats_new.html", log=whatsnew.released(), new=new)


@bp.route("/whats-new/seen", methods=["POST"])
@login_required
def whats_new_seen():
    """The member closed the What's new window: don't show it again until the next update."""
    from . import whatsnew
    from .auth import safe_next
    whatsnew.seen(user()["id"])
    if request.headers.get("X-CSRF"):
        return "", 204
    return redirect(safe_next(request.form.get("next"), url_for("pages.dashboard")))


@bp.route("/settings/webhook-test", methods=["POST"])
@login_required(role="admin")
def webhook_test():
    kind = "test_application" if request.form.get("which") == "applications" else "test"
    economy.webhook(kind, f"✅ Test {'application ' if kind == 'test_application' else ''}message from "
                          f"{db.setting('company_name') or 'Fleet Manager Pro'}")
    flash("Test message sent (if the webhook URL is valid it will appear in Discord).", "success")
    return redirect(url_for("pages.settings", tab="integrations"))


# ------------------------------------------------------------------ plugin installer
PLUGIN_DLL = os.path.join(RES, "plugin", "scs-telemetry.dll")
GAME_DIRS = {"ats": "American Truck Simulator", "ets2": "Euro Truck Simulator 2"}


def _steam_libraries():
    roots = []
    try:  # Steam's own install path from the registry
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            roots.append(os.path.normpath(winreg.QueryValueEx(k, "SteamPath")[0]))
    except (ImportError, OSError):
        pass
    for drive in "CDEFGH":
        roots += [f"{drive}:\\Program Files (x86)\\Steam", f"{drive}:\\Program Files\\Steam"]
    libs = []
    for root in roots:
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        if os.path.exists(vdf):
            libs.append(root)
            try:
                with open(vdf, encoding="utf-8", errors="replace") as f:
                    libs += [p.replace("\\\\", "\\") for p in re.findall(r'"path"\s+"([^"]+)"', f.read())]
            except OSError:
                pass
    for drive in "DEFGH":
        libs += [f"{drive}:\\SteamLibrary", f"{drive}:\\Steam"]
    seen, out = set(), []
    for lib in libs:
        k = os.path.normcase(lib)
        if k not in seen and os.path.isdir(os.path.join(lib, "steamapps", "common")):
            seen.add(k)
            out.append(lib)
    return out


def _md5(path):
    with open(path, "rb") as f:
        return hashlib.md5(f.read(), usedforsecurity=False).hexdigest()


def _installed(game):
    """The install folders of one game found on this PC."""
    from .savegame import GAME_FOLDERS
    want = GAME_FOLDERS.get(game, "").lower()
    return [d for _gid, name, d in _game_dirs() if name.lower() == want]


def _game_dirs():
    out = []
    for lib in _steam_libraries():
        for gid, folder in GAME_DIRS.items():
            out.append((gid, folder, os.path.join(lib, "steamapps", "common", folder)))
    for d in [x for x in (db.setting("extra_game_dirs", "") or "").split("|") if x]:
        name = "Euro Truck Simulator 2" if "euro" in d.lower() else "American Truck Simulator" if "american" in d.lower() else os.path.basename(d.rstrip("\\/"))
        out.append(("custom", name, d))
    seen, res = set(), []
    for gid, folder, gdir in out:
        k = os.path.normcase(os.path.abspath(gdir))
        if k not in seen and os.path.isdir(os.path.join(gdir, "bin", "win_x64")):
            seen.add(k)
            res.append((gid, folder, gdir))
    return res


def plugin_status():
    bundled = _md5(PLUGIN_DLL) if os.path.exists(PLUGIN_DLL) else None
    games = []
    for gid, folder, gdir in _game_dirs():
        pdir = os.path.join(gdir, "bin", "win_x64", "plugins")
        dll = os.path.join(pdir, "scs-telemetry.dll")
        state = "missing"
        if os.path.exists(dll):
            state = "installed" if _md5(dll) == bundled else "different version"
        games.append({"game": gid, "name": folder, "dir": pdir, "state": state})
    return {"bundled": bool(bundled), "games": games}


@bp.route("/settings/plugin-install", methods=["POST"])
@login_required(role="admin")
def plugin_install():
    # this writes a file on the server PC, so it only works from a browser on that PC itself
    try:
        local = __import__("ipaddress").ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        local = False
    if not local:
        flash("Installing the game plugin only works from a browser on the PC that runs Fleet Manager Pro.", "error")
        return redirect(url_for("pages.settings", tab="telemetry"))
    custom = txt("game_dir", 400)
    if custom:
        if not os.path.isdir(os.path.join(custom, "bin", "win_x64")):
            flash("That folder isn't a game folder — pick the one that contains bin\\win_x64 "
                  "(e.g. ...\\steamapps\\common\\American Truck Simulator).", "error")
            return redirect(url_for("pages.settings", tab="telemetry"))
        dirs = [x for x in (db.setting("extra_game_dirs", "") or "").split("|") if x]
        if custom not in dirs:
            db.set_setting("extra_game_dirs", "|".join(dirs + [custom]))
        target = os.path.join(custom, "bin", "win_x64", "plugins")
    else:
        target = request.form.get("dir", "")
    allowed = {g["dir"] for g in plugin_status()["games"]}
    if target not in allowed:
        abort(400)
    try:
        os.makedirs(target, exist_ok=True)
        shutil.copy2(PLUGIN_DLL, os.path.join(target, "scs-telemetry.dll"))
        flash("Telemetry plugin installed. Restart the game and accept the 'advanced SDK features' prompt.", "success")
    except PermissionError:
        flash("Windows blocked the copy. Run Fleet Manager Pro as administrator once, or copy "
              "plugin\\scs-telemetry.dll into that folder yourself.", "error")
    except OSError as e:
        flash(f"Could not install: {e}", "error")
    return redirect(url_for("pages.settings", tab="telemetry"))


def _game_start_view():
    """Settings > Telemetry: the start-with-the-game files already put on this PC's Desktop, per game."""
    from . import gamestart
    out = []
    for g, (name, short, _sid) in gamestart.GAMES.items():
        path = db.setting(f"game_start_{g}", "") or ""
        if path and not os.path.isfile(path):
            path = ""
        out.append({"game": g, "name": name, "short": short, "path": path,
                    "launch": gamestart.launch_option(path) if path else ""})
    return out


@bp.route("/telemetry/restart", methods=["POST"])
@login_required(role="admin")
def tracker_restart():
    """The banner's (and Settings > Telemetry's) Restart: a fresh tracker, without restarting Fleet Manager Pro."""
    from .auth import safe_next
    was = HUB.tracker_problem()
    HUB.restart_local()
    db.audit(user()["id"], "tracker restarted", (was or {}).get("kind", "by hand"))
    flash("The tracker restarted. Live data and job logging carry on as soon as the game sends data.", "success")
    return redirect(safe_next(request.form.get("next"), url_for("pages.settings", tab="telemetry")))


def _from_this_pc():
    try:
        return __import__("ipaddress").ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


def _autostart_view():
    """Settings > Auto start: is it on for this copy, which games, is the watcher running."""
    from . import autostart, gamestart
    reg = current_app.config.get("AUTOSTART_REG")
    data = current_app.config["DATA_DIR"]
    owner = autostart.owner_of_entry(data, reg)
    state = "this" if autostart.is_on(data, reg) else ("other" if owner == "other" else "")
    cfg = autostart.load(data)
    chosen = cfg["games"] if state == "this" else list(autostart.GAME_EXES)
    from . import connectfiles
    return {"state": state, "local": _from_this_pc(), "open": cfg["open"], "when": cfg["when"],
            "connect_on": connectfiles.is_on(), "connect_files": [os.path.basename(f) for f in connectfiles.found()],
            "watching": state == "this" and (reg is not None or autostart.watcher_running()),
            "other": autostart.data_dir_of(autostart.read_entry(reg)) if state == "other" else "",
            "games": [{"game": g, "name": name, "on": g in chosen} for g, (name, _s, _id) in gamestart.GAMES.items()]}


@bp.route("/settings/connect-files", methods=["POST"])
@login_required(role="owner")
def connect_files_save():
    """Run the driver connection files when Fleet Manager Pro starts: on (default) or off."""
    from . import connectfiles
    on = request.form.get("on") == "1"
    db.set_setting(connectfiles.KEY, "1" if on else "0")
    db.audit(user()["id"], "settings", f"connection files at start {'on' if on else 'off'}")
    flash("Connection files will run when Fleet Manager Pro starts." if on
          else "Connection files won't run when Fleet Manager Pro starts.", "ok")
    return redirect(url_for("pages.settings", tab="autostart"))


@bp.route("/settings/autostart", methods=["POST"])
@login_required(role="owner")
def autostart_save():
    """Turn auto start on (or change its games) or off. Only from a browser on this PC: it changes this PC's
    start-up list."""
    from . import autostart
    if not _from_this_pc():
        flash("Auto start can only be changed from a browser on the PC that runs Fleet Manager Pro.", "error")
        return redirect(url_for("pages.settings", tab="autostart"))
    reg = current_app.config.get("AUTOSTART_REG")
    data = current_app.config["DATA_DIR"]
    action = request.form.get("action", "")
    from .auth import safe_next
    back = redirect(safe_next(request.form.get("next"), url_for("pages.settings", tab="autostart")))
    if action == "hide-prompt":
        db.set_setting("autostart_prompt_hidden", "1")
        return back
    if action == "off":
        autostart.disable(data, reg)
        db.audit(user()["id"], "auto start", "off")
        flash("Auto start is off. Fleet Manager Pro no longer starts with the game.", "success")
        return back
    if action != "on":
        abort(400)
    games = [g for g in request.form.getlist("games") if g in autostart.GAME_EXES]
    when = request.form.get("when") if request.form.get("when") in autostart.WHEN else "game"
    if not games and when == "game":
        flash("Tick at least one game, or turn auto start off.", "error")
        return back
    try:
        autostart.enable(data, games, current_app.config.get("AUTOSTART_PORT") or current_app.config.get("PORT") or 8760,
                         current_app.config.get("AUTOSTART_ARGS") or [], reg=reg, spawn=reg is None,
                         open_browser=request.form.get("open") == "1", when=when)
    except OSError as e:
        flash(f"Couldn't turn auto start on: {e.strerror or e}", "error")
        return back
    names = " and ".join({"ats": "ATS", "ets2": "ETS2"}[g] for g in games)
    db.audit(user()["id"], "auto start", f"on ({when}): " + ", ".join(games))
    if when == "signin":
        flash("Auto start is on. Fleet Manager Pro will start when you sign in to Windows.", "success")
    else:
        flash(f"Auto start is on. Fleet Manager Pro will start by itself when you start {names}.", "success")
    return back


@bp.route("/settings/game-start/<game>.bat")
@login_required(role="owner")
def game_start_bat(game):
    """The start-with-the-game batch file, to save anywhere on this PC."""
    from . import gamestart
    if not gamestart.safe(game):
        abort(404)
    resp = current_app.response_class(gamestart.batch(game, current_app.config.get("PORT")),
                                      mimetype="application/octet-stream")
    resp.headers["Content-Disposition"] = f'attachment; filename="{gamestart.filename(game)}"'
    resp.headers["Cache-Control"] = "no-store"
    db.audit(user()["id"], "game start file", f"{game} downloaded")
    return resp


@bp.route("/settings/game-start", methods=["POST"])
@login_required(role="owner")
def game_start_desktop():
    """Put the start-with-the-game batch file on this PC's Desktop (only from a browser on this PC)."""
    from . import gamestart
    back = redirect(url_for("pages.settings", tab="telemetry") + "#game-start")
    try:
        local = __import__("ipaddress").ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        local = False
    if not local:
        flash("Putting the file on the Desktop only works from a browser on the PC that runs Fleet Manager Pro. "
              "Use Download instead.", "error")
        return back
    game = gamestart.safe(request.form.get("game", ""))
    if not game:
        abort(400)
    folder = current_app.config.get("DESKTOP_DIR") or gamestart.desktop()
    try:
        path = gamestart.write(game, folder, current_app.config.get("PORT"))
    except OSError as e:
        flash(f"Couldn't write the file to the Desktop: {e.strerror or e}", "error")
        return back
    db.set_setting(f"game_start_{game}", path)
    db.audit(user()["id"], "game start file", f"{game} on the Desktop: {path}")
    flash(f"\"{os.path.basename(path)}\" is on your Desktop. Double-click it to start Fleet Manager Pro and the game "
          "together, or paste the launch option below into Steam so Play starts both.", "success")
    return back
