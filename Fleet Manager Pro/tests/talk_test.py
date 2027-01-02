"""Talk to Dispatch: readings for the AI, the page, who may use it, and a whole question with stand-in ears and AI.
python tests/talk_test.py"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
from buyout_test import client, open_company, setup  # noqa: E402

from fmpro import db, talk  # noqa: E402
from fmpro.telemetry.service import HUB  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


V = {"game": "ats", "on_job": True, "speed_mph": 61.2, "speed_kmh": 98.5, "speed_limit_mph": 65, "speed_limit_kmh": 104.6,
     "source_city": "Tulsa", "destination_city": "Amarillo", "cargo": "Diesel", "cargo_mass": 20000, "navigation_km": 480.0,
     "navigation_time": 5 * 3600, "delivery_eta_min": 420, "job_delivery_time_abs": 9000, "game_time_abs": 8580, "fuel_pct": 31.0,
     "fuel": 200, "fuel_range": 900.0, "truck_damage_pct": 2.5, "cargo_damage": 0.0, "truck_brand": "Kenworth", "truck_name": "W900"}

print("Readings")
r = talk.readings(V, {}, True)
check("Route: Tulsa to Amarillo" in r and "Cargo: Diesel" in r, "route and cargo are in")
check("Driving time to the destination: 5 hours" in r and "Time to deadline: 7 hours" in r, "times are in words")
check("Fuel check: enough fuel" in r and "261 mi" in r, "fuel against distance is worked out, in miles")
check("on time, with 2 hours to spare" in r, "deadline against driving time is worked out")
r = talk.readings(dict(V, fuel_range=300.0, delivery_eta_min=240), {}, True)
check("NOT enough fuel" in r and "LATE by about 1 hour" in r, "short of fuel and late are said plainly")
r = talk.readings(V, {"hos": {"status": "D", "available": 120, "break_left": 60, "window_left": 200, "cycle_left": 900}}, True)
check("NOT enough legal driving time" in r and "needs 3 hours more" in r, "hours of service are checked against the trip")
r = talk.readings(dict(V, on_job=False), {}, True)
check("No load right now" in r and "Deadline check" not in r, "free roam has no trip checks")
check("km" in talk.readings(V, {}, False), "metric for ETS2 companies")
check(talk.for_voice("**About 300 mi**, 62 mph <think>x</think> at 30%") == "About 300 miles, 62 miles per hour at 30 percent", "the voice gets words, not symbols")
check(talk.button_name("joy:1133:49762:4") == "Wheel button 5" and talk.button_name("key:120") == "F9" and not talk.button_name("joy:x"), "button names")

os.environ["OLLAMA_HOST"] = "127.0.0.1:23456"
check(talk.ollama_port().isdecimal(), "Ollama's own port setting is used")
ASKED = []


class AI(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        ASKED.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        out = json.dumps({"message": {"content": "Yes, with about **260 mi** to spare."}}).encode()
        code = 404 if ASKED[-1]["model"] == "gone" else 200
        self.send_response(code)
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class Ears:
    def hear(self, pcm, hint=""):
        self.hint = hint
        return "Do I have enough fuel?"


srv = HTTPServer(("127.0.0.1", 0), AI)
threading.Thread(target=srv.serve_forever, daemon=True).start()
LOUD = (b"\x00\x20\x00\xe0") * 8000
app = open_company(tempfile.mkdtemp(prefix="fmp-talk-"))
with app.app_context():
    c, post = setup(app, "Talk Freight", "TLK")
    boss = db.val("SELECT id FROM users WHERE username='boss'")
cf = dict(talk.DEFAULTS, port=str(srv.server_port))

print("A question")
ears = Ears()
HUB.live.clear()
heard, out, _ = talk.answer(app, cf, ears, LOUD)
check("Is the game running" in out and not ASKED, "no game: says so without asking the AI")
HUB.live[boss] = {"frame": {"values": V, "trailers": []}, "t": time.time(), "source": "local"}
heard, out, took = talk.answer(app, cf, ears, LOUD)
check(heard == "Do I have enough fuel?" and out == "Yes, with about 260 miles to spare.", f"heard, answered ({out})")
sysmsg = ASKED[-1]["messages"][0]["content"]
check("Talk Freight" in sysmsg and "TLK Boss" in sysmsg and "Tulsa to Amarillo" in sysmsg, "the AI gets the company, driver and readings")
check("Amarillo" in ears.hint, "the speech to text gets the city names")
check("didn't hear" in talk.answer(app, cf, ears, b"\0\0" * 16000)[1], "silence is not a question")
for bad, words in ((dict(cf, model="gone"), "isn't installed"), (dict(cf, port="1"), "can't reach Ollama")):
    try:
        talk.answer(app, bad, ears, LOUD)
        check(False, words)
    except talk.NoAnswer as e:
        check(words in str(e), f"says why: {e}")

print("Company questions")
from fmpro import economy, talkfacts  # noqa: E402

check(talkfacts.pick("Do I have enough fuel to get there?") == [] and talkfacts.pick("How fast am I going?") == [], "a question about the truck alone needs no company records")
check(talkfacts.pick("How much money do we have?") == ["money"] and "service" in talkfacts.pick("When does my truck need service?"), "the sections come from the question")
check(talkfacts.pick("Is anything up?") == list(talkfacts.WORDS), "when it can't be told, everything is handed over")
check([talkfacts.price(x) for x in ("a $200,000 truck", "1.5 million dollars", "a 50 thousand dollar car", "90 grand", "20 thousand pounds of steel", "Interstate 40")] == [200000, 1.5e6, 50000, 90000, None, None], "prices are read, weights and roads aren't")
check(talkfacts.whose("How much money do I have?") == (True, False) and talkfacts.whose("Can we afford it?") == (False, True) and talkfacts.whose("What bills are due?") == (True, True), "my money and the company's are told apart")
with app.app_context():
    now = time.time()
    db.insert("users", username="tina", display_name="Tina Teller", password_hash="x", role="driver", status="active", created_at=now)
    tina = db.val("SELECT id FROM users WHERE username='tina'")
    economy.post("bonus", 7777, "x", account="driver", user_id=tina)
    bal = economy.balance()
    economy.post("freight", 2e6 - bal + 345, "x")
    a = talkfacts.about("How much money do we have?", boss, V, now)
    check("Company bank account: $2 million" in a and "driver's OWN" not in a, "the company's balance")
    check("YES, affordable" in talkfacts.about("Can we afford a $200,000 truck?", boss, V, now) and "NO, $" in talkfacts.about("Can we afford a 3 million dollar site?", boss, V, now), "a price is checked for the AI")
    a = talkfacts.about("How much money do I have?", tina, {}, now)
    check("$7,777" in a and "Company bank" not in a, "a driver hears their own balance")
    a = talkfacts.about("How much money does the company have? And what bills are due?", tina, {}, now)
    check("isn't allowed" in a and "$2" not in a and "Company bank" not in a, "but not the company's money or bills")
    check("7,777" not in talkfacts.about("How much money does Tina have?", boss, V, now), "nobody hears another member's balance")
    a = talkfacts.about("Any new applications or loads to approve?", tina, {}, now)
    check("application" not in a and "approved" not in a, "or what only managers decide")
    tid = db.insert("trucks", brand="Kenworth", model="T680", plate="TK 1", game_truck_id="kw", status="active", odometer=60000, last_service_odo=1000, service_interval_km=50000, wear_wheels=0.3, assigned_user_id=boss, created_at=now, game="ats")
    db.insert("trucks", brand="Volvo", model="VNL", plate="TK 2", game_truck_id="vo", status="active", odometer=10, last_service_odo=0, service_interval_km=50000, wear_wheels=0.28, created_at=now, game="ats")
    a = talkfacts.about("When does my truck need service?", boss, dict(V, truck_id="kw", license_plate="TK 1"), now)
    check("truck the driver is in, Kenworth T680" in a and "service OVERDUE by" in a and "mi;" in a and "Volvo" not in a, "the truck they're in, and no other")
    a = talkfacts.about("Which trucks need a repair?", boss, {}, now)
    check("drove last, Kenworth" in a and "Volvo VNL (TK 2)" in a and "repair NOW" in a, "the rest of the fleet when it's asked about")
    a = talkfacts.about("How many loads did I deliver and what bills are due, am I in trouble with my license, who is in the crew?", boss, {}, now)
    check(all(x in a for x in ("LOADS", "BILLS", "HOURS", "PEOPLE", "Tina Teller")), "several sections at once")
    full = talkfacts.about("zzz", boss, V, now)
    check(all(x in full for x in talkfacts.TITLES.values()) and len(full) < 14000, f"every section is there and fits the AI's memory ({len(full)})")
    was, talkfacts.MAKERS["money"] = talkfacts.MAKERS["money"], lambda c: 1 / 0
    check("BILLS" in talkfacts.about("Can we afford our bills?", boss, V, now), "one section that fails doesn't cost the answer")
    talkfacts.MAKERS["money"] = was
ears.hear = lambda pcm, hint="": "How much money do we have?"
HUB.live.clear()
talk.answer(app, cf, ears, LOUD)
sysmsg = ASKED[-1]["messages"][0]["content"]
check("the game isn't running" in sysmsg and "$2 million" in sysmsg and ASKED[-1]["options"]["num_ctx"] == talk.CTX, "company questions are answered without the game")
check(talk.for_voice("bills of $428, a $200,000 truck, $1.57 million, -$20.00") == "bills of 428 dollars, a 200,000 dollar truck, 1.57 million dollars, minus 20 dollars", "money is read out in words")

print("Piper voices")
vd = tempfile.mkdtemp(prefix="fmp-voices-")
talk._piper_places = lambda folder: [vd]
check(talk.piper("") == (None, {}) and talk.voice_file(cf) is None, "without Piper the Windows voice is used")
for n in ("piper.exe", "en_US-amy-medium.onnx", "en_US-amy-medium.onnx.json", "en_US-ryan-high.onnx", "en_US-ryan-high.onnx.json", "other.onnx"):
    open(os.path.join(vd, n), "wb").close()
check(sorted(talk.piper("")[1]) == ["en_US-amy-medium", "en_US-ryan-high"], "voices are found; an .onnx that isn't a voice isn't")
check(talk.voice_file(cf)[1].endswith("en_US-ryan-high.onnx"), "a good voice is picked to begin with")
check(talk.voice_file(dict(cf, voice="en_US-amy-medium"))[1].endswith("en_US-amy-medium.onnx"), "the picked voice is used")
check(talk.voice_file(dict(cf, voice="windows")) is None, "the Windows voice can be picked")


class Fake(talk.PiperMouth):
    def __init__(self, broken=False):
        super().__init__("x", "y")
        self.broken, self.played = broken, []
        self.spare = type("W", (), {"said": [], "say": lambda s, t, v=100: s.said.append(t), "hush": lambda s: None, "stop": lambda s: None})()

    def _make(self, text, path):
        if text == "slow":
            time.sleep(0.4)
        if self.broken:
            raise OSError("no")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\xe8\x03" * 100)

    def _play(self, path):
        with wave.open(path) as w:
            self.played.append(int.from_bytes(w.readframes(1), "little"))


m = Fake()
m.say("hello", 50)
check(m.played == [500], "the volume is applied")
t = threading.Thread(target=m.say, args=("slow",))
t.start()
time.sleep(0.1)
m.hush()
t.join()
check(len(m.played) == 1, "an answer cut off by a new question is never played")
m.stop()
check(not os.path.exists(m.dir), "no sound files are left behind")
m = Fake(broken=True)
m.say("hello")
check(m.spare.said == ["hello"], "if Piper fails, the Windows voice says it")
m.stop()

talk.ollama_port = lambda: "11435"
print("The page")
p = c.get("/talk").get_data(as_text=True)
check("Talk to Dispatch" in p and "Pick a button" in p, "opens for the driver on this PC")
talk.mics = lambda: ["Headset"]
post("/talk", {"action": "save", "mic": "Headset", "model": "qwen3.5:9b", "port": "99999", "folder": ' "C:\\x" ', "volume": "500"})
with app.app_context():
    k = talk.cfg()
check(k["mic"] == "Headset" and k["port"] == "11435" and k["folder"] == "C:\\x" and k["volume"] == "100" and k["beep"] == "0", "settings are saved and checked")
check("Piper: en_US-ryan-high" in c.get("/talk").get_data(as_text=True), "the Piper voices are on the page")
post("/talk", {"action": "save", "voice": "en_US-amy-medium"})
post("/talk", {"action": "save", "voice": "../../evil"})
with app.app_context():
    check(talk.cfg()["voice"] == "en_US-amy-medium", "a voice is saved, and only one that exists")
tried = []
talk.try_voice = lambda c: tried.append(c["voice"])
post("/talk", {"action": "try", "voice": "windows"})
check(tried == ["windows"], "Hear the voice uses the one just picked")
post("/talk", {"action": "on"})
with app.app_context():
    check(talk.cfg()["on"] == "0" and talk.status()["state"] == "off", "it can't be switched on without a button")
talk.learn = lambda: "joy:1133:49762:4"
post("/talk", {"action": "learn"})
check("Wheel button 5" in c.get("/talk").get_data(as_text=True), "the pressed wheel button is kept")
away = {"REMOTE_ADDR": "192.168.1.50"}
p = c.get("/talk", environ_base=away).get_data(as_text=True)
check("Open this page on the PC you play on" in p and "Headset" not in p, "from another PC: no settings, no microphone names")
check(c.get("/talk/status", environ_base=away).status_code == 403, "and nobody elsewhere reads what was said")
with c.session_transaction() as s:
    tok = s["csrf"]
check(c.post("/talk", data={"csrf": tok, "action": "on"}, environ_base=away).status_code == 403, "or switches the microphone on")
b, _ = client(app)
check(b.get("/talk").status_code in (302, 401), "signed out: no page")
check(re.search(r'href="/talk"', c.get("/").get_data(as_text=True)), "it's in the menu")
srv.shutdown()
print("ALL TALK TESTS PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(bool(FAILS))
