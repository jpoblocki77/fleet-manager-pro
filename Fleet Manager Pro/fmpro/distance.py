"""How far it is between two cities, with up to four stops on the way: the Distance page, and the distances on Dispatch.

Best source first:
  game  the game's own road distance, from the job offers in the newest save
  past  what the game said for a load the company has already taken on that route
  map   an estimate: the straight line between the two map positions x a typical detour. In ATS it's kept within what the
        known distances allow: no longer than a way round that is known to exist, and not too short to fit at least two of them: one odd
        job offer can't make a route twice as long.
        (ETS2's ferries aren't counted as distance, so there the known distances don't add up that way.)

The map only has some of the cities. The rest are located from their road distances to the ones it has (place).

Cities are told apart by the game's own id, because names repeat: there is a Springfield in Illinois and in Missouri.
A city the game's list doesn't have (an older map mod) goes by its name."""
import difflib
import heapq
import logging
import math
from urllib.parse import quote

from flask import Blueprint, jsonify, render_template, request

from . import db, savegame, units
from .auth import game_scope, login_required

log = logging.getLogger("fmpro.distance")
bp = Blueprint("distance", __name__)
MAX_CITIES = 6              # from, up to four stops, to
CLOSE = 1.3                 # without map positions, the known distances must agree this well to give an estimate
MISFIT = 0.2                # a located city's distances must fit its spot this well (half of them within 20%)
_placed = {}                # game -> (what it was worked out from, positions, km per map unit)


class Unknown(ValueError):
    """A city that can't be told; the text is for the user."""


# ------------------------------------------------------------------------------------------------ cities
def cities(game):
    """{city id: (name, label)}: the game's own list, plus the ones a map-mod scan found."""
    from .pages import cargo_options
    return {c[0]: (c[1], c[2]) for c in cargo_options()[game]["cities"]}


def _fold(s):
    from .fuel_prices import _fold as fold
    return " ".join(fold(s or "").replace(",", " , ").split())


def _by_name(known):
    out = {}
    for cid, (name, _label) in known.items():
        out.setdefault(_fold(name), []).append(cid)
    return out


def find(game, text, known=None):
    """The city key for what was picked or typed: "id|Name" (Dispatch's lists), "Denver, Colorado" or "Denver".
    Raises Unknown when no city, or more than one, fits."""
    known = known if known is not None else cities(game)
    text = (text or "").strip()[:80]
    if "|" in text:
        cid, text = (x.strip() for x in text.split("|", 1))
        if cid in known:
            return cid
    want = _fold(text)
    if not want:
        raise Unknown("Pick a city.")
    for cid, (_name, label) in known.items():
        if _fold(label) == want:
            return cid
    names = _by_name(known)
    ids = names.get(want, [])
    if len(ids) == 1:
        return ids[0]
    if ids:
        raise Unknown(f"There is more than one {known[ids[0]][0]}: pick " + " or ".join(sorted(known[i][1] for i in ids)) + ".")
    if db.val("SELECT 1 FROM map_places WHERE game=? AND LOWER(name)=?", (game, text.lower())) or \
            db.val("SELECT 1 FROM jobs WHERE game=? AND (LOWER(source_city)=? OR LOWER(destination_city)=?)",
                   (game, text.lower(), text.lower())):
        return "name:" + text.lower()                  # a map mod's city the company has been to
    near = [k for k in names if k.startswith(want + " ")] or difflib.get_close_matches(want, list(names), 1, 0.75)
    raise Unknown(f"{game.upper()} has no city called {text}."
                  + (f" Did you mean {known[names[near[0]][0]][1]}?" if near else ""))


def label_of(key, known):
    return known[key][1] if key in known else key.removeprefix("name:").title()


def _key(name, names):
    """The city key for a name from a load, or None when two cities share it."""
    ids = names.get(_fold(name), [])
    return ids[0] if len(ids) == 1 else None if ids else "name:" + (name or "").strip().lower()


# ------------------------------------------------------------------------------------------------ what is known
def _pair(a, b):
    return (a, b) if a < b else (b, a)


def _past(game, names):
    """{(key, key): km} the game gave for loads the company has taken."""
    seen = {}
    for r in db.q("SELECT source_city s, destination_city d, planned_km k FROM jobs WHERE game=? AND planned_km>0 "
                  "AND source_city!='' AND destination_city!='' AND source='telemetry' AND COALESCE(flags,'') NOT LIKE '%demo%'", (game,)):
        a, b = _key(r["s"], names), _key(r["d"], names)
        if a and b and a != b:
            seen.setdefault(_pair(a, b), []).append(r["k"])
    return {k: sorted(v)[len(v) // 2] for k, v in seen.items()}


def _positions(game, known, names, exact, stamp):
    """({city key: (x, z)}, road km per map unit). The bundled map and the places drivers have been, then the cities
    located from their road distances to those (place)."""
    from . import fuel_prices, nextload
    learned = db.q("SELECT name, x, z FROM map_places WHERE game=?", (game,))
    stamp = (stamp, len(known), len(exact), len(learned))
    hit = _placed.get(game)
    if hit and hit[0] == stamp:
        return hit[1], hit[2]
    xy, at = {}, fuel_prices.finder(game)
    spots = list(nextload._lists()[1].get(game, {}).items()) + [((r["name"] or "").lower(), (r["x"], r["z"])) for r in learned]
    for name, p in spots:
        ids = names.get(_fold(name), [])
        if len(ids) > 1:                               # two states share the name: the one this spot is in
            state = at(p[0], p[1])
            ids = [i for i in ids if state and known[i][1].endswith(", " + state)]
        elif not ids:
            ids = ["name:" + name]
        for i in ids[:1]:
            xy.setdefault(i, tuple(p))
    ratios = sorted(km / d for (a, b), km in exact.items() if a in xy and b in xy
                    for d in [math.dist(xy[a], xy[b])] if d > 1)
    per = ratios[len(ratios) // 2] if len(ratios) >= 10 else savegame.MAP_SCALE[game] / 1000 * savegame.ROAD_FACTOR
    xy = place(xy, exact, per, hit[1] if hit else {})
    _placed[game] = (stamp, xy, per)
    return xy, per


def place(fixed, exact, per, before=None):
    """Locate the cities the map doesn't have, from their road distances to the others. fixed: the known positions,
    before: the ones located last time (cities don't move). Returns every position."""
    links = {}
    for (a, b), km in exact.items():
        links.setdefault(a, []).append((b, km / per))
        links.setdefault(b, []).append((a, km / per))
    before = before or {}
    done = {c: before[c] for c in links if c in before and c not in fixed}
    todo = [c for c in links if c not in fixed and c not in done]
    xy = {**fixed, **done}
    for turn in range(4 if todo else 0):              # each turn has more cities to go by, so all are located again
        new = {}
        for c in todo:
            spot = _locate([(xy[o], d) for o, d in links[c] if o in xy], 4 if turn < 2 else 3)
            if spot:
                new[c] = spot
        xy = {**fixed, **done, **new}
    return xy


def _locate(anchors, enough):
    """The spot that fits [((x, z), distance)] best, or None. Every pair of the nearest cities gives two candidates (where
    their circles cross); the one most distances agree with wins, so a ferry or a mountain road can't pull it away."""
    if len(anchors) < enough:
        return None
    anchors = sorted(anchors, key=lambda t: t[1])[:30]

    def misfit(x, z):
        return sorted(abs(math.hypot(x - q[0], z - q[1]) - d) / max(d, 1.0) for q, d in anchors)[len(anchors) // 2]
    tries = []
    for i, (p, r) in enumerate(anchors[:7]):
        for q, s in anchors[i + 1:7]:
            dx, dz = q[0] - p[0], q[1] - p[1]
            w = math.hypot(dx, dz)
            if w < 1:
                continue
            t = (r * r - s * s + w * w) / (2 * w)
            h = math.sqrt(max(0.0, r * r - t * t))
            tries += [(p[0] + (dx * t + k * dz * h) / w, p[1] + (dz * t - k * dx * h) / w) for k in (1, -1)]
    if not tries:
        return None
    best = min(tries, key=lambda c: misfit(*c))
    err, step = misfit(*best), max(anchors[0][1] / 4, 50)
    while step > 40:                                  # then nudge it until nothing nearby fits better
        c = min(((best[0] + i * step, best[1] + j * step) for i in (-1, 0, 1) for j in (-1, 0, 1)), key=lambda c: misfit(*c))
        if misfit(*c) < err - 1e-9:
            best, err = c, misfit(*c)
        else:
            step /= 2
    return best if err <= MISFIT else None


class Table:
    """Everything known about one game's distances, read once per request."""

    def __init__(self, game):
        from . import nextload
        self.game, self.known = game, cities(game)
        names = _by_name(self.known)
        self.past = _past(game, names)
        try:
            self.save, stamp = nextload.save_id_pairs(game)
        except Exception:  # noqa: BLE001  # a save we can't read just means no distances from it
            log.info("distance: no save to read", exc_info=True)
            self.save, stamp = {}, None
        exact = {**self.past, **self.save}
        self.links, self.ways = {}, {}
        for (a, b), km in exact.items():
            self.links.setdefault(a, {})[b] = km
            self.links.setdefault(b, {})[a] = km
        self.xy, self.per = _positions(game, self.known, names, exact, stamp)

    def km(self, a, b):
        """(km, "game" / "past" / "map") between two city keys, or (None, None)."""
        if a == b:
            return 0.0, "game"
        k = _pair(a, b)
        if k in self.save:
            return float(self.save[k]), "game"
        if k in self.past:
            return float(self.past[k]), "past"
        return self.estimate(a, b)

    def estimate(self, a, b):
        most, least, agreed = math.inf, 0.0, 0.0
        if self.game == "ats":
            from_a, from_b = self.around(a), self.around(b)
            most = from_a.get(b, math.inf)                            # a way that is known to exist
            floors = sorted([km - from_b.get(c, math.inf) for c, km in self.links.get(a, {}).items()]
                            + [km - from_a.get(c, math.inf) for c, km in self.links.get(b, {}).items()] + [0.0, 0.0])
            least, agreed = min(most, floors[-1]), min(most, floors[-2])      # agreed: a second distance says so too
        if a in self.xy and b in self.xy:
            km = math.dist(self.xy[a], self.xy[b]) * self.per
            return max(1.0, min(max(km, agreed), most)), "map"
        if 0 < least <= most <= least * CLOSE:
            return (least + most) / 2, "map"
        return None, None

    def around(self, start):
        """{city key: km} of the shortest way there along the known distances."""
        if start not in self.ways:
            best, heap = {start: 0.0}, [(0.0, start)]
            while heap:
                km, at = heapq.heappop(heap)
                if km > best[at]:
                    continue
                for c, d in self.links.get(at, {}).items():
                    if km + d < best.get(c, math.inf):
                        best[c] = km + d
                        heapq.heappush(heap, (km + d, c))
            self.ways[start] = best
        return self.ways[start]


# ------------------------------------------------------------------------------------------------ the answer
def route(game, keys, table=None):
    """The drive through these cities (2 or more keys): its legs, total km, drive time with the game's breaks and
    rests, fuel and the cheapest diesel on the way. km is None when a leg isn't known."""
    from . import compliance, nextload, trips
    t = table or Table(game)
    rules = compliance.RULESETS[compliance.ruleset_for(game)]
    legs = []
    for a, b in zip(keys, keys[1:]):
        km, how = t.km(a, b)
        legs.append({"from": label_of(a, t.known), "to": label_of(b, t.known), "km": km, "how": how,
                     "hours": round(km / trips.SPEED_KMH, 1) if km is not None else None})
    out = {"legs": legs, "km": None, "about": any(x["how"] == "map" for x in legs), "map": "", "diesel": None,
           "unknown": [x for x in legs if x["km"] is None], "rules": rules["label"]}
    if out["unknown"]:
        return out
    km = sum(x["km"] for x in legs)
    clock = {"drive": 0.0, "since_break": 0.0, "clock": 0.0, "breaks": 0, "rests": 0}
    trips.hos_drive(km / trips.SPEED_KMH * 60, clock, rules)
    try:
        fuel = km * (nextload.rates(game)["fuel"] or 0)
    except Exception:  # noqa: BLE001  # no fuel history: no fuel cost
        log.exception("distance: fuel cost failed")
        fuel = 0
    out.update(km=round(km, 1), drive_h=round(km / trips.SPEED_KMH, 1), hours=round(clock["clock"] / 60, 1),
               breaks=clock["breaks"], rests=clock["rests"], fuel=round(fuel, 2))
    if all(k in t.xy for k in keys):
        out["map"] = f"/map?game={game}&route=" + ";".join(f"{round(t.xy[k][0])},{round(t.xy[k][1])}" for k in keys) + \
            "&names=" + quote("|".join(label_of(k, t.known).replace("|", " ") for k in keys))
        try:
            out["diesel"] = nextload.cheapest_diesel(game, t.xy, list(keys))
        except Exception:  # noqa: BLE001  # the game's prices aren't loaded: no tip
            log.info("distance: no diesel prices", exc_info=True)
    return out


def mark(rows):
    """Set c["km"] and c["km_about"] on the open and assigned contracts that name both cities."""
    tables = {}
    for c in rows:
        c["km"], c["km_about"] = None, False
        if c["status"] not in ("open", "assigned") or not c["source_city"] or not c["destination_city"]:
            continue
        g = c["game"] if c["game"] in ("ats", "ets2") else "ats"
        try:
            t = tables.get(g) or tables.setdefault(g, Table(g))
            a = find(g, f"{c['source_city_id'] or ''}|{c['source_city']}", t.known)
            b = find(g, f"{c['destination_city_id'] or ''}|{c['destination_city']}", t.known)
            km, how = t.km(a, b)
            if km:
                c["km"], c["km_about"] = km, how == "map"
                c["km_from"], c["km_to"] = label_of(a, t.known), label_of(b, t.known)
        except Unknown:
            pass
        except Exception:  # noqa: BLE001  # Dispatch works without distances
            log.exception("distance: contract #%s", c.get("id"))


# ------------------------------------------------------------------------------------------------ pages
def _game():
    g = request.args.get("game") or game_scope() or db.setting("default_game", "ats")
    return g if g in ("ats", "ets2") else "ats"


@bp.route("/distance")
@login_required
def page():
    game, error, result = _game(), None, None
    typed = [x.strip()[:80] for x in [request.args.get("from", ""), *request.args.getlist("stop")[:MAX_CITIES - 2],
                                      request.args.get("to", "")]]
    if typed[0] or typed[-1]:
        try:
            if not typed[0] or not typed[-1]:
                raise Unknown("Pick both a From city and a To city.")
            t = Table(game)
            keys = [find(game, x, t.known) for i, x in enumerate(typed) if x]
            if any(a == b for a, b in zip(keys, keys[1:])):
                raise Unknown("Pick two different cities.")
            result = route(game, keys, t)
            typed = [label_of(k, t.known) for k in keys]
        except Unknown as e:
            error = str(e)
    labels = {g: sorted((c[1] for c in cities(g).values()), key=str.lower) for g in ("ats", "ets2")}
    stops = [x for x in typed[1:-1] if x]
    return render_template("distance.html", game=game, src=typed[0], dst=typed[-1], stops=stops, max_stops=MAX_CITIES - 2,
                           result=result, error=error, labels=labels)


@bp.route("/distance/look")
@login_required
def look():
    """The distance for the New contract form, as text."""
    game = _game()
    try:
        t = Table(game)
        a, b = find(game, request.args.get("from"), t.known), find(game, request.args.get("to"), t.known)
        if a == b:
            return jsonify(ok=False, text="Those are the same city.")
        r = route(game, [a, b], t)
    except Unknown as e:
        return jsonify(ok=False, text=str(e))
    if r["km"] is None:
        return jsonify(ok=False, text="Distance not known yet.")
    return jsonify(ok=True, about=r["about"], km=r["km"],
                   text=f"{'about ' if r['about'] else ''}{units.dist(r['km'], game)}, {r['drive_h']} h of driving")
