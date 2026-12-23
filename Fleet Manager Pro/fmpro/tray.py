"""The system-tray icon: Fleet Manager Pro runs without a window, so this is how it is opened and stopped.

Click the icon: open Fleet Manager Pro in the browser. Right-click: Open / Let other PCs in (on-off) / Stop.
Plain Win32 through ctypes (Shell_NotifyIcon), no extra packages. It runs on its own thread with its own hidden
window and message loop. Nothing here is needed for the program to work: when the icon can't be made (not Windows,
no desktop) it logs that and the program carries on.
"""
import ctypes
import logging
import os
import sys
import threading
import webbrowser
from ctypes import wintypes

log = logging.getLogger("fmpro.tray")

TIP = "Fleet Manager Pro"
WM_TRAY = 0x0400 + 20                   # WM_APP-style callback message for the icon
ID_OPEN, ID_LAN, ID_STOP = 1, 2, 3
_state = {"thread": None, "hwnd": None}

if os.name == "nt":
    u32, s32, k32 = ctypes.windll.user32, ctypes.windll.shell32, ctypes.windll.kernel32
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                    ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
                    ("dwInfoFlags", wintypes.DWORD), ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HICON)]

    u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.DefWindowProcW.restype = LRESULT
    u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                    wintypes.HINSTANCE, wintypes.LPVOID]
    u32.CreateWindowExW.restype = wintypes.HWND
    u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    u32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u32.LoadImageW.restype = wintypes.HANDLE
    u32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPVOID]
    u32.LoadIconW.restype = wintypes.HICON
    u32.CreatePopupMenu.restype = wintypes.HMENU
    u32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    u32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.LPVOID]
    u32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    u32.DestroyMenu.argtypes = [wintypes.HMENU]
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    s32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k32.GetModuleHandleW.restype = wintypes.HMODULE

NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 0x10
WM_DESTROY, WM_COMMAND, WM_CLOSE, WM_LBUTTONUP, WM_RBUTTONUP, WM_CONTEXTMENU = 0x2, 0x111, 0x10, 0x202, 0x205, 0x7B
MF_STRING, MF_SEPARATOR, MF_CHECKED, MF_GRAYED = 0, 0x800, 0x8, 0x1
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x2, 0x100, 0x80
MB_OK, MB_YESNO, MB_ICONINFO, MB_ICONWARN, MB_SETFOREGROUND, MB_TOPMOST, IDYES = 0, 4, 0x40, 0x30, 0x10000, 0x40000, 6


def no_console():
    """True when this process has no console window (started from the Start menu, the desktop or an update)."""
    return os.name == "nt" and not k32.GetConsoleWindow()


def message(text, title=TIP, warn=False):
    """A small pop-up, for what the console window used to show (startup problems)."""
    if os.name == "nt":
        u32.MessageBoxW(None, text, title, (MB_ICONWARN if warn else MB_ICONINFO) | MB_SETFOREGROUND | MB_TOPMOST)


def icon_path():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "static", "img", "fmp.ico")


class Tray:
    def __init__(self, app, url, stop):
        self.app, self.url, self.stop_program = app, url, stop
        self.hwnd = None
        self._proc = WNDPROC(self._wndproc)          # kept on self: ctypes callbacks must outlive the window
        self._taskbar_created = u32.RegisterWindowMessageW("TaskbarCreated")

    # ------------------------------------------------------------ the icon
    def _nid(self):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd, nid.uID = self.hwnd, 1
        return nid

    def _add(self, balloon=False):
        nid = self._nid()
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage, nid.hIcon, nid.szTip = WM_TRAY, self.hicon, f"{TIP} - running"
        if balloon:
            nid.uFlags |= NIF_INFO
            nid.szInfoTitle = "Fleet Manager Pro is running"
            nid.szInfo = "It runs in the background now. Click this icon to open it; right-click to stop it."
            nid.dwInfoFlags = 1                       # NIIF_INFO
        return bool(s32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def remove(self):
        if self.hwnd:
            s32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid()))

    # ------------------------------------------------------------ the menu
    def _lan(self):
        from . import network
        return network.can_switch(self.app), network.is_open()

    def _menu(self):
        can, on = self._lan()
        m = u32.CreatePopupMenu()
        u32.AppendMenuW(m, MF_STRING, ID_OPEN, "Open Fleet Manager Pro")
        u32.AppendMenuW(m, MF_STRING | (MF_CHECKED if on else 0) | (0 if can else MF_GRAYED), ID_LAN,
                        "Let other PCs in" if can else "Other PCs: started with --lan")
        u32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        u32.AppendMenuW(m, MF_STRING, ID_STOP, "Stop Fleet Manager Pro")
        u32.SetMenuDefaultItem(m, ID_OPEN, 0)
        pt = wintypes.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        u32.SetForegroundWindow(self.hwnd)            # so the menu closes when you click elsewhere
        cmd = u32.TrackPopupMenu(m, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY, pt.x, pt.y, 0, self.hwnd, None)
        u32.PostMessageW(self.hwnd, 0, 0, 0)
        u32.DestroyMenu(m)
        if cmd:
            self.command(cmd)

    def command(self, cmd):
        if cmd == ID_OPEN:
            webbrowser.open(self.url)
        elif cmd == ID_LAN:
            threading.Thread(target=self.toggle_lan, daemon=True, name="tray-lan").start()
        elif cmd == ID_STOP:
            if u32.MessageBoxW(self.hwnd, "Stop Fleet Manager Pro?\n\nDeliveries stop being logged and drivers on other PCs are "
                               "disconnected until you start it again from the Start menu.", TIP,
                               MB_YESNO | MB_ICONWARN | MB_SETFOREGROUND | MB_TOPMOST) == IDYES:
                log.info("stopped from the tray icon")
                self.remove()
                self.stop_program()

    def toggle_lan(self):
        """The same as Drivers > Connect a driver > Let other PCs in."""
        from . import db, network, upnp
        can, on = self._lan()
        if not can:
            return
        with self.app.app_context():
            if on:
                db.set_setting("lan_access", "0")
                db.audit(None, "let other PCs in", "off (tray icon)")
                network.stop(self.app)
                message("Other PCs can no longer connect.")
                return
            err = network.start(self.app)
            if err:
                message(err, warn=True)
                return
            db.set_setting("lan_access", "1")
            db.audit(None, "let other PCs in", f"on, port {self.app.config['PORT']} (tray icon)")
            upnp.refresh_on_start(self.app, self.app.config["PORT"])
        message("Other PCs can connect now, and every time you start Fleet Manager Pro.\n\n"
                "If Windows asks, choose Private networks and click Allow.")

    # ------------------------------------------------------------ window and message loop
    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                ev = lparam & 0xFFFF
                if ev == WM_LBUTTONUP:
                    self.command(ID_OPEN)
                elif ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._menu()
                return 0
            if msg == self._taskbar_created:          # Explorer restarted: put the icon back
                self._add()
                return 0
            if msg == WM_DESTROY:
                self.remove()
                u32.PostQuitMessage(0)
                return 0
        except Exception:
            log.exception("tray icon")
        return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self, balloon):
        hinst = k32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, hinst, "FleetManagerProTray"
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, wc.lpszClassName, TIP, 0, 0, 0, 0, 0, None, None, hinst, None)
        if not self.hwnd:
            log.warning("tray icon: no window (%s)", ctypes.GetLastError())
            return
        _state["hwnd"] = self.hwnd
        self.hicon = u32.LoadImageW(None, icon_path(), 1, 0, 0, 0x10 | 0x40) or u32.LoadIconW(None, 32512)  # file, default size
        for _ in range(30):                           # at logon the taskbar may not be there yet
            if self._add(balloon):
                break
            k32.Sleep(1000)
        log.info("tray icon shown")
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))


def start(app, url, stop):
    """Show the tray icon (Windows only). `stop` ends the program. Set FMP_NO_TRAY=1 to leave it out (tests)."""
    if os.name != "nt" or os.environ.get("FMP_NO_TRAY") or _state["thread"]:
        return False
    balloon = no_console()                            # no window to show it's running: say so once

    def run():
        try:
            Tray(app, url, stop).run(balloon)
        except Exception:
            log.exception("tray icon couldn't be shown")

    _state["thread"] = threading.Thread(target=run, daemon=True, name="tray-icon")
    _state["thread"].start()
    return True


def toast(title, text, warn=False):
    """A Windows notification from the tray icon. False when there is no icon (tests, not Windows)."""
    hwnd = _state.get("hwnd")
    if not hwnd or os.name != "nt":
        return False
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd, nid.uID, nid.uFlags = hwnd, 1, NIF_INFO
    nid.szInfoTitle, nid.szInfo = title[:63], text[:255]
    nid.dwInfoFlags = 2 if warn else 1                # NIIF_WARNING / NIIF_INFO
    return bool(s32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))


SHOWN = []                                            # (title, text) of every pop-up asked for (the tests read it)


def on_notify(user_id, text, link="", kind="info"):
    """db.notify hook: the person at this PC (whose game this copy reads) also gets a Windows notification."""
    from . import db
    if db.setting("tray_notifications", "1") != "1":
        return
    try:
        from .telemetry.service import local_user
        me = local_user()
    except Exception:
        me = None
    if not me or user_id != me:
        return
    title = {"success": "Fleet Manager Pro", "error": "Fleet Manager Pro: problem", "warning": "Fleet Manager Pro: heads up"}.get(
        kind, "Fleet Manager Pro")
    SHOWN.append((title, text))
    del SHOWN[:-20]
    toast(title, text, warn=kind in ("error", "warning"))


def remove():
    """Take the icon away now (before the program ends, so no dead icon is left by the clock)."""
    hwnd = _state.get("hwnd")
    if hwnd and os.name == "nt":
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd, nid.uID = hwnd, 1
        s32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))


def quiet_streams():
    """With no console, print() and logging to the screen must go nowhere instead of failing."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))   # noqa: SIM115  # for the life of the program
