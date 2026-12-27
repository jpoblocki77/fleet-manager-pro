"""Multi Drop Plugin (mdp.dll by jon-ruda): one game job with up to four stops before its final destination.

The game's telemetry only knows the job as a whole, and its delivery event only has what the last stop paid: the
plugin pays the stops before it straight into the bank. So those are read from the plugin's own log (mdp.log, beside
the DLL), which has the trip's stops with their weight and pay, and a line for each one done:

  12:01:02.345 multidrop: wal_mkt.phoenix 4200 kg, pay 1850; wal_mkt.tucson 3100 kg, pay 1400; done 0
  12:31:10.100 stop wal_mkt.phoenix done (12 m), cargo 60%, next wal_mkt.tucson

The first line comes back whenever a save with the trip is loaded, with how many are done in that save. The log is
read on the driver's own PC and travels with their live data (frame["multidrop"]), so remote drivers' stops count too.
Each stop done becomes a "drop" event on the job; when the job is delivered their pay is added to it (paid()).
Without the plugin there's no log and nothing here happens. The log is only read, never changed.
"""
import ctypes
import logging
import os
import re
import sys
import time

from . import db

log = logging.getLogger("fmpro.jobs")
EXES = {"ats": "amtrucks.exe", "ets2": "eurotrucks2.exe"}
EVERY, LOOK = 1.0, 20.0                 # seconds between reads of the log, and between looks for the game's folder
EARLY = 120                             # seconds: the plugin may log a trip just before the tracker sees the job
MAX_STOPS, MAX_PAY = 10, 1e7
DAY_RE = re.compile(r"^===== (\d{4})-(\d\d)-(\d\d) =====")
TIME_RE = re.compile(r"^(\d\d):(\d\d):(\d\d)\.\d+ (.*)$")
PLAN_RE = re.compile(r"^multidrop:(.*;)? done (\d+)")
STOP_RE = re.compile(r"\s*(.+?) (\d+) kg, pay (-?\d+);")
DONE_RE = re.compile(r"^stop (.+) done \(")


class Log:
    """Follows one mdp.log as it grows. state: the trip it last told about, or None."""

    def __init__(self, path):
        self.path, self.pos, self.rest, self.day, self.last, self.state = path, 0, b"", None, 0.0, None

    def read(self):
        try:
            size = os.path.getsize(self.path)
            if size < self.pos:                              # the plugin began a fresh log
                self.pos, self.rest = 0, b""
            if size > self.pos:
                with open(self.path, "rb") as f:
                    f.seek(self.pos)
                    data = f.read()
                self.pos += len(data)
                *lines, self.rest = (self.rest + data).split(b"\n")
                for ln in lines:
                    self.line(ln.decode("utf-8", "replace").strip())
        except OSError:
            pass                                             # busy or gone: next time
        return self.state

    def line(self, s):
        m = DAY_RE.match(s)
        if m:
            self.day, self.last = tuple(map(int, m.groups())), 0.0
            return
        m = TIME_RE.match(s)
        if not m or not self.day:
            return
        h, mi, sec, text = int(m[1]), int(m[2]), int(m[3]), m[4]
        try:
            at = time.mktime((*self.day, h, mi, sec, 0, 0, -1))
            if at < self.last - 43200:                       # past midnight: the log has no new date line
                y, mo, d = self.day
                self.day = time.localtime(time.mktime((y, mo, d + 1, 12, 0, 0, 0, 0, -1)))[:3]
                at = time.mktime((*self.day, h, mi, sec, 0, 0, -1))
        except (ValueError, OverflowError):
            return
        self.last = at
        m = PLAN_RE.match(text)
        if m:
            stops = [{"name": n[:80], "kg": int(kg), "pay": int(pay)} for n, kg, pay in STOP_RE.findall(m[1] or "")]
            self.state = {"stops": stops, "done": min(int(m[2]), len(stops)), "at": at} if stops else None
            return
        m = DONE_RE.match(text)
        if m and self.state:
            names, n = [x["name"] for x in self.state["stops"]], self.state["done"]
            if m[1] in names[n:]:
                self.state = dict(self.state, done=names.index(m[1], n) + 1, at=at)


_logs, _looked = {}, {}


def _exe(game):
    """The running game's program file, or None."""
    if sys.platform != "win32":
        return None
    try:
        k, ps = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        k.OpenProcess.restype, k.OpenProcess.argtypes = ctypes.c_void_p, [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        pids, used = (ctypes.c_uint32 * 4096)(), ctypes.c_uint32()
        ps.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used))
        for pid in pids[:used.value // 4]:
            h = k.OpenProcess(0x1000, 0, pid) if pid else None       # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                continue
            try:
                buf, n = ctypes.create_unicode_buffer(1024), ctypes.c_uint32(1024)
                if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) and os.path.basename(buf.value).lower() == EXES.get(game):
                    return buf.value
            finally:
                k.CloseHandle(h)
    except (OSError, AttributeError):
        pass
    return None


def current(game):
    """The multidrop trip the game on this PC last told about: {"stops", "done", "age" (seconds)}, or None. Cheap: call
    it with every frame."""
    now = time.time()
    lg = _logs.get(game)
    if now - _looked.get(game, 0) > (LOOK if not lg else EVERY):
        _looked[game] = now
        if not lg:
            exe = _exe(game)
            path = os.path.join(os.path.dirname(exe), "plugins", "mdp.log") if exe else ""
            if not path or not os.path.isfile(path):
                return None
            lg = _logs[game] = Log(path)
            log.info("Multi Drop Plugin found: reading %s", path)
        lg.read()
    if not lg or not lg.state:
        return None
    return {"stops": lg.state["stops"], "done": lg.state["done"], "age": max(0.0, now - lg.state["at"])}


def attach(frame):
    """Add this PC's trip to a frame before it's tracked or sent."""
    try:
        got = current(frame["values"]["game"])
        if got:
            frame["multidrop"] = got
    except Exception:  # noqa: BLE001  # a plugin's log must never stop the live data
        log.exception("reading the Multi Drop Plugin's log failed")


def clean(raw):
    """A trip sent by a remote driver, rebuilt from known fields only, or None."""
    try:
        stops = [{"name": str(s["name"])[:80], "kg": max(0, min(10**6, int(s["kg"]))), "pay": max(0, min(int(MAX_PAY), int(s["pay"])))}
                 for s in raw["stops"][:MAX_STOPS]]
        age = float(raw["age"])
        if not stops or not 0 <= age < 1e9:
            return None
        return {"stops": stops, "done": max(0, min(len(stops), int(raw["done"]))), "age": age}
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


# ------------------------------------------------------------------------------------------------ on the job
def belongs(job, trip, now=None):
    """Is this the job's trip? The log also still has the last one while an ordinary job is driven."""
    return bool(trip) and (now or time.time()) - trip["age"] >= job["started_at"] - EARLY


def _name(s):
    """'wal_mkt.phoenix' -> 'Phoenix'; a name that's already for people stays."""
    if re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", s):
        return s.split(".")[1].replace("_", " ").title()
    return re.sub(r"[<>]", "", s)


def follow(job, trip, x, z, now=None):
    """Make the job's "drop" events match the stops done. An older save loaded: the ones not done in it go again."""
    now = now or time.time()
    if not belongs(job, trip, now):
        return
    want = trip["stops"][:trip["done"]]
    have = db.q("SELECT id, amount FROM job_events WHERE job_id=? AND kind='drop' ORDER BY id", (job["id"],))
    same = 0
    while same < min(len(want), len(have)) and abs(have[same]["amount"] - want[same]["pay"]) < 0.01:
        same += 1
    for e in have[same:]:
        db.ex("DELETE FROM job_events WHERE id=?", (e["id"],))
    cur = db.setting("currency", "$")
    for i, s in enumerate(want[same:], same + 1):
        db.insert("job_events", job_id=job["id"], user_id=job["user_id"], kind="drop", amount=s["pay"], x=x, z=z, created_at=now,
                  detail=f"Stop {i} of {len(trip['stops']) + 1}: {_name(s['name'])}, {s['kg'] / 1000:.1f} t unloaded, paid {cur}{s['pay']:,}")
        log.info("job #%s: multidrop stop %s of %s done (%s), paid %s", job["id"], i, len(trip["stops"]) + 1, s["name"], s["pay"])


def paid(job_id):
    """What the stops before the last one paid."""
    return round(db.val("SELECT SUM(amount) FROM job_events WHERE job_id=? AND kind='drop'", (job_id,), 0) or 0.0, 2)
