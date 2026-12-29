"""Insights, Route Planner and System pages.

  /insights   12-month profit trend, per-distance economics, best lanes, cargo, trucks and drivers, fuel by load
              weight, empty miles and pay trends
  /planner    what a lane has really paid the company, best lanes to run, an estimate for a new lane
  /system     automatic + manual database backups, log viewer / download, health of this copy
"""
import logging
import os
import re
import tempfile
import threading
import time
import zipfile

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for

from . import VERSION, db, units
from .auth import game_sql, login_required, user

bp = Blueprint("insights", __name__)
log = logging.getLogger("fmpro.system")
DAY = 86400
KM_PER_MI = units.KM_PER_MI
PERIODS = {"30d": ("30 days", 30), "90d": ("90 days", 90), "year": ("12 months", 365), "all": ("All time", None)}
STARTED = time.time()


def _per_unit():
    """(label, km per unit) for 'per mile' / 'per km' figures in the viewer's units."""
    return units.per_unit()


def _since(period):
    days = PERIODS.get(period, PERIODS["90d"])[1]
    return time.time() - days * DAY if days else 0


# a delivered job's distance: what was driven, else what was planned
KM = "COALESCE(NULLIF(j.driven_km, 0), j.planned_km, 0)"
COST = "(j.driver_pay + j.fuel_cost + j.tolls + (j.fines - COALESCE(j.driver_fines, 0)) + j.ferry + j.train)"
ON_TIME = ("SUM(CASE WHEN j.game_time_deadline IS NOT NULL AND j.game_time_end IS NOT NULL "
           "AND j.game_time_end <= j.game_time_deadline THEN 1 ELSE 0 END)")
TIMED = "SUM(CASE WHEN j.game_time_deadline IS NOT NULL AND j.game_time_end IS NOT NULL THEN 1 ELSE 0 END)"


def _delivered(since=0, extra="", args=()):
    cond, gargs = game_sql("j.game")
    return f"FROM jobs j WHERE j.status='delivered' AND COALESCE(j.finished_at, j.started_at) >= ?{cond} {extra}", \
        (since,) + gargs + tuple(args)


def _rates(row, per_km):
    """Add per-distance, margin and on-time figures to an aggregate row."""
    km = row.get("km") or 0
    rev = row.get("revenue") or 0
    row["rev_per"] = rev / km * per_km if km else None
    row["cost_per"] = (row.get("cost") or 0) / km * per_km if km else None
    row["profit_per"] = (row.get("profit") or 0) / km * per_km if km else None
    row["margin"] = (row.get("profit") or 0) / rev * 100 if rev else None
    row["on_time_pct"] = (row.get("on_time") or 0) / row["timed"] * 100 if row.get("timed") else None
    return row


# ------------------------------------------------------------------------------------------------ insights
@bp.route("/insights")
@login_required
def page():
    period = request.args.get("period", "90d")
    period = period if period in PERIODS else "90d"
    since = _since(period)
    unit, per_km = _per_unit()
    agg = (f"COUNT(*) loads, COALESCE(SUM(j.revenue),0) revenue, COALESCE(SUM({COST}),0) cost, "
           f"COALESCE(SUM(j.profit),0) profit, COALESCE(SUM({KM}),0) km, COALESCE(AVG(j.cargo_mass),0) mass, "
           f"COALESCE(AVG(NULLIF(j.score,0)),0) score, COALESCE(AVG(j.cargo_damage),0) damage, "
           f"{ON_TIME} on_time, {TIMED} timed")

    frm, args = _delivered(since)
    kpi = _rates(db.one(f"SELECT {agg} {frm}", args), per_km)  # nosec B608  # fixed SQL fragments; values are ? parameters

    # 12 months, oldest first, every month present even when empty
    frm12, args12 = _delivered(time.time() - 366 * DAY)
    rows = {r["m"]: r for r in db.q(
        f"SELECT strftime('%Y-%m', COALESCE(j.finished_at, j.started_at), 'unixepoch', 'localtime') m, {agg} "  # nosec B608
        f"{frm12} GROUP BY m", args12)}
    months = []
    t = time.localtime()
    y, mo = t.tm_year, t.tm_mon
    for i in range(11, -1, -1):
        yy, mm = y, mo - i
        while mm <= 0:
            mm += 12
            yy -= 1
        key = f"{yy:04d}-{mm:02d}"
        r = rows.get(key) or {"loads": 0, "revenue": 0, "cost": 0, "profit": 0, "km": 0}
        months.append({"m": key, "label": time.strftime("%b %y", time.strptime(key, "%Y-%m")), "loads": r["loads"],
                       "revenue": round(r["revenue"]), "cost": round(r["cost"]), "profit": round(r["profit"]),
                       "dist": round((r["km"] or 0) / per_km)})

    lanes = [_rates(r, per_km) for r in db.q(
        f"SELECT j.source_city src, j.destination_city dst, {agg} {frm} AND j.source_city!='' AND j.destination_city!='' "  # nosec B608
        f"GROUP BY j.source_city, j.destination_city HAVING COUNT(*) >= 1 ORDER BY SUM(j.profit) DESC LIMIT 12", args)]
    cargo = [_rates(r, per_km) for r in db.q(
        f"SELECT j.cargo name, {agg} {frm} AND j.cargo!='' GROUP BY j.cargo ORDER BY SUM(j.revenue) DESC LIMIT 10", args)]  # nosec B608
    trucks = [_rates(r, per_km) for r in db.q(
        f"SELECT t.id, t.brand, t.model, t.plate, {agg}, "  # nosec B608
        f"(SELECT COALESCE(SUM(m.cost),0) FROM maintenance m WHERE m.truck_id=t.id AND m.created_at >= ?) upkeep "
        f"FROM jobs j JOIN trucks t ON t.id=j.truck_id WHERE j.status='delivered' "
        f"AND COALESCE(j.finished_at, j.started_at) >= ?{game_sql('j.game')[0]} GROUP BY t.id ORDER BY SUM(j.profit) DESC LIMIT 10",
        (since, since) + game_sql("j.game")[1])]
    for tr in trucks:
        tr["net"] = (tr["profit"] or 0) - (tr["upkeep"] or 0)
    drivers = [_rates(r, per_km) for r in db.q(
        f"SELECT u.id, u.display_name, u.color, {agg} FROM jobs j JOIN users u ON u.id=j.user_id "  # nosec B608
        f"WHERE j.status='delivered' AND COALESCE(j.finished_at, j.started_at) >= ?{game_sql('j.game')[0]} "
        f"GROUP BY u.id ORDER BY SUM(j.profit) DESC LIMIT 15", (since,) + game_sql("j.game")[1])]
    best_profit = max((d["profit"] or 0 for d in drivers), default=0)
    from . import analysis, fleetplus
    hired = _hired(per_km)
    return render_template("insights.html", period=period, periods=PERIODS, kpi=kpi, months=months, lanes=lanes,
                           cargo=cargo, trucks=trucks, drivers=drivers, unit=unit, best_profit=best_profit,
                           dmg=analysis.damage_and_fines(since), econ=analysis.fuel_economy(since),
                           costs=analysis.truck_costs(), fuelw=analysis.fuel_by_weight(since),
                           empty=analysis.empty_miles(since), pay=analysis.pay_trends(), per_km=per_km,
                           pnl=fleetplus.fleet_pnl(since), hired=hired, keep=fleetplus.replacement())


def _hired(per_km):
    """The company's hired (AI) drivers from its linked save: {"drivers", "slot", "game"}, {"error"}, or None when
    no company profile is linked (for this game)."""
    from . import savemoney
    from .auth import game_scope
    link = next((l for l in savemoney.links() if l["account"] == "company"), None)
    if not link or (game_scope() and link["game"] != game_scope()):
        return None
    d = savemoney.save_details(link)
    if d.get("error"):
        return {"error": d["error"], "game": link["game"]}
    rows = []
    for x in d.get("drivers", []):
        profit = x["revenue"] - x["costs"]
        rows.append(x | {"profit": profit, "per": profit / x["km"] * per_km if x["km"] else None})
    rows.sort(key=lambda r: -r["profit"])
    tot = {k: sum(r[k] for r in rows) for k in ("jobs", "revenue", "wage", "fuel", "maintenance", "profit", "km")}
    garages, advice = hiring(rows, d.get("garages", []), per_km)
    return {"drivers": rows, "total": tot, "slot": d.get("slot"), "game": link["game"], "garages": garages, "advice": advice}


def hiring(drivers, garages, per_km):
    """Each garage with its hired drivers' results, best first, and one line on where to hire next."""
    by_id = {x["id"]: x for x in drivers}
    out = []
    for gr in garages:
        mine = [by_id[i] for i in gr.get("driver_ids", []) if i in by_id]
        profit, km = sum(x["profit"] for x in mine), sum(x["km"] for x in mine)
        out.append(gr | {"n": len(mine), "profit": profit, "per_driver": profit / len(mine) if mine else None,
                         "per": profit / km * per_km if km else None, "idle": max(0, gr["trucks"] - gr["drivers"]),
                         "free": max(0, gr["slots"] - gr["drivers"])})
    out.sort(key=lambda r: (r["per_driver"] is None, -(r["per_driver"] or 0), r["city"]))
    ranked = [r for r in out if r["per_driver"] is not None and r["per_driver"] > 0]
    room = [r for r in ranked if r["free"]]
    if not out:
        return out, None
    if not ranked:
        spare = max(out, key=lambda r: (r["idle"], r["free"]))
        return out, (f"Hire your first drivers at {spare['city']}: it has {spare['idle']} truck(s) waiting for a driver."
                     if spare["idle"] else "Buy a truck for a garage, then hire a driver for it: their loads show here.")
    best = ranked[0]
    if best["free"] and best["idle"]:
        return out, f"Hire at {best['city']}: its drivers make the most per driver, and it has a truck waiting for one."
    if best["free"]:
        return out, (f"Buy a truck for {best['city']} and hire a driver there: its drivers make the most per driver, "
                     "and it has room for one more.")
    if room:
        return out, (f"{best['city']} makes the most per driver but is full: upgrade it to add drivers, or hire at "
                     f"{room[0]['city']}, the best garage with room.")
    return out, f"Every garage with drivers is full: upgrade {best['city']} first, its drivers make the most."


# ------------------------------------------------------------------------------------------------ route planner
@bp.route("/planner")
@login_required
def planner():
    unit, per_km = _per_unit()
    src = request.args.get("from", "").strip()[:80]
    dst = request.args.get("to", "").strip()[:80]
    cargo = request.args.get("cargo", "").strip()[:80]
    try:
        typed = float(request.args.get("distance", "") or 0)
    except ValueError:
        typed = 0
    typed_km = max(0.0, min(typed, 20000)) * per_km
    known, listed = _known_cities()
    a_, b_ = _lane_ends(known, src, dst)               # loads go by the city's name, the lists by its label
    src_label, dst_label, (src, dst) = src, dst, (a_[0], b_[0])
    agg = (f"COUNT(*) loads, AVG(j.revenue) revenue, AVG({COST}) cost, AVG(j.profit) profit, AVG({KM}) km, "
           f"SUM(j.revenue) total_rev, SUM({KM}) total_km, SUM(j.profit) total_profit, "
           f"AVG(NULLIF(j.driving_s,0)) driving_s, AVG(j.cargo_damage) damage, {ON_TIME} on_time, {TIMED} timed, "
           f"AVG(j.tolls) tolls, AVG(j.fines) fines, SUM(j.tolls) total_tolls")
    frm, args = _delivered()
    been = [r["c"] for r in db.q(f"SELECT DISTINCT c FROM (SELECT j.source_city c {frm} UNION SELECT j.destination_city {frm}) "  # nosec B608
                                   f"WHERE c!='' ORDER BY c", args + args)]
    names = {name.lower() for k in known.values() for name, _label in k.values()}
    cities = sorted(set(listed) | {c for c in been if c.lower() not in names}, key=str.lower)
    cargos = [r["cargo"] for r in db.q(f"SELECT DISTINCT j.cargo {frm} AND j.cargo!='' ORDER BY j.cargo", args)]  # nosec B608

    def lane(a, b, c=""):
        extra, ex = "AND j.source_city=? COLLATE NOCASE AND j.destination_city=? COLLATE NOCASE", [a, b]
        if c:
            extra += " AND j.cargo=? COLLATE NOCASE"
            ex.append(c)
        f, ar = _delivered(0, extra, ex)
        r = db.one(f"SELECT {agg} {f}", ar)  # nosec B608
        return _per_load(r, per_km) if r and r["loads"] else None

    company = _per_load(db.one(f"SELECT {agg} {frm}", args), per_km)  # nosec B608
    result = None
    if src and dst:
        exact = lane(src, dst, cargo) if cargo else None
        same = lane(src, dst)
        back = lane(dst, src)
        km = (same or exact or {}).get("km") or (back or {}).get("km") or typed_km
        how = "this lane" if same else ("the return lane" if back else "the distance you entered")
        if not km:                                    # a new lane: the game's own road distance, else the map's
            from . import nextload, savegame
            from .auth import game_scope
            games = [game_scope()] if game_scope() else ["ats", "ets2"]
            km, how = _lane_km(a_, b_)
            if not km:
                km = next((d for d in (nextload.road_km(g, src, dst) for g in games) if d), 0)
                how = "the game's road distance in your save"
            if not km:
                km = next((d for d in (savegame._game_km(g, src, dst, nextload._names(g)[3]) for g in games) if d), 0)
                how = "the map (straight line, plus a typical detour)"
        est = None
        if km and company and company.get("rev_per_km") is not None:
            est = {"km": km, "revenue": company["rev_per_km"] * km, "cost": company["cost_per_km"] * km,
                   "profit": company["profit_per_km"] * km,
                   "hours": km / company["kmh"] if company.get("kmh") else None,
                   # tolls: what this lane has cost in tolls, else the company's tolls per km
                   "tolls": (same["tolls"] if same and same.get("tolls") is not None else (company.get("toll_per_km") or 0) * km),
                   "source": how}
        jobs = db.q(f"SELECT j.id, j.cargo, j.revenue, j.profit, {KM} km, j.finished_at, u.display_name "  # nosec B608
                    f"FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered' "
                    f"AND j.source_city=? COLLATE NOCASE AND j.destination_city=? COLLATE NOCASE{game_sql('j.game')[0]} "
                    f"ORDER BY j.finished_at DESC LIMIT 15", (src, dst) + game_sql("j.game")[1])
        f2, a2 = _delivered(0, "AND j.source_city=? COLLATE NOCASE AND j.destination_city!=''", [src])
        onward = [_per_load(r, per_km) for r in db.q(
            f"SELECT j.destination_city dst, {agg} {f2} GROUP BY j.destination_city "  # nosec B608
            f"ORDER BY SUM(j.profit) / MAX(SUM({KM}), 1) DESC LIMIT 8", a2)]
        result = {"exact": exact, "same": same, "back": back, "est": est, "jobs": jobs, "onward": onward}
    f3, a3 = _delivered(0, "AND j.source_city!='' AND j.destination_city!=''")
    best = [_per_load(r, per_km) for r in db.q(
        f"SELECT j.source_city src, j.destination_city dst, {agg} {f3} GROUP BY j.source_city, j.destination_city "  # nosec B608
        f"HAVING SUM({KM}) > 0 ORDER BY SUM(j.profit) / SUM({KM}) DESC LIMIT 15", a3)]
    return render_template("planner.html", src=src_label, dst=dst_label, src_name=src, dst_name=dst, mod_cities=sum(" (map mod)" in label for label in listed), cargo=cargo, distance=request.args.get("distance", ""),
                           cities=cities, cargos=cargos, result=result, best=best, company=company, unit=unit,
                           per_km=per_km)


def _known_cities():
    """({game: {city id: (name, label)}}, the labels for the planner's lists): the game's own cities and the ones the
    map-mod scan found, in the games this company drives. Those that aren't on the scanned save's map aren't listed."""
    from . import cargomarket, distance
    from .auth import game_scope
    out, listed = {}, []
    for g in [game_scope()] if game_scope() else cargomarket.games():
        out[g] = distance.cities(g)
        here = {r["city_id"] for r in db.q("SELECT city_id FROM map_cities WHERE game=?", (g,))}
        listed += [label for cid, (_name, label) in out[g].items() if not here or cid in here]
    return out, listed


def _lane_ends(known, *typed):
    """(city name, {game: city id}) for each end of a lane, from what was picked or typed. A game counts only when it
    has both. A city nobody knows stays as it was typed."""
    from . import distance
    ends = []
    for text in typed:
        got = {}
        for g in known if text else ():
            try:
                got[g] = distance.find(g, text, known[g])
            except distance.Unknown:
                pass
        ends.append(got)
    both = [g for g in known if all(g in e for e in ends)]
    return [(next((known[g][e[g]][0] for g in both or e if e[g] in known[g]), text), {g: e[g] for g in both}) for text, e in zip(typed, ends)]


def _lane_km(a, b):
    """(km, where that's from) between two ends of _lane_ends(), as on the Distance page."""
    from . import cargoroutes
    for g in a[1]:
        try:
            if any(x[1][g] not in cargoroutes._table(g).known and not x[1][g].startswith("name:") for x in (a, b)):
                cargoroutes._tables.pop(g, None)         # scanned since those were worked out
            km, how = cargoroutes._table(g).km(a[1][g], b[1][g])
        except Exception:  # noqa: BLE001  # no distance then
            log.exception("planner: no distance")
            continue
        if km:
            return km, {"game": "the game's road distance in your save", "past": "an earlier load on this route"}.get(how, "the map (straight line, plus a typical detour)")
    return 0, ""


def _per_load(r, per_km):
    """Averages per load plus per-distance rates (per km internally; templates convert with per_km)."""
    if not r or not r.get("loads"):
        return None
    tk = r.get("total_km") or 0
    r["rev_per_km"] = (r["total_rev"] or 0) / tk if tk else None
    r["profit_per_km"] = (r["total_profit"] or 0) / tk if tk else None
    r["cost_per_km"] = (r["rev_per_km"] - r["profit_per_km"]) if tk else None
    r["rev_per"] = r["rev_per_km"] * per_km if tk else None
    r["profit_per"] = r["profit_per_km"] * per_km if tk else None
    r["kmh"] = (r["km"] / (r["driving_s"] / 3600)) if r.get("driving_s") and r.get("km") else None
    r["on_time_pct"] = (r["on_time"] or 0) / r["timed"] * 100 if r.get("timed") else None
    r["toll_per_km"] = (r.get("total_tolls") or 0) / tk if tk else None
    return r


# ------------------------------------------------------------------------------------------------ backups
BACKUP_KEEP = 14
MANUAL_GAP = 60                                     # seconds between manual backups (stops disk-filling)
_NAME = re.compile(r"^fleet-[A-Za-z0-9-]+-\d{8}-\d{6}\.db$")


def backup_dir():
    return os.path.join(os.path.dirname(db.DB_PATH), "backups")


def list_backups():
    d = backup_dir()
    if not os.path.isdir(d):
        return []
    out = []
    for f in os.listdir(d):
        p = os.path.join(d, f)
        if _NAME.match(f) and os.path.isfile(p):
            out.append({"name": f, "size": os.path.getsize(p), "t": os.path.getmtime(p), "auto": "-auto-" in f})
    return sorted(out, key=lambda b: b["t"], reverse=True)


def make_backup(tag):
    from .ops import backup_database
    path = backup_database(tag)
    log.info("database backup made: %s (%s bytes)", os.path.basename(path), f"{os.path.getsize(path):,}")
    return path


def prune_auto():
    """Keep the newest BACKUP_KEEP automatic backups (manual ones are never removed automatically)."""
    autos = [b for b in list_backups() if b["auto"]]
    for b in autos[BACKUP_KEEP:]:
        try:
            os.remove(os.path.join(backup_dir(), b["name"]))
            log.info("old automatic backup removed: %s", b["name"])
        except OSError as e:
            log.warning("couldn't remove old backup %s: %s", b["name"], e)


def auto_backup_due():
    if db.setting("auto_backup", "1") != "1":
        return False
    last = next((b for b in list_backups() if b["auto"]), None)
    return not last or time.time() - last["t"] >= DAY


def start_auto_backup(check_every=3600):
    """A daily automatic backup of the company database (checked hourly, first check a minute after start)."""
    def run():
        time.sleep(60)
        while True:
            try:
                if auto_backup_due():
                    path = make_backup("auto")
                    prune_auto()
                    from . import offsite
                    offsite.after_backup(path)          # an encrypted copy in the Owner's off-site folder, when on
            except Exception:
                log.exception("automatic backup failed")
            time.sleep(check_every)
    threading.Thread(target=run, name="auto-backup", daemon=True).start()


# ------------------------------------------------------------------------------------------------ system page
def _logs_dir():
    return os.path.join(os.path.dirname(db.DB_PATH), "logs")


def _log_files():
    d = _logs_dir()
    if not os.path.isdir(d):
        return []
    return sorted(({"name": f, "size": os.path.getsize(os.path.join(d, f)), "t": os.path.getmtime(os.path.join(d, f))}
                   for f in os.listdir(d) if f.endswith(".log") or re.search(r"\.log\.\d+$", f)),
                  key=lambda x: (not x["name"].endswith(".log"), x["name"]))


def _tail(path, lines=400):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 400_000))
        data = f.read().decode("utf-8", "replace").splitlines()
    return data[-lines:]


@bp.route("/system")
@login_required(role="admin")
def system():
    from . import online_id
    from .telemetry.service import HUB
    files = _log_files()
    sizes = {f["name"]: f["size"] for f in files}
    sel = request.args.get("log") or ("errors.log" if sizes.get("errors.log") else "debug.log")
    if sel not in sizes:
        sel = files[0]["name"] if files else ""
    q = request.args.get("q", "").strip()[:80]
    lines = _tail(os.path.join(_logs_dir(), sel)) if sel else []
    if q:
        lines = [ln for ln in lines if q.lower() in ln.lower()]
    lines = list(reversed(lines))[:400]
    health = {
        "version": VERSION, "uptime": time.time() - STARTED,
        "db_size": os.path.getsize(db.DB_PATH) if os.path.exists(db.DB_PATH) else 0,
        "db_check": db.val("PRAGMA quick_check"),
        "telemetry": HUB.local_status, "live": len(HUB.all_live()),
        "company_id": online_id.company_id(),
        "jobs": db.val("SELECT COUNT(*) FROM jobs", (), 0), "members": db.val("SELECT COUNT(*) FROM users WHERE status!='removed'", (), 0),
    }
    from . import offsite
    backups = list_backups()
    return render_template("system.html", files=files, sel=sel, q=q, lines=lines, health=health, backups=backups,
                           auto=db.setting("auto_backup", "1") == "1", keep=BACKUP_KEEP,
                           last_auto=next((b for b in backups if b["auto"]), None), off=offsite.status())


@bp.route("/system/backup", methods=["POST"])
@login_required(role="admin")
def backup_now():
    last = next((b for b in list_backups() if "-manual-" in b["name"]), None)
    if last and time.time() - last["t"] < MANUAL_GAP:
        flash("A backup was made less than a minute ago. Wait a moment before making another.", "error")
        return redirect(url_for("insights.system"))
    path = make_backup("manual")
    db.audit(user()["id"], "database backup", os.path.basename(path))
    flash(f"Backup saved: {os.path.basename(path)}", "success")
    return redirect(url_for("insights.system"))


@bp.route("/system/auto-backup", methods=["POST"])
@login_required(role="admin")
def auto_toggle():
    on = request.form.get("on") == "1"
    db.set_setting("auto_backup", "1" if on else "0")
    db.audit(user()["id"], "automatic backups", "on" if on else "off")
    flash(f"Automatic daily backups {'on' if on else 'off'}.", "success")
    return redirect(url_for("insights.system"))


@bp.route("/system/backup/<name>")
@login_required(role="owner")
def backup_download(name):
    if not _NAME.match(name) or not os.path.isfile(os.path.join(backup_dir(), name)):
        abort(404)
    db.audit(user()["id"], "backup downloaded", name)
    return send_file(os.path.join(backup_dir(), name), as_attachment=True, download_name=name)


@bp.route("/system/backup/<name>/delete", methods=["POST"])
@login_required(role="owner")
def backup_delete(name):
    p = os.path.join(backup_dir(), name)
    if not _NAME.match(name) or not os.path.isfile(p):
        abort(404)
    try:
        os.remove(p)
    except OSError as e:
        log.warning("couldn't delete backup %s: %s", name, e)
        flash(f"Couldn't delete {name}: it's in use (a download may still be running). Try again in a moment.", "error")
        return redirect(url_for("insights.system"))
    db.audit(user()["id"], "backup deleted", name)
    flash(f"Backup deleted: {name}", "success")
    return redirect(url_for("insights.system"))


def _off(ok, msg):
    flash(msg, "off-success" if ok else "off-error")
    return redirect(url_for("insights.system") + "#offsite")


@bp.route("/system/offsite", methods=["POST"])
@login_required(role="owner")
def offsite_save():
    """Turn off-site backups on or off, set the folder and how many to keep, and (re)set the passphrase."""
    from . import offsite
    uid = user()["id"]
    do = request.form.get("do", "save")
    if do == "send":
        ok, msg = offsite.send()
        db.audit(uid, "off-site backup", "sent now" if ok else "failed")
        return _off(ok, msg)
    if do == "off":
        db.set_setting("offsite_backup", "0")
        db.audit(uid, "off-site backup", "off")
        return _off(True, "Off-site backups are off. The copies already in the folder stay there.")
    path = (request.form.get("folder") or "").strip().strip('"')[:300]
    try:
        n = max(1, min(100, int(request.form.get("keep") or offsite.KEEP_DEFAULT)))
    except ValueError:
        n = offsite.KEEP_DEFAULT
    p1, p2 = request.form.get("passphrase") or "", request.form.get("passphrase2") or ""
    if p1 or p2 or not offsite.has_key():
        if len(p1) < offsite.MIN_PASS:
            return _off(False, f"The passphrase needs at least {offsite.MIN_PASS} characters.")
        if p1 != p2:
            return _off(False, "The two passphrases don't match.")
    err = offsite.check_folder(path)
    if err:
        return _off(False, err)
    if p1:
        offsite.set_passphrase(p1)
    db.set_setting("offsite_dir", path)
    db.set_setting("offsite_keep", str(n))
    db.set_setting("offsite_backup", "1")
    db.audit(uid, "off-site backup", f"on: {path}, keep {n}" + (", new passphrase" if p1 else ""))
    ok, msg = offsite.send()
    return _off(ok, ("Off-site backups are on. " + msg) if ok else f"Settings saved, but the first copy failed: {msg}")


@bp.route("/system/offsite/decrypt", methods=["POST"])
@login_required(role="owner")
def offsite_decrypt():
    """Upload a .fmpbak and the passphrase: download the database inside it."""
    from . import offsite
    request.max_content_length = 1024 * 1024 * 1024
    f = request.files.get("file")
    if not f or not f.filename:
        return _off(False, "Choose the .fmpbak file first.")
    work = tempfile.mkdtemp(prefix="fmp-decrypt-")
    src, out = os.path.join(work, "in.fmpbak"), os.path.join(work, "fleet.db")
    try:
        f.save(src)
        offsite.decrypt_file(src, out, request.form.get("passphrase") or "")
        with open(out, "rb") as fh:
            data = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
            while True:
                b = fh.read(1024 * 1024)
                if not b:
                    break
                data.write(b)
        data.seek(0)
    except offsite.BadFile as e:
        return _off(False, str(e))
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    db.audit(user()["id"], "off-site backup decrypted", os.path.basename(f.filename)[:100])
    name = re.sub(r"\.fmpbak$", "", os.path.basename(f.filename), flags=re.I) or "fleet"
    return send_file(data, as_attachment=True, download_name=re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] + ".db",
                     mimetype="application/octet-stream")


@bp.route("/system/logs.zip")
@login_required(role="admin")
def logs_zip():
    """All log files in one zip, for sending to support. Secrets are already masked inside the logs."""
    tmp = tempfile.TemporaryFile()                     # logs can be 100+ MB: build the zip on disk, not in memory
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in _log_files():
            z.write(os.path.join(_logs_dir(), f["name"]), f["name"])
        z.writestr("about.txt", f"Fleet Manager Pro {VERSION}\nlogs zipped {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    tmp.seek(0)
    db.audit(user()["id"], "logs downloaded", "")
    return send_file(tmp, mimetype="application/zip", as_attachment=True,
                     download_name=f"fleet-manager-logs-{time.strftime('%Y%m%d-%H%M')}.zip")
