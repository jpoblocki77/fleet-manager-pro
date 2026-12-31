"""What the cargo of a job on offer weighs, for Best Next Load and Best Short Loads.

The save has no weight, only how many units the job carries. What one unit weighs is in the game's cargo files, and a
mod can change it (some double every cargo), so the profile's active mods are read first, highest priority first, then
the game and its DLCs. A cargo whose files can't be read falls back to what one unit weighed on a past load."""
import logging
import os
import re
import threading

from . import db, mapmods

log = logging.getLogger("fmpro.nextload")
_MASS = re.compile(r"(?m)^\s*mass\s*:\s*(\d+(?:\.\d+)?)")
_kept = {}                       # game -> (stamp, {cargo id: kg per unit}): read again when a file or the mod list changes
_lock = threading.Lock()


def _masses(path, into):
    """Add one mod's or game archive's {cargo id: kg per unit}; one already there is kept."""
    for data in mapmods._files(path, ("cargo",)):
        if data[:4] in (b"ScsC", b"BSII"):          # encrypted or binary
            continue
        for cid, body in mapmods._CARGO_DEF.findall(data.decode("utf-8", "replace")):
            m = _MASS.search(body)
            if m and float(m.group(1)) > 0:
                into.setdefault(cid.lower(), float(m.group(1)))


def _paths(game, profile_dir, libs, game_dirs):
    """Every file or folder to read, the one that counts first."""
    try:
        out = [p for pkg in mapmods.active_packages(profile_dir) for p in mapmods.package_paths(game, profile_dir, pkg, libs)]
    except Exception:  # noqa: BLE001  # no readable profile: the game's own weights
        out = []
    for d in game_dirs or ():
        if os.path.isdir(d):
            out += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f == "def.scs" or (f.startswith("dlc_") and f.endswith(".scs"))]
            break
    return out


def _stamp(path):
    try:
        s = os.stat(path)
        return path, s.st_mtime, s.st_size
    except OSError:
        return path, 0, 0


def unit_weights(game, profile_dir, libs, game_dirs):
    """{cargo id: kg per unit} with this profile's mods."""
    paths = _paths(game, profile_dir, libs, game_dirs)
    stamp = tuple(_stamp(p) for p in paths)
    with _lock:
        if game in _kept and _kept[game][0] == stamp:
            return _kept[game][1]
        out = {}
        for p in paths:
            try:
                _masses(p, out)
            except Exception as e:  # noqa: BLE001  # one unreadable mod doesn't stop the others
                log.debug("cargo weights: %s not read (%s)", os.path.basename(p), e)
        _kept[game] = (stamp, out)
        return out


def _driven(game, cargo_id):
    """kg per unit on the last load of this cargo, or None."""
    return db.val("SELECT cargo_mass * 1.0 / unit_count FROM jobs WHERE game=? AND cargo_id=? AND cargo_mass>0 AND unit_count>0 "
                  "ORDER BY id DESC LIMIT 1", (game, cargo_id))


def fill(rows, game, profile_dir, libs, game_dirs):
    """Give each row of nextload.rank() "weight" in kg, or None when it can't be told."""
    if not rows:
        return
    each = unit_weights(game, profile_dir, libs, game_dirs)
    for r in rows:
        kg = each.get(r["cargo_id"]) or _driven(game, r["cargo_id"])
        r["weight"] = kg * r["units"] if kg and r["units"] else None
