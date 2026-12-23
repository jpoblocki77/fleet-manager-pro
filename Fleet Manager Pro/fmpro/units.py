"""One place for units: miles or km, mph or km/h, lb or tonnes, gallons or litres, mpg or L/100 km.

Everything is stored metric (km, km/h, kg, litres, money per km, money per litre). These helpers turn a stored
number into what the reader should see, and a typed number back into what is stored.

Which units: pass ``game`` when the text is about one load, truck or contract ("ats" -> imperial, "ets2" ->
metric; a job row or dict with a "game" key works too). Leave it out for the viewer's own units (their game
filter, or the company's units for Both), or the company's units outside a web request (tray, background jobs).
"imperial" or "metric" can also be passed to force one.
"""

KM_PER_MI = 1.609344
L_PER_GAL = 3.785411784
KG_PER_LB = 0.45359237
LB_PER_KG = 1 / KG_PER_LB
L100_MPG = 235.214583                        # mpg = L100_MPG / (litres per 100 km), and back the same way

GAME_UNITS = {"ats": "imperial", "ets2": "metric"}


def system(game=None):
    """'imperial' or 'metric' for a game, a load (anything with a 'game' key), a forced system, or the viewer."""
    if game is not None and not isinstance(game, str):
        try:
            game = game["game"]
        except (KeyError, IndexError, TypeError):
            game = None
    if game in ("imperial", "metric"):
        return game
    if game in GAME_UNITS:
        return GAME_UNITS[game]
    try:
        from .auth import current_units
        return current_units()
    except RuntimeError:                     # outside a request
        from . import db
        return "metric" if db.setting("units", "imperial") == "metric" else "imperial"


def imp(game=None):
    return system(game) == "imperial"


def _n(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


# --- distance -------------------------------------------------------------------------------------------
def dist_unit(game=None, long=False):
    if long:
        return "mile" if imp(game) else "km"
    return "mi" if imp(game) else "km"


def per_unit(game=None):
    """(unit label, km in one unit): ('mi', 1.609344) or ('km', 1.0)."""
    return ("mi", KM_PER_MI) if imp(game) else ("km", 1.0)


def dist_val(km, game=None):
    return _n(km) / KM_PER_MI if imp(game) else _n(km)


def dist(km, game=None, d=0):
    return f"{dist_val(km, game):,.{d}f} {dist_unit(game)}"


def km_from(v, game=None):
    """A distance typed in the reader's units, as km."""
    return _n(v) * KM_PER_MI if imp(game) else _n(v)


# --- money per distance (pay, rates) --------------------------------------------------------------------
def rate_val(per_km, game=None):
    """Money per km shown per mile or per km."""
    return _n(per_km) * KM_PER_MI if imp(game) else _n(per_km)


def rate_from(v, game=None):
    """A rate typed per mile or per km, as money per km."""
    return _n(v) / KM_PER_MI if imp(game) else _n(v)


# --- speed ----------------------------------------------------------------------------------------------
def speed_unit(game=None):
    return "mph" if imp(game) else "km/h"


def speed_val(kmh, game=None):
    return _n(kmh) / KM_PER_MI if imp(game) else _n(kmh)


def speed(kmh, game=None, unit=True):
    s = f"{speed_val(kmh, game):.0f}"
    return f"{s} {speed_unit(game)}" if unit else s


# --- weight ---------------------------------------------------------------------------------------------
def mass(kg, game=None):
    return f"{_n(kg) * LB_PER_KG:,.0f} lb" if imp(game) else f"{_n(kg) / 1000:,.1f} t"


# --- fuel -----------------------------------------------------------------------------------------------
def vol_unit(game=None, long=False):
    if long:
        return "gallon" if imp(game) else "litre"
    return "gal" if imp(game) else "L"


def vol_val(litres, game=None):
    return _n(litres) / L_PER_GAL if imp(game) else _n(litres)


def vol(litres, game=None, d=0):
    return f"{vol_val(litres, game):,.{d}f} {vol_unit(game)}"


def litres_from(v, game=None):
    return _n(v) * L_PER_GAL if imp(game) else _n(v)


def price_val(per_litre, game=None):
    """A fuel price per litre shown per gallon or per litre."""
    return _n(per_litre) * L_PER_GAL if imp(game) else _n(per_litre)


def price_from(v, game=None):
    return _n(v) / L_PER_GAL if imp(game) else _n(v)


def mpg(l100):
    l100 = _n(l100)
    return L100_MPG / l100 if l100 > 0 else 0.0


def economy_unit(game=None):
    return "mpg" if imp(game) else "L/100 km"


def economy_val(l100, game=None):
    return mpg(l100) if imp(game) else _n(l100)


def economy(l100, game=None, d=1, empty="—"):
    """Fuel economy from litres per 100 km: '6.5 mpg' or '36.2 L/100 km'."""
    if _n(l100) <= 0:
        return empty
    return f"{economy_val(l100, game):.{d}f} {economy_unit(game)}"


def js():
    """The constants for the browser (static/js/app.js reads window.FMP_UNITS)."""
    return {"KM_PER_MI": KM_PER_MI, "L_PER_GAL": L_PER_GAL, "LB_PER_KG": LB_PER_KG, "L100_MPG": L100_MPG}
