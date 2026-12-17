"""Windows Firewall: does it let other PCs reach this copy, and one click to let them in.

When another PC "times out" reaching Fleet Manager Pro, Windows Firewall is the usual reason: the first time the app
listens on the network Windows asks, and Cancel (or allowing only Private while the network is set to Public) leaves
inbound connections silently dropped. The app installs without admin rights, so it can't add a rule by itself.

status()  reads the firewall (read-only, PowerShell, cached a minute): the category of the network other PCs reach this
          PC on (Public / Private / Domain), whether the firewall is on for it, and Windows' rules for this program.
allow()   runs two netsh commands elevated (Windows asks the person at this PC for permission): it deletes this
          program's inbound rules (the Block rules a Cancel left behind) and adds one Allow rule for TCP, for private
          and domain networks, and for public ones only when the network in use is set to Public.
Nothing here runs on other systems; on them status() is None."""
import ipaddress
import json
import logging
import os
import subprocess  # nosec B404  # PowerShell (read the firewall) and cmd (netsh, elevated by Windows' own prompt)
import sys
import tempfile
import threading
import time

log = logging.getLogger("fmpro.firewall")
RULE_NAME = "Fleet Manager Pro"
CACHE = 60                      # seconds a reading is reused
_lock = threading.Lock()
_cache = {"at": 0.0, "val": None}
CATEGORIES = {0: "Public", 1: "Private", 2: "Domain"}


def supported():
    return os.name == "nt"


def long_path(path):
    """The full form of a path. Started through a short 8.3 name (...\\FLEETM~1\\...) the program reports that name,
    but Windows Firewall matches rules on the full one: a rule for the short name doesn't match (and netsh can refuse
    it), and the check misses the rule Windows' own prompt made."""
    if not supported():
        return path
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(str(path), buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
    except Exception:  # nosec B110  # noqa: BLE001  # no full form: keep the path as it is
        pass
    return path


def program():
    """The program Windows sees listening: the installed .exe, or the Python running a source / no-exe copy."""
    from . import updater
    if updater._frozen():
        return long_path(os.path.join(updater._install_dir(), updater.EXE_NAME))
    return long_path(os.path.abspath(sys.executable))


def _ps_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def _query(prog, ip):
    """Raw reading from Windows: {"category", "firewall": [{Name, On, In, AllowIn}], "rules": [{Action, Profile}]}."""
    script = f"""
$ErrorActionPreference = 'SilentlyContinue'
$p = {_ps_quote(prog)}
$cat = $null
$ix = (Get-NetIPAddress -IPAddress {_ps_quote(ip)} | Select-Object -First 1).InterfaceIndex
if ($ix -ne $null) {{ $cat = [int](Get-NetConnectionProfile -InterfaceIndex $ix | Select-Object -First 1).NetworkCategory }}
$fw = @(Get-NetFirewallProfile | ForEach-Object {{ @{{ Name = [string]$_.Name; On = [string]$_.Enabled;
        In = [string]$_.DefaultInboundAction; AllowIn = [string]$_.AllowInboundRules }} }})
$rules = @(Get-NetFirewallApplicationFilter | Where-Object {{ $_.Program -ieq $p }} | Get-NetFirewallRule |
          Where-Object {{ [string]$_.Direction -eq 'Inbound' -and [string]$_.Enabled -eq 'True' }} |
          ForEach-Object {{ @{{ Action = [string]$_.Action; Profile = [string]$_.Profile }} }})
@{{ category = $cat; firewall = $fw; rules = $rules }} | ConvertTo-Json -Depth 4 -Compress
"""
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],  # nosec B603 B607
                         capture_output=True, text=True, timeout=30, creationflags=0x08000000,   # CREATE_NO_WINDOW
                         # the windowless .exe has no console input to pass on: inheriting it fails with
                         # "[WinError 6] The handle is invalid", so PowerShell gets an empty input instead
                         stdin=subprocess.DEVNULL)
    return json.loads(out.stdout or "null")


def evaluate(d):
    """{"state": "ok" | "blocked" | "unknown", "network", "text", "fixable"} from a reading."""
    if not isinstance(d, dict):
        return {"state": "unknown", "network": None, "fixable": False,
                "text": "Couldn't read Windows Firewall's settings."}
    net = CATEGORIES.get(d.get("category"))
    if not net:
        return {"state": "unknown", "network": None, "fixable": True,
                "text": "Couldn't tell which network other PCs reach this PC on."}
    word = net.lower()
    fw = {str(p.get("Name")): p for p in (d.get("firewall") or []) if isinstance(p, dict)}
    prof = fw.get(net, {})
    if prof.get("On") == "False":
        return {"state": "ok", "network": net, "fixable": False,
                "text": f"Windows Firewall is off for this {word} network, so it doesn't stop other PCs. (If another "
                        f"security program has its own firewall, allow Fleet Manager Pro there.)"}
    if prof.get("AllowIn") == "False":
        return {"state": "blocked", "network": net, "fixable": False,
                "text": f"Windows Firewall is set to block every incoming connection on this {word} network. In Windows "
                        f"Security > Firewall & network protection > {net} network, untick \"Blocks all incoming connections\"."}
    if prof.get("In") == "Allow":
        return {"state": "ok", "network": net, "fixable": False, "text": f"Windows Firewall lets everything in on this {word} network."}
    rules = [r for r in (d.get("rules") or []) if isinstance(r, dict)]

    def covers(r):
        p = str(r.get("Profile") or "Any")
        return p == "Any" or net in [x.strip() for x in p.split(",")]
    if any(r.get("Action") == "Block" and covers(r) for r in rules):
        return {"state": "blocked", "network": net, "fixable": True,
                "text": f"Windows Firewall blocks Fleet Manager Pro on this {word} network (usually because Cancel was "
                        f"clicked when Windows asked), so other PCs time out."}
    if not any(r.get("Action") == "Allow" and covers(r) for r in rules):
        return {"state": "blocked", "network": net, "fixable": True,
                "text": f"Windows Firewall hasn't been told to let Fleet Manager Pro in on this {word} network, so other "
                        f"PCs may time out."}
    return {"state": "ok", "network": net, "fixable": False,
            "text": f"Windows Firewall lets other PCs reach Fleet Manager Pro on this {word} network."}


def _lan_ip():
    from .tablet import lan_addresses
    ips = lan_addresses()
    return ips[0] if ips else None


def status(force=False):
    """The firewall's verdict for this program (cached a minute), or None when it can't apply (not Windows / no network)."""
    if not supported():
        return None
    ip = _lan_ip()
    if not ip:
        return None
    with _lock:
        if not force and _cache["val"] is not None and time.time() - _cache["at"] < CACHE:
            return _cache["val"]
        try:
            ipaddress.ip_address(ip)
            val = evaluate(_query(program(), ip))
        except Exception as e:  # noqa: BLE001  # a reading must never break a page
            log.warning("couldn't read Windows Firewall: %s", e)
            val = evaluate(None)
        _cache.update(at=time.time(), val=val)
        return val


def forget():
    _cache.update(at=0.0, val=None)


def _elevate(cmd_path, out_path=None):
    """Run a .cmd with admin rights; Windows asks the person at this PC. Returns None, or why it didn't run.
    out_path: the file the .cmd writes netsh's own words to, shown when it fails."""
    import ctypes
    from ctypes import wintypes

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x00000040 | 0x00000100            # SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    sei.lpVerb, sei.lpFile, sei.lpParameters, sei.nShow = "runas", "cmd.exe", f'/c "{cmd_path}"', 0
    shell32, k32 = ctypes.windll.shell32, ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        if ctypes.GetLastError() == 1223:              # ERROR_CANCELLED: No on Windows' prompt
            return "You answered No when Windows asked, so nothing was changed."
        return "Windows couldn't start the firewall change."
    try:
        if k32.WaitForSingleObject(sei.hProcess, 60000) != 0:
            return "The firewall change didn't finish in time."
        code = wintypes.DWORD()
        k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        if code.value == 0:
            return None
        said = _said(out_path)
        return f"netsh reported an error ({code.value})" + (f": {said}" if said else ".")
    finally:
        k32.CloseHandle(sei.hProcess)


def port_rule(port):
    return f"{RULE_NAME} (TCP {int(port)})"


def _script(prog, profiles, out, port=None):
    """The .cmd allow() runs elevated: netsh's own words go to `out`, so a failure says why. With a port, a second
    rule opens that TCP port too (whatever program listens on it), replacing an older one of the same name."""
    s = ("@echo off\nchcp 65001 >nul\n"
         f'netsh advfirewall firewall delete rule name=all dir=in program="{prog}" >nul 2>&1\n'
         f'netsh advfirewall firewall add rule name="{RULE_NAME}" dir=in action=allow program="{prog}" '
         f'protocol=TCP profile={profiles} enable=yes > "{out}" 2>&1\n'
         "if errorlevel 1 exit /b %errorlevel%\n")
    if port:
        name = port_rule(port)
        s += (f'netsh advfirewall firewall delete rule name="{name}" >nul 2>&1\n'
              f'netsh advfirewall firewall add rule name="{name}" dir=in action=allow protocol=TCP localport={int(port)} '
              f'profile={profiles} enable=yes >> "{out}" 2>&1\n')
    return s + "exit /b %errorlevel%\n"


def _said(out_path):
    """netsh's message from the file the .cmd wrote, on one line ('' when there's none)."""
    if not out_path:
        return ""
    try:
        with open(out_path, "rb") as f:
            raw = f.read(4000)
    except OSError:
        return ""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("mbcs" if supported() else "latin-1", "replace")
    return " ".join(text.split())[:300]


def allow(port=None):
    """Let other PCs reach this program through Windows Firewall (and its TCP port, when given). Returns None when
    done, or what went wrong."""
    if not supported():
        return "This only applies to Windows."
    prog = program()
    if '"' in prog or not os.path.isfile(prog):
        return "Couldn't find this program's file to allow it."
    st = status(force=True) or {}
    profiles = "private,domain" + (",public" if st.get("network") == "Public" else "")
    fd, path = tempfile.mkstemp(prefix="fmp-firewall-", suffix=".cmd")
    out = path[:-4] + ".txt"
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(_script(prog, profiles, out, port))
        why = _elevate(path, out)
    finally:
        for p in (path, out):
            try:
                os.remove(p)
            except OSError:
                pass
    forget()
    log.info("allow through Windows Firewall (%s, %s, port %s): %s", prog, profiles, port, why or "done")
    return why


def warn_at_start(prefix="  "):
    """Console start-up: say so when the firewall will stop other PCs (runs in a thread, never blocks the start)."""
    def run():
        st = status()
        if st and st["state"] == "blocked":
            print(f"{prefix}Windows Firewall: {st['text']} Fix it on Connect a driver (Allow through firewall).", flush=True)
    threading.Thread(target=run, daemon=True, name="firewall-check").start()
