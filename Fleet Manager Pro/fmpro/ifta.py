"""The fuel tax report (Finance → Fuel tax): IFTA for American Truck Simulator, the countries' fuel duty for Euro Truck
Simulator 2.

For a quarter: the distance the fleet drove in each state (from the route points recorded on every delivered load,
scaled to the load's driven distance), the fuel bought in each state (the fuel stops booked by the telemetry), and the
fleet's average consumption. Each state taxes the fuel burned on its roads: taxable fuel = distance there × the fleet
average, and what's owed = (taxable fuel − fuel bought there) × that state's rate. A state where more was bought than
burned gives the difference back. The Owner files a closed ATS quarter: the net comes out of (or goes into) the company
account as "fuel tax". The ETS2 report shows the same numbers with each country's duty, for reference.

The rates are built in and approximate (diesel, per US gallon for the states, € per litre for the countries).
"""
import datetime as dt
import logging
import math
import time

from . import db, units

log = logging.getLogger("fmpro.finance")
GALLON = units.L_PER_GAL
# US states: $ per gallon of diesel
US_RATES = {"Arizona": .26, "Arkansas": .285, "California": .97, "Colorado": .325, "Idaho": .33, "Illinois": .74,
            "Iowa": .325, "Kansas": .26, "Louisiana": .20, "Missouri": .295, "Montana": .2975, "Nebraska": .30,
            "Nevada": .27, "New Mexico": .21, "Oklahoma": .20, "Oregon": 0.0, "South Dakota": .28, "Texas": .20,
            "Utah": .379, "Washington": .494, "Wyoming": .24}
# European countries: € per litre of diesel
EU_RATES = {"Austria": .397, "Belgium": .60, "Bulgaria": .33, "Czech Republic": .38, "Denmark": .42, "Estonia": .372,
            "Finland": .53, "France": .61, "Germany": .47, "Hungary": .40, "Italy": .617, "Latvia": .414,
            "Lithuania": .372, "Luxembourg": .375, "Netherlands": .53, "Norway": .48, "Poland": .39, "Portugal": .39,
            "Romania": .36, "Russia": .12, "Slovakia": .368, "Spain": .379, "Sweden": .38, "Switzerland": .80,
            "Turkey": .20, "United Kingdom": .63, "Croatia": .40, "Slovenia": .45, "Serbia": .50, "Bosnia": .30,
            "Greece": .41, "Macedonia": .25, "Albania": .55, "Montenegro": .44, "Kosovo": .36}
GAMES = ("ats", "ets2")
UNKNOWN = "Unknown"

SCHEMA = """
CREATE TABLE IF NOT EXISTS ifta_job_km (
    job_id INTEGER NOT NULL, state TEXT NOT NULL, km REAL NOT NULL, PRIMARY KEY (job_id, state));
CREATE TABLE IF NOT EXISTS ifta_returns (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, year INTEGER NOT NULL, quarter INTEGER NOT NULL, km REAL NOT NULL,
    litres REAL NOT NULL, net REAL NOT NULL, filed_at REAL NOT NULL, filed_by INTEGER, UNIQUE (game, year, quarter));
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def rate_per_litre(game, state):
    """The tax on a litre of diesel in that state or country (0 when unknown)."""
    if game == "ats":
        return US_RATES.get(state, 0.0) / GALLON
    return EU_RATES.get(state, 0.0)


def rate_shown(game, state):
    """(rate, unit) as the rate is usually quoted: per gallon in the US, per litre in Europe."""
    if game == "ats":
        return US_RATES.get(state), "gal"
    return EU_RATES.get(state), "L"


def quarter_span(year, q):
    a = dt.datetime(year, 3 * (q - 1) + 1, 1)
    b = dt.datetime(year + 1, 1, 1) if q == 4 else dt.datetime(year, 3 * q + 1, 1)
    return a.timestamp(), b.timestamp()


def quarter_of(t):
    d = dt.datetime.fromtimestamp(t)
    return d.year, (d.month - 1) // 3 + 1


def job_states(job, find=None):
    """{state: km} for a delivered load, worked out once from its route points and kept. The route's length is
    scaled to the load's driven distance; a load without points (or off the known map) is all Unknown."""
    got = db.q("SELECT state, km FROM ifta_job_km WHERE job_id=?", (job["id"],))
    if got:
        return {r["state"]: r["km"] for r in got}
    from . import fuel_prices
    find = find or fuel_prices.finder(job["game"] or "ats")
    pts = db.q("SELECT x, z FROM job_points WHERE job_id=? ORDER BY t", (job["id"],))
    seg, total = {}, 0.0
    for p, n in zip(pts, pts[1:]):
        if None in (p["x"], p["z"], n["x"], n["z"]):
            continue
        d = math.hypot(n["x"] - p["x"], n["z"] - p["z"])
        if d <= 0 or d > 20_000:                   # a jump (ferry, train, teleport) isn't driven
            continue
        st = find((p["x"] + n["x"]) / 2, (p["z"] + n["z"]) / 2) or UNKNOWN
        seg[st] = seg.get(st, 0.0) + d
        total += d
    km = float(job["driven_km"] or job["planned_km"] or 0)
    out = {st: round(km * d / total, 3) for st, d in seg.items()} if total > 0 else {UNKNOWN: round(km, 3)}
    out = {k: v for k, v in out.items() if v > 0} or {UNKNOWN: 0.0}
    c = db.conn()
    with c:
        c.executemany("INSERT OR REPLACE INTO ifta_job_km(job_id, state, km) VALUES (?,?,?)",
                      [(job["id"], k, v) for k, v in out.items()])
    return out


def quarter_report(game, year, q):
    """{"game", "year", "quarter", "ended", "rows": [{"state", "km", "taxable", "bought", "rate", "rate_shown", "unit",
    "net"}], "km", "used", "bought", "per_100", "net", "filed", "loads"}. net > 0 is owed, < 0 comes back."""
    from . import fuel_prices
    a, b = quarter_span(year, q)
    jobs = db.q("SELECT id, game, driven_km, planned_km, fuel_used FROM jobs WHERE status='delivered' AND "
                "COALESCE(NULLIF(game, ''), 'ats')=? AND finished_at>=? AND finished_at<?", (game, a, b))
    find = fuel_prices.finder(game) if jobs else None
    km = {}
    for j in jobs:
        for st, d in job_states(j, find).items():
            km[st] = km.get(st, 0.0) + d
    bought = {r["place"] or UNKNOWN: r["l"] for r in db.q(
        "SELECT place, SUM(litres) l FROM fuel_fills WHERE kind='fuel' AND COALESCE(NULLIF(game, ''), 'ats')=? AND "
        "t>=? AND t<? GROUP BY place", (game, a, b))}
    total_km = sum(km.values())
    used = sum(float(j["fuel_used"] or 0) for j in jobs)
    total_bought = sum(bought.values())
    litres = used if used > 0 else total_bought          # what the trucks burned; else what was bought
    per_km = litres / total_km if total_km > 0 else 0.0
    rows = []
    for st in sorted(set(km) | set(bought), key=lambda s: (s == UNKNOWN, s)):
        d, got = km.get(st, 0.0), bought.get(st, 0.0)
        taxable = d * per_km
        rate = 0.0 if st == UNKNOWN else rate_per_litre(game, st)
        shown, unit = rate_shown(game, st)
        rows.append({"state": st, "km": round(d, 1), "taxable": round(taxable, 1), "bought": round(got, 1),
                     "rate": rate, "rate_shown": shown, "unit": unit, "net": round((taxable - got) * rate, 2)})
    filed = db.one("SELECT * FROM ifta_returns WHERE game=? AND year=? AND quarter=?", (game, year, q))
    return {"game": game, "year": year, "quarter": q, "ended": time.time() >= b, "rows": rows,
            "km": round(total_km, 1), "used": round(litres, 1), "bought": round(total_bought, 1),
            "per_100": round(per_km * 100, 1), "net": filed["net"] if filed else round(sum(r["net"] for r in rows), 2),
            "filed": filed, "loads": len(jobs)}


def quarters(game):
    """(year, quarter) with delivered loads or fuel stops in that game, newest first; this quarter always."""
    got = {quarter_of(time.time())}
    for r in db.q("SELECT finished_at t FROM jobs WHERE status='delivered' AND finished_at IS NOT NULL AND "
                  "COALESCE(NULLIF(game, ''), 'ats')=? UNION SELECT t FROM fuel_fills WHERE "
                  "COALESCE(NULLIF(game, ''), 'ats')=?", (game, game)):
        if r["t"]:
            got.add(quarter_of(r["t"]))
    return sorted(got, reverse=True)


def file_quarter(game, year, q, uid):
    """File a closed ATS quarter: the net is paid from (or into) the company account. Returns (ok, message)."""
    from . import bank, economy
    cur = db.setting("currency", "$")
    if game != "ats":
        return False, "Only the IFTA return (American Truck Simulator) is filed. The European duty is shown for reference."
    with bank.lock:
        r = quarter_report(game, year, q)
        if not r["ended"]:
            return False, f"Q{q} {year} hasn't ended yet. It can be filed once the quarter is over."
        if r["filed"]:
            return False, f"Q{q} {year} was already filed."
        db.insert("ifta_returns", game=game, year=year, quarter=q, km=r["km"], litres=r["used"], net=r["net"],
                  filed_at=time.time(), filed_by=uid)
        if abs(r["net"]) >= 0.01:
            economy.post("fuel tax", -r["net"], f"IFTA Q{q} {year}: " + ("owed" if r["net"] > 0 else "refund"))
        db.audit(uid, "ifta return", f"Q{q} {year}: "
                 + units.dist(r['km'], game) + f", net {r['net']:.2f}")
    if r["net"] >= 0.01:
        return True, f"Q{q} {year} is filed: {cur}{r['net']:,.2f} fuel tax paid."
    if r["net"] <= -0.01:
        return True, f"Q{q} {year} is filed: {cur}{-r['net']:,.2f} fuel tax refunded to the company."
    return True, f"Q{q} {year} is filed. Nothing was owed."
