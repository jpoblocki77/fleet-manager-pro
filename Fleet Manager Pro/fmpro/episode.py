"""Episode notes: a YouTube title, description, tags and a short Discord / X post written from a delivered job.

Everything comes from the job itself (cargo, weight, route, distance, truck, game) in the viewer's units. Pay and
profit are left out unless asked for, and only the job's own driver and dispatchers may ask (the page decides that).
Each member can keep a channel name and a few extra tags of their own (settings table, episode_cfg_<id>).
"""
import json
import re

from . import db

GAME_SHORT = {"ats": "ATS", "ets2": "ETS2"}
GAME_LONG = {"ats": "American Truck Simulator", "ets2": "Euro Truck Simulator 2"}
TITLE_MAX, TAGS_MAX, BLURB_MAX = 100, 500, 280        # YouTube title and tag limits, X post length
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


# ------------------------------------------------------------------------------------------------ settings
def _clean_text(v, n):
    return _CTRL.sub(" ", str(v or "")).strip()[:n]


def clean(d):
    d = d if isinstance(d, dict) else {}
    tags = [t for t in (_clean_text(x, 40) for x in _clean_text(d.get("tags"), 300).split(",")) if t]
    return {"channel": _clean_text(d.get("channel"), 60), "tags": ", ".join(dict.fromkeys(tags))}


def config(uid):
    try:
        saved = json.loads(db.setting(f"episode_cfg_{uid}", "") or "{}")
    except ValueError:
        saved = {}
    return clean(saved)


def save(uid, d):
    cfg = clean(d)
    db.set_setting(f"episode_cfg_{uid}", json.dumps(cfg))
    return cfg


# ------------------------------------------------------------------------------------------------ wording
def _mass(kg, imperial):
    kg = float(kg or 0)
    return f"{kg * 2.20462:,.0f} lb" if imperial else f"{kg / 1000:,.1f} t"


def _dist(km, imperial):
    km = float(km or 0)
    return f"{km * 0.621371:,.0f} mi" if imperial else f"{km:,.0f} km"


def _money(v, currency):
    v = float(v or 0)
    return f"{'-' if v < 0 else ''}{currency}{abs(v):,.0f}"


def _cut(text, n):
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _hashtag(text):
    """'waste paper' -> #WastePaper; words already in capitals (ATS, ETS2) stay as they are."""
    return "#" + "".join(w if w.isupper() else w.capitalize() for w in re.sub(r"[^0-9A-Za-z ]", " ", text).split())


def notes(job, cfg=None, imperial=True, currency="$", show_pay=False):
    """{title, description, tags, blurb} for one job (a dict-like row with the jobs columns and truck_brand/model)."""
    j = dict(job)
    cfg = clean(cfg or {})
    game = j.get("game") if j.get("game") in GAME_SHORT else "ats"
    short, long_ = GAME_SHORT[game], GAME_LONG[game]
    cargo = (j.get("cargo") or "Cargo").strip()
    src, dst = (j.get("source_city") or "?").strip(), (j.get("destination_city") or "?").strip()
    weight = _mass(j.get("cargo_mass"), imperial) if float(j.get("cargo_mass") or 0) > 0 else ""
    dist = _dist(j.get("driven_km") or j.get("planned_km"), imperial)
    truck = " ".join(x for x in (j.get("truck_brand"), j.get("truck_model")) if x).strip()

    load = f"{weight} of {cargo}" if weight else cargo
    title = f"Hauling {load} · {src} to {dst} | {short}"
    if len(title) > TITLE_MAX:
        title = f"Hauling {cargo} · {src} to {dst} | {short}"
    title = _cut(title, TITLE_MAX)

    frm = " ".join(x for x in (j.get("source_company"), "in" if j.get("source_company") else "", src) if x)
    to = " ".join(x for x in (j.get("destination_company"), "in" if j.get("destination_company") else "", dst) if x)
    lines = [f"Today's load: {load} from {frm} to {to} in {long_}.", "", f"Distance: {dist}"]
    if truck:
        lines.append(f"Truck: {truck}")
    if show_pay:
        lines.append(f"Pay: {_money(j.get('revenue') or j.get('income'), currency)}")
        lines.append(f"Profit: {_money(j.get('profit'), currency)}")
    if cfg["channel"]:
        lines += ["", f"Subscribe to {cfg['channel']} for more hauls."]
    lines += ["", " ".join(dict.fromkeys([_hashtag(short), _hashtag(long_), "#Trucking", _hashtag(cargo)]))]
    description = "\n".join(lines)

    want = [cargo, src, dst, long_, short, "trucking", "truck simulator", truck.split(" ")[0] if truck else "", truck]
    want += [t.strip() for t in cfg["tags"].split(",")]
    seen, tags = set(), []
    for t in want:
        t = t.replace(",", " ").strip()
        if t and t.lower() not in seen and len(", ".join(tags + [t])) <= TAGS_MAX:
            seen.add(t.lower())
            tags.append(t)

    blurb = f"New episode: {load} from {src} to {dst} ({dist}) in {short}"
    blurb += f" with the {truck}." if truck else "."
    if cfg["channel"]:
        blurb += f" On {cfg['channel']} now!"
    return {"title": title, "description": description, "tags": ", ".join(tags), "blurb": _cut(blurb, BLURB_MAX)}
