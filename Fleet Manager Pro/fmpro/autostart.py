"""Auto start: Fleet Manager Pro starts by itself when American Truck Simulator or Euro Truck Simulator 2 starts.

Turning it on (Settings > Auto start) adds one entry to Windows' per-user start-up list (HKCU ...\\Run, no admin
needed) that runs a small watcher: this same program started as  "Fleet Manager Pro.exe" watch --data "<data folder>".
Every few seconds the watcher looks whether amtrucks.exe or eurotrucks2.exe is running. When a chosen game starts and
Fleet Manager Pro isn't answering on its port yet, it starts it in the background (the tray icon opens it), or with the
Dashboard open in the browser when "Open the dashboard" is ticked.

"When I sign in to Windows" (when = "signin") also starts Fleet Manager Pro once, in the background, as soon as the
watcher starts at sign-in: always on, so the phone app, the tablet and the Discord bot work without a game running.
Quitting it from the tray is respected until the next game start or sign-in.

Turning it off removes the entry and marks it off in data\\autostart.json. The watcher reads that file on every round
(on or off, which games, which port) and ends within seconds of being turned off. A watcher whose start-up entry now
points at another copy of Fleet Manager Pro ends too.
"""
import json
import os
import socket
import subprocess  # nosec B404  # starts this same program, never a shell
import sys
import time

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "Fleet Manager Pro Auto Start"
MUTEX = "Local\\FleetManagerProAutoStart"
GAME_EXES = {"ats": "amtrucks.exe", "ets2": "eurotrucks2.exe"}
MODE_ARGS = ("--lan", "--insecure-http")   # how the copy was started, repeated when the watcher starts it
POLL = 4                                   # seconds between looks at the running programs
CONFIG = "autostart.json"
WHEN = ("game", "signin")                  # start with a game / start at Windows sign-in (always on)


# ------------------------------------------------------------------------------------------------ the program
def program_argv():
    """(folder, argv) that runs this copy of Fleet Manager Pro: its .exe, or pythonw + run.py for a source copy."""
    from . import gamestart
    folder, cmd = gamestart._program()
    argv = _split(cmd)
    return long_path(folder), [long_path(argv[0])] + argv[1:] if argv else argv


def _split(cmd):
    """The quoted parts of a gamestart command line ('"a" "b"') as a list."""
    return [p for p in cmd.split('"') if p.strip()]


def long_path(path):
    """The full form of a path. Windows can start a program by its short 8.3 path (FLEETM~1), and the same folder
    must not look like another copy of Fleet Manager Pro. Unchanged when it doesn't exist or isn't Windows."""
    if not path:
        return path
    path = os.path.abspath(path)
    if os.name != "nt" or "~" not in path:
        return path
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetLongPathNameW(path, buf, len(buf))
    return buf.value if 0 < n < len(buf) else path


def watch_command(data_dir, port=8760):
    """The command line Windows runs at sign-in."""
    _folder, argv = program_argv()
    argv = argv + ["watch", "--data", long_path(data_dir)]
    if port and int(port) != 8760:
        argv += ["--port", str(int(port))]
    return " ".join(f'"{a}"' if (" " in a or "\\" in a or not a) else a for a in argv)


def _norm(path):
    return os.path.normcase(os.path.normpath(long_path(path))) if path else ""


def data_dir_of(cmd):
    """The --data folder in a watcher command line ('' when there is none)."""
    parts = _split_cmdline(cmd or "")
    for i, p in enumerate(parts):
        if p == "--data" and i + 1 < len(parts):
            return parts[i + 1]
    return ""


def _split_cmdline(cmd):
    out, cur, q = [], "", False
    for ch in cmd:
        if ch == '"':
            q = not q
        elif ch == " " and not q:
            if cur:
                out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


# ------------------------------------------------------------------------------------------------ the start-up entry
# `reg` is None for the real registry; tests pass a dict and nothing on the PC is touched.
def read_entry(reg=None):
    if isinstance(reg, dict):
        return reg.get(VALUE, "")
    if os.name != "nt":
        return ""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v, _t = winreg.QueryValueEx(k, VALUE)
            return str(v)
    except OSError:
        return ""


def write_entry(cmd, reg=None):
    if isinstance(reg, dict):
        reg[VALUE] = cmd
        return
    if os.name != "nt":
        raise OSError("Auto start needs Windows")
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        winreg.SetValueEx(k, VALUE, 0, winreg.REG_SZ, cmd)


def remove_entry(reg=None):
    if isinstance(reg, dict):
        reg.pop(VALUE, None)
        return
    if os.name != "nt":
        return
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, VALUE)
    except FileNotFoundError:
        pass


def owner_of_entry(data_dir, reg=None):
    """'this' when the entry starts the watcher for this data folder, 'other' for another copy, '' when off."""
    cmd = read_entry(reg)
    if not cmd:
        return ""
    return "this" if _norm(data_dir_of(cmd)) == _norm(data_dir) else "other"


# ------------------------------------------------------------------------------------------------ choices
def load(data_dir):
    cfg = {"enabled": False, "games": list(GAME_EXES), "port": 8760, "args": [], "open": False, "when": "game"}
    try:
        with open(os.path.join(data_dir, CONFIG), encoding="utf-8") as f:
            got = json.load(f)
        games = [g for g in got.get("games", []) if g in GAME_EXES]
        cfg["games"] = games
        if str(got.get("port", "")).isdigit():
            cfg["port"] = int(got["port"])
        cfg["args"] = [a for a in got.get("args", []) if a in MODE_ARGS]
        cfg["enabled"] = got.get("enabled", True) is True              # files from 2.0.1 had no flag: they were on
        cfg["open"] = got.get("open") is True                          # open the dashboard in the browser too
        cfg["when"] = got.get("when") if got.get("when") in WHEN else "game"
    except (OSError, ValueError, AttributeError):
        pass
    return cfg


def save(data_dir, games, port=8760, args=(), enabled=True, open_browser=False, when="game"):
    games = [g for g in GAME_EXES if g in games]
    when = when if when in WHEN else "game"
    args = [a for a in args if a in MODE_ARGS]
    os.makedirs(data_dir, exist_ok=True)
    tmp = os.path.join(data_dir, CONFIG + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"enabled": bool(enabled), "games": games, "port": int(port or 8760), "args": args,
                   "open": bool(open_browser), "when": when}, f)
    os.replace(tmp, os.path.join(data_dir, CONFIG))
    return games


# ------------------------------------------------------------------------------------------------ turning it on / off
def enable(data_dir, games, port=8760, args=(), reg=None, spawn=True, open_browser=False, when="game"):
    """Save the choices, add the start-up entry and start the watcher now (no need to sign out and in).
    args: how this copy was started (--lan, --insecure-http), so the game starts it the same way. open_browser: the
    game also opens the Dashboard in the browser. when: "game", or "signin" to also start it at Windows sign-in."""
    save(data_dir, games, port, args, open_browser=open_browser, when=when)
    write_entry(watch_command(data_dir, port), reg)
    if spawn:
        start_watcher(data_dir, port)


def disable(data_dir, reg=None):
    """Remove the start-up entry and mark it off: the running watcher notices within seconds and ends."""
    cfg = load(data_dir)
    save(data_dir, cfg["games"], cfg["port"], cfg["args"], enabled=False, open_browser=cfg["open"], when=cfg["when"])
    if owner_of_entry(data_dir, reg) == "this":
        remove_entry(reg)


def is_on(data_dir, reg=None):
    """On for this copy: switched on here, and the start-up entry isn't another copy's."""
    return load(data_dir)["enabled"] and owner_of_entry(data_dir, reg) != "other"


def watcher_running():
    """A watcher holds the named mutex (any copy of Fleet Manager Pro, this Windows user)."""
    if os.name != "nt":
        return False
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.OpenMutexW.restype = ctypes.c_void_p
    h = k32.OpenMutexW(0x00100000, False, MUTEX)          # SYNCHRONIZE
    if not h:
        return False
    k32.CloseHandle(ctypes.c_void_p(h))
    return True


def _detached(argv, cwd):
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(argv, cwd=cwd, creationflags=flags, close_fds=True,  # nosec B603
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_watcher(data_dir, port=8760):
    folder, argv = program_argv()
    argv = argv + ["watch", "--data", long_path(data_dir)]
    if port and int(port) != 8760:
        argv += ["--port", str(int(port))]
    _detached(argv, folder)


def ensure(app):
    """When Fleet Manager Pro starts: auto start is on for this copy but no watcher runs (after an update, say) -
    start one, and keep the entry pointing at where this copy is now."""
    if os.name != "nt" or app.config.get("AUTOSTART_REG") is not None or os.environ.get("FMP_AUTOSTART_TEST"):
        return                              # FMP_AUTOSTART_TEST: a test run must never touch the real start-up list
    try:
        data = app.config["DATA_DIR"]
        owner = owner_of_entry(data)
        if owner == "other" or not load(data)["enabled"]:
            return                          # off here, or another copy of Fleet Manager Pro has auto start now
        port = app.config.get("AUTOSTART_PORT") or 8760
        cmd = watch_command(data, port)
        if read_entry() != cmd:
            write_entry(cmd)
        cfg = load(data)
        args = app.config.get("AUTOSTART_ARGS") or []
        if cfg["port"] != int(port) or cfg["args"] != args:
            save(data, cfg["games"], port, args, open_browser=cfg["open"], when=cfg["when"])
        if not watcher_running():
            start_watcher(data, port)
    except Exception:  # noqa: BLE001  # never stop the app over this
        import logging
        logging.getLogger(__name__).exception("auto start: couldn't check the watcher")


# ------------------------------------------------------------------------------------------------ the watcher
def running_exes():
    """Lower-case names of the programs running now (Windows)."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)             # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return set()
    out = set()
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(e))
        while ok:
            out.add(e.szExeFile.lower())
            ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(e))
    finally:
        k32.CloseHandle(ctypes.c_void_p(snap))
    return out


def app_answers(port):
    try:
        socket.create_connection(("127.0.0.1", int(port)), timeout=1).close()
        return True
    except OSError:
        return False


def games_running(exes, games):
    return {g for g in games if GAME_EXES.get(g) in exes}


def should_start(before, now, app_up):
    """Start Fleet Manager Pro when a watched game has just started (wasn't running on the last look, or this is the
    first look) and Fleet Manager Pro isn't running. Closing Fleet Manager Pro mid-game is respected: it is only
    started again the next time a game starts."""
    started = now - (before or set())
    return bool(started) and not app_up


def _hold_mutex():
    """Become the one watcher for this Windows user. A watcher that is ending (turned off, or switched to another
    copy) is waited for a little; when another one keeps running, this one isn't needed. Returns the handle or None."""
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    h = k32.CreateMutexW(None, True, MUTEX)
    if not h:
        return None
    if k32.GetLastError() != 183:                                  # ERROR_ALREADY_EXISTS: someone else has it
        return h
    if k32.WaitForSingleObject(ctypes.c_void_p(h), (POLL + 6) * 1000) in (0, 0x80):   # got it / the other one ended
        return h
    k32.CloseHandle(ctypes.c_void_p(h))
    return None


def launch_argv(data_dir, port, quiet=False):
    """(folder, argv) the watcher starts Fleet Manager Pro with: started the way this copy was (--lan ...), with the
    Dashboard in the browser only when "Open the dashboard" is ticked (never at sign-in: quiet)."""
    folder, argv = program_argv()
    cfg = load(data_dir)
    argv = argv + cfg["args"] + ([] if cfg["open"] and not quiet else ["--no-browser"]) + ["--data", long_path(data_dir)]
    if int(port) != 8760:
        argv += ["--port", str(int(port))]
    return folder, argv


def watch(data_dir, port=None, polls=None, look=None, entry=None, launch=None, answers=None):
    """The watcher's loop. The keyword hooks (number of rounds, process list, start-up entry, launcher, port check)
    are for the tests; normally it runs until auto start is turned off for this copy."""
    look = look or running_exes
    entry = entry or (lambda: owner_of_entry(data_dir))
    answers = answers or app_answers
    if launch is None:
        def launch(p, quiet=False):
            folder, argv = launch_argv(data_dir, p, quiet)
            _detached(argv, folder)
    before, n, started = None, 0, 0
    while polls is None or n < polls:
        n += 1
        cfg = load(data_dir)
        if not cfg["enabled"] or entry() == "other":
            break                                                  # turned off, or another copy took over
        p = int(port or cfg["port"])
        if n == 1 and cfg["when"] == "signin" and not answers(p):
            launch(p, quiet=True)                                  # always on: start it once, at sign-in
            started += 1
        try:
            now = games_running(look(), cfg["games"])
        except OSError:
            now = set()
        if now and should_start(before, now, answers(p)):
            launch(p)
            started += 1
        before = now
        if polls is None or n < polls:
            time.sleep(POLL)
    return started


def main(data_dir, port=None):
    """'watch' mode (Windows only): run the watcher if no other one is running."""
    if os.name != "nt":
        sys.exit("Auto start works on Windows only.")
    h = _hold_mutex()
    if not h:
        return
    try:
        watch(data_dir, port)
    finally:
        import ctypes
        ctypes.windll.kernel32.ReleaseMutex(ctypes.c_void_p(h))
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(h))
