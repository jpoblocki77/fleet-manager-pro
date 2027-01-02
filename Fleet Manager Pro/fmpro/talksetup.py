"""The setup button on the Talk to Dispatch page: gets the free programs it needs and puts them in place.

The driver picks the voice and the AI model; nothing is picked for them. Every file comes straight from the people who
make it, is pinned to one exact version, and is thrown away unless its SHA-256 matches. What's already on the PC is
used, not fetched again, and a download that was cut off carries on where it stopped.

  whisper.cpp + its speech model    into the voice tools folder
  Piper + the chosen voice          into the voice tools folder
  Ollama                            its own installer, for this Windows user (no administrator needed)
  the AI model                      fetched by Ollama itself, which checks it"""
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess  # nosec B404  # Ollama's installer and programs, fixed command lines
import threading
import time
import urllib.error
import urllib.request
import zipfile

from . import db, talk

log = logging.getLogger("fmpro.talk")

_WHISPER = "https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/"
_PIPER = "https://huggingface.co/rhasspy/piper-voices/resolve/8d2c956a41f53fda9e69322732b123196795ab29/"
FILES = {  # what: (address, bytes, SHA-256)
    "hear": ("https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip", 9168428,
             "ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b"),
    "words": (_WHISPER + "ggml-small.en.bin", 487614201, "c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d"),
    "piper": ("https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_windows_amd64.zip", 22477236,
              "f3c58906402b24f3a96d92145f58acba6d86c9b5db896d207f78dc80811efcea"),
    "ollama": ("https://github.com/ollama/ollama/releases/download/v0.40.26/OllamaSetup.exe", 2109369192,
               "c9863bd8abebee1edc956b10513ee80e553e8a9e23c23b3b2ba342e9d4ffcd66"),
}
VOICES = {  # name: (who it sounds like, bytes, SHA-256, bytes of its .json, SHA-256 of that)
    "en_US-joe-medium": ("American man, Joe", 63221984, "abf4b998e34045cbd00eaf050de2de620f81ded6eb8b85a24b022a1c2b3f08d2",
                         6284, "9b91a652090ffa8a49e36569afa9acc8ead2b3a22a950e8e6ca11914f3e85d56"),
    "en_US-norman-medium": ("American man, Norman", 63531379, "b9739443232a80a59c7d18810dd856899bf16a7964725f5ab81ea49b1351cb71",
                            4968, "6c2db7f558a4a8deb9fe822583c1c5105f6c4e834dd0f9de8ad17a888ee9fe1d"),
    "en_US-john-medium": ("American man, John", 63531379, "789c6c875726e627ddee93d51d8727859abe9c091c3d141591f4b83c2072e988",
                          4965, "af60f177b6b550f3d7a302720c0fb89e7f94a82b5dca464775ef63b1c69ba09a"),
    "en_US-ryan-high": ("American man, Ryan (personal use only)", 120786792, "b3990d7606e183ec8dbfba70a4607074f162de1a0c412e0180d1ff60bb154eca",
                        4166, "c6d3b98f08315cb4bebf0d49d50fc4ff491b503c64b940cd3d5ca28543b48011"),
    "en_US-kristin-medium": ("American woman, Kristin", 63531379, "5849957f929cbf720c258f8458692d6103fff2f0e3d3b19c8259474bb06a18d4",
                             4968, "5681426d4aead22195de70531eeeeddb46493cfaffc5764b2ea3db73428b651c"),
    "en_GB-cori-high": ("British woman, Cori", 114219352, "470b4dd634c98f8a4850d7626ffc3dfc90774628eeef6605a6dd8f88f30a5903",
                        4963, "9e7fb5b5671612c22f3c81cbe46c1ae87b031a4632bcb509e499dad6f1e2adec"),
    "en_GB-alba-medium": ("Scottish woman, Alba", 63221984, "1f9da809b6da1ef4190bb5dd6cce4f4af803274539e9cf9e0693085150bac3d7",
                          6295, "ed4b1f015a8aae5eb26d4bdeed7b712c660f5698a0dd954aa6df9c8be60b900b"),
}
MODELS = {  # name: (download in bytes, graphics memory in GB a card should have to run it beside the game)
    "gemma4:12b": (8_020_000_000, 14),
    "qwen3.5:9b": (6_550_000_000, 11),
    "qwen3.5:4b": (3_320_000_000, 8),
    "qwen3.5:2b": (2_680_000_000, 6),
}
STEPS = ("hear", "words", "piper", "voice", "ollama", "model", "test")
ROOM = {"ollama": 6_000_000_000}                 # what it takes up once installed, on top of the download
SPARE = 2_000_000_000
WINDOWS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Stop(Exception):
    """Setup can't go on. args: the message for the page, then what goes in its {0}, {1}."""


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------------------------------------ what this PC has
def home():
    """Where new voice tools go when no folder was chosen."""
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Fleet Manager Pro Voice")


def folder(c):
    return c["folder"] if c["folder"] and os.path.isdir(c["folder"]) else home()


def card_gb():
    """The graphics card's memory in GB (the biggest card's), or None when Windows doesn't say."""
    best = 0
    try:
        import winreg
        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        for i in range(16):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{base}\\{i:04d}") as k:
                    n = winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")[0]
                best = max(best, n if isinstance(n, int) else int.from_bytes(n, "little"))
            except (OSError, TypeError):
                continue
    except ImportError:
        return None
    return round(best / 1024 ** 3) or None


def suits(gb):
    """The largest model on the list this card has room for beside the game, or None."""
    return next((m for m, (_size, need) in MODELS.items() if gb and gb >= need), None)


def _piper_exe(where):
    for d in talk._piper_places(where):
        for p in glob.glob(os.path.join(glob.escape(d), "**", "piper.exe"), recursive=True):
            return p
    return None


def _voices(where):
    return {os.path.basename(p)[:-5] for d in talk._piper_places(where)
            for p in glob.glob(os.path.join(glob.escape(d), "**", "*.onnx"), recursive=True) if os.path.isfile(p + ".json")}


def _ollama_exe():
    p = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe")
    return p if os.path.isfile(p) else shutil.which("ollama")


def _is_ollama(port):
    try:
        with talk._opener.open(f"http://127.0.0.1:{int(port)}/api/version", timeout=2) as r:  # nosec B310
            return "version" in json.loads(r.read())
    except (OSError, ValueError, TypeError):
        return False


def _busy(port):
    try:
        socket.create_connection(("127.0.0.1", int(port)), timeout=1).close()
        return True
    except OSError:
        return False


def _port(c):
    """The port Ollama answers on, or None."""
    return next((str(p) for p in dict.fromkeys((c["port"], talk.ollama_port())) if _is_ollama(p)), None)


def choices(c):
    """What the page offers: every voice and model on the list, plus what's already here."""
    where = folder(c)
    have_v, gb = _voices(where), card_gb()
    port = _port(c)
    have_m = (talk.models(dict(c, port=port)) if port else None) or []
    exe, words = talk.tools(where)
    base = sum(FILES[k][1] for k, there in (("hear", exe), ("words", words), ("ollama", port or _ollama_exe())) if not there)
    extra = 0 if _piper_exe(where) else FILES["piper"][1]
    return {"card": gb, "suits": suits(gb), "base": base, "folder": where,
            "voices": [{"name": n, "says": v[0], "size": 0 if n in have_v else v[1] + extra, "have": n in have_v} for n, v in VOICES.items()]
            + [{"name": n, "says": "", "size": extra, "have": True} for n in sorted(have_v - set(VOICES))],
            "models": [{"name": n, "need": need, "size": 0 if n in have_m else size, "have": n in have_m} for n, (size, need) in MODELS.items()]
            + [{"name": n, "need": None, "size": 0, "have": True} for n in have_m if n not in MODELS],
            "ready": bool(exe and words and have_m)}


# ------------------------------------------------------------------------------------------------ the work
class Setup(threading.Thread):
    TRIES, WAIT = 6, 3

    def __init__(self, app, voice, model):
        super().__init__(daemon=True, name="talk-setup")
        self.app, self.voice, self.model = app, voice, model
        self.halt = threading.Event()
        self.step, self.done, self.total = STEPS[0], 0, 0
        self.passed, self.problem, self.finished = [], None, False

    def run(self):
        try:
            with self.app.app_context():
                c = talk.cfg()
            self._work(c)
            self.finished = True
            log.info("dispatch setup finished: voice %s, model %s", self.voice, self.model)
        except Cancelled:
            log.info("dispatch setup stopped by the driver at: %s", self.step)
        except Stop as e:
            self.problem = e.args
            log.warning("dispatch setup stopped at %s: %s", self.step, e.args)
        except Exception:  # noqa: BLE001
            self.problem = ("Something went wrong. Press the button again to carry on where it stopped. The details are in the log.",)
            log.exception("dispatch setup failed at %s", self.step)

    def _next(self, step):
        if self.halt.is_set():
            raise Cancelled
        if self.step != step:
            self.passed.append(self.step)
        self.step, self.done, self.total = step, 0, 0

    def _work(self, c):
        where = folder(c)
        try:
            os.makedirs(where, exist_ok=True)
        except OSError as e:
            raise Stop("Can't write to this folder: {0}", where) from e
        exe, words = talk.tools(where)
        port = _port(c)
        piper = self.voice != "windows"
        self._room(where, exe, words, piper, port)
        if not exe:
            self._unzip(self._fetch(FILES["hear"], where), os.path.join(where, "whisper"))
        self._next("words")
        if not words:
            self._fetch(FILES["words"], where)
        self._next("piper")
        if piper and not _piper_exe(where):
            self._unzip(self._fetch(FILES["piper"], where), os.path.join(where, "piper"))
        self._next("voice")
        if piper and self.voice not in _voices(where):
            lang, name, quality = self.voice.split("-")
            _who, size, sha, jsize, jsha = VOICES[self.voice]
            at = f"{_PIPER}{lang[:2]}/{lang}/{name}/{quality}/{self.voice}.onnx"
            self._fetch((at, size, sha), where)
            self._fetch((at + ".json", jsize, jsha), where)          # last: a voice counts only once it's complete
        self._next("ollama")
        port = port or self._ollama(c, where)
        self._next("model")
        if self.model not in (talk.models(dict(c, port=port)) or []):
            self._pull(port)
        self._next("test")
        self._finish(c, where, port)
        self.passed.append("test")

    def _room(self, where, exe, words, piper, port):
        """Enough free space? Asked before the first byte, per drive."""
        need = {}

        def add(path, n):
            d = os.path.splitdrive(os.path.abspath(path))[0].upper() or "/"
            need.setdefault(d, [path, 0])[1] += n
        add(where, (0 if exe else 3 * FILES["hear"][1]) + (0 if words else FILES["words"][1])
            + (VOICES[self.voice][1] + 4 * FILES["piper"][1] if piper and self.voice in VOICES else 0))
        if not port and not _ollama_exe():
            add(where, FILES["ollama"][1])
            add(os.environ.get("LOCALAPPDATA") or where, ROOM["ollama"])
        if self.model in MODELS and self.model not in (talk.models({"port": port}) or [] if port else []):
            add(os.environ.get("OLLAMA_MODELS") or os.path.expanduser("~"), MODELS[self.model][0])
        for d, (path, n) in need.items():
            while not os.path.isdir(path):
                up = os.path.dirname(path)
                if up == path:
                    break
                path = up
            try:
                free = shutil.disk_usage(path).free
            except OSError:
                continue
            if n and free < n + SPARE:
                raise Stop("Drive {0} needs {1} GB free, and it has {2} GB.", d, f"{(n + SPARE) / 1e9:.0f}", f"{free / 1e9:.0f}")

    def _fetch(self, what, where):
        """Download one file into the folder, carrying on a part that's there. Returns its path once the SHA-256 is right."""
        url, size, sha = what
        path = os.path.join(where, url.rsplit("/", 1)[1])
        part = path + ".part"
        self.total = size
        if os.path.isfile(path) and os.path.getsize(path) == size and self._sha(path) == sha:
            return path
        tries = 0
        while True:
            have = os.path.getsize(part) if os.path.isfile(part) else 0
            if have > size:
                os.remove(part)
                have = 0
            self.done = have
            if have < size:
                try:
                    self._get(url, part, have)
                except urllib.error.HTTPError as e:
                    if e.code in (403, 404, 410):
                        raise Stop("The download isn't there any more: {0}", url) from e
                    log.info("download %s: %s", url, e)
                except OSError as e:                         # cut off, timed out, or the disk
                    if getattr(e, "errno", None) == 28:
                        raise Stop("The drive is full.") from e
                    log.info("download %s: %s", url, e)
                got = os.path.getsize(part) if os.path.isfile(part) else 0
                if got < size:
                    tries = 0 if got > have else tries + 1    # it moved: the line is only shaky
                    if tries >= self.TRIES:
                        raise Stop("The internet connection keeps failing. Press the button again to carry on where it stopped.")
                    if self.halt.wait(self.WAIT):
                        raise Cancelled
                    continue
            if self._sha(part) != sha:
                os.remove(part)
                raise Stop("The download arrived damaged and was thrown away. Press the button to try again.")
            os.replace(part, path)
            return path

    def _get(self, url, part, have):
        req = urllib.request.Request(url, headers={"User-Agent": "FleetManagerPro", **({"Range": f"bytes={have}-"} if have else {})})
        with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310  # fixed https addresses above
            more = have and r.status == 206
            self.done = have if more else 0
            with open(part, "ab" if more else "wb") as f:
                while self.done < self.total:
                    b = r.read(min(1 << 20, self.total - self.done))
                    if not b:
                        return
                    f.write(b)
                    self.done += len(b)
                    if self.halt.is_set():
                        raise Cancelled

    def _sha(self, path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while b := f.read(1 << 20):
                h.update(b)
                if self.halt.is_set():
                    raise Cancelled
        return h.hexdigest()

    def _unzip(self, path, to):
        """Unpack beside the target first, so a half-unpacked program is never taken for a whole one."""
        tmp = to + ".new"
        shutil.rmtree(tmp, ignore_errors=True)
        with zipfile.ZipFile(path) as z:
            z.extractall(tmp)
        os.makedirs(to, exist_ok=True)
        for n in os.listdir(tmp):
            if os.path.exists(os.path.join(to, n)):
                shutil.copytree(os.path.join(tmp, n), os.path.join(to, n), dirs_exist_ok=True) if os.path.isdir(os.path.join(tmp, n)) else shutil.copy2(os.path.join(tmp, n), to)
            else:
                os.replace(os.path.join(tmp, n), os.path.join(to, n))
        shutil.rmtree(tmp, ignore_errors=True)
        os.remove(path)

    def _ollama(self, c, where):
        """Install Ollama if it isn't here, start it, and return its port."""
        port = talk.ollama_port()
        if _busy(port):                                      # another program sits there (it isn't Ollama: that was asked first)
            port = next((str(p) for p in range(11435, 11460) if not _busy(p)), None)
            if not port:
                raise Stop("Ollama didn't start. Start it from the Windows Start menu, then press the button again.")
            self._keep_port(port)
        env = dict(os.environ, OLLAMA_HOST=f"127.0.0.1:{port}")
        if not _ollama_exe():
            setup = self._fetch(FILES["ollama"], where)
            self.done = self.total = 0                       # the page says "installing" while there's nothing to count
            code = self._install(setup, env)
            if not _ollama_exe():
                raise Stop("Ollama's installer didn't finish (code {0}). Run it yourself: {1}", code, setup)
            os.remove(setup)
        for start in (False, True):                          # the installer usually starts it
            if start:
                self._start_ollama(env)
            for _ in range(10 if not start else 45):
                if _is_ollama(port):
                    return port
                if self.halt.wait(1):
                    raise Cancelled
        raise Stop("Ollama didn't start. Start it from the Windows Start menu, then press the button again.")

    def _install(self, setup, env):
        return subprocess.run([setup, "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"], env=env, timeout=1800, check=False).returncode  # nosec B603  # its SHA-256 was just checked

    def _start_ollama(self, env):
        exe = _ollama_exe()
        app = os.path.join(os.path.dirname(exe), "ollama app.exe")
        subprocess.Popen([app] if os.path.isfile(app) else [exe, "serve"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # nosec B603
                         stderr=subprocess.DEVNULL, creationflags=WINDOWS)

    def _keep_port(self, port):
        """Ollama reads its port from this setting of the Windows user, now and after every restart."""
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "OLLAMA_HOST", 0, winreg.REG_SZ, f"127.0.0.1:{port}")
        log.info("Ollama's usual port is taken by another program: it gets %s", port)

    def _pull(self, port):
        tries, best = 0, 0
        while True:
            try:
                if self._pull_once(port):
                    return
            except (OSError, ValueError) as e:
                log.info("getting %s: %s", self.model, e)
            tries, best = (0 if self.done > best else tries + 1), max(best, self.done)
            if tries >= self.TRIES:
                raise Stop("The internet connection keeps failing. Press the button again to carry on where it stopped.")
            if self.halt.wait(self.WAIT):
                raise Cancelled

    def _pull_once(self, port):
        """Ollama fetches the model itself, keeps what it has, and checks it."""
        req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/api/pull", data=json.dumps({"model": self.model}).encode(),
                                     headers={"Content-Type": "application/json"})
        parts = {}
        with talk._opener.open(req, timeout=180) as r:  # nosec B310
            for line in r:
                if self.halt.is_set():
                    raise Cancelled                          # closing the connection stops Ollama's download too
                d = json.loads(line)
                if d.get("error"):
                    if re.search(r"newer version|requires.*version|upgrade", d["error"], re.I):
                        raise Stop("This AI model needs a newer Ollama. Update Ollama, then press the button again.")
                    if re.search(r"no space|not enough space", d["error"], re.I):
                        raise Stop("The drive is full.")
                    raise OSError(d["error"])
                if d.get("digest") and d.get("total"):
                    parts[d["digest"]] = (d.get("completed") or 0, d["total"])
                    self.done, self.total = (sum(x[i] for x in parts.values()) for i in (0, 1))
                    if self.model in MODELS:
                        self.total = max(self.total, MODELS[self.model][0])
                if d.get("status") == "success":
                    return True
        return False

    def _finish(self, c, where, port):
        """Prove that each piece works, then save the choices."""
        exe, words = talk.tools(where)
        ears = talk.Ears(exe, words)
        try:
            if not ears.ready(60):
                raise Stop("The speech-to-text program didn't start. Install Microsoft's free Visual C++ files, then press the button again: {0}", "https://aka.ms/vs/17/release/vc_redist.x64.exe")
        finally:
            ears.stop()
        new = dict(c, folder=where, port=port, model=self.model, voice=self.voice)
        if self.halt.is_set():
            raise Cancelled
        try:                                                 # the first load can take minutes from a slow drive
            talk._post(f"http://127.0.0.1:{int(port)}/api/generate", json.dumps({"model": self.model, "keep_alive": "5m", "options": {"num_ctx": talk.CTX}}).encode(), timeout=600)
            talk.ask_ai("Say hello in one short sentence.", new, talk.NO_GAME, "the driver", "the company")
        except (talk.NoAnswer, OSError, ValueError) as e:
            raise Stop("The AI model didn't answer. Pick a smaller one, or restart the PC and press the button again.") from e
        with self.app.app_context():
            on = db.setting("talk_on", "0") == "1"
            if on:
                talk.stop()
                if (c["model"], c["port"]) != (self.model, port):
                    talk.unload(c)
            talk.save(folder=where, port=port, model=self.model, voice=self.voice)
            if on:
                talk.start(self.app)
        talk.try_voice(new)


_now, _lock = [None], threading.Lock()


def start(app, voice, model):
    """Begin. Returns why not, or ""."""
    with _lock:
        if _now[0] and _now[0].is_alive():
            return "Setup is already running."
        with app.app_context():
            ch = choices(talk.cfg())
        if voice != "windows" and voice not in {v["name"] for v in ch["voices"]}:
            return "Pick a voice first."
        if model not in {m["name"] for m in ch["models"]}:
            return "Pick an AI model first."
        _now[0] = Setup(app, voice, model)
        _now[0].start()
        return ""


def cancel():
    if _now[0]:
        _now[0].halt.set()


def status():
    s = _now[0]
    if not s:
        return {"running": False, "step": "", "passed": [], "done": 0, "total": 0, "problem": None, "finished": False, "stopped": False}
    return {"running": s.is_alive(), "step": s.step, "passed": list(s.passed), "done": s.done, "total": s.total,
            "problem": s.problem, "finished": s.finished, "stopped": s.halt.is_set() and not s.finished}
