"""Configure Dispatch: the setup button on Talk to Dispatch, against a stand-in download site and a stand-in Ollama.
Nothing here goes online, installs anything or changes a Windows setting.   python tests/talksetup_test.py"""
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
from buyout_test import client, open_company, setup  # noqa: E402

from fmpro import db, talk, talksetup as ts  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def zipped(**files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n, b in files.items():
            z.writestr(n.replace("__", "/").replace("_exe", ".exe"), b)
    return out.getvalue()


SITE = {"/whisper.zip": zipped(**{"Release/whisper-server.exe": b"exe"}), "/ggml-small.en.bin": b"\0" * 31_000_000,
        "/piper.zip": zipped(**{"piper/piper.exe": b"exe"}), "/OllamaSetup.exe": b"setup" * 1000}
VOICE = "en_US-joe-medium"
vp = f"/en/en_US/joe/medium/{VOICE}.onnx"
SITE[vp], SITE[vp + ".json"] = b"voice" * 5000, b'{"a": 1}'
GOT, CUT, HAS, MODE = [], {}, ["old:1b"], {"pull": "ok"}


class Web(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/api/version":
            return self._json({"version": "0.40.26"})
        if self.path == "/api/tags":
            return self._json({"models": [{"name": m} for m in HAS]})
        b = SITE.get(self.path)
        at = int(re.match(r"bytes=(\d+)-", self.headers.get("Range", "bytes=0-"))[1])
        GOT.append((self.path, at))
        if b is None:
            return self.send_error(404)
        self.send_response(206 if at else 200)
        self.send_header("Content-Length", str(len(b) - at))
        self.end_headers()
        n = CUT.pop(self.path, None)
        if MODE.get("slow"):
            time.sleep(0.5)
        try:
            self.wfile.write(b[at:at + n] if n else b[at:])
        except OSError:
            pass
        if n:
            self.close_connection = True

    def _json(self, d):
        out = json.dumps(d).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_POST(self):  # noqa: N802
        d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/api/pull":
            return self._json({"message": {"content": "Hello there."}})
        GOT.append(("pull", d["model"]))
        self.send_response(200)
        self.end_headers()
        m = MODE["pull"]
        lines = [{"status": "pulling", "digest": "a", "total": 100, "completed": 50}]
        if m == "old":
            lines = [{"error": "pull model manifest: 412: requires a newer version of Ollama"}]
        elif m == "cut":
            MODE["pull"] = "ok"
        else:
            HAS.append(d["model"])
            lines.append({"status": "success"})
        for x in lines:
            self.wfile.write(json.dumps(x).encode() + b"\n")


web = ThreadingHTTPServer(("127.0.0.1", 0), Web)
threading.Thread(target=web.serve_forever, daemon=True).start()
port = str(web.server_port)
base = f"http://127.0.0.1:{port}"


def pin(name):
    return (base + name, len(SITE[name]), sha(SITE[name]))


print("The pinned list")
check(all(u.startswith("https://") and "/main/" not in u and "latest" not in u and re.fullmatch("[0-9a-f]{64}", s) and n > 0 for u, n, s in ts.FILES.values()), "every program is one exact version with its SHA-256")
check(all(re.fullmatch("[0-9a-f]{64}", v[2]) and re.fullmatch("[0-9a-f]{64}", v[4]) for v in ts.VOICES.values()) and "/main/" not in ts._PIPER, "and every voice")
check([ts.suits(g) for g in (24, 12, 8, 6, 4, None)] == ["gemma4:12b", "qwen3.5:9b", "qwen3.5:4b", "qwen3.5:2b", None, None], "the model that suits a card")

ts.FILES = {"hear": pin("/whisper.zip"), "words": pin("/ggml-small.en.bin"), "piper": pin("/piper.zip"), "ollama": pin("/OllamaSetup.exe")}
ts.VOICES = {VOICE: ("American man, Joe", len(SITE[vp]), sha(SITE[vp]), len(SITE[vp + ".json"]), sha(SITE[vp + ".json"]))}
ts._PIPER = base + "/"
ts.Setup.WAIT = 0.05
root = tempfile.mkdtemp()
talk._piper_places = lambda folder: [folder] if folder and os.path.isdir(folder) else []
talk.ollama_port = lambda: port
spoke = []
talk.try_voice = lambda c, *a: spoke.append(c["voice"])


class Ears:
    good = True

    def __init__(self, exe, model):
        pass

    def ready(self, wait=60):
        return self.good

    def stop(self):
        pass


talk.Ears = Ears
app = open_company(tempfile.mkdtemp(prefix="fmp-tset-"))
with app.app_context():
    c, post = setup(app, "Setup Freight", "SET")
os.environ["LOCALAPPDATA"] = root


def go(name, voice=VOICE, model="new:4b", before=None, folder=None, **conf):
    """A whole setup in its own folder; returns (folder, the finished Setup)."""
    where = folder or os.path.join(root, name)
    os.makedirs(where, exist_ok=True)
    with app.app_context():
        talk.save(folder=where, port=port, **conf)
    GOT.clear()
    s = ts.Setup(app, voice, model)
    if before:
        before(s, where)
    s.start()
    s.join(40)
    return where, s


def saved():
    with app.app_context():
        return talk.cfg()


print("A whole setup")
where, s = go("fresh")
check(s.finished and s.passed == list(ts.STEPS) and not s.problem, f"every step is done ({s.step}, {s.problem})")
check(all(talk.tools(where)) and talk.piper(where)[1].keys() == {VOICE}, "the files are where the program looks for them")
check(not [f for f in os.listdir(where) if f.endswith((".part", ".zip", ".new"))], "nothing is left lying about")
k = saved()
check((k["voice"], k["model"], k["folder"], k["port"]) == (VOICE, "new:4b", where, port) and spoke == [VOICE], "the choices are saved, and the voice is heard")
check(k["on"] == "0", "the microphone isn't switched on by it")
_, s = go("fresh")
check(s.finished and not GOT, f"again: nothing is fetched twice ({GOT})")
_, s = go("windows", voice="windows", model="old:1b")
check(s.finished and not [g for g in GOT if "piper" in g[0] or "voice" in g[0] or g[0] == "pull"], "the Windows voice and a model that's here need no download")

print("When things go wrong")
CUT["/ggml-small.en.bin"] = 12_000_000
where, s = go("cut")
n = [at for p, at in GOT if p == "/ggml-small.en.bin"]
check(s.finished and len(n) == 2 and 0 < n[1] <= 12_000_000, f"a download that's cut off carries on where it stopped ({n})")
good = SITE["/piper.zip"]
SITE["/piper.zip"] = good[:-1] + b"X"
where, s = go("bad")
check(not s.finished and "damaged" in s.problem[0] and not ts._piper_exe(where) and not [f for f in os.listdir(where) if "piper" in f], "a file with the wrong fingerprint is thrown away and never used")
check(saved()["folder"] == where and not ts._voices(where), "and setup stops there")
SITE["/piper.zip"] = good
_, s = go("bad")
check(s.finished and "/whisper.zip" not in [p for p, _ in GOT], "pressing the button again does only what's left")
gone = SITE.pop("/whisper.zip")
_, s = go("gone")
check("isn't there any more" in s.problem[0], "a file that's gone is said so")
SITE["/whisper.zip"] = gone
real = ts.shutil.disk_usage
ts.shutil.disk_usage = lambda p: type("D", (), {"free": 1_000_000_000})
_, s = go("full")
check(s.problem and s.problem[0].startswith("Drive {0} needs") and not GOT, f"a full drive stops it before the first byte ({s.problem})")
ts.shutil.disk_usage = real
Ears.good = False
_, s = go("vc")
check("Visual C++" in s.problem[0] and "microsoft" in s.problem[0].lower(), "missing Windows files are explained")
Ears.good = True
MODE["pull"] = "old"
_, s = go("fresh", model="other:1b")
check("newer Ollama" in s.problem[0] and saved()["model"] != "other:1b", "an Ollama that's too old is explained, and the old model stays")
MODE["pull"] = "cut"
_, s = go("fresh", model="other:1b")
check(s.finished and GOT.count(("pull", "other:1b")) == 2, "a model download that's cut off is asked for again")
MODE["slow"] = True
_, s = go("stop", before=lambda s, w: threading.Timer(0.3, s.halt.set).start())
check(not s.finished and not s.problem and s.step == "hear", "Stop stops it")
MODE.clear()
MODE["pull"] = "ok"

print("Ollama")
state = {"exe": None, "up": False, "busy": set()}
ts._ollama_exe = lambda: state["exe"]
ts._is_ollama = lambda p: state["up"] == str(p)
ts._busy = lambda p: str(p) in state["busy"]
kept, ran = [], []
ts.Setup._keep_port = lambda self, p: kept.append(p)


def install(self, path, env):
    ran.append((open(path, "rb").read() == SITE["/OllamaSetup.exe"], env["OLLAMA_HOST"]))
    state.update(exe="ollama.exe", up=env["OLLAMA_HOST"].rsplit(":", 1)[1])
    return 0


ts.Setup._install = install
s = ts.Setup(app, VOICE, "new:4b")
s._next("ollama")
got = s._ollama(saved(), where)
check(got == port and ran == [(True, f"127.0.0.1:{port}")] and not kept and not os.path.exists(os.path.join(where, "OllamaSetup.exe")), "it's installed once its file is checked, and the installer is cleaned up")
state.update(exe=None, up=False, busy={port})
ran.clear()
got = s._ollama(saved(), where)
check(got == "11435" and kept == ["11435"] and ran[0][1] == "127.0.0.1:11435", "with its usual port taken by another program, it gets a free one")
state.update(exe="ollama.exe", up=False, busy=set())
ran.clear()
ts.Setup._start_ollama = lambda self, env: state.update(up=port)
s.halt.wait = lambda t=None: False
check(s._ollama(saved(), where) == port and not ran, "installed but not running: it's only started")
state.update(up=False)
ts.Setup._start_ollama = lambda self, env: None
try:
    s._ollama(saved(), where)
    check(False, "one that never starts is said so")
except ts.Stop as e:
    check("didn't start" in e.args[0], "one that never starts is said so")
state.update(up=port)

print("The page")
p = c.get("/talk").get_data(as_text=True)
check("Configure Dispatch</button>" in p and "American man, Joe" in p and "gemma4:12b" in p, "the button, the voices and the models")
check(not re.search(r'name="pick_(voice|model)"[^>]*checked', p) and 'name="pick_model"' in p, "nothing is picked for the driver")
started = []
ts.Setup.start = lambda self: started.append((self.voice, self.model))
post("/talk", {"action": "setup", "pick_model": "gemma4:12b"})
post("/talk", {"action": "setup", "pick_voice": VOICE})
post("/talk", {"action": "setup", "pick_voice": VOICE, "pick_model": "evil/model"})
post("/talk", {"action": "setup", "pick_voice": "../../x", "pick_model": "gemma4:12b"})
check(not started, "both must be picked, and only from the lists")
post("/talk", {"action": "setup", "pick_voice": VOICE, "pick_model": "gemma4:12b"})
check(started == [(VOICE, "gemma4:12b")], "then it starts with exactly those")
ts._now[0].problem = ("Drive {0} needs {1} GB free, and it has {2} GB.", "C:", "9", "3")
check(c.get("/talk/setup").get_json()["problem"] == "Drive C: needs 9 GB free, and it has 3 GB.", "a problem is told in plain words")
away = {"REMOTE_ADDR": "192.168.1.50"}
check(c.get("/talk/setup", environ_base=away).status_code == 403 and "Configure Dispatch" not in c.get("/talk", environ_base=away).get_data(as_text=True), "nobody on the network sees it")
with c.session_transaction() as z:
    tok = z["csrf"]
started.clear()
check(c.post("/talk", data={"csrf": tok, "action": "setup", "pick_voice": VOICE, "pick_model": "gemma4:12b"}, environ_base=away).status_code == 403 and not started, "or can start it")
b, _ = client(app)
check(b.get("/talk/setup").status_code in (302, 401), "signed out: nothing")
web.shutdown()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(bool(FAILS))
