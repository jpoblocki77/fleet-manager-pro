"""Diesel price alerts: a driver sets a price, and is told when they drive into a state (or country) with cheaper diesel.

The game's diesel prices are fixed per state, so "cheap diesel here" means: the truck has just entered a state whose
price is at or below the driver's alert. The tracker calls check() with the live position; it looks at most once a
minute per driver, and tells a driver about the same state at most once every COOLDOWN_S.
Prices are stored per litre (shown per gallon to imperial companies). One alert per driver per game.
"""
import time

from flask import Blueprint, flash, redirect, request

from . import db, fuel_prices, units
from .auth import login_required, units_for, user

bp = Blueprint("fuelalerts", __name__)
L_PER_GAL = units.L_PER_GAL
CHECK_S = 60
COOLDOWN_S = 6 * 3600
GAMES = ("ats", "ets2")

SCHEMA = """
CREATE TABLE IF NOT EXISTS fuel_alerts (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, game TEXT NOT NULL, price REAL NOT NULL,
    created_at REAL NOT NULL, UNIQUE(user_id, game));
CREATE TABLE IF NOT EXISTS fuel_alert_sent (
    user_id INTEGER NOT NULL, game TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY(user_id, game, state));
"""
_last = {}                      # user_id -> (time of the last look, state seen then)


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def alerts(uid):
    return {r["game"]: r["price"] for r in db.q("SELECT game, price FROM fuel_alerts WHERE user_id=?", (uid,))}


def cheapest(game, n=5):
    """[(state, price per litre)] cheapest first, from the game's own prices."""
    prices = fuel_prices._data()[0].get(game, {})
    return sorted(((s, p) for s, p in prices.items() if p), key=lambda sp: sp[1])[:n]


def set_alert(uid, game, price):
    """price per litre, or None / 0 to remove. Returns (ok, message)."""
    if game not in GAMES:
        return False, "Pick a game."
    if not price:
        db.ex("DELETE FROM fuel_alerts WHERE user_id=? AND game=?", (uid, game))
        return True, "Diesel price alert removed."
    if not 0.01 <= price <= 100:
        return False, "Enter a diesel price above 0."
    db.ex("INSERT INTO fuel_alerts (user_id, game, price, created_at) VALUES (?,?,?,?) "
          "ON CONFLICT(user_id, game) DO UPDATE SET price=excluded.price, created_at=excluded.created_at",
          (uid, game, round(price, 4), time.time()))
    return True, "Diesel price alert saved: you'll get a notice when you drive into a state with diesel at or under it."


def check(uid, game, x, z, now=None):
    """Called with the truck's live position. Sends a notice and returns the state when it's an alert, else None."""
    now = now or time.time()
    if not uid or game not in GAMES:
        return None
    seen = _last.get(uid)
    if seen and now - seen[0] < CHECK_S:
        return None
    want = db.val("SELECT price FROM fuel_alerts WHERE user_id=? AND game=?", (uid, game))
    if not want:
        _last[uid] = (now, None)
        return None
    state = fuel_prices.state_at(game, x, z)
    prev = seen[1] if seen else None
    _last[uid] = (now, state)
    if not state or state == prev:
        return None                         # only on entering a state
    price = fuel_prices._data()[0].get(game, {}).get(state)
    if not price or price > want + 1e-9:
        return None
    sent = db.val("SELECT at FROM fuel_alert_sent WHERE user_id=? AND game=? AND state=?", (uid, game, state))
    if sent and now - sent < COOLDOWN_S:
        return None
    db.ex("INSERT INTO fuel_alert_sent (user_id, game, state, at) VALUES (?,?,?,?) "
          "ON CONFLICT(user_id, game, state) DO UPDATE SET at=excluded.at", (uid, game, state, now))
    gal = units_for(game) == "imperial"
    cur = db.setting("currency", "$")
    shown = f"{cur}{price * (L_PER_GAL if gal else 1):,.2f}/{'gal' if gal else 'L'}"
    db.notify(uid, f"⛽ Cheap diesel in {state}: {shown}, at or under your alert.", "/fuel#fuel-alerts")
    return state


@bp.route("/fuel/alert", methods=["POST"])
@login_required
def alert_view():
    gal = units_for(request.form.get("game", "")) == "imperial"   # ATS prices per gallon, ETS2 per litre
    raw = request.form.get("price", "").strip()
    try:
        price = float(raw) / (L_PER_GAL if gal else 1) if raw else 0
    except ValueError:
        price = -1
    ok, msg = set_alert(user()["id"], request.form.get("game", ""), price) if price >= 0 else (False, "Enter a price.")
    flash(msg, "success" if ok else "error")
    return redirect("/fuel#fuel-alerts")
