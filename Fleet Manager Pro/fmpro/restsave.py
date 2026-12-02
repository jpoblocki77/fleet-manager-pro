"""Rest saves: a simulated break, sleeper-berth rest or restart (compliance.simulate_rest) written into the game too,
so the game's clock moves on with the logbook's.

The rest save is the driver's newest save (or a fresh quick save) with the game clock moved on by the rest, the current job's deadline moved
with it, and the driver rested (fatigue cleared). It goes into a numbered slot named REST_TITLE, which the driver can
load from the game's Load menu. On the PC the game runs on, Fleet Manager Pro can also load it by itself: once the
game is the window in front and not paused it presses the game's Quick save key, so the rest starts from exactly where
the truck is, builds the rest save from that quicksave, puts it into the profile's quicksave (the player's own
quicksave is kept aside and put back afterwards) and presses Quick load.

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
QUICKSAVE_WAIT = 20  # seconds after pressing Quick save for the game to write the quicksave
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
    "auto", "reason"}; raises RestError (or SaveError) with a message for the driver when no rest save can be made.

    When the game runs on this PC for this driver (and autoload is on), the rest save isn't built here: a thread waits
    for the driver to switch back to the game, presses Quick save there so the rest starts from exactly where the truck
    is now, builds the rest save from that and loads it (reason "quicksave", slot '' until then)."""
    profile = profile_for(uid, game)
    if not profile:
        raise RestError("Link your game profile on the Save game page and the rest goes into your save too.")
    from .telemetry.service import local_user
    here = sys.platform == "win32" and uid == local_user() and live_min is not None
    if autoload and here:
        with lock:
            db.ex("UPDATE rest_saves SET status='replaced' WHERE user_id=? AND game=? AND status IN ('pending',"
                  "'preparing')", (uid, game))
            rid = db.insert("rest_saves", user_id=uid, game=game, log_id=log_id, target=live_min + length, slot="",
                            source=QUICK, status="preparing", created_at=time.time())
        threading.Thread(target=_prepare, args=(rid, uid, game, profile, length, kind, live_min, data_dir),
                         daemon=True, name="rest-save").start()
        log.info("rest save: %s min %s for user %s (%s): quick save first", length, kind, uid, game)
        return {"slot": "", "source": QUICK, "behind": 0, "auto": True, "reason": "quicksave"}
    with lock:
        _rid, folder, s, before = _build_from_newest(uid, game, log_id, length, kind, profile)
    behind = (live_min - before) if live_min else None
    out = {"slot": os.path.basename(folder), "source": s["name"], "behind": behind, "auto": False,
           "reason": "off" if not autoload else "elsewhere"}     # elsewhere: the game isn't running here for them
    if behind is not None and (behind > BEHIND or behind < -JUMP):
        out["reason"] = "behind"                               # an old save (or another profile): say so
    log.info("rest save: %s min %s for user %s (%s) from %s into %s (%s)", length, kind, uid, game, s["name"], folder,
             out["reason"])
    return out


def _build_from_newest(uid, game, log_id, length, kind, profile, rid=None):
    """The rest save made from the profile's newest save: (rest_saves id, slot folder, newest save, game minute it
    was made at). rid: an existing 'preparing' row to fill in, else a new row. Call with lock held."""
    s = savemoney.newest_save(profile)
    if not s:
        raise RestError("No saves found in your game profile yet.")
    text = savegame.read_sii(s["path"])                        # a binary save is refused, with how to switch
    new, before = advance(text, length, kind)
    folder = savegame.write_slot(profile, os.path.dirname(s["path"]), 0, new, TITLE)
    savemoney._names.pop(folder, None)
    if rid:
        db.update("rest_saves", rid, target=before + length, slot=folder, source=s["name"], status="pending")
    else:
        db.ex("UPDATE rest_saves SET status='replaced' WHERE user_id=? AND game=? AND status IN ('pending','preparing')",
              (uid, game))
        rid = db.insert("rest_saves", user_id=uid, game=game, log_id=log_id, target=before + length, slot=folder,
                        source=s["name"], status="pending", created_at=time.time())
    compliance.logbook_changed()                               # live trackers pick the pending rest save up
    return rid, folder, s, before


def _row(rid):
    return db.one("SELECT * FROM rest_saves WHERE id=?", (rid,))


def _ready(uid, game):
    """Is the driver in the game right now: telemetry running, not paused, and the game's window in front?"""
    from .telemetry.service import HUB
    e = HUB.get(uid)
    v = e["frame"]["values"] if e else None
    if not (v and v.get("game") == game and not v.get("paused") and game_in_front(game)):
        return False
    time.sleep(1.0)                                            # still there a moment later: not just alt-tabbing past
    return game_in_front(game)


def _stamp(path):
    try:
        return os.path.getmtime(path), os.path.getsize(path)
    except OSError:
        return None


def _fresh_quicksave(path, before, wait):
    """Wait for the game to write a new quicksave (game.sii changed since `before` and done growing)."""
    end = time.time() + wait
    last = None
    while time.time() < end:
        now = _stamp(path)
        if now and now != before:
            if now == last:                                    # same time and size twice in a row: written
                return True
            last = now
        time.sleep(0.5)
    return False


def _prepare(rid, uid, game, profile, length, kind, live_min, data_dir):
    """Quick save in the game, build the rest save from it, and load it there (see write())."""
    quick = os.path.join(profile, "save", QUICK)
    try:
        end = time.time() + WAIT
        ready = False
        while time.time() < end:
            row = _row(rid)
            if not row or row["status"] != "preparing":
                return                                         # replaced by a newer rest, or cleared
            if _ready(uid, game):
                ready = True
                break
            time.sleep(0.5)
        fresh = False
        if ready:
            backup = _keep_quicksave(profile, data_dir, rid)   # the player's own quicksave, put back afterwards
            db.update("rest_saves", rid, quick_backup=backup or "")
            before_q = _stamp(os.path.join(quick, "game.sii"))
            press(control_key(profile, "quicksave"))
            fresh = _fresh_quicksave(os.path.join(quick, "game.sii"), before_q, QUICKSAVE_WAIT)
        with lock:
            row = _row(rid)
            if not row or row["status"] != "preparing":
                if row:
                    _restore_quicksave(row)
                return
            if fresh:
                text = savegame.read_sii(os.path.join(quick, "game.sii"))
                new, before = advance(text, length, kind)
                folder = savegame.write_slot(profile, quick, 0, new, TITLE)
                savemoney._names.pop(folder, None)
                db.update("rest_saves", rid, target=before + length, slot=folder, source=QUICK, status="pending")
                compliance.logbook_changed()
                behind = 0
            else:                                              # no quick save: the newest save, as without it
                _rid, folder, _s, before = _build_from_newest(uid, game, row["log_id"], length, kind, profile, rid)
                behind = live_min - before
        if not ready or behind > BEHIND or behind < -JUMP:
            _restore_quicksave(_row(rid))
            db.notify(uid, f"Your rest save is ready. Load \"{TITLE}\" from the game's Load menu to move the game's "
                           "clock on too." if not ready else
                           "Quick save didn't work, and your newest save is too far from where you are to load by "
                           f"itself. To use it anyway, load \"{TITLE}\" from the game's Load menu.",
                      "/compliance?tab=logbook", "info" if not ready else "warning")
            log.info("rest save %s: %s", rid, "game not in front" if not ready else f"quick save failed, {behind} behind")
            return
        _put_quicksave(profile, folder)
        log.info("rest save %s: built from %s, loading it", rid, "the quick save" if fresh else "the newest save")
    except (RestError, savegame.SaveError, OSError) as e:
        log.warning("rest save %s: %s", rid, e)
        row = _row(rid)
        if row:
            _restore_quicksave(row)
            if row["status"] == "preparing":
                db.update("rest_saves", rid, status="failed")
        db.notify(uid, f"The game's own clock didn't move: {e}", "/compliance?tab=logbook", "warning")
        return
    except Exception:
        log.exception("rest save: preparing failed")
        return
    _autoload(rid, uid, game, profile)


def _keep_quicksave(profile, data_dir, rid):
    """Copy the player's own quicksave aside. Returns the backup folder ('' when there's no quicksave)."""
    quick = os.path.join(profile, "save", QUICK)
    if not os.path.isfile(os.path.join(quick, "game.sii")):
        return ""
    backup = os.path.join(data_dir or os.path.join(profile, "save"), "rest_backups", f"quicksave_{rid}")
    shutil.rmtree(backup, ignore_errors=True)
    shutil.copytree(quick, backup)
    return backup


def _put_quicksave(profile, folder):
    """Put the rest save into the profile's quicksave folder."""
    quick = os.path.join(profile, "save", QUICK)
    tmp = quick + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(folder, tmp)
    if os.path.isdir(quick):
        shutil.rmtree(quick)
    os.replace(tmp, quick)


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
    try:
        key = control_key(profile, "quickload")
        end = time.time() + WAIT
        pressed = None
        while time.time() < end:
            row = db.one("SELECT * FROM rest_saves WHERE id=?", (rid,))
            if not row or row["status"] != "pending":
                return                                       # loaded (by hand or by us), or replaced
            if pressed and time.time() - pressed > LOAD_WAIT:
                break
            if not pressed and _ready(uid, game):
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
DEFAULT_KEYS = {"quickload": "f9", "quicksave": "f5"}


def control_key(profile, action):
    """The keyboard key bound to Quick load / Quick save ("quickload", "quicksave") in that profile's controls; the
    game's default (F9 / F5) when none is."""
    try:
        t = savegame.read_sii(os.path.join(profile, "controls.sii"), binary=True)
        m = re.search(rf'"mix {action} `([^`]*)`"', t)
        for k in re.findall(r"keyboard\.(\w+)\?", m.group(1) if m else ""):
            if k in SCANCODES:
                return k
    except (OSError, savegame.SaveError, ValueError):
        pass
    return DEFAULT_KEYS[action]


def quickload_key(profile):
    return control_key(profile, "quickload")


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
