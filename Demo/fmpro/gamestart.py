"""Start Fleet Manager Pro together with the game, through a batch file.

The file starts Fleet Manager Pro in the background (a copy that is already running is left alone: the launcher
refuses a second one quietly), then the game: through Steam when it's double-clicked, or the game command Steam hands
it when it's set as the game's launch option ("...\\file.bat" %command%), so pressing Play in Steam starts both.
"""
import os
import sys

from . import RES, db

GAMES = {"ats": ("American Truck Simulator", "ATS", "270880"), "ets2": ("Euro Truck Simulator 2", "ETS2", "227300")}


def _program():
    """(folder, command) that starts this copy of Fleet Manager Pro without opening the browser."""
    if "__compiled__" in globals() or getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.argv[0])
        if not exe.lower().endswith(".exe"):
            exe = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Fleet Manager Pro.exe")
        return os.path.dirname(exe), f'"{exe}"'
    py = os.path.abspath(sys.executable)
    quiet = os.path.join(os.path.dirname(py), "pythonw.exe")         # no console window for a source copy either
    if os.path.isfile(quiet):
        py = quiet
    run = next((os.path.join(RES, n) for n in ("run.py", "run.pyc") if os.path.isfile(os.path.join(RES, n))),
               os.path.join(RES, "run.py"))
    return RES, f'"{py}" "{run}"'


def filename(game):
    return f"Start {GAMES[game][1]} with Fleet Manager Pro.bat"


def batch(game, port=None):
    """The batch file's text (Windows line ends)."""
    name, short, steam_id = GAMES[game]
    folder, cmd = _program()
    data = os.path.dirname(os.path.abspath(db.DB_PATH)) if db.DB_PATH else ""
    args = " --no-browser"
    if port and int(port) != 8760:
        args += f" --port {int(port)}"
    if data:
        args += f' --data "{data}"'
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f"rem Starts Fleet Manager Pro (in the background, if it isn't running yet), then {name}.",
        "rem Double-click it instead of the game, or let Steam use it: in Steam right-click the game, Properties,",
        "rem General, Launch options, and enter (with the quotes):",
        'rem     "<this file\'s full path>" %command%',
        f"title Fleet Manager Pro + {short}",
        f'start "" /D "{folder}" {cmd}{args}',
        'if "%~1"=="" goto steam',
        "rem Started by Steam: run the game it handed over (this window stays until the game closes).",
        "%*",
        "goto :eof",
        ":steam",
        f'start "" "steam://rungameid/{steam_id}"',
    ]
    return "\r\n".join(lines) + "\r\n"


def desktop():
    """This PC's desktop folder (the real one, also when it's moved into OneDrive)."""
    if os.name == "nt":
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0 and buf.value:   # CSIDL_DESKTOPDIRECTORY
            return buf.value
    return os.path.join(os.path.expanduser("~"), "Desktop")


def write(game, folder, port=None):
    """Write the batch file into folder; returns its full path."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, filename(game))
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(batch(game, port))
    return path


def launch_option(path):
    """What to paste into Steam's launch options for this file."""
    return f'"{path}" %command%'


def safe(game):
    return game if game in GAMES else None

