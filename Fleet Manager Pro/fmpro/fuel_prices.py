"""What diesel and AdBlue cost, and the record of every fill-up.

  * Diesel: the game's own price in the state or country the truck is in (bundled, tools/build_fuel_prices.py), or the
    company's price (Settings, Economy) where the game has none or the switch is off.
  * A fuel shortage or another world event raises the game's price in its area (prices). The company's own price stays put.
  * AdBlue: the games fill it for free, so the company sets its price.

The telemetry doesn't say which state the truck is in: it is the state of the nearest city, from the bundled map and
the cities learned from driving.
"""
import json
import logging
import math
import os
import re
import time
import unicodedata

from . import RES, db, economy, units

log = logging.getLogger("fmpro.fluids")
FAR = 14_000                        # game metres: further than this from any known city, the state isn't guessed
LABEL = {"fuel": "Diesel", "adblue": "AdBlue"}
# bundled map cities in countries the game's city list doesn't cover, or spelled another way there
MORE = {"ats": {}, "ets2": {"newcastle": "United Kingdom", "frankfurt": "Germany", "st. petersburg": "Russia", "zagreb": "Croatia",
        "split": "Croatia", "ljubljana": "Slovenia", "belgrade": "Serbia", "sarajevo": "Bosnia", "athens": "Greece",
        "thessaloniki": "Greece", "skopje": "Macedonia", "tirana": "Albania", "podgorica": "Montenegro", "pristina": "Kosovo"}}
_static = None                      # (prices, city -> state, bundled cities)

SCHEMA = """
CREATE TABLE IF NOT EXISTS fuel_fills (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, t REAL NOT NULL, game TEXT DEFAULT '', kind TEXT NOT NULL,
    litres REAL NOT NULL, price REAL NOT NULL, cost REAL NOT NULL, place TEXT DEFAULT '', from_pct REAL, to_pct REAL,
    job_id INTEGER, game_t REAL, undo TEXT, covered REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_fuel_fills ON fuel_fills(user_id, t);
"""
DAY = 86400


def init():
    new = not db.val("SELECT 1 FROM sqlite_master WHERE name='fuel_fills'")
    db.conn().executescript(SCHEMA)
    have = {r[1] for r in db.conn().execute("PRAGMA table_info(fuel_fills)")}
    for col in ("game_t REAL", "undo TEXT"):          # 2.2.27: the game time of a fill and what it booked
        if col.split()[0] not in have:
            db.conn().execute(f"ALTER TABLE fuel_fills ADD COLUMN {col}")
    if "covered" not in have:       # 2.2.36: what a fuel contract had already paid of a fill, from its credit line
        db.conn().execute("ALTER TABLE fuel_fills ADD COLUMN covered REAL DEFAULT 0")
        db.conn().execute("UPDATE fuel_fills SET covered=COALESCE((SELECT CASE WHEN l.amount>fuel_fills.cost-0.15 THEN "
                          "fuel_fills.cost ELSE l.amount END FROM ledger l WHERE l.category='fuel contract' AND l.amount>0 "
                          "AND l.amount<fuel_fills.cost+0.15 AND ABS(l.created_at-fuel_fills.t)<0.001 LIMIT 1), 0) WHERE kind='fuel' AND cost>0")
    if new:                         # the refuels booked by earlier versions, at what was charged for them
        for e in db.q("SELECT * FROM job_events WHERE kind='refuel'"):
            m = re.match(r"(\d+) L$", e["detail"] or "")
            if m and int(m.group(1)):
                db.insert("fuel_fills", user_id=e["user_id"], t=e["created_at"], kind="fuel", litres=float(m.group(1)),
                          price=round(e["amount"] / float(m.group(1)), 4), cost=e["amount"], job_id=e["job_id"])
    db.conn().commit()


def _fold(name):
    """'Kraków' and 'Krakow' are the same city."""
    return "".join(c for c in unicodedata.normalize("NFKD", name.lower().replace("ł", "l")) if not unicodedata.combining(c))


def _data():
    global _static
    if _static is None:
        try:
            with open(os.path.join(RES, "fmpro", "cargo_list.json"), encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = {}
        prices, states, cities = raw.get("fuel_prices", {}), {}, {}
        for g in ("ats", "ets2"):
            names = {}
            for c in raw.get("cities", {}).get(g, []):
                for n in (c.get("name"), c.get("native")):
                    if n:
                        names.setdefault(_fold(n), set()).add(c["country"])
            # a name in two states (Kansas City) says nothing about where the truck is
            states[g] = {**{n: next(iter(s)) if len(s) == 1 else None for n, s in names.items()}, **MORE[g]}
            try:
                with open(os.path.join(RES, "fmpro", "static", "map", f"{g}.json"), encoding="utf-8") as f:
                    cities[g] = [(_fold(c["n"]), c["p"][0], c["p"][1]) for c in json.load(f)["cities"]]
            except (OSError, ValueError, KeyError):
                cities[g] = []
        _static = (prices, states, cities)
    return _static


def state_at(game, x, z):
    """The state / country a position is in, or ''."""
    prices, states, cities = _data()
    if game not in states or not (math.isfinite(x) and math.isfinite(z)) or (not x and not z):
        return ""
    known = states[game]
    learned = {_fold(p["name"]): (p["x"], p["z"]) for p in db.q("SELECT name, x, z FROM map_places WHERE game=?", (game,))}
    spots = [(n, cx, cz) for n, cx, cz in cities[game] if n not in learned] + [(n, *p) for n, p in learned.items()]
    best = min(((math.hypot(cx - x, cz - z), known.get(n, "")) for n, cx, cz in spots if known.get(n, "") is not None), default=(FAR, ""))
    return best[1] if best[0] < FAR else ""


_finders = {}            # game -> (the places it goes by, its f)
MAX_ANSWERS = 20000


def finder(game):
    """state_at for many positions in a row (a route): the places are read once. Returns f(x, z) -> state or ''."""
    _prices, states, cities = _data()
    if game not in states:
        return lambda x, z: ""
    known = states[game]
    learned = {_fold(p["name"]): (p["x"], p["z"]) for p in db.q("SELECT name, x, z FROM map_places WHERE game=?", (game,))}
    spots = [(cx, cz, known.get(n, "")) for n, cx, cz in cities[game] if n not in learned] + \
        [(p[0], p[1], known.get(n, "")) for n, p in learned.items()]
    spots = [s for s in spots if s[2] is not None]
    hit = _finders.get(game)
    if hit and hit[0] == spots:                    # the same places: the cities asked about before are known
        return hit[1]
    answers = {}

    def at(x, z):
        if not (math.isfinite(x) and math.isfinite(z)) or (not x and not z):
            return ""
        st = answers.get((x, z))
        if st is None:
            best = min(((math.hypot(cx - x, cz - z), st) for cx, cz, st in spots), default=(FAR, ""))
            st = best[1] if best[0] < FAR else ""
            if len(answers) >= MAX_ANSWERS:
                answers.clear()
            answers[x, z] = st
        return st
    _finders[game] = (spots, at)
    return at


def prices(game):
    """{state or country: diesel per litre} today: the game's own prices, moved by what's going on there (worldevents.py)."""
    from . import worldevents
    base, moved = _data()[0].get(game, {}), worldevents.diesel(game)
    return {k: round(p * moved[k], 4) if p and k in moved else p for k, p in base.items()} if moved else base


def diesel(game, x, z):
    """(price per litre, state or country, "game" or "company")."""
    place = state_at(game, x, z)
    p = prices(game).get(place)
    if p and db.setting("fuel_price_game", "1") == "1":
        return p, place, "game"
    return db.setting_f("fuel_price", 1.25), place, "company"


def adblue():
    return db.setting_f("adblue_price", 1.2)


def last_paid(uid, game=None):
    """What this driver last paid for a litre of diesel in this game: the fuel they are burning. Fill-ups from before
    the game was recorded count for either game."""
    p = db.val("SELECT price FROM fuel_fills WHERE user_id=? AND kind='fuel' AND (? IS NULL OR game=? OR game='') "
               "ORDER BY t DESC LIMIT 1", (uid, game, game))
    return db.setting_f("fuel_price", 1.25) if p is None else p


def card_limit():
    """What each company driver's fuel card covers a pay week (0 = no limit)."""
    return max(0.0, db.setting_f("fuel_card_limit", 0))


def card_week_start(now=None):
    from . import bank
    return bank.next_payday(now) - 7 * 86400


def card_spent(uid, now=None):
    """Fuel and AdBlue on this driver's company card this pay week. Diesel from a fuel contract isn't on it: the company
    paid for that when it signed."""
    return round(db.val("SELECT SUM(cost-COALESCE(covered, 0)) FROM fuel_fills WHERE user_id=? AND t>=?", (uid, card_week_start(now)), 0.0) or 0.0, 2)


def card(uid, now=None):
    """{limit, spent, left} for the Fuel page, or None with no limit or for an owner-operator."""
    from . import owneroperator
    lim = card_limit()
    if not lim or owneroperator.active(uid):
        return None
    spent = card_spent(uid, now)
    return {"limit": lim, "spent": spent, "left": round(max(0.0, lim - spent), 2)}


def book(uid, kind, litres, game, x, z, job_id=None, from_pct=None, to_pct=None, game_t=None):
    """Price one fill-up and charge it to the company. Every row it writes is kept with the fill, so loading a save
    from before it can take it all back (rewind)."""
    price, place, source = diesel(game, x, z)
    own = _data()[0].get(game, {}).get(place) if source == "game" and kind == "fuel" else None
    if kind == "adblue":
        price = adblue()
    now, cost, litres = time.time(), round(litres * price, 2), round(litres, 1)
    # what a world event put on top of the game's price: a line of its own that a linked save keeps (savemoney.KEPT), as the game never charged it
    extra = max(0.0, round(litres * (price - own), 2)) if own else 0.0
    before = card_spent(uid, now) if card_limit() else 0.0
    undo = {"ledger": [], "job_events": [], "upgrade_savings": [], "terminal_gains": [], "contracts": []}
    led = undo["ledger"]
    fill_id = db.insert("fuel_fills", user_id=uid, t=now, game=game, kind=kind, litres=litres, price=price, cost=cost,
                        place=place, from_pct=from_pct, to_pct=to_pct, job_id=job_id, game_t=game_t)
    amount = units.vol(litres, game, 0 if kind == "fuel" else 1)        # in the game's own units: gal for ATS, L for ETS2
    detail = f"{amount}{', ' + place if place else ''}"
    undo["job_events"].append(db.insert("job_events", job_id=job_id, user_id=uid, kind="refuel" if kind == "fuel" else "adblue",
                                        amount=cost, detail=detail, x=x, z=z, created_at=now))
    text = f"{'Refuel' if kind == 'fuel' else 'AdBlue'} {(game or 'ats').upper()}: {detail} ({economy.user_name(uid)})"
    from . import owneroperator
    if owneroperator.active(uid):          # an owner-operator buys their own fuel
        led.append(economy.post(kind, -round(cost - extra, 2), text + " - own truck", account="driver", user_id=uid, job_id=job_id))
        if extra:
            led.append(economy.post("event fuel", -extra, text + " - own truck", account="driver", user_id=uid, job_id=job_id))
    else:
        led.append(economy.post(kind, -round(cost - extra, 2), text, job_id=job_id))
        if extra:
            led.append(economy.post("event fuel", -extra, text, job_id=job_id))
        from . import fuelcontracts, upgrades
        covered = 0.0
        if kind == "fuel":                 # litres bought ahead: already paid for, so never the driver's to pay
            covered = fuelcontracts.draw(uid, litres, price, game, now, job_id=job_id, undo=undo)
            covered = cost if covered > cost - 0.15 else covered        # the litres are rounded, so cents can differ
            db.update("fuel_fills", fill_id, covered=covered)
        lim, card_cost = card_limit(), cost - covered
        over = round(min(card_cost, max(0.0, before + card_cost - lim)), 2) if lim else 0.0
        if over >= 0.01:                   # past the weekly fuel card limit: the driver pays that part
            note = f"Over the {db.setting('currency', '$')}{lim:,.0f} weekly fuel card limit ({economy.user_name(uid)})"
            led.append(economy.post("fuel card", over, note + " - paid by the driver", job_id=job_id))
            led.append(economy.post("fuel card", -over, note, account="driver", user_id=uid, job_id=job_id))
            db.notify(uid, f"Your fuel card limit is used up for this week: {db.setting('currency', '$')}{over:,.2f} of that fill-up came out of your bank account.", "/fuel")
        upgrades.on_fill(uid, kind, litres, price, cost, game, now, job_id=job_id, undo=undo)   # eco-driving, routing, aero, APU
        if kind == "fuel":
            from . import buildings
            buildings.on_fill(uid, litres, card_cost - over, game, x, z, now, job_id=job_id, undo=undo)      # the terminal's fuel island
    for k in ("ledger", "job_events", "upgrade_savings", "terminal_gains"):
        undo[k] = [i for i in undo[k] if i]
    db.update("fuel_fills", fill_id, undo=json.dumps(undo))
    log.info("driver #%s: %s %.1f L x %.4f = %.2f (%s)", uid, LABEL[kind], litres, price, cost, place or "company price")


def rewind(uid, game, game_t, fuel_pct=None, adblue_pct=None, now=None):
    """An older save was loaded: take back the fill-ups the game no longer has. A fill is gone when it was made later
    in game time than the save, and the tank is back below halfway between its levels before and after (a save made
    after the fill, or at the pump once the tank was full, keeps it). Returns the fills taken back."""
    now = now or time.time()
    gone = []
    for f in db.q("SELECT * FROM fuel_fills WHERE user_id=? AND COALESCE(game, '')=? AND game_t>? AND t>? "
                  "ORDER BY id DESC", (uid, game or "", game_t, now - DAY)):
        pct = fuel_pct if f["kind"] == "fuel" else adblue_pct
        if pct is None or f["from_pct"] is None or f["to_pct"] is None or pct >= (f["from_pct"] + f["to_pct"]) / 2:
            continue
        undo_fill(f, now)
        gone.append(f)
    if gone:
        cur = db.setting("currency", "$")
        what = ", ".join(f"{LABEL[f['kind']]} {cur}{f['cost']:,.2f}" for f in gone)
        db.notify(uid, f"An older save was loaded, so the fill-ups made after it were taken back: {what}.", "/fuel")
    return gone


def undo_fill(f, now=None):
    """Remove one fill-up and everything it booked: the charge, the fuel card lines, the upgrade savings, the job
    event and the contract litres it used."""
    now = now or time.time()
    u = json.loads(f["undo"] or "{}")
    for table in ("ledger", "job_events", "upgrade_savings", "terminal_gains"):
        for i in u.get(table, []):
            db.ex(f"DELETE FROM {table} WHERE id=?", (i,))  # nosec B608  # table names are fixed in the code
    for cid, take, s in u.get("contracts", []):
        db.ex("UPDATE fuel_contracts SET used=MAX(0, used-?), saved=saved-?, status=CASE WHEN status='used' AND "
              "used-?<litres-0.05 AND ends_at>? THEN 'open' ELSE status END WHERE id=?", (take, s, take, now, cid))
    db.ex("DELETE FROM fuel_fills WHERE id=?", (f["id"],))
    log.info("driver #%s: %s %.1f L = %.2f taken back (an older save was loaded)", f["user_id"], LABEL[f["kind"]],
             f["litres"], f["cost"])


def fills(uid, seconds, limit=50):
    return db.q("SELECT t, kind, litres, price, cost, place, from_pct, to_pct FROM fuel_fills WHERE user_id=? AND t>=? "
                "ORDER BY t DESC, id DESC LIMIT ?", (uid, time.time() - seconds, limit))


def totals(uid, seconds):
    out = {"refuels": 0, "topups": 0, "fuel_cost": 0.0, "adblue_cost": 0.0}
    for r in db.q("SELECT kind, COUNT(*) n, SUM(cost) c FROM fuel_fills WHERE user_id=? AND t>=? GROUP BY kind",
                  (uid, time.time() - seconds)):
        out["refuels" if r["kind"] == "fuel" else "topups"] = r["n"]
        out[r["kind"] + "_cost"] = round(r["c"], 2)
    return out


class AdBlueMeter:
    """Adds up the AdBlue that runs in at a pump (the game raises no event for it). A pump fills bit by bit while the
    truck stands still; a level that leaps is a save or another truck being loaded."""
    QUIET_S = 10                    # nothing more for this long: the fill is finished

    def __init__(self, user_id):
        self.user_id, self.prev, self.fill = user_id, None, None

    def reset(self):
        self.done()
        self.prev = None

    def feed(self, v, now, job_id, same_truck=True):
        cap, a = v["adblue_capacity"], v["adblue"]
        p, self.prev = self.prev, {"a": a, "t": now, "cap": cap, "gt": v["game_time_abs"], "x": v["x"], "z": v["z"]}
        if (p is None or not same_truck or cap <= 0 or cap != p["cap"] or v["game_time_abs"] < p["gt"]
                or math.hypot(v["x"] - p["x"], v["z"] - p["z"]) > 15):
            self.done()
            return
        rise, still = a - p["a"], abs(v["speed"]) < 1
        # the game pumps about 3 litres a second
        if still and rise > 0.02 and rise <= 2 + 12 * min(max(now - p["t"], 0), 2) and (p["a"] > 0.01 or rise < 5):
            f = self.fill = self.fill or {"l": 0.0, "from": p["a"] / cap * 100, "game": v["game"], "job": job_id}
            f.update(l=f["l"] + rise, to=a / cap * 100, t=now, x=v["x"], z=v["z"], gt=v["game_time_abs"])
        elif self.fill and (not still or now - self.fill["t"] > self.QUIET_S):
            self.done()

    def done(self):
        f, self.fill = self.fill, None
        if f and f["l"] >= 0.5:
            book(self.user_id, "adblue", f["l"], f["game"], f["x"], f["z"], f["job"], round(f["from"]), round(f["to"]),
                 f.get("gt"))
