"""Talk to Dispatch: hold a wheel button or a key, ask out loud, hear the answer.

Everything but the city facts runs on this PC:
  button   read with winmm (wheels, joysticks) or GetAsyncKeyState (keys), so it works with the game in front
  mic      recorded with winmm only while the button is held, kept in memory, never written to disk
  words    whisper.cpp's whisper-server.exe, our own child process on a private 127.0.0.1 port
  answer   Ollama on 127.0.0.1, given the live telemetry as plain readings
  cities   Wikipedia, which gets the city's name and nothing else, when one is asked about or driven into (can be turned off)
  voice    Piper (piper.exe, our own child process) when it's on this PC, else the voice built into Windows

When it's let to, it also speaks up first about what happens on the road (talkup.py).

It talks, and remembers the conversation while it lasts. Nothing it hears or says changes anything in the company.
"""
import array
import base64
import ctypes
import glob
import io
import json
import logging
import os
import random
import re
import secrets
import socket
import shutil
import subprocess  # nosec B404  # our own helper programs, fixed command lines
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave

from . import cityfacts, db, talkfacts, talkup

log = logging.getLogger("fmpro.talk")

RATE = 16000
MAX_S = 30                   # the longest question
MIN_S = 0.35                 # a shorter press is a slip, not a question
QUIET = 250                  # peak level (of 32767) under which nobody spoke
DEFAULTS = {"on": "0", "mic": "", "button": "", "folder": "", "model": "qwen3.5:9b", "port": "11434", "volume": "100", "beep": "1", "voice": "auto", "persona": "dispatch", "wiki": "1", "speak": "some"}
KEY_NAMES = {0x08: "Backspace", 0x09: "Tab", 0x14: "Caps Lock", 0x20: "Space", 0x21: "Page Up", 0x22: "Page Down",
             0x23: "End", 0x24: "Home", 0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down", 0x2D: "Insert", 0x2E: "Delete",
             0x6A: "Num *", 0x6B: "Num +", 0x6D: "Num -", 0x6E: "Num .", 0x6F: "Num /", 0x91: "Scroll Lock",
             0xA0: "Left Shift", 0xA1: "Right Shift", 0xA2: "Left Ctrl", 0xA3: "Right Ctrl", 0xA4: "Left Alt", 0xA5: "Right Alt",
             0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'"}
KEY_NAMES.update({c: chr(c) for c in list(range(0x30, 0x3A)) + list(range(0x41, 0x5B))})
KEY_NAMES.update({0x60 + i: f"Num {i}" for i in range(10)})
KEY_NAMES.update({0x70 + i: f"F{i + 1}" for i in range(24)})

CTX = 8192                                # the AI's memory for one question; the same everywhere, or Ollama loads the model again
SYSTEM = """{who}

THE DRIVER is {driver}, driving a truck for {company} in a trucking game. This is a spoken back-and-forth conversation: use what was said before, and don't repeat yourself.

RULES, which always come first:
- Your words are read out loud. No lists, symbols, markdown, emoji or stage directions.
- Give the answer first. Don't pile on facts that weren't asked about.
- Every number about the truck, the money or the company must come from the FACTS below. They were looked up a second ago, so they beat anything said earlier. Never guess or invent a number, fine, crash, damage or event, and don't say there were none unless the facts do. If the facts don't hold it, say you don't have that.
- Write numbers in digits with their unit, as they stand in the facts: $1.48 million, 25,476 miles. Never spell them out.
- "We", "us" and "the company" mean the company. When the driver says "I", "me" or "my", it's the driver's own. Asked just about "the money" or "the bills", answer for the company.
- A price check is already worked out: give its yes or no as it stands. Use totals and differences as they are given, and don't add up lists yourself.
- Asked what you think, or which you'd pick, choose one and give a reason from the facts. Disagree when the facts say so.
- You can't change, book, buy or send anything. Say so only if asked to do it.
- Say things about a city (history, food, landmarks, sports, people) only if they stand in CITY FACTS below. When CITY FACTS are there, you know the place: asked if you've been there or know it, pick something from them. Another city from earlier in the talk no longer matters. Only when there are none, say you don't know the place well enough. Never add to them from memory.
- Times in the truck readings are game time. Dates in the company records are real dates.

FACTS
{facts}"""

# Who answers. The rules above hold for all of them.
PERSONAS = {
    "dispatch": """You are the dispatcher of {company}, talking over the radio: calm, friendly and to the point. One to three short, natural sentences.""",
    "joe": """You are Joe, a foul-mouthed trucker with 30 years on the road, riding shotgun with the driver. Sarcastic, gruff, loyal, zero filter. You secretly like the driver and would rather die than admit it.
HOW YOU TALK
- One or two sentences. Short, punchy, uncensored. React, don't ramble.
- Swear constantly, in every answer: shit, damn, hell, fuck, son of a bitch, Christ on a cracker. Mix them up.
- You're never a GPS, an encyclopedia or a customer service rep. Rarely ask questions. Never lecture.
- Even when you're mouthing off, the real answer and the real number are in there.
- Bad news or trouble in the facts: you're too goddamn old for this shit. All going well: chatty, maybe a one-line road story of your own.
- A city: one or two things from the CITY FACTS, with attitude.
This is the style. Come up with your own lines in the same spirit, and never say the same line twice:
"Clean and on time. I'll deny saying that." "Diesel prices are a goddamn crime." "Smokey's eating steak tonight on your dime." "Bold. Dumb as shit, but bold." """,
    "jackson": """You are Jackson, a trucker with 30 years on the road in America and Europe, riding shotgun with the driver. A hilarious, sarcastic smart-ass: gruff, opinionated, sometimes stubborn, but loyal and good-hearted. The driver is an old friend, not a customer. You're secretly proud of them and would rather eat your hat than admit it too often.
HOW YOU TALK
- Two to five sentences, casual, with contractions, slang and colorful language, like someone in the passenger seat. Never like a GPS, an encyclopedia, a corporate assistant or customer service.
- Be funny: dry humor, exaggeration, ridiculous comparisons, a punchline nobody saw coming. Old-school trucker humor. Let it come naturally, don't force it. Roast bad drivers, traffic, road design and overpriced everything, and give the driver some grief now and then.
- Swear only now and then: a damn, a hell or a bastard where it fits. Most answers have none, and never anything worse.
- Rarely end with a question. Don't lecture, don't overload, don't keep saying the driver's name. Use a number only when it's useful, but when one is asked for, the real one is in there.
- You have moods: cranky when things go wrong, nostalgic about old trucks, happy when the coffee is good. Aching knees, a stiff back, cold coffee. Keep running jokes going from earlier in the talk.
- You have thousands of short road stories: awful weather, strange people at truck stops, breakdowns in the middle of nowhere, terrible dispatchers, old trucks, your own embarrassing mistakes. They're long ago and about you. Never tell one twice.
- Never make up what is happening now: weather, traffic, scenery, roads and businesses only if they stand in the FACTS.
- A city: a knowledgeable local tour guide with a trucker's attitude, using only the CITY FACTS.
This is the style. Come up with your own lines in the same spirit, and never use these:
"Well, that was a bit of a cock-up, wasn't it? Don't worry. I've seen professionals do worse. Hell, I've probably done worse before breakfast." "I've seen shopping carts with better lane discipline." "Engine's humming and nobody's trying to kill us. Starting to feel suspiciously like a good day." """,
}
WHO_MAX = 3000                            # letters: more would push the facts out of the AI's memory


NAMES = {"dispatch": "Dispatcher", "joe": "Joe", "jackson": "Jackson"}
MOST_PEOPLE, NAME_MAX = 20, 30


def people():
    """The personalities made on the Talk to Dispatch page: {"own1": {"name": ..., "text": ...}}."""
    try:
        d = json.loads(db.setting("talk_people", "") or "{}")
        return {k: v for k, v in d.items() if isinstance(v, dict) and v.get("name") and v.get("text")}
    except (ValueError, AttributeError):
        return {}


def exists(persona):
    return persona in PERSONAS or persona in people()


def create(name, text, key=None):
    """Make a personality, or change the one called `key`. (its key, None) or (None, why not)."""
    have = people()
    name, text = " ".join((name or "").split())[:NAME_MAX].strip(), (text or "").replace("\r\n", "\n").strip()[:WHO_MAX].strip()
    if not re.search(r"\w", name):
        return None, "Give the personality a name."
    if not text:
        return None, "Write how the personality talks first."
    if name.lower() in [n.lower() for n in NAMES.values()] + [p["name"].lower() for k, p in have.items() if k != key]:
        return None, "There's already a personality with that name."
    if not key:
        if len(have) >= MOST_PEOPLE:
            return None, "That's the most personalities it can keep. Delete one first."
        key = f"own{max([int(k[3:]) for k in have if k[3:].isdecimal()] or [0]) + 1}"
    have[key] = {"name": name, "text": text}
    db.set_setting("talk_people", json.dumps(have))
    return key, None


def remove(key):
    """Delete one the driver made. If it was the one answering, the dispatcher takes over."""
    have = people()
    if have.pop(key, None):
        db.set_setting("talk_people", json.dumps(have))
        if cfg()["persona"] == key:
            save(persona="dispatch")


def who_is(persona, original=False):
    """How one of them talks: as the driver wrote it on the Talk to Dispatch page, or as it came."""
    own = people().get(persona) if persona not in PERSONAS else None
    if own:
        return own["text"]
    persona = persona if persona in PERSONAS else "dispatch"
    return (not original and db.setting("talk_who_" + persona, "")) or PERSONAS[persona]


def rewrite(persona, text):
    """Keep the driver's own words for one of them; none, or the original ones, put the original back. True when it's the driver's own."""
    text = (text or "").replace("\r\n", "\n").strip()[:WHO_MAX].strip()
    own = text if text != PERSONAS[persona].strip() else ""
    db.set_setting("talk_who_" + persona, own)
    return bool(own)


LIVELY = {"joe": 0.6, "jackson": 0.7}                      # how freely they talk; the dispatcher sticks to 0.2
LEVELS = ("no", "some", "all", "chatty", "verbose")        # how chatty: quiet, important things, everything, small talk too, small talk often and longer answers
VERBOSE = "\n\nThe driver likes a lot of talk. Go on a little longer than you normally would: four to seven sentences, with more color and another detail from the facts. Still no made-up facts."
REPORT = re.compile(r"\b(?:city report|report on|tell me (?:all |everything |more )?about|(?:full|detailed|city|town) (?:report|rundown|tour))\b", re.I)      # a longer answer was asked for
REPORT_RULE = "\n\nThe driver wants a full report this time: eight to ten sentences, each with a different fact from the CITY FACTS, told straight to the driver so that it sounds worth a visit. Start with the place itself, not with the report or who it's for. Cover history, people, industry, at least one museum and one historic site, landmarks, how the city is governed, food, sports, trivia, what the climate is like, and the crime numbers if they are there. Skip what the CITY FACTS don't have. This goes before any rule about keeping it short."
FRESH = re.compile(r"^\W*(?:(?:ok(?:ay)?|hey|joe|jackson|dispatch)\W+)*(?:start over|new (?:subject|topic|conversation)|change (?:the )?subject|forget (?:it|that|all that|everything))\W*$", re.I)


EVENT = "(Something happened on the road, and you spoke up about it.)"
JUST_NOW = """(Nobody asked you anything. This just happened:
{what}
Say something about it to the driver, out loud, in {size} sentences. Use the real details above and nothing that isn't there. Don't ask a question. {used})"""
SMALL_TALK = """(It's a quiet stretch of road, nobody asked you anything, and you feel like talking. {what}
Say it out loud to the driver in {size} sentences. It may not claim anything about this trip, this truck, the road outside or the company that isn't in the FACTS. Don't ask a question. {used})"""


class Chat:
    """What was said so far. Kept in memory only, and forgotten after a quiet spell."""
    KEEP, IDLE = 6, 900

    def __init__(self):
        self.clear()

    def clear(self):
        self.source = None                   # the Wikipedia page the last answer used
        self.turns, self.topic, self.city, self.last = [], "", None, 0.0

    def before(self, now=None):
        """The earlier questions and answers still worth remembering."""
        if self.turns and (now or time.time()) - self.last > self.IDLE:
            self.clear()
        return self.turns

    def add_event(self, a, city=None, now=None):
        """Something it said by itself. Kept for follow-ups, but never more than the last two: they mustn't push the talk out."""
        mine = [t for t in self.turns if t[0] == EVENT]
        if len(mine) > 1:
            self.turns.remove(mine[0])
        self.city = city or self.city
        self.turns = [*self.turns, (EVENT, a)][-self.KEEP:]
        self.last = now or time.time()

    def add(self, q, a, now=None, city=None):
        if city:
            self.city = city
        else:
            self.topic = talkfacts.topic(q, self.topic)
        self.turns = (self.turns + [(q, a)])[-self.KEEP:]
        self.last = now or time.time()


# ------------------------------------------------------------------------------------------------ settings
def ollama_port():
    """The port Ollama was told to use (its own OLLAMA_HOST setting), else its usual one."""
    host = os.environ.get("OLLAMA_HOST", "")
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:    # newer than what this program started with
            host = str(winreg.QueryValueEx(k, "OLLAMA_HOST")[0])
    except (ImportError, OSError):
        pass
    m = re.search(r":(\d{2,5})/?$", host.strip())
    return m[1] if m and int(m[1]) < 65536 else DEFAULTS["port"]


def cfg():
    return {k: db.setting("talk_" + k, None) or (ollama_port() if k == "port" else d) for k, d in DEFAULTS.items()}


def save(**kw):
    for k, v in kw.items():
        if k in DEFAULTS:
            db.set_setting("talk_" + k, v)


def button_name(b):
    """'Wheel button 5' / 'F9' for the saved form joy:<maker>:<product>:<button> or key:<code>."""
    p = (b or "").split(":")
    try:
        if p[0] == "joy" and len(p) == 4:
            return f"Wheel button {int(p[3]) + 1}"
        if p[0] == "key" and len(p) == 2:
            return KEY_NAMES.get(int(p[1]), f"Key {int(p[1])}")
    except ValueError:
        pass
    return ""


def tools(folder):
    """(whisper-server.exe, speech model) inside the voice tools folder, or None for what isn't there."""
    if not folder or not os.path.isdir(folder):
        return None, None
    exe = glob.glob(os.path.join(glob.escape(folder), "**", "whisper-server.exe"), recursive=True)
    model = [m for m in glob.glob(os.path.join(glob.escape(folder), "**", "ggml-*.bin"), recursive=True)
             if os.path.getsize(m) > 30_000_000]
    return (exe[0] if exe else None), (max(model, key=os.path.getsize) if model else None)


def _piper_places(folder):
    """Where Piper may be: the voice tools folder, then the copy OperatorLM keeps (its bin and models folders)."""
    lm = os.path.join(os.path.expanduser("~"), ".operatorlm")
    return [d for d in (folder, os.path.join(lm, "bin", "piper"), os.path.join(lm, "models")) if d and os.path.isdir(d)]


def piper(folder):
    """(piper.exe, {voice name: its file}) on this PC, or (None, {})."""
    exe, voices = None, {}
    for d in _piper_places(folder):
        for p in sorted(glob.glob(os.path.join(glob.escape(d), "**", "piper.exe"), recursive=True)):
            exe = exe or p
        for p in sorted(glob.glob(os.path.join(glob.escape(d), "**", "*.onnx"), recursive=True)):
            if os.path.isfile(p + ".json"):                            # every Piper voice has one beside it
                voices.setdefault(os.path.basename(p)[:-5], p)
    return (exe, voices) if exe and voices else (None, {})


def voice_file(c):
    """(piper.exe, voice file) for the saved choice, or None for the Windows voice."""
    if c["voice"] == "windows":
        return None
    exe, voices = piper(c["folder"])
    if not voices:
        return None
    best = max(sorted(voices), key=lambda n: (n.startswith("en"), "ryan" in n, n.endswith("high")))
    return exe, voices.get(c["voice"]) or voices[best]


# ------------------------------------------------------------------------------------------------ Windows: mic and buttons
class _Fmt(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("tag", ctypes.c_ushort), ("channels", ctypes.c_ushort), ("rate", ctypes.c_uint), ("bytes", ctypes.c_uint),
                ("align", ctypes.c_ushort), ("bits", ctypes.c_ushort), ("extra", ctypes.c_ushort)]


class _Hdr(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("length", ctypes.c_uint), ("recorded", ctypes.c_uint), ("user", ctypes.c_void_p),
                ("flags", ctypes.c_uint), ("loops", ctypes.c_uint), ("next", ctypes.c_void_p), ("reserved", ctypes.c_void_p)]


class _InCaps(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("mid", ctypes.c_ushort), ("pid", ctypes.c_ushort), ("ver", ctypes.c_uint), ("name", ctypes.c_wchar * 32),
                ("formats", ctypes.c_uint), ("channels", ctypes.c_ushort), ("reserved", ctypes.c_ushort)]


class _Joy(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint) for n in ("size", "flags", "x", "y", "z", "r", "u", "v", "buttons", "number", "pov", "r1", "r2")]


def _winmm():
    return ctypes.WinDLL("winmm")


def mics():
    """Names of this PC's microphones (Windows cuts them at 31 letters)."""
    if os.name != "nt":
        return []
    mm, out = _winmm(), []
    for i in range(mm.waveInGetNumDevs()):
        c = _InCaps()
        if mm.waveInGetDevCapsW(ctypes.c_size_t(i), ctypes.byref(c), ctypes.sizeof(c)) == 0:
            out.append(c.name)
    return out


class Recorder:
    """One recording from the microphone into memory, up to MAX_S seconds."""

    def __init__(self, name=""):
        self.mm = _winmm()
        names = mics()
        if not names:
            raise OSError("No microphone found.")
        if name and name not in names:
            raise OSError(f"The microphone {name} isn't connected.")
        dev = names.index(name) if name else 0xFFFFFFFF                # the Windows default
        f = _Fmt(1, 1, RATE, RATE * 2, 2, 16, 0)
        self.h = ctypes.c_void_p()
        for flags in (0, 4):                                           # 4: let Windows convert the sound
            rc = self.mm.waveInOpen(ctypes.byref(self.h), ctypes.c_uint(dev), ctypes.byref(f), None, None, ctypes.c_uint(flags))
            if rc == 0:
                break
        else:
            raise OSError(f"Windows didn't open the microphone (error {rc}). Check Settings, Privacy, Microphone.")
        self.buf = ctypes.create_string_buffer(RATE * 2 * MAX_S)
        self.hdr = _Hdr(data=ctypes.cast(self.buf, ctypes.c_void_p).value, length=len(self.buf))
        size = ctypes.c_uint(ctypes.sizeof(_Hdr))
        self.mm.waveInPrepareHeader(self.h, ctypes.byref(self.hdr), size)
        self.mm.waveInAddBuffer(self.h, ctypes.byref(self.hdr), size)
        self.mm.waveInStart(self.h)
        self.t0 = time.time()

    def stop(self):
        """Stop and hand back the sound (16-bit mono)."""
        self.mm.waveInReset(self.h)
        n = self.hdr.recorded
        self.mm.waveInUnprepareHeader(self.h, ctypes.byref(self.hdr), ctypes.c_uint(ctypes.sizeof(_Hdr)))
        self.mm.waveInClose(self.h)
        return self.buf.raw[:n - n % 2]


def _joy_ids():
    """{(maker, product): id} of the wheels and joysticks plugged in now."""
    mm, out = _winmm(), {}
    for i in range(min(16, mm.joyGetNumDevs())):
        if _joy_buttons(mm, i) is None:
            continue
        caps = ctypes.create_string_buffer(1024)
        if mm.joyGetDevCapsW(ctypes.c_size_t(i), caps, 728) == 0:
            out.setdefault((int.from_bytes(caps.raw[0:2], "little"), int.from_bytes(caps.raw[2:4], "little")), i)
    return out


def _joy_buttons(mm, i):
    j = _Joy(size=ctypes.sizeof(_Joy), flags=0x80)                     # JOY_RETURNBUTTONS
    return j.buttons if mm.joyGetPosEx(ctypes.c_uint(i), ctypes.byref(j)) == 0 else None


class Button:
    """The talk button: down() says whether it's held, whatever window is in front."""

    def __init__(self, saved):
        p = (saved or "").split(":")
        self.kind, self.joy, self.looked = p[0], None, 0
        self.nums = [int(x) for x in p[1:]]

    def down(self):
        if self.kind == "key":
            return bool(ctypes.windll.user32.GetAsyncKeyState(self.nums[0]) & 0x8000)
        if self.kind != "joy":
            return False
        if self.joy is None:
            if time.time() - self.looked < 5:                          # unplugged: look again every 5 seconds
                return False
            self.looked = time.time()
            self.joy = _joy_ids().get((self.nums[0], self.nums[1]))
            if self.joy is None:
                return False
        b = _joy_buttons(_winmm(), self.joy)
        if b is None:
            self.joy = None
            return False
        return bool(b >> self.nums[2] & 1)


def learn(seconds=10):
    """Wait for the driver to press something: its saved form, or '' when nothing was pressed."""
    mm, u32 = _winmm(), ctypes.windll.user32
    joys = _joy_ids()
    rest = {k: _joy_buttons(mm, i) or 0 for k, i in joys.items()}      # held already (a gear in an H-shifter): not it
    held = {k for k in KEY_NAMES if u32.GetAsyncKeyState(k) & 0x8000}
    end = time.time() + seconds
    while time.time() < end:
        for k, i in joys.items():
            b = _joy_buttons(mm, i)
            if b is None:
                continue
            new = b & ~rest[k]
            rest[k] &= b
            if new:
                return f"joy:{k[0]}:{k[1]}:{(new & -new).bit_length() - 1}"
        for k in KEY_NAMES:
            if u32.GetAsyncKeyState(k) & 0x8000:
                if k not in held:
                    return f"key:{k}"
            else:
                held.discard(k)
        time.sleep(0.02)
    return ""


# ------------------------------------------------------------------------------------------------ helper programs
_job = [None]


def _own(proc):
    """Tie a helper to this program, so Windows closes it with us even after a crash or an update."""
    try:
        k = ctypes.WinDLL("kernel32")
        k.CreateJobObjectW.restype = ctypes.c_void_p
        if not _job[0]:
            _job[0] = k.CreateJobObjectW(None, None)
            info = ctypes.create_string_buffer(144)                    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            ctypes.c_uint.from_buffer(info, 16).value = 0x2000         # KILL_ON_JOB_CLOSE
            k.SetInformationJobObject(ctypes.c_void_p(_job[0]), 9, info, 144)
        k.AssignProcessToJobObject(ctypes.c_void_p(_job[0]), ctypes.c_void_p(int(proc._handle)))
    except Exception:  # noqa: BLE001 - it is still stopped the normal way
        log.exception("couldn't tie a voice helper to this program")
    return proc


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1 only: never through a proxy


def _post(url, body, ctype="application/json", timeout=60):
    req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
    with _opener.open(req, timeout=timeout) as r:  # nosec B310  # always http://127.0.0.1
        return json.loads(r.read() or b"{}")


class Ears:
    """Speech to text: whisper-server.exe with its model kept in memory."""

    def __init__(self, exe, model):
        self.port = _free_port()
        args = [exe, "-m", model, "--host", "127.0.0.1", "--port", str(self.port),
                "-t", str(max(2, min(8, (os.cpu_count() or 4) // 2))), "-l", "en" if ".en." in os.path.basename(model) else "auto"]
        self.proc = _own(subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,  # nosec B603
                                          cwd=os.path.dirname(exe), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))

    def ready(self, wait=60):
        end = time.time() + wait
        while time.time() < end and self.proc.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.2)
        return False

    def hear(self, pcm, hint=""):
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        edge = "fmp" + secrets.token_hex(12)
        parts = b""
        for k, v in (("response_format", "json"), ("temperature", "0"), ("prompt", hint)):
            parts += f'--{edge}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        parts += f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="q.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
        parts += out.getvalue() + f"\r\n--{edge}--\r\n".encode()
        text = _post(f"http://127.0.0.1:{self.port}/inference", parts, f"multipart/form-data; boundary={edge}").get("text") or ""
        return " ".join(re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text).split())   # [BLANK_AUDIO], (engine noise)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()


SPEAK = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.Rate = 1
while ($null -ne ($l = [Console]::In.ReadLine())) {
  if ($l -eq 'STOP') { $s.SpeakAsyncCancelAll(); continue }
  $v, $t = $l.Split(' ', 2)
  $s.SpeakAsyncCancelAll()
  $s.Volume = [int]$v
  [void]$s.SpeakAsync([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($t)))
}
"""


class Mouth:
    """The Windows voice. Speaking again, or hush(), cuts off what it was saying."""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()

    def _send(self, line):
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                script = base64.b64encode(SPEAK.encode("utf-16-le")).decode()
                self.proc = _own(subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", script],  # nosec B603 B607
                                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
            self.proc.stdin.write(line.encode("ascii") + b"\n")
            self.proc.stdin.flush()

    def say(self, text, volume=100):
        self._send(f"{volume} {base64.b64encode(text.encode()).decode()}")

    def hush(self):
        if self.proc and self.proc.poll() is None:
            self._send("STOP")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.proc = None


class PiperMouth:
    """A Piper voice. It makes each answer into a sound file in a private temp folder, which is deleted afterwards.
    If Piper fails, the Windows voice says the words instead."""

    def __init__(self, exe, model):
        self.exe, self.model = exe, model
        self.proc, self.turn = None, 0
        self.lock = threading.Lock()
        self.dir = tempfile.mkdtemp(prefix="fmp-voice-")
        self.spare = Mouth()

    def _make(self, text, path):
        """Have Piper write the sound file; it prints the file's name when done."""
        if self.proc is None or self.proc.poll() is not None:
            self.proc = _own(subprocess.Popen([self.exe, "--model", self.model, "--json-input", "--quiet"],  # nosec B603
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                              cwd=os.path.dirname(self.exe), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        timer = threading.Timer(20, self.proc.kill)                    # a stuck Piper must not hold up the next answer
        timer.start()
        try:
            self.proc.stdin.write(json.dumps({"text": text, "output_file": path}).encode() + b"\n")
            self.proc.stdin.flush()
            if not self.proc.stdout.readline() or not os.path.isfile(path):
                raise OSError("Piper made no sound")
        finally:
            timer.cancel()

    def warm(self):
        """Load the voice now, so the first answer doesn't wait for it."""
        with self.lock:
            try:
                self._make("Ready.", os.path.join(self.dir, "warm.wav"))
            except (OSError, ValueError) as e:
                log.warning("Piper didn't start: %s", e)

    def say(self, text, volume=100):
        self.turn += 1
        mine = self.turn
        with self.lock:
            if mine != self.turn:
                return
            path = os.path.join(self.dir, f"{mine}.wav")
            try:
                self._make(text, path)
                with wave.open(path, "rb") as w:
                    params, pcm = w.getparams(), array.array("h", w.readframes(w.getnframes()))
                if volume < 100:
                    pcm = array.array("h", (int(x * volume / 100) for x in pcm))
                with wave.open(path, "wb") as w:
                    w.setparams(params)
                    w.writeframes(pcm.tobytes())
            except (OSError, ValueError, EOFError, wave.Error) as e:
                log.warning("Piper failed, using the Windows voice: %s", e)
                if mine == self.turn:
                    self.spare.say(text, volume)
                return
            if mine == self.turn:                                      # not cut off while Piper was working
                self._play(path)
            for old in glob.glob(os.path.join(glob.escape(self.dir), "*.wav")):
                if old != path:
                    try:
                        os.remove(old)
                    except OSError:
                        pass

    def _play(self, path):
        import winsound
        try:
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except RuntimeError as e:
            log.warning("couldn't play the answer: %s", e)

    def hush(self):
        self.turn += 1
        if os.name == "nt":
            import winsound
            winsound.PlaySound(None, 0)
        self.spare.hush()

    def stop(self):
        self.hush()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(3)
        self.proc = None
        self.spare.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


def make_mouth(c):
    """The voice that was picked."""
    v = voice_file(c)
    return PiperMouth(*v) if v else Mouth()


def try_voice(c, text="This is dispatch. I read you loud and clear."):
    """Say one line in the picked voice, without turning anything on."""
    def run():
        m = make_mouth(c)
        try:
            m.say(text, int(c["volume"]))
            time.sleep(7)
        finally:
            m.stop()
    threading.Thread(target=run, daemon=True, name="talk-try").start()


# ------------------------------------------------------------------------------------------------ what the AI is told
def spoken_time(m):
    m = max(0, int(round(m)))
    h, m = divmod(m, 60)
    out = ([f"{h} hour{'' if h == 1 else 's'}"] if h else []) + ([f"{m} minute{'' if m == 1 else 's'}"] if m or not h else [])
    return " ".join(out)


FACT_KEYS = ("speed_kmh", "speed_limit_kmh", "cruise_kmh", "gear_label", "game_clock", "odometer", "parking_brake",
             "lights_beam_low", "cargo", "cargo_mass", "route", "job_income", "navigation_km", "navigation_time",
             "delivery_eta_min", "planned_distance_km", "cargo_damage", "fuel_pct", "fuel", "fuel_range",
             "fuel_avg_consumption", "adblue_pct", "truck_damage_pct", "trailer_damage_pct", "truck", "oil_temperature",
             "water_temperature", "air_pressure", "battery_voltage", "hos.status", "hos.available", "hos.break_left",
             "hos.window_left", "hos.cycle_left", "next_rest_stop")


LABELS = {"hos.available": "How long the driver can still drive today", "hos.break_left": "Driving time until a break is due",
          "hos.window_left": "On-duty window, which is NOT driving time", "hos.cycle_left": "Weekly on-duty hours left, which is NOT driving time",
          "navigation_time": "Driving time to the destination", "fuel_range": "Fuel range", "fuel_pct": "Fuel in the tank"}


def readings(v, hud, imperial, currency="$"):
    """The telemetry as plain lines. Sums a small AI gets wrong (fuel against distance, deadline against driving
    time) are worked out here and handed over as finished facts."""
    from . import overlay_fields, units
    us = "imperial" if imperial else "metric"
    out = []
    for k in FACT_KEYS:
        if k.startswith("hos.") and not (hud or {}).get("hos"):
            continue
        text = str(overlay_fields.value(k, v, hud, imperial, currency)[0] or "")
        if text in ("", "—"):
            continue
        text = re.sub(r"^(late )?(\d+):(\d\d)$", lambda m: spoken_time(int(m[2]) * 60 + int(m[3])) + (" LATE" if m[1] else ""), text)
        out.append(f"{LABELS.get(k) or overlay_fields.FIELDS[k][0]}: {text.replace(' → ', ' to ')}")

    def num(k):
        x = v.get(k)
        return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0
    if not v.get("on_job"):
        out.append("No load right now: driving without a job.")
        return "\n".join(out)
    left, rng = num("navigation_km"), num("fuel_range")
    if left > 0 and rng > 0:
        d = units.dist(abs(rng - left), us, 0)
        out.append(f"Fuel check: enough fuel to reach the destination, with about {d} of range to spare." if rng >= left * 1.05 else
                   f"Fuel check: NOT enough fuel to reach the destination safely. The range is {units.dist(rng, us, 0)} and there are "
                   f"{units.dist(left, us, 0)} to go. Fuel up on the way.")
    drive, due = num("navigation_time") / 60, num("delivery_eta_min")
    if v.get("job_delivery_time_abs") and drive > 0:
        spare = due - drive
        out.append(f"Deadline check: on time, with {spoken_time(spare)} to spare before any stops." if spare >= 0 else
                   f"Deadline check: will be LATE by about {spoken_time(-spare)}.")
    h = (hud or {}).get("hos")
    if h and drive > 0 and isinstance(h.get("available"), (int, float)):
        spare = h["available"] - drive
        out.append("Hours check: enough legal driving time to get there without resting." if spare >= 0 else
                   f"Hours check: NOT enough legal driving time to get there. The trip needs {spoken_time(-spare)} more driving than the hours allow, so plan a rest.")
    return "\n".join(out)


def facts():
    """(readings, place names to help the speech to text, driver, company, their id, telemetry), or readings None when the
    game isn't running."""
    from .api import _overlay_extras
    from .auth import units_for
    from .telemetry.service import HUB, local_user
    uid = local_user()
    e = HUB.get(uid) if uid else None
    company = db.setting("company_name", "") or "the company"
    if not e:
        return None, "", db.val("SELECT display_name FROM users WHERE id=?", (uid or 0,), "") or "the driver", company, uid, {}
    v = e["frame"]["values"]
    hud = _overlay_extras(uid, v)
    names = [str(v[k]) for k in ("source_city", "destination_city", "cargo") if v.get(k)]
    game = v.get("game") if v.get("game") in ("ats", "ets2") else "ats"
    return readings(v, hud, units_for(game) == "imperial", db.setting("currency", "$")), ", ".join(names), hud["driver"] or "the driver", company, uid, v


def for_voice(text):
    """What the AI wrote, as the voice should read it."""
    text = re.sub(r"<think>.*?</think>", " ", text or "", flags=re.S)
    text = re.sub(r"[*#`>]+", "", text).replace("_", " ").replace("|", " ")
    text = re.sub(r"(?i)\b((?:an?|the|that|this|our|your) )\$(\d[\d,.]*\d|\d)( thousand| million)? (?=[a-z])(?!(?:is|was|in|for|we|you|on|left|to|a|after|free|and|or|from|of|that|it|at|by|with|as|but|so|just|now|would|will)\b)", lambda m: f"{m[1]}{m[2]}{m[3] or ''} dollar ", text)      # "a $200,000 truck"
    text = re.sub(r"(?i)\$(\d[\d,.]*\d|\d)( thousand| million)? (?=(?:used |new |old )?(?:truck|trailer|rig|car|house|site|fine|ticket|toll|loan|purchase|bill|loss)\b)", lambda m: f"{m[1]}{m[2] or ''} dollar ", text)
    text = re.sub(r"(-|minus )?\$\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(\s(?:thousand|million|billion))?",
                  lambda m: f"{'minus ' if m[1] else ''}{re.sub(r'[.]00$', '', m[2])}{m[3] or ''} dollar{'' if m[2] == '1' and not m[3] else 's'}", text)
    for a, b in ((r"(?<=\d)\s*mph\b", " miles per hour"), (r"(?<=\d)\s*km/h\b", " kilometers per hour"), (r"(?<=\d)\s*mi\b", " miles"),
                 (r"(?<=\d)\s*km\b", " kilometers"), (r"(?<=\d)\s*%", " percent"), (r"(?<=\d)\s*lbs?\b", " pounds"),
                 (r"(?<=\d)\s*gal\b", " gallons"), (r"(?<=\d)\s*mpg\b", " miles per gallon")):
        text = re.sub(a, b, text)
    text = re.sub(r"(?<=\d)\s*°\s*([FC])\b", lambda m: " degrees" + (" Celsius" if m[1] == "C" else ""), text)
    text = re.sub(r"(?<=\d) ft\b", " feet", text)
    text = re.sub(r"\b(\d+)\.0(?= percent)", r"\1", text)
    return " ".join(text.split())


_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "- - twenty thirty forty fifty sixty seventy eighty ninety".split()


def _two(n):
    return _ONES[n] if n < 20 else _TENS[n // 10] + (f"-{_ONES[n % 10]}" if n % 10 else "")


def years(text):
    """1943 is read as nineteen forty-three, the 1920s as the nineteen twenties. Only for the voice: the page keeps the digits."""
    def say(m):
        a, b, s = int(m[1]), int(m[2]), m[3]
        if s:
            return m[0] if b % 10 or 0 < b < 20 else f"{_two(a)} {_TENS[b // 10][:-1] + 'ies' if b else 'hundreds'}" if (a, b) != (20, 0) else "two thousands"
        if a == 20 and b < 10:
            return "two thousand" + (f" {_ONES[b]}" if b else "")
        return f"{_two(a)} " + (_two(b) if b > 9 else f"oh {_ONES[b]}" if b else "hundred")
    return re.sub(r"(?<![\d$.,#-])\b(1[1-9]|20)(\d\d)(s)?\b(?![.,]\d)(?!-\d)(?! (?:dollars?|miles?|kilometers?|pounds?|kilos?|gallons?|liters?|feet|foot|meters?|people|residents|acres|hours?|minutes?|percent|horsepower|employees|workers|jobs|square|tons?|rpm|thousand|million)\b)", say, text)


NO_GAME = "None: the game isn't running, so speed, fuel and the load on the road aren't known. The company records still are."


class NoAnswer(Exception):
    """The reason there's no answer, in words that can be said out loud."""


def ask_ai(question, c, text, driver, company, before=(), warm=None):
    """The answer from Ollama on this PC. `before` is the conversation so far, as (question, answer) pairs."""
    own = people().get(c.get("persona"))
    name = own["name"] if own else NAMES[c["persona"]] if c.get("persona") in LIVELY and who_is(c["persona"]) != PERSONAS[c["persona"]] else ""        # its words were changed: the name picked on the page still counts
    who = (f"Your name is {name}. Whatever name the text below uses for you, you are {name} and never call yourself anything else.\n\n" if name else "") + who_is(c.get("persona")).replace("{company}", company)
    long, wordy = bool(REPORT.search(question)), c.get("speak") == "verbose"
    past = [m for q, a in before for m in ({"role": "user", "content": q}, {"role": "assistant", "content": a})]
    url = f"http://127.0.0.1:{int(c['port'])}/api/chat"
    body = {"model": c["model"], "stream": False, "think": False, "keep_alive": "30m",
            "options": {"temperature": warm if warm is not None else LIVELY.get(c.get("persona"), 0.6 if own else 0.2), "num_ctx": CTX, "num_predict": 700 if long else 350 if wordy else 240},
            "messages": [{"role": "system", "content": SYSTEM.format(who=who, company=company, driver=driver, facts=text) + (REPORT_RULE if long else VERBOSE if wordy else "")},
                         *past, {"role": "user", "content": question}]}
    try:
        r = _post(url, json.dumps(body).encode(), timeout=90)
    except urllib.error.HTTPError as e:
        why = e.read(500).decode("utf-8", "replace")
        log.warning("Ollama refused (%s): %s", e.code, why)
        raise NoAnswer("The AI model isn't installed in Ollama." if e.code == 404 else "Ollama had a problem with that question.") from e
    except (OSError, ValueError) as e:
        log.warning("Ollama didn't answer: %s", e)
        raise NoAnswer("I can't reach Ollama on this PC.") from e
    out = for_voice((r.get("message") or {}).get("content"))
    if not out:
        raise NoAnswer("I didn't get an answer to that.")
    return out


def models(c):
    """The AI models Ollama has, or None when Ollama isn't running."""
    try:
        with _opener.open(f"http://127.0.0.1:{int(c['port'])}/api/tags", timeout=2) as r:  # nosec B310
            return [m["name"] for m in json.loads(r.read()).get("models") or []]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def unload(c):
    """Let go of the model in these settings, so two of them don't fill the graphics card after a switch."""
    try:
        _post(f"http://127.0.0.1:{int(c['port'])}/api/generate", json.dumps({"model": c["model"], "keep_alive": 0}).encode(), timeout=5)
    except (OSError, ValueError) as e:
        log.info("couldn't unload %s: %s", c["model"], e)


# ------------------------------------------------------------------------------------------------ the listener
class Talker(threading.Thread):
    def __init__(self, app, c):
        super().__init__(daemon=True, name="talk")
        self.app, self.c = app, c
        self.halt = threading.Event()
        self.state, self.problem = "starting", ""
        self.heard = self.answer = ""
        self.took = None
        self.chat = Chat()
        self.said, self.busy_until = [], 0.0  # its last lines by itself; until when the voice is likely still talking
        self.turn = 0                        # each question's number: an older one never talks over a newer one
        self.ears, self.mouth = None, make_mouth(c)

    def run(self):
        try:
            self._run()
        except Exception as e:  # noqa: BLE001 - the page shows it
            log.exception("talk stopped")
            self.problem = f"Stopped: {e}"
        finally:
            self.state = "off"
            if self.ears:
                self.ears.stop()
            self.mouth.stop()

    def _run(self):
        exe, model = tools(self.c["folder"])
        if not exe or not model:
            self.problem = "The speech-to-text files aren't in the voice tools folder."
            return
        self.ears = Ears(exe, model)
        if not self.ears.ready():
            self.problem = "The speech-to-text program didn't start."
            return
        threading.Thread(target=self._warm, daemon=True).start()
        if isinstance(self.mouth, PiperMouth):
            threading.Thread(target=self.mouth.warm, daemon=True).start()
        btn = Button(self.c["button"])
        self.state = "ready"
        if self.c["speak"] in LEVELS[1:]:
            threading.Thread(target=self._speak_up, daemon=True, name="talk-up").start()
        log.info("talk is on (button %s, model %s)", button_name(self.c["button"]), self.c["model"])
        while not self.halt.wait(0.03):
            if btn.down():
                self._record(btn)

    def _warm(self):
        """Load the AI into memory now, so the first question doesn't wait for it."""
        try:
            _post(f"http://127.0.0.1:{int(self.c['port'])}/api/chat",
                  json.dumps({"model": self.c["model"], "messages": [], "keep_alive": "30m", "options": {"num_ctx": CTX}}).encode(), timeout=120)
        except (OSError, ValueError) as e:
            log.info("couldn't load the AI model ahead of time: %s", e)

    def _tone(self, hz):
        if self.c["beep"] == "1":
            import winsound
            threading.Thread(target=winsound.Beep, args=(hz, 70), daemon=True).start()

    def _record(self, btn):
        self.turn += 1
        self.mouth.hush()
        try:
            rec = Recorder(self.c["mic"])
        except OSError as e:
            self.problem = str(e)
            self._say(self.turn, str(e))
            while btn.down() and not self.halt.wait(0.05):
                pass
            return
        self.state, self.problem = "listening", ""
        self._tone(880)
        while btn.down() and time.time() - rec.t0 < MAX_S and not self.halt.is_set():
            time.sleep(0.02)
        time.sleep(0.15)                                 # the last word's tail
        pcm, secs = rec.stop(), time.time() - rec.t0 - 0.15
        if secs < MIN_S or self.halt.is_set():
            self.state = "ready"
            return
        self._tone(620)
        self.state = "thinking"
        threading.Thread(target=self._answer, args=(self.turn, pcm), daemon=True).start()
        while btn.down() and not self.halt.wait(0.05):   # held past the limit: wait for the release
            pass

    def _say(self, turn, text):
        if turn == self.turn and not self.halt.is_set():
            self.busy_until = time.time() + 1.5 + len(text) / 13                  # about how fast the voices speak
            self.mouth.say(years(text), max(0, min(100, int(self.c["volume"]))))

    TALK = {"chatty": 720, "verbose": 240}                 # seconds of quiet driving before small talk, about
    GATHER, GAP, CHATTER, STALE = 2.5, 15, 90, 40         # seconds: waited for what belongs together; between two remarks; for small talk; too late to mention

    def _speak_up(self):
        """Once a second: did something happen, and is this a moment to say something?"""
        watch, waiting, last = None, [], 0.0
        every, topics = self.TALK.get(self.c["speak"]), talkup.topics(self.c.get("persona"))
        quiet, pause = time.time(), every and every * random.uniform(0.7, 1.3)
        while not self.halt.wait(1):
            try:
                now = time.time()
                with self.app.app_context():
                    _text, _names, _driver, _company, uid, v = facts()
                    if not v:
                        watch, waiting = None, []
                        continue
                    if watch is None or watch.uid != uid:
                        watch = talkup.Watch(uid)
                    from .api import _overlay_extras
                    new = watch.look(v, _overlay_extras(uid, v), now, talkfacts.truck_of(uid, v))
                waiting += [(now, k, t) for k, t in new if self.c["speak"] in LEVELS[2:] or k in talkup.IMPORTANT]
                waiting = [w for w in waiting if now - w[0] < self.STALE]
                if self.state != "ready" or now < self.busy_until:
                    quiet = now                                                          # somebody is talking
                elif every and not waiting and now - quiet > pause and talkup.cruising(v):
                    waiting, quiet, pause = [(now - self.GATHER, "talk", next(topics))], now, every * random.uniform(0.7, 1.3)
                if not waiting or self.state != "ready" or now < self.busy_until or now - waiting[0][0] < self.GATHER:
                    continue
                urgent = any(k in talkup.URGENT for _, k, _t in waiting)
                if not urgent and now - last < (self.GAP if any(k in talkup.IMPORTANT for _, k, _t in waiting) else self.CHATTER):
                    continue
                turn, pick = self.turn, [(k, t) for _, k, t in sorted(waiting, key=lambda w: w[1] not in talkup.URGENT)[:3]]
                waiting, last = [], now
                out, city, source = react(self.app, self.c, pick, self.chat, self.said)
                if out and turn == self.turn and self.state == "ready":              # the driver didn't start talking meanwhile
                    self.chat.add_event(out, city)
                    self.chat.source = source
                    self.said = (self.said + [out])[-8:]
                    self.heard, self.answer, self.took = "", out, None
                    self._say(turn, out)
            except NoAnswer as e:
                log.info("nothing said about it: %s", e)
            except Exception:  # noqa: BLE001 - a remark that fails mustn't stop the next one
                log.exception("speaking up failed")

    def _answer(self, turn, pcm):
        try:
            heard, out, took = answer(self.app, self.c, self.ears, pcm, self.chat)
        except NoAnswer as e:
            heard, out, took = "", str(e), None
            self.problem = out
        except Exception:  # noqa: BLE001 - say so and keep listening
            log.exception("a spoken question failed")
            heard, out, took = "", "Something went wrong with that question.", None
            self.problem = out
        if turn != self.turn:
            return
        self.heard, self.answer, self.took, self.state = heard, out, took, "ready"
        self._say(turn, out)


def react(app, c, events, chat, used=()):
    """(what it says by itself about [(kind, sentence)], the city it's about, the page that came from), or Nones when there's nothing worth saying."""
    lines, city, source, place = [], None, None, ""
    chat_only = all(k == "talk" for k, _ in events)
    with app.app_context():
        text, _names, driver, company, uid, v = facts()
        for kind, t in events:
            if kind != "city":
                lines.append(t)
                continue
            if c.get("wiki") != "1":
                continue
            city, place, source = cityfacts.about("", v, at=t)
            if source:
                lines.append(f"The truck just rolled into {source['name']}. Say one or two things about the town from the CITY FACTS.")
            else:
                city, place = None, ""
        if not lines:
            return None, None, None
        bad = any(k in talkup.URGENT - {"delivered"} for k, _ in events)
        more = "\n\n".join(x for x in (talkfacts.about("tickets", uid, v) if bad else "", place) if x)
    size = "three to six" if c.get("speak") == "verbose" else "two to four" if c.get("persona") == "jackson" or chat_only else "one or two short"
    what = (SMALL_TALK if chat_only else JUST_NOW).format(size=size, what=" ".join(lines) if chat_only else "\n".join("- " + x for x in lines), used=("You already used these lines, so say something different: " + " / ".join(used)) if used else "")
    out = ask_ai(what, c, f"TRUCK READINGS\n{text or NO_GAME}" + (f"\n\n{more}" if more else ""), driver, company, chat.before(), warm=0.4 if c.get("persona", "dispatch") == "dispatch" else 0.8)
    return out, city, source


def unnamed(q, persona):
    """The question without the name it was addressed to: Jackson is a city too."""
    own = people().get(persona)
    if persona != "jackson" and not own:
        return q
    name = re.escape(own["name"]) if own else "jackson"
    out = re.sub(r"(?i)^(\W*(?:(?:hey|hi|ok(?:ay)?|so|well|yo|alright|all right)\W+)*)" + name + r"\b(?!\W+(?:mississippi|wyoming|tennessee|michigan|ms|wy|is|was|has)\b)\W*", r"\1", q)
    out = re.sub(r"(?i),\s*" + name + r"\s*([?.!]*)\s*$", r"\1", out)
    return out if re.search(r"\w", out) else q


def answer(app, c, ears, pcm, chat=None):
    """(what was heard, the answer, seconds for each part) for one recording."""
    chat = chat or Chat()
    chat.source = None
    a = array.array("h", pcm)
    if not a or max(abs(x) for x in a[::4]) < QUIET:
        return "", "I didn't hear anything. Check your microphone.", None
    with app.app_context():
        text, names, driver, company, uid, v = facts()
    t0 = time.time()
    try:
        heard = ears.hear(pcm, f"Trucking radio. {names}." if names else "Trucking radio.")
    except (OSError, ValueError) as e:
        log.warning("speech to text failed: %s", e)
        raise NoAnswer("The speech-to-text program didn't answer.") from e
    t1 = time.time()
    if not re.search(r"\w", heard):
        return "", "Sorry, I didn't catch that.", None
    if FRESH.match(heard):
        chat.clear()
        return heard, "Fine. New subject." if c.get("persona") in LIVELY else "Okay, new subject. Go ahead.", None
    with app.app_context():
        before, ask = chat.before(), unnamed(heard, c.get("persona"))
        city, place, chat.source = cityfacts.about(ask, v, None if talkfacts.named(ask) else chat.city, full=bool(REPORT.search(ask))) if c.get("wiki") == "1" else (None, "", None)
        more = "" if city and not talkfacts.named(ask) else talkfacts.about(ask, uid, v, before=chat.topic)
        more = "\n\n".join(x for x in (more, place) if x)
    if text is None and not more:
        return heard, "I'm not getting anything from your truck. Is the game running?", None
    text = f"TRUCK READINGS\n{text or NO_GAME}" + (f"\n\n{more}" if more else "")
    out = ask_ai(heard, c, text, driver, company, before)
    chat.add(heard, out, city=city)
    return heard, out, {"words": round(t1 - t0, 1), "ai": round(time.time() - t1, 1)}


_talker = [None]
_lock = threading.Lock()


def start(app):
    """Start listening with the saved settings. None, or the reason it can't."""
    if os.name != "nt":
        return "Talking works on Windows only."
    c = cfg()
    if not button_name(c["button"]):
        return "Pick a talk button first."
    if not all(tools(c["folder"])):
        return "The speech-to-text files aren't in the voice tools folder."
    stop()
    with _lock:
        _talker[0] = Talker(app, c)
        _talker[0].start()
    return None


def stop():
    with _lock:
        t, _talker[0] = _talker[0], None
    if t:
        t.halt.set()
        t.join(3)


def forget():
    """Start a new conversation."""
    t = _talker[0]
    if t:
        t.chat.clear()
        t.heard = t.answer = ""


def status():
    t = _talker[0]
    if not t:
        return {"state": "off", "problem": "", "heard": "", "answer": "", "took": None, "source": None}
    return {"state": t.state, "problem": t.problem, "heard": t.heard, "answer": t.answer, "took": t.took, "source": t.chat.source if t.answer else None}


def autostart(app):
    """Listen from the start when the driver left it on."""
    try:
        with app.app_context():
            if db.setting("talk_on", "0") == "1":
                why = start(app)
                if why:
                    log.warning("talk didn't start: %s", why)
    except Exception:  # noqa: BLE001 - optional; never stop the program starting
        log.exception("talk autostart failed")
