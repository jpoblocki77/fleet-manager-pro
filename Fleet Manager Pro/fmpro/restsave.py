"""Rest saves: a simulated break, sleeper-berth rest or restart (compliance.simulate_rest) written into the game too,
so the game's clock moves on with the logbook's.

The rest save is the driver's newest save with the game clock moved on by the rest, the current job's deadline moved
with it, and the driver rested (fatigue cleared). It goes into a numbered slot named REST_TITLE, which the driver can
load from the game's Load menu. On the PC the game runs on, Fleet Manager Pro can also load it by itself: it puts the
rest save into the profile's quicksave (the player's own quicksave is kept aside and put back afterwards) and, once
the game is the window in front and not paused, presses the game's Quick load key.

When the game loads it, telemetry sees the game clock jump to the end of the rest (HosTracker.feed calls
loaded()): the rest's logbook line then stops adding time to the logbook clock, because the game clock has moved on
by itself. Fleet Manager Pro only ever writes its own slot and the profile's quicksave folder, never another save.
"""
import ctypes
import logging
import os
import re
import shutil
import sys
import threading
import time

from . import compliance, db, savegame, savemoney

log = logging.getLogger("fmpro.restsave")

TITLE = savegame.REST_TITLE
QUICK = "quicksave"
GAME_EXES = {"ats": "amtrucks.exe", "ets2": "eurotrucks2.exe"}
BEHIND = 60        # game minutes: an older newest save would put the truck back too far to load by itself
WAIT = 300         # seconds to wait for the driver to switch back to the game
LOAD_WAIT = 25     # seconds after pressing Quick load for the game clock to jump
JUMP = 5           # game minutes: a smaller change of the game clock is just time passing
lock = threading.RLock()


class RestError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ the save's text
def _unit(text, kind, name=None):
    """The (start, end) of a unit's body, or None."""
    rx = rf"^{kind} : {re.escape(name) if name else r'[\w.]+'} \{{\r?\n(.*?)^\}}"
    m = re.search(rx, text, re.M | re.S)
    return (m.start(1), m.end(1)) if m else None


def _set_fields(text, span, changes):
    """text with integer fields of one unit changed: changes = {field: fn(old_int) -> new_int}. Fields that aren't
    plain integers there are left alone. Returns (text, {field: (old, new)})."""
    a, b = span
    body, done = text[a:b], {}
    for field, fn in changes.items():
        m = re.search(rf"^ {field}: (-?\d+)\r?$", body, re.M)
        if not m:
            continue
        old = int(m.group(1))
        new = int(fn(old))
        body = body[:m.start(1)] + str(new) + body[m.end(1):]
        done[field] = (old, new)
    return text[:a] + body + text[b:], done


def advance(text, length, kind):
    """The save's text after a rest of `length` game minutes. Returns (text, game_time before). Raises RestError."""
    span = _unit(text, "economy")
    if not span:
        raise RestError("The save has no game clock.")
    text, done = _set_fields(text, span, {"game_time": lambda t: t + length})
    if "game_time" not in done:
        raise RestError("The save's game clock has a layout Fleet Manager Pro doesn't know.")
    before = done["game_time"][0]
    span = _unit(text, "player")
    if span:
        m = re.search(r"^ current_job: ([\w.]+)\r?$", text[span[0]:span[1]], re.M)
        job = m.group(1) if m else "null"
        if kind == "break":
            rested = {"time_since_mandatory_break": lambda t: 0}
        else:                                                 # a full rest: the driver has slept
            rested = {"driving_time": lambda t: 0, "time_since_mandatory_break": lambda t: 0,
                      "on_break_time": lambda t: 0, "last_sleep_time": lambda t: min(length, 24 * 60)}
        text, _ = _set_fields(text, span, rested)
        if job != "null":                                     # the delivery window moves with the clock
            jspan = _unit(text, "player_job", job)
            if jspan:
                text, _ = _set_fields(text, jspan, {"time_lower_limit": lambda t: t + length if t > 0 else t,
                                                    "time_upper_limit": lambda t: t + length if t > 0 else t})
    savegame.Save(text)                                       # the result must still parse
    return text, before


# ------------------------------------------------------------------------------------------------ which profile
def profile_for(uid, game):
    """The profile this driver plays that game in: their own linked profile, else the company's when it's the driver
    playing on this PC. None when there's none."""
    from .telemetry.service import local_user
    ls = [x for x in savemoney.links() if x["game"] == game]
    own = next((x for x in ls if x["account"] == "driver" and x["user_id"] == uid), None)
    if own:
        return own["profile"]
    comp = next((x for x in ls if x["account"] == "company"), None)
    return comp["profile"] if comp and uid == local_user() else None


# ------------------------------------------------------------------------------------------------ writing it
def write(uid, game, log_id, length, kind, live_min=None, data_dir=None, autoload=True):
    """Write the rest save for a simulated rest (log_id: its hos_logs row). Returns {"slot", "source", "behind",
    "auto", "reason"}; raises RestError (or SaveError) with a message for the driver when no rest save can be made."""
    profile = profile_for(uid, game)
    if not profile:
        raise RestError("Link your game profile on the Save game page and the rest goes into your save too.")
    with lock:
        s = savemoney.newest_save(profile)
        if not s:
            raise RestError("No saves found in your game profile yet.")
        text = savegame.read_sii(s["path"])                    # a binary save is refused, with how to switch
        new, before = advance(text, length, kind)
        behind = (live_min - before) if live_min else None
        folder = savegame.write_slot(profile, os.path.dirname(s["path"]), 0, new, TITLE)
        savemoney._names.pop(folder, None)
        db.ex("UPDATE rest_saves SET status='replaced' WHERE user_id=? AND game=? AND status='pending'", (uid, game))
        rid = db.insert("rest_saves", user_id=uid, game=game, log_id=log_id, target=before + length, slot=folder,
                        source=s["name"], status="pending", created_at=time.time())
        compliance.logbook_changed()                           # live trackers pick the pending rest save up
    out = {"slot": os.path.basename(folder), "source": s["name"], "behind": behind, "auto": False, "reason": ""}
    from .telemetry.service import local_user
    if not autoload:
        out["reason"] = "off"
    elif sys.platform != "win32" or uid != local_user() or live_min is None:
        out["reason"] = "elsewhere"                           # the game isn't running on this PC for this driver
    elif behind is not None and (behind > BEHIND or behind < -JUMP):
        out["reason"] = "behind"                              # an old save (or another profile): don't load it
    else:
        try:
            backup = _to_quicksave(profile, folder, data_dir, rid)
        except OSError as e:
            log.warning("rest save: couldn't put it in the quicksave: %s", e)
            out["reason"] = "quicksave"
        else:
            db.update("rest_saves", rid, quick_backup=backup or "")
            threading.Thread(target=_autoload, args=(rid, uid, game, profile), daemon=True, name="rest-load").start()
            out["auto"] = True
    log.info("rest save: %s min %s for user %s (%s) from %s into %s, auto %s %s", length, kind, uid, game, s["name"],
             folder, out["auto"], out["reason"])
    return out


def _to_quicksave(profile, folder, data_dir, rid):
    """Put the rest save into the profile's quicksave, keeping the player's own quicksave aside. Returns the backup
    folder ('' when there was no quicksave)."""
    quick = os.path.join(profile, "save", QUICK)
    backup = ""
    if os.path.isfile(os.path.join(quick, "game.sii")):
        backup = os.path.join(data_dir or os.path.join(profile, "save"), "rest_backups", f"quicksave_{rid}")
        shutil.rmtree(backup, ignore_errors=True)
        shutil.copytree(quick, backup)
    tmp = quick + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(folder, tmp)
    if os.path.isdir(quick):
        shutil.rmtree(quick)
    os.replace(tmp, quick)
    return backup


def _restore_quicksave(row):
    """Put the player's own quicksave back (once the rest save is loaded, or wasn't)."""
    backup = row["quick_backup"] or ""
    if not backup or not os.path.isdir(backup):
        return
    profile = os.path.dirname(os.path.dirname(row["slot"]))
    quick = os.path.join(profile, "save", QUICK)
    try:
        tmp = quick + ".tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(backup, tmp)
        if os.path.isdir(quick):
            shutil.rmtree(quick)
        os.replace(tmp, quick)
        shutil.rmtree(backup, ignore_errors=True)
        db.update("rest_saves", row["id"], quick_backup="")
    except OSError as e:
        log.warning("rest save: couldn't put the quicksave back from %s: %s", backup, e)


# ------------------------------------------------------------------------------------------------ the game loads it
def pending(uid, game):
    return db.one("SELECT * FROM rest_saves WHERE user_id=? AND game=? AND status='pending' ORDER BY id DESC LIMIT 1",
                  (uid, game))


def matches(row, game_min, last_min):
    """Does this telemetry minute (the game's own clock) look like the rest save just being loaded?"""
    if not row or not game_min:
        return False
    if last_min is not None and abs(game_min - last_min) < JUMP:
        return False                                          # time just passing, not a load
    window = 30 if last_min is not None else 10              # a fresh start of the game: only right at the end of it
    return row["target"] - 2 <= game_min <= row["target"] + window


def loaded(row, game_min):
    """The game has loaded the rest save: the rest's logbook line stops moving the logbook clock on (the game clock
    has done it), so the logbook carries on from the end of the rest."""
    with lock:
        cur = db.one("SELECT status FROM rest_saves WHERE id=?", (row["id"],))
        if not cur or cur["status"] != "pending":
            return False
        line = db.one("SELECT * FROM hos_logs WHERE id=?", (row["log_id"],))
        if line and (line["sim_rest"] or 0) > 0:
            others = compliance.log_offset(row["user_id"], row["game"]) - line["sim_rest"]
            keep = max(0, (line["end_min"] or line["start_min"]) - (game_min + others))
            note = (line["note"] or "").replace(" (loaded in the game)", "") + " (loaded in the game)"
            db.update("hos_logs", line["id"], sim_rest=keep, note=note[:200])
        db.update("rest_saves", row["id"], status="loaded", loaded_at=time.time())
        _restore_quicksave(row)
        compliance.logbook_changed()
    log.info("rest save %s loaded in the game at minute %s", row["id"], game_min)
    return True


def _autoload(rid, uid, game, profile):
    """Wait for the game to be in front and not paused, press Quick load, and check that the game clock jumped."""
    from .telemetry.service import HUB
    try:
        key = quickload_key(profile)
        end = time.time() + WAIT
        pressed = None
        while time.time() < end:
            row = db.one("SELECT * FROM rest_saves WHERE id=?", (rid,))
            if not row or row["status"] != "pending":
                return                                       # loaded (by hand or by us), or replaced
            if pressed and time.time() - pressed > LOAD_WAIT:
                break
            if not pressed:
                e = HUB.get(uid)
                v = e["frame"]["values"] if e else None
                if v and v.get("game") == game and not v.get("paused") and game_in_front(game):
                    time.sleep(1.0)
                    if game_in_front(game):
                        press(key)
                        pressed = time.time()
            time.sleep(0.5)
        row = db.one("SELECT * FROM rest_saves WHERE id=?", (rid,))
        if row and row["status"] == "pending":
            _restore_quicksave(row)
            db.notify(uid, f"Quick load didn't load your rest save. Load \"{TITLE}\" from the game's Load menu to move "
                           "the game's clock on too." if pressed else
                           f"Your rest save wasn't loaded. Load \"{TITLE}\" from the game's Load menu to move the "
                           "game's clock on too.", "/compliance?tab=logbook", "warning")
    except Exception:
        log.exception("rest save: auto-load failed")


# ------------------------------------------------------------------------------------------------ the game's window and keys
SCANCODES = {**{f"f{i}": 0x3A + i for i in range(1, 11)}, "f11": 0x57, "f12": 0x58, "scrollock": 0x46,
             "pause": 0x45, "home": 0x47, "end": 0x4F, "insert": 0x52, "delete": 0x53, "pgup": 0x49, "pgdn": 0x51,
             **{c: code for c, code in zip("qwertyuiop", range(0x10, 0x1A))},
             **{c: code for c, code in zip("asdfghjkl", range(0x1E, 0x27))},
             **{c: code for c, code in zip("zxcvbnm", range(0x2C, 0x33))},
             **{f"key{i}": 0x01 + i for i in range(1, 10)}, "key0": 0x0B}
DEFAULT_QUICKLOAD = "f9"


def quickload_key(profile):
    """The keyboard key bound to Quick load in that profile's controls (the game's default, F9, when none is)."""
    try:
        t = savegame.read_sii(os.path.join(profile, "controls.sii"), binary=True)
        m = re.search(r'"mix quickload `([^`]*)`"', t)
        for k in re.findall(r"keyboard\.(\w+)\?", m.group(1) if m else ""):
            if k in SCANCODES:
                return k
    except (OSError, savegame.SaveError, ValueError):
        pass
    return DEFAULT_QUICKLOAD


def game_in_front(game):
    """Is the game's window the one in front (so a key press goes to the game, not to another program)?"""
    if sys.platform != "win32":
        return False
    try:
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return False
        pid = ctypes.c_ulong()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = k.OpenProcess(0x1000, False, pid.value)           # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buf))
            ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        finally:
            k.CloseHandle(h)
        return bool(ok) and os.path.basename(buf.value).lower() == GAME_EXES[game]
    except (OSError, AttributeError):
        return False


def press(key):
    """Press and release one key as a hardware scan code (games read scan codes, not typed characters)."""
    if sys.platform != "win32":
        return

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("u", _U)]

    scan = SCANCODES[key]
    ext = 0x0001 if key in ("home", "end", "insert", "delete", "pgup", "pgdn") else 0
    for flags in (0x0008 | ext, 0x0008 | 0x0002 | ext):        # KEYEVENTF_SCANCODE, then + KEYEVENTF_KEYUP
        inp = INPUT(type=1, u=_U(ki=KEYBDINPUT(0, scan, flags, 0, 0)))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        time.sleep(0.08)
