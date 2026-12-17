"""Run the driver connection files (Connect-to-<company>.bat, from Drivers > Connect) when Fleet Manager Pro starts,
so a driver's game goes to every company they drive for without double-clicking each file. Settings > Auto start
turns it off."""
import glob
import os
import subprocess

from . import RES, ROOT, db

KEY = "connect_files_autorun"


def folders():
    """Where a driver keeps the files: next to Fleet Manager Pro.exe (or the no-exe copy's Driver Agent.bat)."""
    # realpath + normcase: the same folder can arrive as its 8.3 short name (FLEETM~1) and its full name, which
    # would run every connection file twice
    return list(dict.fromkeys(os.path.normcase(os.path.realpath(p)) for p in (ROOT, os.path.dirname(RES), RES)))


def found():
    out = []
    for d in folders():
        out += sorted(glob.glob(os.path.join(d, "Connect*.bat")))
    return list({os.path.normcase(os.path.realpath(f)): f for f in out}.values())


def is_on():
    return db.setting(KEY, "1") == "1"


def run_all():
    """Start each file in its own minimised window; the first sends the truck, the rest join it and close."""
    if os.name != "nt" or not is_on():
        return []
    started = []
    for f in found():
        try:
            subprocess.Popen(["cmd", "/c", "start", "", "/min", f], cwd=os.path.dirname(f),  # nosec B603 B607
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            started.append(os.path.basename(f))
        except OSError:
            pass
    return started
