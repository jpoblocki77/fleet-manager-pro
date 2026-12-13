"""Cities explored: which of the game's cities the company (or one driver) has delivered to or picked up from."""
import json
import os
import time

from . import RES, db
from .fuel_prices import _fold

SCHEMA = """
CREATE TABLE IF NOT EXISTS city_visits (
    game TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE, user_id INTEGER NOT NULL DEFAULT 0, first_at REAL NOT NULL,
    PRIMARY KEY (game, name, user_id));
"""
_cities = {}


def init():
    """Make the table, and fill in the cities already visited (once, quietly: no "first visit" flood on upgrade)."""
    c = db.conn()
    c.executescript(SCHEMA)
    if db.setting("city_visits_backfilled") == "1":
        return
    now = time.time()
    c.execute("""INSERT OR IGNORE INTO city_visits(game, name, user_id, first_at)
                 SELECT game, name, 0, updated_at FROM map_places WHERE game IN ('ats','ets2')""")
    for col in ("source_city", "destination_city"):
        c.execute(f"""INSERT OR IGNORE INTO city_visits(game, name, user_id, first_at)
                      SELECT game, {col}, user_id, MIN(COALESCE(finished_at, started_at, ?)) FROM jobs
                      WHERE status='delivered' AND game IN ('ats','ets2') AND COALESCE({col},'') != ''
                      AND user_id IS NOT NULL AND COALESCE(flags,'') NOT LIKE '%demo%'
                      GROUP BY game, {col}, user_id""", (now,))  # nosec B608  # col is one of two fixed names
    c.commit()
    db.set_setting("city_visits_backfilled", "1")


def cities(game):
    """The game's cities from the bundled map: [(folded name, name, x, z)]."""
    if game not in _cities:
        try:
            with open(os.path.join(RES, "fmpro", "static", "map", f"{game}.json"), encoding="utf-8") as f:
                _cities[game] = [(_fold(c["n"]), c["n"], c["p"][0], c["p"][1]) for c in json.load(f)["cities"]]
        except (OSError, ValueError, KeyError):
            _cities[game] = []
    return _cities[game]


def visit(game, name, uid):
    """A driver reached a city. Returns True when it's the company's first visit there (and tells them)."""
    if game not in ("ats", "ets2") or not name or not uid:
        return False
    name = name.strip()[:64]
    first = not db.val("SELECT 1 FROM city_visits WHERE game=? AND name=?", (game, name))
    db.ex("INSERT OR IGNORE INTO city_visits(game, name, user_id, first_at) VALUES (?,?,?,?)",
          (game, name, uid, time.time()))
    if not first:
        return False
    db.notify(uid, f"First visit: {name}! Nobody in the company had been there before.", "/map?game=" + game, "explore")
    try:
        from .economy import webhook
        who = db.val("SELECT display_name FROM users WHERE id=?", (uid,), "A driver")
        webhook("event", f"🗺️ First visit: {who} is the first in the company to reach **{name}** ({game.upper()}).")
    except Exception:  # nosec B110
        pass
    return True


def stats(game, uid=None):
    """{"total", "visited", "pct", "names": [visited map cities], "never": [{"n", "x", "z"}]}."""
    if uid:
        rows = db.q("SELECT name FROM city_visits WHERE game=? AND user_id=?", (game, uid))
    else:
        rows = db.q("SELECT DISTINCT name FROM city_visits WHERE game=?", (game,))
    seen = {_fold(r["name"]) for r in rows}
    allc = cities(game)
    names, never = [], []
    for f, n, x, z in allc:
        if f in seen:
            names.append(n)
        else:
            never.append({"n": n, "x": x, "z": z})
    never.sort(key=lambda c: c["n"])
    total = len(allc)
    return {"total": total, "visited": len(names), "pct": round(100 * len(names) / total) if total else 0,
            "names": names, "never": never}
