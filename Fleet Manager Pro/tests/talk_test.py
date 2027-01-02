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
    check(all(x in a for x in ("LOADS", "BILLS", "CDL AND POINTS", "PEOPLE", "Tina Teller")), "several sections at once")
    jid = db.insert("jobs", user_id=boss, status="in_progress", cargo="Diesel", source_city="Tulsa", destination_city="Amarillo", game="ats", started_at=now)
    check("fined on this trip (Diesel, Tulsa to Amarillo): none" in talkfacts.about("Any tickets on this trip?", boss, V, now), "a clean trip")
    for what, amount in (("red_signal", 500), ("red_signal", 500), ("crash", 900), ("DVIR-PRE: no pre-trip inspection", 250)):
        db.insert("job_events", job_id=jid, user_id=boss, kind="fine", amount=amount, detail=what, created_at=now)
    a = talkfacts.about("Did I get any tickets?", boss, V, now)
    check("4, costing $2,150" in a and "no pre-trip inspection: once" not in a and "DVIR" not in a and "2 times, $1,000" in a and "TRUCK SERVICE" not in a, "the trip's tickets are counted and added up")
    db.ex("DELETE FROM job_events WHERE job_id=?", (jid,))
    db.ex("DELETE FROM jobs WHERE id=?", (jid,))
    full = talkfacts.about("zzz", boss, V, now)
    check(all(talkfacts.TITLES[k] in full for k in talkfacts.WORDS) and len(full) < 14000, f"every section is there and fits the AI's memory ({len(full)})")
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
from fmpro import cityfacts  # noqa: E402

cityfacts._get = lambda t, api="": None             # never online from a test

print("A conversation")
chat = talk.Chat()
said = []
ears.hear = lambda pcm, hint="": said[-1]


def ask(q, conf=cf):
    said.append(q)
    return talk.answer(app, conf, ears, LOUD, chat)


ask("Can we afford a $200,000 truck?")
ask("What about a $90,000 used one instead?")
m = ASKED[-1]["messages"]
check([x["role"] for x in m] == ["system", "user", "assistant", "user"] and "$200,000" in m[1]["content"], "the AI gets what was said before")
check("price check for $90,000: YES" in m[0]["content"] and "$200,000: YES" not in m[0]["content"], "a follow-up price is checked, not the old one")
ask("Which would you pick, and why?")
sysmsg = ASKED[-1]["messages"][0]["content"]
check("price check for $90,000" in sysmsg and "TRUCK SERVICE" not in sysmsg, "a follow-up keeps to what the talk was about")
for i in range(9):
    ask("And then?")
check(len(ASKED[-1]["messages"]) == 2 + 2 * talk.Chat.KEEP, "only the last few are kept")
n = len(ASKED)
check("new subject" in ask("Okay, new subject.")[1].lower() and len(ASKED) == n and not chat.turns and not chat.topic, "'new subject' starts over")
ask("How much money do we have?")
check(len(ASKED[-1]["messages"]) == 2, "and nothing old is carried along")
chat.last -= talk.Chat.IDLE + 5
check(not chat.before() and not chat.topic, "a long quiet spell starts over too")
check(talkfacts.pick("Do I have enough fuel?") == [] and talkfacts.about("Do I have enough fuel?", 1, V, before="How much money do we have?") == "", "a new topic leaves the old one behind")
ask("How much money do we have?", dict(cf, persona="joe"))
b = ASKED[-1]
check("You are Joe" in b["messages"][0]["content"] and "Never guess or invent" in b["messages"][0]["content"], "Joe answers, by the same rules about facts")
ask("Jackson, how much money do we have?", dict(cf, persona="jackson"))
b = ASKED[-1]
check("You are Jackson" in b["messages"][0]["content"] and "Never guess or invent" in b["messages"][0]["content"] and b["options"]["temperature"] == 0.7, "Jackson answers, by the same rules about facts")
check([talk.unnamed(q, "jackson") for q in ("Hey Jackson, how far?", "Tell me about Jackson.", "Jackson, Mississippi, what is it like?", "Jackson?")] == ["Hey how far?", "Tell me about Jackson.", "Jackson, Mississippi, what is it like?", "Jackson?"]
      and talk.unnamed("Jackson, how far?", "joe") == "Jackson, how far?", "his name isn't taken for the city, and the city isn't taken for him")
ask("How much money do we have?", dict(cf, speak="verbose"))
check("likes a lot of talk" in ASKED[-1]["messages"][0]["content"] and ASKED[-1]["options"]["num_predict"] > b["options"]["num_predict"], "Verbose gets longer answers")
check(talk.years("In 1943, 1905, 2005 and 2012, the 1920s. 1500 miles, $1943, 1,943, 1941-45") == "In nineteen forty-three, nineteen oh five, two thousand five and twenty twelve, the nineteen twenties. 1500 miles, $1943, 1,943, 1941-45", "years are read as years, amounts aren't")
ask("How much money do we have?", dict(cf, persona="../x"))
check("You are the dispatcher" in ASKED[-1]["messages"][0]["content"], "anything else is the dispatcher")
ask("Give me a city report on Amarillo.")
check(ASKED[-1]["options"]["num_predict"] > 300 and "wants a full report" in ASKED[-1]["messages"][0]["content"], "a report may be longer")
check(talk.for_voice("that $200,000 truck, the $380,000 is gone, a $5 toll, that damn $90,000 truck") == "that 200,000 dollar truck, the 380,000 dollars is gone, a 5 dollar toll, that damn 90,000 dollar truck", "prices read naturally")

print("The other pages")
from fmpro import talkpages  # noqa: E402

EACH = {"Are we over budget?": "budget", "Who is the best driver?": "drivers", "How's the crew doing?": "crew", "How many points do I have on my CDL?": "points", "Any big projects to bid on?": "projects",
        "What offers do the brokers have?": "brokers", "Any shipper tenders open?": "tenders", "Which customer contracts are running?": "customers", "What's the best next load?": "next", "Any good short loads?": "short",
        "Is the weather bad in Texas?": "weather", "What's going on in the world?": "events", "How many trucks do we have?": "fleet", "How are the terminals doing?": "terminals", "How's my garage coming along?": "mygarage",
        "Is a marketing campaign running?": "marketing", "Is anything in the repair shop?": "shop", "Do we have any fuel contracts?": "fuelbuy", "How are our investments doing?": "invest"}
check(set(EACH.values()) == set(talkpages.MAKERS) == set(talkpages.WORDS) == set(talkpages.TITLES), "every page has its words, its title and its lines")
for q, k in EACH.items():
    if talkfacts.pick(q)[0] != k:
        check(False, f"{q} asks for {k}, not {talkfacts.pick(q)}")
check(not any(set(talkfacts.pick(q)) & set(talkpages.MAKERS) for q in ("How fast am I going?", "Will I make the deadline?", "How much money do we have?", "What bills are due this week?", "Tell me a story from the road.")), "other questions leave the pages alone")
with app.app_context():
    now = time.time()
    db.set_setting("brokers_on", "1")
    db.set_setting("tenders_on", "1")
    db.set_setting("budgets", '{"fuel": 1000, "repairs": 500}')
    db.insert("ledger", account="company", category="fuel", amount=-1250, created_at=now)
    db.insert("broker_offers", game="ats", broker="Lone Star Load Board", from_city="Tulsa", to_city="Reno", premium=777, first_premium=777, lim=800, status="offer", created_at=now, expires_at=now + 9 * 3600)
    db.insert("customer_deals", game="ats", company="Walbert", side="either", loads_per_week=5, weeks=8, bonus_pct=26, penalty=500, status="active", week_start=now, week_no=2, loads_this_week=3, offered_at=now, created_at=now)
    db.insert("crew", name="Drew Garcia", skill=3, strength="careful", wage=1960, hired_at=now, paid_to=now, free_at=now)
    db.insert("marketing_campaigns", game="ats", region="Texas", level="regional", cost=5000, boost=0.2, started_at=now - 5, ends_at=now + 9 * 86400)
    db.insert("fuel_contracts", game="ats", litres=3785.41, used=0, price=1.0, pump=1.1, cost=3785, created_at=now, ends_at=now + 9 * 86400, status="open")
    db.insert("invest_deposits", amount=10000, rate=4, weeks=12, opened_at=now, matures_at=now + 80 * 86400, status="open")
    for k in ("world_events_on", "bigprojects_on", "my_garage_on", "licence_enabled", "weather_on", "growth_on", "shop_on", "terminals_on"):
        db.set_setting(k, "1")
    told = {}
    for k, make in talkpages.MAKERS.items():
        told[k] = "\n".join(make(talkfacts._Who(boss, V, now)))
    check(all(told.values()) and max(map(len, told.values())) < 2500, "each of them has something short to tell")
    check("$250 OVER" not in told["budget"] and "Over budget: fuel" in told["budget"] and "125% used" in told["budget"], "the budget that's overspent")
    check("$777" in told["brokers"] and "in 9 hours" in told["brokers"] and "3 of 5 loads done this week, 2 to go" in told["customers"], "a broker's offer and a customer's week")
    check("Drew Garcia: skill 3" in told["crew"] and "Regional campaign in Texas" in told["marketing"] and "1,000 gal of 1,000 gal left" in told["fuelbuy"] and "$10,000 at 4%" in told["invest"], "the crew, a campaign, diesel bought ahead and a deposit")
    newbie = db.insert("users", username="talk-newbie", display_name="Newbie", password_hash="x", role="driver", status="active", created_at=now)
    w = talkfacts._Who(newbie, V, now)
    check("isn't allowed" in talkpages.budget(w)[0] and "isn't allowed" in talkpages.invest(w)[0] and "loss" not in " ".join(talkpages.terminals(w)).lower() and "made $" not in " ".join(talkpages.crew(w)), "a driver without the permission doesn't hear company money")
    db.set_setting("world_events_on", "0")
    check("turned off" in talkpages.events(w)[0], "a page that's off says so")
    db.ex("DELETE FROM users WHERE id=?", (newbie,))
    for t in ("broker_offers", "customer_deals", "crew", "marketing_campaigns", "fuel_contracts", "invest_deposits"):
        db.ex(f"DELETE FROM {t}")
    db.ex("DELETE FROM ledger WHERE amount=-1250")
ask("What offers do the brokers have?")
sysmsg = ASKED[-1]["messages"][0]["content"]
check("LOAD BROKERS" in sysmsg and "\nLOADS\n" not in sysmsg and "\nMONEY\n" not in sysmsg, "a question about one page gets that page, not the rest")

print("City facts")
cityfacts._cache.clear()
SOUGHT = []
FOUND = {"museum": [("Amarillo Museum of Art", "The Amarillo Museum of Art is an art museum in Amarillo, Texas, on the grounds of Amarillo College. It opened in 1972."), ("Canyon", "Canyon is a city in Texas, south of Amarillo. It is the seat of Randall County and has a museum of its own.")],
         "landmark": [("Ranchotel", "The Ranchotel is a historic motel in Amarillo, Texas. It was completed in 1940, and was popular on Route 66.")],
         "mayor": [("Mayor of Amarillo", "The mayor of Amarillo leads the city council. This list has everyone who held the office, since the year 1892.")]}
cityfacts._find = lambda words, most=8: SOUGHT.append(words) or next((v for k, v in FOUND.items() if k in words), [])

LOOKED = []
PAGES = {"Amarillo, Texas": ("Amarillo, Texas", "Amarillo ( AM-ə; Spanish) is a city in Texas. It makes beef.\n\n== History ==\n\n=== Early days ===\nFounded in 1887.\n\n== Cuisine ==\nThe Big Texan sells a 72-ounce steak.\n\n== Climate ==\nDry.", False, True),
         "Memphis": ("Memphis", "Memphis may refer to:\nMemphis, Egypt, a city\nMemphis, Tennessee, a city", True, False),
         "Memphis, Tennessee": ("Memphis, Tennessee", "Memphis is a city on the Mississippi.", False, True),
         "Trump": ("Donald Trump", "Donald Trump was born in New York City.", False, False)}
VOYAGE = {"Amarillo": ("Amarillo", "Amarillo is a city in Texas.\n\n== See ==\n1 Cadillac Ranch, 2200 I-40 (west of town), ☏ +1 806 555-0100. Ten old Cadillacs stand nose down in a field, and visitors paint them. Admission is free on Sundays.\n\n== Do ==\nNothing.", False, True)}
cityfacts._get = lambda t, api="": LOOKED.append((t, api)) or (VOYAGE if api else PAGES).get(t)
with app.app_context():
    city, lines, src = cityfacts.about("Give me a city report on Amarillo.", V)
    check(city == ("Amarillo", "Texas") and src["url"].endswith("/Amarillo,_Texas") and "HISTORY: Founded in 1887." in lines and "72-ounce" in lines and "Dry" not in lines, "the page is boiled down to what's worth saying")
    check("Cadillac" not in lines and not any(a for _, a in LOOKED), "the travel guide is left alone for a short answer")
    full = cityfacts.about("Give me a city report on Amarillo.", V, full=True)[1]
    check("Dry" in full and "Cadillac Ranch: Ten old Cadillacs" in full and "555" not in full and "Sundays" not in full and "2200" not in full, "a full report adds the climate and the sights, without phone numbers")
    check("MUSEUMS: Amarillo Museum of Art" in full and "HISTORIC SITES: Ranchotel" in full and "LOCAL GOVERNMENT: Mayor of Amarillo" in full and "Canyon" not in full, "and its museums, historic sites and local government, not the next town")
    n = len(SOUGHT)
    check("Ranchotel" in cityfacts.about("What museums are in Amarillo?", V)[1] and len(SOUGHT) == n and cityfacts.about("Tell me about Big Projects", V)[0] is None, "asked for on their own too, looked up once; and Big Projects isn't a town")
    check("Dry" in cityfacts.about("What's the climate like in Amarillo?", V)[1], "the climate also when it's asked for")
    check("AM-ə" not in lines and "Amarillo is a city" in lines, "without how it's pronounced")
    n = len(LOOKED)
    check(cityfacts.about("Tell me about Amarillo", V)[2] and len(LOOKED) == n, "a page is fetched once")
    check(cityfacts.about("Ever been to Memphis?", V)[2]["name"] == "Memphis, Tennessee", "a name with several meanings: the city")
    check("no page" in cityfacts.about("What do you think of Trump?", V)[1], "a person isn't a place")
    check(cityfacts.about("What do they eat there?", V, ("Amarillo", "Texas"))[2] and cityfacts.about("Tell me about where we're headed", V)[0] == ("Amarillo", "Texas"), "'there' is the city talked about, or the destination")
    n = len(LOOKED)
    check(all(cityfacts.about(q, V)[0] is None for q in ("Any loads to Denver?", "How much money do we have?", "How fast am I going?")) and len(LOOKED) == n, "other questions look nothing up")
    was = cityfacts._get

    def offline(t, api=""):
        raise OSError("offline")
    cityfacts._get = offline
    city, lines, src = cityfacts.about("Tell me about Denver", V)
    check("can't be reached" in lines and not src, "offline: it's told to say so, not to make it up")
    cityfacts._get = was
chat.clear()
HUB.live[boss] = {"frame": {"values": V, "trailers": []}, "t": time.time(), "source": "local"}
ask("What is Amarillo known for?")
sysmsg = ASKED[-1]["messages"][0]["content"]
check("72-ounce" in sysmsg and "COMPANY RECORDS" not in sysmsg and chat.source["name"] == "Amarillo, Texas", "a city question gets the city, not the books")
ask("What do they eat there?")
check("72-ounce" in ASKED[-1]["messages"][0]["content"], "and a follow-up keeps the city")
ask("How much money do we have?")
check("CITY FACTS about" not in ASKED[-1]["messages"][0]["content"] and not chat.source, "until the subject changes")
n = len(LOOKED)
ask("Tell me about Memphis", dict(cf, wiki="0"))
check(len(LOOKED) == n and "CITY FACTS about" not in ASKED[-1]["messages"][0]["content"], "turned off, nothing is looked up")

print("Speaking up first")
from fmpro import talkup  # noqa: E402

with app.app_context():
    now = time.time()
    jid = db.insert("jobs", user_id=boss, status="in_progress", cargo="Diesel", source_city="Tulsa", destination_city="Amarillo", game="ats", started_at=now, game_time_deadline=9000)
    R = dict(V, x=1.0, z=1.0, truck_damage_pct=2.0, cargo_damage=0.0, fuel_range=900.0, fuel_pct=50.0, delivery_eta_min=420, navigation_time=18000, job_delivery_time_abs=9000, paused=False, truck_id="kw", license_plate="TK 1")
    hos = {"hos": {"break_left": 200, "available": 300}}

    def event(kind, amount, detail, at=None):
        db.insert("job_events", job_id=jid, user_id=boss, kind=kind, amount=amount, detail=detail, created_at=at or time.time())

    event("fine", 100, "red_signal")
    w = talkup.Watch(boss)
    step = [now]

    def look(h=hos, dt=1, **k):
        R.update(k)
        step[0] += dt
        return w.look(dict(R), h, step[0])

    check(look() == [] and look() == [], "what was already so when it started isn't news")
    e = look(truck_damage_pct=9.0, cargo_damage=0.04)
    check(e[0][0] == "crash" and "7 percent, 9 percent in all" in e[0][1] and "4 percent in all" in e[0][1], f"a crash ({e})")
    check(look() == [] and look(truck_damage_pct=9.3) == [], "said once, and wear isn't a crash")
    check(look(truck_id="other", truck_damage_pct=60.0) == [] and look(truck_id="kw", truck_damage_pct=9.3) == [], "another truck isn't a crash")
    event("fine", 500, "red_signal")
    event("violation", 250, "HOS-DRIVE: Drove beyond the limit")
    event("fine", 900, "crash", now - 9000)
    e = look()
    check([k for k, _ in e] == ["fine", "violation"] and "$500: Running a red light" in e[0][1] and "on this trip" in e[0][1] and "HOS-DRIVE" not in e[1][1], "tickets, with the trip's tally; not one from long ago")
    check([k for k, _ in look(fuel_range=120, fuel_pct=9.0)] == ["fuel"] and look() == [] and look(fuel_range=1500, fuel_pct=99.0) == [], "low fuel, once")
    check([k for k, _ in look(delivery_eta_min=200)] == ["late"] and look() == [], "running late, once")
    check([k for k, _ in look({"hos": {"break_left": 25, "available": 300}})] == ["hours"] and "take a break" not in str(look()), "running out of hours, once")
    place = next(x for x in __import__("fmpro.explore", fromlist=["x"]).cities("ats") if x[1] == "Amarillo")
    check(look(x=place[2], z=place[3]) == [] and look(dt=4) == [], "driving past the edge of a town isn't arriving")
    check([(k, t.lower()) for k, t in look(dt=5)] == [("city", "amarillo")] and look() == [], "arriving in a town, once")
    db.update("jobs", jid, status="delivered", revenue=4200, cargo_damage=0.04, fines=850, game_time_end=9050)
    event("delivered", 4200, "Delivered")
    e = look()
    check(e[0][0] == "delivered" and "$4,200, LATE by 50 minutes" in e[0][1] and "4.0 percent" in e[0][1], f"a delivery ({e[0][1]})")
    for _ in range(3000):
        e = look(speed_kmh=90)
        if e:
            break
    check([k for k, _ in e] == ["clean"], "a long clean drive")
    check(look(paused=True, fuel_range=100, fuel_pct=5.0) == [], "nothing about the truck while paused")


class Quiet:
    lines = []

    def say(self, text, volume=100):
        self.lines.append(text)

    def hush(self):
        pass

    stop = hush


def feed(**k):
    R.update(k)
    HUB.live[boss] = {"frame": {"values": dict(R), "trailers": []}, "t": time.time(), "source": "local"}


def listening(speak, state="ready"):
    t = talk.Talker(app, dict(cf, speak=speak))
    t.mouth, t.state, t.GATHER, t.GAP, t.CHATTER = Quiet(), state, 0.1, 0, 0
    Quiet.lines = []
    threading.Thread(target=t._speak_up, daemon=True).start()
    return t


def until(f, s=8):
    end = time.time() + s
    while time.time() < end and not f():
        feed()
        time.sleep(0.1)
    return f()


feed(paused=False, truck_damage_pct=9.3, fuel_range=900.0, fuel_pct=50.0)
t = listening("some")
until(lambda: False, 1.6)
n = len(ASKED)
feed(truck_damage_pct=20.0)
check(until(lambda: Quiet.lines) and len(ASKED) == n + 1 and "CRASH" in ASKED[-1]["messages"][-1]["content"] and t.chat.turns[-1][0] == talk.EVENT, "it speaks up by itself, and remembers that it did")
check("TICKETS AND CRASHES" in ASKED[-1]["messages"][0]["content"] and t.heard == "" and t.answer, "with the trip's record, and the page shows it")
t.state, Quiet.lines = "listening", []
feed(truck_damage_pct=40.0)
check(not until(lambda: Quiet.lines, 2.5), "never while the driver is talking")
t.state = "ready"
t.busy_until = 0
check(until(lambda: Quiet.lines), "but right after")
t.halt.set()
t = listening("some")
until(lambda: False, 1.6)
with app.app_context():
    event("refuel", 300, "60 gal, Texas")
check(not until(lambda: Quiet.lines, 2.5), "only important things, when that was picked")
t.halt.set()
talk.Talker.TALK = {"chatty": 1, "verbose": 1}
for level, speed, talks in (("all", 90.0, False), ("chatty", 0.0, False), ("chatty", 90.0, True)):
    feed(speed_kmh=speed)
    t = listening(level)
    until(lambda: False, 1.6)
    Quiet.lines = []
    n = len(ASKED)
    check(bool(until(lambda: Quiet.lines, 4)) == talks, f"small talk: {level} at {speed:.0f} km/h {'talks' if talks else 'stays quiet'}")
    t.halt.set()
    time.sleep(1.2)
check("quiet stretch of road" in ASKED[-1]["messages"][-1]["content"], "and it's told it's only small talk")
c2 = talk.Chat()
c2.add("a", "b")
for i in range(5):
    c2.add_event(str(i))
check([q for q, _ in c2.turns] == ["a", talk.EVENT, talk.EVENT], "its own remarks don't push the talk out of memory")

print("The page")
p = c.get("/talk").get_data(as_text=True)
check("Talk to Dispatch" in p and "Pick a button" in p, "opens for the driver on this PC")
check("Open the setup guide" in p and re.search(r'href="http[^"]+/dispatch-setup.html"', p) and c.get("/static/guides/dispatch-setup.html").status_code == 200, "it points to the setup guide, here and on the website")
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
post("/talk", {"action": "save", "persona": "joe"})
p = c.get("/talk").get_data(as_text=True)
check(re.search(r'value="joe" selected', p) and "Joe answered" in p, "Joe can be picked")
post("/talk", {"action": "rewrite", "who": "joe", "text": "You are Joe of {company}, polite as a priest.\r\nNever swear {or else}."})
with app.app_context():
    check(talk.who_is("joe") == "You are Joe of {company}, polite as a priest.\nNever swear {or else}." and "foul-mouthed" in talk.who_is("joe", True) and "sarcastic" in talk.who_is("jackson"), "a personality can be rewritten, and only that one")
ask("How much money do we have?", dict(cf, persona="joe"))
sysmsg = ASKED[-1]["messages"][0]["content"]
check("polite as a priest" in sysmsg and "{or else}" in sysmsg and "{company}" not in sysmsg and "foul-mouthed" not in sysmsg and "Never guess or invent a number" in sysmsg, "it talks that way, and the rules stay")
html = c.get("/talk?who=joe").get_data(as_text=True)
check("polite as a priest" in html and "Back to the original" in html and "polite as a priest" not in c.get("/talk?who=jackson").get_data(as_text=True), "the page shows it, with a way back")
with app.app_context():
    talk.rewrite("joe", "# Jackson\nYou are Jackson, a 30-year veteran.")
    told = []
    _post = talk._post

    def _hear(_url, data, **_k):
        told.append(json.loads(data)["messages"][0]["content"])
        raise OSError("not now")
    talk._post = _hear
    try:
        for who in ("joe", "jackson"):
            try:
                talk.ask_ai("Who are you?", dict(talk.DEFAULTS, persona=who), "x", "Sam", "Test")
            except talk.NoAnswer:             # only what it was told counts
                pass
    finally:
        talk._post = _post
    check(len(told) == 2 and "you are Joe and never call yourself anything else" in told[0] and "never call yourself" not in told[1], "Joe stays Joe when his words say Jackson; an unchanged one is told nothing more")
post("/talk", {"action": "rewrite", "who": "joe", "text": "x" * 9000})
with app.app_context():
    check(len(talk.who_is("joe")) == talk.WHO_MAX, "not longer than the AI can hold")
post("/talk", {"action": "original", "who": "joe"})
with app.app_context():
    check(talk.who_is("joe") == talk.PERSONAS["joe"], "and back to the original")
    check(not talk.rewrite("jackson", talk.PERSONAS["jackson"].replace("\n", "\r\n")) and not talk.rewrite("jackson", "  "), "saving it unchanged or empty keeps the original")
post("/talk", {"action": "create", "name": "Captain  Denver", "text": "You are an old ship's captain at {company}. Call the truck a boat."})
with app.app_context():
    check(talk.people() == {"own1": {"name": "Captain Denver", "text": "You are an old ship's captain at {company}. Call the truck a boat."}}, "a new personality can be made")
post("/talk", {"action": "save", "persona": "own1"})
html = c.get("/talk").get_data(as_text=True)
check(re.search(r'value="own1" selected', html) and "Captain Denver answered" in html, "and picked")
ask("Captain Denver, how much money do we have?", dict(cf, persona="own1"))
body = ASKED[-1]
check("Your name is Captain Denver." in body["messages"][0]["content"] and "Call the truck a boat" in body["messages"][0]["content"] and "{company}" not in body["messages"][0]["content"] and body["options"]["temperature"] == 0.6, "and it answers in its own way")
with app.app_context():
    check(talk.unnamed("Captain Denver, how far is it?", "own1") == "how far is it?" and talk.unnamed("How far is Denver?", "own1") == "How far is Denver?", "its name isn't taken for a city")
html = post("/talk", {"action": "create", "name": "joe", "text": "typed this"}).get_data(as_text=True)
check("typed this" in html, "a name that's taken is refused, and nothing typed is lost")
post("/talk", {"action": "create", "name": "", "text": "x"})
post("/talk", {"action": "create", "name": "Nobody", "text": " "})
post("/talk", {"action": "create", "name": "<b>Eve</b>", "text": "</textarea><script>bad()</script>"})
html = c.get("/talk?who=own2").get_data(as_text=True)
check("<b>Eve" not in html and "<script>bad()" not in html, "what's typed can't break the page")
post("/talk", {"action": "rewrite", "who": "own1", "name": "Captain", "text": "Ahoy."})
with app.app_context():
    check(len(talk.people()) == 2 and talk.people()["own1"] == {"name": "Captain", "text": "Ahoy."}, "it can be renamed and rewritten")
post("/talk", {"action": "delete", "who": "joe"})
post("/talk", {"action": "delete", "who": "own1"})
post("/talk", {"action": "delete", "who": "own2"})
with app.app_context():
    check(not talk.people() and talk.cfg()["persona"] == "dispatch" and "foul-mouthed" in talk.who_is("joe"), "and deleted, when the dispatcher takes over; the built-in ones stay")
    check(next(talkup.topics("own1")) in talkup._ANYONE, "small talk fits anyone")
post("/talk", {"action": "save", "persona": "joe"})
post("/talk", {"action": "save", "persona": "nobody", "speak": "loud"})
post("/talk", {"action": "save", "speak": "all"})
post("/talk", {"action": "save", "speak": "loud"})
with app.app_context():
    check(talk.cfg()["persona"] == "joe", "and only someone who exists")
    check(talk.cfg()["speak"] == "all", "how much it speaks up is kept")
check(post("/talk", {"action": "forget"}).status_code in (200, 302), "a new conversation with nothing on is fine")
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
