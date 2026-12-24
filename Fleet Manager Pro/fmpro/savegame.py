"""Put dispatch contracts into the game's freight market by writing a new save slot.

How it works (the same idea as Virtual Speditor and the save editors, nothing is hooked into the running game):
  1. read the driver's latest save (ATS/ETS2 encrypt saves: they are decrypted here, read-only);
  2. add one freight-market offer at the pickup company: target company/city, cargo, and the trailer, truck and
     load size copied from an offer for the same cargo that the game itself generated, so the trailer always fits;
  3. write everything as a NEW save slot named "Fleet Manager Pro - Contract #N" (plain text, which the game
     loads). The driver's own saves are never modified.
The driver loads that slot, picks the job up at the pickup company, and the delivery completes the contract.

Cargo Market (own trailer): instead of a freight-market offer, the slot gets the job already LOADED on the
driver's own trailer and running, exactly as the game stores one: a `player_job` unit and the player's
`current_job` pointing at it, the trailer's cargo mass and cargo accessory, and the economy registry's job state
(key 2) at 1 = "job running". The driver loads the slot and drives straight to the delivery. The job also needs
the real pickup and parking spots, or the game drops it: they come from the game's map files (fmpro/mapspots.py). (A job only TAKEN
from the Cargo Market - `selected_job` and state 2 - is dropped by the game when the slot loads: tested in game.)
Single-player only: TruckersMP does not use the player's saves.
"""
import json
import math
import os
import re
import secrets
import shutil
import struct
import time
import zlib

from . import mapspots

GAME_FOLDERS = {"ats": "American Truck Simulator", "ets2": "Euro Truck Simulator 2"}
MAP_SCALE = {"ats": 20.0, "ets2": 19.0}         # game world metres x scale = real metres
ROAD_FACTOR = 1.26                              # game route km / straight-line real km (measured on a real save)
SLOT_PREFIX = "fmp_contract_"          # 0.01 builds: the game's Load menu ignores these folders
TITLE_PREFIX = "Fleet Manager Pro - Contract #"
REST_TITLE = "Fleet Manager Pro - Rest"       # a simulated rest (restsave.py)


class SaveError(Exception):
    """A problem the user can act on (shown as-is)."""


# ------------------------------------------------------------------------------------------- reading saves
def _key():
    # The games' save encryption key, published by the community save tools (SII Decrypt, TS SE Tool).
    return bytes.fromhex("2a5fcb1791d22fb60245b3d8369ed0b2c27371563fbf1f3c9edf6b11825a5d0a")


def read_sii(path, binary=False, units=None):
    """Text of a .sii file: plain text as-is, encrypted ("ScsC") decrypted. A binary save ("BSII") is turned into
    the same text when binary=True (for reading only: units = the unit types wanted, or None for all); otherwise it's
    refused, because the text could be written back into a save (contracts) and must then be the game's own."""
    raw = _raw_sii(path)
    if raw[:4] == b"BSII":
        if not binary:
            raise SaveError("This save is in the game's binary format. In the game console type  g_save_format 2  "
                            "then save again (or set it in config.cfg).")
        from . import bsii
        try:
            return bsii.to_text(raw, units)
        except (bsii.BsiiError, UnicodeError, OverflowError) as e:
            raise SaveError(f"The save is in the game's binary format and couldn't be read ({e}). In the game console "
                            "type  g_save_format 2  then save again.") from e
    if raw[:8] != b"SiiNunit":
        raise SaveError("That doesn't look like a game save.")
    return raw.decode("utf-8", "replace")


def _raw_sii(path):
    """A .sii file's bytes, decrypted when it's encrypted ("ScsC")."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        hint = (" It's in OneDrive and may be online-only: in File Explorer right-click the game's profiles folder, "
                "choose \"Always keep on this device\", then try again.") if "onedrive" in path.lower() else ""
        raise SaveError(f"Couldn't read the save ({e.strerror or e}).{hint}") from e
    if raw[:4] == b"ScsC":
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        if len(raw) < 56:
            raise SaveError("The save file is damaged.")
        dec = Cipher(algorithms.AES(_key()), modes.CBC(raw[36:52])).decryptor()
        data = dec.update(raw[56:]) + dec.finalize()
        try:
            raw = zlib.decompress(data)
        except zlib.error:
            raise SaveError("The save file couldn't be decrypted (unexpected format).")
    return raw


# ------------------------------------------------------------------------------------------- finding profiles
def documents_dirs():
    home = os.path.expanduser("~")
    out = [os.path.join(home, "Documents"), os.path.join(home, "OneDrive", "Documents")]
    return [d for d in out if os.path.isdir(d)]


def _profile_name(folder):
    """Profile folders are named with the hex of the profile name ("4a2e4d..." -> "J.McCoy ...")."""
    base = os.path.basename(folder.rstrip("\\/"))
    try:
        name = bytes.fromhex(base).decode("utf-8")
        if name.isprintable():
            return name
    except ValueError:
        pass
    return base


def list_profiles(game, base_dirs=None):
    """Profiles of one game on this PC, newest save first: [{dir, name, saves:[{dir, name, time}]}]."""
    out = []
    for docs in base_dirs or documents_dirs():
        root = os.path.join(docs, GAME_FOLDERS[game])
        for kind in ("profiles", "steam_profiles"):
            pdir = os.path.join(root, kind)
            if not os.path.isdir(pdir):
                continue
            for p in sorted(os.listdir(pdir)):
                full = os.path.join(pdir, p)
                saves = []
                sdir = os.path.join(full, "save")
                if os.path.isdir(sdir):
                    for s in os.listdir(sdir):
                        g = os.path.join(sdir, s, "game.sii")
                        if os.path.isfile(g) and not s.startswith(SLOT_PREFIX) and not s.endswith(".tmp"):
                            name = _slot_name(os.path.join(sdir, s))
                            if not name.startswith(TITLE_PREFIX) and name != REST_TITLE:   # this app's own slots aren't starting points
                                saves.append({"dir": os.path.join(sdir, s), "slot": s, "name": name,
                                              "time": os.path.getmtime(g)})
                saves.sort(key=lambda x: -x["time"])
                if saves:
                    out.append({"dir": full, "name": _profile_name(full), "steam": kind == "steam_profiles",
                                "saves": saves, "latest": saves[0]["time"]})
    out.sort(key=lambda p: -p["latest"])
    return out


def _slot_name(save_dir):
    try:
        # the game quotes a name only when it needs to: `name: "My save"` but `name: Youtube`
        m = re.search(r'\bname: (?:"((?:[^"\\]|\\.)*)"|([^\s"]+))', read_sii(os.path.join(save_dir, "info.sii"), binary=True))
        if m and (m.group(1) or m.group(2)):
            return m.group(1) or m.group(2)
    except (OSError, SaveError):
        pass
    s = os.path.basename(save_dir)
    return {"autosave": "Autosave", "autosave_job": "Job autosave", "quicksave": "Quicksave"}.get(s, s)


# ------------------------------------------------------------------------------------------- the save's contents
_OFFER_RX = re.compile(r"job_offer_data : (\S+) \{\r?\n(.*?)\r?\n\}", re.S)
_COMPANY_RX = re.compile(r"company : company\.volatile\.(\w+)\.(\w+) \{\r?\n(.*?)\r?\n\}", re.S)


def _fields(body):
    return dict(line.strip().split(": ", 1) for line in body.splitlines() if ": " in line)


class Save:
    def __init__(self, text):
        self.text = text
        self.nl = "\r\n" if "\r\n" in text[:4000] else "\n"
        m = re.search(r"\bgame_time: (\d+)", text)
        if not m:
            raise SaveError("The save has no game clock - is it a real save?")
        self.game_time = int(m.group(1))
        self.offers = {n: _fields(b) for n, b in _OFFER_RX.findall(text)}
        self.companies = {}              # (company id, city id) -> [offer names]
        for cid, city, body in _COMPANY_RX.findall(text):
            self.companies[(cid, city)] = re.findall(r"job_offer\[\d+\]: (\S+)", body)
        self.owner = {o: k for k, lst in self.companies.items() for o in lst}

    def real_offers(self):
        return {n: o for n, o in self.offers.items() if o.get("target", '""') != '""' and o.get("cargo", "null") != "null"}


# ------------------------------------------------------------------------------------------- building the offer
def _game_km(game, a, b, cities_xy):
    """Estimated in-game route km between two city names, from the Fleet Map's city positions."""
    pa, pb = cities_xy.get(a.lower()), cities_xy.get(b.lower())
    if not pa or not pb:
        return None
    straight_real_km = math.hypot(pa[0] - pb[0], pa[1] - pb[1]) * MAP_SCALE[game] / 1000
    return int(round(straight_real_km * ROAD_FACTOR))


def _trailer_bodies(offers, needs):
    """{trailer definition: the one body type it has}, worked out from what the game hauls on it: every cargo lists the
    body types it can go in, and the trailer's own is on all of those lists. A trailer that's still unclear is left out."""
    out = {}
    for o in offers.values():
        need = needs.get(o["cargo"].split(".", 1)[-1])
        d = o.get("trailer_definition", "null")
        if need and d not in ("null", '""'):
            out[d] = out[d] & need["bodies"] if d in out else set(need["bodies"])
    return {d: next(iter(b)) for d, b in out.items() if len(b) == 1}


def borrow_trailer(save, offers, cargo_id, needs, src_city=""):
    """Offers for a cargo this save has no jobs for: the game's own offers of other cargo, on trailers with a body type the
    cargo's file allows, with the cargo swapped. The load never takes more room or weighs more than what the game put on
    that same trailer. Best first: a single trailer (doubles aren't allowed everywhere), one leaving the same city, the
    biggest load. {} when nothing fits."""
    need = needs.get(cargo_id)
    if not need or not (need["volume"] or need["mass"]):
        return {}
    bodies, found = _trailer_bodies(offers, needs), []
    for n, o in offers.items():
        have = needs.get(o["cargo"].split(".", 1)[-1])
        if not have or bodies.get(o.get("trailer_definition")) not in need["bodies"] or not o.get("units_count", "").isdigit():
            continue
        if any(need[k] and not have[k] for k in ("volume", "mass")):
            continue
        units = int(min(int(o["units_count"]) * have[k] / need[k] + 1e-6 for k in ("volume", "mass") if need[k]))
        if units >= 1:
            rank = (".single" not in o["trailer_definition"], save.owner.get(n, ("", ""))[1] != src_city, -units * (need["mass"] or 1))
            found.append((rank, n, dict(o, cargo="cargo." + cargo_id, units_count=str(units))))
    return {n: o for _rank, n, o in sorted(found, key=lambda x: x[:2])}


def plan_offer(save, game, contract, lists, cities_xy, market="freight", game_dirs=(), cargo_needs=None, road_km=None):
    """Work out the offer to add (market "cargo": the Cargo Market job to write instead, see plan_cargo_job).
    cargo_needs: a function giving mapmods.cargo_needs, only called when the save has no jobs for the cargo.
    road_km: a function giving the Distance page's km for the trip (or None), for when the save has no job between them.
    Returns a dict, or raises SaveError with what the dispatcher should change."""
    city_names = {c["id"]: c["name"] for c in lists.get("cities", {}).get(game, [])}
    company_ids = {}
    for c in lists.get("companies", {}).get(game, []):
        company_ids.setdefault(c["name"].lower(), set()).add(c["id"])
    cargo_ids = set()
    for c in lists.get(game, []):
        if c["name"].lower() == (contract.get("cargo") or "").lower():
            cargo_ids.add(c["id"])
    if contract.get("cargo_id"):
        cargo_ids = {contract["cargo_id"]} | cargo_ids

    def resolve(cid, name, company):
        """City id from the contract, else from its name: several cities can share one (Kansas City, KS / MO),
        so keep the ones in this save that have the chosen company."""
        if cid or not name:
            return cid
        ids = [c["id"] for c in lists.get("cities", {}).get(game, []) if c["name"].lower() == name.lower()]
        ids = [i for i in ids if any(k[1] == i for k in save.companies)]
        if company and len(ids) > 1:
            ids = [i for i in ids if any(k[1] == i and k[0] in want(company) for k in save.companies)] or ids
        if len(ids) > 1:
            places = " or ".join(f"{name}, {c['country']}" for c in lists["cities"][game] if c["id"] in ids)
            raise SaveError(f"There is more than one {name} ({places}). Edit the contract and pick the right one.")
        return ids[0] if ids else ""

    def want(name):
        return company_ids.get((name or "").lower(), set())

    src_city = resolve(contract.get("source_city_id") or "", contract.get("source_city") or "", contract.get("source_company"))
    dst_city = resolve(contract.get("destination_city_id") or "", contract.get("destination_city") or "",
                       contract.get("destination_company"))
    if not src_city:
        raise SaveError("Pick a From city from the list (the job has to be offered somewhere).")
    if not dst_city:
        raise SaveError("Pick the To city from the list.")
    if not cargo_ids:
        raise SaveError("Pick a cargo from the list (the game needs to know what to load).")

    real = save.real_offers()
    with_cargo = {n: o for n, o in real.items() if o["cargo"].split(".", 1)[-1] in cargo_ids}
    borrowed = not with_cargo
    if borrowed:                                        # the trailer from the cargo's own file instead
        needs = (cargo_needs() if cargo_needs else None) or {}
        for i in sorted(cargo_ids, key=lambda i: (i != contract.get("cargo_id"), i)):
            with_cargo = borrow_trailer(save, real, i, needs, src_city)
            if with_cargo:
                break
        else:
            kinds = sorted(set().union(*(needs[i]["bodies"] for i in cargo_ids if i in needs)))
            raise SaveError(f"This save has no {contract.get('cargo')} jobs anywhere, "
                            + (f"and no trailer of a kind it can go in ({', '.join(k.strip('_').replace('_', ' ') for k in kinds)}). " if kinds
                               else "so the trailer it needs is unknown. ")
                            + "Pick a different cargo, or drive a little and save again.")

    # pickup company: the chosen one in the From city, else a company there that already ships this cargo
    src_options = [k for k in save.companies if k[1] == src_city]
    if not src_options:
        raise SaveError(f"{city_names.get(src_city, src_city)} isn't in this save (DLC not owned or not yet visited?).")
    if want(contract.get("source_company")):
        src_options = [k for k in src_options if k[0] in want(contract["source_company"])]
        if not src_options:
            raise SaveError(f"{contract['source_company']} has no depot in {city_names.get(src_city, src_city)}.")
    ships = [] if borrowed else [k for k in src_options if any(save.owner.get(n) == k for n in with_cargo)]
    src = (ships or src_options)[0]

    # delivery company: the chosen one in the To city, else one that receives this cargo there, else any
    dst_options = [k for k in save.companies if k[1] == dst_city]
    if not dst_options:
        raise SaveError(f"{city_names.get(dst_city, dst_city)} isn't in this save (DLC not owned?).")
    if want(contract.get("destination_company")):
        dst_options = [k for k in dst_options if k[0] in want(contract["destination_company"])]
        if not dst_options:
            raise SaveError(f"{contract['destination_company']} has no depot in {city_names.get(dst_city, dst_city)}.")
    receives = set() if borrowed else {o["target"].strip('"') for o in with_cargo.values()}
    dst = next((k for k in dst_options if f"{k[0]}.{k[1]}" in receives), dst_options[0])
    if dst == src:
        raise SaveError("The pickup and delivery company are the same.")

    # trailer, truck and load size: from an offer for this cargo, preferably at the pickup company itself
    # (borrow_trailer's are sorted already: the best one first)
    tpl_name = next((n for n in with_cargo if not borrowed and save.owner.get(n) == src), next(iter(with_cargo)))
    tpl = dict(with_cargo[tpl_name])

    # distance: an existing offer between the same two cities, else an estimate
    km = next((int(o["shortest_distance_km"]) for n, o in real.items()
               if save.owner.get(n, ("", ""))[1] == src_city and o["target"].strip('"').endswith("." + dst_city)
               and o.get("shortest_distance_km", "0").isdigit() and int(o["shortest_distance_km"]) > 0), None)
    if km is None:
        km = _game_km(game, city_names.get(src_city, ""), city_names.get(dst_city, ""), cities_xy)
        km = km or round((road_km() if road_km else None) or 0)       # a city the bundled map doesn't have
    urgency = {"urgent": "2", "high": "1"}.get(contract.get("priority"), "0")
    if market == "cargo":
        plan = plan_cargo_job(save, src, dst, with_cargo, km, urgency, game, game_dirs, city_names)
        return dict(plan, source_ships_cargo=False, borrowed=True) if borrowed else plan
    # Every depot has a fixed set of job slots. A job added as an extra slot loads, but the game trims the list
    # back at its next market update and the extra job is gone. So the contract takes over one of the depot's own
    # slots: the live job with the most time left, keeping the expiry (and trailer spot) the game gave that slot.
    slots = [n for n in save.companies.get(src, []) if n in save.offers]
    if not slots:
        raise SaveError(f"{city_names.get(src[1], src[1])} has no job slots at that company in this save. "
                        "Pick another From company.")

    def left(n):
        e = save.offers[n].get("expiration_time", "")
        return int(e) - save.game_time if e.isdigit() else -1
    # a copy of this same job left by an earlier send (0.01 added an extra slot) is not a real slot: skip it
    same = f'"{dst[0]}.{dst[1]}"'
    slots = [n for n in slots if not (save.offers[n].get("target") == same and save.offers[n].get("cargo") == tpl["cargo"])] or slots
    slot = max(slots, key=left)
    if left(slot) >= 60:
        expires, place = int(save.offers[slot]["expiration_time"]), save.offers[slot].get("trailer_place", "0")
    else:                                   # only empty / expired slots: as long as the game's own longest job
        life = max((int(o["expiration_time"]) - save.game_time for o in real.values()
                    if o.get("expiration_time", "").isdigit() and int(o["expiration_time"]) > save.game_time), default=1440)
        expires, place = save.game_time + life, tpl.get("trailer_place", "0")
    offer = dict(tpl, target=f'"{dst[0]}.{dst[1]}"', expiration_time=str(expires), trailer_place=place,
                 urgency=urgency, shortest_distance_km=str(km), ferry_time="0", ferry_price="0")
    replaced = save.offers[slot]
    return {"source": src, "target": dst, "offer": offer, "km": km, "template": tpl_name, "slot": slot,
            "replaces": "" if replaced.get("cargo", "null") == "null" else replaced["cargo"].split(".", 1)[-1],
            "hours_to_take": max(1, (expires - save.game_time) // 60),
            "source_ships_cargo": bool(ships), "cargo": tpl["cargo"].split(".", 1)[-1], "borrowed": borrowed}


# ------------------------------------------------------------------------------------------- a Cargo Market job
_BOX_BODY = {"reefer": "refrigerated", "dryvan": "dryvan", "insulated": "insulated", "curtain": "curtainside"}
_JOB_STATE_KEY = "2"            # economy registry: 0 = no job, 2 = Cargo Market job taken, 1 = its cargo loaded
_NO_PLACE = "(0, &60ad78ec, 0) (1; 0, 0, 0)"   # the game's "no placement" (y = 1e20)
_DEFAULT_LOAD_KG = 17000        # a load's weight when the job history has never seen this cargo
_REEFER_INDICATOR = '"/def/vehicle/cargo/shared/accessory_cooling_unit_indicator.sii"'


def _hexf(x):
    """A float the way the game's text saves write it (&xxxxxxxx = the IEEE-754 bits)."""
    return "&" + struct.pack(">f", float(x)).hex()


def _unit(text, name):
    """(kind, body) of the unit called name, or None."""
    m = re.search(r"^(\w+) : " + re.escape(name) + r" \{\r?\n(.*?)\r?\n\}", text, re.S | re.M)
    return m.groups() if m else None


def _offer_body(trailer_definition):
    """The body type an offer's trailer has, when its name says so (the game's own box trailers), else None."""
    p = trailer_definition.split(".")
    if len(p) >= 4 and p[1] == "scs" and p[2] == "box":
        return _BOX_BODY.get(p[-1])
    if len(p) >= 3 and p[1] in _BOX_BODY.values():                 # trailer_def.refrigerated.scs_ref53f ...
        return p[1]
    return None


def own_trailer_kind(text):
    """{"body", "def"} of the player's own trailer in the save (the one hooked first, else one they own) - what the
    game's Cargo Market offers jobs for - or None when the save has no trailer of theirs."""
    pm = re.search(r"^player : (\S+) \{\r?\n(.*?)\r?\n\}", text, re.S | re.M)
    if not pm:
        return None
    player = _fields(pm.group(2))
    names = [player.get("my_trailer"), player.get("assigned_trailer")]
    names += re.findall(r"^ trailers\[\d+\]: (\S+?)\r?$", pm.group(2), re.M)
    for n in dict.fromkeys(names):
        u = n and n != "null" and _unit(text, n)
        if not u:
            continue
        f = _fields(u[1])
        if f.get("is_private") == "false":                         # a company trailer from an earlier job
            continue
        d = _unit(text, f.get("trailer_definition", ""))
        if d:
            df = _fields(d[1])
            return {"body": df.get("body_type", ""), "def": df.get("source_name", "").strip('"')}
    return None


def fits_trailer(offer_def, kind):
    """Whether a freight-market offer's trailer is the same kind as the player's own (kind: own_trailer_kind):
    the same box body (dry van, reefer ...), else the same make and type (scs.flatbed, scs.lowboy ...)."""
    mine = _offer_body(kind["def"])
    if mine or _offer_body(offer_def):
        return _offer_body(offer_def) == mine
    return bool(offer_def) and offer_def.split(".")[1:3] == kind["def"].split(".")[1:3]


def _job_registry(text):
    """(registry unit name, index of the job state in its data list, the state) - or raises SaveError."""
    eco = re.search(r"^economy : \S+ \{\r?\n(.*?)\r?\n\}", text, re.S | re.M)
    reg = eco and re.search(r"^ registry: (\S+?)\r?$", eco.group(1), re.M)
    unit = reg and _unit(text, reg.group(1))
    if not unit:
        raise SaveError("This save's layout isn't the one Fleet Manager Pro knows (game version?). "
                        "Send the contract to the freight market instead.")
    keys = [i for i, k in re.findall(r"^ keys\[(\d+)\]: (\d+)\r?$", unit[1], re.M) if k == _JOB_STATE_KEY]
    state = keys and re.search(r"^ data\[" + keys[0] + r"\]: (\d+)\r?$", unit[1], re.M)
    if not state:
        raise SaveError("This save's layout isn't the one Fleet Manager Pro knows (game version?). "
                        "Send the contract to the freight market instead.")
    return reg.group(1), keys[0], state.group(1)


def plan_cargo_job(save, src, dst, with_cargo, km, urgency, game="ats", game_dirs=(), city_names=None):
    """The Cargo Market job for the player's own trailer. Raises SaveError when the save can't take one.
    game_dirs: the game's install folders, to read where the companies load and unload from its map files."""
    t = save.text
    pm = re.search(r"^player : (\S+) \{\r?\n(.*?)\r?\n\}", t, re.S | re.M)
    if not pm:
        raise SaveError("The save has no player - is it a real save?")
    player = _fields(pm.group(2))
    if any(player.get(k, "null") != "null" for k in ("current_job", "selected_job", "current_bus_job", "current_car_job")):
        raise SaveError("This save already has a job running. Deliver or cancel it in the game, save, and send again.")
    hooked = [player.get("my_trailer"), player.get("assigned_trailer")]
    listed = re.findall(r"^ trailers\[\d+\]: (\S+?)\r?$", pm.group(2), re.M)
    found = {n: _fields(_unit(t, n)[1]) for n in dict.fromkeys(hooked + listed) if n and n != "null" and _unit(t, n)}
    if not found:
        raise SaveError("Cargo Market jobs go on your own trailer, and this save has none. "
                        "Buy a trailer, or send the contract to the freight market.")
    # the trailer you're hooked to; else one of your own (the list can also hold a company trailer from an
    # earlier job, is_private: false, still marked with its cargo), an empty one first
    trailer = next((n for n in hooked if n in found), None)
    if not trailer:
        own = [n for n in found if found[n].get("is_private") != "false"] or list(found)
        trailer = next((n for n in own if found[n].get("cargo_mass", "0") == "0"), own[0])
    tr = found[trailer]
    if tr.get("cargo_mass", "0") != "0":
        raise SaveError("Your trailer still has cargo on it in this save. Unload it, save, and send again.")
    tdef = _unit(t, tr.get("trailer_definition", ""))
    body = _fields(tdef[1]).get("body_type", "") if tdef else ""
    _, _, state = _job_registry(t)
    if state != "0":
        raise SaveError("This save already has a job running. Deliver or cancel it in the game, save, and send again.")
    # where the trailer was picked up and where it parks at the delivery: the game drops a job without them
    spots = mapspots.company_spots(game, game_dirs, [tuple(src), tuple(dst)])
    if not spots:
        raise SaveError("Cargo Market jobs need the game's map files, and the game's install folder wasn't found. "
                        "Add it in Settings, Game plugin (Other game folder), or send the contract to the freight market.")
    place = mapspots.job_placements(spots.get(tuple(src), []), spots.get(tuple(dst), []))
    if not place:
        where = (city_names or {}).get
        miss = src if not any(r[0] == "pickup" for r in spots.get(tuple(src), [])) else dst
        name, city = miss[0], where(miss[1], miss[1])
        if miss == src:
            raise SaveError(f"The game's map doesn't show where {name} in {city} loads trailers (a mod company?). "
                            "Pick another company, or send the contract to the freight market.")
        raise SaveError(f"The game's map doesn't show where {name} in {city} unloads trailers (a mod company?). "
                        "Pick another company, or send the contract to the freight market.")
    # the load size: from the game's own offers for this cargo on the same kind of trailer, the pickup's first
    known = {n: _offer_body(o.get("trailer_definition", "")) for n, o in with_cargo.items()}
    same = [n for n, b in known.items() if b == body] or list(with_cargo)
    tpl = with_cargo[next((n for n in same if save.owner.get(n) == src), same[0])]
    fits = True if any(b == body for b in known.values()) else (False if any(known.values()) else None)
    units = int(tpl.get("units_count", "1"))
    gt = save.game_time
    seed = str(gt + secrets.randbelow(1000))
    lower = gt + max(60, round(km * 1.62))                      # the game's own job: 1321 min for 817 km
    job = [("company_truck", "null"), ("company_trailer", "null"),
           ("target_placement", place["target_placement"]), ("target_placement_medium", _NO_PLACE),
           ("target_placement_hard", place.get("target_placement_hard", _NO_PLACE)),
           ("target_placement_rigid", _NO_PLACE), ("source_placement", place["source_placement"]),
           ("selected_target", "0"),
           ("time_lower_limit", str(lower)), ("time_upper_limit", str(lower + 250)),
           ("job_distance", "0"), ("fuel_consumed", "0"), ("last_reported_fuel", "0"), ("total_fines", "0"),
           ("is_trailer_loaded", "true"), ("online_job_id", "nil"), ("online_job_trailer_model", "null"),
           ("autoload_used", "false"),
           ("cargo", tpl["cargo"]), ("source_company", f"company.volatile.{src[0]}.{src[1]}"),
           ("target_company", f"company.volatile.{dst[0]}.{dst[1]}"),
           ("cargo_model_index", seed), ("is_articulated", "false"),
           ("is_cargo_market_job", "true"), ("start_time", str(gt)), ("planned_distance_km", str(km)),
           ("ferry_time", "0"), ("ferry_price", "0"), ("urgency", urgency), ("special", "null"), ("car", "null"),
           ("units_count", str(units)), ("fill_ratio", tpl.get("fill_ratio", "1"))]
    acc = [("cargo_data", tpl["cargo"]), ("model_seed", seed), ("loading_method", "auxiliary_only"),
           ("lashing_method", "none"), ("lashing_gear_type", "none"),
           ("lashing_hook_angle_constraints", "(90, 90, 90)"), ("units_to_visualize", str(units)),
           ("models_count", str(units)), ("model_dimensions", "(&3c23d70a, &3c23d70a, &3c23d70a)"),
           ("data_path", _REEFER_INDICATOR if body == "refrigerated" else '""'), ("refund", "0")]
    return {"market": "cargo", "source": src, "target": dst, "km": km, "cargo": tpl["cargo"].split(".", 1)[-1],
            "job": job, "accessory": acc, "units": units, "body": body, "fits": fits,
            "trailer": trailer, "source_ships_cargo": any(save.owner.get(n) == src for n in with_cargo)}


def add_cargo_job(save, plan, unit_kg=None):
    """Text of the save with the planned Cargo Market job loaded on the player's own trailer and running (the
    original text is not changed). unit_kg: the cargo's weight per unit (from the job history), else an estimate."""
    t, nl = save.text, save.nl

    def free(n=1):
        while f"_nameless.f17.c0de.{n:04x}" in t:
            n += 1
        return n
    n = free()
    name, acc_name = f"_nameless.f17.c0de.{n:04x}", f"_nameless.f17.c0de.{free(n + 1):04x}"
    kg = round(unit_kg * plan["units"]) if unit_kg else _DEFAULT_LOAD_KG

    def unit_text(kind, uname, fields):
        return nl.join([f"{kind} : {uname} {{"] + [f" {a}: {b}" for a, b in fields] + ["}"])

    def sub1(body, rx, new):
        out, k = re.subn(rx, lambda m: new + m.group(1), body, count=1, flags=re.M)
        if k != 1:
            raise SaveError("This save's layout isn't the one Fleet Manager Pro knows (game version?).")
        return out

    # the player: current_job -> the new job, which goes right before the player unit
    pm = re.search(r"^player : (\S+) \{\r?\n(.*?)\r?\n\}", t, re.S | re.M)
    body = sub1(pm.group(2), r"^ current_job: null(\r?)$", f" current_job: {name}")
    t = t[:pm.start()] + unit_text("player_job", name, plan["job"]) + nl + nl + t[pm.start():pm.start(2)] + body + t[pm.end(2):]

    # the trailer: loaded (its cargo mass, plus the cargo accessory the game hangs on a loaded trailer)
    tm = re.search(r"^trailer : " + re.escape(plan["trailer"]) + r" \{\r?\n(.*?)\r?\n\}", t, re.S | re.M)
    tb = sub1(tm.group(1), r"^ cargo_mass: 0(\r?)$", f" cargo_mass: {_hexf(kg)}")
    accs = re.findall(r"^ accessories\[\d+\]: (\S+?)\r?$", tb, re.M)
    if not accs:
        raise SaveError("This save's layout isn't the one Fleet Manager Pro knows (game version?).")
    tb = sub1(tb, r"^ accessories: " + str(len(accs)) + r"(\r?)$", f" accessories: {len(accs) + 1}")
    last = re.search(r"^ accessories\[" + str(len(accs) - 1) + r"\]: \S+?\r?$", tb, re.M)
    tb = tb[:last.end()] + f"{nl} accessories[{len(accs)}]: {acc_name}" + tb[last.end():]
    t = t[:tm.start(1)] + tb + t[tm.end(1):]
    am = re.search(r"^\w+ : " + re.escape(accs[-1]) + r" \{\r?\n.*?\r?\n\}", t, re.S | re.M)
    if not am:
        raise SaveError("This save's layout isn't the one Fleet Manager Pro knows (game version?).")
    t = t[:am.end()] + nl + nl + unit_text("vehicle_cargo_accessory", acc_name, plan["accessory"]) + t[am.end():]

    # the economy registry: job state -> 1 = a job running with its cargo loaded
    reg, i, _ = _job_registry(t)
    um = re.search(r"^\w+ : " + re.escape(reg) + r" \{\r?\n(.*?)\r?\n\}", t, re.S | re.M)
    rbody = sub1(um.group(1), r"^ data\[" + i + r"\]: 0(\r?)$", f" data[{i}]: 1")
    return t[:um.start(1)] + rbody + t[um.end(1):], name


def _offer_block(name, offer, nl):
    keys = ["target", "expiration_time", "urgency", "shortest_distance_km", "ferry_time", "ferry_price", "cargo",
            "company_truck", "trailer_variant", "trailer_definition", "units_count", "fill_ratio", "trailer_place"]
    keys += [k for k in offer if k not in keys]
    return nl.join([f"job_offer_data : {name} {{"] + [f" {k}: {offer[k]}" for k in keys] + ["}", "", ""])


def add_offer(save, plan, contract_id=None):
    """Text of the save with the planned job written into its slot at the pickup company (the original text is
    not changed). The slot keeps its name, so the company's job list stays exactly as the game wrote it."""
    t, nl, name = save.text, save.nl, plan["slot"]
    at = t.find(f"job_offer_data : {name} {{")
    if at < 0:
        raise SaveError("Couldn't find the pickup company's job slot in the save.")
    end = t.find(nl + "}", at)
    if end < 0:
        raise SaveError("The job slot has an unexpected layout.")
    block = _offer_block(name, plan["offer"], nl)
    block = block[:block.rindex("}") + 1]                    # without the blank lines that follow a new unit
    return t[:at] + block + t[end + len(nl) + 1:], name


# ------------------------------------------------------------------------------------------- writing the slot
def write_slot(profile_dir, source_save_dir, contract_id, new_game_text, title):
    """Create (or replace) this app's own slot; returns its folder. Never touches any other save.

    The game's Load menu only lists numbered slots (save/1, save/2 ...), so the contract gets the next free number;
    sending the same contract again reuses the slot that still carries its name."""
    sdir = os.path.join(profile_dir, "save")
    if _slot_name(source_save_dir).startswith(TITLE_PREFIX) or _slot_name(source_save_dir) == REST_TITLE:
        raise SaveError("Choose one of your own saves as the starting point, not a Fleet Manager Pro slot.")
    for old in os.listdir(sdir):                              # 0.01's hidden slots: ours, never shown by the game
        if old.startswith(SLOT_PREFIX) and os.path.isdir(os.path.join(sdir, old)):
            shutil.rmtree(os.path.join(sdir, old), ignore_errors=True)
    numbered = [int(d) for d in os.listdir(sdir) if d.isdigit() and os.path.isdir(os.path.join(sdir, d))]
    mine = [n for n in numbered if _slot_name(os.path.join(sdir, str(n))) == title]
    slot = os.path.join(sdir, str(mine[0] if mine else max(numbered, default=0) + 1))
    tmp = slot + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    for f in os.listdir(source_save_dir):                    # preview image etc.
        src = os.path.join(source_save_dir, f)
        if os.path.isfile(src) and f.lower() not in ("game.sii", "info.sii") and not f.lower().endswith((".bak.sii", ".backup")):
            shutil.copy2(src, os.path.join(tmp, f))
    if os.path.isfile(os.path.join(source_save_dir, "info.sii")):
        info = read_sii(os.path.join(source_save_dir, "info.sii"))
    else:
        info = 'SiiNunit\n{\nsave_container : _nameless.1 {\n name: ""\n file_time: 0\n}\n}\n'
    safe = title.replace("\\", "").replace('"', "'")[:60]
    info = re.sub(r'\bname: (?:"(?:[^"\\]|\\.)*"|[^\s"]+)', lambda m: f'name: "{safe}"', info, count=1)
    info = re.sub(r"\bfile_time: \d+", f"file_time: {int(time.time())}", info, count=1)
    with open(os.path.join(tmp, "info.sii"), "w", encoding="utf-8", newline="") as f:
        f.write(info)
    with open(os.path.join(tmp, "game.sii"), "w", encoding="utf-8", newline="") as f:
        f.write(new_game_text)
    if os.path.isdir(slot):
        shutil.rmtree(slot)
    os.replace(tmp, slot)
    return slot


def send_contract(game, profile_dir, source_save_dir, contract, lists, cities_xy, title, market="freight", unit_kg=None,
                  game_dirs=(), cargo_needs=None, road_km=None):
    """Everything in one go. Returns a summary dict for the dispatcher."""
    save = Save(read_sii(os.path.join(source_save_dir, "game.sii")))
    plan = plan_offer(save, game, contract, lists, cities_xy, market, game_dirs, cargo_needs, road_km)
    if market == "cargo":
        text, name = add_cargo_job(save, plan, unit_kg)
        plan["kg"] = round(unit_kg * plan["units"]) if unit_kg else None
        if _job_registry(text)[2] != "1" or not _unit(text, name):
            raise SaveError("Couldn't write the job into the save.")
    else:
        text, name = add_offer(save, plan, int(contract["id"]))
    Save(text)                                                   # re-read: the result must still parse
    slot = write_slot(profile_dir, source_save_dir, contract["id"], text, title)
    return dict(plan, slot=slot, offer_name=name, game_time=save.game_time)


def load_static(res_dir):
    """Cargo/company/city lists and city map positions bundled with the app."""
    with open(os.path.join(res_dir, "fmpro", "cargo_list.json"), encoding="utf-8") as f:
        lists = json.load(f)
    xy = {}
    for g in ("ats", "ets2"):
        try:
            with open(os.path.join(res_dir, "fmpro", "static", "map", f"{g}.json"), encoding="utf-8") as f:
                xy[g] = {c["n"].lower(): c["p"] for c in json.load(f)["cities"]}
        except (OSError, ValueError, KeyError):
            xy[g] = {}
    return lists, xy
