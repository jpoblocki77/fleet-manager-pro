"""Best next load: the freight-market jobs in your newest save, ranked by what they should earn per mile once the
empty drive to reach them is counted.

The game's own job offers come from the save (every company's job_offer list). For each one we know the pickup
company and city, the delivery company and city, the cargo, the game's route distance, the urgency and when it
expires. The game doesn't write the pay into the save, so the pay is an estimate from this company's own history:
what loads of that cargo paid per kilometre (falling back to the average of all loads), a little more for urgent jobs.

Your hired drivers count too: the save keeps a log of what each of them earned and how far they drove loaded, so
their loads are added to yours (savemoney.hired_loads).

Costs per kilometre come from the company's own figures too: fuel (litres per km x what a litre has cost), repairs
and services per km, and driver pay per km on the loaded part. The empty drive from where you are to the pickup is
estimated from the map (straight line x the road factor measured on real saves).

Where you are: the truck's live position when the game is running, else where your last load was delivered, else
the city you pick on the page.
"""
import logging
import math
import time

from flask import Blueprint, current_app, render_template, request

from . import RES, db, savegame
from .auth import login_required, user

log = logging.getLogger(__name__)
bp = Blueprint("nextload", __name__)
DAY = 86400
KM = "COALESCE(NULLIF(driven_km, 0), planned_km, 0)"
URGENCY = {0: 1.0, 1: 1.05, 2: 1.1}           # the game pays a bit more for important / urgent jobs
EMPTY_KMH = 75                                 # average speed driving empty to a pickup, for "can I get there in time"
HISTORY_DAYS = 180
_static = {}


def _lists():
    if not _static:
        _static["lists"], _static["xy"] = savegame.load_static(RES)
    return _static["lists"], _static["xy"]


def _names(game):
    """City, company and cargo names by game id, and city positions: the bundled map plus the places this company's
    drivers have been (learned by the tracker)."""
    lists, xy = _lists()
    pos = dict(xy.get(game, {}))
    for r in db.q("SELECT name, x, z FROM map_places WHERE game=?", (game,)):
        pos.setdefault((r["name"] or "").lower(), (r["x"], r["z"]))
    return ({c["id"]: c["name"] for c in lists.get("cities", {}).get(game, [])},
            {c["id"]: c["name"] for c in lists.get("companies", {}).get(game, [])},
            {c["id"]: c["name"] for c in lists.get(game, [])}, pos)


def nice(token):
    """A readable name for a game id the bundled lists don't know (newer DLC): 'p_tea' -> 'Tea'."""
    words = (token or "").replace("_", " ").split()
    if len(words) > 1 and len(words[0]) == 1:
        words = words[1:]
    return " ".join(w.capitalize() for w in words)


def rates(game, now=None, hired=None):
    """What loads paid per km, by cargo name (lower case): {name: (rate, your loads, hired drivers' loads)}, and on
    average; costs per km. Your deliveries from the last 180 days, plus your hired drivers' loads from the save
    (hired = savemoney.hired_loads(...))."""
    since = (now or time.time()) - HISTORY_DAYS * DAY
    own, tot_r, tot_k, n_own = {}, 0.0, 0.0, 0
    for r in db.q(f"""SELECT LOWER(cargo) c, SUM(COALESCE(NULLIF(revenue, 0), income, 0)) r, SUM({KM}) k, COUNT(*) n
                      FROM jobs WHERE status='delivered' AND game=? AND COALESCE(finished_at, started_at) >= ? GROUP BY LOWER(cargo)""",  # nosec B608
                  (game, since)):
        if r["k"] and r["k"] > 0 and r["r"]:
            own[r["c"] or ""] = [r["r"], r["k"], r["n"], 0]
            tot_r += r["r"]
            tot_k += r["k"]
            n_own += r["n"]
    hired = hired or {}
    if hired.get("km") and hired.get("revenue"):
        cargos = _names(game)[2]
        for cid, (hr, hk, hn) in (hired.get("cargo") or {}).items():
            row = own.setdefault((cargos.get(cid) or nice(cid)).lower(), [0.0, 0.0, 0, 0])
            row[0] += hr
            row[1] += hk
            row[3] += hn
        tot_r += hired["revenue"]
        tot_k += hired["km"]
    by_cargo = {c: (r_ / k_, n_, h_) for c, (r_, k_, n_, h_) in own.items() if k_ > 0}
    avg = tot_r / tot_k if tot_k else None
    f = db.one(f"SELECT SUM(fuel_used) l, SUM({KM}) k FROM jobs WHERE status='delivered' AND fuel_used > 0 AND game=? "  # nosec B608
               "AND COALESCE(finished_at, started_at) >= ?", (game, since))
    l_per_km = (f["l"] / f["k"]) if f and f["k"] else 0.35
    from .analysis import _fuel_price
    price = _fuel_price(since) or 0.0
    km_all = db.val(f"SELECT SUM({KM}) FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at) >= ?",  # nosec B608
                    (since,), 0) or 0
    upkeep = db.val("SELECT SUM(cost) FROM maintenance WHERE created_at >= ?", (since,), 0) or 0
    wear = upkeep / km_all if km_all else 0.0
    pay = db.val("SELECT pay_per_km FROM users WHERE id=?", (user()["id"],)) if user() else None
    pay = db.setting_f("driver_pay_per_km", 0.4) if pay is None else pay
    return {"cargo": by_cargo, "avg": avg, "fuel": l_per_km * price, "wear": wear, "pay": pay, "loads": n_own,
            "hired_loads": hired.get("loads", 0) if hired.get("km") else 0, "hired_drivers": hired.get("drivers", 0)}


def _split(target):
    """'"company.city"' -> (company id, city id)."""
    t = (target or "").strip().strip('"')
    if "." not in t:
        return None, None
    a, b = t.split(".", 1)
    return a, b


def _city_at(game, x, z):
    """The nearest bundled city to a game position."""
    _c, _co, _ca, xy = _names(game)
    best, bd = None, None
    for name, p in xy.items():
        d = math.hypot(p[0] - x, p[1] - z)
        if bd is None or d < bd:
            best, bd = name, d
    return best


def where_am_i(game, uid):
    """(city name lower case, how we know) or (None, None)."""
    from .telemetry.service import HUB
    e = HUB.get(uid)
    f = (e["frame"].get("values") or {}) if e else None
    if f and f.get("game") == game and isinstance(f.get("x"), (int, float)) and (f.get("x") or f.get("z")):
        c = _city_at(game, f["x"], f["z"])
        if c:
            return c, "live"
    r = db.one("""SELECT destination_city c FROM jobs WHERE user_id=? AND game=? AND status='delivered' AND destination_city!=''
                  ORDER BY COALESCE(finished_at, started_at) DESC LIMIT 1""", (uid, game))
    if r and r["c"]:
        return r["c"].lower(), "last delivery"
    return None, None


def offers_from_save(path):
    """[(offer dict, source company id, source city id)] from a save's game.sii."""
    return offers_from_text(savegame.read_sii(path))


def offers_from_text(text):
    s = savegame.Save(text)
    out = []
    for name, o in s.real_offers().items():
        owner = s.owner.get(name)
        if owner:
            out.append((dict(o, _game_time=s.game_time), owner[0], owner[1]))
    return out


def rank(game, offers, here=None, r=None, limit=15, skipped=None):
    """Score each offer: estimated pay, empty km to the pickup, costs, profit and profit per km. With a starting
    point, offers whose pickup isn't on the map, or that would expire before you could get there, are left out
    (counted in skipped: {"unknown": n, "too far": n})."""
    cities, companies, cargos, xy = _names(game)
    r = r or rates(game)
    skipped = {"unknown": 0, "too far": 0} if skipped is None else skipped
    out = []
    for o, src_co, src_city in offers:
        dst_co, dst_city = _split(o.get("target"))
        try:
            loaded = int(o.get("shortest_distance_km", "0"))
        except ValueError:
            loaded = 0
        if loaded <= 0 or not dst_city:
            continue
        cargo_id = (o.get("cargo") or "").replace("cargo.", "", 1)
        cargo = cargos.get(cargo_id) or nice(cargo_id)
        src_name, dst_name = cities.get(src_city) or nice(src_city), cities.get(dst_city) or nice(dst_city)
        empty = 0
        if here and here != src_name.lower():
            empty = savegame._game_km(game, here, src_name, xy)
            if empty is None:
                skipped["unknown"] += 1
                continue
        hit = r["cargo"].get(cargo.lower()) or (None, 0)
        rate, n, nh = hit[0], hit[1], (hit[2] if len(hit) > 2 else 0)
        basis = ("cargo" if n else "hired") if rate else "average"
        rate = rate or r["avg"]
        if not rate:
            continue
        try:
            urgency = int(o.get("urgency", "0"))
        except ValueError:
            urgency = 0
        pay = loaded * rate * URGENCY.get(urgency, 1.0)
        cost = loaded * (r["fuel"] + r["wear"] + r["pay"]) + empty * (r["fuel"] + r["wear"])
        profit = pay - cost
        try:
            hours = (int(o.get("expiration_time", "0")) - o["_game_time"]) / 60
        except (ValueError, KeyError):
            hours = None
        if hours is not None and hours <= empty / EMPTY_KMH:
            if empty:
                skipped["too far"] += 1
            continue
        out.append({"from_company": companies.get(src_co) or nice(src_co), "from_city": src_name,
                    "to_company": companies.get(dst_co) or nice(dst_co), "to_city": dst_name, "cargo": cargo,
                    "loaded_km": loaded, "empty_km": empty, "pay": round(pay, 2), "cost": round(cost, 2),
                    "profit": round(profit, 2), "per_km": profit / (loaded + empty), "basis": basis, "loads": n, "hired": nh,
                    "urgency": urgency, "hours": hours})
    out.sort(key=lambda x: (-round(x["per_km"], 2), -x["profit"]))
    return out[:limit]


@bp.route("/next-load")
@login_required
def page():
    from .auth import game_scope
    from .pages import _is_local
    from . import savemoney
    u = user()
    games = [game_scope()] if game_scope() else ["ats", "ets2"]
    game = request.args.get("game") if request.args.get("game") in games else games[0]
    local = _is_local()
    profiles = savegame.list_profiles(game, current_app.config.get("SAVE_DIRS")) if local else []
    linked = next((l for l in savemoney.links() if l["game"] == game and
                   (l["user_id"] == u["id"] or (l["account"] == "company" and u["role"] == "owner"))), None)
    pdir = request.args.get("profile", "")
    if pdir not in {p["dir"] for p in profiles}:
        pdir = linked["profile"] if linked and any(p["dir"] == linked["profile"] for p in profiles) else (
            profiles[0]["dir"] if profiles else "")
    cities = sorted({c["name"] for c in _lists()[0].get("cities", {}).get(game, [])})
    here, how = where_am_i(game, u["id"])
    pick = (request.args.get("from") or "").strip()
    if pick and pick.lower() in {c.lower() for c in cities}:
        here, how = pick.lower(), "chosen"
    rows, err, save, skipped, rt = [], None, None, {"unknown": 0, "too far": 0}, None
    if not local:
        err = "Best next load reads the save game, so it only works in a browser on the PC where the game is installed."
    elif not pdir:
        err = f"No {game.upper()} profiles with a save were found on this PC."
    else:
        save = savemoney.newest_save(pdir)
        if not save:
            err = "That profile has no saves yet."
        else:
            try:
                text = savegame.read_sii(save["path"])
                rt = rates(game, hired=savemoney.hired_loads(text))
                rows = rank(game, offers_from_text(text), here, rt, skipped=skipped)
                if not rt["avg"]:
                    err = ("Deliver a few loads first, or hire drivers in the game: the pay estimate comes from what "
                           "your loads and your hired drivers' loads have paid.")
                elif not rows:
                    err = "No open job offers were found in that save. Save the game near some companies and look again."
            except (savegame.SaveError, OSError, ValueError) as e:
                err = f"Couldn't read the save: {e}"
            except Exception as e:  # noqa: BLE001  # e.g. 'cryptography' missing in a source copy
                log.exception("next load: reading %s failed", save["path"])
                err = f"Couldn't read the save ({e})."
    from .reports import _units
    unit, per = _units()
    return render_template("next_load.html", rows=rows, err=err, game=game, games=games, profiles=profiles, pdir=pdir,
                           save=save, here=here, how=how, cities=cities, unit=unit, per=per, skipped=skipped, rt=rt)
