"""Shared World Events (fmpro/jointevents.py): three linked companies get the same event and bring relief to one goal together.
Three real copies running, like jointproject_test.py.

    python tests/jointevents_test.py
"""
import json
import os
import random
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["FMP_RELAY_NO_AGENT"] = "1"

from buyout_test import open_company, setup  # noqa: E402
from linked_test import Copy, truck  # noqa: E402
from linkup_test import MODS  # noqa: E402
from fmpro import bigprojects as bp, cargomarket as cm, db, gametime, i18n, jointevents as je, linked, linkup as lk, relay, relief, worldevents as we  # noqa: E402

FAILS, DAY = [], gametime.DAY
# in every company: a clock, one of its loads delivered, and what the tests ask for
HELP = """
import random, time, json
from fmpro import jointevents as je, relief, worldevents as we, gametime
RNG = random.Random(3)
def clock(days): cm.state(); db.ex("UPDATE cargo_market SET minute=?", (days * 1440.0,))
def ev(): return db.one("SELECT * FROM world_events ORDER BY id DESC LIMIT 1")
def rl(): return db.one("SELECT * FROM relief ORDER BY event_id DESC LIMIT 1")
def led(cat): return round(db.val("SELECT SUM(amount) FROM ledger WHERE category=?", (cat,), 0) or 0, 2)
def deliver(n=1):
    for x in db.q("SELECT c.* FROM contracts c JOIN relief_loads l ON l.contract_id=c.id WHERE c.status='open' ORDER BY c.id LIMIT ?", (n,)):
        uid = db.val("SELECT id FROM users WHERE role='owner'")
        j = db.insert("jobs", user_id=uid, game=x["game"], status="delivered", cargo=x["cargo"], source_city=x["source_city"], destination_city=x["destination_city"], revenue=2000, income=2000,
                      driven_km=900, planned_km=900, started_at=time.time(), finished_at=time.time(), contract_id=x["id"])
        db.update("contracts", x["id"], job_id=j, status="completed", assigned_user_id=uid, completed_at=time.time())
    we.process(RNG)
def ready():
    db.set_setting("world_events_on", "1"); db.set_setting("weather_on", "0"); db.set_setting("market_on", "0"); quiet()
def quiet():
    for g in ("ats", "ets2"):
        for b in "01": db.set_setting(f"world_quiet_{g}_{b}", "999999999:0.5")
def finish():
    db.ex("UPDATE world_events SET stage='over', start_min=0, end_min=1, over_min=2 WHERE stage!='calm'"); db.ex("UPDATE relief SET status='missed', joint=-1 WHERE status='going'")
    db.ex("UPDATE contracts SET status='cancelled' WHERE status='open' AND title LIKE 'Relief%'")
"""


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    from e2e_test import start_licence_server
    srv, _lic = start_licence_server()
    srv.relay.PER_LINK_PER_SEC = 1000
    tmp = tempfile.mkdtemp(prefix="fmp-events-own-")
    a, b = Copy("Alpha Freight"), Copy("Bravo Lines")
    app = open_company(tmp)
    own = {}
    exec(f"{MODS}\n{HELP}", own)  # nosec B102  # the same helpers here as in the copies
    try:
        with app.app_context():
            c, post_ = setup(app, "Dans Own", "DAN")
            from flask import g

            def post(url, data=None):
                g.pop("user", None)
                return post_(url, data)

            def get(url):
                g.pop("user", None)
                return " ".join(c.get(url).get_data(as_text=True).split())
            post("/login", {"username": "boss", "password": "secret12"})
            me, rng = db.val("SELECT id FROM users WHERE username='boss'"), random.Random(5)
            truck(me)
            for x in (a, b):
                x.run = lambda code, x=x: x.do(f"exec({code!r})")
                x.run(f"{MODS}\n{HELP}")
                x.do("db.set_setting('hos_enabled', '0')")
                code = x.do("__import__('re').search('code=([A-Z0-9-]+)', web('/relay/invite/%d' % dan).headers['Location']).group(1)")
                for _ in range(60):
                    try:
                        relay.join(code)
                        break
                    except Exception:  # noqa: BLE001  # its first check-in with the server
                        time.sleep(0.5)

            def sync(n=2):
                for _ in range(n):
                    for x in (a, b):
                        x.run("linked.pump()")
                    with linked._lock:
                        linked._fetch.clear()
                    for j in relay.load()["joined"]:
                        linked.poke(j["link_id"])
                    db.ex("UPDATE link_reports SET next_at=0")
                    linked.pump(time.time() + 1)
                    we.process(rng)
                    for x in (a, b):
                        x.run("we.process(RNG)")
            for _ in range(40):
                sync(1)
                if len(lk.peers()) == 2 and a.do("lk.peers()") and b.do("lk.peers()"):
                    break
                time.sleep(0.25)
            asrc = next(x["src"] for x in lk.peers() if x["company"].startswith("Alpha"))
            ev, rl, led = own["ev"], own["rl"], own["led"]
            say = "[r['text'] for r in db.q('SELECT text FROM notifications ORDER BY id DESC LIMIT 40')]"
            days = {"own": 100, "a": 300, "b": 50}

            def clocks(**add):
                for k, x in (("own", None), ("a", a), ("b", b)):
                    days[k] += add.get(k, 0)
                    x.run(f"clock({days[k]})") if x else own["clock"](days[k])

            def make(kind="hurricane", strength=2, where=None):
                """An event of ours, with its warning, a day and a half ahead."""
                m = days["own"] * DAY
                e = we.post("ats", 1, m, rng, kind)
                db.update("world_events", e, forecast=strength, strength=strength, start_min=m + 1.5 * DAY, end_min=m + 5.5 * DAY, over_min=m + 8 * DAY, places=json.dumps(where or ["Texas", "Louisiana"]))
                return e
            one = lambda e: db.one("SELECT * FROM world_events WHERE id=?", (e,))  # noqa: E731

            print("Asking for it")
            own["ready"](), a.run("ready()")
            clocks()
            e = make()
            sync()
            x = a.do("ev()")
            check(x and x["uuid"] == one(e)["uuid"] and x["kind"] == "hurricane" and json.loads(x["places"]) == ["Texas", "Louisiana"] and x["link_from"] == "Dans Own" and x["stage"] == "warning", "the linked company gets the same event")
            check(abs(x["start_min"] - (days["a"] + 1.5) * DAY) < 60 and abs(x["end_min"] - x["start_min"] - 4 * DAY) < 5 and abs(x["over_min"] - x["end_min"] - 2.5 * DAY) < 5, "on its own game clock, and as long")
            check(not b.do("ev()"), "one with World Events off doesn't")
            check(any("hurricane" in t for t in a.do(say)), "its people are warned like for any other")
            sync()
            check(one(e)["link_goal"] == 8 == a.do("je.shared(ev())['goal']"), "two companies share a goal of 8 where one alone needs 5")
            page = get("/world-events")
            check("Shared with Alpha Freight." in page and "Shared by Dans Own." in a.do("page('/world-events')"), "both cards say who it's shared with")
            check("data-relief" not in page, "and don't tell how strong it gets before it starts")
            b.run("ready()")
            db.ex("DELETE FROM link_sent WHERE slot LIKE 'event:%'")
            sync(3)
            check(b.do("ev()['uuid']") == one(e)["uuid"] and one(e)["link_goal"] == 10 == b.do("je.shared(ev())['goal']"), "the third turns World Events on and is in: a goal of 10")
            check(dict(b.do("je.shared(ev())['firms']")) == {"Dans Own": 0, "Alpha Freight": 0}, "it hears of the others through the company in the middle")

            print("One goal")
            clocks(own=2, a=2)
            sync(3)
            check(one(e)["stage"] == "on" == a.do("ev()['stage']") and b.do("ev()['stage']") == "warning", "it starts where the clock ran, and not where it didn't")
            r = rl()
            check((r["joint"], r["goal"], r["others"]) == (1, 10, 0) and a.do("rl()['goal']") == 10 and not b.do("rl()"), "relief begins there, with the shared goal")
            check(r["bonus"] == a.do("rl()['bonus']") == 2200, f"the bonus is that of a company by itself: {r['bonus']}")
            check(any("You and your linked companies need 10 loads together" in n["text"] for n in db.q("SELECT text FROM notifications")), "and everyone's told it's together")
            own["deliver"](2), a.run("deliver(3)")
            sync(3)
            check((rl()["done"], rl()["others"]) == (2, 3) and a.do("[rl()['done'], rl()['others']]") == [3, 2], "each counts its own loads and the other's")
            check(dict(b.do("je.shared(ev())['firms']")) == {"Dans Own": 2, "Alpha Freight": 3}, "the third sees them too")
            page = get("/world-events")
            check("5 of 10 delivered" in page and "you (2)" in page and "Alpha Freight (3)" in page and "one goal for all your linked companies" in page, "the card shows who brought what")
            sync(2)
            check((rl()["done"], rl()["others"]) == (2, 3), "telling it again counts nothing twice")
            db.ex("DELETE FROM link_sent WHERE slot LIKE 'event:%'")
            sync(1)
            check(a.do("[rl()['done'], rl()['others']]") == [3, 2], "nor does an old message")

            print("Out of time, then reached")
            clocks(own=7)
            sync(2)
            check(rl()["status"] == "missed" and one(e)["stage"] == "over" and "you get the bonus too" not in get("/dispatch"), "our own time is up at 5 of 10")
            check(led("relief bonus") == 0, "no bonus yet")
            check(a.do("rl()['status']") == "going", "the other company goes on")
            a.run("deliver(3)")
            sync(2)
            check(a.do("rl()['done']") == 6 and a.do("db.val(\"SELECT COUNT(*) FROM contracts c JOIN relief_loads l ON l.contract_id=c.id WHERE c.status='open'\")") == 2, "only as many loads are posted as are still needed by all")
            a.run("deliver(2)")
            sync(3)
            check(a.do("rl()['status']") == "done" and a.do("led('relief bonus')") == a.do("rl()['bonus']") > 0, "it reaches the goal and gets its bonus")
            check(rl()["status"] == "done" and led("relief bonus") == rl()["bonus"] > 0, "and so do we, as we brought two")
            sync(2)
            check(db.val("SELECT COUNT(*) FROM ledger WHERE category='relief bonus'") == 1, "once")
            clocks(b=2)
            sync(3)
            check(b.do("ev()['stage']") == "on" and b.do("[rl()['joint'], rl()['goal'], rl()['others'], rl()['status']]") == [-1, 5, 0, "going"], "the third starts after that: it has a goal of its own")
            b.run("deliver(1)")
            sync(2)
            check(b.do("rl()['done']") == 1 and dict(je.shared(one(e))["firms"])["Bravo Lines"] == 0, "and its loads count there only")

            print("Nothing brought, nothing paid")
            for x in (a, b):
                x.run("finish(); quiet()")
            own["finish"](), own["quiet"]()
            e = make("flood", 1, ["Texas"])
            sync(3)
            check(a.do("ev()['uuid']") == one(e)["uuid"] == b.do("ev()['uuid']") and one(e)["link_goal"] == 6, "the next one: a goal of 6 for three")
            clocks(own=2, a=2, b=2)
            sync(3)
            paid = led("relief bonus")
            a.run("deliver(3)"), b.run("deliver(3)")
            sync(3)
            check(rl()["status"] == "done" and rl()["bonus"] == 0 and led("relief bonus") == paid and any("no bonus for you" in n["text"] for n in db.q("SELECT text FROM notifications")), "the other two do all of it: we're told, and get no bonus")
            check(not db.val("SELECT COUNT(*) FROM contracts c JOIN relief_loads l ON l.contract_id=c.id WHERE c.status='open'"), "our waiting loads go")
            check("no bonus for you" in get("/world-events"), "and the card says so")

            print("Two at the same moment")
            for x in (a, b):
                x.run("finish(); quiet()")
            own["finish"](), own["quiet"]()
            b.run("db.set_setting('events_link_accept', '0')")
            mine = make("wildfire", 2, ["California"])
            a.run(f"we.post('ats', 1, {days['a'] * DAY}, RNG, 'tornado')")
            sync(3)
            live = "[e['uuid'] for e in db.q(\"SELECT uuid FROM world_events WHERE stage IN ('warning','on')\")]"
            here = [r["uuid"] for r in db.q("SELECT uuid FROM world_events WHERE stage IN ('warning','on')")]
            check(len(here) == 1 and a.do(live) == here, "one of the two comes to nothing, and both have the other")
            check(db.val("SELECT COUNT(*) FROM world_events WHERE stage='calm'") + a.do("db.val(\"SELECT COUNT(*) FROM world_events WHERE stage='calm'\")") == 1, "only one of them gave way")
            check(not b.do(live), "a company that doesn't share gets neither")
            check(mine and "Came to nothing" in get("/world-events") + a.do("page('/world-events')"), "it's in the list of earlier ones")

            print("One of them is further")
            for x in (a, b):
                x.run("finish(); quiet()")
            own["finish"](), own["quiet"]()
            theirs = f"db.ex(\"UPDATE world_events SET start_min={(days['a'] - 1) * DAY}, end_min={(days['a'] + 3) * DAY}, over_min={(days['a'] + 5) * DAY}, stage='on', strength=2, uuid='{{0}}' WHERE id=(SELECT MAX(id) FROM world_events)\")"
            a.run(f"we.post('ats', 1, {(days['a'] - 3) * DAY}, RNG, 'cold'); " + theirs.replace("{0}", "e" * 32))
            e = make()
            sync(3)
            check(one(e)["stage"] == "calm" and ev()["uuid"] == "e" * 32 and ev()["start_min"] >= (days["own"] + 1) * DAY, "a warning nobody has yet gives way to one that's going on, and that's a day ahead here")

            print("Its own is going on already")
            for x in (a, b):
                x.run("finish(); quiet()")
            own["finish"](), own["quiet"]()
            a.run(f"we.post('ats', 1, {(days['a'] - 3) * DAY}, RNG, 'cold'); " + theirs.replace("{0}", "f" * 32) + "; db.set_setting('events_link_accept', '0')")
            e = make()
            clocks(own=2)
            sync(2)
            a.run("db.set_setting('events_link_accept', '1')")
            db.ex("DELETE FROM link_sent WHERE slot LIKE 'event:%'")
            sync(3)
            check(a.do("ev()['kind']") == "cold" and one(e)["stage"] == "on", "both under way: each finishes its own first")
            a.run("finish()")
            sync(2)
            check(a.do("ev()['uuid']") == one(e)["uuid"], "then it takes the one that's going on")

            print("Stopping")
            clocks(a=2)
            sync(3)
            own["deliver"](1), a.run("deliver(1)")
            sync(3)
            check(rl()["goal"] == 5 and (rl()["done"], rl()["others"]) == (1, 1), "two share it, and a goal that was running stays as it was")
            a.run("db.set_setting('events_link_accept', '0')")
            sync(3)
            check(a.do("[rl()['joint'], rl()['goal'], rl()['others'], rl()['done']]") == [0, 5, 0, 1], "the setting off: its goal is its own again")
            check((rl()["goal"], rl()["others"]) == (5, 1), "what it brought still counts here")
            a.run("db.set_setting('events_link_accept', '1')")
            db.ex("DELETE FROM link_sent WHERE slot LIKE 'event:%'")
            sync(3)
            check(a.do("[rl()['joint'], rl()['goal'], rl()['others']]") == [1, 5, 1], "on again: it's in again")
            entry = next(j for j in relay.load()["joined"] if (j.get("company") or "").startswith("Alpha"))
            relay.leave(entry["link_id"])
            sync(1), a.run("db.ex('DELETE FROM link_peers'); je.sync(time.time()); we.process(RNG)")
            check(a.do("[rl()['joint'], rl()['goal']]") == [0, 5] and a.do("ev()['stage']") == "on", "the link ends: the event stays, with a goal of its own")
            check(not any(x["src"] == asrc for x in lk.peers()) and rl()["others"] == 1, "and here what they brought stays")

            print("What arrives is checked")
            src, now = "0123456789ab", time.time()
            db.ex("INSERT INTO link_peers(src, company, uid, link_id, at) VALUES (?,?,?,?,?)", (src, "Evil Co", None, "x", now))
            good = {"kind": "hurricane", "places": ["Texas"], "city_id": "", "forecast": 2, "strength": 2, "goal": 5, "fixed": False, "starts": 1, "lasts": 4, "after": 2, "firms": [{"company": "Evil Co", "loads": 0}]}
            base = {"v": 1, "kind": "event", "uuid": "a" * 32, "at": now, "game": "ats", "company": "Evil Co", "src": src, "to": linked.source(), "ref": "b" * 32, "state": "warning", "truck": {}, "abs": None}

            def tries(p):
                try:
                    return linked._clean(p)
                except Exception:  # noqa: BLE001
                    return None
            check(tries(dict(base, event=good)), "a good one passes")
            bad = [{"kind": "zombies"}, {"places": []}, {"places": ["a"] * 4}, {"strength": 3}, {"forecast": 9}, {"goal": 1e9}, {"lasts": 1e9}, {"lasts": float("nan")}, {"city_id": "../x"}, {"city_id": "houston"},
                   {"firms": [{"company": "x", "loads": -5}]}, {"kind": "strike"}]
            check(not any(tries(dict(base, event=dict(good, **x))) for x in bad), "and none of the bad ones")
            check(not tries(dict(base, kind="eventask", state="on", loads=1e6)) and not tries(dict(base, kind="eventask", state="zzz", loads=1)), "nor a silly count")
            check(je.take(dict(tries(dict(base, event=good)), ref=one(e)["uuid"])) == "off", "nobody takes over an event of ours")
            check(je.take(dict(tries(dict(base, kind="eventask", state="on", loads=5)), ref="c" * 32)) == "off", "or counts for one that isn't")
            own["finish"](), own["quiet"]()
            je.take(tries(dict(base, event=dict(good, places=["Atlantis"]))))
            we.process(rng)
            check(ev()["uuid"] != "b" * 32, "places that aren't on our map: not taken")

            for lang in ("de", "pl", "es", "fr"):
                for t in ("Shared with Alpha Freight.", "Shared by Alpha Freight.", "Share World Events", "you (3)", "Each company has it on its own game clock.",
                          "🚨 Relief loads needed: Hurricane in Texas. You and your linked companies need 8 loads together, and yours are in Dispatch.",
                          "🚨 Relief goal reached: Hurricane in Texas. Your linked companies brought all the loads, so there's no bonus for you."):
                    if i18n.tr(t, lang) == t:
                        check(False, f"{lang}: {t}")
    finally:
        a.close(), b.close()
        srv.shutdown() if hasattr(srv, "shutdown") else None
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
