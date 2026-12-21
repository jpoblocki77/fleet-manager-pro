"""Fuel contracts: buy diesel ahead at a locked price, 8% under today's average pump price, for one game.

ATS contracts are shown and bought in US gallons, ETS2 ones in litres; the table keeps litres either way.

The company pays for the litres when it signs (category "fuel contract"). Then each company fill-up in that game draws
on the contract: the "fuel" line still shows the pump price (what the game charged), and the litres covered come back
as a "fuel contract" credit at that pump price. So the company pays the locked price for them in the end, whether the
save is linked or not (both lines are Fleet Manager Pro's own money, kept on top of a linked save).

A contract runs for DAYS days; litres not used by then are lost, so buy what the fleet will burn.
"""
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, growth, units
from .auth import game_scope, game_sql, login_required, user

bp = Blueprint("fuelcontracts", __name__)
log = logging.getLogger("fmpro.finance")
DAY = 86400
DAYS = 60
DISCOUNT = 0.08
MIN_L, MAX_L = 500, 100000
MIN_GAL, MAX_GAL = 150, 26000             # ATS contracts are bought in US gallons (about the same range)
L_PER_GAL = units.L_PER_GAL

SCHEMA = """
CREATE TABLE IF NOT EXISTS fuel_contracts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, litres REAL NOT NULL, used REAL NOT NULL DEFAULT 0,
    price REAL NOT NULL, pump REAL NOT NULL, cost REAL NOT NULL, saved REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    ends_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'open', by_user INTEGER);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("growth_on", "1") != "0"


def pump_price(game):
    """Today's average diesel price in the game (the game's own prices when they are used), per litre."""
    from . import fuel_prices
    prices = fuel_prices._data()[0].get(game, {}) if db.setting("fuel_price_game", "1") == "1" else {}
    vals = [p for p in prices.values() if isinstance(p, (int, float)) and p > 0]
    return round(sum(vals) / len(vals), 4) if vals else round(db.setting_f("fuel_price", 1.25), 4)


def gal(game):
    """ATS is shown in US gallons, ETS2 in litres (the games' own units)."""
    from .auth import GAME_UNITS
    return GAME_UNITS.get(game) == "imperial"


def vol(game, litres):
    """'1,000 gal' for ATS, '1,000 L' for ETS2."""
    return f"{(litres or 0) / L_PER_GAL:,.0f} gal" if gal(game) else f"{(litres or 0):,.0f} L"


def unit_price(game, per_litre):
    """A per-litre price in the game's unit: per gallon for ATS."""
    return (per_litre or 0) * (L_PER_GAL if gal(game) else 1)


def locked_price(game):
    return round(pump_price(game) * (1 - DISCOUNT), 4)


def left(game, now=None):
    now = now or time.time()
    return round(db.val("SELECT SUM(litres-used) FROM fuel_contracts WHERE game=? AND status='open' AND ends_at>?",
                        (game, now), 0.0) or 0.0, 1)


def sign(game, litres=None, by=None, now=None, gallons=None):
    """Buy litres (or, from the ATS form, gallons) of diesel ahead."""
    now = now or time.time()
    if game not in ("ats", "ets2"):
        return False, "Pick a game."
    if gallons is not None:
        try:
            gallons = round(float(gallons), 0)
        except (TypeError, ValueError):
            return False, "Enter the gallons to buy."
        if not MIN_GAL <= gallons <= MAX_GAL:
            return False, f"A contract is for {MIN_GAL:,} to {MAX_GAL:,} gallons."
        litres = round(gallons * L_PER_GAL, 2)
    else:
        try:
            litres = round(float(litres), 0)
        except (TypeError, ValueError):
            return False, "Enter the litres to buy."
        if not MIN_L <= litres <= MAX_L:
            return False, f"A contract is for {MIN_L:,} to {MAX_L:,} litres."
    pump, price = pump_price(game), locked_price(game)
    cost = round(litres * price, 2)
    cur = growth.cur()
    if growth.company_cash() < cost:
        return False, f"The company account doesn't have {cur}{cost:,.0f} for the contract."
    db.insert("fuel_contracts", game=game, litres=litres, price=price, pump=pump, cost=cost, created_at=now,
              ends_at=now + DAYS * DAY, by_user=by)
    unit = "gallon" if gal(game) else "litre"
    each = unit_price(game, price)
    growth.post("fuel contract", -cost, f"Fuel contract {game.upper()}: {vol(game, litres)} at {cur}{each:.3f}/"
                f"{'gal' if gal(game) else 'L'}", now)
    return True, (f"Signed: {vol(game, litres)} of diesel in {game.upper()} at {cur}{each:.3f} a {unit} "
                  f"({cur}{cost:,.0f}), good for {DAYS} days.")


def draw(uid, litres, price, game, now=None, job_id=None, undo=None):
    """A company fill-up of litres at the pump price: take what the contracts cover and credit it back. Returns the
    credit."""
    now = now or time.time()
    if not on() or litres <= 0:
        return 0.0
    expire(now)
    need, credit, saved, used_from = litres, 0.0, 0.0, []
    for c in db.q("SELECT * FROM fuel_contracts WHERE game=? AND status='open' AND ends_at>? ORDER BY ends_at",
                  (game, now)):
        if need <= 0.05:
            break
        take = round(min(need, c["litres"] - c["used"]), 2)
        if take <= 0:
            continue
        need -= take
        credit += take * price
        s = take * (price - c["price"])
        saved += s
        db.ex("UPDATE fuel_contracts SET used=used+?, saved=saved+?, status=CASE WHEN used+?>=litres-0.05 THEN 'used' "
              "ELSE status END WHERE id=?", (take, round(s, 2), take, c["id"]))
        used_from.append(c["id"])
        if undo is not None:
            undo["contracts"].append([c["id"], take, round(s, 2)])
    credit = round(credit, 2)
    if credit >= 0.01:
        cov = litres - max(0.0, need)
        i = growth.post("fuel contract", credit, f"Fuel contract {game.upper()}: {vol(game, cov)} covered at the pump price",
                        now, job_id=job_id)
        from . import upgrades
        j = upgrades.record_saving("contract", saved, now, user_id=uid)
        if undo is not None:
            undo["ledger"].append(i)
            undo["upgrade_savings"].append(j)
    return credit


def expire(now=None):
    """Close contracts that ran out; their unused litres are lost."""
    now = now or time.time()
    for c in db.q("SELECT * FROM fuel_contracts WHERE status='open' AND ends_at<=?", (now,)):
        db.ex("UPDATE fuel_contracts SET status='expired' WHERE id=?", (c["id"],))
        lost = c["litres"] - c["used"]
        if lost >= 1:
            growth.notify_admins(f"A fuel contract ({c['game'].upper()}) ran out with {vol(c['game'], lost)} unused.",
                                 "/fuel-contracts", "warning")


# ------------------------------------------------------------------------------------------- page
@bp.route("/fuel-contracts")
@login_required
def page():
    now = time.time()
    expire(now)
    games = {g: {"pump": unit_price(g, pump_price(g)), "locked": unit_price(g, locked_price(g)), "left": left(g, now),
                 "gal": gal(g)} for g in ((game_scope(),) if game_scope() else ("ats", "ets2"))}  # top-bar game filter
    gw, ga = game_sql()
    rows = db.q("SELECT * FROM fuel_contracts WHERE 1=1" + gw + " ORDER BY created_at DESC LIMIT 30", ga)  # nosec B608  # game_sql() is a fixed fragment
    burn = {r["game"] or "ats": round(r["l"] or 0, 0) for r in
            db.q("SELECT game, SUM(litres) l FROM fuel_fills WHERE kind='fuel' AND t>? GROUP BY game", (now - 30 * DAY,))}
    return render_template("fuel_contracts.html", games=games, rows=rows, burn=burn, days=DAYS,
                           discount=round(DISCOUNT * 100), on=on(), now=now, min_l=MIN_L, max_l=MAX_L,
                           min_gal=MIN_GAL, max_gal=MAX_GAL, l_per_gal=L_PER_GAL, vol=vol, unit_price=unit_price)


@bp.route("/fuel-contracts/sign", methods=["POST"])
@login_required(role="admin")
def sign_view():
    f = request.form
    ok, msg = sign(f.get("game"), f.get("litres"), by=user()["id"],
                   gallons=f.get("gallons") if "gallons" in f else None)
    if ok:
        db.audit(user()["id"], "fuel contract", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("fuelcontracts.page"))
