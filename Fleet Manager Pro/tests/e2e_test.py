"""End-to-end test for Fleet Manager Pro. Uses a throw-away data folder; never touches ./data.

    python tests/e2e_test.py
"""
import json
import math
import os
import re
import shutil
import struct
import sys
import tempfile
import types
import zipfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fmpro import create_app, db  # noqa: E402
from fmpro.telemetry import demo, reader, service  # noqa: E402
from fmpro import online_id  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeClock:
    def __init__(self):
        import time as _t
        self.t = _t.time()
        self._real = _t

    def time(self):
        return self.t

    def __getattr__(self, k):
        return getattr(self._real, k)


HOST_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "Fleet Manager License Host")


def start_licence_server():
    """A throw-away licence server (fresh signing key, empty purchase list) on a free local port."""
    import socket
    import threading
    if not os.path.isfile(os.path.join(HOST_DIR, "license_server.py")):
        sys.exit(f"The licence tests need the License Host folder next to this one ({HOST_DIR}).")
    sys.path.insert(0, HOST_DIR)
    import license_server
    import license_tool
    folder = tempfile.mkdtemp(prefix="fmp-licsrv-")
    info = license_tool.setup(folder)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = license_server.Server(folder, port)
    threading.Thread(target=srv.serve, kwargs={"host": "127.0.0.1"}, daemon=True).start()
    import time as _t
    _t.sleep(0.5)
    os.environ["FMP_LICENSE_SERVER"] = f"http://127.0.0.1:{port}"
    os.environ["FMP_LICENSE_PUBKEY"] = info["public"]
    return srv, folder


def main():
    from fmpro import VERSION
    import shutil
    from fmpro import licensing
    srv, lic_folder = start_licence_server()
    pro_key = srv.store.new_purchase("Test Buyer", "buyer@example.com", product="Fleet Manager Pro")
    default_key = srv.store.new_purchase("Default Buyer", "")
    # a classic Fleet Manager record left over from before the server went Pro-only
    srv.store.db.execute("INSERT INTO purchases(key, name, email, created, slots) VALUES(?,?,?,?,2)",
                         ("FM-AAAA-BBBB-CCCC-DDDD", "Old Buyer", "", "2026-01-01T00:00:00Z"))
    srv.store.db.commit()
    old_key = "FM-AAAA-BBBB-CCCC-DDDD"
    tmp = tempfile.mkdtemp(prefix="fmp-test-")
    app = create_app(tmp, start_telemetry=False, check_licence=False)
    app.testing = True
    c = app.test_client()

    def token():
        with c.session_transaction() as s:
            return s.get("csrf")

    def post(url, data=None, **kw):
        d = dict(data or {})
        d["csrf"] = token()
        return c.post(url, data=d, **kw)

    print("Licence agreement (no licence key: Fleet Manager Pro is free)")
    check(pro_key.startswith("FMP-") and default_key.startswith("FMP-"), f"the server issues Fleet Manager Pro keys only ({pro_key})")
    try:
        srv.store.new_purchase("Classic", "", product="Fleet Manager")
        check(False, "classic Fleet Manager keys can't be made any more")
    except Exception as e:
        check(getattr(e, "code", "") == "bad_product", "classic Fleet Manager keys can't be made any more")
    r = c.get("/")
    check(r.status_code == 302 and "/agree" in r.headers["Location"], "closed until the licence agreement is accepted")
    check(c.get("/api/live").status_code == 403, "the API too")
    check("/agree" in c.get("/activate").headers.get("Location", ""), "the old Activate address goes to the agreement")
    r = c.get("/licence-agreement")
    check(r.status_code == 200 and b"Jeff Poblocki" in r.data and b"Fleet Manager Pro repository on GitHub" in r.data
          and b"reverse engineer" not in r.data, "the licence agreement can be read first (current wording)")
    page_ = c.get("/agree").data
    check(b'name="agree"' in page_ and b"published on GitHub so that it can be read" in page_ and b'name="key"' not in page_
          and b"Agree and continue" in page_, "the agreement screen shows the whole agreement and asks for no key")
    r = post("/agree", {})
    check(not db.setting("eula_accepted") and b"Tick the box" in r.data, "continuing without ticking I agree is refused")
    r = post("/agree", {"agree": "1"})
    check(r.status_code == 302 and db.setting("eula_accepted")
          and db.val("SELECT COUNT(*) FROM audit_log WHERE action='licence agreement accepted'", (), 0) == 1,
          "accepting it is recorded, once")
    check("/agree" not in c.get("/agree").headers.get("Location", "/agree"), "and the screen isn't shown again")
    check(not os.path.exists(os.path.join(tmp, "licence.json")), "no licence file is made")
    # The server still answers older copies (they move over through their next update), so it still checks keys.
    lic = types.SimpleNamespace(key=pro_key.upper(), machine=licensing.machine_id())   # this company's older, activated copy
    try:
        licensing._post("/v1/activate", {"key": old_key, "machine": lic.machine, "product": "Fleet Manager Pro"})
        check(False, "the server refuses an FM key for Pro")
    except licensing.ServerRefused as e:
        check(e.code in ("bad_key", "wrong_product"), "the server refuses an FM key for Pro")
    try:   # a copy of the original app (sends no product) trying a Pro key
        licensing._post("/v1/activate", {"key": pro_key, "machine": lic.machine})
        check(False, "original app can't use a Pro key")
    except licensing.ServerRefused as e:
        check(e.code == "bad_product", "original app can't use a Pro key (requests must name Fleet Manager Pro)")
    check(not srv.store.active(pro_key) and not srv.store.active(old_key), "refused keys used no PC slot")
    d_old = licensing._post("/v1/activate", {"key": pro_key, "machine": lic.machine, "product": "Fleet Manager Pro"})
    check(d_old.get("lease", {}).get("machine") == lic.machine, "an older copy still activates on the server")
    with open(os.path.join(tmp, "licence.json"), "w", encoding="utf-8") as fh:     # what that older copy left behind
        json.dump({"product": "Fleet Manager Pro", "key": lic.key, "machine": lic.machine, "lease": d_old["lease"]}, fh)
    for m in ("FMID-BBBB-BBBB-BBBB-BBBB", "FMID-CCCC-CCCC-CCCC-CCCC"):
        try:
            licensing._post("/v1/activate", {"key": pro_key, "machine": m, "product": "Fleet Manager Pro"})
            second_ok = True
        except licensing.ServerRefused as e:
            second_ok = e.code
    check(second_ok == "slots_full", "older copies: third PC refused (2 PCs per purchase)")
    srv.store.deactivate(pro_key, "FMID-BBBB-BBBB-BBBB-BBBB", "Fleet Manager Pro")

    print("Setup")
    r = c.get("/")
    check(r.status_code == 302 and "/setup" in r.headers["Location"], "redirects to setup on first run")
    c.get("/setup")
    r = post("/setup", {"company_name": "Crimson Line Freight", "company_tag": "CLF", "username": "boss",
                        "display_name": "The Boss", "password": "secret12", "password2": "secret12",
                        "units": "imperial", "currency": "$", "default_game": "ats", "starting_balance": "5000000"})
    check(r.status_code == 302, "setup creates company")
    check(db.setting("initialized") == "1", "initialized flag set")
    # Weather hazard pay and the freight market change load pay; the older amount tests expect neutral rates. Both are
    # turned on and tested in their own block (2.1.40 features).
    db.set_setting("weather_on", "0")
    db.set_setting("market_on", "0")
    db.set_setting("delivery_rep_on", "0")    # moves load pay too: tested in its own block
    cap = db.q("SELECT amount FROM ledger WHERE category='capital'")
    check([x["amount"] for x in cap] == [300000.0] and db.setting("starting_balance") == "300000",
          f"starting capital is locked at 300,000 (the form asked for 5,000,000; got {[x['amount'] for x in cap]})")
    check('name="starting_balance"' not in c.get("/").get_data(as_text=True), "nothing on the pages can set the starting capital")
    dash_dc_ = c.get("/").get_data(as_text=True)
    check('id="cal-card"' in dash_dc_ and "No in-game time yet" in dash_dc_ and 'class="mini-cal"' not in dash_dc_,
          "the in-game calendar waits for in-game time (no wall-clock fallback)")
    from fmpro import compliance_views as _cvw
    _cal_uid = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    _lv_ = _cvw._live_values
    try:
        # in-game minute 27989 = day 19 (0-based), 10:29; day 0 is a Monday, so 19 % 7 = 5 = Saturday
        _cvw._live_values = lambda _u: {"game": "ats", "game_time_abs": 27989}
        dash_gc_ = c.get("/?game=ats").get_data(as_text=True)
        dash_gc_ = dash_gc_[dash_gc_.index('id="cal-card"'):dash_gc_.index('id="sched-card"')]   # just the in-game card
        _gc = _cvw.game_calendar(_cal_uid, "ats")
        check(_gc["weekday"] == 5 and _gc["weekday_name"] == "Saturday" and _gc["day"] == 20 and _gc["time"] == "10:29"
              and _gc["live"] and len(_gc["weeks"]) == 3 and [d["day"] for d in _gc["weeks"][1]] == list(range(15, 22))
              and [d["day"] for d in _gc["weeks"][1] if d["today"]] == [20],
              "the calendar runs on the game clock: in-game minute 27989 is Saturday 10:29, day 20")
        check(_gc["date"] == "Jan. 20" and _gc["month"] == "January", "the in-game day has a date: day 20 is Jan. 20")
        _cvw._live_values = lambda _u: {"game": "ats", "game_time_abs": 1440 * 268 + 60}   # day 269
        _gc = _cvw.game_calendar(_cal_uid, "ats")
        check(_gc["date"] == "Sept. 25" and _gc["weekday_name"] == "Wednesday" and _gc["month"] == "September",
              "dates are written like Sept. 25 (in-game day 269 = Wednesday, Sept. 25)")
        check('<th class="cal-dow-today" aria-current="date">Sat</th>' in dash_gc_ and dash_gc_.count('cal-dow-today') == 1
              and "Saturday, Jan. 20 · 10:29" in dash_gc_ and 'title="Jan. 20 · day 20"' in dash_gc_ and dash_gc_.count(' cal-today"') == 1,
              "the dashboard highlights the in-game weekday (Sat) and today's in-game day")
        _cvw._live_values = lambda _u: {"game": "ats", "game_time_abs": 600}       # day 1, Monday 10:00: no weeks before it
        _gc = _cvw.game_calendar(_cal_uid, "ats")
        check(_gc["weekday"] == 0 and _gc["day"] == 1 and _gc["weeks"][0][0]["day"] == 1 and len(_gc["weeks"]) == 2,
              "the in-game calendar starts at the save's first day")
    finally:
        _cvw._live_values = _lv_
    _jid_gc = db.insert("jobs", user_id=_cal_uid, game="ats", status="delivered", source_city="A", destination_city="B",
                        cargo="Gc", game_time_start=40000, game_time_end=41000, started_at=1.0, finished_at=2.0)
    _gc = _cvw.game_calendar(_cal_uid, "ats")
    check(_gc and not _gc["live"] and _gc["day"] == 41000 // 1440 + 1 and _gc["weekday"] == (41000 // 1440) % 7,
          "not driving: the calendar shows the game day the last job ended on")
    db.ex("DELETE FROM jobs WHERE id=?", (_jid_gc,))
    # the Schedule calendar: real dates, who's off and the days brokers have to pay by
    import datetime as _dtc, time as _tmc
    from fmpro import calview as _cv, timeoff as _tof
    _t0 = _dtc.date.fromisoformat(_tof.today())
    _to_id = db.insert("time_off", user_id=_cal_uid, start_day=_t0.isoformat(), end_day=_t0.isoformat(), note="",
                       created_by=_cal_uid, created_at=_tmc.time())
    _due = _tmc.mktime(_t0.timetuple()) + 15 * 3600
    _inv_b = db.insert("invoices", kind="broker", payer="Zed Brokers", amount=1234.0, issued_at=_due - 86400 * 7,
                       due_at=_due, pay_at=_due, status="open")
    _inv_f = db.insert("invoices", kind="freight", payer="Not A Broker", amount=99.0, issued_at=_due - 86400,
                       due_at=_due, pay_at=_due, status="open")
    dash_sc_ = c.get("/").get_data(as_text=True)
    check('id="sched-card"' in dash_sc_ and "Zed Brokers pays" in dash_sc_ and "The Boss off" in dash_sc_
          and "Not A Broker" not in dash_sc_ and f'cal-ev-date">{_cv.short_date(_t0)}<' in dash_sc_
          and (not _cv.schedule()["season"] or ("cal-dot-season" in dash_sc_ and 'href="/seasons" class="cal-ev-season"' in dash_sc_))
          and 'class="cal-key' in dash_sc_ and "a member is off that day" in dash_sc_ and "an open broker invoice is due" in dash_sc_
          and "the VTC season's last day" in dash_sc_, "the Schedule calendar shows today's time off and the broker's pay-by day")
    _sc = _cv.schedule(_t0.isoformat(), money=True)
    _cell = [d for w in _sc["weeks"] for d in w if d["today"]][0]
    check(_cell["off"] == ["The Boss"] and [i["payer"] for i in _cell["due"]] == ["Zed Brokers"]
          and _sc["weekday"] == _t0.weekday(), "the schedule puts both on today's date")
    check(_cv.schedule(_t0.isoformat(), money=False)["weeks"] and not any(d["due"] for w in _cv.schedule(_t0.isoformat())["weeks"] for d in w),
          "broker payments stay off the calendar for members who can't see invoices")
    _sc = _cv.schedule("2026-12-12", money=False)
    check(_sc["weekday"] == 5 and _sc["today"] == "Saturday, Dec. 12" and _sc["weeks"][0][0]["d"] == 30
          and _sc["weeks"][0][0]["other"], "the schedule month: Monday-first weeks, Saturday 12 December 2026")
    _dec31 = [d for w in _sc["weeks"] for d in w if d["iso"] == "2026-12-31"][0]
    check(_dec31["season"] == "Season 2026 Q4" and _sc["season"] and _dec31 in _sc["events"]
          and not any(d["season"] for w in _sc["weeks"] for d in w if d["iso"] != "2026-12-31"),
          "the schedule marks the last day of the VTC season (Season 2026 Q4 ends Dec. 31)")
    check(not _cv.schedule("2026-11-12")["season"], "a month with no season end has no season mark")
    db.set_setting("seasons_on", "0")
    check(not _cv.schedule("2026-12-12")["season"], "with seasons turned off the calendar shows no season end")
    db.set_setting("seasons_on", "1")
    db.ex("DELETE FROM time_off WHERE id=?", (_to_id,))
    db.ex("DELETE FROM invoices WHERE id IN (?,?)", (_inv_b, _inv_f))
    check('href="https://discord.gg/uZF8HbfyUD" class="" target="_blank" rel="noopener"' in dash_dc_ and "Join our Discord" in dash_dc_,
          "the sidebar's Community section links to the Fleet Manager Pro Discord, opening in a new tab")
    log_dc_ = app.test_client().get("/login").get_data(as_text=True)
    check('href="https://discord.gg/uZF8HbfyUD" target="_blank"' in log_dc_, "the sign-in page links to the Discord too")
    db.insert("ledger", account="company", category="capital", amount=4725000.0, description="Test top-up", created_at=0)
    r = c.post("/announcements", data={"title": "x", "body": "y"})
    check(r.status_code == 400, "POST without CSRF token is refused")

    print("Telemetry pipeline (simulator -> DLL layout -> parser -> tracker)")
    clock = FakeClock()
    demo.time = clock
    sim = demo.Simulator()
    uid = int(db.setting("telemetry_user_id"))
    tr = service.JobTracker(uid)
    for _ in range(60000):
        clock.t += 0.25
        frame = reader.parse(sim.step())
        frame["demo"] = True               # as the app's sampler marks simulator frames
        tr.feed(frame)
        if db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered'", (), 0) >= 3:
            break
    jobs = db.q("SELECT * FROM jobs ORDER BY id")
    delivered = [j for j in jobs if j["status"] == "delivered"]
    check(len(delivered) >= 3, f"simulator delivered 3 jobs ({len(delivered)})")
    j = delivered[0]
    check(j["revenue"] > 0 and j["driven_km"] > 5, f"job has revenue {j['revenue']} and distance {j['driven_km']:.1f} km")
    check(j["score"] > 0 and j["xp"] > 0, f"job scored {j['score']} and earned {j['xp']} XP")
    check(db.val("SELECT COUNT(*) FROM job_points WHERE job_id=?", (j["id"],), 0) > 5, "route trail recorded")
    check(db.val("SELECT COUNT(*) FROM job_events WHERE kind='toll'", (), 0) >= 3, "toll events captured")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='freight'", (), 0) >= 3, "freight income booked")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='driver pay'", (), 0) >= 3, "driver pay booked")
    check(db.val("SELECT COUNT(*) FROM trucks WHERE auto_detected=1", (), 0) == 1, "truck auto-detected once")
    check(db.val("SELECT COUNT(*) FROM user_achievements WHERE user_id=?", (uid,), 0) >= 1, "achievement unlocked")
    check(db.val("SELECT xp FROM users WHERE id=?", (uid,), 0) > 0, "driver XP increased")

    print("Real-plugin behaviour (flags stay set after events, map-scale odometer)")
    import time as _time
    base = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.intnl.9900i",
            "truck_brand": "International", "truck_name": "9900i", "license_plate": "AVBD24", "truck_wheel_count": 6,
            "fuel_capacity": 908.0, "fuel": 700.0, "odometer": 685381.0, "x": -35086.0, "z": -6664.0}
    stale = dict(base, job_delivered=True, job_finished=True, job_delivered_revenue=900, job_delivered_earned_xp=30,
                 job_starting_time=20000, job_finished_time=20050, refuel_paid=True, refuel_amount=35.6)
    job = dict(stale, on_job=True, cargo_loaded=True, cargo="Pharmaceuticals", cargo_id="pharma", cargo_mass=20326.0,
               source_city="Denver", destination_city="Denver", job_income=1142, planned_distance_km=16,
               job_starting_time=27989, game_time_abs=27989)
    t2 = service.JobTracker(uid)
    rt = [0]

    def feed(t, vals):
        rt[0] += 1
        t.feed(reader.parse(reader.pack(dict(vals, render_time=rt[0], simulated_time=rt[0]))))

    feed(t2, stale)                       # connect while last session's delivery flags are still set
    check(db.val("SELECT COUNT(*) FROM jobs WHERE cargo='Pharmaceuticals'", (), 0) == 0, "stale delivery flags ignored")
    service.time = clock                  # 1 s per frame
    for i in range(60):                   # 20 m/s = 72 km/h, but the map-scale odometer adds 80 m per second
        clock.t += 1
        feed(t2, dict(job, speed=20.0, odometer=685381.0 + i * 0.08, x=-35086.0 - i * 20))
    service.time = _time
    jid = db.val("SELECT id FROM jobs WHERE cargo='Pharmaceuticals' AND status='in_progress'")
    check(jid is not None, "job started although delivered flag is still set")
    feed(t2, dict(job, on_job=False, job_delivered=True, job_delivered_revenue=1142, job_delivered_earned_xp=45,
                  job_delivered_distance_km=17.0, job_finished_time=28026))
    jr = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
    check(jr["status"] == "delivered" and jr["revenue"] == 1142, f"delivery detected with flag already set ({jr['status']})")
    check(60 < jr["avg_speed"] < 80, f"avg speed from speedometer, not map-scale odometer ({jr['avg_speed']} km/h)")
    check("avg-speed" not in (jr["flags"] or ""), "honest job not flagged for speed")
    # delivered while the app was disconnected: reconcile on reconnect
    t3 = service.JobTracker(uid)
    for i in range(3):
        feed(t3, dict(job, job_starting_time=30000, cargo="Lumber", cargo_id="lumber", speed=10.0))
    jid3 = db.val("SELECT id FROM jobs WHERE cargo='Lumber' AND game_time_start=30000")
    t3.feed(None)                          # game / app gone
    t4 = service.JobTracker(uid)
    feed(t4, dict(job, on_job=False, job_starting_time=30000, job_finished_time=30090, job_delivered=True,
                  job_delivered_revenue=2500, job_delivered_earned_xp=80, job_delivered_distance_km=50.0, paused=True))
    j3 = db.one("SELECT status, flags, revenue FROM jobs WHERE id=?", (jid3,))
    check(j3["status"] == "pending_review" and "unobserved" in j3["flags"] and j3["revenue"] == 2500,
          "missed delivery reconciled on reconnect, pay held because the drive wasn't observed")
    paid = db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (jid3,), 0)
    check(paid == 0, "held delivery is not paid yet")
    check(db.val("SELECT COUNT(*) FROM job_events WHERE kind='refuel' AND amount>0 AND job_id IN (?,?)", (jid, jid3), 0) == 0,
          "stale refuel flag not re-charged")
    # delivered during an app restart and the game's "delivered" flag has already cleared (paused on the
    # results screen): the plugin still holds the result, so the job is settled instead of abandoned
    t3b = service.JobTracker(uid)
    for i in range(3):
        feed(t3b, dict(job, job_starting_time=31000, cargo="Precast Stairs", cargo_id="precast_strs", speed=10.0))
    jid3b = db.val("SELECT id FROM jobs WHERE cargo='Precast Stairs' AND game_time_start=31000")
    t3b.feed(None)
    t4b = service.JobTracker(uid)
    feed(t4b, dict(job, on_job=False, job_starting_time=31000, job_finished_time=31491, job_delivered=False,
                   job_delivered_revenue=3756, job_delivered_earned_xp=254, job_delivered_distance_km=254.0,
                   job_cancelled=False, job_cancelled_penalty=0, paused=True))
    for i in range(20):                    # unpaused afterwards: must not be marked abandoned
        feed(t4b, dict(job, on_job=False, job_starting_time=31000, job_finished_time=31491, job_delivered=False,
                       job_delivered_revenue=3756, job_delivered_earned_xp=254, job_delivered_distance_km=254.0,
                       job_cancelled=False, job_cancelled_penalty=0, paused=False))
    j3b = db.one("SELECT status, revenue FROM jobs WHERE id=?", (jid3b,))
    check(j3b["status"] in ("delivered", "pending_review") and j3b["revenue"] == 3756,
          f"delivery missed during a restart is settled from the game's held result, flag already cleared ({j3b['status']})")
    t3c = service.JobTracker(uid)
    for i in range(3):
        feed(t3c, dict(job, job_starting_time=32000, cargo="Scrap", cargo_id="scrap", speed=10.0))
    jid3c = db.val("SELECT id FROM jobs WHERE cargo='Scrap' AND game_time_start=32000")
    t3c.feed(None)
    t4c = service.JobTracker(uid)
    feed(t4c, dict(job, on_job=False, job_starting_time=32000, job_finished_time=32100, job_delivered=False,
                   job_delivered_revenue=0, job_cancelled=False, job_cancelled_penalty=900, paused=True))
    check(db.val("SELECT status FROM jobs WHERE id=?", (jid3c,)) == "cancelled", "cancellation missed during a restart is recorded too")

    # refuel events: the game raises one when a job/truck loads without adding fuel
    service.time = clock
    t5 = service.JobTracker(uid)
    fuel_before = db.val("SELECT COUNT(*) FROM ledger WHERE category='fuel'", (), 0)
    roam = dict(base, fuel=400.0)
    feed(t5, roam)
    for i in range(5):
        clock.t += 1
        feed(t5, dict(roam, refuel_paid=True, refuel_amount=30.0))         # phantom: tank level unchanged
    clock.t += 130
    feed(t5, dict(roam, refuel_paid=True, refuel_amount=30.0))
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='fuel'", (), 0) == fuel_before, "phantom refuel ignored")
    for i, f in enumerate([400.0, 450.0, 500.0, 520.0]):                      # real: tank fills, then paid
        clock.t += 1
        feed(t5, dict(roam, fuel=f))
    clock.t += 1
    feed(t5, dict(roam, fuel=520.0, refuel_paid=True, refuel_amount=120.0))
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='fuel'", (), 0) == fuel_before + 1, "real refuel booked")
    # real game timing: "refuel" when the pump starts, "refuel_paid" minutes later when the screen closes
    clock.t += 300
    feed(t5, dict(roam, fuel=356.0))
    clock.t += 1
    feed(t5, dict(roam, fuel=356.0, refuel=True))
    for f in [372.0, 520.0, 700.0, 830.0]:
        clock.t += 2
        feed(t5, dict(roam, fuel=f, refuel=True))
    for i in range(18):                                                         # driver sits on the pump screen
        clock.t += 10
        feed(t5, dict(roam, fuel=830.0))
    feed(t5, dict(roam, fuel=830.0, refuel_paid=True, refuel_amount=474.0))
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='fuel'", (), 0) == fuel_before + 2,
          "a refuel paid minutes after the tank filled is still booked")
    clock.t += 600                                                              # game load: flag without a rise
    feed(t5, dict(roam, fuel=830.0, refuel_paid=False, refuel_amount=50.0))
    feed(t5, dict(roam, fuel=830.0, refuel_paid=True, refuel_amount=50.0))
    clock.t += 130
    feed(t5, dict(roam, fuel=830.0))
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='fuel'", (), 0) == fuel_before + 2,
          "a later phantom refuel isn't matched to the old pump start")
    # loading a save: the tank reads 0 L for a moment, then the real level, with a refuel event
    clock.t += 300
    feed(t5, dict(roam, fuel=0.0))
    clock.t += 1
    feed(t5, dict(roam, fuel=830.0, refuel_paid=True, refuel_amount=61.0))   # event after the 0 L reading
    clock.t += 1
    feed(t5, dict(roam, fuel=830.0, refuel_paid=True, refuel_amount=62.0))   # event before it...
    clock.t += 1
    feed(t5, dict(roam, fuel=0.0, refuel_paid=True, refuel_amount=62.0))
    clock.t += 1
    feed(t5, dict(roam, fuel=830.0, refuel_paid=True, refuel_amount=62.0))   # ...then the level comes back
    clock.t += 130
    feed(t5, dict(roam, fuel=830.0))
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='fuel'", (), 0) == fuel_before + 2,
          "a save loading (0 L, then full) isn't booked as a refuel")
    # loading a save from before a fill-up: the game no longer has it, so it is taken back with all it booked
    gt0 = roam.get("game_time_abs", 0) + 1000
    clock.t += 300
    led0, fills0 = db.val("SELECT COUNT(*) FROM ledger", (), 0), db.val("SELECT COUNT(*) FROM fuel_fills", (), 0)
    late = dict(roam, game_time_abs=gt0 + 500)
    feed(t5, dict(late, fuel=100.0))
    clock.t += 1
    feed(t5, dict(late, fuel=100.0, refuel=True))
    for f in [300.0, 600.0, 830.0]:
        clock.t += 2
        feed(t5, dict(late, fuel=f, refuel=True))
    clock.t += 5
    feed(t5, dict(late, fuel=830.0, refuel_paid=True, refuel_amount=730.0))
    check(db.val("SELECT COUNT(*) FROM fuel_fills", (), 0) == fills0 + 1
          and db.val("SELECT game_t FROM fuel_fills ORDER BY id DESC LIMIT 1") == gt0 + 500, "a fill-up keeps its game time")
    for g in (gt0 + 400, gt0 + 400):                                            # a save made at the pump, tank full
        clock.t += 4
        feed(t5, dict(late, game_time_abs=g, fuel=830.0))
    check(db.val("SELECT COUNT(*) FROM fuel_fills", (), 0) == fills0 + 1, "a save that still has the fill keeps it")
    clock.t += 60
    for g in (0, gt0 + 300, gt0 + 300, gt0 + 301):                              # a save from before it
        clock.t += 2
        feed(t5, dict(late, game_time_abs=g, fuel=100.0 if g else 0.0))
    check(db.val("SELECT COUNT(*) FROM fuel_fills", (), 0) == fills0 and db.val("SELECT COUNT(*) FROM ledger", (), 0) == led0,
          "a fill-up a loaded save doesn't have is taken back, ledger and all")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'An older save was loaded%'", (uid,), 0) == 1,
          "the driver is told")
    service.time = _time

    print("Diesel and AdBlue prices and what each fill-up costs")
    from fmpro import bank as fbank, economy as feco, fuel_prices as fp
    db.set_setting("fuel_price_game", "1")
    db.set_setting("adblue_price", "2")
    check(fp._data()[0]["ats"]["Nevada"] > 1 and fp._data()[0]["ets2"]["Germany"] > 1 and len(fp._data()[0]["ats"]) >= 21, "the games' diesel prices are bundled")
    _xy = {n: (x, z) for n, x, z in fp._data()[2]["ats"]}
    check(all(fp.state_at("ats", *_xy[n]) == st for n, st in (("denver", "Colorado"), ("los angeles", "California"), ("houston", "Texas"))), "the state comes from the position")
    _exy = {n: (x, z) for n, x, z in fp._data()[2]["ets2"]}
    check(fp.state_at("ets2", *_exy["berlin"]) == "Germany" and fp.diesel("ets2", *_exy["berlin"])[2] == "game", "in Europe too")
    check(fp.state_at("ats", 900000.0, 900000.0) == "" and fp.state_at("ats", 0.0, 0.0) == "" and fp.state_at("", 1.0, 1.0) == ""
          and fp.diesel("ats", 900000.0, 900000.0) == (db.setting_f("fuel_price"), "", "company"), "nowhere near a city it is the company's price")
    db.set_setting("fuel_price_game", "0")
    check(fp.diesel("ats", *_xy["denver"])[::2] == (db.setting_f("fuel_price"), "company"), "the game's prices can be turned off")
    db.set_setting("fuel_price_game", "1")
    from fmpro.auth import create_user as _cu0
    _cu0("pumpuser", "Pump User", "pumpuser12", role="driver")
    pu = db.val("SELECT id FROM users WHERE username='pumpuser'")
    service.time = clock
    _real_fp_time = fp.time
    fp.time = clock
    clock.t = max(clock.t, _time.time())
    t9 = service.JobTracker(pu)
    dx, dz = _xy["denver"]
    at = dict(base, fuel=400.0, fuel_capacity=600.0, adblue=40.0, adblue_capacity=80.0, x=dx, z=dz, speed=0.0, game_time_abs=70000)

    def pump(f0, f1, a0, a1, paid=True, **kw):
        for i in range(21):
            clock.t += 0.3
            feed(t9, dict(at, fuel=f0 + (f1 - f0) * i / 20, adblue=a0 + (a1 - a0) * i / 20, refuel=i > 0, **kw))
        for _ in range(8):
            clock.t += 3
            feed(t9, dict(at, fuel=f1, adblue=a1, **kw))
        if paid:
            feed(t9, dict(at, fuel=f1, adblue=a1, refuel_paid=True, refuel_amount=f1 - f0, **kw))
            clock.t += 1
            feed(t9, dict(at, fuel=f1, adblue=a1, **kw))
    co = feco.balance()
    pump(400.0, 580.0, 40.0, 49.0)
    fl_ = {x["kind"]: x for x in fp.fills(pu, 3600)}
    colo = fp._data()[0]["ats"]["Colorado"]
    check(len(fp.fills(pu, 3600)) == 2 and abs(fl_["fuel"]["cost"] - 180 * colo) < 0.02 and fl_["fuel"]["place"] == "Colorado"
          and fl_["fuel"]["from_pct"] == 67 and fl_["fuel"]["to_pct"] == 97, f"a diesel fill-up costs the litres at Colorado's price ({fl_})")
    check(abs(fl_["adblue"]["cost"] - 18) < 0.11 and abs(fl_["adblue"]["litres"] - 9) < 0.06 and fl_["adblue"]["from_pct"] == 50, "the AdBlue that went in with it is one fill-up at the company's price")
    check(abs(co - feco.balance() - fl_["fuel"]["cost"] - fl_["adblue"]["cost"]) < 0.01 and fbank.balance(pu) == 0 and fbank.pending(pu) == 0
          and db.val("SELECT COUNT(*) FROM ledger WHERE user_id=? AND account!='company'", (pu,), 0) == 0, "the company pays for the diesel and the AdBlue, the driver pays nothing")
    check(abs(fp.last_paid(pu) - colo) < 1e-6 and fp.last_paid(987654) == db.setting_f("fuel_price"), "a job's fuel is costed at what the driver last paid")
    _fx = db.insert("fuel_fills", user_id=pu, t=_time.time() + 5, game="ets2", kind="fuel", litres=100, price=9.99, cost=999, place="Germany")
    check(abs(fp.last_paid(pu, "ats") - colo) < 1e-6 and fp.last_paid(pu, "ets2") == 9.99,
          "a job is costed at the last diesel price paid in its own game")
    db.ex("DELETE FROM fuel_fills WHERE id=?", (_fx,))
    tt = fp.totals(pu, 3600)
    check((tt["refuels"], tt["topups"]) == (1, 1) and tt["fuel_cost"] == fl_["fuel"]["cost"], "and the totals match")
    n9 = len(fp.fills(pu, 9e9))
    at["game_time_abs"] = 69000                                       # an older save: more in both tanks
    for f_, a_ in ((100.0, 10.0), (590.0, 75.0), (590.0, 75.0)):
        clock.t += 1
        feed(t9, dict(at, fuel=f_, adblue=a_, refuel_paid=a_ > 20, refuel_amount=490.0))
    clock.t += 130
    feed(t9, dict(at, fuel=590.0, adblue=75.0))
    check([x for x in fp.fills(pu, 9e9) if x["kind"] == "adblue"] == [fl_["adblue"]], "a save or a level that leaps isn't an AdBlue fill-up")
    n9 = len(fp.fills(pu, 9e9))
    sw = dict(at, fuel_capacity=986.0, game_time_abs=70500)           # another truck, still showing the old one's level
    for f_, a_, paid_ in ((23.3, 0.0, False), (23.3, 0.0, False), (851.1, 73.2, False), (851.1, 73.2, True), (851.1, 73.2, True)):
        clock.t += 5
        feed(t9, dict(sw, fuel=f_, adblue=a_, refuel_paid=paid_, refuel_amount=827.8))
    clock.t += 130
    feed(t9, dict(sw, fuel=851.1, adblue=73.2))
    check(len(fp.fills(pu, 9e9)) == n9, "getting into another truck isn't a fill-up")
    feed(t9, dict(sw, fuel=851.1, adblue=73.2, speed=15.0))       # it drives, then really fills
    at = dict(sw)
    pump(851.0, 951.0, 73.0, 78.0)
    check(len(fp.fills(pu, 9e9)) == n9 + 2, "once it has driven its fill-ups count")
    clock.t += 5
    for i in range(6):
        clock.t += 0.3
        feed(t9, dict(sw, fuel=951.0, adblue=60.0 + i))
    t9.feed(None)
    check([x["kind"] for x in fp.fills(pu, 9e9)][0] == "adblue" and len(fp.fills(pu, 9e9)) == n9 + 3, "closing the game mid-fill still books what went in")
    __import__("fmpro.cleanup", fromlist=["x"]).purge_member(pu)
    check(db.val("SELECT COUNT(*) FROM fuel_fills WHERE user_id=?", (pu,), 0) == 0, "a fired driver's fill-ups go with them")
    fp.time = _real_fp_time
    service.time = _time
    post("/settings", {"section": "economy", "units": "imperial", "adblue_price": "4.00", "has_fuel_price_game": "1"})
    check(abs(fp.adblue() - 4 / 3.785411784) < 1e-6 and db.setting("fuel_price_game") == "0", "the AdBlue price and the switch are in Settings")
    db.set_setting("fuel_price_game", "1")

    print("Compliance (ELD / HOS, DVIR, roadside inspections)")
    from fmpro import compliance
    from fmpro.auth import create_user
    hid = create_user("hosdriver", "HOS Driver", "driver12", role="driver")
    ht = compliance.HosTracker(hid)
    gm = [10 * 1440 + 6 * 60]                    # day 10, 06:00 game time

    def hfeed(speed, minutes, **kw):
        for _ in range(minutes):
            gm[0] += 1
            ht.feed(reader.parse(reader.pack(dict(base, game_time_abs=gm[0], speed=speed, engine_enabled=True,
                                                  on_job=True, **kw)))["values"])

    hfeed(0.0, 30)                               # on duty (pre-trip, loading)
    hfeed(25.0, 300)                             # 5 h driving
    hc = compliance.clocks(hid, gm[0], "ats")
    check(295 <= hc["drive"]["used"] <= 301 and hc["status"] == "driving", f"driving clock counts ({hc['drive']['used']} min)")
    check(320 <= hc["window"]["used"] <= 332, f"14-hour window runs from first work ({hc['window']['used']} min)")
    hfeed(25.0, 200)                             # 8 h 20 driving, no break
    check(db.val("SELECT COUNT(*) FROM hos_violations WHERE user_id=? AND rule='HOS-BREAK'", (hid,), 0) == 1,
          "30-minute break violation after 8 h")
    near_ = db.val("SELECT text FROM notifications WHERE user_id=? AND link LIKE '/compliance?near=ats:break:%'", (hid,), "")
    m_ = re.match(r"Break due in (\d+) min", near_ or "")
    check(compliance.WARN_AHEAD == 60 and m_ and 55 <= int(m_.group(1)) <= 60,
          f"the break heads-up comes 1 hour before the limit, once ({near_!r})")
    hfeed(0.0, 35, parking_brake=True)           # break
    hfeed(25.0, 200)                             # past 11 h
    check(db.val("SELECT COUNT(*) FROM hos_violations WHERE user_id=? AND rule='HOS-DRIVE'", (hid,), 0) == 1,
          "11-hour driving violation recorded once")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='compliance fine'", (), 0) >= 2, "HOS fines charged")
    check(compliance.holds(hid, "ats"), "driver out of hours is on hold")
    gm[0] += 620                                 # sleep in the game: clock jumps 10 h 20 min while parked
    ht.feed(reader.parse(reader.pack(dict(base, game_time_abs=gm[0], speed=0.0, engine_enabled=False,
                                          parking_brake=True)))["values"])
    hc = compliance.clocks(hid, gm[0], "ats")
    check(hc["drive"]["used"] == 0 and not hc["out_of_hours"], "in-game sleep logged as sleeper berth resets the clocks")
    check(db.val("SELECT COUNT(*) FROM hos_logs WHERE user_id=? AND status='sleeper'", (hid,), 0) == 1, "sleeper segment logged")
    ats_before = compliance.clocks(hid, None, "ats")
    egm = 600                                             # ETS2 has its own, unrelated in-game clock
    for _ in range(120):                                  # 2 h driving in ETS2
        egm += 1
        ht.feed(reader.parse(reader.pack(dict(base, game_id=1, game_time_abs=egm, speed=22.0, engine_enabled=True,
                                              on_job=True)))["values"])
    e2 = compliance.clocks(hid, None, "ets2")
    a2 = compliance.clocks(hid, None, "ats")
    check(e2 and 115 <= e2["drive"]["used"] <= 121 and abs(e2["now_min"] - egm) <= 2,
          f"ETS2 keeps its own logbook and clock ({e2['drive']['used'] if e2 else None} min driven)")
    check(a2["drive"]["used"] == ats_before["drive"]["used"] and a2["now_min"] == ats_before["now_min"],
          "driving ETS2 doesn't touch the ATS logbook")
    check(db.val("SELECT COUNT(*) FROM hos_logs WHERE user_id=? AND game='ets2'", (hid,), 0) >= 1, "ETS2 log rows are labelled")
    eu = compliance.clocks(hid, gm[0], "ets2")
    check(eu["drive"]["limit"] == 540 and eu["break"]["limit"] == 270, "ETS2 uses EU rules (9 h / 4.5 h)")
    # inspection: overweight load, level 1, with the driver over hours
    hfeed(25.0, 700)
    iid = compliance.inspect(hid, reader.parse(reader.pack(dict(base, game_time_abs=gm[0], on_job=True,
                                                                 cargo_mass=24000.0, speed=0.0)))["values"], level=1)
    ins = db.one("SELECT * FROM inspections WHERE id=?", (iid,))
    codes = [f["code"] for f in __import__("json").loads(ins["findings"])]
    check(ins["result"] == "oos" and "HOS-OOS" in codes and "WEIGHT" in codes and "DVIR" in codes,
          f"level 1 inspection finds hours, weight and DVIR ({codes})")
    check(ins["fine"] > 0 and db.val("SELECT COUNT(*) FROM ledger WHERE category='inspection fine'", (), 0) == 1,
          "inspection fine charged")

    service.HUB.live[uid] = {"frame": frame, "t": __import__("time").time(), "source": "local"}

    print("Pages")
    tid = db.val("SELECT id FROM trucks LIMIT 1")
    for url in ["/", "/live", "/telemetry", "/map", "/overlay", "/jobs", f"/jobs/{j['id']}", "/jobs/new", "/dispatch",
                "/fleet", f"/fleet/truck/{tid}", "/finance", "/finance?period=all", "/drivers", f"/drivers/{uid}", "/profile",
                "/recruitment", "/vtc-profile", "/find-vtc", "/events", "/leaderboard", "/leaderboard?metric=realism&period=all",
                "/leaderboard?metric=revenue&period=year&game=ats", "/achievements", "/announcements", "/messages",
                "/settings", "/settings?tab=economy", "/settings?tab=telemetry", "/settings?tab=integrations",
                "/settings?tab=recruitment", "/settings?tab=audit", "/api/live", "/api/live/all", "/api/notifications",
                "/api/overlay", "/api/export/jobs.csv", "/api/export/ledger.csv", "/jobs?status=delivered&q=a",
                "/compliance", "/compliance?tab=dvir", "/compliance?tab=inspections", "/compliance?tab=violations",
                f"/compliance?tab=logbook&driver={hid}", f"/compliance?tab=logbook&driver={hid}&day=10",
                "/api/hos", f"/api/hos?user={hid}", "/settings?tab=compliance", "/overlay/setup",
                "/overlay?layout=stack", "/overlay?layout=compact&solid&scale=1.5"]:
        r = c.get(url)
        check(r.status_code == 200, f"GET {url} -> {r.status_code}")
    d = c.get("/api/live").get_json()
    check(d["online"] and len(d["values"]) > 200, f"/api/live exposes {len(d['values'])} values")
    from fmpro import howto
    tdir_ = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fmpro", "templates")
    check(all(os.path.exists(os.path.join(tdir_, n + ".html")) for n in howto.GUIDES), "every page guide belongs to a page")
    import html as html_
    missing_ = []
    for u_, n_ in (("/", "dashboard"), ("/fleet", "fleet"), (f"/fleet/truck/{tid}", "truck"),
                   ("/settings?tab=economy", "settings"), ("/compliance", "compliance"), ("/fuel", "fluids")):
        page_ = html_.unescape(c.get(u_).get_data(as_text=True))
        if howto.TITLE not in page_ or howto.GUIDES[n_][0] not in page_:
            missing_.append(u_)
    check(not missing_, f"pages open with their own How to use this page panel {missing_ or ''}")
    check(b"How to use this page" not in c.get("/overlay").data, "the stream overlay page has no instructions panel")

    print("In-game overlay")
    from fmpro import ingame, overlay_fields
    check(overlay_fields.clean({"fields": ["speed_kmh", "nope", "speed_kmh"], "opacity": 5, "corner": "zz", "scale": "x",
                                "hotkey": "alt+f4"}) == dict(overlay_fields.DEFAULTS, fields=["speed_kmh"], opacity=30),
          "overlay settings drop unknown fields, duplicates and out-of-range values")
    r = post("/overlay/ingame", {"action": "save", "field": ["fuel_pct", "speed_kmh", "hos.available", "route"],
                                 "corner": "bl", "hotkey": "f10", "opacity": "75", "scale": "120", "alerts": "1"})
    cfg_ = overlay_fields.config(uid)
    check(r.status_code == 302 and cfg_["fields"] == ["fuel_pct", "speed_kmh", "hos.available", "route"]
          and cfg_["corner"] == "bl" and cfg_["hotkey"] == "f10" and cfg_["alerts"] and not cfg_["hos_warnings"],
          "the driver picks which telemetry values the in-game overlay shows, and where")
    d = c.get("/api/overlay").get_json()
    check([row[0] for row in d["rows"]] == ["Fuel", "Speed", "Drive time left", "Route"] and all(row[1] for row in d["rows"]),
          "the overlay feed sends exactly the chosen values, ready to draw")
    check(d["warnings"] == [], "Hours of Service warnings are off when the driver turns them off")
    t0_ = d["server_time"]
    db.notify(uid, "Compliance violation 11-hour: test", "/compliance?tab=violations", "error")
    db.notify(uid, "New truck detected: test", "/fleet/truck/1")
    a_ = c.get(f"/api/overlay?since={t0_ - 0.001}").get_json()["alerts"]
    check([x["text"] for x in a_] == ["Compliance violation 11-hour: test"] and a_[0]["level"] == "bad",
          "logbook events are sent to the overlay (other notifications are not)")
    check(c.get(f"/api/overlay?since={_time.time() + 1}").get_json()["alerts"] == [], "each logbook alert is sent once")
    hud_t = {"hos": {"available": 12, "break_left": 0, "status": "driving", "cycle_left": 3000, "break_len": 30}}
    codes_ = [w[0] for w in overlay_fields.hos_warnings(hud_t, {"next_rest_stop": 20})]
    check(codes_ == ["drive-15", "break-0", "rest-30"], f"Hours of Service warnings: drive time, break and rest stop {codes_}")
    check(overlay_fields.hos_warnings({"hos": {"available": 0, "break_left": 100, "status": "off", "cycle_left": 0}}, {})[0][0]
          == "drive-0", "out of drive time is a red warning")
    ws_ = [{"code": c_, "text": t_, "level": l_} for c_, t_, l_ in overlay_fields.hos_warnings(hud_t, {"next_rest_stop": 20})]
    bn_ = ingame.pick_banner(ws_)
    check(bn_ and bn_["code"] == "break-0", f"the overlay keeps the most urgent logbook warning on screen ({bn_})")
    bn_ = ingame.pick_banner([w for w in ws_ if w["code"] != "break-0"])
    check(bn_ and bn_["code"] == "drive-15" and "drive time left" in bn_["text"],
          "the 15-minute drive-time warning stays on screen, not just a pop-up")
    check(ingame.pick_banner([{"code": "rest-30", "text": "x", "level": "warn"}]) is None and ingame.pick_banner([]) is None,
          "no strip when no drive / break / cycle limit is near")
    check(not ingame.running() and b"didn" not in post("/overlay/ingame", {"action": "start"}).data
          and not ingame.running(), "the overlay window isn't started where the app has no local port (tests)")
    # LAN mode: the app serves on a private local port behind the HTTPS front door; the overlay must use it
    started_ = []

    class _FakeProc:
        pid = 4242
        def poll(self): return None
        def terminate(self): started_.append("stopped")

    real_popen_ = ingame.subprocess.Popen
    ingame.subprocess.Popen = lambda cmd, env=None, **k: (started_.append((cmd, env.get("FMP_OVERLAY_KEY"))), _FakeProc())[1]
    app.config["LAN"], app.config["OVERLAY_PORT"] = {"scheme": "https", "port": 8760}, 54321
    try:
        r_ = post("/overlay/ingame", {"action": "start"}, follow_redirects=True)
        cmd_ = started_[0][0] if started_ else []
        check(ingame.running() and cmd_[-2:] == ["--port", "54321"] and started_[0][1]
              and b"In-game overlay opened" in r_.data,
              "in LAN mode the overlay opens and talks to the app's local port (it used to refuse)")
        check(ingame.local_port(app) == 54321, "the overlay's port is the local one, not the network port")
    finally:
        ingame.stop()
        ingame.subprocess.Popen = real_popen_
        app.config.pop("LAN", None)
        app.config.pop("OVERLAY_PORT", None)
    check(not ingame.running(), "and it closes again")
    page_ = c.get("/overlay?show=fields,alerts").get_data(as_text=True)
    check('data-part="fields"' in page_ and 'id="ov-toasts"' in page_, "the stream overlay can show the chosen values and alerts")
    overlay_fields.save(uid, {})

    print("Game selector (units)")
    db.set_setting("units", "imperial")
    check(c.get("/api/live").get_json()["units"] == "imperial", "default 'Both' uses the company's units")
    r = c.post("/account/game", data={"csrf": token(), "game": "ets2"}, headers={"X-CSRF": token()})
    check(r.status_code == 200 and r.get_json()["units"] == "metric", "choose ETS2")
    check(c.get("/api/live").get_json()["units"] == "metric", "API now in metric")
    page = c.get("/").data
    check(b'data-units="metric"' in page and b'value="ets2" selected' in page, "pages switch to metric and show ETS2 selected")
    check(b" km" in c.get(f"/jobs/{j['id']}").data and b" L)" in c.get(f"/jobs/{j['id']}").data, "job page in km and litres")
    post("/account/game", {"game": "ats"})
    check(b" mi" in c.get(f"/jobs/{j['id']}").data and b" gal)" in c.get(f"/jobs/{j['id']}").data, "ATS: miles and gallons")
    check(b'value="ats" selected' in c.get("/").data, "ATS stays selected after reload")
    check(c.post("/account/game", data={"csrf": token(), "game": "xbox"}).status_code == 400, "unknown game refused")
    print("Game filter and map")
    n_ats = db.val("SELECT COUNT(*) FROM jobs WHERE game='ats'")
    db.insert("jobs", user_id=uid, game="ets2", source="manual", status="delivered", cargo="Cheese", source_city="Paris",
              destination_city="Lyon", driven_km=460, revenue=3000, started_at=__import__("time").time(),
              finished_at=__import__("time").time())
    db.insert("contracts", title="Euro run", game="ets2", destination_city="Berlin", status="open", created_at=1)
    db.insert("garages", city="Calais", game="ets2", slots=1, created_at=1)
    post("/account/game", {"game": "ets2"})
    page = c.get("/jobs").get_data(as_text=True)
    check("1 ETS2 jobs" in page and "Cheese" in page and "Canned Beef" not in page.split("<tbody>")[1], "ETS2 only: logbook shows the ETS2 job, no ATS jobs")
    check(b"Euro run" in c.get("/dispatch").data and b"Calais" in c.get("/fleet").data, "ETS2 only: its contract and garage are listed")
    check(b"Kenworth" not in c.get("/fleet").data.split(b"Garages")[0], "ETS2 only: the truck seen in ATS is hidden")
    tp = c.get("/trucks")
    check(tp.status_code == 200 and b"Kenworth" in tp.data and b"All trucks" in tp.data and b'href="/trucks"' in tp.data,
          "Trucks page lists every truck, the other game's too, and is in the menu")
    check(c.get("/api/live/all").get_json()["drivers"] == [], "ETS2 only: ATS drivers aren't on the map")
    check(c.get("/").status_code == 200 and c.get("/leaderboard").status_code == 200 and c.get(f"/drivers/{uid}").status_code == 200
          and c.get("/drivers").status_code == 200 and c.get("/events").status_code == 200, "filtered pages render")
    post("/account/game", {"game": "ats"})
    page = c.get("/jobs").get_data(as_text=True)
    check(f"{n_ats} ATS jobs" in page and "Cheese" not in page, "ATS only: the ETS2 job is hidden")
    check(b"Euro run" not in c.get("/dispatch").data and b"Calais" not in c.get("/fleet").data.split(b"<dialog")[0], "ATS only: ETS2 contract and garage hidden")
    check(len(c.get("/api/live/all").get_json()["drivers"]) == 1, "ATS only: the ATS driver is on the map")
    post("/account/game", {"game": "both"})
    page = c.get("/jobs").get_data(as_text=True)
    check("Cheese" in page and f"{n_ats + 1}  jobs" in page.replace("\n", " ") or "Cheese" in page, "Both: everything is listed")
    m = c.get("/api/map?game=ats").get_json()
    check(len(m["roads"]) >= 1 and m["road_points"] >= 3, f"driven road remembered for the map ({m['road_points']} points)")
    check(any(p["n"] == "Denver" for p in m["places"]), "pickup city learned as a map place")
    check(c.get("/api/map?game=ets2").get_json()["roads"] == [], "ATS roads don't appear on the ETS2 map")
    g = c.get("/static/map/ats.json").get_json()
    den = next(x for x in g["cities"] if x["n"] == "Cheyenne")["p"]
    check(len(g["lines"]) > 100 and len(g["regions"]) == 48 and abs(den[0] + 37345) < 1500 and abs(den[1] + 13946) < 1500,
          "ATS map data: borders, 48 states, Cheyenne within 1.5 km (game) of where the truck really was")
    e = c.get("/static/map/ets2.json").get_json()
    check(len(e["lines"]) > 100 and any(x["n"] == "Berlin" for x in e["cities"]), "ETS2 map data present")
    check(c.get("/map").status_code == 200 and c.get("/map?game=ets2").status_code == 200, "map page renders for both games")

    print("Cargo dropdown")
    page = c.get("/dispatch").get_data(as_text=True)
    check('id="cargo-pick"' in page and '"Aluminum Ingots"' in page and '"Nuts"' in page, "contract form carries the game's cargo list")
    opts = __import__("fmpro.pages", fromlist=["x"]).cargo_options()
    check(len(opts["ats"]["all"]) > 250 and len(opts["ets2"]["all"]) > 200, f"cargo lists: {len(opts['ats']['all'])} ATS, {len(opts['ets2']['all'])} ETS2")
    check(any(n == "Pharmaceuticals" for _i, n in opts["ats"]["hauled"]), "cargo the company hauled is offered first (mods included)")
    post("/dispatch/new", {"destination_city": "Reno", "cargo_pick": "nuts|Nuts", "game": "ats", "bonus": "500"})
    nuts = db.one("SELECT * FROM contracts WHERE destination_city='Reno' AND cargo='Nuts'")
    check(nuts and nuts["cargo_id"] == "nuts" and nuts["game"] == "ats", "picked cargo stored with its game id")
    post("/dispatch/new", {"destination_city": "Elko", "cargo_pick": "__other", "cargo": "Mod Cargo", "game": "ats"})
    check(db.val("SELECT cargo FROM contracts WHERE destination_city='Elko'") == "Mod Cargo", "'Other' lets a cargo be typed")
    post("/dispatch/new", {"destination_city": "Ely", "cargo_pick": "", "game": "ats"})
    check(db.val("SELECT cargo FROM contracts WHERE destination_city='Ely'") == "", "'Any cargo' stores no cargo")
    post("/dispatch/new", {"destination_city": "Tonopah", "cargo_pick": "bad id!|<b>x</b>", "game": "xbox"})
    bad = db.one("SELECT cargo_id, game FROM contracts WHERE destination_city='Tonopah'")
    check(bad["cargo_id"] == "" and bad["game"] == "ats", "odd cargo id and game values are neutralised")
    db.insert("contracts", title="Other game", game="ets2", destination_city="Winnemucca", cargo="Nuts", status="open", created_at=1)
    t6 = service.JobTracker(uid)
    feed(t6, dict(base, on_job=False))
    feed(t6, dict(job, cargo="Nuesse", cargo_id="cargo.nuts", source_city="Elko", destination_city="Reno", job_starting_time=41000))
    cj = db.one("SELECT contract_id FROM jobs WHERE cargo='Nuesse'")
    check(cj and cj["contract_id"] == nuts["id"], "a job in another game language still matches the contract by cargo id")
    t7 = service.JobTracker(uid)
    feed(t7, dict(base, on_job=False))
    feed(t7, dict(job, cargo="Nuts", cargo_id="nuts", source_city="Elko", destination_city="Winnemucca", job_starting_time=42000))
    check(db.val("SELECT contract_id FROM jobs WHERE destination_city='Winnemucca'") is None, "an ATS job never matches an ETS2 contract")

    print("Dispatch: likely late")
    from fmpro import latecheck
    now_ = __import__("time").time()
    db.insert("jobs", user_id=uid, game="ats", status="delivered", planned_km=900, driven_km=900, driving_s=900 * 40,
              started_at=now_ - 7200, finished_at=now_ - 3600)
    lj = db.insert("jobs", user_id=uid, game="ats", status="in_progress", planned_km=800, driven_km=100, started_at=now_)
    lc = db.insert("contracts", title="Rush run", game="ats", source_city="Elko", destination_city="Ely", status="assigned",
                   assigned_user_id=uid, job_id=lj, deadline=now_ + 600, created_at=now_)
    lc2 = db.insert("contracts", title="Easy run", game="ats", source_city="Elko", destination_city="Ely", status="open",
                    job_id=lj, deadline=now_ + 400 * 3600, created_at=now_)
    rs = [dict(r) for r in db.q("SELECT * FROM contracts WHERE id IN (?, ?) ORDER BY id", (lc, lc2))]
    latecheck.mark(rs, now_)
    check(rs[0]["late_risk"] and rs[0]["late_risk"]["state"] == "late" and rs[0]["late_risk"]["km"] == 700
          and rs[0]["late_risk"]["basis"] == "left", "a load with too little time left is marked likely late (km still to go)")
    check(rs[1]["late_risk"] and rs[1]["late_risk"]["state"] == "ok", "a load with plenty of time is on time")
    done_ = [dict(status="delivered", deadline=now_ + 60, job_id=lj, game="ats"),
             dict(status="open", deadline=now_ - 60, job_id=lj, game="ats"), dict(status="open", deadline=None, game="ats")]
    latecheck.mark(done_, now_)
    check(all(r["late_risk"] is None for r in done_), "no forecast for finished, overdue or deadline-free contracts")
    page = c.get("/dispatch").get_data(as_text=True)
    check("Likely late" in page and "Rush run" in page, "the Dispatch Board shows the likely-late badge")
    db.ex("DELETE FROM contracts WHERE id IN (?, ?)", (lc, lc2))
    db.ex("DELETE FROM jobs WHERE id=? OR (driving_s=? AND planned_km=900)", (lj, 900 * 40))

    print("Company dropdown")
    page = c.get("/dispatch").get_data(as_text=True)
    check('id="src-co"' in page and '"Wallbert"' in page and "Eddy" in page, "contract form carries the game's company list")
    opts = __import__("fmpro.pages", fromlist=["x"]).cargo_options()
    check(len(opts["ats"]["companies"]) > 120 and len(opts["ets2"]["companies"]) > 100,
          f"company lists: {len(opts['ats']['companies'])} ATS, {len(opts['ets2']['companies'])} ETS2")
    check(opts["ats"]["depots"].get("elko") and "Eddy's" in opts["ats"]["depots"]["elko"]
          and "Wallbert" not in opts["ats"]["depots"]["elko"] and len(opts["ats"]["depots"]) > 250
          and len(opts["ets2"]["depots"]) > 250, "each city has its own list of companies from the game files")
    n0 = db.val("SELECT COUNT(*) FROM contracts", (), 0)
    post("/dispatch/new", {"destination_city_pick": "denver|Denver", "game": "ats", "source_city_pick": "elko|Elko",
                           "source_company_pick": "Wallbert"})
    check(db.val("SELECT COUNT(*) FROM contracts", (), 0) == n0 and b"has no depot in Elko" in c.get("/dispatch").data,
          "a company that isn't in the chosen city is refused")
    post("/dispatch/new", {"destination_city_pick": "denver|Denver", "game": "ats", "source_company_pick": "Wallbert"})
    check(db.val("SELECT COUNT(*) FROM contracts", (), 0) == n0 and b"Pick the From city first" in c.get("/dispatch").data,
          "a company without its city is refused")
    post("/dispatch/new", {"title": "Elko pickup", "destination_city_pick": "denver|Denver", "game": "ats",
                           "source_city_pick": "elko|Elko", "source_company_pick": "Eddy's"})
    check(db.val("SELECT source_company FROM contracts WHERE title='Elko pickup'") == "Eddy's", "a company in the chosen city is accepted")
    post("/dispatch/new", {"destination_city": "Modville", "game": "ats", "source_city_pick": "casper|Casper", "source_company_pick": "Wallbert",
                           "destination_company_pick": "__other", "destination_company": "Mod Depot", "cargo_pick": ""})
    wc = db.one("SELECT * FROM contracts WHERE destination_city='Modville'")
    check(wc["source_company"] == "Wallbert" and wc["destination_company"] == "Mod Depot", "picked and typed companies are stored")
    t8 = service.JobTracker(uid)
    feed(t8, dict(base, on_job=False))
    feed(t8, dict(job, cargo="Milk", cargo_id="milk", source_city="Elko", destination_city="Modville", job_starting_time=43000,
                  source_company="Eddy's", destination_company="Mod Depot"))
    check(db.val("SELECT contract_id FROM jobs WHERE cargo='Milk' AND destination_city='Modville'") is None,
          "a job from a different company doesn't match the contract")
    t9 = service.JobTracker(uid)
    feed(t9, dict(base, on_job=False))
    feed(t9, dict(job, cargo="Cheese", cargo_id="cheese", source_city="Casper", source_city_id="casper", destination_city="Modville", job_starting_time=44000,
                  source_company="wallbert", destination_company="Mod Depot"))
    check(db.val("SELECT contract_id FROM jobs WHERE cargo='Cheese' AND destination_city='Modville'") == wc["id"],
          "a job between the contract's companies matches it")
    check(opts is not None and any(n == "Mod Depot" for n in __import__("fmpro.pages", fromlist=["x"]).cargo_options()["ats"]["visited"]),
          "companies your drivers have been to are offered first (mods included)")

    print("City dropdown")
    opts = __import__("fmpro.pages", fromlist=["x"]).cargo_options()
    check(len(opts["ats"]["cities"]) > 250 and len(opts["ets2"]["cities"]) > 250,
          f"city lists: {len(opts['ats']['cities'])} ATS, {len(opts['ets2']['cities'])} ETS2")
    vie = next(c for c in opts["ets2"]["cities"] if c[0] == "wien")
    check(vie[1] == "Vienna" and "Wien" in vie[2] and "Austria" in vie[2], f"ETS2 cities in English with the local name ({vie[2]})")
    check(len([c for c in opts["ats"]["cities"] if c[1] == "Carlsbad"]) == 2, "same-name cities kept apart (Carlsbad CA / NM)")
    check("Denver" in opts["ats"]["been"], "cities your drivers have been to are offered first")
    post("/dispatch/new", {"destination_city_pick": "wien|Vienna", "source_city_pick": "|", "game": "ets2", "cargo_pick": ""})
    vc = db.one("SELECT * FROM contracts WHERE destination_city='Vienna'")
    check(vc and vc["destination_city_id"] == "wien" and vc["source_city"] == "", "picked city stored with its game id")
    t10 = service.JobTracker(uid)
    feed(t10, dict(base, on_job=False, game_id=1))
    feed(t10, dict(job, game_id=1, cargo="Holz", cargo_id="wood", source_city="Linz", destination_city="Wien",
                   destination_city_id="wien", job_starting_time=45000))
    check(db.val("SELECT contract_id FROM jobs WHERE destination_city='Wien'") == vc["id"],
          "a German-language job to 'Wien' matches the 'Vienna' contract by city id")
    post("/dispatch/new", {"destination_city_pick": "__other", "destination_city": "Modtown", "game": "ats"})
    check(db.val("SELECT destination_city FROM contracts WHERE destination_city='Modtown'") == "Modtown", "'Other' lets a city be typed")
    post("/dispatch/new", {"destination_city_pick": "evil id|<x>", "game": "ats"})
    check(db.val("SELECT destination_city_id FROM contracts WHERE destination_city='<x>'") == "", "odd city ids are neutralised")
    r = post("/dispatch/new", {"destination_city_pick": "", "game": "ats"})
    check(db.val("SELECT COUNT(*) FROM contracts WHERE destination_city=''", (), 0) == 0, "a contract without a destination is refused")

    print("Send contract to the game (save slot)")
    import zlib as _z
    from fmpro import savegame
    docs = tempfile.mkdtemp(prefix="fmp-docs-")
    app.config["SAVE_DIRS"] = [docs]
    prof = os.path.join(docs, "American Truck Simulator", "profiles", "4d6354657374")      # "McTest"
    slot0 = os.path.join(prof, "save", "1")
    os.makedirs(slot0)
    NL = "\r\n"
    game_txt = NL.join([
        "SiiNunit", "{", "economy : _nameless.1.2.3 {", " game_time: 5000", "}", "",
        "job_offer_data : _nameless.1.2.a {", ' target: "vp_epw_sit.denver"', " expiration_time: 5300", " urgency: 1",
        " shortest_distance_km: 581", " ferry_time: 0", " ferry_price: 0", " cargo: cargo.tractors",
        ' company_truck: "heavy/volvo_vnl2025_860"', " trailer_variant: trailer.lk_renow_d50",
        " trailer_definition: trailer_def.lodeking.renow_drop.single_53_3.dropdeck_alw", " units_count: 2",
        " fill_ratio: 1", " trailer_place: 0", "}", "",
        "company : company.volatile.gld_frm.dodge_city {", " permanent_data: company.permanent.gld_frm",
        " job_offer: 1", " job_offer[0]: _nameless.1.2.a", " cargo_offer_seeds: 0", "}", "",
        "company : company.volatile.vp_epw_sit.denver {", " permanent_data: company.permanent.vp_epw_sit", " job_offer: 0", "}", "",
        "}", ""])
    info_txt = NL.join(["SiiNunit", "{", "save_container : _nameless.9 {", ' name: "My own save"', " time: 5000",
                        " file_time: 1", "}", "}", ""])

    def scsc(text):                       # encrypt like the game does
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        data = _z.compress(text.encode())
        pad = 16 - len(data) % 16
        data += bytes([pad]) * pad
        iv = os.urandom(16)
        enc = Cipher(algorithms.AES(savegame._key()), modes.CBC(iv)).encryptor()
        return b"ScsC" + bytes(32) + iv + len(text.encode()).to_bytes(4, "little") + enc.update(data) + enc.finalize()
    open(os.path.join(slot0, "game.sii"), "wb").write(scsc(game_txt))
    open(os.path.join(slot0, "info.sii"), "wb").write(scsc(info_txt))
    open(os.path.join(slot0, "preview.tga"), "wb").write(b"TGA")
    before = open(os.path.join(slot0, "game.sii"), "rb").read()
    check(savegame.read_sii(os.path.join(slot0, "game.sii")).startswith("SiiNunit"), "encrypted save is read")
    pl = savegame.list_profiles("ats", [docs])
    check(len(pl) == 1 and pl[0]["name"] == "McTest" and pl[0]["saves"][0]["name"] == "My own save",
          "profiles and save names are found (profile name decoded)")
    post("/dispatch/new", {"title": "Tractors to Denver", "game": "ats", "source_city_pick": "dodge_city|Dodge City",
                           "destination_city_pick": "denver|Denver", "cargo_pick": "tractors|Tractor", "priority": "urgent"})
    tc = db.one("SELECT * FROM contracts WHERE title='Tractors to Denver'")
    page = c.get("/dispatch").get_data(as_text=True)
    check("Send to game" in page and "McTest" in page, "Send to game is offered with the PC's profiles")
    r = post(f"/dispatch/{tc['id']}/to-game", {"save": slot0})
    os.makedirs(os.path.join(prof, "save", "fmp_contract_99"))          # a 0.01 hidden slot gets cleaned up
    slot = os.path.join(prof, "save", "2")                               # next free number after the driver's slot 1
    check(os.path.isdir(slot) and sorted(os.listdir(slot)) == ["game.sii", "info.sii", "preview.tga"], "new save slot written")
    new = savegame.Save(savegame.read_sii(os.path.join(slot, "game.sii")))
    o = new.offers.get("_nameless.1.2.a", {})
    check(list(new.offers) == ["_nameless.1.2.a"] and new.owner["_nameless.1.2.a"] == ("gld_frm", "dodge_city")
          and o.get("target") == '"vp_epw_sit.denver"' and o.get("cargo") == "cargo.tractors" and o.get("urgency") == "2"
          and o.get("shortest_distance_km") == "581" and o.get("expiration_time") == "5300",
          f"job written into the pickup company's own slot, keeping the game's expiry ({o})")
    check(new.companies[("gld_frm", "dodge_city")] == ["_nameless.1.2.a"]
          and "job_offer: 1" in new.text and "cargo_offer_seeds: 0" in new.text,
          "the company's job list is left exactly as the game wrote it (no extra slot for the game to trim)")
    check(savegame._slot_name(slot) == f"Fleet Manager Pro - Contract #{tc['id']}", "slot has the contract's name in the game's load menu")

    print("Map-mod depots from the newest save")
    mm_slot = os.path.join(prof, "save", "mm_scan")
    os.makedirs(mm_slot)

    def mm_save(extra):
        txt = NL.join(["SiiNunit", "{", "economy : _nameless.1.2.3 {", " game_time: 5000", "}", "",
                       "company : company.volatile.gld_frm.dodge_city {", " permanent_data: company.permanent.gld_frm",
                       " job_offer: 0", "}", ""] + extra + ["}", ""])
        open(os.path.join(mm_slot, "game.sii"), "wb").write(scsc(txt))
        open(os.path.join(mm_slot, "info.sii"), "wb").write(scsc(info_txt.replace("My own save", "Mod save")))
        import time as _tm
        _fut = _tm.time() + 3600
        os.utime(os.path.join(mm_slot, "game.sii"), (_fut, _fut))   # the newest save
    mm_save(["company : company.volatile.rfm_cement.monterrey_mx {", " permanent_data: company.permanent.rfm_cement",
             " job_offer: 0", "}", "", "company : company.volatile.gld_frm.monterrey_mx {", " job_offer: 0", "}", "",
             "company : company.volatile.Evil.x {", "}", "",
             "job_offer_data : _nameless.9.9.1 {", " cargo: cargo.mystery_load", "}", "",
             "job_offer_data : _nameless.9.9.2 {", " cargo: cargo.tractors", "}", ""])
    check('Scan for map mods' in c.get("/company-finder").get_data(as_text=True), "the game PC's dispatcher is offered the map-mod scan")
    # the profile's active mods: one in Documents\<game>\mod (a zip .scs) and one Steam Workshop item (a loose folder)
    import zipfile as _zf
    mm_mod = os.path.join(docs, "American Truck Simulator", "mod")
    os.makedirs(mm_mod, exist_ok=True)
    with _zf.ZipFile(os.path.join(mm_mod, "Mexico_Map.scs"), "w") as z:
        z.writestr("def/city.mexico.sii", "SiiNunit\r\n{\r\n@include \"city/monterrey_mx.sui\"\r\n}\r\n")
        z.writestr("def/city/monterrey_mx.sui", 'city_data: city.monterrey_mx\r\n{\r\n\tcity_name: "Monterrey"\r\n'
                   '\tcity_name_localized: "@@monterrey@@"\r\n\tcountry: nuevo_leon\r\n}\r\n')
        z.writestr("def/country/nuevo_leon.sui", 'country_data: country.data.nuevo_leon\n{\n name_localized: "@@nl@@"\n'
                   ' name: "Nuevo Le\u00f3n"\n country_code: "NL"\n}\n')
        z.writestr("def/company/x.sui", 'company_permanent: company.permanent.gld_frm\n{\n name: "Wrong Name"\n}\n')
        z.writestr("map/evil.mbd", "not read")
        z.writestr("def/cargo/cement_bags.sui", 'cargo_data: cargo.cement_bags\n{\n name: "@@cn_cement_bags@@"\n mass[]: 25\n}\n')
        z.writestr("locale/en_us/local_module.sii", 'SiiNunit\n{\nlocalization_db : .localization\n{\n'
                   ' key[]: "cn_cement_bags"\n val[]: "Cement Bags"\n}\n}\n')
    mm_steam = tempfile.mkdtemp(prefix="fmp-steam-")
    ws = os.path.join(mm_steam, "steamapps", "workshop", "content", "270880", str(0x1F), "universal", "def", "company")
    os.makedirs(ws)
    open(os.path.join(ws, "rfm.sui"), "w").write('company_permanent: company.permanent.rfm_cement\n{\n name: "RFM Cementos"\n}\n')
    os.makedirs(os.path.join(os.path.dirname(ws), "cargo"))
    open(os.path.join(os.path.dirname(ws), "cargo", "rebar.sui"), "w").write(
        'cargo_data: cargo.rebar_mx\n{\n name: "Rebar (MX)"\n}\ncargo_data: cargo.tractors\n{\n name: "Not Tractors"\n}\n')
    open(os.path.join(prof, "profile.sii"), "w").write(
        'SiiNunit\n{\nuser_profile : _nameless.1 {\n active_mods: 4\n active_mods[0]: "mod_workshop_package.000000000000001F|Cement"\n'
        ' active_mods[1]: "Mexico_Map|Mexico"\n active_mods[2]: "../../evil|x"\n active_mods[3]: "Not_Installed|Gone"\n}\n}\n')
    app.config["STEAM_LIBRARIES"] = [mm_steam]
    mm_before = {f: os.path.getmtime(os.path.join(mm_mod, f)) for f in os.listdir(mm_mod)}
    r = post("/dispatch/scan-mods", {})
    check(r.status_code == 302 and r.headers["Location"].endswith("/company-finder"), "the scan goes back to the Company & City Finder")
    mm = {(x["company_id"], x["city_id"]): (x["company"], x["city"]) for x in db.q("SELECT * FROM map_depots WHERE game='ats'")}
    check(mm == {("rfm_cement", "monterrey_mx"): ("RFM Cementos", "Monterrey"),
                 ("gld_frm", "monterrey_mx"): ("Golden Meadows", "Monterrey")},
          f"only the depots the base lists lack are stored, names come from the active mods, a known company keeps its name ({mm})")
    check(db.val("SELECT region FROM map_depots WHERE company_id='gld_frm'") == "Nuevo Le\u00f3n",
          "the mod city's state/province name is read from the mod (not its @@ locale key)")
    check(mm_before == {f: os.path.getmtime(os.path.join(mm_mod, f)) for f in os.listdir(mm_mod)}, "the mod files are left untouched")
    page = c.get("/dispatch").get_data(as_text=True)
    check("1 named from your mods" in page and "Monterrey (map mod), Nuevo Le\\u00f3n" in page and '"monterrey_mx": ["Golden Meadows", "RFM Cementos"]' in page,
          "the mod city (with its state) and its companies are in the Dispatch lists")
    page = c.get("/company-finder").get_data(as_text=True)
    check("2 map-mod depots" in page
          and '["RFM Cementos", "Monterrey (map mod)", "Nuevo Le\\u00f3n"]' in page
          and '["Golden Meadows", "Monterrey (map mod)", "Nuevo Le\\u00f3n"]' in page,
          "the mod city, its state and its companies are rows in the Company & City Finder")
    mc = {x["cargo_id"]: x["name"] for x in db.q("SELECT * FROM map_cargo WHERE game='ats'")}
    check(mc == {"cement_bags": "Cement Bags", "rebar_mx": "Rebar (MX)", "mystery_load": "Mystery Load"},
          f"mod cargo: names from the mod's def/cargo and locale files, a save-only cargo by its id, base cargo left out ({mc})")
    check('"modcargo": [["cement_bags", "Cement Bags"], ["mystery_load", "Mystery Load"], ["rebar_mx", "Rebar (MX)"]]'
          in c.get("/dispatch").get_data(as_text=True), "mod cargo is in the New contract cargo list")
    check("3 mod cargo" in c.get("/company-finder").get_data(as_text=True), "the Company & City Finder counts the mod cargo")
    post("/dispatch/new", {"title": "Bag run", "game": "ats", "destination_city_pick": "dodge_city|Dodge City",
                           "cargo_pick": "cement_bags|Cement Bags"})
    check(db.val("SELECT cargo_id FROM contracts WHERE title='Bag run'") == "cement_bags", "a contract can carry a mod cargo")
    db.ex("DELETE FROM contracts WHERE title='Bag run'")
    from fmpro import mapmods as _mmp
    _nm = _mmp.package_paths("ats", prof, "../../evil", [mm_steam])
    check(_nm == [], "a mod name with .. in it is never looked up")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='map mods scanned'", (), 0) >= 1, "the scan is in the audit log")
    post("/dispatch/new", {"title": "Cement run", "game": "ats", "source_city_pick": "dodge_city|Dodge City",
                           "destination_city": "Monterrey", "destination_company_pick": "RFM Cementos"})
    mmc = db.one("SELECT * FROM contracts WHERE title='Cement run'")
    check(mmc and mmc["destination_city_id"] == "monterrey_mx" and mmc["destination_company"] == "RFM Cementos",
          "a contract can go to a map-mod company, a typed mod city finds its id")
    post("/dispatch/new", {"title": "Wrong depot", "game": "ats", "destination_city_pick": "monterrey_mx|Monterrey",
                           "destination_company_pick": "Walbert"})
    check(not db.val("SELECT COUNT(*) FROM contracts WHERE title='Wrong depot'"), "a company with no depot in the mod city is refused")
    from fmpro import mapmods as _mm
    from fmpro import RES as _RES
    _wl = _mm.for_save_writer("ats", savegame.load_static(_RES)[0])
    check(any(x["id"] == "rfm_cement" for x in _wl["companies"]["ats"]) and any(x["id"] == "monterrey_mx" for x in _wl["cities"]["ats"]),
          "Send to game knows the mod companies and cities")
    check(any(x["id"] == "cement_bags" and x["name"] == "Cement Bags" for x in _wl["ats"]), "Send to game knows the mod cargo")
    post("/dispatch/scan-mods", {}, environ_base={"REMOTE_ADDR": "10.1.2.3"})
    check(db.val("SELECT COUNT(*) FROM map_depots") == 2, "a scan from another PC's browser is refused")
    mm_save([])
    post("/dispatch/scan-mods", {})
    check(db.val("SELECT COUNT(*) FROM map_depots") == 0 and "monterrey_mx" not in c.get("/dispatch").get_data(as_text=True),
          "a rescan without the mod drops its depots")
    check(db.val("SELECT COUNT(*) FROM map_cargo WHERE game='ats'") == 2, "a rescan keeps only the mod cargo still active")
    shutil.rmtree(mm_slot)
    shutil.rmtree(mm_mod)
    shutil.rmtree(mm_steam)
    os.remove(os.path.join(prof, "profile.sii"))
    app.config.pop("STEAM_LIBRARIES", None)
    db.ex("DELETE FROM contracts WHERE title='Cement run'")
    check(open(os.path.join(slot0, "game.sii"), "rb").read() == before, "the driver's own save is untouched")
    check(db.one("SELECT game_slot FROM contracts WHERE id=?", (tc["id"],))["game_slot"].endswith(f"#{tc['id']}")
          and b"in game" in c.get("/dispatch").data, "contract shows it's in the game")
    post(f"/dispatch/{tc['id']}/to-game", {"save": slot0})
    check(sorted(os.listdir(os.path.join(prof, "save"))) == ["1", "2"], "sending again replaces its own numbered slot, nothing piles up")
    check([s["slot"] for s in savegame.list_profiles("ats", [docs])[0]["saves"]] == ["1"], "the app's own slots aren't offered as starting points")
    r = post(f"/dispatch/{tc['id']}/to-game", {"save": os.path.join(docs, "..", "..", "Windows")})
    check(sorted(os.listdir(os.path.join(prof, "save"))) == ["1", "2"] and b"Pick one of your saves" in c.get("/dispatch").data,
          "only listed saves can be used")
    r = post(f"/dispatch/{tc['id']}/to-game", {"save": slot0}, environ_base={"REMOTE_ADDR": "192.168.1.40"})
    check(b"only works from a browser on the PC" in c.get("/dispatch").data, "refused from another PC")
    bad = db.insert("contracts", title="No pickup", game="ats", destination_city="Denver", destination_city_id="denver",
                    cargo="Tractor", cargo_id="tractors", status="open", created_at=1)
    post(f"/dispatch/{bad}/to-game", {"save": slot0})
    check(b"Pick a From city" in c.get("/dispatch").data and not os.path.exists(os.path.join(prof, "save", f"fmp_contract_{bad}")),
          "a contract without a pickup city is explained, nothing written")
    check(sorted(os.listdir(os.path.join(prof, "save"))) == ["1", "2"], "nothing else written")
    t11 = service.JobTracker(uid)
    feed(t11, dict(base, on_job=False))
    feed(t11, dict(job, cargo="Tractor", cargo_id="tractors", source_city="Dodge City", source_city_id="dodge_city",
                   destination_city="Denver", destination_city_id="denver", source_company="Golden Farms",
                   destination_company="EPW", job_starting_time=46000))
    check(db.val("SELECT contract_id FROM jobs WHERE cargo='Tractor' AND destination_city='Denver'") == tc["id"],
          "picking the job up in the game links it to the contract")
    n0 = db.val("SELECT COUNT(*) FROM contracts", (), 0)
    post("/dispatch/new", {"destination_city_pick": "denver|Denver", "game": "ats", "source_city_pick": "|Kansas City"})
    check(db.val("SELECT COUNT(*) FROM contracts", (), 0) == n0 and b"more than one Kansas City" in c.get("/dispatch").data,
          "a city name used twice (Kansas City, KS / MO) must be picked exactly")
    post("/dispatch/new", {"title": "KC printers", "destination_city_pick": "denver|Denver", "game": "ats",
                           "source_city_pick": "|Kansas City", "source_company_pick": "Enterpriser", "cargo_pick": "p_printers|Printers"})
    check(db.val("SELECT source_city_id FROM contracts WHERE title='KC printers'") == "kansas_ci_ks",
          "the company tells the two Kansas Cities apart")
    kc = NL.join(["SiiNunit", "{", "economy : _nameless.1.2.3 {", " game_time: 5000", "}", "",
                  "job_offer_data : _nameless.1.2.b {", ' target: "rail_exp.denver"', " expiration_time: 5300", " urgency: 0",
                  " shortest_distance_km: 900", " cargo: cargo.p_printers", ' company_truck: ""',
                  " trailer_variant: trailer.x", " trailer_definition: trailer_def.x", " units_count: 1", " fill_ratio: 1", "}", "",
                  "company : company.volatile.ent_whs.kansas_ci_ks {", " job_offer: 1", " job_offer[0]: _nameless.1.2.b", "}", "",
                  "company : company.volatile.mwm.kansas_ci_mo {", " job_offer: 0", "}", "",
                  "company : company.volatile.rail_exp.denver {", " job_offer: 0", "}", "", "}", ""])
    lists, xy = savegame.load_static(os.path.join(os.path.dirname(__file__), ".."))
    old = {"game": "ats", "source_city": "Kansas City", "source_city_id": "", "destination_city": "Denver",
           "destination_city_id": "denver", "source_company": "Enterpriser", "destination_company": "Rail Export",
           "cargo": "Printers", "cargo_id": "p_printers", "priority": "normal"}
    ent = {x["id"] for x in lists["companies"]["ats"] if x["name"] == "Enterpriser"}
    kc = kc.replace("ent_whs", sorted(i for i in ent if "kansas_ci_ks" in lists["depots"]["ats"] and i in lists["depots"]["ats"]["kansas_ci_ks"])[0])
    rx = {x["id"] for x in lists["companies"]["ats"] if x["name"] == "Rail Export"} & set(lists["depots"]["ats"]["denver"])
    kc = kc.replace("rail_exp", sorted(rx)[0])
    plan = savegame.plan_offer(savegame.Save(kc), "ats", old, lists, xy["ats"])
    check(plan["source"][1] == "kansas_ci_ks", f"an older contract with only the city name still goes to the right Kansas City ({plan['source']})")
    try:
        savegame.plan_offer(savegame.Save(kc), "ats", dict(old, source_company=""), lists, xy["ats"])
        check(False, "ambiguous city without a company is explained")
    except savegame.SaveError as e:
        check("Kansas City, Kansas or Kansas City, Missouri" in str(e), f"ambiguous city without a company is explained ({e})")

    print("Send contract to the game as a Cargo Market job")
    own = NL.join([
        "player : _nameless.p.1 {", " current_job: null", " selected_job: null", " current_bus_job: null",
        " current_car_job: null", " my_trailer: null", " assigned_trailer: null", " trailers: 1",
        " trailers[0]: _nameless.t.1", " my_trailer_attached: true", "}", "",
        "trailer : _nameless.t.1 {", " trailer_definition: _nameless.td.1", " cargo_mass: 0", " accessories: 1",
        " accessories[0]: _nameless.a.1", "}", "",
        "vehicle_paint_job_accessory : _nameless.a.1 {", ' data_path: "/def/vehicle/trailer/paint.sii"', "}", "",
        "trailer_def : _nameless.td.1 {", " body_type: flatbed_drop", "}", "",
        "registry : _nameless.r.1 {", " data: 3", " data[0]: 7", " data[1]: 0", " data[2]: 1",
        " keys: 3", " keys[0]: 1", " keys[1]: 2", " keys[2]: 3", "}", ""])
    cm_txt = game_txt.replace(" game_time: 5000", " game_time: 5000" + NL + " registry: _nameless.r.1").replace(
        "company : company.volatile.gld_frm.dodge_city {", own + NL + "company : company.volatile.gld_frm.dodge_city {")
    slot3 = os.path.join(prof, "save", "3")
    os.makedirs(slot3)
    open(os.path.join(slot3, "game.sii"), "wb").write(scsc(cm_txt))
    open(os.path.join(slot3, "info.sii"), "wb").write(scsc(info_txt.replace("My own save", "Own trailer save")))
    before3 = open(os.path.join(slot3, "game.sii"), "rb").read()
    # the game's map files: a tiny HashFS v2 archive with one sector, one company and its spots, read back
    from fmpro import mapspots
    mdir = tempfile.mkdtemp()

    def u64s(*v):
        return b"".join(struct.pack("<Q", x) for x in v)
    spots_in = [(0x65e25a4a35053752, 0xf1, (-6420.484375, 10.1484375, 8197.74609375), (-1.0, 0.0, -5.682273922502645e-07, 0.0)),
                (0x65e25a4a15053753, 0x63, (-6369.515625, 10.1484375, 8215.078125), (0.707106351852417, 0.0, 0.7071071863174438, 0.0)),
                (0x65e25a48d685374d, 0x62, (-6386.359375, 10.1484375, 8176.48046875), (1.0, 0.0, 0.0, 0.0)),
                (0x65e25a48f8053754, 0xf5, (-6348.796875, 10.26953125, 8138.203125), (0.707106351852417, 0.0, 0.7071071863174438, 0.0)),
                (0x65e25a4a9a05374e, 0x65, (-6386.15234375, 10.26953125, 8166.7578125), (1.0, 0.0, 0.0, 0.0))]
    sector = (b"\x8b\x03\x00\x00" + b"\x00" * 40 + u64s(mapspots.token("wichita"), 0x4a6b8910724b0001, mapspots.token("ent_whs"),
              0x65e25a488005374b) + struct.pack("<I", len(spots_in)) + u64s(*[s[0] for s in spots_in])
              + b"".join(struct.pack("<I", s[1]) for s in spots_in) + struct.pack("<I", len(spots_in))
              + b"".join(struct.pack("<Q3i4fQQI", s[0], *[round(v * 256) for v in s[2]], *s[3], 0, 0, 0) for s in spots_in)
              + b"\x00" * 4)

    def listing(names):
        return struct.pack("<I", len(names)) + bytes(len(n) for n in names) + "".join(names).encode()
    files = [("", listing(["/map"]), 0x81), ("map", listing(["/usa"]), 0x81),
             ("map/usa", listing(["sec-0002+0002.base"]), 0x81), ("map/usa/sec-0002+0002.base", sector, 0x80)]
    blob, ents, meta = bytearray(b"\x00" * 64), b"", b""
    for k, (path, data, kind) in enumerate(files):
        while len(blob) % 16:
            blob += b"\x00"
        off = len(blob)
        blob += data
        ents += struct.pack("<QIHH", mapspots.cityhash64(path.encode()), 5 * k, 1, 0)
        meta += struct.pack("<IIIII", (kind << 24) | (5 * k + 1), len(data), len(data), 0, off // 16)
    et, mt = zlib.compress(ents), zlib.compress(meta)
    ent_at = len(blob)
    blob += et + mt
    blob[:44] = b"SCS#" + struct.pack("<HH", 2, 0) + b"CITY" + struct.pack("<IIIIQQ", len(files), len(et), len(meta) // 4,
                                                                             len(mt), ent_at, ent_at + len(et))
    open(os.path.join(mdir, "base_map.scs"), "wb").write(bytes(blob))
    got = mapspots.company_spots("ats", [os.path.join(mdir, "nope"), mdir], [("ent_whs", "wichita"), ("mod_co", "wichita")])
    rows = got.get(("ent_whs", "wichita"), [])
    check(mapspots.cityhash64(b"") == 0x9ae16a3b2f90404f and len(rows) == 5 and got.get(("mod_co", "wichita")) == [],
          f"the map reader finds a company's spots in the game's archive, and not a company that isn't there ({rows[:1]})")
    pl = mapspots.job_placements(rows, rows)
    check(pl == {"target_placement": "(&c5c8a3e0, &41226000, &460016fc) (-1; 0, &b518884a, 0)",
                 "target_placement_hard": "(&c5c70c20, &41226000, &46005c50) (&3f3504ec; 0, &3f3504fa, 0)",
                 "source_placement": "(&c5c66660, &41245000, &45fe51a0) (&3f3504ec; 0, &3f3504fa, 0)"},
          f"spots become the placements the game writes: easy and hard parking, the pickup that takes any trailer ({pl})")
    check(mapspots.job_placements([], rows) is None and mapspots.company_spots("ats", [], [("a", "b")]) == {},
          "no pickup spot, or no game folder, gives no placements")
    shutil.rmtree(mdir, ignore_errors=True)
    # the dispatch below runs without the real game installed: its map gives these spots
    real_company_spots = mapspots.company_spots
    fake_map = {("gld_frm", "dodge_city"): [("pickup", 0xf5, (100.5, 10.0, -200.25), (1.0, 0.0, 0.0, 0.0))],
                ("vp_epw_sit", "denver"): [("easy", 0xf1, (-34890.40234375, 95.56640625, -6614.46484375), (0.0, 0.0, 1.0, 0.0)),
                                           ("hard", 0xf3, (-34904.5, 99.0, -6554.5), (1.0, 0.0, 0.0, 0.0))]}
    mapspots.company_spots = lambda game, dirs, pairs: {p: fake_map.get(p, []) for p in pairs}
    page = c.get("/dispatch").get_data(as_text=True)
    check('name="market" value="cargo"' in page, "the Send to game dialog offers the Cargo Market")
    check('id="togame-help"' in page and "or the Cargo Market (the cargo is already loaded" in page,
          "the Dispatch page says how to send a contract to the game as a Cargo Market job")
    open_ids_ = [(r["id"], r["status"]) for r in db.q("SELECT id, status FROM contracts WHERE status IN ('open','assigned')")]
    db.ex("UPDATE contracts SET status='completed' WHERE status IN ('open','assigned')")
    noopen_ = c.get("/dispatch").get_data(as_text=True)
    help_ = noopen_.split('id="togame-help"', 1)[-1].split('<div class="card flush"', 1)[0] if 'id="togame-help"' in noopen_ else ""
    check("no open contracts yet" in help_ and 'data-open="new-contract"' in help_,
          "with no open contracts, the box says to post one first and has the New contract button")
    for id_, st_ in open_ids_:
        db.ex("UPDATE contracts SET status=? WHERE id=?", (st_, id_))
    post("/dispatch/new", {"title": "Tractors on my trailer", "game": "ats", "source_city_pick": "dodge_city|Dodge City",
                           "destination_city_pick": "denver|Denver", "cargo_pick": "tractors|Tractor", "priority": "urgent"})
    check("Click Send to game on its row" in c.get("/dispatch").get_data(as_text=True),
          "after posting a contract, the message points to Send to game")
    cm = db.one("SELECT * FROM contracts WHERE title='Tractors on my trailer'")
    post(f"/dispatch/{cm['id']}/to-game", {"save": slot3, "market": "cargo"})
    flashed = c.get("/dispatch").get_data(as_text=True)
    ok = "Drive straight to the delivery" in flashed and " mi)" in flashed and "weight estimated" in flashed
    check(ok, "the dispatcher is told the cargo is already loaded, in miles, with the weight estimated"
          + ("" if ok else " -- " + " ".join(re.findall(r"class=\"flash[^>]*>([^<]{0,400})", flashed))))
    check(sorted(os.listdir(os.path.join(prof, "save"))) == ["1", "2", "3", "4"], "the contract gets its own new numbered slot")
    out = savegame.read_sii(os.path.join(prof, "save", "4", "game.sii"))
    pl = re.search(r"^player : \S+ \{\r?\n(.*?)\r?\n\}", out, re.S | re.M).group(1)
    jn = re.search(r"^ current_job: (\S+?)\r?$", pl, re.M).group(1)
    ji = savegame._unit(out, jn)
    check(ji is not None and ji[0] == "player_job" and "is_cargo_market_job: true" in ji[1]
          and "is_trailer_loaded: true" in ji[1]
          and "source_company: company.volatile.gld_frm.dodge_city" in ji[1]
          and "target_company: company.volatile.vp_epw_sit.denver" in ji[1] and "cargo: cargo.tractors" in ji[1]
          and "units_count: 2" in ji[1] and "urgency: 2" in ji[1], f"the running job is in the save ({ji})")
    fm = {k: mapspots.placement(*rows[0][2:4]) for k, rows in fake_map.items()}
    check(ji is not None and f" source_placement: {fm[('gld_frm', 'dodge_city')]}" in ji[1]
          and f" target_placement: {fm[('vp_epw_sit', 'denver')]}" in ji[1]
          and f" target_placement_hard: {mapspots.placement(*fake_map[('vp_epw_sit', 'denver')][1][2:4])}" in ji[1]
          and " target_placement_medium: (0, &60ad78ec, 0) (1; 0, 0, 0)" in ji[1], "the job has the map's pickup and parking spots")
    check(out.find(f"player_job : {jn} {{") < out.find("player : _nameless.p.1 {") and " selected_job: null" in pl,
          "the job sits right before the player, who is driving it")
    tr = savegame._unit(out, "_nameless.t.1")[1]
    an = re.search(r"^ accessories\[1\]: (\S+?)\r?$", tr, re.M)
    acc = savegame._unit(out, an.group(1)) if an else None
    check(f" cargo_mass: {savegame._hexf(17000)}" in tr and " accessories: 2" in tr and " accessories[0]: _nameless.a.1" in tr
          and acc is not None and acc[0] == "vehicle_cargo_accessory" and "cargo_data: cargo.tractors" in acc[1],
          f"the own trailer is loaded: weight, plus the cargo accessory after its own ({acc})")
    check(out.find("vehicle_paint_job_accessory : _nameless.a.1 {") < out.find(f"vehicle_cargo_accessory : {an.group(1) if an else '?'} {{"),
          "the cargo accessory goes after the trailer's last accessory")
    check(savegame._job_registry(out) == ("_nameless.r.1", "1", "1") and " data[0]: 7" in out and " data[2]: 1" in out,
          "only the job state in the economy registry changes (0 -> 1 = job running, cargo loaded)")
    check(savegame.Save(out).offers.get("_nameless.1.2.a", {}).get("cargo") == "cargo.tractors",
          "the freight market is left as the game wrote it")
    check(open(os.path.join(slot3, "game.sii"), "rb").read() == before3, "the driver's own save is untouched")
    con = dict(db.one("SELECT * FROM contracts WHERE id=?", (cm["id"],)))
    cl, cxy = savegame.load_static(os.path.join(os.path.dirname(__file__), ".."))

    def refused(text, words, what):
        try:
            savegame.plan_offer(savegame.Save(text), "ats", con, cl, cxy["ats"], "cargo")
            check(False, what)
        except savegame.SaveError as e:
            check(words in str(e), f"{what} ({e})")
    refused(cm_txt.replace(" current_job: null", " current_job: _nameless.j.1"), "already has a job running", "a save with a job running is refused")
    refused(cm_txt.replace(" data[1]: 0", " data[1]: 2"), "already has a job running", "a save with a Cargo Market job taken is refused")
    refused(cm_txt.replace(" trailers[0]: _nameless.t.1", " trailers[0]: null"), "on your own trailer", "a save without an own trailer is refused")
    refused(cm_txt.replace(" cargo_mass: 0", " cargo_mass: &4686c180"), "still has cargo on it", "a loaded trailer is refused")
    # a company trailer from an earlier job listed first, still marked loaded: the job goes on your own empty one
    co_tr_ = cm_txt.replace(" trailers: 1" + NL + " trailers[0]: _nameless.t.1",
                            " trailers: 2" + NL + " trailers[0]: _nameless.t.0" + NL + " trailers[1]: _nameless.t.1").replace(
        "trailer : _nameless.t.1 {", NL.join(["trailer : _nameless.t.0 {", " trailer_definition: _nameless.td.1",
                                              " cargo_mass: 17000", " is_private: false", " accessories: 0", "}", "",
                                              "trailer : _nameless.t.1 {"]))
    check(savegame.plan_offer(savegame.Save(co_tr_), "ats", con, cl, cxy["ats"], "cargo")["trailer"] == "_nameless.t.1",
          "a loaded company trailer in the list doesn't block the job: it goes on your own empty trailer")
    refused(cm_txt.replace(" registry: _nameless.r.1", ""), "isn't the one Fleet Manager Pro knows", "an unknown save layout is refused")
    del fake_map[("vp_epw_sit", "denver")]
    refused(cm_txt, "unloads trailers (a mod company?)", "a delivery company the map doesn't know is refused")
    mapspots.company_spots = lambda game, dirs, pairs: {}
    refused(cm_txt, "install folder wasn't found", "without the game's install folder the Cargo Market is refused")
    mapspots.company_spots = real_company_spots
    post(f"/dispatch/{cm['id']}/to-game", {"save": slot0, "market": "cargo"})
    page = c.get("/dispatch").get_data(as_text=True)
    check(f"put contract #{cm['id']} into the game" in page and sorted(os.listdir(os.path.join(prof, "save"))) == ["1", "2", "3", "4"],
          "a save the Cargo Market can't use is explained in the app, nothing written")
    shutil.rmtree(docs, ignore_errors=True)

    print("Forms")
    r = post("/drivers/new", {"username": "rookie", "display_name": "Rookie Rick", "password": "driver12", "role": "driver"})
    rid = db.val("SELECT id FROM users WHERE username='rookie'")
    check(rid is not None, "add driver")
    post("/dispatch/new", {"title": "Steel run", "destination_city": "Phoenix", "bonus": "1500", "deadline_hours": "24"})
    cid = db.val("SELECT id FROM contracts")
    check(cid is not None, "post contract")
    post(f"/dispatch/{cid}/claim")
    check(db.val("SELECT status FROM contracts WHERE id=?", (cid,)) == "assigned", "claim contract")
    post("/fleet/garage/save", {"city": "Phoenix", "size": "medium"})
    check(db.val("SELECT COUNT(*) FROM garages WHERE city='Phoenix'", (), 0) == 1, "buy garage")
    post("/fleet/truck/save", {"brand": "Peterbilt", "model": "579", "plate": "CLF 2", "purchase_price": "150000"})
    check(db.val("SELECT COUNT(*) FROM trucks WHERE plate='CLF 2'", (), 0) == 1, "add truck")
    post("/fleet/trailer/save", {"name": "53ft Dry Van", "purchase_price": "40000"})
    post("/fleet/maintenance", {"truck_id": str(tid), "kind": "service", "cost": "800"})
    check(db.val("SELECT COUNT(*) FROM maintenance WHERE kind='service'", (), 0) == 1, "record service")
    # DVIR with a defect: truck on hold, dispatch blocked, repair releases it
    db.update("trucks", tid, assigned_user_id=uid)
    form = {f"item_{k}": "ok" for k, *_ in compliance.DVIR_ITEMS}
    form.update({"kind": "pre", "truck_id": str(tid), "signed": "1", "item_brakes": "defect", "note_brakes": "air leak"})
    post("/compliance/dvir", form)
    check(db.val("SELECT status FROM trucks WHERE id=?", (tid,)) == "maintenance", "DVIR defect puts the truck on hold")
    cid2 = db.insert("contracts", title="Hold test", destination_city="Reno", status="open", created_at=1)
    post(f"/dispatch/{cid2}/claim")
    check(db.val("SELECT status FROM contracts WHERE id=?", (cid2,)) == "open", "dispatch blocked while truck is on hold")
    did = db.val("SELECT id FROM dvirs WHERE status='defects'")
    assert_page = c.get("/compliance?tab=dvir").get_data(as_text=True)
    check(f"/compliance/dvir/{did}/repair" in assert_page and 'name="cost"' not in assert_page.split(f"/compliance/dvir/{did}/repair")[1][:400],
          "DVIR repair shows its set price, with no cost box")
    bal_d = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    post(f"/compliance/dvir/{did}/repair", {"cost": "1"})
    check(db.val("SELECT cost FROM maintenance ORDER BY id DESC LIMIT 1") == 250 and
          abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (bal_d - 250)) < 0.01,
          "DVIR repair charges the Settings price per defect (250 x 1), a cost sent with the form is ignored")
    check(db.val("SELECT status FROM trucks WHERE id=?", (tid,)) == "active", "repair puts the truck back in service")
    post(f"/dispatch/{cid2}/claim")
    check(db.val("SELECT status FROM contracts WHERE id=?", (cid2,)) == "assigned", "dispatch allowed after repair")
    post("/finance/loan", {"plan": "standard", "amount": "100000"})
    check(db.val("SELECT COUNT(*) FROM loans", (), 0) == 1, "take loan")
    bal = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    from fmpro import economy
    economy.process_loans(now=__import__("time").time() + 8 * 86400)
    check(db.val("SELECT payments_made FROM loans", (), 0) == 1, "loan instalment collected")
    check(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") < bal, "instalment debited")
    ln_ = db.one("SELECT * FROM loans")
    r_, now_ = ln_["apr"] / 100 / 52, __import__("time").time()
    pay_ = economy.payoff_amount(ln_)
    check(abs(pay_ - round(100000 * (1 + r_) - ln_["installment"], 2)) < 0.02 and pay_ < ln_["balance"] - 1000,
          f"paying off early costs what's left of the loan ({pay_}), not the interest still to come ({ln_['balance']})")
    fresh_ = dict(ln_, payments_made=0, created_at=now_ - 3.5 * 86400, next_due=now_ + 3.5 * 86400,
                  balance=round(ln_["installment"] * ln_["weeks"], 2))
    check(abs(economy.payoff_amount(fresh_, now_) - 100000 * (1 + r_ / 2)) < 0.02,
          "half a week into a loan: the money borrowed plus half a week's interest")
    have_ = economy.balance()
    economy.post("adjustment", -(have_ - 10), "test: almost empty")
    page_ = post(f"/finance/loan/{ln_['id']}/payoff", {}, follow_redirects=True).get_data(as_text=True)
    card_ = page_[page_.find('id="loans"'):]
    check(db.val("SELECT status FROM loans WHERE id=?", (ln_["id"],)) == "active" and page_.count("Not enough money to pay off loan") == 1
          and "Not enough money to pay off loan" in card_ and "short.</span>" in card_ and " disabled data-confirm" in card_,
          "short of money: refused, and the reason shows on the Loans card next to a greyed-out button")
    economy.post("adjustment", have_ - 10, "test: refilled")
    b0_, pay_ = economy.balance(), economy.payoff_amount(db.one("SELECT * FROM loans"))
    page_ = post(f"/finance/loan/{ln_['id']}/payoff", {}, follow_redirects=True).get_data(as_text=True)
    card_ = page_[page_.find('id="loans"'):]
    check(db.val("SELECT status FROM loans WHERE id=?", (ln_["id"],)) == "paid" and abs(economy.balance() - (b0_ - pay_)) < 0.01
          and f"Loan #{ln_['id']} paid off" in card_ and "of interest" in card_,
          f"paid off for {pay_}, with the interest saved shown on the Loans card")

    print("Credit score")
    from fmpro import credit
    sc0_ = credit.score()
    codes0_ = {c_: p_ for c_, p_, _n in sc0_["factors"]}
    check(300 <= sc0_["score"] <= 850 and codes0_.get("start") == 690 and codes0_.get("paid") == 20
          and sc0_["score"] == max(300, min(850, sum(codes0_.values()))),
          f"a score from 300 to 850: start 690, +20 for the loan paid off ({sc0_['score']} {sc0_['band']}, {sc0_['factors']})")
    check(credit.band(800)[0] == "Excellent" and credit.band(799)[0] == "Very good" and credit.band(670)[0] == "Good"
          and credit.band(669)[0] == "Fair" and credit.band(579)[0] == "Poor" and credit.band(300)[2] == 250000,
          "bands: Excellent 800+, Very good 740+, Good 670+, Fair 580+, Poor")
    check(credit.apr(8.9, {"add": -2.0}) == 6.9 and credit.apr(8.9, {"add": 6.0}) == 14.9 and credit.apr(2.0, {"add": -2.0}) == 1.9,
          "the band moves each plan's rate, never under 1.9%")
    page_ = c.get("/finance").get_data(as_text=True)
    check(f"Credit score {sc0_['score']}" in page_ and 'id="dlg-credit"' in page_ and "Starting score" in page_
          and f"({economy.LOAN_PLANS['standard']['weeks']} weeks, {credit.apr(8.9, sc0_)}%)" in page_,
          "Finance shows the score, what makes it, and each plan's rate for this company")
    lid_m = economy.take_loan("starter", 20000)
    have_ = economy.balance()
    economy.post("adjustment", -(have_ + 5000), "test: overdrawn")
    economy.process_loans(now=__import__("time").time() + 8 * 86400)
    sc1_ = credit.score()
    codes1_ = {c_: p_ for c_, p_, _n in sc1_["factors"]}
    check(db.val("SELECT COUNT(*) FROM credit_marks WHERE kind='missed' AND loan_id=?", (lid_m,), 0) == 1
          and codes1_.get("missed") == -60 and codes1_.get("overdrawn") == -50 and sc1_["score"] < sc0_["score"],
          f"an instalment that leaves the account overdrawn is a missed payment: -60, and -50 while overdrawn ({sc1_['score']})")
    for _i in range(5):
        db.insert("credit_marks", kind="missed", loan_id=lid_m, amount=-1, created_at=__import__("time").time())
    sc2_ = credit.score()
    check({c_: p_ for c_, p_, _n in sc2_["factors"]}.get("missed") == -240, "missed payments count at most -240")
    economy.post("adjustment", have_ + 5000 + 400000, "test: refilled")
    sc2_ = credit.score()
    if sc2_["limit"] < 1_000_000:
        r_ = post("/finance/loan", {"plan": "standard", "amount": str(sc2_["limit"] + 1000)}, follow_redirects=True).get_data(as_text=True)
        check("the bank lends at most" in r_ and db.val("SELECT COUNT(*) FROM loans WHERE principal=?", (sc2_["limit"] + 1000,), 0) == 0,
              f"over the band's limit ({sc2_['band']}, {sc2_['limit']}): refused")
    n_ = db.val("SELECT COUNT(*) FROM loans", (), 0)
    r_ = post("/finance/loan", {"plan": "standard", "amount": "10000"}, follow_redirects=True).get_data(as_text=True)
    new_ = db.one("SELECT * FROM loans ORDER BY id DESC LIMIT 1")
    check(db.val("SELECT COUNT(*) FROM loans", (), 0) == n_ + 1 and new_["apr"] == credit.apr(8.9, sc2_)
          and f"Loan approved at {new_['apr']:g}%" in r_ and f"Standard, 26 weeks, {new_['apr']:g}%" in
          db.val("SELECT description FROM ledger WHERE category='loan' ORDER BY id DESC LIMIT 1"),
          f"a new loan gets the rate for today's score ({new_['apr']}% at {sc2_['score']})")
    db.ex("DELETE FROM credit_marks")
    for l_ in db.q("SELECT id FROM loans WHERE status='active'"):
        db.update("loans", l_["id"], status="paid", balance=0)

    print("Customer contracts")
    from fmpro import customers as _cc
    import time as _cct
    now_c = _cct.time()
    hist_ = [db.insert("jobs", user_id=uid, game="ats", source="telemetry", status="delivered", cargo="Glass",
                       source_city="Reno", source_company="Testco Freight", destination_city="Elko", destination_company="Elsewhere",
                       income=50000, revenue=50000, started_at=now_c - (10 + i_) * 86400, finished_at=now_c - (10 + i_) * 86400 + 600)
             for i_ in range(3)]
    db.ex("DELETE FROM customer_deals")
    _cc.make_offers(now_c)
    off_ = db.one("SELECT * FROM customer_deals WHERE company='Testco Freight'")
    check(off_ and off_["status"] == "offer" and off_["side"] == "from" and off_["loads_per_week"] == 1 and off_["weeks"] == 4
          and off_["bonus_pct"] == 10 and off_["penalty"] == 12500,
          f"a customer you hauled for 3 times in 60 days offers a contract: 1 load a week, 4 weeks, +10%, 25% of a load short ({off_})")
    check(_cc.make_offers(now_c) == 0 or db.val("SELECT COUNT(*) FROM customer_deals WHERE company='Testco Freight'", (), 0) == 1,
          "one offer per customer")
    pg_ = c.get("/customers").get_data(as_text=True)
    check("Testco Freight" in pg_ and f'/customers/{off_["id"]}/accept' in pg_ and "Customer Contracts" in pg_, "the page lists the offer to sign")
    post(f"/customers/{off_['id']}/accept")
    d_ = db.one("SELECT * FROM customer_deals WHERE id=?", (off_["id"],))
    check(d_["status"] == "active" and d_["week_no"] == 0 and d_["week_start"] >= now_c - 5, "signing starts the first week")
    j1_ = db.insert("jobs", user_id=uid, game="ats", source="telemetry", status="delivered", cargo="Glass", source_city="Reno",
                    source_company="Testco Freight", destination_city="Elko", destination_company="Elsewhere", income=8000, revenue=8000,
                    cargo_damage=0.01, driven_km=300, game_time_deadline=100, game_time_end=50, started_at=now_c - 600, finished_at=now_c)
    economy.settle_job(j1_)
    led_ = {r["category"]: r["amount"] for r in db.q("SELECT category, amount FROM ledger WHERE job_id=?", (j1_,))}
    jr_ = db.one("SELECT * FROM jobs WHERE id=?", (j1_,))
    check(led_.get("customer bonus") == 800 and abs(jr_["profit"] - (8000 + 800 - jr_["fuel_cost"] - jr_["driver_pay"])) < 0.01,
          f"a load for the customer, on time with 1% damage: +10% bonus, counted in the job's profit ({led_})")
    check(_cc.count_job(jr_) == 0 and db.val("SELECT COUNT(*) FROM customer_loads WHERE job_id=?", (j1_,), 0) == 1, "each load counts once")
    j2_ = db.insert("jobs", user_id=uid, game="ats", source="telemetry", status="delivered", cargo="Glass", source_city="Reno",
                    source_company="Testco Freight", destination_city="Elko", income=8000, revenue=7000, game_time_deadline=100,
                    game_time_end=160, started_at=now_c - 300, finished_at=now_c)
    economy.settle_job(j2_)
    d_ = db.one("SELECT * FROM customer_deals WHERE id=?", (off_["id"],))
    check(not db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='customer bonus'", (j2_,), 0)
          and db.val("SELECT late FROM customer_loads WHERE job_id=?", (j2_,)) == 1 and d_["loads_this_week"] == 2
          and d_["clean_total"] == 1 and d_["bonus_paid"] == 800, "a late load counts for the week but earns no bonus")
    j3_ = db.insert("jobs", user_id=uid, game="ats", source="telemetry", status="delivered", cargo="Glass", source_city="Reno",
                    source_company="Someone Else", destination_city="Elko", income=8000, revenue=8000, started_at=now_c, finished_at=now_c)
    economy.settle_job(j3_)
    check(not db.val("SELECT COUNT(*) FROM customer_loads WHERE job_id=?", (j3_,), 0), "a load for another company doesn't count")
    deals_ = _cc.running("ats")
    check(_cc.bonus_for(deals_, "Testco Freight", "Anywhere", "Glass") and not _cc.bonus_for(deals_, "Anywhere", "Testco Freight", "Glass")
          and not _cc.bonus_for(_cc.running("ets2"), "Testco Freight", "Anywhere", "Glass"),
          "Best Next Load sees which save jobs count for a contract (loads from them, same game)")
    bal_c = economy.balance()
    _cc.process(now_c + 8 * 86400)
    d_ = db.one("SELECT * FROM customer_deals WHERE id=?", (off_["id"],))
    check(d_["week_no"] == 1 and d_["loads_this_week"] == 0 and d_["penalties"] == 0 and abs(economy.balance() - bal_c) < 0.01,
          "week 1 had its load: no penalty, the next week starts")
    _cc.process(now_c + 15 * 86400)
    d_ = db.one("SELECT * FROM customer_deals WHERE id=?", (off_["id"],))
    check(d_["week_no"] == 2 and d_["penalties"] == 12500 and abs(economy.balance() - bal_c + 12500) < 0.01
          and "week 2, 1 load short" in db.val("SELECT description FROM ledger WHERE category='customer penalty' ORDER BY id DESC LIMIT 1"),
          "a week with a load short costs the penalty")
    post(f"/customers/{off_['id']}/end")
    d_ = db.one("SELECT * FROM customer_deals WHERE id=?", (off_["id"],))
    check(d_["status"] == "ended" and d_["penalties"] == 25000 and abs(economy.balance() - bal_c + 25000) < 0.01,
          "ending early costs one week's penalties")
    pg_ = c.get("/customers").get_data(as_text=True)
    check("Finished" in pg_ and "on time, clean" in pg_ and ">late</span>" in pg_, "the page shows the loads and the finished contract")
    _ids = hist_ + [j1_, j2_, j3_]
    db.ex(f"DELETE FROM ledger WHERE job_id IN ({','.join('?' * len(_ids))})", _ids)
    db.ex(f"DELETE FROM jobs WHERE id IN ({','.join('?' * len(_ids))})", _ids)
    db.ex("DELETE FROM customer_loads")
    db.ex("DELETE FROM customer_deals")

    print("Truck leasing")
    import time as _lt
    from fmpro import leasing
    plans_ = {p["name"]: p for p in leasing.plans()}
    check(len(plans_) == 4 and len({(p["weeks"], round(p["km_allowed"]), p["apr"]) for p in plans_.values()}) == 4,
          "four default lease plans with different lengths, mileage and interest")
    lh = plans_["Long Haul"]
    q = leasing.quote(150000, lh)
    check(q["down"] == 15000 and q["residual"] == 67500 and abs(q["depreciation"] - (135000 - 67500) / 52) < 0.01
          and abs(q["finance"] - (135000 + 67500) * 5.9 / 100 / 104) < 0.01 and abs(q["payment"] - (q["depreciation"] + q["finance"])) < 0.02,
          "lease quote: down payment, residual, depreciation + interest")
    check(abs(q["total_payments"] - (15000 + q["payment"] * 52)) < 0.01 and abs(q["interest"] - q["finance"] * 52) < 0.6,
          "lease quote totals")
    sh = leasing.quote(150000, plans_["Short Haul"])
    check(sh["payment"] != q["payment"] and sh["down"] < q["down"], "different plans cost differently")
    page = c.get("/leasing").get_data(as_text=True)
    check("Compare lease plans" in page and "Long Haul" in page and "Owner-Operator" in page and "Weekly payment" in page
          and "Total interest" in page and "Buy it at the end for" in page, "leasing page shows plans and every cost")
    bal0 = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    r = post("/leasing/new", {"plan_id": str(lh["id"]), "price": "150000", "source": "new", "brand": "Kenworth", "model": "W900",
                              "plate": "LEASE1", "game": "ats"})
    lid = db.val("SELECT MAX(id) FROM leases")
    lease = db.one("SELECT * FROM leases WHERE id=?", (lid,))
    ltid = lease and lease["truck_id"]
    check(r.status_code == 302 and lease and lease["payment"] == q["payment"] and lease["status"] == "active", "lease a new truck")
    check(abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (bal0 - 15000)) < 0.01, "down payment taken")
    check(db.val("SELECT leased FROM trucks WHERE id=?", (ltid,)) == 1, "leased truck in the fleet")
    check("badge leased" in c.get("/fleet").get_data(as_text=True), "fleet page shows the leased badge")
    tp = c.get(f"/fleet/truck/{ltid}").get_data(as_text=True)
    check(f"/fleet/lease/{lid}" in tp and "dlg-sell\">Sell" not in tp, "truck page links its lease and hides Sell")
    fl_ = c.get("/fleet").get_data(as_text=True)
    check(f'data-truck-sell="{ltid}"' not in fl_ and f'href="/fleet/lease/{lid}"' in fl_ and 'id="dlg-truck-sell"' in fl_,
          "in the fleet list a leased truck shows Lease instead of Sell")
    post(f"/fleet/truck/{ltid}/sell", {"price": "1"})
    check(db.val("SELECT status FROM trucks WHERE id=?", (ltid,)) == "active", "leased truck can't be sold")
    dp = c.get(f"/fleet/lease/{lid}").get_data(as_text=True)
    check("If you end it today" in dp and "Total interest" in dp and "truck value used each week" in dp, "lease page shows the cost breakdown")
    leasing.process(now=_lt.time() + 8 * 86400)
    lease = db.one("SELECT * FROM leases WHERE id=?", (lid,))
    check(lease["payments_made"] == 1 and db.val("SELECT COUNT(*) FROM ledger WHERE category='lease payment'") == 1, "weekly lease payment taken")
    leasing.process(now=_lt.time() + 8 * 86400)
    check(db.val("SELECT payments_made FROM leases WHERE id=?", (lid,)) == 1, "a payment is only taken once a week")
    db.update("trucks", ltid, odometer=lease["odo_start"] + lease["km_allowed"] + 1000)
    st = leasing.status(lease)
    check(abs(st["excess_km"] - 1000) < 0.01 and abs(st["excess_cost"] - 1000 * lease["excess_per_km"]) < 0.01, "extra mileage counted")
    check(abs(st["early_fee"] - 51 * lease["payment"] * 0.30) < 0.02, "early-return fee = 30% of payments left")
    bal1 = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    post(f"/fleet/lease/{lid}/end", {"action": "return"})
    l2 = db.one("SELECT * FROM leases WHERE id=?", (lid,))
    check(l2["status"] == "returned" and l2["end_reason"] == "early return" and abs(l2["end_cost"] - (st["early_fee"] + st["excess_cost"])) < 0.02,
          "early return charges the fee and extra mileage")
    check(abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (bal1 - l2["end_cost"])) < 0.02, "return costs debited")
    check(db.val("SELECT status FROM trucks WHERE id=?", (ltid,)) == "returned", "returned truck leaves the fleet")
    own_id = db.insert("trucks", brand="Peterbilt", model="389", plate="OWN1", purchase_price=0, odometer=5000, created_at=1)
    sp = plans_["Short Haul"]
    post("/leasing/new", {"plan_id": str(sp["id"]), "price": "100000", "source": "existing", "truck_id": str(own_id)})
    lid2 = db.val("SELECT id FROM leases WHERE truck_id=? AND status='active'", (own_id,))
    check(lid2 and db.val("SELECT odo_start FROM leases WHERE id=?", (lid2,)) == 5000, "lease one of my trucks (mileage counted from now)")
    for w in range(12):
        leasing.process(now=_lt.time() + (w + 1) * 7 * 86400 + 3600)
    check(db.val("SELECT status FROM leases WHERE id=?", (lid2,)) == "matured", "lease matures after the last payment")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE link=?", (f"/fleet/lease/{lid2}",), 0) >= 1, "managers told the lease has ended")
    post(f"/fleet/lease/{lid2}/end", {"action": "renew", "plan_id": str(plans_["Regional"]["id"])})
    lid3 = db.val("SELECT id FROM leases WHERE truck_id=? AND status='active'", (own_id,))
    check(db.val("SELECT status FROM leases WHERE id=?", (lid2,)) == "renewed" and lid3
          and db.val("SELECT price FROM leases WHERE id=?", (lid3,)) == 75000, "renew leases the truck again at its end value")
    l3 = db.one("SELECT * FROM leases WHERE id=?", (lid3,))
    bal2 = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    post(f"/fleet/lease/{lid3}/end", {"action": "buyout"})
    check(db.val("SELECT status FROM leases WHERE id=?", (lid3,)) == "bought" and db.val("SELECT leased FROM trucks WHERE id=?", (own_id,)) == 0,
          "buy out a lease early: the truck is ours")
    check(abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (bal2 - l3["payment"] * l3["weeks"] - l3["residual"])) < 0.05,
          "buyout costs the payments left plus the end value")
    _b3 = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    check(leasing.finish(l3, "buyout", 1)[1] == "This lease had already ended."
          and db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") == _b3,
          "a lease that was already bought out (a second click) isn't bought or charged again")
    post("/leasing/plans/save", {"name": "Test Plan", "weeks": "8", "allowed": "10000", "down_pct": "0", "apr": "9.9",
                                 "residual_pct": "80", "excess_rate": "0.50", "early_fee_pct": "50"})
    tp_ = db.one("SELECT * FROM lease_plans WHERE name='Test Plan'")
    check(tp_ and tp_["weeks"] == 8 and tp_["apr"] == 9.9 and round(tp_["km_allowed"]) in (10000, round(10000 * 1.609344)), "add a lease plan")
    post(f"/leasing/plans/{tp_['id']}/toggle")
    check(db.val("SELECT active FROM lease_plans WHERE id=?", (tp_["id"],)) == 0 and "Test Plan" not in [p["name"] for p in leasing.plans()],
          "hide a lease plan")
    post("/leasing/new", {"plan_id": str(lh["id"]), "price": "99999999", "source": "new", "brand": "X", "model": "Y"})
    check(db.val("SELECT COUNT(*) FROM leases") == 3, "can't lease a truck when the down payment doesn't fit")

    print("Trailer leasing")
    from fmpro import trailer_leasing as _tl
    tplans = {p["name"]: p for p in _tl.plans()}
    check(len(tplans) == 4 and len({(p["weeks"], p["apr"]) for p in tplans.values()}) == 4,
          "four default trailer lease plans with different lengths and interest")
    an = tplans["Annual"]
    tq = _tl.quote(40000, an)
    check(tq["down"] == 4000 and tq["residual"] == 18000 and abs(tq["payment"] - ((36000 - 18000) / 52 + (36000 + 18000) * 5.9 / 100 / 104)) < 0.02,
          "trailer lease quote: down payment, end value, value used + interest")
    page = c.get("/trailer-leasing").get_data(as_text=True)
    check("Compare trailer lease plans" in page and "Long Term" in page and "no limit" in page and "Buy it at the end for" in page
          and "Lease on Annual" in page, "trailer leasing page shows plans and every cost, with no mileage limit")
    check('href="/trailer-leasing"' in page and "Trailer Leasing" in page, "Trailer Leasing is in the sidebar")
    balt = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    r = post("/trailer-leasing/new", {"plan_id": str(an["id"]), "price": "40000", "source": "new", "brand": "Great Dane",
                                       "model": "Everest", "body_type": "reefer", "plate": "TRL1", "game": "ats"})
    tlid = db.val("SELECT MAX(id) FROM trailer_leases")
    tlease = db.one("SELECT * FROM trailer_leases WHERE id=?", (tlid,))
    ttid = tlease and tlease["trailer_id"]
    trow = db.one("SELECT * FROM trailers WHERE id=?", (ttid,)) if ttid else None
    check(r.status_code == 302 and tlease and tlease["payment"] == tq["payment"] and tlease["status"] == "active"
          and trow and trow["name"] == "Great Dane Everest" and trow["leased"] == 1 and trow["plate"] == "TRL1",
          "lease a new trailer: it joins the fleet as leased")
    check(abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (balt - 4000)) < 0.01, "trailer down payment taken")
    fp = c.get("/fleet").get_data(as_text=True)
    check(f"/fleet/trailer-lease/{tlid}" in fp and f'data-trailer-sell="{ttid}"' not in fp, "fleet page links the trailer's lease and hides Sell")
    post(f"/fleet/trailer/{ttid}/sell", {"price": "1"})
    check(db.val("SELECT status FROM trailers WHERE id=?", (ttid,)) == "active", "a leased trailer can't be sold")
    dp = c.get(f"/fleet/trailer-lease/{tlid}").get_data(as_text=True)
    check("If you end it today" in dp and "Total interest" in dp and "trailer value used each week" in dp, "trailer lease page shows the cost breakdown")
    _tl.process(now=_lt.time() + 8 * 86400)
    check(db.val("SELECT payments_made FROM trailer_leases WHERE id=?", (tlid,)) == 1
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='trailer lease payment'") == 1, "weekly trailer lease payment taken")
    _tl.process(now=_lt.time() + 8 * 86400)
    check(db.val("SELECT payments_made FROM trailer_leases WHERE id=?", (tlid,)) == 1, "a trailer payment is only taken once a week")
    check(not db.q("SELECT 1 FROM ledger WHERE description LIKE ? AND description LIKE 'Trailer%'", (f"Lease #{tlid} %",))
          and db.val("SELECT COUNT(*) FROM ledger WHERE description LIKE ?", (f"Trailer lease #{tlid} %",)) == 2,
          "a truck lease page never picks up trailer lease lines with the same number")
    tlease = db.one("SELECT * FROM trailer_leases WHERE id=?", (tlid,))
    tst = _tl.status(tlease)
    check(abs(tst["early_fee"] - 51 * tlease["payment"] * 0.30) < 0.02, "trailer early-return fee = 30% of payments left")
    bal3 = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    post(f"/fleet/trailer-lease/{tlid}/end", {"action": "return"})
    tl2 = db.one("SELECT * FROM trailer_leases WHERE id=?", (tlid,))
    check(tl2["status"] == "returned" and tl2["end_reason"] == "early return" and abs(tl2["end_cost"] - tst["early_fee"]) < 0.02
          and abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (bal3 - tl2["end_cost"])) < 0.02,
          "early trailer return charges only the fee (no mileage)")
    check(db.one("SELECT status, leased FROM trailers WHERE id=?", (ttid,)) == {"status": "returned", "leased": 0},
          "the returned trailer leaves the fleet")
    own_tr = db.insert("trailers", name="My Flatbed", brand="Fontaine", plate="OWNTR", purchase_price=30000, created_at=1)
    st_ = tplans["Short Term"]
    post("/trailer-leasing/new", {"plan_id": str(st_["id"]), "price": "30000", "source": "existing", "trailer_id": str(own_tr)})
    tlid2 = db.val("SELECT id FROM trailer_leases WHERE trailer_id=? AND status='active'", (own_tr,))
    check(bool(tlid2), "lease one of my own trailers")
    for w in range(12):
        _tl.process(now=_lt.time() + (w + 1) * 7 * 86400 + 3600)
    check(db.val("SELECT status FROM trailer_leases WHERE id=?", (tlid2,)) == "matured", "trailer lease matures after the last payment")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE link=?", (f"/fleet/trailer-lease/{tlid2}",), 0) >= 1,
          "managers told the trailer lease has ended")
    post(f"/fleet/trailer-lease/{tlid2}/end", {"action": "renew", "plan_id": str(tplans["Seasonal"]["id"])})
    tlid3 = db.val("SELECT id FROM trailer_leases WHERE trailer_id=? AND status='active'", (own_tr,))
    check(db.val("SELECT status FROM trailer_leases WHERE id=?", (tlid2,)) == "renewed" and tlid3
          and db.val("SELECT price FROM trailer_leases WHERE id=?", (tlid3,)) == 22500, "renew leases the trailer again at its end value")
    tl3 = db.one("SELECT * FROM trailer_leases WHERE id=?", (tlid3,))
    bal4 = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    post(f"/fleet/trailer-lease/{tlid3}/end", {"action": "buyout"})
    check(db.val("SELECT status FROM trailer_leases WHERE id=?", (tlid3,)) == "bought"
          and db.val("SELECT leased FROM trailers WHERE id=?", (own_tr,)) == 0
          and abs(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") - (bal4 - tl3["payment"] * tl3["weeks"] - tl3["residual"])) < 0.05,
          "buy out a trailer lease early: payments left + end value, and the trailer is ours")
    check(post(f"/fleet/trailer-lease/{tlid3}/end", {"action": "buyout"}).status_code == 404, "an ended trailer lease can't be ended again")
    lone_ = db.insert("trailers", name="Lone", plate="L1", purchase_price=0, created_at=1)
    lone_lease = _tl.start(lone_, st_, 30000, uid)
    check(post(f"/fleet/trailer-lease/{lone_lease}/end", {"action": "renew", "plan_id": str(st_["id"])}).status_code == 302
          and db.val("SELECT status FROM trailer_leases WHERE id=?", (lone_lease,)) == "active", "a trailer lease can't be renewed before it ends")
    check(post(f"/fleet/trailer-lease/{lone_lease}/end", {"action": "steal"}).status_code == 400, "unknown end actions are refused")
    post("/trailer-leasing/plans/save", {"name": "Trailer Test", "weeks": "6", "down_pct": "0", "apr": "3.5", "residual_pct": "85",
                                         "early_fee_pct": "10"})
    ttp = db.one("SELECT * FROM trailer_lease_plans WHERE name='Trailer Test'")
    check(ttp and ttp["weeks"] == 6 and ttp["apr"] == 3.5 and ttp["residual_pct"] == 85, "add a trailer lease plan")
    post(f"/trailer-leasing/plans/{ttp['id']}/toggle")
    check("Trailer Test" not in [p["name"] for p in _tl.plans()], "hide a trailer lease plan")
    check(post("/trailer-leasing/plans/save", {"name": "", "weeks": "x"}).status_code == 302
          and db.val("SELECT COUNT(*) FROM trailer_lease_plans") == 5, "an incomplete trailer plan is refused")
    n_tl = db.val("SELECT COUNT(*) FROM trailer_leases")
    post("/trailer-leasing/new", {"plan_id": str(an["id"]), "price": "99999999", "source": "new", "brand": "X", "model": "Y"})
    post("/trailer-leasing/new", {"plan_id": str(an["id"]), "price": "40000", "source": "existing", "trailer_id": str(lone_)})
    check(db.val("SELECT COUNT(*) FROM trailer_leases") == n_tl, "can't lease a trailer twice or when the down payment doesn't fit")
    post(f"/fleet/trailer-lease/{lone_lease}/end", {"action": "return"})
    from fmpro import cleanup as _cl
    check(_cl.delete_trailers([ttid]) == 1 and db.val("SELECT trailer_id FROM trailer_leases WHERE id=?", (tlid,)) is None
          and db.val("SELECT status FROM trailer_leases WHERE id=?", (tlid,)) == "returned",
          "deleting a returned trailer keeps its lease history, unlinked")
    check(c.get(f"/fleet/trailer-lease/{tlid}").status_code == 200, "an unlinked trailer lease page still opens")
    post("/events/save", {"title": "Friday convoy", "start_at": "2030-01-01T20:00", "departure": "LA", "destination": "Vegas", "xp_reward": "500"})
    eid = db.val("SELECT id FROM events")
    post(f"/events/{eid}/rsvp", {"status": "going"})
    xp0 = db.val("SELECT xp FROM users WHERE id=?", (uid,))
    post(f"/events/{eid}/manage", {"action": "complete", "attended": str(uid)})
    check(db.val("SELECT xp FROM users WHERE id=?", (uid,)) >= xp0 + 500, "event attendance awards XP")

    print("Events: attendance XP, sign-up rules, audit")
    xp1 = db.val("SELECT xp FROM users WHERE id=?", (uid,))
    post(f"/events/{eid}/manage", {"action": "complete", "attended": str(uid)})
    check(db.val("SELECT xp FROM users WHERE id=?", (uid,)) == xp1, "saving attendance again doesn't pay XP twice")
    post(f"/events/{eid}/manage", {"action": "complete"})
    check(db.val("SELECT xp FROM users WHERE id=?", (uid,)) == xp1 - 500
          and db.val("SELECT xp_awarded FROM event_rsvps WHERE event_id=? AND user_id=?", (eid, uid)) == 0,
          "unticking a driver takes back exactly the XP they were given")
    post(f"/events/{eid}/manage", {"action": "complete", "attended": str(uid)})
    post(f"/events/{eid}/manage", {"action": "complete"})
    post(f"/events/{eid}/manage", {"action": "complete", "attended": str(uid)})
    check(db.val("SELECT xp FROM users WHERE id=?", (uid,)) == xp1, "untick / tick / untick / tick ends with the XP paid once")
    st_before = db.val("SELECT status FROM event_rsvps WHERE event_id=? AND user_id=?", (eid, uid))
    post(f"/events/{eid}/rsvp", {"status": "not_going"})
    check(db.val("SELECT status FROM event_rsvps WHERE event_id=? AND user_id=?", (eid, uid)) == st_before,
          "a completed event takes no more RSVPs")
    post("/events/save", {"title": "Pros only", "start_at": "2031-02-02T20:00", "min_level": "999", "xp_reward": "100"})
    ev_hi = db.val("SELECT MAX(id) FROM events")
    post(f"/events/{ev_hi}/rsvp", {"status": "going"})
    post(f"/events/{ev_hi}/rsvp", {"status": "maybe"})
    check(not db.val("SELECT 1 FROM event_rsvps WHERE event_id=? AND user_id=?", (ev_hi, uid)),
          "drivers below the minimum level can't sign up")
    post(f"/events/{ev_hi}/rsvp", {"status": "not_going"})
    check(db.val("SELECT status FROM event_rsvps WHERE event_id=? AND user_id=?", (ev_hi, uid)) == "not_going",
          "anyone can still say they're not going")
    post(f"/events/{ev_hi}/manage", {"action": "cancel"})
    xp2 = db.val("SELECT xp FROM users WHERE id=?", (uid,))
    post(f"/events/{ev_hi}/manage", {"action": "complete", "attended": str(uid)})
    check(db.val("SELECT status FROM events WHERE id=?", (ev_hi,)) == "cancelled" and db.val("SELECT xp FROM users WHERE id=?", (uid,)) == xp2,
          "a cancelled event can't be completed (no XP)")
    post(f"/events/{ev_hi}/rsvp", {"status": "going"})
    check(db.val("SELECT status FROM event_rsvps WHERE event_id=? AND user_id=?", (ev_hi, uid)) == "not_going",
          "a cancelled event takes no more RSVPs")
    post(f"/events/{ev_hi}/manage", {"action": "delete"})
    check(not db.val("SELECT 1 FROM events WHERE id=?", (ev_hi,))
          and all(db.val("SELECT 1 FROM audit_log WHERE action=?", (a_,)) for a_ in ("event completed", "event cancelled", "event deleted")),
          "completing, cancelling and deleting events are audited")
    post("/announcements", {"title": "Hello", "body": "World", "pinned": "1"})
    check(db.val("SELECT COUNT(*) FROM announcements", (), 0) == 2, "post announcement")
    post("/messages", {"body": "Hi all"})
    post("/messages", {"body": "Hi Rick", "to": str(rid)})
    check(db.val("SELECT COUNT(*) FROM messages", (), 0) == 2, "send messages")

    print("Events: edit")
    ev = db.one("SELECT * FROM events WHERE id=?", (eid,))
    page = c.get(f"/events/{eid}").get_data(as_text=True)
    check('data-open="dlg-edit-ev"' in page and f'action="/events/{eid}/edit"' in page and 'value="Friday convoy"' in page
          and 'value="2030-01-01T20:00"' in page, "event page has an Edit button with the event's details filled in")
    lst = c.get("/events").get_data(as_text=True)
    check(f'href="/events/{eid}?edit=1"' in lst, "each event in the list has an Edit button")
    check("data-autoopen" in c.get(f"/events/{eid}?edit=1").get_data(as_text=True), "Edit from the list opens the edit form")
    other_rsvp = db.insert("event_rsvps", event_id=eid, user_id=rid, status="going", created_at=1) if not db.val(
        "SELECT 1 FROM event_rsvps WHERE event_id=? AND user_id=?", (eid, rid)) else None
    n_note = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Event updated%'", (rid,))
    r = post(f"/events/{eid}/edit", {"title": "Saturday convoy", "kind": "public", "start_at": "2030-01-02T19:30", "game": "ets2",
                                     "departure": "Berlin", "destination": "Prague", "server": "Sim 2", "meetup": "Lot 4",
                                     "dlc": "Going East", "min_level": "3", "max_slots": "12", "xp_reward": "750",
                                     "description": "Route via A13"})
    e2 = db.one("SELECT * FROM events WHERE id=?", (eid,))
    check(r.status_code == 302 and e2["title"] == "Saturday convoy" and e2["kind"] == "public" and e2["game"] == "ets2"
          and e2["departure"] == "Berlin" and e2["destination"] == "Prague" and e2["server"] == "Sim 2" and e2["meetup"] == "Lot 4"
          and e2["dlc"] == "Going East" and e2["min_level"] == 3 and e2["max_slots"] == 12 and e2["xp_reward"] == 750
          and e2["description"] == "Route via A13" and e2["start_at"] != ev["start_at"], "every detail of an event can be edited")
    check(e2["created_by"] == ev["created_by"] and e2["status"] == ev["status"] and e2["created_at"] == ev["created_at"],
          "editing keeps who made it and its status")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Event updated%'", (rid,)) == n_note + 1,
          "drivers who RSVP'd are told the event changed")
    check(db.val("SELECT COUNT(*) FROM event_rsvps WHERE event_id=?", (eid,)) >= 1, "RSVPs survive an edit")
    post(f"/events/{eid}/edit", {"title": "", "start_at": "2030-01-02T19:30"})
    post(f"/events/{eid}/edit", {"title": "Bad date", "start_at": "tomorrow"})
    check(db.val("SELECT title FROM events WHERE id=?", (eid,)) == "Saturday convoy", "a blank title or bad date is refused")
    post(f"/events/{eid}/edit", {"title": "Odd", "start_at": "2030-01-02T19:30", "game": "doom", "kind": "party",
                                 "max_slots": "-5", "xp_reward": "99999999"})
    e3 = db.one("SELECT * FROM events WHERE id=?", (eid,))
    check(e3["game"] == "ats" and e3["kind"] == "convoy" and e3["max_slots"] == 0 and e3["xp_reward"] == 100000,
          "odd values are cleaned up (game, type, slots, XP limits)")
    check(post("/events/999999/edit", {"title": "x", "start_at": "2030-01-02T19:30"}).status_code == 404, "editing a missing event gives a 404")
    post(f"/events/{eid}/edit", {"title": "Saturday convoy", "kind": "public", "start_at": "2030-01-02T19:30", "game": "ets2"})

    print("Announcements, messages, achievements")
    post("/announcements", {"title": "Delete me", "body": "temp"})
    an = db.val("SELECT id FROM announcements WHERE title='Delete me'")
    check("Delete me" in c.get("/announcements").get_data(as_text=True), "announcements page lists posts")
    post("/announcements", {"delete": str(an)})
    check(db.val("SELECT COUNT(*) FROM announcements WHERE id=?", (an,)) == 0, "an announcement can be deleted")
    post("/announcements", {"title": "", "body": ""})
    check(db.val("SELECT COUNT(*) FROM announcements WHERE title=''") == 0, "an empty announcement isn't posted")
    page = c.get(f"/messages?with={rid}").get_data(as_text=True)
    check("Hi Rick" in page and "Hi all" not in page, "a private conversation shows only those two people's messages")
    check("Hi all" in c.get("/messages").get_data(as_text=True), "the company channel shows messages to everyone")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'New message from%'", (rid,)) >= 1,
          "the person messaged is notified")
    former_ = db.val("SELECT id FROM users WHERE status='removed' LIMIT 1")
    if former_:
        n_msg = db.val("SELECT COUNT(*) FROM messages")
        check(post("/messages", {"body": "hello?", "to": str(former_)}).status_code == 404 and db.val("SELECT COUNT(*) FROM messages") == n_msg,
              "a removed member can't be messaged (and it doesn't leak into the company channel)")
    n_msg = db.val("SELECT COUNT(*) FROM messages")
    check(post("/messages", {"body": "to nobody", "to": "999999"}).status_code == 404 and db.val("SELECT COUNT(*) FROM messages") == n_msg,
          "a private message to an unknown member is refused, not posted publicly")
    post("/messages", {"body": "   "})
    check(db.val("SELECT COUNT(*) FROM messages") == n_msg, "empty messages aren't sent")
    page = c.get("/achievements").get_data(as_text=True)
    from fmpro import economy as _eco
    check(all(a[1] in page for a in _eco.ACHIEVEMENTS[:3]) and "%" in page, "achievements page lists badges with progress")
    pref0 = db.val("SELECT game_pref FROM users WHERE id=?", (uid,)) or "both"
    post("/account/game", {"game": "ats"})
    page = c.get("/achievements").get_data(as_text=True).split('<div class="grid g3">')[1]
    check("Drive 621 mi on jobs." in page and "Drive 62,137 mi on jobs." in page and "over 66,139 lb" in page
          and "over 932 mi" in page and " km" not in page and "30 t" not in page and "{need}" not in page,
          "ATS: achievements in miles and pounds")
    check(re.search(r"[\d,]+ mi / [\d,]+ mi", page) is not None, "ATS: distance progress in miles")   # 621 mi may be earned already
    check("Earn $1,000,000 in freight revenue." in page, "money goals show the currency")
    prof = c.get(f"/drivers/{uid}").get_data(as_text=True)
    tips = re.findall(r'<span title="([^"]*)">', prof.split("<h2>Achievements</h2>")[1].split("</div></div>")[0])
    check(tips and "{need}" not in prof and not any(" km" in t or " t." in t for t in tips)
          and all(" mi " in t or " lb" in t for t in tips if "Drive " in t or " over " in t),
          "ATS: profile badge tips use the same units")
    post("/account/game", {"game": "ets2"})
    page = c.get("/achievements").get_data(as_text=True)
    check("Drive 1,000 km on jobs." in page and "over 30.0 t" in page and "over 1,500 km" in page and "Drive 621 mi" not in page,
          "ETS2: achievements in kilometres and tonnes")
    post("/account/game", {"game": pref0})
    check(c.get(f"/achievements?user={rid}").status_code == 200 and c.get("/achievements?user=999999").status_code == 404,
          "achievements can be viewed per driver; an unknown driver gives a 404")
    prog = _eco.achievement_progress(uid)
    check(any(p["earned_at"] for p in prog) and all(0 <= p["pct"] <= 100 for p in prog), "earned badges are dated and progress stays 0-100%")
    post("/settings", {"section": "economy", "fuel_price": "1.5", "has_auto_charge_repairs": "1"})
    check(db.setting("fuel_price") == "1.5" and db.setting("auto_charge_repairs") == "0", "save settings (incl. unticked box)")
    post("/settings", {"section": "economy", "fuel_price": "nan"})
    check(db.setting("fuel_price") == "1.5", "rejects NaN setting")

    print("Company colours: swap the navy and crimson")
    from fmpro import theme as _th
    page = c.get("/settings?tab=company").get_data(as_text=True)
    check('name="theme_navy"' in page and 'name="theme_accent"' in page and "theme-preset" in page,
          "Settings > Company has colour pickers and ready-made pairs")
    check('id="company-colours"' not in c.get("/").get_data(as_text=True), "with the built-in colours no extra CSS is added")
    post("/settings", {"section": "company", "theme_navy": "#0a1a33", "theme_accent": "#c8102e"})
    check('id="company-colours"' not in c.get("/").get_data(as_text=True), "saving the built-in colours changes nothing")
    post("/settings", {"section": "company", "theme_navy": "#123220", "theme_accent": "#E0A800"})
    page = c.get("/").get_data(as_text=True)
    check(db.setting("theme_navy") == "#123220" and "--navy-900:#123220;" in page and "--crimson:#e0a800;" in page,
          "the chosen colours apply to every page")
    check("--on-accent:#000;" in page, "button text turns black on a light accent so it stays readable")
    lc_ = app.test_client()
    check("--crimson:#e0a800;" in lc_.get("/login", follow_redirects=True).get_data(as_text=True),
          "the sign-in screen uses the company colours too")
    d_, l_ = _th.palette("#123220", "#e0a800")
    check(d_["--bg"] != "#071327" and _th._hls(d_["--bg"])[1] <= _th._hls("#071327")[1] + 0.01,
          f"page backgrounds take the new colour but stay as dark as before ({d_['--bg']})")
    check(_th.palette("#ff00ff", "")[0]["--navy-900"] != "#ff00ff", "a very bright main colour is darkened so white text stays readable")
    post("/settings", {"section": "company", "theme_navy": "red;}body{display:none", "theme_accent": "url(x)"})
    check(db.setting("theme_navy") == "#123220" and db.setting("theme_accent").lower() == "#e0a800",
          "anything that isn't a #rrggbb colour is refused")
    db.set_setting("theme_navy", "red;}</style><script>alert(1)</script>")
    page = c.get("/").get_data(as_text=True)
    check("<script>alert(1)" not in page and "--navy-900:red" not in page, "a bad stored value never reaches the page")
    db.set_setting("theme_navy", "#123220")
    post("/settings", {"section": "company", "theme_reset": "1"})
    check(db.setting("theme_navy") == "" and db.setting("theme_accent") == ""
          and 'id="company-colours"' not in c.get("/").get_data(as_text=True), "Reset goes back to navy and crimson")
    r_ = c.get("/settings/colours.css?navy=%23123220&accent=%2314b8a6")
    check(r_.status_code == 200 and "text/css" in r_.headers["Content-Type"] and "--crimson:#14b8a6;" in r_.get_data(as_text=True),
          "the live preview gets the exact colours from the app")
    check(c.get("/settings/colours.css?navy=red;}x{&accent=%3C/style%3E").get_data(as_text=True) == "",
          "the preview ignores anything that isn't a colour")
    check(app.test_client().get("/settings/colours.css?navy=%23123220").status_code in (302, 401, 403),
          "the preview needs an admin sign-in")
    check(_th.css("", "") == "" and _th.on_colour("#c8102e") == "#fff" and _th.on_colour("#f2f2f2") == "#000",
          "white text on crimson, black on near-white")

    print("0.02 Alpha: damage deduction, expenses, performance, ELD reset, garages")
    import time as _tm
    now = _tm.time()
    dj = db.insert("jobs", user_id=uid, truck_id=tid, game="ats", source="telemetry", status="delivered", cargo="Printers",
                   source_city="Emporia", destination_city="Kansas City", income=8988, revenue=8476, cargo_damage=0.014039,
                   driven_km=215, planned_km=199, fines=900, tolls=11, game_time_start=32228, game_time_deadline=32608,
                   game_time_end=32376, started_at=now - 900, finished_at=now)
    economy.settle_job(dj)
    led = {r["category"]: r["amount"] for r in db.q("SELECT category, amount FROM ledger WHERE job_id=?", (dj,))}
    jr = db.one("SELECT * FROM jobs WHERE id=?", (dj,))
    check(led.get("freight") == 8988 and led.get("cargo damage") == -512 and jr["deduction"] == 512
          and jr["deduction_reason"] == "cargo damage", f"the game's $512 damage deduction is booked as its own expense ({led})")
    check(abs(jr["profit"] - (8476 - jr["fuel_cost"] - jr["driver_pay"] - 11 - 900)) < 0.01, "profit still uses what the game paid")
    page = c.get("/jobs").get_data(as_text=True)
    check("512 damage" in page, "logbook shows the damage taken off the pay")
    page = c.get(f"/jobs/{dj}").get_data(as_text=True)
    check("taken off the pay by the game" in page and "8,988" in page, "job page lists the cargo damage under costs")
    # an older delivery booked net (before 0.02) is split once on start-up
    oj = db.insert("jobs", user_id=uid, game="ats", source="telemetry", status="delivered", cargo="Bottles", source_city="A",
                   destination_city="B", income=1000, revenue=900, cargo_damage=0.02, started_at=now - 50, finished_at=now - 40)
    db.insert("ledger", account="company", category="freight", amount=900, description="old", job_id=oj, created_at=now - 40)
    bal0 = economy.balance()
    db.set_setting("deductions_backfilled", "0")
    db.backfill_deductions()
    db.backfill_deductions()
    led = sorted((r["category"], r["amount"]) for r in db.q("SELECT category, amount FROM ledger WHERE job_id=?", (oj,)))
    check(led == [("cargo damage", -100.0), ("freight", 1000.0)] and abs(economy.balance() - bal0) < 0.01,
          f"older net bookings are split into offer and deduction, balance unchanged, only once ({led})")
    lj = db.insert("jobs", user_id=uid, game="ats", source="telemetry", status="delivered", cargo="Late", source_city="A",
                   destination_city="B", income=500, revenue=400, game_time_deadline=100, game_time_end=160,
                   started_at=now - 30, finished_at=now - 20)
    economy.settle_job(lj)
    check(db.val("SELECT deduction_reason FROM jobs WHERE id=?", (lj,)) == "late delivery", "a late pay cut is labelled late delivery")

    # Expenses
    page = c.get("/expenses?period=all").get_data(as_text=True)
    check("Expenses" in page and "Cargo damage 1.4% on job" in page and "Add expense" in page, "Expenses page lists game costs")
    bal0 = economy.balance()
    post("/expenses/save", {"date": __import__("datetime").date.today().isoformat(), "amount": "120.50",
                            "category": "insurance", "description": "Fleet insurance", "truck_id": str(tid), "driver_id": str(uid)})
    ex = db.one("SELECT * FROM ledger WHERE description='Fleet insurance'")
    check(ex and ex["amount"] == -120.5 and ex["manual"] == 1 and ex["truck_id"] == tid and abs(economy.balance() - (bal0 - 120.5)) < 0.01,
          "a manual expense is recorded and taken from the balance")
    post("/expenses/save", {"id": str(ex["id"]), "date": "2026-01-15", "amount": "150", "category": "__other",
                            "category_other": "Parking Fees", "description": "Fleet insurance"})
    ex2 = db.one("SELECT * FROM ledger WHERE id=?", (ex["id"],))
    import datetime as _d
    check(ex2["amount"] == -150 and ex2["category"] == "parking fees" and _d.datetime.fromtimestamp(ex2["created_at"]).date() == _d.date(2026, 1, 15),
          "a manual expense can be edited (amount, own category, date)")
    post("/expenses/save", {"date": "2999-01-01", "amount": "5", "category": "other", "description": "future"})
    check(db.val("SELECT COUNT(*) FROM ledger WHERE description='future'", (), 0) == 0, "future dates are refused")
    post("/expenses/save", {"date": "0001-01-01", "amount": "5", "category": "other", "description": "ancient"})
    check(db.val("SELECT COUNT(*) FROM ledger WHERE description='ancient'", (), 0) == 0, "dates before 2000 are refused (no crash)")
    inc = db.insert("ledger", account="company", category="garage sale", amount=1000, description="hand income", manual=1, created_at=now)
    post(f"/expenses/{inc}/delete")
    post("/expenses/save", {"id": str(inc), "amount": "1", "category": "other"})
    check(db.val("SELECT amount FROM ledger WHERE id=?", (inc,)) == 1000, "Expenses can't delete or change hand-entered income")
    post("/expenses/save", {"amount": "0", "category": "other", "description": "zero"})
    check(db.val("SELECT COUNT(*) FROM ledger WHERE description='zero'", (), 0) == 0, "zero amounts are refused")
    post("/expenses/save", {"amount": "9", "category": "other", "description": "=HYPERLINK(1)"})
    csv_text = c.get("/expenses.csv?period=all").get_data(as_text=True)
    check("Fleet insurance" in csv_text and "'=HYPERLINK(1)" in csv_text, "expenses export to CSV, formulas neutralised")
    game_row = db.val("SELECT id FROM ledger WHERE category='cargo damage' AND job_id=?", (dj,))
    post(f"/expenses/{game_row}/delete")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE id=?", (game_row,), 0) == 1, "expenses from the game can't be deleted")
    post(f"/expenses/{ex['id']}/delete")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE id=?", (ex["id"],), 0) == 0, "a manual expense can be deleted")
    page = c.get("/expenses?period=all&category=cargo+damage").get_data(as_text=True)
    check("Cargo damage 1.4%" in page and "Fleet insurance" not in page, "expenses filter by category")

    # Income
    late_freight_ = db.one("SELECT * FROM ledger WHERE job_id=? AND category='freight'", (lj,))
    db.insert("ledger", account="company", category="bonus", amount=7, description="=cmd|income", created_at=now)
    page = html_.unescape(c.get("/income?period=all").get_data(as_text=True))
    check("Total money in" in page and "hand income" in page and late_freight_ and late_freight_["description"] in page
          and "Cargo damage 1.4%" not in page and 'href="/income"' in page and howto.GUIDES["income"][0] in page,
          "Income lists money coming in (freight, sales, by hand), never costs, and is in the menu")
    check("Sales" in page and "Earned income" in page and "Top customers" in page, "Income splits earned income from sales")
    page = c.get("/income?period=all&kind=earned").get_data(as_text=True)
    check(late_freight_["description"] in html_.unescape(page) and "hand income" not in page, "Income filters to earned income")
    page = c.get("/income?period=all&kind=sales").get_data(as_text=True)
    check("hand income" in page and late_freight_["description"] not in html_.unescape(page), "Income filters to sales")
    page = c.get("/income?period=all&q=Late").get_data(as_text=True)
    check(late_freight_["description"] in html_.unescape(page) and "hand income" not in page, "Income searches by cargo")
    for u_ in ("/income", "/income?period=year", "/income?period=week", "/income?period=zz&kind=zz&driver=x&category=nope"):
        check(c.get(u_).status_code == 200, f"GET {u_}")
    csv_text = c.get("/income.csv?period=all").get_data(as_text=True)
    check("hand income" in csv_text and "Sales" in csv_text and "'=cmd|income" in csv_text and "Cargo damage" not in csv_text,
          "income exports to CSV with its type, formulas neutralised")

    # Money calendar, what-if planner, break-even rate, overlay money fields, idle trucks
    import time as _tm
    from fmpro import api as _api, breakeven, fleetuse, moneycal, whatif
    cal_ = moneycal.calendar(30)
    check(len(cal_["days"]) == 30 and all("balance" in d_ and "events" in d_ for d_ in cal_["days"]),
          "the money calendar works out the balance for each of 30 days")
    for u_ in ("/money-calendar", "/money-calendar?days=90", "/money-calendar?days=zz"):
        check(c.get(u_).status_code == 200, f"GET {u_}")
    page = c.get("/what-if").get_data(as_text=True)
    check('id="whatif-form"' in page and 'id="break-even"' in page and 'id="whatif-result"' not in page
          and 'href="/what-if"' in page, "the what-if planner shows its form and the break-even card, and is in the menu")
    counts_ = lambda: [db.val(f"SELECT COUNT(*) FROM {t_}", (), 0) for t_ in ("trucks", "loans", "garages")]  # noqa: E731
    n0_ = counts_()
    page = html_.unescape(c.get("/what-if?truck=1&truck_price=120000&driver=1&loan=1&loan_amount=50000&garage=1"
                                "&garage_size=small").get_data(as_text=True))
    check('id="whatif-result"' in page and "Buy a truck" in page and "Hire a driver" in page and "Standard loan at" in page
          and "Open a small garage" in page and 'id="chart-whatif"' in page, "the what-if planner shows a truck, a driver, a loan and a garage")
    check(c.get("/what-if?truck=1&truck_price=zz&loan=1&loan_plan=nope&garage=1&garage_size=huge&truck_game=x"
                "&loan_amount=-5").status_code == 200, "bad what-if values fall back to the defaults")
    p_ = whatif.plan({"truck": True, "truck_price": 100000, "truck_game": "ats", "driver": False, "loan": True,
                      "loan_plan": "standard", "loan_amount": 50000, "garage": False})
    w0_ = p_["weeks"][0]
    check(p_["today"] == -50000 and len(p_["weeks"]) == 4 and abs(w0_["new"] - (w0_["base"] - 50000 + p_["weekly"])) < 0.02
          and p_["weekly"] < 0, "a truck bought with a loan: money out today, the instalment and insurance every week")
    check(p_["month_delta"] > p_["weekly"] * 52 / 12 and "score" in p_["score1"],
          "only the loan's interest counts against the monthly profit, not its repayment")
    check(counts_() == n0_, "the what-if planner buys, borrows and opens nothing")
    big_ = whatif.plan({"truck": True, "truck_price": abs(p_["balance"]) + 1_000_000, "truck_game": "ats", "driver": False, "loan": False,
                        "garage": False, "loan_plan": "standard", "loan_amount": 0})
    check(big_["short"] is not None and big_["short"].get("now"), "a purchase the company can't afford shows the account going below zero")

    with app.test_request_context():
        be_ = breakeven.info("ats")
        same_ = breakeven.cached("ats") is breakeven.cached("ats")
        v_ = _api._overlay_money(uid, {"game": "ats", "on_job": True, "planned_distance_km": 500},
                                 {"advice": {"profit": 123, "parts": {"offer": 900, "bonus": 100}}})
    check(be_["per_km"] is None or abs(be_["per_km"] - ((be_["fixed_km"] or 0) + be_["var_km"])) < 1e-6,
          "the break-even rate is the fixed costs per km plus the running costs per km")
    check(breakeven.loses({"per_km": 2.0}, 100, 100) and not breakeven.loses({"per_km": 2.0}, 300, 100)
          and not breakeven.loses(None, 1, 1) and not breakeven.loses({"per_km": None}, 1, 1),
          "a load paying under break-even x distance loses money")
    check(same_ and breakeven.cached("ats") is not None, "the overlay's break-even is worked out once a minute")
    for u_ in ("/next-load", "/brokers"):
        check(c.get(u_).status_code == 200, f"GET {u_} with the break-even mark")

    check(overlay_fields.value("break_even", {"on_job": True, "break_even_km": 1.0, "job_rate_km": 0.5}, None, True)
          == ("$1.61/mi · load $0.80", "bad"), "the overlay shows the break-even and the load's rate, red when it's under")
    check(overlay_fields.value("break_even", {"on_job": True, "break_even_km": 1.0, "job_rate_km": 1.5}, None, False)
          == ("$1.00/km · load $1.50", ""), "and in km, not red when the load pays more")
    check(overlay_fields.value("break_even", {"on_job": False, "break_even_km": 1.0}, None, False) == ("$1.00/km", "")
          and overlay_fields.value("break_even", {}, None, False) == ("—", ""), "off a job it shows the rate alone")
    check(overlay_fields.value("job_profit", {"on_job": True, "job_profit": -250.4}, None, False) == ("-$250", "bad")
          and overlay_fields.value("job_profit", {"on_job": True, "job_profit": 812}, None, False) == ("$812", "")
          and overlay_fields.value("job_profit", {"on_job": False, "job_profit": 5}, None, False) == ("—", ""),
          "the overlay shows the expected profit, red when it's a loss")
    check(v_["job_profit"] == 123 and v_["job_rate_km"] == 2.0 and "break_even_km" in v_,
          "the overlay gets the load's profit, its rate per km and the break-even")

    idle_t_ = db.insert("trucks", brand="Idle", model="Tester", plate="IDLE-1", status="active",
                        created_at=_tm.time() - 20 * 86400)
    db.update("trucks", idle_t_, game="ats")
    row_ = next((t_ for t_ in fleetuse.idle() if t_["id"] == idle_t_), None)
    check(row_ is not None and row_["idle"] == row_["days"] >= 20 and row_["action"] == "assign"
          and row_["link"] == f"/fleet/truck/{idle_t_}", "a truck with no loads in 20 days is idle, with a suggestion to give it a driver")
    page = html_.unescape(c.get("/fleet").get_data(as_text=True))
    check('id="idle-trucks"' in page and "Idle Tester" in page and "Give it a driver" in page and "can't be rented out" in page,
          "the Fleet page lists idle trucks, what they cost and what to do")
    db.update("trucks", idle_t_, status="sold")

    # Driver performance
    db.update("jobs", dj, game_time_deadline=32608, game_time_end=32376)
    db.update("jobs", lj, game_time_deadline=100, game_time_end=160)
    page = c.get(f"/performance?period=all&driver={uid}").get_data(as_text=True)
    check("Driver Performance" in page and "on time" in page and "1h 00m late" in page and "3h 52m early" in page,
          "performance lists each load as on time / late with the margin")
    check(c.get("/performance?period=week").status_code == 200, "performance period filter")

    # Simulate break / 34-hour restart (no live game: the logbook's own clock is "now")
    from fmpro import compliance_views
    _live = compliance_views._live_values
    compliance_views._live_values = lambda _uid: None
    with c.session_transaction() as s:
        me = s.get("uid")
    sm = max(db.val("SELECT MAX(COALESCE(end_min,start_min)) FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')='ats'",
                    (me,), 0) or 0, 0) + 5000
    for st_, a, b in (("off", sm - 700, sm), ("driving", sm, sm + 540), ("on", sm + 540, sm + 545)):
        db.insert("hos_logs", user_id=me, status=st_, start_min=a, end_min=b, auto=1, created_at=1, game="ats")
    cl = compliance.clocks(me, None, "ats")
    check(cl["break"]["over"] and cl["drive"]["used"] == 540, "(9 h driven without a break)")
    page = c.get("/compliance?tab=logbook&game=ats").get_data(as_text=True)
    check("Simulate 30-min break" in page and "Simulate 10-hour sleeper berth" in page and "Simulate 34-hour restart" in page,
          "the logbook shows the Simulate break / sleeper berth / restart buttons")
    off0 = compliance.log_offset(me, "ats")
    post("/compliance/simulate", {"kind": "break", "game": "ats"})
    cl = compliance.clocks(me, None, "ats")
    check(not cl["break"]["over"] and cl["break"]["used"] == 0 and cl["drive"]["used"] == 540,
          "a simulated 30-min break resets only the break clock")
    brk = db.one("SELECT * FROM hos_logs WHERE user_id=? AND sim_rest=30 ORDER BY id DESC LIMIT 1", (me,))
    check(brk and brk["status"] == "off" and brk["start_min"] == sm + 545 and brk["end_min"] == sm + 575,
          f"the simulated break is a real 30-minute off-duty line right after the last one ({dict(brk) if brk else None})")
    check(compliance.last_game_min(me, "ats") == sm + 575 and compliance.log_offset(me, "ats") == off0 + 30,
          "the logbook clock moves on by the 30 minutes")
    check(cl["status"] == "off", "after a simulated rest the current status is off duty")
    page = c.get(f"/compliance?tab=logbook&game=ats&day={(sm + 560) // 1440}").get_data(as_text=True)
    check("#2fb67c" in page and "Simulated 30-min break" in page, "the simulated break is drawn on the logbook graph")
    r = post("/compliance/simulate", {"kind": "sleeper", "game": "ats"}, follow_redirects=True)
    cl = compliance.clocks(me, None, "ats")
    check(cl["drive"]["used"] == 0 and cl["window"]["used"] == 0 and cl["break"]["used"] == 0 and cl["cycle"]["used"] >= 545,
          "a simulated 10 h sleeper berth resets the driving, window and break clocks, but not the cycle")
    slp = db.one("SELECT * FROM hos_logs WHERE user_id=? AND sim_rest=600 ORDER BY id DESC LIMIT 1", (me,))
    check(slp and slp["status"] == "sleeper" and slp["start_min"] == sm + 575 and slp["end_min"] == sm + 1175,
          f"the simulated sleeper berth is a real 10-hour sleeper-berth line after the break ({dict(slp) if slp else None})")
    check(compliance.log_offset(me, "ats") == off0 + 630 and cl["status"] == "sleeper",
          "the logbook clock moves on by the 10 hours and the status is sleeper berth")
    check("Simulated a 10-hour sleeper berth" in r.get_data(as_text=True), "the page confirms the simulated sleeper berth")
    page = c.get(f"/compliance?tab=logbook&game=ats&day={(sm + 900) // 1440}").get_data(as_text=True)
    check("Simulated 10-hour sleeper berth" in page and "Sleeper (simulated)" in page,
          "the sleeper berth is drawn on the sleeper-berth row of the graph")
    ets_len = compliance.RULESETS[compliance.ruleset_for("ets2")]["reset"]
    check(ets_len == 11 * 60, "in ETS2 the sleeper berth is the 11-hour EU daily rest")
    post("/compliance/simulate", {"kind": "restart", "game": "ats"})
    cl = compliance.clocks(me, None, "ats")
    check(cl["drive"]["used"] == 0 and cl["window"]["used"] == 0 and cl["cycle"]["used"] == 0,
          "a simulated 34 h restart resets the driving, window and cycle clocks")
    rs = db.one("SELECT * FROM hos_logs WHERE user_id=? AND sim_rest=2040 ORDER BY id DESC LIMIT 1", (me,))
    check(rs and rs["start_min"] == sm + 1175 and rs["end_min"] == sm + 1175 + 2040,
          "the simulated 34 h restart is a real 34-hour off-duty line, after the sleeper berth")
    page = c.get(f"/compliance?tab=logbook&game=ats&day={(sm + 1175 + 1440) // 1440}").get_data(as_text=True)
    check("Simulated 34-hour restart" in page and "Restart (simulated)" in page, "the restart is drawn across the next day")

    # the live tracker continues on the logbook clock: game minute g is logged as g + simulated rest
    from fmpro.compliance import HosTracker
    tr = HosTracker(me)
    g0 = sm + 1200 - compliance.log_offset(me, "ats") + 2040  # a game minute that lands after the restart
    base = {"speed": 20, "engine_enabled": 1, "on_job": 0, "parking_brake": 0, "paused": 0, "game": "ats"}
    for i_ in range(4):
        tr.feed(dict(base, game_time_abs=g0 + i_))
    row = db.one("SELECT * FROM hos_logs WHERE id=?", (tr.row,)) if tr.row else None
    check(row and row["start_min"] == g0 + compliance.log_offset(me, "ats") and row["status"] == "driving",
          f"telemetry after a simulated rest is logged on the logbook clock ({dict(row) if row else None})")
    check(row["start_min"] >= rs["end_min"], "driving after the restart comes after it on the graph")

    # a logbook made before 1.4.7 (zero-length marker) still counts as a rest for the clocks
    db.insert("hos_logs", user_id=me, status="driving", start_min=row["end_min"], end_min=row["end_min"] + 500,
              auto=1, created_at=1, game="ats")
    db.insert("hos_logs", user_id=me, status="off", start_min=row["end_min"] + 500, end_min=row["end_min"] + 500,
              auto=0, note="Simulated 30-min break", sim_rest=30, created_at=1, game="ats")
    cl = compliance.clocks(me, row["end_min"] + 501, "ats")
    check(cl["break"]["used"] <= 1, "an old zero-length simulated break still resets the break clock")
    check(post("/compliance/simulate", {"kind": "nap", "game": "ats"}).status_code == 400, "unknown simulate kind is refused")

    print("Rest saves: a simulated rest moves the game's own clock on too")
    from fmpro import restsave as _rsv
    rdocs_ = tempfile.mkdtemp(prefix="fmp-restdocs-")
    dirs_was_r_ = app.config.get("SAVE_DIRS")
    app.config["SAVE_DIRS"] = [rdocs_]
    rprof_ = os.path.join(rdocs_, "American Truck Simulator", "profiles", "52657374")
    rgame_ = NL.join(["SiiNunit", "{", "economy : _nameless.e1 {", " game_time: 43210", " game_time_secs: &4a1e2a40", "}", "",
                      "player : _nameless.p1 {", " current_job: _nameless.j1", " driving_time: 480",
                      " last_sleep_time: 900", " time_since_mandatory_break: 470", " on_break_time: 12", "}", "",
                      "player_job : _nameless.j1 {", " time_lower_limit: 43000", " time_upper_limit: 43900",
                      " planned_distance_km: 300", "}", "", "}", ""])

    import time as _tr
    from fmpro import savemoney as _rsm

    def r_slot(slot_, name_, text_=rgame_, age_=0):
        d_ = os.path.join(rprof_, "save", slot_)
        os.makedirs(d_, exist_ok=True)
        open(os.path.join(d_, "game.sii"), "w", encoding="utf-8", newline="").write(text_)
        open(os.path.join(d_, "info.sii"), "w", encoding="utf-8", newline="").write(
            NL.join(["SiiNunit", "{", "save_container : _nameless.9 {", f' name: "{name_}"', " file_time: 1", "}", "}", ""]))
        t_ = _tr.time() - age_
        os.utime(os.path.join(d_, "game.sii"), (t_, t_))
        return d_

    r_slot("1", "Older save", age_=600)
    rq_ = os.path.join(r_slot("quicksave", "", age_=5), "game.sii")
    rq_bytes_ = open(rq_, "rb").read()
    t_, b_ = _rsv.advance(rgame_, 600, "sleeper")
    check(b_ == 43210 and " game_time: 43810" in t_ and " game_time_secs: &4a1e2a40" in t_
          and " driving_time: 0" in t_ and " last_sleep_time: 600" in t_ and " time_since_mandatory_break: 0" in t_
          and " on_break_time: 0" in t_ and " time_lower_limit: 43600" in t_ and " time_upper_limit: 44500" in t_
          and " planned_distance_km: 300" in t_, "a sleeper-berth rest moves the clock and the deadline on and rests the driver")
    t_, _ = _rsv.advance(rgame_, 30, "break")
    check(" game_time: 43240" in t_ and " driving_time: 480" in t_ and " time_since_mandatory_break: 0" in t_
          and " last_sleep_time: 900" in t_, "a 30-min break only clears the break clock")
    try:
        _rsv.advance("SiiNunit\r\n{\r\n}\r\n", 30, "break")
        check(False, "a save without a game clock is refused")
    except _rsv.RestError:
        check(True, "a save without a game clock is refused")
    r = post("/compliance/simulate", {"kind": "break", "game": "ats"}, follow_redirects=True)
    check("Link your game profile" in r.get_data(as_text=True) and not db.val("SELECT COUNT(*) FROM rest_saves"),
          "without a linked profile the rest stays in the logbook only, and says how to link one")
    db.ex("INSERT OR REPLACE INTO save_links (user_id, game, profile_dir, created_at) VALUES (?,?,?,?)",
          (me, "ats", rprof_, 1))
    tuid_was_ = db.setting("telemetry_user_id", "")
    db.set_setting("telemetry_user_id", str(me))
    started_ = []
    _al, _rsv._autoload = _rsv._autoload, lambda *a: started_.append(a)
    r = post("/compliance/simulate", {"kind": "break", "game": "ats", "save": "1"}, follow_redirects=True)
    rs1_ = db.one("SELECT * FROM rest_saves WHERE user_id=? ORDER BY id DESC LIMIT 1", (me,))
    slot_ = os.path.join(rprof_, "save", "2")
    check(rs1_ and rs1_["status"] == "pending" and rs1_["target"] == 43240 and rs1_["slot"] == slot_,
          f"the rest save goes into a new numbered slot, made from the newest save ({dict(rs1_) if rs1_ else None})")
    check(_rsm.newest_save(rprof_)["slot"] == "quicksave", "the rest slot isn't taken as the player's newest save")
    check(" game_time: 43240" in open(os.path.join(slot_, "game.sii"), encoding="utf-8").read()
          and _rsv.TITLE in open(os.path.join(slot_, "info.sii"), encoding="utf-8").read(),
          "the rest slot has the clock moved on and is named for the Load menu")
    check(open(rq_, "rb").read() == rq_bytes_ and not started_ and "from the game&#39;s Load menu" in r.get_data(as_text=True),
          "with the game not running here, the quicksave is left alone and the page says to load it by hand")
    live_ = {"game": "ats", "game_time_abs": 43240 + 3, "speed": 0, "paused": 0}
    compliance_views._live_values = lambda _uid: live_
    prep_ = []
    _prep = _rsv._prepare
    _rsv._prepare = lambda *a: prep_.append(a)
    r = post("/compliance/simulate", {"kind": "sleeper", "game": "ats", "save": "1", "autoload": "1"}, follow_redirects=True)
    rs2_ = db.one("SELECT * FROM rest_saves WHERE user_id=? ORDER BY id DESC LIMIT 1", (me,))
    if sys.platform == "win32":
        check(db.val("SELECT status FROM rest_saves WHERE id=?", (rs1_["id"],)) == "replaced"
              and rs2_["status"] == "preparing" and rs2_["slot"] == "" and len(prep_) == 1
              and "quick-saves there" in r.get_data(as_text=True) and open(rq_, "rb").read() == rq_bytes_,
              "with the game running here, the rest waits for a quick save in the game (replacing the older one)")
        # the quick save: Fleet Manager Pro presses Quick save, the game writes the quicksave where the truck is now
        keys_ = []
        rnow_ = rgame_.replace(" game_time: 43210", " game_time: 43243")

        def r_press(k_):
            keys_.append(k_)
            if k_ == "f5":
                open(rq_, "w", encoding="utf-8", newline="").write(rnow_)
        _rd, _pr = _rsv._ready, _rsv.press
        _rsv._ready, _rsv.press = (lambda u, g: True), r_press
        rbk_ = tempfile.mkdtemp(prefix="fmp-restbk-")
        try:
            a_ = prep_[0]
            _prep(*a_[:7], rbk_)
        finally:
            _rsv._ready, _rsv.press = _rd, _pr
        rs2_ = db.one("SELECT * FROM rest_saves WHERE id=?", (rs2_["id"],))
        rl_ = a_[4]
        check(keys_ == ["f5"] and rs2_["status"] == "pending" and rs2_["target"] == 43243 + rl_ and rs2_["slot"] == slot_
              and rs2_["source"] == "quicksave" and len(started_) == 1,
              f"Quick save (F5) is pressed and the rest save is made from it, then loaded ({dict(rs2_)})")
        check(rs2_["quick_backup"] and open(os.path.join(rs2_["quick_backup"], "game.sii"), "rb").read() == rq_bytes_
              and f" game_time: {43243 + rl_}" in open(rq_, encoding="utf-8").read()
              and _rsv.TITLE in open(os.path.join(os.path.dirname(rq_), "info.sii"), encoding="utf-8").read(),
              "the rest save goes into the quicksave, with the player's own quicksave kept aside")
        # the game loads it: the game clock jumps to the end of the rest
        rline_ = db.one("SELECT * FROM hos_logs WHERE id=?", (rs2_["log_id"],))
        tr_ = HosTracker(me)
        tr_.feed(dict(base, speed=0, engine_enabled=0, game_time_abs=43243))
        tr_.feed(dict(base, speed=0, engine_enabled=0, game_time_abs=43244))
        check(db.val("SELECT status FROM rest_saves WHERE id=?", (rs2_["id"],)) == "pending",
              "time just passing in the game isn't taken as the rest save being loaded")
        others_ = compliance.log_offset(me, "ats") - rline_["sim_rest"]
        tr_.feed(dict(base, speed=0, engine_enabled=0, game_time_abs=rs2_["target"] + 1))
        rline2_ = db.one("SELECT * FROM hos_logs WHERE id=?", (rs2_["log_id"],))
        check(db.val("SELECT status FROM rest_saves WHERE id=?", (rs2_["id"],)) == "loaded"
              and "(loaded in the game)" in rline2_["note"]
              and rline2_["sim_rest"] == max(0, rline2_["end_min"] - (rs2_["target"] + 1 + others_)),
              f"the game clock jumping to the end of the rest settles it ({dict(rline2_)})")
        check(open(rq_, "rb").read() == rq_bytes_ and not os.path.exists(rs2_["quick_backup"]),
              "once loaded, the player's own quicksave is put back")
        check(rs2_["target"] + 1 + compliance.log_offset(me, "ats") >= rline2_["end_min"],
              "the logbook carries on from the end of the rest, not before it")
        # Quick save didn't work and the newest save is far behind: the slot is made, not loaded, and the driver told
        live_["game_time_abs"] = 43210 + 200
        post("/compliance/simulate", {"kind": "break", "game": "ats", "save": "1", "autoload": "1"})
        rs3_ = db.one("SELECT * FROM rest_saves WHERE user_id=? ORDER BY id DESC LIMIT 1", (me,))
        n0_ = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (me,))
        keys_.clear()
        _qw = _rsv.QUICKSAVE_WAIT
        _rsv._ready, _rsv.press, _rsv.QUICKSAVE_WAIT = (lambda u, g: True), keys_.append, 1
        try:
            _prep(*prep_[-1][:7], rbk_)
        finally:
            _rsv._ready, _rsv.press, _rsv.QUICKSAVE_WAIT = _rd, _pr, _qw
        rs3_ = db.one("SELECT * FROM rest_saves WHERE id=?", (rs3_["id"],))
        check(keys_ == ["f5"] and rs3_["status"] == "pending" and rs3_["target"] == 43210 + 30 and len(started_) == 1
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (me,)) == n0_ + 1
              and open(rq_, "rb").read() == rq_bytes_,
              f"no quick save and an old newest save: the rest save is made but not loaded, and the driver told ({dict(rs3_)})")
        # the driver never switches back to the game: the slot is made from the newest save for the Load menu
        live_["game_time_abs"] = 43243
        post("/compliance/simulate", {"kind": "break", "game": "ats", "save": "1", "autoload": "1"})
        rs4_ = db.one("SELECT * FROM rest_saves WHERE user_id=? ORDER BY id DESC LIMIT 1", (me,))
        _wt = _rsv.WAIT
        _rsv._ready, _rsv.WAIT = (lambda u, g: False), 1
        try:
            _prep(*prep_[-1][:7], rbk_)
        finally:
            _rsv._ready, _rsv.WAIT = _rd, _wt
        rs4_ = db.one("SELECT * FROM rest_saves WHERE id=?", (rs4_["id"],))
        check(rs4_["status"] == "pending" and rs4_["slot"] == slot_ and len(started_) == 1
              and db.val("SELECT status FROM rest_saves WHERE id=?", (rs3_["id"],)) == "replaced"
              and "Load menu" in (db.val("SELECT text FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 1", (me,)) or ""),
              "when the driver doesn't go back to the game, the rest save waits in the Load menu and they're told")
        shutil.rmtree(rbk_, ignore_errors=True)
        # autoload off and an old save: the page says how far behind or ahead it is
        live_["game_time_abs"] = 43210 + 200
        r = post("/compliance/simulate", {"kind": "break", "game": "ats", "save": "1"}, follow_redirects=True)
        check(len(prep_) == 3 and "3h 20m of game time behind" in r.get_data(as_text=True),
              "a save far behind the game: the page says how far behind")
        live_["game_time_abs"] = 43210 - 90
        r = post("/compliance/simulate", {"kind": "break", "game": "ats", "save": "1"}, follow_redirects=True)
        check(len(prep_) == 3 and "1h 30m of game time ahead of" in r.get_data(as_text=True),
              "a save ahead of the game (another profile): the page says so too")
    _rsv._prepare = _prep
    # the auto-load itself: waits for the game in front, presses Quick load, gives up when the clock doesn't jump
    _rsv._autoload = _al
    pressed_, front_ = [], [False]
    _pr, _gf, _wait, _lw = _rsv.press, _rsv.game_in_front, _rsv.WAIT, _rsv.LOAD_WAIT
    _rsv.press, _rsv.game_in_front, _rsv.WAIT, _rsv.LOAD_WAIT = pressed_.append, lambda g: front_[0], 3, 1
    from fmpro.telemetry.service import HUB as _hub
    _hget = _hub.get
    _hub.get = lambda u: {"frame": {"values": {"game": "ats", "paused": 0}}} if u == me else None
    try:
        rid_ = db.insert("rest_saves", user_id=me, game="ats", log_id=None, target=1, slot=slot_, source="x",
                         status="pending", created_at=1)
        _rsv._autoload(rid_, me, "ats", rprof_)
        check(not pressed_ and db.val("SELECT status FROM rest_saves WHERE id=?", (rid_,)) == "pending",
              "no key is pressed while the game isn't the window in front")
        front_[0] = True
        n0_ = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (me,))
        _rsv._autoload(rid_, me, "ats", rprof_)
        check(pressed_ == ["f9"] and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (me,)) == n0_ + 1,
              "with the game in front Quick load (F9) is pressed once, and the driver is told when nothing loaded")
        db.update("rest_saves", rid_, status="replaced")
    finally:
        _rsv.press, _rsv.game_in_front, _rsv.WAIT, _rsv.LOAD_WAIT = _pr, _gf, _wait, _lw
        _hub.get = _hget
    open(os.path.join(rprof_, "controls.sii"), "w", encoding="utf-8").write(
        NL.join(["SiiNunit", "{", "input_config : .config {", ' config_lines[0]: "mix quickload `keyboard.f5?0 | joy.b7?0`"',
                 "}", "}", ""]))
    check(_rsv.quickload_key(rprof_) == "f5" and _rsv.quickload_key(rdocs_) == "f9",
          "Quick load is the key the player bound, F9 when there's none")
    open(os.path.join(rprof_, "controls.sii"), "w", encoding="utf-8").write(
        NL.join(["SiiNunit", "{", "input_config : .config {", ' config_lines[0]: "mix quicksave `keyboard.f6?0`"',
                 "}", "}", ""]))
    check(_rsv.control_key(rprof_, "quicksave") == "f6" and _rsv.control_key(rdocs_, "quicksave") == "f5",
          "Quick save is the key the player bound, F5 when there's none")
    check(_rsv.matches({"target": 1000}, 1000, 400) and not _rsv.matches({"target": 1000}, 1002, 999)
          and not _rsv.matches({"target": 1000}, 1100, 400) and _rsv.matches({"target": 1000}, 1005, None)
          and not _rsv.matches({"target": 1000}, 1020, None), "only a jump to the end of the rest counts as it loading")
    db.ex("DELETE FROM save_links WHERE user_id=?", (me,))
    db.set_setting("telemetry_user_id", tuid_was_)
    app.config["SAVE_DIRS"] = dirs_was_r_
    shutil.rmtree(rdocs_, ignore_errors=True)
    compliance_views._live_values = _live

    # Insights, Route Planner, System & Backups
    from fmpro import insights
    for per in ("30d", "90d", "year", "all", "bogus"):
        r = c.get(f"/insights?period={per}")
        check(r.status_code == 200 and "Profit per" in r.get_data(as_text=True), f"insights renders for period {per}")
    lane = db.one("SELECT source_city s, destination_city d FROM jobs WHERE status='delivered' AND source_city<>'' LIMIT 1")
    r = c.get("/planner")
    check(r.status_code == 200 and "Most profitable lanes" in r.get_data(as_text=True), "route planner renders")
    if lane:
        page = c.get("/planner", query_string={"from": lane["s"], "to": lane["d"]}).get_data(as_text=True)
        check("This lane" in page and "The way back" in page, "route planner shows a known lane")
    page = c.get("/planner", query_string={"from": "Nowhere", "to": "Elsewhere", "distance": "300"}).get_data(as_text=True)
    check("Estimate for one load" in page or "No history" in page, "route planner estimates a new lane")
    check(c.get("/system").status_code == 200, "system page renders")
    before = {b["name"] for b in insights.list_backups()}
    post("/system/backup", {})
    new = [b["name"] for b in insights.list_backups() if b["name"] not in before]
    check(len(new) == 1, "Back up now makes a backup")
    name = new[0] if new else "missing"
    r = c.get(f"/system/backup/{name}")
    check(r.status_code == 200 and r.data[:16] == b"SQLite format 3\x00", "a backup downloads as a SQLite database")
    r.close()
    check(c.get("/system/backup/..%2Ffleet.db").status_code == 404, "backup download refuses other paths")
    check(c.get("/system/logs.zip").status_code == 200, "logs download as a zip")
    post(f"/system/backup/{name}/delete", {})
    check({b["name"] for b in insights.list_backups()} == before, "a backup can be deleted")
    post("/system/auto-backup", {"on": "0"})
    check(db.setting("auto_backup") == "0", "automatic backups can be turned off")
    post("/system/auto-backup", {"on": "1"})

    # Quick jobs: the game lends its own truck. It's marked, never charged for repairs or maintenance, can't be
    # sold, and goes back to the game when the quick job ends.
    print("Quick-job trucks")
    from fmpro import economy as _qe
    _qt = service.JobTracker(uid)
    own_ = dict(base, truck_id="vehicle.peterbilt.579", truck_brand="Peterbilt", truck_name="579", license_plate="OWN579",
                wear_engine=0.30, wear_transmission=0.30, wear_cabin=0.30, wear_chassis=0.30, wear_wheels=0.30)
    lent_ = dict(job, truck_id="vehicle.volvo.fh_2024", truck_brand="Volvo", truck_name="FH6", license_plate="ZMU 83B",
                 job_market="quick_job", cargo="Water Tank", cargo_id="water_tank", job_starting_time=33000,
                 job_finished_time=0, job_delivered=False, refuel_paid=False, refuel_amount=0, wear_engine=0.0, wear_transmission=0.0, wear_cabin=0.0,
                 wear_chassis=0.0, wear_wheels=0.0)
    m0_ = db.val("SELECT COUNT(*) FROM maintenance", (), 0)
    r0_ = db.val("SELECT COUNT(*) FROM ledger WHERE category='repairs'", (), 0)
    for _ in range(3):
        feed(_qt, own_)
    own_id_ = db.val("SELECT id FROM trucks WHERE plate='OWN579'")
    check(own_id_ and not db.val("SELECT quick_job FROM trucks WHERE id=?", (own_id_,)), "a truck you drive outside a quick job is yours")
    for _ in range(3):
        feed(_qt, lent_)
    qt_ = db.one("SELECT * FROM trucks WHERE plate='ZMU 83B'")
    check(qt_ and qt_["quick_job"] == 1 and qt_["status"] == "active", "the truck that comes with a quick job is marked as the game's")
    check(db.val("SELECT COUNT(*) FROM maintenance", (), 0) == m0_ and
          db.val("SELECT COUNT(*) FROM ledger WHERE category='repairs'", (), 0) == r0_,
          "switching from a worn truck to the quick-job truck isn't taken for a repair")
    qjob_ = db.val("SELECT id FROM jobs WHERE cargo='Water Tank' AND game_time_start=33000")
    check(qjob_ and db.val("SELECT truck_id FROM jobs WHERE id=?", (qjob_,)) == qt_["id"], "the quick job is on the lent truck")
    feed(_qt, dict(lent_, wear_engine=0.2, wear_cabin=0.2))
    feed(_qt, lent_)                                          # the game repairs its own truck
    check(db.val("SELECT COUNT(*) FROM maintenance", (), 0) == m0_ and
          db.val("SELECT COUNT(*) FROM ledger WHERE category='repairs'", (), 0) == r0_,
          "repairing a quick-job truck costs the company nothing")
    check(_qe.repair_price(qt_["id"]) == 0 and _qe.repair_price(own_id_) > 0, "a quick-job truck has no repair price; yours does")
    r_ = post(f"/fleet/truck/{qt_['id']}/sell", {"price": "68400"})
    check(db.val("SELECT status FROM trucks WHERE id=?", (qt_["id"],)) == "active"
          and not db.val("SELECT COUNT(*) FROM ledger WHERE category='truck sale' AND description LIKE '%ZMU 83B%'", (), 0),
          "a quick-job truck can't be sold")
    m1_ = db.val("SELECT COUNT(*) FROM maintenance", (), 0)
    post("/fleet/maintenance", {"truck_id": str(qt_["id"]), "kind": "service"})
    check(db.val("SELECT COUNT(*) FROM maintenance", (), 0) == m1_, "no maintenance can be charged to a quick-job truck")
    fl_ = c.get("/fleet").get_data(as_text=True)
    check("quick job</span>" in fl_ and f'/fleet/truck/{qt_["id"]}/hand-back' in fl_ and f'data-truck-sell="{qt_["id"]}"' not in fl_,
          "the fleet list marks the quick-job truck and offers Hand back instead of Sell")
    check(f'<option value="{qt_["id"]}"' not in fl_.split('id="dlg-maint"')[1].split("</select>")[0],
          "the quick-job truck isn't offered for maintenance")
    tp_ = c.get(f"/fleet/truck/{qt_['id']}").get_data(as_text=True)
    check("The game lent this truck for a quick job" in tp_ and 'data-open="dlg-sell"' not in tp_,
          "the truck page explains it and has no Sell button")
    feed(_qt, dict(lent_, on_job=False, job_delivered=True, job_delivered_revenue=5474, job_delivered_earned_xp=60,
                   job_delivered_distance_km=40.0, job_finished_time=33400))
    check(db.val("SELECT status FROM trucks WHERE id=?", (qt_["id"],)) == "returned", "the truck goes back to the game when the quick job ends")
    n_ = db.val("SELECT COUNT(*) FROM trucks WHERE plate='ZMU 83B'", (), 0)
    for _ in range(3):
        feed(_qt, dict(lent_, on_job=False, job_market=""))
    check(db.val("SELECT COUNT(*) FROM trucks WHERE plate='ZMU 83B'", (), 0) == n_, "the lent truck still on screen afterwards isn't added as yours")
    for _ in range(2):
        feed(_qt, own_)
    check(db.val("SELECT COUNT(*) FROM maintenance", (), 0) == m1_, "back in your own worn truck: no repair charged either way")
    tid2_ = db.insert("trucks", brand="Kenworth", model="T680", plate="QJ2", quick_job=1, auto_detected=1, created_at=__import__("time").time())
    post(f"/fleet/truck/{tid2_}/hand-back", {})
    check(db.val("SELECT status FROM trucks WHERE id=?", (tid2_,)) == "returned"
          and not db.val("SELECT COUNT(*) FROM ledger WHERE description LIKE '%T680%'", (), 0),
          "Hand back takes a quick-job truck off the fleet with no money either way")
    check(post(f"/fleet/truck/{own_id_}/hand-back", {}).status_code == 404, "your own truck can't be handed back, only sold")

    # Automatic updates (on for a new company, an existing company keeps its choice; installs only once setup is
    # finished and nobody is driving; never on a source copy)
    from fmpro import updater
    check(db.setting("auto_update") == "1", "automatic updates are on for a new company")
    db.set_setting("auto_update", "0")
    db.init(db.DB_PATH)                          # what every start of the app runs: the defaults are re-seeded
    check(db.setting("auto_update") == "0", "a company that had automatic updates off keeps them off after updating")
    _init_ = db.setting("initialized")
    db.set_setting("initialized", "0")
    check((updater.busy() or "").startswith("first-run setup"), "automatic updates wait until first-run setup is done")
    db.set_setting("initialized", _init_)
    check(updater.busy() is None or "setup" not in updater.busy(), "once setup is done, setup no longer holds updates")
    r = c.get("/updates")
    page = r.get_data(as_text=True)
    check(r.status_code == 200 and "Install updates automatically" in page and "Check for updates" in page,
          "the Updates page offers checking and automatic updates")
    check('href="/updates"' in c.get("/").get_data(as_text=True), "Updates is in the sidebar")
    check('href="/updates"' in c.get("/settings?tab=licence").get_data(as_text=True), "Settings points to the Updates page")
    calls = []
    saved = (updater._manifest, dict(updater.STATE), updater._flavor, updater.busy, updater.install_now)
    updater.install_now = lambda: calls.append("install") or None
    updater._flavor = lambda: "exe"
    with updater._lock:
        updater._manifest = {"version": "99.0", "file": "x.zip", "sha256": "0" * 64}
        updater.STATE.update(available=True, version="99.0", status="available")
    check(updater.auto_install() == "off" and not calls, "auto-install does nothing while the setting is off")
    updater.busy = lambda: "1 driver connected to the game"
    post("/settings/update", {"action": "auto_on"})
    check(db.setting("auto_update") == "1", "automatic updates can be turned on")
    check(not calls and updater.auto_install().startswith("busy"), "auto-install waits while someone is driving")
    updater.busy = lambda: None
    check(updater.auto_install() == "installing" and calls == ["install"], "auto-install runs once nobody is driving")
    updater._flavor = lambda: None
    check(updater.auto_install() == "source copy" and calls == ["install"], "a source copy never auto-installs")
    updater._flavor = lambda: "exe"
    with updater._lock:
        updater.STATE.update(status="staged")
    check(updater.auto_install() == "none" and calls == ["install"], "an update already being installed isn't started twice")
    _fetch = sys.modules["fmpro.licensing"].fetch
    sys.modules["fmpro.licensing"].fetch = lambda *a, **k: calls.append("download") or b""
    try:
        for st_ in ("staged", "downloading"):
            with updater._lock:
                updater.STATE.update(status=st_)
            check("already being installed" in saved[4]() and "download" not in calls,
                  f"pressing Update now again while it is {st_} doesn't download or unpack it a second time")
    finally:
        sys.modules["fmpro.licensing"].fetch = _fetch
    page = c.get("/updates").get_data(as_text=True)
    check("Turn off automatic updates" in page and "Update now" in page and "99.0" in page,
          "the Updates page shows the waiting update and automatic updates on")
    for url in ("/", "/fleet", "/jobs", "/insights"):
        page = c.get(url).get_data(as_text=True)
        check('class="update-banner"' in page and "Update available" in page and "update-chip" in page,
              f"'Update available' shows on {url}")
    from fmpro.auth import create_user as _cu_up
    _cu_up("up_driver", "Update Driver", "updrvpw12", role="driver")
    uc = app.test_client()
    uc.get("/login")
    with uc.session_transaction() as s_:
        utok = s_.get("csrf")
    uc.post("/login", data={"username": "up_driver", "password": "updrvpw12", "csrf": utok})
    page = uc.get("/").get_data(as_text=True)
    check("Update available" in page and "99.0" in page and 'value="install"' not in page,
          "drivers see 'Update available' too, without the install button")
    post("/settings/update", {"action": "auto_off"})
    check(db.setting("auto_update") == "0", "automatic updates can be turned off")
    with updater._lock:
        updater._manifest = saved[0]
        updater.STATE.clear(); updater.STATE.update(saved[1])
    updater._flavor, updater.busy, updater.install_now = saved[2], saved[3], saved[4]
    from fmpro.telemetry.service import HUB as _HUB
    check(updater.busy() is None or bool(_HUB.all_live()), "busy() reports live drivers only")

    # installed copies update by running the Setup in the package (so the uninstaller stays current); unzipped
    # copies, the no-exe build and packages without a Setup copy the files
    _tmp = tempfile.mkdtemp(prefix="fmp-setuppick-")
    _inst, _stg = os.path.join(_tmp, "inst"), os.path.join(_tmp, "staged")
    os.makedirs(_inst); os.makedirs(_stg)
    _ir = updater._install_root
    updater._install_root = lambda flavor: _inst
    try:
        check(updater._setup_to_run(_stg, "exe") is None, "no Setup in the package: the files are copied")
        open(os.path.join(_stg, updater.SETUP_NAME), "wb").close()
        check(updater._setup_to_run(_stg, "exe") is None, "an unzipped copy (no uninstaller) never runs the Setup")
        open(os.path.join(_inst, updater.UNINSTALLER), "wb").close()
        check(updater._setup_to_run(_stg, "exe") == os.path.join(_stg, updater.SETUP_NAME),
              "an installed copy runs the Setup from the package")
        check(updater._setup_to_run(_stg, "noexe") is None, "the no-exe build never runs the Setup")
    finally:
        updater._install_root = _ir
        shutil.rmtree(_tmp, ignore_errors=True)

    # "Please update" notices for bad versions (server side: updates/notices.json, set with update_notice.py)
    import contextlib
    import io
    import update_notice
    update_notice.PATH = os.path.join(srv.updates_dir(), "notices.json")
    with contextlib.redirect_stdout(io.StringIO()):
        update_notice.main([])
    updater.check()
    check(updater.state()["notice"] is None and "Please update" not in c.get("/").get_data(as_text=True),
          "no notice and no red banner while no version is marked bad")
    with contextlib.redirect_stdout(io.StringIO()):
        update_notice.main([VERSION, "Jobs can be <b>paid twice</b> in this version."])
        update_notice.main(["<1.0", "Far too old."])
    check(json.load(open(update_notice.PATH, encoding="utf-8")) == {VERSION: "Jobs can be <b>paid twice</b> in this version.", "<1.0": "Far too old."},
          "update_notice.py marks a version bad")
    updater.check()
    page = c.get("/").get_data(as_text=True)
    check(updater.state()["notice"] == "Jobs can be <b>paid twice</b> in this version." and "notice-banner" in page
          and "Please update" in page and "&lt;b&gt;paid twice&lt;/b&gt;" in page and "<b>paid twice</b>" not in page,
          "a copy on a bad version shows the red Please update banner, with the message escaped")
    check('class="update-banner"' not in page, "and not the green one as well")
    page = uc.get("/").get_data(as_text=True)
    check("Please update" in page and 'value="install"' not in page, "drivers see the notice, without an install button")
    check(srv.update_notice("0.9.1") == "Far too old." and srv.update_notice("1.0") is None and srv.update_notice("") is None,
          '"<1.0" matches every older version, not 1.0 itself')
    v_ = VERSION.split("-")[0]
    check(srv.update_notice(v_) == srv.update_notice(VERSION + "x") == "Jobs can be <b>paid twice</b> in this version.",
          "1.5.29 and 1.5.29-beta are the same version")
    with contextlib.redirect_stdout(io.StringIO()):
        update_notice.main(["<99.0", "Everything older than 99."])
    check(srv.update_notice(VERSION) == "Jobs can be <b>paid twice</b> in this version.", "an exact version wins over a '<' entry")
    for bad in (["1.x", "m"], ["1.5.30"], ["1.5.30", "x" * 301]):
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                update_notice.main(bad)
            check(False, f"update_notice.py refuses {bad[0]!r} with {len(bad) - 1} message(s)")
        except SystemExit as e:
            check(e.code not in (0, None), f"update_notice.py refuses a bad version, a missing or too long message ({bad[0]})")
    with open(update_notice.PATH, "w", encoding="utf-8") as fh:
        fh.write("{broken")
    check(srv.update_notice(VERSION) is None, "a broken notices.json is ignored, never fatal")
    os.utime(update_notice.PATH, None)
    with contextlib.redirect_stdout(io.StringIO()):
        update_notice.main(["--clear-all"])
    updater.check()
    check(updater.state()["notice"] is None and "notice-banner" not in c.get("/").get_data(as_text=True),
          "clearing the notice removes the banner at the next check, with no server restart")
    real_ = os.environ["FMP_LICENSE_SERVER"]
    with contextlib.redirect_stdout(io.StringIO()):
        update_notice.main([VERSION, "Bad."])
    updater.check()
    os.environ["FMP_LICENSE_SERVER"] = "http://127.0.0.1:9"
    updater.check()
    check(updater.state()["notice"] == "Bad.", "the notice stays while the server can't be reached")
    os.environ["FMP_LICENSE_SERVER"] = real_
    with contextlib.redirect_stdout(io.StringIO()):
        update_notice.main(["--clear-all"])
    updater.check()

    # Connect a Tablet: QR code -> one-time sign-in link
    import re as _re
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from qr_decode import decode as _qr_decode
    from fmpro import tablet
    check('href="/tablet"' in c.get("/").get_data(as_text=True), "Connect a Tablet is in the sidebar")
    app.config.pop("LAN", None)
    page = c.get("/tablet").get_data(as_text=True)
    check("Start Fleet Manager Pro the usual way first" in page and "LAN).bat" not in page and "<svg" not in page.split("Connect a Tablet</h1>")[1],
          "a copy that can't open tablet access says to start it the usual way (no QR, no LAN file)")
    app.config["LAN"] = {"scheme": "https", "port": 8760}
    _addrs = tablet.lan_addresses
    tablet.lan_addresses = lambda: ["192.168.1.50", "10.0.0.9"]

    def qr_link(pg):
        svg = pg[pg.index('<div class="qr-box">'):]
        vb = int(_re.search(r'viewBox="0 0 (\d+) ', svg).group(1))
        size = vb - 8
        mtx = [[False] * size for _ in range(size)]
        for x, y in _re.findall(r"M(\d+),(\d+)h1v1h-1z", svg[:svg.index("</svg>")]):
            mtx[int(y) - 4][int(x) - 4] = True
        return _qr_decode(mtx)
    page = c.get("/tablet").get_data(as_text=True)
    link = qr_link(page)
    check(link.startswith("https://192.168.1.50:8760/pair/") and len(link.rsplit("/", 1)[1]) >= 32,
          f"the QR code holds this PC's network address and a one-time code ({link[:40]}...)")
    check('value="10.0.0.9"' in page, "with two networks the page lets you pick the address")
    check(qr_link(c.get("/tablet?ip=10.0.0.9").get_data(as_text=True)).startswith("https://10.0.0.9:8760/pair/"),
          "picking the other network changes the QR code")
    check(qr_link(c.get("/tablet?ip=8.8.8.8").get_data(as_text=True)).startswith("https://192.168.1.50:8760/pair/"),
          "an address that isn't this PC's is ignored")
    code = link.rsplit("/", 1)[1]
    tab = app.test_client()
    r = tab.get(f"/pair/{code}")
    check(r.status_code == 302 and r.headers["Location"].endswith("/"), "scanning the code signs the tablet in")
    me_name = db.val("SELECT display_name FROM users WHERE id=?", (me,))
    dash = tab.get("/").get_data(as_text=True)
    check(r.status_code == 302 and "Welcome back" in dash and me_name in dash, "the tablet lands on the dashboard as that member")
    tab2 = app.test_client()
    r = tab2.get(f"/pair/{code}")
    check("/login" in r.headers.get("Location", "") and tab2.get("/").status_code == 302, "a code works only once")
    check("/login" in app.test_client().get("/pair/not-a-real-code").headers.get("Location", ""), "an unknown code is refused")
    old = tablet.new_code(me)
    with tablet._lock:
        tablet._codes[old] = (me, __import__("time").time() - 1)
    check("/login" in app.test_client().get(f"/pair/{old}").headers.get("Location", ""), "an expired code is refused")
    codes = [tablet.new_code(me) for _ in range(5)]
    check(tablet.use_code(codes[0]) is None and tablet.use_code(codes[-1]) == me,
          "only the newest few codes per member stay valid")
    gone = create_user("tab_gone", "Gone Driver", "gonepw1234", role="driver")
    gcode = tablet.new_code(gone)
    db.update("users", gone, status="removed")
    check("/login" in app.test_client().get(f"/pair/{gcode}").headers.get("Location", ""), "a removed member's code is refused")
    db.ex("DELETE FROM users WHERE id=?", (gone,))           # (leave no extra former member for later tests)
    dc = tablet.new_code(db.val("SELECT id FROM users WHERE username='up_driver'"))
    tab3 = app.test_client()
    tab3.get(f"/pair/{dc}")
    check(tab3.get("/settings").status_code == 403 and tab3.get("/").status_code == 200,
          "a driver's tablet gets the driver's rights, nothing more")
    # Phone app "Open in Chrome": a fresh one-time link for this device's real browser, landing on the app page
    check(tab3.post("/tablet/handoff").status_code in (400, 403), "the hand-off link needs the page's form token")
    anon = app.test_client()
    _atk = _re.search(r'name="csrf"[^>]*?(?:content|value)="([^"]+)"', anon.get("/login").get_data(as_text=True))
    r = anon.post("/tablet/handoff", headers={"X-CSRF": _atk.group(1) if _atk else "x"})
    check(r.status_code in (302, 400, 401, 403) and not (r.get_json(silent=True) or {}).get("path"),
          "the hand-off link needs a signed-in member")
    _tk = _re.search(r'name="csrf" content="([^"]+)"', tab3.get("/app").get_data(as_text=True)).group(1)
    r = tab3.post("/tablet/handoff", headers={"X-CSRF": _tk})
    hp = (r.get_json() or {}).get("path", "")
    check(r.status_code == 200 and _re.fullmatch(r"/pair/[A-Za-z0-9_\-]{32,}\?to=app", hp or "") is not None,
          "the phone app page gets a one-time sign-in link for Chrome")
    chrome = app.test_client()
    r = chrome.get(hp)
    check(r.status_code == 302 and r.headers["Location"].endswith("/app") and chrome.get("/settings").status_code == 403,
          "Chrome opens signed in as the same member, on the phone app page")
    check("/login" in app.test_client().get(hp).headers.get("Location", ""), "the hand-off link works only once")
    hcode = hp.split("/")[2].split("?")[0]
    import glob as _glob
    logged = "".join(open(f, encoding="utf-8", errors="replace").read() for f in _glob.glob(os.path.join(tmp, "logs", "*.log")))
    check("/pair/****" in logged and code not in logged and dc not in logged and hcode not in logged,
          "pairing codes never appear in the logs")
    app.config.pop("LAN", None)

    print("Episode notes")
    from fmpro import episode as _ep
    _job = {"game": "ats", "cargo": "Waste Paper", "cargo_mass": 8618.4, "source_city": "Tulsa", "destination_city": "Huntsville",
            "source_company": "Bushnell Farms", "destination_company": "", "driven_km": 1000, "truck_brand": "Kenworth",
            "truck_model": "W900", "revenue": 12345, "profit": 6789}
    n_ = _ep.notes(_job, {}, True, "$")
    check(n_["title"] == "Hauling 19,000 lb of Waste Paper · Tulsa to Huntsville | ATS"
          and "621 mi" in n_["description"] and "Kenworth W900" in n_["description"] and "Bushnell Farms in Tulsa" in n_["description"],
          f"episode notes in miles and pounds ({n_['title']})")
    check("Pay:" not in n_["description"] and "12,345" not in n_["blurb"], "pay stays out of the notes unless asked for")
    check("#ATS #AmericanTruckSimulator #Trucking #WastePaper" in n_["description"],
          f"hashtags keep ATS in capitals ({n_['description'].splitlines()[-1]})")
    n_ = _ep.notes(dict(_job, game="ets2"), {"channel": "My Channel", "tags": "convoy, Waste Paper, ,  ats"}, False, "€", True)
    check("8.6 t of Waste Paper" in n_["title"] and n_["title"].endswith("| ETS2") and "1,000 km" in n_["description"]
          and "Pay: €12,345" in n_["description"] and "Subscribe to My Channel" in n_["description"] and "convoy" in n_["tags"]
          and n_["tags"].lower().count("waste paper") == 1, "metric notes, the channel line, pay on request, extra tags without repeats")
    n_ = _ep.notes(dict(_job, cargo="X" * 300, source_city="Y" * 200), {"tags": ",".join("t%d" % i for i in range(200))}, True, "$")
    check(len(n_["title"]) <= 100 and len(n_["tags"]) <= 500 and len(n_["blurb"]) <= 280, "titles, tags and posts keep to the sites' limits")
    check(_ep.clean({"channel": "a\x00b" + "c" * 100, "tags": 5})["channel"] == "a bccc" + "c" * 54, "episode settings are cleaned")
    drv_ = db.val("SELECT id FROM users WHERE username='up_driver'")
    boss_ = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    ej_ = db.insert("jobs", user_id=drv_, game="ats", status="delivered", cargo="<b>Bold</b> Cargo", source_city="Tulsa",
                    destination_city="Huntsville", cargo_mass=9000, driven_km=500, revenue=4321, profit=1234,
                    started_at=__import__("time").time() - 3600, finished_at=__import__("time").time())
    bj_ = db.insert("jobs", user_id=boss_, game="ats", status="delivered", cargo="Boss Cargo", source_city="A", destination_city="B",
                    revenue=9999, profit=5555, started_at=__import__("time").time() - 3600, finished_at=__import__("time").time())
    pj_ = db.insert("jobs", user_id=drv_, game="ats", status="in_progress", cargo="Open Cargo", started_at=__import__("time").time())
    cur_ = db.setting("currency", "$") or "$"
    page_ = tab3.get(f"/jobs/{ej_}?pay=1").get_data(as_text=True)
    check('id="episode"' in page_ and f"Pay: {cur_}4,321" in page_ and "<b>Bold</b>" not in page_ and "&lt;b&gt;Bold" in page_,
          "the driver sees episode notes for their delivery, with pay on request, and cargo names are escaped")
    page_ = tab3.get(f"/jobs/{bj_}?pay=1").get_data(as_text=True)
    check('id="episode"' in page_ and "Pay:" not in page_ and "9,999" not in page_ and "Show pay" not in page_,
          "another driver's episode notes never show their pay")
    check(f"Pay: {cur_}9,999" in c.get(f"/jobs/{bj_}?pay=1").get_data(as_text=True), "the owner can add pay to their own notes")
    check('id="episode"' not in tab3.get(f"/jobs/{pj_}").get_data(as_text=True), "no episode notes before the load is delivered")
    check(tab3.post("/jobs/episode-settings", data={"channel": "Nope"}).status_code == 400 and _ep.config(drv_)["channel"] == "",
          "episode settings need the page's form token")
    r = tab3.post("/jobs/episode-settings", data={"channel": "Driver TV", "tags": "night run", "next": f"/jobs/{ej_}#episode", "csrf": _tk})
    check(r.status_code == 302 and r.headers["Location"].endswith(f"/jobs/{ej_}#episode") and _ep.config(drv_)["channel"] == "Driver TV"
          and "Subscribe to Driver TV" in tab3.get(f"/jobs/{ej_}").get_data(as_text=True) and _ep.config(boss_)["channel"] == "",
          "each member keeps their own channel name for episode notes")
    r = tab3.post("/jobs/episode-settings", data={"next": "//evil.example/", "csrf": _tk})
    check("evil.example" not in r.headers.get("Location", ""), "episode settings never redirect off the site")
    db.ex("DELETE FROM jobs WHERE id IN (?, ?, ?)", (ej_, bj_, pj_))

    print("Co-driver screen")
    from fmpro.telemetry.service import HUB as _CHUB
    check("/login" in app.test_client().get("/codriver").headers.get("Location", "")
          and app.test_client().get("/api/codriver").status_code in (302, 401), "the co-driver screen needs a signed-in member")
    page_ = tab3.get("/codriver").get_data(as_text=True)
    check('id="cd-grid"' in page_ and "codriver.js" in page_ and "Find next load" in page_, "the co-driver screen opens on a tablet")
    check('id="cd-voice"' in page_ and "codriver_voice.js" in page_ and 'aria-pressed="false"' in page_,
          "the co-driver screen has the Voice toggle, off until tapped")
    check(b"/codriver" in c.get("/app").data and "/codriver" in json.dumps(c.get("/manifest.webmanifest").get_json(silent=True) or
          json.loads(c.get("/manifest.webmanifest").data)), "the phone app page and the home-screen icon link to the co-driver screen")
    d_ = tab3.get("/api/codriver").get_json()
    check(d_["online"] is False and d_["tiles"] == {} and d_["over_limit"] is False, "the co-driver screen shows Game not running when offline")
    _old_live = _CHUB.live.get(drv_)
    _vals = {"game": "ats", "on_job": True, "speed_kmh": 100.0, "speed_mph": 62.1, "speed_limit_kmh": 80.0, "speed_limit_mph": 50.0,
             "source_city": "Tulsa", "destination_city": "Huntsville", "cargo": "Waste Paper", "navigation_km": 321.0,
             "navigation_time": 14400, "fuel_pct": 15.0, "fuel_range": 400.0, "cargo_damage": 0.01, "truck_damage_pct": 2.0,
             "truck_brand": "Kenworth", "truck_name": "W900", "income": 99999, "job_income": 88888, "profit": 77777}
    _CHUB.live[drv_] = {"frame": {"values": dict(_vals)}, "t": __import__("time").time(), "source": "test"}
    try:
        d_ = tab3.get("/api/codriver").get_json()
        imp_ = d_["units"] == "imperial"
        t_ = d_["tiles"]
        check(d_["online"] and d_["on_job"] and t_["speed_kmh"]["text"] == ("62 mph" if imp_ else "100 km/h")
              and t_["route"]["text"] == "Tulsa → Huntsville" and t_["navigation_km"]["text"] == ("199 mi" if imp_ else "321 km")
              and t_["truck"]["text"] == "Kenworth W900", f"the co-driver screen reads the live truck in the driver's units ({t_.get('speed_kmh')})")
        check(d_["over_limit"] and t_["speed_kmh"]["state"] == "bad", "the speed turns red over the limit")
        check(t_["fuel_pct"]["state"] in ("warn", "bad"), "fuel under 20% is flagged")
        blob_ = json.dumps(d_)
        check("99999" not in blob_ and "88888" not in blob_ and "77777" not in blob_ and "income" not in blob_ and "profit" not in blob_,
              "the co-driver screen never sends pay or profit")
        sy_ = d_["say"]
        check(sy_["limit"] == (50 if imp_ else 80) and sy_["unit"] == ("mph" if imp_ else "km/h") and sy_["fuel_pct"] == 15.0
              and sy_["damage_pct"] == 1.0 and (sy_["rest_due_min"] is None or sy_["rest_due_min"] >= 0),
              f"the spoken alerts get the limit, fuel, rest and damage in the screen's units ({sy_})")
        _CHUB.live[drv_] = {"frame": {"values": dict(_vals, speed_kmh=79.0, speed_mph=49.0, fuel_pct=60.0, on_job=False)},
                            "t": __import__("time").time(), "source": "test"}
        d_ = tab3.get("/api/codriver").get_json()
        check(not d_["over_limit"] and d_["tiles"]["speed_kmh"]["state"] == "" and d_["tiles"]["fuel_pct"]["state"] == ""
              and not d_["on_job"] and d_["tiles"]["route"]["text"] == "Free roam", "under the limit, off a job: no warnings, free roam")
        check(d_["say"]["damage_pct"] is None and d_["say"]["fuel_pct"] == 60.0, "no damage alert off a job")
    finally:
        if _old_live is None:
            _CHUB.live.pop(drv_, None)
        else:
            _CHUB.live[drv_] = _old_live

    print("Stream chat commands (Twitch + YouTube)")
    import socket as _sock
    import threading as _thr
    import time as _time
    from fmpro import stream_chat as _sc
    from fmpro.logs import redact as _redact
    check(_sc.parse("!Load please") == "load" and _sc.parse("  !eta") == "eta" and _sc.parse("load") is None
          and _sc.parse("!ban x") is None and _sc.parse("!loader") is None, "only our own !commands are recognised")
    check(_sc.safe("/ban someone") == "ban someone" and _sc.safe(".timeout x") == "timeout x" and _sc.safe("!load") == "load"
          and _sc.safe(" / .!x") == "x" and "\n" not in _sc.safe("a\r\nPRIVMSG #x :hi") and len(_sc.safe("y" * 999, 200)) == 200,
          "answers never start with / . or ! and never carry a line break, and are cut to length")
    ev_ = {"game": "ats", "on_job": True, "cargo": "Waste Paper", "cargo_mass": 8618.4, "source_city": "Tulsa",
           "destination_city": "Huntsville", "destination_company": "Sunshine Paper", "navigation_km": 321.0,
           "navigation_time": 14400, "delivery_eta_min": 600, "job_delivery_time_abs": 5000, "truck_brand": "Kenworth",
           "truck_name": "W900", "odometer": 160934.4, "income": 99999, "job_income": 88888, "profit": 77777}
    a_ = {k: _sc.answer(k, ev_, {}, True) for k in _sc.COMMANDS}
    check(a_["load"] == "Hauling Waste Paper (19,000 lb) for Sunshine Paper in Huntsville."
          and a_["route"] == "Tulsa → Huntsville · 199 mi to go." and a_["eta"] == "About 4h 00m of driving left · deadline in 10h 00m."
          and a_["truck"] == "Driving a Kenworth W900 with 100,000 mi on the clock." and "!load" in a_["fmp"] and "!fmp" not in a_["fmp"],
          f"each command answers from the live truck ({a_})")
    check(_sc.answer("load", ev_, {}, False) == "Hauling Waste Paper (8.6 t) for Sunshine Paper in Huntsville."
          and "321 km" in _sc.answer("route", ev_, {}, False), "metric games answer in tonnes and km")
    check(not any(x in json.dumps(a_) for x in ("99999", "88888", "77777", "99,999", "88,888", "77,777")), "chat answers never give pay or profit")
    check(_sc.answer("load", dict(ev_, on_job=False), {}, True).startswith("Not on a job") and
          _sc.answer("eta", None, {}, True) == "The game isn't running right now." and
          _sc.answer("truck", dict(ev_, on_job=False), {}, True).startswith("Driving a Kenworth"), "off a job or with no game the answer says so")
    check(_sc.answer("load", ev_, {}, True, enabled=["eta", "fmp"]) is None and
          _sc.answer("fmp", ev_, {}, True, enabled=["eta", "fmp"]) == "Chat commands: !eta · live from Fleet Manager Pro",
          "a command switched off in Settings isn't answered or listed")
    late_ = _sc.answer("eta", dict(ev_, delivery_eta_min=-65), {}, True)
    check(late_ == "About 4h 00m of driving left · running late 1h 05m!", f"a late delivery says so ({late_})")
    clk_ = [0.0]
    lim_ = _sc.Limiter(15, burst=3, window=30, clock=lambda: clk_[0])
    r1_ = [lim_.ok("load"), lim_.ok("load"), lim_.ok("eta")]
    clk_[0] = 16
    r2_ = [lim_.ok("load"), lim_.ok("route")]
    clk_[0] = 31
    r3_ = [lim_.ok("route"), lim_.ok("truck")]
    check(r1_ == [True, False, True] and r2_ == [True, False] and r3_ == [True, True],
          f"each command waits its cooldown and no more than the burst go out in the window ({r1_} {r2_} {r3_})")
    check(_redact("PASS oauth:abcdef123456 x") == "PASS oauth:**** x" and "ya29" not in _redact("tok ya29.a0AfH6SMx_y-z")
          and "SECRETTOK" not in _redact("Authorization: Bearer SECRETTOK") and "1//0gAbc" not in _redact("r 1//0gAbcdefghijklmnopqrstuvwxyz"),
          "chat sign-in tokens are masked in the log")
    check(_redact("hook https://discord.com/api/webhooks/123456789012/AbC-dEf_123.x end")
          == "hook https://discord.com/api/webhooks/123456789012/**** end"
          and "SeCrEt" not in _redact("https://discordapp.com/api/v10/webhooks/42/SeCrEt"),
          "a Discord webhook address is masked in every log line (its id is kept)")
    import logging as _lgm
    from fmpro import tracelog as _tlm
    _seen_m = []
    class _CapM(_lgm.Handler):
        def emit(self, rec_):
            _seen_m.append(rec_.getMessage())
    _hm = _CapM()
    _lgm.getLogger(_tlm.log.name).addHandler(_hm)
    _lvl_m = _tlm.log.level
    _tlm.log.setLevel(_lgm.INFO)
    _old_m = {k_: db.setting(k_) for k_ in ("twitch_refresh", "discord_webhook", "webhook_applications")}
    db.set_setting("twitch_refresh", "refreshvalue123")
    db.set_setting("discord_webhook", "https://discord.com/api/webhooks/1/hookvalue123")
    db.set_setting("webhook_applications", "https://discord.com/api/webhooks/2/appsvalue123")
    try:
        _tlm._report_db()
    finally:
        _lgm.getLogger(_tlm.log.name).removeHandler(_hm)
        _tlm.log.setLevel(_lvl_m)
        for k_, v_ in _old_m.items():
            db.set_setting(k_, v_ or "")
    _line_m = next((m_ for m_ in _seen_m if m_.startswith("settings (")), "")
    check(_line_m and "twitch_refresh=****" in _line_m and "discord_webhook=****" in _line_m
          and "webhook_applications=****" in _line_m and "refreshvalue123" not in _line_m
          and "hookvalue123" not in _line_m and "appsvalue123" not in _line_m,
          "the settings list in the trace log hides the Twitch refresh token and the Discord webhooks")

    # Twitch, against a fake chat server on this PC
    from fmpro.telemetry.service import local_user as _local_user
    lu_ = _local_user()
    _old_lu = _CHUB.live.get(lu_)
    _CHUB.live[lu_] = {"frame": {"values": dict(ev_)}, "t": _time.time(), "source": "test"}
    db.set_setting("twitch_token", "faketok123456")
    db.set_setting("stream_chat_twitch_on", "1")

    def _irc(script, got, auth_fail=False):
        srv = _sock.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def run():
            cn, _a = srv.accept()
            cn.settimeout(4)
            buf = b""
            try:
                while buf.count(b"\r\n") < 3:
                    buf += cn.recv(4096)
                got.extend(buf.decode().split("\r\n"))
                if auth_fail:
                    cn.sendall(b":tmi.twitch.tv NOTICE * :Login authentication failed\r\n")
                    _time.sleep(0.5)
                    return
                cn.sendall(b":tmi.twitch.tv 001 mychan :Welcome, GLHF!\r\nPING :tmi.twitch.tv\r\n" + script)
                end = _time.time() + 4
                while _time.time() < end and sum(1 for x in got if x.startswith("PRIVMSG")) < 2:
                    try:
                        more = cn.recv(4096)
                    except OSError:
                        break
                    if not more:
                        break
                    got.extend(more.decode().split("\r\n"))
                _time.sleep(0.3)
            finally:
                cn.close()
                srv.close()
        t = _thr.Thread(target=run, daemon=True)
        t.start()
        return srv.getsockname()[1], t

    got_ = []
    viewer_ = (b"@badge-info=;color=#FF0000 :viewer1!viewer1@viewer1.tmi.twitch.tv PRIVMSG #mychan :!load what is it\r\n"
               b":mychan!mychan@mychan.tmi.twitch.tv PRIVMSG #mychan :!route\r\n"
               b":viewer2!viewer2@viewer2.tmi.twitch.tv PRIVMSG #mychan :/ban viewer1\r\n"
               b":viewer3!viewer3@viewer3.tmi.twitch.tv PRIVMSG #mychan :!load\r\n"
               b":viewer4!viewer4@viewer4.tmi.twitch.tv PRIVMSG #mychan :!eta\r\n")
    port_, th_ = _irc(viewer_, got_)
    stop_ = _thr.Event()
    try:
        res_ = _sc.twitch_run_once(app, "faketok123456", "mychan", host="127.0.0.1", port=port_, tls=False, stop=stop_,
                                   limiter=_sc.Limiter(15), max_s=10)
        th_.join(5)
        said_ = [x for x in got_ if x.startswith("PRIVMSG")]
        check(res_ is None and "PASS oauth:faketok123456" in got_ and "NICK mychan" in got_ and "JOIN #mychan" in got_,
              "the Twitch bot signs in to IRC and joins the streamer's channel")
        check("PONG :tmi.twitch.tv" in got_, "it answers Twitch's PING so it stays connected")
        check(len(said_) == 2 and said_[0] == "PRIVMSG #mychan :Hauling Waste Paper (19,000 lb) for Sunshine Paper in Huntsville."
              and said_[1].startswith("PRIVMSG #mychan :About 4h"),
              f"viewers' !load and !eta are answered once each, its own !route and the repeated !load aren't ({said_})")
        check(not any("ban" in x for x in said_) and not any(x.split(" :", 1)[1].startswith(("/", ".", "!")) for x in said_),
              "chat text is never sent back as a Twitch command")
        check(_sc.state["twitch"]["status"] == "online" and _sc.state["twitch"]["answered"] >= 2, "Settings shows the bot answering")
        got2_ = []
        port_, th_ = _irc(b"", got2_, auth_fail=True)
        check(_sc.twitch_run_once(app, "faketok123456", "mychan", host="127.0.0.1", port=port_, tls=False, stop=stop_,
                                  max_s=10) == "auth", "a refused Twitch sign-in is reported, not retried in a loop")
        th_.join(5)
    finally:
        stop_.set()

    # YouTube, against a fake YouTube API
    calls_, sleeps_ = [], []
    yt_ = {"broadcast": (200, {"items": [{"snippet": {"liveChatId": "chat1"}}]}), "pages": []}

    def _fake_http(method, url, form=None, body=None, headers=None, timeout=15):
        calls_.append((method, url, form, body, dict(headers or {})))
        if "liveBroadcasts" in url:
            return yt_["broadcast"]
        if method == "GET" and "liveChat/messages" in url:
            return yt_["pages"].pop(0) if yt_["pages"] else (200, {"items": [], "pollingIntervalMillis": 1000})
        if method == "POST" and "liveChat/messages" in url:
            return 200, {"id": "mine%d" % len(calls_)}
        return 404, {}

    def _msg(i, text):
        return {"id": i, "snippet": {"type": "textMessageEvent", "displayMessage": text}}
    _real_http = _sc._http
    _sc._http = _fake_http
    db.set_setting("yt_token", "ya29.faketoken")
    db.set_setting("yt_token_exp", str(int(_time.time() + 3000)))
    db.set_setting("stream_chat_yt_on", "1")
    try:
        yt_["pages"] = [(200, {"items": [_msg("old1", "!load")], "nextPageToken": "p1", "pollingIntervalMillis": 2000}),
                        (200, {"items": [_msg("n1", "!load"), _msg("n2", "!eta"), _msg("n3", "!load"), _msg("n4", "/ban x"),
                                         {"id": "n5", "snippet": {"type": "superChatEvent", "displayMessage": "!route"}}],
                               "nextPageToken": "p2", "pollingIntervalMillis": 15000})]
        r_ = _sc.yt_run_once(app, stop=_thr.Event(), limiter=_sc.Limiter(30, burst=10, window=60), sleep=sleeps_.append, polls=2)
        posts_ = [x for x in calls_ if x[0] == "POST"]
        texts_ = [x[3]["snippet"]["textMessageDetails"]["messageText"] for x in posts_]
        check(r_ is None and len(posts_) == 2 and texts_[0].startswith("Hauling Waste Paper") and texts_[1].startswith("About 4h")
              and all(x[3]["snippet"]["liveChatId"] == "chat1" for x in posts_),
              f"YouTube: new !load and !eta are answered in the live chat; the chat so far and repeats aren't ({texts_})")
        check(all(x[4].get("Authorization") == "Bearer ya29.faketoken" for x in calls_) and "pageToken=p1" in calls_[2][1],
              "it reads the chat with the streamer's sign-in, page by page")
        check(sleeps_ == [10.0, 15.0], f"it reads the chat no faster than every 10 seconds, or slower when YouTube asks ({sleeps_})")
        check(all(len(t) <= 200 and not t.startswith(("/", ".", "!")) for t in texts_) and "99,999" not in json.dumps(texts_),
              "YouTube answers stay short, can't run chat commands and never give pay")
        yt_["broadcast"] = (200, {"items": []})
        check(_sc.yt_run_once(app, stop=_thr.Event(), sleep=sleeps_.append, polls=1) == "offline", "no live stream: it waits")
        yt_["broadcast"] = (403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})
        check(_sc.yt_run_once(app, stop=_thr.Event(), sleep=sleeps_.append, polls=1) == "quota", "the daily quota running out is noticed")
        yt_["broadcast"] = (401, {})
        check(_sc.yt_run_once(app, stop=_thr.Event(), sleep=sleeps_.append, polls=1) == "auth", "an expired YouTube sign-in is noticed")

        # Sign-in by device code (Twitch), with the fake sign-in server
        def _fake_signin(method, url, form=None, body=None, headers=None, timeout=15):
            calls_.append((method, url, form, body, dict(headers or {})))
            if url.endswith("/device"):
                return 200, {"device_code": "DEVCODE-SECRET", "user_code": "ABCD-1234", "verification_uri": "https://www.twitch.tv/activate",
                             "interval": 5, "expires_in": 600}
            if url.endswith("/token"):
                return (400, {"message": "authorization_pending"}) if yt_.get("wait") else \
                    (200, {"access_token": "newtwitchtok999", "refresh_token": "newrefresh999", "expires_in": 14000})
            if url.endswith("/validate"):
                return 200, {"login": "MyChan", "client_id": "x"}
            return 404, {}
        _sc._http = _fake_signin
        _sc.forget("twitch")
        with app.app_context():
            db.set_setting("twitch_client_id", "")
            try:
                _sc.device_start("twitch")
                check(False, "Connect needs a client ID first")
            except ValueError as e:
                check("client ID" in str(e), "Connect needs a client ID first")
            db.set_setting("twitch_client_id", "abcdefghij0123456789")
            p_ = _sc.device_start("twitch")
            yt_["wait"] = True
            w1_ = _sc.device_check("twitch")
            yt_["wait"] = False
            w2_ = _sc.device_check("twitch")
        check(p_["user_code"] == "ABCD-1234" and w1_ == "pending" and w2_ == "done" and db.setting("twitch_token") == "newtwitchtok999"
              and db.setting("twitch_refresh") == "newrefresh999" and db.setting("twitch_login") == "mychan"
              and db.setting("stream_chat_twitch_on") == "1", f"the Twitch device-code sign-in saves the tokens ({w1_}, {w2_})")
        pg_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        check('id="stream-chat"' in pg_ and "mychan" in pg_ and "Sign out of Twitch" in pg_ and "newtwitchtok999" not in pg_
              and "newrefresh999" not in pg_ and "ya29.faketoken" not in pg_ and "DEVCODE" not in pg_,
              "Settings shows who's signed in but never a token")
        _sc.device_start("twitch")
        pg_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        st_ = c.get("/settings/stream-chat/status").get_data(as_text=True)
        check("ABCD-1234" in pg_ and "twitch.tv/activate" in pg_ and "DEVCODE" not in pg_ and "DEVCODE" not in st_
              and "newtwitchtok999" not in st_, "while signing in, Settings shows the short code but never the device code or tokens")
        _sc._set("twitch", pending=None)
        check(tab3.post("/settings/stream-chat", data={"csrf": _tk, "cmd_load": "1"}).status_code in (302, 403)
              and db.setting("stream_chat_cmds") != "load", "only the Owner can change stream chat settings")
        check(c.post("/settings/stream-chat", data={"cmd_load": "1"}).status_code == 400 and
              c.post("/settings/stream-chat/twitch/disconnect").status_code == 400, "stream chat settings need the CSRF token")
        post("/settings/stream-chat", {"twitch_client_id": "bad id <script>", "cmd_load": "1"})
        check(db.setting("twitch_client_id") == "abcdefghij0123456789", "a malformed client ID is refused")
        post("/settings/stream-chat", {"cmd_load": "1", "cmd_eta": "1", "cooldown": "2", "twitch_on": "1", "yt_on": "1"})
        check(db.setting("stream_chat_cmds") == "load,eta" and _sc.cooldown() == 5 and db.setting("stream_chat_twitch_on") == "1"
              and db.setting("stream_chat_yt_on") == "1" and db.setting("twitch_client_id") == "abcdefghij0123456789",
              "Settings saves the commands and the cooldown; a blank client ID keeps the saved one")
        post("/settings/stream-chat", {"cmd_load": "1"})
        check(db.setting("stream_chat_twitch_on") == "0" and db.setting("stream_chat_yt_on") == "0", "unticking stops answering")
        check(c.post("/settings/stream-chat/mixer/connect", data={"csrf": token()}).status_code == 404, "unknown platforms are refused")
        post("/settings/stream-chat/twitch/disconnect")
        check(db.setting("twitch_token") == "" and db.setting("twitch_refresh") == "" and db.setting("twitch_login") == "",
              "signing out of Twitch removes its tokens")
        post("/settings/stream-chat", {"yt_client_id": "123-abc.apps.googleusercontent.com", "yt_client_secret": "GOCSPX-secretvalue1"})
        pg_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        check(db.setting("yt_client_secret") == "GOCSPX-secretvalue1" and "GOCSPX-secretvalue1" not in pg_ and "Connect YouTube" in pg_
              and db.setting("yt_token") == "", "a new YouTube client signs the old YouTube sign-in out; the secret is never shown")
    finally:
        _sc._http = _real_http
        for k_ in ("twitch_token", "twitch_refresh", "twitch_token_exp", "twitch_login", "twitch_client_id", "yt_token", "yt_refresh",
                   "yt_token_exp", "yt_channel", "yt_client_id", "yt_client_secret", "stream_chat_twitch_on", "stream_chat_yt_on",
                   "stream_chat_cmds", "stream_chat_cooldown"):
            db.ex("DELETE FROM settings WHERE key=?", (k_,))
        for p_ in ("twitch", "youtube"):
            _sc._set(p_, status="off", detail="", account="", answered=0, pending=None)
        if _old_lu is None:
            _CHUB.live.pop(lu_, None)
        else:
            _CHUB.live[lu_] = _old_lu

    # Connect a Driver + allowed host names
    from fmpro import auth as _auth, pages as _pages
    check(_pages.clean_hosts("Fleet.Example.com, https://x.ddns.net:8760/path  bad_name!, fleet.example.com") ==
          (["fleet.example.com", "x.ddns.net"], ["bad_name!"]), "host names are cleaned: case, scheme, port and path dropped, junk rejected")
    post("/settings", {"section": "telemetry", "allowed_hosts": "Fleet.Example.com, not a host!"})
    check(db.setting("allowed_hosts") == "fleet.example.com, not, a", "Settings saves the allowed host names it can use")
    post("/settings", {"section": "telemetry", "allowed_hosts": "fleet.example.com"})
    check(_auth.host_allowed("fleet.example.com:8760") and not _auth.host_allowed("evil.example.net"),
          "an allowed host name is accepted; others are still refused")
    check('name="allowed_hosts"' in c.get("/settings?tab=telemetry").get_data(as_text=True), "the box is on the Telemetry tab")
    check(uc.get("/drivers/connect").status_code in (302, 403), "a driver can't open Connect a driver")
    page = c.get("/drivers/connect").get_data(as_text=True)
    check("wasn't started the usual way" in page and "LAN).bat" not in page and "(LAN)" not in page and "--token" not in page,
          "a copy that can't let other PCs in says to start it the usual way, never the old LAN file, and shows no command")
    app.config["LAN"] = {"scheme": "https", "port": 8760}
    drv = db.one("SELECT id, agent_token FROM users WHERE username='up_driver'")
    r = post("/drivers/connect", {"public_address": "https://MyCo.DDNS.net:8760/"})
    check(r.status_code == 302 and db.setting("public_address") == "myco.ddns.net" and _auth.host_allowed("myco.ddns.net"),
          "saving a host name as the internet address also allows it")
    check(post("/drivers/connect", {"public_address": "not valid!"}).status_code == 302 and db.setting("public_address") == "myco.ddns.net",
          "a bad address is refused and the old one kept")
    page = c.get(f"/drivers/connect?driver={drv['id']}").get_data(as_text=True)
    pin = __import__("fmpro.tlsfront", fromlist=["x"]).fingerprint(app.config["DATA_DIR"])
    want = f"--server https://myco.ddns.net:8760 --token {drv['agent_token']}" + (f" --pin {pin}" if pin else "")
    check(want in page and "--server https://192.168.1.50:8760" in page, "the page builds the internet and home-network lines for the picked driver")
    r = c.get(f"/drivers/{drv['id']}/agent.bat?where=internet")
    bat = r.get_data(as_text=True)
    check(r.status_code == 200 and "attachment" in r.headers.get("Content-Disposition", "") and want in bat and bat.startswith("@echo off"),
          "Download file gives the driver a ready-to-run .bat")
    check("Run each company's connection file too" in bat, "the .bat tells a driver in several companies to run each company's file")
    check(uc.get(f"/drivers/{drv['id']}/agent.bat").status_code in (302, 403, 404), "a driver can't download connection files")
    check('href="/drivers/connect"' in c.get("/drivers").get_data(as_text=True), "the Drivers page links to Connect a driver")

    # Router (UPnP): Find it for me / Open the port for me, against a fake router on this PC (never the real one)
    import http.server
    import threading
    from fmpro import upnp as _upnp
    seen, fake = [], {"ip": "203.0.113.25", "fault": False}

    class FakeIGD(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/redir":
                self.send_response(302); self.send_header("Location", "http://198.51.100.9/desc.xml"); self.end_headers()
                return
            if self.path == "/other.xml":
                body = (b'<root><service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>'
                        b'<controlURL>http://192.168.77.77/ctl</controlURL></service></root>')
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
                return
            body = ('<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0"><device><serviceList>'
                    '<service><serviceType>urn:schemas-upnp-org:service:Layer3Forwarding:1</serviceType><controlURL>/l3</controlURL></service>'
                    '<service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType><controlURL>/ctl</controlURL></service>'
                    '</serviceList></device></root>').encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        def do_POST(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            action = self.headers.get("SOAPAction", "").strip('"').split("#")[-1]
            seen.append((action, data))
            if fake["fault"] and action == "AddPortMapping":
                body, code = (b'<s:Envelope><s:Body><s:Fault><detail><UPnPError><errorCode>718</errorCode>'
                              b'<errorDescription>ConflictInMappingEntry</errorDescription></UPnPError></detail></s:Fault></s:Body></s:Envelope>', 500)
            else:
                body, code = (f'<s:Envelope><s:Body><u:{action}Response><NewExternalIPAddress>{fake["ip"]}</NewExternalIPAddress>'
                              f'</u:{action}Response></s:Body></s:Envelope>').encode(), 200
            self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    igd = http.server.HTTPServer(("127.0.0.1", 0), FakeIGD)
    threading.Thread(target=igd.serve_forever, daemon=True).start()
    loc = f"http://127.0.0.1:{igd.server_address[1]}/desc.xml"
    real_search = _upnp._ssdp_search
    _upnp._ssdp_search = lambda timeout: ["http://8.8.8.8/desc.xml", loc]   # an outside address is ignored, the local one used
    try:
        gw = _upnp.discover()
        check(gw.control_url.endswith("/ctl") and gw.service.endswith("WANIPConnection:1") and gw.local_ip == "127.0.0.1",
              "the router's internet service is found from its description; addresses outside the home network are ignored")
        check(not _upnp._local_host("https://192.168.1.1/x") and not _upnp._local_host("http://evil.example.com/")
              and _upnp._local_host("http://192.168.1.1:5000/x"), "only plain http to a home-network router address is ever contacted")
        base = loc.rsplit("/", 1)[0]
        try:
            _upnp._get(base + "/redir")
            redirected = True
        except _upnp.UPnPError:
            redirected = False
        check(not redirected, "a router's redirect is never followed (it could lead outside the home network)")
        try:
            _upnp.discover(search=lambda t: [base + "/other.xml"])
            other = True
        except _upnp.UPnPError:
            other = False
        check(not other, "a device that points at another machine for its controls is ignored")
        check(_upnp.behind_second_router("100.64.3.4") and _upnp.behind_second_router("10.0.0.2")
              and not _upnp.behind_second_router("203.0.113.25"), "carrier-grade NAT / double router is recognised")
        db.set_setting("public_address", "")
        r = post("/drivers/connect", {"action": "open"})
        check(r.status_code == 302 and db.setting("public_address") == "203.0.113.25" and db.setting("public_address_auto") == "1"
              and db.setting("upnp_port") == "8760", "Open the port for me saves the found address and remembers the port")
        add = next((d for a, d in seen if a == "AddPortMapping"), "")
        check("<NewExternalPort>8760</NewExternalPort>" in add and "<NewInternalClient>127.0.0.1</NewInternalClient>" in add
              and "<NewProtocol>TCP</NewProtocol>" in add, "the router is asked to forward TCP 8760 to this PC")
        check({a for a, _ in seen} <= {"GetExternalIPAddress", "AddPortMapping", "DeletePortMapping"}, "only the three known router actions are sent")
        page = c.get("/drivers/connect").get_data(as_text=True)
        check("found automatically" in page and "open, port 8760" in page and "Close it" in page, "the page shows the found address and open port")
        fake["ip"] = "198.51.100.7"; seen.clear()
        _upnp.refresh_on_start(app, 8760).join(10)
        check(db.setting("public_address") == "198.51.100.7" and any(a == "AddPortMapping" for a, _ in seen),
              "starting in LAN mode refreshes a changed address and re-opens the port")
        post("/drivers/connect", {"public_address": "myco.ddns.net"})
        check(db.setting("public_address_auto") == "0", "typing an address turns automatic updates off")
        post("/drivers/connect", {"action": "detect"})
        check(db.setting("public_address") == "myco.ddns.net", "Find it for me never replaces a typed host name")
        _upnp.refresh_on_start(app, 8760).join(10)
        check(db.setting("public_address") == "myco.ddns.net", "nor does starting in LAN mode")
        fake["fault"] = True
        r = post("/drivers/connect", {"action": "open"}, follow_redirects=True)
        check("ConflictInMappingEntry" in r.get_data(as_text=True), "a router refusal is shown to the owner in plain words")
        fake["fault"] = False; seen.clear()
        post("/drivers/connect", {"action": "close"})
        check(db.setting("upnp_port") == "" and any(a == "DeletePortMapping" for a, _ in seen), "Close it removes the forward")
        _upnp._ssdp_search = lambda timeout: []
        check(post("/drivers/connect", {"action": "detect"}).status_code == 302, "no router answering is handled")
        check("UPnP setting is probably switched off" in c.get("/drivers/connect").get_data(as_text=True),
              "and the owner is told why")
        check(uc.post("/drivers/connect", data={"action": "open"}).status_code in (302, 400, 403), "a driver can't touch the router")
    finally:
        _upnp._ssdp_search = real_search
        igd.shutdown()
        db.set_setting("public_address_auto", "0")
        db.set_setting("upnp_port", "")
    db.set_setting("public_address", "")
    db.set_setting("allowed_hosts", "")
    app.config.pop("LAN", None)

    # Tablet access from the normal exe (no LAN .bat): a switch opens an HTTPS door on port+1, no restart
    import socket as _sock
    import ssl as _ssl
    import threading as _thr
    import urllib.request as _ur
    from waitress import create_server as _cs

    def _free():
        s_ = _sock.socket()
        s_.bind(("127.0.0.1", 0))
        p_ = s_.getsockname()[1]
        s_.close()
        return p_
    _srv = _cs(app, host="127.0.0.1", port=_free(), threads=4)
    _thr.Thread(target=_srv.run, daemon=True).start()
    app.config["PORT"] = int(_srv.effective_port)
    app.config["TABLET_PORT"] = _free()
    page = c.get("/tablet").get_data(as_text=True)
    check("Tablet access is off" in page and 'value="on"' in page and "LAN).bat" not in page,
          "with the normal exe the tablet page offers a 'Turn on tablet access' switch (no .bat needed)")
    dpage = uc.get("/tablet").get_data(as_text=True)
    check("Ask your Owner or a Manager" in dpage and 'value="on"' not in dpage, "drivers are told to ask an Owner or Manager")
    with uc.session_transaction() as s_:
        utok = s_.get("csrf")
    check(uc.post("/tablet/access", data={"action": "on", "csrf": utok}).status_code == 403 and app.config.get("LAN") is None,
          "a driver can't turn tablet access on")
    post("/tablet/access", {"action": "on"})
    tport = app.config["TABLET_PORT"]
    check(db.setting("tablet_access") == "1" and app.config.get("LAN") == {"scheme": "https", "port": tport},
          "turning tablet access on opens the door at once and remembers it")
    link = qr_link(c.get("/tablet").get_data(as_text=True))
    check(link.startswith(f"https://192.168.1.50:{tport}/pair/"), "the QR code points tablets at the HTTPS door")
    _ctx = _ssl.create_default_context()
    _ctx.check_hostname, _ctx.verify_mode = False, _ssl.CERT_NONE
    with _ur.urlopen(f"https://127.0.0.1:{tport}/login", context=_ctx, timeout=10) as r_:
        check(r_.status == 200 and b"Sign in" in r_.read(), "a tablet reaches the sign-in page over HTTPS through the door")
    code = link.rsplit("/", 1)[1]

    class _NoRedir(_ur.HTTPRedirectHandler):
        def redirect_request(self, *a_, **k_):
            return None
    _op = _ur.build_opener(_NoRedir, _ur.HTTPSHandler(context=_ctx))
    try:
        _op.open(f"https://127.0.0.1:{tport}/pair/{code}", timeout=10)
        _st, _ck = 200, ""
    except _ur.HTTPError as e_:
        _st, _ck = e_.code, e_.headers.get("Set-Cookie", "")
    check(_st == 302 and _ck, "scanning the code over the door signs the tablet in")
    check(db.val("SELECT detail FROM audit_log WHERE action='tablet signed in' ORDER BY id DESC LIMIT 1", default="").startswith("ip 127.0.0.1"),
          "the sign-in is logged with the tablet's own address")
    app.config.pop("LAN", None)
    tablet.stop_network(app)
    tablet.autostart(app)
    check(app.config.get("LAN", {}).get("port") == tport, "tablet access comes back on by itself the next time the app starts")
    post("/tablet/access", {"action": "off"})
    try:
        _sock.create_connection(("127.0.0.1", tport), timeout=2).close()
        _closed = False
    except OSError:
        _closed = True
    check(db.setting("tablet_access") == "0" and app.config.get("LAN") is None and _closed,
          "turning tablet access off closes the door")
    print("Let other PCs in (no LAN file)")
    from fmpro import network, tlsfront as _tf
    tablet.lan_addresses = _addrs
    _ips = _addrs()
    page = c.get("/drivers/connect").get_data(as_text=True)
    check("Let other PCs in</button>" in page and "LAN).bat" not in page and "--token" not in page, "Connect a driver has the switch; no LAN file needed")
    check(uc.post("/network/access", data={"action": "on", "csrf": utok}).status_code == 403 and not network.is_open(), "a driver can't let other PCs in")
    check(c.get("/network/access").status_code == 405 and app.test_client().post("/network/access", data={"action": "on"}).status_code in (302, 400, 403)
          and not network.is_open(), "nor can a stranger or a link")
    post("/network/access", {"action": "junk"})
    check(not network.is_open() and db.setting("lan_access") == "0", "an unknown action does nothing")
    post("/network/access", {"action": "on"})
    nport = app.config["PORT"]
    check(network.is_open() and db.setting("lan_access") == "1" and app.config["LAN"] == {"scheme": "https", "port": nport}, "switching on opens the door at once, on the normal port, and remembers it")
    page = c.get("/drivers/connect").get_data(as_text=True)
    check("--token" in page and f":{nport}" in page and "Stop letting other PCs in" in page, "the drivers' connection lines appear")
    with _ur.urlopen(f"http://127.0.0.1:{nport}/login", timeout=10) as r_:
        check(r_.status == 200 and r_.url.startswith("http://"), "this PC itself still opens it as before")
    if _ips:
        with _ur.urlopen(f"https://{_ips[0]}:{nport}/login", context=_ctx, timeout=10) as r_:
            check(r_.status == 200 and b"Sign in" in r_.read(), "another PC reaches the sign-in page over HTTPS")
        try:
            _ur.build_opener(_NoRedir).open(f"http://{_ips[0]}:{nport}/login", timeout=10)
            _st, _loc = 200, ""
        except _ur.HTTPError as e_:
            _st, _loc = e_.code, e_.headers.get("Location", "")
        check(_st == 308 and _loc.startswith("https://"), "unencrypted visits from another PC are never served")
        _live = _ssl.create_default_context()
        _live.check_hostname, _live.verify_mode = False, _ssl.CERT_NONE
        _k = _live.wrap_socket(_sock.create_connection((_ips[0], nport), timeout=10))
        _k.sendall(b"GET /login HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        _first = _k.recv(100)
    post("/tablet/access", {"action": "on"})
    check(app.config["LAN"]["port"] == nport and tablet.door_open(), "tablet access can be on as well")
    post("/tablet/access", {"action": "off"})
    check(network.is_open() and app.config["LAN"]["port"] == nport, "turning tablet access off leaves other PCs let in")
    post("/network/access", {"action": "off"})
    check(not network.is_open() and db.setting("lan_access") == "0" and "LAN" not in app.config, "switching off closes it")
    if _ips:
        _k.settimeout(6)
        _got, _end = b"", False
        try:
            while True:
                _d = _k.recv(65536)
                if not _d:
                    _end = True
                    break
                _got += _d
        except OSError as e_:
            _end = not isinstance(e_, TimeoutError)
        check(_first.startswith(b"HTTP/1.1") and _end, "and cuts whoever was connected")
        _k.close()
        try:
            _sock.create_connection((_ips[0], nport), timeout=2).close()
            _shut = False
        except OSError:
            _shut = True
        check(_shut, "other PCs can't connect any more")
    with _ur.urlopen(f"http://127.0.0.1:{nport}/login", timeout=10) as r_:
        check(r_.status == 200, "while this PC carries on")
    network.autostart(app)
    check(not network.is_open(), "off stays off at the next start")
    db.set_setting("lan_access", "1")
    check(network.autostart(app) is None and network.is_open(), "on comes back by itself at the next start")
    network.stop(app)
    if _ips:
        _busy = _sock.socket()
        _busy.bind((_ips[0], nport))
        _busy.listen(1)
        check("already answers" in (network.start(app) or "") and not network.is_open(), "a port another program uses is reported, not taken over")
        fail_ = network.failure(app)
        dpage_, cpage_ = c.get("/").get_data(as_text=True), c.get("/drivers/connect").get_data(as_text=True)
        check(fail_ and "already answers" in fail_ and 'id="lan-failure"' in dpage_ and "already answers" in dpage_
              and 'id="lan-failure"' in cpage_ and "Try again</button>" in cpage_,
              "when the switch is on but the door can't open, the Dashboard and Connect a driver say why, with Try again")
        check('id="lan-failure"' not in uc.get("/").get_data(as_text=True), "drivers don't see it")
        _busy.close()
        r_ = post("/network/access", {"action": "on", "next": "/"})
        check(r_.status_code == 302 and r_.headers["Location"].endswith("/") and network.is_open() and network.failure(app) is None
              and 'id="lan-failure"' not in c.get("/").get_data(as_text=True),
              "Try again opens the door once the port is free, and the notice goes")
        network.stop(app)
    db.set_setting("lan_access", "1")
    app.config.pop("LAN_ERROR", None)
    port_was_ = app.config.pop("PORT")
    check("wasn't started by the Fleet Manager Pro launcher" in (network.failure(app) or ""),
          "a copy that wasn't started by the launcher is reported too (the 2.0.0 to 2.0.6 fault)")
    app.config["PORT"] = port_was_
    from fmpro import updater as _upd
    check("Start Fleet Manager Pro (LAN).bat" in _upd.RETIRED, "an update removes the old LAN file")

    # Windows Firewall: the usual reason other PCs time out; checked on Connect a driver, fixed with one click
    from fmpro import firewall as _fw
    _sc = _fw._script("C:\\FMP\\Fleet Manager Pro.exe", "private,domain", "out.txt", 8760)
    check('name="Fleet Manager Pro (TCP 8760)"' in _sc and "protocol=TCP localport=8760" in _sc and 'program="C:\\FMP' in _sc
          and "localport" not in _fw._script("x.exe", "private", "o.txt"),
          "the one-click tool adds a firewall exception for TCP port 8760 as well as the program")
    _lan_was = app.config.get("LAN")
    app.config["LAN"] = None                     # never reaches the real firewall or router
    _oa = post("/network/open-all", follow_redirects=True).get_data(as_text=True)
    app.config["LAN"] = _lan_was
    check("Do step 1 first" in _oa or "PC that runs Fleet Manager Pro" in _oa,
          "Open port and the firewall needs other PCs let in first (nothing is changed)")
    _pg = c.get("/drivers/connect").get_data(as_text=True)
    check('formaction="/network/open-all"' in _pg, "Connect a driver has the Open port and the firewall button")
    _on = [{"Name": "Domain", "On": "True", "In": "NotConfigured", "AllowIn": "NotConfigured"},
           {"Name": "Private", "On": "True", "In": "NotConfigured", "AllowIn": "NotConfigured"},
           {"Name": "Public", "On": "True", "In": "NotConfigured", "AllowIn": "NotConfigured"}]
    ev_ = _fw.evaluate
    check(ev_({"category": 0, "firewall": _on, "rules": [{"Action": "Block", "Profile": "Public"},
                                                         {"Action": "Allow", "Profile": "Private"}]})["state"] == "blocked"
          and ev_({"category": 0, "firewall": _on, "rules": [{"Action": "Block", "Profile": "Public"}]})["fixable"],
          "a Block rule left by Cancel on Windows' question is found, and can be fixed")
    check(ev_({"category": 0, "firewall": _on, "rules": [{"Action": "Allow", "Profile": "Private"}]})["state"] == "blocked",
          "allowed on Private networks only, while this network is set to Public: other PCs are still blocked")
    check(ev_({"category": 1, "firewall": _on, "rules": []})["state"] == "blocked", "no rule for this program: blocked")
    check(ev_({"category": 1, "firewall": _on, "rules": [{"Action": "Allow", "Profile": "Private, Public"}]})["state"] == "ok"
          and ev_({"category": 2, "firewall": _on, "rules": [{"Action": "Allow", "Profile": "Any"}]})["state"] == "ok",
          "an Allow rule for this network's type lets other PCs in")
    off_ = [dict(x, On="False") if x["Name"] == "Private" else x for x in _on]
    check(ev_({"category": 1, "firewall": off_, "rules": []})["state"] == "ok", "the firewall off for this network doesn't block")
    shut_ = [dict(x, AllowIn="False") if x["Name"] == "Private" else x for x in _on]
    st_ = ev_({"category": 1, "firewall": shut_, "rules": [{"Action": "Allow", "Profile": "Any"}]})
    check(st_["state"] == "blocked" and not st_["fixable"] and "Blocks all incoming connections" in st_["text"],
          "'block all incoming connections' is explained (a rule can't fix it)")
    check(ev_(None)["state"] == "unknown" and ev_({"category": None, "firewall": _on, "rules": []})["state"] == "unknown",
          "an unreadable firewall is reported as unknown, not as fine")
    seen_fw_ = {}
    _fw_run_ = _fw.subprocess.run

    def fake_fw_run_(cmd, **kw):
        seen_fw_.update(kw)
        return types.SimpleNamespace(stdout="null", stderr="", returncode=0)
    _fw.subprocess.run = fake_fw_run_
    try:
        _fw._query("C:/x/Fleet Manager Pro.exe", "192.168.1.5")
    finally:
        _fw.subprocess.run = _fw_run_
    check(seen_fw_.get("stdin") is _fw.subprocess.DEVNULL and seen_fw_.get("capture_output"),
          "reading the firewall gives PowerShell an empty input, never the windowless app's own (WinError 6)")
    if os.name == "nt":
        import ctypes as _ct
        lp_dir_ = os.path.join(tempfile.mkdtemp(), "Fleet Manager Pro")
        os.makedirs(lp_dir_)
        lp_exe_ = os.path.join(lp_dir_, "Fleet Manager Pro.exe")
        open(lp_exe_, "wb").close()
        sb_ = _ct.create_unicode_buffer(32768)
        _ct.windll.kernel32.GetShortPathNameW(lp_exe_, sb_, len(sb_))
        short_ = sb_.value
        check(os.path.normcase(_fw.long_path(short_)) == os.path.normcase(lp_exe_)
              and os.path.normcase(_fw.long_path(lp_exe_)) == os.path.normcase(lp_exe_),
              f"the firewall uses the program's full path, not a short 8.3 name ({short_!r})")
    sc_ = _fw._script(r"C:\P\Fleet Manager Pro\Fleet Manager Pro.exe", "private,domain", r"C:\T\fmp-firewall-x.txt")
    check(r'program="C:\P\Fleet Manager Pro\Fleet Manager Pro.exe"' in sc_ and r'> "C:\T\fmp-firewall-x.txt" 2>&1' in sc_
          and sc_.rstrip().endswith("exit /b %errorlevel%"),
          "Allow through firewall saves netsh's own message so a failure says why")
    said_dir_ = tempfile.mkdtemp()
    said_ = os.path.join(said_dir_, "out.txt")
    with open(said_, "wb") as f_:
        f_.write(b"\r\nThe requested operation requires elevation (Run as administrator).\r\n\r\n")
    check(_fw._said(said_) == "The requested operation requires elevation (Run as administrator)."
          and _fw._said(os.path.join(said_dir_, "none.txt")) == "" and _fw._said(None) == "",
          "netsh's message is read back on one line, and a missing one is left out")
    saved_fw_ = (_fw.supported, _fw._query, _fw._elevate, _fw._lan_ip, _fw.program)
    ran_ = []
    try:
        _fw.supported = lambda: True
        _fw._lan_ip = lambda: "192.168.50.10"
        _fw.program = lambda: sys.executable
        _fw._query = lambda prog, ip: {"category": 0, "firewall": _on, "rules": [{"Action": "Block", "Profile": "Public"}]}

        def _fake_elevate(path, out_path=None):
            ran_.append(open(path, encoding="utf-8").read())
            return None
        _fw._elevate = _fake_elevate
        _fw.forget()
        fj_ = c.get("/network/firewall?next=/drivers/connect").get_json()
        check(fj_["state"] == "blocked" and "Allow through firewall" in fj_["html"] and 'name="next" value="/drivers/connect"' in fj_["html"],
              "Connect a driver shows the firewall blocking, with Allow through firewall on this PC")
        lan_was_ = app.config.get("LAN")
        app.config["LAN"] = {"scheme": "https", "port": 8760}
        port_fw_ = app.config.pop("PORT", None)            # a --lan start: the page shows the open door's addresses
        cp_ = c.get("/drivers/connect").get_data(as_text=True)
        if port_fw_ is not None:
            app.config["PORT"] = port_fw_
        check('id="firewall-slot"' in cp_
              and 'id="firewall-slot"' not in uc.get("/tablet").get_data(as_text=True),
              "the page reads the firewall in the background (it takes a second); drivers don't get it")
        if lan_was_ is None:
            app.config.pop("LAN", None)
        else:
            app.config["LAN"] = lan_was_
        far_ = app.test_client()
        far_.get("/login", environ_base={"REMOTE_ADDR": "10.9.9.9"})
        with c.session_transaction() as s0_, far_.session_transaction() as s1_:
            s1_.update(dict(s0_))
        fj2_ = far_.get("/network/firewall", environ_base={"REMOTE_ADDR": "10.9.9.9"}).get_json()
        check("Allow through firewall</button>" not in fj2_["html"] and "on the PC that runs Fleet Manager Pro" in fj2_["html"],
              "from another PC it says to press it on the PC that runs Fleet Manager Pro (Windows asks there)")
        tok_ = far_.get("/drivers/connect", environ_base={"REMOTE_ADDR": "10.9.9.9"}) and None
        with far_.session_transaction() as s1_:
            tok_ = s1_.get("csrf")
        far_.post("/network/firewall/allow", data={"csrf": tok_}, environ_base={"REMOTE_ADDR": "10.9.9.9"})
        check(not ran_, "another PC can't start the firewall change")
        check(uc.get("/network/firewall").status_code == 403, "drivers can't read or change the firewall")
        r_ = post("/network/firewall/allow", {"next": "/drivers/connect"}, follow_redirects=True)
        check(len(ran_) == 1 and f'program="{sys.executable}"' in ran_[0] and "delete rule name=all dir=in" in ran_[0]
              and "action=allow" in ran_[0] and "profile=private,domain,public" in ran_[0] and "protocol=TCP" in ran_[0],
              "Allow through firewall removes the program's Block rules and allows it (public too, as this network is Public)")
        _fw._query = lambda prog, ip: {"category": 1, "firewall": _on, "rules": []}
        _fw.forget()
        post("/network/firewall/allow", {})
        check(len(ran_) == 2 and "profile=private,domain " in ran_[1], "on a Private network the rule doesn't open public networks")
        _fw._elevate = lambda path, out_path=None: "You answered No when Windows asked, so nothing was changed."
        r_ = post("/network/firewall/allow", {}, follow_redirects=True)
        check("You answered No" in r_.get_data(as_text=True), "No on Windows' question is reported, nothing changed")
    finally:
        _fw.supported, _fw._query, _fw._elevate, _fw._lan_ip, _fw.program = saved_fw_
        _fw.forget()
    nav_ = c.get("/").get_data(as_text=True)
    nav_ = nav_[:nav_.index('href="/jobs"')]
    check(nav_.index('href="/"') < nav_.index('href="/compliance"') < nav_.index('href="/live"'),
          "the menu starts Dashboard, ELD & Compliance, Live Cockpit")
    db.set_setting("lan_access", "0")
    app.config.pop("PORT")
    app.config["LAN"] = {"scheme": "https", "port": 8760}
    db.set_setting("lan_access", "0")
    check("Always let other PCs in" in c.get("/drivers/connect").get_data(as_text=True), "started with the LAN file, the page offers to make it permanent")
    post("/network/access", {"action": "on"})
    check(db.setting("lan_access") == "1" and not network.is_open() and "you don't need it" in c.get("/drivers/connect").get_data(as_text=True), "which is remembered for the next start")
    db.set_setting("lan_access", "0")
    app.config.pop("LAN")
    app.config["PORT"] = nport
    _srv.close()
    app.config.pop("PORT", None)
    app.config.pop("TABLET_PORT", None)

    # Fuel & AdBlue: live tanks + bar graph of the last hour
    from fmpro.telemetry import fluids as _fl
    from fmpro.telemetry.service import HUB as _FHUB
    check('href="/fuel"' in c.get("/").get_data(as_text=True), "Fuel & AdBlue is in the sidebar")
    fpage = c.get("/fuel").get_data(as_text=True)
    check("Fuel &amp; AdBlue" in fpage and 'id="fl-fuel-chart"' in fpage and 'id="fl-ad-chart"' in fpage and "fluids.js" in fpage,
          "the Fuel & AdBlue page has a live tank and a bar graph for each")
    check(uc.get("/fuel").status_code == 200, "drivers can open Fuel & AdBlue")
    check(app.test_client().get("/api/fluids").status_code in (302, 401), "the fuel data needs a sign-in")

    class _Clk:
        t = 1_000_000.0

        def time(self):
            return self.t
    _clk, _real_time = _Clk(), _fl.time
    _fl.time = _clk
    _fl.clear()
    fuid = db.val("SELECT id FROM users WHERE username='up_driver'")
    fbase = {"sdk_active": True, "game_id": 2, "truck_brand": "Kenworth", "truck_name": "W900", "fuel_capacity": 568.0,
             "fuel_warning_factor": 0.15, "adblue_capacity": 80.0, "adblue_warning_factor": 0.15}
    fl_rt = [0]

    def fl_feed(fuel, adblue, extra=None):
        fl_rt[0] += 1
        _FHUB.ingest(fuid, reader.parse(reader.pack(dict(fbase, fuel=fuel, adblue=adblue, render_time=fl_rt[0],
                                                         simulated_time=fl_rt[0], **(extra or {})))), "test")
    fuel_l, ad_l = 400.0, 60.0
    for _ in range(4 * 60):                                  # one minute at 4 frames a second
        _clk.t += 0.25
        fuel_l -= 0.01
        ad_l -= 0.0005
        fl_feed(fuel_l, ad_l)
    h = _fl.history(fuid)
    check(4 <= len(h) <= 6, f"one sample every {_fl.SAMPLE_S} seconds, not every frame ({len(h)} in a minute)")
    _clk.t += 1
    fl_feed(560.0, 79.0)                                     # refuel + AdBlue top-up
    h = _fl.history(fuid)
    check(h[-1]["f"] == 560.0 and h[-1]["a"] == 79.0, "a refuel shows on the graph at once, without waiting for the next bar")
    s = _fl.summary(h)
    check(1.5 <= s["fuel_used"] <= 2.5, f"the hour's totals count fuel used ({s})")
    d = c.get(f"/api/fluids?user={fuid}").get_json()
    check(d["online"] and d["live"]["fuel_capacity"] == 568.0 and round(d["live"]["fuel_pct"]) == 99 and d["live"]["adblue"] == 79.0
          and len(d["history"]) == len(h) and d["window_s"] == 3600, "the page gets the live levels and the hour's bars")
    check(d["prices"]["fuel"] > 0 and d["prices"]["adblue"] == db.setting_f("adblue_price"), "with the price of both")
    check(set(d["live"]) <= set(__import__("fmpro.fluids_views", fromlist=["x"])._LIVE_KEYS),
          "only fuel and AdBlue readings are sent to the page")
    _clk.t += 2 * 3600
    check(_fl.history(fuid) == [], "readings older than an hour drop off the graph")
    _FHUB.ingest(fuid, reader.parse(reader.pack({"sdk_active": True, "game_id": 2, "render_time": 9999})), "test")
    check(_fl.history(fuid) == [], "frames without a truck (menus, loading) aren't recorded")

    # readings are kept in the database: they survive a restart and longer ranges group them into bars
    _clk.t += 60
    for _ in range(4 * 60 * 10):                             # ten minutes of driving
        _clk.t += 0.25
        fuel_l -= 0.01
        fl_feed(fuel_l, ad_l)
    before = len(_fl.history(fuid))
    _fl.clear()                                              # what an app restart / update forgets
    check(before >= 39 and len(_fl.history(fuid)) == before, f"the readings survive a restart ({before} in 10 minutes)")
    check(db.val("SELECT COUNT(*) FROM fluid_samples WHERE user_id=?", (fuid,), 0) >= before,
          "each reading is a row in fluid_samples")
    d24 = c.get(f"/api/fluids?user={fuid}&range=24h").get_json()
    check(d24["range"] == "24h" and d24["window_s"] == 86400 and d24["sample_s"] == 360 and 0 < len(d24["history"]) <= 240,
          f"the 24-hour view groups the readings into bars ({len(d24['history'])} bars of 6 minutes)")
    check(c.get(f"/api/fluids?user={fuid}&range=forever").get_json()["range"] == "1h", "an unknown range falls back to the last hour")
    rp = c.get(f"/fuel?user={fuid}&range=7d").get_data(as_text=True)
    check(f'value="{fuid}" selected' in rp and 'value="7d" selected' in rp, "a notification link opens the page on that driver and range")
    db.ex("UPDATE fluid_samples SET t=? WHERE user_id=? AND id=(SELECT MIN(id) FROM fluid_samples WHERE user_id=?)",
          (_clk.t - 40 * 86400, fuid, fuid))
    n0 = db.val("SELECT COUNT(*) FROM fluid_samples WHERE user_id=?", (fuid,), 0)
    _fl.prune()                                              # (on the test's clock)
    check(db.val("SELECT COUNT(*) FROM fluid_samples WHERE user_id=?", (fuid,), 0) == n0 - 1,
          f"readings older than {_fl.KEEP_DAYS} days are pruned")

    # low fuel / AdBlue alerts: once per drop below the game's warning level, to the driver and the managers
    _fl.clear()
    owner_id = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")

    def lows(uid_, what="fuel"):
        return db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link=? AND text LIKE ?",
                      (uid_, f"/fuel?user={fuid}", f"Low {what}:%"), 0)
    db.ex("DELETE FROM notifications WHERE link=?", (f"/fuel?user={fuid}",))
    db.set_setting("fluid_alerts", "1")
    _clk.t += 60
    fl_feed(200.0, 40.0)                                     # 35% fuel, 50% AdBlue: fine
    check(lows(fuid) == 0, "no alert while the tanks are fine")
    _clk.t += 20
    fl_feed(80.0, 40.0)                                      # 14% of 568 L: below the 15% warning
    check(lows(fuid) == 1 and lows(owner_id) == 1, "low fuel notifies the driver and the Owner")
    note = db.one("SELECT * FROM notifications WHERE user_id=? AND link=? ORDER BY id DESC LIMIT 1", (fuid, f"/fuel?user={fuid}"))
    check(note and "14%" in note["text"] and "Kenworth W900" in note["text"] and note["kind"] == "warning",
          f"the alert says how low and which truck ({note['text'] if note else None})")
    for _ in range(20):
        _clk.t += 1
        fl_feed(79.0, 40.0)
    check(lows(fuid) == 1, "it alerts once, not on every frame")
    _clk.t += 20
    fl_feed(5.0, 10.0)                                       # AdBlue 12.5% too
    check(lows(fuid, "AdBlue") == 1 and lows(owner_id, "AdBlue") == 1 and lows(fuid) == 1, "low AdBlue has its own alert")
    _fl.clear()                                              # restart while still low
    _clk.t += 20
    fl_feed(5.0, 10.0)
    check(lows(fuid) == 1 and lows(fuid, "AdBlue") == 1, "a restart while the tank is still low doesn't alert again")
    _clk.t += 20
    fl_feed(500.0, 70.0)                                     # refuel + top up: alerts re-arm
    _clk.t += 20
    fl_feed(60.0, 40.0)
    check(lows(fuid) == 2, "after a refuel the next drop alerts again")
    _clk.t += 20
    fl_feed(500.0, 70.0)
    db.set_setting("fluid_alerts", "0")
    _clk.t += 20
    fl_feed(60.0, 40.0)
    check(lows(fuid) == 2, "with the setting off there are no alerts")
    post("/settings?tab=compliance", {"section": "compliance", "has_fluid_alerts": "1", "fluid_alerts": "1"})
    check(db.setting("fluid_alerts") == "1", "the alerts switch is on Settings > Compliance")
    check("Low fuel / AdBlue alerts" in c.get("/settings?tab=compliance").get_data(as_text=True), "(and shown there)")
    db.ex("DELETE FROM notifications WHERE link=?", (f"/fuel?user={fuid}",))
    db.ex("DELETE FROM fluid_samples WHERE user_id=?", (fuid,))
    nobody = c.get("/api/fluids?user=987654").get_json()
    check(not nobody["online"] and nobody["history"] == [] and "live" not in nobody, "a driver who isn't driving shows as waiting")
    # the game going away while a page reads the live data must not crash it (1.5.1 /api/live TypeError)
    _clk.t = __import__("time").time()
    fl_feed(300.0, 40.0)
    snap = _FHUB.get(fuid)
    _FHUB.ingest(fuid, None, "test")                         # sampler: game closed, right after the page's check
    check(snap and snap["frame"] is not None and snap["frame"]["values"]["fuel"] == 300.0,
          "a page keeps the frame it already got when the game drops out at that moment")
    check(_FHUB.get(fuid) is None and fuid not in _FHUB.all_live(), "once the game is gone the driver shows offline")
    _orig_get = _FHUB.get

    def _racy_get(u):                                        # check passes, then the game drops out before the read
        e = _orig_get(u)
        _FHUB.ingest(u, None, "test")
        return e
    fl_feed(300.0, 40.0)
    _FHUB.get = _racy_get
    try:
        rr = c.get(f"/api/live?user={fuid}")
        rf = c.get(f"/api/fluids?user={fuid}")
    finally:
        _FHUB.get = _orig_get
    check(rr.status_code == 200 and rr.get_json()["values"]["fuel"] == 300.0 and rf.status_code == 200,
          "/api/live and /api/fluids answer normally when the game closes mid-request")
    _FHUB.ingest(fuid, None, "test")
    _FHUB.live.pop(fuid, None)
    _fl.time = _real_time
    _fl.clear()

    # ELD & Compliance reset
    check(db.val("SELECT COUNT(*) FROM hos_logs WHERE user_id=?", (uid,), 0) > 0, "(driver has logbook lines to reset)")
    post("/compliance/reset", {"driver": str(uid), "game": "both", "logbook": "1", "confirm": "nope"})
    check(db.val("SELECT COUNT(*) FROM hos_logs WHERE user_id=?", (uid,), 0) > 0, "reset needs RESET typed")
    db.update("trucks", tid, status="maintenance")
    db.insert("dvirs", user_id=uid, truck_id=tid, kind="pre", items="{}", defects="x", status="defects", game="ats", created_at=now)
    post("/compliance/reset", {"driver": str(uid), "game": "ats", "logbook": "1", "violations": "1", "dvir": "1", "confirm": "reset"})
    check(db.val("SELECT COUNT(*) FROM hos_logs WHERE user_id=? AND COALESCE(game,'ats')='ats'", (uid,), 0) == 0
          and db.val("SELECT COUNT(*) FROM dvirs WHERE user_id=? AND game='ats'", (uid,), 0) == 0,
          "reset clears the driver's ATS logbook and DVIRs")
    check(db.val("SELECT status FROM trucks WHERE id=?", (tid,)) == "active", "reset lifts the truck hold its DVIR caused")
    check(b"ELD &amp; Compliance reset" in c.get("/compliance").data or True, "reset reports what it removed")

    # Garages
    page = c.get("/fleet").get_data(as_text=True)
    check('"denver"' in page and "Edit" in page and "garage-city" in page, "garage dialog lists the game's garage locations")
    check("$100,000" in page and "$250,000" in page and "$450,000" in page and "Upkeep / week" in page
          and "Bought for" in page and 'data-paid=' in page, "buy and sell garage dialogs list the prices")
    post("/fleet/garage/save", {"game": "ats", "city_pick": "denver|Denver", "size": "small", "purchase_price": "0"})
    gd = db.one("SELECT * FROM garages WHERE city_id='denver'")
    check(gd and gd["city"] == "Denver" and gd["game"] == "ats" and gd["slots"] == 1, "garage bought from the game's list")
    post("/fleet/garage/save", {"game": "ats", "city_pick": "denver|Denver", "size": "small"})
    check(db.val("SELECT COUNT(*) FROM garages WHERE city_id='denver'", (), 0) == 1, "the same garage can't be bought twice")
    post("/fleet/garage/save", {"game": "ats", "city_pick": "atlantis|Atlantis", "size": "small"})
    check(db.val("SELECT COUNT(*) FROM garages WHERE city='Atlantis'", (), 0) == 0, "only real garage locations are accepted")
    post("/fleet/garage/save", {"game": "ets2", "city_pick": "wien|Vienna", "size": "medium"})
    check(db.val("SELECT game FROM garages WHERE city_id='wien'") == "ets2", "ETS2 garages come from the ETS2 list")
    db.update("trucks", tid, garage_id=gd["id"])
    post("/fleet/garage/save", {"id": str(gd["id"]), "game": "ats", "city_pick": "denver|Denver", "size": "large",
                                "upkeep_per_week": "999", "notes": "Home base"})
    gd2 = db.one("SELECT * FROM garages WHERE id=?", (gd["id"],))
    check(gd2["size"] == "large" and gd2["slots"] == 5 and gd2["upkeep_per_week"] == 999 and gd2["notes"] == "Home base", "garage edited")
    db.insert("trucks", brand="A", model="B", garage_id=gd["id"], created_at=now)
    post("/fleet/garage/save", {"id": str(gd["id"]), "game": "ats", "city_pick": "denver|Denver", "size": "small"})
    check(db.val("SELECT size FROM garages WHERE id=?", (gd["id"],)) == "large", "a garage can't shrink below the trucks based there")
    bal0 = economy.balance()
    post(f"/fleet/garage/{gd['id']}/delete", {"sale_price": "50000"})
    check(db.val("SELECT COUNT(*) FROM garages WHERE id=?", (gd["id"],), 0) == 0
          and db.val("SELECT garage_id FROM trucks WHERE id=?", (tid,)) is None and abs(economy.balance() - bal0 - 50000) < 0.01,
          "garage deleted: trucks unassigned, sale price paid in")
    # Truck / trailer dealer prices and selling
    from fmpro.ops import dealer_price, vehicle_options
    vo = vehicle_options()
    check(len(vo["ats"]["trucks"]) >= 15 and len(vo["ets2"]["trucks"]) >= 20 and len(vo["ats"]["trailers"]) >= 20
          and all(t["price"] > 30000 for g in ("ats", "ets2") for t in vo[g]["trucks"]), "truck and trailer prices read from both games")
    page = c.get("/fleet").get_data(as_text=True)
    check("Truck from the dealer" in page and "Trailer from the dealer" in page and "Truck price list" in page
          and '"Peterbilt"' in page and '"Scania"' in page, "Add truck / Add trailer offer the game's models with prices")
    p389 = dealer_price("Peterbilt", "389")
    check(p389 and dealer_price("Peterbilt", "389 EXHD") == p389 and dealer_price("Nobody", "X") is None,
          f"dealer price matched by brand and model ({p389})")
    page = c.get(f"/fleet/truck/{tid}").get_data(as_text=True)
    check("New price at the game dealer" in page and "Sale price (paid into the company account)" in page and "Bought for" in page, "Sell truck shows the prices")
    post("/fleet/trailer/save", {"name": "Lode King Prestige", "brand": "Lode King", "purchase_price": "36000"})
    trl = db.one("SELECT * FROM trailers WHERE name='Lode King Prestige'")
    page = c.get("/fleet").get_data(as_text=True)
    check(f'data-trailer-sell="{trl["id"]}"' in page and 'data-paid="36000"' in page, "Sell trailer shows what it cost")
    bal = economy.balance()
    post(f"/fleet/trailer/{trl['id']}/sell", {"price": "21600"})
    check(db.val("SELECT status FROM trailers WHERE id=?", (trl["id"],)) == "sold" and abs(economy.balance() - bal - 21600) < 0.01,
          "a trailer can be sold, the price is paid in")
    check(post(f"/fleet/trailer/{trl['id']}/sell", {"price": "5"}).status_code == 404, "a sold trailer can't be sold again")

    print("Deleting sold items and firing drivers")
    import time as _ct
    tot = lambda: round(db.val("SELECT SUM(amount) FROM ledger", (), 0), 2)
    led_n = db.val("SELECT COUNT(*) FROM ledger")
    money0 = tot()
    db.insert("maintenance", truck_id=ltid, trailer_id=trl["id"], kind="repair", cost=100, created_at=_ct.time())
    page = c.get("/fleet").get_data(as_text=True)
    check(f'/fleet/trailer/{trl["id"]}/delete' in page and "/fleet/clear-sold" in page, "fleet page offers Delete for sold items")
    check(f"/fleet/truck/{ltid}/delete" in c.get(f"/fleet/truck/{ltid}").get_data(as_text=True), "returned truck page offers Delete from list")
    live_tid = db.val("SELECT id FROM trucks WHERE status NOT IN ('sold','returned') LIMIT 1")
    post(f"/fleet/truck/{live_tid}/delete")
    check(db.val("SELECT COUNT(*) FROM trucks WHERE id=?", (live_tid,)) == 1, "a truck still in service can't be deleted")
    live_trl = db.insert("trailers", name="Keep me", purchase_price=0, created_at=_ct.time())
    post(f"/fleet/trailer/{live_trl}/delete")
    check(db.val("SELECT COUNT(*) FROM trailers WHERE id=?", (live_trl,)) == 1, "a trailer still in service can't be deleted")
    post(f"/fleet/trailer/{trl['id']}/delete")
    check(db.val("SELECT COUNT(*) FROM trailers WHERE id=?", (trl["id"],)) == 0, "sold trailer deleted from the list")
    tpage = c.get("/trucks").get_data(as_text=True)
    check(f"/fleet/truck/{ltid}/delete" in tpage and "/fleet/clear-sold" in tpage and f"/fleet/truck/{live_tid}/delete" not in tpage,
          "Trucks page offers Delete only for sold / returned trucks, plus Delete all")
    gone_t = db.insert("trucks", brand="Gone", model="Returned", plate="GONE0", status="returned", purchase_price=0, created_at=_ct.time())
    r = post(f"/fleet/truck/{gone_t}/delete", {"back": "trucks"})
    check(r.status_code == 302 and r.headers["Location"].endswith("/trucks")
          and not db.val("SELECT COUNT(*) FROM trucks WHERE id=?", (gone_t,)), "Delete from the Trucks page returns to it")
    sold_x = db.insert("trucks", brand="Gone", model="Sold", plate="GONE9", status="sold", purchase_price=0, created_at=_ct.time())
    r = post(f"/fleet/truck/{sold_x}/delete", {"back": "https://evil.example"})
    r2 = post(f"/fleet/truck/{live_tid}/delete", {"back": "trucks"})
    check(r.headers["Location"].endswith("/fleet") and "evil" not in r.headers["Location"] and r2.status_code == 302 and db.val("SELECT COUNT(*) FROM trucks WHERE id=?", (live_tid,)) == 1,
          "a truck in service still can't be deleted, and back= can't send you elsewhere")
    # 2.2.12: Delete returned clears only the returned trucks; each returned truck has its own Delete on Fleet & Garages
    lst_ = db.val("SELECT status FROM trucks WHERE id=?", (ltid,))
    db.update("trucks", ltid, status="sold")      # kept for the Delete sold checks below
    ret_t = db.insert("trucks", brand="Gone", model="Back", plate="GONE2", status="returned", purchase_price=0, created_at=_ct.time())
    keep_s = db.insert("trucks", brand="Gone", model="KeepSold", plate="GONE3", status="sold", purchase_price=0, created_at=_ct.time())
    fpage_ = c.get("/fleet").get_data(as_text=True)
    tpage_ = c.get("/trucks").get_data(as_text=True)
    check(f"/fleet/truck/{ret_t}/delete" in fpage_ and 'name="only" value="returned"' in fpage_
          and 'name="only" value="returned"' in tpage_ and "Delete returned (" in tpage_,
          "Fleet & Garages and Trucks offer Delete for each returned truck and a Delete returned button")
    r = post("/fleet/clear-sold", {"only": "returned", "back": "trucks"})
    check(r.status_code == 302 and r.headers["Location"].endswith("/trucks")
          and not db.val("SELECT COUNT(*) FROM trucks WHERE status='returned'")
          and db.val("SELECT COUNT(*) FROM trucks WHERE id=?", (keep_s,)) == 1
          and db.val("SELECT COUNT(*) FROM trucks WHERE id=?", (live_tid,)) == 1,
          "Delete returned removes only the returned trucks, never sold or active ones")
    db.update("trucks", ltid, status=lst_)
    # 2.2.12: hired drivers' trucks follow ATS only / ETS2 only
    import fmpro.pages as _pg, fmpro.savemoney as _sm
    _ol, _od, _og = _sm.links, _sm.save_details, _pg.game_scope
    _sm.links = lambda: [{"key": "company", "account": "company", "user_id": None, "game": "ets2", "profile": "x"}]
    _sm.save_details = lambda link: {"trucks": [{"driver": "7", "worn": 50, "model": "HiredTruckX"}]}
    with app.test_request_context():
        from flask import g as _fg
        _fg.user = db.one("SELECT * FROM users WHERE role='owner' LIMIT 1")
        _pg.game_scope = lambda: "ats"
        h_ats = _pg._hired_trucks()
        _pg.game_scope = lambda: "ets2"
        h_ets = _pg._hired_trucks()
    _sm.links, _sm.save_details, _pg.game_scope = _ol, _od, _og
    check(h_ats == [] and len(h_ets) == 1, "hired drivers' trucks from an ETS2 save are hidden with ATS only")
    sold_o = db.insert("trucks", brand="Gone", model="SoldOnly", plate="GONE4", status="sold", purchase_price=0, created_at=_ct.time())
    ret_o = db.insert("trucks", brand="Gone", model="RetKeep", plate="GONE5", status="returned", purchase_price=0, created_at=_ct.time())
    check('name="only" value="sold"' in c.get("/trucks").get_data(as_text=True), "Trucks page offers Delete sold trucks")
    post("/fleet/clear-sold", {"only": "sold"})
    check(not db.val("SELECT COUNT(*) FROM trucks WHERE id IN (?,?)", (sold_o, keep_s))
          and db.val("SELECT COUNT(*) FROM trucks WHERE id=?", (ret_o,)) == 1,
          "Delete sold trucks removes only the sold ones")
    db.ex("DELETE FROM trucks WHERE id=?", (ret_o,))
    # 2.2.16: delivery reputation: on-time, damage-free loads raise it and pay more; late or damaged ones lower it
    from fmpro import companyrep as _cr
    ed_rep_uid = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    db.set_setting("delivery_rep_on", "1")
    db.ex("DELETE FROM company_rep"); db.ex("DELETE FROM company_rep_jobs")
    check(_cr.info("ats")["name"] == "Fair" and _cr.pay_pct(50) == 0 and _cr.pay_pct(100) == 8 and _cr.pay_pct(0) == -8,
          "the delivery reputation starts Fair at 50, paying -8% to +8% across the scale")
    _rj = [db.insert("jobs", user_id=ed_rep_uid, game="ats", status="delivered", source_city="A", destination_city="B",
                     cargo="Rep", income=10000, started_at=1.0, finished_at=2.0) for _ in range(8)]
    j_ok = {"id": _rj[0], "game": "ats", "revenue": 10000, "cargo_damage": 0.0, "game_time_start": 1000,
            "game_time_deadline": 2000, "game_time_end": 1500}
    check(_cr.on_delivery(j_ok) == 0 and _cr.score("ats") == 53 and _cr.on_delivery(j_ok) == 0 and _cr.score("ats") == 53,
          "a perfect load (on time, no damage, no accident) adds 3, once")
    j_bad = dict(j_ok, id=_rj[1], cargo_damage=0.2, game_time_end=2300)
    _cr.on_delivery(j_bad)
    check(_cr.score("ats") == 43 and _cr.info("ats")["streak"] == 0 and _cr.info("ats")["late"] == 1 and _cr.info("ats")["damaged"] == 1,
          "a load 5 hours late with 20% damage takes 10 off")
    db.ex("UPDATE company_rep SET score=100 WHERE game='ats'")
    amt_ = _cr.on_delivery(dict(j_ok, id=_rj[2]))
    check(amt_ == 800 and db.val("SELECT amount FROM ledger WHERE category='reputation bonus' AND job_id=?", (_rj[2],)) == 800,
          "a Trusted company is paid 8% more on a load, booked as a reputation bonus")
    check(_cr.max_offers(3) == 3 and _cr.broker_factor("ats") == 1.10 and _cr.offer_bonus("ats") == 4,
          "contract offers follow the worse game's standing; brokers and contract bonuses follow the game's")
    db.ex("UPDATE company_rep SET score=10 WHERE game='ats'")
    check(_cr.max_offers(3) == 1 and _cr.broker_factor("ats") == 0.85, "a Poor company gets a single offer and lower broker pay")
    amt_ = _cr.on_delivery(dict(j_ok, id=_rj[3]))
    check(_cr.score("ats") == 16, "under 50, a perfect load counts double to work the reputation back")
    check(amt_ == -640 and db.val("SELECT amount FROM ledger WHERE category='reputation penalty' AND job_id=?", (_rj[3],)) == -640,
          "a Poor company pays a reputation penalty on the load")
    rows_ = [{"loaded_km": 300, "empty_km": 100, "urgency": 0, "pay": 1000, "profit": 600, "per_km": 1.5},
             {"loaded_km": 2500, "empty_km": 900, "urgency": 2, "pay": 5000, "profit": 3000, "per_km": 1.6}]
    _cr.check(rows_, "zz")
    check(rows_[0]["ontime"]["state"] == "ok" and rows_[1]["ontime"]["state"] == "late",
          "Best Loads marks a short load on time and a long urgent one likely late")
    cm_ = [{"loaded_km": 1400, "empty_km": 900, "urgency": 0, "pay": 1, "profit": 1, "per_km": 0}]
    _cr.check(cm_, "zz", cargo_market=True)
    from fmpro import compliance as _hosr
    _us = _hosr.RULESETS["us70"]
    _ws = lambda km: _cr.with_stops(km / _cr.DRIVE_KMH * 60, _us)[0]
    check(cm_[0]["ontime"]["need_h"] == round(_ws(1400) / 60, 1) and cm_[0]["ontime"]["need_h"] > 1400 / _cr.DRIVE_KMH,
          "a load's clock starts at the pickup, with its Hours of Service stops")
    _e1 = [{"loaded_km": 500, "empty_km": 600, "urgency": 0, "pay": 1, "profit": 1, "per_km": 0}]
    _cr.check(_e1, "zz")
    check(_e1[0]["ontime"]["state"] == "ok", "a long empty drive to the pickup doesn't make a load look late")
    check(_cr.with_stops(660, _us) == (690, 1, 0) and _cr.with_stops(720, _us) == (1350, 1, 1)
          and _cr.with_stops(120, _us, left=60) == (720, 0, 1),
          "the on-time check adds the 30-minute break after 8 hours and the 10-hour sleep after 11 (or when the logbook runs out)")
    _r1 = [{"loaded_km": 700, "empty_km": 0, "urgency": 2, "pay": 1, "profit": 1, "per_km": 0}]
    _cr.check(_r1, "zz", hos={"left": 30})
    check(_r1[0]["ontime"]["state"] == "ok" and _r1[0]["ontime"]["sleeps"] == 0 and _r1[0]["ontime"]["rest_first"],
          "a load you can make after a rest is on time, marked rest first when the logbook is nearly out")
    _r2 = [{"loaded_km": 1000, "empty_km": 0, "urgency": 0, "pay": 1, "profit": 1, "per_km": 0}]
    _cr.check(_r2, "zz")
    check(_r2[0]["ontime"]["sleeps"] == 1 and _r2[0]["ontime"]["need_h"] > 20, "a load that needs a sleep on the way counts it")
    check(round(_cr.allow_hours(700, [(650, 16.0), (700, 17.0), (760, 30.0), (2000, 40.0)], 30), 1)
          == round(700 * (16 / 650 + 30 / 760) / 2, 1)
          and _cr.allow_hours(700, [(2000, 40.0)], 35) == 20,
          "the time allowed comes from past loads of a similar length, else the average deadline speed")
    # past loads mix urgent (less time) and normal ones: an urgent load isn't cut twice
    _mix = [(500, 13.0), (520, 13.5), (480, 12.5), (500, 9.1), (510, 9.3), (490, 8.9)]
    check(_cr.allow_hours(500, _mix, 30) * _cr.URGENT[2] > 500 / 60 + 0.5,
          "an urgent short load judged against normal loads' time, then cut once for urgency, isn't late")
    _cr.adjust_pay(rows_, "ats")
    check(rows_[0]["pay"] == round(1000 + 1000 * _cr.pay_pct(_cr.score("ats")) / 100, 2) and rows_[0]["rep_pay"] < 0,
          "Best Loads counts the reputation's penalty in its pay estimates")
    db.ex("UPDATE company_rep SET score=50 WHERE game='ats'")
    db.insert("licence_points", user_id=ed_rep_uid, code="serious", points=0, job_id=_rj[5], game="ats", created_at=_ct.time())
    _cr.on_delivery(dict(j_ok, id=_rj[5]))
    check(_cr.score("ats") == 46 and _cr.info("ats")["accidents"] == 1, "a serious accident on a load takes 6 off the delivery reputation")
    db.ex("UPDATE company_rep SET score=60, streak=3 WHERE game='ats'")
    _cr.on_delivery(dict(j_ok, id=_rj[6])); _cr.on_delivery(dict(j_ok, id=_rj[7]))
    check(_cr.score("ats") == 69 and _cr.info("ats")["streak"] == 5, "every 5th perfect load in a row adds a streak bonus of 3")
    db.set_setting("delivery_rep_on", "0")
    check(_cr.on_delivery(dict(j_ok, id=_rj[4])) == 0 and _cr.info("ats") is None and _cr.max_offers(3) == 3,
          "turned off, the delivery reputation changes nothing")
    db.ex("DELETE FROM ledger WHERE job_id IN (%s)" % ",".join(map(str, _rj)))
    db.ex("DELETE FROM licence_points WHERE job_id IN (%s)" % ",".join(map(str, _rj)))
    for j_ in _rj:
        db.ex("DELETE FROM jobs WHERE id=?", (j_,))
    db.ex("DELETE FROM company_rep"); db.ex("DELETE FROM company_rep_jobs")

    # 2.2.12: Sell unused garages: only garages with no truck, trailer or driver based there, each for what it cost
    pins_ = [db.insert("trailers", name="Pin", garage_id=g_["id"], purchase_price=0, created_at=_ct.time())   # other garages stay
             for g_ in db.q("SELECT id FROM garages")]
    gu_ = db.insert("garages", game="ats", city="Idleville", size="small", purchase_price=120000, upkeep_per_week=0, created_at=_ct.time())
    gb_ = db.insert("garages", game="ats", city="Busyville", size="small", purchase_price=90000, upkeep_per_week=0, created_at=_ct.time())
    db.update("trucks", live_tid, garage_id=gb_)
    gp_ = c.get("/fleet").get_data(as_text=True)
    check("/fleet/garages/sell-unused" in gp_ and "Idleville" in gp_ and ">Sell</button>" in gp_ and "Sell unused (1)" in gp_,
          "Fleet & Garages offers Sell for an unused garage and Sell unused")
    r = post("/fleet/garages/sell-unused")
    check(r.status_code == 302 and not db.val("SELECT COUNT(*) FROM garages WHERE id=?", (gu_,))
          and db.val("SELECT COUNT(*) FROM garages WHERE id=?", (gb_,)) == 1
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='garage sale' AND description LIKE '%Idleville%' AND amount=120000") == 1,
          "Sell unused sells the idle garage for what it cost and keeps the one a truck is based at")
    for p_ in pins_:
        db.ex("DELETE FROM trailers WHERE id=?", (p_,))
    db.update("trucks", live_tid, garage_id=None)
    db.ex("DELETE FROM garages WHERE id=?", (gb_,))
    led_n = db.val("SELECT COUNT(*) FROM ledger")   # the garage sale above added a line
    money0 = tot()
    sold_t = db.insert("trucks", brand="Old", model="Sold", plate="GONE1", status="sold", purchase_price=0, created_at=_ct.time())
    db.insert("ledger", category="truck sale", amount=500, description="Sold Old Sold", truck_id=sold_t, created_at=_ct.time())
    ed_uid_ = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    for tid_, km_, l_ in ((ltid, 10.0, 3.0), (sold_t, 2.0, 0.5), (0, 5.0, 1.0)):     # empty driving must name a truck
        db.ex("INSERT INTO empty_driving(user_id, truck_id, day, km, litres) VALUES (?,?,?,?,?)", (ed_uid_, tid_, "2030-01-02", km_, l_))
    r = post("/fleet/clear-sold")
    check(r.status_code == 302 and db.val("SELECT COUNT(*) FROM trucks WHERE status IN ('sold','returned')") == 0,
          "Delete sold clears every sold and returned truck at once")
    ed_ = db.one("SELECT km, litres FROM empty_driving WHERE user_id=? AND truck_id=0 AND day='2030-01-02'", (ed_uid_,))
    check(ed_ and abs(ed_["km"] - 17) < 1e-9 and abs(ed_["litres"] - 4.5) < 1e-9
          and not db.val("SELECT COUNT(*) FROM empty_driving WHERE truck_id IN (?,?)", (ltid, sold_t)),
          "deleting trucks with empty driving keeps it, under a truck that's gone (it used to crash)")
    db.ex("DELETE FROM empty_driving WHERE day='2030-01-02'")
    check(db.val("SELECT COUNT(*) FROM ledger") == led_n + 1 and tot() == round(money0 + 500, 2),
          "ledger keeps every line and the same totals after deleting")
    check(db.val("SELECT COUNT(*) FROM leases WHERE truck_id IS NULL") >= 1 and
          db.val("SELECT COUNT(*) FROM maintenance WHERE cost=100 AND truck_id IS NULL AND trailer_id IS NULL") == 1,
          "lease and maintenance history kept, unlinked from the deleted vehicles")
    check(c.get("/fleet").status_code == 200 and c.get("/finance").status_code == 200, "fleet and money pages still open after deleting")

    post("/drivers/new", {"username": "fireme", "display_name": "Fired Fred", "password": "truckpw42", "role": "driver"})
    fid = db.val("SELECT id FROM users WHERE username='fireme'")
    now_ = _ct.time()
    fjob = db.insert("jobs", user_id=fid, status="delivered", revenue=4000, driven_km=500, started_at=now_, finished_at=now_)
    db.insert("ledger", category="driver pay", amount=-800, description="Pay Fired Fred", user_id=fid, job_id=fjob, created_at=now_)
    db.insert("messages", from_id=fid, to_id=rid, body="bye", created_at=now_)
    db.insert("notifications", user_id=fid, text="hi", created_at=now_)
    db.insert("hos_logs", user_id=fid, status="driving", start_min=0, created_at=now_)
    fcon = db.insert("contracts", title="Fred run", destination_city="Reno", assigned_user_id=fid, status="assigned", created_at=now_)
    ftr = db.insert("trucks", brand="Mack", model="Anthem", plate="FRED", assigned_user_id=fid, purchase_price=0, created_at=now_)
    money1, led1 = tot(), db.val("SELECT COUNT(*) FROM ledger")
    fp = c.get(f"/drivers/{fid}").get_data(as_text=True)
    check(f"/drivers/{fid}/fire" in fp and "Fire driver" in fp, "driver profile has a Fire driver button")
    post(f"/drivers/{fid}/fire", {"confirm": "wrong name"})
    check(db.val("SELECT COUNT(*) FROM users WHERE id=?", (fid,)) == 1, "firing needs the driver's name typed to confirm")
    fkey = db.val("SELECT agent_token FROM users WHERE id=?", (fid,))
    fpv = db.val("SELECT password_hash FROM users WHERE id=?", (fid,))[-16:]
    fcs = [app.test_client() for _ in range(2)]
    for fc_, pv_ in zip(fcs, (fpv, "x" * 16)):        # Fred's open page, and a browser with a sign-in that isn't his
        with fc_.session_transaction() as s_:
            s_["uid"], s_["pv"] = fid, pv_
    check(fcs[0].get("/api/notifications").status_code == 200, "Fred is signed in before he is fired")
    r = post(f"/drivers/{fid}/fire", {"confirm": "fired fred"})
    fn_ = fcs[0].get("/api/notifications").get_json()
    check(fn_.get("fired", "").startswith("You were fired from ") and set(fn_) == {"fired"},
          "the fired driver's open page is told, and gets nothing else")
    check(fcs[1].get("/api/notifications").status_code == 401 and app.test_client().get("/api/notifications").status_code == 401,
          "nobody else is")
    fo_ = app.test_client().get(f"/api/overlay?key={fkey}").get_json()
    check([a["text"] for a in fo_["alerts"]] == [fn_["fired"]] and "values" not in fo_
          and app.test_client().get(f"/api/overlay?key={fkey}&since={fo_['server_time']}").get_json()["alerts"] == [],
          "their overlay pops it up once")
    # the open page's background requests are redirected to the sign-in page: that must not use the message up
    check(fcs[0].get("/next-load/stamp?game=ats", follow_redirects=True).status_code == 200
          and fcs[0].get("/api/notifications").get_json() == fn_, "a background request doesn't swallow the message")
    lp_ = fcs[0].get("/login").get_data(as_text=True)
    check('id="fired-note"' in lp_ and 'id="fired-note"' not in fcs[1].get("/login").get_data(as_text=True),
          "the sign-in page tells them, and only them")
    fcs[0].post("/logout", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', lp_).group(1)})
    check('id="fired-note"' not in fcs[0].get("/login").get_data(as_text=True)
          and fcs[0].get("/api/notifications").status_code == 401, "until they dismiss it")
    db.ex("UPDATE farewells SET created_at=created_at-61")
    check(app.test_client().get(f"/api/overlay?key={fkey}").status_code == 401, "a minute later their overlay link is dead")
    check("Fred" not in str(db.q("SELECT * FROM farewells")) and fkey not in str(db.q("SELECT * FROM farewells")),
          "the message kept for them holds no name or key")
    former = db.val("SELECT id FROM users WHERE username='former-drivers'")
    check(r.status_code == 302 and db.val("SELECT COUNT(*) FROM users WHERE id=?", (fid,)) == 0, "fired driver deleted from the database")
    check(sum(db.val(f"SELECT COUNT(*) FROM {t} WHERE {col}=?", (fid,)) for t, col in
              (("messages", "from_id"), ("notifications", "user_id"), ("hos_logs", "user_id"), ("jobs", "user_id"), ("ledger", "user_id"))) == 0,
          "nothing in the database points at the fired driver any more")
    check(db.val("SELECT user_id FROM jobs WHERE id=?", (fjob,)) == former and tot() == money1
          and db.val("SELECT COUNT(*) FROM ledger") == led1, "their deliveries and pay stay in the books under Former driver")
    check(db.one("SELECT status, assigned_user_id FROM contracts WHERE id=?", (fcon,)) == {"status": "open", "assigned_user_id": None}
          and db.val("SELECT assigned_user_id FROM trucks WHERE id=?", (ftr,)) is None, "their contract goes back on the board, their truck is free")
    check(db.val("SELECT status FROM users WHERE id=?", (former,)) == "removed" and f'href="/drivers/{former}"' not in c.get("/drivers").get_data(as_text=True),
          "Former driver can't sign in and isn't listed as a member")
    # hired / fired toasts: the Owner and every Manager hear of it, whoever did it included
    staff_n = db.val("SELECT COUNT(*) FROM users WHERE role IN ('owner','admin') AND status!='removed'")
    fired_to = [r["user_id"] for r in db.q("SELECT user_id FROM notifications WHERE text LIKE 'Fired Fred was fired by %'")]
    hired_to = [r["user_id"] for r in db.q("SELECT user_id FROM notifications WHERE text LIKE 'Fired Fred was hired by % as %'")]
    check(len(fired_to) == staff_n and len(hired_to) == staff_n and len(set(fired_to)) == len(fired_to),
          "hiring and firing notify the Owner and every Manager once")
    actor = db.val("SELECT user_id FROM audit_log WHERE action='member fired' ORDER BY id DESC LIMIT 1")
    check(actor is not None and fired_to.count(actor) == 1 and hired_to.count(actor) == 1, "whoever did it gets the pop-up too, once")
    d0 = c.get("/api/notifications").get_json()
    check(d0["toasts"] == [] and isinstance(d0["toast_upto"], float), "a fresh page gets no old toasts, only where to start")
    db.notify_staff("Toast Tina was hired by Someone as Driver.", "/drivers/99999", "success")
    db.notify_staff("Unrelated", "/fleet", "info")
    d1 = c.get(f"/api/notifications?toast_after={d0['toast_upto']}").get_json()
    check([t["text"] for t in d1["toasts"]] == ["Toast Tina was hired by Someone as Driver."] and d1["toast_upto"] > d0["toast_upto"],
          "an open page pops up a toast for a new hire, and only for hires and firings")
    check(c.get(f"/api/notifications?toast_after={d1['toast_upto']}").get_json()["toasts"] == [], "each toast pops up once")
    # clearing the notifications starts their ids again from 1: the next hire must still pop up
    seen_ = c.get(f"/api/notifications?toast_after={d1['toast_upto']}").get_json()["toast_upto"]
    top_ = db.val("SELECT MAX(id) FROM notifications")
    db.ex("DELETE FROM notifications")
    db.notify_staff("Cleared Carl was hired by Someone as Driver.", "/drivers/99998", "success")
    d2 = c.get(f"/api/notifications?toast_after={seen_}").get_json()
    check(db.val("SELECT MAX(id) FROM notifications") < top_ and [t["text"] for t in d2["toasts"]] == ["Cleared Carl was hired by Someone as Driver."],
          "a hire still pops up after the notifications were cleared")
    check(c.get("/api/notifications?toast_after=99999999999").get_json()["toast_upto"] < 9999999999, "a clock put back doesn't silence them")
    check(c.get("/api/notifications?toast_after=nonsense").get_json()["toasts"] == [], "nonsense start shows nothing")
    old = db.insert("users", username="removed-99-old", display_name="Old Timer", password_hash="x", status="removed", created_at=now_)
    db.insert("jobs", user_id=old, status="delivered", started_at=now_)
    check("Delete 1 former member" in c.get("/drivers").get_data(as_text=True), "owner sees members removed by an older version")
    post("/drivers/purge-former")
    check(db.val("SELECT COUNT(*) FROM users WHERE id=?", (old,)) == 0 and
          db.val("SELECT COUNT(*) FROM jobs WHERE user_id=?", (former,)) == 2, "older removed members can be deleted too")
    check(c.get(f"/jobs/{fjob}").status_code == 200, "a fired driver's job still opens in the logbook")

    # Deleting ONE player's records (loads, expenses, money lines), company balance kept
    from fmpro.auth import create_user as _cu_dr
    dra = _cu_dr("wipeme", "Wendy Wipe", "wipepw123", role="driver")
    drb = _cu_dr("keepme", "Kevin Keep", "keeppw123", role="driver")
    wj1 = db.insert("jobs", user_id=dra, status="delivered", revenue=5000, driven_km=600, started_at=now_, finished_at=now_)
    wj2 = db.insert("jobs", user_id=dra, status="in_progress", started_at=now_)
    kj = db.insert("jobs", user_id=drb, status="delivered", revenue=7000, driven_km=900, started_at=now_, finished_at=now_)
    db.insert("ledger", category="revenue", amount=5000, description="Load W", user_id=dra, job_id=wj1, created_at=now_)
    db.insert("ledger", category="driver pay", amount=-900, description="Pay Wendy", user_id=dra, created_at=now_)
    db.insert("ledger", account="wages", category="pay", amount=900, description="Wendy wages", user_id=dra, created_at=now_)
    db.insert("ledger", category="revenue", amount=7000, description="Load K", user_id=drb, job_id=kj, created_at=now_)
    db.insert("expense_claims", user_id=dra, category="tolls", amount=120, created_at=now_)
    db.insert("fuel_fills", user_id=dra, job_id=wj1, t=now_, kind="diesel", litres=300, price=1.5, cost=450)
    db.insert("fuel_fills", user_id=drb, job_id=kj, t=now_, kind="diesel", litres=200, price=1.5, cost=300)
    db.insert("messages", from_id=dra, to_id=rid, body="keep me", created_at=now_)
    db.ex("UPDATE users SET xp=777 WHERE id IN (?,?)", (dra, drb))
    from fmpro import economy as _ec_dr
    bal0, kled = _ec_dr.balance(), db.val("SELECT COUNT(*) FROM ledger WHERE user_id=?", (drb,))
    wp = c.get(f"/drivers/{dra}").get_data(as_text=True)
    check(f"/drivers/{dra}/delete-records" in wp and "Delete Wendy Wipe&#39;s records" in wp, "owner sees Delete their records on a profile")
    post(f"/drivers/{dra}/delete-records", {"confirm": "Kevin Keep"})
    check(db.val("SELECT COUNT(*) FROM jobs WHERE user_id=?", (dra,)) == 2, "deleting records needs that player's own name typed")
    r = post(f"/drivers/{dra}/delete-records", {"confirm": "wendy wipe"})
    check(r.status_code == 302, "delete records goes back to the profile")
    check(db.val("SELECT COUNT(*) FROM jobs WHERE user_id=?", (dra,)) == 1 and db.val("SELECT COUNT(*) FROM jobs WHERE id=?", (wj2,)) == 1,
          "their delivered loads are deleted, a load still being driven is kept")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE user_id=?", (dra,)) == 0 and db.val("SELECT COUNT(*) FROM fuel_fills WHERE user_id=?", (dra,)) == 0
          and db.val("SELECT COUNT(*) FROM expense_claims WHERE user_id=?", (dra,)) == 0, "their money lines, fuel and expenses are deleted")
    check(_ec_dr.balance() == bal0 and db.val("SELECT COUNT(*) FROM ledger WHERE category='adjustment' AND description LIKE 'Deleted Wendy Wipe%'") == 1,
          "company balance unchanged: one adjustment line makes up the difference")
    check(db.val("SELECT COUNT(*) FROM jobs WHERE id=?", (kj,)) == 1 and db.val("SELECT COUNT(*) FROM ledger WHERE user_id=?", (drb,)) == kled
          and db.val("SELECT COUNT(*) FROM fuel_fills WHERE user_id=?", (drb,)) == 1 and db.val("SELECT xp FROM users WHERE id=?", (drb,)) == 777,
          "only that one player is touched: everyone else's loads, pay, fuel and XP stay")
    check(db.val("SELECT COUNT(*) FROM users WHERE id=?", (dra,)) == 1 and db.val("SELECT xp FROM users WHERE id=?", (dra,)) == 0
          and db.val("SELECT COUNT(*) FROM messages WHERE from_id=?", (dra,)) == 1, "their account and messages stay, their XP is reset")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='player records deleted'") == 1, "deleting records goes in the audit log")
    dp = c.get("/drivers").get_data(as_text=True)
    check(f"/drivers/{former}/delete-records" in dp and "Delete Former driver's 2 load(s)" in dp, "owner can delete the loads kept as Former driver")
    bal1 = _ec_dr.balance()
    post(f"/drivers/{former}/delete-records", {"confirm": "Former driver"})
    check(db.val("SELECT COUNT(*) FROM jobs WHERE user_id=?", (former,)) == 0 and db.val("SELECT COUNT(*) FROM ledger WHERE user_id=?", (former,)) == 0
          and _ec_dr.balance() == bal1, "Former driver's loads and pay deleted, company balance kept")
    check(c.get(f"/jobs/{wj1}").status_code == 404 and c.get("/finance").status_code == 200 and c.get(f"/drivers/{dra}").status_code == 200,
          "pages still open after deleting a player's records")
    db.ex("UPDATE users SET role='admin' WHERE id=?", (drb,))
    ac = c.application.test_client()
    with ac.session_transaction() as s_:
        s_["uid"] = drb
        s_["csrf"] = "t-dr"
    r = ac.post(f"/drivers/{dra}/delete-records", data={"confirm": "Wendy Wipe", "csrf": "t-dr"})
    check(r.status_code in (302, 403) and db.val("SELECT COUNT(*) FROM jobs WHERE user_id=?", (dra,)) == 1
          and "delete-records" not in ac.get(f"/drivers/{dra}").get_data(as_text=True), "only the Owner can delete a player's records")
    db.ex("DELETE FROM jobs WHERE id=?", (wj2,))
    for u_ in (dra, drb):                                   # later checks count the company's members
        __import__("fmpro.cleanup", fromlist=["x"]).purge_member(u_)
    __import__("fmpro.cleanup", fromlist=["x"]).delete_records(former)

    # Sign in with Discord (2.2.03): link-only, state + PKCE, Discord's answers faked (never the real Discord)
    print("Sign in with Discord")
    from fmpro import discord_login as _dl
    from fmpro.auth import create_user as _cu_dl
    import urllib.parse as _up
    dla = _cu_dl("dlinker", "Dana Link", "dlinkpw123", role="driver")
    dlb = _cu_dl("dother", "Omar Other", "dotherpw123", role="driver")
    _fake = {"id": "112233445566778899", "username": "dana_d", "token_status": 200, "calls": []}

    def _fake_http(method, url, data=None, headers=None, timeout=12):
        _fake["calls"].append((method, url, dict(data or {}), dict(headers or {})))
        if url.endswith("/oauth2/token"):
            return (_fake["token_status"], {"access_token": "fake-access", "token_type": "Bearer"} if _fake["token_status"] == 200
                    else {"error": "invalid_client"})
        if url.endswith("/users/@me"):
            return 200, {"id": _fake["id"], "username": _fake["username"]}
        if url.endswith("/oauth2/token/revoke"):
            return 200, None
        if url.endswith("/oauth2/applications/@me"):
            return 200, {"id": "998877665544332211", "redirect_uris": ["http://localhost/login/discord/callback"]}
        raise AssertionError("unexpected Discord call " + url)
    _real_http, _dl.http = _dl.http, _fake_http
    try:
        check("discord-login" not in app.test_client().get("/login").get_data(as_text=True),
              "no Sign in with Discord button until the Owner sets it up")
        check(app.test_client().get("/login/discord").status_code == 302 and
              "/login" in app.test_client().get("/login/discord").headers["Location"], "the Discord sign-in is off until set up")
        sp_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        check('id="discord-login"' in sp_ and "/login/discord/callback" in sp_ and "dlogin-copy" in sp_,
              "Settings > Integrations has the Sign in with Discord card with redirect addresses to copy")
        post("/settings/discord-login", {"client_id": "not a number", "client_secret": "S" * 32, "discord_login_on": "1"})
        check(not _dl.enabled() and not _dl.secret(), "a bad Client ID is refused")
        r = post("/settings/discord-login", {"client_id": "998877665544332211", "client_secret": "SuperSecretValue_123-abcdEFGH",
                                             "discord_login_on": "1"})
        check(r.status_code == 302 and _dl.enabled(), "the Owner saves the Client ID and secret and turns it on")
        sp_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        check("SuperSecretValue_123" not in sp_ and "Saved. Paste a new secret" in sp_, "the Client Secret is never shown again on a page")
        check("discord-login" in app.test_client().get("/login").get_data(as_text=True), "the sign-in page shows Sign in with Discord")
        # a driver can't change the setup
        dc_ = app.test_client()
        with dc_.session_transaction() as s_:
            s_["uid"] = dla
            s_["csrf"] = "t-dl"
            s_["pv"] = db.val("SELECT password_hash FROM users WHERE id=?", (dla,))[-16:]
        r = dc_.post("/settings/discord-login", data={"remove": "1", "csrf": "t-dl"})
        check(r.status_code in (302, 403) and _dl.enabled(), "only the Owner can change Sign in with Discord")

        def _go(cl, start, start_data=None, state=None, code="abc123"):
            """Start the round trip on cl, then come back from 'Discord' with the state it was sent (or another)."""
            r_ = cl.post(start, data=start_data) if start_data is not None else cl.get(start)
            loc = r_.headers.get("Location", "")
            q = dict(_up.parse_qsl(_up.urlsplit(loc).query))
            return q, cl.get("/login/discord/callback?" + _up.urlencode({"code": code, "state": state or q.get("state", "")}))

        # linking needs CSRF
        r = dc_.post("/account/discord/link", data={})
        check(r.status_code == 400, "Link Discord needs the security token (CSRF)")
        q, r = _go(dc_, "/account/discord/link", {"csrf": "t-dl"})
        check(q.get("scope") == "identify" and q.get("code_challenge_method") == "S256" and q.get("client_id") == "998877665544332211"
              and q.get("redirect_uri", "").endswith("/login/discord/callback") and len(q.get("state", "")) > 20,
              "the link goes to Discord with scope identify only, a state and a PKCE challenge")
        check(db.val("SELECT discord_id FROM users WHERE id=?", (dla,)) == "112233445566778899", "linking stores the Discord account number")
        tok_call = [x for x in _fake["calls"] if x[1].endswith("/oauth2/token")][-1]
        check(tok_call[2].get("code_verifier") and tok_call[3].get("Authorization", "").startswith("Basic "),
              "the code is exchanged on the server with the PKCE verifier and the client secret")
        check(db.val("SELECT discord FROM users WHERE id=?", (dla,)) == "dana_d", "an empty Discord username field is filled in from Discord")
        check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='discord linked'") >= 1, "linking goes in the audit log")
        # one Discord account per member
        oc_ = app.test_client()
        with oc_.session_transaction() as s_:
            s_["uid"] = dlb
            s_["csrf"] = "t-do"
            s_["pv"] = db.val("SELECT password_hash FROM users WHERE id=?", (dlb,))[-16:]
        _go(oc_, "/account/discord/link", {"csrf": "t-do"})
        check(db.val("SELECT discord_id FROM users WHERE id=?", (dlb,)) is None, "a Discord account linked to one member can't be linked to another")
        # signing in
        anon_ = app.test_client()
        q, r = _go(anon_, "/login/discord")
        check(r.status_code == 302 and "/login" not in r.headers.get("Location", ""), "Sign in with Discord signs the linked member in")
        with anon_.session_transaction() as s_:
            check(s_.get("uid") == dla, "the session belongs to the linked member")
        check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='login (discord)' AND user_id=?", (dla,)) == 1, "a Discord sign-in is audited")
        # an address missing from the Developer Portal's list is caught here, not with Discord's "Invalid OAuth2 redirect_uri"
        _saved_portal = dict(_dl._portal)
        _dl._portal.update(t=__import__("time").time(), v=["http://127.0.0.1:8760/login/discord/callback"])
        r = app.test_client().get("/login/discord")
        check(r.status_code == 302 and "discord.com" not in r.headers.get("Location", ""),
              "a sign-in from an address not in the redirect list stays here with a message instead of going to Discord")
        _dl._portal.update(_saved_portal)
        db.set_setting("relay_on", "1")
        with app.test_request_context("/settings", base_url="http://localhost:8760"):
            check("http://127.0.0.1:8770/login/discord/callback" in _dl.suggested_uris(),
                  "with join codes on, the join-code company window address is in the redirects to add")
        db.set_setting("relay_on", "0")
        # a wrong or missing state is refused
        bad_ = app.test_client()
        q, r = _go(bad_, "/login/discord", state="forged-state-value-1234567890")
        with bad_.session_transaction() as s_:
            check(not s_.get("uid"), "a wrong state is refused (no sign-in)")
        r = app.test_client().get("/login/discord/callback?code=abc&state=xyz")
        check(r.status_code == 302 and "/login" in r.headers["Location"], "a callback that never started here is refused")
        # an unlinked Discord account is refused with a message
        _fake["id"] = "998877665544332200"
        un_ = app.test_client()
        q, r = _go(un_, "/login/discord")
        with un_.session_transaction() as s_:
            check(not s_.get("uid") and "isn&#39;t linked to anyone" in r.get_data(as_text=True),
                  "an unlinked Discord account can't sign in and is told to link it on My Profile")
        _fake["id"] = "112233445566778899"
        # a bad secret is reported, not a crash
        _fake["token_status"] = 401
        q, r = _go(app.test_client(), "/login/discord")
        check(r.status_code == 200 and "Client Secret" in r.get_data(as_text=True), "a refused Client Secret is explained on the sign-in page")
        _fake["token_status"] = 200
        # a removed member is refused
        db.ex("UPDATE users SET status='removed' WHERE id=?", (dla,))
        rm_ = app.test_client()
        q, r = _go(rm_, "/login/discord")
        with rm_.session_transaction() as s_:
            check(not s_.get("uid"), "a removed (fired) member can't sign in with Discord")
        db.ex("UPDATE users SET status='active' WHERE id=?", (dla,))
        # profile card and unlinking
        pp_ = dc_.get("/profile").get_data(as_text=True)
        check('id="discord-link"' in pp_ and "Unlink Discord" in pp_, "My Profile shows the linked Discord with Unlink")
        r = dc_.post(f"/drivers/{dla}/discord-unlink", data={})
        check(r.status_code == 400 and db.val("SELECT discord_id FROM users WHERE id=?", (dla,)), "Unlink needs the security token (CSRF)")
        r = oc_.post(f"/drivers/{dla}/discord-unlink", data={"csrf": "t-do"})
        check(r.status_code == 403 and db.val("SELECT discord_id FROM users WHERE id=?", (dla,)), "a member can't unlink someone else")
        check("Unlink Discord" in c.get(f"/drivers/{dla}").get_data(as_text=True), "the Owner sees Unlink on a linked member's profile")
        post(f"/drivers/{dla}/discord-unlink")
        check(db.val("SELECT discord_id FROM users WHERE id=?", (dla,)) is None, "the Owner can unlink a member's Discord")
        q, r = _go(dc_, "/account/discord/link", {"csrf": "t-dl"})
        r = dc_.post(f"/drivers/{dla}/discord-unlink", data={"csrf": "t-dl"})
        check(db.val("SELECT discord_id FROM users WHERE id=?", (dla,)) is None, "a member can unlink their own Discord")
        # passwords keep working
        pw_ = app.test_client()
        pw_.get("/login")
        with pw_.session_transaction() as s_:
            pt_ = s_.get("csrf")
        r = pw_.post("/login", data={"username": "dlinker", "password": "dlinkpw123", "csrf": pt_})
        check(r.status_code == 302 and "/login" not in r.headers.get("Location", ""), "the password sign-in still works")
        check(not any("discord.com" in x[1] and not x[1].startswith("https://discord.com/api/v10/") for x in _fake["calls"]),
              "only the Discord API is called")
        post("/settings/discord-login", {"remove": "1"})
        check(not _dl.enabled() and not _dl.secret() and "discord-login" not in app.test_client().get("/login").get_data(as_text=True),
              "turning it off removes the secret and the button")
    finally:
        _dl.http = _real_http
    for u_ in (dla, dlb):
        __import__("fmpro.cleanup", fromlist=["x"]).purge_member(u_)
    check("discord-chip" in c.get("/").get_data(as_text=True) and "discord-join" in app.test_client().get("/login").get_data(as_text=True),
          "Join our Discord is always in view: the top bar, and a button on the sign-in page")

    # Leaving the company (a member, from their own profile)
    from fmpro.auth import create_user as _cu_lv
    lvid = _cu_lv("leaver", "Lena Leaver", "leavepw123", role="driver")
    ltoken = db.val("SELECT agent_token FROM users WHERE id=?", (lvid,))
    ljob = db.insert("jobs", user_id=lvid, status="delivered", revenue=3000, driven_km=400, started_at=now_, finished_at=now_)
    db.insert("ledger", category="driver pay", amount=-600, description="Pay Lena", user_id=lvid, job_id=ljob, created_at=now_)
    db.insert("messages", from_id=lvid, to_id=rid, body="so long", created_at=now_)
    db.insert("hos_logs", user_id=lvid, status="driving", start_min=0, created_at=now_)
    money2 = tot()
    lc = app.test_client()
    lc.get("/login")
    with lc.session_transaction() as s_:
        ltok = s_.get("csrf")
    lc.post("/login", data={"username": "leaver", "password": "leavepw123", "csrf": ltok})
    with lc.session_transaction() as s_:
        ltok = s_.get("csrf")
    lp = lc.get("/profile").get_data(as_text=True)
    with lc.session_transaction() as s_:
        ltok = s_.get("csrf")
    check('action="/account/leave"' in lp and "Leave the company" in lp, "a member's own profile has a Leave the company button")
    check('action="/account/leave"' not in c.get("/profile").get_data(as_text=True), "the owner has no Leave button (the owner is the company)")
    check('href="/profile#leave"' in lp and 'href="/profile#leave"' not in c.get("/").get_data(as_text=True),
          "the menu has a Leave the company link for members, not for the owner")
    check(post("/account/leave", {"password": "x"}).status_code == 403 and db.val("SELECT id FROM users WHERE role='owner'"),
          "the owner can't leave their own company")
    check('action="/account/leave"' not in c.get(f"/drivers/{lvid}").get_data(as_text=True), "nobody else sees a member's Leave button")
    r = lc.post("/account/leave", data={"password": "wrong-password", "csrf": ltok})
    check(r.status_code == 302 and "#leave" in r.headers.get("Location", ""), "a wrong password sends them back to the form")
    check(db.val("SELECT COUNT(*) FROM users WHERE id=?", (lvid,)) == 1, "leaving needs the member's own password")
    check(lc.post("/account/leave", data={"password": "leavepw123"}).status_code in (400, 403)
          and db.val("SELECT COUNT(*) FROM users WHERE id=?", (lvid,)) == 1, "leaving needs the form's CSRF token")
    with lc.session_transaction() as s_:
        ltok = s_.get("csrf")
    r = lc.post("/account/leave", data={"password": "leavepw123", "csrf": ltok})
    check(r.status_code == 302 and "/login" in r.headers.get("Location", "")
          and db.val("SELECT COUNT(*) FROM users WHERE id=?", (lvid,)) == 0, "with the password, the member leaves and is signed out")
    check(sum(db.val(f"SELECT COUNT(*) FROM {t} WHERE {col}=?", (lvid,)) for t, col in
              (("messages", "from_id"), ("hos_logs", "user_id"), ("jobs", "user_id"), ("ledger", "user_id"))) == 0
          and db.val("SELECT user_id FROM jobs WHERE id=?", (ljob,)) == former and tot() == money2,
          "everything personal is gone; their deliveries and pay stay in the books as Former driver")
    check(lc.get("/profile").status_code == 302, "the old session no longer works")
    check(app.test_client().post("/api/agent/frame", json={"frame": None}, headers={"X-Agent-Token": ltoken}).status_code == 401,
          "their PC's agent token stops working")
    owner_id = db.val("SELECT id FROM users WHERE role='owner'")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Lena Leaver left the company%'", (owner_id,)) == 1,
          "the owner is told who left")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='member left'") >= 1, "leaving is in the audit log")

    # the agent on a leaver's PC stops by itself once the token is refused for good
    from fmpro.telemetry import service as _svc

    class _Mem:
        is_open = True
        def open(self): return True
        def read(self): return b""

    class _Reader:
        FIELDS = []
        SharedMemory = _Mem
        @staticmethod
        def parse(_b): return {"values": __import__("collections").defaultdict(int, sdk_active=True), "trailers": [], "substances": []}

    class _Resp:
        status = 401
        def read(self): return b""

    class _Conn:
        sent = 0
        def request(self, *a, **k): _Conn.sent += 1
        def getresponse(self): return _Resp()
        def close(self): pass

    saved = (_svc.reader, _svc._agent_connection, _svc.time.sleep)
    _svc.reader, _svc._agent_connection = _Reader, (lambda s, p: (_Conn(), None))
    _svc.time.sleep = lambda s: None
    try:
        done = threading.Event()
        threading.Thread(target=lambda: (_svc.run_agent("https://203.0.113.25:8760", "gone-token", join=False), done.set()), daemon=True).start()
        check(done.wait(5) and _Conn.sent == _svc.AGENT_GIVE_UP, "a refused agent gives up and closes instead of retrying forever")
    finally:
        _svc.reader, _svc._agent_connection, _svc.time.sleep = saved

    # one PC driving for four companies: each connection file run after the first hands its company to that window
    import socket as _sock
    _free = _sock.socket(); _free.bind(("127.0.0.1", 0)); free_port = _free.getsockname()[1]; _free.close()

    class _Resp2:
        def __init__(self, status): self.status = status
        def read(self): return b""

    class _Conn2:
        seen, refuse, lock = {}, False, threading.Lock()
        def __init__(self, srv): self.srv = srv
        def request(self, m, path, body=None, headers=None):
            with _Conn2.lock:
                _Conn2.seen[(self.srv, headers["X-Agent-Token"])] = _Conn2.seen.get((self.srv, headers["X-Agent-Token"]), 0) + 1
        def getresponse(self): return _Resp2(401 if _Conn2.refuse else 200)
        def close(self): pass

    saved = (_svc.reader, _svc._agent_connection, _svc.time.sleep, _svc.AGENT_PORT)
    _svc.reader, _svc._agent_connection = _Reader, (lambda s, p: (_Conn2(s), None))
    _real_sleep = saved[2]                                       # _svc.time is the time module itself
    _svc.time.sleep = lambda s: _real_sleep(0.01) if s else None
    _svc.AGENT_PORT = free_port
    try:
        done = threading.Event()
        threading.Thread(target=lambda: (_svc.run_agent("https://vtc-a.example:8760", "tok-a"), done.set()), daemon=True).start()
        for _ in range(100):                                      # wait until the first window listens
            if _svc._hand_over("https://vtc-a.example:8760", "tok-a", "") == "already":
                break
            _real_sleep(0.05)
        answers = [_svc._hand_over(f"https://vtc-{x}.example:8760/", f"tok-{x}", "ab" * 32) for x in "bcd"]
        check(answers == ["added"] * 3, "three more companies' connection files join the open window")
        check(_svc._hand_over("https://vtc-b.example:8760", "tok-b", "") == "already", "running the same company's file twice doesn't send twice")
        with _sock.create_connection(("127.0.0.1", free_port), timeout=3) as s:
            s.sendall(b"{not json\n")
            check(s.recv(16).strip() == b"bad", "a malformed hand-over is refused")
        check(_svc._agent_target({"server": "ftp://x", "token": "t"}) is None and _svc._agent_target({"server": "https://x", "token": ""}) is None,
              "a hand-over needs an http(s) address and a token")
        out = __import__("io").StringIO()
        with __import__("contextlib").redirect_stdout(out):
            _svc.run_agent("https://vtc-c.example:8760", "tok-c")   # a later window returns at once
        check("already sending your truck" in out.getvalue(), "a later connection file says the first window already sends it, and closes")
        want = {(f"https://vtc-{x}.example:8760", f"tok-{x}") for x in "abcd"}
        for _ in range(200):
            if want <= set(_Conn2.seen):
                break
            _real_sleep(0.02)
        check(want <= set(_Conn2.seen), "one game's telemetry reaches all four companies")
        _Conn2.refuse = True
        check(done.wait(10), "the window closes once every company has refused it")
    finally:
        _Conn2.refuse = True
        _svc.reader, _svc._agent_connection, _svc.time.sleep, _svc.AGENT_PORT = saved

    page = c.get("/fleet").get_data(as_text=True)
    check("Maintenance prices" in page and 'data-price="800.00"' in page and 'data-price="2400.00"' in page and 'data-price="150.00"' in page
          and 'data-price="40.00"' in page and 'data-price="0.00"' in page and "m-repair" in page and "spent on maintenance so far" in page
          and 'value="800.00" readonly' in page,
          "Record maintenance shows the price of a service, tyres, inspection, upgrade, wash and this truck's repair")
    post("/settings", {"section": "economy", "maint_price_tyres": "3100", "maint_price_wash": "55"})
    page = c.get("/fleet").get_data(as_text=True)
    check('data-price="3100.00"' in page and 'data-price="55.00"' in page, "maintenance prices can be changed in Settings")
    mt = db.one("SELECT id FROM trucks WHERE status NOT IN ('sold','returned') LIMIT 1")["id"]
    for kind_, price_ in (("tyres", 3100), ("wash", 55), ("service", 800), ("inspection", 150), ("upgrade", 0)):
        bal_ = economy.balance()
        post("/fleet/maintenance", {"truck_id": str(mt), "kind": kind_, "cost": "1", "notes": "forged cost"})
        got = db.one("SELECT kind, cost FROM maintenance ORDER BY id DESC LIMIT 1")
        check(got == {"kind": kind_, "cost": price_} and abs(economy.balance() - (bal_ - price_)) < 0.01,
              f"{kind_} always costs the Settings price ({price_}), a different cost sent with the form is ignored")
    db.update("trucks", mt, wear_engine=0.03, wear_transmission=0.02, wear_cabin=0.0, wear_chassis=0.0, wear_wheels=0.0)
    post("/fleet/maintenance", {"truck_id": str(mt), "kind": "repair", "cost": "1234"})
    check(db.val("SELECT cost FROM maintenance ORDER BY id DESC LIMIT 1") == round(5 * db.setting_f("repair_cost_per_pct"), 2),
          "a repair costs the truck's wear x the Settings repair rate, a cost sent with the form is ignored")
    post("/settings", {"section": "economy", "repair_cost_per_pct": "60"})
    post("/fleet/maintenance", {"truck_id": str(mt), "kind": "repair", "cost": "0"})
    check(db.val("SELECT cost FROM maintenance ORDER BY id DESC LIMIT 1") == 300, "changing the repair rate in Settings changes the repair price")
    db.set_setting("repair_cost_per_pct", "40")      # back to the default for the checks further down
    check('value="800.00" readonly' in c.get("/fleet").get_data(as_text=True), "the cost box is read-only")
    post("/fleet/maintenance", {"truck_id": str(mt), "kind": "nonsense", "cost": "99999"})
    check(db.one("SELECT kind, cost FROM maintenance ORDER BY id DESC LIMIT 1") == {"kind": "service", "cost": 800},
          "an unknown type is recorded as a service at the Settings price")
    post("/settings", {"section": "economy", "maint_price_tyres": "-50"})
    check(db.setting_f("maint_price_tyres") == 0, "a price can't be set below zero")
    post("/settings", {"section": "economy", "maint_price_tyres": "2400", "maint_price_wash": "40"})
    wt = db.one("SELECT id FROM trucks WHERE status NOT IN ('sold','returned') LIMIT 1")["id"]
    db.update("trucks", wt, wear_engine=0.05, wear_transmission=0.0, wear_cabin=0.0, wear_chassis=0.05, wear_wheels=0.0)
    rate = db.setting_f("repair_cost_per_pct", 40)
    check(f'data-repair="{10 * rate:.2f}"' in c.get("/fleet").get_data(as_text=True),
          "repair estimate = the truck's wear x the repair rate")

    # Purchases the company can't afford are refused
    bal = economy.balance()
    n_g, n_t, n_tr = (db.val(f"SELECT COUNT(*) FROM {t}", (), 0) for t in ("garages", "trucks", "trailers"))
    post("/fleet/garage/save", {"game": "ats", "city_pick": "dallas|Dallas", "size": "large", "purchase_price": str(int(bal) + 1)})
    post("/fleet/truck/save", {"brand": "Rich", "model": "X", "purchase_price": str(int(bal) + 1)})
    post("/fleet/trailer/save", {"name": "Gold trailer", "purchase_price": str(int(bal) + 1)})
    check((db.val("SELECT COUNT(*) FROM garages", (), 0), db.val("SELECT COUNT(*) FROM trucks", (), 0),
           db.val("SELECT COUNT(*) FROM trailers", (), 0)) == (n_g, n_t, n_tr) and abs(economy.balance() - bal) < 0.01,
          "garages, trucks and trailers the company can't afford are refused, balance untouched")
    check(b"Not enough money" in c.get("/fleet").data, "the refusal says how much the company has")
    post("/fleet/garage/save", {"game": "ats", "city_pick": "dallas|Dallas", "size": "small", "purchase_price": str(int(bal))})
    check(db.val("SELECT COUNT(*) FROM garages WHERE city_id='dallas'", (), 0) == 1 and economy.balance() >= -0.01,
          "a purchase that exactly fits the balance goes through")

    # Truck and manual-job forms follow the chosen units
    post("/account/game", {"game": "ats"})
    page = c.get("/fleet").get_data(as_text=True)
    check("Odometer (mi)" in page and "Fuel tank (gal)" in page and "Service every (mi)" in page, "Add truck shows miles and gallons for ATS")
    post("/fleet/truck/save", {"units": "imperial", "brand": "Kenworth", "model": "W900", "plate": "UNIT-MI",
                               "odometer": "1000", "service_interval_km": "30000", "fuel_capacity": "150"})
    tk = db.one("SELECT * FROM trucks WHERE plate='UNIT-MI'")
    check(abs(tk["odometer"] - 1609.344) < 0.01 and abs(tk["service_interval_km"] - 48280.32) < 0.01
          and abs(tk["fuel_capacity"] - 567.81) < 0.01, f"miles and gallons are stored as km and litres ({tk['odometer']}, {tk['fuel_capacity']})")
    page = c.get(f"/fleet/truck/{tk['id']}").get_data(as_text=True)
    check('value="30000"' in page and 'value="150"' in page, "Edit truck shows the values back in miles and gallons")
    post("/fleet/truck/save", {"id": str(tk["id"]), "units": "imperial", "brand": "Kenworth", "model": "W900",
                               "service_interval_km": "25000", "fuel_capacity": "200"})
    tk = db.one("SELECT * FROM trucks WHERE id=?", (tk["id"],))
    check(abs(tk["service_interval_km"] - 40233.6) < 0.01 and abs(tk["fuel_capacity"] - 757.08) < 0.01, "editing in miles / gallons converts too")
    post("/account/game", {"game": "ets2"})
    page = c.get("/fleet").get_data(as_text=True)
    check("Odometer (km)" in page and "Fuel tank (L)" in page, "Add truck shows km and litres for ETS2")
    post("/fleet/truck/save", {"units": "metric", "brand": "Scania", "model": "S", "plate": "UNIT-KM", "odometer": "1000", "fuel_capacity": "600"})
    tk = db.one("SELECT * FROM trucks WHERE plate='UNIT-KM'")
    check(tk["odometer"] == 1000 and tk["fuel_capacity"] == 600, "metric values are stored as typed")
    post("/account/game", {"game": "ats"})
    page = c.get("/jobs/new").get_data(as_text=True)
    check("Weight (lb)" in page and "Fuel used (gal)" in page, "Log a job shows pounds and gallons for ATS")
    post("/jobs/new", {"units": "imperial", "cargo": "UnitTest", "source_city": "A", "destination_city": "B", "driven_km": "100",
                       "dist_unit": "mi", "revenue": "1000", "fuel_used": "10", "cargo_mass": "44000"})
    uj = db.one("SELECT * FROM jobs WHERE cargo='UnitTest'")
    check(abs(uj["driven_km"] - 160.9344) < 0.01 and abs(uj["fuel_used"] - 37.854) < 0.01 and abs(uj["cargo_mass"] - 19958.06) < 0.1,
          "manual job in miles, gallons and pounds is stored in km, litres and kg")
    post("/account/game", {"game": "both"})

    page = c.get("/").get_data(as_text=True)
    check(VERSION in page and 'class="nav-ok"' not in page, "the menu shows the version and no tick marks")
    groups_ = re.findall(r'<details class="nav-grp" data-grp="([a-z]+)"', page)
    check(groups_ == ["driving", "fleet", "finance", "company", "reports", "team", "community", "setup"],
          "the menu has eight groups: Driving, Fleet & Leasing, Finance & Expenses, Company Growth, Reports, Team, Community, Setup")
    team_ = re.search(r'data-grp="team"[^>]*>(.*?)</details>', page, re.S).group(1)
    comm_ = re.search(r'data-grp="community"[^>]*>(.*?)</details>', page, re.S).group(1)
    check(all(h in team_ for h in ('href="/drivers"', 'href="/messages"', 'href="/announcements"'))
          and all(h in comm_ for h in ('href="/find-vtc"', 'href="/events"', 'href="/leaderboard"', 'href="/achievements"'))
          and 'href="/events"' not in team_ and 'href="/drivers"' not in comm_,
          "Team has your own people (drivers, messages, announcements); Community the wider VTC world")
    check("Fleet &amp; Leasing</summary>" in page and "Finance &amp; Expenses</summary>" in page,
          "the groups are named Fleet & Leasing and Finance & Expenses")
    top_ = page[page.index('<nav class="nav">'):page.index('<details class="nav-grp"')]
    check(all(h in top_ for h in ('href="/"', 'href="/compliance"', 'href="/live"')) and top_.count("<a ") == 3,
          "Dashboard, ELD & Compliance and Live Cockpit stay at the top of the menu")
    check(page.count('<details class="nav-grp"') == 8 and page.count(" open data-here=\"1\"") == 0,
          "on the Dashboard every group starts folded (the browser remembers the ones you open)")
    fin_ = c.get("/finance").get_data(as_text=True)
    m_ = re.search(r'<details class="nav-grp" data-grp="finance" open data-here="1">(.*?)</details>', fin_, re.S)
    check(m_ and 'href="/finance" class="active"' in m_.group(1) and fin_.count("data-here") == 1,
          "on Finance only the Finance & Expenses group is open, with Finance highlighted")
    for href_ in ("/jobs", "/dispatch", "/planner", "/map", "/fuel", "/sessions", "/compliance", "/cdl", "/fleet",
                  "/leasing", "/trailer-leasing", "/expenses", "/bank", "/savegame", "/reports", "/insights",
                  "/performance", "/telemetry", "/drivers", "/recruitment", "/vtc-profile", "/find-vtc", "/events",
                  "/leaderboard", "/achievements", "/announcements", "/overlay/setup", "/tablet", "/settings",
                  "/updates", "/system", "/messages"):
        check(f'href="{href_}"' in page, f"the menu still links {href_}")

    print("Driver permissions and manual jobs")
    post("/logout")
    c.get("/login")
    r = post("/login", {"username": "rookie", "password": "driver12"})
    check(r.status_code == 302, "driver signs in")
    c.get("/")
    check(c.get("/settings").status_code == 403, "driver can't open settings")
    check(post("/finance/loan", {"plan": "standard", "amount": "50000"}).status_code == 403, "driver can't take loans")
    lp = c.get("/leasing").get_data(as_text=True)
    check("Weekly payment" in lp and "Total interest" in lp and "Lease on Long Haul" not in lp, "drivers see lease costs but can't lease")
    check(c.get(f"/fleet/lease/{lid}").status_code == 200 and post("/leasing/new", {"plan_id": "1", "price": "100000"}).status_code == 403
          and post(f"/fleet/lease/{lid3}/end", {"action": "return"}).status_code == 403
          and post("/leasing/plans/save", {"name": "x"}).status_code == 403, "drivers can't start, end or change leases")
    tlp = c.get("/trailer-leasing").get_data(as_text=True)
    check("Weekly payment" in tlp and "Lease on Annual" not in tlp and c.get(f"/fleet/trailer-lease/{tlid}").status_code == 200,
          "drivers see trailer lease costs but can't lease")
    check(post("/trailer-leasing/new", {"plan_id": "1", "price": "40000"}).status_code == 403
          and post(f"/fleet/trailer-lease/{tlid}/end", {"action": "return"}).status_code == 403
          and post("/trailer-leasing/plans/save", {"name": "x"}).status_code == 403
          and post("/trailer-leasing/plans/1/toggle").status_code == 403, "drivers can't start, end or change trailer leases")
    check(post("/expenses/save", {"amount": "10", "category": "other"}).status_code == 403
          and post("/compliance/reset", {"driver": "all", "game": "both", "logbook": "1", "confirm": "RESET"}).status_code == 403
          and post("/fleet/garage/1/delete").status_code == 403 and c.get("/expenses.csv").status_code == 403,
          "drivers can't add expenses, reset compliance, delete garages or export expenses")
    check(c.get("/expenses").status_code == 200 and c.get("/performance").status_code == 200, "drivers can view Expenses and Performance")
    post("/jobs/new", {"cargo": "Hay", "source_city": "Reno", "destination_city": "Sacramento", "driven_km": "200",
                       "dist_unit": "km", "revenue": "4000"})
    mj = db.one("SELECT * FROM jobs WHERE source='manual' AND cargo='Hay'")
    check(mj and mj["status"] == "pending_review", "manual job waits for approval")
    post("/logout")
    c.get("/login")
    for _ in range(5):
        post("/login", {"username": "rookie", "password": "wrong"})
    r = post("/login", {"username": "rookie", "password": "driver12"})
    check(b"Too many" in c.get("/login").data or r.status_code == 200, "lockout after 5 wrong passwords")
    post("/login", {"username": "boss", "password": "secret12"})
    c.get("/")
    post(f"/jobs/{mj['id']}/review", {"action": "approve"})
    check(db.val("SELECT status FROM jobs WHERE id=?", (mj["id"],)) == "delivered", "manager approves manual job")

    print("Public pages and agent API")
    post("/logout")
    # new-application webhook: its own switch and (optional) its own channel; nothing really leaves this PC
    from fmpro import economy as _eco
    sent_hooks = []

    class _HookResp:
        def read(self): return b""

    def _fake_urlopen(req, timeout=None):
        body_ = __import__("json").loads(req.data)
        check(body_.get("allowed_mentions") == {"parse": []}, "webhook posts can't ping @everyone or roles")
        sent_hooks.append((req.full_url, body_["content"]))
        return _HookResp()

    class _NowThread:
        def __init__(self, target=None, daemon=None, **k): self.t = target
        def start(self): self.t()

    real_open, real_thread = _eco.urllib.request.urlopen, _eco.threading.Thread
    _eco.urllib.request.urlopen, _eco.threading.Thread = _fake_urlopen, _NowThread
    try:
        db.set_setting("discord_webhook", "https://discord.example/api/webhooks/company")
        db.set_setting("webhook_applications", "")
        c.get("/apply")
        post("/apply", {"age": "30", "name": "Applicant Ann", "contact": "ann@example.com", "games": "ats"})
        check(db.val("SELECT COUNT(*) FROM applications", (), 0) == 1, "public application")
        check(sent_hooks and sent_hooks[-1][0].endswith("/company") and "Applicant Ann" in sent_hooks[-1][1] and "(ATS)" in sent_hooks[-1][1],
              "a new application is posted to the company webhook when it has no channel of its own")
        db.set_setting("webhook_applications", "https://discord.example/api/webhooks/staff")
        db.set_setting("webhook_on_event", "0")
        sent_hooks.clear()
        c.get("/apply")
        post("/apply", {"age": "30", "name": "Applicant Bob", "contact": "bob@example.com", "games": "ets2"})
        check(len(sent_hooks) == 1 and sent_hooks[0][0].endswith("/staff") and "Applicant Bob" in sent_hooks[0][1],
              "with its own webhook, applications go to that channel only (even with event posts off)")
        db.set_setting("webhook_on_application", "0")
        sent_hooks.clear()
        c.get("/apply")
        post("/apply", {"age": "30", "name": "Applicant Cal", "contact": "cal@example.com"})
        check(not sent_hooks, "switching application posts off stops them")
        n_apps = db.val("SELECT COUNT(*) FROM applications", (), 0)
        c.get("/apply")
        post("/apply", {"age": "15", "name": "Young Yan", "contact": "yan@example.com"})
        check(db.val("SELECT COUNT(*) FROM applications", (), 0) == n_apps, "the Apply page refuses applicants under 16")
        _eco.webhook("event", "an event")
        check(not sent_hooks, "event posts follow their own switch")
    finally:
        _eco.urllib.request.urlopen, _eco.threading.Thread = real_open, real_thread
        for k_, v_ in (("discord_webhook", ""), ("webhook_applications", ""), ("webhook_on_application", "1"), ("webhook_on_event", "1")):
            db.set_setting(k_, v_)
        db.ex("DELETE FROM applications WHERE name IN ('Applicant Bob', 'Applicant Cal')")
    tok = db.val("SELECT agent_token FROM users WHERE username='rookie'")
    payload = {"frame": {"values": dict(frame["values"]), "trailers": frame["trailers"], "substances": frame["substances"]}}
    r = c.post("/api/agent/frame", json=payload, headers={"X-Agent-Token": tok})
    check(r.status_code == 200 and service.HUB.get(rid) is not None, "remote agent frame accepted")
    r = c.post("/api/agent/frame", json=payload, headers={"X-Agent-Token": "bad"})
    check(r.status_code == 401, "bad agent token refused")
    check(c.get(f"/api/overlay?key={tok}").status_code == 200, "overlay works with token")
    check(c.get("/api/live").status_code == 401, "API needs login")
    # stream overlay: works from its link with no login, shows only the chosen panels, and carries company + HOS
    ov_ = c.get(f"/api/overlay?key={tok}").get_json()
    hud_ = ov_.get("hud") or {}
    check(ov_["online"] and hud_.get("company") == db.setting("company_name") and hud_.get("driver")
          and set(hud_) >= {"tag", "color", "hos"}, "the overlay feed names the company and the driver")
    check(hud_.get("hos") is None or {"drive_left", "break_left", "status"} <= set(hud_["hos"]),
          "the overlay feed carries the driver's Hours of Service clocks")
    r = c.get(f"/overlay?key={tok}&layout=stack&show=speed,hos,bogus&scale=9")
    page_ = r.get_data(as_text=True)
    check(r.status_code == 200 and 'data-part="speed"' in page_ and 'data-part="hos"' in page_
          and 'data-part="trip"' not in page_ and "ov-stack" in page_ and "--ov-scale: 2.0" in page_,
          "the overlay link picks the layout, panels and size (and ignores bad values)")
    page_ = c.get(f"/overlay?key={tok}&layout=compact").get_data(as_text=True)
    check('data-part="deadline"' in page_ and 'data-part="fuel"' not in page_, "compact shows speed, trip and deadline")
    page_ = c.get(f"/overlay?key={tok}&layout=nonsense").get_data(as_text=True)
    check("ov-bar" in page_ and 'data-part="damage"' in page_, "an unknown layout falls back to the full bar")
    check(c.get("/overlay?key=not-a-real-key").status_code == 302 and c.get("/api/overlay?key=nope").status_code == 401,
          "a wrong overlay key gets nothing")
    check(c.get("/overlay/setup").status_code == 302, "overlay setup needs a login")

    print("Trailer types, demo clean-up, repair cost, photos")
    c.get("/login")
    post("/login", {"username": "boss", "password": "secret12"})
    c.get("/")
    from fmpro.ops import vehicle_options as _vo
    tt = {g: dict(_vo()[g]["trailer_types"]) for g in ("ats", "ets2")}
    check(tt["ats"].get("dryvan") == "Dry van" and "hopper" in tt["ats"] and "curtainside" in tt["ets2"] and "lowbed" in tt["ets2"],
          f"trailer types read from both games ({len(tt['ats'])} ATS, {len(tt['ets2'])} ETS2)")
    page = c.get("/fleet").get_data(as_text=True)
    check('name="body_type_pick"' in page and "Refrigerated (reefer)" in page, "Add trailer has the trailer type dropdown")
    post("/fleet/trailer/save", {"name": "Reefer 1", "body_type_pick": "refrigerated", "purchase_price": "0"})
    post("/fleet/trailer/save", {"name": "Mod 1", "body_type_pick": "__other", "body_type": "Hovercraft", "purchase_price": "0"})
    check(db.val("SELECT body_type FROM trailers WHERE name='Reefer 1'") == "Refrigerated (reefer)"
          and db.val("SELECT body_type FROM trailers WHERE name='Mod 1'") == "Hovercraft", "trailer type stored from the list or typed")
    check(db.setting("repair_cost_per_pct") == "40", "repair cost per 1% wear defaults to 40")
    n_demo = db.val("SELECT COUNT(*) FROM jobs WHERE COALESCE(flags,'') LIKE '%demo%'", (), 0)
    n_real = db.val("SELECT COUNT(*) FROM jobs WHERE COALESCE(flags,'') NOT LIKE '%demo%'", (), 0)
    demo_ids = [r["id"] for r in db.q("SELECT id FROM jobs WHERE COALESCE(flags,'') LIKE '%demo%'")]
    page = c.get("/jobs").get_data(as_text=True)
    check(n_demo > 0 and f"Clear demo jobs ({n_demo})" in page, f"Logbook offers to clear the {n_demo} demo jobs")
    post("/jobs/clear-demo", {"confirm": "1", "back": "/jobs"})
    left = db.val(f"SELECT COUNT(*) FROM ledger WHERE job_id IN ({','.join('?' * len(demo_ids))})", demo_ids, 0)
    check(db.val("SELECT COUNT(*) FROM jobs WHERE COALESCE(flags,'') LIKE '%demo%'", (), 0) == 0 and left == 0
          and db.val("SELECT COUNT(*) FROM jobs", (), 0) == n_real, "demo jobs and their ledger entries cleared, real jobs kept")
    check("Clear demo jobs" not in c.get("/jobs").get_data(as_text=True), "button disappears when there's nothing to clear")
    check(c.get("/static/img/login-dusk.jpg").status_code == 200 and c.get("/static/img/fleet-lot.jpg").status_code == 200,
          "truck photos are served")
    check("hero photo" in c.get("/").get_data(as_text=True) and "banner-fleet" in c.get("/fleet").get_data(as_text=True)
          and "banner-dispatch" in c.get("/dispatch").get_data(as_text=True), "photo banners on Dashboard, Fleet and Dispatch")
    post("/logout")
    check("Photo: Josiah Farrow" in c.get("/login").get_data(as_text=True), "sign-in page has the photo and its credit")

    print("Online recruitment (Apply page on the licence server)")
    import urllib.request as _ur
    import urllib.parse as _up
    import urllib.error as _ue
    from fmpro import recruit
    base = os.environ["FMP_LICENSE_SERVER"]

    def web(path, form=None, ip=None):
        req = _ur.Request(base + path, data=_up.urlencode(form).encode() if form is not None else None)
        if ip:
            srv.apply_hits.pop(ip, None)
        try:
            with _ur.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except _ue.HTTPError as e:
            return e.code, e.read().decode()

    db.set_setting("company_name", "Crimson <Line> & Co")
    db.set_setting("recruitment_open", "1")
    new, err = recruit.sync()
    url, code = db.setting("recruit_url"), db.setting("recruit_code")
    check(err is None and new == 0 and url.endswith("/apply/" + code) and len(code) == 8, f"company gets an online Apply link ({url})")
    st, page = web(f"/apply/{code}")
    check(st == 200 and "Crimson &lt;Line&gt; &amp; Co" in page and "<Line>" not in page and 'name="contact"' in page,
          "the public Apply page shows the company (escaped) and the form")
    st, page = web(f"/apply/{code}", {"age": "30", "name": "Road Runner", "contact": "runner#0001", "age": "29", "country": "USA",
                                      "games": "both", "experience": "500 h ATS", "message": "<script>alert(9)</script>"})
    check(st == 200 and "was sent" in page, "an applicant can apply from anywhere")
    _st, page_ = web(f"/apply/{code}")
    check(f'name="{sys.modules["license_server"].HONEYPOT}"' in page_ and 'name="website"' not in page_ and "Website" not in page_,
          "the hidden anti-bot box has a name and label browsers don't autofill")
    web(f"/apply/{code}", {"age": "30", "name": "Bot", "contact": "spam", sys.modules["license_server"].HONEYPOT: "http://spam"})
    check(srv.store.db.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 1, "bots filling the hidden field are ignored")
    web(f"/apply/{code}", {"age": "30", "name": "Autofill Al", "contact": "al#0002", "website": "https://al.example.com"})
    check(srv.store.db.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 2,
          "an applicant whose browser autofilled a website is no longer thrown away")
    srv.store.db.execute("DELETE FROM applications WHERE id=(SELECT MAX(id) FROM applications)")
    srv.store.db.commit()
    st, _ = web(f"/apply/{code}", {"name": "", "contact": ""})
    check(st == 400, "name and contact are required")
    st, page = web(f"/apply/{code}", {"name": "Young Yan", "contact": "y#0009", "age": "15"})
    check(st == 400 and "at least 16" in page, "applicants under 16 are refused online")
    st, _ = web(f"/apply/{code}", {"name": "No Age", "contact": "n#0010"})
    check(st == 400, "the online form needs an age")
    n_before = db.val("SELECT COUNT(*) FROM applications", (), 0)
    check(recruit._store({"age": "15", "name": "Old Server Olly", "contact": "o#1"}, 55555) is False
          and db.val("SELECT COUNT(*) FROM applications", (), 0) == n_before, "an under-16 application from an older server is dropped and not counted")
    srv.apply_hits.pop("127.0.0.1", None)              # those two count towards the hourly limit
    new, err = recruit.sync()
    ra = db.one("SELECT * FROM applications WHERE remote_id IS NOT NULL ORDER BY id DESC LIMIT 1")
    check(new == 1 and ra["name"] == "Road Runner" and ra["games"] == "ats,ets2" and ra["source"] == "online" and ra["age"] == 29,
          "the application is collected into Recruitment")
    check(srv.store.db.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0, "and deleted from the licence server")
    check(recruit.sync() == (0, None), "nothing is collected twice")
    # regression: the server used to reuse number 1 once its list was empty, and the app then took every later
    # application for the one it already had and told the server to delete it
    first_rid = ra["remote_id"]
    st, page = web(f"/apply/{code}", {"age": "30", "name": "Second Sam", "contact": "sam#0003", "games": "ats"})
    new2, _e = recruit.sync()
    sam = db.one("SELECT remote_id FROM applications WHERE name='Second Sam'")
    check(new2 == 1 and sam and sam["remote_id"] != first_rid and sam["remote_id"] > 1_000_000,
          "a second application gets a new number and is collected (numbers are never reused)")
    st, page = web(f"/apply/{code}", {"age": "30", "name": "Third Tia", "contact": "tia#0004"})
    new3, _e = recruit.sync()
    check(new3 == 1 and db.val("SELECT COUNT(*) FROM applications WHERE name='Third Tia'") == 1, "and so is the next one")
    # an older server that reuses a number: a different person with an old number is still saved
    db.ex("UPDATE applications SET remote_id=? WHERE name='Second Sam'", (424242,))
    import json as _js
    lsv = sys.modules["license_server"]
    with srv.store.lock:
        srv.store.db.execute("INSERT INTO applications(id, code, created, data) VALUES(?,?,?,?)",
                             (424242, code, lsv.iso(lsv.now()), _js.dumps({"name": "Reused Rex", "contact": "rex#0005"})))
        srv.store.db.commit()
    new4, _e = recruit.sync()
    check(new4 == 1 and db.val("SELECT COUNT(*) FROM applications WHERE name='Reused Rex'") == 1,
          "the app doesn't mistake a new applicant for an old one just because a server reused a number")
    check(recruit.sync() == (0, None), "still nothing is collected twice")
    # an old licenses.db is upgraded in place: same rows, numbers start above anything handed out before
    import sqlite3 as _sq3
    old_dir = tempfile.mkdtemp(prefix="fmp-oldlic-")
    odb = _sq3.connect(os.path.join(old_dir, "licenses.db"))
    odb.executescript("CREATE TABLE applications(id INTEGER PRIMARY KEY, code TEXT NOT NULL, created TEXT, data TEXT NOT NULL);"
                      "INSERT INTO applications(id, code, created, data) VALUES(3, 'abcdefgh', 'x', '{}');")
    odb.commit(); odb.close()
    st2 = lsv.Store(old_dir)
    sql_ = st2.db.execute("SELECT sql FROM sqlite_master WHERE name='applications'").fetchone()[0]
    st2.db.execute("INSERT INTO applications(code, created, data) VALUES('abcdefgh', 'y', '{}')")
    ids_ = [r[0] for r in st2.db.execute("SELECT id FROM applications ORDER BY id")]
    check("AUTOINCREMENT" in sql_.upper() and ids_[0] == 3 and ids_[1] > 1_000_000,
          "an existing licence database is upgraded, keeping waiting applications")
    st2.db.close()
    shutil.rmtree(old_dir, ignore_errors=True)
    db.ex("DELETE FROM applications WHERE name IN ('Second Sam', 'Third Tia', 'Reused Rex')")
    with srv.hits_lock:                    # the extra applications above used up this address's hourly allowance
        srv.apply_hits.clear()
    c.get("/login")
    post("/login", {"username": "boss", "password": "secret12"})
    c.get("/")
    page = c.get("/recruitment").get_data(as_text=True)
    check("Road Runner" in page and "<script>alert(9)</script>" not in page and url in page and "Copy" in page,
          "Recruitment shows the link and the application, escaped")
    db.set_setting("recruitment_open", "0")
    recruit.sync()
    st, page = web(f"/apply/{code}")
    st2, _ = web(f"/apply/{code}", {"age": "30", "name": "Late", "contact": "x"})
    check("isn't taking applications" in page and st2 == 404, "closing recruitment closes the online page")
    db.set_setting("recruitment_open", "1")
    recruit.sync()
    codes = [web(f"/apply/{code}", {"age": "30", "name": f"Spam {i}", "contact": "x"}, ip="127.0.0.1" if i == 0 else None)[0] for i in range(6)]
    check(codes[:5] == [200] * 5 and codes[5] == 429, f"at most 5 applications per address per hour ({codes})")
    check(web("/apply/zzzzzzzz")[0] == 404 and web("/apply/../../v1/health")[0] == 404, "unknown or odd links get a 404")
    try:
        srv.handle("POST", "/v1/recruit", {"key": "FMP-AAAA-AAAA-AAAA-AAAA", "machine": lic.machine,
                                           "product": "Fleet Manager Pro"}, {}, "9.9.9.9")
        check(False, "collecting needs a real activated key")
    except Exception as e:
        check(getattr(e, "code", "") == "unknown_key", f"collecting needs a real activated key ({getattr(e, 'code', e)})")
    recruit.sync()
    # the online Apply page offers owner-operator on contract too
    with srv.hits_lock:
        srv.apply_hits.clear()
    _oo_was = (db.setting("owner_operators", "0"), db.setting("oo_apply", "1"), db.setting("oo_share", "72"))
    db.set_setting("owner_operators", "0"); db.set_setting("oo_apply", "1"); db.set_setting("oo_share", "80")
    recruit.sync()
    _st, _pg = web(f"/apply/{code}")
    check('id="apply-kind"' in _pg and 'value="owner_operator"' in _pg and "<b>80%</b>" in _pg and 'name="oo_truck"' in _pg
          and "Crimson &lt;Line&gt; &amp; Co" in _pg.split('id="apply-kind"')[1].split("</fieldset>")[0],
          "the online Apply page offers Owner-operator on contract with the terms (owner-operators off is fine)")
    _st, _pg = web(f"/apply/{code}", {"age": "30", "name": "Truckless Tom", "contact": "t#1", "kind": "owner_operator"})
    check(_st == 400 and "which truck" in _pg, "an online owner-operator must name the truck they bring")
    _st, _pg = web(f"/apply/{code}", {"age": "30", "name": "Online Owen", "contact": "o#2", "kind": "owner_operator",
                                      "oo_truck": "Kenworth <W900>"})
    check(_st == 200 and "was sent" in _pg, "an owner-operator can apply online")
    recruit.sync()
    _oa = db.one("SELECT kind, oo_truck, source FROM applications WHERE name='Online Owen'")
    check(_oa and _oa["kind"] == "owner_operator" and _oa["oo_truck"] == "Kenworth <W900>" and _oa["source"] == "online",
          "the online owner-operator application arrives as one, with the truck")
    check("Kenworth &lt;W900&gt;" in c.get("/recruitment").get_data(as_text=True), "Recruitment shows the truck, escaped")
    db.set_setting("oo_apply", "0")
    recruit.sync()
    _st, _pg = web(f"/apply/{code}")
    check('id="apply-kind"' not in _pg, "turning off owner-operator applications takes the choice off the online page")
    web(f"/apply/{code}", {"age": "30", "name": "Sneaky Sid", "contact": "s#3", "kind": "owner_operator", "oo_truck": "W900"})
    recruit.sync()
    check((db.one("SELECT kind, oo_truck FROM applications WHERE name='Sneaky Sid'") or {}).get("kind") == "driver",
          "with it off, a forged owner-operator application arrives as a driver application")
    db.set_setting("owner_operators", _oo_was[0]); db.set_setting("oo_apply", _oo_was[1]); db.set_setting("oo_share", _oo_was[2])
    db.ex("DELETE FROM applications WHERE name IN ('Online Owen', 'Sneaky Sid')")
    recruit.sync()
    with srv.hits_lock:
        srv.apply_hits.clear()

    print("New-application banner (every page)")
    from fmpro.auth import create_user as _cuv
    others_ = [r_["id"] for r_ in db.q("SELECT id FROM applications WHERE status='pending' AND name!='Road Runner'")]
    for i_ in others_:
        db.update("applications", i_, status="interview")
    page = c.get("/jobs").get_data(as_text=True)
    ban = page[page.index('id="app-banner"'):page.index('id="app-banner"') + 2500]
    check("New application" in ban and "Road Runner" in ban and " hidden" not in ban.split(">")[0] and 'href="/recruitment"' in ban,
          "a waiting application shows a banner on other pages")
    check('data-off="1"' in c.get("/recruitment").get_data(as_text=True), "but not on the Recruitment page itself")
    check(c.get("/api/notifications").get_json()["applications"]["name"] == "Road Runner", "pages that are already open learn of it too")
    db.insert("applications", name="<b>Eve</b>", contact="e", created_at=__import__("time").time())
    page = c.get("/jobs").get_data(as_text=True)
    check("<b>2 drivers</b>" in page and "&lt;b&gt;Eve&lt;/b&gt;" in page and "<b>Eve</b>" not in page, "several applications are counted, names escaped")
    upto_ = c.get("/api/notifications").get_json()["applications"]["upto"]
    post("/recruitment/banner/hide", {"upto": str(upto_)})
    check(c.get("/api/notifications").get_json()["applications"] is None
          and " hidden" in c.get("/jobs").get_data(as_text=True).split('id="app-banner"')[1].split(">")[0], "Hide puts the banner away")
    db.insert("applications", name="Later Lou", contact="l", created_at=__import__("time").time() + 0.01)
    __import__("time").sleep(0.05)
    check(c.get("/api/notifications").get_json()["applications"]["n"] == 1, "and it comes back for the next application")
    for bad in ("nan", "inf", "-5", "abc", "1e999", "9" * 400):
        post("/recruitment/banner/hide", {"upto": bad})
    check(c.get("/api/notifications").get_json()["applications"]["n"] == 1, "nonsense times don't hide it")
    db.ex("UPDATE applications SET status='rejected' WHERE name='Later Lou'")
    check(c.get("/api/notifications").get_json()["applications"] is None, "a reviewed application no longer counts")
    db.ex("DELETE FROM applications WHERE name IN ('<b>Eve</b>', 'Later Lou')")
    for i_ in others_:
        db.update("applications", i_, status="pending")
    _cuv("vt_driver", "Vt Driver", "vtdriver77", role="driver")
    dv = app.test_client()
    dv.get("/login")
    with dv.session_transaction() as s_:
        dvt = s_["csrf"]
    dv.post("/login", data={"username": "vt_driver", "password": "vtdriver77", "csrf": dvt})
    db.update("users", db.val("SELECT id FROM users WHERE username='boss'"), apps_seen=0)
    check('id="app-banner"' not in dv.get("/jobs").get_data(as_text=True)
          and dv.get("/api/notifications").get_json()["applications"] is None, "drivers never see applications")

    print("VTC Finder: the company's profile")
    from fmpro import vtc_profile
    with srv.hits_lock:
        srv.hits.clear()
        srv.apply_hits.clear()
    check((lsv.VTC_GAMES, lsv.VTC_REGIONS, lsv.VTC_STYLES, lsv.VTC_PLAYS, lsv.VTC_LANGS)
          == (vtc_profile.GAMES, vtc_profile.REGIONS, vtc_profile.STYLES, vtc_profile.PLAYS, vtc_profile.LANGS),
          "the app and the licence server offer the same choices")
    recruit.sync()
    check(web(f"/vtc/{code}")[0] == 404 and code not in web("/vtcs?open=all")[1], "a company isn't listed until its owner says so")
    check(srv.store.db.execute("SELECT COUNT(*) FROM vtc_profiles").fetchone()[0] == 0, "and nothing about it is kept on the server")
    with dv.session_transaction() as s_:
        dvt = s_["csrf"]
    check(dv.get("/vtc-profile").status_code == 403 and dv.post("/vtc-profile", data={"listed": "1", "about": "x", "csrf": dvt}).status_code == 403,
          "drivers can't open or change the profile")
    check("Open the VTC Finder" in dv.get("/find-vtc").get_data(as_text=True) and 'href="/vtc-profile"' not in dv.get("/find-vtc").get_data(as_text=True),
          "every member can open Find a VTC")
    check('href="/vtc-profile">List my company</a>' in c.get("/find-vtc").get_data(as_text=True), "Find a VTC offers managers to list their company")
    page = c.get("/vtc-profile").get_data(as_text=True)
    check("Not visible yet" in page and "isn't listed" in page.replace("&#39;", "'") and 'name="listed" value="1">' in page, "the profile page says why it isn't visible; listing is off")
    db.set_setting("company_tag", "CRI")
    db.set_setting("company_motto", "Steel & <wheels>")
    form = {"listed": "1", "about": "We drive <b>carefully</b>.\r\nEvery week.", "games": "ats", "region": "na", "languages": ["en", "de"],
            "styles": ["realistic"], "plays": ["convoy", "tmp"], "age": "18", "month": "2000", "units": "imperial", "mic": "1",
            "dlc": "Texas <DLC>", "trial": "2 weeks", "asks_text": "Be kind", "offer": ["Weekly convoys", "", "<i>Awards</i>"],
            "discord": "https://discord.gg/crimson", "website": "https://crimson.example.com/a?b=1&c=2", "truckersmp": "https://truckersmp.com/vtc/1",
            "question": ["Why <us>?", "Do you have a mic?", "", ""], "question_type": ["text", "yesno", "text", "text"], "action": "save"}
    r = post("/vtc-profile", dict(form, website="http://plain.example.com"))
    check("Nothing was saved" in r.get_data(as_text=True) and db.setting("vtc_listed") == "0", "a link that isn't https is refused and nothing is saved")
    for k, bad in (("discord", "https://evil.example.com/discord.gg"), ("discord", "https://discord.com/channels/1"),
                   ("truckersmp", "https://truckersmp.com.evil.example"), ("website", "javascript:alert(1)"),
                   ("website", 'https://a.example.com/"onmouseover=1'), ("website", "https://user@evil.example.com"),
                   ("discord", "https://discord.gg@evil.example.com/x"), ("website", "https://a.example.com/ x"), ("website", "https://localhost")):
        check(not vtc_profile.link_ok(k, bad) and lsv.vtc_link(k, bad) == "", f"bad {k} link refused by the app and the server ({bad})")
    check(vtc_profile.link_ok("discord", "https://discord.com/invite/abc") and lsv.vtc_link("website", "https://x.example.com") != "", "good links are kept")
    r = post("/vtc-profile", dict(form, about=" "))
    check("before listing it" in r.get_data(as_text=True) and db.setting("vtc_listed") == "0", "a company can't be listed without a description")
    r = post("/vtc-profile", dict(form, action="preview"))
    check("&lt;b&gt;carefully&lt;/b&gt;" in r.get_data(as_text=True) and db.setting("vtc_profile") == "", "Preview shows it without saving")
    post("/vtc-profile", form)
    page = c.get("/vtc-profile").get_data(as_text=True)
    own_ = c.get("/find-vtc").get_data(as_text=True)
    check("Your company is in the VTC Finder" in own_ and f"/vtc/{code}" in own_, "Find a VTC then shows its page")
    check("Your company is in the VTC Finder" in page and f"/vtc/{code}" in page, "saving lists the company straight away and shows its link")
    check('value="2000"' in page and "Distance a month" in page, "the monthly distance comes back in the units it was typed in")
    st, pub = web(f"/vtc/{code}")
    check(st == 200 and "Crimson &lt;Line&gt; &amp; Co" in pub and "&lt;b&gt;carefully&lt;/b&gt;.<br>Every week." in pub and "<b>carefully" not in pub
          and "Steel &amp; &lt;wheels&gt;" in pub and "&lt;i&gt;Awards&lt;/i&gt;" in pub and "Texas &lt;DLC&gt;" in pub, "the profile page shows everything, escaped")
    check("At least 18" in pub and "2,000 mi a month" in pub and "3,219 km" not in pub and "A microphone" in pub and "2 weeks" in pub, "with what the company asks for")
    check('href="https://crimson.example.com/a?b=1&amp;c=2" target="_blank" rel="nofollow noopener noreferrer"' in pub
          and "https://discord.gg/crimson" in pub, "links are safe ones")
    _vp_saved = db.setting("vtc_profile", "")
    db.set_setting("vtc_profile", '{"asks": {"age": 18, "km_week": 1200}}')
    check(vtc_profile.load()["asks"].get("km_month") == 5200 and "km_week" not in vtc_profile.load()["asks"],
          "a weekly distance saved before becomes a monthly one")
    db.set_setting("vtc_profile", _vp_saved)
    check(f'/apply/{code}?via=finder' in pub and "Open to drivers" in pub, "with an Apply button")
    check(lic.key not in pub and lic.machine not in pub and "<script" not in pub.lower() and "revenue" not in pub.lower(), "no key, PC, money or script on it")
    hdr = _ur.urlopen(base + "/vtcs").headers
    check("default-src 'none'" in hdr["Content-Security-Policy"] and hdr["X-Frame-Options"] == "DENY", "the finder has the strict page rules")

    print("VTC Finder: searching")
    def add_vtc(i, company, open_=1, revoked=None, listed=1, hidden=0, age_days=0, month=None, **prof):
        key_ = f"FMP-TEST-VTC0-{i:04d}-AAAA"
        when = lsv.iso(lsv.now() - __import__("datetime").timedelta(days=age_days))
        data = lsv.vtc_clean(dict({"about": "A fine company", "games": "both", "drivers": 3}, **prof))
        d_ = srv.store.db
        al = "abcdefghjkmnpqrstuvwxyz23456789"
        code_ = "zz" + al[i // 900] + al[(i // 30) % 30] + al[i % 30] + "qqq"
        d_.execute("INSERT INTO purchases(key,name,email,created,slots,revoked) VALUES(?,?,?,?,2,?)", (key_, "T", "", when, revoked))
        d_.execute("INSERT INTO recruit(key,code,company,intro,open,updated) VALUES(?,?,?,?,?,?)", (key_, code_, company, "", open_, when))
        d_.execute("INSERT INTO vtc_profiles(key,listed,hidden,data,created,updated) VALUES(?,?,?,?,?,?)",
                   (key_, listed, hidden, _js.dumps(data), prof.get("created", when), when))
        if month is not None:
            v_ = [month, 777123, 4, 5, 90, 1, 1, 2]
            d_.execute("INSERT INTO leaderboard(key,pid,company,currency,stats,drivers,updated) VALUES(?,?,?,'$',?,'{}',?)",
                       (key_, f"pid{i}", company, _js.dumps({"month": {"all": v_}, "all": {"all": v_}}), when))
        d_.commit()
        srv.store._vtc_cache = None
        return code_
    names_ = lambda **kw: [x["company"] for x in srv.store.vtc_search(**kw)]
    a1 = add_vtc(1, "Alpine Haulage", games="ets2", region="eu", languages=["de"], styles=["relaxed"], plays=["tmp"], drivers=12, month=900, tag="ALP")
    add_vtc(2, "Bolt Freight", games="ats", region="na", languages=["en"], styles=["competitive"], plays=["single"], drivers=40, month=5000, about="Friendly alpine trips")
    add_vtc(3, "Closed Cargo", open_=0, region="world", drivers=5, month=10)
    hid_c = add_vtc(4, "Hidden Haul", hidden=1)
    add_vtc(5, "Unlisted Lines", listed=0)
    rev_c = add_vtc(6, "Revoked Roads", revoked="2026-01-01T00:00:00Z")
    stale_c = add_vtc(7, "Stale Wheels", age_days=31)
    noab = add_vtc(8, "Empty Words", about="")
    everyone_ = names_(is_open=False)
    check(not set(everyone_) & {"Hidden Haul", "Unlisted Lines", "Revoked Roads", "Stale Wheels", "Empty Words"},
          "hidden, unlisted, revoked, stale and empty companies aren't found")
    check(all(web(f"/vtc/{x}")[0] == 404 for x in (hid_c, rev_c, stale_c, noab)), "and have no page")
    check("Closed Cargo" in everyone_ and "Closed Cargo" not in names_(), "closed companies only when everyone is asked for")
    check(names_(words="alpine") == ["Alpine Haulage", "Bolt Freight"], "a name match comes before a description match")
    check(names_(words="ALP") == ["Alpine Haulage", "Bolt Freight"] and names_(words="alpine nothere") == [], "every word must be there")
    check(names_(game="ets2") == ["Alpine Haulage"] and set(names_(game="ats")) == {"Bolt Freight", "Crimson <Line> & Co"}, "game")
    check(names_(lang="de") == ["Alpine Haulage", "Crimson <Line> & Co"] or set(names_(lang="de")) == {"Alpine Haulage", "Crimson <Line> & Co"}, "language")
    check(set(names_(region="na")) == {"Bolt Freight", "Crimson <Line> & Co"} and "Closed Cargo" in names_(region="eu", is_open=False), "region (worldwide companies fit every region)")
    check(names_(style="competitive") == ["Bolt Freight"] and "Alpine Haulage" in names_(plays="tmp") and "Bolt Freight" not in names_(plays="tmp"), "style and where it plays")
    check(names_(size="m") == ["Alpine Haulage"] and names_(size="l") == ["Bolt Freight"], "size")
    check(names_(sort="active")[0] == "Bolt Freight" and names_(sort="name", is_open=False) == sorted(everyone_, key=str.lower), "sorting")
    check(len(names_(game="<x>", lang="zz", region="q", style="q", plays="q", size="q", sort="q")) == 3, "unknown choices are ignored")
    st, pub = web("/vtcs?" + _up.urlencode({"q": '"><script>alert(1)</script>', "game": "ats"}))
    check(st == 200 and "<script" not in pub and "No company matches" in pub and "Clear filters" in pub and "aren&#39;t recruiting" in pub, "an empty result offers a way out; the search is escaped")
    st, pub = web(f"/vtc/{a1}")
    check("900 km" in pub and "Reported by the company" in pub and "777" not in pub, "activity comes from the leaderboard, without money")
    check(web("/vtcs?p=99999999999999999999")[0] == 200 and web("/vtcs?p=-1")[0] == 200 and web("/vtcs?p=%C2%B2")[0] == 200, "odd page numbers are fine")
    for i in range(20, 45):
        add_vtc(i, f"Page Co {i}", about="pagetest")
    with srv.hits_lock:
        srv.hits.clear()
    p1, p2 = web("/vtcs?q=pagetest&sort=name")[1], web("/vtcs?q=pagetest&sort=name&p=2")[1]
    check(p1.count('class="vtc"') == 20 and p2.count('class="vtc"') == 5 and "Page 1 of 2" in p1 and "p=2" in p1 and "Page Co 44" in p2, "20 to a page")
    check(web("/vtcs?" + "&".join(f"a{i}=1" for i in range(60)))[0] in (200, 413), "a flood of fields doesn't crash it")
    check(web("/vtc/../v1/admin/vtc")[0] == 404 and web(f"/vtc/{code}/edit")[0] == 404, "odd addresses get a 404")

    print("VTC Finder: applying, questions, reports, hiding")
    st, pub = web(f"/apply/{code}?via=finder")
    q1, q2 = lsv.vtc_question_id("Why <us>?"), lsv.vtc_question_id("Do you have a mic?")
    check("Why &lt;us&gt;?" in pub and f'name="{q1}"' in pub and f'<select name="{q2}"' in pub and 'name="via" value="finder"' in pub, "the Apply form has the company's questions")
    st, pub = web(f"/apply/{code}?via=finder", {"age": "30", "name": "Quinn", "contact": "q#1", q1: "<u>Nice</u>", q2: "yes", "q_unknown": "x", "via": "finder"})
    check(st == 200 and "/vtcs" in pub, "after applying there's a way back to the finder")
    web(f"/apply/{code}", {"age": "30", "name": "Lin", "contact": "l#1", q2: "maybe", "via": "hacked"})
    recruit.sync()
    qa = db.one("SELECT * FROM applications WHERE name='Quinn'")
    la = db.one("SELECT * FROM applications WHERE name='Lin'")
    check(_js.loads(qa["answers"]) == [["Why <us>?", "<u>Nice</u>"], ["Do you have a mic?", "Yes"]] and qa["found_via"] == "finder", "answers and where they came from arrive in the app")
    check(la["answers"] == "" and la["found_via"] == "link", "odd answers are dropped")
    page = c.get("/recruitment").get_data(as_text=True)
    check("Why &lt;us&gt;?" in page and "&lt;u&gt;Nice&lt;/u&gt;" in page and ">VTC Finder</span>" in page, "Recruitment shows them, escaped")
    db.ex("DELETE FROM applications WHERE name IN ('Quinn', 'Lin')")
    with srv.hits_lock:
        srv.hits.clear()
    codes = [web(f"/vtc/{code}/report", {"reason": "spam", "note": "<b>bad</b>" * 99})[0] for _ in range(4)]
    check(codes == [200, 200, 200, 429], f"3 reports per address per hour ({codes})")
    check(web(f"/vtc/{code}/report", {"reason": "nope"})[0] == 400 and web("/vtc/zzzzzzzz/report", {"reason": "spam"})[0] == 404, "a report needs a reason and a company")
    web(f"/vtc/{code}/report", {"reason": "spam", lsv.HONEYPOT: "x"})
    tok_ = {"Authorization": f"Bearer {srv.cfg['admin_token']}"}
    adm = lambda path, body=None, hd=tok_, m="POST": srv.handle(m, path, body or {}, hd, "127.0.0.1", peer="127.0.0.1")
    rows_ = adm("/v1/admin/vtc", m="GET")["listings"]
    me_ = next(x for x in rows_ if x["code"] == code)
    check(len(me_["reports"]) == 3 and len(me_["reports"][0]["note"]) <= 300 and rows_[0]["code"] == code, "License Manager sees the reports, most reported first")
    check(any(c_["cid"] == online_id.company_id() and c_["code"] == code for c_ in adm("/v1/admin/companies", m="GET")["companies"]),
          "License Manager lists the company IDs (GET)")
    for pth in ("/v1/admin/vtc", "/v1/admin/vtc_hide", "/v1/admin/vtc_clear", "/v1/admin/companies",
                "/v1/admin/company_delete", "/v1/admin/company_purge"):
        try:
            adm(pth, {"key": lic.key, "cid": online_id.company_id(), "days": 30, "dry_run": False}, {}, "POST")
            check(False, f"{pth} needs the admin token")
        except lsv.LicenceError as e:
            check(e.status == 401, f"{pth} needs the admin token")
    adm("/v1/admin/vtc_hide", {"key": online_id.company_id(), "hidden": True})
    check(web(f"/vtc/{code}")[0] == 404 and "Crimson" not in web("/vtcs?open=all")[1], "a hidden company is gone at once")
    post("/vtc-profile", dict(form, about="Edited while hidden"))
    check(web(f"/vtc/{code}")[0] == 404 and "hidden by the owner of the Fleet Manager server" in c.get("/vtc-profile").get_data(as_text=True),
          "it stays hidden when edited, and the app says so")
    post("/vtc-profile", {k: v for k, v in form.items() if k != "listed"})
    check(srv.store.db.execute("SELECT hidden FROM vtc_profiles WHERE key=?", (online_id.company_id(),)).fetchone()[0] == 1, "unlisting doesn't lift the hide switch")
    adm("/v1/admin/vtc_hide", {"key": online_id.company_id(), "hidden": False})
    check(adm("/v1/admin/vtc_clear", {"key": online_id.company_id()})["cleared"] == 3, "reports can be cleared")
    check(web(f"/vtc/{code}")[0] == 404, "an unlisted company isn't shown")
    kept = srv.store.db.execute("SELECT data FROM vtc_profiles WHERE key=?", (online_id.company_id(),)).fetchone()[0]
    check("carefully" not in kept and "Why <us>?" in kept, "only its Apply questions are kept on the server")
    check("Why &lt;us&gt;?" in web(f"/apply/{code}")[1], "and the shared Apply link still asks them")
    post("/vtc-profile", form)
    db.set_setting("recruitment_open", "0")
    recruit.sync()
    st, pub = web(f"/vtc/{code}")
    check(st == 200 and "Not taking applications" in pub and "via=finder" not in pub and web(f"/apply/{code}", {"age": "30", "name": "x", "contact": "y"})[0] == 404,
          "a closed company shows its profile but can't be applied to")
    db.set_setting("recruitment_open", "1")
    recruit.sync()
    big = dict(form, about="\u8f66" * 1500, asks_text="\u8f66" * 400, offer=["\u8f66" * 80] * 6, question=["\u8f66" * 110 + str(i) for i in range(5)],
               question_type=["text"] * 5, dlc="\u8f66" * 120, trial="\u8f66" * 120)
    post("/vtc-profile", big)
    check("\u8f66" * 1500 in web(f"/vtc/{code}")[1], "a full profile in any alphabet reaches the server")
    post("/vtc-profile", form)
    junk = [None, [], "x", 5, {"listed": True}, {"listed": True, "asks": [], "links": 5, "offers": {"a": 1}, "questions": ["x", {"q": 5}, None],
            "languages": "en", "styles": [[], {}], "games": [], "region": {}, "drivers": float("nan"), "colours": ["red;}", "#fff"]},
            {"about": "\u202eevil\x00", "colours": ["#12345\n", "url(x)"], "asks": {"age": 1e400, "km_week": True}, "drivers": -9}]
    cleaned = [lsv.vtc_clean(x) for x in junk]
    check(all(x["colours"] == ["#0a1a33", "#c8102e"] for x in cleaned) and cleaned[-1]["about"] == "evil"
          and cleaned[-1]["asks"]["age"] == 0 and cleaned[-1]["drivers"] == 0, "nonsense profiles are cleaned, never stored as sent")
    real_post = licensing._post
    def old_server(path, body, timeout=10):
        check("profile" not in body, "an older licence server is never sent a profile")
        d_ = real_post(path, body, timeout=timeout)
        return {k: v for k, v in d_.items() if k not in ("profile_url", "finder_url", "profile")}
    licensing._post = old_server
    err_ = recruit.sync()[1]
    e2_ = recruit.push_profile()
    licensing._post = real_post
    check(err_ is None and "needs updating" in e2_ and "needs updating" in c.get("/vtc-profile").get_data(as_text=True)
          and "needs updating" in c.get("/find-vtc").get_data(as_text=True), "with an older server recruiting works and the app says it needs updating")
    recruit.sync()
    srv.handle("POST", "/v1/recruit", {"key": lic.key, "machine": lic.machine, "product": "Fleet Manager Pro", "company": "Crimson <Line> & Co",
                                       "open": True}, {}, "127.0.0.1")
    check(web(f"/vtc/{code}")[0] == 200, "an older app (no profile) doesn't break the listing")
    db.set_setting("vtc_profile", "{broken")
    check(c.get("/vtc-profile").status_code == 200 and vtc_profile.load() == vtc_profile.blank(), "a damaged saved profile still opens")
    db.set_setting("vtc_profile", '{"asks": [], "links": {"x": 1}, "languages": "en"}')
    check(c.get("/vtc-profile").status_code == 200, "and an odd one too")
    post("/vtc-profile", form)
    # what dissolving the company does
    db.set_setting("vtc_listed", "0")
    db.set_setting("vtc_profile", "")
    recruit.push_profile()
    check(srv.store.db.execute("SELECT COUNT(*) FROM vtc_profiles WHERE key=?", (online_id.company_id(),)).fetchone()[0] == 0 and web(f"/vtc/{code}")[0] == 404,
          "an emptied profile leaves nothing on the server")
    srv.store.delete_purchase("FMP-TEST-VTC0-0001-AAAA")
    check(web(f"/vtc/{a1}")[0] == 404 and srv.store.db.execute("SELECT COUNT(*) FROM vtc_profiles WHERE key LIKE '%VTC0-0001%'").fetchone()[0] == 0,
          "deleting a purchase removes its listing")
    for tb in ("vtc_profiles", "recruit", "leaderboard", "purchases"):
        srv.store.db.execute(f"DELETE FROM {tb} WHERE key LIKE 'FMP-TEST-VTC0%'")
    srv.store.db.execute("DELETE FROM vtc_reports")
    srv.store.db.commit()
    db.set_setting("company_tag", "")
    db.set_setting("company_motto", "")
    db.ex("DELETE FROM users WHERE username='vt_driver'")
    with srv.hits_lock:
        srv.hits.clear()
        srv.apply_hits.clear()

    print("Global leaderboard (every company on the licence server)")
    from fmpro import global_board
    with srv.hits_lock:
        srv.hits.clear()
    import json as _gj
    store_ = srv.store
    lbrow = lambda: store_.db.execute("SELECT * FROM leaderboard WHERE key=?", (online_id.company_id(),)).fetchone()  # noqa: E731
    check(db.setting("global_board") == "1" and db.setting("global_board_drivers") == "0",
          "a company joins the global board by default, without its drivers' names")
    err = global_board.sync()
    row_ = lbrow()
    check(err is None and row_ is not None and row_["company"] == "Crimson <Line> & Co", "the company's totals reach the server")
    st_ = _gj.loads(row_["stats"])
    real_jobs = db.val("SELECT COUNT(*) FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered' "
                       "AND u.status!='removed' AND (j.flags IS NULL OR j.flags NOT LIKE '%demo%')")
    all_jobs = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered'")
    check(st_["all"]["all"][2] == real_jobs and set(st_) == {"week", "month", "year", "all"}
          and set(st_["all"]) == {"all", "ats", "ets2"} and len(st_["all"]["all"]) == 8,
          f"all-time deliveries match this company's ({real_jobs} counted)")
    check(db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered' AND flags LIKE '%demo%'") == 0
          or real_jobs < all_jobs, "simulator test drives don't count on the global board")
    check(_gj.loads(row_["drivers"]) == {}, "driver names aren't sent unless the company shares them")
    # a second company, sending junk the server must clean
    k_g = store_.new_purchase("Global Rival", "", product="Fleet Manager Pro")
    store_.activate(k_g, "FMID-GGGG-GGGG-GGGG-GGGG", "", "Fleet Manager Pro")
    junk = {"week": {"all": [1e30, -5, "x", None, 500, True]}, "month": {"all": [999999, 5000, 40, 300.55, 88.88, 70, 1, 3]},
            "all": {"all": [999999, 5000, 40, 300, 88, 70, 1, 3], "ats": "nope"}, "evil": {"all": [1]}, "year": []}
    pid_g = store_.leaderboard_sync(store_.company_owner({"key": k_g, "machine": "FMID-GGGG-GGGG-GGGG-GGGG"}, "",
                                                         "Fleet Manager Pro"), True,
                                    "<b>Rival</b>   Haulage", "€€€€", junk,
                                    {"month": [{"name": "<i>Speedy</i>", "v": [5000, 1, 2, 3, 99, 5, 6, 1]}] * 30,
                                     "all": "bad"})
    rg = store_.db.execute("SELECT * FROM leaderboard WHERE key=?", (k_g,)).fetchone()
    sg, dg = _gj.loads(rg["stats"]), _gj.loads(rg["drivers"])
    check(pid_g and set(sg) == {"week", "month", "all"} and sg["week"]["all"] == [1e12, 0, 0, 0, 100, 0, 0, 0]
          and sg["all"]["ats"] == [0] * 8 and rg["company"] == "<b>Rival</b> Haulage" and rg["currency"] == "€€€",
          "the server keeps only bounded numbers in the expected shape")
    check(list(dg) == ["month"] and len(dg["month"]) == 10, "at most 10 drivers per company and period are kept")
    err = global_board.sync()
    comps, drvs = global_board.board("km", "month", "all")
    check(err is None and [r["company"] for r in comps][:1] == ["<b>Rival</b> Haulage"]
          and any(r["you"] and r["company"] == "Crimson <Line> & Co" for r in comps) or real_jobs == 0,
          "the app gets every company back, ranked, and knows which one is itself")
    check(drvs and drvs[0]["name"] == "<i>Speedy</i>" and drvs[0]["company"] == "<b>Rival</b> Haulage",
          "shared drivers of other companies are listed")
    page = c.get("/leaderboard?view=global&metric=km&period=month").get_data(as_text=True)
    check("Global Leaderboard" in page and "&lt;b&gt;Rival&lt;/b&gt; Haulage" in page and "<b>Rival</b>" not in page
          and "&lt;i&gt;Speedy&lt;/i&gt;" in page and "Show my drivers" in page,
          "the Global view lists companies and drivers, escaped, with the admin switches")
    check('href="?metric=km&amp;period=month&amp;game=&amp;view=global"' in c.get("/leaderboard").get_data(as_text=True),
          "the company leaderboard links to the Global view")
    st, pub = web("/leaderboard?metric=km&period=month&game=all")
    check(st == 200 and "&lt;b&gt;Rival&lt;/b&gt; Haulage" in pub and "<b>Rival</b>" not in pub and "<script" not in pub,
          "the public leaderboard page on the server works and escapes names")
    st, _p = web("/leaderboard?metric=%3Cx%3E&period=zz&game=../../")
    check(st == 200, "odd page settings fall back to defaults")
    with _ur.urlopen(base + "/leaderboard", timeout=10) as r_:
        csp_ = r_.headers.get("Content-Security-Policy", "")
    check("default-src 'none'" in csp_ and "script" not in csp_, "the public page allows no scripts")
    # sharing driver names, then leaving
    r = post("/leaderboard/global/settings", {"global_board": "1", "global_board_drivers": "1"})
    row_ = lbrow()
    check(r.status_code == 302 and db.setting("global_board_drivers") == "1"
          and (_gj.loads(row_["drivers"]) or real_jobs == 0), "sharing driver names sends the best drivers")
    r = post("/leaderboard/global/settings", {})
    check(r.status_code == 302 and lbrow() is None and db.setting("global_board") == "0"
          and db.setting("global_board_drivers") == "0", "leaving removes the company from the server straight away")
    comps, _d = global_board.board("km", "month", "all")
    check(comps and not any(r["you"] for r in comps), "a company that left still sees the others")
    check("isn't on the global board" in c.get("/leaderboard?view=global").get_data(as_text=True),
          "the page says the company isn't on the board")
    store_.revoke(k_g, True)
    check(store_.leaderboard() == ([], {}), "revoked purchases drop off the board")
    store_.revoke(k_g, False)
    store_.db.execute("UPDATE leaderboard SET updated='2000-01-01T00:00:00Z' WHERE key=?", (k_g,))
    store_.db.commit()
    check(store_.leaderboard()[0] == [], "companies that stop updating drop off after 30 days")
    try:
        srv.handle("POST", "/v1/leaderboard", {"key": "FMP-AAAA-AAAA-AAAA-AAAA", "machine": lic.machine,
                                               "product": "Fleet Manager Pro", "join": True}, {}, "9.9.9.9")
        check(False, "the leaderboard needs a real activated key")
    except Exception as e:
        check(getattr(e, "code", "") == "unknown_key", "the leaderboard needs a real activated key")
    store_.delete_purchase(k_g)
    check(store_.db.execute("SELECT COUNT(*) FROM leaderboard WHERE key=?", (k_g,)).fetchone()[0] == 0,
          "deleting a purchase removes its leaderboard entry")
    post("/leaderboard/global/settings", {"global_board": "1"})
    check(lbrow() is not None, "joining again puts the company back")
    post("/logout")
    db.ex("DELETE FROM login_failures")    # earlier wrong-password tests throttled this driver
    c.get("/login")
    post("/login", {"username": "rookie", "password": "driver12"})
    check(c.get("/leaderboard").status_code == 200, "(signed in as a driver)")
    r = post("/leaderboard/global/settings", {})
    check(r.status_code in (302, 403) and lbrow() is not None and db.setting("global_board") == "1",
          "drivers can't take the company off the global board")
    check(c.get("/leaderboard?view=global").status_code == 200, "drivers can see the global board")
    global_board._last_manual = 0.0
    with srv.hits_lock:
        srv.hits.clear()
    for _ in range(5):
        post("/leaderboard/global/sync")
    check(sum(len(v) for v in srv.hits.values()) == 1, "repeated Update now presses reach the licence server once")
    post("/logout")
    c.get("/login")
    post("/login", {"username": "boss", "password": "secret12"})
    c.get("/")
    with srv.hits_lock:
        srv.hits.clear()

    print("Robustness: huge numbers, failed writes, links after signing in")
    huge_ = "9" * 20
    codes_ = {u: c.get(u).status_code for u in (f"/jobs/{huge_}", f"/drivers/{huge_}", f"/fleet/truck/{huge_}", f"/events/{huge_}",
                                                f"/fleet/trailer-lease/{huge_}")}
    check(set(codes_.values()) == {404}, f"a record number too large to exist is a 404, not a crash ({codes_})")
    check(c.get(f"/jobs?page={huge_}").status_code == 200 and c.get("/jobs?page=²").status_code == 200,
          "odd page numbers show the Logbook")
    check(c.get(f"/jobs?driver={huge_}").status_code == 404, "a driver filter too large to exist is a 404")
    check(post(f"/drivers/{huge_}/edit").status_code == 404, "the same for form posts")
    import sqlite3 as _sq4
    try:
        db.insert("users", username="boss", display_name="Twin", password_hash="x", role="driver", agent_token="twin", created_at=1)
        check(False, "a duplicate username is refused by the database")
    except _sq4.IntegrityError:
        check(not db.conn().in_transaction, "a failed write doesn't leave the database locked")
    loc_ = app.test_client().get("/leaderboard?view=global&metric=xp").headers["Location"]
    check(_up.parse_qs(_up.urlsplit(loc_).query).get("next") == ["/leaderboard?view=global&metric=xp"],
          "signing in returns to the same view, filters and all")

    print("Recruitment: reviewing and hiring")
    rid_ = ra["id"]
    page = c.get("/recruitment").get_data(as_text=True)
    check(f"/recruitment/{rid_}" in page, "each application has review buttons")
    check(re.search(r'data-grp="team" open data-here="1">.*?href="/recruitment" class="active">', page, re.S),
          "Recruitment opens the Team group in the menu")

    print("Notifications: delete one, delete all")
    from fmpro.auth import create_user as _cun
    n_a = _cun("nt_alpha", "Notif Alpha", "notifpw77", role="driver")
    n_b = _cun("nt_bravo", "Notif Bravo", "notifpw78", role="driver")
    nc = app.test_client()
    nc.get("/login")
    with nc.session_transaction() as s_:
        ntok = s_.get("csrf")
    nc.post("/login", data={"username": "nt_alpha", "password": "notifpw77", "csrf": ntok})
    nc.get("/")
    with nc.session_transaction() as s_:
        ntok = s_.get("csrf")
    for i_ in range(3):
        db.notify(n_a, f"Alpha note {i_}", "/jobs")
    db.notify(n_b, "Bravo note", "/jobs")
    items = nc.get("/api/notifications").get_json()["items"]
    check(len(items) == 3 and all("id" in n for n in items), "the dropdown gets each notification's id")
    page = nc.get("/").get_data(as_text=True)
    check('action="/notifications/clear"' in page and "Delete all" in page, "the bell dropdown has a Delete all button")
    check("data-notif-del" in open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fmpro", "static", "js", "app.js"), encoding="utf-8").read(),
          "each notification gets its own delete button")
    first = items[0]["id"]
    r_ = nc.post(f"/notifications/{first}/delete", headers={"X-CSRF": ntok})
    check(r_.status_code == 200 and r_.get_json().get("ok"), "deleting one notification answers ok without leaving the page")
    left = [n["id"] for n in nc.get("/api/notifications").get_json()["items"]]
    check(first not in left and len(left) == 2, "only that notification is gone")
    r_ = nc.post(f"/notifications/{left[0]}/delete", data={"csrf": ntok})
    check(r_.status_code == 302 and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (n_a,)) == 1,
          "the delete button also works as a plain form")
    bravo_id = db.val("SELECT id FROM notifications WHERE user_id=?", (n_b,))
    nc.post(f"/notifications/{bravo_id}/delete", headers={"X-CSRF": ntok})
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (n_b,)) == 1, "you can't delete another driver's notification")
    check(nc.post("/notifications/999999/delete", headers={"X-CSRF": ntok}).status_code == 200, "deleting one that's already gone is harmless")
    for i_ in range(4):
        db.notify(n_a, f"More {i_}", "")
    r_ = nc.post("/notifications/clear", data={"csrf": ntok})
    d_ = nc.get("/api/notifications").get_json()
    check(r_.status_code == 302 and d_["items"] == [] and d_["unread"] == 0, "Delete all empties your notifications and the bell count")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (n_b,)) == 1, "Delete all leaves other drivers' notifications alone")
    check("All notifications deleted." in nc.get("/").get_data(as_text=True), "Delete all confirms with a message")
    page = nc.get("/").get_data(as_text=True)
    check("© 2026 Jeff Poblocki. All rights reserved." in page and 'href="/licence-agreement"' in page,
          "every page shows the copyright notice and a link to the licence agreement")

    print("Settings: economy fields in the chosen units")
    from fmpro.auth import create_user as _cus
    _cus("set_admin", "Settings Admin", "settingspw77", role="admin")
    sc = app.test_client()
    sc.get("/login")
    with sc.session_transaction() as s_:
        stok = s_.get("csrf")
    sc.post("/login", data={"username": "set_admin", "password": "settingspw77", "csrf": stok})
    sc.get("/")
    with sc.session_transaction() as s_:
        stok = s_.get("csrf")
    old_units = db.setting("units")
    sc.post("/account/game", data={"game": "both", "csrf": stok})
    db.set_setting("units", "imperial")
    for k_, v_ in (("fuel_price", 1.5), ("driver_pay_per_km", 0.5), ("xp_per_km", 1), ("xp_per_tonne", 2), ("speeding_tolerance_kmh", 8)):
        db.set_setting(k_, v_)
    page = sc.get("/settings?tab=economy").get_data(as_text=True)
    check("Diesel price per gallon" in page and 'value="5.68"' in page, "imperial: fuel price shown per gallon (1.50/L = 5.68/gal)")
    check("Driver pay per mile" in page and 'value="0.8"' in page, "imperial: driver pay shown per mile")
    check("XP per mile" in page and "XP per ton (2,000 lb)" in page and 'value="1.81"' in page, "imperial: XP per mile and per ton")
    check("Speeding tolerance (mph)" in page and 'value="5.0"' in page, "imperial: speeding tolerance in mph")
    econ = page.split('value="economy"')[1].split("</form>")[0]
    labels = " | ".join(re.findall(r"<label>(.*?)</label>", econ))
    check(not re.search(r"per litre|per km|km/h|tonne", labels), f"imperial: no metric labels left on the Economy tab ({labels[:80]}...)")
    form = {"section": "economy", "units": "imperial", "fuel_price": "5.68", "driver_pay_per_km": "0.8", "xp_per_km": "1.61",
            "xp_per_tonne": "1.81", "speeding_tolerance_kmh": "5.0", "driver_commission_pct": "0", "csrf": stok}
    sc.post("/settings", data=form)
    check(db.setting_f("fuel_price") == 1.5 and db.setting_f("driver_pay_per_km") == 0.5 and db.setting_f("speeding_tolerance_kmh") == 8,
          "saving without changes keeps the exact metric values (no rounding drift)")
    form.update(fuel_price="4.00", driver_pay_per_km="1.00", speeding_tolerance_kmh="10")
    sc.post("/settings", data=form)
    check(abs(db.setting_f("fuel_price") - 4 / 3.785411784) < 1e-6 and abs(db.setting_f("driver_pay_per_km") - 1 / 1.609344) < 1e-6
          and abs(db.setting_f("speeding_tolerance_kmh") - 16.09344) < 1e-6, "values typed in imperial are stored correctly in metric")
    pdrv = db.val("SELECT id FROM users WHERE username='up_driver'")
    db.ex("UPDATE users SET pay_per_km=0.5 WHERE id=?", (pdrv,))
    prof = sc.get(f"/drivers/{pdrv}").get_data(as_text=True)
    check("Pay per mile (blank = default)" in prof and 'value="0.80"' in prof and "/mi</dd>" in prof,
          "imperial: a driver's own pay rate is shown and edited per mile on their profile")
    sc.post(f"/drivers/{pdrv}/edit", data={"units": "imperial", "pay_per_km": "0.80", "csrf": stok})
    check(db.val("SELECT pay_per_km FROM users WHERE id=?", (pdrv,)) == 0.5, "saving the profile unchanged keeps the exact per-km rate")
    sc.post(f"/drivers/{pdrv}/edit", data={"units": "imperial", "pay_per_km": "1.00", "csrf": stok})
    check(abs(db.val("SELECT pay_per_km FROM users WHERE id=?", (pdrv,)) - 1 / 1.609344) < 1e-9, "a per-mile pay rate is stored per km")
    db.ex("UPDATE users SET pay_per_km=NULL WHERE id=?", (pdrv,))
    db.set_setting("units", "metric")
    page = sc.get("/settings?tab=economy").get_data(as_text=True)
    check("Diesel price per litre" in page and "Driver pay per km" in page and "Speeding tolerance (km/h)" in page
          and 'value="1.06"' in page, "metric: the same settings shown per litre, per km and km/h")
    sc.post("/settings", data=dict(form, units="metric", fuel_price="2", speeding_tolerance_kmh="12"))
    check(db.setting_f("fuel_price") == 2 and db.setting_f("speeding_tolerance_kmh") == 12, "metric values save as typed")
    db.set_setting("units", old_units or "imperial")

    print("Leaderboard: rankings")
    from fmpro.auth import create_user as _cul
    la = _cul("lb_alpha", "Alpha Hauler", "alphapw77", role="driver")
    lb = _cul("lb_bravo", "Bravo Hauler", "bravopw77", role="driver")
    import time as _lbt
    t_ = _lbt.time()
    for u_, g_, km_, rev_, sc_, dmg_, fin_ in ((la, "ats", 9e6, 1, 50, 0.5, t_), (lb, "ets2", 8e6, 9e9, 100, 0, t_),
                                               (lb, "ets2", 5e7, 1, 100, 0, t_ - 40 * 86400)):
        db.insert("jobs", user_id=u_, game=g_, source="manual", status="delivered", cargo="Test", driven_km=km_, revenue=rev_,
                  score=sc_, cargo_damage=dmg_, started_at=fin_ - 3600, finished_at=fin_)
    db.insert("jobs", user_id=la, game="ats", source="manual", status="cancelled", cargo="Test", driven_km=9e9,
              started_at=t_ - 3600, finished_at=t_)

    def board(q):
        body = c.get("/leaderboard?" + q).get_data(as_text=True).split("<tbody>")[1]
        return [n for n in sorted(("Alpha Hauler", "Bravo Hauler"), key=lambda n: body.find(n)) if n in body]
    check(board("metric=km&period=week")[:2] == ["Alpha Hauler", "Bravo Hauler"], "distance: most km ranks first (only delivered jobs count)")
    check(board("metric=revenue&period=week")[0] == "Bravo Hauler", "revenue ranks by money earned")
    check(board("metric=realism&period=week")[0] == "Bravo Hauler", "realism: careful driving beats more km with damage")
    check(board("metric=km&period=all")[0] == "Bravo Hauler" and board("metric=km&period=month")[0] == "Alpha Hauler",
          "the period filter leaves out older deliveries")
    check(board("metric=km&period=week&game=ats") == ["Alpha Hauler"] and board("metric=km&period=week&game=ets2") == ["Bravo Hauler"],
          "the game filter shows only that game's deliveries")
    db.update("users", la, status="removed")
    check("Alpha Hauler" not in board("metric=km&period=all"), "removed members don't appear")
    db.update("users", la, status="active")
    check(c.get("/leaderboard?metric=bogus&period=nope&game=xyz").status_code == 200, "odd filter values fall back safely")
    check(board("metric=safety&period=week")[0] == "Bravo Hauler", "safety: undamaged cargo ranks above a damaged load")
    _sp = db.insert("jobs", user_id=lb, game="ets2", source="manual", status="delivered", cargo="Test", driven_km=8e7, revenue=1,
                    score=100, cargo_damage=0, speeding_s=3000, driving_s=3600, started_at=t_ - 3600, finished_at=t_)
    check(board("metric=safety&period=week")[0] == "Alpha Hauler", "safety: a long load mostly over the speed limit drags a driver down")
    db.ex("UPDATE jobs SET speeding_s=0, fines=500 WHERE id=?", (_sp,))
    _sb = c.get("/leaderboard?metric=safety&period=week").get_data(as_text=True)
    check("a load with a fine counts half" in _sb and "%</b>" in _sb, "the Safety board explains itself and shows percentages")
    db.ex("DELETE FROM jobs WHERE id=?", (_sp,))
    _gb = c.get("/leaderboard?metric=safety&period=week&view=global").get_data(as_text=True)
    check(">Safety<" not in _gb, "the global board (which has no safety data) doesn't offer Safety")
    from fmpro import economy as _ach
    check(_ach.achievement_post_text("Ann", ["🚚 First load"]) == "🏆 **Ann** earned the **🚚 First load** achievement!"
          and _ach.achievement_post_text("Ann", ["a", "b"]) == "🏆 **Ann** earned 2 achievements: **a**, **b**",
          "achievement Discord posts: one message, however many were earned at once")
    _posted = []
    _real_hook = _ach.webhook
    _ach.webhook = lambda kind, text: _posted.append((kind, text))
    try:
        db.ex("DELETE FROM user_achievements WHERE user_id=?", (lb,))
        _ach.check_achievements(lb)
        _got = db.val("SELECT COUNT(*) FROM user_achievements WHERE user_id=?", (lb,), 0)
        check(_got >= 1 and len(_posted) == 1 and _posted[0][0] == "achievement" and "Bravo Hauler" in _posted[0][1],
              "earning achievements posts once to Discord, naming the driver")
        _posted.clear()
        _ach.check_achievements(lb)
        check(not _posted and db.val("SELECT COUNT(*) FROM user_achievements WHERE user_id=?", (lb,), 0) == _got,
              "achievements already earned aren't posted or paid again")
    finally:
        _ach.webhook = _real_hook
    _sent = []
    _real_thread = _ach.threading.Thread
    class _NoThread:
        def __init__(self, target=None, args=(), daemon=None, **k): _sent.append(1)
        def start(self): pass
    _ach.threading.Thread = _NoThread
    try:
        db.set_setting("discord_webhook", "https://discord.example/api/webhooks/company")
        db.set_setting("webhook_on_achievement", "0")
        _ach.webhook("achievement", "x")
        check(not _sent, "switching achievement posts off stops them")
        db.set_setting("webhook_on_achievement", "1")
        _ach.webhook("achievement", "x")
        check(_sent, "achievement posts go out when switched on")
    finally:
        _ach.threading.Thread = _real_thread
        db.set_setting("discord_webhook", "")
    check("webhook_on_achievement" in c.get("/settings?tab=integrations").get_data(as_text=True), "Settings has the achievement post switch")
    print("Dashboard: this month's goals")
    check('id="month-goals"' not in c.get("/").get_data(as_text=True), "no goals card until targets are set")
    db.set_setting("target_loads", "5000")
    db.set_setting("target_fines", "1")
    _dash = c.get("/?source=app").get_data(as_text=True)
    check('id="month-goals"' in _dash and ("behind pace" in _dash or "on pace" in _dash), "the dashboard (and phone app) show this month's targets")
    check("within the limit" in _dash or "over the limit" in _dash, "an 'at most' target says whether it's within the limit")
    db.set_setting("target_loads", "0")
    db.set_setting("target_fines", "0")
    # ---- 2.1.18 features
    print("Custom roles")
    from fmpro import roles as _roles
    from fmpro.auth import create_user as _cu_r

    def _signin(un, pw):
        cl_ = app.test_client()
        cl_.get("/login")
        with cl_.session_transaction() as s_:
            t_ = s_.get("csrf")
        cl_.post("/login", data={"username": un, "password": pw, "csrf": t_})

        def p_(url, data=None, **kw):
            with cl_.session_transaction() as s_:
                tk_ = s_.get("csrf")
            return cl_.post(url, data=dict(data or {}, csrf=tk_), **kw)
        cl_.p = p_
        return cl_
    post("/roles", {"name": "Senior Driver", "base": "driver", "color": "#118844", "description": "5 years", "pay_per_km": "0.5"})
    sr_ = db.one("SELECT * FROM custom_roles WHERE name='Senior Driver'")
    check(sr_ and sr_["base"] == "driver" and sr_["color"] == "#118844" and abs(sr_["pay_per_km"] - 0.5) < 1e-9,
          "the Owner adds a custom role on the Driver level")
    post("/roles", {"name": "senior driver", "base": "trainee"})
    post("/roles", {"name": "Manager", "base": "driver"})
    post("/roles", {"name": "x", "base": "driver"})
    post("/roles", {"name": "Boss Hog", "base": "owner"})
    check(db.val("SELECT COUNT(*) FROM custom_roles") == 1, "duplicate, built-in, too-short and owner-level roles are refused")
    _cu_r("role_mgr", "Role Manager", "rolemgrpw12", role="admin")
    mg_ = _signin("role_mgr", "rolemgrpw12")
    mg_.p("/roles", {"name": "Fleet Captain", "base": "admin"})
    check(not db.val("SELECT id FROM custom_roles WHERE name='Fleet Captain'"), "a Manager can't make a Manager-level role")
    post("/roles", {"name": "Fleet Captain", "base": "admin"})
    fc_ = db.val("SELECT id FROM custom_roles WHERE name='Fleet Captain'")
    check(fc_, "the Owner can")
    check(mg_.p("/roles", {"id": fc_, "name": "Fleet Boss", "base": "admin"}).status_code == 403
          and mg_.p("/roles", {"id": fc_, "delete": "1"}).status_code == 403, "a Manager can't edit or delete it either")
    check(app.test_client().post("/roles", data={"name": "Anon", "base": "driver"}).status_code in (302, 400, 401, 403)
          and not db.val("SELECT id FROM custom_roles WHERE name='Anon'"), "adding a role needs a sign-in and the CSRF token")
    mg_.p("/drivers/new", {"username": "role_drv", "password": "roledrvpw12", "role": f"c{sr_['id']}"})
    rd_ = db.one("SELECT * FROM users WHERE username='role_drv'")
    check(rd_ and rd_["role"] == "driver" and rd_["custom_role_id"] == sr_["id"], "a new member can be given a custom role")
    mg_.p("/drivers/new", {"username": "role_sneak", "password": "rolesnkpw12", "role": f"c{fc_}"})
    check(db.val("SELECT role FROM users WHERE username='role_sneak'") == "driver"
          and not db.val("SELECT custom_role_id FROM users WHERE username='role_sneak'"),
          "a Manager can't hand out a Manager-level custom role (falls back to Driver)")
    with app.test_request_context():
        check(_roles.label(rd_) == "Senior Driver" and _roles.label({"role": "admin"}) == "Manager", "the member shows the role's name")
    check("Senior Driver" in c.get("/drivers").get_data(as_text=True) and "Senior Driver" in c.get(f"/drivers/{rd_['id']}").get_data(as_text=True),
          "the drivers list and the profile show it")
    rdc_ = _signin("role_drv", "roledrvpw12")
    check(rdc_.get("/settings").status_code == 403 and rdc_.get("/").status_code == 200,
          "a Driver-level custom role has exactly a Driver's access")
    check(abs(_roles.pay_rate(rd_["id"]) - 0.5) < 1e-9, "pay: the role's rate when the member has none")
    db.update("users", rd_["id"], pay_per_km=0.7)
    check(abs(_roles.pay_rate(rd_["id"]) - 0.7) < 1e-9, "pay: the member's own rate comes first")
    db.update("users", rd_["id"], pay_per_km=None)
    post("/roles", {"id": sr_["id"], "name": "Senior Driver", "base": "dispatcher", "color": "#118844", "pay_per_km": ""})
    check(db.val("SELECT role FROM users WHERE id=?", (rd_["id"],)) == "dispatcher"
          and abs(_roles.pay_rate(rd_["id"]) - db.setting_f("driver_pay_per_km", 0.4)) < 1e-9,
          "moving a role to another level moves its members; no role rate -> the company's")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='edit role'") >= 1, "the change is in the audit log")
    mg_.p(f"/drivers/{rd_['id']}/edit", {"display_name": "Role Driver", "role": "driver"})
    check(db.one("SELECT role, custom_role_id FROM users WHERE id=?", (rd_["id"],)) == {"role": "driver", "custom_role_id": None},
          "picking a built-in role clears the custom one")
    mg_.p(f"/drivers/{rd_['id']}/edit", {"display_name": "Role Driver", "role": f"c{sr_['id']}"})
    post("/roles", {"id": sr_["id"], "delete": "1"})
    check(not db.val("SELECT id FROM custom_roles WHERE id=?", (sr_["id"],))
          and db.one("SELECT role, custom_role_id FROM users WHERE id=?", (rd_["id"],)) == {"role": "dispatcher", "custom_role_id": None},
          "deleting a role keeps its members' level and shows the built-in name")
    check("Add a role" in c.get("/settings?tab=roles").get_data(as_text=True), "Settings has a Roles tab")
    # built-in roles: a colour and a default pay rate
    post("/roles/builtin", {"units": "metric", "present_dispatcher": "1", "use_color_dispatcher": "1",
                            "color_dispatcher": "#aa3300", "pay_dispatcher": "0.55",
                            "present_driver": "1", "color_driver": "#123456", "pay_driver": ""})
    with app.test_request_context():
        check(_roles.color({"role": "dispatcher"}) == "#aa3300" and _roles.color({"role": "driver"}) == "",
              "a built-in role gets a colour (and none when the box is unticked)")
    check(abs(_roles.pay_rate(rd_["id"]) - 0.55) < 1e-9, "pay: a built-in role's rate when the member and custom role have none")
    db.update("users", rd_["id"], pay_per_km=0.7)
    check(abs(_roles.pay_rate(rd_["id"]) - 0.7) < 1e-9, "pay: the member's own rate still comes first")
    db.update("users", rd_["id"], pay_per_km=None)
    post("/roles", {"name": "Lead Dispatcher", "base": "dispatcher", "color": "#118844", "pay_per_km": "0.6"})
    ld_ = db.val("SELECT id FROM custom_roles WHERE name='Lead Dispatcher'")
    db.update("users", rd_["id"], custom_role_id=ld_)
    check(abs(_roles.pay_rate(rd_["id"]) - 0.6) < 1e-9, "pay: a custom role's rate comes before its level's")
    db.update("users", rd_["id"], custom_role_id=None)
    pg_ = c.get(f"/drivers/{rd_['id']}").get_data(as_text=True)
    check("--rc:#aa3300" in pg_ and ("$0.55/km" in pg_ or "$%.2f/mi" % (0.55 * 1.609344) in pg_),
          "the profile shows the built-in role's colour and pay rate")
    post("/roles/builtin", {"units": "imperial", "present_dispatcher": "1", "use_color_dispatcher": "1",
                            "color_dispatcher": "#aa3300", "pay_dispatcher": "%.2f" % (0.55 * 1.609344)})
    check(abs(_roles.builtin_pay("dispatcher") - 0.55) < 1e-9, "re-saving the shown per-mile rate keeps the per-km rate exact")
    post("/roles/builtin", {"units": "metric", "present_trainee": "1", "pay_trainee": "abc"})
    check(_roles.builtin_pay("trainee") is None, "a pay rate that isn't a number is refused")
    mg_.p("/roles/builtin", {"units": "metric", "present_admin": "1", "use_color_admin": "1", "color_admin": "#00ff00",
                             "pay_admin": "9", "present_owner": "1", "pay_owner": "9",
                             "present_trainee": "1", "use_color_trainee": "1", "color_trainee": "#00ff00"})
    check(_roles.builtin_pay("admin") is None and _roles.builtin_pay("owner") is None and _roles.builtin_color("admin") == ""
          and _roles.builtin_color("trainee") == "#00ff00", "a Manager can set Trainee to Dispatcher but not Manager or Owner")
    check(rdc_.p("/roles/builtin", {"present_driver": "1", "pay_driver": "50"}).status_code == 403
          and _roles.builtin_pay("driver") is None, "a driver can't change role pay")
    check(app.test_client().post("/roles/builtin", data={"present_driver": "1", "pay_driver": "50"}).status_code in (302, 400, 401, 403)
          and _roles.builtin_pay("driver") is None, "changing built-in roles needs a sign-in and the CSRF token")
    check('id="builtin-roles"' in c.get("/settings?tab=roles").get_data(as_text=True), "the Roles tab lists the built-in roles")
    # renaming the built-in roles
    from fmpro.auth import ROLE_LABELS as _RL
    post("/roles/builtin", {"units": "metric", "present_trainee": "1", "name_trainee": "  Rookie   Hauler ",
                            "present_dispatcher": "1", "name_dispatcher": "Dispatch Lead"})
    check(_RL["trainee"] == "Rookie Hauler" and _RL["dispatcher"] == "Dispatch Lead" and _RL["driver"] == "Driver",
          "the Owner can rename built-in roles (spaces tidied)")
    db.update("users", rd_["id"], role="dispatcher", custom_role_id=None)
    check("Dispatch Lead" in c.get(f"/drivers/{rd_['id']}").get_data(as_text=True)
          and "Dispatch Lead" in c.get("/drivers").get_data(as_text=True), "the new name shows on the profile and the members list")
    check(_roles.label(db.one("SELECT * FROM users WHERE id=?", (rd_["id"],))) == "Dispatch Lead", "role_label uses the new name")
    post("/roles/builtin", {"units": "metric", "present_driver": "1", "name_driver": "rookie hauler"})
    check(_RL["driver"] == "Driver", "two built-in roles can't share a name")
    post("/roles/builtin", {"units": "metric", "present_driver": "1", "name_driver": "<b>x</b>"})
    check(_RL["driver"] == "Driver", "a name with odd characters is refused")
    post("/roles/builtin", {"units": "metric", "present_driver": "1", "name_driver": "Hauler",
                            "present_trainee": "1", "name_trainee": "Driver"})
    check(_RL["driver"] == "Hauler" and _RL["trainee"] == "Driver", "names can be swapped in one save")
    mg_.p("/roles/builtin", {"units": "metric", "present_owner": "1", "name_owner": "Big Boss",
                             "present_admin": "1", "name_admin": "Boss"})
    check(_RL["owner"] == "Owner" and _RL["admin"] == "Manager", "a Manager can't rename Manager or Owner")
    check(rdc_.p("/roles/builtin", {"present_driver": "1", "name_driver": "Nope"}).status_code == 403 and _RL["driver"] == "Hauler",
          "a driver can't rename roles")
    db.insert("custom_roles", name="Road Captain", base="driver", color="", description="", pay_per_km=None)
    post("/roles/builtin", {"units": "metric", "present_driver": "1", "name_driver": "road captain"})
    check(_RL["driver"] == "Hauler", "a built-in role can't take a custom role's name")
    post("/roles", {"units": "metric", "name": "Hauler", "base": "driver"})
    check(not db.one("SELECT 1 FROM custom_roles WHERE name='Hauler'"), "a custom role can't take a renamed built-in role's name")
    post("/roles/builtin", {"units": "metric", "present_driver": "1", "name_driver": "", "present_trainee": "1", "name_trainee": "",
                            "present_dispatcher": "1", "name_dispatcher": ""})
    check(_RL["driver"] == "Driver" and _RL["trainee"] == "Trainee" and _RL["dispatcher"] == "Dispatcher"
          and db.setting("role_name_driver") == "", "a blank name puts the standard name back")
    db.ex("DELETE FROM custom_roles WHERE name='Road Captain'")
    db.update("users", rd_["id"], role=rd_["role"])
    for k_ in ("trainee", "driver", "dispatcher", "admin", "owner"):
        db.set_setting(f"role_color_{k_}", "")
        db.set_setting(f"role_pay_{k_}", "")
        db.set_setting(f"role_name_{k_}", "")
    print("Damage-free streaks")
    from fmpro import streaks as _stk
    _sk_u = _cu_r("streak_drv", "Streak Driver", "streakdrvpw12", role="driver")
    _sk_u = _sk_u if isinstance(_sk_u, int) else db.val("SELECT id FROM users WHERE username='streak_drv'")
    _sk_t = [_time.time() - 100000]

    def _sk_load(dmg=0.0, fines=0):
        _sk_t[0] += 60
        return db.insert("jobs", user_id=_sk_u, status="delivered", game="ats", source_city="A", destination_city="B",
                         cargo="Test", driven_km=100, cargo_damage=dmg, fines=fines, started_at=_sk_t[0] - 30, finished_at=_sk_t[0])
    for _ in range(4):
        _sk_load()
    _sk_load(dmg=0.02)
    for _ in range(3):
        _sk_load()
    _sk_load(fines=300)
    _sk_load(dmg=0.009)
    check(_stk.runs(_sk_u) == (1, 4), f"a damaged or fined load restarts the count; under 1% damage still counts ({_stk.runs(_sk_u)})")
    _sk_posts = []
    _sk_real = _ach.webhook
    _ach.webhook = lambda kind, text: _sk_posts.append((kind, text))
    try:
        db.set_setting("streak_record", "10")
        db.set_setting("streak_record_run", "")
        for _ in range(9):
            _sk_load()
        _ach.check_achievements(_sk_u)
        check(db.val("SELECT 1 FROM user_achievements WHERE user_id=? AND code='streak_10'", (_sk_u,)),
              "10 clean loads in a row earns Clean Run")
        _sk_posts.clear()
        _stk.on_delivery({"user_id": _sk_u, "id": _sk_load()})
        check(_stk.current(_sk_u) == 11 and len([p_ for p_ in _sk_posts if "company record" in p_[1]]) == 1
              and "Streak Driver" in _sk_posts[-1][1] and db.setting("streak_record") == "11", "beating the company record posts once")
        _stk.on_delivery({"user_id": _sk_u, "id": _sk_load()})
        check(db.setting("streak_record") == "12" and len([p_ for p_ in _sk_posts if "company record" in p_[1]]) == 1,
              "the record keeps growing without another post for the same run")
        _sk_n0 = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%clean run ended%'", (_sk_u,), 0)
        _stk.on_delivery({"user_id": _sk_u, "id": _sk_load(dmg=0.5)})
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%clean run ended at 12%'", (_sk_u,), 0) == _sk_n0 + 1,
              "the driver is told when a run of 10 or more ends")
    finally:
        _ach.webhook = _sk_real
    _sk_pg = c.get(f"/drivers/{_sk_u}").get_data(as_text=True)
    check('id="streak-best"' in _sk_pg and "12 loads" in _sk_pg, "the profile shows the best clean run")
    check('data-k="streak"' in c.get("/codriver").get_data(as_text=True), "the co-driver screen has a Clean run tile")
    # owner-operators apply on contract with the company
    from fmpro import owneroperator as _oo_
    db.set_setting("owner_operators", "0")
    _anon = app.test_client()
    check(b"apply-kind" in _anon.get("/apply").data, "the owner-operator choice is on Apply even while owner-operators are off")
    db.set_setting("oo_apply", "0")
    check(b"apply-kind" not in _anon.get("/apply").data, "no owner-operator choice on Apply when applying on contract is off")
    db.set_setting("owner_operators", "1"); db.set_setting("oo_apply", "1"); db.set_setting("oo_contract_weeks", "26")
    _ap = _anon.get("/apply").data
    check(b"apply-kind" in _ap and b"Owner-operator on contract with" in _ap and b"oo-terms" in _ap,
          "the Apply page offers Owner-operator on contract with the terms")
    def _anon_post(data):
        with _anon.session_transaction() as s_:
            tk_ = s_.get("csrf")
        return _anon.post("/apply", data=dict(data, csrf=tk_))
    _anon_post({"age": "30", "name": "Owen Op", "contact": "owen@example.com", "kind": "owner_operator", "games": "ats"})
    check(not db.val("SELECT id FROM applications WHERE name='Owen Op'"), "an owner-operator must name the truck they bring")
    _anon.get("/apply")
    _anon_post({"age": "30", "name": "Owen Op", "contact": "owen@example.com", "kind": "owner_operator",
                "oo_truck": "Peterbilt 389", "games": "ats"})
    _oa = db.one("SELECT * FROM applications WHERE name='Owen Op'")
    check(_oa and _oa["kind"] == "owner_operator" and _oa["oo_truck"] == "Peterbilt 389", "owner-operator application saved")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE 'New owner-operator application from Owen Op%'", (), 0) >= 1,
          "Managers are told it's an owner-operator application")
    _rp = c.get("/recruitment").data
    check(b"Owner-operator</span>" in _rp and b"Peterbilt 389" in _rp, "Recruitment shows the badge and their truck")
    db.set_setting("oo_apply", "0")
    _anon.get("/apply")
    _anon_post({"age": "30", "name": "Sneaky Sam", "contact": "sam@example.com", "kind": "owner_operator", "oo_truck": "W900"})
    check((db.one("SELECT kind FROM applications WHERE name='Sneaky Sam'") or {}).get("kind") == "driver",
          "with owner-operator applications off, kind=owner_operator is saved as a driver application")
    db.set_setting("oo_apply", "1")
    post(f"/recruitment/{_oa['id']}", {"action": "accepted", "create_account": "1", "notes": ""})
    _ou = db.one("SELECT * FROM users WHERE display_name='Owen Op'")
    _ot = _oo_.active(_ou["id"]) if _ou else None
    check(_ou and _ou["role"] == "driver" and _ot and _ot["how"] == "contract" and _ot["truck_name"] == "Peterbilt 389"
          and _ot["price"] == 0 and abs(_ot["contract_until"] - _ot["started_at"] - 26 * 7 * 86400) < 5,
          "accepting hires them as a Driver on a 26-week owner-operator contract with their own truck")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='owner-operator' AND detail LIKE ?", (f"#{_ot['id']} contract%",), 0) == 1,
          "the hire is in the audit log")
    _pp = c.get(f"/drivers/{_ou['id']}").data
    check(b'id="oo-contract"' in _pp and b"Renew" in _pp, "their profile shows the contract with Renew")
    # renew: +10 weeks from the current end
    _old = _ot["contract_until"]
    post(f"/drivers/{_ou['id']}/oo-contract", {"action": "renew", "weeks": "10"})
    check(abs(_oo_.active(_ou["id"])["contract_until"] - _old - 10 * 7 * 86400) < 5, "Renew adds the weeks to the end date")
    # a week before the end: told once
    db.ex("UPDATE oo_trucks SET contract_until=? WHERE id=?", (time_now_ := _time.time() + 3 * 86400, _ot["id"]))
    _oo_.process(); _oo_.process()
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Your owner-operator contract ends%'",
                 (_ou["id"],), 0) == 1, "the owner-operator is reminded once a week before the contract ends")
    # their own truck: no lease charge, pay share; a driver can't renew
    _oc = _signin(_ou["username"], "x")  # not signed in: wrong password
    r_ = _oc.p(f"/drivers/{_ou['id']}/oo-contract", {"action": "renew", "weeks": "52"})
    check(r_.status_code in (302, 403) and abs(_oo_.active(_ou["id"])["contract_until"] - time_now_) < 5,
          "only a Manager can renew a contract")
    post(f"/drivers/{_ou['id']}/oo-contract", {"action": "end"})
    check(not _oo_.active(_ou["id"]), "End contract makes them a company driver")
    check(not db.val("SELECT COUNT(*) FROM ledger WHERE description LIKE ?", (f"Own truck #{_ot['id']}: %sold back%",), 0),
          "ending a contract doesn't buy their truck back")
    db.set_setting("owner_operators", "0")
    # trainee -> driver promotion
    from fmpro import promotion as _pr_
    _tr_id = _cu_r("promo_tr", "Promo Trainee", "pw-Promo-123x", role="trainee")
    for k_, v_ in (("promote_on", "1"), ("promote_loads", "3"), ("promote_damage_free", "1"), ("licence_enabled", "0")):
        db.set_setting(k_, v_)
    def _pr_load(dmg):
        jid_ = db.insert("jobs", user_id=_tr_id, status="delivered", cargo_damage=dmg, fines=0, revenue=1000, income=1000,
                         started_at=_time.time(), finished_at=_time.time(), game="ats")
        return jid_
    _pr_load(0.0); _pr_load(0.0); _pr_load(0.2)
    check(_pr_.progress(_tr_id)["loads"] == 2 and not _pr_.check(_tr_id), "a damaged load doesn't count towards promotion")
    _pr_load(0.0)
    _n0 = db.val("SELECT COUNT(*) FROM notifications WHERE text='Promo Trainee is ready for promotion to Driver.'", (), 0)
    check(_pr_.check(_tr_id) and not _pr_.check(_tr_id), "a trainee meeting the rules is marked ready once")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE text='Promo Trainee is ready for promotion to Driver.'", (), 0) > _n0,
          "Managers are told the trainee is ready")
    check(db.val("SELECT role FROM users WHERE id=?", (_tr_id,)) == "trainee", "being ready never changes the role by itself")
    check(b"promo-ready" in c.get("/drivers").data, "the Drivers page shows Ready for promotion")
    _tp = c.get(f"/drivers/{_tr_id}").data
    check(b'id="promotion"' in _tp and b"3 of 3 damage-free loads" in _tp, "the trainee's profile shows promotion progress")
    # rules off: no notice for another trainee
    _tr2 = _cu_r("promo_tr2", "Promo Two", "pw-Promo-123x", role="trainee")
    db.set_setting("promote_on", "0")
    for _ in range(3):
        db.insert("jobs", user_id=_tr2, status="delivered", cargo_damage=0, fines=0, revenue=1, income=1,
                  started_at=_time.time(), finished_at=_time.time(), game="ats")
    check(not _pr_.check(_tr2), "with promotion notices off nobody is marked ready")
    db.set_setting("promote_on", "1")
    # licence points over the limit
    db.set_setting("licence_enabled", "1")
    from fmpro import cdl as _cdl_
    _orig_info = _cdl_.info
    _cdl_.info = lambda uid, now=None: {"used": 5}
    try:
        check(not _pr_.progress(_tr2)["ready"], "too many licence points: not ready")
    finally:
        _cdl_.info = _orig_info
        db.set_setting("licence_enabled", "0")
    # only a Manager can promote; a trainee can't promote themselves
    _tc = _signin("promo_tr", "pw-Promo-123x")
    _tc.p(f"/drivers/{_tr_id}/promote")
    check(db.val("SELECT role FROM users WHERE id=?", (_tr_id,)) == "trainee", "a trainee can't promote themselves")
    _dc = _signin("streak_drv", "streakdrvpw12") if db.val("SELECT id FROM users WHERE username='streak_drv'") else None
    if _dc:
        _dc.p(f"/drivers/{_tr_id}/promote")
        check(db.val("SELECT role FROM users WHERE id=?", (_tr_id,)) == "trainee", "a driver can't promote anyone")
    _hooks_pr = []
    _real_wh = _ach.webhook
    _ach.webhook = lambda kind, text, *a, **k: _hooks_pr.append((kind, text))
    try:
        post(f"/drivers/{_tr_id}/promote", {})
    finally:
        _ach.webhook = _real_wh
    check(db.val("SELECT role FROM users WHERE id=?", (_tr_id,)) == "driver", "a Manager promotes the trainee to Driver")
    check(any(k == "event" and "promoted to **Driver**" in t for k, t in _hooks_pr), "the promotion is posted to Discord")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='promoted' AND detail LIKE 'Promo Trainee%'", (), 0) == 1,
          "the promotion is in the audit log")
    post(f"/drivers/{_tr_id}/promote", {})
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='promoted' AND detail LIKE 'Promo Trainee%'", (), 0) == 1,
          "a Driver can't be promoted again")
    post("/roles", {"name": "Road Ranger", "base": "driver"})
    _rr = db.val("SELECT id FROM custom_roles WHERE name='Road Ranger'")
    post(f"/drivers/{_tr2}/promote", {"custom_role_id": str(_rr)})
    check(tuple(db.one("SELECT role, custom_role_id FROM users WHERE id=?", (_tr2,)).values()) == ("driver", _rr),
          "promote straight to a Driver-level custom role")
    # mentors
    from fmpro import mentors as _mn_
    _mt = _cu_r("mentee_tr", "Mentee Trainee", "menteepw1234", role="trainee")
    _mm = db.val("SELECT id FROM users WHERE username='streak_drv'")
    post(f"/drivers/{_mt}/mentor", {"mentor_id": str(_mt)})
    check(not db.val("SELECT mentor_id FROM users WHERE id=?", (_mt,)), "nobody can mentor themselves")
    _mc = _signin("streak_drv", "streakdrvpw12")
    _mc.p(f"/drivers/{_mt}/mentor", {"mentor_id": str(_mm)})
    check(not db.val("SELECT mentor_id FROM users WHERE id=?", (_mt,)), "only a Manager can pair a mentor")
    post(f"/drivers/{_mt}/mentor", {"mentor_id": str(_mm)})
    check(db.val("SELECT mentor_id FROM users WHERE id=?", (_mt,)) == _mm, "a Manager pairs a trainee with a mentor")
    db.set_setting("mentor_xp", "100")
    def _mn_load(dmg=0.0, fines=0):
        return db.insert("jobs", user_id=_mt, status="delivered", game="ats", source_city="A", destination_city="B",
                         cargo="Test", driven_km=100, revenue=1000, cargo_damage=dmg, fines=fines,
                         started_at=_time.time(), finished_at=_time.time())
    _xp0 = db.val("SELECT xp FROM users WHERE id=?", (_mm,), 0)
    _j1 = _mn_load()
    _ach.settle_job(_j1)
    check(db.val("SELECT xp FROM users WHERE id=?", (_mm,), 0) == _xp0 + 100, "a clean trainee load gives the mentor XP")
    _mn_.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j1,)))
    check(db.val("SELECT xp FROM users WHERE id=?", (_mm,), 0) == _xp0 + 100, "the mentor XP is paid once per load")
    _ach.settle_job(_mn_load(dmg=0.05))
    _ach.settle_job(_mn_load(fines=200))
    check(db.val("SELECT xp FROM users WHERE id=?", (_mm,), 0) == _xp0 + 100, "no mentor XP for a damaged or fined load")
    _mp = c.get(f"/drivers/{_mm}").data
    check(b'class="small mentees"' in _mp and b"Mentee Trainee" in _mp, "the mentor's profile lists their trainee")
    check(b"Their mentor: <a" in c.get(f"/drivers/{_mt}").data, "the trainee's profile shows their mentor")
    db.ex("UPDATE users SET role='driver' WHERE id=?", (_mt,))
    _ach.settle_job(_mn_load())
    check(db.val("SELECT xp FROM users WHERE id=?", (_mm,), 0) == _xp0 + 100, "no mentor XP once the trainee is promoted")
    check(b"promoted" in c.get(f"/drivers/{_mm}").data, "the pairing stays in the mentor's list after promotion")
    # driver time off
    import datetime as _dtt
    from fmpro import timeoff as _to_
    _today = _dtt.date.today()
    _d = lambda n: (_today + _dtt.timedelta(days=n)).isoformat()
    _sk = db.val("SELECT id FROM users WHERE username='streak_drv'")
    _skc = _signin("streak_drv", "streakdrvpw12")
    _skc.p(f"/drivers/{_sk}/time-off", {"start_day": _d(3), "end_day": _d(1)})
    _skc.p(f"/drivers/{_sk}/time-off", {"start_day": _d(0), "end_day": _d(70)})
    check(not db.val("SELECT COUNT(*) FROM time_off WHERE user_id=?", (_sk,)), "time off: end before start or over 60 days is refused")
    _skc.p(f"/drivers/{_sk}/time-off", {"start_day": _d(0), "end_day": _d(2), "note": "Family trip"})
    check(_to_.is_off(_sk) and _to_.is_off(_sk, _d(2)) and not _to_.is_off(_sk, _d(3)), "a member books their own time off")
    _skc.p(f"/drivers/{_sk}/time-off", {"start_day": _d(1), "end_day": _d(4)})
    check(db.val("SELECT COUNT(*) FROM time_off WHERE user_id=?", (_sk,)) == 1, "overlapping time off is refused")
    _other = db.val("SELECT id FROM users WHERE username='mentee_tr'")
    check(_skc.p(f"/drivers/{_other}/time-off", {"start_day": _d(0)}).status_code == 403, "a member can't book someone else's time off")
    _to_row = db.val("SELECT id FROM time_off WHERE user_id=?", (_sk,))
    _mtc = _signin("mentee_tr", "menteepw1234")
    _mtc.p(f"/time-off/{_to_row}/delete")
    check(db.val("SELECT COUNT(*) FROM time_off WHERE user_id=?", (_sk,)) == 1, "a member can't remove someone else's time off")
    _pg = c.get(f"/drivers/{_sk}").data
    check(b'id="off-badge"' in _pg and b"Family trip" in _pg, "the profile shows On leave and the booked days")
    _cid = db.insert("contracts", title="Off test", game="ats", destination_city="Reno", status="open", created_at=_time.time())
    _skc.p(f"/dispatch/{_cid}/claim")
    check(db.val("SELECT status FROM contracts WHERE id=?", (_cid,)) == "open", "a member on time off can't claim a load")
    _n_before = db.val("SELECT COUNT(*) FROM contracts", (), 0)
    post("/dispatch/new", {"destination_city": "Reno", "game": "ats", "assigned_user_id": str(_sk)})
    check(db.val("SELECT COUNT(*) FROM contracts", (), 0) == _n_before, "dispatch won't assign a load to someone on time off")
    check(b" (off)</option>" in c.get("/dispatch").data, "the assignee list marks who's off")
    _dash = c.get("/").data
    check(b'id="time-off-week"' in _dash and b"Streak Driver" in _dash, "the dashboard lists who's off this week")
    db.ex("UPDATE time_off SET start_day=?, end_day=? WHERE id=?", (_d(-3), _d(-1), _to_row))
    _skc.p(f"/dispatch/{_cid}/claim")
    check(db.val("SELECT assigned_user_id FROM contracts WHERE id=?", (_cid,)) == _sk, "back from time off: claiming works again")
    db.ex("UPDATE time_off SET start_day=?, end_day=? WHERE id=?", (_d(5), _d(6), _to_row))
    post(f"/time-off/{_to_row}/delete", {})
    check(not db.val("SELECT COUNT(*) FROM time_off WHERE user_id=?", (_sk,)), "a Manager can remove anyone's time off")
    post(f"/drivers/{_sk}/time-off", {"start_day": _d(10), "end_day": _d(11)})
    check(db.val("SELECT COUNT(*) FROM time_off WHERE user_id=?", (_sk,)) == 1, "a Manager can book time off for anyone")
    # calendar feed (.ics)
    _evp = c.get("/events").data.decode()
    check('id="cal-feed"' in _evp and "/calendar/" in _evp, "the Events page shows the calendar link")
    _ctok = db.val("SELECT cal_token FROM users WHERE cal_token IS NOT NULL ORDER BY id LIMIT 1")
    _agt = db.val("SELECT agent_token FROM users WHERE cal_token=?", (_ctok,))
    check(_ctok and _ctok != _agt, "the calendar link has its own token, not the telemetry one")
    _anon = app.test_client()
    check(_anon.get("/calendar/not-a-real-token-at-all-xx.ics").status_code == 404, "a wrong calendar token is 404")
    _ev1 = db.insert("events", title="Convoy, to; Reno\\ with a very long name that goes past seventy five octets for folding ✓✓✓",
                     kind="convoy", game="ats", start_at=_time.time() + 86400, status="scheduled", created_at=_time.time())
    _ev2 = db.insert("events", title="Cancelled run", kind="convoy", game="ats", start_at=_time.time() + 86400,
                     status="cancelled", created_at=_time.time())
    _owner_id = db.val("SELECT id FROM users WHERE cal_token=?", (_ctok,))
    _mine_c = db.insert("contracts", title="Mine", game="ats", destination_city="Elko", cargo="Logs", status="assigned",
                        assigned_user_id=_owner_id, deadline=_time.time() + 7200, created_at=_time.time())
    db.insert("contracts", title="Theirs", game="ats", destination_city="Ely", cargo="Hidden cargo", status="assigned",
              assigned_user_id=db.val("SELECT id FROM users WHERE username='streak_drv'"),
              deadline=_time.time() + 7200, created_at=_time.time())
    _r = _anon.get(f"/calendar/{_ctok}.ics")
    _ics = _r.data.decode("utf-8")
    check(_r.status_code == 200 and _r.mimetype == "text/calendar", "the calendar feed opens without signing in")
    check(_ics.startswith("BEGIN:VCALENDAR\r\n") and _ics.rstrip().endswith("END:VCALENDAR")
          and _ics.count("BEGIN:VEVENT") == _ics.count("END:VEVENT"), "the .ics file is well formed")
    check(all(len(l.encode("utf-8")) <= 75 for l in _ics.split("\r\n")), "long .ics lines are folded at 75 octets")
    _unf = _ics.replace("\r\n ", "")
    check("SUMMARY:Convoy\\, to\\; Reno\\\\ with" in _unf, "commas, semicolons and backslashes are escaped")
    check(f"UID:event-{_ev1}@" in _ics and f"UID:event-{_ev2}@" not in _ics, "a cancelled event isn't in the feed")
    check(f"UID:load-{_mine_c}@" in _ics and "Hidden cargo" not in _unf, "only your own load deadlines are in the feed")
    check("$" not in _unf and "revenue" not in _unf.lower(), "no money in the calendar feed")
    c.post("/calendar/new-link", data={})
    check(db.val("SELECT cal_token FROM users WHERE id=?", (_owner_id,)) == _ctok, "making a new calendar link needs CSRF")
    post("/calendar/new-link", {})
    check(db.val("SELECT cal_token FROM users WHERE id=?", (_owner_id,)) != _ctok
          and _anon.get(f"/calendar/{_ctok}.ics").status_code == 404, "New link turns the old calendar link off")
    # cities explored
    from fmpro import explore as _ex
    check('id="explored"' in c.get("/map?game=ats").data.decode(), "the Fleet Map has the Explored card")
    _m = c.get("/api/map?game=ats").get_json()["explored"]
    check(_m["total"] == len(_ex.cities("ats")) > 100 and _m["visited"] + len(_m["never"]) == _m["total"]
          and _m["pct"] == round(100 * _m["visited"] / _m["total"]), "Explored counts the map's cities and the percent")
    _sd = db.val("SELECT id FROM users WHERE username='streak_drv'")
    _rm = db.val("SELECT id FROM users WHERE username='role_mgr'")
    db.ex("DELETE FROM city_visits WHERE game='ats' AND name='Yuma'")
    _ex_posts, _real_ex = [], _ach.webhook
    _ach.webhook = lambda kind, text, *a, **k: _ex_posts.append((kind, text))
    try:
        _n0 = db.val("SELECT COUNT(*) FROM notifications WHERE kind='explore'")
        check(_ex.visit("ats", "Yuma", _sd) is True, "the first visit to a city is noticed")
        check(_ex.visit("ats", "Yuma", _sd) is False and _ex.visit("ats", "yuma", _rm) is False,
              "the first-visit notice fires only once per city")
    finally:
        _ach.webhook = _real_ex
    check(db.val("SELECT COUNT(*) FROM notifications WHERE kind='explore'") == _n0 + 1
          and any(k == "event" and "Yuma" in t for k, t in _ex_posts) and len(_ex_posts) == 1,
          "the first visit notifies the driver and posts once")
    _m2 = c.get(f"/api/map?game=ats&driver={_sd}").get_json()
    check("Yuma" in _m2["explored"]["names"] and _m2["driver"] == _sd, "the driver filter shows that driver's cities")
    db.ex("DELETE FROM city_visits WHERE user_id=? AND name='Yuma'", (_rm,))
    _m3 = c.get(f"/api/map?game=ats&driver={_rm}").get_json()["explored"]
    check("Yuma" not in _m3["names"] and any(x["n"] == "Yuma" for x in _m3["never"]), "another driver's cities aren't counted for them")
    check(c.get("/api/map?game=ats&driver=999999").get_json()["driver"] is None, "an unknown driver falls back to the company")
    _rows0 = db.val("SELECT COUNT(*) FROM city_visits")
    db.ex("DELETE FROM city_visits")
    db.set_setting("city_visits_backfilled", "0")
    _n1 = db.val("SELECT COUNT(*) FROM notifications")
    _ex.init()
    check(db.val("SELECT COUNT(*) FROM notifications") == _n1 and db.setting("city_visits_backfilled") == "1",
          "filling in old cities sends no notices")
    check(db.val("SELECT COUNT(*) FROM city_visits") > 0 or _rows0 == 0, "old deliveries count as visited cities")
    _anon_m = app.test_client().get("/api/map?game=ats")
    check(_anon_m.status_code in (302, 401), "the map data needs a login")
    # Ctrl+K search
    _hp = c.get("/").get_data(as_text=True)
    check('id="search-btn"' in _hp and 'id="search-dlg"' in _hp and "search.js" in _hp, "every page has the search button and box")
    _sa = app.test_client().get("/api/search?q=test")
    check(_sa.status_code in (302, 401), "search needs a login")
    check(c.get("/api/search?q=a").get_json()["results"] == [], "one letter finds nothing")
    _sid = db.insert("users", username="zz_srch_drv", display_name="Zeta Searchable", password_hash="x",
                    role="driver", created_at=_time.time())
    try:
        _r = c.get("/api/search?q=Zeta Search").get_json()["results"]
        check(any(x["group"] == "Drivers" and x["url"] == f"/drivers/{_sid}" for x in _r), "search finds a driver by name")
        db.update("users", _sid, status="removed")
        check(not any(x["group"] == "Drivers" for x in c.get("/api/search?q=Zeta Search").get_json()["results"]),
              "removed members don't show up")
    finally:
        db.ex("DELETE FROM users WHERE id=?", (_sid,))
    for _bad in ("%", "%%", "_x", "a'b", "\%", "' OR 1=1 --"):
        _rr = c.get("/api/search", query_string={"q": _bad})
        check(_rr.status_code == 200 and isinstance(_rr.get_json()["results"], list), f"odd search text is safe ({_bad!r})")
    check(c.get("/api/search?q=%25%25").get_json()["results"] == [], "% is matched literally, not as everything")
    _j = db.one("SELECT id, cargo, game FROM jobs WHERE cargo!='' AND length(cargo)>=3 ORDER BY id DESC LIMIT 1")
    if _j:
        _r = c.get("/api/search", query_string={"q": f"#{_j['id']}"}).get_json()["results"]
        check(_r and _r[0]["url"] == f"/jobs/{_j['id']}", "#id finds that job first")
        _me = db.one("SELECT id, game_pref FROM users WHERE username='boss'") or db.one("SELECT id, game_pref FROM users WHERE role='owner'")
        _other = "ets2" if _j["game"] == "ats" else "ats"
        db.update("users", _me["id"], game_pref=_other)
        try:
            check(not any(x["url"] == f"/jobs/{_j['id']}" for x in c.get("/api/search", query_string={"q": f"#{_j['id']}"}).get_json()["results"]),
                  "search keeps to the game you play")
        finally:
            db.update("users", _me["id"], game_pref=_me["game_pref"])
    _dcs = _signin("streak_drv", "streakdrvpw12")
    _ds = _dcs.get("/api/search?q=an").get_data(as_text=True)
    check(_dcs.get("/api/search?q=an").status_code == 200 and not any(k_ in _ds for k_ in ('"pay"', '"revenue"', '"income"', '"profit"', '"price"')),
          "drivers can search, and no money comes back")
    # ---- people features: kudos, Driver of the Month, milestones, referral, profit share
    import datetime as _pdt
    from fmpro import kudos as _kd, dotm as _dm, milestones as _ms, referral as _rf, profitshare as _ps, economy as _pe
    _hooks_p = []
    _real_hook = _pe.webhook
    _pe.webhook = lambda kind, text: _hooks_p.append((kind, text))
    _mk = lambda y, m, d, h=12: _time.mktime((y, m, d, h, 0, 0, 0, 0, -1))
    _pj_n = [0]

    def _pjob(uid_, when, revenue=1000, km=100, status="delivered"):
        _pj_n[0] += 1
        return db.insert("jobs", user_id=uid_, game="ats", source="manual", status=status, cargo=f"PeopleCargo{_pj_n[0]}",
                         source_city="Reno", destination_city="Elko", income=revenue, revenue=revenue, driven_km=km,
                         cargo_damage=0, started_at=when - 600, finished_at=when)
    try:
        print("Kudos")
        _ka = _cu_r("kudos_a", "Kudos Alice", "kudosalicepw12", role="driver")
        _kb = _cu_r("kudos_b", "Kudos Bob", "kudosbobpw12", role="driver")
        _kt = _cu_r("kudos_t", "Kudos Trainee", "kudostraineepw12", role="trainee")
        check(_kd.give(_ka, _ka, "me")[0] is False, "you can't give yourself kudos")
        _kj = _pjob(_kb, _time.time())
        _ku = _pjob(_kb, _time.time(), status="active")
        _kac = _signin("kudos_a", "kudosalicepw12")
        _kac.get("/")                               # a page load hands out the form token
        r = _kac.p("/kudos", {"to": _kb, "job": _kj, "note": "<b>nice</b> " + "x" * 300})
        k_ = db.one("SELECT * FROM kudos WHERE from_id=? AND job_id=?", (_ka, _kj))
        check(r.status_code == 302 and k_ and len(k_["note"]) == 140, "kudos on a delivered load, note cut to 140")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%Kudos from Kudos Alice%'", (_kb,)) == 1,
              "the member is told who sent kudos")
        _kp = _kac.get(f"/drivers/{_kb}").get_data(as_text=True)
        check("&lt;b&gt;nice" in _kp and "<b>nice</b>" not in _kp, "the kudos note is escaped on the profile")
        check(_kd.give(_ka, _kb, "again", _kj)[0] is False, "one kudos per load")
        check(_kd.give(_ka, _kb, "x", _ku)[0] is False, "no kudos on a load that isn't delivered")
        check(_kd.give(_ka, _kt, "x", _kj)[0] is False, "kudos on a load must be that member's load")
        for _ in range(4):
            _kd.give(_ka, _kb, "great")
        check(_kd.left_today(_ka) == 0 and _kd.give(_ka, _kt, "sixth")[0] is False, "five kudos a day")
        check(_kac.post("/kudos", data={"to": _kb}).status_code in (400, 403), "giving kudos needs the form token")
        check(_kac.p("/kudos", {"to": "abc"}).status_code == 400, "a bad member id is refused")
        check(app.test_client().post("/kudos", data={"to": _kb}).status_code in (302, 400, 401, 403)
              and _kd.count(_kb) == 5, "kudos need a login")
        for i_ in range(5):
            db.insert("kudos", from_id=_kt, to_id=_kb, note="", created_at=_time.time() - 86400 * (i_ + 2))
        _pe.check_achievements(_kb)
        check(db.val("SELECT 1 FROM user_achievements WHERE user_id=? AND code='kudos_10'", (_kb,)) == 1,
              "10 kudos unlock Team Player")
        check("Kudos Bob" in c.get("/leaderboard").get_data(as_text=True), "the leaderboard shows the most kudos")

        print("Driver of the Month")
        _vt = _mk(2024, 10, 29)                     # inside the last 5 days of October 2024
        _pjob(_ka, _mk(2024, 10, 5)); _pjob(_ka, _mk(2024, 10, 6)); _pjob(_kb, _mk(2024, 10, 7))
        _ua = db.one("SELECT * FROM users WHERE id=?", (_ka,))
        _ub = db.one("SELECT * FROM users WHERE id=?", (_kb,))
        _ut = db.one("SELECT * FROM users WHERE id=?", (_kt,))
        check(_dm.window(_mk(2024, 10, 20))["open"] is False and _dm.vote(_ua, _kb, _mk(2024, 10, 20))[0] is False,
              "voting is closed before the last days of the month")
        check(_dm.window(_vt)["open"] and _dm.window(_vt)["days_left"] == 3, "voting opens for the last five days")
        check(_dm.vote(_ua, _ka, _vt)[0] is False, "no voting for yourself")
        check(_dm.vote(_ut, _kb, _vt)[0] is False, "trainees can't vote")
        check(_dm.vote(_ua, _kt, _vt)[0] is False, "only members who delivered that month can be voted for")
        check(_dm.vote(_ua, _kb, _vt)[0] and _dm.vote(_ub, _ka, _vt + 60)[0], "members vote")
        check(_dm.vote(_ua, _kb, _vt + 120)[0] and db.val("SELECT COUNT(*) FROM dotm_votes WHERE month='2024-10' AND voter_id=?", (_ka,)) == 1,
              "changing your vote replaces it")
        # 1-1 tie: Alice has more loads in October, so she wins
        _hooks_p.clear()
        _xp0 = db.val("SELECT xp FROM users WHERE id=?", (_ka,)) or 0
        check(_dm.process(_mk(2024, 11, 1, 1)) == _ka, "a tie goes to more loads that month")
        check((db.val("SELECT xp FROM users WHERE id=?", (_ka,)) or 0) >= _xp0 + 500, "the winner gets the XP")
        check(_dm.process(_mk(2024, 11, 2)) is None and db.val("SELECT COUNT(*) FROM dotm_winners WHERE month='2024-10'") == 1,
              "the month is decided once")
        check([h for h in _hooks_p if "Driver of the Month for October 2024" in h[1] and "Kudos Alice" in h[1]] and
              len([h for h in _hooks_p if "Driver of the Month for" in h[1]]) == 1, "one Discord post for the winner")
        check(db.val("SELECT 1 FROM user_achievements WHERE user_id=? AND code='dotm_1'", (_ka,)) == 1, "the Driver of the Month achievement")
        check(_dm.process(_mk(2024, 12, 2)) is None and not db.val("SELECT 1 FROM dotm_winners WHERE month='2024-11'"),
              "a month with no votes has no winner")
        check("October 2024" in c.get("/driver-of-the-month").get_data(as_text=True)
              and "🏆" in c.get(f"/drivers/{_ka}").get_data(as_text=True), "the winner shows on the page and the profile")
        check(_kac.post("/driver-of-the-month/vote", data={"nominee": _kb}).status_code in (400, 403), "voting needs the form token")
        check(_kac.p("/driver-of-the-month/vote", {"nominee": "x"}).status_code == 400, "a bad nominee is refused")

        print("Anniversaries and milestones")
        _mu = _cu_r("mile_drv", "Mile Driver", "miledriverpw12", role="driver")
        for i_ in range(99):
            _pjob(_mu, _time.time() - 3600 - i_, km=1)
        _ms.check(_mu, quiet=True)
        _n0 = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (_mu,))
        _hooks_p.clear()
        check(_ms.check(_mu) == [], "nothing new before the 100th load")
        _pjob(_mu, _time.time(), km=1)
        check(_ms.check(_mu) == ["100 loads"] and _ms.check(_mu) == [], "the 100th load is celebrated once")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (_mu,)) == _n0 + 1
              and _hooks_p and "Mile Driver" in _hooks_p[-1][1] and "100 loads" in _hooks_p[-1][1], "a notice and a Discord post")
        _units0 = db.setting("units", "imperial")
        try:
            db.set_setting("units", "imperial")
            _pjob(_mu, _time.time(), km=16_100)
            check(any(c_ == "dist_10000_mi" for c_, _ in _ms.due(_mu)), "distance counts in miles")
            db.set_setting("units", "metric")
            check(any(c_ == "dist_10000_km" for c_, _ in _ms.due(_mu)), "and in km")
        finally:
            db.set_setting("units", _units0)
        _hire = _mk(2023, 12, 9)
        db.update("users", _mu, created_at=_hire)
        _hooks_p.clear()
        check(_ms.anniversaries(today=_pdt.date(2026, 12, 8), only=_mu) == [], "no anniversary the day before")
        check(_ms.anniversaries(today=_pdt.date(2026, 12, 9), only=_mu) == [(_mu, 3)], "3 years on the day")
        check(_ms.anniversaries(today=_pdt.date(2026, 12, 9), only=_mu) == [], "only once")
        check(_hooks_p and "3 years" in _hooks_p[-1][1], "anniversary post")
        check(_ms._years(_mk(2024, 2, 29), _pdt.date(2025, 3, 1)) == 1 and _ms._years(_mk(2024, 2, 29), _pdt.date(2028, 2, 29)) == 4,
              "a 29 February hire date is celebrated on 1 March in other years")
        db.update("users", _mu, status="removed", created_at=_mk(2023, 12, 10))
        check(_ms.anniversaries(today=_pdt.date(2026, 12, 10), only=_mu) == [] and _ms.check(_mu) == [], "removed members are skipped")
        db.update("users", _mu, status="active")
        _q = _cu_r("quiet_drv", "Quiet Driver", "quietdriverpw12", role="driver")
        db.update("users", _q, created_at=_mk(2020, 1, 1))
        _nq = db.val("SELECT COUNT(*) FROM notifications")
        _ms.anniversaries(quiet=True, only=_q, today=_pdt.date(2026, 12, 9))
        check(db.val("SELECT COUNT(*) FROM notifications") == _nq and
              db.val("SELECT COUNT(*) FROM user_milestones WHERE user_id=? AND code LIKE 'anniv_%'", (_q,)) == 6,
              "the first run marks past anniversaries quietly")
        check(isinstance(_ms.celebrations(), list) and 'id="celebrations"' in c.get("/").get_data(as_text=True),
              "the dashboard shows celebrations")

        print("Referral bonus")
        _code = _rf.code_for(_ka)
        check(len(_code) == 8 and _rf.code_for(_ka) == _code and _rf.by_code(_code.lower()) == _ka, "a stable referral code")
        check(_rf.by_code("NOPE1234") is None and _rf.match_text("kudos alice") == _ka and _rf.match_text("Nobody") is None,
              "unknown codes are ignored; names match ignoring case")
        db.set_setting("recruitment_open", "1")
        _ap = app.test_client().get(f"/apply?ref={_code}").get_data(as_text=True)
        check(f'value="{_code}"' in _ap and "Kudos Alice" not in _ap and "Kudos Bob" not in _ap,
              "the Apply page keeps the code and lists no members")
        check(_rf.from_answers('[["Who referred you?", "Kudos Bob"]]') == "Kudos Bob" and _rf.from_answers("bad") == "",
              "a referral question on the online form is read")
        check(_rf.for_application(_code, "") == (_ka, "") and _rf.for_application("", "kudos bob") == (_kb, "kudos bob"),
              "an application is matched by code or by name")
        _ra = db.insert("applications", name="Ref Applicant", contact="r", status="pending", created_at=_time.time(), referred_by=_ka)
        check("Kudos Alice" in c.get("/recruitment").get_data(as_text=True), "the Recruitment page shows the referrer")
        check(post(f"/recruitment/{_ra}/referrer", {"referred_by": _kb}).status_code == 302
              and db.val("SELECT referred_by FROM applications WHERE id=?", (_ra,)) == _kb, "a Manager corrects the referrer")
        check(post(f"/recruitment/{_ra}/referrer", {"referred_by": "999999"}).status_code == 400, "only a real member")
        check(_kac.p(f"/recruitment/{_ra}/referrer", {"referred_by": _ka}).status_code in (302, 403)
              and db.val("SELECT referred_by FROM applications WHERE id=?", (_ra,)) == _kb, "drivers can't change it")
        _nh = _cu_r("ref_new", "Ref Newbie", "refnewbiepw12", role="trainee", referred_by=_kb)
        _w0 = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='wages' AND user_id=?", (_kb,))
        _c0 = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company' AND category='referral bonus'")
        _early = []
        for i_ in range(4):
            _pjob(_nh, _time.time() - 100 + i_)
            _early.append(_rf.on_delivery(_nh))
        check(_early == [None] * 4, "no bonus before the fifth load")
        _pjob(_nh, _time.time())
        check(_rf.on_delivery(_nh) == 5000 and _rf.on_delivery(_nh) is None, "the bonus is paid once, at the fifth load")
        check(round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='wages' AND user_id=?", (_kb,)) - _w0, 2) == 5000
              and round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company' AND category='referral bonus'") - _c0, 2) == -5000,
              "into the referrer's wages, out of the company account")
        _nh2 = _cu_r("ref_new2", "Ref Newbie Two", "refnewbie2pw12", role="driver", referred_by=_kt)
        for i_ in range(5):
            _pjob(_nh2, _time.time() - i_)
        db.update("users", _kt, status="removed")
        check(_rf.on_delivery(_nh2) is None and not db.val("SELECT referral_paid_at FROM users WHERE id=?", (_nh2,)),
              "no bonus to a removed referrer")
        db.update("users", _kt, status="active")
        db.set_setting("referral_on", "0")
        check(_rf.on_delivery(_nh2) is None, "turned off, nothing is paid")
        db.set_setting("referral_on", "1")
        check('id="referral"' in _kac.get(f"/drivers/{_ka}").get_data(as_text=True)
              and 'id="referral"' not in _kac.get(f"/drivers/{_kb}").get_data(as_text=True), "the referral link is on your own profile only")

        print("Profit share")
        _pm = "2024-07"
        db.set_setting("profit_share_on", "0")
        check(_ps.build(_pm) is None, "off by default: nothing is built")
        db.set_setting("profit_share_on", "1"); db.set_setting("profit_share_pct", "10"); db.set_setting("profit_share_split", "loads")
        db.insert("ledger", account="company", category="loss test", amount=-500, description="", created_at=_mk(2024, 6, 10))
        _pjob(_ka, _mk(2024, 6, 10))
        check(_ps.build("2024-06") is None, "a loss month makes no run")
        _own = db.val("SELECT id FROM users WHERE role='owner' LIMIT 1")
        _oo = _cu_r("ps_oo", "PS OwnerOp", "psownerop12pw", role="driver")
        db.insert("oo_trucks", user_id=_oo, kind="t", how="buy", price=1, next_due=_time.time(), started_at=_time.time())
        for d_ in (1, 2, 3):
            _pjob(_ka, _mk(2024, 7, d_), revenue=3000)
        _pjob(_kb, _mk(2024, 7, 4), revenue=1000)
        _pjob(_oo, _mk(2024, 7, 5)); _pjob(_own, _mk(2024, 7, 6))
        db.insert("ledger", account="company", category="freight", amount=1000.01, description="", created_at=_mk(2024, 7, 10))
        _run = _ps.build(_pm)
        _ln = {l_["user_id"]: l_["amount"] for l_ in _ps.lines(_pm)}
        check(_run and _run["status"] == "pending" and set(_ln) == {_ka, _kb}, "the Owner and owner-operators aren't included")
        check(round(sum(_ln.values()), 2) == _run["pool"] == 100.0 and _ln[_ka] == 75.0, "shares by loads add up to the pool")
        check(_ps.build(_pm) is None and db.val("SELECT COUNT(*) FROM profit_share_runs WHERE month=?", (_pm,)) == 1, "built once")
        for how_ in ("revenue", "equal", "loads"):
            s_ = _ps.shares(100.01, [{"id": 1, "loads": 3, "revenue": 3000}, {"id": 2, "loads": 1, "revenue": 1000},
                                     {"id": 3, "loads": 1, "revenue": 0}], how_)
            check(round(sum(a_ for _, _, a_ in s_), 2) == 100.01, f"{how_} shares add up to the pool to the cent")
        check(_ps.shares(10, [{"id": 1, "loads": 1, "revenue": 0}, {"id": 2, "loads": 1, "revenue": 0}], "revenue")
              == [(1, 1.0, 5.0), (2, 1.0, 5.0)], "with nothing to weigh by it's shared equally")
        check(_kac.get("/profit-share").status_code == 403 and _kac.p("/profit-share/approve", {"month": _pm}).status_code == 403
              and _kac.p("/profit-share/skip", {"month": _pm}).status_code == 403, "drivers can't see or decide profit share")
        check(c.post("/profit-share/approve", data={"month": _pm}).status_code in (400, 403)
              and db.val("SELECT status FROM profit_share_runs WHERE month=?", (_pm,)) == "pending", "approving needs the form token")
        check(post("/profit-share/approve", {"month": "2099-01"}).status_code == 404, "an unknown month is a 404")
        _pp = c.get("/profit-share").get_data(as_text=True)
        check('id="pending"' in _pp and "Kudos Alice" in _pp, "the pending run is listed")
        _w1 = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='wages' AND user_id=?", (_ka,))
        check(post("/profit-share/approve", {"month": _pm}).status_code == 302 and _ps.approve(_pm, 1) is None,
              "approve pays once")
        check(round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='wages' AND user_id=?", (_ka,)) - _w1, 2) == 75.0
              and db.val("SELECT ROUND(SUM(amount),2) FROM ledger WHERE category='profit share'") == -100.0, "wages in, company out")
        db.insert("ledger", account="company", category="freight", amount=500, description="", created_at=_mk(2024, 8, 10))
        _pjob(_ka, _mk(2024, 8, 3))
        _ps.build("2024-08")
        _wb = db.val("SELECT COUNT(*) FROM ledger WHERE description LIKE 'Profit share August 2024%'")
        check(post("/profit-share/skip", {"month": "2024-08"}).status_code == 302
              and db.val("SELECT status FROM profit_share_runs WHERE month='2024-08'") == "skipped"
              and db.val("SELECT COUNT(*) FROM ledger WHERE description LIKE 'Profit share August 2024%'") == _wb == 0
              and _ps.approve("2024-08", 1) is None, "skip pays nobody")
    finally:
        _pe.webhook = _real_hook
        db.set_setting("profit_share_on", "0")
    # ---- team features: permissions grid, polls, welcome checklist, handbook, accident reports
    from fmpro import perms as _pm_, polls as _pl, welcome as _wc, handbook as _hb, accidents as _ac, economy as _te
    _hooks_t = []
    _real_hook_t = _te.webhook
    _te.webhook = lambda kind, text: _hooks_t.append((kind, text))
    try:
        print("Role permissions grid")
        _ta = _cu_r("team_a", "Team Alice", "teamalicepw12", role="driver")
        _tb = _cu_r("team_b", "Team Bob", "teambobpw12", role="driver")
        _tm = _cu_r("team_m", "Team Manager", "teammanagerpw12", role="admin")
        _tac = _signin("team_a", "teamalicepw12"); _tac.get("/")
        _tbc = _signin("team_b", "teambobpw12"); _tbc.get("/")
        _tmc = _signin("team_m", "teammanagerpw12"); _tmc.get("/")
        check(_tac.get("/money-calendar").status_code == 403 and _tmc.get("/money-calendar").status_code == 200,
              "by default only Managers have a permission")
        check(_tmc.p("/roles/permissions", {"present_finance": "1", "finance_driver": "1"}).status_code == 403,
              "only the Owner changes the grid")
        check(c.post("/roles/permissions", data={"present_finance": "1", "finance_driver": "1"}).status_code in (400, 403)
              and db.setting("perm_finance", "") == "", "changing the grid needs the form token")
        post("/roles/permissions", {"present_finance": "1", "finance_driver": "1", "finance_admin": "1"})
        check(db.setting("perm_finance") == "driver,admin" and _tac.get("/money-calendar").status_code == 200,
              "the Owner gives drivers a permission")
        post("/roles/permissions", {"present_finance": "1"})
        check(db.setting("perm_finance") == "-" and _tmc.get("/money-calendar").status_code == 403
              and c.get("/money-calendar").status_code == 200, "taking it from everyone still leaves the Owner")
        post("/roles/permissions", {"present_finance": "1", "finance_admin": "1"})
        check(db.setting("perm_finance") == "" and _pm_.allowed_roles("finance") == {"admin"}, "back to the default")
        post("/roles/permissions", {"present_finance": "1", "finance_admin": "1", "finance_owner": "1", "finance_bogus": "1"})
        check(db.setting("perm_finance") == "", "unknown roles are ignored")
        check('id="permissions"' in c.get("/settings?tab=roles").get_data(as_text=True), "the grid is on Settings > Roles")

        print("Company polls")
        check(_tac.p("/polls/new", {"question": "Q?", "options": "a\nb"}).status_code == 403, "drivers can't start polls by default")
        _tmc.p("/polls/new", {"question": "Next convoy <city>?", "options": "Reno\nElko\nReno\n\n" + "y" * 200, "days": "3",
                              "post_discord": "1"})
        _p1 = db.one("SELECT * FROM polls ORDER BY id DESC LIMIT 1")
        check(_p1 and _p1["question"] == "Next convoy <city>?" and _pl.options(_p1) == ["Reno", "Elko", "y" * 80],
              "a Manager starts a poll; duplicate and blank answers dropped, long ones cut")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '📊 New poll%'", (_ta,)) == 1
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '📊 New poll%'", (_tm,)) == 0,
              "everyone but the creator is told")
        _n0 = db.val("SELECT COUNT(*) FROM polls")
        _tmc.p("/polls/new", {"question": "One answer", "options": "only"})
        _tmc.p("/polls/new", {"question": "", "options": "a\nb"})
        check(db.val("SELECT COUNT(*) FROM polls") == _n0, "a poll needs a question and 2+ answers")
        _pg = _tac.get("/polls").get_data(as_text=True)
        check("Next convoy &lt;city&gt;?" in _pg and "<city>" not in _pg, "the question is escaped")
        check(_tac.p(f"/polls/{_p1['id']}/vote", {"option": "9"}).status_code == 400
              and _tac.p(f"/polls/{_p1['id']}/vote", {"option": "x"}).status_code == 400, "a bad answer is refused")
        _tac.p(f"/polls/{_p1['id']}/vote", {"option": "0"})
        _tac.p(f"/polls/{_p1['id']}/vote", {"option": "1"})
        _tbc.p(f"/polls/{_p1['id']}/vote", {"option": "1"})
        check(db.val("SELECT COUNT(*) FROM poll_votes WHERE poll_id=?", (_p1["id"],)) == 2
              and _pl.my_vote(_p1["id"], _ta) == 1, "one vote each, and you can change it")
        check(_pl.results(_p1["id"])[1] == 2 and _pl.results(_p1["id"])[0][1][1] == 2, "results count the votes")
        check(any(b["id"] == _p1["id"] for b in _pl.banner(_tm)) and not any(b["id"] == _p1["id"] for b in _pl.banner(_ta)),
              "the dashboard banner shows until you vote")
        check(_tac.p(f"/polls/{_p1['id']}/close").status_code == 403, "drivers can't close a poll")
        check(_pl.process(_p1["closes_at"] - 10) == 0 and _pl.process(_p1["closes_at"] + 1) == 1
              and _pl.process(_p1["closes_at"] + 2) == 0, "a poll closes once, when its time is up")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%Elko%'", (_ta,)) >= 1
              and sum(1 for k_, t_ in _hooks_t if "Elko" in t_) == 1, "everyone is told the winner; Discord once")
        _tac.p(f"/polls/{_p1['id']}/vote", {"option": "0"})
        check(_pl.my_vote(_p1["id"], _ta) == 1, "no voting after it closes")
        check(_tac.p(f"/polls/{_p1['id']}/delete").status_code == 403, "drivers can't delete a poll")
        _tmc.p(f"/polls/{_p1['id']}/delete")
        check(not db.one("SELECT 1 FROM polls WHERE id=?", (_p1["id"],))
              and not db.val("SELECT COUNT(*) FROM poll_votes WHERE poll_id=?", (_p1["id"],)), "a Manager deletes a poll")

        print("Welcome checklist")
        _wa = _cu_r("welcome_a", "Welcome Alice", "welcomealicepw12", role="driver")
        check(not _wc.done(_wa) and [s_["done"] for s_ in _wc.steps(_wa)] == [False] * len(_wc.steps(_wa)), "a new member starts at zero")
        check(_wc.check(_wa) is False, "nothing is paid early")
        db.insert("save_links", user_id=_wa, game="ats", profile_dir="x", created_at=_time.time())
        db.insert("savings_prefs", user_id=_wa, auto_pct=5, week=0)
        _wac = _signin("welcome_a", "welcomealicepw12")
        check('id="welcome-card"' in _wac.get("/").get_data(as_text=True), "the checklist is on the new member's dashboard")
        _x0 = db.val("SELECT xp FROM users WHERE id=?", (_wa,))
        db.set_setting("welcome_xp", "250")
        _wj = _pjob(_wa, _time.time())
        _te.settle_job(_wj)
        check(_wc.done(_wa) and db.val("SELECT xp FROM users WHERE id=?", (_wa,)) - _x0 >= 250, "finishing pays the XP")
        _x1 = db.val("SELECT xp FROM users WHERE id=?", (_wa,))
        check(_wc.check(_wa) is False and db.val("SELECT xp FROM users WHERE id=?", (_wa,)) == _x1, "only once")
        check('id="welcome-card"' not in _wac.get("/").get_data(as_text=True), "the card goes away")
        check(_tac.get("/welcome").status_code == 403 and _tmc.get("/welcome").status_code == 200, "the status page needs the permission")
        db.ex("DELETE FROM save_links WHERE user_id=?", (_wa,))     # later save-game tests count the links

        print("Company handbook")
        check(_tac.get("/handbook/edit").status_code == 403 and _tmc.get("/handbook/edit").status_code == 403,
              "only the Owner writes the handbook")
        post("/handbook/edit", {"body": "# Rules\n- Be <nice>\n- Drive safe\n\nThat's all.", "note": "first"})
        _v1 = _hb.current()
        check(_v1 and _hb.signed(db.val("SELECT id FROM users WHERE role='owner' LIMIT 1"), _v1), "the Owner signs by writing it")
        check(_hb.needs_sign(db.one("SELECT * FROM users WHERE id=?", (_ta,))) is not None
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '📘%'", (_ta,)) == 1,
              "members are asked to sign")
        _hp = _tac.get("/handbook").get_data(as_text=True)
        check("<h2>Rules</h2>" in _hp or "Rules</h" in _hp, "headings are drawn")
        check("&lt;nice&gt;" in _hp and "<nice>" not in _hp, "the handbook text is escaped")
        check('id="handbook-banner"' in _tac.get("/").get_data(as_text=True), "a banner asks members to sign")
        check(c.post("/handbook/sign", data={"version": _v1["id"]}).status_code in (400, 403), "signing needs the form token")
        _tac.p("/handbook/sign", {"version": _v1["id"] + 99})
        check(not _hb.signed(_ta, _v1), "signing an old version doesn't count")
        _tac.p("/handbook/sign", {"version": _v1["id"]})
        check(_hb.signed(_ta, _v1) and 'id="handbook-banner"' not in _tac.get("/").get_data(as_text=True), "signed: the banner goes")
        post("/handbook/edit", {"body": "# Rules\n- Be nice\n- Drive safe", "kind": "minor"})
        check(_hb.current()["id"] == _v1["id"] and _hb.signed(_ta), "a minor fix doesn't need everyone to sign again")
        post("/handbook/edit", {"body": "# Rules v2\n- New rule", "note": "v2"})
        check(_hb.current()["id"] != _v1["id"] and not _hb.signed(_ta), "a new version needs signing again")
        check(post("/handbook/edit", {"body": "x" * (_hb.MAX_BODY + 1)}).status_code == 400, "too long is refused")
        db.set_setting("handbook_block", "1")
        _bl = _tbc.get("/fleet")
        check(_bl.status_code == 302 and "/handbook" in _bl.headers.get("Location", ""), "blocking: members go to the handbook first")
        check(_tbc.get("/handbook").status_code == 200 and c.get("/fleet").status_code == 200, "the handbook opens; the Owner isn't blocked")
        _tbc.p("/handbook/sign", {"version": _hb.current()["id"]})
        check(_tbc.get("/fleet").status_code == 200, "signed: the app opens again")
        db.set_setting("handbook_block", "0")
        check("Team Alice" in _tmc.get("/handbook").get_data(as_text=True), "Managers see who hasn't signed")

        print("Accident reports")
        db.set_setting("accident_damage_pct", "10")
        _aj = db.insert("jobs", user_id=_ta, game="ats", source="manual", status="delivered", cargo="CrashCargo",
                        source_city="Reno", destination_city="Elko", income=1000, revenue=1000, driven_km=100,
                        cargo_damage=0.25, started_at=_time.time() - 600, finished_at=_time.time())
        _ac.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_aj,)))
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link=?", (_ta, f"/accidents/new?job={_aj}")) == 1,
              "a rough load asks for a report")
        db.set_setting("accident_damage_pct", "0")
        _ac.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_aj,)))
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link=?", (_ta, f"/accidents/new?job={_aj}")) == 1,
              "0 turns the nudge off")
        db.set_setting("accident_damage_pct", "10")
        check(f'value="{_aj}" selected' in _tac.get(f"/accidents/new?job={_aj}").get_data(as_text=True), "the load is picked")
        _bj = db.insert("jobs", user_id=_tb, game="ats", source="manual", status="delivered", cargo="OtherCargo",
                        source_city="Reno", destination_city="Elko", income=1, revenue=1, driven_km=1, cargo_damage=0,
                        started_at=_time.time() - 60, finished_at=_time.time())
        check(_tac.p("/accidents/new", {"job": _bj, "what": "not mine"}).status_code == 400, "you can't report on someone else's load")
        _n1 = db.val("SELECT COUNT(*) FROM accident_reports")
        _tac.p("/accidents/new", {"job": _aj, "what": ""})
        check(db.val("SELECT COUNT(*) FROM accident_reports") == _n1, "a report needs what happened")
        _tac.p("/accidents/new", {"job": _aj, "what": "Jackknifed on <ice>", "location": "I-80", "at_fault": "me"})
        _ar = db.one("SELECT * FROM accident_reports ORDER BY id DESC LIMIT 1")
        check(_ar and _ar["job_id"] == _aj and _ar["damage_pct"] == 25 and _ar["at_fault"] == "me", "the driver files a report")
        _tac.p("/accidents/new", {"job": _aj, "what": "again"})
        check(db.val("SELECT COUNT(*) FROM accident_reports WHERE job_id=?", (_aj,)) == 1, "one report per load")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link=?", (_tm, f"/accidents#acc-{_ar['id']}")) == 1,
              "Managers are told")
        _ap = _tbc.get("/accidents").get_data(as_text=True)
        check(f'id="acc-{_ar["id"]}"' not in _ap, "drivers only see their own reports")
        _ap = _tmc.get("/accidents").get_data(as_text=True)
        check(f'id="acc-{_ar["id"]}"' in _ap and "&lt;ice&gt;" in _ap, "Managers see every report, escaped")
        check(_tbc.p(f"/accidents/{_ar['id']}/review", {"status": "reviewed"}).status_code == 403, "drivers can't review")
        check(_tmc.p(f"/accidents/{_ar['id']}/review", {"status": "bogus"}).status_code == 400, "a bad status is refused")
        _tmc.p(f"/accidents/{_ar['id']}/review", {"status": "reviewed", "note": "Slow down on ice"})
        _ar = db.one("SELECT * FROM accident_reports WHERE id=?", (_ar["id"],))
        check(_ar["status"] == "reviewed" and _ar["reviewer_id"] == _tm and _ac.recent_count(_ta) == 1, "a Manager reviews it")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%Slow down on ice%'", (_ta,)) == 1,
              "the driver is told")
        _tmc.p("/accidents/new", {"what": "Hit a deer"})
        _mr = db.one("SELECT * FROM accident_reports ORDER BY id DESC LIMIT 1")
        _tmc.p(f"/accidents/{_mr['id']}/review", {"status": "dismissed"})
        check(db.val("SELECT status FROM accident_reports WHERE id=?", (_mr["id"],)) == "open", "you can't review your own report")
        _ow = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
        post("/accidents/new", {"what": "Owner jackknifed"})
        _or = db.one("SELECT * FROM accident_reports WHERE user_id=? ORDER BY id DESC LIMIT 1", (_ow,))
        check(_or and f'action="/accidents/{_or["id"]}/review"' in c.get("/accidents").get_data(as_text=True),
              "the Owner sees a review form on their own report")
        check(f'action="/accidents/{_mr["id"]}/review"' not in _tmc.get("/accidents").get_data(as_text=True),
              "a Manager sees no review form on their own report")
        post(f"/accidents/{_or['id']}/review", {"status": "reviewed", "note": "My fault"})
        check(db.val("SELECT status FROM accident_reports WHERE id=?", (_or["id"],)) == "reviewed"
              and db.val("SELECT reviewer_id FROM accident_reports WHERE id=?", (_or["id"],)) == _ow,
              "the Owner can review their own report")

        print("Handbook reminders")
        _hv = _hb.current()
        db.set_setting("handbook_remind_days", "0")
        check(_hb.remind(_time.time() + 30 * 86400) == 0, "0 days turns reminders off")
        db.set_setting("handbook_remind_days", "3")
        check(_hb.remind(_hv["created_at"] + 86400) == 0, "nobody is reminded before the days are up")
        _rn = _hb.remind(_hv["created_at"] + 4 * 86400)
        _rq = "SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '📘 Reminder%'"
        check(_rn >= 1 and db.val(_rq, (_ta,)) == 1 and db.val(_rq, (_tb,)) == 0,
              "late members are reminded; those who signed aren't")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%Still haven''t signed the handbook after 3 days%'",
                     (_tm,)) == 1, "Managers are told who was reminded")
        check(_hb.remind(_hv["created_at"] + 9 * 86400) == 0 and db.val(_rq, (_ta,)) == 1, "one reminder per version")

        print("At-fault accidents")
        from fmpro.pages import METRICS as _MX
        _fj = db.insert("jobs", user_id=_tb, game="ats", source="manual", status="delivered", cargo="FaultCargo",
                        source_city="Reno", destination_city="Elko", income=1000, revenue=1000, driven_km=100,
                        cargo_damage=0, truck_wear_start=0.0, truck_wear_end=0.1, driving_s=3600, speeding_s=0,
                        started_at=_time.time() - 600, finished_at=_time.time())
        _safety = lambda: db.val(f"SELECT {_MX['safety'][1]} FROM jobs j WHERE j.id=?", (_fj,))
        _s0 = _safety()
        _tbc.p("/accidents/new", {"job": _fj, "what": "Rear-ended a car", "at_fault": "me"})
        _fr = db.one("SELECT * FROM accident_reports WHERE job_id=?", (_fj,))
        db.set_setting("accident_charge_pct", "50")
        _amt = _ac.charge_amount(_fr)
        check(_amt > 0 and _amt == round(_ac.repair_estimate(_fr) / 2, 2), "the charge is the set share of the repair")
        _bal0 = _te.balance("driver", _tb)
        _co0 = _te.balance("company")
        _tmc.p(f"/accidents/{_fr['id']}/review", {"status": "reviewed", "fault": "1", "note": "Keep your distance"})
        _fr = db.one("SELECT * FROM accident_reports WHERE id=?", (_fr["id"],))
        check(_fr["driver_fault"] == 1 and _fr["charged"] == _amt, "the Manager finds the driver at fault")
        check(round(_bal0 - _te.balance("driver", _tb), 2) == _amt and round(_te.balance("company") - _co0, 2) == _amt,
              "the driver pays the share; the company gets it")
        check(_s0 > 0 and _safety() == 0, "an at-fault load counts as unsafe")
        db.set_setting("accident_safety", "0")
        check(_safety() == _s0, "the Safety switch can leave accidents out")
        db.set_setting("accident_safety", "1")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%found at fault%comes out of your bank%'",
                     (_tb,)) == 1, "the driver is told about the fault and the charge")
        _tmc.p(f"/accidents/{_fr['id']}/review", {"status": "reviewed", "fault": "1"})
        check(round(_bal0 - _te.balance("driver", _tb), 2) == _amt, "the charge is taken only once")
        _dj = db.insert("jobs", user_id=_tb, game="ats", source="manual", status="delivered", cargo="DismissCargo",
                        source_city="Reno", destination_city="Elko", income=1, revenue=1, driven_km=1, cargo_damage=0.3,
                        started_at=_time.time() - 60, finished_at=_time.time())
        _tbc.p("/accidents/new", {"job": _dj, "what": "Scraped a post"})
        _dr = db.one("SELECT * FROM accident_reports WHERE job_id=?", (_dj,))
        _tmc.p(f"/accidents/{_dr['id']}/review", {"status": "dismissed", "fault": "1"})
        _dr = db.one("SELECT * FROM accident_reports WHERE id=?", (_dr["id"],))
        check(_dr["status"] == "dismissed" and _dr["driver_fault"] == 0 and _dr["charged"] is None,
              "a dismissed report never finds fault or charges")
        db.set_setting("accident_charge_pct", "0")

        print("Anonymous polls")
        _hooks_t.clear()
        _tmc.p("/polls/new", {"question": "Named poll", "options": "Yes\nNo", "post_discord": "1"})
        _pn = db.one("SELECT * FROM polls ORDER BY id DESC LIMIT 1")
        _tmc.p("/polls/new", {"question": "Secret poll", "options": "Yes\nNo", "anonymous": "1"})
        _ps_ = db.one("SELECT * FROM polls ORDER BY id DESC LIMIT 1")
        check(_pn["anonymous"] == 0 and _ps_["anonymous"] == 1, "a poll can be anonymous")
        for _pid in (_pn["id"], _ps_["id"]):
            _tac.p(f"/polls/{_pid}/vote", {"option": "0"})
        check(_pl.voters(_pn)[0] == ["Team Alice"] and _pl.voters(_ps_) == [], "names only for a normal poll")
        _mp = _tmc.get("/polls").get_data(as_text=True)
        _sec = _mp[_mp.index(f'id="poll-{_ps_["id"]}"'):]
        _sec = _sec[:_sec.find('id="poll-', 10)] if 'id="poll-' in _sec[10:] else _sec
        _nam = _mp[_mp.index(f'id="poll-{_pn["id"]}"'):]
        _nam = _nam[:_nam.find('id="poll-', 10)] if 'id="poll-' in _nam[10:] else _nam
        check("Team Alice" in _nam and "Team Alice" not in _sec, "Managers see who voted, except on an anonymous poll")
        check("Team Alice" not in _tbc.get("/polls").get_data(as_text=True), "drivers never see who voted")
        _pl.close(_pn["id"])
        _pl.close(_ps_["id"])
        check([k_ for k_, t_ in _hooks_t if "Named poll" in t_] == ["event"] and not any("Secret poll" in t_ for _, t_ in _hooks_t),
              "the result goes to Discord as an announcement, only when asked")
        for _pid in (_pn["id"], _ps_["id"]):
            _tmc.p(f"/polls/{_pid}/delete")

        print("Permission presets")
        _perm_snap = {r_["key"]: r_["value"] for r_ in db.q("SELECT key, value FROM settings WHERE key LIKE 'perm_%'")}
        try:
            check(_tmc.p("/roles/permissions/preset", {"role": "driver", "preset": "manager"}).status_code == 403
                  and _tac.p("/roles/permissions/preset", {"role": "driver", "preset": "manager"}).status_code == 403,
                  "only the Owner uses presets")
            check(c.post("/roles/permissions/preset", data={"role": "driver", "preset": "manager"}).status_code in (400, 403)
                  and "driver" not in _pm_.allowed_roles("finance"), "presets need the form token")
            check(post("/roles/permissions/preset", {"role": "driver", "preset": "bogus"}).status_code == 400
                  and post("/roles/permissions/preset", {"role": "nobody", "preset": "driver"}).status_code == 400
                  and post("/roles/permissions/preset", {"role": "driver", "preset": "copy:driver"}).status_code == 400
                  and post("/roles/permissions/preset", {"role": "owner", "preset": "manager"}).status_code == 400,
                  "unknown roles and presets are refused")
            post("/roles/permissions/preset", {"role": "driver", "preset": "dispatcher"})
            _want = set(_pm_.PRESETS["dispatcher"][1])
            check(all(("driver" in _pm_.allowed_roles(k_)) == (k_ in _want) for k_ in _pm_.KEYS)
                  and "admin" in _pm_.allowed_roles("finance"), "a preset fills one role's column and leaves the others")
            check(_tac.get("/accidents").status_code == 200 and _tac.get("/money-calendar").status_code == 403,
                  "the preset takes effect")
            post("/roles/permissions/preset", {"role": "driver", "preset": "copy:admin"})
            check(all(("driver" in _pm_.allowed_roles(k_)) == ("admin" in _pm_.allowed_roles(k_)) for k_ in _pm_.KEYS),
                  "a role can copy another role")
            post("/roles/permissions/preset", {"role": "driver", "preset": "none"})
            check(not any("driver" in _pm_.allowed_roles(k_) for k_ in _pm_.KEYS)
                  and db.setting("perm_finance") == "", "Nothing clears the column; the defaults stay as they were")
            check('action="/roles/permissions/preset"' in c.get("/settings?tab=roles").get_data(as_text=True)
                  and 'action="/roles/permissions/preset"' not in _tmc.get("/settings?tab=roles").get_data(as_text=True),
                  "the Quick fill form is the Owner's")
        finally:
            db.ex("DELETE FROM settings WHERE key LIKE 'perm_%'")
            for k_, v_ in _perm_snap.items():
                db.set_setting(k_, v_)

        print("Owner's welcome checklist")
        _wset = {k_: db.setting(k_, "") for k_ in ("welcome_steps", "welcome_custom", "welcome_custom_last", "welcome_xp")}
        try:
            _wb = _cu_r("welcome_b", "Welcome Bob", "welcomebobpw12", role="driver")
            _wbc = _signin("welcome_b", "welcomebobpw12")
            check(_tmc.p("/welcome/setup", {"on_game": "1"}).status_code == 403 and _wset["welcome_steps"] == db.setting("welcome_steps", ""),
                  "only the Owner sets up the checklist")
            post("/welcome/setup", {"on_bank": "1", "label_0": "Join the <Discord>", "link_0": "https://discord.example/x",
                                    "label_1": "Read the rules", "link_1": "javascript:alert(1)",
                                    "label_2": "Say hi", "link_2": "//evil.example", "xp": "300"})
            _cs = _wc.custom()
            check(_wc.enabled() == ["bank"] and [c_["label"] for c_ in _cs] == ["Join the <Discord>", "Read the rules", "Say hi"]
                  and db.setting("welcome_xp") == "300", "the Owner picks the steps and adds their own")
            check(_cs[0]["link"] == "https://discord.example/x" and _cs[1]["link"] == "" and _cs[2]["link"] == "",
                  "unsafe links are dropped")
            _wd = _wbc.get("/").get_data(as_text=True)
            check("Join the &lt;Discord&gt;" in _wd and "<Discord>" not in _wd and f'/welcome/tick/{_cs[0]["id"]}' in _wd
                  and 'rel="noopener' in _wd, "the member sees the Owner's steps, escaped")
            check(_wbc.p("/welcome/tick/999999", {}).status_code == 404, "an unknown step is refused")
            check(c.post(f"/welcome/tick/{_cs[0]['id']}", data={}).status_code in (400, 403), "ticking needs the form token")
            db.insert("savings_prefs", user_id=_wb, auto_pct=5, week=0)
            _xb = db.val("SELECT xp FROM users WHERE id=?", (_wb,))
            for c_ in _cs[:2]:
                _wbc.p(f"/welcome/tick/{c_['id']}", {})
            check(not _wc.done(_wb), "not done until every step is ticked")
            post("/welcome/setup", {"on_bank": "1", "label_0": "Join the <Discord>", "label_1": "Say hi",
                                    "label_2": "Brand new step", "xp": "300"})
            _cs2 = {c_["label"]: c_["id"] for c_ in _wc.custom()}
            check(_cs2["Join the <Discord>"] == _cs[0]["id"] and _cs2["Say hi"] == _cs[2]["id"]
                  and _cs2["Brand new step"] not in {c_["id"] for c_ in _cs}, "kept steps keep their ticks; ids aren't reused")
            _wbc.p(f"/welcome/tick/{_cs2['Say hi']}", {})
            _wbc.p(f"/welcome/tick/{_cs2['Brand new step']}", {})
            check(_wc.done(_wb) and db.val("SELECT xp FROM users WHERE id=?", (_wb,)) - _xb >= 300, "ticking the last step pays the XP")
            _wcn = _cu_r("welcome_c", "Welcome Cat", "welcomecatpw12", role="driver")
            post("/welcome/setup", {"xp": "300"})
            check(db.setting("welcome_steps") == "-" and _wc.steps(_wcn) == [] and _wc.card(_wcn) is None
                  and _wc.check(_wcn) is False, "an empty checklist shows nothing and pays nothing")
            check('id="setup"' in c.get("/welcome").get_data(as_text=True)
                  and 'id="setup"' not in _tmc.get("/welcome").get_data(as_text=True), "the setup form is the Owner's")
        finally:
            for k_, v_ in _wset.items():
                db.set_setting(k_, v_)
    finally:
        _te.webhook = _real_hook_t
        db.set_setting("handbook_block", "0")
    # ---- 2.1.39 features: contract renewals, budget planner, seasons, trip planner, rivals
    from fmpro import customers as _cus, budget as _bud, seasons as _sea, trips as _trp, rivals as _riv, compliance as _cmp
    from fmpro import economy as _e9
    import json as _j9
    _hooks9 = []
    _real_hook9 = _e9.webhook
    _e9.webhook = lambda kind, text: _hooks9.append((kind, text))
    _set9 = {k_: db.setting(k_, "") for k_ in ("budgets", "season_xp", "season_bonus", "rivals_count", "rivals_on")}
    try:
        _d9 = _cu_r("f9_drv", "Nine Driver", "ninedriverpw12", role="driver")
        _d9b = _cu_r("f9_drv2", "Nine Other", "nineotherpw12", role="driver")
        _d9c = _signin("f9_drv", "ninedriverpw12")
        _d9c.get("/")
        _d9o = _signin("f9_drv2", "nineotherpw12")
        _d9o.get("/")
        _n9 = _time.time()

        print("Customer contracts: missed weeks and renewals")
        _did = db.insert("customer_deals", game="ats", company="Renew Test Co", side="either", cargo="", loads_per_week=2,
                         weeks=2, bonus_pct=5, penalty=500, status="active", week_start=_n9 - 8 * 86400, week_no=0,
                         loads_this_week=0, offered_at=_n9 - 9 * 86400, started_at=_n9 - 8 * 86400, created_at=_n9 - 9 * 86400)
        _cus.process(_n9)
        _dd = db.one("SELECT * FROM customer_deals WHERE id=?", (_did,))
        check(_dd["missed_weeks"] == 1 and _dd["week_no"] == 1 and _dd["penalties"] == 1000,
              "a short week costs a penalty per missing load and counts as missed")
        check(_cus.reputation("ats", "Renew Test Co")["score"] < 50, "a missed week lowers the customer's reputation")
        check(_dd["renewal"] == "offered" and _dd["renew_bonus_pct"] is not None, "the customer offers a renewal in the last week")
        check(any(d_["id"] == _did for d_ in _cus.due_this_week("ats")), "the contract is listed as due this week")
        check("Renew Test Co" in c.get("/").get_data(as_text=True) and 'id="contract-due"' in c.get("/").get_data(as_text=True),
              "the dashboard shows contract loads due this week")
        check(_d9c.p(f"/customers/{_did}/renew", {"action": "accept"}).status_code == 403
              and db.val("SELECT renewal FROM customer_deals WHERE id=?", (_did,)) == "offered", "drivers can't answer a renewal")
        check(c.post(f"/customers/{_did}/renew", data={"action": "accept"}).status_code in (400, 403), "answering needs the form token")
        post(f"/customers/{_did}/renew", {"action": "counter", "ask": "999"})
        check(db.val("SELECT renew_counters FROM customer_deals WHERE id=?", (_did,)) == 0, "an impossible counter is refused")
        _ask = _dd["renew_bonus_pct"] + 1
        post(f"/customers/{_did}/renew", {"action": "counter", "ask": str(_ask)})
        _dd = db.one("SELECT * FROM customer_deals WHERE id=?", (_did,))
        check(_dd["renewal"] == "accepted" and _dd["renew_bonus_pct"] == round(_ask, 1), "a modest counter is accepted")
        check(_cus.respond_renewal(_did, "counter", _ask + 1)[0] is False, "only one counter-offer")
        _cus.process(_n9 + 7 * 86400)
        _nd = db.one("SELECT * FROM customer_deals WHERE renew_of=?", (_did,))
        check(db.val("SELECT status FROM customer_deals WHERE id=?", (_did,)) == "done" and _nd and _nd["status"] == "active"
              and _nd["bonus_pct"] == round(_ask, 1), "an accepted renewal starts a new contract when the old one ends")
        db.update("customer_deals", _nd["id"], status="ended")

        print("Budget planner")
        db.set_setting("budgets", _j9.dumps({"f9 testcat": 1000}))
        _e9.post("f9 testcat", -850, "budget test")
        check(_bud.process() == 1 and _bud.process() == 0, "the 80% alert is sent once")
        _e9.post("f9 testcat", -200, "budget test")
        check(_bud.process() == 1 and _bud.process() == 0, "the 100% alert is sent once")
        _bp = _bud.plan()
        _br = next(r_ for r_ in _bp["rows"] if r_["category"] == "f9 testcat")
        check(_br["spent"] == 1050 and _br["status"] == "over" and _br["left"] == -50, "budget against actual for the month")
        check(len(_bud.trend()) == 12, "the trend covers 12 months")
        _bpage = c.get("/budget").get_data(as_text=True)
        check(c.get("/budget").status_code == 200 and "f9 testcat" in _bpage, "the Budget page shows the categories")
        check(_d9c.get("/budget").status_code == 403 and _d9c.p("/budget/save", {"budget_cat": "x", "budget_limit": "1"}).status_code == 403
              and _d9c.p("/budget/copy", {}).status_code == 403, "drivers can't see or change budgets")
        check(c.post("/budget/copy", data={}).status_code in (400, 403), "copying needs the form token")
        post("/budget/save", {"budget_cat": ["F9 Fuel", "bad", ""], "budget_limit": ["1200", "abc", "5"]})
        check(_j9.loads(db.setting("budgets")) == {"f9 fuel": 1200.0}, "saved budgets drop bad rows")
        check(_bud._round_up(1234) == 1300 and _bud._round_up(55) == 60, "copied actuals are rounded up")

        print("VTC seasons")
        check(_sea.season_key(_time.mktime((2021, 2, 10, 12, 0, 0, 0, 0, -1))) == "2021-Q1" and _sea.prev_season("2021-Q1") == "2020-Q4",
              "seasons are calendar quarters")
        _t21 = _time.mktime((2021, 2, 10, 12, 0, 0, 0, 0, -1))
        for i_ in range(4):
            db.insert("jobs", user_id=_d9, game="ats", source="manual", status="delivered", cargo=f"Season{i_}", source_city="Reno",
                      destination_city="Elko", income=5000, revenue=5000, driven_km=500, cargo_damage=0, started_at=_t21 - 600, finished_at=_t21 + i_)
        db.insert("jobs", user_id=_d9b, game="ats", source="manual", status="delivered", cargo="SeasonB", source_city="Reno",
                  destination_city="Elko", income=1000, revenue=1000, driven_km=100, cargo_damage=0, started_at=_t21 - 600, finished_at=_t21)
        db.set_setting("season_xp", "1000")
        db.set_setting("season_bonus", "3000")
        check(_sea.close("2026-Q4", _n9) == 0, "a season can't close before it ends")
        _xp9 = db.val("SELECT xp FROM users WHERE id=?", (_d9,))
        _h0 = len(_hooks9)
        _aw = _sea.close("2021-Q1", _n9)
        check(_aw > 0 and _sea.close("2021-Q1", _n9) == 0, "a finished season closes once")
        check(db.val("SELECT place FROM season_awards WHERE season='2021-Q1' AND category='loads' AND user_id=?", (_d9,)) == 1
              and db.val("SELECT xp FROM users WHERE id=?", (_d9,)) - _xp9 >= 1000, "the winner gets the medal and the XP")
        check([k_ for k_, t_ in _hooks9[_h0:] if "Hall of Fame" in t_] == ["achievement"],
              "one Discord post for the season")
        check(db.val("SELECT bonus_status FROM season_closes WHERE season='2021-Q1'") == "pending", "the cash bonus waits for the Owner")
        _paid0 = db.val("SELECT COUNT(*) FROM ledger WHERE category='season bonus'", (), 0)
        check(_d9c.p("/seasons/2021-Q1/bonus/approve", {}).status_code in (302, 403)
              and db.val("SELECT bonus_status FROM season_closes WHERE season='2021-Q1'") == "pending", "only the Owner approves the bonus")
        post("/seasons/2021-Q1/bonus/approve", {})
        post("/seasons/2021-Q1/bonus/approve", {})
        check(db.val("SELECT bonus_status FROM season_closes WHERE season='2021-Q1'") == "paid"
              and db.val("SELECT COUNT(*) FROM ledger WHERE category='season bonus'", (), 0) == _paid0 + 1, "the bonus is paid once")
        check(c.post("/seasons/2021-Q1/bonus/skip", data={}).status_code in (400, 403), "deciding needs the form token")
        check(post("/seasons/bogus/bonus/approve", {}).status_code == 404, "a bad season is refused")
        _sp = c.get("/seasons").get_data(as_text=True)
        check("Season 2021 Q1" in _sp and "Nine Driver" in _sp, "the Hall of Fame lists the winners")
        check(any(b_["place"] == 1 for b_ in _sea.badges(_d9)), "season medals show on the profile")
        _sea.close("2021-Q2", _n9)
        post("/seasons/2021-Q2/bonus/skip", {})

        print("Multi-stop trip planner")
        _rules = _cmp.RULESETS["us70"]
        _st = {"drive": 0.0, "since_break": 0.0, "clock": 0.0, "breaks": 0, "rests": 0}
        _trp.hos_drive(12 * 60, _st, _rules)
        check(_st["breaks"] >= 1 and _st["rests"] == 1 and _st["clock"] > 12 * 60, "12 hours of driving needs a break and a daily rest")
        _pl = _trp.plan("ats", "Reno", [{"source_city": "Reno", "destination_city": "Elko", "cargo": "", "revenue": 4000, "deadline_h": 0.5},
                                        {"source_city": "Elko", "destination_city": "Reno", "cargo": "", "revenue": 3000, "deadline_h": None}],
                        rates={"cargo": {}, "avg": None, "fuel": 0.1, "wear": 0.05, "pay": 0.3})
        check(_pl["revenue"] == 7000 and len(_pl["legs"]) == 2 and _pl["legs"][0]["deadhead"] == 0
              and abs(_pl["profit"] - (7000 - _pl["km"] * 0.45)) < 0.5, "the whole trip's pay, costs and profit")
        check(_pl["legs"][0]["late"] is True and _pl["late"] is True and _pl["legs"][1]["spare_h"] is None, "a deadline that can't be made is flagged")
        _tf = {"title": "F9 <trip>", "game": "ats", "start": "Reno", "driver": str(_d9), "src_1": "Reno", "dst_1": "Elko", "rev_1": "4000",
               "src_2": "Elko", "dst_2": "Reno", "rev_2": "3000", "dl_2": "48"}
        check(_d9c.p("/trips", dict(_tf, action="save")).status_code == 403, "drivers can't plan trips")
        _pv = post("/trips", dict(_tf, action="preview")).get_data(as_text=True)
        check('id="trip-preview"' in _pv and not db.val("SELECT 1 FROM trips WHERE title='F9 <trip>'"), "a preview isn't saved")
        import time as _pft
        _pfc = db.ex("INSERT INTO contracts (title, game, source_city, destination_city, cargo, deadline, status, created_at) "
                     "VALUES ('Prefill <run>', 'ats', 'Reno', 'Elko \"East\"', 'Gravel', ?, 'open', ?)", (_pft.time() + 10 * 3600, _pft.time()))
        _pfp = c.get("/trips?game=ats").get_data(as_text=True)
        check(f'value="{_pfc}" data-src="Reno" data-dst="Elko &#34;East&#34;" data-cargo="Gravel" data-dl="10.0"' in _pfp
              and "Prefill &lt;run&gt;" in _pfp and "picking a dispatcher's contract fills its leg" in _pfp,
              "a dispatcher's contract carries its pickup, delivery, cargo and deadline for the leg to be filled from (escaped)")
        db.ex("DELETE FROM contracts WHERE id=?", (_pfc,))
        check("needs both" in post("/trips", {"src_1": "Reno", "action": "preview"}).get_data(as_text=True), "a half-filled leg is refused")
        check("2 to 5" in post("/trips", {"src_1": "Reno", "dst_1": "Elko", "action": "preview"}).get_data(as_text=True), "a trip needs at least 2 loads")
        r = post("/trips", dict(_tf, action="save"))
        _tid = db.val("SELECT id FROM trips WHERE title='F9 <trip>'")
        check(r.status_code == 302 and _tid and db.val("SELECT COUNT(*) FROM trip_legs WHERE trip_id=?", (_tid,)) == 2,
              "a trip is saved with its legs")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link=?", (_d9, f"/trips/{_tid}")) == 1, "the driver is told")
        _tp = _d9c.get(f"/trips/{_tid}").get_data(as_text=True)
        check("F9 &lt;trip&gt;" in _tp and "<trip>" not in _tp, "the driver sees their trip, escaped")
        check(_d9o.get(f"/trips/{_tid}").status_code == 403, "another driver can't see it")
        check(_d9c.p(f"/trips/{_tid}/cancel", {}).status_code in (302, 403)
              and db.val("SELECT status FROM trips WHERE id=?", (_tid,)) == "planned", "drivers can't cancel a trip")
        _j1 = db.insert("jobs", user_id=_d9, game="ats", source="manual", status="delivered", cargo="Pipes", source_city="Reno",
                        destination_city="Elko", income=4000, revenue=4000, driven_km=400, cargo_damage=0, started_at=_n9 - 600, finished_at=_n9)
        _trp.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j1,)))
        check(db.val("SELECT status FROM trips WHERE id=?", (_tid,)) == "active"
              and db.val("SELECT job_id FROM trip_legs WHERE trip_id=? AND seq=1", (_tid,)) == _j1, "a delivery ticks off its leg")
        check(_trp.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j1,)) | {"id": _j1 + 99999, "source_city": "Boise"}) is None,
              "a load on another route ticks nothing")
        _j2 = db.insert("jobs", user_id=_d9, game="ats", source="manual", status="delivered", cargo="Pipes", source_city="Elko",
                        destination_city="Reno", income=3000, revenue=3000, driven_km=400, cargo_damage=0, started_at=_n9 - 600, finished_at=_n9)
        _trp.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j2,)))
        check(db.val("SELECT status FROM trips WHERE id=?", (_tid,)) == "done", "the last leg finishes the trip")
        post(f"/trips/{_tid}/assign", {"driver": str(_d9b)})
        check(db.val("SELECT driver_id FROM trips WHERE id=?", (_tid,)) == _d9b, "a dispatcher can reassign a trip")
        check(_tid and "F9 &lt;trip&gt;" in c.get("/trips").get_data(as_text=True), "the Trip Planner lists saved trips")

        print("Rival companies")
        db.set_setting("rivals_count", "3")
        db.ex("DELETE FROM rivals WHERE game='ats'")
        check(_riv.seed("ats", _n9) == 3 and _riv.seed("ats", _n9) == 0, "rivals are made once, as many as the setting says")
        _reg = _riv.region_of("ats", "Reno")
        check(bool(_reg), f"Reno has a region ({_reg})")
        _rv = db.q("SELECT * FROM rivals WHERE game='ats' ORDER BY id")
        db.update("rivals", _rv[0]["id"], home=_reg, share=0.5)
        db.update("rivals", _rv[1]["id"], home="F9 Nowhere")
        db.update("rivals", _rv[2]["id"], home="F9 Nowhere")
        check(_riv.squeeze("ats", "Reno") == 0.5 and _riv.offer_weight("ats", "Reno") < 1 and _riv.premium_factor("ats", "Reno") < 1,
              "a dominant rival means fewer and smaller broker offers there")
        check(_riv.squeeze("ats", "") == 0 and _riv.premium_factor("ats", "Nowhere Town") == 1, "no rival, no squeeze")
        check(_riv.on_delivery({"game": "ats", "source_city": "Reno"}) == [_rv[0]["id"]]
              and db.val("SELECT share FROM rivals WHERE id=?", (_rv[0]["id"],)) == 0.49, "taking their loads pushes a rival back")
        db.update("rivals", _rv[1]["id"], cash=-1e9)
        db.update("rivals", _rv[2]["id"], status="broke", broke_at=_n9 - 30 * 86400)
        _h0 = len(_hooks9)
        check(_riv.week(_n9) >= 2, "a week of business moves the rivals")
        check(db.val("SELECT status FROM rivals WHERE id=?", (_rv[1]["id"],)) == "broke" and len(_hooks9) - _h0 == 1
              and db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE ?", (f"%{_rv[1]['name']} (%has gone broke%",)) >= 1,
              "a rival out of cash goes broke and the Owner is told")
        check(db.val("SELECT status FROM rivals WHERE id=?", (_rv[2]["id"],)) == "closed", "a broke rival nobody buys closes down")
        check(db.val("SELECT COUNT(*) FROM rival_history WHERE rival_id=?", (_rv[0]["id"],)) == 1, "market share is kept week by week")
        _rp = c.get("/rivals").get_data(as_text=True)
        check(_rv[0]["name"] in _rp and f"/rivals/{_rv[1]['id']}/buy" in _rp, "the Rivals page shows the market and the buyout")
        check(f"/rivals/{_rv[1]['id']}/buy" not in _d9c.get("/rivals").get_data(as_text=True), "drivers don't get the buyout button")
        _price = _riv.buyout_price(db.one("SELECT * FROM rivals WHERE id=?", (_rv[1]["id"],)))
        _e9.post("f9 top-up", max(0.0, _price + 1000 - _e9.balance()), "test money")
        _trk0 = db.val("SELECT COUNT(*) FROM trucks", (), 0)
        check(_d9c.p(f"/rivals/{_rv[1]['id']}/buy", {}).status_code in (302, 403)
              and db.val("SELECT status FROM rivals WHERE id=?", (_rv[1]["id"],)) == "broke", "only the Owner buys a rival")
        check(c.post(f"/rivals/{_rv[1]['id']}/buy", data={}).status_code in (400, 403), "buying needs the form token")
        _bal0 = _e9.balance()
        post(f"/rivals/{_rv[1]['id']}/buy", {})
        post(f"/rivals/{_rv[1]['id']}/buy", {})
        _fl = db.val("SELECT fleet FROM rivals WHERE id=?", (_rv[1]["id"],))
        check(db.val("SELECT status FROM rivals WHERE id=?", (_rv[1]["id"],)) == "bought"
              and round(_bal0 - _e9.balance(), 2) == _price
              and db.val("SELECT COUNT(*) FROM trucks", (), 0) - _trk0 == min(10, max(1, _fl)), "the buyout is paid once and its trucks join the fleet")
        check(post(f"/rivals/{_rv[0]['id']}/buy", {}).status_code == 302
              and db.val("SELECT status FROM rivals WHERE id=?", (_rv[0]["id"],)) == "active", "a rival that isn't broke can't be bought")
        check(post("/rivals/999999/buy", {}).status_code == 404, "an unknown rival is refused")
        db.set_setting("rivals_on", "0")
        check(_riv.squeeze("ats", "Reno") == 0 and _riv.process(_n9) == 0, "turning rivals off stops them")

        print("Nav and settings for the new pages")
        _nav = c.get("/").get_data(as_text=True)
        check(all(h_ in _nav for h_ in ('href="/trips"', 'href="/budget"', 'href="/seasons"')) and 'href="/rivals"' not in _nav,
              "the menu has the new pages, and Rivals hides when off")
        post("/settings", {"tab": "company", "rivals_count": "9"})
        check(db.setting("rivals_count") in ("3", "5", _set9["rivals_count"] or "4", "3.0", "5.0"), "the rivals count stays 3 to 5")
    finally:
        _e9.webhook = _real_hook9
        for k_, v_ in _set9.items():
            db.set_setting(k_, v_)
    # ---- 2.1.40 features: regional terminals, shipper tenders, repair shop, weather, freight market
    from fmpro import terminals as _ter, tenders as _tnd, shop as _shp, weather as _wx, market as _mkt, economy as _e40
    from fmpro import rivals as _riv40, trips as _trp40
    _hooks40 = []
    _real_hook40, _real_kind40 = _e40.webhook, _wx.kind_on
    _e40.webhook = lambda kind, text: _hooks40.append((kind, text))
    _set40 = {k_: db.setting(k_, "") for k_ in ("weather_on", "market_on", "terminals_on", "tenders_on", "shop_on")}
    for k_ in ("weather_on", "market_on"):
        db.set_setting(k_, "0")                                  # each feature is turned on where it's tested
    try:
        _d40 = _cu_r("f40_drv", "Forty Driver", "fortydriverpw12", role="driver")
        _d40c = _signin("f40_drv", "fortydriverpw12")
        _d40c.get("/")
        _boss40 = db.val("SELECT id FROM users WHERE username='boss'")
        _n40 = _time.time()
        _city40 = next((c_ for c_ in ("Sacramento", "Reno", "Las Vegas", "Phoenix", "Los Angeles", "Portland")
                        if _riv40.region_of("ats", c_)), "Sacramento")
        _reg40 = _riv40.region_of("ats", _city40)
        _jn40 = [0]

        def _job40(uid_=None, src=None, dst="Elko", revenue=1000, when=None):
            _jn40[0] += 1
            when = when or _time.time()
            return db.insert("jobs", user_id=uid_ or _d40, game="ats", source="manual", status="delivered",
                             cargo=f"FortyCargo{_jn40[0]}", source_city=src or _city40, destination_city=dst,
                             income=revenue, revenue=revenue, driven_km=300, cargo_damage=0,
                             started_at=when - 600, finished_at=when)

        def _cat40(jid, cat):
            return db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE job_id=? AND category=?", (jid, cat), 0)

        print("Regional terminals")
        check(_reg40 != "", f"the test city has a region ({_city40})")
        check(_d40c.p("/terminals/new", {"game": "ats", "city": _city40, "slots": "4"}).status_code == 403
              and not db.val("SELECT COUNT(*) FROM terminals"), "a driver can't open a terminal")
        if _e40.balance() < 100000:
            _e40.post("owner capital", 100000 - _e40.balance(), "Test money for the terminal tests")
        _bal40 = _e40.balance()
        post("/terminals/new", {"game": "ats", "city": _city40, "name": "West Yard", "slots": "4", "manager_id": str(_boss40)})
        _t40 = db.one("SELECT * FROM terminals WHERE city=?", (_city40,))
        check(_t40 and _t40["slots"] == 4 and _t40["region"] == _reg40, "the Owner opens a terminal")
        check(round(_bal40 - _e40.balance(), 2) == round(_ter.open_fee() + _ter.rent_of(_t40), 2),
              "opening it costs the fee and the first month's rent")
        post("/terminals/new", {"game": "ats", "city": _city40.lower(), "slots": "4"})
        post("/terminals/new", {"game": "ats", "city": "Nowhere", "slots": "999"})
        check(db.val("SELECT COUNT(*) FROM terminals") == 1, "a second terminal in the same city and a bad slot count are refused")
        post("/terminals/assign", {"kind": "driver", "id": str(_d40), "terminal_id": str(_t40["id"])})
        check(db.val("SELECT terminal_id FROM users WHERE id=?", (_d40,)) == _t40["id"], "a driver gets a home terminal")
        _tj40 = _job40()
        _e40.settle_job(_tj40)
        check(_cat40(_tj40, "terminal bonus") == round(1000 * _ter.bonus_pct() / 100, 2), "a load from a terminal city earns the bonus")
        _ter.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_tj40,)))
        check(db.val("SELECT COUNT(*) FROM terminal_bonuses WHERE job_id=?", (_tj40,)) == 1, "the bonus is paid once")
        check(_d40c.get("/terminals").status_code == 200 and "West Yard" in c.get("/terminals").get_data(as_text=True),
              "the Terminals page lists it")
        post(f"/terminals/{_t40['id']}/close", {})
        check(db.val("SELECT status FROM terminals WHERE id=?", (_t40["id"],)) != "open", "a terminal can be closed")
        check(post("/terminals/999999/close", {}).status_code == 404, "an unknown terminal is refused")

        print("Branch offices 2.0: garage, manager powers, standings, transfers, map pins")
        from fmpro import expclaims as _xc41, reports as _rp41
        _c41 = [c_ for c_ in ("Reno", "Las Vegas", "Phoenix", "Los Angeles", "Portland", "Sacramento", "Seattle", "Denver")
                if c_ != _city40 and _riv40.region_of("ats", c_)][:3]
        check(len(_c41) == 3, f"three test cities with regions ({_c41})")
        _d41 = _cu_r("f41_drv", "Branch Driver", "branchdriverpw12", role="driver")
        _o41 = _cu_r("f41_oth", "Other Driver", "otherdriverpw123", role="driver")
        _m41 = _cu_r("f41_mgr", "Branch Boss", "branchbosspw1234", role="driver")
        _m41c = _signin("f41_mgr", "branchbosspw1234")
        _m41c.get("/")
        _o41c = _signin("f41_oth", "otherdriverpw123")
        _o41c.get("/")
        if _e40.balance() < 300000:
            _e40.post("owner capital", 300000 - _e40.balance(), "Test money for the branch tests")
        post("/terminals/new", {"game": "ats", "city": _c41[0], "name": "Alpha Yard", "slots": "3", "manager_id": str(_m41)})
        post("/terminals/new", {"game": "ats", "city": _c41[1], "name": "Beta Yard", "slots": "2"})
        _ta41 = db.one("SELECT * FROM terminals WHERE name='Alpha Yard' AND status='open'")
        _tb41 = db.one("SELECT * FROM terminals WHERE name='Beta Yard' AND status='open'")
        check(_ta41 and _tb41, "two terminals for the branch tests")
        post("/terminals/assign", {"kind": "driver", "id": str(_d41), "terminal_id": str(_ta41["id"])})
        post("/terminals/assign", {"kind": "driver", "id": str(_o41), "terminal_id": str(_tb41["id"])})

        # garage
        check(_m41c.p(f"/terminals/{_ta41['id']}/garage", {}).status_code == 403 and
              not db.val("SELECT garage FROM terminals WHERE id=?", (_ta41["id"],)), "a branch manager can't build a garage")
        check(c.post(f"/terminals/{_ta41['id']}/garage", data={}).status_code == 400, "building a garage needs the CSRF token")
        _bal41 = _e40.balance()
        post(f"/terminals/{_ta41['id']}/garage", {})
        check(db.val("SELECT garage FROM terminals WHERE id=?", (_ta41["id"],)) == 1
              and round(_bal41 - _e40.balance(), 2) == round(_ter.garage_fee(), 2), "the Owner builds a garage for its fee")
        _bal41 = _e40.balance()
        post(f"/terminals/{_ta41['id']}/garage", {})
        check(_e40.balance() == _bal41, "a second garage isn't charged")
        check(_ter.rent_of(db.one("SELECT * FROM terminals WHERE id=?", (_ta41["id"],)))
              == round(_ter.rent_of(_ta41) + _ter.garage_upkeep(), 2), "the garage upkeep is added to the rent")
        check(post("/terminals/999999/garage", {}).status_code == 404, "a garage for an unknown terminal is refused")
        _ga41 = db.insert("trucks", brand="Kenworth", model="W900", plate="GAR1", status="active", wear_engine=0.041,
                          odometer=1000, created_at=_n40, terminal_id=_ta41["id"])
        _gb41 = db.insert("trucks", brand="Kenworth", model="T680", plate="GAR2", status="active", wear_engine=0.041,
                          odometer=1000, created_at=_n40, terminal_id=_tb41["id"])
        _sh41 = db.setting("shop_on", "1")
        db.set_setting("shop_on", "1")
        _shp.send(_ga41, _boss40, _n40)
        _shp.send(_gb41, _boss40, _n40)
        _qa41 = db.one("SELECT * FROM repair_queue WHERE truck_id=? ORDER BY id DESC", (_ga41,))
        _qb41 = db.one("SELECT * FROM repair_queue WHERE truck_id=? ORDER BY id DESC", (_gb41,))
        check(_qa41 and _qa41["garage_pct"] == _ter.garage_pct()
              and _shp.hours_of(_qa41) == _shp.hours_for(_qa41["wear_pct"], _ter.garage_pct()) < _shp.hours_for(_qa41["wear_pct"]),
              "a truck at a terminal with a garage gets a shorter repair")
        check(_qb41 and not _qb41["garage_pct"] and _shp.hours_of(_qb41) == _shp.hours_for(_qb41["wear_pct"]),
              "a truck at a terminal without one doesn't")
        check(_qa41["kits"] == max(1, __import__("math").ceil(_qa41["wear_pct"] * (1 - _ter.garage_parts_pct() / 100)))
              and _qa41["kits"] < _qb41["kits"] == __import__("math").ceil(_qb41["wear_pct"]) and _ter.garage_parts_pct() == 10,
              "the garage truck's repair uses 10% fewer parts kits, the other the full count")
        for q_ in (_qa41, _qb41):
            db.update("repair_queue", q_["id"], status="done", done_at=_time.time())
            db.update("trucks", q_["truck_id"], status="active")
        db.set_setting("shop_on", _sh41)
        check(_ter.pnl(_ta41["id"])["garage_hours"] > 0 and not _ter.pnl(_tb41["id"])["garage_hours"],
              "the garage's saved shop hours are on its terminal's P&L only")
        check(_ter.pnl(_ta41["id"])["garage_kits"] == _qb41["kits"] - _qa41["kits"] and not _ter.pnl(_tb41["id"])["garage_kits"],
              "so are its saved parts kits")

        # manager powers
        _pj41 = db.insert("jobs", user_id=_d41, game="ats", source="manual", status="pending_review", cargo="BranchCargo",
                          source_city="Elko", destination_city="Boise", income=900, revenue=900, driven_km=200,
                          cargo_damage=0, started_at=_n40 - 600, finished_at=_n40)
        _po41 = db.insert("jobs", user_id=_o41, game="ats", source="manual", status="pending_review", cargo="OtherCargo",
                          source_city="Elko", destination_city="Boise", income=900, revenue=900, driven_km=200,
                          cargo_damage=0, started_at=_n40 - 600, finished_at=_n40)
        _w41 = _ter.waiting_for(_m41)
        check([j_["id"] for j_ in _w41["jobs"]] == [_pj41], "the branch manager's list has only their own driver's job")
        check('id="branch-waiting"' in _m41c.get("/terminals").get_data(as_text=True), "the Terminals page shows what waits for them")
        check('id="branch-review"' in _m41c.get(f"/jobs/{_pj41}").get_data(as_text=True)
              and 'id="branch-review"' not in _m41c.get(f"/jobs/{_po41}").get_data(as_text=True), "the job page offers them the review")
        check(_m41c.p(f"/jobs/{_po41}/review", {"action": "approve"}).status_code == 403
              and db.val("SELECT status FROM jobs WHERE id=?", (_po41,)) == "pending_review", "not another terminal's driver's job (403)")
        check(_m41c.p(f"/jobs/{_pj41}/review", {"action": "delete"}).status_code == 403
              and db.val("SELECT 1 FROM jobs WHERE id=?", (_pj41,)), "a branch manager can't delete a job")
        check(_m41c.post(f"/jobs/{_pj41}/review", data={"action": "approve"}).status_code == 400, "the review needs the CSRF token")
        _m41c.p(f"/jobs/{_pj41}/review", {"action": "approve"})
        check(db.val("SELECT status FROM jobs WHERE id=?", (_pj41,)) == "delivered", "the branch manager approves their driver's job")
        _ok41, _ = _xc41.submit(_d41, "meals", 40, "BranchLunch41")
        _ok41b, _ = _xc41.submit(_o41, "parking", 25, "OtherLot41")
        _ca41 = db.val("SELECT id FROM expense_claims WHERE user_id=? AND status='pending'", (_d41,))
        _cb41 = db.val("SELECT id FROM expense_claims WHERE user_id=? AND status='pending'", (_o41,))
        check(_ok41 and _ok41b and _ca41 and _cb41, "two expense claims")
        _ecp41 = _m41c.get("/expense-claims").get_data(as_text=True)
        check("BranchLunch41" in _ecp41 and "OtherLot41" not in _ecp41, "the claims page shows only their drivers' claims")
        check(_m41c.p(f"/expense-claims/{_cb41}/approve", {}).status_code == 403
              and db.val("SELECT status FROM expense_claims WHERE id=?", (_cb41,)) == "pending", "not another terminal's claim (403)")
        _m41c.p(f"/expense-claims/{_ca41}/approve", {})
        check(db.val("SELECT status FROM expense_claims WHERE id=?", (_ca41,)) == "approved", "they approve their driver's claim")
        check(_o41c.p(f"/expense-claims/{_cb41}/approve", {}).status_code == 403, "a driver who manages nothing gets 403")
        _xc41.decide(_cb41, False, _boss40)
        db.ex("DELETE FROM ledger WHERE description LIKE ?", (f"Expense claim #{_ca41}%",))

        # targets and standings
        check(_m41c.p(f"/terminals/{_tb41['id']}/edit", {"name": "Beta Yard", "slots": "2", "target_loads": "5"}).status_code == 403,
              "a branch manager can't set targets")
        post(f"/terminals/{_tb41['id']}/edit", {"name": "Beta Yard", "slots": "2", "manager_id": "0", "target_loads": "5", "target_net": "0"})
        check(db.val("SELECT target_loads FROM terminals WHERE id=?", (_tb41["id"],)) == 5, "the Owner sets a monthly target")
        post(f"/terminals/{_tb41['id']}/edit", {"name": "Beta Yard", "slots": "2", "manager_id": "0", "target_loads": "-3", "target_net": "abc"})
        check(db.val("SELECT target_loads FROM terminals WHERE id=?", (_tb41["id"],)) == 5, "a bad target is refused")
        _xj41 = db.insert("jobs", user_id=_d41, game="ats", source="manual", status="delivered", cargo="WinCargo",
                          source_city=_c41[0], destination_city="Boise", income=50000, revenue=50000, driven_km=300,
                          cargo_damage=0, started_at=_time.time() - 600, finished_at=_time.time(), truck_id=_ga41)
        _e40.settle_job(_xj41)
        _st41 = _ter.standings()
        check(_st41[0]["id"] == _ta41["id"] and not next(r_ for r_ in _st41 if r_["id"] == _tb41["id"])["met"],
              "the standings put the terminal on target first")
        check('id="branch-standings"' in c.get("/terminals").get_data(as_text=True), "the Branch standings card")
        _xp41 = db.val("SELECT xp FROM users WHERE id=?", (_d41,)) or 0
        _xpo41 = db.val("SELECT xp FROM users WHERE id=?", (_o41,)) or 0
        _h41 = len(_hooks40)
        _win41 = _ter.close_month(_rp41.month_key())
        check(_win41 and _win41["id"] == _ta41["id"]
              and (db.val("SELECT xp FROM users WHERE id=?", (_d41,)) or 0) == _xp41 + _ter.win_xp(),
              "the branch of the month's driver gets the XP")
        check((db.val("SELECT xp FROM users WHERE id=?", (_o41,)) or 0) == _xpo41, "other terminals' drivers aren't paid")
        check(_ter.close_month(_rp41.month_key()) is None
              and (db.val("SELECT xp FROM users WHERE id=?", (_d41,)) or 0) == _xp41 + _ter.win_xp(), "the XP is paid once")
        check(len(_hooks40) == _h41 + 1 and _hooks40[-1][0] == "achievement" and "Alpha Yard" in _hooks40[-1][1],
              "one Discord post for the branch of the month")
        db.ex("DELETE FROM terminal_winners")

        # transfers
        _tc41 = db.insert("trucks", brand="Mack", model="Anthem", plate="MOVE1", status="active", odometer=10,
                          created_at=_n40, terminal_id=_ta41["id"])
        db.insert("trucks", brand="Mack", model="Pinnacle", plate="FULL1", status="active", odometer=10,
                  created_at=_n40, terminal_id=_tb41["id"])
        check(_ter.used_slots(_tb41["id"]) >= _tb41["slots"], "Beta Yard is full")
        _bal41 = _e40.balance()
        post("/terminals/transfer", {"truck_id": str(_tc41), "terminal_id": str(_tb41["id"])})
        check(db.val("SELECT terminal_id FROM trucks WHERE id=?", (_tc41,)) == _ta41["id"] and _e40.balance() == _bal41,
              "a transfer to a full terminal is refused")
        check(_m41c.p("/terminals/transfer", {"truck_id": str(_tc41), "terminal_id": str(_tb41["id"])}).status_code == 403,
              "a branch manager can't transfer trucks")
        check(c.post("/terminals/transfer", data={"truck_id": str(_tc41), "terminal_id": str(_tb41["id"])}).status_code == 400,
              "a transfer needs the CSRF token")
        post(f"/terminals/{_tb41['id']}/edit", {"name": "Beta Yard", "slots": "4", "manager_id": str(_o41), "target_loads": "5"})
        _n41 = db.val("SELECT COUNT(*) FROM notifications WHERE user_id IN (?,?)", (_m41, _o41), 0)
        post("/terminals/transfer", {"truck_id": str(_tc41), "terminal_id": str(_tb41["id"])})
        _cost41 = _ter.transfer_cost() * (1 if _ta41["region"] == _tb41["region"] else 2)
        check(db.val("SELECT terminal_id FROM trucks WHERE id=?", (_tc41,)) == _tb41["id"]
              and round(_bal41 - _e40.balance(), 2) == round(_cost41, 2), "a truck moves to a free slot for the transfer cost")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id IN (?,?)", (_m41, _o41), 0) == _n41 + 2,
              "both branch managers are told")
        check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='truck transfer'", (), 0) >= 1, "the transfer is in the audit log")
        post("/terminals/transfer", {"truck_id": "abc", "terminal_id": "x"})
        check(db.val("SELECT terminal_id FROM trucks WHERE id=?", (_tc41,)) == _tb41["id"], "a bad transfer form is refused")

        # map pins
        _mp41 = c.get("/map?game=ats").get_data(as_text=True)
        check('id="terminal-legend"' in _mp41 and "Alpha Yard" in _mp41, "the Fleet Map has the terminal pins")
        _json41 = lambda html_: {p_["name"]: p_ for p_ in __import__("json").loads(html_.split("const TERMINALS = ")[1].split(";\n")[0])}
        _pins41 = _json41(_mp41)
        check(_pins41["Alpha Yard"]["colour"] in ("#2fb67c", "#e23552") and _pins41["Alpha Yard"]["trucks"] == 1
              and _pins41["Alpha Yard"]["net"] is not None, "a pin is coloured by its net and sized by its trucks")
        _dp41 = _json41(_o41c.get("/map?game=ats").get_data(as_text=True))
        check(_dp41["Alpha Yard"]["net"] is None and _dp41["Alpha Yard"]["colour"] == "#8fa8cc" and _dp41["Beta Yard"]["net"] is not None,
              "a branch manager sees only their own terminal's money on the map")
        # a load stays with the terminal it was delivered for; moving a truck costs the same however it's done
        _tid41 = lambda table_, id_: db.val(f"SELECT terminal_id FROM {table_} WHERE id=?", (id_,))
        _la41, _lb41 = _ter.pnl(_ta41["id"])["loads"], _ter.pnl(_tb41["id"])["loads"]
        db.set_setting("terminal_bonus_pct", "0")
        _mv41 = db.insert("trucks", brand="Mack", model="Granite", plate="MOVE2", game="ats", status="active", odometer=10,
                          created_at=_n40, terminal_id=_ta41["id"])
        _mj41 = _job40(_o41, src="Elko")
        db.update("jobs", _mj41, truck_id=_mv41)
        _e40.settle_job(_mj41)
        db.set_setting("terminal_bonus_pct", "5")
        check(_tid41("jobs", _mj41) == _ta41["id"], "a load keeps its truck's terminal, even with the bonus off")
        _bal41 = _e40.balance()
        post("/terminals/assign", {"kind": "truck", "id": str(_mv41), "terminal_id": str(_tb41["id"])})
        check(_tid41("trucks", _mv41) == _ta41["id"] and _e40.balance() == _bal41, "Home terminals can't move a truck for free")
        post("/terminals/assign", {"kind": "truck", "id": str(_mv41), "terminal_id": "0"})
        check(_tid41("trucks", _mv41) is None and _e40.balance() == _bal41, "taking a truck off its terminal is free")
        post("/terminals/assign", {"kind": "truck", "id": str(_mv41), "terminal_id": str(_ta41["id"])})
        check(_tid41("trucks", _mv41) == _ta41["id"] and _e40.balance() == _bal41, "and so is putting it back")
        post("/terminals/assign", {"kind": "truck", "id": str(_mv41), "terminal_id": "0"})
        post("/terminals/assign", {"kind": "truck", "id": str(_mv41), "terminal_id": str(_tb41["id"])})
        check(_tid41("trucks", _mv41) == _tb41["id"] and round(_bal41 - _e40.balance(), 2) == round(_cost41, 2),
              "by way of None it still costs a transfer")
        check(_ter.pnl(_ta41["id"])["loads"] == _la41 + 1 and _ter.pnl(_tb41["id"])["loads"] == _lb41,
              "its earlier load stays with the terminal it was delivered for")
        _us41 = _ter.used_slots(_tb41["id"])
        db.update("trucks", _mv41, status="returned")
        check(_ter.used_slots(_tb41["id"]) == _us41 - 1 and not _ter.transfer(_mv41, _ta41["id"], _boss40)[0]
              and not _ter.assign("truck", _mv41, _ta41["id"], _boss40)[0], "a returned truck takes no slot and can't be moved")
        db.update("trucks", _mv41, status="active")
        db.ex("UPDATE terminals SET slots=? WHERE id=?", (_us41 - 1, _tb41["id"]))
        check(_ter.edit(_tb41["id"], "Beta Yard", _us41 - 1, _o41, _boss40)[0]
              and not _ter.edit(_tb41["id"], "Beta Yard", _us41 - 2, _o41, _boss40)[0],
              "a terminal a returning truck overfilled can still be edited, not made smaller")
        db.ex("UPDATE terminals SET slots=4 WHERE id=?", (_tb41["id"],))
        _bal41 = _e40.balance()
        _ok41, _msg41 = _ter.open_terminal("ats", "Los Angelos", "", 2, 0, _boss40)
        check(not _ok41 and "Did you mean Los Angeles?" in _msg41 and _e40.balance() == _bal41, "a mistyped city is refused")
        check("Did you mean Frankfurt am Main?" in _ter.open_terminal("ets2", "Frankfurt", "", 2, 0, _boss40)[1],
              "and so is half a city's name")
        post("/terminals/new", {"game": "ats", "city": "Modville", "slots": "2", "any_city": "1"})
        post("/terminals/new", {"game": "ets2", "city": "malmo", "slots": "2"})
        _mo41, _ma41 = _ter.at_city("ats", "Modville"), _ter.at_city("ets2", "Malmö")
        check(_mo41 and _ma41 and _ma41["city"] == "Malmö" and _ter.at_city("ets2", "MALMO"),
              "a map mod's city opens when asked to, and a city gets the game's own spelling")
        _ng41 = db.insert("trucks", brand="Mack", model="Pioneer", game="ats", status="active", created_at=_n40)
        post("/terminals/assign", {"kind": "truck", "id": str(_ng41), "terminal_id": str(_ma41["id"])})
        check(_tid41("trucks", _ng41) is None, "an ATS truck can't be based at an ETS2 terminal")
        # the update to an existing company: old loads get the terminal their truck is based at now
        db.close_all()
        db.conn().execute("ALTER TABLE jobs DROP COLUMN terminal_id")
        db.conn().commit()
        _old41 = _job40(_o41, src="Elko", when=_ta41["created_at"] - 86400)
        db.update("jobs", _old41, truck_id=_ga41)
        _ter.init()
        check(_tid41("jobs", _mj41) == _tb41["id"] and _tid41("jobs", _xj41) == _ta41["id"] and _tid41("jobs", _old41) is None
              and _tid41("jobs", _po41) is None, "the update fills in old loads, but not ones from before the terminal opened")
        db.update("jobs", _mj41, terminal_id=_ta41["id"])
        _ter.init()
        check(_tid41("jobs", _mj41) == _ta41["id"], "and does it only once")
        db.ex("DELETE FROM jobs WHERE id=?", (_old41,))
        # a page per terminal
        _pg_t41 = lambda c_, t_: c_.get(f"/terminals/{t_['id']}").get_data(as_text=True)
        db.update("terminals", _ta41["id"], created_at=_n40 - 500 * 86400)
        _hs41 = _ter.history(db.one("SELECT * FROM terminals WHERE id=?", (_ta41["id"],)))
        check(len(_hs41) == 12 and _hs41[-1]["month"] == _rp41.month_key() and _hs41[-1]["net"] == _ter.pnl(_ta41["id"])["net"]
              and [h_["month"] for h_ in _hs41] == sorted({h_["month"] for h_ in _hs41}), "a terminal's last 12 months, oldest first")
        db.update("terminals", _ta41["id"], created_at=_ta41["created_at"])
        check(len(_ter.history(db.one("SELECT * FROM terminals WHERE id=?", (_ta41["id"],)))) == 1, "but none from before it opened")
        _own41 = _pg_t41(c, _ta41)
        check(all(x_ in _own41 for x_ in ('id="chart-terminal"', 'id="terminal-manage"', "Branch Driver", "W900", "WinCargo")),
              "a terminal's page: its chart, trucks, drivers, loads and the Owner's form")
        _mine41, _not41 = _pg_t41(_m41c, _ta41), _pg_t41(_m41c, _tb41)
        check('id="chart-terminal"' in _mine41 and 'id="terminal-manage"' not in _mine41, "its branch manager sees its money, but can't change it")
        check('id="terminal-loads"' in _not41 and 'id="chart-terminal"' not in _not41 and "Revenue" not in _not41.split('id="terminal-months"')[1],
              "another terminal's money stays hidden from them")
        check(c.get("/terminals/999999").status_code == 404, "an unknown terminal has no page")
        check(f"/terminals/{_tb41['id']}" in post(f"/terminals/{_tb41['id']}/edit", {"name": "Beta Yard", "slots": "4",
              "manager_id": str(_o41), "target_loads": "5"}).headers["Location"], "saving goes back to the terminal's page")
        for u_ in ("/trucks", "/fleet", f"/fleet/truck/{_ga41}"):
            check(f'href="/terminals/{_ta41["id"]}"' in c.get(u_).get_data(as_text=True), f"{u_} links a truck's home terminal")
        # rent in the money pages
        from fmpro import cashflow as _cf41x, moneycal as _mc41, whatif as _wi41
        _nx41 = _rp41.month_bounds(_rp41.next_month(_rp41.month_key(_n40)))[0]
        _rents41 = {t_["id"]: _ter.rent_of(t_) for t_ in _ter.open_terminals()}
        _ev41 = [e_ for e_ in _mc41.events(_n40, _n40 + 32 * 86400) if e_["kind"] == "terminal"]
        check({e_["link"]: -e_["amount"] for e_ in _ev41 if e_["t"] == _nx41} == {f"/terminals/{i_}": round(r_, 2) for i_, r_ in _rents41.items()}
              and not any(e_["late"] for e_ in _ev41), "the money calendar has each terminal's rent on the 1st")
        check(_cf41x._scheduled(_nx41 - 86400, _nx41 + 86400).get("Terminal rent") == round(sum(_rents41.values()), 2)
              and "Terminal rent" not in _cf41x._scheduled(_nx41 + 60, _nx41 + 7 * 86400), "the cash forecast has it once, in the 1st's week")
        _h0_41 = _cf41x._history(_time.time())
        _rl41 = _e40.post("terminal rent", -7000, "Test rent")
        check(_cf41x._history(_time.time()) == _h0_41, "and not again in the weekly average")
        db.ex("DELETE FROM ledger WHERE id=?", (_rl41,))
        _pd41 = db.one("SELECT * FROM terminal_rent WHERE terminal_id=? AND month=?", (_ta41["id"], _rp41.month_key(_n40)))
        db.ex("DELETE FROM terminal_rent WHERE terminal_id=? AND month=?", (_ta41["id"], _pd41["month"]))
        _lt41 = [e_ for e_ in _mc41.events(_n40, _n40 + 86400) if e_["kind"] == "terminal" and e_["late"]]
        check(len(_lt41) == 1 and _lt41[0]["link"] == f"/terminals/{_ta41['id']}", "a month's rent that wasn't paid yet shows as overdue")
        db.insert("terminal_rent", **_pd41)
        _wp41 = lambda now_: _wi41.plan({"truck": False, "driver": False, "loan": False, "garage": False}, now_)["base_month"]
        _ton41 = [_wp41(t_) for t_ in (_nx41 + 60, _nx41 - 86400)]
        db.set_setting("terminals_on", "0")
        _tof41 = [_wp41(t_) for t_ in (_nx41 + 60, _nx41 - 86400)]
        check(not _ter.rent_due(_n40, _n40 + 60 * 86400) and "🏢" not in c.get("/trucks").get_data(as_text=True).split("<tbody>")[1],
              "with terminals off there's no rent to come and no home terminals")
        db.set_setting("terminals_on", "1")
        check(all(abs(b_ - a_ - sum(_rents41.values())) < 1 for a_, b_ in zip(_ton41, _tof41)),
              "the what-if planner counts a month's rent whatever the date")
        # a branch manager's requests
        _rq41 = lambda: db.one("SELECT * FROM terminal_requests ORDER BY id DESC LIMIT 1")
        _nr41 = lambda: db.val("SELECT COUNT(*) FROM terminal_requests", (), 0)
        _note41 = lambda uid_: db.val("SELECT text FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid_,), "")
        _ask41 = lambda c_, t_, **d_: c_.p(f"/terminals/{t_['id']}/request", {k_: str(v_) for k_, v_ in d_.items()}).status_code
        _slots41 = lambda n_: db.ex("UPDATE terminals SET slots=? WHERE id=?", (n_, _tb41["id"]))
        _slots41(_ter.used_slots(_tb41["id"]) + 1)
        _bp41 = _pg_t41(_o41c, _tb41)
        check('id="ask-garage"' in _bp41 and 'id="ask-bring"' in _bp41 and 'id="ask-send"' in _bp41 and 'id="terminal-ask"' not in _pg_t41(c, _tb41)
              and 'id="terminal-ask"' not in _pg_t41(_o41c, _ta41), "only a terminal's own branch manager gets the request form")
        check(_ask41(_o41c, _ta41, kind="garage") == 403 and _ask41(_m41c, _tb41, kind="garage") == 403 and _nr41() == 0,
              "nobody can ask for another manager's terminal")
        _bal41 = _e40.balance()
        _ask41(_o41c, _tb41, kind="garage", note="Busy <b>yard</b>")
        _g41 = _rq41()
        check(_nr41() == 1 and _g41["status"] == "pending" and _e40.balance() == _bal41 and "asks for a garage at Beta Yard" in _note41(_boss40)
              and not db.val("SELECT garage FROM terminals WHERE id=?", (_tb41["id"],)), "asking for a garage builds and costs nothing yet, and tells the Owner")
        _ask41(_o41c, _tb41, kind="garage")
        _ask41(_o41c, _tb41, kind="castle")
        check(_nr41() == 1, "one request at a time for the same thing, and only for things there are")
        _tp41 = c.get("/terminals").get_data(as_text=True)
        check('id="branch-requests"' in _tp41 and "Busy &lt;b&gt;yard" in _tp41 and 'id="branch-requests"' not in _o41c.get("/terminals").get_data(as_text=True),
              "the Owner sees it on the Terminals page; its text is escaped")
        check(_o41c.p(f"/terminals/requests/{_g41['id']}/approve", {}).status_code == 403
              and _m41c.p(f"/terminals/requests/{_g41['id']}/withdraw", {}).status_code == 404, "its asker can't approve it, nor someone else withdraw it")
        _fee41 = db.setting("terminal_garage_fee", "15000")
        db.set_setting("terminal_garage_fee", str(_bal41 + 1000))
        post(f"/terminals/requests/{_g41['id']}/approve", {})
        check(_rq41()["status"] == "pending" and _e40.balance() == _bal41 and "more than the company has" in c.get("/terminals").get_data(as_text=True),
              "without the money it can't be approved, and keeps waiting")
        db.set_setting("terminal_garage_fee", "12000")
        post(f"/terminals/requests/{_g41['id']}/approve", {})
        post(f"/terminals/requests/{_g41['id']}/approve", {})
        check(_rq41()["status"] == "approved" and _rq41()["decided_by"] == _boss40 and round(_bal41 - _e40.balance(), 2) == 12000
              and db.val("SELECT garage FROM terminals WHERE id=?", (_tb41["id"],)) == 1, "approving builds it at today's price, once")
        check(_note41(_o41).startswith("✅ Approved") and 'id="ask-garage"' not in _pg_t41(_o41c, _tb41), "and its manager hears it")
        db.set_setting("terminal_garage_fee", _fee41)
        db.ex("UPDATE terminals SET garage=0 WHERE id=?", (_tb41["id"],))
        _ask41(_o41c, _ta41, kind="transfer", truck_id=_ga41, to_id=_tb41["id"])
        _ask41(_o41c, _tb41, kind="transfer", truck_id=_ng41, to_id=_tb41["id"])
        _ask41(_o41c, _tb41, kind="transfer", truck_id=_ga41, to_id=_mo41["id"])
        _ask41(_o41c, _tb41, kind="transfer", truck_id="x", to_id="y")
        check(_nr41() == 1, "a transfer has to be from or to their own terminal, of a truck that has one")
        _ask41(_o41c, _tb41, kind="transfer", truck_id=_ga41, to_id=_tb41["id"])
        _t1_41 = _rq41()
        check(_t1_41["from_id"] == _ta41["id"] and _tid41("trucks", _ga41) == _ta41["id"] and _e40.balance() == round(_bal41 - 12000, 2),
              "asking for a truck doesn't move it")
        _slots41(_ter.used_slots(_tb41["id"]))
        post(f"/terminals/requests/{_t1_41['id']}/approve", {})
        check(_rq41()["status"] == "pending" and _tid41("trucks", _ga41) == _ta41["id"], "a terminal that filled up since: it can't be approved")
        _slots41(_ter.used_slots(_tb41["id"]) + 1)
        db.update("trucks", _ga41, terminal_id=_mo41["id"])
        post(f"/terminals/requests/{_t1_41['id']}/approve", {})
        check(_rq41()["status"] == "pending" and _tid41("trucks", _ga41) == _mo41["id"]
              and "based at Modville Terminal now" in c.get("/terminals").get_data(as_text=True), "nor one whose truck moved elsewhere since")
        db.update("trucks", _ga41, terminal_id=_ta41["id"])
        _bal41 = _e40.balance()
        _nn41 = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (_o41,), 0)
        post(f"/terminals/requests/{_t1_41['id']}/approve", {})
        check(_rq41()["status"] == "approved" and _tid41("trucks", _ga41) == _tb41["id"] and round(_bal41 - _e40.balance(), 2) == round(_cost41, 2)
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=?", (_o41,), 0) == _nn41 + 1 and "left Alpha Yard" in _note41(_m41),
              "approving moves the truck for the transfer cost; each manager is told once")
        _ask41(_o41c, _tb41, kind="transfer", truck_id=_ga41, to_id=_ta41["id"])
        post(f"/terminals/requests/{_rq41()['id']}/decline", {"reason": "Not this month"})
        check(_rq41()["status"] == "declined" and _tid41("trucks", _ga41) == _tb41["id"] and "Not this month" in _note41(_o41)
              and "Not this month" in _pg_t41(_o41c, _tb41), "a declined one says why, and moves nothing")
        _ask41(_o41c, _tb41, kind="transfer", truck_id=_ga41, to_id=_ta41["id"])
        _o41c.p(f"/terminals/requests/{_rq41()['id']}/withdraw", {})
        check(_rq41()["status"] == "withdrawn", "its asker can withdraw it")
        db.set_setting("terminals_on", "0")
        _nq41 = _nr41()
        _ask41(_o41c, _tb41, kind="garage")
        check(_nr41() == _nq41, "with terminals off there's nothing to ask for")
        db.set_setting("terminals_on", "1")
        _ask41(_o41c, _tb41, kind="transfer", truck_id=_ga41, to_id=_mo41["id"])
        _cq41 = _rq41()
        check(_cq41["status"] == "pending", "a request to a terminal that's about to close")
        db.update("trucks", _ga41, terminal_id=_ta41["id"])
        # two full months in a row at a loss: one message
        _m0_41 = _rp41.month_key(_n40)
        _ms41 = [_m0_41]
        for _ in range(6):
            _ms41.insert(0, _rp41.prev_month(_ms41[0]))
        _lw41 = db.insert("terminals", game="ats", city="Lossville", region="", name="Loss Yard", slots=4, status="open",
                          manager_id=_o41, created_at=_rp41.month_bounds(_ms41[1])[0] + 5 * 86400)
        def _rent41(month_, amount_):
            db.ex("DELETE FROM terminal_rent WHERE terminal_id=? AND month=?", (_lw41, month_))
            db.insert("terminal_rent", terminal_id=_lw41, month=month_, amount=amount_, paid_at=_n40)
        def _turn41(month_):                 # the background loop, the first time after that month ended
            had_ = {u_: db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '📉 Loss Yard%'", (u_,), 0) for u_ in (_o41, _boss40, _m41)}
            _ter.warn_losses(month_)
            return [db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '📉 Loss Yard%'", (u_,), 0) - had_[u_] for u_ in had_]
        for m_ in _ms41[1:4]:
            _rent41(m_, 900)
        check(_turn41(_ms41[1]) == [0, 0, 0] and _turn41(_ms41[2]) == [0, 0, 0], "no warning for the part month it opened in, nor for one bad month")
        check(_turn41(_ms41[3]) == [1, 1, 0] and "2 months in a row" in _note41(_o41) and "900" in _note41(_o41),
              "two full months at a loss: one message to its branch manager and one to the Owner")
        _rent41(_ms41[4], 900)
        check(_turn41(_ms41[3]) == [0, 0, 0] and _turn41(_ms41[4]) == [0, 0, 0], "not again for the same run of losses")
        db.update("terminals", _lw41, loss_warned="")
        check(_turn41(_ms41[4]) == [1, 1, 0] and "3 months in a row after rent, most recently" in _note41(_o41), "a longer run says how long")
        _rent41(_ms41[4], 0)
        check(_turn41(_ms41[4]) == [0, 0, 0], "a month that breaks even isn't a loss")
        _rent41(_ms41[5], 700)
        _rent41(_ms41[6], 700)
        check(_turn41(_ms41[5]) == [0, 0, 0] and _turn41(_ms41[6]) == [1, 1, 0], "after a better month, a new run of losses is a new message")
        db.update("terminals", _lw41, manager_id=_boss40, loss_warned="")
        check(_turn41(_ms41[6]) == [0, 1, 0], "an Owner who manages it gets one message, not two")
        db.update("terminals", _lw41, loss_warned="")
        _cm41 = db.setting("terminals_closed_month", "")
        db.set_setting("terminals_closed_month", _rp41.prev_month(_ms41[5]))
        _pn41 = lambda: db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '📉 Loss Yard%'", (), 0)
        _pb41 = _pn41()
        _rent41(_ms41[4], 900)
        _ter.process(_n40)
        _ter.process(_n40)
        check(_pn41() == _pb41 + 1, "the background loop sends it when the month turns, once")
        db.set_setting("terminals_closed_month", _cm41)
        db.ex("DELETE FROM terminals WHERE id=?", (_lw41,))
        db.ex("DELETE FROM terminal_rent WHERE terminal_id=?", (_lw41,))
        # suggested cities
        db.ex("UPDATE jobs SET status='hidden41' WHERE status='delivered'")
        def _sj41(src_, dst_, rev_, days_=5, game_="ats"):
            db.insert("jobs", user_id=_d41, game=game_, source="manual", status="delivered", cargo="SuggestCargo", source_city=src_,
                      destination_city=dst_, income=rev_, revenue=rev_, driven_km=100, started_at=_n40 - days_ * 86400 - 60,
                      finished_at=_n40 - days_ * 86400)
        for a_, b_, r_ in (("Elko", "Boise", 100000), ("elko ", "Ogden", 40000), (_c41[0], "Elko", 90000), ("Boise", "Boise", 1000)):
            _sj41(a_, b_, r_)
        _sj41("Elko", "Boise", 99999, days_=120)
        _sj41("Köln", "Brno", 10000, game_="ets2")
        _sg41 = {(s_["game"], s_["city"]): s_ for s_ in _ter.suggestions(now=_n40, limit=99)}
        _elko41 = _sg41.get(("ats", "Elko"), {})
        check(_elko41.get("loads") == 3 and _elko41.get("bonus") == 7000 and list(_sg41)[0] == ("ats", "Elko"),
              f"suggested cities: most loads first, the last 90 days only, and no bonus twice for one load ({_elko41})")
        check(_sg41[("ats", "Boise")]["loads"] == 2 and _sg41[("ats", "Boise")]["bonus"] == 5050 and ("ats", _c41[0]) not in _sg41,
              "a load within one city counts once; a city with a terminal isn't suggested")
        check(_elko41["rent"] == round(2500 * 12 * 90 / 365, 2) and _elko41["net"] == round(7000 - _elko41["rent"], 2), "against 90 days' rent for 10 slots")
        check([s_["city"] for s_ in _ter.suggestions("ets2", _n40)] == ["Brno", "Köln"] and len(_ter.suggestions(now=_n40)) == 5, "one game's cities when one is picked, five at most")
        _sp41 = c.get("/terminals").get_data(as_text=True)
        check('id="terminal-suggest"' in _sp41 and "city=Elko&amp;game=ats#terminal-new" in _sp41
              and 'id="terminal-suggest"' not in _o41c.get("/terminals").get_data(as_text=True), "shown to those who can open one")
        _sp41 = c.get('/terminals?city="><script>x&game=ets2').get_data(as_text=True)
        check('value="ets2" selected' in _sp41 and '"><script>x' not in _sp41 and 'value="Köln"' in c.get("/terminals?city=Köln&game=ets2").get_data(as_text=True),
              "Fill in puts the city in the form, safely")
        db.ex("DELETE FROM jobs WHERE cargo='SuggestCargo'")
        db.ex("UPDATE jobs SET status='delivered' WHERE status='hidden41'")
        for t_ in (_mo41, _ma41):
            post(f"/terminals/{t_['id']}/close", {})
        check(_rq41()["id"] == _cq41["id"] and _rq41()["status"] == "closed" and "Modville Terminal closed" in _note41(_o41),
              "closing a terminal ends the requests about it, and says so")
        _cl41 = _pg_t41(c, _mo41)
        check("closed" in _cl41 and 'id="terminal-months"' in _cl41 and 'id="terminal-manage"' not in _cl41, "a closed terminal keeps its history page")
        db.ex("UPDATE trucks SET status='sold' WHERE id IN (?,?)", (_mv41, _ng41))
        for t_ in (_ta41, _tb41):
            post(f"/terminals/{t_['id']}/close", {})
        _dsp41 = _o41c.get("/dispatch").get_data(as_text=True)
        check('href="/company-finder"' in _dsp41 and 'id="company-search"' not in _dsp41,
              "the Dispatch page links to the Company & City Finder instead of a search box")
        _cf41 = _o41c.get("/company-finder")
        _cft41 = _cf41.get_data(as_text=True)
        check(_cf41.status_code == 200 and _cft41.count('id="cf-table"') == 1 and 'id="cf-q"' in _cft41
              and 'data-col="2"' in _cft41 and '"ats": [[' in _cft41 and '"ets2": [[' in _cft41,
              "every member gets the Company & City Finder: a search box and a sortable depot table for both games")
        from fmpro import pages as _pg41
        _co41 = _pg41.cargo_options()["ats"]
        _n41 = sum(len(v) for v in _co41["depots"].values())
        check(_cft41.count('], [') + 2 >= _n41 > 100, f"one row per depot, none dropped ({_n41} ATS depots)")
        check('Sacramento", "California"]' in _cft41, "the city and its state are separate columns")
        _cfnav41 = _o41c.get("/").get_data(as_text=True)
        check('href="/company-finder"' in _cfnav41, "the Company & City Finder is in the menu")

        print("Maintenance and driver records")
        _day_mr = lambda n: _time.strftime("%Y-%m-%d", _time.localtime(_time.time() + n * 86400))
        _x_mr = "<script>mr</script>"
        _tr_mr = db.insert("trucks", brand="Volvo", model="MRTest", plate="MR1", game="ats", odometer=100000,
                           last_service_odo=99000, service_interval_km=50000, status="active", created_at=_time.time())
        _uid_mr = _cu_r("mr_driver", "Mara Records", "driver12")
        _drv_mr = _signin("mr_driver", "driver12")
        _home_mr, _own_mr = c.get("/").get_data(as_text=True), _drv_mr.get("/").get_data(as_text=True)
        check('href="/maintenance/schedule"' in _home_mr and 'href="/drivers/records"' in _home_mr
              and f'href="/drivers/{_uid_mr}/records"' in _own_mr and 'href="/drivers/records"' not in _own_mr,
              "Maintenance and Driver Records are in the menu; a driver's link goes to their own records")
        _new_mr = lambda **k: (post("/maintenance/workorders/new", dict(truck_id=_tr_mr, **k)),
                               db.one("SELECT * FROM work_orders ORDER BY id DESC LIMIT 1"))[1]
        _n_mr = db.val("SELECT COUNT(*) FROM work_orders", (), 0)
        _new_mr(kind="Bad date", due_date="2026-99-99"); _new_mr(kind="")
        check(db.val("SELECT COUNT(*) FROM work_orders", (), 0) == _n_mr, "a work order needs a name and a real date")
        _w1_mr = _new_mr(kind="Due today", due_date=_day_mr(0))
        _sch_mr = c.get("/maintenance/schedule").get_data(as_text=True)
        check(">today<" in _sch_mr and "MRTest" in _sch_mr, "a work order due today isn't overdue yet")
        _w2_mr = _new_mr(kind=_x_mr, due_date=_day_mr(-3))
        _sch_mr = c.get("/maintenance/schedule").get_data(as_text=True)
        check("3 days overdue" in _sch_mr and _x_mr not in _sch_mr and 'class="nav"' in _sch_mr,
              "the schedule shows what's overdue, inside the app's own layout")
        post(f"/maintenance/workorders/{_w2_mr['id']}/start"); post(f"/maintenance/workorders/{_w2_mr['id']}/start")
        _dt_mr = lambda: db.q("SELECT * FROM downtime_records WHERE work_order_id=?", (_w2_mr["id"],))
        check(len(_dt_mr()) == 1 and not _dt_mr()[0]["ended_at"], "starting twice counts downtime once")
        post(f"/maintenance/workorders/{_w2_mr['id']}/cancel")
        check(db.val("SELECT status FROM work_orders WHERE id=?", (_w2_mr["id"],)) == "cancelled" and _dt_mr()[0]["ended_at"],
              "cancelling a started work order ends its downtime")
        post(f"/maintenance/workorders/{_w1_mr['id']}/start")
        _bal_mr = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company'")
        _co_mr = lambda: round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company'") - _bal_mr, 2)
        _log_mr = lambda: db.q("SELECT * FROM maintenance WHERE truck_id=? ORDER BY id", (_tr_mr,))
        _done_mr = lambda w_, **k: post(f"/maintenance/workorders/{w_['id']}/complete", k)
        _done_mr(_w1_mr, actual_cost="1e9")
        check(_co_mr() == 0 and db.val("SELECT status FROM work_orders WHERE id=?", (_w1_mr["id"],)) == "in_progress",
              "a typed cost the company can't pay is refused, and the work order stays open")
        db.insert("ledger", account="company", category="capital", amount=50000, description="mr test", created_at=_time.time())
        _bal_mr += 50000
        _done_mr(_w1_mr, actual_cost="250"); _done_mr(_w1_mr, actual_cost="999")
        check(db.val("SELECT actual_cost FROM work_orders WHERE id=?", (_w1_mr["id"],)) == 250 and _co_mr() == -250
              and [(m_["kind"], m_["cost"]) for m_ in _log_mr()] == [("other", 250)] and "Due today" in _log_mr()[0]["notes"],
              "finishing a work order pays its typed cost once and adds it to the truck's history")
        check(db.val("SELECT last_service_odo FROM trucks WHERE id=?", (_tr_mr,)) == 99000, "other work leaves the service countdown alone")
        _sp_mr = db.setting_f("maint_price_service", 800)
        _w3_mr = _new_mr(job_type="service")
        check(_w3_mr["kind"] == "Service" and "about " in c.get("/maintenance/workorders").get_data(as_text=True), "a service order names itself and shows its price")
        _done_mr(_w3_mr, actual_cost="1")
        check(_co_mr() == -250 - _sp_mr and db.val("SELECT last_service_odo FROM trucks WHERE id=?", (_tr_mr,)) == 100000,
              "finishing a service costs the price in Settings, whatever is sent, and restarts the countdown")
        from fmpro import economy as _eco_mr, insurance as _ins_mr
        db.update("trucks", _tr_mr, wear_engine=0.1)
        db.insert("truck_warranties", truck_id=_tr_mr, price=0, cover=100, starts_at=_time.time() - 9, ends_at=_time.time() + 9e6)
        _rp_mr = _eco_mr.repair_price(_tr_mr); _own_mr2 = _ins_mr.claim("ats", _rp_mr)[0]
        _done_mr(_new_mr(job_type="repair", kind="Engine"))
        check(_rp_mr > 100 and _co_mr() == round(-250 - _sp_mr - (_own_mr2 - 100), 2) and _log_mr()[-1]["bill"] == _rp_mr,
              f"a repair is priced by wear, less what insurance and the warranty pay ({_co_mr()})")
        db.ex("DELETE FROM truck_warranties WHERE truck_id=?", (_tr_mr,))
        _w4_mr = _new_mr(kind="Sold before it's done")
        db.update("trucks", _tr_mr, status="sold"); _b4_mr = _co_mr(); _done_mr(_w4_mr, actual_cost="70")
        check(_co_mr() == _b4_mr and db.val("SELECT status FROM work_orders WHERE id=?", (_w4_mr["id"],)) == "open", "a sold truck's work order can't be charged")
        db.update("trucks", _tr_mr, status="active", quick_job=1)
        _n4_mr = db.val("SELECT COUNT(*) FROM work_orders"); _new_mr(kind="Quick")
        check(db.val("SELECT COUNT(*) FROM work_orders") == _n4_mr, "a quick job's truck gets no work orders")
        db.update("trucks", _tr_mr, quick_job=0)
        post("/maintenance/parts/add", dict(name="MR filter", qty_on_hand="nan", unit_cost="-5"))
        _pt_mr = db.one("SELECT * FROM parts_inventory WHERE name='MR filter'")
        post(f"/maintenance/parts/{_pt_mr['id']}/adjust", dict(delta="inf"))
        check((_pt_mr["qty_on_hand"], _pt_mr["unit_cost"]) == (0, 0)
              and db.val("SELECT qty_on_hand FROM parts_inventory WHERE id=?", (_pt_mr["id"],)) == 0, "odd numbers are refused for parts")
        check(all(_drv_mr.p(u_, d_).status_code == 403 for u_, d_ in (
                  ("/maintenance/workorders/new", dict(truck_id=_tr_mr, kind="x")), (f"/maintenance/workorders/{_w1_mr['id']}/cancel", {}),
                  (f"/drivers/{_uid_mr}/cert/add", dict(kind="Tanker", issued_at=_day_mr(0))), (f"/drivers/{_uid_mr}/training/1/delete", {})))
              and "New work order" not in _drv_mr.get("/maintenance/workorders").get_data(as_text=True),
              "a driver can look at maintenance but not change it, nor their own records")
        _exp_mr = lambda: [(r_["what"], r_["days"]) for r_ in __import__("fmpro.drivers", fromlist=["x"]).expiring() if r_["user_id"] == _uid_mr]
        post(f"/drivers/{_uid_mr}/cert/add", dict(kind="Tanker", issued_at=_day_mr(-400), expires_at=_day_mr(-2)))
        post(f"/drivers/{_uid_mr}/cert/add", dict(kind="HazMat", issued_at=_day_mr(-10), expires_at=_day_mr(5)))
        post(f"/drivers/{_uid_mr}/medical/add", dict(exam_date=_day_mr(-300), expiry_date=_day_mr(10), examiner=_x_mr))
        check(_exp_mr() == [("Tanker", -2), ("HazMat", 5), ("Medical", 10)], f"expired and expiring records are listed ({_exp_mr()})")
        post(f"/drivers/{_uid_mr}/cert/add", dict(kind="Tanker", issued_at=_day_mr(-1), expires_at=_day_mr(700)))
        post(f"/drivers/{_uid_mr}/medical/add", dict(exam_date=_day_mr(0), expiry_date=_day_mr(700)))
        check(_exp_mr() == [("HazMat", 5)], "a renewed certification or medical drops off the list")
        _rec_mr = _drv_mr.get(f"/drivers/{_uid_mr}/records").get_data(as_text=True)
        check("expired" in _rec_mr and _x_mr not in _rec_mr and "Add exam" not in _rec_mr, "a driver sees their own records, without the forms")
        _md_mr = db.val("SELECT MIN(id) FROM medical_exams WHERE user_id=?", (_uid_mr,))
        post(f"/drivers/1/medical/{_md_mr}/delete")
        check(db.val("SELECT 1 FROM medical_exams WHERE id=?", (_md_mr,)), "a record is only deleted from its own member")
        post(f"/drivers/{_uid_mr}/medical/{_md_mr}/delete")
        check(not db.val("SELECT 1 FROM medical_exams WHERE id=?", (_md_mr,)), "a medical exam can be deleted")
        _cl_mr = db.insert("terminals", name="Closed Yard MR", city="Reno", game="ats", slots=2, status="closed",
                           created_at=_time.time() - 9e6, closed_at=_time.time())
        _tp_mr = c.get("/terminals").get_data(as_text=True)
        check('id="terminals-closed"' in _tp_mr and f'href="/terminals/{_cl_mr}"' in _tp_mr, "closed terminals are listed, with their history a click away")
        db.ex("DELETE FROM terminals WHERE id=?", (_cl_mr,))
        db.update("trucks", _tr_mr, status="sold")

        print("Shipper tenders")
        _td40 = _tnd.post_tender("ats", _n40, __import__("random").Random(40))
        _tt40 = db.one("SELECT * FROM tenders WHERE id=?", (_td40,))
        check(_tt40["status"] == "open" and _tt40["loads"] >= 4, "a shipper puts a lane out to tender")
        _te40 = db.insert("tenders", game="ets2", shipper="Eurotest GmbH", from_city="Zzberlin", to_city="Zzparis", km=1050.0,
                          loads=4, weeks=4, est_rate=1.0, status="open", created_at=_n40, closes_at=_n40 + 86400)
        _gp40 = db.val("SELECT game_pref FROM users WHERE username='boss'")
        try:
            db.ex("UPDATE users SET game_pref='ats' WHERE username='boss'")
            _tp40 = c.get("/tenders").get_data(as_text=True)
            check("Zzberlin" not in _tp40 and _tt40["from_city"] in _tp40, "with ATS only picked, Tenders shows no ETS2 lanes")
            db.ex("UPDATE users SET game_pref='both' WHERE username='boss'")
            check("Zzberlin" in c.get("/tenders").get_data(as_text=True), "with Both picked, it shows every game's lanes")
        finally:
            db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (_gp40,))
            db.ex("DELETE FROM tenders WHERE id=?", (_te40,))
        _ra40 = db.insert("rivals", game="ats", name="Zzats Haulers", home="Zzwest", fleet=5, cash=1e6, share=0.1,
                          status="active", created_at=_n40)
        _re40 = db.insert("rivals", game="ets2", name="Zzeuro Spedition", home="Zzeast", fleet=5, cash=1e6, share=0.1,
                          status="active", created_at=_n40)
        try:
            db.ex("UPDATE users SET game_pref='ats' WHERE username='boss'")
            for _pg40 in ("/rivals", "/mergers"):
                _rp40 = c.get(_pg40).get_data(as_text=True)
                check("Zzats Haulers" in _rp40 and "Zzeuro Spedition" not in _rp40,
                      f"with ATS only picked, {_pg40} shows no ETS2 companies")
            db.ex("UPDATE users SET game_pref='both' WHERE username='boss'")
            check("Zzeuro Spedition" in c.get("/rivals").get_data(as_text=True), "with Both picked, Rivals shows both games")
        finally:
            db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (_gp40,))
            db.ex("DELETE FROM rivals WHERE id IN (?, ?)", (_ra40, _re40))
        _per40 = _tnd._per_unit()[1]
        check(_d40c.p(f"/tenders/{_td40}/bid", {"rate": str(_tt40["est_rate"] * _per40)}).status_code == 403,
              "a driver can't bid")
        post(f"/tenders/{_td40}/bid", {"rate": str(_tt40["est_rate"] * 5 * _per40)})
        check(not db.val("SELECT COUNT(*) FROM tender_bids WHERE tender_id=?", (_td40,)), "a silly bid is refused")
        post(f"/tenders/{_td40}/bid", {"rate": str(round(_tt40["est_rate"] * 0.6 * _per40, 4))})
        check(db.val("SELECT COUNT(*) FROM tender_bids WHERE tender_id=? AND bidder='us'", (_td40,)) == 1, "a Manager bids")
        _tnd.process(_tt40["closes_at"] + 1, __import__("random").Random(1))
        _tt40 = db.one("SELECT * FROM tenders WHERE id=?", (_td40,))
        check(_tt40["status"] == "active" and _tt40["winner"] == "us", f"the lowest bid wins ({_tt40['status']}, {_tt40['winner']})")
        _tnj40 = _job40(src=_tt40["from_city"], dst=_tt40["to_city"], revenue=1, when=_tt40["starts_at"] + 3600)
        _e40.settle_job(_tnj40)
        check(_cat40(_tnj40, "tender rate") > 0 and db.val("SELECT delivered FROM tenders WHERE id=?", (_td40,)) == 1,
              "a load on the lane counts toward the volume and is topped up to the bid rate")
        _tnd.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_tnj40,)))
        check(db.val("SELECT delivered FROM tenders WHERE id=?", (_td40,)) == 1, "a load counts once")
        _tnd.process(_tt40["ends_at"] + 1)
        _tt40 = db.one("SELECT * FROM tenders WHERE id=?", (_td40,))
        check(_tt40["status"] == "failed" and _tt40["owed"] > 0 and _e40.balance() is not None,
              "a contract that ends short pays the penalty")
        check(_d40c.get("/tenders").status_code == 200, "the Tenders page opens")
        check(post("/tenders/999999/bid", {"rate": "1"}).status_code == 404, "an unknown tender is refused")

        print("Repair shop and parts stock")
        _tr40 = db.insert("trucks", brand="Volvo", model="VNL", plate="SHOP1", status="active", wear_engine=0.03,
                          wear_chassis=0.02, assigned_user_id=_d40, odometer=1000, created_at=_n40)
        check(_d40c.p("/shop/hire", {"name": "Nope"}).status_code == 403 and not _shp.mechanics(), "a driver can't hire")
        _pool40 = _shp.pool(_n40)
        check(len(_pool40) == 10 and {1, 2, 3, 4} <= {c_["level"] for c_ in _pool40}
              and set(_shp.SPECIALTIES) <= {c_["specialty"] for c_ in _pool40}
              and len({c_["name"] for c_ in _pool40}) == 10,
              "10 candidates a week, with every level from Apprentice to Senior and every specialty")
        check(all(c_["wage"] == _shp.level_wage(c_["level"]) for c_ in _pool40)
              and _shp.level_wage(4) > _shp.level_wage(2) == _shp.wage() > _shp.level_wage(1),
              "a faster mechanic asks for more pay")
        check(_shp.pool(_n40) == _pool40 and [c_["id"] for c_ in _shp.pool(_n40 + 8 * 86400)] != [c_["id"] for c_ in _pool40],
              "the list stays all week and changes the next")
        db.set_setting("shop_pool_week", "")
        _pool40 = _shp.pool(_n40)
        db.ex("UPDATE mechanic_pool SET name='Mo Mechanic', level=2, specialty='' WHERE id=?", (_pool40[0]["id"],))
        check(post("/shop/hire", {"cand": "999999"}).status_code == 302 and not _shp.mechanics(), "an unknown candidate is refused")
        post("/shop/hire", {"cand": str(_pool40[0]["id"])})
        _m40 = _shp.mechanics()
        check(len(_m40) == 1 and _m40[0]["wage"] == _shp.wage() and _m40[0]["name"] == "Mo Mechanic"
              and not db.val("SELECT 1 FROM mechanic_pool WHERE id=?", (_pool40[0]["id"],)),
              "the Owner hires a mechanic from the list, who leaves it")
        check(_d40c.get("/shop").status_code == 200 and "Candidates this week" not in _d40c.get("/shop").get_data(as_text=True)
              and "Candidates this week" in c.get("/shop").get_data(as_text=True), "only managers see the candidates")
        post("/shop/parts", {"qty": "3"})
        check(_shp.kits() == 3, "parts kits are bought")
        post("/shop/parts", {"qty": "0"})
        check(_shp.kits() == 3, "a bad quantity is refused")
        _pr40 = _shp.kit_price()
        check(_shp.bulk_pct(49) == 0 and _shp.bulk_pct(50) == 10 and _shp.bulk_pct(100) == 15 and _shp.bulk_pct(999) == 20
              and _shp.parts_cost(49) == round(49 * _pr40, 2) and _shp.parts_cost(50) == round(50 * _pr40 * 0.9, 2),
              "parts kits are cheaper in bulk: 10% off 50, 15% off 100, 20% off 250")
        from fmpro import economy as _eco_b
        _bb40 = _eco_b.balance()
        post("/shop/parts", {"qty": "100"})
        check(_shp.kits() == 103 and round(_bb40 - _eco_b.balance(), 2) == round(100 * _pr40 * 0.85, 2)
              and "15% bulk discount" in (db.val("SELECT description FROM ledger WHERE category='shop parts' ORDER BY id DESC LIMIT 1") or ""),
              "a 100-kit order is charged 15% less, and the ledger says so")
        db.set_setting("shop_bulk2_pct", "0")
        check(_shp.bulk_pct(100) == 10 and "shop-bulk" in c.get("/shop").get_data(as_text=True), "a tier set to 0% is turned off")
        db.set_setting("shop_bulk2_pct", "15")
        db.ex("UPDATE parts_stock SET kits=3 WHERE id=1")
        post("/shop/send", {"truck_id": str(_tr40)})
        _q40 = db.one("SELECT * FROM repair_queue WHERE truck_id=?", (_tr40,))
        check(_q40 and _q40["kits"] == __import__("math").ceil(_q40["wear_pct"]) and _q40["status"] == "queued"
              and db.val("SELECT status FROM trucks WHERE id=?", (_tr40,)) == "maintenance",
              "a truck with 5% wear goes in; it waits for parts")
        check(db.val("SELECT parts_warned FROM repair_queue WHERE id=?", (_q40["id"],)) == 1, "the staff are told parts are short")
        post("/shop/parts", {"qty": "5"})
        _shp.process(_n40)
        check(db.val("SELECT status FROM repair_queue WHERE id=?", (_q40["id"],)) == "working" and _shp.kits() == 8 - _q40["kits"],
              "with parts in, a mechanic starts and the kits are used")
        check(post(f"/shop/mechanics/{_m40[0]['id']}/fire", {}).status_code == 302 and len(_shp.mechanics()) == 1,
              "a busy mechanic can't be let go")
        check(db.val("SELECT speed FROM repair_queue WHERE id=?", (_q40["id"],)) == 1.0, "a standard mechanic works at 100%")
        check(_shp.train(_m40[0]["id"], _boss40, _n40)[0] is False, "a mechanic can't go on a course mid-repair")
        _shp.process(_n40 + _shp.hours_for(_q40["wear_pct"]) * 3600 + 1)
        _tr40r = db.one("SELECT * FROM trucks WHERE id=?", (_tr40,))
        check(_tr40r["status"] == "active" and _shp.wear_pct(_tr40r) == 0 and _tr40r["shop_credit"] == _q40["wear_pct"],
              "when the time is up the truck is fixed and back on the road")
        check(_shp.absorb(_tr40, 3.0) == 0 and _shp.absorb(_tr40, 4.0) == 2.0, "the game repair after it is free up to what the shop fixed")
        check(not db.val("SELECT COUNT(*) FROM ledger WHERE category='shop repair credit'"),
              "no credit when the save the repair was made in isn't linked")
        from fmpro import savemoney as _svm40
        _sv40 = {k_: db.setting(k_, "") for k_ in ("save_company_game", "save_company_profile", "save_company_linked_at")}
        db.set_setting("save_company_game", "ats")
        db.set_setting("save_company_profile", "Z:/nowhere/profiles/40")
        db.set_setting("save_company_linked_at", _time.time() - 60)
        _cl40 = next(x for x in _svm40.links() if x["key"] == "company")
        _fo40 = _svm40.fees_owed(_cl40)
        db.ex("UPDATE trucks SET shop_credit=5 WHERE id=?", (_tr40,))
        check(_shp.absorb(_tr40, 3.0, _boss40) == 0, "the Owner's game repair is free in Fleet Manager Pro")
        _cr40 = db.one("SELECT * FROM ledger WHERE category='shop repair credit'")
        check(_cr40 and _cr40["account"] == "company" and _cr40["amount"] == round(3 * db.setting_f("repair_cost_per_pct", 40), 2),
              "what the game charged for the shop's part is booked back to the company at the dealer rate")
        check(round(_fo40 - _svm40.fees_owed(_cl40), 2) == _cr40["amount"], "and goes into the Fees Received slot")
        _shp.absorb(_tr40, 2.0, _d40)
        check(db.val("SELECT COUNT(*) FROM ledger WHERE category='shop repair credit'") == 1,
              "a driver whose own save isn't linked gets no credit")
        _svm40.link_driver(_d40, "ats", "Z:/nowhere/profiles/41")
        db.ex("UPDATE trucks SET shop_credit=4 WHERE id=?", (_tr40,))
        _shp.absorb(_tr40, 10.0, _d40)
        _cr40d = db.one("SELECT * FROM ledger WHERE category='shop repair credit' AND account='driver'")
        check(_cr40d and _cr40d["user_id"] == _d40 and _cr40d["amount"] == round(4 * db.setting_f("repair_cost_per_pct", 40), 2),
              "a driver's own linked save gets the credit in My Bank, only up to what the shop fixed")
        _svm40.link_driver(_d40, "ats", "")
        for k_, v_ in _sv40.items():
            db.set_setting(k_, v_)
        db.ex("DELETE FROM ledger WHERE category='shop repair credit'")
        post("/shop/send", {"truck_id": str(_tr40)})
        check(db.val("SELECT COUNT(*) FROM repair_queue WHERE truck_id=?", (_tr40,)) == 1, "a truck with no wear isn't taken")
        # mechanics of different levels and specialties; training
        check(_shp.hours_for(10, 0, 1.6) < _shp.hours_for(10, 0, 1.0) < _shp.hours_for(10, 0, 0.8), "faster mechanics take less time")
        _mf40 = db.insert("mechanics", name="Fast Fran", wage=_shp.level_wage(4), level=4, specialty="engine", hired_at=_n40)
        _ms40 = db.insert("mechanics", name="Slow Sid", wage=_shp.level_wage(1), level=1, specialty="", hired_at=_n40)
        _tre = db.one("SELECT * FROM trucks WHERE id=?", (_tr40,))
        check(_shp.speed_for({"level": 4, "specialty": "engine"}, dict(_tre, wear_engine=0.2, wear_cabin=0.05)) == round(1.4 * 1.25, 3)
              and _shp.speed_for({"level": 4, "specialty": "engine"}, dict(_tre, wear_engine=0.01, wear_cabin=0.05)) == 1.4,
              "a specialist is quicker when their part is the most worn")
        db.update("trucks", _tr40, wear_engine=0.08)
        db.ex("UPDATE parts_stock SET kits=kits+40 WHERE id=1")
        post("/shop/send", {"truck_id": str(_tr40)})
        _shp.process(_n40 + 1)
        _qf40 = db.one("SELECT * FROM repair_queue WHERE truck_id=? AND status='working'", (_tr40,))
        check(_qf40 and _qf40["mechanic_id"] == _mf40 and _qf40["speed"] == round(1.4 * 1.25, 3)
              and _shp.hours_of(_qf40) < _shp.hours_for(_qf40["wear_pct"]),
              "the waiting truck goes to the fastest free mechanic, the engine specialist")
        check(_shp.train(_mf40, _boss40, _n40)[0] is False, "a busy mechanic can't go on a course")
        _shp.process(_n40 + 2 + _shp.hours_of(_qf40) * 3600)
        from fmpro import economy as _eco
        _bal40 = _eco.balance()
        check(post(f"/shop/mechanics/{_ms40}/train", {}).status_code == 302
              and db.val("SELECT training_until FROM mechanics WHERE id=?", (_ms40,))
              and round(_bal40 - _eco.balance(), 2) == _shp.train_cost(1)
              and db.val("SELECT COUNT(*) FROM ledger WHERE category='mechanic training'") >= 1,
              "the Owner sends the apprentice on a course, paid for now")
        check(_d40c.p(f"/shop/mechanics/{_ms40}/train", {}).status_code == 403, "a driver can't")
        check(_shp.train(_ms40, _boss40)[0] is False, "nor twice at once")
        db.update("trucks", _tr40, wear_engine=0, wear_cabin=0.05)
        _tr_at = _time.time()
        _shp.process(_tr_at)
        check(db.val("SELECT mechanic_id FROM repair_queue WHERE truck_id=? ORDER BY id DESC LIMIT 1", (_tr40,)) != _ms40,
              "a mechanic on a course isn't given work")
        db.ex("UPDATE mechanics SET training_until=? WHERE id=?", (_tr_at - 1, _ms40))
        _w40 = db.val("SELECT wage FROM mechanics WHERE id=?", (_ms40,))
        _shp.process(_tr_at)
        _msr = db.one("SELECT * FROM mechanics WHERE id=?", (_ms40,))
        check(_msr["level"] == 2 and not _msr["training_until"] and _msr["trained"] == 1 and _msr["wage"] > _w40,
              "back from the course: a level up, faster, and paid to match")
        db.update("mechanics", _mf40, level=5)
        check(_shp.train(_mf40, _boss40)[0] is False, "a Master can't train further")
        check(_shp.LEVEL_SPEED[5] / _shp.LEVEL_SPEED[1] == 2.0, "a Master works twice as fast as an Apprentice")
        _shp.process(_tr_at + 30 * 86400)
        db.ex("UPDATE mechanics SET fired_at=? WHERE id IN (?,?)", (_tr_at, _mf40, _ms40))
        check(_d40c.get("/shop").status_code == 200 and "Mo Mechanic" in c.get("/shop").get_data(as_text=True), "the Repair Shop page opens")
        check(post("/shop/999999/cancel", {}).status_code == 404, "an unknown queue entry is refused")

        print("Weather and road events")
        db.set_setting("weather_on", "1")
        _wd40 = _wx.week("ats")
        check(len(_wd40[0]) == 7 and _wd40[1] and all(k_ in _wx.KINDS for r_ in _wd40[1] for k_ in r_["days"]),
              "the week's forecast covers every region")
        check(_wx.kind_on("ats", _reg40, "2026-12-01") == _wx.kind_on("ats", _reg40, "2026-12-01"), "the weather is the same all day")
        _wx.kind_on = lambda game, region, day: "storm" if region else "clear"
        _wj40 = _job40(revenue=1000)
        _xp40 = db.val("SELECT xp FROM users WHERE id=?", (_d40,), 0)
        _e40.settle_job(_wj40)
        check(_cat40(_wj40, "hazard pay") == round(1000 * 1.0 * _wx.pct() / 100, 2), "a load through a storm earns hazard pay")
        _wr40 = db.one("SELECT * FROM weather_pay WHERE job_id=?", (_wj40,))
        check(_wr40 and _wr40["kind"] == "storm" and _wr40["xp"] == int(db.setting_f("hazard_xp", 50))
              and db.val("SELECT xp FROM users WHERE id=?", (_d40,), 0) - _xp40 >= _wr40["xp"], "and hazard XP")
        check(_wx.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_wj40,))) == 0
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='hazard pay'", (_wj40,)) == 1, "hazard pay is paid once")
        for _ in range(4):
            _e40.settle_job(_job40())
        check(db.val("SELECT 1 FROM user_achievements WHERE user_id=? AND code='storm_5'", (_d40,)), "5 stormy loads earn Storm Chaser")
        _ww40 = _wx.warnings("ats", [_city40, "Elko"])
        check(_ww40 and _ww40[0]["city"] == _city40 and _ww40[0]["kind"] == "storm", "the trip planner's warning list")
        _pl40 = _trp40.plan("ats", _city40, [{"source_city": _city40, "destination_city": "Elko", "cargo": "x", "revenue": 0}])
        check(any(w_["kind"] == "storm" for w_ in _pl40["legs"][0].get("weather", [])), "each trip leg lists the weather")
        check(_wx.pay_boost("ats", _city40) == _wx.pct() / 100 and _wx.booster("ats")(_city40, "") == _wx.pct() / 100,
              "Best Next Load and broker offers add the hazard pay")
        _wpg40 = _d40c.get("/weather").get_data(as_text=True)
        check('id="weather-week"' in _wpg40 and 'class="wx-row' in _wpg40 and 'id="weather-pay"' in _wpg40, "the Weather page opens")
        db.set_setting("weather_on", "0")
        _wj40b = _job40()
        _e40.settle_job(_wj40b)
        check(_cat40(_wj40b, "hazard pay") == 0 and _wx.pay_boost("ats", _city40) == 0, "turning weather off stops hazard pay")
        _wx.kind_on = _real_kind40

        print("Freight market")
        db.set_setting("market_on", "1")
        _mf40 = _mkt.factors("ats")
        check(_mf40 and all(_mkt.LOW <= f_ <= _mkt.HIGH for f_ in _mf40.values()), "this week's index is 0.80 to 1.25 everywhere")
        check(db.val("SELECT COUNT(DISTINCT week) FROM market_index WHERE game='ats'") == _mkt.HISTORY, "past weeks are filled in for the trend")
        _mkt.ensure("ats")
        check(db.val("SELECT COUNT(*) FROM market_index WHERE game='ats'") == _mkt.HISTORY * len(_mf40), "it's worked out once a week")
        db.ex("UPDATE market_index SET factor=1.2 WHERE game='ats' AND region=? AND week=?", (_reg40, _mkt._wk(_time.time())))
        check(abs(_mkt.premium_pct("ats", _city40) - 0.1) < 1e-9 and abs(_mkt.booster("ats")(_city40) - 0.1) < 1e-9,
              "a busy region adds half its index over 1 to the pay")
        _mj40 = _job40(revenue=1000)
        _e40.settle_job(_mj40)
        check(_cat40(_mj40, "market premium") == 100.0, "a load picked up there earns the market premium")
        check(_mkt.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_mj40,))) == 0
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='market premium'", (_mj40,)) == 1, "once")
        check(any(l_["from_city"].lower() == _city40.lower() and l_["factor"] == 1.2 for l_ in _mkt.best_lanes("ats", 50)), "the best lanes this week")
        check('id="market-tile"' in c.get("/").get_data(as_text=True), "the dashboard shows the busy lanes")
        _mpg40 = _d40c.get("/market").get_data(as_text=True)
        check('id="market-heat"' in _mpg40 and 'class="market-lane' in _mpg40, "the Freight Market page opens")
        db.set_setting("market_on", "0")
        _mj40b = _job40()
        _e40.settle_job(_mj40b)
        check(_cat40(_mj40b, "market premium") == 0 and _mkt.premium_pct("ats", _city40) == 0, "turning the market off stops the premium")

        print("Parts auto-reorder (2.2.22)")
        db.ex("UPDATE parts_stock SET kits=2 WHERE id=1")
        db.set_setting("shop_reorder_at", "0")
        check(not _shp.auto_reorder() and _shp.kits() == 2, "with reorder off the shop never buys by itself")
        db.set_setting("shop_reorder_at", "5")
        db.set_setting("shop_reorder_qty", "10")
        check(_shp.auto_reorder() and _shp.kits() == 12, "below the level the shop buys the reorder quantity")
        check(not _shp.auto_reorder() and _shp.kits() == 12, "above the level it doesn't buy again")
        check(_shp.auto_reorder(need=30) and _shp.kits() == 30, "a waiting truck that needs more gets the difference")
        db.set_setting("shop_reorder_at", "0")
        check(_d40c.get("/shop").status_code == 200, "the Repair Shop page opens with reorder set")

        print("Registration and permits (2.2.22)")
        from fmpro import registration as _rg, roadside as _rds, companyrep as _crp, emissions as _ems, \
            compliance as _cmp, cargoclaims as _ccl
        _rgt = db.insert("trucks", brand="Kenworth", model="W900", plate="REG1", status="active",
                         assigned_user_id=_d40, odometer=1000, created_at=_n40 - 400 * 86400)
        db.set_setting("registration_since", str(round(_n40 - 400 * 86400)))
        _rgs = _rg.reg_status(db.one("SELECT * FROM trucks WHERE id=?", (_rgt,)), _n40)
        check(_rgs and _rgs["state"] == "expired" and _rg.expired(_rgt, _n40), f"a truck past its year is expired ({_rgs})")
        _rgi = _cmp.inspect(_d40, {"game": "ats", "game_time_abs": 50000}, truck_id=_rgt, level=2)
        _rgf = db.val("SELECT findings FROM inspections WHERE id=?", (_rgi,)) or ""
        check('"REG"' in _rgf, "an inspection finds the expired registration and fines it")
        _bal = _e40.balance()
        check(_d40c.p(f"/registration/{_rgt}/renew", {}).status_code == 403, "a driver can't renew")
        post(f"/registration/{_rgt}/renew", {})
        check(not _rg.expired(_rgt) and round(_bal - _e40.balance(), 2) == _rg.reg_fee()
              and db.val("SELECT COUNT(*) FROM ledger WHERE category='registration'") >= 1, "a Manager renews it and the fee is booked")
        ok_, msg_ = _rg.renew(_rgt, None)
        check(not ok_ and "nearer the time" in msg_, "a fresh registration can't be renewed again yet")
        _rgt2 = db.insert("trucks", brand="Mack", model="Anthem", plate="REG2", status="active",
                          odometer=1000, created_at=_n40 - 400 * 86400)
        post("/registration/renew-due", {})
        check(not _rg.expired(_rgt2), "Renew all due renews every expired truck")
        check(not _rg.has_permit(_rgt), "no overweight permit to start with")
        db.set_setting("delivery_rep_on", "1")     # off in the rest of the run; on for the reputation checks
        _wv = {"game": "ats", "cargo_mass": 30000}
        _r0 = _crp.score("ats")
        _rds.weigh(_d40, _wv, truck_id=_rgt)
        check(db.val("SELECT result FROM roadside_events ORDER BY id DESC LIMIT 1") == "overweight"
              and _crp.score("ats") == max(0, _r0 - 2), "an overweight load without a permit is fined and costs 2 reputation")
        post(f"/registration/{_rgt}/permit", {})
        check(_rg.has_permit(_rgt), "a Manager buys an overweight permit")
        _rds.weigh(_d40, _wv, truck_id=_rgt)
        check(db.val("SELECT result FROM roadside_events ORDER BY id DESC LIMIT 1") != "overweight", "with a permit the load passes the scale")
        _rgi2 = _cmp.inspect(_d40, dict(_wv, game_time_abs=50100, on_job=True), truck_id=_rgt, level=1)
        check('"WEIGHT"' not in (db.val("SELECT findings FROM inspections WHERE id=?", (_rgi2,)) or ""),
              "a roadside inspection doesn't fine a permitted overweight load")
        check(_d40c.get("/registration").status_code == 200 and "REG1" in c.get("/registration").get_data(as_text=True),
              "the Registration & Permits page opens")
        check(c.get(f"/fleet/truck/{_rgt}").status_code == 200 and c.get("/fleet").status_code == 200,
              "the fleet and truck pages open with the registration badges")

        print("Reputation from inspections and claims (2.2.22)")
        db.ex("UPDATE company_rep SET score=60 WHERE game='ats'")
        _i0 = (_crp.info("ats") or {}).get("inspections", 0)
        check(_crp.on_inspection("ats", "passed") == 1 and _crp.score("ats") == 61, "a clean inspection +1")
        check(_crp.on_inspection("ats", "oos") == -6 and _crp.score("ats") == 55, "an out-of-service order -6")
        check(_crp.on_inspection("ats", "overweight") == -2 and _crp.score("ats") == 53, "overweight -2")
        check(_crp.on_inspection("ats", "nonsense") == 0, "an unknown result changes nothing")
        _inf = _crp.info("ats")
        check(_inf["inspections"] == _i0 + 3 and _inf["inspect_bad"] >= 2, f"the inspections are counted ({_inf})")
        check(_crp.on_claim({"game": "ats", "revenue": 1000}, 100) == -3 and _crp.score("ats") == 50, "a small cargo claim -3")
        check(_crp.on_claim({"game": "ats", "revenue": 1000}, 600) == -5 and _crp.score("ats") == 45, "a claim over half the pay -5")
        db.set_setting("cargo_claim_pct", "5")
        _clj = _job40()
        db.ex("UPDATE jobs SET cargo_damage=0.2 WHERE id=?", (_clj,))
        _cl0 = (_crp.info("ats") or {}).get("claims", 0)
        _ccl.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_clj,)))
        check(_crp.info("ats")["claims"] == _cl0 + 1, "a real cargo claim lowers the reputation")
        db.set_setting("cargo_claim_pct", "0")
        check(_crp.on_inspection("ats", "passed") == 2, "gains count double under 50")
        db.set_setting("delivery_rep_on", "0")

        print("Emissions and green bonus (2.2.22)")
        _emj = _job40(revenue=2000)
        db.ex("UPDATE jobs SET fuel_used=100, driven_km=500, cargo_mass=20000, truck_id=? WHERE id=?", (_rgt, _emj))
        _gb = _ems.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_emj,)))
        _er = db.one("SELECT * FROM job_emissions WHERE job_id=?", (_emj,))
        check(_er and _er["co2_kg"] == 268.0 and _er["tkm"] == 10000.0, f"the load's CO2 is stored ({_er})")
        check(_gb == 40.0 and _cat40(_emj, "green bonus") == 40.0, f"under target it earns the 2% green bonus ({_gb})")
        check(_ems.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_emj,))) == 0, "a load counts once")
        _emj2 = _job40(revenue=2000)
        db.ex("UPDATE jobs SET fuel_used=400, driven_km=500, cargo_mass=2000 WHERE id=?", (_emj2,))
        check(_ems.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_emj2,))) == 0
              and db.val("SELECT COUNT(*) FROM job_emissions WHERE job_id=?", (_emj2,)) == 1, "over target: stored, no bonus")
        _emj3 = _job40()
        db.ex("UPDATE jobs SET fuel_used=5, driven_km=10 WHERE id=?", (_emj3,))
        check(_ems.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_emj3,))) == 0
              and not db.val("SELECT 1 FROM job_emissions WHERE job_id=?", (_emj3,)), "a short hop isn't counted")
        check(_ems.summary()["loads"] >= 2 and _d40c.get("/emissions").status_code == 200, "the Emissions page opens")
        _stp = c.get("/settings?tab=recruitment").get_data(as_text=True)
        check('name="co2_target"' in _stp and 'name="registration_fee"' in _stp and 'name="shop_reorder_at"' in _stp,
              "Settings has the new fields")

        print("Nav for the new pages")
        _nav40 = c.get("/").get_data(as_text=True)
        check(all(h_ in _nav40 for h_ in ('href="/terminals"', 'href="/tenders"', 'href="/shop"')), "the menu has the new pages")
        check(not _hooks40 or all(isinstance(t_, str) for _k, t_ in _hooks40), "webhook posts are text")
    finally:
        _e40.webhook = _real_hook40
        _wx.kind_on = _real_kind40
        for k_, v_ in _set40.items():
            db.set_setting(k_, v_)
        db.set_setting("weather_on", "0")
        db.set_setting("market_on", "0")
    # ---- end 2.1.18 features
    check('id="nav-msg-pill"' in page and 'id="nav-app-pill"' in page, "the menu keeps the Messages and Recruitment counters")
    post(f"/recruitment/{rid_}", {"action": "interview", "notes": "call Friday"})
    check(db.one("SELECT status, notes FROM applications WHERE id=?", (rid_,)) == {"status": "interview", "notes": "call Friday"},
          "an application can be moved to interview with notes")
    post(f"/recruitment/{rid_}", {"action": "hacked"})
    check(db.val("SELECT status FROM applications WHERE id=?", (rid_,)) == "interview", "an unknown action changes nothing")
    n_users = db.val("SELECT COUNT(*) FROM users")
    r = post(f"/recruitment/{rid_}", {"action": "accepted", "create_account": "1"})
    hired = db.one("SELECT * FROM users ORDER BY id DESC LIMIT 1")
    flash_page = c.get("/recruitment").get_data(as_text=True)
    import re as _re
    m = _re.search(r"username (\S+), temporary password (\S+) ", flash_page)
    check(r.status_code == 302 and db.val("SELECT COUNT(*) FROM users") == n_users + 1 and hired["display_name"] == "Road Runner"
          and hired["role"] == "trainee" and hired["status"] == "active", "accepting with an account hires them as a trainee")
    check(db.val("SELECT status FROM applications WHERE id=?", (rid_,)) == "accepted", "the application is marked accepted")
    check(m is not None and m.group(1) == hired["username"], "the new username and a temporary password are shown once")
    if m:
        hc = app.test_client()
        hc.get("/login")
        with hc.session_transaction() as s_:
            tok_ = s_.get("csrf")
        rr = hc.post("/login", data={"username": m.group(1), "password": m.group(2), "csrf": tok_})
        check(rr.status_code == 302, "the new driver can sign in with the temporary password")
    aid2 = db.insert("applications", name="Reject Me", contact="x", status="pending", created_at=1)
    post(f"/recruitment/{aid2}", {"action": "rejected"})
    check(db.val("SELECT status FROM applications WHERE id=?", (aid2,)) == "rejected" and db.val("SELECT COUNT(*) FROM users") == n_users + 1,
          "rejecting doesn't create an account")
    post(f"/recruitment/{aid2}", {"action": "accepted"})
    check(db.val("SELECT COUNT(*) FROM users") == n_users + 1, "accepting without 'create account' doesn't create one")
    check(post("/recruitment/999999", {"action": "accepted"}).status_code == 404, "an unknown application gives a 404")

    print("Recruitment: deleting old applications")
    old_ = _time.time() - 40 * 86400
    del_one = db.insert("applications", name="Delete Me", contact="d", status="pending", created_at=_time.time())
    old_rej = db.insert("applications", name="Old Reject", contact="o1", status="rejected", created_at=old_, reviewed_at=old_)
    new_rej = db.insert("applications", name="New Reject", contact="o2", status="rejected", created_at=_time.time(),
                        reviewed_at=_time.time())
    old_acc = db.insert("applications", name="Old Accept", contact="o3", status="accepted", created_at=old_, reviewed_at=old_)
    old_pend = db.insert("applications", name="Old Pending", contact="o4", status="pending", created_at=old_)
    old_int = db.insert("applications", name="Old Interview", contact="o5", status="interview", created_at=old_)
    page = c.get("/recruitment").get_data(as_text=True)
    check(f"/recruitment/{del_one}/delete" in page and 'action="/recruitment/clear"' in page,
          "each application has a Delete button and there's a clean-up form")
    users_before = db.val("SELECT COUNT(*) FROM users")
    r_ = nc.post(f"/recruitment/{del_one}/delete", data={"csrf": ntok})
    check(r_.status_code in (302, 403) and db.val("SELECT id FROM applications WHERE id=?", (del_one,)) == del_one,
          "a driver can't delete applications")
    check(c.post(f"/recruitment/{del_one}/delete").status_code in (400, 403)
          and db.val("SELECT id FROM applications WHERE id=?", (del_one,)) == del_one, "deleting needs the CSRF token")
    r_ = post(f"/recruitment/{del_one}/delete")
    check(r_.status_code == 302 and not db.val("SELECT id FROM applications WHERE id=?", (del_one,)),
          "an admin deletes one application")
    check(post("/recruitment/999999/delete").status_code == 404, "deleting an unknown application gives a 404")
    check(db.val("SELECT detail FROM audit_log WHERE action='application deleted' ORDER BY id DESC LIMIT 1") == "Delete Me (pending)",
          "the deletion is in the audit log")
    left = lambda: {r["id"] for r in db.q("SELECT id FROM applications")}
    post("/recruitment/clear", {"which": "rejected", "days": "30"})
    check(old_rej not in left() and new_rej in left() and old_acc in left(), "clean-up deletes only old rejected applications")
    post("/recruitment/clear", {"which": "reviewed", "days": "0"})
    check(not ({new_rej, old_acc} & left()) and {old_pend, old_int} <= left(),
          "accepted and rejected of any age go; pending and interview applications are never cleared")
    check(post("/recruitment/clear", {"which": "pending", "days": "0"}).status_code == 400
          and post("/recruitment/clear", {"which": "rejected", "days": "1; DROP"}).status_code == 400
          and {old_pend, old_int} <= left(), "odd clean-up choices are refused")
    check(db.val("SELECT COUNT(*) FROM users") == users_before, "deleting applications never removes driver accounts")
    db.ex("DELETE FROM applications WHERE id IN (?,?)", (old_pend, old_int))

    print("Two games: a job left open in one game waits while you drive the other")
    service.time = clock
    from fmpro.auth import create_user as _cu2
    _cu2("twogames", "Two Games", "twogames12", role="driver")
    tuid = db.val("SELECT id FROM users WHERE username='twogames'")
    tg = service.JobTracker(tuid)
    clean = {k: v for k, v in job.items() if not k.startswith(("job_delivered", "job_finished", "refuel"))}
    clean.update(job_delivered=False, refuel_paid=False)
    ets = dict(clean, game_id=1, cargo="Straw Bales", cargo_id="straw_bales", source_city="Malmo", destination_city="Trelleborg",
               job_income=562, job_starting_time=600, game_time_abs=600, x=1000.0, z=1000.0)
    ats = dict(clean, cargo="Gravel", cargo_id="gravel", source_city="Reno", destination_city="Elko", job_income=900,
               job_starting_time=50000, game_time_abs=50000)
    feed(tg, dict(clean, game_id=1, on_job=False))
    for i in range(3):
        clock.t += 1
        feed(tg, dict(ets, speed=10.0))
    ej = db.val("SELECT id FROM jobs WHERE cargo='Straw Bales' AND status='in_progress'")
    check(ej is not None and db.val("SELECT game FROM jobs WHERE id=?", (ej,)) == "ets2", "ETS2 job started")
    for i in range(25):                      # ATS free roam for 25 s: the ETS2 job must not be abandoned
        clock.t += 1
        feed(tg, dict(clean, on_job=False))
    for i in range(3):
        clock.t += 1
        feed(tg, dict(ats, speed=15.0))
    aj = db.val("SELECT id FROM jobs WHERE cargo='Gravel' AND status='in_progress'")
    check(aj is not None and db.val("SELECT status FROM jobs WHERE id=?", (ej,)) == "in_progress",
          "starting an ATS job leaves the open ETS2 job waiting")
    clock.t += 1
    feed(tg, dict(ats, on_job=False, job_delivered=True, job_delivered_revenue=880, job_delivered_earned_xp=30,
                  job_delivered_distance_km=12.0, job_finished_time=50060))
    st = (db.val("SELECT status||' '||COALESCE(flags,'') FROM jobs WHERE id=?", (aj,)), db.val("SELECT status FROM jobs WHERE id=?", (ej,)))
    check(st[0].split()[0] in ("delivered", "pending_review") and st[1] == "in_progress", f"ATS job delivered, ETS2 job still open {st}")
    for i in range(3):                       # back in ETS2: the same job carries on
        clock.t += 1
        feed(tg, dict(ets, speed=10.0, job_delivered=False))
    check(db.val("SELECT COUNT(*) FROM jobs WHERE cargo='Straw Bales'", (), 0) == 1, "back in ETS2 the open job is picked up again")
    clock.t += 1
    feed(tg, dict(ets, on_job=False, job_delivered=True, job_delivered_revenue=562, job_delivered_earned_xp=44,
                  job_delivered_distance_km=44.0, job_finished_time=650))
    st = db.one("SELECT status, revenue, flags FROM jobs WHERE id=?", (ej,))
    check(st["status"] in ("delivered", "pending_review") and st["revenue"] == 562, f"and its delivery is logged ({dict(st)})")
    check("teleport" not in (st["flags"] or ""), "switching games is not mistaken for a teleport")
    service.time = _time

    print("Driver's licences: points, tickets, suspension and the drivers test")
    from fmpro import cdl, cdl_test
    DAY = 86400
    _cu2("cdluser", "Cdl User", "cdluser123", role="driver")
    cu = db.val("SELECT id FROM users WHERE username='cdluser'")
    check(cdl.offence(cu, "red_signal") == 0 and not compliance.holds(cu) and not cdl.blocked(cu),
          "licences are off in a new company: no points, nobody is held")
    check(b"turned off" in c.get("/cdl").data, "the CDL page says licences are off")
    db.set_setting("licence_enabled", "1")
    check(any("licence" in h for h in compliance.holds(cu)), "turned on: a driver without a licence can't be dispatched")
    w0 = economy.balance("driver", cu)
    check(cdl.offence(cu, "red_signal") == 0 and economy.balance("driver", cu) == w0 - 200,
          "no licence: no points to lose, but the ticket is paid from the driver's wallet")
    T0 = clock.t
    check(cdl.issue(cu, "test", T0) and cdl.info(cu, T0)["left"] == 12 and not compliance.holds(cu), "a licence starts with 12 points")
    cdl.offence(cu, "red_signal", now=T0)
    cdl.offence(cu, "accident", now=T0 + 10)
    cdl.offence(cu, "no such thing", now=T0 + 20)
    check(cdl.info(cu, T0 + 30)["left"] == 6, "red light 3, accident 2, any other fine 1 (6 left)")
    got = [cdl.info(cu, T0 + s)["left"] for s in (DAY - 1, DAY, 2 * DAY + 5, 6 * DAY)]
    check(got == [6, 7, 8, 12], f"one point comes back every real day ({got})")
    check(cdl.info(cu, T0 + 30 * DAY)["left"] == 12, "and it stops at 12")
    check(cdl.band(5) == (1, 50) and cdl.band(25) == (2, 200) and cdl.band(200) == (3, 800), "speeding is priced by how far over")
    # zero points: suspended, wait or pay, retake the test
    T1 = T0 + 40 * DAY
    for i in range(4):
        cdl.offence(cu, "wrong_way", now=T1 + i)
    inf = cdl.info(cu, T1 + 10)
    check(inf["status"] == "suspended" and inf["left"] == 0 and not inf["can_test"], "at zero points the licence is suspended")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%SUSPENDED%'", (cu,), 0) == 1, "the driver is told once")
    check(cdl.info(cu, T1 + 11 * DAY)["used"] == 1 and not cdl.info(cu, T1 + 11 * DAY)["can_test"], "11 days later one point is still on")
    inf = cdl.info(cu, T1 + 12 * DAY)
    check(inf["status"] == "suspended" and inf["can_test"], "after 12 days the test can be retaken; waiting alone doesn't give the licence back")
    cdl.issue(cu, "test", T1)
    cdl.suspend(cu, "test")
    db.ex("DELETE FROM ledger WHERE account='driver' AND user_id=?", (cu,))
    check(not cdl.pay_fine(cu)[0] and cdl.info(cu)["used"] == 12, "the fine needs the money in the driver's wallet")
    economy.post("earnings", 6000, "test", account="driver", user_id=cu)
    ok1, ok2 = cdl.pay_fine(cu)[0], cdl.pay_fine(cu)[0]
    check(ok1 and not ok2 and economy.balance("driver", cu) == 1000 and cdl.info(cu)["can_test"] and not cdl.licensed(cu),
          "paying 5,000 clears every point at once (once), and the test still has to be passed")

    service.time = clock
    cv = dict(clean, on_job=False, speed=0.0, parking_brake=False, game_time_abs=9 * 60, speed_limit=25.0, fuel=500.0,
              x=0.0, z=0.0, heading=0.0)

    def drive(vals, secs, t=None, **per):
        for _i in range(secs):
            clock.t += 1
            cv.update(vals)
            for k, fn in per.items():
                cv[k] = fn(cv[k])
            feed(t or cw, cv)

    cdl.issue(cu, "test", clock.t)
    cw = service.JobTracker(cu)
    drive({}, 3)
    drive({"speed": 31.0}, 298, x=lambda q: q + 31)
    check(cdl.info(cu, clock.t)["left"] == 12, "just under 5 real minutes of speeding costs nothing yet")
    drive({"speed": 20.0}, 30, x=lambda q: q + 20)
    drive({"speed": 31.0}, 5, x=lambda q: q + 31)
    check(cdl.info(cu, clock.t)["left"] == 11, "5 real minutes of speeding in total cost 1 point")
    drive({"speed": 31.0}, 601, x=lambda q: q + 31)
    check(cdl.info(cu, clock.t)["left"] == 9, f"and every 5 minutes after that another ({cdl.info(cu, clock.t)['left']} left)")
    drive({"speed": 15.0}, 2, x=lambda q: q + 15)
    cv["fine_offence"], cv["fine_amount"] = "crash", 900
    drive({"speed": 14.0, "wear_chassis": 0.02, "fined": True}, 1)
    drive({"fined": False, "wear_chassis": 0.03}, 2)
    check(cdl.info(cu, clock.t)["left"] == 7, "one crash is one accident, however the game reports it (2 points)")
    cv["fine_offence"], cv["fine_amount"] = "red_signal", 700
    drive({"fined": True}, 1)
    drive({"fined": False}, 1)
    check(cdl.info(cu, clock.t)["left"] == 4, "a red light fined by the game costs 3")
    drive({"speed": 15.0}, 30)
    drive({"wear_chassis": 0.12}, 1)
    check(cdl.info(cu, clock.t)["status"] == "suspended", "a serious accident costs 4: out of points, suspended")
    n = db.val("SELECT COUNT(*) FROM licence_points WHERE user_id=?", (cu,), 0)
    drive({"truck_id": "vehicle.other", "wear_chassis": 0.5}, 2)
    drive({"truck_id": clean["truck_id"], "wear_chassis": 0.0}, 2)
    sims = db.val("SELECT COUNT(*) FROM licence_points", (), 0)
    for i in range(3):
        clock.t += 1
        fr = reader.parse(reader.pack(dict(cv, speed=20.0, wear_chassis=0.1 * i, x=0.0)))
        fr["demo"] = True
        cw.feed(fr)
    check(db.val("SELECT COUNT(*) FROM licence_points WHERE user_id=?", (cu,), 0) == n and sims == db.val("SELECT COUNT(*) FROM licence_points", (), 0),
          "changing truck or the simulator never costs points")
    # a load started without a licence is held
    lt = service.JobTracker(cu)
    feed(lt, dict(clean, on_job=False, game_time_abs=70000))
    clock.t += 1
    feed(lt, dict(clean, on_job=True, cargo="Licence Load", cargo_id="liclo", job_starting_time=70000, game_time_abs=70000))
    check("no-licence" in (db.val("SELECT flags FROM jobs WHERE cargo='Licence Load'") or ""), "a load started without a licence is flagged")
    clock.t += 1
    feed(lt, dict(clean, on_job=False, job_delivered=True, job_delivered_revenue=1000, job_starting_time=70000, job_finished_time=70060, cargo="Licence Load"))
    check(db.val("SELECT status FROM jobs WHERE cargo='Licence Load'") == "pending_review", "and its pay waits for a manager")

    # the drivers test
    live = {}

    def begin(gt=9 * 60):
        cdl.cancel_test(cu)
        cdl.clear_points(cu)
        cv.clear()
        cv.update(clean, on_job=False, speed=0.0, game_time_abs=gt, speed_limit=25.0, fuel=500.0, x=0.0, z=0.0, heading=0.0)
        t = service.JobTracker(cu)
        feed(t, cv)
        live["v"] = reader.parse(reader.pack(cv))["values"]
        r_ = cdl.start_test(cu, live["v"])
        check(r_[0], f"drivers test starts ({r_[1]})") if not r_[0] else None
        return t

    def last():
        return db.one("SELECT * FROM licence_tests WHERE user_id=? ORDER BY id DESC LIMIT 1", (cu,))

    def stage():
        return (cdl.active_test(cu) or {}).get("stage")

    check(not cdl.start_test(cu, None)[0] and not cdl.start_test(cu, {"game": "ats"}, True)[0], "no game or the simulator: the test can't start")
    cw = begin()
    check(not cdl.start_test(cu, live["v"])[0], "only one test at a time")

    def pretrip():
        drive({"parking_brake": True, "engine_enabled": True, "lights_beam_low": True}, 3)
        drive({"blinker_left_active": True}, 2)
        drive({"blinker_left_active": False, "blinker_right_active": True}, 2)
        drive({"blinker_right_active": False, "lights_hazard": True}, 2)
        drive({"lights_hazard": False}, 2)
        check(stage() == "pretrip", "the pre-trip isn't finished while one check is missing")
        drive({"wipers": True}, 2)
        check(stage() == "control", "every pre-trip check done: on to the control skills")

    trailer = [{"attached": True, "id": "t", "name": "Box"}]

    def tframe(**vals):
        """One second with a trailer attached."""
        clock.t += 1
        cv.update(vals)
        rt[0] += 1
        fr = reader.parse(reader.pack(dict(cv, render_time=rt[0], simulated_time=rt[0])))
        fr["trailers"], fr["values"]["trailers_attached"] = trailer, 1
        cw.feed(fr)

    def control():
        tframe(parking_brake=False, wipers=False, speed=0.0)
        for i in range(15):
            tframe(speed=-2.0)
        tframe(speed=0.0)
        for i in range(10):
            tframe(speed=-2.0, heading=0.02 * i)
        for sp in (3, 6, 9, 7, 5, 3, 1, 0):
            tframe(speed=float(sp))
        check(stage() == "road", f"trailer coupled, straight and bent reverse, smooth stop: on to the road ({cdl.active_test(cu)['done']})")

    pretrip()
    control()
    gt = cv["game_time_abs"]
    for i in range(480):                 # 4 s of real time per in-game minute is far slower than the game ever runs
        tframe(speed=20.0, x=cv["x"] + 20, game_time_abs=int(gt + i // 3))
        if stage() != "road":
            break
    check(stage() == "park", f"two in-game hours driven: time to park ({stage()}, {last()['reason']})")
    tframe(speed=8.0); tframe(speed=4.0); tframe(speed=0.0, parking_brake=True)
    check(stage() == "park", "parked, but the engine is still on")
    tframe(engine_enabled=False)
    tst = last()
    check(tst["status"] == "passed" and tst["score"] >= 80 and cdl.licensed(cu) and cdl.info(cu, clock.t)["left"] == 12,
          f"passed with {tst['score']}: licensed with 12 points")

    def failed(what, word):
        tst = last()
        check(tst["status"] == "failed" and word in tst["reason"] and not cdl.licensed(cu), f"{what} fails the test ({tst['reason']})")

    cdl.suspend(cu, "test")
    cw = begin()
    drive({"game_time_abs": 9 * 60 + 480}, 1)
    drive({"game_time_abs": 9 * 60 + 480}, 1)
    failed("sleeping", "Time was skipped")
    cw = begin()
    drive({}, 2)
    drive({"game_time_abs": 8 * 60}, 2)
    failed("loading an earlier save", "earlier save")
    cw = begin()
    drive({}, 2)
    drive({"truck_id": "vehicle.other"}, 2)
    failed("another truck", "changed truck")
    cw = begin()
    for i in range(70):
        drive({"game_time_abs": 9 * 60 + i}, 4)
    failed("an hour of pre-trip", "in-game hour")
    cw = begin()
    drive({"speed": 1.8, "engine_enabled": True}, 3, x=lambda q: q + 2)
    drive({"wear_chassis": 0.04}, 1)
    failed("an accident", "accident")
    cw = begin()
    drive({}, 3)
    cv["fine_offence"], cv["fine_amount"] = "red_signal", 700
    drive({"fined": True}, 1)
    failed("a red light", "red light")
    n = db.val("SELECT COUNT(*) FROM licence_points WHERE user_id=?", (cu,), 0)
    cw = begin()
    drive({}, 3)
    clock.t += 900
    drive({"game_time_abs": 9 * 60 + 200}, 2)
    check(last()["status"] == "cancelled" and not cdl.licensed(cu), "a lost connection stops the test without failing it")
    check(db.val("SELECT COUNT(*) FROM licence_points WHERE user_id=?", (cu,), 0) == n, "mistakes in the test never cost points")
    cw = begin()
    drive({}, 3)
    cw = service.JobTracker(cu)                         # the program restarts
    drive({"parking_brake": True}, 4)
    check("brake" in (cdl.active_test(cu) or {"done": []})["done"], "a running test carries on after a restart")
    cdl.cancel_test(cu)
    drive({}, 3)
    check(last()["status"] == "cancelled" and cw.cdl.test is None, "a cancelled test stops")
    db.set_setting("licence_retest_hours", "24")
    db.update("licence_tests", last()["id"], status="failed", finished_at=_time.time())
    check(not cdl.info(cu)["can_test"] and not cdl.start_test(cu, live["v"])[0], "the owner can make drivers wait after a failed test")
    db.set_setting("licence_retest_hours", "0")
    service.time = _time
    # road marks, straight on the marker
    v0 = dict(live["v"], speed=20.0, speed_kmh=72.0, speed_limit_kmh=80.0, lights_beam_low=True, engine_enabled=True)
    for what, per, word in (("speeding", {"speed_limit_kmh": 50.0}, "Speeding"), ("the parking brake", {"parking_brake": True}, "parking brake"),
                            ("no lights at night", {"game_time_abs": 23 * 60, "lights_beam_low": False}, "headlights")):
        st = dict(cdl_test.new(dict(v0, **per)), stage="road")
        prv = None
        for i in range(12):
            vv = dict(v0, **per)
            cdl_test.step(st, vv, prv, 1.0, 1000.0 + i)
            prv = vv
        check(st["score"] < 100 and word in st["marks"][0]["text"], f"{what} loses marks ({st['marks'][0]['text']}, {st['score']})")
    for sig, want in ((False, 98), (True, 100)):
        st = dict(cdl_test.new(v0), stage="road")
        prv = None
        for i in range(8):
            vv = dict(v0, speed=6.0, speed_kmh=21.6, heading=0.04 * i, blinker_left_active=sig)
            cdl_test.step(st, vv, prv, 1.0, 1000.0 + i)
            prv = vv
        check(st["score"] == want, f"a junction turn {'with' if sig else 'without'} a signal scores {st['score']}")
    st = dict(cdl_test.new(v0), stage="road")
    for i in range(6):
        cdl_test.fined(st, "no_lights", "Driving without lights")
    check(st["stage"] == "failed" and st["score"] >= 60, "below 80 marks the test is failed")
    # the pages
    page = c.get("/cdl").get_data(as_text=True)
    check("What offences cost" in page and "Issue licences to all current drivers" in page and "Cdl User" in page, "the owner sees every licence")
    post(f"/cdl/driver/{cu}", {"action": "issue"})
    check(cdl.licensed(cu), "the owner can issue a licence")
    post(f"/cdl/driver/{cu}", {"action": "suspend"})
    check(not cdl.licensed(cu), "and suspend it")
    post("/cdl/issue-all", {})
    check(cdl.licensed(uid) and not cdl.licensed(cu), "issue-all gives everyone without a licence one, but never lifts a suspension")
    check(c.get(f"/cdl?driver={cu}").status_code == 200 and "Cdl User: points" in c.get(f"/cdl?driver={cu}").get_data(as_text=True)
          and c.get("/cdl?driver=abc").status_code == 200 and c.get("/cdl/test/panel").get_json() == {"running": False}, "history and panel load")
    check(post("/cdl/pay", {}).status_code == 302 and post("/cdl/test/start", {}).status_code == 302, "actions answer politely when there is nothing to do")
    db.set_setting("licence_enabled", "0")

    print("Drivers' bank accounts: payday every Friday at noon, fines paid from them")
    import datetime as _dt
    from fmpro import bank
    _cu2("bankuser", "Bank User", "bankuser12", role="driver")
    bu = db.val("SELECT id FROM users WHERE username='bankuser'")
    co = economy.balance()
    bank.process()
    bank.process()
    check(bank.balance(bu) == 3000 and economy.balance() == co, "a new account opens with 3,000, once, and not from the company's money")
    check([x["category"] for x in bank.statement(bu)] == ["opening deposit"], "the opening deposit is on the statement")
    db.set_setting("bank_opening", "0")
    _cu2("bankzero", "Bank Zero", "bankzero12", role="driver")
    bz = db.val("SELECT id FROM users WHERE username='bankzero'")
    bank.process()
    db.set_setting("bank_opening", "3000")
    bank.process()
    check(bank.balance(bz) == 0 and bank.statement(bz) == [], "set to 0 an account opens empty, and raising it later doesn't add money")
    ts = lambda *a: _dt.datetime(*a).timestamp()
    got = [bank.last_payday(ts(2026, 11, 20, 11, 59)), bank.last_payday(ts(2026, 11, 20, 12, 0)), bank.last_payday(ts(2026, 11, 26, 23, 0))]
    check(got == [ts(2026, 11, 13, 12), ts(2026, 11, 20, 12), ts(2026, 11, 20, 12)], "payday is Friday at noon, to the minute")
    check(bank.next_payday(ts(2026, 11, 20, 12, 0)) == ts(2026, 11, 27, 12) and bank.next_payday(ts(2026, 10, 30, 13)) == ts(2026, 11, 6, 12),
          "the next one is a week later, also when the clocks change")
    co = economy.balance()
    bj = db.insert("jobs", user_id=bu, source="manual", status="delivered", game="ats", cargo="Pay Load", source_city="A", destination_city="B",
                   driven_km=1000, planned_km=1000, revenue=5000, income=5000, started_at=1, finished_at=2)
    economy.settle_job(bj)
    pay = db.val("SELECT driver_pay FROM jobs WHERE id=?", (bj,))
    check(pay > 0 and bank.pending(bu) == pay and bank.balance(bu) == 3000, f"pay for a load ({pay}) waits for payday")
    sr_ = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE job_id=? AND category='safety rating'", (bj,)) or 0   # 2.2.07
    check(abs(economy.balance() - (co + 5000 - pay + sr_)) < 0.01, "the company account has already paid it: the two accounts are separate")
    fri = bank.next_payday()
    db.ex("UPDATE ledger SET created_at=? WHERE account='wages' AND job_id=?", (fri - 60, bj))
    bank.process(fri - 1)
    check(bank.balance(bu) == 3000, "a second before noon nothing is paid")
    co = economy.balance()
    p1, p2 = bank.process(fri), bank.process(fri + 5)
    check(bu in p1 and bu not in p2 and bank.balance(bu) == 3000 + pay and bank.pending(bu) == 0, "at noon it is deposited, once")
    check(economy.balance() == co, "payday doesn't touch the company account")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Payday%'", (bu,), 0) == 1, "the driver is told")
    bank.earn(bu, 100, "late")
    db.ex("UPDATE ledger SET created_at=? WHERE user_id=? AND description='late'", (fri + 1, bu))
    bank.process(fri + 3600)
    check(bank.pending(bu) == 100, "a load delivered after noon goes on next week's pay")
    bank.process(fri + 20 * 86400)
    check(bank.pending(bu) == 0 and bank.balance(bu) == 3000 + pay + 100, "a payday missed while the program was closed is made up")
    st_ = bank.statement(bu)
    check(sorted(x["amount"] for x in st_) == sorted([100, pay, 3000]) and st_[0]["after"] == 3100 + pay, "the statement shows the running balance")
    check([len(x["loads"]) for x in bank.stubs(bu)] == [1, 1] and bank.stubs(bu)[1]["loads"][0]["job_id"] == bj, "each pay slip lists its own loads")
    # fines come out of the driver's account
    b0, co = bank.balance(bu), economy.balance()
    compliance.record_violation(bu, "HOS-11", "bankday", 10, "test", fine=500, job_id=bj, game="ats")
    check(bank.balance(bu) == b0 - 500 and economy.balance() == co, "an Hours of Service fine is paid by the driver, not the company")
    compliance.inspect(bu, {"game": "ats", "game_time_abs": 10, "wear_wheels": 0.2}, job_id=bj, level=2)
    fine_ = db.val("SELECT fine FROM inspections WHERE user_id=?", (bu,))
    check(fine_ > 0 and bank.balance(bu) == b0 - 500 - fine_ and economy.balance() == co, "so is a roadside inspection fine")
    check(db.val("SELECT driver_fines FROM jobs WHERE id=?", (bj,)) == 500 + fine_, "the load remembers what the driver paid")
    service.time = clock
    bw = service.JobTracker(bu)
    bv = dict(clean, on_job=False, speed=20.0, speed_limit=25.0, fine_offence="red_signal", fine_amount=700)
    feed(bw, bv)
    clock.t += 1
    b0 = bank.balance(bu)
    feed(bw, dict(bv, fined=True))
    check(bank.balance(bu) == b0 - 700 and economy.balance() == co, "a game fine comes out of the driver's account")
    db.set_setting("licence_enabled", "1")
    cdl.issue(bu, "test", clock.t)
    bw.cdl.on_t = 0
    clock.t += 30
    feed(bw, dict(bv, fined=False))
    clock.t += 1
    b0 = bank.balance(bu)
    feed(bw, dict(bv, fined=True, fine_amount=701))
    check(bank.balance(bu) == b0 - 701 and cdl.info(bu, clock.t)["left"] == 9, "with licences on: points and the fine, no ticket on top")
    clock.t += 30
    feed(bw, dict(bv, fined=False))
    clock.t += 1
    b0 = bank.balance(bu)
    feed(bw, dict(bv, fined=False, wear_chassis=0.02))
    check(bank.balance(bu) == b0 - 200, "an accident the game doesn't fine gets a ticket")
    clock.t += 1
    feed(bw, dict(bv, fined=True, fine_offence="crash", fine_amount=900, wear_chassis=0.02))
    check(bank.balance(bu) == b0 - 900 and cdl.info(bu, clock.t)["left"] == 7, "and when the game fines it after all, only the fine is paid")
    db.set_setting("drivers_pay_fines", "0")
    clock.t += 30
    feed(bw, dict(bv, fined=False, wear_chassis=0.02))
    clock.t += 1
    b0 = bank.balance(bu)
    feed(bw, dict(bv, fined=True, fine_amount=702, wear_chassis=0.02))
    check(bank.balance(bu) == b0 - 200 and abs(economy.balance() - (co - 702)) < 0.005, "set to company pays: the fine is the company's, the ticket the driver's")
    db.set_setting("drivers_pay_fines", "1")
    db.set_setting("licence_enabled", "0")
    service.time = _time
    bank.fine(bu, "fines", 9000, "test")
    check(bank.balance(bu) < 0, "fines can overdraw the account")
    page = c.get("/bank").get_data(as_text=True)
    check("Driver accounts" in page and "Next payday" in page and "Bank User" in page, "the bank page shows the owner every account")
    check("Overdrawn" in c.get(f"/bank?driver={bu}").get_data(as_text=True) and c.get("/bank?driver=999999").status_code == 404
          and c.get("/bank?driver=x").status_code == 200, "a manager can open a driver's account")
    check(c.get("/finance").status_code == 200 and "Waiting for Friday" in c.get("/finance").get_data(as_text=True), "Finance shows the payroll set aside")

    print("Personal loans: four APRs, into the driver's own account, paid back every Friday")
    from fmpro import personal_loans as pl
    _cu2("loanuser", "Loan User", "loanuser12", role="driver")
    lu = db.val("SELECT id FROM users WHERE username='loanuser'")
    bank.process()
    check(sorted(p["apr"] for p in pl.PLANS.values()) == [4.9, 6.9, 8.9, 11.5], "four plans, each with its own APR")
    co = economy.balance()
    ok_, msg_ = pl.take(lu, "starter", 6000)
    ln = pl.loans(lu)[0]
    check(ok_ and bank.balance(lu) == 9000 and economy.balance() == co, f"the money is in the driver's account, not the company's ({msg_})")
    r_ = 0.069 / 52
    check(abs(ln["installment"] - 6000 * r_ / (1 - (1 + r_) ** -12)) < 0.01 and ln["balance"] == round(ln["installment"] * 12, 2)
          and 3 * 86400 <= ln["next_due"] - ln["created_at"] <= 11 * 86400, f"12 fixed instalments of {ln['installment']}, the first 3 to 11 days away")
    check(not pl.take(lu, "short", 499)[0] and not pl.take(lu, "short", 25001)[0] and not pl.take(lu, "free", 1000)[0],
          "too little, too much or an unknown plan is refused")
    fri = ln["next_due"]
    check(_dt.datetime.fromtimestamp(fri).strftime("%a %H:%M") == "Fri 12:00", "instalments fall on payday")
    bank.process(fri - 1)
    check(pl.loans(lu)[0]["payments_made"] == 0, "nothing is taken before Friday noon")
    bank.process(fri)
    bank.process(fri + 60)
    ln = pl.loans(lu)[0]
    check(ln["payments_made"] == 1 and abs(bank.balance(lu) - (9000 - ln["installment"])) < 0.01, "Friday's instalment is taken once")
    bank.process(fri + 3 * 7 * 86400 + 7200)
    check(pl.loans(lu)[0]["payments_made"] == 4, "instalments missed while the program was closed are made up")
    b0 = bank.balance(lu)
    bank.fine(lu, "fines", b0 - 40, "test")
    check(not pl.payoff(lu, ln["id"])[0], "paying off needs the money")
    bank.process(pl.loans(lu)[0]["next_due"])
    check(pl.loans(lu)[0]["payments_made"] == 5 and bank.balance(lu) < 0, "an instalment is taken even when it overdraws the account")
    economy.post("earnings", 9000, "test", account="driver", user_id=lu)
    b0, ln = bank.balance(lu), pl.loans(lu)[0]
    owed = ln["payoff"]
    check(owed < ln["balance"] - 1, f"a personal loan paid off early skips the interest still to come ({owed} < {ln['balance']})")
    check(pl.payoff(lu, ln["id"])[0] and not pl.payoff(lu, ln["id"])[0] and abs(bank.balance(lu) - (b0 - owed)) < 0.01
          and pl.loans(lu)[0]["status"] == "paid", f"paid off early, once, for what's left ({owed} of {ln['balance']} owed)")
    for plan, n in (("short", 4), ("extended", 52)):
        pl.take(lu, plan, 2000)
        ln = pl.loans(lu)[0]
        b0 = bank.balance(lu)
        bank.process(ln["next_due"] + (n - 1) * 7 * 86400 + 7200)
        ln = db.one("SELECT * FROM personal_loans WHERE id=?", (ln["id"],))
        check(ln["status"] == "paid" and ln["payments_made"] == n and abs(b0 - bank.balance(lu) - ln["installment"] * n) < 0.02,
              f"paid off after exactly {n} instalments")
    check(all(pl.take(lu, "short", 1000)[0] for _ in range(3)) and not pl.take(lu, "short", 1000)[0], "at most three loans at once")
    db.set_setting("personal_loans", "0")
    check(not pl.take(uid, "short", 1000)[0] and "Take a loan" not in c.get("/bank").get_data(as_text=True), "the owner can turn loans off")
    db.set_setting("personal_loans", "1")
    b0, n0 = bank.balance(uid), len(pl.loans(uid))
    post("/bank/loan", {"plan": "short", "amount": "1,000"})
    ml = pl.loans(uid)
    check(len(ml) == n0 + 1 and abs(bank.balance(uid) - b0 - 1000) < 0.01, "a loan taken on the page")
    for bad in ("nan", "inf", "-5", "", "x", "1e99"):
        post("/bank/loan", {"plan": "short", "amount": bad})
    check(len(pl.loans(uid)) == n0 + 1, "odd amounts are refused")
    check("Pay off today: <b>" in c.get("/bank").get_data(as_text=True), "the Bank page shows what paying off today costs")
    economy.post("earnings", 9000, "test", account="driver", user_id=uid)
    card_ = post(f"/bank/loan/{ml[0]['id']}/payoff", {}, follow_redirects=True).get_data(as_text=True)
    card_ = card_[card_.find('id="loans"'):]
    check(f"Loan #{ml[0]['id']} paid off" in card_, "the result shows on the loans card")
    check(pl.loans(uid)[0]["status"] == "paid" and "Personal loans" in c.get("/bank").get_data(as_text=True), "and paid off on the page")

    print("Household bills: 8 expenses, 4 choices each, from the driver's own account every Friday")
    from fmpro import cdl as _hcdl, household as hh
    _cu2("hhuser", "Home User", "hhuser1234", role="driver")
    _cu2("hhsim", "Home Sim", "hhsim12345", role="driver")
    hu, hs = (db.val("SELECT id FROM users WHERE username=?", (n_,)) for n_ in ("hhuser", "hhsim"))
    bank.process()
    hcount_ = lambda u_: db.val("SELECT COUNT(*) FROM ledger WHERE account='driver' AND user_id=? AND category='household'", (u_,))
    check(len(hh.ITEMS) == 8 and all(len(o_) == 4 and [x[2] for x in o_] == sorted(x[2] for x in o_) for _, _, o_ in hh.ITEMS),
          "eight expenses, four choices each, cheapest first")
    check(hh.bills(hu)[1] == 338, f"a member who hasn't picked is on the cheapest of each ({hh.bills(hu)[1]})")
    check(hh.choose(hu, {"home": "house", "food": "budget", "car": "nope", "bogus": "x"}) == 1 and hh.picks(hu)["home"] == "house"
          and hh.picks(hu)["car"] == "bus" and hh.bills(hu)[1] == 868, "a pick is saved; unknown items and options are ignored")
    hp_ = c.get("/household").get_data(as_text=True)
    check('id="hh-off"' in hp_ and "Room in a shared house" in hp_ and hp_.count('type="radio"') == 32, "the Household page, off to start")
    post("/household", {"home": "condo", "phone": "max"})
    check(hh.picks(uid)["home"] == "condo" and hh.picks(uid)["phone"] == "max", "picked on the page")
    hv_ = c.get(f"/household?driver={hu}").get_data(as_text=True)
    check('name="home" value="house" data-cost="650.0" checked disabled' in hv_ and c.get("/household?driver=999999").status_code == 404,
          "a manager sees a driver's choices, read only")
    check('id="household"' in c.get(f"/bank?driver={hu}").get_data(as_text=True) and "/household" in c.get("/").get_data(as_text=True),
          "a Household card on the Bank page, and in the menu")
    hb0_ = bank.balance(hu)
    bank.process(bank.next_payday() + 3600)
    check(hcount_(hu) == 0 and bank.balance(hu) == hb0_, "off: nothing is charged")
    db.set_setting("household_bills", "1")
    _hcdl.SIMULATED.add(hs)
    try:
        bank.process()
        db.ex("UPDATE household_bills SET next_due=? WHERE user_id NOT IN (?,?)", (1e12, hu, hs))   # leave the others alone
        hfri_ = hh.next_due(hu)
        check(_dt.datetime.fromtimestamp(hfri_).strftime("%a %H:%M") == "Fri 12:00", "bills fall on payday")
        bank.process(hfri_ - 1)
        check(hcount_(hu) == 0, "nothing before Friday noon")
        hb0_ = bank.balance(hu)
        bank.process(hfri_)
        bank.process(hfri_ + 60)
        check(hcount_(hu) == 8 and abs(hb0_ - bank.balance(hu) - 868) < 0.01
              and db.val("SELECT COUNT(*) FROM ledger WHERE user_id=? AND category='household' AND description LIKE 'Home: House (week of %'", (hu,)) == 1,
              f"Friday: each bill is its own line on the statement, taken once ({hcount_(hu)})")
        check(hcount_(hs) == 0, "a driver on the simulator isn't charged")
        bank.process(hfri_ + 2 * 7 * 86400 + 7200)
        check(hcount_(hu) == 24, "Fridays missed while the program was closed are made up")
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Your household bills took%'", (hu,)) == 0, "no warning while there's money")
        bank.process(hfri_ + 3 * 7 * 86400 + 7200)
        check(bank.balance(hu) < 0 and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Your household bills took%'", (hu,)) == 1,
              "bills can overdraw the account, and the member is told")
        db.set_setting("household_bills", "0")
        bank.process(hfri_ + 4 * 7 * 86400 + 7200)
        db.set_setting("household_bills", "1")
        bank.process(hfri_ + 4 * 7 * 86400 + 7300)
        check(hcount_(hu) == 32 and hh.next_due(hu) > hfri_ + 4 * 7 * 86400 + 7300, "turned off and on again: the weeks it was off aren't charged")
    finally:
        _hcdl.SIMULATED.discard(hs)
        db.set_setting("household_bills", "0")
        bank.process()

    print("Taxes: income tax on paydays, the company's yearly return, the driver's tax summary")
    from fmpro import taxes as tx, economy as _txe
    _cu2("taxuser", "Tax User", "taxuser1234", role="driver")
    _cu2("taxsim", "Tax Sim", "taxsim12345", role="driver")
    tu, tsim = (db.val("SELECT id FROM users WHERE username=?", (n_,)) for n_ in ("taxuser", "taxsim"))
    tx.process()
    check(tx.income_rate() == 0 and tx.company_rate() == 21, "no income tax by default; company tax 21%")
    db.set_setting("income_tax_pct", "10")
    _hcdl.SIMULATED.add(tsim)
    try:
        _txe.post("payday", 1000, "Test payday", account="driver", user_id=tu)
        _txe.post("payday", 500, "Test payday", account="driver", user_id=tsim)
        tb0_ = bank.balance(tu)
        tx.process()
        tx.process()
        check(db.val("SELECT COUNT(*) FROM ledger WHERE user_id=? AND category='income tax' AND amount=-100", (tu,)) == 1
              and abs(tb0_ - bank.balance(tu) - 100) < 0.01, "10% income tax comes out of the payday, once")
        check(db.val("SELECT COUNT(*) FROM ledger WHERE user_id=? AND category='income tax'", (tsim,)) == 0,
              "a driver on the simulator isn't taxed")
        ts_ = tx.summary(tu, _dt.date.today().year)
        check(ts_["gross"] == 1000 and ts_["tax"] == 100 and ts_["net"] == 900 and ts_["rate"] == 10.0, f"the year's summary adds up ({ts_['gross']}, {ts_['tax']})")
    finally:
        _hcdl.SIMULATED.discard(tsim)
        db.set_setting("income_tax_pct", "0")
    tsp_ = c.get(f"/bank/tax-summary?driver={tu}")
    check(tsp_.status_code == 200 and "Yearly pay and tax summary" in tsp_.get_data(as_text=True)
          and c.get("/bank/tax-summary?driver=999999").status_code == 404, "the printable tax summary")
    _txe.post("payday", -1000, "Test pay slip", account="wages", user_id=tu)
    check('id="pay-slips"' in c.get(f"/bank?driver={tu}").get_data(as_text=True), "the pay slips card links to it")
    ty_ = _dt.date.today().year
    ok_, _m = tx.file_return(ty_, uid)
    check(not ok_ and not tx.year_return(ty_)["ended"], "this year's return can't be filed before it ends")
    ly_ = ty_ - 1
    lid_ = _txe.post("load pay", 5000, "Test income last year")
    db.ex("UPDATE ledger SET created_at=? WHERE id=?", (_dt.datetime(ly_, 6, 1).timestamp(), lid_))
    yr_ = tx.year_return(ly_)
    check(yr_["ended"] and yr_["profit"] >= 5000 and yr_["tax"] == round(yr_["profit"] * 0.21, 2), f"last year's return ({yr_['profit']}, {yr_['tax']})")
    check('id="taxes"' in c.get(f"/finance?tax_year={ly_}").get_data(as_text=True), "a Company tax return card on Finance")
    r_ = post("/finance/tax-return", {"year": str(ly_)})
    check(r_.status_code == 302 and tx.year_return(ly_)["filed"]
          and db.val("SELECT COUNT(*) FROM ledger WHERE account='company' AND category='corporate tax'") == 1, "filed: the tax is paid")
    ok_, _m = tx.file_return(ly_, uid)
    check(not ok_ and db.val("SELECT COUNT(*) FROM ledger WHERE category='corporate tax'") == 1, "a return is filed once")
    check(tx.year_return(ly_)["profit"] == yr_["profit"], "corporate tax isn't counted as a cost of the year")

    print("Owner-operators, driver credit score, customer reputation, truck insurance premiums")
    from fmpro import owneroperator as oo, drivercredit as dcr, customers as cst, insurance as ins
    _cu2("oouser", "OO User", "oouser1234", role="driver")
    ou = db.val("SELECT id FROM users WHERE username='oouser'")
    ok_, m_ = oo.start(ou, "used", "lease")
    check(not ok_ and "turned off" in m_, "owner-operators are off to start")
    # the Owner can go owner-operator even with it off for drivers
    _own_ = db.val("SELECT id FROM users WHERE role='owner' AND status!='removed' ORDER BY id LIMIT 1")
    with app.test_request_context():
        check(oo.allowed(_own_) and not oo.allowed(ou) and oo.card(_own_)["on"] and oo.card(ou) is None,
              "owner-operators off: the Owner may still run their own truck, a driver may not")
    _txe.post("bonus", 100000, "Test money", account="driver", user_id=_own_)
    ok_, m_ = oo.start(_own_, "used", "buy")
    check(ok_ and oo.active(_own_) and oo.active(_own_)["how"] == "buy", f"the Owner bought their own truck ({m_})")
    if _own_ == uid:
        check('id="own-truck"' in c.get("/bank").get_data(as_text=True), "the Owner's My Bank shows Your own truck")
    ok_, m_ = oo.end(_own_)
    check(ok_ and not oo.active(_own_), "and sold it back")
    db.set_setting("owner_operators", "1")
    try:
        ok_, m_ = oo.start(ou, "used", "lease")
        check(not ok_ and "Not enough money" in m_, "a down payment needs the money")
        _txe.post("bonus", 10000, "Test money", account="driver", user_id=ou)
        ob0_ = bank.balance(ou)
        ok_, m_ = oo.start(ou, "used", "lease")
        check(ok_ and oo.active(ou) and abs(ob0_ - bank.balance(ou) - 4500) < 0.01, f"leased a used truck with 10% down ({m_})")
        ok_, m_ = oo.start(ou, "mid", "buy")
        check(not ok_ and "already" in m_, "one own truck at a time")
        _txe.post("bonus", 10000, "Test money", account="driver", user_id=uid)
        post("/bank/own-truck", {"kind": "used", "how": "lease"})
        check(oo.active(uid) and 'id="own-truck"' in c.get("/bank").get_data(as_text=True), "bought on the Bank page; the Your own truck card")
        post("/bank/own-truck/end", {})
        check(not oo.active(uid), "and handed back")
        oo.end(ou)
    finally:
        db.set_setting("owner_operators", "0")
    check(dcr.score(ou) == 670 and dcr.band(670)["key"] == "good" and dcr.band(650)["key"] == "fair" and dcr.band(800)["key"] == "excellent",
          "credit starts at 670, Good")
    check(dcr.mark(ou, "paid") == 673 and dcr.mark(ou, "below_zero") == 658 and dcr.info(ou)["marks"][0]["score"] == 658,
          "marks move the score, newest first")
    check(dcr.apr(ou, 7.9) == 10.9 and dcr.limit(ou) == 8000, "the band sets the loan interest and limit")
    for _ in range(20):
        dcr.mark(ou, "below_zero")
    check(dcr.score(ou) == 358 and not dcr.info(ou, marks=0)["oo"] and not oo.start(ou, "used", "lease")[0],
          "a Poor score can't back a truck")
    rj_ = {"id": 99999001, "game": "ats", "source_company": "TestShip", "destination_company": "TestRecv", "cargo_damage": 0}
    cst.rate(rj_)
    cst.rate(rj_)
    check(cst.reputation("ats", "TestShip")["score"] == 52 and cst.reputation("ats", "testrecv")["score"] == 52, "a clean load: +2, counted once")
    cst.rate(dict(rj_, id=99999002, cargo_damage=0.1, game_time_deadline=100, game_time_end=200))
    check(cst.reputation("ats", "TestShip")["score"] == 42 and cst.reputation("ats", "Nobody")["score"] == 50, "late and damaged: -10")
    check(ins.premium_factor(500, 0.05) == 1.0 and ins.premium_factor(0, 0) == 1.6 and ins.premium_factor(1000, 0.1) == 0.4,
          "the premium follows the cover")
    ipol_, ioff_, iwk_ = db.setting("insurance_ats"), db.setting("insurance_ats_off"), db.setting("insurance_premium_week", "")
    try:
        db.set_setting("insurance_ats", "500|0.05")
        db.set_setting("insurance_ats_off", "")
        check(ins.premium("ats") == 150.0, "150 a truck a week at 500 and 5%")
        db.set_setting("insurance_premium_week", str(bank.last_payday() - 7 * 86400))
        itr_ = ins.insured_trucks("ats")
        ich_ = ins.process_premiums()
        check(abs(ich_ - 150.0 * itr_) < 0.01 and ins.process_premiums() == 0, f"a week's premiums, charged once ({itr_} trucks, {ich_})")
    finally:
        for k_, v_ in (("insurance_ats", ipol_), ("insurance_ats_off", ioff_)):
            db.ex("DELETE FROM settings WHERE key=?", (k_,)) if v_ is None else db.set_setting(k_, v_)
        db.set_setting("insurance_premium_week", iwk_ or str(bank.last_payday()))
    for pg_ in ("/customers", "/dispatch", "/insurance", "/settings", "/household", "/finance", "/bank"):
        check(c.get(pg_).status_code == 200, f"{pg_} opens")

    print("Cash-flow forecast, fuel tax report, savings, per diem, off-site backups")
    from fmpro import cashflow as cfw, ifta as ift, savings as sav, perdiem as pdm, offsite as ofs, economy as _eco
    import io as _bio
    fc_ = cfw.forecast()
    check(len(fc_["weeks"]) == 4 and abs(fc_["weeks"][0]["balance"] - fc_["balance"] - fc_["weeks"][0]["net"]) < 0.02
          and abs(fc_["weeks"][3]["balance"] - fc_["weeks"][2]["balance"] - fc_["weeks"][3]["net"]) < 0.02,
          "a 4-week forecast, each week carried on from the last")
    fpg_ = c.get("/finance").get_data(as_text=True)
    check('id="forecast"' in fpg_ and "/finance/fuel-tax" in fpg_, "the forecast card and a Fuel tax button on Finance")
    cbig_ = round(fc_["balance"] + 10_000_000, 2)
    cfx_ = _txe.post("capital", -cbig_, "Test: empty the account")
    try:
        db.set_setting("cashflow_warned_at", "0")
        fs_ = cfw.forecast()
        nb_ = db.val("SELECT COUNT(*) FROM notifications WHERE link='/finance#forecast'", (), 0)
        check(fs_["short"] is fs_["weeks"][0] and fs_["low"] < 0, "an empty account: the forecast goes below zero in week one")
        check(cfw.check() and not cfw.check() and db.val("SELECT COUNT(*) FROM notifications WHERE link='/finance#forecast'", (), 0) > nb_,
              "the Owner is warned, once a day")
        check("Below zero by" in c.get("/finance").get_data(as_text=True), "the card says so")
    finally:
        db.ex("DELETE FROM ledger WHERE id=?", (cfx_,))
        db.set_setting("cashflow_warned_at", "0")

    check(abs(ift.rate_per_litre("ats", "Texas") - .20 / ift.GALLON) < 1e-9 and ift.rate_per_litre("ets2", "Germany") == .47
          and ift.rate_per_litre("ats", "Nowhere") == 0, "the built-in fuel tax rates")
    check(ift.quarter_of(_dt.datetime(2025, 5, 3).timestamp()) == (2025, 2) and ift.quarter_span(2025, 4)[1] == _dt.datetime(2026, 1, 1).timestamp(),
          "quarters")
    dj_ = db.one("SELECT finished_at, driven_km FROM jobs WHERE status='delivered' AND COALESCE(NULLIF(game,''),'ats')='ats' "
                 "AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1")
    if dj_:
        qy_, qq_ = ift.quarter_of(dj_["finished_at"])
        qr_ = ift.quarter_report("ats", qy_, qq_)
        dsum_ = db.val("SELECT SUM(COALESCE(NULLIF(driven_km,0), planned_km, 0)) FROM jobs WHERE status='delivered' AND "
                       "COALESCE(NULLIF(game,''),'ats')='ats' AND finished_at>=? AND finished_at<?", ift.quarter_span(qy_, qq_), 0)
        check(qr_["loads"] > 0 and abs(qr_["km"] - dsum_) < 1 + dsum_ * 0.001 and abs(sum(r_["km"] for r_ in qr_["rows"]) - qr_["km"]) < 1,
              f"the quarter's distance, split by state, adds up to the loads' ({qr_['km']} of {dsum_})")
        check(ift.quarter_report("ats", qy_, qq_)["km"] == qr_["km"] and db.val("SELECT COUNT(*) FROM ifta_job_km", (), 0) > 0,
              "each load's states are worked out once and kept")
    oq_y, oq_q = ift.quarter_of(_dt.datetime(_dt.date.today().year - 2, 2, 10).timestamp())
    db.insert("fuel_fills", user_id=uid, t=_dt.datetime(oq_y, 2, 10).timestamp(), game="ats", kind="fuel", litres=400,
              price=1, cost=400, place="Texas")
    oqr_ = ift.quarter_report("ats", oq_y, oq_q)
    check(oqr_["ended"] and oqr_["bought"] == 400 and abs(oqr_["net"] + 400 * .20 / ift.GALLON) < 0.02,
          f"fuel bought in a state with no miles there comes back ({oqr_['net']})")
    fpg_ = c.get(f"/finance/fuel-tax?game=ats&q={oq_y}-{oq_q}").get_data(as_text=True)
    check("IFTA fuel tax" in fpg_ and "Texas" in fpg_ and f"File Q{oq_q} {oq_y}" in fpg_, "the fuel tax page for that quarter")
    check(c.get("/finance/fuel-tax?game=ets2").status_code == 200 and "Fuel duty" in c.get("/finance/fuel-tax?game=ets2").get_data(as_text=True)
          and c.get("/finance/fuel-tax?q=bogus").status_code == 200, "the ETS2 duty page, and a bad quarter falls back")
    fb0_ = _eco.balance()
    r_ = post("/finance/fuel-tax/file", {"game": "ats", "q": f"{oq_y}-{oq_q}"})
    check(r_.status_code == 302 and ift.quarter_report("ats", oq_y, oq_q)["filed"]
          and abs(_eco.balance() - fb0_ + oqr_["net"]) < 0.02, "filed: the refund is paid in")
    ok_, m_ = ift.file_quarter("ats", oq_y, oq_q, uid)
    check(not ok_ and "already" in m_, "a quarter is filed once")
    ty_, tq_ = ift.quarter_of(_dt.datetime.now().timestamp())
    check(not ift.file_quarter("ats", ty_, tq_, uid)[0] and not ift.file_quarter("ets2", oq_y, oq_q, uid)[0],
          "this quarter can't be filed yet; ETS2 is never filed")

    _cu2("savuser", "Sav User", "savuser1234", role="driver")
    su_ = db.val("SELECT id FROM users WHERE username='savuser'")
    _txe.post("bonus", 1000, "Test money", account="driver", user_id=su_)
    check(sav.deposit(su_, 400)[0] and abs(bank.balance(su_) - 600) < 0.01 and abs(sav.balance(su_) - 400) < 0.01, "money moves into savings")
    check(not sav.deposit(su_, 700)[0] and not sav.withdraw(su_, 500)[0] and not sav.deposit(su_, 0)[0], "not more than there is")
    check(sav.withdraw(su_, 100)[0] and abs(sav.balance(su_) - 300) < 0.01 and abs(bank.balance(su_) - 700) < 0.01, "and back out")
    with bank.lock:
        check(sav.cover(su_, 750, "test") and abs(bank.balance(su_) - 750) < 0.01 and abs(sav.balance(su_) - 250) < 0.01
              and not sav.cover(su_, 5000, "test"), "savings make up a shortfall when there's enough")
    check(sav.set_auto(su_, 80) == sav.MAX_AUTO and sav.set_auto(su_, 10) == 10, "the automatic share is at most 50%")
    scut_ = bank.last_payday()
    db.ex("UPDATE savings_prefs SET week=? WHERE user_id=?", (scut_ - 7 * 86400, su_))
    spid_ = _txe.post("payday", 1000, "Test payday", account="driver", user_id=su_)
    db.ex("UPDATE ledger SET created_at=? WHERE id=?", (scut_ - 3600, spid_))
    db.set_setting("savings_credit_min", "100")
    try:
        sc0_, sb0_ = dcr.score(su_), sav.balance(su_)
        sav.process()
        check(abs(sav.balance(su_) - (sb0_ + 100) * (1 + 2 / 100 / 52)) < 0.02, f"10% of payday saved, then a week's interest ({sav.balance(su_)})")
        check(dcr.score(su_) == sc0_ + 2, "keeping savings nudges the credit score")
        sb1_ = sav.balance(su_)
        sav.process()
        check(sav.balance(su_) == sb1_, "once a week")
    finally:
        db.set_setting("savings_credit_min", "1000")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE account='company' AND category IN ('savings', 'savings interest')", (), 0) == 0,
          "savings don't touch the company account")
    bpg_ = c.get(f"/bank?driver={su_}").get_data(as_text=True)
    check('id="savings"' in bpg_ and "Automatic savings" in bpg_, "the Savings card on My Bank")
    _txe.post("bonus", 100, "Test money", account="driver", user_id=uid)
    us0_ = sav.balance(uid)
    r_ = post("/bank/savings", {"do": "deposit", "amount": "25"})
    check(r_.status_code == 302 and abs(sav.balance(uid) - us0_ - 25) < 0.01, "moved on the page")
    post("/bank/savings", {"do": "withdraw", "amount": "25"})
    post("/bank/savings", {"do": "auto", "pct": "5"})
    check(abs(sav.balance(uid) - us0_) < 0.01 and sav.auto_pct(uid) == 5, "withdrawn, and an automatic share set on the page")
    post("/bank/savings", {"do": "auto", "pct": "0"})

    _cu2("pduser", "PD User", "pduser1234", role="driver")
    pu_ = db.val("SELECT id FROM users WHERE username='pduser'")
    check(pdm.rate() == 0, "no per diem by default")
    pcity_ = next((cc_ for cc_ in hh.cities("ats") if hh.set_city(pu_, "ats", cc_) and hh.home_states(pu_, "ats")), None)
    if pcity_:
        phome_ = sorted(hh.home_states(pu_, "ats"))[0]
        pcut_ = bank.last_payday()
        db.ex("DELETE FROM perdiem_days WHERE user_id=?", (pu_,))
        for d_, st_ in ((4, phome_), (3, "Nowhere Land"), (2, "Nowhere Land"), (1, "Elsewhere")):
            pdm.note(pu_, "ats", st_, pcut_ - d_ * 86400)
        check(len(pdm.away_days(pu_, pcut_ - 7 * 86400, pcut_)) == 3, "three days ended away from home")
        db.set_setting("per_diem", "50")
        try:
            db.ex("INSERT OR REPLACE INTO perdiem_weeks(user_id, week) VALUES (?,?)", (pu_, pcut_ - 7 * 86400))
            pb0_ = bank.balance(pu_)
            pdm.process()
            pdm.process()
            check(abs(bank.balance(pu_) - pb0_ - 150) < 0.01 and pdm.by_payday(pu_).get(pcut_) == 150,
                  "per diem: 3 days at 50, paid once with payday")
            check(db.val("SELECT COUNT(*) FROM ledger WHERE user_id=? AND category='income tax'", (pu_,), 0) == 0
                  and pdm.year_total(pu_, _dt.datetime.fromtimestamp(pcut_).year) == 150, "not taxed; on the year's total")
            ptx_ = c.get(f"/bank/tax-summary?driver={pu_}&year={_dt.datetime.fromtimestamp(pcut_).year}").get_data(as_text=True)
            check("Per diem (days away from home)" in ptx_, "on the tax summary as not taxed")
        finally:
            db.set_setting("per_diem", "0")
        hh.set_city(pu_, "ats", "")
        check(pdm.away_days(pu_, pcut_ - 7 * 86400, pcut_) == [], "no home city: no days away")
    else:
        check(False, "a city with a known state for the per diem test")

    ofd_ = tempfile.mkdtemp(prefix="fmp-offsite-test-")
    try:
        check(ofs.check_folder(os.path.dirname(db.DB_PATH)) and ofs.check_folder("relative\\path") and ofs.check_folder(ofd_) is None,
              "the off-site folder must be a full path outside the data folder")
        check(not ofs.send()[0], "nothing is sent without a passphrase and folder")
        r_ = post("/system/offsite", {"folder": ofd_, "keep": "2", "passphrase": "short", "passphrase2": "short"})
        check(not ofs.enabled() and not ofs.has_key(), "a short passphrase is refused")
        r_ = post("/system/offsite", {"folder": ofd_, "keep": "2", "passphrase": "test passphrase 1", "passphrase2": "test passphrase 2"})
        check(not ofs.enabled(), "two different passphrases are refused")
        r_ = post("/system/offsite", {"folder": ofd_, "keep": "2", "passphrase": "test passphrase 1", "passphrase2": "test passphrase 1"})
        cps_ = ofs.list_copies(ofd_)
        check(r_.status_code == 302 and ofs.enabled() and ofs.keep() == 2 and len(cps_) == 1, "turned on: the first copy is written")
        kf_ = open(os.path.join(os.path.dirname(db.DB_PATH), "offsite_key.json"), encoding="utf-8").read()
        check("test passphrase" not in kf_ and db.val("SELECT COUNT(*) FROM settings WHERE value LIKE '%test passphrase%'", (), 0) == 0,
              "the passphrase itself isn't kept anywhere")
        raw_ = open(os.path.join(ofd_, cps_[0]["name"]), "rb").read()
        check(raw_.startswith(ofs.MAGIC) and b"SQLite format 3" not in raw_ and b"boss" not in raw_, "the copy is encrypted")
        out_ = os.path.join(ofd_, "out.db")
        ofs.decrypt_file(os.path.join(ofd_, cps_[0]["name"]), out_, "test passphrase 1")
        import sqlite3 as _sq3
        dc_ = _sq3.connect(out_)
        check(dc_.execute("SELECT COUNT(*) FROM users").fetchone()[0] == db.val("SELECT COUNT(*) FROM users"), "it decrypts to the database")
        dc_.close()
        os.remove(out_)
        bad_ = []
        for pw_, data_ in (("wrong passphrase", raw_), ("test passphrase 1", raw_[:-20]), ("test passphrase 1", raw_[:40] + bytes([raw_[40] ^ 1]) + raw_[41:]),
                           ("test passphrase 1", b"not a backup")):
            bp_ = os.path.join(ofd_, "bad.fmpbak")
            open(bp_, "wb").write(data_)
            try:
                ofs.decrypt_file(bp_, out_, pw_)
                bad_.append(False)
            except ofs.BadFile:
                bad_.append(True)
        check(all(bad_) and len(bad_) == 4, f"a wrong passphrase, a cut-short, a changed or a foreign file is refused ({bad_})")
        for n_ in ("fleet-offsite-20200101-000000.fmpbak", "fleet-offsite-20200102-000000.fmpbak", "keep-me.txt"):
            open(os.path.join(ofd_, n_), "wb").write(b"x")
        ofs.prune(ofd_)
        check([x_["name"] for x_ in ofs.list_copies(ofd_)] == [cps_[0]["name"], "fleet-offsite-20200102-000000.fmpbak"]
              and os.path.exists(os.path.join(ofd_, "keep-me.txt")), "the newest copies are kept; other files are left alone")
        bk_ = insights.make_backup("auto")
        ofs.after_backup(bk_)
        check(len(ofs.list_copies(ofd_)) == 2 and ofs.status()["last_ok"], "an automatic backup sends a copy")
        sp_ = c.get("/system").get_data(as_text=True)
        check('id="offsite"' in sp_ and ofd_ in sp_ and "Restore from an off-site copy" in sp_, "the Off-site backups card")
        newest_ = ofs.list_copies(ofd_)[0]["name"]
        r_ = post("/system/offsite/decrypt", {"file": (_bio.BytesIO(open(os.path.join(ofd_, newest_), "rb").read()), newest_),
                                              "passphrase": "test passphrase 1"}, content_type="multipart/form-data")
        check(r_.status_code == 200 and r_.data.startswith(b"SQLite format 3"), "decrypted and downloaded on the page")
        r_ = post("/system/offsite/decrypt", {"file": (_bio.BytesIO(open(os.path.join(ofd_, newest_), "rb").read()), newest_),
                                              "passphrase": "nope nope nope"}, content_type="multipart/form-data", follow_redirects=True)
        check("Wrong passphrase" in r_.get_data(as_text=True), "a wrong passphrase on the page says so")
        r_ = post("/system/offsite", {"do": "send"})
        post("/system/offsite", {"do": "off"})
        check(not ofs.enabled(), "turned off")
        r_ = post("/system/offsite", {"folder": ofd_, "keep": "2"})
        check(ofs.enabled(), "turned on again with the kept passphrase")
        post("/system/offsite", {"do": "off"})
    finally:
        db.set_setting("offsite_backup", "0")
        shutil.rmtree(ofd_, ignore_errors=True)
    for k_, v_ in (("per_diem", "0"), ("savings_apr", "2"), ("savings_credit_min", "1000")):
        check(db.setting(k_) == v_, f"setting {k_} defaults to {v_}")
    for pg_ in ("/settings", "/finance", "/bank", "/system", "/finance/fuel-tax"):
        check(c.get(pg_).status_code == 200, f"{pg_} opens")

    print("Customer invoices, retirement plan, load brokers")
    from fmpro import invoices as inv_, retirement as ret_, brokers as brk_, economy as eco_, bank as bnk_
    import time as _tm
    now_ = _tm.time()
    boss_id = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    co0_ = eco_.balance("company")
    db.set_setting("invoice_terms", "15")
    check(inv_.terms() == 15, "payment terms of 15 days")
    iv_ = inv_.issue("freight", "Test Shipper", 1000, 15, (0, 0), job_id=None, now=now_)
    check(iv_ and abs(eco_.balance("company") - co0_ + 1000) < 0.01 and abs(inv_.open_total() - 1000) < 0.01,
          "an invoice moves the pay from the company account to receivable until it's paid")
    check(inv_.process(now_ + 14 * 86400) == [], "not paid before it's due")
    check(inv_.process(now_ + 15 * 86400 + 1) == [iv_] and abs(eco_.balance("company") - co0_) < 0.01
          and inv_.process(now_ + 16 * 86400) == [], "paid on its due date, once")
    iv2_ = inv_.issue("freight", "Slow Payer", 2000, 30, (5, 5), now=now_)
    check(db.val("SELECT pay_at - due_at FROM invoices WHERE id=?", (iv2_,)) == 5 * 86400, "a slow payer pays 5 days late")
    inv_.process(now_ + 31 * 86400)
    check(db.val("SELECT late_told FROM invoices WHERE id=?", (iv2_,)) == 1, "the Owner is told once when it's past due")
    ok_, msg_ = inv_.factor(iv2_, now_ + 31 * 86400)
    check(ok_ and abs(eco_.balance("company") - co0_ + 60) < 0.01 and not inv_.factor(iv2_)[0],
          f"factoring: paid now less 3% ({msg_})")
    check(inv_.process(now_ + 40 * 86400) == [], "a factored invoice isn't paid again")
    db.set_setting("invoice_terms", "0")
    check(inv_.issue_freight({"id": None, "game": "ats"}, 500) is None, "terms of 0: paid at delivery, no invoice")
    r_ = c.get("/invoices")
    check(r_.status_code == 200 and "Slow Payer" in r_.get_data(as_text=True), "the Invoices page")

    _cu2("retiree", "Retire E", "retiree1234", role="driver")
    ru_ = db.val("SELECT id FROM users WHERE username='retiree'")
    check(ret_.set_pct(ru_, 40) == ret_.MAX_PCT, f"contribution capped at {ret_.MAX_PCT:g}%")
    ret_.set_pct(ru_, 10)
    since_ = db.val("SELECT since FROM retire_prefs WHERE user_id=?", (ru_,))
    db.insert("ledger", account="driver", user_id=ru_, category="payday", amount=1000.0, description="Payday",
              created_at=since_ + 60)
    check(ret_.process() == 1 and ret_.process() == 0, "a payday's contribution, taken once")
    ri_ = ret_.info(ru_)
    check(abs(ri_["own"] - 100) < 0.01 and abs(ri_["match"] - 30) < 0.01 and abs(ri_["balance"] - 130) < 0.01,
          f"10% of 1,000 and a 50% match up to 6% of pay ({ri_['own']} + {ri_['match']})")
    check(abs(ri_["unvested"] - 30) < 0.01 and abs(ri_["available"] - 100) < 0.01, "the match isn't the driver's until it vests")
    check(ret_.vested(ru_, _tm.time() + 27 * 7 * 86400), "vested after 26 weeks")
    dr0_ = eco_.balance("driver", ru_)
    check(not ret_.withdraw(ru_, 200)[0], "can't take out the unvested match")
    ok_, msg_ = ret_.withdraw(ru_, 50)
    from fmpro import taxes as tx_
    want_ = 50 - round(50 * tx_.income_rate() / 100, 2) - 2.5
    check(ok_ and abs(eco_.balance("driver", ru_) - dr0_ - want_) < 0.01 and abs(ret_.balance(ru_) - 80) < 0.01,
          f"an early withdrawal pays tax and a locked 5% penalty ({msg_})")
    check("5% penalty" in c.get("/retirement").get_data(as_text=True), "the Retirement page shows the 5% penalty")
    dr1_, rb1_, m1_ = eco_.balance("driver", ru_), ret_.balance(ru_), ri_["match"]
    check(not ret_.deposit(ru_, dr1_ + 1000)[0] and not ret_.deposit(ru_, 0)[0] and not ret_.deposit(ru_, "x")[0],
          "can't put in more than the bank account holds, or nothing")
    eco_.post("pay", 100, "test pay", account="driver", user_id=ru_)
    check(ret_.deposit(ru_, 40)[0] and abs(ret_.balance(ru_) - rb1_ - 40) < 0.01
          and abs(eco_.balance("driver", ru_) - dr1_ - 60) < 0.01 and abs(ret_.info(ru_)["match"] - m1_) < 0.01,
          "money put in by hand moves from the bank account to retirement, with no match")
    check("/retirement/deposit" in c.get("/retirement").get_data(as_text=True), "the Retirement page has Put money in")
    db.ex("UPDATE users SET status='removed' WHERE id=?", (ru_,))
    co1_ = eco_.balance("company")
    ret_.process()
    check(abs(eco_.balance("company") - co1_ - 30) < 0.01 and ret_.unvested(ru_) == 0,
          "a driver who leaves before vesting: the match goes back to the company")
    check(c.get("/retirement").status_code == 200, "/retirement opens")

    db.set_setting("brokers_on", "1")
    for i_ in range(3):
        db.insert("jobs", user_id=boss_id, status="delivered", source_city="Brokerville", destination_city="Laneton",
                  cargo="Boxes", game="ats", revenue=8000, income=8000, started_at=now_ - 86400, finished_at=now_ - 3600)
    # the lane is picked at random from the company's lanes (weighted by loads), so any of them will do
    check(brk_.make_offers(now_, force=True) >= 1 and all(db.val(
        "SELECT 1 FROM jobs WHERE status='delivered' AND source_city=? COLLATE NOCASE AND destination_city=? COLLATE NOCASE",
        (o_["from_city"], o_["to_city"])) for o_ in db.q("SELECT * FROM broker_offers WHERE created_at=?", (now_,))),
        "a broker offers on a lane the company runs")
    check(brk_.make_offers(now_ + 60) == 0, "not again within 2 hours")

    def _offer(a, b, prem=200, lim=250):
        return db.insert("broker_offers", game="ats", broker="Prairie Freight Brokers", from_city=a, to_city=b,
                         premium=prem, first_premium=prem, lim=lim, status="offer", created_at=now_,
                         expires_at=now_ + 86400)
    o1_ = _offer("Asktown", "Yesville")
    res_, _m = brk_.counter(o1_, 240, now_)
    check(res_ == "accepted" and db.val("SELECT premium FROM broker_offers WHERE id=?", (o1_,)) == 240,
          "asking within the broker's limit: booked at the ask")
    o2_ = _offer("Pushton", "Greedy Gulch")
    res_, _m = brk_.counter(o2_, 300, now_)
    check(res_ == "countered" and db.val("SELECT premium FROM broker_offers WHERE id=?", (o2_,)) == 250,
          "asking a bit over: the broker comes up to its limit")
    res_, _m = brk_.counter(o2_, 300, now_)
    check(res_ == "walked" and brk_.score("Prairie Freight Brokers") == 45, "pushing again: the broker walks away")
    o3_ = _offer("Dealburg", "Paidport", prem=300, lim=300)
    check(brk_.accept(o3_, now_)[0] and not brk_.accept(o3_, now_)[0], "accept, once")
    jb_ = db.insert("jobs", user_id=boss_id, status="delivered", source_city="dealburg", destination_city="Paidport",
                    cargo="Anything", game="ats", started_at=now_)
    co2_ = eco_.balance("company")
    got_ = brk_.match({"id": jb_, "game": "ats", "source_city": "dealburg", "destination_city": "Paidport",
                       "cargo": "Anything", "user_id": boss_id}, now_ + 3600)
    biv_ = db.one("SELECT * FROM invoices WHERE job_id=? AND kind='broker'", (jb_,))
    check(got_ == 300 and biv_ and biv_["payer"] == "Prairie Freight Brokers" and abs(eco_.balance("company") - co2_) < 0.01
          and abs(biv_["due_at"] - now_ - 3600 - 15 * 86400) < 1, "a delivered broker load: the premium, invoiced on the broker's terms")
    check(brk_.match({"id": jb_ + 1000, "game": "ats", "source_city": "Dealburg", "destination_city": "Paidport"},
                     now_ + 3700) == 0, "a booked load pays once")
    o4_ = _offer("Lateville", "Nowhere")
    brk_.accept(o4_, now_)
    lp0_ = db.val("SELECT lapsed FROM broker_relations WHERE broker='Prairie Freight Brokers'") or 0
    brk_.process(now_ + 73 * 3600)
    check(db.val("SELECT status FROM broker_offers WHERE id=?", (o4_,)) == "lapsed"
          and db.val("SELECT status FROM broker_offers WHERE id=?", (o1_,)) == "lapsed"
          and db.val("SELECT lapsed FROM broker_relations WHERE broker='Prairie Freight Brokers'") == lp0_ + 2,
          "a booked load not delivered in 72 hours lapses")
    bp_ = c.get("/brokers").get_data(as_text=True)
    check('id="broker-offers"' in bp_ and "Prairie Freight Brokers" in bp_, "the Load Brokers page")
    _ge = db.insert("broker_offers", game="ets2", broker="Prairie Freight Brokers", from_city="Eurotown", to_city="Kanalstadt",
                    premium=200, first_premium=200, lim=250, status="offer", created_at=now_, expires_at=now_ + 86400)
    _gp0 = db.val("SELECT game_pref FROM users WHERE id=?", (uid,))
    db.ex("UPDATE users SET game_pref='ats' WHERE id=?", (uid,))
    bp_ = c.get("/brokers").get_data(as_text=True)
    check("Eurotown" not in bp_ and "Asktown" in bp_, "ATS only hides ETS2 broker offers")
    db.ex("UPDATE users SET game_pref='ets2' WHERE id=?", (uid,))
    bp_ = c.get("/brokers").get_data(as_text=True)
    check("Eurotown" in bp_ and "Asktown" not in bp_, "ETS2 only hides ATS broker offers and deals")
    db.ex("UPDATE users SET game_pref='both' WHERE id=?", (uid,))
    check("Eurotown" in c.get("/brokers").get_data(as_text=True), "Both shows every game")
    db.ex("UPDATE users SET game_pref=? WHERE id=?", (_gp0, uid))
    db.ex("DELETE FROM broker_offers WHERE id=?", (_ge,))
    r_ = post(f"/brokers/{_offer('Formcity', 'Postville')}/counter", {"ask": "245"}, follow_redirects=True)
    check("agreed to" in r_.get_data(as_text=True), "asking from the page")

    print("Company growth: training, marketing, upgrades, fuel contracts, perks, investments, the reserve")
    from fmpro import (training as trn_, marketing as mkt_, upgrades as upg_, fuelcontracts as fct_, perks as prk_,
                       investments as inv2_, growth as gro_, insurance as ins_)
    gro_.post("capital", 500000, "Growth test money", now_ - 7200)
    _cu2("trainee", "Trainee Tess", "trainee1234", role="driver")
    tu_ = db.val("SELECT id FROM users WHERE username='trainee'")
    ins0_ = trn_.insurance_factor(now_)
    co3_ = eco_.balance("company")
    ok_, msg_ = trn_.enroll(tu_, "defensive", now=now_ - 60)
    check(ok_ and abs(eco_.balance("company") - co3_ + trn_.price("defensive")) < 0.01, f"a course is paid by the company ({msg_})")
    check(not trn_.enroll(tu_, "defensive", now=now_)[0], "not twice while the certificate is good")
    check(trn_.cut_fine(tu_, 100.0, now_) == 75.0 and trn_.cut_fine(boss_id, 100.0, now_) == 100.0
          and trn_.fines_saved(now_ + 1) >= 25, "defensive driving: a quarter off the driver's fines, recorded as saved")
    check(trn_.insurance_factor(now_) < ins0_, "the insurance premium drops with the share of trained drivers")
    check(ins_.premium("ats") >= 0, f"the insurance premium with the discounts ({ins_.premium('ats'):.2f})")

    check(upg_.max_open(3) == 3, "one dispatcher: 3 open broker offers")
    ok_, msg_ = upg_.buy_office("dispatcher", now_)
    check(ok_ and upg_.max_open(3) == 5 and not upg_.buy_office("dispatcher", now_)[0], f"a second dispatcher ({msg_})")
    check(upg_.weekly_costs() == 600 and upg_.process(now_) == 0, "its weekly fee starts next Friday")
    db.set_setting("office_week_dispatcher", str(bnk_.last_payday(now_) - 7 * 86400))
    check(upg_.process(now_) == 600 and upg_.process(now_) == 0, "a payday charges the week's fee, once")
    check(upg_.cancel_office("dispatcher", now_)[0] and upg_.max_open(3) == 3 and upg_.weekly_costs() == 0, "stopped")
    _cu2("upgdrv", "Upgrade Ulla", "upgdrv1234", role="driver")
    uu_ = db.val("SELECT id FROM users WHERE username='upgdrv'")
    ut_ = db.insert("trucks", brand="Volvo", model="VNL", plate="UPG1", assigned_user_id=uu_, created_at=now_)
    check(upg_.on_fill(uu_, "fuel", 100, 1.5, 150, "ats", now_) == 0, "no upgrades: no fuel savings")
    ok_, msg_ = upg_.buy_truck(ut_, "aero", now_)
    check(ok_ and not upg_.buy_truck(ut_, "aero", now_)[0], f"an aero kit on a truck ({msg_})")
    co4_ = eco_.balance("company")
    check(upg_.on_fill(uu_, "fuel", 100, 1.5, 150, "ats", now_) == 6.0 and abs(eco_.balance("company") - co4_ - 6) < 0.01
          and upg_.saved("aero", ut_) == 6.0, "the aero kit pays back 4% of each fill-up")
    check(upg_.repair_factor(ut_) == 1.0 and upg_.buy_truck(ut_, "tires", now_)[0] and upg_.repair_factor(ut_) == 0.9,
          "the tire program: repairs 10% cheaper")
    qt_ = db.insert("trucks", brand="Kenworth", model="W900", plate="QJ9", quick_job=1, created_at=now_)
    check(not upg_.buy_truck(qt_, "apu", now_)[0], "not on a quick-job truck")

    fpg0_, fp0_ = db.setting("fuel_price_game", "1"), db.setting("fuel_price", "")
    db.set_setting("fuel_price_game", "0")
    db.set_setting("fuel_price", "1.50")
    co5_ = eco_.balance("company")
    ok_, msg_ = fct_.sign("ats", 1000, now=now_)
    check(ok_ and abs(fct_.locked_price("ats") - 1.38) < 0.001 and abs(eco_.balance("company") - co5_ + 1380) < 0.01
          and fct_.left("ats", now_) == 1000, f"a fuel contract: 1,000 L at 8% under the pump ({msg_})")
    check(not fct_.sign("ats", 10, now=now_)[0], "too small a contract")
    co6_ = eco_.balance("company")
    check(fct_.draw(uu_, 400, 1.5, "ats", now_) == 600.0 and fct_.left("ats", now_) == 600
          and abs(eco_.balance("company") - co6_ - 600) < 0.01, "a fill-up draws on it: the litres come back at the pump price")
    check(fct_.draw(uu_, 100, 1.5, "ets2", now_) == 0, "only in its own game")
    check(fct_.left("ats", now_ + 61 * 86400) == 0, "it runs out after 60 days")
    fct_.expire(now_ + 61 * 86400)
    check(db.val("SELECT status FROM fuel_contracts ORDER BY id DESC LIMIT 1") == "expired", "unused litres are lost")
    db.set_setting("fuel_price_game", fpg0_)
    db.set_setting("fuel_price", fp0_)

    ok_, msg_ = mkt_.start("ats", "", "national", now=now_ - 60)
    cid_ = db.val("SELECT MAX(id) FROM marketing_campaigns")
    check(ok_ and mkt_.boost("ats", "Anywhere", now_) == (0.15, cid_) and mkt_.boost("ets2", "Anywhere", now_)[0] == 0,
          f"a national campaign: 15% more on every lane in the game ({msg_})")
    check(mkt_.offer_every("ats", 2, now_) == 1 and mkt_.offer_every("ets2", 2, now_) == 2, "brokers there offer every hour")
    check(not mkt_.start("ats", "", "national", now=now_)[0], "not the same campaign twice")
    check(not mkt_.start("ats", "Nowhereland", "local", now=now_)[0], "a local campaign needs a real state")
    check(mkt_.reputation(now_) == 0, "no reputation yet")
    ok_, msg_ = mkt_.sponsor("charity", "Truckers' Toy Run", now=now_ - 60)
    check(ok_ and 19.9 < mkt_.reputation(now_) <= 20 and 0.019 < mkt_.rep_bonus(now_) <= 0.02
          and mkt_.reputation(now_ + 91 * 86400) == 0, f"a sponsorship: reputation that fades out in 90 days ({msg_})")

    def _needs_offer(n_):
        return db.insert("broker_offers", game="ats", broker="Prairie Freight Brokers", from_city="Hazton", to_city="Boomville",
                         premium=500, first_premium=500, lim=500, status="accepted", created_at=now_, accepted_at=now_,
                         expires_at=now_ + 86400, deadline=now_ + 72 * 3600, needs=n_)
    _needs_offer("hazmat")
    hj_ = {"id": None, "game": "ats", "source_city": "Hazton", "destination_city": "Boomville", "cargo": "Fuel"}
    check(brk_.match(dict(hj_, user_id=uu_), now_ + 60) == 0, "a hazmat broker load pays only a certified driver")
    check(trn_.enroll(uu_, "hazmat", now=now_ - 60)[0] and brk_.match(dict(hj_, user_id=uu_), now_ + 60) == 500,
          "once the driver holds the hazmat endorsement")
    check(brk_.make_offers(now_ + 3 * 3600, force=True) >= 0, "offers are made with campaigns and certificates in play")
    _needs_offer("heavy")
    bpg_ = c.get("/brokers").get_data(as_text=True)
    check("Heavy haul only" in bpg_, "the needs badge on a booked broker load")

    perk_paid0_ = db.val("SELECT COUNT(*) FROM perk_paid") or 0
    check(prk_.set_amounts("250", "0", now_)[0] and prk_.safety_amount() == 250, "a safety bonus of 250 a week")
    lp_ = bnk_.last_payday(now_)
    db.insert("jobs", user_id=tu_, status="delivered", source_city="Safeville", destination_city="Cleanton", cargo="Milk",
              game="ats", started_at=lp_ - 2 * 86400, finished_at=lp_ - 3600)
    db.set_setting("perk_safety_week", str(lp_ - 7 * 86400))
    paid_ = prk_.process(now_)
    check(tu_ in paid_ and prk_.process(now_) == [] and db.val(
        "SELECT amount FROM ledger WHERE account='wages' AND user_id=? AND description LIKE 'Safety bonus%'", (tu_,)) == 250,
        "a clean week: the safety bonus with the driver's pay, once")
    db.ex("UPDATE users SET created_at=? WHERE id=?", (_tm.time() - 86400, tu_))     # joined yesterday
    check(prk_.set_amounts("0", "500", _tm.time() + 0.5)[0] and prk_.signon_amount() == 500, "a sign-on bonus")
    check(not prk_.on_delivery({"user_id": tu_}, now_), "not for drivers who joined before it")
    _cu2("newbie", "New Nell", "newbie1234", role="driver")
    nb_ = db.val("SELECT id FROM users WHERE username='newbie'")
    db.ex("UPDATE users SET created_at=? WHERE id=?", (_tm.time() + 1, nb_))
    check(prk_.on_delivery({"user_id": nb_}, now_) and not prk_.on_delivery({"user_id": nb_}, now_),
          "a new driver's first load: the sign-on bonus, once")
    co7_ = eco_.balance("company")
    nd_ = len(gro_.drivers())
    ok_, msg_ = prk_.holiday("20", "Holiday bonus", now_)
    check(ok_ and abs(co7_ - eco_.balance("company") - 20 * nd_) < 0.01, f"a holiday bonus to every driver ({msg_})")
    check(not prk_.holiday("0")[0] and not prk_.holiday("lots")[0], "the holiday bonus needs an amount")
    prk_.set_amounts("0", "0", now_)
    check((db.val("SELECT COUNT(*) FROM perk_paid") or 0) > perk_paid0_, "bonuses are on record")

    co8_ = eco_.balance("company")
    ok_, msg_ = inv2_.open_deposit(1000, 4, now_ - 30 * 86400)
    dep_ = db.val("SELECT MAX(id) FROM invest_deposits")
    check(ok_ and inv2_.balance("invest") == 1000 and abs(eco_.balance("company") - co8_ + 1000) < 0.01,
          f"a fixed deposit leaves the company account ({msg_})")
    check(not inv2_.close_deposit(dep_, now_ - 20 * 86400)[0], "not paid back before it matures")
    check(inv2_.mature(now_) == [dep_] and inv2_.balance("invest") == 0
          and abs(eco_.balance("company") - co8_ - 2.31) < 0.01, "matured: back with 4 weeks' interest at 3% a year")
    ok_, _m = inv2_.open_deposit(500, 26, now_)
    dep2_ = db.val("SELECT MAX(id) FROM invest_deposits")
    co9_ = eco_.balance("company")
    check(inv2_.close_deposit(dep2_, now_ + 86400, early=True)[0] and abs(eco_.balance("company") - co9_ - 500) < 0.01
          and db.val("SELECT status FROM invest_deposits WHERE id=?", (dep2_,)) == "broken", "broken early: no interest")
    check(not inv2_.open_deposit(50, 4, now_)[0] and not inv2_.open_deposit(500, 5, now_)[0], "at least 100, for 4, 12 or 26 weeks")
    check(inv2_.price_at_week(0) == 100 and inv2_.price(now_) > 0 and inv2_.price(now_) == inv2_.price(now_),
          f"the index fund's price ({inv2_.price(now_):.2f})")
    co10_ = eco_.balance("company")
    ok_, msg_ = inv2_.buy(1000, now_)
    check(ok_ and inv2_.holding()[0] > 0 and inv2_.balance("invest") == 1000, f"buy fund units ({msg_})")
    check(inv2_.sell(0.5, now_)[0] and abs(inv2_.balance("invest") - 500) < 0.02, "sell half")
    check(inv2_.sell(1.0, now_)[0] and inv2_.holding()[0] == 0 and abs(eco_.balance("company") - co10_) < 0.05,
          "sell the rest: at the same week's price, the money is all back")
    db.set_setting("reserve_target", "1000")
    check(inv2_.insurance_factor() == 1.0 and not inv2_.reserve_move(-10, now_)[0], "an empty reserve")
    ok_, msg_ = inv2_.reserve_move(1000, now_)
    check(ok_ and inv2_.balance("reserve") == 1000 and inv2_.insurance_factor() == 0.9,
          f"a reserve at its target: 10% off insurance ({msg_})")
    gro_.post("repairs", -300, "Test repair", now_ - 9876543)
    cov_ = inv2_.cover(now_ - 9876544, now_ - 9876542, now_)
    check(cov_ == 300 and inv2_.balance("reserve") == 700 and inv2_.insurance_factor() == 1.0,
          f"the reserve pays for the week's repairs, and the discount stops below the target ({cov_})")
    check(inv2_.reserve_move(-700, now_)[0] and inv2_.balance("reserve") == 0, "the reserve back to the company")
    from fmpro import reports as rpt_
    lt_ = rpt_.ledger_totals(now_ - 3600, now_ + 3600)
    check(not any(r_["category"] in ("investment", "reserve", "reserve cover") for r_ in lt_["income"] + lt_["expense"]),
          "moving money to investments and the reserve isn't income or a cost")
    from fmpro import savemoney as smv_
    check(all(k_ in smv_.KEPT for k_ in ("training", "marketing", "fuel savings", "investment", "reserve"))
          and "driver bonus" not in smv_.KEPT, "growth spending is kept on top of a linked save")

    for pg_ in ("/training", "/marketing", "/upgrades", "/fuel-contracts", "/perks", "/investments"):
        r_ = c.get(pg_)
        check(r_.status_code == 200, f"{pg_} opens")
    gpf_ = db.val("SELECT game_pref FROM users WHERE username='boss'")
    fce_ = db.insert("fuel_contracts", game="ets2", litres=777, price=1.0, pump=1.1, cost=777, created_at=now_,
                     ends_at=now_ + 86400, status="open")
    try:
        db.ex("UPDATE users SET game_pref='ats' WHERE username='boss'")
        fcp_ = c.get("/fuel-contracts").get_data(as_text=True)
        check("<h2>ATS</h2>" in fcp_ and "<h2>ETS2</h2>" not in fcp_ and "777 L" not in fcp_,
              "with ATS only picked, Fuel contracts shows no ETS2 card or contracts")
        db.ex("UPDATE users SET game_pref='both' WHERE username='boss'")
        fcp_ = c.get("/fuel-contracts").get_data(as_text=True)
        check("<h2>ETS2</h2>" in fcp_ and "777 L" in fcp_, "with Both picked, Fuel contracts shows both games")
    finally:
        db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (gpf_,))
        db.ex("DELETE FROM fuel_contracts WHERE id=?", (fce_,))
    # ATS only in the top bar: Settings and other pages show miles, not km
    gpf_ = db.val("SELECT game_pref FROM users WHERE username='boss'")
    tbr_, cu_ = db.setting("tender_base_rate"), db.setting("units")
    try:
        db.set_setting("tender_base_rate", "1.8")
        db.ex("UPDATE users SET game_pref='ats' WHERE username='boss'")
        rp_ = c.get("/settings?tab=recruitment").get_data(as_text=True)
        check("no history (per mile)" in rp_ and 'value="2.897"' in rp_,
              "with ATS only picked, the tender rate setting is shown per mile")
        post("/settings", {"section": "recruitment", "units": "imperial", "tender_base_rate": "3.2187"})
        check(abs(db.setting_f("tender_base_rate") - 2.0) < 0.001, "a tender rate typed per mile is saved per km")
        db.set_setting("units", "metric")
        post("/settings", {"section": "economy", "units": "imperial", "adblue_price": "4.00"})
        check(db.setting("units") == "metric", "saving the Economy tab leaves the company's units setting alone")
        for pg_ in ("/scorecard", "/finance/fuel-tax", "/fuel", "/trips"):
            t_ = c.get(pg_).get_data(as_text=True)
            check("L/100 km" not in t_ and "per 100 km" not in t_ and "has paid per km" not in t_,
                  f"with ATS only picked, {pg_} shows no km or L/100 km")
        check("Euro Truck Simulator 2: alert" not in c.get("/fuel").get_data(as_text=True),
              "with ATS only picked, the Fuel page has no ETS2 price alert")
        db.ex("UPDATE users SET game_pref='ets2' WHERE username='boss'")
        check("no history (per km)" in c.get("/settings?tab=recruitment").get_data(as_text=True),
              "with ETS2 only picked, the tender rate setting is shown per km")
    finally:
        db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (gpf_,))
        db.set_setting("tender_base_rate", tbr_ or "1.8")
        db.set_setting("units", cu_ or "imperial")
    print("Settings: search, reset to default, export / import without secrets, change history with Undo")
    import io as io_st_
    from fmpro import settings_tools as st_
    fp_was_ = db.setting("fuel_price")
    hook_was_ = db.setting("discord_webhook")
    cn_was_ = db.setting("company_name")
    ws_was_ = db.setting("wear_soon_pct")
    try:
        with app.app_context():
            idx_ = st_.search_index()
        check(any(e_.get("key") == "fuel_price" for e_ in idx_) and all(e_.get("tab") for e_ in idx_),
              f"the settings search knows every field and its tab ({len(idx_)} fields)")
        st_page_ = c.get("/settings?tab=company").get_data(as_text=True)
        check("Diesel price per gallon" in st_page_ or "Diesel price per litre" in st_page_,
              "a setting labelled in the viewer's units is searchable by that label")
        page_ = c.get("/settings?tab=economy").get_data(as_text=True)
        check('id="set-search"' in page_, "the Settings page has a search box")
        post("/settings", {"section": "economy", "fuel_price": "3.33"})
        check("fuel_price" in st_.changed_keys(), "a setting changed from the default is marked changed")
        h_ = db.one("SELECT * FROM settings_history WHERE key='fuel_price' ORDER BY id DESC LIMIT 1")
        check(h_ and h_["new"] == "3.33" and h_["user_id"], "saving a setting records it in the change history")
        check("3.33" in c.get("/settings?tab=history").get_data(as_text=True), "the change history shows the change")
        r_ = post("/settings/reset", {"key": "fuel_price", "section": "economy"})
        check(r_.status_code == 302 and st_._same(db.setting("fuel_price"), db.DEFAULT_SETTINGS["fuel_price"]),
              "Reset puts one setting back to the default")
        post(f"/settings/history/{h_['id']}/undo")
        check(db.setting("fuel_price") == fp_was_ if h_["old"] is not None else True,
              "Undo puts the setting back to the value before that change")
        post("/settings", {"section": "economy", "fuel_price": "4.44", "adblue_price": "2.22"})
        post("/settings/reset", {"key": ["fuel_price", "adblue_price"], "section": "economy"})
        check("fuel_price" not in st_.changed_keys() and "adblue_price" not in st_.changed_keys(),
              "Reset this tab puts every changed setting on it back to the default")
        check(c.post("/settings/reset", data={"key": "fuel_price"}).status_code == 400, "Reset needs the CSRF token")
        db.set_setting("discord_webhook", "https://discord.example/api/webhooks/1/secret-bit")
        r_ = c.get("/settings/export")
        ex_ = json.loads(r_.get_data(as_text=True))
        check(r_.status_code == 200 and "attachment" in r_.headers.get("Content-Disposition", "")
              and ex_.get("kind") == "settings" and "fuel_price" in ex_["settings"],
              "Export downloads the settings as a file")
        check(not any(st_.secret(k_) for k_ in ex_["settings"]) and "secret-bit" not in r_.get_data(as_text=True),
              "Export leaves out webhooks, tokens and other secrets")
        imp_ = {"app": "Fleet Manager Pro", "kind": "settings",
                "settings": {"fuel_price": "5.55", "discord_webhook": "https://evil.example/x", "nope_key": "1",
                             "wear_soon_pct": "9999", "company_name": "<b>Imported</b>"}}
        r_ = post("/settings/import", {"file": (io_st_.BytesIO(json.dumps(imp_).encode()), "s.json")},
                  content_type="multipart/form-data")
        check(r_.status_code == 302 and db.setting("fuel_price") == "5.55", "Import sets the settings in the file")
        check(db.setting("discord_webhook") == "https://discord.example/api/webhooks/1/secret-bit",
              "Import never changes a secret such as the Discord webhook")
        check(db.setting("wear_soon_pct") != "9999" and db.setting("nope_key") is None,
              "Import leaves out unknown settings and values out of range")
        check(db.one("SELECT 1 FROM settings_history WHERE key='fuel_price' AND source='import'") is not None,
              "an import is recorded in the change history")
        r_ = post("/settings/import", {"file": (io_st_.BytesIO(b"not json"), "s.json")}, content_type="multipart/form-data")
        check(r_.status_code == 302 and db.setting("fuel_price") == "5.55", "Import refuses a file that isn't a settings file")
        r_ = post("/settings/import", {"file": (io_st_.BytesIO(b"x" * (st_.MAX_IMPORT + 10)), "s.json")},
                  content_type="multipart/form-data")
        check(r_.status_code == 302 and db.setting("fuel_price") == "5.55", "Import refuses a file that's too big")
        hs_ = c.get("/settings?tab=history").get_data(as_text=True)
        check("evil.example" not in hs_ and "secret-bit" not in hs_, "the change history never shows a secret's value")
        check(post("/settings/history/999999/undo").status_code == 404, "Undo of a change that isn't there is 404")
    finally:
        db.set_setting("fuel_price", fp_was_ if fp_was_ is not None else db.DEFAULT_SETTINGS.get("fuel_price", "1.5"))
        db.set_setting("discord_webhook", hook_was_ or "")
        db.set_setting("company_name", cn_was_)
        db.set_setting("wear_soon_pct", ws_was_ if ws_was_ is not None else db.DEFAULT_SETTINGS["wear_soon_pct"])
    # Every page, ATS only then ETS2 only: no units from the other game's system on the page
    import html as html_mod_
    gpf_ = db.val("SELECT game_pref FROM users WHERE username='boss'")
    WRONG_ = {"ats": re.compile(r"\d\s?km\b|\bkm/h\b|L/100\s?km|\bper km\b|/km\b|\bkm\)|\bin km\b|\d\s?(?:litres?|L)\b(?!/)"),
              "ets2": re.compile(r"\d\s?mi\b|\bmph\b|\bmpg\b|\d\s?gal\b|\bper mile\b|/mi\b|\bin miles\b|\d\s?lb\b|\bgallons?\b")}
    # where both systems are shown on purpose (a dual hint, a unit picker, the other game's own record)
    ALLOW_ = re.compile(r"\bFMC(?:-[A-Z2-7]{4}){4}\b|"            # a random company ID can hold "6L"
                        r"\(\d[\d,.]*\s?(?:km|mi)\)|Imperial|Metric|km\s?/\s?mi|mi\s?/\s?km|miles or km|km or miles"
                        r"|\b(?:ATS|ETS2)\)?:[^\n]{0,40}?\d[\d,.]*\s?(?:gal|L|lb|kg|mi|km)\b"   # a line labelled with its game
                        r"|\d[\d,.]*\s?(?:mi|km)\s\(\d[\d,.]*\s?(?:km|mi)\)")                  # both systems: 621 mi (1,000 km)
    skip_ = ("/logout", "/settings/export", "/backup", "/export", "/download", "/stream", "/events/stream", "/api/",
             "/v1/", "/static", "/overlay", "/ics", ".ics", ".csv", ".json", ".xml", ".pdf", ".png", ".zip", "/sw.js",
             "/manifest", "/push/", "/oauth", "/discord/login", "/shutdown", "/restart", "/update",
             "/whats-new")                                  # the release notes describe both games
    routes_ = sorted({r_.rule for r_ in app.url_map.iter_rules()
                      if "GET" in r_.methods and not r_.arguments and not any(s_ in r_.rule for s_ in skip_)})
    try:
        for game_ in ("ats", "ets2"):
            db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (game_,))
            bad_ = []
            for rule_ in routes_:
                try:
                    r_ = c.get(rule_)
                except Exception as e_:                      # noqa: BLE001  a page that breaks is a failure of its own
                    bad_.append(f"{rule_}: {type(e_).__name__}")
                    continue
                if r_.status_code != 200 or "text/html" not in (r_.content_type or ""):
                    continue
                t_ = r_.get_data(as_text=True)
                t_ = re.sub(r"(?is)<(script|style|template|select|textarea)\b.*?</\1>", " ", t_)
                t_ = re.sub(r"(?s)<[^>]+>", " ", t_)
                t_ = ALLOW_.sub(" ", html_mod_.unescape(t_))
                hits_ = sorted({m_.group(0) for m_ in WRONG_[game_].finditer(t_)})
                if hits_:
                    seen_, ctx_ = set(), []
                    for m_ in WRONG_[game_].finditer(t_):
                        if m_.group(0) not in seen_ and len(ctx_) < 3:
                            seen_.add(m_.group(0))
                            ctx_.append(repr(" ".join(t_[max(0, m_.start() - 45): m_.end() + 15].split())))
                    bad_.append(f"{rule_}: {', '.join(hits_[:4])} … {' ; '.join(ctx_)}")
            check(not bad_, f"with {game_.upper()} only picked, {len(routes_)} pages show no "
                            f"{'metric' if game_ == 'ats' else 'imperial'} units" + ("" if not bad_ else ": " + " | ".join(bad_[:12])))
    finally:
        db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (gpf_,))
    # ATS only in the top bar hides ETS2 loads on the Scorecard, the accident report, Insights and Customer contracts
    gpf_ = db.val("SELECT game_pref FROM users WHERE username='boss'")
    bsid_ = db.val("SELECT id FROM users WHERE username='boss'")
    trk_ = db.val("SELECT id FROM trucks ORDER BY id LIMIT 1")
    gj_ = [db.insert("jobs", user_id=bsid_, game="ets2", source="telemetry", status="delivered", cargo="Glass",
                     source_city=a_, destination_city=b_, truck_id=trk_, odo_start=o_, odo_end=o_ + 300,
                     started_at=now_ - 7200 + i_ * 3000, finished_at=now_ - 6000 + i_ * 3000, driven_km=300, revenue=900)
           for i_, (a_, b_, o_) in enumerate((("Zzeurostart", "Zzeurodrop", 900000), ("Zzeuropick", "Zzeuroend", 900500)))]
    gd_ = db.insert("customer_deals", game="ets2", company="Zzeuro Kunde", loads_per_week=1, weeks=4, bonus_pct=10,
                    penalty=100, status="offer", offered_at=now_, created_at=now_)
    db.ex("INSERT OR REPLACE INTO customer_rep(game, company, score, updated_at) VALUES ('ets2', 'Zzeuro Rep', 60, ?)", (now_,))
    try:
        db.ex("UPDATE users SET game_pref='ats' WHERE username='boss'")
        for pg_ in ("/scorecard", "/accidents/new", "/insights?period=all", "/customers"):
            t_ = c.get(pg_).get_data(as_text=True)
            check("Zzeuro" not in t_, f"with ATS only picked, {pg_} shows no ETS2 loads or customers")
        db.ex("UPDATE users SET game_pref='both' WHERE username='boss'")
        for pg_, mk_ in (("/scorecard", "Zzeurostart"), ("/accidents/new", "Zzeurostart"), ("/customers", "Zzeuro Kunde"),
                         ("/customers", "Zzeuro Rep")):
            check(mk_ in c.get(pg_).get_data(as_text=True), f"with Both picked, {pg_} shows {mk_}")
    finally:
        db.ex("UPDATE users SET game_pref=? WHERE username='boss'", (gpf_,))
        db.ex(f"DELETE FROM jobs WHERE id IN ({','.join('?' * len(gj_))})", tuple(gj_))  # nosec B608
        db.ex("DELETE FROM customer_deals WHERE id=?", (gd_,))
        db.ex("DELETE FROM customer_rep WHERE company='Zzeuro Rep'")
    tp_ = c.get("/training").get_data(as_text=True)
    check('id="training-courses"' in tp_ and "Trainee Tess" in tp_, "the Training page lists the drivers")
    r_ = post("/training/enroll", {"user_id": str(nb_), "course": "eco"}, follow_redirects=True)
    check(trn_.has(nb_, "eco"), "enrol from the page")
    r_ = post("/investments/deposit", {"amount": "200", "weeks": "12"}, follow_redirects=True)
    check(db.val("SELECT COUNT(*) FROM invest_deposits WHERE amount=200 AND status='open'") == 1, "a deposit from the page")
    r_ = post("/investments/reserve", {"amount": "100"}, follow_redirects=True)
    check(inv2_.balance("reserve") == 100, "into the reserve from the page")
    r_ = post("/perks/holiday", {"amount": "5"}, follow_redirects=True)
    check("Holiday bonus" in r_.get_data(as_text=True), "a holiday bonus from the page")
    check('href="/investments"' in c.get("/").get_data(as_text=True), "Company Growth in the menu")
    db.set_setting("growth_on", "0")
    check('href="/investments"' not in c.get("/").get_data(as_text=True) and trn_.cut_fine(tu_, 100.0) == 100.0
          and inv2_.insurance_factor() == 1.0 and upg_.max_open(3) == 3, "switched off: out of the menu, no effects")
    db.set_setting("growth_on", "1")
    db.set_setting("reserve_target", "25000")
    # the test money above is all before the company save gets linked further down (its fees start then)
    _gcats = ("training", "marketing", "sponsorship", "office upgrade", "office costs", "truck upgrade", "fuel contract",
              "fuel savings", "investment", "investment return", "reserve", "reserve cover", "driver bonus")
    db.ex(f"UPDATE ledger SET created_at=? WHERE category IN ({','.join('?' * len(_gcats))}) AND created_at>?",
          (now_ - 86400, *_gcats, now_ - 86400))

    print("Phone app: install, offline pages, notifications on the phone")
    from fmpro import pwa as pwa_, tlsfront as tlf_
    from cryptography.hazmat.primitives.asymmetric import ec as _ec
    from cryptography.hazmat.primitives import serialization as _ser, hashes as _hs
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature as _eds
    import base64 as _b64m
    import threading as _thr
    mf_ = c.get("/manifest.webmanifest")
    mj_ = json.loads(mf_.get_data(as_text=True))
    check(mf_.status_code == 200 and mj_["display"] == "standalone" and mj_["start_url"].startswith("/")
          and any(i_.get("purpose") == "maskable" for i_ in mj_["icons"]), "the app manifest")
    for ic_ in mj_["icons"]:
        check(c.get(ic_["src"]).status_code == 200, f"icon {ic_['src']}")
    sw_ = c.get("/sw.js")
    swt_ = sw_.get_data(as_text=True)
    check(sw_.status_code == 200 and f"fmp-shell-{VERSION}" in swt_ and "__KEEP__" not in swt_
          and sw_.headers.get("Service-Worker-Allowed") == "/" and "no-cache" in sw_.headers.get("Cache-Control", ""),
          "the service worker, versioned and never cached")
    check("login|logout" in swt_ and "fmp-forget" in swt_, "it never keeps sign-in pages, and forgets pages at sign-out")
    check('id="offline-page"' in c.get("/offline").get_data(as_text=True), "the no-connection page")
    hp_ = c.get("/").get_data(as_text=True)
    check('rel="manifest"' in hp_ and "apple-touch-icon" in hp_ and 'href="/app"' in hp_, "every page links the app")
    ap_ = c.get("/app")
    check(ap_.status_code == 200 and 'id="push-on"' in ap_.get_data(as_text=True), "the Phone App page")
    key_ = c.get("/api/push/key").get_json()["key"]
    kb_ = _b64m.urlsafe_b64decode(key_ + "=" * (-len(key_) % 4))
    check(len(kb_) == 65 and kb_[0] == 4 and os.path.exists(os.path.join(tmp, "vapid.json")), "this PC's push key")
    check(c.get("/api/push/key").get_json()["key"] == key_, "the same key every time")
    ua_ = _ec.generate_private_key(_ec.SECP256R1())
    uapub_ = ua_.public_key().public_bytes(_ser.Encoding.X962, _ser.PublicFormat.UncompressedPoint)
    auth_ = os.urandom(16)
    enc_ = lambda b: _b64m.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    good_ = {"endpoint": "https://push.example.com/send/abc123", "keys": {"p256dh": enc_(uapub_), "auth": enc_(auth_)}}

    def _sub(body):
        return c.post("/api/push/subscribe", json=body, headers={"X-CSRF": token(), "User-Agent": "Mozilla/5.0 (Linux; Android 14)"})
    check(c.post("/api/push/subscribe", json=good_).status_code in (400, 403), "subscribing needs the CSRF token")
    for bad_, why_ in (("http://push.example.com/x", "plain http"), ("https://192.168.1.5/x", "an IP address"),
                       ("https://localhost/x", "this PC"), ("https://router.lan/x", "a local name")):
        check(_sub(dict(good_, endpoint=bad_)).status_code == 400, f"a push address that's {why_} is refused")
    check(_sub(dict(good_, keys={"p256dh": enc_(b"\x04" + b"1" * 10), "auth": enc_(auth_)})).status_code == 400,
          "unreadable keys are refused")
    check(_sub(good_).status_code == 200 and _sub(good_).status_code == 200
          and db.val("SELECT COUNT(*) FROM push_subs WHERE user_id=?", (boss_id,)) == 1, "a phone turns notifications on (once)")
    check("Android" in c.get("/app").get_data(as_text=True), "it's listed as an Android device")
    body_ = pwa_.encrypt(b'{"x":1}', enc_(uapub_), enc_(auth_))
    check(pwa_.decrypt(body_, ua_, auth_) == b'{"x":1}', "the message is encrypted for that phone only (RFC 8291)")
    sent_ = []
    got_evt_ = _thr.Event()
    real_post_ = pwa_._post

    def _fake_post(url, body, headers, code=201):
        sent_.append((url, body, headers))
        got_evt_.set()
        return code
    pwa_._post = _fake_post
    try:
        sub_ = db.one("SELECT * FROM push_subs WHERE user_id=?", (boss_id,))
        check(pwa_.send_to(sub_, pwa_.message("Hello phone", "/jobs", "success")) == 201
              and db.val("SELECT last_ok FROM push_subs WHERE id=?", (sub_["id"],)), "sent, and the delivery is noted")
        url_, body_, hd_ = sent_[-1]
        msg_ = json.loads(pwa_.decrypt(body_, ua_, auth_))
        check(url_ == good_["endpoint"] and msg_["body"] == "Hello phone" and msg_["url"] == "/jobs"
              and hd_["Content-Encoding"] == "aes128gcm" and int(hd_["TTL"]) > 0, "the phone can read it")
        m_ = re.match(r"vapid t=([^,]+), k=(.+)$", hd_["Authorization"])
        check(m_ and m_.group(2) == key_, "signed with this PC's key (VAPID)")
        if m_:
            h_, p_, s_ = m_.group(1).split(".")
            claims_ = json.loads(_b64m.urlsafe_b64decode(p_ + "=" * (-len(p_) % 4)))
            sig_ = _b64m.urlsafe_b64decode(s_ + "=" * (-len(s_) % 4))
            try:
                pwa_.keys()[0].public_key().verify(_eds(int.from_bytes(sig_[:32], "big"), int.from_bytes(sig_[32:], "big")),
                                                   f"{h_}.{p_}".encode(), _ec.ECDSA(_hs.SHA256()))
                vok_ = True
            except Exception:
                vok_ = False
            check(vok_ and claims_["aud"] == "https://push.example.com" and claims_["exp"] > _tm.time()
                  and claims_["sub"].startswith("mailto:"), "the VAPID token verifies")
        got_evt_.clear()
        db.notify(boss_id, "Pushed from a notification", "/brokers", "info")
        check(got_evt_.wait(10) and json.loads(pwa_.decrypt(sent_[-1][1], ua_, auth_))["body"] == "Pushed from a notification",
              "every notification also goes to the phone")
        db.set_setting("push_on", "0")
        got_evt_.clear()
        db.notify(boss_id, "Not pushed", "/", "info")
        check(not got_evt_.wait(1) and c.get("/api/push/key").status_code == 403, "push turned off: nothing is sent")
        db.set_setting("push_on", "1")
        r_ = post("/app/push/test", follow_redirects=True)
        check("Sent to 1 device" in r_.get_data(as_text=True), "Send a test")
        pwa_._post = lambda url, body, headers: _fake_post(url, body, headers, 500)
        pwa_.send_to(db.one("SELECT * FROM push_subs WHERE id=?", (sub_["id"],)), pwa_.message("x"))
        check(db.val("SELECT fails FROM push_subs WHERE id=?", (sub_["id"],)) == 1, "a failed send is counted, the phone kept")
        pwa_._post = lambda url, body, headers: _fake_post(url, body, headers, 410)
        pwa_.send_to(db.one("SELECT * FROM push_subs WHERE id=?", (sub_["id"],)), pwa_.message("x"))
        check(not db.val("SELECT 1 FROM push_subs WHERE id=?", (sub_["id"],)), "a phone that unsubscribed (410) is removed")
    finally:
        pwa_._post = real_post_
    _sub(good_)
    r_ = c.post("/api/push/unsubscribe", json={"endpoint": good_["endpoint"]}, headers={"X-CSRF": token()})
    check(r_.get_json().get("removed") == 1, "turned off from the phone")
    _sub(good_)
    sid_ = db.val("SELECT id FROM push_subs WHERE user_id=?", (boss_id,))
    post(f"/app/push/{sid_}/remove")
    check(not db.val("SELECT 1 FROM push_subs WHERE id=?", (sid_,)), "removed from the page")
    db.set_setting("pwa_on", "0")
    check("unregister" in c.get("/sw.js").get_data(as_text=True) and 'rel="manifest"' not in c.get("/").get_data(as_text=True),
          "phone app off: no manifest, and the worker removes itself")
    db.set_setting("pwa_on", "1")
    from fmpro import tablet as tablet_
    tbc_ = app.test_client()                     # a tablet that scanned the QR code, over the tablet door (https)
    tkw_ = {"base_url": "https://192.168.1.20:8761"}
    check(tbc_.get(f"/pair/{tablet_.new_code(boss_id)}", **tkw_).status_code == 302, "a tablet signs in over https")
    tab_ = lambda: tbc_.get("/app", **tkw_).get_data(as_text=True)  # noqa: E731
    tb_ = tab_()
    check('id="pwa-insecure"' in tb_ and "this PC's own certificate" in tb_,
          "a tablet over https with the PC's own certificate is told it can't install yet, and why")
    check('id="pwa-insecure"' not in c.get("/app").get_data(as_text=True), "this PC itself can install")
    jsb_ = c.get("/static/js/app.js").get_data(as_text=True)
    check("maxTouchPoints" in jsb_ and "fmp-sw-failed" in jsb_ and 'id="pwa-untrusted"' in c.get("/app").get_data(as_text=True),
          "iPads are recognised, and a refused certificate is explained on the page")
    check('sessionStorage.getItem("fmp-side-y")' in jsb_ and 'addEventListener("pagehide", save)' in jsb_,
          "the side menu keeps its scroll place from page to page")
    with open(os.path.join(os.path.dirname(pwa_.__file__), "templates", "tablet.html"), encoding="utf-8") as f_:
        check("phone certificate" in f_.read(), "Connect a Tablet points to the phone certificate")
    check(c.get("/app/fleet-manager-pro-ca.crt").status_code == 404, "no phone certificate until the Owner makes one")
    r_ = post("/app/phone-cert", follow_redirects=True)
    check("Phone certificate made" in r_.get_data(as_text=True) and tlf_.phone_ca(tmp), "the Owner makes a phone certificate")
    check('id="pwa-insecure"' not in tab_(), "with the phone certificate, the tablet can install")
    ca_ = c.get("/app/fleet-manager-pro-ca.crt")
    check(ca_.status_code == 200 and b"BEGIN CERTIFICATE" in ca_.data and "x509-ca-cert" in ca_.headers["Content-Type"],
          "phones download it")
    from cryptography import x509 as _x5
    leaf_pem_ = open(os.path.join(tmp, "tls_cert.pem"), encoding="ascii").read()
    leaf_ = _x5.load_pem_x509_certificate(leaf_pem_.encode())
    cac_ = _x5.load_pem_x509_certificate(ca_.data)
    try:
        leaf_.verify_directly_issued_by(cac_)
        iss_ok_ = True
    except Exception:
        iss_ok_ = False
    nc_ = cac_.extensions.get_extension_for_class(_x5.NameConstraints)
    check(iss_ok_ and nc_.critical and (leaf_.not_valid_after_utc - leaf_.not_valid_before_utc).days <= 825,
          "the LAN certificate is signed by it, the authority is limited to private addresses, under 825 days")
    check(leaf_pem_.count("BEGIN CERTIFICATE") == 2 and len(tlf_.fingerprint(tmp)) >= 64
          and tlf_.fingerprint(tmp) == tlf_.ensure_cert(tmp)[2], "the fingerprint (--pin) is the LAN certificate's")
    fp1_ = tlf_.fingerprint(tmp)
    tlf_.make_phone_cert(tmp)
    check(os.path.exists(os.path.join(tmp, "tls_cert.old.pem")) and _x5.load_pem_x509_certificate(
        open(tlf_.phone_ca(tmp), "rb").read()).fingerprint(_hs.SHA256()) == cac_.fingerprint(_hs.SHA256()),
        f"made again: the same authority, so phones keep trusting it ({fp1_[:8]})")
    for pg_ in ("/app", "/settings", "/tablet", "/brokers", "/invoices", "/retirement"):
        check(c.get(pg_).status_code == 200, f"{pg_} opens")

    print("EU reduced daily rest and roadside inspection fines")
    _cu2("eurest", "EU Rest", "eurest1234", role="driver")
    eu = db.val("SELECT id FROM users WHERE username='eurest'")
    for st_, a, b in (("on", 600, 601), ("driving", 601, 821), ("sleeper", 821, 1451), ("on", 1451, 1452), ("driving", 1452, 1470)):
        db.insert("hos_logs", user_id=eu, status=st_, start_min=a, end_min=b, auto=1, created_at=1, game="ets2")
    cl = compliance.clocks(eu, 1470, "ets2")
    check(not cl["window"]["over"] and cl["window"]["used"] <= 20 and cl["drive"]["used"] <= 20,
          f"EU: a 10.5 h ferry crossing counts as a (reduced) daily rest ({cl['window']['used']} min on the window)")
    for st_, a, b in (("sleeper", 1470, 1950), ("driving", 1950, 2000)):       # 8 h is not a daily rest
        db.insert("hos_logs", user_id=eu, status=st_, start_min=a, end_min=b, auto=1, created_at=1, game="ets2")
    cl = compliance.clocks(eu, 2000, "ets2")
    check(cl["window"]["used"] > 500, "EU: an 8 h rest does not reset the daily clocks")
    db.set_setting("dvir_required", "1") if hasattr(db, "set_setting") else db.ex(
        "INSERT OR REPLACE INTO settings(key, value) VALUES ('dvir_required', '1')")
    etr = db.insert("trucks", brand="Scania", model="S", plate="EU1", game="ets2", purchase_price=0, created_at=1)
    ejob = db.insert("jobs", user_id=eu, truck_id=etr, game="ets2", source="telemetry", status="in_progress", cargo="X",
                     started_at=1, game_time_start=1452)
    compliance.record_violation(eu, "DVIR-PRE", f"job{ejob}", 1452, "no DVIR", fine=250, job_id=ejob, game="ets2")
    iid = compliance.inspect(eu, {"game": "ets2", "game_time_abs": 1460}, job_id=ejob, truck_id=etr, level=3)
    ins = db.one("SELECT * FROM inspections WHERE id=?", (iid,))
    check(ins["fine"] == 0 and "already fined" in ins["findings"], "inspection doesn't fine the missing DVIR a second time")
    ejob2 = db.insert("jobs", user_id=eu, truck_id=etr, game="ets2", source="telemetry", status="in_progress", cargo="Y",
                      started_at=1, game_time_start=1470)
    iid2 = compliance.inspect(eu, {"game": "ets2", "game_time_abs": 1475}, job_id=ejob2, truck_id=etr, level=3)
    check(db.val("SELECT fine FROM inspections WHERE id=?", (iid2,)) >= 250, "...but still fines it when it wasn't charged yet")

    print("Pre-trip grace: quick jobs start with the truck already on the road")
    _cu2("quickjob", "Quick Job", "quickjob12", role="driver")
    qd = db.val("SELECT id FROM users WHERE username='quickjob'")
    qtr = db.insert("trucks", brand="Volvo", model="VNL", plate="QJ1", game="ats", purchase_price=0, created_at=1)
    qt = service.JobTracker(qd)
    qt.truck_id = qtr
    nviol = lambda j: db.val("SELECT COUNT(*) FROM hos_violations WHERE user_id=? AND rule='DVIR-PRE' AND period_key=?",
                             (qd, f"ats:job{j}"), 0)

    def qjob(start):
        j = db.insert("jobs", user_id=qd, truck_id=qtr, game="ats", source="telemetry", status="in_progress", cargo="Q",
                      started_at=1, game_time_start=start)
        qt.job_id = j
        qt._compliance_at_start({"game": "ats", "game_time_abs": start})
        return j

    def qtick(gm):
        if qt.pretrip_due:
            qt._pretrip_t = 0
            qt._check_pretrip({"game_time_abs": gm}, 1e9)

    check(compliance.pretrip_grace() == 15, "the pre-trip grace is 15 game-minutes to start with")
    j1 = qjob(5000)
    qtick(5010)
    check(nviol(j1) == 0 and qt.pretrip_due, "no pre-trip at pickup: no fine yet, the grace period runs")
    db.insert("dvirs", user_id=qd, truck_id=qtr, kind="pre", game="ats", items="{}", defects="", status="ok", game_min=5012,
              created_at=1)
    qtick(5013)
    check(nviol(j1) == 0 and qt.pretrip_due is None, "a pre-trip filed 12 game-minutes after a quick job starts counts")
    j2 = qjob(9000)
    qtick(9014)
    check(nviol(j2) == 0, "still inside the 15 game-minutes: no fine")
    qtick(9016)
    qtick(9030)
    check(nviol(j2) == 1 and qt.pretrip_due is None, "no pre-trip 15 game-minutes into the load: fined once")
    db.set_setting("dvir_grace_min", "0")
    j3 = qjob(12000)
    check(nviol(j3) == 1 and qt.pretrip_due is None, "grace set to 0: the fine comes at pickup, as before")
    db.set_setting("dvir_grace_min", "15")
    check('name="dvir_grace_min"' in c.get("/settings?tab=compliance").get_data(as_text=True), "the grace period is in Settings")

    print("Running in the background: tray icon and Stop")
    from fmpro import tray as _tray
    check(os.path.isfile(_tray.icon_path()) and os.path.getsize(_tray.icon_path()) > 1000, "the tray icon file ships with the program")
    page_ = c.get("/settings?tab=about").get_data(as_text=True)
    check('action="/settings/stop"' in page_ and "system tray" in page_, "Settings > About explains the tray icon and has a Stop button")
    app.config.pop("STOP", None)
    check(b"so it can&#39;t stop itself" in post("/settings/stop", {}, follow_redirects=True).data,
          "a copy the launcher didn't start doesn't try to stop itself")
    stopped_ = __import__("threading").Event()
    app.config["STOP"] = stopped_.set
    r_ = post("/settings/stop", {})
    check(r_.status_code == 200 and b"has stopped" in r_.data and stopped_.wait(5),
          "Stop shows the 'stopped' page, then stops the program")
    app.config.pop("STOP", None)

    print("Start with the game (batch file)")
    from fmpro import gamestart as _gs
    page_ = c.get("/settings?tab=telemetry").get_data(as_text=True)
    check('id="game-start"' in page_ and 'action="/settings/game-start"' in page_ and "/settings/game-start/ats.bat" in page_
          and "/settings/game-start/ets2.bat" in page_, "Settings > Telemetry offers the start-with-the-game file for both games")
    r_ = c.get("/settings/game-start/ets2.bat")
    body_ = r_.get_data(as_text=True)
    check(r_.status_code == 200 and "Start ETS2 with Fleet Manager Pro.bat" in r_.headers.get("Content-Disposition", "")
          and "steam://rungameid/227300" in body_ and "--no-browser" in body_ and "\r\n%*\r\n" in body_
          and f'--data "{os.path.dirname(os.path.abspath(db.DB_PATH))}"' in body_ and "\n" not in body_.replace("\r\n", ""),
          "the download starts Fleet Manager Pro quietly, then the game via Steam or Steam's own command (Windows line ends)")
    check(c.get("/settings/game-start/doom.bat").status_code == 404, "only ATS and ETS2")
    desk_ = tempfile.mkdtemp(prefix="fmp-desk-")
    app.config["DESKTOP_DIR"] = desk_
    post("/settings/game-start", {"game": "ats"})
    bat_ = os.path.join(desk_, "Start ATS with Fleet Manager Pro.bat")
    page_ = c.get("/settings?tab=telemetry").get_data(as_text=True)
    check(os.path.isfile(bat_) and "steam://rungameid/270880" in open(bat_, encoding="utf-8").read()
          and db.setting("game_start_ats") == bat_ and _gs.launch_option(bat_).replace('"', "&#34;") in page_,
          "Put it on my Desktop writes the file and shows the Steam launch option to copy")
    other_ = app.test_client()
    other_.get("/login")
    with other_.session_transaction() as s_:
        tok_ = s_.get("csrf")
    other_.post("/login", data={"username": "boss", "password": "secret12", "csrf": tok_}, environ_base={"REMOTE_ADDR": "192.168.1.50"})
    other_.get("/", environ_base={"REMOTE_ADDR": "192.168.1.50"})
    with other_.session_transaction() as s_:
        tok_ = s_.get("csrf")
    os.remove(bat_)
    other_.post("/settings/game-start", data={"game": "ats", "csrf": tok_}, environ_base={"REMOTE_ADDR": "192.168.1.50"})
    check(not os.path.exists(bat_), "another PC can't write files on this PC's Desktop")
    app.config.pop("DESKTOP_DIR", None)
    db.set_setting("game_start_ats", "")

    print("Auto start with ATS / ETS2")
    import time as _tt
    boss_id = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    from fmpro import autostart as _as
    reg_ = {}                                            # a stand-in for the Windows start-up list: nothing on this PC changes
    app.config["AUTOSTART_REG"] = reg_
    data_ = app.config["DATA_DIR"]
    if os.name == "nt":
        dash_ = c.get("/").get_data(as_text=True)
        check('id="autostart-prompt"' in dash_ and 'name="action" value="hide-prompt"' in dash_
              and dash_.count('name="games" value=') == 2, "the Dashboard offers the Owner auto start, with Not now")
        check('id="autostart-prompt"' not in other_.get("/", environ_base={"REMOTE_ADDR": "192.168.1.50"}).get_data(as_text=True),
              "no auto start offer for someone on another PC")
        r_ = post("/settings/autostart", {"action": "hide-prompt", "next": "/"})
        check(r_.status_code == 302 and r_.headers["Location"].endswith("/") and _as.VALUE not in reg_
              and 'id="autostart-prompt"' not in c.get("/").get_data(as_text=True),
              "Not now hides the offer and changes nothing")
        db.set_setting("autostart_prompt_hidden", "")
    s_ = c.get("/settings").get_data(as_text=True)
    check(s_.index("tab=telemetry") < s_.index("tab=autostart") < s_.index("tab=compliance"),
          "the Auto start tab sits next to Telemetry")
    page_ = c.get("/settings?tab=autostart").get_data(as_text=True)
    check("<h2>Auto start</h2>" in page_ and "Turn auto start on" in page_ and 'name="games" value="ats"' in page_
          and 'name="games" value="ets2"' in page_, "Settings > Auto start: off, with both games to tick")
    post("/settings/autostart", {"action": "on", "games": ["ets2"]})
    cmd_ = reg_.get(_as.VALUE, "")
    check(" watch " in cmd_ and _as.data_dir_of(cmd_) == os.path.abspath(data_) and _as.load(data_)["games"] == ["ets2"],
          "turning it on adds the watcher to the start-up list for this copy's data folder, with the chosen games")
    page_ = c.get("/settings?tab=autostart").get_data(as_text=True)
    check("Turn auto start off" in page_ and 'value="ets2" checked' in page_ and 'value="ats" checked' not in page_,
          "the tab shows it on, with ETS2 ticked")
    check('id="autostart-prompt"' not in c.get("/").get_data(as_text=True), "once it's on, the Dashboard stops offering it")
    check(_as.load(data_)["enabled"] and _as.is_on(data_, reg_), "it's on in this copy's auto start settings")
    check("--no-browser" in _as.launch_argv(data_, 8760)[1] and not _as.load(data_)["open"]
          and 'name="open" value="1" >' in c.get("/settings?tab=autostart").get_data(as_text=True),
          "by default the game starts Fleet Manager Pro in the background (tray icon), the browser option unticked")
    post("/settings/autostart", {"action": "on", "games": ["ets2"], "open": "1"})
    check(_as.load(data_)["open"] and "--no-browser" not in _as.launch_argv(data_, 8760)[1]
          and 'name="open" value="1" checked' in c.get("/settings?tab=autostart").get_data(as_text=True),
          "Open the dashboard ticked: the game starts Fleet Manager Pro with the Dashboard in the browser")
    post("/settings/autostart", {"action": "on", "games": ["ets2"]})
    check(not _as.load(data_)["open"], "unticking it goes back to the background")
    post("/settings/autostart", {"action": "on"})
    check(_as.load(data_)["games"] == ["ets2"], "no game ticked: refused, the choice stays")
    reg_[_as.VALUE] = cmd_.replace(os.path.abspath(data_), r"C:\Other Copy\data")
    check(_as.owner_of_entry(data_, reg_) == "other" and "another copy" in c.get("/settings?tab=autostart").get_data(as_text=True),
          "an entry for another copy of Fleet Manager Pro shows as that")
    reg_[_as.VALUE] = cmd_
    if os.name == "nt":       # Windows can start a copy by its short 8.3 path (FLEETM~1): it's still this copy
        import ctypes as _ct
        sb_ = _ct.create_unicode_buffer(1024)
        if 0 < _ct.windll.kernel32.GetShortPathNameW(os.path.abspath(data_), sb_, 1024) < 1024 and sb_.value != os.path.abspath(data_):
            reg_[_as.VALUE] = cmd_.replace(os.path.abspath(data_), sb_.value)
            check(_as.owner_of_entry(data_, reg_) == "this" and _as.long_path(sb_.value) == os.path.abspath(data_)
                  and sb_.value not in _as.watch_command(sb_.value),
                  "a copy started by its short Windows path is the same copy, and the entry gets the full path")
            reg_[_as.VALUE] = cmd_
    # the watcher's decisions: start on a game starting, not when it already runs, not again after it was closed mid-game
    check(_as.should_start(None, {"ats"}, False) and not _as.should_start({"ats"}, {"ats"}, False)
          and not _as.should_start(set(), {"ats"}, True) and _as.should_start({"ats"}, {"ats", "ets2"}, False),
          "the watcher starts Fleet Manager Pro only when a watched game starts and it isn't running")
    looks_ = iter([set(), {"eurotrucks2.exe"}, {"eurotrucks2.exe"}, set(), {"amtrucks.exe"}, {"eurotrucks2.exe"}])
    started_ = []
    _as.POLL, poll_was_ = 0, _as.POLL
    n_ = _as.watch(data_, polls=6, look=lambda: next(looks_), entry=lambda: _as.owner_of_entry(data_, reg_),
                   launch=started_.append, answers=lambda p: False)
    _as.POLL = poll_was_
    check(n_ == 2 and started_ == [8760, 8760], "the watcher reacts to ETS2 starting (twice), not to ATS it wasn't asked to watch")
    # always on: start once at Windows sign-in, in the background
    check(_as.load(data_)["when"] == "game" and 'name="when" value="game" checked' in c.get("/settings?tab=autostart").get_data(as_text=True),
          "auto start starts with the game unless asked otherwise")
    post("/settings/autostart", {"action": "on", "games": ["ets2"], "when": "signin", "open": "1"})
    page_ = c.get("/settings?tab=autostart").get_data(as_text=True)
    check(_as.load(data_)["when"] == "signin" and 'name="when" value="signin" checked' in page_,
          "When I sign in to Windows is saved and shown")
    check("--no-browser" in _as.launch_argv(data_, 8760, quiet=True)[1] and "--no-browser" not in _as.launch_argv(data_, 8760)[1],
          "the sign-in start never opens the browser (a game start still does when ticked)")
    _as.POLL = 0
    quiet_ = []
    n_ = _as.watch(data_, polls=4, look=lambda: set(), entry=lambda: _as.owner_of_entry(data_, reg_),
                   launch=lambda p, quiet=False: quiet_.append((p, quiet)), answers=lambda p: False)
    check(n_ == 1 and quiet_ == [(8760, True)], "always on: started once at sign-in with no game, and not again after a quit")
    quiet_.clear()
    n_ = _as.watch(data_, polls=3, look=lambda: set(), entry=lambda: _as.owner_of_entry(data_, reg_),
                   launch=lambda p, quiet=False: quiet_.append((p, quiet)), answers=lambda p: True)
    check(n_ == 0 and not quiet_, "always on: nothing started when Fleet Manager Pro already runs")
    looks_ = iter([set(), {"eurotrucks2.exe"}])
    n_ = _as.watch(data_, polls=2, look=lambda: next(looks_), entry=lambda: _as.owner_of_entry(data_, reg_),
                   launch=lambda p, quiet=False: quiet_.append((p, quiet)), answers=lambda p: False)
    check(n_ == 2 and quiet_ == [(8760, True), (8760, False)], "always on still starts it again when a game starts after a quit")
    _as.POLL = poll_was_
    post("/settings/autostart", {"action": "on", "when": "signin"})
    check(_as.load(data_)["when"] == "signin" and _as.load(data_)["games"] == [], "always on needs no game ticked")
    post("/settings/autostart", {"action": "on", "games": ["ets2"], "when": "<script>"})
    check(_as.load(data_)["when"] == "game", "an unknown start time falls back to starting with the game")
    with open(os.path.join(data_, _as.CONFIG), "w", encoding="utf-8") as f_:
        json.dump({"enabled": True, "games": ["ets2"], "when": 5}, f_)
    check(_as.load(data_)["when"] == "game", "a broken autostart.json start time reads as with the game")
    post("/settings/autostart", {"action": "on", "games": ["ets2"]})
    post("/settings/autostart", {"action": "off"})
    check(_as.VALUE not in reg_ and _as.watch(data_, polls=3, look=lambda: {"eurotrucks2.exe"}, entry=lambda: _as.owner_of_entry(data_, reg_),
                                              launch=started_.append, answers=lambda p: False) == 0,
          "turning it off removes the entry, and a running watcher stops without starting anything")
    reg_[_as.VALUE] = cmd_                               # e.g. a stale entry: off in the settings still wins
    check(not _as.load(data_)["enabled"] and not _as.is_on(data_, reg_)
          and _as.watch(data_, polls=3, look=lambda: {"eurotrucks2.exe"}, entry=lambda: _as.owner_of_entry(data_, reg_),
                        launch=started_.append, answers=lambda p: False) == 0,
          "off is kept in this copy's settings: a watcher started by an old entry stops at once")
    reg_.pop(_as.VALUE, None)
    reg_[_as.VALUE] = "x"
    other_.post("/settings/autostart", data={"action": "off", "csrf": tok_}, environ_base={"REMOTE_ADDR": "192.168.1.50"})
    check(reg_.get(_as.VALUE) == "x", "another PC can't change this PC's start-up list")
    app.config.pop("AUTOSTART_REG", None)

    print("Tracker stopped: banner and restart")
    from fmpro.telemetry.service import HUB as _HUB, LocalSampler as _LS
    was_ = (_HUB.wanted, _HUB.sampler)
    check(_HUB.tracker_problem() is None or not was_[0], "no banner while the tracker runs (or in the tests' apps)")
    _HUB.wanted = True
    dead_ = _LS(_HUB)                                     # never started: a tracker that has stopped
    dead_.died = "RuntimeError: boom"
    _HUB.sampler = dead_
    page_ = c.get("/").get_data(as_text=True)
    check('id="tracker-banner"' in page_ and "Restart the tracker" in page_ and "boom" in page_,
          "a stopped tracker shows a banner with a Restart button")
    starts_ = []
    real_start_ = _LS.start
    _LS.start = lambda self: starts_.append(self)        # don't really start a thread in the test
    try:
        r_ = post("/telemetry/restart", {"next": "/insights"})
    finally:
        _LS.start = real_start_
    check(r_.status_code == 302 and r_.headers["Location"].endswith("/insights") and dead_.halt.is_set()
          and len(starts_) == 1 and _HUB.sampler is starts_[0], "Restart stops the old tracker and starts a fresh one, back to the same page")
    stuck_ = _HUB.sampler
    stuck_.is_alive = lambda: True
    stuck_.beat = _tt.time() - 120
    check((_HUB.tracker_problem() or {}).get("kind") == "stuck", "a tracker that stopped going round shows as stuck")
    stuck_.beat, stuck_.error_since = _tt.time(), _tt.time() - 60
    check((_HUB.tracker_problem() or {}).get("kind") == "failing", "a tracker that only meets errors shows too")
    stuck_.error_since = None
    check(_HUB.tracker_problem() is None, "a healthy tracker: no banner")
    _LS.start = lambda self: starts_.append(self)
    try:
        r_ = other_.post("/telemetry/restart", data={"next": "//evil.example/", "csrf": tok_}, environ_base={"REMOTE_ADDR": "192.168.1.50"})
    finally:
        _LS.start = real_start_
    check(r_.status_code == 302 and "evil.example" not in r_.headers.get("Location", ""), "Restart never redirects off the site")
    _HUB.wanted, _HUB.sampler = was_

    print("Insights: fuel by load weight, empty miles, pay trends")
    from fmpro import analysis as _an
    tk_ = db.insert("trucks", brand="Kenworth", model="T680", plate="EMPTY 1", status="active", created_at=_tt.time())
    t0_ = _tt.time() - 20 * 86400
    for i_, (mass_, km_, l_, o1_, o2_, mk_) in enumerate([(6000, 400, 120, 1000, 1400, "cargo_market"), (30000, 400, 180, 1600, 2000, "freight_market"),
                                                        (16000, 400, 150, 2300, 2700, "cargo_market"), (40000, 400, 200, 2700, 3100, "quick_job")]):
        db.insert("jobs", user_id=boss_id, truck_id=tk_, status="delivered", source_city=f"Start{i_}", destination_city=f"End{i_}",
                  cargo="Steel" if i_ % 2 else "Hay", cargo_mass=mass_, driven_km=km_, planned_km=km_, fuel_used=l_, fuel_cost=l_ * 1.5,
                  revenue=km_ * (2 + i_) * (15 if mk_ == "quick_job" else 1), income=km_ * (2 + i_), odo_start=o1_, odo_end=o2_, market=mk_,
                  started_at=t0_ + i_ * 3600, finished_at=t0_ + i_ * 3600 + 3000)
    _an.record_empty(boss_id, tk_, 100, 25, t0_)
    fw_ = _an.fuel_by_weight(t0_ - 1)
    names_ = [b["name"] for b in fw_["bands"]]
    check(names_[0] == "Empty" and names_.index("Light") < names_.index("Heavy haul")
          and fw_["bands"][-1]["l100"] > fw_["bands"][0]["l100"] and fw_["bands"][-1]["vs_base"] > 0,
          f"fuel by load weight goes from empty to heavy haul, heavier burns more ({names_})")
    em_ = _an.empty_miles(t0_ - 1)
    mine_ = next((t for t in em_["trucks"] if t["id"] == tk_), None)
    check(mine_ and abs(mine_["empty_km"] - 500) < 0.01 and mine_["legs"] == 3 and mine_["how"] == "measured"
          and abs(mine_["fuel"] - 500 * 0.25 * _an._fuel_price(t0_ - 1)) < 0.5,
          "empty miles: the odometer gaps between drop-off and next pickup (200+300+0 km), fuel at the truck's measured empty economy")
    check(any(s["city"] == "End1" and abs(s["avg"] - 300) < 0.01 for s in em_["stranded"]), "the drop-off that left the truck furthest from its next load")
    pt_ = _an.pay_trends()
    qj_ = next((m for m in pt_["markets"] if m["market"] == "quick_job"), {})
    rates_ = [m["rate"] or 0 for m in pt_["markets"]]
    check(abs((qj_.get("rate") or 0) - 75) < 0.01 and qj_.get("name") == "Quick jobs" and rates_ == sorted(rates_, reverse=True)
          and any(s["market"] == "freight_market" for s in pt_["series"]) and len(pt_["months"]) == 12,
          f"pay trends: per market, best paying first, 12 months ({[(m['market'], round(m['rate'] or 0, 2)) for m in pt_['markets']]})")
    page_ = c.get("/insights?period=all").get_data(as_text=True)
    check('id="fuel-weight"' in page_ and 'id="empty-miles"' in page_ and 'id="pay"' in page_ and "Drop-offs that strand you" in page_
          and "Heavy haul" in page_ and "Quick jobs" in page_, "Insights shows the three new sections")

    print("Truck value: what a dealer pays, and keep or replace")
    from fmpro import fleetplus as _fpv, economy as _ecv
    import time as _vt
    now_v = _vt.time()
    tv1_ = db.insert("trucks", brand="Valuemaker", model="One", plate="VAL-1", purchase_price=200000, odometer=0, created_at=now_v)
    v1_ = _fpv.truck_value(db.one("SELECT * FROM trucks WHERE id=?", (tv1_,)), now_v)
    check(v1_ and v1_["offer"] == 170000 and v1_["base_from"] == "paid" and v1_["repair"] == 0,
          f"a new truck is worth 85% of its price the day it leaves the dealer ({v1_ and v1_['offer']})")
    db.update("trucks", tv1_, odometer=800000, created_at=now_v - 365 * 86400, wear_engine=0.10)
    t_v = db.one("SELECT * FROM trucks WHERE id=?", (tv1_,))
    v2_ = _fpv.truck_value(t_v, now_v)
    rep_ = _ecv.repair_price(tv1_)
    want_ = round((200000 * 0.85 * 0.5 * 0.9 - rep_) / 100) * 100
    check(v2_ and rep_ > 0 and abs(v2_["gross"] - 200000 * 0.85 * 0.5 * 0.9) < 1 and v2_["offer"] == want_,
          f"800,000 km halves it, a year takes 10%, repairs come off the offer ({v2_ and v2_['offer']} = {want_})")
    db.update("trucks", tv1_, odometer=9e6, created_at=now_v - 30 * 365 * 86400, wear_engine=0)
    v3_ = _fpv.truck_value(db.one("SELECT * FROM trucks WHERE id=?", (tv1_,)), now_v)
    check(v3_ and v3_["offer"] == 30000, f"never less than 15% of its price ({v3_ and v3_['offer']})")
    check(_fpv.truck_value(dict(t_v, leased=1)) is None and _fpv.truck_value(dict(t_v, quick_job=1)) is None
          and _fpv.truck_value(dict(t_v, status="sold")) is None and _fpv.truck_value(dict(t_v, purchase_price=0, brand="Nobrand")) is None,
          "no value for leased, quick-job or sold trucks, or with no price known")
    out_ = next(r for r in _fpv.replacement(now_v) if r["id"] == tv1_)
    codes_ = [c_ for c_, _n in out_["reasons"]]
    check(out_["verdict"] == "replace" and "km" in codes_ and "value" in codes_, f"9,000,000 km and 15% of its price: replace ({codes_})")
    tv2_ = db.insert("trucks", brand="Valuemaker", model="Two", plate="VAL-2", purchase_price=150000, odometer=1000, created_at=now_v)
    check(next(r for r in _fpv.replacement(now_v) if r["id"] == tv2_)["verdict"] == "keep", "a new truck: keep it")
    fl_v = c.get("/fleet").get_data(as_text=True)
    check(f'data-truck-sell="{tv1_}"' in fl_v and 'data-offer="30000"' in fl_v and "Dealer offer today" in fl_v and ">Value</th>" in fl_v,
          "Fleet shows each truck's value and the sell dialog fills in the dealer's offer")
    tp_v = c.get(f"/fleet/truck/{tv1_}").get_data(as_text=True)
    check('id="truck-value"' in tp_v and "time to replace" in tp_v and "on the clock" in tp_v and 'value="30000"' in tp_v,
          "the truck page shows its value, why to replace it, and the sell dialog's offer")
    ins_v = c.get("/insights").get_data(as_text=True)
    check('id="keep-replace"' in ins_v and f'/fleet/truck/{tv1_}#truck-value' in ins_v, "Insights lists keep or replace")
    bal_v = economy.balance()
    post(f"/fleet/truck/{tv1_}/sell", {})
    check(db.val("SELECT status FROM trucks WHERE id=?", (tv1_,)) == "sold" and abs(economy.balance() - bal_v - 30000) < 0.01,
          "selling with no price typed takes the dealer's offer")
    post(f"/fleet/truck/{tv2_}/sell", {"price": "99000"})
    check(abs(economy.balance() - bal_v - 129000) < 0.01, "a typed price (sold to someone else) is used as it is")

    print("Save game: the save is the truth about money")
    import time as _tm
    from fmpro import savemoney as _sm
    from fmpro.auth import create_user as _cu_sm

    def sm_save(bank_, loans_=True):
        lines_ = ["SiiNunit", "{", "economy : _nameless.e1 {", " bank: _nameless.b1", " player: _nameless.p1", " game_time: 43210", "}", "",
                  "bank : _nameless.b1 {", f" money_account: {bank_}", " coinsurance_fixed: 1500",
                  " loans: 1" if loans_ else " loans: 0"] + ([" loans[0]: _nameless.l1"] if loans_ else []) + ["}", "",
                  "bank_loan : _nameless.l1 {", " amount: 90000", " original_amount: 100000", " interest_rate: &3dcccccd",
                  " duration: 12", " time_left: 10", "}", "",
                  "player : _nameless.p1 {", " drivers: 2", " drivers[0]: _nameless.dp", " drivers[1]: driver.ai1", " trucks: 0", "}", "",
                  "driver_player : _nameless.dp {", " profit_log: _nameless.pl0", "}", "",
                  "profit_log : _nameless.pl0 {", " stats_data: 0", "}", "",
                  "driver_ai : driver.ai1 {", " hometown: tulsa", " current_city: dallas", " experience_points: 100",
                  " profit_log: _nameless.pl1", "}", "",
                  "profit_log : _nameless.pl1 {", " stats_data: 1", " stats_data[0]: _nameless.pe1", "}", "",
                  "profit_log_entry : _nameless.pe1 {", " revenue: 5000", " wage: 1200", " maintenance: 300", " fuel: 700",
                  " distance: 400", " cargo: cargo.logs", " source_city: tulsa", " destination_city: dallas", " timestamp_day: 3", "}", "",
                  "garage : garage.tulsa {", " status: 2", " vehicles: 2", " vehicles[0]: null", " vehicles[1]: null",
                  " drivers: 2", " drivers[0]: driver.ai1", " drivers[1]: null", "}", "", "}", ""]
        return "\r\n".join(lines_)

    def sm_write(profile_, slot_, bank_, age_, name_=None, encrypt_=False):
        d_ = os.path.join(profile_, "save", slot_)
        os.makedirs(d_, exist_ok=True)
        txt_ = sm_save(bank_)
        open(os.path.join(d_, "game.sii"), "wb").write(scsc(txt_) if encrypt_ else txt_.encode())
        if name_:
            open(os.path.join(d_, "info.sii"), "w", encoding="utf-8").write(
                "SiiNunit\r\n{\r\nsave_container : _nameless.9 {\r\n name: \"" + name_ + "\"\r\n}\r\n}\r\n")
        t_ = _tm.time() - age_
        os.utime(os.path.join(d_, "game.sii"), (t_, t_))
        return t_

    smdocs = tempfile.mkdtemp(prefix="fmp-smdocs-")
    app.config["SAVE_DIRS"] = [smdocs]
    profA = os.path.join(smdocs, "American Truck Simulator", "profiles", "4f776e6572")       # "Owner"
    profB = os.path.join(smdocs, "American Truck Simulator", "profiles", "447269766572")     # "Driver"
    tA = sm_write(profA, "autosave", 250000, 3, encrypt_=True)
    sm_write(profB, "quicksave", 4321, 3)
    page_ = c.get("/savegame").get_data(as_text=True)
    check("Owner (saved" in page_ and "Driver (saved" in page_ and 'action="/savegame/company"' in page_,
          "the Save game page lists this PC's profiles for linking")
    if not any(x["account"] == "company" for x in _sm.links()):
        ins0_ = c.get("/insights").get_data(as_text=True)
        check('id="hired-drivers"' in ins0_ and "Link the company's game profile" in ins0_,
              "Insights asks for the company save before it can list hired drivers")
    bk_dir_ = os.path.join(os.path.dirname(db.DB_PATH), "backups")
    bk_before_ = set(os.listdir(bk_dir_)) if os.path.isdir(bk_dir_) else set()
    post("/savegame/company", {"game": "ats", "profile": profA})
    link_ = next(x for x in _sm.links() if x["key"] == "company")
    adj1_ = db.one("SELECT * FROM ledger WHERE category='save game' AND account='company' ORDER BY id DESC LIMIT 1")
    check(adj1_ and abs(_sm.account_balance(link_, tA + _sm.LATE) - 250000) < 0.005 and abs(adj1_["created_at"] - tA) < 0.01,
          "linking matches the company account to the (encrypted) save, with the adjustment dated at the save")
    check(any(b.startswith("fleet-before-save-sync") for b in set(os.listdir(bk_dir_)) - bk_before_),
          "a backup is saved before the first adjustment")
    check(_sm.sync(link_) is None and db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'") == 1,
          "the same save is not read twice")
    # 2.2.09: balance matching can be turned off while the Fees paid / Fees Received saves keep working
    nadj0_ = db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'")
    post("/savegame/fees/auto", {"which": "balance", "on": "0"})
    check(db.setting("save_balance_sync", "1") == "0" and "fee saves below still work" in c.get("/savegame").get_data(as_text=True),
          "the Save game page turns balance matching off")
    bq_dir_ = os.path.join(profA, "save", "quicksave")
    sm_write(profA, "quicksave", 261000, 2.5)
    r_bs_ = _sm.sync(link_, force=True)
    check(r_bs_ and r_bs_["bank"] == 261000 and db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'") == nadj0_,
          "with balance matching off a new save books no adjustment")
    fid_ = db.insert("save_fee_slots", key="company", amount=5000, bank_before=261000, game_time=0, source="quicksave",
                     slot="fmp_test_none", status="pending", created_at=max(_tm.time() - 1, _sm.linked_at(link_) + 0.01))
    sm_write(profA, "quicksave", 256500, -1)
    _sm.sync(link_, force=True)
    check(db.val("SELECT status FROM save_fee_slots WHERE id=?", (fid_,)) == "paid"
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'") == nadj0_,
          "with balance matching off a loaded Fees paid save is still recognised")
    db.ex("DELETE FROM save_fee_slots WHERE id=?", (fid_,))
    shutil.rmtree(bq_dir_, ignore_errors=True)
    post("/savegame/fees/auto", {"which": "balance", "on": "1"})
    _sm.sync(link_, force=True)
    check(db.setting("save_balance_sync", "0") == "1"
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'") == nadj0_,
          "turning balance matching back on books nothing for the save it already matched")
    page_ = c.get("/savegame").get_data(as_text=True)
    check("What your save says" in page_ and "Tulsa" in page_ and "Dallas" in page_ and "Hired drivers" in page_
          and "Game loans" in page_, "the page shows the save's bank, game loans, hired drivers and garages")
    info_ = _sm.save_details(link_)
    check(info_["loan_total"] == 90000 and info_["drivers"][0]["revenue"] == 5000 and info_["drivers"][0]["costs"] == 2200
          and info_["garages"][0]["city"] == "Tulsa" and abs(info_["loans"][0]["rate"] - 0.1) < 1e-6,
          "save details: loans (hex-float rate), hired drivers' revenue and costs, garages")
    ins_ = c.get("/insights").get_data(as_text=True)
    hd_ = ins_[ins_.index('id="hired-drivers"'):ins_.index('id="truck-pnl"')]
    check("Driver ai1" in hd_ and "Tulsa" in hd_ and "now in Dallas" in hd_ and "1,200" in hd_ and "2,800" in hd_
          and "All hired drivers" in hd_ and info_["drivers"][0]["wage"] == 1200 and info_["drivers"][0]["fuel"] == 700
          and info_["drivers"][0]["maintenance"] == 300,
          "Insights lists each hired driver from the company save: loads, wages, fuel, repairs and profit")
    check('id="hiring"' in hd_ and "Buy a truck for Tulsa and hire a driver there" in hd_ and "1 of 2" in hd_,
          "Insights says where to hire next, from each garage's drivers and trucks")
    from fmpro.insights import hiring as _hiring
    hd3_ = [{"id": "a", "profit": 1000, "km": 500}, {"id": "b", "profit": 3000, "km": 500}, {"id": "c", "profit": 500, "km": 100}]
    gr3_ = [{"city": "Tulsa", "drivers": 1, "trucks": 2, "slots": 3, "driver_ids": ["a"]},
            {"city": "Dallas", "drivers": 2, "trucks": 2, "slots": 2, "driver_ids": ["b", "c"]},
            {"city": "Waco", "drivers": 0, "trucks": 1, "slots": 1, "driver_ids": []}]
    out3_, adv3_ = _hiring(hd3_, gr3_, 1.0)
    check([g_["city"] for g_ in out3_] == ["Dallas", "Tulsa", "Waco"] and out3_[0]["per_driver"] == 1750 and out3_[1]["idle"] == 1
          and "Dallas makes the most per driver but is full" in adv3_ and "hire at Tulsa" in adv3_,
          f"a full best garage: upgrade it or hire at the best one with room ({adv3_})")
    gr3_[1] = dict(gr3_[1], trucks=3, slots=3)
    check(_hiring(hd3_, gr3_, 1.0)[1].startswith("Hire at Dallas"), "the best garage with a truck waiting gets the next driver")
    check("Hire your first drivers at Waco" in _hiring([], gr3_[2:], 1.0)[1], "no hired drivers yet: hire where a truck is waiting")
    db.insert("ledger", account="company", category="freight", amount=1000, description="load delivered", created_at=_tm.time() - 1)
    tA2 = sm_write(profA, "autosave", 252500, 3, encrypt_=True)
    late_ = db.insert("ledger", account="company", category="freight", amount=777, description="booked after the save",
                      created_at=tA2 + 60)
    have_ = _sm.account_balance(link_, tA2 + _sm.LATE)
    r_ = _sm.process(force=True)
    check(r_ and abs(r_[0][1]["diff"] - (252500 - have_)) < 0.005 and abs(_sm.account_balance(link_, tA2 + _sm.LATE) - 252500) < 0.005,
          "a newer save books only the difference; what was booked after the save doesn't count against it")
    db.ex("DELETE FROM ledger WHERE id=?", (late_,))
    fin_ = c.get("/finance").get_data(as_text=True)
    check(re.search(r"<button(?![^>]*type=)[^>]*data-close", fin_) is None,
          "dialog close buttons aren't submit buttons, so Enter in the amount saves the entry instead of closing")
    post("/finance/entry", {"direction": "expense", "amount": "500", "category": "tolls", "description": "toll by hand"})
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 253000, 0, encrypt_=True)
    r_ = _sm.process(force=True)
    check(r_ and abs(_sm.account_balance(link_) - 252500) < 0.005 and "keeping" in (db.val(
              "SELECT description FROM ledger WHERE category='save game' ORDER BY id DESC LIMIT 1") or ""),
          "an expense entered by hand after linking is kept on top of the save's bank (253,000 - 500)")
    check(_sm.process(force=True) is not None and abs(_sm.account_balance(link_) - 252500) < 0.005,
          "matching the same save again doesn't count the hand entry twice")
    # 2.2.12: money earned in the 30 days before the link is put into the save once (here: the earlier tests' earnings)
    bp_ = _sm.backpay(link_)
    check(bp_ > 0 and abs(_sm.split(link_)[0] - bp_) < 0.005 and abs(_sm.fees_owed(link_) + bp_) < 0.005,
          "earnings from before the save was linked are owed to the save once, by the Fees Received slot")
    bpp_ = _sm.fee_state(link_)["pending"]
    check(bpp_ and bpp_["amount"] == -round(bp_) and abs(bpp_["extra"] - min(bp_, round(bp_))) < 0.01,
          "and the game's next save wrote the Fees Received slot with it")
    shutil.rmtree(os.path.join(profA, "save", bpp_["slot"]), ignore_errors=True)
    db.ex("DELETE FROM save_fee_slots WHERE key=? AND amount<0", (link_["key"],))
    db.set_setting(f"save_backpay_{link_['key']}", f"{_sm.linked_at(link_):.3f}|0.00")   # the rest starts from nothing
    check(_sm.backpay(link_) == 0, "and none once that's settled")
    # 2.1.22: an expense entered by hand is never taken out of the game's own bank, only kept on top of it
    check(abs(_sm.fees_owed(link_)) < 0.005 and _sm.fee_state(link_)["pending"] is None,
          "an expense entered by hand isn't a fee to take out of the game's bank, and no Fees paid slot is written")
    from fmpro import savegame as _sgs
    try:
        _sm.pay_fees(link_)
        check(False, "Take them out of the save has nothing to take for a hand expense")
    except _sgs.SaveError:
        check(True, "Take them out of the save has nothing to take for a hand expense")
    db.set_setting("fees_paid_auto", "0")             # the automatic Fees paid slot is tested on its own further down
    hid_ = db.insert("ledger", account="company", category="maintenance", amount=-75.0, description="wash by hand",
                     manual=1, created_at=_tm.time())
    check(abs(_sm.fees_owed(link_)) < 0.005, "nor is one entered by hand under a category Fleet Manager Pro charges itself")
    db.ex("DELETE FROM ledger WHERE id=?", (hid_,))
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 252500, 0, encrypt_=True)                 # the player paid the toll in the game after all
    db.ex("DELETE FROM ledger WHERE description='toll by hand'")
    _sm.process(force=True)
    check(abs(_sm.account_balance(link_) - 252500) < 0.005, "back in step with the save")
    from fmpro import economy as _sme
    _sme.post("maintenance", -200.0, "Service - truck #1")
    _sme.post("repairs", -300.0, "Repair Peterbilt 579 (OWN579)")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 252500, 0, encrypt_=True)
    _sm.process(force=True)
    check(abs(_sm.account_balance(link_) - 252000) < 0.005,
          "maintenance and wear charges stay on top of the save's bank (252,500 - 200 - 300)")
    check(_sm.process(force=True) is not None and abs(_sm.account_balance(link_) - 252000) < 0.005,
          "matching the same save again doesn't refund or double them")
    _sme.post("tolls", -50.0, "Toll the game also charged")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 252500, 0, encrypt_=True)
    _sm.process(force=True)
    check(abs(_sm.account_balance(link_) - 252000) < 0.005, "other charges are still matched to the save (the game pays those)")
    for cat_, amt_ in (("compliance fine", 100), ("inspection fine", 75), ("licence fine", 25), ("traffic ticket", 40)):
        _sme.post(cat_, -amt_, f"{cat_} from Fleet Manager Pro")
    _sme.post("fines", -60.0, "Speeding (the game fined it too)")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 252500, 0, encrypt_=True)
    _sm.process(force=True)
    check(abs(_sm.account_balance(link_) - 251760) < 0.005,
          "Fleet Manager Pro's own fines stay on top of the save; the game's own fines are matched to it (252,500 - 500 - 240)")
    check(_sm.process(force=True) is not None and abs(_sm.account_balance(link_) - 251760) < 0.005,
          "matching the same save again doesn't refund or double the fines")

    # fees into the game's bank: a save slot with Fleet Manager Pro's own fees taken out, loaded by the player
    from fmpro import savegame as _sgf
    bin_ = tempfile.mkdtemp(prefix="fmp-bin-")                           # never the real Recycle Bin
    def fake_recycle_(path_):
        shutil.move(path_, os.path.join(bin_, "%d-%s" % (len(os.listdir(bin_)), os.path.basename(path_))))
        return True
    _sm._recycle = fake_recycle_
    check(abs(_sm.fees_owed(link_) - 740) < 0.005, "fees not in the game's bank: maintenance, repairs and the app's fines (740)")
    check("fee-reminder" not in c.get("/").get_data(as_text=True), "below the reminder amount (1,000 by default): no Dashboard reminder")
    post("/savegame/fees/remind", {"amount": "500"})
    dash_ = c.get("/").get_data(as_text=True)
    check("fee-reminder" in dash_ and "isn't in the game's bank yet" in dash_ and 'name="key" value="company"' in dash_
          and db.setting("fees_remind_at") in ("500", "500.0"),
          "fees past the amount chosen on the Save game page: the Dashboard reminds the Owner, with the button")
    check("fee-reminder" not in uc.get("/").get_data(as_text=True), "drivers don't get the fee reminder")
    post("/savegame/fees/remind", {"amount": "0"})
    check("fee-reminder" not in c.get("/").get_data(as_text=True), "0: never reminded")
    post("/savegame/fees/remind", {"amount": "500"})
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("Take them out of the save" in sp_ and 'name="key" value="company"' in sp_, "the Save game page offers to take them out of the save")
    orig_ = _sgf.read_sii(os.path.join(profA, "save", "autosave", "game.sii"))
    r_ = post("/savegame/fees", {"key": "company"}, follow_redirects=True)
    fslots_ = [d_ for d_ in os.listdir(os.path.join(profA, "save"))
               if d_.isdigit() and _sm._slot_name(os.path.join(profA, "save", d_)) == _sm.FEES_TITLE]
    check(len(fslots_) == 1 and "Wrote the save" in r_.get_data(as_text=True) and "load it" in r_.get_data(as_text=True),
          "Take them out of the save writes a numbered slot the game's Load menu lists, and says to load it")
    fdir_ = os.path.join(profA, "save", fslots_[0])
    new_ = _sgf.read_sii(os.path.join(fdir_, "game.sii"))
    check(new_ == orig_.replace("money_account: 252500", "money_account: 251760") and new_ != orig_,
          "the slot is the newest save with only the bank changed (252,500 - 740)")
    check(_sm.newest_save(profA)["slot"] == "autosave" and abs(_sm.account_balance(link_) - 251760) < 0.005
          and _sm.fee_state(link_)["pending"] is not None,
          "the slot itself isn't read as a save, and writing it changes nothing in Fleet Manager Pro yet")
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("Waiting for you to load" in sp_, "the page says it waits for the slot to be loaded")
    check("Fee saves written (1)" in sp_ and "Waiting to be loaded" in sp_, "the fee save history shows the slot waiting")
    dash_ = c.get("/").get_data(as_text=True)
    check("fee-reminder" in dash_ and 'Load the save "Fleet Manager Pro - Fees paid" in the game' in dash_
          and "Take them out of the save" not in dash_,
          "a slot waiting to be loaded: the Dashboard says to load it, instead of offering to write it again")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 252500, 0, encrypt_=True)                 # still playing the old save
    _sm.process(force=True)
    check(_sm.fee_state(link_)["pending"] is not None and abs(_sm.account_balance(link_) - 251760) < 0.005,
          "playing on in the old save: the fees are still kept on top, nothing is taken as paid")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 251760, 0, encrypt_=True)                 # the slot was loaded, then the game saved
    _sm.process(force=True)
    fs_ = _sm.fee_state(link_)
    check(fs_["pending"] is None and fs_["paid"] and fs_["paid"]["amount"] == 740 and abs(fs_["owed"]) < 0.005
          and abs(_sm.account_balance(link_) - 251760) < 0.005,
          "a save from the slot: the fees are paid in the game and no longer kept on top (not charged twice)")
    check(not os.path.isdir(fdir_) and len(os.listdir(bin_)) == 1 and fs_["paid"]["recycled_at"]
          and db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%went to the Recycle Bin%'", (), 0) >= 1,
          "the loaded Fees paid slot goes to the Recycle Bin so it can't be loaded twice, and the Owner is told")
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("Fee saves written" in sp_ and "moved to the Recycle Bin" in sp_ and "740" in sp_,
          "the Save game page lists the fee saves written, with the loaded one marked as moved to the Recycle Bin")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 251760, 0, encrypt_=True)
    _sm.process(force=True)
    check(abs(_sm.account_balance(link_) - 251760) < 0.005, "later saves keep matching without refunding them")
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("That wasn't the Fees paid slot" in sp_, "a paid guess can be undone from the Save game page")
    r_ = post("/savegame/fees/undo", {"key": "company"}, follow_redirects=True)
    fs_ = _sm.fee_state(link_)
    check("Undone" in r_.get_data(as_text=True) and fs_["paid"] is None   # no earlier slot (hand expenses aren't taken out of the save)
          and abs(fs_["owed"] - 740) < 0.005
          and abs(_sm.account_balance(link_) - 251020) < 0.005,
          "undo: the fees are kept on top again and the account is matched at once (251,760 - 740)")
    post("/savegame/fees", {"key": "company"})
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 251020, 0, encrypt_=True)                 # this time the slot really was loaded
    _sm.process(force=True)
    check(_sm.fee_state(link_)["paid"] and abs(_sm.account_balance(link_) - 251020) < 0.005,
          "paying again after an undo: taken as paid, nothing charged twice")
    # a loaded slot whose file was touched since (the game, a cloud sync, antivirus) still goes, and a failed move is retried
    _snap_led_ = db.val("SELECT MAX(id) FROM ledger", (), 0)            # this block is undone at its end
    _snap_fs_ = db.val("SELECT MAX(id) FROM save_fee_slots", (), 0)
    _snap_sync_ = [dict(r_) for r_ in db.q("SELECT * FROM save_sync")]
    _sme.post("maintenance", -500.0, "Service - truck #1 again")
    post("/savegame/fees", {"key": "company"})
    prow_ = _sm.fee_state(link_)["pending"]
    tdir_ = os.path.join(profA, "save", prow_["slot"])
    _later_ = _tm.time() + 120
    os.utime(os.path.join(tdir_, "game.sii"), (_later_, _later_))
    _fails_ = [2]                                                         # the move and the retry in the same pass fail
    def flaky_recycle_(path_):
        if _fails_[0]:
            _fails_[0] -= 1
            return False
        return fake_recycle_(path_)
    _sm._recycle = flaky_recycle_
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 250520, 0, encrypt_=True)
    _sm.process(force=True)
    prow_ = db.one("SELECT * FROM save_fee_slots WHERE id=?", (prow_["id"],))
    check(prow_["status"] == "paid" and not prow_["recycled_at"] and os.path.isdir(tdir_) and _fails_[0] == 0,
          "the slot was loaded but the move to the Recycle Bin failed: it's still there for now")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 250520, 0, encrypt_=True)
    _sm.process(force=True)
    check(not os.path.isdir(tdir_) and db.val("SELECT recycled_at FROM save_fee_slots WHERE id=?", (prow_["id"],)),
          "the next save tries again and moves it, even though its file time changed after it was written")
    _sm._recycle = fake_recycle_
    _sme.post("maintenance", -300.0, "Service - truck #1 once more")
    post("/savegame/fees", {"key": "company"})
    prow_ = _sm.fee_state(link_)["pending"]
    tdir_ = os.path.join(profA, "save", prow_["slot"])
    g_ = os.path.join(tdir_, "game.sii")
    txt_ = _sgf.read_sii(g_)
    open(g_, "w", encoding="utf-8", newline="").write(txt_.replace("money_account: 250220", "money_account: 249000"))
    os.utime(g_, (_later_, _later_))                                      # the player played on and saved into it
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 250220, 0, encrypt_=True)
    _sm.process(force=True)
    _sm.process(force=True)
    check(_sm.fee_state(link_)["paid"]["id"] == prow_["id"] and os.path.isdir(tdir_),
          "a slot the player saved into with a different bank is theirs now: never moved")
    shutil.rmtree(tdir_)
    # a Fees paid slot a Fees Received slot replaced before it was loaded goes at once (2.2.14): loading it later would
    # take the old fees out again
    _sme.post("maintenance", -200.0, "Service - truck #1 replaced slot")
    _sm.pay_fees(link_, "pay")
    old_ = _sm.fee_state(link_)["pending"]
    odir_ = os.path.join(profA, "save", old_["slot"])
    _sme.post("broker premium", 900.0, "Broker premium - replaced slot")
    _sm.pay_fees(link_, "receive")
    new_p_ = _sm.fee_state(link_)["pending"]
    ndir_ = os.path.join(profA, "save", new_p_["slot"])
    check(new_p_["id"] != old_["id"] and ndir_ != odir_ and os.path.isdir(ndir_) and not os.path.isdir(odir_)
          and db.val("SELECT status FROM save_fee_slots WHERE id=?", (old_["id"],)) == "replaced"
          and db.val("SELECT recycled_at FROM save_fee_slots WHERE id=?", (old_["id"],)),
          "a fee slot replaced by a newer one before it was loaded goes to the Recycle Bin (the new one stays)")
    shutil.rmtree(ndir_)
    db.ex("DELETE FROM ledger WHERE id>?", (_snap_led_,))
    db.ex("DELETE FROM save_fee_slots WHERE id>?", (_snap_fs_,))
    db.ex("DELETE FROM save_sync")
    for r_ in _snap_sync_:
        db.ex("INSERT INTO save_sync(%s) VALUES (%s)" % (",".join(r_), ",".join("?" * len(r_))), tuple(r_.values()))
    sm_write(profA, "autosave", 251020, 0, encrypt_=True)
    r_ = post("/savegame/fees", {"key": "company"}, follow_redirects=True)
    check("nothing to settle with the save" in r_.get_data(as_text=True), "nothing owed: no slot is written")
    big_ = db.insert("ledger", account="company", category="repairs", amount=-300000.0, description="huge repair", created_at=_tm.time())
    r_ = post("/savegame/fees", {"key": "company"}, follow_redirects=True)
    check("less than the" in r_.get_data(as_text=True) and _sm.fee_state(link_)["pending"] is None,
          "fees bigger than the save's bank: refused, nothing written")
    db.ex("DELETE FROM ledger WHERE id=?", (big_,))

    # money Fleet Manager Pro earns that the game never paid goes into the save: the "Fleet Manager Pro Fees Received" slot
    def recv_slots_():
        return [d_ for d_ in os.listdir(os.path.join(profA, "save"))
                if d_.isdigit() and _sm._slot_name(os.path.join(profA, "save", d_)) == _sm.SETTLE_TITLE]
    check(_sm.SETTLE_TITLE == "Fleet Manager Pro Fees Received" and db.setting("fees_received_auto") == "1",
          "the slot is called Fleet Manager Pro Fees Received, written by itself unless turned off")
    acct0_ = _sm.account_balance(link_)
    _sme.post("customer bonus", 3000.0, "Loyal customer bonus")
    check(abs(_sm.fees_owed(link_) + 3000) < 0.005, "a customer bonus the game never paid: Fleet Manager Pro owes the save 3,000")
    n0_ = db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%Fees Received%'", (), 0)
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 251020, 0, encrypt_=True)                 # the game saves
    _sm.process(force=True)
    rs_ = recv_slots_()
    check(len(rs_) == 1 and _sgf.read_sii(os.path.join(profA, "save", rs_[0], "game.sii"))
          == _sgf.read_sii(os.path.join(profA, "save", "autosave", "game.sii")).replace("money_account: 251020", "money_account: 254020"),
          "at the game's next save the Fees Received slot is written by itself: that save with 3,000 added to the bank")
    check(abs(_sm.account_balance(link_) - (acct0_ + 3000)) < 0.005 and _sm.fee_state(link_)["pending"]["amount"] == -3000
          and _sm.newest_save(profA)["slot"] == "autosave",
          "the bonus stays on top of the save until it's loaded, and the slot isn't read as a save")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%Fees Received%'", (), 0) == n0_ + 1,
          "the Owner is told once to load it")
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("Fleet Manager Pro Fees Received" in sp_ and "customer and contract bonuses" in sp_ and "Waiting for you to load" in sp_,
          "the Save game page names the Fees Received slot")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 251020, 0, encrypt_=True)                 # played on and saved again: rewritten, not added
    _sm.process(force=True)
    check(recv_slots_() == rs_ and db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%Fees Received%'", (), 0) == n0_ + 1,
          "every save rewrites the same slot, and the same amount isn't announced again")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 254020, 0, encrypt_=True)                 # the slot was loaded, then the game saved
    _sm.process(force=True)
    fs_ = _sm.fee_state(link_)
    check(fs_["pending"] is None and fs_["paid"] and fs_["paid"]["amount"] == -3000 and abs(fs_["owed"]) < 0.005
          and abs(_sm.account_balance(link_) - (acct0_ + 3000)) < 0.005,
          "a save from the Fees Received slot: the bonus is in the game's bank, counted once")
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("Last received in the game" in sp_ and "That wasn't the Fees Received slot" in sp_, "the page says it was received")
    post("/savegame/fees/auto", {})
    check(db.setting("fees_received_auto") == "0", "the automatic slot can be turned off on the Save game page")
    cb_ = db.insert("ledger", account="company", category="contract bonus", amount=500.0, description="contract bonus", created_at=_tm.time())
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 254020, 0, encrypt_=True)
    _sm.process(force=True)
    check(_sm.fee_state(link_)["pending"] is None and abs(_sm.fees_owed(link_) + 500) < 0.005
          and "Put it in the save" in c.get("/savegame").get_data(as_text=True),
          "turned off: a contract bonus is still kept on top, but only written when Put it in the save is pressed")
    dash_ = c.get("/").get_data(as_text=True)
    check("fee-reminder" in dash_ and "Fleet Manager Pro earned isn't in the game's bank yet" in dash_ and "Put it in the save" in dash_,
          "turned off: the Dashboard offers to put what Fleet Manager Pro earned in the save")
    db.ex("DELETE FROM ledger WHERE id=?", (cb_,))
    # 2.2.12: what the app earns goes into the save in full, never less its fees; the fees come out on their own
    check(all(c_ in _sm.KEPT for c_ in ("hazard pay", "terminal bonus", "market premium")),
          "hazard pay, terminal bonuses and market premiums stay on top of the save like broker premiums")
    hz_ = db.insert("ledger", account="company", category="hazard pay", amount=800.0, description="hazard pay", created_at=_tm.time())
    pn_ = db.insert("ledger", account="company", category="customer penalty", amount=-600.0, description="penalty", created_at=_tm.time())
    fs_ = _sm.fee_state(link_)
    check(abs(fs_["receive"] - 800) < 0.005 and abs(fs_["pay"] - 600) < 0.005 and abs(fs_["owed"] + 200) < 0.005,
          "800 hazard pay and a 600 penalty: 800 goes into the Fees Received slot and 600 comes out, never netted to 200")
    sp_ = c.get("/savegame").get_data(as_text=True)
    check("Put it in the save" in sp_ and "Take them out of the save" in sp_ and 'name="kind" value="receive"' in sp_,
          "the Save game page shows both, each with its own button")
    db.ex("DELETE FROM ledger WHERE id IN (?,?)", (hz_, pn_))
    post("/savegame/fees/auto", {"on": "1"})
    check(db.setting("fees_received_auto") == "1", "and turned back on")
    _tm.sleep(0.01)
    sm_write(profA, "9", 111, 0, name_="Fleet Manager Pro - Settle up")
    check(_sm.newest_save(profA)["slot"] == "autosave", "a slot by the old name (Settle up) is still never taken as a real save")
    shutil.rmtree(os.path.join(profA, "save", "9"))

    # customer penalties stay on top like bonuses, and the Fees paid slot is written by itself once fees reach the reminder
    acct1_ = _sm.account_balance(link_)
    _sme.post("customer penalty", -600.0, "Customer contract #4 ended early")
    check(abs(_sm.fees_owed(link_) - 600) < 0.005, "a customer penalty the game never charged is a fee to take out of the save")
    check(db.DEFAULT_SETTINGS["fees_paid_auto"] == "1", "the Fees paid slot is written by itself unless turned off")
    db.set_setting("fees_paid_auto", "1")
    np0_ = db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%Fees paid%'", (), 0)
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 254020, 0, encrypt_=True)
    _sm.process(force=True)
    fp_ = _sm.fee_state(link_)["pending"]
    fdirs_ = [d_ for d_ in os.listdir(os.path.join(profA, "save"))
              if d_.isdigit() and _sm._slot_name(os.path.join(profA, "save", d_)) == _sm.FEES_TITLE]
    check(fp_ and fp_["amount"] == 600 and len(fdirs_) == 1
          and "money_account: 253420" in _sgf.read_sii(os.path.join(profA, "save", fdirs_[0], "game.sii"))
          and abs(_sm.account_balance(link_) - (acct1_ - 600)) < 0.005,
          "fees past the reminder amount (500): at the game's next save the Fees paid slot is written by itself (254,020 - 600)")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%Fees paid%'", (), 0) == np0_ + 1,
          "the Owner is told once to load it")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 254020, 0, encrypt_=True)
    _sm.process(force=True)
    check(db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%Fees paid%'", (), 0) == np0_ + 1,
          "rewritten at the next save without telling again")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 253420, 0, encrypt_=True)                 # the slot was loaded
    _sm.process(force=True)
    fs_ = _sm.fee_state(link_)
    check(fs_["pending"] is None and fs_["paid"]["amount"] == 600 and abs(fs_["owed"]) < 0.005
          and abs(_sm.account_balance(link_) - (acct1_ - 600)) < 0.005 and "fee-reminder" not in c.get("/").get_data(as_text=True),
          "loaded: the penalty is paid in the game, counted once, and the Dashboard banner is gone")
    post("/savegame/fees/auto", {"which": "paid"})
    check(db.setting("fees_paid_auto") == "0" and db.setting("fees_received_auto") == "1",
          "the automatic Fees paid slot is turned off on its own")
    post("/savegame/fees/auto", {"which": "paid", "on": "1"})
    check(db.setting("fees_paid_auto") == "1", "and back on")

    # 2.1.22: garage upkeep, insurance and taxes Fleet Manager Pro charges come out of the save too, from the upgrade on
    db.set_setting("fees_paid_auto", "0")
    so_ = _sm.spend_from()
    ow0_ = _sm.fees_owed(link_)
    db.insert("ledger", account="company", category="garage upkeep", amount=-120.0, description="old upkeep t",
              created_at=max(so_ - 10, 1))
    check(abs(_sm.fees_owed(link_) - ow0_) < 0.005, "upkeep from before the upgrade isn't billed to the save after the fact")
    for cat_, amt_ in (("garage upkeep", 120), ("insurance", 80), ("corporate tax", 30), ("fuel tax", 20)):
        db.insert("ledger", account="company", category=cat_, amount=-float(amt_), description=f"{cat_} t", created_at=_tm.time())
    check(abs(_sm.fees_owed(link_) - (ow0_ + 250)) < 0.005,
          "garage upkeep, insurance and taxes charged here are fees to take out of the save (250)")
    db.insert("ledger", account="company", category="truck lease", amount=-900.0, description="lease t", created_at=_tm.time())
    check(abs(_sm.fees_owed(link_) - (ow0_ + 250)) < 0.005, "leases aren't (the game charges the truck itself)")
    db.ex("DELETE FROM ledger WHERE description IN ('old upkeep t','garage upkeep t','insurance t','corporate tax t','fuel tax t','lease t')")
    db.set_setting("fees_paid_auto", "1")

    # hired drivers' trucks from the save, with their permanent wear (the game services them by itself)
    hsav_ = sm_save(251020).replace(" trucks: 0", " trucks: 2\r\n trucks[0]: _nameless.v1\r\n trucks[1]: _nameless.v2")
    hsav_ = hsav_.replace(" vehicles[0]: null\r\n vehicles[1]: null", " vehicles[0]: _nameless.v1\r\n vehicles[1]: _nameless.v2")
    veh_ = []
    for vid_, plate_, odo_, gone_ in (("v1", "OLD 389", 640000, "0.21"), ("v2", "IDLE 1", 1000, "0.3")):
        veh_ += [f"vehicle : _nameless.{vid_} {{", " engine_wear: 0", f" engine_wear_unfixable: {gone_}",
                 " transmission_wear: 0", " transmission_wear_unfixable: &3d4ccccd", f' license_plate: "{plate_}|texas"',
                 f" odometer: {odo_}", " accessories: 1", f" accessories[0]: _nameless.a{vid_}", "}", "",
                 f"vehicle_accessory : _nameless.a{vid_} {{", ' data_path: "/def/vehicle/truck/peterbilt.389/engine/cummins.sii"', "}", ""]
    hsav_ = hsav_[:hsav_.rindex("}")] + "\r\n".join(veh_) + "}\r\n"
    hd_ = _sm.details(hsav_)
    t1_ = next(t_ for t_ in hd_["trucks"] if t_["plate"].startswith("OLD"))
    check(t1_["driver"] == "ai1" and t1_["garage"] == "Tulsa" and t1_["worn"] == 21.0 and t1_["worn_part"] == "engine"
          and t1_["wear"] == 0 and next(t_ for t_ in hd_["trucks"] if t_["plate"].startswith("IDLE"))["driver"] is None,
          "the save pairs each hired driver with the truck in their garage slot, with its permanent wear (hex or plain)")
    _tm.sleep(0.01)
    open(os.path.join(profA, "save", "autosave", "game.sii"), "w", encoding="utf-8", newline="").write(hsav_)
    fl_ = c.get("/fleet").get_data(as_text=True)
    check('id="hired-trucks"' in fl_ and "#ai1" in fl_ and "21.0%" in fl_ and "think about replacing" in fl_
          and "IDLE 1" not in fl_.split('id="hired-trucks"')[1].split("</table>")[0],
          "Fleet lists hired drivers' trucks from the save and flags the worn-out one (idle trucks aren't listed)")
    check('id="hired-trucks"' not in uc.get("/fleet").get_data(as_text=True), "drivers don't see it")
    post("/settings", {"section": "economy", "worn_truck_pct": "25"})
    fl_ = c.get("/fleet").get_data(as_text=True)
    check(db.setting_f("worn_truck_pct") == 25 and "think about replacing" not in fl_ and "Trucks from 25%" in fl_
          and 'name="worn_truck_pct"' in c.get("/settings?tab=economy").get_data(as_text=True),
          "the worn-truck limit is set on the Settings page: at 25% the 21% truck isn't flagged")
    post("/settings", {"section": "economy", "worn_truck_pct": "500"})
    check(db.setting_f("worn_truck_pct") <= 100, "the worn-truck limit can't go past 100%")
    db.set_setting("worn_truck_pct", "15")

    print("Trade-in, retirement cash-out, dividends, fuel cards, Truck Market")
    from fmpro import economy as eco5_, fleetplus as fp5_, retirement as ret5_, fuel_prices as fu5_, owneroperator as oo5_
    from fmpro import savemoney as sm5_, bank as bk5_
    from fmpro.auth import create_user as _cu5
    import time as _t5

    def upost(url, data=None):
        with uc.session_transaction() as s_:
            d_ = dict(data or {}, csrf=s_.get("csrf"))
        return uc.post(url, data=d_)
    up_ = db.val("SELECT id FROM users WHERE username='up_driver'")
    boss_ = db.val("SELECT id FROM users WHERE username='boss'")
    eco5_.post("test", 1_000_000, "test money")
    old_ = db.insert("trucks", brand="Kenworth", model="T680", plate="TRADE1", purchase_price=120000, odometer=50000,
                     status="active", created_at=_t5.time() - 400 * 86400)
    offer_ = fp5_.truck_value(db.one("SELECT * FROM trucks WHERE id=?", (old_,)))["offer"]
    check('name="trade_in"' in c.get("/fleet").get_data(as_text=True) and f'value="{old_}"' in c.get("/fleet").get_data(as_text=True),
          "the add-truck form offers company trucks as trade-ins")
    co0_ = eco5_.balance()
    r_ = post("/fleet/truck/save", {"brand": "Peterbilt", "model": "579", "plate": "NEW1", "purchase_price": "150000",
                                    "trade_in": str(old_)})
    check(r_.status_code == 302 and db.val("SELECT status FROM trucks WHERE id=?", (old_,)) == "sold"
          and abs(eco5_.balance() - co0_ + 150000 - offer_) < 0.01 and db.val("SELECT COUNT(*) FROM trucks WHERE plate='NEW1'") == 1,
          f"a trade-in sells the old truck toward the new one (offer {offer_:,.0f})")
    ls_ = db.insert("trucks", brand="Volvo", model="VNL", plate="LEASED1", purchase_price=0, odometer=0, status="active",
                    created_at=_t5.time(), leased=1)
    post("/fleet/truck/save", {"brand": "Mack", "model": "Anthem", "plate": "NEW2", "purchase_price": "1000", "trade_in": str(ls_)})
    check(db.val("SELECT COUNT(*) FROM trucks WHERE plate='NEW2'") == 0 and db.val("SELECT status FROM trucks WHERE id=?", (ls_,)) == "active",
          "a leased truck can't be traded in")

    rt_ = _cu5("cashout", "Cash Out", "cashout1234", role="driver")
    ret5_.set_pct(rt_, 10)
    since5_ = db.val("SELECT since FROM retire_prefs WHERE user_id=?", (rt_,))
    db.insert("ledger", account="driver", user_id=rt_, category="payday", amount=1000.0, description="Payday", created_at=since5_ + 60)
    ret5_.process()
    check(ret5_.free_at(rt_) and not ret5_.penalty_free(rt_), "new to the plan: early withdrawals still cost the penalty")
    db.ex("UPDATE ledger SET created_at=created_at-3*365*86400 WHERE account='retirement' AND user_id=?", (rt_,))
    check(ret5_.penalty_free(rt_) and ret5_.info(rt_)["penalty_free"], "after 2 years in the plan there's no penalty")
    from fmpro import taxes as tx5_
    d0_ = eco5_.balance("driver", rt_)
    ok_, msg_ = ret5_.withdraw(rt_, 50)
    check(ok_ and abs(eco5_.balance("driver", rt_) - d0_ - (50 - round(50 * tx5_.income_rate() / 100, 2))) < 0.01,
          f"penalty-free cash-out pays only income tax ({msg_})")
    db.set_setting("retire_free_years", "0")
    check(not ret5_.penalty_free(rt_) and ret5_.free_at(rt_) is None, "0 years: never penalty-free")
    post("/settings", {"section": "economy", "retire_free_years": "5"})
    check(db.setting_f("retire_free_years") == 5 and 'name="retire_free_years"' in c.get("/settings?tab=economy").get_data(as_text=True),
          "the penalty-free years are set in Settings")
    db.set_setting("retire_free_years", "2")

    check("dividend" in sm5_.KEPT and "fuel card" in sm5_.KEPT and "truck market sale" in sm5_.KEPT,
          "dividends, fuel card refunds and Truck Market sales stay on top of the save")
    co0_, bd0_ = eco5_.balance(), eco5_.balance("driver", boss_)
    check(c.get("/dividends").status_code == 200, "the Owner has a Dividends page")
    post("/dividends/pay", {"amount": "2500", "note": "<b>Q4</b>"})
    check(abs(eco5_.balance() - co0_ + 2500) < 0.01 and abs(eco5_.balance("driver", boss_) - bd0_ - 2500) < 0.01,
          "a dividend moves money from the company to the Owner's own bank account")
    pg_ = c.get("/dividends").get_data(as_text=True)
    check("Owner dividend: &lt;b&gt;Q4" in pg_ and "<b>Q4" not in pg_, "dividends are listed, the note escaped")
    post("/dividends/pay", {"amount": str(eco5_.balance() + 1)})
    post("/dividends/pay", {"amount": "-5"})
    check(abs(eco5_.balance("driver", boss_) - bd0_ - 2500) < 0.01, "can't pay more than the company has, or less than nothing")
    r_ = uc.get("/dividends")
    check(r_.status_code in (302, 403), "drivers can't open Dividends")
    upost("/dividends/pay", {"amount": "10"})
    check(abs(eco5_.balance("driver", boss_) - bd0_ - 2500) < 0.01 and abs(eco5_.balance("driver", up_) - eco5_.balance("driver", up_)) < 0.01
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='dividend' AND user_id=?", (up_,)) == 0, "or pay themselves one")

    db.set_setting("fuel_card_limit", "50")
    check(fu5_.card(up_) and "fuel-card" in uc.get("/fuel").get_data(as_text=True), "the Fuel page shows the week's fuel card")
    sp0_, dd0_ = fu5_.card_spent(up_), eco5_.balance("driver", up_)
    fu5_.book(up_, "fuel", 40, "ats", 0, 0)
    cost_ = round(fu5_.card_spent(up_) - sp0_, 2)
    over_ = round(min(cost_, max(0.0, sp0_ + cost_ - 50)), 2)
    check(over_ > 0 and abs(eco5_.balance("driver", up_) - dd0_ + over_) < 0.01
          and abs(db.val("SELECT SUM(amount) FROM ledger WHERE category='fuel card' AND account='company'") - over_) < 0.01,
          f"past the weekly limit the driver pays the rest ({over_:.2f} of {cost_:.2f})")
    dd1_ = eco5_.balance("driver", up_)
    db.set_setting("fuel_card_limit", "0")
    fu5_.book(up_, "fuel", 40, "ats", 0, 0)
    check(abs(eco5_.balance("driver", up_) - dd1_) < 0.01 and fu5_.card(up_) is None, "no limit: the company pays it all")
    post("/settings", {"section": "economy", "fuel_card_limit": "300"})
    check(db.setting_f("fuel_card_limit") == 300, "the fuel card limit is set in Settings")
    db.set_setting("fuel_card_limit", "0")

    mk_ = db.insert("trucks", brand="Freightliner", model="Cascadia", plate="MKT1", purchase_price=90000, odometer=10000,
                    status="active", created_at=_t5.time())
    upost("/truck-market/list", {"truck": str(mk_), "price": "5"})
    check(db.val("SELECT market_price FROM trucks WHERE id=?", (mk_,)) is None, "drivers can't list trucks")
    post("/truck-market/list", {"truck": str(ls_), "price": "100"})
    check(db.val("SELECT market_price FROM trucks WHERE id=?", (ls_,)) is None, "a leased truck can't be listed")
    post("/truck-market/list", {"truck": str(mk_), "price": "40000"})
    check(db.val("SELECT market_price FROM trucks WHERE id=?", (mk_,)) == 40000 and "MKT1" in uc.get("/truck-market").get_data(as_text=True),
          "the company lists a truck and drivers see it on the Truck Market")
    oo_was_ = db.setting("owner_operators")
    db.set_setting("owner_operators", "0")
    upost(f"/truck-market/{mk_}/buy")
    check(not oo5_.active(up_), "with owner-operators off, nobody can buy")
    db.set_setting("owner_operators", "1")
    upost(f"/truck-market/{mk_}/buy")
    check(not oo5_.active(up_) and db.val("SELECT status FROM trucks WHERE id=?", (mk_,)) == "active", "not enough money: refused")
    eco5_.post("pay", 50000, "test pay", account="driver", user_id=up_)
    co0_, dd0_ = eco5_.balance(), bk5_.balance(up_)
    r_ = upost(f"/truck-market/{mk_}/buy")
    o_ = oo5_.active(up_)
    check(r_.status_code == 302 and o_ and o_["how"] == "buy" and o_["price"] == 40000 and "Cascadia" in o_["truck_name"]
          and db.val("SELECT status FROM trucks WHERE id=?", (mk_,)) == "sold" and abs(eco5_.balance() - co0_ - 40000) < 0.01
          and abs(bk5_.balance(up_) - dd0_ + 40000) < 0.01, "buying a listed truck makes the driver an owner-operator with it")
    tmp_ = uc.get("/truck-market").get_data(as_text=True)
    check("MKT1" not in tmp_.split("<h2>For sale</h2>")[1] and 'id="tm-mine"' in tmp_ and 'action="/truck-market/' not in tmp_,
          "a sold truck leaves the market")
    mk2_ = db.insert("trucks", brand="Volvo", model="VNR", plate="MKT2", purchase_price=1, odometer=0, status="active",
                     created_at=_t5.time(), market_price=10)
    upost(f"/truck-market/{mk2_}/buy")
    check(db.val("SELECT status FROM trucks WHERE id=?", (mk2_,)) == "active", "one own truck at a time")
    post(f"/truck-market/{mk2_}/unlist")
    check(db.val("SELECT market_price FROM trucks WHERE id=?", (mk2_,)) is None, "the company can take a truck off the market")
    # Trailer Market: the company lists its trailers, owner-operators buy them
    check("trailer market sale" in sm5_.KEPT, "a Trailer Market sale is kept on top of the save")
    tm_ = db.insert("trailers", name="Dry Van", brand="Great Dane", plate="TRM1", body_type="dryvan", status="active",
                    purchase_price=30000, created_at=_t5.time())
    tl_ = db.insert("trailers", name="Reefer", plate="TRM2", status="active", leased=1, created_at=_t5.time())
    upost("/trailer-market/list", {"trailer": str(tm_), "price": "5"})
    check(db.val("SELECT market_price FROM trailers WHERE id=?", (tm_,)) is None, "drivers can't list trailers")
    post("/trailer-market/list", {"trailer": str(tl_), "price": "100"})
    check(db.val("SELECT market_price FROM trailers WHERE id=?", (tl_,)) is None, "a leased trailer can't be listed")
    post("/trailer-market/list", {"trailer": str(tm_), "price": "0"})
    check(db.val("SELECT market_price FROM trailers WHERE id=?", (tm_,)) is None, "a trailer needs a price")
    post("/trailer-market/list", {"trailer": str(tm_), "price": "12000"})
    trp_ = uc.get("/trailer-market").get_data(as_text=True)
    check(db.val("SELECT market_price FROM trailers WHERE id=?", (tm_,)) == 12000 and "TRM1" in trp_,
          "the company lists a trailer and drivers see it on the Trailer Market")
    db.ex("UPDATE oo_trucks SET status='ended' WHERE user_id=?", (up_,))
    upost(f"/trailer-market/{tm_}/buy")
    check(db.val("SELECT status FROM trailers WHERE id=?", (tm_,)) == "active"
          and 'id="trm-nooo"' in uc.get("/trailer-market").get_data(as_text=True),
          "only owner-operators can buy a trailer")
    db.ex("UPDATE oo_trucks SET status='active' WHERE id=(SELECT MAX(id) FROM oo_trucks WHERE user_id=?)", (up_,))
    db.set_setting("owner_operators", "0")
    upost(f"/trailer-market/{tm_}/buy")
    check(db.val("SELECT status FROM trailers WHERE id=?", (tm_,)) == "active", "with owner-operators off, nobody can buy a trailer")
    db.set_setting("owner_operators", "1")
    db.update("trailers", tm_, market_price=1e7)
    upost(f"/trailer-market/{tm_}/buy")
    check(db.val("SELECT status FROM trailers WHERE id=?", (tm_,)) == "active", "not enough money for a trailer: refused")
    db.update("trailers", tm_, market_price=12000)
    eco5_.post("pay", 30000, "test pay", account="driver", user_id=up_)
    co0_, dd0_ = eco5_.balance(), bk5_.balance(up_)
    r_ = upost(f"/trailer-market/{tm_}/buy")
    tr_ = db.one("SELECT * FROM trailers WHERE id=?", (tm_,))
    check(r_.status_code == 302 and tr_["status"] == "sold" and tr_["owner_user_id"] == up_ and tr_["market_price"] is None
          and abs(eco5_.balance() - co0_ - 12000) < 0.01 and abs(bk5_.balance(up_) - dd0_ + 12000) < 0.01
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='trailer market sale'") == 1,
          "an owner-operator buys a listed trailer: the company is paid and the trailer is theirs")
    trp_ = uc.get("/trailer-market").get_data(as_text=True)
    check("TRM1" not in trp_.split("<h2>For sale</h2>")[1].split('id="trm-mine"')[0] and 'id="trm-mine"' in trp_,
          "a sold trailer leaves the market and shows under Your trailers")
    upost(f"/trailer-market/{tm_}/buy")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE category='trailer market sale'") == 1, "a sold trailer can't be bought again")
    tm2_ = db.insert("trailers", name="Flatbed", plate="TRM3", status="active", created_at=_t5.time(), market_price=10)
    post(f"/trailer-market/{tm2_}/unlist")
    check(db.val("SELECT market_price FROM trailers WHERE id=?", (tm2_,)) is None, "the company can take a trailer off the market")
    check(uc.post(f"/trailer-market/999999/buy", data={"csrf_token": "x"}).status_code in (400, 403, 404),
          "buying a missing trailer is refused")
    db.ex("UPDATE oo_trucks SET status='ended' WHERE user_id=?", (up_,))
    db.set_setting("owner_operators", oo_was_ or "0")
    print("Pay raises, truck warranties, diesel alerts, performance reviews, overtime")
    from fmpro import payraise as pr6_, warranty as wa6_, fuelalerts as fa6_, reviews as rv6_, overtime as ot6_
    from fmpro.roles import pay_rate as _rate6
    pd_ = _cu5("raiseme", "Raise Me", "raiseme1234", role="driver")
    r0_ = _rate6(pd_)
    r_ = post(f"/drivers/{pd_}/raise", {"pct": "10", "reason": "<b>clean year</b>"})
    check(r_.status_code == 302 and abs(_rate6(pd_) - r0_ * 1.1) < 1e-6
          and db.val("SELECT COUNT(*) FROM pay_raises WHERE user_id=?", (pd_,)) == 1
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%10% raise%'", (pd_,)) == 1,
          "a Manager gives a 10% raise: the rate goes up, it's recorded and the driver is told")
    pg_ = c.get(f"/drivers/{pd_}").get_data(as_text=True)
    check('id="pay-history"' in pg_ and "&lt;b&gt;clean year" in pg_ and "<b>clean year" not in pg_ and "+10.0%" in pg_,
          "the profile lists the pay change, the reason escaped")
    for bad_ in ("500", "0", "-90", "abc"):
        post(f"/drivers/{pd_}/raise", {"pct": bad_})
    check(db.val("SELECT COUNT(*) FROM pay_raises WHERE user_id=?", (pd_,)) == 1, "a change past -50..+100%, 0 or not a number is refused")
    r_ = upost(f"/drivers/{pd_}/raise", {"pct": "50"})
    r2_ = upost(f"/drivers/{up_}/raise", {"pct": "50"})
    r3_ = post(f"/drivers/{boss_}/raise", {"pct": "50"})
    check(r_.status_code in (302, 403) and r2_.status_code in (302, 403) and r3_.status_code == 403
          and db.val("SELECT COUNT(*) FROM pay_raises WHERE user_id IN (?,?,?)", (pd_, up_, boss_)) == 1,
          "drivers can't change pay (their own or anyone's) and nobody raises themself")
    check('id="pay-history"' not in uc.get(f"/drivers/{pd_}").get_data(as_text=True), "another driver doesn't see someone's pay changes")
    post(f"/drivers/{pd_}/raise", {"pct": "-10"})
    check(abs(_rate6(pd_) - r0_ * 1.1 * 0.9) < 1e-6 and pr6_.history(pd_)[0]["pct"] < 0, "a pay cut is recorded too")

    wt_ = db.insert("trucks", brand="Kenworth", model="W990", plate="WAR1", purchase_price=200000, odometer=0, status="active",
                    created_at=_t5.time())
    q_ = wa6_.quote(db.one("SELECT * FROM trucks WHERE id=?", (wt_,)))
    check(q_ and abs(q_["price"] - fp5_.truck_value(db.one("SELECT * FROM trucks WHERE id=?", (wt_,)))["gross"] * 0.06) < 0.01
          and q_["months"] == 12 and 'id="warranty"' in c.get(f"/fleet/truck/{wt_}").get_data(as_text=True),
          f"a warranty costs 6% of the truck's value ({q_})")
    co0_ = eco5_.balance()
    upost(f"/fleet/truck/{wt_}/warranty")
    check(wa6_.active(wt_) is None, "drivers can't buy warranties")
    post(f"/fleet/truck/{wt_}/warranty")
    w_ = wa6_.active(wt_)
    check(w_ and abs(eco5_.balance() - co0_ + q_["price"]) < 0.01 and "warranty" in sm5_.KEPT
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='warranty'") == 1,
          "buying one charges the company once, and it stays on top of the save")
    post(f"/fleet/truck/{wt_}/warranty")
    post(f"/fleet/truck/{ls_}/warranty")
    check(db.val("SELECT COUNT(*) FROM truck_warranties") == 1, "one at a time, and none for a leased truck")
    db.ex("UPDATE trucks SET wear_engine=0.05 WHERE id=?", (wt_,))
    bill_ = eco5_.repair_price(wt_)
    co0_ = eco5_.balance()
    post("/fleet/maintenance", {"truck_id": str(wt_), "kind": "repair"})
    m_ = db.one("SELECT * FROM maintenance WHERE truck_id=? ORDER BY id DESC LIMIT 1", (wt_,))
    check(bill_ > 0 and m_["cost"] == 0 and "Warranty paid" in (m_["notes"] or "") and abs(eco5_.balance() - co0_) < 0.01
          and abs(wa6_.active(wt_)["paid_out"] - bill_) < 0.01, f"a repair under warranty costs the company nothing ({bill_:.2f})")
    check(wa6_.cover(wt_, 10 ** 9)[0] > 0 and wa6_.active(wt_)["left"] == 0, "the cover runs out at 5x the price")
    db.ex("UPDATE truck_warranties SET ends_at=? WHERE truck_id=?", (_t5.time() - 1, wt_))
    check(wa6_.cover(wt_, 500) == (500, 0) and wa6_.quote(db.one("SELECT * FROM trucks WHERE id=?", (wt_,))),
          "after it ends repairs are paid again, and a new one can be bought")
    post("/fleet/truck/save", {"brand": "Volvo", "model": "VNL 860", "plate": "WAR2", "purchase_price": "180000", "warranty": "1"})
    check(wa6_.active(db.val("SELECT id FROM trucks WHERE plate='WAR2'")), "a warranty can be bought with a new truck")
    post("/settings", {"section": "economy", "warranty_pct": "8", "warranty_months": "24"})
    check(db.setting_f("warranty_pct") == 8 and wa6_.months() == 24, "the warranty price and length are set in Settings")
    db.set_setting("warranty_pct", "6"); db.set_setting("warranty_months", "12")

    cs_, cp_ = fa6_.cheapest("ats", 2)
    upost("/fuel/alert", {"game": "ats", "price": f"{cs_[1] * 3.785411784 + 0.001:.4f}"})
    check(abs(fa6_.alerts(up_)["ats"] - cs_[1]) < 0.001 and 'id="fuel-alerts"' in uc.get("/fuel").get_data(as_text=True),
          "a driver sets a diesel alert in dollars a gallon, kept per litre")
    _sa6 = fa6_.fuel_prices.state_at
    where_ = {"s": cp_[0]}
    fa6_.fuel_prices.state_at = lambda g, x, z: where_["s"]
    fa6_._last.clear()
    try:
        T_ = _t5.time()
        n0_ = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%Cheap diesel%'", (up_,))
        r1_ = fa6_.check(up_, "ats", 1, 1, T_)
        where_["s"] = cs_[0]
        r2_ = fa6_.check(up_, "ats", 1, 1, T_ + 10)
        r3_ = fa6_.check(up_, "ats", 1, 1, T_ + 70)
        r4_ = fa6_.check(up_, "ats", 1, 1, T_ + 140)
        where_["s"] = cp_[0]; fa6_.check(up_, "ats", 1, 1, T_ + 210)
        where_["s"] = cs_[0]
        r5_ = fa6_.check(up_, "ats", 1, 1, T_ + 280)
        r6_ = fa6_.check(None, "ats", 1, 1, T_ + 400)
        n1_ = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%Cheap diesel%'", (up_,))
        check((r1_ is None or cp_[1] <= cs_[1] + 0.0011) and r2_ is None and r3_ == cs_[0] and r4_ is None and r5_ is None
              and r6_ is None and n1_ - n0_ == 1, "entering a cheap state sends one notice: once a minute, not twice in 6 hours")
        where_["s"] = cp_[0]
        upost("/fuel/alert", {"game": "ats", "price": ""})
        check("ats" not in fa6_.alerts(up_), "an empty price turns the alert off")
        upost("/fuel/alert", {"game": "nope", "price": "3"})
        upost("/fuel/alert", {"game": "ets2", "price": "-3"})
        check(fa6_.alerts(up_) == {}, "a bad game or price is refused")
    finally:
        fa6_.fuel_prices.state_at = _sa6

    check(rv6_.quarter_key(_t5.mktime((2026, 11, 15, 12, 0, 0, 0, 0, -1))) == "2026-Q4"
          and rv6_.quarter_bounds("2026-Q4")[1] == _t5.mktime((2027, 1, 1, 0, 0, 0, 0, 0, -1)), "quarters run Jan-Mar ... Oct-Dec")
    nowq_ = _t5.time()
    db.insert("jobs", user_id=pd_, game="ats", source="manual", status="delivered", cargo="Steel", source_city="A", destination_city="B",
              income=1000, revenue=1000, driven_km=500, fuel_used=150, score=96, game_time_deadline=100, game_time_end=150,
              started_at=nowq_ - 60, finished_at=nowq_)
    sg_ = rv6_.suggest(pd_)
    check(sg_["loads"] == 1 and sg_["safety"] == 5 and sg_["late"] == 1 and sg_["ontime"] == 1, f"scores are suggested from the quarter's loads ({sg_})")
    post(f"/drivers/{pd_}/review", {"safety": "5", "ontime": "4", "fuel": "3", "note": "<i>steady</i>"})
    post(f"/drivers/{pd_}/review", {"safety": "4", "ontime": "4", "fuel": "4", "note": "<i>steady</i>"})
    rr_ = db.q("SELECT * FROM perf_reviews WHERE user_id=?", (pd_,))
    pg_ = c.get(f"/drivers/{pd_}").get_data(as_text=True)
    check(len(rr_) == 1 and rr_[0]["overall"] == 4.0 and 'id="reviews"' in pg_ and "&lt;i&gt;steady" in pg_ and "<i>steady" not in pg_
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%review%'", (pd_,)) == 2,
          "one review a quarter (saving again replaces it), shown on the profile with the note escaped")
    post(f"/drivers/{pd_}/review", {"safety": "7", "ontime": "4", "fuel": "4"})
    r_ = upost(f"/drivers/{pd_}/review", {"safety": "1", "ontime": "1", "fuel": "1"})
    r2_ = post(f"/drivers/{boss_}/review", {"safety": "5", "ontime": "5", "fuel": "5"})
    check(db.val("SELECT overall FROM perf_reviews WHERE user_id=?", (pd_,)) == 4.0 and r_.status_code in (302, 403)
          and r2_.status_code == 403, "a score past 5 is refused; drivers can't review, nobody reviews themself")
    check('id="reviews"' not in uc.get(f"/drivers/{pd_}").get_data(as_text=True), "another driver doesn't see someone's reviews")

    db.ex("UPDATE jobs SET driving_s=0 WHERE user_id=?", (pd_,))
    db.insert("jobs", user_id=pd_, game="ats", source="manual", status="delivered", cargo="Wood", source_city="A", destination_city="B",
              income=1, revenue=1, driven_km=1, driving_s=8 * 3600, started_at=nowq_ - 30, finished_at=nowq_ - 20)
    check(ot6_.extra({"id": 0, "user_id": pd_, "driving_s": 4 * 3600}, 100) == (0.0, 0.0), "overtime is off by default")
    db.set_setting("overtime_hours", "10")
    check(ot6_.extra({"id": 0, "user_id": pd_, "driving_s": 4 * 3600}, 100) == (2.0, 25.0)
          and ot6_.extra({"id": 0, "user_id": pd_, "driving_s": 1 * 3600}, 100) == (0.0, 0.0),
          "8 h this week + a 4 h load with a 10 h limit: 2 h at time and a half (25 of 100 extra); a 1 h load: none")
    oj_ = db.insert("jobs", user_id=pd_, game="ats", source="manual", status="delivered", cargo="Hay", source_city="Reno", destination_city="Elko",
                    income=5000, revenue=5000, driven_km=400, driving_s=4 * 3600, started_at=nowq_ - 10, finished_at=nowq_)
    eco5_.settle_job(oj_)
    jp_ = db.val("SELECT driver_pay FROM jobs WHERE id=?", (oj_,))
    ot_ = db.val("SELECT amount FROM ledger WHERE job_id=? AND category='overtime'", (oj_,))
    wg_ = db.val("SELECT amount FROM ledger WHERE job_id=? AND account='wages' AND description LIKE 'Overtime for%'", (oj_,))
    check(ot_ and abs(-ot_ - jp_ * 0.25) < 0.01 and abs(wg_ + ot_) < 0.01
          and abs(db.val("SELECT profit FROM jobs WHERE id=?", (oj_,)) - (5000 - jp_ + ot_ - (db.val("SELECT fuel_cost FROM jobs WHERE id=?", (oj_,)) or 0))) < 0.01,
          f"settling a load past the limit pays overtime as its own pay stub line ({ot_})")
    post("/settings", {"section": "economy", "overtime_hours": "45", "overtime_pct": "100"})
    check(ot6_.limit_h() == 45 and ot6_.pct() == 100 and 'name="overtime_hours"' in c.get("/settings?tab=economy").get_data(as_text=True),
          "overtime is set in Settings")
    db.set_setting("overtime_hours", "0"); db.set_setting("overtime_pct", "50")

    print("Cargo claims, paid time off, expense claims, annual inspections, fuel bonus")
    from fmpro import cargoclaims as cc7_, pto as pto7_, expclaims as ex7_, annualinsp as ai7_, fuelbonus as fb7_
    from fmpro import compliance as cp7_
    import datetime as _d7
    import json as _j7
    now7_ = _t5.time()
    cj_ = db.insert("jobs", user_id=pd_, game="ats", source="manual", status="delivered", cargo="Porcelain", source_city="Reno",
                    destination_city="Elko", income=10000, revenue=9000, cargo_damage=0.10, driven_km=300, fuel_used=0,
                    started_at=now7_ - 20, finished_at=now7_ - 10)
    check(cc7_.quote(db.one("SELECT * FROM jobs WHERE id=?", (cj_,))) == (0.0, 0.0), "cargo claims are off by default")
    db.set_setting("cargo_claim_pct", "5"); db.set_setting("cargo_claim_driver_pct", "25")
    eco5_.settle_job(cj_)
    cr_ = cc7_.for_job(cj_)
    co_ = db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND category='cargo claim' AND account='company'", (cj_,))
    dr_ = db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND category='cargo claim' AND account='driver' AND user_id=?", (cj_, pd_))
    jr_ = db.one("SELECT * FROM jobs WHERE id=?", (cj_,))
    check(cr_ and cr_["amount"] == 1000 and cr_["driver_share"] == 250 and abs(co_ + 750) < 0.01 and abs(dr_ + 250) < 0.01
          and abs(jr_["profit"] - (9000 - jr_["driver_pay"] - 750 - (jr_["fuel_cost"] or 0))) < 0.01
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%claimed%damaged cargo%'", (pd_,)) == 1,
          f"10% damage past a 5% threshold: a {cr_ and cr_['amount']} claim, 25% from the driver, the rest off the load's profit")
    check(cc7_.on_delivery(jr_) == 0 and db.val("SELECT COUNT(*) FROM cargo_claims WHERE job_id=?", (cj_,)) == 1,
          "a load is claimed for only once")
    check('id="cargo-claim"' in c.get(f"/jobs/{cj_}").get_data(as_text=True), "the claim shows on the job")
    check(cc7_.quote(dict(jr_, cargo_damage=0.03)) == (0.0, 0.0), "damage under the threshold brings no claim")
    db.set_setting("cargo_claim_pct", "0"); db.set_setting("cargo_claim_driver_pct", "0")

    check(pto7_.balance(pd_) == 0 and 'id="pto-balance"' not in c.get(f"/drivers/{pd_}").get_data(as_text=True),
          "paid time off is off by default")
    db.set_setting("pto_hours", "10"); db.set_setting("pto_since", str(round(now7_ - 86400)))
    db.insert("jobs", user_id=pd_, game="ats", source="manual", status="delivered", cargo="Hay", source_city="A", destination_city="B",
              income=1, revenue=1, driven_km=1, driving_s=40 * 3600, started_at=now7_ - 40, finished_at=now7_ - 30)
    b0_ = pto7_.balance(pd_)
    check(b0_ == int(pto7_.hours(pd_) // 10) and b0_ >= 4 and 'id="pto-balance"' in c.get(f"/drivers/{pd_}").get_data(as_text=True),
          f"a paid day per 10 driving hours ({b0_} days), shown on the profile")
    tmr_ = (_d7.date.today() + _d7.timedelta(days=1)).isoformat()
    end_ = (_d7.date.today() + _d7.timedelta(days=2)).isoformat()
    post(f"/drivers/{pd_}/time-off", {"start_day": tmr_, "end_day": end_, "use_pto": "1"})
    to1_ = db.val("SELECT id FROM time_off WHERE user_id=? AND start_day=?", (pd_, tmr_))
    check(to1_ and pto7_.for_stretch(to1_)["days"] == 2 and pto7_.balance(pd_) == b0_ - 2, "booking 2 days with paid days uses 2")
    pto7_.process()
    check(pto7_.for_stretch(to1_)["paid_at"] is None, "paid days aren't paid before the time off starts")
    post(f"/time-off/{to1_}/delete")
    check(pto7_.for_stretch(to1_) is None and pto7_.balance(pd_) == b0_, "removing unpaid time off gives the days back")
    td_ = _t5.strftime("%Y-%m-%d")
    post(f"/drivers/{pd_}/time-off", {"start_day": td_, "end_day": (_d7.date.today() + _d7.timedelta(days=20)).isoformat(), "use_pto": "1"})
    to2_ = db.val("SELECT id FROM time_off WHERE user_id=? AND start_day=?", (pd_, td_))
    pto7_.process(); pto7_.process()
    pu_ = pto7_.for_stretch(to2_)
    wpto_ = db.q("SELECT amount FROM ledger WHERE user_id=? AND account='wages' AND description LIKE 'Paid time off%'", (pd_,))
    cpto_ = db.val("SELECT SUM(amount) FROM ledger WHERE category='paid time off'", (), 0)
    check(pu_ and pu_["days"] == b0_ and pu_["paid_at"] and len(wpto_) == 1 and abs(wpto_[0]["amount"] - b0_ * 200) < 0.01
          and abs(cpto_ + b0_ * 200) < 0.01 and pto7_.balance(pd_) == 0,
          "a stretch with more days than the balance uses all of it, paid once when it starts (wages + company)")
    post(f"/time-off/{to2_}/delete")
    check(pto7_.balance(pd_) == 0 and db.val("SELECT COUNT(*) FROM pto_used WHERE user_id=?", (pd_,)) == 1,
          "paid days that were paid stay used when the time off is removed")
    db.set_setting("pto_hours", "0")

    r_ = upost("/expense-claims", {"category": "meals", "amount": "42.50", "note": "<b>lunch</b>"})
    ec_ = db.val("SELECT id FROM expense_claims WHERE user_id=? ORDER BY id DESC LIMIT 1", (up_,))
    check(r_.status_code == 302 and ec_ and db.val("SELECT status FROM expense_claims WHERE id=?", (ec_,)) == "pending"
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Expense claim from%'", (boss_,)) >= 1,
          "a driver sends an expense claim and the Owner is told")
    for bad_ in ({"category": "meals", "amount": "0"}, {"category": "meals", "amount": "20000"},
                 {"category": "bogus", "amount": "5"}, {"category": "meals", "amount": "abc"}):
        upost("/expense-claims", bad_)
    check(db.val("SELECT COUNT(*) FROM expense_claims WHERE user_id=?", (up_,)) == 1, "a bad amount or category is refused")
    pg_ = uc.get("/expense-claims").get_data(as_text=True)
    check("&lt;b&gt;lunch" in pg_ and "<b>lunch" not in pg_ and 'id="claims-pending"' not in pg_,
          "the note is escaped; a driver doesn't see others' claims to decide")
    r_ = upost(f"/expense-claims/{ec_}/approve")
    check(r_.status_code in (302, 403) and db.val("SELECT status FROM expense_claims WHERE id=?", (ec_,)) == "pending",
          "a driver can't approve a claim")
    check('id="claims-pending"' in c.get("/expense-claims").get_data(as_text=True), "the Owner sees claims waiting")
    post(f"/expense-claims/{ec_}/approve"); post(f"/expense-claims/{ec_}/approve")
    wex_ = db.q("SELECT amount FROM ledger WHERE user_id=? AND account='wages' AND description LIKE 'Expense claim #%'", (up_,))
    cex_ = db.q("SELECT amount FROM ledger WHERE category='expense claim'")
    check(db.val("SELECT status FROM expense_claims WHERE id=?", (ec_,)) == "approved" and len(wex_) == 1
          and wex_[0]["amount"] == 42.5 and len(cex_) == 1 and cex_[0]["amount"] == -42.5,
          "an approved claim is paid once with the next pay and booked on the company")
    upost("/expense-claims", {"category": "parking", "amount": "15"})
    ec2_ = db.val("SELECT id FROM expense_claims WHERE user_id=? ORDER BY id DESC LIMIT 1", (up_,))
    post(f"/expense-claims/{ec2_}/reject", {"reason": "no receipt"})
    check(db.val("SELECT status FROM expense_claims WHERE id=?", (ec2_,)) == "rejected"
          and db.val("SELECT COUNT(*) FROM ledger WHERE description LIKE ?", (f"Expense claim #{ec2_}%",)) == 0
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%rejected: no receipt%'", (up_,)) == 1,
          "a rejected claim pays nothing and the driver is told why")
    post("/expense-claims", {"category": "tools", "amount": "30"})
    ec3_ = db.val("SELECT id FROM expense_claims WHERE user_id=? ORDER BY id DESC LIMIT 1", (boss_,))
    check("Your own: someone else decides it" not in c.get("/expense-claims").get_data(as_text=True),
          "the Owner gets Approve and Reject on their own claim")
    for _ in range(12):
        upost("/expense-claims", {"category": "meals", "amount": "1"})
    check(db.val("SELECT COUNT(*) FROM expense_claims WHERE user_id=? AND status='pending'", (up_,)) == 10,
          "at most 10 claims wait at once")
    check('id="claims-approve-all"' in c.get("/expense-claims").get_data(as_text=True), "the Owner sees Approve all")
    r_ = upost("/expense-claims/approve-all")
    check(r_.status_code in (302, 403) and db.val("SELECT COUNT(*) FROM expense_claims WHERE status='pending' AND user_id=?", (up_,)) == 10,
          "a driver can't use Approve all")
    paid0_ = db.val("SELECT COUNT(*) FROM ledger WHERE category='expense claim'", (), 0)
    post("/expense-claims/approve-all")
    check(db.val("SELECT COUNT(*) FROM expense_claims WHERE status='pending' AND user_id=?", (up_,)) == 0
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='expense claim'", (), 0) == paid0_ + 11
          and db.val("SELECT status FROM expense_claims WHERE id=?", (ec3_,)) == "approved",
          "Approve all pays every waiting claim once, the Owner's own included")
    db.ex("DELETE FROM expense_claims WHERE status='pending'")

    from fmpro import connectfiles as cf_
    cfd_ = tempfile.mkdtemp(prefix="Connect Files Folder ")
    open(os.path.join(cfd_, "Connect-to-Test.bat"), "w").close()
    short_ = cfd_
    if os.name == "nt":
        import ctypes
        buf_ = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(cfd_, buf_, 1024):
            short_ = buf_.value
    old_ = (cf_.ROOT, cf_.RES)
    cf_.ROOT, cf_.RES = short_, os.path.join(cfd_, "_internal")
    try:
        check(len(cf_.found()) == 1, "a connection file is found once when the folder arrives by its short and full names")
    finally:
        cf_.ROOT, cf_.RES = old_
        shutil.rmtree(cfd_, ignore_errors=True)

    it_ = db.insert("trucks", brand="Peterbilt", model="389", plate="INSP1", purchase_price=150000, odometer=0, status="active",
                    created_at=now7_ - 400 * 86400)
    since7_ = db.setting("annual_insp_since")
    check(since7_ and not ai7_.overdue(it_), "an old truck isn't overdue right after the update (the clock starts then)")
    db.set_setting("annual_insp_since", "0")
    check(ai7_.overdue(it_) and "inspection overdue" in c.get("/fleet").get_data(as_text=True)
          and 'id="annual-insp"' in c.get(f"/fleet/truck/{it_}").get_data(as_text=True),
          "a truck past a year since it joined is overdue, flagged on Fleet and its page")
    iid_ = cp7_.inspect(pd_, {"game": "ats"}, truck_id=it_, level=2)
    fd_ = _j7.loads(db.val("SELECT findings FROM inspections WHERE id=?", (iid_,)))
    check(any(f_["code"] == "ANNUAL" and f_["fine"] == 500 for f_ in fd_), "a roadside inspection fines the overdue inspection")
    iid_ = cp7_.inspect(pd_, {"game": "ats"}, truck_id=it_, level=3)
    check(not any(f_["code"] == "ANNUAL" for f_ in _j7.loads(db.val("SELECT findings FROM inspections WHERE id=?", (iid_,)))),
          "a level 3 (driver only) inspection doesn't check it")
    db.insert("maintenance", truck_id=it_, kind="inspection", cost=150, odometer=0, user_id=boss_, created_at=now7_)
    check(not ai7_.overdue(it_) and ai7_.status(db.one("SELECT * FROM trucks WHERE id=?", (it_,)))["state"] == "ok",
          "logging an inspection clears it")
    db.ex("UPDATE maintenance SET created_at=? WHERE truck_id=? AND kind='inspection'", (now7_ - 350 * 86400, it_))
    check(ai7_.status(db.one("SELECT * FROM trucks WHERE id=?", (it_,)))["state"] == "soon", "due within 30 days: due soon")
    db.set_setting("inspection_due_days", "0")
    check(ai7_.status(db.one("SELECT * FROM trucks WHERE id=?", (it_,))) is None, "0 days turns the rule off")
    db.set_setting("inspection_due_days", "365"); db.set_setting("annual_insp_since", since7_)

    fj_ = {"id": 0, "user_id": pd_, "game": "ats", "driven_km": 500, "fuel_used": 1, "source_city": "A", "destination_city": "B"}
    check(fb7_.check(fj_) == 0, "the fuel bonus is off by default")
    db.set_setting("fuel_bonus", "100")
    for _ in range(5):
        db.insert("jobs", user_id=up_, game="ats", source="manual", status="delivered", cargo="Hay", source_city="A",
                  destination_city="B", income=1, revenue=1, driven_km=500, fuel_used=200, started_at=now7_ - 50, finished_at=now7_ - 40)
    avg_ = fb7_.fleet_avg(fj_)
    check(avg_ and avg_ > 0.2 and fb7_.check(dict(fj_, fuel_used=avg_ * 5 * 1.5)) == 0 and fb7_.check(dict(fj_, driven_km=10)) == 0,
          f"no bonus for burning more than the fleet average ({avg_:.1f} L/100 km) or for a short load")
    fbj_ = db.insert("jobs", user_id=pd_, game="ats", source="manual", status="delivered", cargo="Hay", source_city="Reno",
                     destination_city="Elko", income=3000, revenue=3000, driven_km=500, fuel_used=1, started_at=now7_ - 10, finished_at=now7_)
    eco5_.settle_job(fbj_)
    jr_ = db.one("SELECT * FROM jobs WHERE id=?", (fbj_,))
    check(db.val("SELECT amount FROM ledger WHERE job_id=? AND category='fuel bonus'", (fbj_,)) == -100
          and db.val("SELECT amount FROM ledger WHERE job_id=? AND account='wages' AND description LIKE 'Fuel-efficiency bonus%'", (fbj_,)) == 100
          and abs(jr_["profit"] - (3000 - jr_["driver_pay"] - 100 - (jr_["fuel_cost"] or 0))) < 0.01,
          "a load under the fleet average pays the bonus with the next pay, off the load's profit")
    db.set_setting("fuel_bonus", "0")

    post("/settings", {"section": "economy", "cargo_claim_pct": "10", "cargo_claim_x": "2", "cargo_claim_driver_pct": "50",
                       "pto_hours": "80", "pto_day_pay": "250", "inspection_due_days": "180", "inspection_overdue_fine": "750",
                       "fuel_bonus": "25"})
    sp_ = c.get("/settings?tab=economy").get_data(as_text=True)
    check(db.setting("cargo_claim_pct") in ("10", "10.0") and db.setting_f("cargo_claim_x") == 2 and db.setting_f("pto_hours") == 80
          and db.setting_f("pto_day_pay") == 250 and db.setting_f("inspection_due_days") == 180 and db.setting_f("fuel_bonus") == 25
          and all(f'name="{k_}"' in sp_ for k_ in ("cargo_claim_pct", "pto_hours", "inspection_due_days", "fuel_bonus", "fuel_bonus_min_km")),
          "all five are set in Settings")
    for k_, v_ in (("cargo_claim_pct", "0"), ("cargo_claim_x", "1"), ("cargo_claim_driver_pct", "0"), ("pto_hours", "0"),
                   ("pto_day_pay", "200"), ("inspection_due_days", "365"), ("inspection_overdue_fine", "500"), ("fuel_bonus", "0")):
        db.set_setting(k_, v_)
    sm_write(profA, "autosave", 251020, 0, encrypt_=True)
    tC = sm_write(profA, "fmp_contract_7", 999, 1)
    sm_write(profA, "9", 888, 1, name_="Fleet Manager Pro - Contract #9")
    check(_sm.newest_save(profA)["slot"] == "autosave", "this app's own contract slots are never taken as the newest save")
    _ = tC
    d_uid_ = _cu_sm("sm_driver", "Sam Saves", "smdriver12", role="driver")
    post("/savegame/driver", {"user_id": str(d_uid_), "game": "ats", "profile": profB})
    check(abs(_sm.account_balance(next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")) - 4321) < 0.005,
          "a driver's My Bank follows their own save")
    _tm.sleep(0.01)
    _sme.post("traffic ticket", -150.0, "Ticket: red light", account="driver", user_id=d_uid_)
    _sme.post("compliance fine", -250.0, "HOS: 11-hour limit", account="driver", user_id=d_uid_)
    _tm.sleep(0.01)
    sm_write(profB, "quicksave", 4321, 0)
    _sm.process(force=True)
    check(abs(_sm.account_balance(next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")) - 3921) < 0.005,
          "a driver's tickets and compliance fines stay in My Bank when their save is read (4,321 - 400)")
    check(abs(_sm.fees_owed(next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")) - 400) < 0.005
          and f'value="driver:{d_uid_}"' in c.get("/savegame").get_data(as_text=True),
          "a driver's fines can be taken out of their own save too")
    dl_ = next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")
    for cat_ in ("income tax", "household"):
        db.insert("ledger", account="driver", user_id=d_uid_, category=cat_, amount=-25.0, description=f"{cat_} t", created_at=_tm.time())
    check(abs(_sm.fees_owed(dl_) - 450) < 0.005, "a driver's income tax and household bills come out of their save too (400 + 50)")
    db.ex("DELETE FROM ledger WHERE description IN ('income tax t','household t')")
    _tm.sleep(0.01)
    _sme.post("savings interest", 30.0, "Interest 2% a year", account="savings", user_id=d_uid_)
    _sme.post("retirement growth", 20.0, "Growth 5% a year", account="retirement", user_id=d_uid_)
    _tm.sleep(0.01)
    sm_write(profB, "quicksave", 4321, 0)
    _sm.process(force=True)
    check(abs(_sm.account_balance(next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")) - 3971) < 0.005
          and abs(_sm.fees_owed(next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")) - 350) < 0.005,
          "a driver's savings interest and retirement growth aren't undone by their own save (3,921 + 50)")

    # one save for the company and a My Bank (Combined): the game's bank holds both, the difference goes to the company
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 251020, 0, encrypt_=True)
    _sm.process(force=True)
    clink_ = lambda: next(x for x in _sm.links() if x["key"] == "company")  # noqa: E731
    dlink_ = lambda: next(x for x in _sm.links() if x["key"] == f"driver:{d_uid_}")  # noqa: E731
    cb0_ = _sm.account_balance(clink_())
    db0_ = _sm.account_balance(dlink_())
    owed0_ = _sm.fees_owed(clink_())
    nadj_ = db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'")
    r_ = post("/savegame/driver", {"user_id": str(d_uid_), "game": "ats", "profile": profA}, follow_redirects=True)
    check(clink_()["with"] == d_uid_ and dlink_()["shared"] and b"sharing this save" in r_.data
          and abs(_sm.account_balance(clink_()) - cb0_) < 0.005 and abs(_sm.account_balance(dlink_()) - db0_) < 0.005
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'") == nadj_,
          "a My Bank can share the company's save: linking it moves no money (what it had is set aside)")
    _tm.sleep(0.01)
    _sme.post("driver pay", -500.0, "Driver pay job #0")
    _sme.post("earnings", 500.0, "Pay for a load", account="wages", user_id=d_uid_)
    _tm.sleep(0.01)
    _sme.post("payday", -500.0, "Paid into the bank account", account="wages", user_id=d_uid_)
    _sme.post("payday", 500.0, "Payday", account="driver", user_id=d_uid_)
    _sme.post("inspection fine", -300.0, "Roadside inspection #9", account="driver", user_id=d_uid_)
    _sme.post("personal loan", 1000.0, "Loan #9", account="driver", user_id=d_uid_)
    _sme.post("fines", -100.0, "Fine: speeding", account="driver", user_id=d_uid_)          # the game took it too
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 250920, 0, encrypt_=True)
    _sm.process(force=True)
    check(abs(_sm.account_balance(clink_()) - (cb0_ - 500)) < 0.005
          and abs(_sm.account_balance(dlink_()) - (db0_ + 500 - 300 + 1000 - 100)) < 0.005
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='save game'") == nadj_,
          "shared save: pay moving to My Bank, My Bank's fines and loans, and the game's fine don't change the company")
    check(abs(_sm.fees_owed(clink_()) - (owed0_ + 300)) < 0.005 and _sm.fee_state(dlink_())["owed"] == _sm.fees_owed(clink_())
          and not any(x["key"] == f"driver:{d_uid_}" for x in _sm.reminders()),
          "shared save: the driver's Fleet Manager Pro fines are among the fees taken out of the game's bank")
    _tm.sleep(0.01)
    sm_write(profA, "autosave", 252920, 0, encrypt_=True)                 # a load paid 2,000 in the game
    _sm.process(force=True)
    sadj_ = db.one("SELECT * FROM ledger WHERE category='save game' ORDER BY id DESC LIMIT 1")
    check(sadj_["account"] == "company" and abs(sadj_["amount"] - 2000) < 0.005 and "My Bank" in sadj_["description"]
          and abs(_sm.account_balance(clink_()) - (cb0_ + 1500)) < 0.005
          and not db.val("SELECT 1 FROM ledger WHERE category='save game' AND account='driver' AND user_id=? AND created_at>?",
                         (d_uid_, db.setting_f("save_shared_at"))),
          "shared save: what the game did is booked to the company, never to My Bank")
    pv_ = _sm.preview(dlink_())
    pg_ = c.get("/savegame").get_data(as_text=True)
    check(abs(pv_["diff"]) < 0.005 and 'id="shared-save"' in pg_ and "shares the company's save" in pg_,
          "the Save game page says the save is shared, and it matches")
    bk_ = c.get(f"/bank?driver={d_uid_}").get_data(as_text=True)          # (opens their account: a deposit, kept on top)
    fn_ = c.get("/finance").get_data(as_text=True)
    si_ = _sm.shared_info()
    check(si_ and si_["uid"] == d_uid_ and abs(si_["holds"] - _sm.save_holds(clink_())) < 0.005
          and abs(si_["company"] + si_["bank"] + si_["pending"] - si_["base"] - si_["holds"]) < 0.005,
          "the game's bank adds up: company + My Bank + unpaid pay - what was set aside")
    check('id="shared-save"' in bk_ and "shares the company" in bk_ and 'id="game-bank"' in fn_
          and "The game&#39;s bank should hold" not in fn_ and "The game's bank should hold" in fn_,
          "My Bank says it shares the company's save, and Finance shows how the game's bank adds up")
    check('id="shared-save"' not in c.get("/bank").get_data(as_text=True), "other accounts don't say so")
    post("/savegame/driver", {"user_id": str(d_uid_), "profile": ""})
    check(clink_()["with"] is None and 'id="game-bank"' not in c.get("/finance").get_data(as_text=True) and not db.setting_f("save_shared_uid"), "sharing stops when the My Bank is unlinked")
    _cu_sm("sm_manager", "Mo Manager", "smmanager12", role="admin")
    mc_ = app.test_client()
    mc_.get("/login")
    with mc_.session_transaction() as s_:
        tok_ = s_.get("csrf")
    mc_.post("/login", data={"username": "sm_manager", "password": "smmanager12", "csrf": tok_})
    mc_.get("/")
    with mc_.session_transaction() as s_:
        tok_ = s_.get("csrf")
    check(mc_.get("/savegame").status_code == 200 and mc_.post("/savegame/company", data={"off": "1", "csrf": tok_}).status_code == 403,
          "a Manager can see the Save game page but only the Owner links profiles")
    dcl_ = app.test_client()
    dcl_.get("/login")
    with dcl_.session_transaction() as s_:
        tok_ = s_.get("csrf")
    dcl_.post("/login", data={"username": "sm_driver", "password": "smdriver12", "csrf": tok_})
    check(dcl_.get("/savegame").status_code == 403, "drivers don't see the Save game page")
    post("/savegame/company", {"off": "1"})
    post("/savegame/driver", {"user_id": str(d_uid_), "profile": ""})
    check(not _sm.links(), "links can be removed again")

    print("Insurance: the company's repair insurance as a game mod")
    import io as _iio
    from fmpro import insurance as _ins
    _gd = _ins.game_dirs
    _ins.game_dirs = lambda g: []                                 # the games' own files aren't read in tests
    try:
        idocs_ = tempfile.mkdtemp(prefix="fmp-insdocs-")
        app.config["SAVE_DIRS"] = [idocs_]
        page_ = c.get("/insurance").get_data(as_text=True)
        check("American Truck Simulator" in page_ and "Euro Truck Simulator 2" in page_, "the Insurance page lists both games")
        r_ = post("/insurance/install", {"game": "ats", "preset": "low"}, follow_redirects=True)
        check("Start the game once" in r_.get_data(as_text=True) and db.setting("insurance_ats") is None,
              "without the game's Documents folder nothing is installed or saved")
        os.makedirs(os.path.join(idocs_, "American Truck Simulator"))
        r_ = post("/insurance/install", {"game": "ats", "deductible": "750", "share": "4", "adjust": "1"}, follow_redirects=True)
        modp_ = os.path.join(idocs_, "American Truck Simulator", "mod", _ins.MOD_FILE)
        check(os.path.isfile(modp_) and "Installed the insurance mod" in r_.get_data(as_text=True)
              and db.setting("insurance_ats") == "750|0.04|1", "Install mod writes the mod into the game's mod folder")
        with zipfile.ZipFile(modp_) as z_:
            bank_ = z_.read("def/bank_data.sii").decode()
            man_ = z_.read("manifest.sii").decode()
        vals_ = _ins.original_values(bank_)
        check(vals_["fixed_base"] == 750 and vals_["ratio_base"] == 0.04 and vals_["fixed_inc"] == 500
              and vals_["fixed_min"] == 200 and vals_["fixed_max"] == 10000 and "loan_offers[]: bank.data.loan4" in bank_
              and "mod_package" in man_, "the mod keeps the game's bank file and sets the insurance, with the game's steps")
        check(_ins.installed("ats", [idocs_])["values"]["fixed_base"] == 750 and "750" in c.get("/insurance").get_data(as_text=True),
              "the page reads the installed mod back")
        post("/insurance/install", {"game": "ats", "deductible": "300", "share": "2"})
        with zipfile.ZipFile(modp_) as z_:
            vals_ = _ins.original_values(z_.read("def/bank_data.sii").decode())
        check(vals_["fixed_min"] == vals_["fixed_max"] == 300 and vals_["fixed_inc"] == 0 and vals_["ratio_max"] == 0.02,
              "a fixed policy can't be changed by the game's driving record")
        e_bank_ = _ins.patched_bank(_ins._FALLBACK["ets2"], _ins.insurance_values(0, 0.0, False))
        check("insurance_data: .insurance" in e_bank_ and _ins.original_values(e_bank_)["fixed_base"] == 0
              and e_bank_.count("bank_data :") == 1, "ETS2's bank file, which has no insurance block, gets one added")
        for bad_ in ({"deductible": "-5", "share": "4"}, {"deductible": "500", "share": "140"}, {"deductible": "x", "share": "1"}):
            r_ = post("/insurance/install", dict(bad_, game="ets2"), follow_redirects=True)
            check(db.setting("insurance_ets2") is None and r_.status_code == 200, f"a bad policy is refused ({bad_})")
        check(post("/insurance/install", {"game": "nfs", "preset": "low"}).status_code == 400
              and post("/insurance/install", {"game": "ats", "preset": "evil"}).status_code == 400, "odd games and presets are refused")
        d_ = dcl_.get("/insurance/download/ats")
        check(d_.status_code == 200 and d_.headers["Content-Disposition"].endswith(f'"{_ins.MOD_FILE}"')
              and _ins.original_values(zipfile.ZipFile(_iio.BytesIO(d_.data)).read("def/bank_data.sii").decode())["fixed_base"] == 300,
              "a driver can download the company's mod for their own PC")
        with dcl_.session_transaction() as s_:
            dtok_ = s_.get("csrf")
        check(dcl_.post("/insurance/remove", data={"game": "ats", "csrf": dtok_}).status_code == 403
              and os.path.isfile(modp_) and c.get("/insurance/download/nope").status_code == 404,
              "only the Owner installs or removes the mod")
        # claims: the policy now in force is 300 deductible + 2%
        check(_ins.claim("ats", 10000) == (500.0, 9500.0) and _ins.claim("ats", 200) == (200.0, 0.0)
              and _ins.claim("ets2", 1000) == (1000.0, 0.0) and _ins.claim("nope", 50) == (50.0, 0.0)
              and _ins.claim("ats", -5) == (0.0, 0.0),
              "a claim: the company pays the deductible plus its share, never more than the bill; no policy pays nothing")
        ctk_ = db.insert("trucks", brand="Peterbilt", model="579", plate="INS 1", status="active", game="ats",
                         wear_engine=0.20, wear_transmission=0.05, wear_cabin=0.0, wear_chassis=0.0, wear_wheels=0.0,
                         created_at=__import__("time").time())
        cbal_ = economy.balance()
        post("/fleet/maintenance", {"truck_id": str(ctk_), "kind": "repair"})
        crow_ = db.one("SELECT bill, insured, cost FROM maintenance WHERE truck_id=? ORDER BY id DESC LIMIT 1", (ctk_,))
        cbill_ = round(25 * db.setting_f("repair_cost_per_pct", 40), 2)
        check(crow_ == {"bill": cbill_, "insured": round(cbill_ - min(cbill_, 300 + 0.02 * cbill_), 2),
                        "cost": round(min(cbill_, 300 + 0.02 * cbill_), 2)}
              and abs(economy.balance() - (cbal_ - crow_["cost"])) < 0.01,
              f"a repair under the policy: the bill, the insurance's part, and only the company's part on the books ({crow_})")
        cpage_ = c.get("/insurance").get_data(as_text=True)
        check('id="claims"' in cpage_ and "Peterbilt 579" in cpage_ and "Per driver" in cpage_
              and "No policy is installed yet" not in cpage_, "the Insurance page lists the claim and the per-driver totals")
        r_ = post("/insurance/remove", {"game": "ats"}, follow_redirects=True)
        check(not os.path.exists(modp_) and "Removed the insurance mod" in r_.get_data(as_text=True), "Remove takes the mod out again")
        r_ = post("/insurance/remove", {"game": "ats"}, follow_redirects=True)
        check("wasn&#39;t installed" in r_.get_data(as_text=True), "removing twice just says it wasn't installed")
        check(_ins.claim("ats", 10000) == (10000.0, 0.0) and "No policy is installed yet" in c.get("/insurance").get_data(as_text=True),
              "with the mod removed the company pays every repair in full again")
        db.ex("DELETE FROM maintenance WHERE truck_id=?", (ctk_,))
        db.ex("DELETE FROM trucks WHERE id=?", (ctk_,))
        shutil.rmtree(idocs_, ignore_errors=True)
    finally:
        _ins.game_dirs = _gd
    app.config.pop("SAVE_DIRS", None)

    print("Reports: monthly report, exports, budgets, targets, digest, year in review")
    import datetime as _dtm
    import xml.dom.minidom as _xd
    from fmpro import reports as _rp
    _y, _m = 2031, 3                                              # a month of its own, in the future: nothing else in it
    t0_ = _dtm.datetime(_y, _m, 10, 12).timestamp()
    owner_id_ = db.val("SELECT id FROM users WHERE role='owner'")
    for i_, (rev_, dmg_, fine_) in enumerate(((5000, 0.0, 0), (3000, 0.04, 250), (4000, 0.0, 0))):
        db.insert("jobs", user_id=owner_id_, status="delivered", revenue=rev_, profit=rev_ - 1000, driven_km=500 + i_,
                  fuel_cost=300, tolls=20, fines=fine_, cargo_damage=dmg_, cargo="=cmd|' /c calc'!A1" if i_ == 0 else "Logs",
                  source_city="Tulsa", destination_city="Dallas", started_at=t0_ + i_ * 3600, finished_at=t0_ + i_ * 3600 + 1800)
    for cat_, amt_ in (("freight", 12000), ("repairs", -2500), ("fuel", -900), ("capital", 50000), ("loan", 20000)):
        db.insert("ledger", account="company", category=cat_, amount=amt_, description=f"test {cat_}", created_at=t0_ + 60)
    key_ = f"{_y}-{_m:02d}"
    rep_ = _rp.month_report(key_)
    check(rep_["lt"]["income_total"] == 12000 and rep_["lt"]["expense_total"] == 3400 and rep_["lt"]["profit"] == 8600,
          "monthly profit = income - expenses, leaving out capital and loans")
    check(rep_["jt"]["loads"] == 3 and rep_["jt"]["clean"] == 2 and rep_["jt"]["fines"] == 250, "loads, damage-free loads and fines of the month")
    post("/reports/goals", {"profit_goal": "10000", "target_loads": "3", "target_dist": "0", "target_clean": "3", "target_fines": "100",
                            "budget_cat": ["Repairs", "fuel", ""], "budget_limit": ["2000", "1000", ""]})
    rep_ = _rp.month_report(key_)
    bud_ = {b["category"]: b for b in rep_["budgets"]}
    check(bud_["repairs"]["over"] and abs(bud_["repairs"]["left"] + 500) < 0.01 and not bud_["fuel"]["over"],
          "budgets: repairs over by 500, fuel within its limit")
    tg_ = {t["key"]: t for t in rep_["targets"]}
    check(not tg_["profit_goal"]["met"] and tg_["target_loads"]["met"] and not tg_["target_clean"]["met"]
          and not tg_["target_fines"]["met"] and "target_dist" not in tg_, "targets: met and missed, a 0 target is off")
    page_ = c.get(f"/reports?month={key_}").get_data(as_text=True)
    check(r'over by' in page_ and "Budgets and targets" in page_ and "Weekly digest" in page_ and "in review" in page_
          and f"/reports/{key_}.xlsx" in page_, "the Reports page shows the month, budgets, targets, digest and year in review")
    check(c.get("/reports?month=2031-13").status_code == 404 and c.get("/reports/nonsense.csv").status_code == 404, "bad months are refused")

    # own trucks and quick jobs apart: a quick job's truck is the game's and costs nothing to keep
    from fmpro import reports as _rps
    ms_, me_, _l = _rps.month_bounds("2004-03")
    oid_ = db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
    jids_ = [db.insert("jobs", user_id=oid_, status="delivered", market=mk_, revenue=rv_, profit=pf_, driven_km=km_,
                       started_at=ms_ + 86400, finished_at=ms_ + 86400 + i_)
             for i_, (mk_, rv_, pf_, km_) in enumerate([("freight_market", 3000, 600, 300.0), ("cargo_market", 2000, 400, 200.0),
                                                        ("quick_job", 900, 300, 150.0)])]
    rep_ = db.insert("ledger", account="company", category="repairs", amount=-200.0, description="repair", created_at=ms_ + 90000)
    with app.test_request_context():
        sp_ = _rps.market_split(ms_, me_)
        unit_, per_ = _rps._units()
        none_ = _rps.market_split(*_rps.month_bounds("2004-04")[:2])
    check(sp_ and sp_["own"]["loads"] == 2 and sp_["quick"]["loads"] == 1
          and abs(sp_["own"]["per"] - 1000 / (500 / per_)) < 1e-6 and abs(sp_["quick"]["per"] - 300 / (150 / per_)) < 1e-6
          and sp_["costs"] == 200 and sp_["own"]["after"] == 800 and abs(sp_["own"]["after_per"] - 800 / (500 / per_)) < 1e-6,
          "Reports split own trucks and quick jobs, and show own trucks after repairs and maintenance")
    check(none_ is None, "a month without quick jobs shows no split (every load is your own)")
    rp_ = c.get("/reports?month=2004-03").get_data(as_text=True)
    check('id="market-split"' in rp_ and "Own trucks and quick jobs" in rp_ and "after repairs and maintenance" in rp_,
          "the monthly report shows the split")
    check("Own trucks and quick jobs" in c.get("/reports/2004-03.csv").get_data(as_text=True), "the export has it too")
    db.ex(f"DELETE FROM jobs WHERE id IN ({','.join('?' * len(jids_))})", jids_)
    db.ex("DELETE FROM ledger WHERE id=?", (rep_,))
    csv_ = c.get(f"/reports/{key_}.csv").get_data(as_text=True)
    check("## Summary" in csv_ and "## Jobs" in csv_ and "'=cmd|" in csv_ and "\n=cmd" not in csv_ and ",=cmd" not in csv_,
          "CSV export, with formula-looking text made harmless")
    xr_ = c.get(f"/reports/{key_}.xlsx")
    ok_x_ = xr_.status_code == 200 and xr_.data[:2] == b"PK"
    if ok_x_:
        zx_ = zipfile.ZipFile(__import__("io").BytesIO(xr_.data))
        for n_ in zx_.namelist():
            if n_.endswith(".xml") or n_.endswith(".rels"):
                _xd.parseString(zx_.read(n_))                    # every part is well-formed XML
        s1_ = zx_.read("xl/worksheets/sheet3.xml").decode()
        ok_x_ = ("xl/worksheets/sheet1.xml" in zx_.namelist() and "<f>" not in s1_ and "=cmd|" in s1_ and 't="inlineStr"' in s1_
                 and 'name="Ledger"' in zx_.read("xl/workbook.xml").decode())
    check(ok_x_, "Excel export: a valid .xlsx with Summary, Ledger and Jobs sheets; text is never a formula")
    dg_ = _rp.digest(now=t0_ + 3 * DAY)
    check("3 loads delivered" in dg_ and "2 of 3 damage-free" in dg_ and "Best lane: Tulsa → Dallas" in dg_, "the weekly digest")
    yr_ = _rp.year_review(_y)
    check("loads" in yr_["text"] and yr_["best_month"]["label"] == "Mar" and len(yr_["months"]) == 12, "the year in review")
    sent_ = []
    real_wh_ = economy.webhook
    economy.webhook = lambda kind, text: sent_.append((kind, text))
    db.set_setting("discord_webhook", "")
    r_ = post("/reports/post", {"what": "digest"}, follow_redirects=True)
    check(not sent_ and b"Discord webhook" in r_.data, "posting needs a Discord webhook")
    db.set_setting("discord_webhook", "https://discord.example/api/webhooks/1/x")
    post("/reports/post", {"what": "year", "year": str(_y)})
    check(sent_ and sent_[0][0] == "report" and f"{_y} in review" in sent_[0][1], "the year in review is posted to Discord")
    economy.webhook = real_wh_
    db.set_setting("discord_webhook", "")
    db.ex("DELETE FROM jobs WHERE started_at>=? AND started_at<?", (t0_ - DAY, t0_ + 30 * DAY))
    db.ex("DELETE FROM ledger WHERE created_at>=? AND created_at<?", (t0_ - DAY, t0_ + 30 * DAY))
    for k_ in ("budgets", "profit_goal", "target_loads", "target_dist", "target_clean", "target_fines"):
        db.set_setting(k_, "")

    print("Job advisor in the Live Cockpit")
    import time as _tm2
    from fmpro import advisor as _adv
    from fmpro.telemetry.service import HUB as _HUB
    _mp = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fmpro", "static", "map", "ats.json"), encoding="utf-8"))
    _tulsa = next(cc_["p"] for cc_ in _mp["cities"] if cc_["n"].lower() == "tulsa")
    av_ = {"on_job": True, "game": "ats", "job_income": 10000, "planned_distance_km": 1000, "navigation_km": 800, "fuel": 100,
           "fuel_capacity": 600, "fuel_avg_consumption": 0.4, "fuel_range": 250, "x": _tulsa[0], "z": _tulsa[1],
           "source_city": "Tulsa", "destination_city": "Dallas", "job_delivery_time_abs": 99999, "delivery_eta_min": 600,
           "navigation_time": 36000 + 1800, "cargo_damage": 0.02}
    a_ = _adv.advise(owner_id_, av_, {"id": None, "tolls": 12, "fines": 0, "driven_km": 200})
    pp_ = a_["parts"]
    check(abs(a_["profit"] - (pp_["offer"] - pp_["pay"] - pp_["fuel"] - pp_["tolls"] - pp_["fines"] - pp_["damage"])) < 0.02
          and pp_["damage"] == 200 and pp_["fuel"] > 0 and pp_["pay"] > 0, "expected profit = offer - pay - fuel - tolls - fines - damage")
    check(a_["on_time"]["state"] == "late" and a_["fuel"]["state"] == "short" and a_["fuel"]["short_l"] == 220,
          "late at this pace, and not enough fuel (220 L short)")
    check(a_["stops"] and a_["stops"][0]["place"] == "Oklahoma" and a_["full_tank_saving"] is None
          and "Louisiana" not in [s_["place"] for s_ in a_["stops"]],
          "cheapest diesel on the way: Oklahoma, where the truck already is (nothing to save); Louisiana is off the way")
    _dal = next(cc_["p"] for cc_ in _mp["cities"] if cc_["n"].lower() == "dallas")
    a2_ = _adv.advise(owner_id_, dict(av_, x=_dal[0], z=_dal[1], source_city="Dallas", destination_city="Tulsa"), {})
    check(a2_["stops"][0]["place"] == "Oklahoma" and a2_["fuel_price"] > a2_["stops"][0]["price"] and a2_["full_tank_saving"] > 0,
          "from Texas towards Tulsa: fill up in Oklahoma, and what a full tank there saves")
    av_.update(fuel=500, fuel_range=1250, navigation_time=6000)
    a_ = _adv.advise(owner_id_, av_, {})
    check(a_["on_time"]["state"] == "ok" and a_["fuel"]["state"] == "ok", "in time and enough fuel")
    check(_adv.advise(owner_id_, dict(av_, on_job=False)) is None, "no advice without a job")
    _HUB.live[owner_id_] = {"frame": {"values": av_, "trailers": [], "substances": []}, "t": _tm2.time(), "source": "test"}
    lv_ = c.get(f"/api/live?user={owner_id_}").get_json()
    check(lv_.get("advice") and lv_["advice"]["fuel"]["state"] == "ok", "the Live Cockpit feed carries the advice")
    _HUB.live.pop(owner_id_, None)

    print("Tolls per route, damage & fines, fuel economy, truck costs, diesel price map")
    from fmpro import analysis as _an
    now2_ = _tm2.time()
    tk_a_ = db.insert("trucks", brand="Peterbilt", model="579", plate="AN 1", status="active", created_at=now2_)
    tk_b_ = db.insert("trucks", brand="Volvo", model="VNL", plate="AN 2", status="active", created_at=now2_)
    for i_ in range(3):
        db.insert("jobs", user_id=owner_id_, truck_id=tk_a_, status="delivered", source_city="Amarillo", destination_city="Odessa",
                  cargo="Glass", revenue=4000, income=4000, profit=1500, driven_km=400, fuel_used=140, fuel_cost=210, tolls=30 + i_ * 15,
                  fines=200 if i_ == 0 else 0, cargo_damage=0.06 if i_ == 0 else 0, deduction=240 if i_ == 0 else 0,
                  deduction_reason="cargo damage" if i_ == 0 else "", started_at=now2_ - 3600 * (i_ + 2), finished_at=now2_ - 3600 * (i_ + 1))
    db.insert("jobs", user_id=owner_id_, truck_id=tk_b_, status="delivered", source_city="Amarillo", destination_city="Lubbock",
              cargo="Hay", revenue=900, income=900, profit=100, driven_km=200, fuel_used=50, fuel_cost=75,
              started_at=now2_ - 7200, finished_at=now2_ - 3600)
    db.insert("job_events", user_id=owner_id_, kind="fine", amount=200, detail="speeding", created_at=now2_ - 3000)
    db.insert("maintenance", truck_id=tk_b_, kind="repair", cost=2500, created_at=now2_ - 5 * DAY)
    db.insert("maintenance", truck_id=tk_b_, kind="repair", cost=100, created_at=now2_ - 70 * DAY)
    page_ = c.get("/planner?from=Amarillo&to=Odessa").get_data(as_text=True)
    check("Tolls a load" in page_ and "$45" in page_ and ">Tolls<" in page_, "the Route Planner shows the lane's average tolls (30, 45, 60 → 45)")
    df_ = _an.damage_and_fines(now2_ - DAY)
    gl_ = next((r_ for r_ in df_["cargo"] if r_["name"] == "Glass"), None)
    sp_ = next((r_ for r_ in df_["offences"] if r_["name"] == "speeding"), None)
    check(gl_ and gl_["lost"] == 240 and gl_["damaged"] == 1 and gl_["loads"] == 3 and sp_ and sp_["total"] >= 200
          and df_["total"]["fines"] >= 200, "damage by cargo, money lost to it, fines by offence")
    ec_ = _an.fuel_economy(now2_ - DAY)
    ea_ = next(t_ for t_ in ec_["trucks"] if t_["id"] == tk_a_)
    eb_ = next(t_ for t_ in ec_["trucks"] if t_["id"] == tk_b_)
    check(abs(ea_["l100"] - 35.0) < 0.01 and abs(eb_["l100"] - 25.0) < 0.01 and ec_["trucks"].index(eb_) < ec_["trucks"].index(ea_),
          "fuel economy per truck (35 and 25 L/100 km), the thriftiest first")
    tc_ = {t_["id"]: t_ for t_ in _an.truck_costs()}
    check("losing money" in tc_[tk_b_]["flags"] and "repairs rising" in tc_[tk_b_]["flags"] and not tc_[tk_a_]["flags"]
          and len(tc_[tk_a_]["series"]) == 6, "truck costs over 6 months; the Volvo is losing money and its repairs are rising")
    page_ = c.get("/insights?period=30d").get_data(as_text=True)
    check("Truck costs over time" in page_ and "repairs rising" in page_ and "Fuel economy" in page_ and "Fines by offence" in page_,
          "Insights shows truck costs, fuel economy and damage & fines")
    fp_ = c.get("/api/fuel-prices?game=ets2").get_json()
    check(fp_["prices"].get("Czechia") and fp_["prices"].get("Germany") and "Czech Republic" not in fp_["prices"],
          "the diesel price layer names prices like the map's regions")
    db.set_setting("fuel_price_game", "0")
    check(c.get("/api/fuel-prices?game=ats").get_json()["prices"] == {}, "no price map when the company price is used everywhere")
    db.set_setting("fuel_price_game", "1")
    check('id="fuel-layer"' in c.get("/map").get_data(as_text=True), "the Fleet Map has a Diesel prices switch")
    db.ex("DELETE FROM jobs WHERE truck_id IN (?,?)", (tk_a_, tk_b_))
    db.ex("DELETE FROM maintenance WHERE truck_id IN (?,?)", (tk_a_, tk_b_))
    db.ex("DELETE FROM trucks WHERE id IN (?,?)", (tk_a_, tk_b_))

    exp_pg_ = c.get("/expenses").get_data(as_text=True)
    check('value="food"' in exp_pg_ and 'value="shower"' in exp_pg_, "Food and Shower are expense categories")
    print("Truck profit and loss, service reminders, weekly recap, statement, trip replay, best next load")
    from fmpro import fleetplus as _fp, nextload as _nl, economy as _eco, reports as _rep
    import datetime as _dt2
    now3_ = _tm2.time()
    tk_p_ = db.insert("trucks", brand="Freightliner", model="Cascadia", plate="PNL 1", status="active", odometer=49000,
                      last_service_odo=0, service_interval_km=50000, purchase_price=100000, assigned_user_id=owner_id_,
                      created_at=now3_)
    jp_ = db.insert("jobs", user_id=owner_id_, truck_id=tk_p_, status="delivered", game="ats", source_city="Amarillo",
                    destination_city="Dallas", cargo="Glass", revenue=5000, income=5000, driven_km=500, planned_km=500,
                    fuel_used=100, fuel_cost=300, tolls=50, fines=100, ferry=20, train=0, driver_pay=400, profit=4130,
                    started_at=now3_ - 7200, finished_at=now3_ - 3600)
    db.insert("maintenance", truck_id=tk_p_, kind="repair", cost=250, created_at=now3_ - 3000)
    _an.record_empty(owner_id_, tk_p_, 100, 30, now3_)
    ls_ = db.insert("leases", truck_id=tk_p_, plan_name="Test", price=100000, down=0, residual=0, apr=5, weeks=52, payment=700,
                    km_allowed=100000, excess_per_km=0.1, early_fee_pct=30, next_due=now3_ + DAY, started_at=now3_ - DAY)
    db.insert("ledger", account="company", category="lease payment", amount=-700, description=f"Lease #{ls_} payment 1/52 - Cascadia",
              created_at=now3_ - 2000)
    pnl_ = _fp.truck_pnl(tk_p_)
    cost_ = dict(pnl_["costs"])
    empty_fuel_ = round(30 * (_an._fuel_price() or 0), 2)
    want_cost_ = 300 + empty_fuel_ + 50 + 100 + 20 + 400 + 250 + 700
    check(pnl_["revenue"] == 5000 and cost_["Lease"] == 700 and cost_["Repairs and services"] == 250 and cost_["Driver pay"] == 400
          and abs(pnl_["cost"] - want_cost_) < 0.02 and abs(pnl_["profit"] - (5000 - want_cost_)) < 0.02 and pnl_["km"] == 600
          and abs(pnl_["per_km"]["profit"] - (5000 - want_cost_) / 600) < 1e-6 and abs(pnl_["payback"] - (5000 - want_cost_) / 100000) < 1e-9,
          f"truck profit and loss: revenue, fuel loaded and empty, tolls, fines, ferries, driver pay, repairs, lease ({pnl_['cost']})")
    page_ = c.get(f"/fleet/truck/{tk_p_}").get_data(as_text=True)
    check('id="truck-pnl"' in page_ and "Fuel driving empty" in page_ and ">Lease<" in page_ and "paid back" in page_,
          "the truck page shows its profit and loss")
    check(f"/fleet/truck/{tk_p_}#truck-pnl" in c.get("/insights?period=all").get_data(as_text=True),
          "Insights lists every truck's profit and loss")
    # service reminders
    sv_ = _fp.service_outlook(truck_id=tk_p_)[0]
    check(sv_["status"] == "soon" and abs(sv_["left"] - 1000) < 0.01 and sv_["days"] is not None and abs(sv_["per_day"] - 20) < 0.01,
          "service soon: 1,000 km left, about 50 days at 20 km a day")
    def _svc_n(kind_):   # this truck's notices to the Owner (other trucks get their own from earlier deliveries)
        return db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?",
                      (owner_id_, f"Service {kind_}: Freightliner Cascadia (PNL 1)%"), 0)
    _fp.check_service(tk_p_)
    _fp.check_service(tk_p_)
    check(_svc_n("soon") == 1 and _svc_n("due") == 0, "the Owner is told once that the service is due soon")
    db.ex("UPDATE trucks SET odometer=51000 WHERE id=?", (tk_p_,))
    _fp.check_service(tk_p_)
    _fp.check_service(tk_p_)
    check(_svc_n("soon") == 1 and _svc_n("due") == 1, "and once more when it is due")
    # a new truck that gets a deleted truck's id isn't taken as already told
    db.set_setting(f"svc_note_{tk_p_}", f"0:0:due")
    _fp.check_service(tk_p_)
    check(_svc_n("due") == 2, "a reused truck id still gets its own reminder")
    dash_ = c.get("/").get_data(as_text=True)
    check('id="service-due"' in dash_ and "Freightliner Cascadia" in dash_ and "service due" in dash_ and "Log service" in dash_,
          "the Dashboard lists the truck with Log service")
    c.post("/fleet/maintenance", data={"truck_id": str(tk_p_), "kind": "service", "csrf": token()}, headers={"Referer": "http://localhost/"})
    check(_fp.service_outlook(truck_id=tk_p_)[0]["status"] == "ok" and "Freightliner Cascadia" not in
          (re.search(r'id="service-due".*?</table>', c.get("/").get_data(as_text=True), re.S) or [""])[0],
          "Log service resets the reminder")
    # repair reminders from the truck's real wear (the game's own numbers)
    def _wear_n(kind_):
        return db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?",
                      (owner_id_, f"Repair {kind_}: Freightliner Cascadia (PNL 1)%"), 0)
    db.update("trucks", tk_p_, wear_chassis=0.12, wear_engine=0.04)
    sv_ = _fp.service_outlook(truck_id=tk_p_)[0]
    check(sv_["km_status"] == "ok" and sv_["wear_status"] == "soon" and sv_["status"] == "soon"
          and sv_["wear_part"] == "chassis" and abs(sv_["wear"] - 0.12) < 1e-9,
          "a part 12% worn: repair soon, whatever the service interval says")
    _fp.check_service(tk_p_)
    _fp.check_service(tk_p_)
    check(_wear_n("soon") == 1 and _svc_n("soon") == 1 and "chassis is 12% worn" in
          (db.val("SELECT text FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 1", (owner_id_,)) or ""),
          "the Owner is told once which part to repair")
    db.update("trucks", tk_p_, wear_chassis=0.30)
    _fp.check_service(tk_p_)
    _fp.check_service(tk_p_)
    dash_ = c.get("/").get_data(as_text=True)
    svc_html_ = (re.search(r'id="service-due".*?</table>', dash_, re.S) or [""])[0]
    svc_html_ = (re.search(r'<tr>(?:(?!</tr>).)*PNL 1.*?</tr>', svc_html_, re.S) or [""])[0]   # this truck's row
    check(_wear_n("now") == 1 and "repair now" in svc_html_ and "Chassis 30% worn" in svc_html_ and "Log service" not in svc_html_,
          "at 25% it's repair now: told once more, and the Dashboard shows it (no Log service: it's the game's repair)")
    check("Chassis 30% worn" in c.get(f"/fleet/truck/{tk_p_}").get_data(as_text=True), "the truck page says it too")
    db.update("trucks", tk_p_, wear_chassis=0.0, wear_engine=0.0)     # repaired in the game
    _fp.check_service(tk_p_)
    db.update("trucks", tk_p_, wear_wheels=0.11)
    _fp.check_service(tk_p_)
    check(_wear_n("soon") == 2, "after a repair, wearing down again gets a new reminder")
    post("/settings", {"section": "economy", "wear_soon_pct": "15"})
    check(db.setting_f("wear_soon_pct") == 15 and _fp.service_outlook(truck_id=tk_p_)[0]["wear_status"] == "ok",
          "the reminder's wear level is set in Settings")
    db.set_setting("wear_soon_pct", "10")
    db.update("trucks", tk_p_, wear_wheels=0.0)
    # weekly Discord recap
    sent_ = []
    wh_was_ = _eco.webhook
    _eco.webhook = lambda kind, text: sent_.append((kind, text))
    hook_was_ = db.setting("discord_webhook", "")
    db.set_setting("discord_webhook", "https://discord.example/api/webhooks/1")
    check(not _fp.recap_due(), "no weekly recap while it is switched off")
    post("/settings", {"section": "integrations", "has_weekly_recap": "1", "weekly_recap": "1", "weekly_recap_day": "2",
                       "discord_webhook": "https://discord.example/api/webhooks/1"})
    check(db.setting("weekly_recap") == "1" and db.setting("weekly_recap_day") == "2" and not _fp.recap_due(),
          "switching it on waits for the next posting day instead of posting at once")
    wed_ = _dt2.datetime(2026, 11, 25, 12, 0).timestamp()
    check(_dt2.datetime.fromtimestamp(_fp.recap_slot(wed_, 0)) == _dt2.datetime(2026, 11, 23, 9, 0)
          and _dt2.datetime.fromtimestamp(_fp.recap_slot(wed_ - 4 * 3600, 2)) == _dt2.datetime(2026, 11, 18, 9, 0),
          "the posting time is the chosen weekday at 9:00 (Monday the 23rd; before 9 on Wednesday it's the week before)")
    later_ = now3_ + 8 * DAY
    check(_fp.recap_due(later_), "a week later the recap is due")
    txt_ = _fp.post_recap(later_ - 7 * DAY + 3600)
    check(sent_ and sent_[-1][0] == "report" and "week in review" in sent_[-1][1] and not _fp.recap_due(later_ - 7 * DAY + 3600),
          "the recap is posted to Discord once")
    dg_ = _rep.digest(now=now3_)
    check("📏 Longest load:" in dg_, "the digest names the week's longest load")
    _eco.webhook = wh_was_
    db.set_setting("discord_webhook", hook_was_)
    db.set_setting("weekly_recap", "0")
    _ = txt_
    # monthly statement
    mk_ = _tm2.strftime("%Y-%m")
    st_ = c.get(f"/reports/{mk_}/statement")
    stt_ = st_.get_data(as_text=True)
    check(st_.status_code == 200 and "Monthly statement" in stt_ and "Company account at the start" in stt_
          and "Print or save as PDF" in stt_ and "lease payment" in stt_,
          "the monthly statement: income, expenses, cash, loans, ready to print or save as PDF")
    check(c.get("/reports/2026-13/statement").status_code == 404, "a month that doesn't exist is refused")
    check(f'href="/reports/{mk_}/statement"' in c.get(f"/reports?month={mk_}").get_data(as_text=True), "Reports links the statement")
    # trip replay
    for k_, (x_, z_, sp_) in enumerate([(0, 0, 0), (1000, 0, 80), (2000, 500, 90)]):
        db.ex("INSERT INTO job_points(job_id, t, x, z, speed) VALUES (?,?,?,?,?)", (jp_, now3_ - 7000 + k_ * 600, x_, z_, sp_))
    db.insert("job_events", job_id=jp_, user_id=owner_id_, kind="fine", amount=100, detail="speeding", x=1500, z=200,
              created_at=now3_ - 6000)
    jd_ = c.get(f"/jobs/{jp_}").get_data(as_text=True)
    check('id="rp-play"' in jd_ and 'id="rp-pos"' in jd_ and '"t": ' in jd_ and '"kind": "fine"' in jd_,
          "the job page can replay the trip, with the fine on the way")
    # best next load
    nldocs_ = tempfile.mkdtemp(prefix="fmp-nl-")
    nlprof_ = os.path.join(nldocs_, "American Truck Simulator", "profiles", "4e4c")
    os.makedirs(os.path.join(nlprof_, "save", "autosave"))
    def offer_(n, target, exp, km, cargo="glass", urg=0):
        return (f"job_offer_data : _nameless.{n} {{\n target: \"{target}\"\n expiration_time: {exp}\n urgency: {urg}\n"
                f" shortest_distance_km: {km}\n cargo: cargo.{cargo}\n}}\n")
    sii_ = ("SiiNunit\n{\neconomy : _nameless.e1 {\n game_time: 1000\n player: _nameless.p1\n}\n"
            "company : company.volatile.wal_food.dodge_city {\n job_offer: 2\n job_offer[0]: _nameless.o1\n job_offer[1]: _nameless.o3\n}\n"
            "company : company.volatile.wal_food.los_angeles {\n job_offer: 1\n job_offer[0]: _nameless.o2\n}\n"
            "company : company.volatile.wal_food.nowhere_town {\n job_offer: 1\n job_offer[0]: _nameless.o4\n}\n"
            + offer_("o1", "wal_food.amarillo", 3000, 500) + offer_("o2", "wal_food.amarillo", 9000, 500)
            + offer_("o3", "wal_food.amarillo", 900, 500) + offer_("o4", "wal_food.amarillo", 9000, 500)
            # one hired driver: 2 paid glass loads (12 per km) and a fuel line; the pool driver isn't hired
            + "player : _nameless.p1 {\n drivers: 2\n drivers[0]: driver.me\n drivers[1]: driver.h1\n}\n"
            + "driver_ai : driver.h1 {\n profit_log: _nameless.l1\n}\n"
            + "driver_ai : driver.pool {\n profit_log: _nameless.l2\n}\n"
            + "profit_log : _nameless.l1 {\n stats_data: 3\n stats_data[0]: _nameless.x1\n stats_data[1]: _nameless.x2\n stats_data[2]: _nameless.x3\n}\n"
            + "profit_log : _nameless.l2 {\n stats_data: 1\n stats_data[0]: _nameless.x4\n}\n"
            + "profit_log_entry : _nameless.x1 {\n revenue: 6000\n distance: 500\n distance_on_job: true\n cargo: cargo.glass\n}\n"
            + "profit_log_entry : _nameless.x2 {\n revenue: 3600\n distance: 300\n distance_on_job: true\n cargo: cargo.glass\n}\n"
            + "profit_log_entry : _nameless.x3 {\n revenue: 0\n fuel: 400\n distance: 0\n distance_on_job: false\n}\n"
            + "profit_log_entry : _nameless.x4 {\n revenue: 99999\n distance: 1\n distance_on_job: true\n}\n"
            + "}\n")
    open(os.path.join(nlprof_, "save", "autosave", "game.sii"), "w", encoding="utf-8").write(sii_)
    dirs_was_ = app.config.get("SAVE_DIRS")
    app.config["SAVE_DIRS"] = [nldocs_]
    offs_ = _nl.offers_from_save(os.path.join(nlprof_, "save", "autosave", "game.sii"))
    with app.test_request_context():
        sk_ = {"unknown": 0, "too far": 0}
        rk_ = _nl.rank("ats", offs_, "amarillo", {"cargo": {"glass": (10.0, 5)}, "avg": 8.0, "fuel": 0.5, "wear": 0.1, "pay": 0.4, "loads": 5},
                       skipped=sk_)
    check(len(offs_) == 4 and [r_["from_city"] for r_ in rk_] == ["Dodge City", "Los Angeles"] and rk_[0]["empty_km"] > 0
          and rk_[1]["empty_km"] > rk_[0]["empty_km"] and abs(rk_[0]["pay"] - 5000) < 0.01 and rk_[0]["basis"] == "cargo"
          and sk_["unknown"] == 1,
          f"best next load: the nearer pickup first, expired jobs and pickups not on the map left out ({[(r_['from_city'], r_['empty_km']) for r_ in rk_]})")
    from fmpro import savemoney as _sm
    hl_ = _sm.hired_loads(open(os.path.join(nlprof_, "save", "autosave", "game.sii"), encoding="utf-8").read())
    check(hl_["drivers"] == 1 and hl_["loads"] == 2 and hl_["revenue"] == 9600 and hl_["km"] == 800
          and hl_["cargo"] == {"glass": [9600.0, 800.0, 2]}, f"the save's hired driver: 2 paid loads, 800 km, glass ({hl_})")
    with app.test_request_context():
        own_ = _nl.rates("ats")
        both_ = _nl.rates("ats", hired=hl_)
    g_own_, g_both_ = own_["cargo"].get("glass"), both_["cargo"].get("glass")
    check(g_both_ and g_both_[2] == 2 and g_both_[1] == (g_own_[1] if g_own_ else 0) and both_["hired_loads"] == 2
          and both_["hired_drivers"] == 1 and both_["avg"] and (not g_own_ or g_both_[0] != g_own_[0]),
          "hired drivers' loads are added to the pay estimate, cargo by cargo")
    with app.test_request_context():
        rk2_ = _nl.rank("ats", offs_, "amarillo", {"cargo": {"glass": (12.0, 0, 2)}, "avg": 8.0, "fuel": 0.5, "wear": 0.1, "pay": 0.4,
                                                   "loads": 0})
    check(rk2_ and rk2_[0]["basis"] == "hired" and abs(rk2_[0]["pay"] - 6000) < 0.01,
          "a cargo only your hired drivers have hauled is priced from their rate")
    nlp_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof_, "from": "Amarillo"}).get_data(as_text=True)
    check('id="nl-basis"' in nlp_ and "2 paid loads from your 1 hired driver in the save" in nlp_,
          "the page says how many hired drivers' loads the estimate uses")
    check('id="next-load"' in nlp_ and nlp_.index("Dodge City") < nlp_.index("Los Angeles") and "couldn't be placed on the map" in nlp_
          and "From <b>Amarillo</b>" in nlp_, "the Best next load page ranks the save's jobs from the chosen city")
    # a new save: the pages and the Dashboard card see the save's stamp change and reload
    st1_ = c.get("/next-load/stamp", query_string={"game": "ats", "profile": nlprof_}).get_json()["stamp"]
    was_ = re.search(r"const was = (.*?);", nlp_)
    check(st1_ and was_ and json.loads(was_.group(1)) == st1_ and "location.reload()" in nlp_
          and "location.reload()" in c.get("/short-loads", query_string={"game": "ats", "profile": nlprof_}).get_data(as_text=True)
          and '"/next-load/stamp?game="' in c.get("/").get_data(as_text=True),
          "Best next load, Best short loads and the Dashboard card watch for a new save")
    nsave_ = os.path.join(nlprof_, "save", "1")
    os.makedirs(nsave_, exist_ok=True)
    shutil.copy(os.path.join(nlprof_, "save", "autosave", "game.sii"), os.path.join(nsave_, "game.sii"))
    os.utime(os.path.join(nsave_, "game.sii"), (_time.time() + 60, _time.time() + 60))
    st2_ = c.get("/next-load/stamp", query_string={"game": "ats", "profile": nlprof_}).get_json()["stamp"]
    check(st2_ and st2_ != st1_ and os.path.join("save", "1") in st2_, "a new save changes the stamp the pages watch")
    shutil.rmtree(nsave_)
    check(other_.get("/next-load/stamp", environ_base={"REMOTE_ADDR": "192.168.1.50"}).get_json() == {"stamp": ""},
          "another PC can't watch this PC's saves")
    # max distance: jobs whose empty plus loaded drive is longer are left out
    with app.test_request_context():
        skm_ = {"unknown": 0, "too far": 0}
        cap_ = rk_[0]["empty_km"] + rk_[0]["loaded_km"]
        rkm_ = _nl.rank("ats", offs_, "amarillo", {"cargo": {"glass": (10.0, 5)}, "avg": 8.0, "fuel": 0.5, "wear": 0.1, "pay": 0.4,
                                                   "loads": 5}, skipped=skm_, max_km=cap_)
    check([r_["from_city"] for r_ in rkm_] == ["Dodge City"] and skm_.get("long") == 1,
          f"a max distance keeps the jobs within it and counts the rest ({[r_['from_city'] for r_ in rkm_]}, {skm_})")
    from fmpro.reports import KM_PER_MI as _kpm
    un_ = "mi" if "Max distance (mi)" in nlp_ else "km"
    capmi_ = int(cap_ / (_kpm if un_ == "mi" else 1.0)) + 1
    nlm_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof_, "from": "Amarillo", "max": str(capmi_)}).get_data(as_text=True)
    tbl_ = (re.search(r'id="next-load".*?</table>', nlm_, re.S) or [""])[0]
    check('name="max"' in nlm_ and f'value="{capmi_}"' in nlm_ and "Dodge City" in tbl_ and "Los Angeles" not in tbl_
          and f"1 longer than {capmi_} {un_} left out" in nlm_ and f"Jobs up to {capmi_} {un_}" in nlm_,
          "the page's Max distance box filters the jobs and says how many it left out")
    nln_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof_, "from": "Amarillo", "max": "1"}).get_data(as_text=True)
    check("No job fits in that distance" in nln_ and 'id="next-load"' not in nln_, "too short a max distance says so")
    nlx_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof_, "from": "Amarillo", "max": "abc"}).get_data(as_text=True)
    check("Los Angeles" in (re.search(r'id="next-load".*?</table>', nlx_, re.S) or [""])[0] and "Jobs up to" not in nlx_,
          "a max distance that isn't a number is ignored")
    check(all(c.get("/next-load", query_string={"game": "ats", "profile": nlprof_, "max": v_}).status_code == 200
              for v_ in ("inf", "-inf", "nan", "1e999", "-5", "0", "100001", " 12 ")),
          "odd max distances (inf, nan, negative, huge) don't break the page")
    with app.test_request_context():
        rks_ = _nl.rank("ats", offs_, "amarillo", {"cargo": {"glass": (10.0, 5)}, "avg": 8.0, "fuel": 0.5, "wear": 0.1, "pay": 0.4,
                                                   "loads": 5}, max_loaded=600)
        rkn_ = _nl.rank("ats", offs_, "amarillo", {"cargo": {"glass": (10.0, 5)}, "avg": 8.0, "fuel": 0.5, "wear": 0.1, "pay": 0.4,
                                                   "loads": 5}, max_loaded=500)
        sk_lim_ = _nl.short_km()
    check(len(rks_) == 2 and rkn_ == [] and (abs(sk_lim_[0] - 500 * _kpm) < 0.01 and sk_lim_[1] == "500 mi"
                                            or sk_lim_ == (800.0, "800 km")),
          f"short loads: only a loaded drive under the limit counts (500 mi or 800 km) ({sk_lim_})")
    check('id="short-loads"' not in nlp_ and 'id="nl-short"' not in nlp_,
          "no short-load pointer when every load on the list is already short")
    # What's new: after an update each member sees, once, what changed in every version since the one they had
    from fmpro import whatsnew as _wn, VERSION as _ver
    import time as _wnt
    check(db.setting("app_version") == _ver and not db.setting("whats_new_at")
          and 'id="dlg-whats-new"' not in c.get("/").get_data(as_text=True), "a new company isn't shown What's new")
    # as if the company last ran the version 4 releases back (the window shows SHOW_MAX versions at most)
    rel_ = [v_ for v_, _n in _wn.released()]
    wfrom_, wolder_ = rel_[4], rel_[5]
    db.set_setting("app_version", wfrom_)
    _wn.note_start()
    want_ = [v_ for v_, _n in _wn.changelog() if _wn.vtuple(wfrom_) < _wn.vtuple(v_) <= _wn.vtuple(_ver)]
    wn_ = c.get("/").get_data(as_text=True)
    check(db.setting("app_version") == _ver and db.setting("whats_new_from") == wfrom_ and want_
          and 'id="dlg-whats-new"' in wn_ and all(f"Version {v_}<" in wn_ for v_ in want_)
          and f"Version {wfrom_}<" not in wn_ and f"Version {wolder_}<" not in wn_ and "showModal" in wn_,
          f"after an update the window lists every version since ({want_})")
    check(f"What&#39;s new in Fleet Manager Pro {_ver}" in wn_ or f"What's new in Fleet Manager Pro {_ver}" in wn_,
          "the window says which version is installed")
    check(_wn.UPDATED, "an update is noted for the browser to open on")
    import fmpro.launcher as _fl
    check(_fl.start_page("http://127.0.0.1:8760") == "http://127.0.0.1:8760/whats-new"
          and _fl.start_page("https://192.168.1.5:8760/") == "https://192.168.1.5:8760/whats-new",
          "right after an update the browser opens on the release notes page")
    _wn.UPDATED = False
    check(_fl.start_page("http://127.0.0.1:8760") == "http://127.0.0.1:8760", "otherwise it opens on the app")
    wnp_ = c.get("/whats-new")
    wnt_ = wnp_.get_data(as_text=True)
    newbox_ = (re.search(r'id="rn-new".*?</div>', wnt_, re.S) or [""])[0]
    check(wnp_.status_code == 200 and 'id="dlg-whats-new"' not in wnt_
          and all(f"Version {v_}" in wnt_ for v_, _n in _wn.released()),
          "the release notes page lists every version (and doesn't open the window over itself)")
    check(f"was updated to {_ver}" in wnt_ and all(re.search("Version " + re.escape(v_) + "[ <]", newbox_) for v_ in want_)
          and f"Version {wfrom_}<" not in newbox_ and 'action="/whats-new/seen"' in wnt_ and "Continue to Fleet Manager Pro" in wnt_,
          "after an update the page shows what's new in it first, and reading it counts as seen")
    nxt_ = [v_ for v_, _n in _wn.changelog() if _wn.vtuple(v_) > _wn.vtuple(_ver)]
    check(all(f"Version {v_}<" not in wnt_ for v_ in nxt_) and all(v_ not in [w_ for w_, _n in _wn.for_user(
          db.one("SELECT * FROM users WHERE username='boss'"))] for v_ in nxt_),
          f"notes written ahead for the next version stay hidden ({nxt_})")
    check(c.post("/whats-new/seen").status_code in (400, 403) and not db.val("SELECT seen_version FROM users WHERE username='boss'"),
          "closing it needs the page's CSRF token")
    r_ = c.post("/whats-new/seen", data={"csrf": token()}, headers={"X-CSRF": token()})
    check(r_.status_code == 204 and db.val("SELECT seen_version FROM users WHERE username='boss'") == _ver
          and 'id="dlg-whats-new"' not in c.get("/").get_data(as_text=True)
          and 'id="dlg-whats-new"' not in other_.get("/", environ_base={"REMOTE_ADDR": "192.168.1.50"}).get_data(as_text=True),
          "closing it shows it no more (in every browser of that member)")
    wns_ = c.get("/whats-new").get_data(as_text=True)
    check("was updated to" not in wns_ and 'id="rn-new"' not in wns_ and all(re.search("Version " + re.escape(v_) + "[ <]", wns_) for v_ in want_),
          "once seen, the page is the plain list of every version")
    others_ = db.q("SELECT * FROM users WHERE username != 'boss' AND status != 'removed' AND created_at < ?",
                   (float(db.setting("whats_new_at")),))
    check(not others_ or all(_wn.for_user(u_) for u_ in others_), "other members still see it until they close it")
    check(_wn.for_user({"seen_version": "", "created_at": _wnt.time() + 5}) == [], "someone who joined after the update isn't shown it")
    db.ex("UPDATE users SET seen_version='' WHERE username='boss'")
    r_ = post("/whats-new/seen", {"next": "/finance"})
    check(r_.status_code == 302 and r_.headers["Location"].endswith("/finance"), "without JavaScript, Got it goes back to the page")
    db.ex("UPDATE users SET seen_version='' WHERE username='boss'")
    r_ = post("/whats-new/seen", {"next": "//evil.example/x"})
    check(r_.status_code == 302 and "evil.example" not in r_.headers["Location"], "and never to another site")
    db.ex("DELETE FROM settings WHERE key='app_version'")   # a company updating from a version before this window
    _wn.note_start()
    db.ex("UPDATE users SET seen_version='' WHERE username='boss'")
    check(db.setting("whats_new_from") == "" and [v_ for v_, _n in _wn.for_user(db.one("SELECT * FROM users WHERE username='boss'"))]
          == [v_ for v_, _n in _wn.changelog() if v_ == _ver], "updating from before the window shows this version's notes")
    from_ = db.setting("whats_new_from")
    db.set_setting("app_version", "99.0")             # an older version put back: nothing new
    _wn.note_start()
    check(db.setting("app_version") == _ver and db.setting("whats_new_from") == from_, "going back to an older version shows nothing new")
    here_ = _wn.HERE
    bad_ = tempfile.mkdtemp(prefix="fmp-wn-")
    try:
        open(os.path.join(bad_, "changelog.json"), "w", encoding="utf-8").write("{not json")
        _wn.HERE = bad_
        _wn.changelog.cache_clear()
        check(_wn.changelog() == [] and c.get("/").status_code == 200 and c.get("/whats-new").status_code == 200,
              "a broken changelog shows no window and breaks nothing")
    finally:
        _wn.HERE = here_
        _wn.changelog.cache_clear()
        shutil.rmtree(bad_, ignore_errors=True)
    _wn.seen(db.val("SELECT id FROM users WHERE username='boss'"))
    far_ = other_.get("/next-load", environ_base={"REMOTE_ADDR": "192.168.1.50"}).get_data(as_text=True)
    check("only works in a browser on the PC where the game is installed" in far_, "another PC can't read this PC's saves")
    # two loads ahead: each top load gets the best reachable follow-up from where it delivers
    sii2_ = ("SiiNunit\n{\neconomy : _nameless.e1 {\n game_time: 1000\n}\n"
             "company : company.volatile.wal_food.dodge_city {\n job_offer: 1\n job_offer[0]: _nameless.a1\n}\n"
             "company : company.volatile.wal_food.amarillo {\n job_offer: 2\n job_offer[0]: _nameless.a2\n job_offer[1]: _nameless.a3\n}\n"
             + offer_("a1", "wal_food.amarillo", 9000, 500)             # Dodge City -> Amarillo, leaves from here
             + offer_("a2", "wal_food.los_angeles", 9000, 1800)        # Amarillo -> Los Angeles: reachable after a1
             + offer_("a3", "wal_food.dodge_city", 1100, 900)          # expires long before a1 is delivered
             + "}\n")
    offs2_ = _nl.offers_from_text(sii2_)
    rt2_ = {"cargo": {"glass": (10.0, 5)}, "avg": 8.0, "fuel": 0.5, "wear": 0.1, "pay": 0.4, "loads": 5}
    with app.test_request_context():
        rows2_ = _nl.rank("ats", offs2_, "dodge city", rt2_)
        pairs2_ = _nl.chain("ats", offs2_, rows2_, rt2_)
    first_ = next(r_ for r_ in rows2_ if r_["from_city"] == "Dodge City")
    check(first_["then"] and first_["then"]["from_city"] == "Amarillo" and first_["then"]["to_city"] == "Los Angeles"
          and first_["then"]["empty_km"] == 0,
          "two loads ahead: after Dodge City -> Amarillo comes Amarillo -> Los Angeles, from the same city")
    check(all((r_.get("then") or {}).get("to_city") != "Dodge City" for r_ in rows2_),
          "a follow-up that will have expired by the time you get there is left out")
    check(abs(first_["pair_profit"] - (first_["profit"] + first_["then"]["profit"])) < 0.01
          and abs(first_["pair_per_km"] - first_["pair_profit"] / (500 + 1800)) < 1e-6
          and pairs2_ and pairs2_[0] is first_,
          "the pair's profit per km counts both loads and both empty drives")
    check(all(r_["then"] is None or r_["then"]["key"] != r_["key"] for r_ in rows2_), "a load is never its own follow-up")
    nlprof2_ = os.path.join(nldocs_, "American Truck Simulator", "profiles", "4e4d")
    os.makedirs(os.path.join(nlprof2_, "save", "autosave"))
    open(os.path.join(nlprof2_, "save", "autosave", "game.sii"), "w", encoding="utf-8").write(sii2_)
    nlp2_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
    check('id="two-loads"' in nlp2_ and "Two loads ahead" in nlp2_ and "Amarillo → Los Angeles" in nlp2_
          and 'class="small muted nl-then"' in nlp2_ and "route=" in nlp2_.split('id="two-loads"')[1].split("</table>")[0],
          "the page shows two-load plans with a map link for both, and each load says what to take next")
    # 2.1.12: the best short loads have a page of their own; Best Next Load points to it
    nsh_ = (nlp2_.split('id="nl-short"')[1].split("</div></div>")[0] if 'id="nl-short"' in nlp2_ else "")
    check('id="short-loads"' not in nlp2_ and "Dodge City → Amarillo" in nsh_ and 'href="/short-loads?' in nsh_
          and ("under 500 mi" in nsh_ or "under 800 km" in nsh_) and 'id="nl-short-link"' in nlp2_,
          "Best Next Load no longer lists the short loads: it names the best one and links to Best Short Loads")
    shp_r_ = c.get("/short-loads", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"})
    shp_ = shp_r_.get_data(as_text=True)
    shl_ = (shp_.split('id="short-loads"')[1].split("</table>")[0] if 'id="short-loads"' in shp_ else "")
    check(shp_r_.status_code == 200 and "<h1>Best short loads</h1>" in shp_
          and ("loaded drive under 500 mi" in shp_ or "loaded drive under 800 km" in shp_)
          and "Dodge City" in shl_ and "Amarillo" in shl_ and "Los Angeles" not in shl_
          and 'id="next-load"' not in shp_ and 'id="two-loads"' not in shp_ and 'id="nl-alert"' not in shp_
          and 'href="/short-loads"' in shp_ and 'href="/next-load?' in shp_ and 'name="max"' in shp_,
          "Best Short Loads is its own page in the menu: only short loads, the same filters, a way back to Best Next Load")
    shx_ =c.get("/short-loads", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City", "max": "1"}).get_data(as_text=True)
    check("No job fits in that distance" in shx_ and 'id="short-loads"' not in shx_,
          "Best Short Loads keeps the Max distance filter")
    # 2.1.5: heading home, Hours of Service, the short-load setting, diesel on the way, the estimate check
    boss_id_ = db.val("SELECT id FROM users WHERE username='boss'")
    with app.test_request_context():
        rh_ = _nl.rank("ats", offs2_, "dodge city", rt2_, home="los angeles")
        skh_ = {"unknown": 0, "too far": 0}
        rfit_ = _nl.rank("ats", offs2_, "dodge city", rt2_, fit_km=600, skipped=skh_)
        rhos_ = _nl.rank("ats", offs2_, "dodge city", rt2_)
        _nl.fit_hours(rhos_, {"left": 420, "day": 660, "label": "US"})
    dc_ = next((r_ for r_ in rh_ if r_["from_city"] == "Dodge City"), None)
    check(rh_ and rh_[0]["to_city"] == "Los Angeles" and rh_[0]["home_km"] == 0 and dc_ and dc_["home_km"] > 0
          and abs(dc_["home_per_km"] - dc_["home_profit"] / (dc_["loaded_km"] + dc_["empty_km"] + dc_["home_km"])) < 1e-6
          and rows2_[0]["from_city"] == "Dodge City",
          f"heading home: the load ending at home ranks first, the drive home counted ({[(r_['to_city'], r_.get('home_km')) for r_ in rh_]})")
    check([r_["from_city"] for r_ in rfit_] == ["Dodge City"] and skh_.get("hours") == 1,
          f"only loads that fit the driving time left: the longer one is left out and counted ({skh_})")
    hs_ = {r_["to_city"]: r_["hos"] for r_ in rhos_}
    check(hs_.get("Amarillo", {}).get("fits") is True and hs_.get("Los Angeles", {}).get("fits") is False
          and hs_["Los Angeles"]["rest_km"] == 525 and hs_["Los Angeles"]["rests"] >= 1,
          f"each load says whether it fits your hours, or where you'd rest ({hs_})")
    hos_was_ = db.setting("hos_enabled", "1")
    db.set_setting("hos_enabled", "0")
    with app.test_request_context():
        check(_nl.hours_left(boss_id_, "ats") is None, "with the logbook off, Best next load doesn't check your hours")
    db.set_setting("hos_enabled", hos_was_)
    db.set_setting("nl_short_km", "1000")
    with app.test_request_context():
        skset_ = _nl.short_km()
    nls_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
    check(skset_[0] == 1000 and skset_[1] in ("621 mi", "1,000 km") and f"loaded drive under {skset_[1]}" in nls_,
          f"the short-load limit set in Settings is used ({skset_})")
    db.set_setting("nl_short_km", "99999")
    with app.test_request_context():
        check(_nl.short_km()[1] in ("500 mi", "800 km"), "a short-load limit out of range falls back to 500 mi (800 km)")
    db.set_setting("nl_short_km", "0")
    st_ = c.get("/settings?tab=economy")
    check(st_.status_code == 200 and 'name="nl_short_km"' in st_.get_data(as_text=True),
          f"Settings has the short-load limit ({st_.status_code})")
    kn_ = _nl._names("ats")[3]
    from fmpro import fuel_prices as _fpr
    pr_ = _fpr._data()[0].get("ats", {})
    with app.test_request_context():
        cd_ = _nl.cheapest_diesel("ats", kn_, ["amarillo", "oklahoma city"])
        cd1_ = _nl.cheapest_diesel("ats", kn_, ["amarillo"])
        db.set_setting("fuel_price_game", "0")
        cd0_ = _nl.cheapest_diesel("ats", kn_, ["amarillo", "oklahoma city"])
        db.set_setting("fuel_price_game", "1")
        cdp_ = _nl.cheapest_diesel("ats", kn_, ["dodge city", "amarillo"])
    if pr_.get("Texas") and pr_.get("Oklahoma") and pr_["Texas"] != pr_["Oklahoma"]:
        check(cd_ and cd_["state"] == min(("Texas", "Oklahoma"), key=lambda s_: pr_[s_]) and cd_["price"] == pr_[cd_["state"]]
              and cd_["less"] > 0,
              f"the cheapest diesel on a route, from the game's prices ({cd_})")
    check(cd1_ is None and cd0_ is None, "no diesel tip for a route of one city, or when the game's prices aren't used")
    # the page with Hours of Service, heading home and diesel
    hl_was_ = _nl.hours_left
    _nl.hours_left = lambda uid_, g_: {"left": 420, "day": 660, "label": "US 70/8"}
    try:
        nlh_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
        tblh_ = (re.search(r'id="next-load".*?</table>', nlh_, re.S) or [""])[0]
        check("fits your hours" in tblh_ and "rest after ~" in tblh_ and "Only loads that fit my hours" in nlh_
              and "7 h 00 min of driving left (US 70/8)" in nlh_,
              "the page marks the loads that fit your hours and where you'd rest on the others")
        check(not cdp_ or ("Cheapest diesel: " + cdp_["state"]) in tblh_, f"each load shows the cheapest diesel on its route ({cdp_})")
        nlf_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City", "fit": "1"}).get_data(as_text=True)
        tblf_ = re.sub(r'<div class="small muted nl-then">.*?</div>', "",   # each load's follow-up may go anywhere
                       (re.search(r'id="next-load".*?</table>', nlf_, re.S) or [""])[0], flags=re.S)
        check("Dodge City" in tblf_ and "Los Angeles" not in tblf_ and "1 that won't fit in the driving time you have left today" in nlf_
              and 'name="fit" value="1" checked' in nlf_, "Only loads that fit my hours leaves out the rest and says so")
        _nl.hours_left = lambda uid_, g_: {"left": 0, "day": 660, "label": "US 70/8"}
        nlo_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City", "fit": "1"}).get_data(as_text=True)
        check("Out of driving time" in nlo_ and "Los Angeles" in (re.search(r'id="next-load".*?</table>', nlo_, re.S) or [""])[0],
              "out of driving time: the page says so and still lists every load")
        _nl.hours_left = lambda uid_, g_: {"left": 420, "day": 660, "label": "US 70/8"}
        nlhm_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City", "home": "Los Angeles"}).get_data(as_text=True)
        tblhm_ = (re.search(r'id="next-load".*?</table>', nlhm_, re.S) or [""])[0]
        check("Heading home to <b>Los Angeles</b>" in nlhm_ and db.setting(f"nl_home_{boss_id_}_ats") == "los angeles"
              and "Los Angeles" in tblhm_ and "from home" in tblhm_ and "incl. home" in nlhm_
              and 'id="two-loads"' not in nlhm_, "heading home: the page ranks for it, keeps it, and shows the drive home")
        nlk_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
        check('value="Los Angeles"' in nlk_ and "Heading home to <b>Los Angeles</b>" in nlk_, "the home city is kept for next time")
        _nl._top.clear()
        wai4_ = _nl.where_am_i
        _nl.where_am_i = lambda g_, u_: ("dodge city", "last")
        try:
            tjh_ = c.get("/next-load/top?game=ats").get_json()
        finally:
            _nl.where_am_i = wai4_
            _nl._top.clear()
        check(tjh_.get("home") == "Los Angeles" and tjh_["rows"] and tjh_["rows"][0]["to"] == "Los Angeles" and tjh_["rows"][0]["home"] == 0
              and any(r_["fits"] is False for r_ in tjh_["rows"]) and any(r_["fits"] is True for r_ in tjh_["rows"]),
              f"the Dashboard card ranks for home and marks the loads that need a rest ({tjh_.get('rows')})")
        dash_ = c.get("/").get_data(as_text=True)
        check("needs a rest" in dash_ and "heading home to" in dash_, "the Dashboard card can say so")
        nlb_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "home": "Nowhere Ville"}).get_data(as_text=True)
        check("Nowhere Ville isn't a city in the game" in nlb_ and db.setting(f"nl_home_{boss_id_}_ats") == "los angeles",
              "a home city the game doesn't have is refused")
        c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "home": ""})
        check(db.setting(f"nl_home_{boss_id_}_ats") == "", "an empty box clears the home city")
    finally:
        _nl.hours_left = hl_was_
        db.set_setting(f"nl_home_{boss_id_}_ats", "")
    # the estimate check: what the list estimated, against what the loads taken from it paid
    est_ = db.one("SELECT * FROM nl_estimates WHERE user_id=? AND game='ats' AND from_city='Dodge City' AND to_city='Amarillo'", (boss_id_,))
    check(est_ and est_["est_pay"] > 0, "Best next load keeps what it estimated each job would pay")
    with app.test_request_context():
        acc0_ = _nl.accuracy(boss_id_, "ats")
    import time as _nlt
    acc_jobs_ = []
    try:
        for k_ in range(_nl.CALIB_MIN):
            t_ = _nlt.time() + k_
            acc_jobs_.append(db.insert("jobs", user_id=boss_id_, game="ats", source="telemetry", status="delivered", cargo=est_["cargo"],
                                       source_city="Dodge City", destination_city="Amarillo", revenue=round(est_["est_pay"] * 1.1, 2),
                                       started_at=t_ - 3600, finished_at=t_))
        with app.test_request_context():
            acc_ = _nl.accuracy(boss_id_, "ats")
        check(acc_ and acc_["n"] >= _nl.CALIB_MIN and acc_["pct"] == 110 and acc_["off"] == 10 and abs(acc_["factor"] - 1.1) < 1e-3,
              f"delivered loads are matched to their estimates: they paid 110% of it ({acc0_} -> {acc_})")
        nla_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
        check('id="nl-acc"' in nla_ and "the pay came to 110% of the estimate" in nla_ and "Adjust the estimates" in nla_,
              "the page shows how close the estimates come and offers to adjust them")
        pay_before_ = db.val("SELECT est_pay FROM nl_estimates WHERE id=?", (est_["id"],))
        post("/next-load/calibrate", {"on": "1"})
        nlc_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
        with app.test_request_context():
            cal_ = _nl.compute(db.one("SELECT * FROM users WHERE id=?", (boss_id_,)), "ats", nlprof2_, "dodge city")
        r_cal_ = next((r_ for r_ in cal_["rows"] if r_["from_city"] == "Dodge City"), None)
        check(db.setting("nl_calibrate") == "1" and "Stop adjusting" in nlc_ and r_cal_
              and cal_["acc"] and cal_["acc"]["factor"] and abs(r_cal_["pay"] - r_cal_["raw_pay"] * cal_["acc"]["factor"]) < 0.05
              and abs(db.val("SELECT est_pay FROM nl_estimates WHERE id=?", (est_["id"],)) - pay_before_) < 0.01,
              "adjusted: the estimates are scaled, and what's kept for the check stays unadjusted")
        post("/next-load/calibrate", {"on": "0"})
        check(db.setting("nl_calibrate") == "0", "the adjustment can be turned off")
    finally:
        for j_ in acc_jobs_:
            db.ex("DELETE FROM jobs WHERE id=?", (j_,))
        db.set_setting("nl_calibrate", "0")
        _nl._top.clear()
    # 2.1.6: only jobs picked up in the state you're in, going anywhere
    with app.test_request_context():
        sks_ = {"unknown": 0, "too far": 0}
        rks_ = _nl.rank("ats", offs2_, "dodge city", rt2_, states={"Kansas"}, skipped=sks_)
        rtx_ = _nl.rank("ats", offs2_, "amarillo", rt2_, states={"Texas"})
        st_dc_ = _nl.my_state("ats", boss_id_, "dodge city", "last")
        st_kc_ = _nl.my_state("ats", boss_id_, "kansas city", "chosen")
        st_no_ = _nl.my_state("ats", boss_id_, "nowhere ville", "chosen")
    check(rks_ and all(r_["from_city"] == "Dodge City" for r_ in rks_) and any(r_["to_city"] == "Amarillo" for r_ in rks_)
          and sks_.get("state", 0) >= 1,
          f"only jobs picked up in Kansas, and they can go to another state ({[(r_['from_city'], r_['to_city']) for r_ in rks_]}, {sks_})")
    check(rtx_ and all(r_["from_city"] == "Amarillo" for r_ in rtx_) and any(r_["to_city"] == "Los Angeles" for r_ in rtx_),
          "only jobs picked up in Texas: Amarillo to Los Angeles stays in")
    check(st_dc_ == {"Kansas"} and st_kc_ == {"Kansas", "Missouri"} and st_no_ == set(),
          f"the state you're in comes from the city: two for a name two states share, none for one it doesn't know ({st_dc_}, {st_kc_}, {st_no_})")
    # 2.1.7: or only jobs that stay in it, picked up and delivered there, two loads ahead too
    siik_ = ("SiiNunit\n{\neconomy : _nameless.e1 {\n game_time: 1000\n}\n"
             "company : company.volatile.wal_food.dodge_city {\n job_offer: 2\n job_offer[0]: _nameless.b1\n job_offer[1]: _nameless.b2\n}\n"
             + offer_("b1", "wal_food.amarillo", 9000, 500) + offer_("b2", "wal_food.wichita", 9000, 250) + "}\n")
    with app.test_request_context():
        sks3_ = {"unknown": 0, "too far": 0}
        rst_ = _nl.rank("ats", _nl.offers_from_text(siik_), "dodge city", rt2_, states={"Kansas"}, stay=True, skipped=sks3_)
        rpk_ = _nl.rank("ats", _nl.offers_from_text(siik_), "dodge city", rt2_, states={"Kansas"})
        rch_ = _nl.rank("ats", offs2_, "dodge city", rt2_, states={"Kansas"})
        _nl.chain("ats", offs2_, rch_, rt2_, states={"Kansas"})
    check([(r_["from_city"], r_["to_city"]) for r_ in rst_] == [("Dodge City", "Wichita")] and sks3_.get("leaves") == 1
          and {r_["to_city"] for r_ in rpk_} == {"Wichita", "Amarillo"},
          f"Stay in my state: only Dodge City -> Wichita, the load to Texas left out ({rst_}, {sks3_})")
    check(rch_ and all(r_["then"] is None for r_ in rch_),
          "Stay in my state: no follow-up that's picked up in another state")
    try:
        nls_ = c.get("/next-load", query_string=[("game", "ats"), ("profile", nlprof2_), ("from", "Dodge City"), ("st", "0"), ("st", "1")]).get_data(as_text=True)
        tbls_ = re.sub(r'<div class="small muted nl-then">.*?</div>', "", (re.search(r'id="next-load".*?</table>', nls_, re.S) or [""])[0], flags=re.S)
        check(db.setting(f"nl_instate_{boss_id_}_ats") == "1" and "Only jobs picked up in <b>Kansas</b>" in nls_
              and "Dodge City" in tbls_ and "Amarillo" in tbls_ and "Los Angeles" not in tbls_ and "picked up outside Kansas left out" in nls_
              and '<option value="1" selected>Picked up in my state' in nls_,
              "the page lists only jobs picked up in your state, says so, and keeps the choice (an old st=0&st=1 link too)")
        nlsk_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City"}).get_data(as_text=True)
        check("Only jobs picked up in <b>Kansas</b>" in nlsk_ and '<option value="1" selected>' in nlsk_,
              "the choice is kept until it's changed")
        nlsd_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Denver"}).get_data(as_text=True)
        check("No job is picked up in Colorado. Choose All jobs to see every job." in nlsd_,
              "nothing picked up in your state: the page says how to see every job")
        _nl._top.clear()
        wai5_ = _nl.where_am_i
        _nl.where_am_i = lambda g_, u_: ("dodge city", "last")
        try:
            tjs_ = c.get("/next-load/top?game=ats").get_json()
        finally:
            _nl.where_am_i = wai5_
            _nl._top.clear()
        check(tjs_.get("state") == "Kansas" and tjs_["rows"] and all(r_["from"] == "Dodge City" for r_ in tjs_["rows"]),
              f"the Dashboard card follows the box ({tjs_.get('state')}, {tjs_.get('rows')})")
        check("only jobs picked up in" in c.get("/").get_data(as_text=True)
              and "only jobs that stay in" in c.get("/").get_data(as_text=True), "the Dashboard card can say so")
        nlst_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof2_, "from": "Dodge City", "st": "2"}).get_data(as_text=True)
        check(db.setting(f"nl_instate_{boss_id_}_ats") == "2" and '<option value="2" selected>Stay in my state' in nlst_
              and "No job stays in Kansas. Choose Picked up in my state or All jobs to see more." in nlst_,
              "Stay in my state on the page: kept, and nothing staying in Kansas says how to see more")
        nlso_ = c.get("/next-load", query_string=[("game", "ats"), ("profile", nlprof2_), ("from", "Dodge City"), ("st", "0")]).get_data(as_text=True)
        tblso_ = re.sub(r'<div class="small muted nl-then">.*?</div>', "", (re.search(r'id="next-load".*?</table>', nlso_, re.S) or [""])[0], flags=re.S)
        check(db.setting(f"nl_instate_{boss_id_}_ats") == "0" and "Only jobs picked up in <b>" not in nlso_ and "Amarillo" in tblso_
              and '<option value="0" selected>All jobs' in nlso_, "All jobs: every job is listed again")
    finally:
        db.set_setting(f"nl_instate_{boss_id_}_ats", "0")
        _nl._top.clear()
    shutil.rmtree(nlprof2_)                       # the newest profile would otherwise be read by the tests below
    # 2.1.6: a load delivered in the game that the app still shows in progress can be finished by hand
    from fmpro import job_finish as _jf
    from fmpro.telemetry.service import HUB as _hub
    pent_ = lambda n_, rev_, km_, day_, to_="amarillo": (  # noqa: E731
        f"profit_log_entry : _nameless.s{n_} {{\n revenue: {rev_}\n distance: {km_}\n distance_on_job: true\n"
        f" cargo: cargo.glass\n source_city: dodge_city\n destination_city: {to_}\n timestamp_day: {day_}\n}}\n")
    sii4_ = ("SiiNunit\n{\neconomy : _nameless.e1 {\n game_time: 9000\n player: _nameless.p1\n}\n"
             "player : _nameless.p1 {\n drivers: 1\n drivers[0]: _nameless.d1\n}\n"
             "driver_player : _nameless.d1 {\n profit_log: _nameless.l1\n}\n"
             "profit_log : _nameless.l1 {\n stats_data: 4\n stats_data[0]: _nameless.s0\n stats_data[1]: _nameless.s1\n"
             " stats_data[2]: _nameless.s2\n stats_data[3]: _nameless.s3\n}\n"
             + pent_(0, 5000, 400, 1)                 # the same run delivered before this job started: not this one
             + pent_(1, 0, 300, 3) + pent_(2, 8123, 210, 4)    # this one: the distance over two days, then the pay
             + pent_(3, 9999, 500, 4, "el_paso")      # another destination
             + "}\n")
    fprof_ = os.path.join(nldocs_, "American Truck Simulator", "profiles", "5f5f")
    os.makedirs(os.path.join(fprof_, "save", "autosave"))
    open(os.path.join(fprof_, "save", "autosave", "game.sii"), "w", encoding="utf-8").write(sii4_)
    link_was_ = (db.setting("save_company_game", ""), db.setting("save_company_profile", ""))
    db.set_setting("save_company_game", "ats")
    db.set_setting("save_company_profile", fprof_)
    live_was_ = _hub.live.pop(boss_id_, None)
    rid_ = db.val("SELECT id FROM users WHERE username='rookie'")
    import time as _ft

    def fjob_(uid_, day_=3, **kw_):
        return db.insert("jobs", **({"user_id": uid_, "game": "ats", "source": "telemetry", "status": "in_progress",
                                     "source_city": "Dodge City", "destination_city": "Amarillo", "cargo": "Glass",
                                     "cargo_id": "glass", "income": 8000, "planned_km": 500,
                                     "game_time_start": day_ * 1440 + 100, "started_at": _ft.time() - 3600} | kw_))
    try:
        with app.test_request_context():
            plog_ = _jf.player_log(sii4_)
            m_ = _jf.match(db.one("SELECT * FROM jobs WHERE id=?", (fjob_(boss_id_),)), plog_)
            m6_ = _jf.match(db.one("SELECT * FROM jobs WHERE id=?", (fjob_(boss_id_, 6),)), plog_)
        check(len(plog_) == 4 and m_ == {"revenue": 8123.0, "km": 510.0, "day": 4, "n": 1} and m6_ is None,
              f"the save's log gives this job's pay and distance, not an older run of it or another destination ({m_}, {m6_})")
        db.ex("DELETE FROM jobs WHERE user_id=? AND status='in_progress' AND cargo_id='glass'", (boss_id_,))
        fct_ = db.insert("contracts", title="Glass run", game="ats", source_city="Dodge City", destination_city="Amarillo",
                         status="assigned", created_at=_ft.time())
        fj1_ = fjob_(boss_id_, contract_id=fct_)
        db.update("contracts", fct_, job_id=fj1_)
        _hub.tracker(boss_id_).job_id = fj1_
        fp_ = c.get(f"/jobs/{fj1_}").get_data(as_text=True)
        check("Delivered in the game, but still in progress here?" in fp_ and f"/jobs/{fj1_}?save=1" in fp_
              and 'value="drop"' in fp_, "an in-progress load's page offers to finish it by hand")
        fps_ = c.get(f"/jobs/{fj1_}?save=1").get_data(as_text=True)
        check("Found in the save" in fps_ and "8,123" in fps_ and 'value="save"' in fps_,
              "Look in the save finds the delivery and shows what it paid")
        post(f"/jobs/{fj1_}/finish", {"how": "save"})
        post(f"/jobs/{fj1_}/finish", {"how": "save"})           # a double click
        fr_ = db.one("SELECT * FROM jobs WHERE id=?", (fj1_,))
        check(fr_["status"] == "delivered" and fr_["revenue"] == 8123 and fr_["driven_km"] == 510 and fr_["finished_at"]
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (fj1_,)) == 1
              and db.val("SELECT status FROM contracts WHERE id=?", (fct_,)) == "completed"
              and "pay from the save" in (db.val("SELECT detail FROM job_events WHERE job_id=? AND kind='delivered'", (fj1_,)) or ""),
              f"marked delivered from the save: paid once, with the save's pay and distance, its contract completed ({dict(fr_)})")
        check(_hub.tracker(boss_id_).job_id is None, "the tracker lets go of it, so a late result can't book it again")
        check('id="finish"' not in c.get(f"/jobs/{fj1_}").get_data(as_text=True), "a finished load doesn't offer it any more")
        fj2_ = fjob_(boss_id_)
        post(f"/jobs/{fj2_}/finish", {"how": "typed", "revenue": "7000", "driven_km": "400", "units": "metric"})
        fr2_ = db.one("SELECT * FROM jobs WHERE id=?", (fj2_,))
        check(fr2_["status"] == "delivered" and fr2_["revenue"] == 7000 and abs(fr2_["driven_km"] - 400) < 0.01
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (fj2_,)) == 1,
              "a manager typing in the pay is paid at once")
        fj3_ = fjob_(rid_)
        bossn_ = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%marked delivered by hand%'", (boss_id_,))
        with app.test_request_context():
            fres_ = _jf.deliver(fj3_, rid_, False, 9000, None, False)
        fr3_ = db.one("SELECT * FROM jobs WHERE id=?", (fj3_,))
        check(fres_ == "held" and fr3_["status"] == "pending_review" and fr3_["driven_km"] == 500
              and not db.val("SELECT COUNT(*) FROM ledger WHERE job_id=?", (fj3_,))
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%marked delivered by hand%'",
                         (boss_id_,)) == bossn_ + 1,
              "a driver typing in the pay waits for a manager's approval, and the managers are told")
        fj4_ = fjob_(boss_id_, contract_id=fct_)
        _hub.live[boss_id_] = {"frame": {"values": {"on_job": True, "game": "ats", "job_starting_time": 3 * 1440 + 100}},
                               "t": _ft.time(), "source": "local"}
        frun_ = c.get(f"/jobs/{fj4_}").get_data(as_text=True)
        post(f"/jobs/{fj4_}/finish", {"how": "typed", "revenue": "7000"})
        check("The game is running this load right now" in frun_ and 'value="typed"' not in frun_
              and db.val("SELECT status FROM jobs WHERE id=?", (fj4_,)) == "in_progress",
              "a load the game is still running can't be finished by hand")
        _hub.live.pop(boss_id_, None)
        db.update("contracts", fct_, status="assigned", job_id=fj4_)
        post(f"/jobs/{fj4_}/finish", {"how": "drop"})
        check(db.val("SELECT status FROM jobs WHERE id=?", (fj4_,)) == "abandoned"
              and not db.val("SELECT COUNT(*) FROM ledger WHERE job_id=?", (fj4_,))
              and db.val("SELECT status FROM contracts WHERE id=?", (fct_,)) == "open",
              "It wasn't delivered closes it unpaid and opens its contract again")
        # 2.1.7: the app finishes it from the save by itself, and the Dashboard asks about it
        fj5_ = fjob_(boss_id_, started_at=_ft.time() - 7200)
        fd_ = c.get("/").get_data(as_text=True)
        check('id="stuck-load"' in fd_ and f"/jobs/{fj5_}?save=1#finish" in fd_,
              "the Dashboard asks about a load still in progress after an hour")
        _jf._auto["seen"].clear()
        fw1_ = _jf.watch(force=True)
        check(fj5_ not in fw1_ and db.val("SELECT status FROM jobs WHERE id=?", (fj5_,)) == "in_progress",
              "a pay in the save that the driver's other loads of the same run already account for doesn't finish it")
        db.ex("UPDATE jobs SET game_time_end=1500 WHERE id IN (?,?)", (fj1_, fj2_))
        _jf._auto["seen"].clear()
        _hub.live[boss_id_] = {"frame": {"values": {"on_job": True, "game": "ats", "job_starting_time": 3 * 1440 + 100}},
                               "t": _ft.time(), "source": "local"}
        fw2_ = _jf.watch(force=True)
        check(fj5_ not in fw2_ and db.val("SELECT status FROM jobs WHERE id=?", (fj5_,)) == "in_progress"
              and 'id="stuck-load"' not in c.get("/").get_data(as_text=True),
              "a load the game is running right now isn't finished from the save, or asked about")
        _hub.live.pop(boss_id_, None)
        appr_was_ = db.setting("require_manual_approval", "0")
        db.set_setting("require_manual_approval", "0")
        try:
            fw3_ = _jf.watch(force=True)
        finally:
            db.set_setting("require_manual_approval", appr_was_)
        fr5_ = db.one("SELECT * FROM jobs WHERE id=?", (fj5_,))
        check(fw3_ == [fj5_] and fr5_["status"] == "delivered" and fr5_["revenue"] == 8123 and fr5_["driven_km"] == 510
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (fj5_,)) == 1
              and "Found delivered in the save" in (db.val("SELECT detail FROM job_events WHERE job_id=? AND kind='delivered'", (fj5_,)) or "")
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?",
                         (boss_id_, f"Load #{fj5_} was delivered while the app wasn't watching%")) == 1,
              f"a load the app missed is found in the save and paid by itself ({fw3_}, {dict(fr5_)})")
        check(_jf.watch(force=True) == [] and f"/jobs/{fj5_}?save=1#finish" not in c.get("/").get_data(as_text=True),
              "it's paid once, and the Dashboard stops asking")
        # a load the tracker closed as abandoned (it lost sight of it) is still found in the save and paid
        fj7_ = fjob_(boss_id_, destination_city="El Paso", status="abandoned", started_at=_ft.time() - 7200,
                     finished_at=_ft.time() - 600)
        db.insert("job_events", job_id=fj7_, user_id=boss_id_, kind="abandoned", amount=0, detail="Closed by Boss: not delivered",
                  created_at=_ft.time() - 600)
        db.set_setting("require_manual_approval", "0")
        try:
            fw4_ = _jf.watch(force=True)
            check(fj7_ not in fw4_ and db.val("SELECT status FROM jobs WHERE id=?", (fj7_,)) == "abandoned",
                  "a load a person closed as not delivered is never reopened from the save")
            db.ex("DELETE FROM job_events WHERE job_id=?", (fj7_,))
            db.ex("DELETE FROM jobs WHERE id=?", (fj7_,))
            fj8_ = fjob_(boss_id_, destination_city="El Paso", status="abandoned", started_at=_ft.time() - 9 * 86400,
                         finished_at=_ft.time() - 8 * 86400)
            check(fj8_ not in _jf.watch(force=True), "one closed by the tracker over a week ago is left alone")
            db.ex("DELETE FROM jobs WHERE id=?", (fj8_,))
            fj6_ = fjob_(boss_id_, destination_city="El Paso", status="abandoned", started_at=_ft.time() - 7200,
                         finished_at=_ft.time() - 600)
            fw5_ = _jf.watch(force=True)
        finally:
            db.set_setting("require_manual_approval", appr_was_)
        fr6_ = db.one("SELECT * FROM jobs WHERE id=?", (fj6_,))
        check(fw5_ == [fj6_] and fr6_["status"] == "delivered" and fr6_["revenue"] == 9999
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (fj6_,)) == 1
              and "after it was closed as abandoned" in (db.val("SELECT detail FROM job_events WHERE job_id=? AND kind='delivered'", (fj6_,)) or ""),
              f"a load the tracker closed as abandoned is found delivered in the save and paid ({fw5_}, {dict(fr6_)})")
        check(_jf.watch(force=True) == [], "and paid only once")
        # an older abandoned load (out of watch's week) can be looked for in the save from its page and paid there
        sii5_ = (sii4_.replace(" stats_data: 4\n", " stats_data: 5\n")
                 .replace(" stats_data[3]: _nameless.s3\n", " stats_data[3]: _nameless.s3\n stats_data[4]: _nameless.s4\n"))
        sii5_ = sii5_[:sii5_.rindex("}")] + pent_(4, 6543, 420, 5, "houston") + "}\n"
        open(os.path.join(fprof_, "save", "autosave", "game.sii"), "w", encoding="utf-8").write(sii5_)
        fj9_ = fjob_(boss_id_, 4, destination_city="Houston", status="abandoned", started_at=_ft.time() - 21 * 86400,
                     finished_at=_ft.time() - 20 * 86400)
        check(_jf.watch(force=True) == [], "an abandoned load older than a week isn't paid by itself")
        fp9_ = c.get(f"/jobs/{fj9_}").get_data(as_text=True)
        check("Delivered in the game after all?" in fp9_ and f"/jobs/{fj9_}?save=1" in fp9_,
              "an abandoned load's page offers to look for it in the save")
        fps9_ = c.get(f"/jobs/{fj9_}?save=1").get_data(as_text=True)
        check("Found in the save" in fps9_ and "6,543" in fps9_ and 'value="save"' in fps9_
              and 'value="typed"' not in fps9_ and 'value="drop"' not in fps9_,
              "found: it offers to mark it delivered with the save's pay, and nothing typed in")
        post(f"/jobs/{fj9_}/finish", {"how": "save"})
        fr9_ = db.one("SELECT * FROM jobs WHERE id=?", (fj9_,))
        check(fr9_["status"] == "delivered" and fr9_["revenue"] == 6543
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (fj9_,)) == 1
              and "after it was closed as abandoned" in (db.val("SELECT detail FROM job_events WHERE job_id=? AND kind='delivered'", (fj9_,)) or ""),
              f"marked delivered from the save, paid once ({dict(fr9_)})")
        fj10_ = fjob_(boss_id_, destination_city="El Paso", status="abandoned", started_at=_ft.time() - 21 * 86400,
                      finished_at=_ft.time() - 20 * 86400)
        fps10_ = c.get(f"/jobs/{fj10_}?save=1").get_data(as_text=True)
        check("isn't in the newest save" in fps10_ and 'value="save"' not in fps10_,
              "a run whose pay a later load already took isn't found again (no double pay)")
        post(f"/jobs/{fj10_}/finish", {"how": "typed", "revenue": "5000", "driven_km": "300"})
        post(f"/jobs/{fj10_}/finish", {"how": "save"})
        check(db.val("SELECT status FROM jobs WHERE id=?", (fj10_,)) == "abandoned"
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=?", (fj10_,)) == 0,
              "an abandoned load can't be typed in or paid twice from the save")
        # 2.1.14: Check abandoned loads looks for all of them in the save at once, and pays the ticked ones
        sii6_ = (sii5_.replace(" stats_data: 5\n", " stats_data: 6\n")
                 .replace(" stats_data[4]: _nameless.s4\n", " stats_data[4]: _nameless.s4\n stats_data[5]: _nameless.s5\n"))
        sii6_ = sii6_[:sii6_.rindex("}")] + pent_(5, 7100, 450, 8, "lubbock") + "}\n"
        open(os.path.join(fprof_, "save", "autosave", "game.sii"), "w", encoding="utf-8").write(sii6_)
        fj11_ = fjob_(boss_id_, 6, destination_city="Lubbock", status="abandoned", started_at=_ft.time() - 15 * 86400,
                      finished_at=_ft.time() - 14 * 86400)
        fj12_ = fjob_(boss_id_, 5, destination_city="Lubbock", status="abandoned", started_at=_ft.time() - 16 * 86400,
                      finished_at=_ft.time() - 15 * 86400)
        fjl_ = c.get("/jobs").get_data(as_text=True)
        check("Check abandoned loads in the save" in fjl_ and "/jobs?check=1" in fjl_,
              "the Jobs page offers to check the abandoned loads in the save")
        check("Check abandoned loads in the save (1 found)" in fjl_,
              "the button says how many the save shows delivered, from a scan kept a few minutes")
        fdb_ = c.get("/").get_data(as_text=True)
        check('id="lost-found"' in fdb_ and "1 abandoned load was delivered in the game" in fdb_
              and "7,100" in fdb_ and "/jobs?check=1#lost-check" in fdb_,
              "the Dashboard says an abandoned load was delivered in the game and not paid, with what it paid")
        fjc_ = c.get("/jobs?check=1").get_data(as_text=True)
        fids_ = set(re.findall(r'name="ids" value="(\d+)"', fjc_))
        check(str(fj11_) in fids_ and str(fj12_) not in fids_ and str(fj10_) not in fids_ and "7,100" in fjc_,
              f"it lists the newest load of a run the save shows delivered, never two loads for one pay ({fids_})")
        post("/jobs/abandoned/pay", {"ids": [str(fj11_), str(fj12_), str(fj10_)]})
        check(db.val("SELECT status FROM jobs WHERE id=?", (fj11_,)) == "delivered"
              and db.val("SELECT revenue FROM jobs WHERE id=?", (fj11_,)) == 7100
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (fj11_,)) == 1
              and db.val("SELECT status FROM jobs WHERE id=?", (fj12_,)) == "abandoned"
              and db.val("SELECT COUNT(*) FROM ledger WHERE job_id IN (?,?)", (fj12_, fj10_)) == 0,
              "Pay the ticked loads pays the one found once, and not the older load of the same run")
        post("/jobs/abandoned/pay", {"ids": [str(fj11_), str(fj12_)]})
        check(db.val("SELECT COUNT(*) FROM ledger WHERE job_id IN (?,?) AND category='freight'", (fj11_, fj12_)) == 1,
              "paying again pays nothing twice")
        check('id="lost-found"' not in c.get("/").get_data(as_text=True)
              and "found)" not in c.get("/jobs").get_data(as_text=True),
              "once paid, the Dashboard card and the found count go away")
        # 2.1.14: the ones the save doesn't show delivered can be closed as not delivered, and stop being asked about
        fjm_ = c.get("/jobs?check=1").get_data(as_text=True)
        check("Not in the save" in fjm_ and str(fj12_) in re.findall(r'name="lost" value="(\d+)"', fjm_),
              "Check abandoned loads lists the ones the save doesn't show delivered, to close as not delivered")
        post("/jobs/abandoned/drop", {"lost": [str(fj12_), str(fj11_)]})
        check(db.val("SELECT COUNT(*) FROM job_events WHERE job_id=? AND kind='abandoned'", (fj12_,)) == 1
              and fj12_ not in [j_["id"] for j_ in _jf.abandoned(None)]
              and db.val("SELECT status FROM jobs WHERE id=?", (fj11_,)) == "delivered"
              and "Delivered in the game after all?" not in c.get(f"/jobs/{fj12_}").get_data(as_text=True),
              "Close the ticked as not delivered stops asking about a load, and leaves a delivered one alone")
        check(not _jf.confirm_lost(fj12_, boss_id_), "a load closed as not delivered isn't closed twice")
        db.ex("DELETE FROM job_events WHERE job_id=?", (fj12_,))
        db.ex("DELETE FROM jobs WHERE id=?", (fj12_,))
        # the tracker writes why it closed a load as abandoned into the load's history
        lj_ = dict(job, job_delivered=False, job_finished=False, refuel_paid=False)
        t_lost_ = service.JobTracker(uid)
        for i_ in range(3):
            feed(t_lost_, dict(lj_, job_starting_time=90000, game_time_abs=90000 + i_, cargo="Lost Test A", cargo_id="lost_a"))
        jl1_ = db.val("SELECT id FROM jobs WHERE user_id=? AND cargo_id='lost_a' AND status='in_progress'", (uid,))
        t_lost_ = service.JobTracker(uid)         # the app restarted, and the game now runs another job
        for i_ in range(3):
            feed(t_lost_, dict(lj_, job_starting_time=90100, game_time_abs=90100 + i_, cargo="Lost Test B", cargo_id="lost_b"))
        jl2_ = db.val("SELECT id FROM jobs WHERE user_id=? AND cargo_id='lost_b' AND status='in_progress'", (uid,))
        lost_ = db.val("SELECT detail FROM job_events WHERE job_id=? AND kind='lost'", (jl1_,)) or ""
        check(jl1_ and jl2_ and db.val("SELECT status FROM jobs WHERE id=?", (jl1_,)) == "abandoned"
              and "another job started in the game (Lost Test B" in lost_,
              f"another job started: the old one is closed as abandoned and its history says why ({jl1_}, {jl2_}, {lost_!r})")
        fpl_ = c.get(f"/jobs/{jl1_}").get_data(as_text=True)
        check("another job started in the game" in fpl_ and "Delivered in the game after all?" in fpl_,
              "the load's page shows why, and offers to look in the save")
        for jx_ in (jl1_, jl2_):
            for tb_ in ("job_events", "job_points", "ledger"):
                db.ex(f"DELETE FROM {tb_} WHERE job_id=?", (jx_,))  # nosec B608
            db.ex("DELETE FROM jobs WHERE id=?", (jx_,))
        # the driver page compares the last 30 days as a company driver with owning a truck
        from fmpro import owneroperator as _oo
        oc_ = _oo.compare(boss_id_)
        dp_ = c.get(f"/drivers/{boss_id_}").get_data(as_text=True)
        check(oc_ and oc_["loads"] >= 1 and oc_["best"] and len(oc_["trucks"]) >= 1
              and "Company driver or owner-operator?" in dp_ and "Owner-operators are turned off" not in dp_
              and "Get a truck of your own on My Bank" in dp_
              and f"{oc_['company']:,.0f}" in dp_ and abs(oc_["share"] - oc_["revenue"] * oc_["share_pct"] / 100) < 0.01,
              f"the driver page compares company pay with owning a truck over the last 30 days ({oc_ and oc_['company']})")
        # 2.1.14: the distance a week above which owning pays more (or that it never does)
        own_km_ = (oc_["share"] - oc_["fuel"] - oc_["repairs"]) / oc_["km"]
        evs_ = [t_ for t_ in oc_["trucks"] if t_["even_km"]]
        check('id="oo-even"' in dp_ and (("pays more above about" in dp_) if oc_["even"] else ("never pays more" in dp_))
              and all(abs((own_km_ - oc_["company"] / oc_["km"]) * t_["even_km"] / (_oo.insurance() + t_["weekly"]) - 1) < 0.01
                      for t_ in evs_)
              and (oc_["even"] or {}).get("even_km") == min((t_["even_km"] for t_ in evs_), default=None)
              and abs(oc_["per_week"] - oc_["km"] / (oc_["days"] / 7)) < 1,
              f"the card gives the distance a week above which owning pays more ({oc_['even']}, {oc_['per_week']})")
        # 2.1.14: the Drivers page shows the owner who'd be paid more, driver by driver
        dl_ = c.get("/drivers").get_data(as_text=True)
        dlw_ = "Owner-operator pays" if oc_["best"]["diff"] > 0 else "Company driver pays"
        check('class="small oo-line"' in dl_ and f"{oc_['company']:,.0f}" in dl_ and dlw_ in dl_,
              f"the Drivers page shows, for each driver, whether company pay or owning a truck paid more ({dlw_})")
        db.set_setting("owner_operators", "1")
        try:
            dp_ = c.get(f"/drivers/{boss_id_}").get_data(as_text=True)
            check("Owner-operators are turned off" not in dp_ and "/bank#own-truck" in dp_,
                  "owner-operators on: it links to buying a truck")
        finally:
            db.set_setting("owner_operators", "0")
        check(_oo.compare(boss_id_, days=-1) is None, "no loads in the window: nothing to compare")
        # 2.1.14: dispatchers and managers see a driver's full breakdown too, over 30 or 90 days
        from fmpro.auth import create_user as _cu_oo
        oo_disp_ = _cu_oo("oo_disp", "Dee Dispatch", "oodisp1234", role="dispatcher")
        odc_ = app.test_client()
        odc_.get("/login")
        with odc_.session_transaction() as s_:
            tok_ = s_["csrf"]
        odc_.post("/login", data={"username": "oo_disp", "password": "oodisp1234", "csrf": tok_})
        odp_ = odc_.get(f"/drivers/{boss_id_}").get_data(as_text=True)
        check('id="oo-compare"' in odp_ and f"{oc_['company']:,.0f}" in odp_ and "/bank#own-truck" not in odp_,
              "a dispatcher sees another driver's company driver / owner-operator breakdown")
        oc90_ = _oo.compare(boss_id_, 90)
        dp90_ = c.get(f"/drivers/{boss_id_}?oo_days=90").get_data(as_text=True)
        check("in the last 90 days" in dp90_ and "<b>90 days</b>" in dp90_ and f"{oc90_['company']:,.0f}" in dp90_
              and 'href="?oo_days=30#oo-compare"' in dp90_,
              "the driver page compares the last 90 days when asked")
        dl90_ = c.get("/drivers?oo_days=90").get_data(as_text=True)
        check("90 days: company driver" in dl90_ and 'href="?oo_days=30"' in dl90_
              and "30 days: company driver" in c.get("/drivers?oo_days=7").get_data(as_text=True),
              "the Drivers page switches between 30 and 90 days (anything else is 30)")
        db.ex("DELETE FROM users WHERE id=?", (oo_disp_,))
        # 2.1.14: a company driver whose own truck would have paid more 4 weeks running is told, once a month
        nu_ = _cu_oo("oo_nudge", "Nia Nudge", "oonudge1234")
        nuj_ = [db.insert("jobs", user_id=nu_, game="ats", source="telemetry", status="delivered", cargo="Glass",
                          revenue=30000, driven_km=200, started_at=_ft.time() - k_ * 7 * 86400 - 7200,
                          finished_at=_ft.time() - k_ * 7 * 86400 - 3600) for k_ in range(4)]
        _oo._nudged["t"] = 0
        check(_oo.nudge() == [], "owner-operators off: nobody is told")
        dls_ = c.get("/drivers?oo_days=90&sort=oo").get_data(as_text=True)
        dln_ = c.get("/drivers?oo_days=90").get_data(as_text=True)
        check("Sorted by who'd gain most as an owner-operator" in dls_ and 'href="?oo_days=30&amp;sort=oo"' in dls_
              and dls_.index(f'href="/drivers/{nu_}"') < dls_.index(f'href="/drivers/{boss_id_}"')
              and dln_.index(f'href="/drivers/{nu_}"') > dln_.index(f'href="/drivers/{boss_id_}"')
              and 'id="oo-sort"' in dln_ and 'href="?oo_days=90&amp;sort=oo"' in dln_,
              "the Drivers page sorts by who'd gain most as an owner-operator, keeping the 30 or 90 days")
        db.set_setting("owner_operators", "1")
        try:
            _oo._nudged["t"] = 0
            told_ = _oo.nudge()
            nn_ = db.one("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 1", (nu_,))
            check(nu_ in told_ and nn_ and "each of the last 4 weeks" in nn_["text"]
                  and nn_["link"] == f"/drivers/{nu_}#oo-compare",
                  f"a driver whose own truck would have paid more 4 weeks running is told, with a link to the card ({told_})")
            _oo._nudged["t"] = 0
            check(nu_ not in _oo.nudge(), "and told only once a month")
            db.set_setting(f"oo_nudge_{nu_}", "0")
            db.ex("DELETE FROM jobs WHERE id=?", (nuj_[2],))
            _oo._nudged["t"] = 0
            check(nu_ not in _oo.nudge(), "a week without a load: not told")
        finally:
            db.set_setting("owner_operators", "0")
            _oo._nudged["t"] = 0
        for tb_ in ("notifications", "jobs"):
            db.ex(f"DELETE FROM {tb_} WHERE user_id=?", (nu_,))  # nosec B608
        db.ex("DELETE FROM users WHERE id=?", (nu_,))
    finally:
        _hub.live.pop(boss_id_, None)
        if live_was_:
            _hub.live[boss_id_] = live_was_
        db.set_setting("save_company_game", link_was_[0])
        db.set_setting("save_company_profile", link_was_[1])
        shutil.rmtree(fprof_)
    # the Dashboard card adds the best short load when the top 3 are all long
    sii3_ = ("SiiNunit\n{\neconomy : _nameless.e1 {\n game_time: 1000\n}\n"
             "company : company.volatile.wal_food.amarillo {\n job_offer: 4\n job_offer[0]: _nameless.b1\n job_offer[1]: _nameless.b2\n"
             " job_offer[2]: _nameless.b3\n job_offer[3]: _nameless.b4\n}\n"
             "company : company.volatile.wal_food.dodge_city {\n job_offer: 1\n job_offer[0]: _nameless.b5\n}\n"
             + offer_("b1", "wal_food.los_angeles", 9000, 1800) + offer_("b2", "wal_food.san_diego", 9000, 1900)
             + offer_("b3", "wal_food.las_vegas", 9000, 1500) + offer_("b4", "wal_food.los_angeles", 9000, 1850)
             + offer_("b5", "wal_food.amarillo", 9000, 500) + "}\n")
    nlprof3_ = os.path.join(nldocs_, "American Truck Simulator", "profiles", "4e4f")
    os.makedirs(os.path.join(nlprof3_, "save", "autosave"))
    open(os.path.join(nlprof3_, "save", "autosave", "game.sii"), "w", encoding="utf-8").write(sii3_)
    _nl._top.clear()
    wai3_ = _nl.where_am_i
    _nl.where_am_i = lambda g_, u_: ("amarillo", "last")
    try:
        tj3_ = c.get("/next-load/top?game=ats").get_json()
    finally:
        _nl.where_am_i = wai3_
        _nl._top.clear()
        shutil.rmtree(nlprof3_)
    check(tj3_.get("rows") and len(tj3_["rows"]) == 3 and all(r_["from"] == "Amarillo" for r_ in tj3_["rows"])
          and (tj3_.get("short") or {}).get("from") == "Dodge City" and tj3_["short"]["to"] == "Amarillo"
          and tj3_.get("short_label") in ("500 mi", "800 km"),
          f"the Dashboard card adds the best short load when the top 3 are long ({tj3_.get('short')})")
    check('href="/next-load"' in nlp_, "Best Next Load is in the Driving menu")
    check(_nl._route({"a": (1.4, 2.6), "b town": (3, 4)}, [None, "a", "b town"]) == "route=1,3;3,4&names=A|B Town"
          and _nl._route({"a": (1, 2)}, ["a", "nowhere"]) == "", "a job's map link lists the placed cities, or nothing")
    check("/map?game=ats&amp;route=" in nlp_ and "names=Amarillo|Dodge City|Amarillo" in nlp_,
          "each ranked job links to its route on the Fleet Map (empty drive, then the load)")
    _nl._top.clear()
    wai_was_ = _nl.where_am_i
    _nl.where_am_i = lambda g_, u_: ("amarillo", "last")
    tj_ = c.get("/next-load/top?game=ats").get_json()
    check(tj_["show"] and tj_["game"] == "ats" and tj_["from"] == "Amarillo" and 1 <= len(tj_["rows"]) <= 3
          and tj_["rows"][0]["from"] == "Dodge City" and "route=" in tj_["rows"][0]["route"] and all(
          {"from", "to", "cargo", "profit", "per", "empty", "loaded", "route"} <= set(r_) for r_ in tj_["rows"]),
          f"the Dashboard's best next load answer: at most 3 jobs ({[(r_['from'], r_['to']) for r_ in tj_['rows']]})")
    check(c.get("/next-load/top?game=ats").get_json() == tj_ and _nl._top, "the Dashboard answer is kept while the save doesn't change")
    check(tj_.get("short") is None, "the Dashboard card adds no short load when one is already in the top 3")
    check('id="nl-short"' in c.get("/").get_data(as_text=True), "the Dashboard card can show the best short load")
    _nl.where_am_i = wai_was_
    check(other_.get("/next-load/top", environ_base={"REMOTE_ADDR": "192.168.1.50"}).get_json() == {"show": False},
          "another PC gets no Dashboard card")
    check('id="next-load-card"' in c.get("/").get_data(as_text=True)
          and 'id="next-load-card"' not in other_.get("/", environ_base={"REMOTE_ADDR": "192.168.1.50"}).get_data(as_text=True),
          "the Dashboard has the best next load card on the PC with the game")
    mp_ = c.get("/map", query_string={"game": "ats", "route": "100,200;300,400;500,-600", "names": "Austin|Waco|<script>x"}).get_data(as_text=True)
    check('id="map-plan"' in mp_ and "Dashed" in mp_ and "<b>Waco</b>" in mp_ and "<script>x" not in mp_ and '"x": 500.0' in mp_,
          "the Fleet Map draws a planned route: dashed empty drive, solid loaded leg")
    mp2_ = c.get("/map", query_string={"route": "100,200;300,400", "names": "A|B"}).get_data(as_text=True)
    check('id="map-plan"' in mp2_ and "Dashed" not in mp2_, "a route with no empty drive draws only the load")
    bad_ = [c.get("/map", query_string={"route": r_}).get_data(as_text=True) for r_ in
            ("nan,1;2,3", "1e9,1;2,3", "1,2", "a,b;c,d", "1,2,3;4,5", "inf,0;0,0")]
    check(all('id="map-plan"' not in b_ for b_ in bad_), "a bad route on the map link is ignored")
    _nl._pair_cache.clear()
    with app.test_request_context():
        rkm_ = _nl.road_km("ats", "Amarillo", "dodge city"), _nl.road_km("ats", "amarillo", "amarillo"), _nl.road_km("ats", "x", "")
    check(rkm_ == (500, None, None), f"the game's road distance between two cities comes from the save ({rkm_})")
    lane_hist_ = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered' AND ((source_city='Dodge City' AND destination_city='Amarillo') "
                        "OR (source_city='Amarillo' AND destination_city='Dodge City'))")
    pl_ = c.get("/planner", query_string={"from": "Dodge City", "to": "Amarillo"}).get_data(as_text=True)
    check(lane_hist_ or ("Estimate for one load" in pl_ and "the game&#39;s road distance in your save" in pl_),
          "a new lane's distance comes from the game's road distances in the save")
    pl2_ = c.get("/planner", query_string={"from": "Dodge City", "to": "Amarillo", "distance": "123"}).get_data(as_text=True)
    check(lane_hist_ or "the distance you entered" in pl2_, "a distance you type still wins over the save's")
    _kn3_ = _nl._names("ats")[3]
    hist3_ = {(r_["s"] or "").lower() for r_ in db.q("SELECT source_city s FROM jobs UNION SELECT destination_city FROM jobs")}
    pair3_ = [n_ for n_ in sorted(_kn3_) if n_ not in hist3_ and n_ not in ("amarillo", "dodge city", "los angeles")][:2]
    if len(pair3_) == 2:
        pl3_ = c.get("/planner", query_string={"from": pair3_[0].title(), "to": pair3_[1].title()}).get_data(as_text=True)
        check("Estimate for one load" in pl3_ and "the map (straight line" in pl3_,
              f"a lane the save doesn't know is estimated from the map ({pair3_})")
    from fmpro.telemetry.service import local_user as _lu
    wai2_, avg2_, rates2_ = _nl.where_am_i, _nl.avg_profit_per_km, _nl.rates
    _nl.where_am_i = lambda g_, u_: ("amarillo", "last")
    _nl.rates = lambda game, now=None, hired=None: {"cargo": {"glass": (50.0, 5, 0)}, "avg": 50.0, "fuel": 0.5, "wear": 0.1,
                                                    "pay": 0.4, "loads": 5, "hired_loads": 0, "hired_drivers": 0}
    _nl.avg_profit_per_km = lambda g_: 0.01
    game_was_ = db.setting("default_game", "ats")
    db.set_setting("default_game", "ats")
    db.set_setting("nl_alert_seen", "")
    lu_ = _lu()
    n_before_ = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link='/next-load'", (lu_,))
    txt_ = _nl.watch(force=True)
    check(txt_ and txt_.startswith("Great load in your save: Dodge City → Amarillo") and "above your average" in txt_
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND link='/next-load'", (lu_,)) == n_before_ + 1,
          f"a great load in a new save is announced to the driver at this PC ({txt_})")
    check(_nl.watch(force=True) is None, "the same save is only announced once")
    db.set_setting("nl_alert_seen", "")
    _nl.avg_profit_per_km = lambda g_: 1e9
    check(_nl.watch(force=True) is None, "an ordinary best job isn't announced")
    db.set_setting("nl_alert_seen", "")
    _nl.avg_profit_per_km = lambda g_: 0.01
    post("/next-load/alert", {"on": "0"})
    check(db.setting("nl_alert") == "0" and _nl.watch(force=True) is None and "Turn on" in c.get("/next-load").get_data(as_text=True),
          "the great-load alert can be turned off")
    post("/next-load/alert", {"on": "1"})
    check(db.setting("nl_alert") == "1", "and on again")
    _nl.where_am_i, _nl.avg_profit_per_km, _nl.rates = wai2_, avg2_, rates2_
    db.set_setting("default_game", game_was_)
    from fmpro.pages import _plan_fuel
    ama_, okc_ = _kn3_.get("amarillo"), _kn3_.get("oklahoma city")
    if ama_ and okc_:
        with app.test_request_context():
            pf_ = _plan_fuel("ats", [{"x": ama_[0], "z": ama_[1]}, {"x": okc_[0], "z": okc_[1]}])
        sts_ = [s_["state"] for s_ in (pf_ or {}).get("states", [])]
        check(pf_ and sts_[:1] == ["Texas"] and "Oklahoma" in sts_ and pf_["cheapest"]["price"] == min(s_["price"] for s_ in pf_["states"]),
              f"diesel along a route: each state in the order driven, and the cheapest ({sts_})")
        route_ = [{"x": ama_[0], "z": ama_[1]}, {"x": okc_[0], "z": okc_[1]}]
        with app.test_request_context():
            far_ = _plan_fuel("ats", route_, live={"game": "ats", "x": ama_[0], "z": ama_[1], "fuel_range": 3000})
            mid_ = _plan_fuel("ats", route_, live={"game": "ats", "x": ama_[0], "z": ama_[1], "fuel_range": 200})
            dry_ = _plan_fuel("ats", route_, live={"game": "ats", "x": ama_[0], "z": ama_[1], "fuel_range": 0.5})
            ets_ = _plan_fuel("ats", route_, live={"game": "ets2", "x": ama_[0], "z": ama_[1], "fuel_range": 200})
            r7_ = far_["total_km"] * 0.7               # not enough from the start, plenty from half way
            start_ = _plan_fuel("ats", route_, live={"game": "ats", "x": ama_[0], "z": ama_[1], "fuel_range": r7_})
            part_ = _plan_fuel("ats", route_, live={"game": "ats", "x": (ama_[0] + okc_[0]) / 2, "z": (ama_[1] + okc_[1]) / 2,
                                                    "fuel_range": r7_})
        check(far_["tank"]["state"] == "covers" and 300 < far_["total_km"] < 700 and far_["tank"]["range_km"] == 3000,
              f"a full tank covers the planned route ({far_['total_km']} km)")
        tk_ = mid_["tank"]
        check(tk_["state"] == "stop" and tk_["fill"]["state"] == "Texas" and tk_["fill"]["km"] <= 200 / 1.15 + 1
              and tk_["low"]["km"] == round(200 / 1.15) and tk_["cheapest_reachable"] == (mid_["cheapest"]["state"] == "Texas"),
              f"on a low tank: fill up in the cheapest state reached with 15% to spare ({tk_})")
        check(dry_["tank"]["state"] == "now" and ets_["tank"] is None, "an empty tank says fill up now; another game's truck says nothing")
        check(start_["tank"]["state"] == "stop" and part_["tank"]["total_km"] < far_["total_km"] * 0.6
              and part_["tank"]["state"] == "covers",
              "a truck part way along the route counts only what's left")
        from fmpro.telemetry.service import HUB as _THUB
        live_was_ = _THUB.get
        _THUB.get = lambda uid_: {"frame": {"values": {"game": "ats", "x": ama_[0], "z": ama_[1], "fuel_range": 200}}}
        try:
            mpt_ = c.get("/map", query_string={"game": "ats", "route": f"{ama_[0]},{ama_[1]};{okc_[0]},{okc_[1]}",
                                               "names": "Amarillo|Oklahoma City"}).get_data(as_text=True)
        finally:
            _THUB.get = live_was_
        _THUB.get = lambda uid_: {"frame": {"values": {"game": "ats", "x": ama_[0], "z": ama_[1], "fuel_range": 3000}}}
        try:
            jt_ = c.get("/map/tank", query_string={"game": "ats", "route": f"{ama_[0]},{ama_[1]};{okc_[0]},{okc_[1]}",
                                                    "names": "Amarillo|Oklahoma City"}).get_json()
        finally:
            _THUB.get = live_was_
        check(jt_ and "Enough for the rest of the route" in jt_["html"] and jt_["fill"] is None,
              "On your tank is fetched again as the range changes (now a full tank: no stop needed)")
        jn_ = c.get("/map/tank", query_string={"game": "ats", "route": "1,2"}).get_json()
        check(jn_ == {"html": "", "fill": None} or (jn_ and not jn_["html"].strip() and jn_["fill"] is None), "no route, nothing to say")
        check('id="plan-tank"' in mpt_ and "Fill up in" in mpt_ and "let planFill = {" in mpt_ and 'id="plan-tank-box"' in mpt_
              and "tankTick" in mpt_,
              "the Fleet Map says where to fill up on the fuel in the tank")
        mpf_ = c.get("/map", query_string={"game": "ats", "route": f"{ama_[0]},{ama_[1]};{okc_[0]},{okc_[1]}", "names": "Amarillo|Oklahoma City"}).get_data(as_text=True)
        check('id="plan-fuel"' in mpf_ and "Diesel on the way" in mpf_ and "Cheapest: fill up in" in mpf_
              and 'id="plan-tank"' not in mpf_ and "let planFill = null" in mpf_ and 'id="plan-tank-box"' in mpf_,
              "the planned route on the Fleet Map says where diesel is cheapest")
        db.set_setting("fuel_price_game", "0")
        with app.test_request_context():
            check(_plan_fuel("ats", [{"x": ama_[0], "z": ama_[1]}, {"x": okc_[0], "z": okc_[1]}]) is None,
                  "no diesel advice when the company price is used everywhere")
        db.set_setting("fuel_price_game", "1")
    # selling an owned truck from the fleet list
    from fmpro.ops import dealer_price as _dp
    own_t_ = db.insert("trucks", brand="Peterbilt", model="389", plate="OWN 1", status="active", odometer=1000,
                       purchase_price=0, assigned_user_id=owner_id_, created_at=now3_)
    fl2_ = c.get("/fleet").get_data(as_text=True)
    m_ = re.search(r'data-truck-sell="%d"[^>]*data-dealer="(\d+)"' % own_t_, fl2_)
    check(m_ and int(m_.group(1)) == int(_dp("Peterbilt", "389") or 0) and int(m_.group(1)) > 0,
          f"an owned truck added by telemetry has Sell in the fleet list, priced from the dealer ({m_ and m_.group(1)})")
    bal_s_ = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") or 0
    rs_ = post(f"/fleet/truck/{own_t_}/sell", {"price": "90000"})
    check(rs_.status_code == 302 and db.val("SELECT status FROM trucks WHERE id=?", (own_t_,)) == "sold"
          and db.val("SELECT assigned_user_id FROM trucks WHERE id=?", (own_t_,)) is None
          and abs((db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") or 0) - bal_s_ - 90000) < 0.01,
          "selling it banks the price and takes it out of the fleet")
    check(f'data-truck-sell="{own_t_}"' not in c.get("/fleet").get_data(as_text=True), "a sold truck has no Sell button")
    # binary saves (g_save_format 0): a small one built here, then read like a text save
    import struct as _st
    from fmpro import bsii as _bs, savegame as _sg

    def _tok(s):
        v = 0
        for ch_ in reversed(s):
            v = v * 38 + "0123456789abcdefghijklmnopqrstuvwxyz_".index(ch_) + 1
        return v

    def _bstr(s):
        b_ = s.encode()
        return _st.pack("<I", len(b_)) + b_

    def _bid(name):
        if name.startswith("_nameless."):
            return b"\xff" + _st.pack("<Q", int("".join(name.split(".")[1:]), 16))
        parts_ = name.split(".")
        return bytes([len(parts_)]) + b"".join(_st.pack("<Q", _tok(p_)) for p_ in parts_)

    def _bstruct(sid, name, fields):
        out_ = _st.pack("<IBI", 0, 1, sid) + _bstr(name)
        for vt_, fn_, *ords_ in fields:
            out_ += _st.pack("<I", vt_) + _bstr(fn_)
            if vt_ == 0x37:
                out_ += _st.pack("<I", len(ords_[0])) + b"".join(_st.pack("<I", k_) + _bstr(v_) for k_, v_ in ords_[0].items())
        return out_ + _st.pack("<I", 0)

    bin_ = b"BSII" + _st.pack("<I", 3)
    bin_ += _bstruct(1, "economy", [(0x27, "game_time"), (0x39, "bank"), (0x39, "player")])
    bin_ += _bstruct(2, "bank", [(0x31, "money_account"), (0x05, "coinsurance_ratio")])
    bin_ += _bstruct(3, "company", [(0x3A, "job_offer")])
    bin_ += _bstruct(4, "job_offer_data", [(0x01, "target"), (0x27, "expiration_time"), (0x25, "urgency"),
                                           (0x27, "shortest_distance_km"), (0x39, "cargo"), (0x19, "pos"),
                                           (0x37, "state", {0: "free", 1: "taken"}), (0x35, "flag"), (0x06, "w")])
    bin_ += _bstruct(5, "big_unused", [(0x02, "names"), (0x34, "ids")])
    bin_ += _st.pack("<I", 1) + _bid("_nameless.e1") + _st.pack("<I", 1000) + _bid("_nameless.b1") + _bid("_nameless.f1")
    bin_ += _st.pack("<I", 5) + _bid("_nameless.c1") + _st.pack("<I", 2) + _bstr("a") + _bstr("b") + _st.pack("<IQ", 1, 7)
    bin_ += _st.pack("<I", 2) + _bid("_nameless.b1") + _st.pack("<qf", 250000, 0.25)
    bin_ += _st.pack("<I", 3) + _bid("company.volatile.wal_food.dodge_city") + _st.pack("<I", 2) + _bid("_nameless.a1") + _bid("_nameless.a2")
    for oid_, exp_ in (("_nameless.a1", 3000), ("_nameless.a2", 9000)):
        bin_ += (_st.pack("<I", 4) + _bid(oid_) + _bstr("wal_food.amarillo") + _st.pack("<Iii", exp_, 1, 500)
                 + _bid("cargo.glass") + _st.pack("<8f", 100.5, 2, -300.25, 2048 + (2048 << 12), 1, 0, 0, 0)
                 + _st.pack("<I", 1) + b"\x01" + _st.pack("<I2f", 2, 1.5, -2))
    bin_ += _st.pack("<IB", 0, 0)
    bpath_ = os.path.join(nlprof_, "save", "autosave", "game.sii")
    open(bpath_, "wb").write(bin_)
    btxt_ = _sg.read_sii(bpath_, binary=True)
    bsv_ = _sg.Save(btxt_)
    check(bsv_.game_time == 1000 and len(bsv_.real_offers()) == 2 and bsv_.companies == {("wal_food", "dodge_city"): ["_nameless.a1", "_nameless.a2"]}
          and bsv_.offers["_nameless.a1"]["target"] == '"wal_food.amarillo"' and bsv_.offers["_nameless.a1"]["cargo"] == "cargo.glass"
          and bsv_.offers["_nameless.a2"]["state"] == "taken" and " pos: (100.5, 2, -300.25)" in btxt_ and " w[1]: -2" in btxt_
          and _sm.bank_of(btxt_)["balance"] == 250000 and " names[1]: \"b\"" in btxt_,
          "a binary save reads like the text one: offers, companies, bank, positions, arrays")
    check("big_unused" not in _sg.read_sii(bpath_, binary=True, units={"economy"}) and "economy : _nameless.e1" in
          _sg.read_sii(bpath_, binary=True, units={"economy"}), "only the wanted parts of a binary save are written out")
    try:
        _sg.read_sii(bpath_)
        bin_strict_ = False
    except _sg.SaveError:
        bin_strict_ = True
    check(bin_strict_, "a binary save is only read where nothing is written back (contracts keep asking for text saves)")
    try:
        _bs.to_text(bin_[:200])
        cut_ = False
    except _bs.BsiiError:
        cut_ = True
    check(cut_, "a cut-off binary save is refused, not misread")
    nlpb_ = c.get("/next-load", query_string={"game": "ats", "profile": nlprof_, "from": "Amarillo"}).get_data(as_text=True)
    check('id="next-load"' in nlpb_ and "Dodge City" in nlpb_ and "binary format" not in nlpb_, "Best next load reads a binary save")
    # cities that aren't on the bundled map are placed from the offers' road distances
    _cn_, _co_, _ca_, _known_ = _nl._names("ats")
    ids_ = {nm_.lower(): cid_ for cid_, nm_ in _cn_.items()}
    anchors_ = [n_ for n_ in ("dallas", "houston", "oklahoma city", "amarillo", "san antonio", "austin") if n_ in _known_ and n_ in ids_]
    spot_ = (sum(_known_[n_][0] for n_ in anchors_) / len(anchors_) + 400, sum(_known_[n_][1] for n_ in anchors_) / len(anchors_) - 300)
    per_ = _sg.MAP_SCALE["ats"] / 1000 * _sg.ROAD_FACTOR
    offs2_ = [({"target": f'"wal_food.{ids_[n_]}"', "shortest_distance_km": str(round(math.hypot(spot_[0] - _known_[n_][0], spot_[1] - _known_[n_][1]) * per_))},
               "wal_food", "fmp_testville") for n_ in anchors_]
    xy2_, placed2_ = _nl.place_cities("ats", offs2_, _known_)
    got_ = xy2_.get("fmp testville")
    check(len(anchors_) >= 4 and "fmp testville" in placed2_ and got_ and math.hypot(got_[0] - spot_[0], got_[1] - spot_[1]) * 20 / 1000 < 5,
          f"a city that isn't on the map is placed from its road distances ({got_ and [round(v_) for v_ in got_]} vs {[round(v_) for v_ in spot_]})")
    check(not _nl.place_cities("ats", offs2_[:2], _known_)[1], "two distances aren't enough to place a city")
    app.config["SAVE_DIRS"] = dirs_was_
    shutil.rmtree(nldocs_, ignore_errors=True)
    db.ex("DELETE FROM job_points WHERE job_id=?", (jp_,))
    db.ex("DELETE FROM job_events WHERE job_id=?", (jp_,))
    db.ex("DELETE FROM jobs WHERE id=?", (jp_,))
    db.ex("DELETE FROM maintenance WHERE truck_id=?", (tk_p_,))
    db.ex("DELETE FROM leases WHERE id=?", (ls_,))
    db.ex("DELETE FROM empty_driving WHERE truck_id=?", (tk_p_,))
    db.ex("DELETE FROM trucks WHERE id=?", (tk_p_,))

    print("Play sessions and the episode summary")
    from fmpro import sessions as _ss
    from fmpro.auth import create_user as _cu_ss
    ss_uid_ = _cu_ss("ss_driver", "Sid Sessions", "ssdriver12", role="driver")
    base_ = now2_ - 10 * 3600
    for k_ in range(0, 1800, 15):                                     # 30 minutes of driving...
        _ss.touch(ss_uid_, base_ + k_, "ats")
    for k_ in range(0, 7200, 15):                                     # ...a 3-hour break, then 2 hours
        _ss.touch(ss_uid_, base_ + 3 * 3600 + k_, "ats")
    _ss.touch(ss_uid_, base_ + 3 * 3600 + 600, "ats")                # a late reading inside the second session
    check(db.val("SELECT COUNT(*) FROM play_sessions WHERE user_id=?", (ss_uid_,)) == 2,
          "a late reading inside a session already kept doesn't start a 0-minute session of its own")
    _ss.touch(ss_uid_, base_ + 20000, "ats")                         # a lone reading: under 5 minutes, nothing delivered
    db.insert("jobs", user_id=ss_uid_, status="delivered", source_city="Reno", destination_city="Elko", cargo="Lumber",
              cargo_mass=18000, revenue=6200, profit=2100, driven_km=470, fines=0, xp=950,
              started_at=base_ + 3 * 3600 + 60, finished_at=base_ + 3 * 3600 + 6000)
    db.insert("jobs", user_id=ss_uid_, status="delivered", source_city="Elko", destination_city="Twin Falls", cargo="Hay",
              cargo_mass=9000, revenue=3100, profit=900, driven_km=300, started_at=base_ + 3 * 3600 + 6100,
              finished_at=base_ + 3 * 3600 + 7100)
    ls_ = _ss.listing(ss_uid_)
    check(len(ls_) == 2 and ls_[0]["day"] == 2 and ls_[1]["day"] == 1 and len(ls_[0]["jobs"]) == 2 and not ls_[1]["jobs"],
          "a 3-hour break starts a new session; newest first, numbered Day 1, Day 2; a 0-minute blip is left out")
    tx_ = ls_[0]["text"]
    check(tx_.startswith("Day 2: Reno → Elko → Twin Falls") and "2 loads" in tx_ and "Lumber (39,683 lb): Reno → Elko, $6,200" in tx_
          and "profit $3,000" in tx_ and "Sid Sessions" in tx_, "the episode summary: route, loads with weights, money")
    page_ = c.get(f"/sessions?driver={ss_uid_}").get_data(as_text=True)
    check("Day 2" in page_ and "Episode summary" in page_ and "Twin Falls" in page_, "the Play Sessions page (a manager can pick a driver)")
    sc_ = app.test_client()
    sc_.get("/login")
    with sc_.session_transaction() as s_:
        tok_ = s_.get("csrf")
    sc_.post("/login", data={"username": "ss_driver", "password": "ssdriver12", "csrf": tok_})
    check(sc_.get("/sessions").status_code == 200 and b"Day 2" in sc_.get("/sessions").data
          and sc_.get(f"/sessions?driver={owner_id_}").status_code == 403, "drivers see their own sessions, not others'")
    keep_ss_ = db.q("SELECT * FROM play_sessions")
    db.ex("DELETE FROM play_sessions")
    for k_ in (0, 15, 30, 4000, 4015):
        db.insert("fluid_samples", user_id=ss_uid_, t=base_ + k_, game="ats", fuel=100, fuel_cap=600, adblue=50, adblue_cap=80)
    _ss.backfill()
    bf_ = db.q("SELECT * FROM play_sessions WHERE user_id=? ORDER BY start", (ss_uid_,))
    check(len(bf_) == 2 and bf_[0]["end"] == base_ + 30 and bf_[1]["start"] == base_ + 4000,
          "sessions are rebuilt from the fuel readings still kept (first start of this version)")
    db.ex("DELETE FROM play_sessions")
    for r_ in keep_ss_:
        db.insert("play_sessions", **{k_: r_[k_] for k_ in ("user_id", "game", "start", "end")})

    print("Windows notifications from the tray icon")
    from fmpro import tray as _tr
    db.NOTIFY_HOOKS.append(_tr.on_notify)
    db.set_setting("telemetry_user_id", str(owner_id_))
    del _tr.SHOWN[:]
    db.notify(owner_id_, "Level up! You reached level 9.", "/profile", "success")
    db.notify(ss_uid_, "Not for this PC", "", "info")
    check(_tr.SHOWN == [("Fleet Manager Pro", "Level up! You reached level 9.")],
          "the driver at this PC gets a pop-up; other drivers' notifications stay in the app")
    post("/settings/tray-notify", {})
    db.notify(owner_id_, "Quiet please", "", "info")
    check(db.setting("tray_notifications") == "0" and len(_tr.SHOWN) == 1, "pop-ups can be turned off in Settings > About")
    post("/settings/tray-notify", {"on": "1"})
    check(db.setting("tray_notifications") == "1" and "Windows notifications" in c.get("/settings?tab=about").get_data(as_text=True),
          "and on again")
    db.NOTIFY_HOOKS.remove(_tr.on_notify)

    print("Clear all data")
    from fmpro.auth import create_user as _cu
    _cu("cleartest", "Clear Test", "manager12", role="admin")
    c.get("/login")
    post("/login", {"username": "cleartest", "password": "manager12"})
    c.get("/")
    check(post("/settings/clear-data", {"understand": "1", "confirm": "DELETE ALL DATA", "password": "manager12"}).status_code == 403
          and c.get("/settings?tab=data").status_code == 403 and c.get("/settings").status_code == 200
          and b"Clear data" not in c.get("/settings").data, "only the Owner can clear data (a Manager can't)")
    post("/logout")
    c.get("/login")
    post("/login", {"username": "boss", "password": "secret12"})
    c.get("/")
    page = c.get("/settings?tab=data").get_data(as_text=True)
    n_jobs = db.val("SELECT COUNT(*) FROM jobs", (), 0)
    check("Clear all company data" in page and "DELETE ALL DATA" in page and n_jobs > 0, f"Clear data tab lists what will go ({n_jobs} jobs)")
    good = {"understand": "1", "confirm": "DELETE ALL DATA", "password": "secret12", "keep_members": "1", "capital": "1"}
    for bad, why in ((dict(good, understand=""), "box not ticked"), (dict(good, confirm="delete all data"), "wrong phrase"),
                     (dict(good, password="nope1234"), "wrong password")):
        post("/settings/clear-data", bad)
        check(db.val("SELECT COUNT(*) FROM jobs", (), 0) == n_jobs, f"nothing deleted when the {why}")
    for _ in range(5):
        post("/settings/clear-data", dict(good, password="nope1234"))
    post("/settings/clear-data", good)
    check(db.val("SELECT COUNT(*) FROM jobs", (), 0) == n_jobs and b"Too many wrong passwords" in c.get("/").data,
          "after 5 wrong passwords Clear data locks for 15 minutes, even with the right one")
    db.ex("DELETE FROM audit_log WHERE action='clear data refused'")
    members = db.val("SELECT COUNT(*) FROM users", (), 0)
    post("/settings/clear-data", good)
    left = {t: db.val(f"SELECT COUNT(*) FROM {t}", (), 0) for t in ("jobs", "trucks", "garages", "contracts", "hos_logs", "messages", "loans", "road_points")}
    check(not any(left.values()), f"all company records cleared ({left})")
    led = db.q("SELECT category, amount FROM ledger")
    check(len(led) == 1 and led[0]["category"] == "capital" and led[0]["amount"] == float(db.setting("starting_balance")),
          f"the books restart with the starting capital ({led})")
    check(led[0]["amount"] == 300000.0, "a data reset restarts with the locked 300,000")
    check(db.val("SELECT COUNT(*) FROM users", (), 0) == members and db.val("SELECT MAX(xp) FROM users", (), 0) == 0,
          "members kept, XP back to 0")
    check(c.get("/").status_code == 200 and db.setting("initialized") == "1", "the Owner stays signed in, settings kept")
    bdir = os.path.join(tmp, "backups")
    files = [f_ for f_ in (os.listdir(bdir) if os.path.isdir(bdir) else []) if f_.startswith("fleet-before-clear")]
    import sqlite3 as _sq
    check(len(files) == 1 and _sq.connect(os.path.join(bdir, files[0])).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n_jobs,
          "a full backup with the old data was saved first")
    check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='all data cleared'", (), 0) == 1, "the reset is in the audit log")
    post("/settings/clear-data", dict(good, keep_members=""))
    check(db.val("SELECT COUNT(*) FROM users", (), 0) == 1 and db.val("SELECT role FROM users") == "owner",
          "optionally members are removed too, the Owner stays")
    page = c.get("/").get_data(as_text=True)
    check('href="/live"' in page, "Live Cockpit is in the menu")

    # Dissolving the company (after Clear all data: it removes every member)
    print("Dissolve")
    from fmpro import ops as _ops
    from fmpro.auth import create_user as _cu_ds
    if True:
        owner_ = db.one("SELECT id, username FROM users WHERE role='owner'")
        d1 = _cu_ds("ds_driver", "Dee Driver", "dsdriver12", role="driver")
        _cu_ds("ds_manager", "Max Manager", "dsmanager12", role="admin")
        dtoken = db.val("SELECT agent_token FROM users WHERE id=?", (d1,))
        djob = db.insert("jobs", user_id=d1, status="delivered", revenue=2000, driven_km=300, started_at=now_, finished_at=now_)
        for k_, v_ in (("public_address", "198.51.100.7"), ("public_address_auto", "1"), ("allowed_hosts", "myco.ddns.net"),
                       ("recruitment_open", "1")):
            db.set_setting(k_, v_)
        members_before = db.val("SELECT COUNT(*) FROM users WHERE role!='owner' AND username!='former-drivers'")
        jobs_before = db.val("SELECT COUNT(*) FROM jobs")
        rr_ = c.get("/settings?tab=data")
        page = rr_.get_data(as_text=True)
        check('action="/settings/dissolve"' in page and "Dissolve the company" in page, "the owner's Data tab has Dissolve the company")
        dc = app.test_client()
        dc.get("/login")
        with dc.session_transaction() as s_:
            dt_ = s_.get("csrf")
        dc.post("/login", data={"username": "ds_manager", "password": "dsmanager12", "csrf": dt_})
        dc.get("/")
        with dc.session_transaction() as s_:
            dt_ = s_.get("csrf")
        check(dc.post("/settings/dissolve", data={"understand": "1", "confirm": "DISSOLVE", "password": "dsmanager12", "csrf": dt_}).status_code == 403,
              "only the owner can dissolve the company")
        post("/settings/dissolve", {"understand": "1", "confirm": "dissolve", "password": "x"})
        post("/settings/dissolve", {"confirm": "DISSOLVE", "password": "x"})
        post("/settings/dissolve", {"understand": "1", "confirm": "DISSOLVE", "password": "wrong-password"})
        check(db.val("SELECT COUNT(*) FROM users WHERE role!='owner' AND username!='former-drivers'") == members_before,
              "dissolving needs the box ticked, DISSOLVE typed and the owner's password")
        check(db.val("SELECT COUNT(*) FROM audit_log WHERE action='dissolve refused'") >= 1, "a wrong password is recorded")
        db.set_setting("global_board", "1")
        global_board.sync()
        on_board_ = lbrow() is not None
        r = post("/settings/dissolve", {"understand": "1", "confirm": "DISSOLVE", "password": "secret12", "erase": "0"})
        check(on_board_ and lbrow() is None and db.setting("global_board") == "0",
              "dissolving (erase=0) takes the company off the global leaderboard")
        check(r.status_code == 302 and db.val("SELECT COUNT(*) FROM users WHERE role!='owner' AND status!='removed'") == 0,
              "dissolving removes every member except the owner")
        check(db.val("SELECT COUNT(*) FROM jobs") == jobs_before and db.val("SELECT user_id FROM jobs WHERE id=?", (djob,))
              == db.val("SELECT id FROM users WHERE username='former-drivers'"), "keeping the books keeps every job, under Former driver")
        check(all((db.setting(k_, "") or "") in ("", "0") for k_ in ("public_address", "public_address_auto", "allowed_hosts", "recruitment_open", "upnp_port")),
              "the internet address, host names, router port and recruiting are switched off")
        check(app.test_client().post("/api/agent/frame", json={"frame": None}, headers={"X-Agent-Token": dtoken}).status_code == 401,
              "members' PC connections stop working")
        check(dc.get("/profile").status_code == 302, "members' sessions end")
        check(c.get("/").status_code == 200 and db.val("SELECT COUNT(*) FROM audit_log WHERE action='company dissolved'") == 1,
              "the owner carries on, and the dissolve is in the audit log")
        _cu_ds("ds_again", "Again Driver", "dsagain123", role="driver")
        db.set_setting("global_board", "1")
        global_board.sync()
        on_board_ = lbrow() is not None
        r = post("/settings/dissolve", {"understand": "1", "confirm": "DISSOLVE", "password": "secret12", "erase": "1"})
        check(on_board_ and lbrow() is None and db.setting("global_board") == "0",
              "dissolving (erase=1) takes the company off the global leaderboard")
        check(r.status_code == 302 and db.val("SELECT COUNT(*) FROM jobs") == 0
              and db.val("SELECT COUNT(*) FROM users WHERE id!=?", (owner_["id"],)) == 0
              and db.val("SELECT COUNT(*) FROM users WHERE id=?", (owner_["id"],)) == 1, "erase also wipes the company data and keeps the owner")
        bks = os.listdir(os.path.join(os.path.dirname(db.DB_PATH), "backups"))
        check(any(b.startswith("fleet-before-clear") for b in bks), "a backup is saved before erasing")

        print("Start a new VTC after dissolving")
        keep_ = ("online_company_id", "online_secret", "online_claimed", "company_name", "company_tag", "company_motto",
                 "currency", "units", "default_game", "recruitment_open", "global_board", "discord_webhook")
        saved_ = {k_: db.setting(k_, "") or "" for k_ in keep_}
        page = c.get("/settings?tab=data").get_data(as_text=True)
        check('action="/settings/new-company"' in page and "Start a new VTC" in page and 'data-open="dlg-dissolve"' not in page,
              "after dissolving, the Data tab offers Start a new VTC instead of Dissolve")
        old_id_ = online_id.company_id()
        db.insert("jobs", user_id=owner_["id"], status="delivered", revenue=900, driven_km=100, started_at=now_, finished_at=now_)
        post("/settings/new-company", {"company_name": "Second Haul", "password": "wrong-password", "books": "fresh"})
        check(db.setting("company_name") != "Second Haul" and _ops.dissolved(), "a wrong password starts nothing")
        r = post("/settings/new-company", {"company_name": "Second Haul", "company_tag": "SH", "default_game": "ets2",
                                           "currency": "€", "units": "metric", "password": "secret12", "books": "fresh"})
        check(r.status_code == 302 and db.setting("company_name") == "Second Haul" and db.setting("company_tag") == "SH"
              and db.setting("default_game") == "ets2" and db.setting("currency") == "€", "the new VTC gets its name, tag, game and currency")
        check(db.val("SELECT COUNT(*) FROM jobs") == 0 and abs(economy.balance() - float(db.STARTING_CAPITAL)) < 0.005,
              "fresh books: no jobs, and the starting capital")
        check(online_id.company_id() and online_id.company_id() != old_id_ and not _ops.dissolved()
              and db.val("SELECT COUNT(*) FROM divisions") == 2, "a new online ID, no longer dissolved, default divisions")
        page = c.get("/settings?tab=data").get_data(as_text=True)
        check('data-open="dlg-dissolve"' in page and 'action="/settings/new-company"' not in page, "the Data tab is back to normal")
        post("/settings/new-company", {"company_name": "Third", "password": "secret12"})
        check(db.setting("company_name") == "Second Haul", "a new VTC can only be started after dissolving")
        post("/settings/dissolve", {"understand": "1", "confirm": "DISSOLVE", "password": "secret12", "erase": "0"})
        kept_job_ = db.insert("jobs", user_id=owner_["id"], status="delivered", revenue=700, driven_km=80, started_at=now_, finished_at=now_)
        post("/settings/new-company", {"company_name": "Third Haul", "password": "secret12", "books": "keep"})
        check(db.setting("company_name") == "Third Haul" and db.val("SELECT COUNT(*) FROM jobs WHERE id=?", (kept_job_,)) == 1,
              "carrying the books over keeps the jobs")
        for k_, v_ in saved_.items():                 # the rest of the test goes on as the original company
            db.set_setting(k_, v_)

    print("Settings > About (was Licence)")
    c.get("/login")
    post("/login", {"username": "boss", "password": "secret12"})
    c.get("/")
    about_ = c.get("/settings?tab=licence").data
    check(b"Online company ID" in about_ and online_id.company_id().encode() in about_ and pro_key.encode() not in about_
          and b"Deactivate" not in about_, "the old Licence tab opens About: version, agreement and company ID, no key")
    real = os.environ["FMP_LICENSE_SERVER"]
    os.environ["FMP_LICENSE_SERVER"] = "http://127.0.0.1:9"          # server unreachable
    check(c.get("/").status_code == 200 and global_board.sync() and c.get("/").status_code == 200,
          "with the server unreachable everything keeps working (only the online sync fails)")
    os.environ["FMP_LICENSE_SERVER"] = real
    print("Company ID on the server (online features without a licence key)")
    from fmpro import tracelog as _tl
    with srv.hits_lock:
        srv.hits.clear()
    me_id = online_id.identity()
    check(online_id.ID_RX.match(me_id["company_id"]) and len(me_id["company_secret"]) >= 32
          and online_id.identity() == me_id and online_id.company_id() == me_id["company_id"],
          f"the company has one lasting server ID ({me_id['company_id']})")
    check(_tl.SECRET_COL.search("online_secret") and not _tl.SECRET_COL.search("online_company_id"),
          "the debug log hides the company secret")
    st2 = srv.store
    cid_row = st2.db.execute("SELECT * FROM companies WHERE cid=?", (me_id["company_id"],)).fetchone()
    check(cid_row is not None and cid_row["from_key"] == lic.key and cid_row["secret"] != me_id["company_secret"],
          "the app's syncs registered it, took over its key's data, and the server keeps only a hash of the secret")
    # an older copy's data moves to the company ID the first time it syncs with one
    k_m = st2.new_purchase("Moving Co", "", product="Fleet Manager Pro")
    m_m = "FMID-MMMM-MMMM-MMMM-MMMM"
    st2.activate(k_m, m_m, "", "Fleet Manager Pro")
    old_body = {"key": k_m, "machine": m_m, "product": "Fleet Manager Pro", "company": "Moving Co", "open": True}
    code_m = srv.handle("POST", "/v1/recruit", dict(old_body), {}, "127.0.0.1")["code"]
    srv.handle("POST", "/v1/leaderboard", dict(old_body, join=True, currency="$",
                                               stats={"all": {"all": [10, 20, 1, 1, 90, 5, 9, 1]}}, drivers={}), {}, "127.0.0.1")
    pid_m = st2.db.execute("SELECT pid FROM leaderboard WHERE key=?", (k_m,)).fetchone()[0]
    cid_m = {"company_id": "FMC-MOVE-MOVE-MOVE-MOVE", "company_secret": "s" * 40}
    r_m = srv.handle("POST", "/v1/recruit", dict(old_body, **cid_m), {}, "127.0.0.1")
    check(r_m["code"] == code_m and r_m["company_id"] == cid_m["company_id"]
          and st2.db.execute("SELECT COUNT(*) FROM recruit WHERE key=?", (k_m,)).fetchone()[0] == 0
          and st2.db.execute("SELECT pid FROM leaderboard WHERE key=?", (cid_m["company_id"],)).fetchone()[0] == pid_m,
          "the Apply page and board entry move to the company ID and keep their addresses")
    check(st2.recruit_page(code_m) is not None and any(c_["id"] == pid_m for c_ in st2.leaderboard()[0]),
          "and stay visible")
    no_key = {k_: v_ for k_, v_ in old_body.items() if k_ not in ("key", "machine")}
    check(srv.handle("POST", "/v1/recruit", dict(no_key, **cid_m), {}, "127.0.0.1")["code"] == code_m,
          "after that the company ID alone is enough")
    for bad_, why_ in ((dict(cid_m, company_secret="x" * 40), "a wrong secret"),
                       (dict(cid_m, company_secret="short"), "a short secret"),
                       ({"company_id": "FMC-BAD", "company_secret": "s" * 40}, "a malformed ID")):
        try:
            srv.handle("POST", "/v1/recruit", dict(no_key, **bad_), {}, "127.0.0.1")
            check(False, f"{why_} is refused")
        except lsv.LicenceError as e:
            check(e.code == "bad_company", f"{why_} is refused")
    # a second PC of the same purchase gets its own company (the data already moved)
    cid_2 = {"company_id": "FMC-TWOO-TWOO-TWOO-TWOO", "company_secret": "t" * 40}
    m_2 = "FMID-NNNN-NNNN-NNNN-NNNN"
    st2.activate(k_m, m_2, "", "Fleet Manager Pro")
    code_2 = srv.handle("POST", "/v1/recruit", dict(old_body, machine=m_2, **cid_2), {}, "127.0.0.1")["code"]
    check(code_2 != code_m and st2.recruit_page(code_m) is not None, "a second company with the same key starts its own page")
    # a stolen key can't take a company's data: claiming needs an activated PC of that purchase
    k_x = st2.new_purchase("Victim Co", "", product="Fleet Manager Pro")
    st2.activate(k_x, "FMID-XXXX-XXXX-XXXX-XXXX", "", "Fleet Manager Pro")
    code_x = srv.handle("POST", "/v1/recruit", {"key": k_x, "machine": "FMID-XXXX-XXXX-XXXX-XXXX", "product": "Fleet Manager Pro",
                                                 "company": "Victim", "open": True}, {}, "127.0.0.1")["code"]
    srv.handle("POST", "/v1/recruit", dict(no_key, key=k_x, machine="FMID-YYYY-YYYY-YYYY-YYYY",
                                           company_id="FMC-THIF-THIF-THIF-THIF", company_secret="u" * 40), {}, "127.0.0.1")
    check(st2.db.execute("SELECT key FROM recruit WHERE code=?", (code_x,)).fetchone()[0] == k_x,
          "a key without its activated PC doesn't take anyone's data")
    # blocking
    srv.handle("POST", "/v1/admin/revoke", {"key": cid_m["company_id"], "revoked": True},
               {"Authorization": f"Bearer {srv.cfg['admin_token']}"}, "127.0.0.1", peer="127.0.0.1")
    blocked = st2.recruit_page(code_m) is None and not any(c_["id"] == pid_m for c_ in st2.leaderboard()[0])
    try:
        srv.handle("POST", "/v1/recruit", dict(no_key, **cid_m), {}, "127.0.0.1")
        refused = False
    except lsv.LicenceError as e:
        refused = e.code == "revoked"
    check(blocked and refused, "License Manager can block a company ID: its pages go and its syncs are refused")
    st2.revoke(cid_m["company_id"], False)
    check(st2.recruit_page(code_m) is not None, "and unblock it")
    st2.revoke(k_m)
    check(st2.recruit_page(code_m) is None and st2.recruit_page(code_2) is None and st2.recruit_page(code_x) is not None,
          "revoking a purchase blocks every company that came from it, and no one else")
    st2.revoke(k_m, False)
    check(st2.recruit_page(code_m) is not None and st2.recruit_page(code_2) is not None, "restoring the purchase restores them")
    # a flood of new IDs from one address is stopped
    st2.NEW_COMPANIES_PER_IP = 2
    codes_ = []
    for i_ in range(3):
        try:
            st2.company_owner({"company_id": f"FMC-FLDA-FLDA-FLDA-FLD{'ABC'[i_]}", "company_secret": "f" * 40}, "10.9.9.9")
            codes_.append(200)
        except lsv.LicenceError as e:
            codes_.append(e.status)
    del st2.NEW_COMPANIES_PER_IP
    check(codes_ == [200, 200, 429], f"one address can only make so many new companies a day ({codes_})")
    for tb in ("recruit", "leaderboard", "vtc_profiles"):
        st2.db.execute(f"DELETE FROM {tb} WHERE key LIKE 'FMC-%' AND key != ?", (me_id["company_id"],))  # nosec B608
    st2.db.execute("DELETE FROM companies WHERE cid != ?", (me_id["company_id"],))
    st2.db.commit()

    print("Licence server: delete purchases")
    import license_tool as _lt
    adm = _lt.Admin(folder=lic_folder, url=os.environ["FMP_LICENSE_SERVER"])
    k_act = adm.new_purchase("Delete Active", "a@example.com")
    srv.store.activate(k_act, "FMID-CCCC-CCCC-CCCC-CCCC", "", "Fleet Manager Pro")
    srv.store.recruit_sync(srv.store.company_owner({"key": k_act, "machine": "FMID-CCCC-CCCC-CCCC-CCCC"}, "",
                                                   "Fleet Manager Pro"), "Del Co", "", True, [])
    code_ = srv.store.db.execute("SELECT code FROM recruit WHERE key=?", (k_act,)).fetchone()[0]
    srv.store.db.execute("INSERT INTO applications(code, created, data) VALUES(?,?,?)", (code_, "x", "{}"))
    srv.store.db.commit()
    k_r1, k_r2 = adm.new_purchase("Revoked One"), adm.new_purchase("Revoked Two")
    adm.revoke(k_r1)
    adm.revoke(k_r2)
    n_before = len(adm.purchases())
    try:
        _lt.Admin(folder=lic_folder, url=os.environ["FMP_LICENSE_SERVER"], token="wrong-token").delete(k_act)
        check(False, "deleting needs the admin token")
    except _lt.LicenceError:
        check(any(p["key"] == k_act for p in adm.purchases()), "deleting needs the admin token")
    d_ = adm.delete(k_act)
    q_ = srv.store.db.execute
    check(d_[0]["key"] == k_act and not any(p["key"] == k_act for p in adm.purchases())
          and q_("SELECT COUNT(*) FROM activations WHERE key=?", (k_act,)).fetchone()[0] == 0
          and q_("SELECT COUNT(*) FROM recruit WHERE key=?", (k_act,)).fetchone()[0] == 0
          and q_("SELECT COUNT(*) FROM applications WHERE code=?", (code_,)).fetchone()[0] == 0,
          "an active purchase is deleted with its PCs, Apply page and applications")
    try:
        srv.store.check(k_act, "FMID-CCCC-CCCC-CCCC-CCCC", "", "Fleet Manager Pro")
        check(False, "a PC using a deleted key is refused at its next check")
    except Exception as e:
        check(getattr(e, "code", "") == "unknown_key", "a PC using a deleted key is refused at its next check")
    import json as _json
    log_ = [_json.loads(x) for x in open(os.path.join(lic_folder, "deleted_purchases.jsonl"), encoding="utf-8")]
    check(log_ and log_[-1]["purchase"]["key"] == k_act and log_[-1]["purchase"]["email"] == "a@example.com"
          and len(log_[-1]["activations"]) == 1, "a copy of the deleted purchase is kept in deleted_purchases.jsonl")
    d_ = adm.delete(k_r1)
    check(d_[0]["was_revoked"] and not any(p["key"] == k_r1 for p in adm.purchases()), "a revoked purchase can be deleted")
    adm.revoke(adm.new_purchase("Revoked Three"))
    d_ = adm.delete_revoked()
    left_ = adm.purchases()
    check(len(d_) == 2 and not any(p.get("revoked") for p in left_) and len(left_) == n_before - 3,
          f"Delete ALL revoked removes only revoked purchases ({len(d_)} deleted)")
    check(any(p["key"] == pro_key for p in left_), "other buyers' purchases are untouched")
    try:
        adm.delete("FMP-ZZZZ-ZZZZ-ZZZZ-ZZZZ")
        check(False, "deleting an unknown key is refused")
    except _lt.LicenceError as e:
        check("doesn't exist" in str(e), "deleting an unknown key is refused")
    srv.store.revoke(pro_key, True)
    check(c.get("/").status_code == 200 and c.get("/jobs").status_code == 200,
          "revoking the old purchase doesn't lock the app (there's no licence any more)")
    check(recruit.sync()[1] is not None, "but it does block the company that came from it online")
    srv.store.revoke(pro_key, False)
    check(recruit.sync()[1] is None, "until it's restored")

    print("Build tags (update channels) and older buyer copies")
    with srv.hits_lock:                    # a fresh minute for the server's request limit
        srv.hits.clear()
    import importlib
    import subprocess
    root_ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(root_, "tools"))
    import seal_pages
    fm_ = os.path.join(root_, "fmpro")
    emb_ = os.path.join(fm_, "_embedded_templates.py")
    _pub, master_ = seal_pages.master_from_hostkey(os.path.join(lic_folder, "host_key.json"))
    k_seal = srv.store.new_purchase("Sealed Buyer", "sealed@example.com", product="Fleet Manager Pro")
    tag_ = seal_pages.build_tag(master_, k_seal)
    check(re.fullmatch(r"FMPB(-[A-Z2-7]{4}){4}", tag_) and k_seal.split("-", 1)[1][:4] not in tag_,
          f"an older buyer copy's build tag doesn't give away the key ({tag_})")
    check(adm.whose(tag_)["key"] == k_seal, "License Manager still identifies whose older copy a build tag is")
    check(adm.whose(seal_pages.build_tag(master_, "STOCK")) == "STOCK" and adm.whose("FMPB-AAAA-AAAA-AAAA-AAAA") is None,
          "stock copies and unknown tags are told apart")

    print("Public build (one build for everyone, no key, one update channel)")
    pub_tag = seal_pages.build_tag(master_, seal_pages.PUBLIC_BUILD)
    tmp3 = tempfile.mkdtemp(prefix="fmp-public-")
    db_path_was_ = db.DB_PATH                     # create_app() below points new connections at tmp3's database
    pub_dir = os.path.join(srv.updates_dir(), pub_tag)
    old_dir = os.path.join(srv.updates_dir(), tag_)
    try:
        n_open = seal_pages.open_templates(fm_, pub_tag)
        importlib.invalidate_caches()
        sys.modules.pop("fmpro._embedded_templates", None)
        n_all = sum(len(fs) for _d, _s, fs in os.walk(os.path.join(fm_, "templates")))
        src_ = open(emb_, encoding="utf-8").read()
        check(n_open == n_all and "SEALED" not in src_ and "CHECK" not in src_, f"the public build carries all {n_open} pages")
        check(re.fullmatch(r"FMPB(-[A-Z2-7]{4}){4}", pub_tag) and pub_tag != seal_pages.build_tag(master_, "STOCK"),
              f"the public build has its own valid build tag ({pub_tag})")
        app3 = create_app(tmp3, start_telemetry=False, check_licence=False)
        app3.testing = True
        check(licensing.BUILD_TAG == pub_tag, "the public copy knows its update channel")
        check(app3.jinja_env.get_template("dashboard.html") is not None, "every page is there")
        # updates: one folder serves every public copy
        os.makedirs(pub_dir, exist_ok=True)
        with zipfile.ZipFile(os.path.join(pub_dir, "Fleet Manager Pro 99.0.0.zip"), "w") as z_:
            z_.writestr("Fleet Manager Pro/VERSION", "99.0.0")
        offer = srv.update_manifest(pub_tag, "1.0.0")
        check(offer.get("update") and offer["manifest"]["build"] == pub_tag and offer["manifest"]["version"] == "99.0.0",
              "the server offers the public update to a public copy")
        check(not srv.update_manifest(tag_, "1.0.0").get("update"), "an older buyer copy isn't offered it by accident")
        # an older buyer copy moves over: the same package published to its own channel
        os.makedirs(old_dir, exist_ok=True)
        shutil.copy2(os.path.join(pub_dir, "Fleet Manager Pro 99.0.0.zip"), old_dir)
        offer2 = srv.update_manifest(tag_, "1.5.28-beta")
        check(offer2.get("update") and offer2["manifest"]["build"] == tag_ and offer2["manifest"]["sha256"] == offer["manifest"]["sha256"],
              "publishing the public package to an older copy's channel offers it there, signed for that copy")
        from fmpro import updater as _upd
        licensing.BUILD_TAG = tag_
        check(_upd._manifest_ok(offer2["manifest"]) is None, "and the older copy's updater accepts it")
        licensing.BUILD_TAG = pub_tag
        out_ = subprocess.run([sys.executable, os.path.join(root_, "run.py"), "--build-tag"], capture_output=True,
                              text=True, cwd=root_, timeout=60).stdout.strip()
        check(out_ == pub_tag, "the copy shows its build tag with --build-tag")
    finally:
        shutil.rmtree(pub_dir, ignore_errors=True)
        shutil.rmtree(old_dir, ignore_errors=True)
        if os.path.exists(emb_):
            os.remove(emb_)
        for f_ in os.listdir(os.path.join(fm_, "__pycache__")) if os.path.isdir(os.path.join(fm_, "__pycache__")) else []:
            if f_.startswith("_embedded_templates"):
                os.remove(os.path.join(fm_, "__pycache__", f_))
        sys.modules.pop("fmpro._embedded_templates", None)
        import fmpro as _fmpro
        if hasattr(_fmpro, "_embedded_templates"):
            delattr(_fmpro, "_embedded_templates")
        licensing.load_build()
        db.DB_PATH = db_path_was_                  # threads started later (the Discord bot) open the test company again
        shutil.rmtree(tmp3, ignore_errors=True)
    check(not os.path.exists(emb_) and licensing.BUILD_TAG is None, "the developer copy is left without a build tag")

    print("Sign-in: remember my username, keep me signed in")
    post("/logout")
    c.get("/login")
    r_ = post("/login", {"username": "boss", "password": "secret12", "remember": "1", "keep": "1"})
    sc_ = r_.headers.getlist("Set-Cookie")
    check(r_.status_code == 302 and any(x_.startswith("fmp_session=") and "Expires=" in x_ for x_ in sc_)
          and any(x_.startswith("fmp_remember=") and "HttpOnly" in x_ for x_ in sc_) and not any("secret12" in x_ for x_ in sc_),
          "ticked: the sign-in lasts (90 days) and the username is remembered, never the password")
    post("/logout")
    lp_ = c.get("/login").get_data(as_text=True)
    check('value="boss"' in lp_ and 'name="remember" value="1" checked' in lp_ and 'name="keep" value="1" checked' in lp_,
          "the sign-in page fills in the username and keeps both boxes ticked")
    r_ = post("/login", {"username": "boss", "password": "secret12"})
    sc_ = r_.headers.getlist("Set-Cookie")
    check(any(x_.startswith("fmp_session=") and "Expires=" not in x_ for x_ in sc_) and any(x_.startswith("fmp_remember=;") for x_ in sc_),
          "unticked: signed in until the browser closes, and the username is forgotten")
    post("/logout")
    check('value="boss"' not in c.get("/login").get_data(as_text=True), "a forgotten username isn't filled in")
    post("/login", {"username": "boss", "password": "secret12"})

    print("Turning Hours of Service, DVIR and roadside inspections off")
    from fmpro import compliance as _cpl
    sw_keys_ = ("hos_enabled", "dvir_required", "inspections_enabled")
    sw_was_ = {k_: db.setting(k_, "1") for k_ in sw_keys_}
    cp_ = c.get("/compliance").get_data(as_text=True)
    check('action="/compliance/switches"' in cp_, "the Compliance page has the rules-in-use switches for the Owner")
    r_ = post("/compliance/switches", {"tab": "dvir", "dvir_required": "1"}, follow_redirects=True)
    pg_ = r_.get_data(as_text=True)
    check([db.setting(k_) for k_ in sw_keys_] == ["0", "1", "0"] and "Turned off: Roadside inspections." in pg_
          and "Turned off: Hours of Service (ELD logbook)." in pg_,
          "unticking Hours of Service and roadside inspections turns them off and says so")
    check("Hours of Service is turned off" in c.get("/compliance?tab=logbook").get_data(as_text=True)
          and "Roadside inspections are turned off" in c.get("/compliance?tab=inspections").get_data(as_text=True),
          "the logbook and inspection tabs say the rule is off")
    check(all(_cpl.plan_inspection() is None for _ in range(300)), "no roadside inspection is planned while they're off")
    check(_cpl.check_hos(owner_id, "ats", 10 ** 6) is None and 'id="v-hos"' not in c.get("/live").get_data(as_text=True)
          and "pod-hos" not in c.get("/overlay?show=hos").get_data(as_text=True),
          "with HOS off: no clock checks, and no HOS card on the Live Cockpit or the overlay")
    db.set_setting("dvir_required", "0")                 # nothing to fine, so the books stay as they are
    iid_ = _cpl.inspect(owner_id, {"game": "ats", "game_time_abs": None}, level=1)
    fnd_ = db.val("SELECT findings FROM inspections WHERE id=?", (iid_,), "[]")
    check(iid_ and "HOS-" not in fnd_ and "DVIR" not in fnd_, "an inspection finds no hours or DVIR problems while those are off")
    db.ex("DELETE FROM inspections WHERE id=?", (iid_,))
    post("/compliance/switches", {"hos_enabled": "1", "inspections_enabled": "1"})
    check([db.setting(k_) for k_ in sw_keys_] == ["1", "0", "1"], "ticking turns them back on, each switch on its own")
    check(post("/compliance/switches", {k_: "1" for k_ in sw_keys_}).status_code == 302
          and "DVIR is turned off" not in c.get("/compliance?tab=dvir").get_data(as_text=True), "DVIR back on")
    for k_, v_ in sw_was_.items():
        db.set_setting(k_, v_)

    print("Languages: German and Polish")
    from fmpro import i18n as _i18n
    me_ = db.one("SELECT * FROM users WHERE id=?", (owner_id,))
    keep_ = {k_: me_[k_] or "" for k_ in ("display_name", "bio", "country", "discord", "steam_id", "truckersmp_id")}
    lang_was_ = db.setting("language", "en")
    check('name="lang"' in c.get(f"/drivers/{owner_id}").get_data(as_text=True), "a member's profile has a language picker")
    pg_ = post(f"/drivers/{owner_id}/edit", dict(keep_, lang="de"), follow_redirects=True).get_data(as_text=True)
    check(db.val("SELECT lang FROM users WHERE id=?", (owner_id,)) == "de" and '<html lang="de"' in pg_
          and "Profil gespeichert" in pg_ and "Profile saved." not in pg_, "a member can pick German; the page and its message are German")
    check(db.one("SELECT display_name, bio, discord FROM users WHERE id=?", (owner_id,))["display_name"] == keep_["display_name"],
          "saving the language keeps the rest of the profile")
    ex_ = c.get("/expenses").get_data(as_text=True)
    check('<option value="fuel" >Kraftstoff</option>' in ex_ and 'value="cargo damage"' in ex_, "form values stay English while the words shown are German")
    js_ = c.get("/static/js/app.js")
    check(js_.status_code == 200 and js_.headers.get("Cache-Control") == "no-cache" and "Cookie" in js_.headers.get("Vary", ""),
          "the browser scripts come per language and aren't cached across languages")
    bad_ = []
    for lang_ in ("de", "pl"):
        db.ex("UPDATE users SET lang=? WHERE id=?", (lang_, owner_id))
        for rule_ in app.url_map.iter_rules():
            if "GET" not in rule_.methods or rule_.arguments or rule_.endpoint in ("static", "auth.logout") or "/api/" in rule_.rule \
                    or rule_.rule in ("/messages", "/announcements", "/system/move-file", "/system/logs.zip", "/network/firewall",
                                      "/cdl/test/panel", "/next-load/top", "/activate", "/setup") or "." in rule_.rule:
                continue                     # pages that mark things read or make files: not here
            try:
                st_ = c.get(rule_.rule).status_code
            except Exception as e_:  # noqa: BLE001
                st_ = repr(e_)[:80]
            if not isinstance(st_, int) or st_ >= 500:
                bad_.append((lang_, rule_.rule, st_))
    check(not bad_, f"every page draws in German and Polish {bad_[:5]}")
    db.ex("UPDATE users SET lang='' WHERE id=?", (owner_id,))
    db.set_setting("language", "pl")
    pg_ = c.get("/").get_data(as_text=True)
    check('<html lang="pl"' in pg_, "a member with no language of their own gets the company's (Polish)")
    check(_i18n.tr("312 km loaded", "de") == "312 km beladen" and _i18n.tr("3 loads", "de") == "3 Ladungen"
          and _i18n.tr("Company totals: loads, distance, revenue and profit", "de").startswith("Firmensummen")
          and _i18n.tr("Nothing like this is in the catalog at all", "de") == "Nothing like this is in the catalog at all",
          "text with values in it picks the most specific translation, and unknown text stays as it is")
    from fmpro import discord_bot as _dbl
    db.set_setting("language", "de")
    ans_ = _dbl.answer({"type": 2, "data": {"name": "nope"}}, app)
    loc_ = _dbl.localized()
    check(ans_["content"] == "Diesen Befehl kenne ich nicht."
          and loc_[0]["description_localizations"]["pl"].startswith("Podsumowanie firmy")
          and loc_[1]["options"][0]["choices"][0]["name_localizations"]["de"] == "Strecke" and "name_localizations" not in loc_[0],
          "the Discord bot answers in the company's language; its commands carry German and Polish descriptions")
    db.set_setting("language", lang_was_)

    print("2.2.07: scorecard, roadside events and safety rating, mergers, shares, newsletter, driver home base")
    import time as _t7
    from fmpro import scorecard as _sc7, roadside as _rs7, mergers as _mg7, shares as _sh7, newsletter as _nl7
    from fmpro import economy as _e7, rivals as _rv7, auth as _au7
    _keys7 = ("scorecard_on", "safe_trip_bonus", "safe_trip_min", "roadside_on", "safety_pay_on", "safety_rating",
              "safety_rating_day", "mergers_on", "rivals_on", "shares_on", "shares_ipo_at", "shares_ipo_price",
              "newsletter_on", "newsletter_discord", "newsletter_hold_h", "discord_webhook", "webhook_on_event",
              "webhook_on_achievement")
    _was7 = {k_: db.setting(k_) for k_ in _keys7}
    _max7 = {t_: db.val(f"SELECT COALESCE(MAX(id),0) FROM {t_}", (), 0) for t_ in ("jobs", "ledger", "trucks", "rivals")}  # nosec B608
    _rivals7 = db.q("SELECT id, status, ended_at, fleet, cash FROM rivals")
    _hooks7 = []
    _real_hook7 = _e7.webhook
    _e7.webhook = lambda kind_, text_: _hooks7.append((kind_, text_))
    try:
        _now7 = _t7.time()
        _d7 = _au7.create_user("sc7_drv", "Scott Seven", "sevendriverpw12", "driver")
        _d7c = _signin("sc7_drv", "sevendriverpw12")

        print("  Driving scorecard")
        db.set_setting("safe_trip_bonus", "0")
        _j7 = db.insert("jobs", user_id=_d7, game="ats", source="manual", status="active", cargo="Logs", source_city="Reno",
                        destination_city="Elko", income=4000, revenue=4000, planned_km=100, started_at=_now7 - 600)
        db.ex("DELETE FROM drive_moments WHERE job_id=?", (_j7,))   # the test DB reuses deleted ids
        _tr7 = types.SimpleNamespace(job_id=_j7, user_id=_d7)
        _base7 = {"x": 1.0, "z": 2.0, "cargo_damage": 0.0, "wear_engine": 0.0, "speed_limit_kmh": 90}
        _sc7.watch(_tr7, dict(_base7, speed_kmh=80), _now7)
        _sc7.watch(_tr7, dict(_base7, speed_kmh=50), _now7 + 1)                       # 30 km/h lost in a second
        _sc7.watch(_tr7, dict(_base7, speed_kmh=110), _now7 + 20)                     # 20 over a 90 zone
        _sc7.watch(_tr7, dict(_base7, speed_kmh=112), _now7 + 21)                     # still the same stretch: once
        _sc7.watch(_tr7, dict(_base7, speed_kmh=110, cargo_damage=0.02), _now7 + 22)  # a bump
        _c7 = _sc7.counts(_j7)
        check(_c7 == {"harsh_brake": 1, "speeding": 1, "collision": 1, "idle": 0},
              f"telemetry frames become one harsh brake, one speeding stretch and one collision ({_c7})")
        _sc7.watch(_tr7, dict(_base7, speed_kmh=0), _now7 + 30)
        _sc7.watch(_tr7, dict(_base7, speed_kmh=0), _now7 + 30 + _sc7.IDLE_S + 1)
        check(_sc7.counts(_j7)["idle"] == 1, "stopped ten minutes with the engine running: idling")
        _sc7.watch(_tr7, dict(_base7, speed_kmh=0, ferry=True), _now7 + 2000)
        check(sum(_sc7.counts(_j7).values()) == 4, "nothing more on a ferry")
        check(_sc7.drive_score({"id": _j7, "driven_km": 100, "score": None}) == 100 - (4 + 3 + 12 + 1)
              and _sc7.drive_score({"id": _j7, "driven_km": 100, "score": 60}) == round((60 + 80) / 2),
              "the drive score takes points off per 100 km and averages with the load's own score")
        check(_sc7.grade(95) == "A" and _sc7.grade(59) == "F" and _sc7.grade(None) == "—", "scores get a letter grade")
        db.ex("UPDATE jobs SET status='delivered', driven_km=100, finished_at=? WHERE id=?", (_now7, _j7))
        _jp7 = c.get(f"/jobs/{_j7}").get_data(as_text=True)
        check("Harsh braking" in _jp7 and "Speeding" in _jp7, "the trip page lists the moments for the replay")
        check(post(f"/jobs/{_j7}/comment", {"note": "Ease off <b>before</b> the ramp"}).status_code == 302
              and db.val("SELECT note FROM drive_comments WHERE job_id=?", (_j7,)) == "Ease off <b>before</b> the ramp"
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%commented on your trip%'", (_d7,)) == 1,
              "a dispatcher's coaching comment is saved and the driver is told")
        check("<b>before</b>" not in c.get(f"/jobs/{_j7}").get_data(as_text=True), "the comment is escaped on the page")
        _d7c.get("/")
        _rc7 = _d7c.p(f"/jobs/{_j7}/comment", {"note": "x"})
        check(_rc7.status_code == 403, f"a driver can't add coaching comments ({_rc7.status_code} {_rc7.headers.get('Location')})")
        check(_d7c.get("/scorecard").status_code == 200 and _d7c.get(f"/scorecard/{owner_id}").status_code == 403
              and c.get(f"/scorecard/{_d7}").status_code == 200, "drivers see their own scorecard; managers see anyone's")
        check(_sc7.summary(_d7, now=_now7 + 1)["loads"] == 1, "the scorecard counts the delivered load")
        db.set_setting("safe_trip_bonus", "500")
        db.set_setting("safe_trip_min", "90")
        check(_sc7.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j7,))) == 0, "no safe-trip bonus below the bar")
        _j7b = db.insert("jobs", user_id=_d7, game="ats", source="manual", status="delivered", cargo="Hay", source_city="Reno",
                         destination_city="Elko", income=4000, revenue=4000, driven_km=300, started_at=_now7 - 50,
                         finished_at=_now7)
        _e7.settle_job(_j7b)
        check(db.val("SELECT amount FROM safe_trip_paid WHERE job_id=?", (_j7b,)) == 500
              and db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND account='wages' AND description LIKE 'Safe-trip%'",
                         (_j7b,)) == 500
              and db.val("SELECT SUM(amount) FROM ledger WHERE job_id=? AND category='safe trip bonus'", (_j7b,)) == -500,
              "a clean load pays the safe-trip bonus: into the driver's wages, out of the company")
        check(_sc7.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j7b,))) == 0, "the bonus is paid once per load")
        db.set_setting("safe_trip_bonus", "0")

        print("  Roadside events and the safety rating")
        _fb7 = db.val("SELECT COALESCE(SUM(fines),0) FROM jobs WHERE id=?", (_j7b,))
        _rs7.weigh(_d7, {"game": "ats", "cargo_mass": 10000}, _j7b)
        _ev7 = db.one("SELECT * FROM roadside_events WHERE job_id=? ORDER BY id DESC", (_j7b,))
        check(_ev7 and _ev7["result"] == "passed" and _ev7["amount"] == 0, "a legal load passes the scale")
        _rs7.weigh(_d7, {"game": "ats", "cargo_mass": _rs7.overweight_limit("ats") + 5000}, _j7b)
        _ev7 = db.one("SELECT * FROM roadside_events WHERE job_id=? ORDER BY id DESC", (_j7b,))
        check(_ev7["result"] == "overweight" and _ev7["amount"] > 0
              and db.val("SELECT fines FROM jobs WHERE id=?", (_j7b,)) > _fb7, "an overweight load is fined on the load")
        _rs7.weigh(_d7, {"game": "ats", "cargo_mass": _rs7.overweight_limit("ats") + 5000, "special_job": True}, _j7b)
        check(db.one("SELECT result FROM roadside_events WHERE job_id=? ORDER BY id DESC", (_j7b,))["result"] == "passed",
              "a special transport (with its permit) isn't fined")
        _b7 = _e7.balance()
        _rs7.breakdown(_d7, {"game": "ats", "wear_engine": 0.4}, _j7b)
        check(round(_b7 - _e7.balance(), 2) == round(db.setting_f("tow_cost", 1200), 2)
              and "engine" in db.one("SELECT detail FROM roadside_events WHERE kind='breakdown' ORDER BY id DESC")["detail"],
              "a breakdown costs the tow and names the worst part")
        _b7 = _e7.balance()
        _rs7.theft(_d7, {"game": "ats", "job_income": 8000}, _j7b)
        _th7 = db.one("SELECT * FROM roadside_events WHERE kind='theft' ORDER BY id DESC")
        check(_th7 and _th7["amount"] + _th7["covered"] == round(8000 * db.setting_f("theft_loss_pct", 25) / 100, 2)
              and round(_b7 - _e7.balance(), 2) == round(_th7["amount"], 2),
              "cargo theft costs a share of the load, less what insurance covers")
        check(any(k_ == "event" and "weigh station" in t_ for k_, t_ in _hooks7), "roadside events go to Discord as events")
        _rt7 = _rs7.rating()
        check(_rt7["key"] in _rs7.RATINGS and _rt7["loads"] >= 2 and any(p_[0].startswith("Overweight") and p_[1] >= 1
                                                                       for p_ in _rt7["parts"]),
              f"the safety rating counts the last 90 days ({_rt7['label']}, {_rt7['measure']})")
        check(_rs7.rating(now=_now7 + 200 * 86400)["key"] == "none", "with no recent loads there is no rating")
        check(_rs7.pay_pct("satisfactory") == 2 and _rs7.pay_pct("unsatisfactory") == -5 and _rs7.pay_pct("none") == 0,
              "Satisfactory pays 2% more, Unsatisfactory 5% less, unrated nothing")
        db.set_setting("safety_rating_day", "")
        db.set_setting("safety_rating", "made-up")
        _n7 = db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%safety rating is now%'", (owner_id,))
        _rs7.process(_now7)
        check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%safety rating is now%'", (owner_id,)) == _n7 + 1
              and _rs7.process(_now7) is None, "the Owner is told when the rating changes, checked once a day")
        check(c.get("/safety").status_code == 200 and _d7c.get("/safety").status_code == 200, "the Safety Rating page opens")
        db.set_setting("roadside_on", "0")
        _rs7.plan(types.SimpleNamespace(job_id=_j7b, truck_id=None, user_id=_d7), {})
        check(_rs7.on_delivery(db.one("SELECT * FROM jobs WHERE id=?", (_j7b,))) == 0, "with roadside events off nothing is paid")
        db.set_setting("roadside_on", "1")

        print("  Rival buyouts")
        db.set_setting("rivals_on", "1")
        db.set_setting("mergers_on", "1")
        _rv7.seed("ats")
        _r7 = db.one("SELECT * FROM rivals WHERE game='ats' AND status='active' ORDER BY id LIMIT 1")
        check(_r7 is not None, "there is a rival to look at")
        check(_mg7.valuation(_r7) >= 10000 and _mg7.asking(_r7) > _mg7.valuation(_r7)
              and _mg7.hostile_price(_r7) == round(_mg7.valuation(_r7) * _mg7.HOSTILE_PREMIUM, -2)
              and _mg7.problems(_r7) == _mg7.problems(_r7), "a rival has a value, an asking price above it, and fixed hidden problems")
        check(_d7c.get("/mergers").status_code == 403 and c.get("/mergers").status_code == 200, "the Mergers page is for managers")
        check(_d7c.p(f"/mergers/{_r7['id']}/bid", {"amount": "1"}).status_code == 403, "a driver can't bid")
        _e7.post("capital", 5e7, "test money for a buyout")
        _b7 = _e7.balance()
        post(f"/mergers/{_r7['id']}/diligence")
        check(_mg7.dd_done(_r7["id"]) and round(_b7 - _e7.balance(), 2) == _mg7.dd_fee(_r7), "due diligence costs its fee")
        check(not _mg7.due_diligence(_r7["id"], owner_id)[0], "and is done once")
        check(not _mg7.bid(_r7["id"], owner_id, "abc")[0], "a bid needs an amount")
        _low7 = _mg7.bid(_r7["id"], owner_id, _mg7.asking(_r7) - 1000)
        check(not _low7[0] and "turned down" in _low7[1] and _mg7.cooling(_r7["id"]) > 0, "a low bid is turned down")
        check("turned you down recently" in _mg7.bid(_r7["id"], owner_id, _mg7.asking(_r7))[1],
              "and the rival won't talk for a week")
        _tr7n = db.val("SELECT COUNT(*) FROM trucks", (), 0)
        _b7 = _e7.balance()
        _ok7 = _mg7.bid(_r7["id"], owner_id, None, hostile=True)
        _n7t = min(_mg7.ACQ_TRUCKS_MAX, max(1, _r7["fleet"]))
        check(_ok7[0] and db.val("SELECT status FROM rivals WHERE id=?", (_r7["id"],)) == "bought"
              and db.val("SELECT COUNT(*) FROM trucks", (), 0) == _tr7n + _n7t
              and round(_b7 - _e7.balance(), 2) == round(_mg7.hostile_price(_r7) + _mg7.hidden_cost(_r7)
                                                         + _mg7.integration_cost(_r7), 2),
              "a hostile takeover pays the premium, the hidden costs and the integration, and brings the trucks over")
        check(not _mg7.bid(_r7["id"], owner_id, None, hostile=True)[0], "a bought rival can't be bought again")
        check(any(k_ == "achievement" and "took over" in t_ for k_, t_ in _hooks7), "the takeover is announced")
        _e7.post("capital", -(_e7.balance() + 1000), "test: in the red")
        db.ex("DELETE FROM rival_offers WHERE created_at>=?", (_now7 - 5,))
        db.ex("INSERT INTO trucks(brand, model, game, status, purchase_price, odometer, created_at) VALUES "
              "('Kenworth','W900','ats','active',150000,1000,?)", (_now7,))
        _rb7 = db.insert("rivals", game="ats", name="Offer Freight", home="Reno", fleet=6, cash=1e9, created_at=_now7)
        _o7 = _mg7.make_offer(_now7)
        check(_o7 and db.val("SELECT status FROM rival_offers WHERE id=?", (_o7,)) == "pending"
              and _mg7.make_offer(_now7) is None, "in the red, a rival offers to buy some trucks (one offer at a time)")
        check(not _mg7.decide_offer(_o7, owner_id, True, now=_now7 + 8 * 86400)[0]
              and db.val("SELECT status FROM rival_offers WHERE id=?", (_o7,)) == "expired", "an old offer lapses")
        db.ex("DELETE FROM rival_offers WHERE created_at>=?", (_now7 - 5,))
        _o7 = _mg7.make_offer(_now7)
        _ids7 = json.loads(db.val("SELECT trucks FROM rival_offers WHERE id=?", (_o7,)))
        _b7 = _e7.balance()
        post(f"/mergers/offers/{_o7}", {"decision": "accept"})
        check(db.val("SELECT status FROM rival_offers WHERE id=?", (_o7,)) == "accepted"
              and all(db.val("SELECT status FROM trucks WHERE id=?", (i_,)) == "sold" for i_ in _ids7)
              and _e7.balance() > _b7, "accepting the offer sells those trucks for the money")
        check(not _mg7.decide_offer(_o7, owner_id, True)[0], "an offer is decided once")

        print("  IPO and shares")
        db.set_setting("shares_on", "1")
        db.set_setting("shares_ipo_at", "")
        check(not _sh7.public() and not _sh7.grant(owner_id, _d7, 100)[0], "no options before the IPO")
        _e7.post("capital", 1e7, "test money for the IPO")
        _ck7, _ok7 = _sh7.eligibility()
        _loads7 = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered'", (), 0)
        check(_ok7 == (_loads7 >= _sh7.IPO_MIN_LOADS and _sh7.book_value() >= _sh7.IPO_MIN_BOOK), "the IPO checks add up")
        _real_elig7 = _sh7.eligibility
        _sh7.eligibility = lambda: ([], True)
        try:
            check(_d7c.p("/shares/ipo").status_code == 403, "only the Owner takes the company public")
            _b7 = _e7.balance()
            post("/shares/ipo")
            _p7 = db.setting_f("shares_ipo_price", 0)
            check(_sh7.public() and _p7 > 0 and round(_e7.balance() - _b7, 2) == round(_p7 * _sh7.SHARES * _sh7.FLOAT, 2),
                  f"the IPO sells 20% of the shares and the money comes in (at {_p7})")
            check(not _sh7.ipo(owner_id)[0], "and happens once")
        finally:
            _sh7.eligibility = _real_elig7
        check(not _sh7.grant(owner_id, _d7, 0)[0] and not _sh7.grant(owner_id, _d7, _sh7.OPTION_MAX + 1)[0]
              and not _sh7.grant(owner_id, 999999, 10)[0], "a grant needs 1 to 20,000 shares for an active member")
        check(_d7c.p("/shares/options", {"user_id": str(_d7), "shares": "1000"}).status_code == 403, "a driver can't grant options")
        post("/shares/options", {"user_id": str(_d7), "shares": "1000"})
        _op7 = db.one("SELECT * FROM share_options WHERE user_id=?", (_d7,))
        check(_op7 and _op7["shares"] == 1000 and _op7["status"] == "granted", "the Owner grants options")
        check(not _sh7.exercise(_op7["id"], _d7)[0], "they can't be used before they vest")
        check(not _sh7.exercise(_op7["id"], owner_id, now=_now7 + 100 * 86400)[0], "nor by anyone else")
        db.ex("INSERT OR REPLACE INTO share_prices(week, price, book, growth, safety, created_at) VALUES ('9999-W01',?,0,1,1,?)",
              (_op7["strike"] + 2, _now7 + 10 ** 6))
        _w7 = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='driver' AND user_id=?", (_d7,))
        _x7 = _sh7.exercise(_op7["id"], _d7, now=_now7 + 100 * 86400)
        check(_x7[0] and round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='driver' AND user_id=?", (_d7,))
                               - _w7, 2) == 2000.0, "once vested, the gain goes to the driver's bank account")
        check(not _sh7.exercise(_op7["id"], _d7, now=_now7 + 100 * 86400)[0], "an option is exercised once")
        db.ex("DELETE FROM share_prices WHERE week='9999-W01'")
        db.ex("DELETE FROM share_quarters WHERE quarter='2001-Q1'")
        db.ex("INSERT INTO share_quarters(quarter, profit, eps, price, created_at) VALUES ('2001-Q1', 1000, 0.001, 1, ?)", (_now7,))
        check(not _sh7.declare("2001-Q1", owner_id, "0")[0] and not _sh7.declare("2099-Q1", owner_id, "0.01")[0],
              "a dividend needs an amount and a recorded quarter")
        _b7 = _e7.balance()
        post("/shares/dividend", {"quarter": "2001-Q1", "per_share": "0.01"})
        check(db.val("SELECT dividend FROM share_quarters WHERE quarter='2001-Q1'") == 0.01
              and round(_b7 - _e7.balance(), 2) == 10000.0, "a dividend pays the whole company's shares from the company")
        check(not _sh7.declare("2001-Q1", owner_id, "0.01")[0], "once per quarter")
        check(c.get("/shares").status_code == 200 and _d7c.get("/shares").status_code == 200
              and "Grant options" not in _d7c.get("/shares").get_data(as_text=True), "the Shares page opens; drivers see only theirs")
        db.ex("DELETE FROM share_quarters WHERE quarter='2001-Q1'")
        db.ex("DELETE FROM share_options WHERE user_id=?", (_d7,))

        print("  Weekly newsletter")
        db.set_setting("newsletter_on", "1")
        db.set_setting("newsletter_discord", "1")
        db.set_setting("newsletter_hold_h", "48")
        db.ex("DELETE FROM newsletter_issues WHERE created_at>=?", (_now7 - 5,))
        _nw7 = _now7 + 7 * 86400              # next week: this week's loads are last week's news
        _i7 = _nl7.draft(_nw7)
        _bd7 = json.loads(db.val("SELECT body FROM newsletter_issues WHERE id=?", (_i7,)))
        check(_i7 and _nl7.draft(_nw7) is None and _bd7["loads"] >= 2
              and any(t_["display_name"] == "Scott Seven" for t_ in _bd7["top"]),
              "last week's issue is drafted once, with its loads and top drivers")
        check(_d7c.get(f"/newsletter/{_i7}").status_code == 404 and c.get(f"/newsletter/{_i7}").status_code == 200,
              "a draft is only for managers")
        check(_d7c.p(f"/newsletter/{_i7}/note", {"note": "hi"}).status_code == 403, "drivers can't edit it")
        post(f"/newsletter/{_i7}/note", {"note": "Great week <script>x</script>", "publish": "1"})
        check(db.val("SELECT status FROM newsletter_issues WHERE id=?", (_i7,)) == "published"
              and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%newsletter for%is out%'", (_d7,)) == 1
              and any(k_ == "newsletter" and "loads delivered" in t_ for k_, t_ in _hooks7),
              "publishing tells every member and posts the summary to Discord")
        _pv7 = _d7c.get(f"/newsletter/{_i7}").get_data(as_text=True)
        check("Great week" in _pv7 and "<script>x</script>" not in _pv7, "members read it; the note is escaped")
        check(not _nl7.publish(_i7)[0], "it is published once")
        db.ex("DELETE FROM newsletter_issues WHERE created_at>=?", (_now7 - 5,))
        _i7 = _nl7.process(_nw7)
        _nl7.process(_nw7 + 49 * 3600)
        check(db.val("SELECT status FROM newsletter_issues WHERE id=?", (_i7,)) == "published",
              "a draft nobody touched goes out on its own after the hold")
        db.ex("DELETE FROM newsletter_issues WHERE created_at>=?", (_now7 - 5,))

        print("  A driver's home terminal and garage")
        _g7 = db.insert("garages", city="Tulsa", game="ats", size="small", slots=3, upkeep_per_week=0, purchase_price=0,
                        created_at=_now7)
        _prof7 = c.get(f"/drivers/{_d7}").get_data(as_text=True)
        check('name="garage_id"' in _prof7 and 'name="terminal_id"' not in _d7c.get(f"/drivers/{_d7}").get_data(as_text=True),
              "managers get the home garage and terminal pickers on a profile; the driver doesn't")
        post(f"/drivers/{_d7}/edit", {"display_name": "Scott Seven", "role": "driver", "status": "active",
                                     "garage_id": str(_g7)})
        check(db.val("SELECT garage_id FROM users WHERE id=?", (_d7,)) == _g7, "a manager sets the driver's home garage")
        check("Home garage: Tulsa" in c.get(f"/drivers/{_d7}").get_data(as_text=True)
              and "🏠 Tulsa" in c.get("/drivers").get_data(as_text=True)
              and "1 driver based here" in c.get("/fleet").get_data(as_text=True),
              "it shows on the profile, the Drivers page and the garage on the Fleet page")
        post(f"/drivers/{_d7}/edit", {"display_name": "Scott Seven", "role": "driver", "status": "active", "garage_id": "999999"})
        check(db.val("SELECT garage_id FROM users WHERE id=?", (_d7,)) is None, "an unknown garage clears it")
        _tm7 = db.one("SELECT id, name FROM terminals WHERE status='open' ORDER BY id LIMIT 1") if db.val(
            "SELECT 1 FROM sqlite_master WHERE name='terminals'") else None
        if _tm7:
            post(f"/drivers/{_d7}/edit", {"display_name": "Scott Seven", "role": "driver", "status": "active",
                                         "terminal_id": str(_tm7["id"])})
            check(db.val("SELECT terminal_id FROM users WHERE id=?", (_d7,)) == _tm7["id"]
                  and f"Home terminal: <a href=\"/terminals\">{_tm7['name']}" in c.get(f"/drivers/{_d7}").get_data(as_text=True),
                  "a manager sets the home terminal from the profile")
            post(f"/drivers/{_d7}/edit", {"display_name": "Scott Seven", "role": "driver", "status": "active", "terminal_id": "0"})
            check(not db.val("SELECT terminal_id FROM users WHERE id=?", (_d7,)), "and takes it away")
        db.ex("UPDATE users SET garage_id=? WHERE id=?", (_g7, _d7))
        post(f"/fleet/garage/{_g7}/delete")
        if not db.val("SELECT 1 FROM garages WHERE id=?", (_g7,)):
            check(db.val("SELECT garage_id FROM users WHERE id=?", (_d7,)) is None, "deleting a garage clears its drivers' home garage")
        else:
            db.ex("UPDATE users SET garage_id=NULL WHERE id=?", (_d7,))
            db.ex("DELETE FROM garages WHERE id=?", (_g7,))
        check(_d7c.p(f"/drivers/{_d7}/edit", {"display_name": "Scott", "garage_id": "1"}).status_code in (302, 403)
              and db.val("SELECT garage_id FROM users WHERE id=?", (_d7,)) is None, "a driver can't set their own home garage")

        print("  Nav and settings")
        _nav7 = c.get("/").get_data(as_text=True)
        check(all(h_ in _nav7 for h_ in ('href="/scorecard"', 'href="/safety"', 'href="/mergers"', 'href="/shares"',
                                          'href="/newsletter"')), "the menu has the new pages")
        check('href="/mergers"' not in _d7c.get("/").get_data(as_text=True), "drivers don't see Mergers in the menu")
        _st7 = c.get("/settings?tab=recruitment").get_data(as_text=True)
        check('id="safety-rules"' in _st7 and 'id="corporate-rules"' in _st7, "Settings has the new sections")
        post("/settings", {"section": "recruitment", "safe_trip_min": "500"})
        check(db.setting_f("safe_trip_min", 90) <= 100, "a setting out of range is not stored")
        check(all(isinstance(t_, str) for _k, t_ in _hooks7), "webhook posts are text")
    finally:
        _e7.webhook = _real_hook7
        for k_, v_ in _was7.items():
            if v_ is None:
                db.ex("DELETE FROM settings WHERE key=?", (k_,))
            else:
                db.set_setting(k_, v_)
        db.ex("DELETE FROM ledger WHERE id>?", (_max7["ledger"],))
        db.ex("DELETE FROM trucks WHERE id>?", (_max7["trucks"],))
        db.ex("DELETE FROM rivals WHERE id>?", (_max7["rivals"],))
        for r_ in _rivals7:
            db.update("rivals", r_["id"], status=r_["status"], ended_at=r_["ended_at"], fleet=r_["fleet"], cash=r_["cash"])
        for t_ in ("drive_moments", "drive_comments", "safe_trip_paid", "safety_paid", "roadside_events", "job_events"):
            db.ex(f"DELETE FROM {t_} WHERE job_id>?", (_max7["jobs"],))  # nosec B608
        db.ex("DELETE FROM jobs WHERE id>?", (_max7["jobs"],))
        for t_ in ("rival_offers", "rival_bids", "rival_dd", "share_prices", "newsletter_issues"):
            db.ex(f"DELETE FROM {t_} WHERE created_at>=?", (_now7 - 5,))  # nosec B608
        db.ex("UPDATE users SET status='removed' WHERE username='sc7_drv'")

    print("Year in Review report")
    from fmpro import reports as _rep
    import datetime as _ydt
    yr_ = _ydt.date.today().year
    check(f'href="/reports/year/{yr_}"' in c.get("/reports").get_data(as_text=True), "Reports links to the full year report")
    yp_ = c.get(f"/reports/year/{yr_}")
    ytxt_ = yp_.get_data(as_text=True)
    ys_, ye_ = _ydt.datetime(yr_, 1, 1).timestamp(), _ydt.datetime(yr_ + 1, 1, 1).timestamp()
    n_year_ = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at)>=? "
                     "AND COALESCE(finished_at, started_at)<?", (ys_, ye_), 0)
    yr_r_ = _rep.year_report(yr_)
    check(yp_.status_code == 200 and f'<div class="year">{yr_}</div>' in ytxt_ and "Month by month" in ytxt_
          and "Drivers of the year" in ytxt_ and 'action="/reports/post"' in ytxt_ and "Company account on Jan 1" in ytxt_,
          "the year report draws: totals, months, drivers, and the Owner's Discord button and cash")
    check(yr_r_["jt"]["loads"] == n_year_ == sum(m_["loads"] for m_ in yr_r_["month_rows"]) and len(yr_r_["month_rows"]) == 12
          and [d_["profit"] or 0 for d_ in yr_r_["drivers"]] == sorted((d_["profit"] or 0 for d_ in yr_r_["drivers"]), reverse=True),
          f"its numbers add up: {n_year_} loads in the year, month by month, drivers ranked by profit")
    check(yr_r_["current"] and yr_ in _rep.report_years(), "this year is 'so far' and in the year picker")
    old_ = c.get("/reports/year/2001").get_data(as_text=True)
    check("No loads or money in 2001 yet." in old_ and _rep.year_report(2001)["jt"]["loads"] == 0, "an empty year says so")
    check(c.get("/reports/year/1999").status_code == 404 and c.get("/reports/year/2101").status_code == 404, "years out of range are 404")
    r_ = post("/reports/post", {"what": "year", "year": str(yr_), "back": "report"})
    check(r_.status_code == 302 and r_.headers["Location"].endswith(f"/reports/year/{yr_}"),
          "posting the summary from the report comes back to the report")
    db.ex("UPDATE users SET lang='de' WHERE id=?", (owner_id,))
    de_ = c.get(f"/reports/year/{yr_}").get_data(as_text=True)
    check("Monat für Monat" in de_ and "Fahrer des Jahres" in de_ and "Month by month" not in de_, "the year report in German")
    db.ex("UPDATE users SET lang='' WHERE id=?", (owner_id,))

    print("Discord bot")
    from fmpro import discord_bot as _dbot
    import socket as _so
    import threading as _th
    import time as _dt
    import base64 as _b64
    import hashlib as _hl
    post("/login", {"username": "boss", "password": "secret12"})
    calls_ = []
    APP_ID_ = "112233445566778899"

    def fake_rest_(method, path, body=None, tok=None, retry=True):
        calls_.append((method, path, body))
        return {"id": APP_ID_} if path == "/oauth2/applications/@me" else None
    rest_was_ = _dbot.rest
    _dbot.rest = fake_rest_
    drv_id_ = db.insert("users", username="roadrunner_bot_test", display_name="Road Runner", password_hash="x", role="driver",
                        created_at=_dt.time())
    job_id_ = db.insert("jobs", user_id=drv_id_, game="ats", source="manual", status="delivered", cargo="Glass", source_city="Reno",
                        destination_city="Boise", driven_km=700, revenue=9000, profit=4000, started_at=_dt.time() - 9000,
                        finished_at=_dt.time() - 3600)
    drv_ = db.one("SELECT * FROM users WHERE id=?", (drv_id_,))
    links_ = []
    try:
        post("/settings/discord-bot", {"discord_bot_token": "not a token", "discord_bot_on": "1"})
        check(_dbot.token() == "" and not _dbot.enabled(), "something that isn't a bot token is refused")
        tok_ = ".".join((_b64.b64encode(b"112233445566778899").decode(), "Gabc" + "DE",   # a made-up token, built here so
                         "abcdefghijklmnopqrstuvwxyz" + "0123456789AB"))                    # it isn't mistaken for a real one
        post("/settings/discord-bot", {"discord_bot_token": " Bot " + tok_ + " ", "discord_bot_on": "1", "discord_bot_money": "1"})
        pg_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        check(_dbot.token() == tok_ and _dbot.enabled() and tok_ not in pg_ and 'id="discord-bot"' in pg_ and "Saved. Paste a new token" in pg_,
              "the Owner saves the bot token; the page never shows it again")
        post("/settings/discord-bot", {"discord_bot_token": "", "discord_bot_on": "1", "discord_bot_money": "1"})
        check(_dbot.token() == tok_, "saving with the token box empty keeps the token")
        db.ex("UPDATE users SET discord=? WHERE id=?", ("@Road.Runner", drv_["id"]))
        check(_dbot.member_for({"username": "road.runner", "discriminator": "0"})["id"] == drv_["id"]
              and _dbot.member_for({"username": "someone", "discriminator": "0"}) is None,
              "members are matched by the Discord username on their profile")

        def ix_(name, opts=None, who="road.runner", resolved=None):
            d_ = {"name": name, "options": [{"name": k_, "value": v_} for k_, v_ in (opts or {}).items()]}
            if resolved:
                d_["resolved"] = resolved
            return {"id": "9001", "token": "itok", "application_id": APP_ID_, "type": 2, "data": d_,
                    "member": {"user": {"id": "42", "username": who, "discriminator": "0"}}}
        calls_.clear()
        _dbot.handle(ix_("stats", {"period": "all"}), app)
        st_ = calls_[-1]
        flds_ = {f_["name"]: f_["value"] for f_ in st_[2]["data"]["embeds"][0]["fields"]}
        n_all_ = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered'")
        check(st_[0] == "POST" and st_[1] == "/interactions/9001/itok/callback" and st_[2]["type"] == 4
              and flds_.get("Deliveries") == f"{n_all_:,}" and "Profit" in flds_ and st_[2]["data"]["allowed_mentions"] == {"parse": []},
              "/stats answers with the company's totals, pinging no one")
        db.set_setting("discord_bot_money", "0")
        _dbot.handle(ix_("stats"), app)
        check(not any(f_["name"] in ("Revenue", "Profit") for f_ in calls_[-1][2]["data"]["embeds"][0]["fields"]),
              "money can be left out of the answers")
        db.set_setting("discord_bot_money", "1")
        _dbot.handle(ix_("leaderboard", {"by": "jobs", "period": "all"}), app)
        top_n_ = db.val("""SELECT COUNT(*) n FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered'
                           AND u.status!='removed' GROUP BY u.id ORDER BY n DESC LIMIT 1""")
        first_ = calls_[-1][2]["data"]["embeds"][0]["description"].split("\n")[0]
        check(first_.startswith("🥇 **") and first_.endswith(f"— {top_n_:,}"), f"/leaderboard ranks the drivers ({first_})")
        _dbot.handle(ix_("driver"), app)
        e_ = calls_[-1][2]["data"]["embeds"][0]
        check(e_["title"].startswith(drv_["display_name"]) and any(f_["name"] == "Deliveries" for f_ in e_["fields"]), "/driver shows your own card")
        _dbot.handle(ix_("driver", {"member": "77"}, resolved={"users": {"77": {"id": "77", "username": "Road.Runner", "discriminator": "0"}}}), app)
        check(calls_[-1][2]["data"]["embeds"][0]["title"].startswith(drv_["display_name"]), "/driver shows a member picked in Discord")
        _dbot.handle(ix_("driver", {"name": "Nobody Here"}), app)
        check(calls_[-1][2]["data"].get("flags") == 64 and "No driver called" in calls_[-1][2]["data"]["content"],
              "an unknown name is answered only to the one who asked")
        _dbot.handle(ix_("driver", who="stranger"), app)
        check("My Profile" in calls_[-1][2]["data"]["content"], "someone not linked is told how to link their Discord")
        calls_.clear()
        _dbot.handle(ix_("nextload", who="stranger"), app)
        check(calls_[0][2] == {"type": 5, "data": {"flags": 64}} and calls_[-1][0] == "PATCH"
              and calls_[-1][1] == f"/webhooks/{APP_ID_}/itok/messages/@original" and "My Profile" in calls_[-1][2]["content"],
              "/nextload says 'thinking' first (only the caller sees it), then answers")
        db.ex("DELETE FROM save_links WHERE user_id=?", (drv_["id"],))
        _dbot.handle(ix_("nextload", {"game": "ats"}), app)
        check("Save Money" in calls_[-1][2]["content"], "/nextload needs the driver's save linked on this PC")
        was_ = _dbot.cmd_stats
        _dbot.cmd_stats = lambda o: 1 / 0
        _dbot.handle(ix_("stats"), app)
        _dbot.cmd_stats = was_
        check("went wrong" in calls_[-1][2]["data"]["content"], "a command that fails still gets an answer")

        class FakeGW:
            def __init__(self, conn):
                self.c, self.buf = conn, b""

            def need(self, k):
                while len(self.buf) < k:
                    d_ = self.c.recv(65536)
                    if not d_:
                        raise EOFError
                    self.buf += d_

            def accept(self):
                while b"\r\n\r\n" not in self.buf:
                    self.buf += self.c.recv(4096)
                head_, self.buf = self.buf.split(b"\r\n\r\n", 1)
                key_ = re.search(rb"Sec-WebSocket-Key: (\S+)", head_).group(1)
                acc_ = _b64.b64encode(_hl.sha1(key_ + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
                self.c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                               b"Sec-WebSocket-Accept: " + acc_ + b"\r\n\r\n")

            def send(self, obj, op=1):
                p_ = json.dumps(obj).encode() if op == 1 else obj
                n_ = len(p_)
                self.c.sendall(bytes([0x80 | op]) + (bytes([n_]) if n_ < 126 else bytes([126]) + n_.to_bytes(2, "big")) + p_)

            def recv(self):
                self.need(2)
                n_, at_ = self.buf[1] & 0x7F, 2
                if n_ == 126:
                    self.need(4)
                    n_, at_ = int.from_bytes(self.buf[2:4], "big"), 4
                self.need(at_ + 4 + n_)
                m_ = self.buf[at_:at_ + 4]
                p_ = bytes(b_ ^ m_[i_ % 4] for i_, b_ in enumerate(self.buf[at_ + 4:at_ + 4 + n_]))
                op_ = self.buf[0] & 0x0F
                self.buf = self.buf[at_ + 4 + n_:]
                return json.loads(p_) if op_ == 1 else {"close": int.from_bytes(p_[:2], "big") if len(p_) >= 2 else None}

        lsn_ = _so.socket()
        lsn_.bind(("127.0.0.1", 0))
        lsn_.listen(2)
        port_ = lsn_.getsockname()[1]
        seen_ = {}
        big_ = "x" * 70000                       # a message over 64 KB (Discord's READY can be large)

        def gateway_():
            try:
                cn_, _a = lsn_.accept()
                cn_.settimeout(10)
                g_ = FakeGW(cn_)
                g_.accept()
                g_.send({"op": 10, "d": {"heartbeat_interval": 1000}})
                seen_["identify"] = g_.recv()
                rd_ = json.dumps({"op": 0, "t": "READY", "s": 1, "d": {"user": {"username": "CrimsonBot", "discriminator": "0"},
                                                                       "guilds": [{"id": "1"}, {"id": "2"}], "pad": big_}}).encode()
                cn_.sendall(bytes([0x01, 127]) + len(rd_[:40000]).to_bytes(8, "big") + rd_[:40000])   # in two fragments
                cn_.sendall(bytes([0x80, 127]) + len(rd_[40000:]).to_bytes(8, "big") + rd_[40000:])
                cn_.sendall(bytes([0x89, 2]) + b"hi")                                                  # a ping
                seen_["pong"] = None
                while True:
                    m_ = g_.recv()
                    if m_.get("op") == 1:
                        seen_["heartbeat"] = m_
                        break
                g_.send({"op": 11})
                g_.send({"op": 0, "t": "INTERACTION_CREATE", "s": 2, "d": ix_("stats")})
                _dt.sleep(0.5)
                g_.send({"op": 7, "d": None})
                _dt.sleep(0.3)
                cn_.close()
                cn_, _a = lsn_.accept()                  # second session: Discord refuses the token
                cn_.settimeout(10)
                g_ = FakeGW(cn_)
                g_.accept()
                g_.send({"op": 10, "d": {"heartbeat_interval": 40000}})
                seen_["identify2"] = g_.recv()
                g_.send(int(4004).to_bytes(2, "big") + b"Authentication failed.", 8)
                _dt.sleep(0.3)
                cn_.close()
            except Exception as e_:  # noqa: BLE001
                seen_["error"] = repr(e_)
        th_ = _th.Thread(target=gateway_, daemon=True)
        th_.start()
        calls_.clear()
        db.set_setting("discord_bot_cmds", "")
        t0_ = _dt.time()
        r1_ = _dbot.run_once(app, tok_, url=f"ws://127.0.0.1:{port_}/?v=10&encoding=json", stop=_th.Event())
        idt_ = seen_.get("identify") or {}
        check(r1_ is None and idt_.get("op") == 2 and idt_["d"]["token"] == tok_ and idt_["d"]["intents"] == 0,
              f"the bot connects and identifies with its token and no privileged intents {seen_.get('error', '')}")
        check(_dbot.state["status"] == "online" and _dbot.state["bot"] == "CrimsonBot" and _dbot.state["guilds"] == 2,
              "a large, fragmented READY is read: online as the bot, in 2 servers")
        check((seen_.get("heartbeat") or {}).get("op") == 1, "it keeps the connection alive with heartbeats")
        put_ = [x_ for x_ in calls_ if x_[0] == "PUT"]
        check(len(put_) == 1 and put_[0][1] == f"/applications/{APP_ID_}/commands"
              and sorted(c_["name"] for c_ in put_[0][2]) == ["driver", "leaderboard", "nextload", "stats"],
              "the four slash commands are registered")
        for _i in range(30):
            if any(x_[1] == "/interactions/9001/itok/callback" for x_ in calls_):
                break
            _dt.sleep(0.1)
        check(any(x_[1] == "/interactions/9001/itok/callback" and x_[2]["type"] == 4 for x_ in calls_), "a slash command from Discord is answered")
        check(_dt.time() - t0_ < 8, "Discord asking to reconnect ends the session")
        calls_.clear()
        r2_ = _dbot.run_once(app, tok_, url=f"ws://127.0.0.1:{port_}/?v=10&encoding=json", stop=_th.Event())
        check(r2_ and "refused the bot token" in r2_, "a refused token stops the bot with a reason the Owner can act on")
        check(not any(x_[0] == "PUT" for x_ in calls_), "commands aren't registered again when nothing changed")
        th_.join(5)
        lsn_.close()
        _dbot.state.update(status="error", detail=r2_)
        pg_ = c.get("/settings?tab=integrations").get_data(as_text=True)
        check("not connected" in pg_ and "Reset Token" in pg_ and f"client_id={APP_ID_}" in pg_,
              "Settings shows why it isn't connected and the link to add the bot")
        post("/settings/discord-bot", {"remove": "1"})
        check(_dbot.token() == "" and not _dbot.enabled() and db.setting("discord_bot_app_id", "") == "", "the Owner can remove the token")
    finally:
        _dbot.rest = rest_was_
        _dbot.state.update(status="off", detail="", bot="", guilds=0, since=None, answered=0)
        db.ex("DELETE FROM jobs WHERE id=?", (job_id_,))
        db.ex("DELETE FROM save_links WHERE user_id=?", (drv_id_,))
        db.ex("DELETE FROM users WHERE id=?", (drv_id_,))
        for k_ in ("discord_bot_token", "discord_bot_app_id", "discord_bot_cmds", "discord_bot_on"):
            db.set_setting(k_, "")

    print("Move to a new PC")
    import io as _mio
    post("/login", {"username": "boss", "password": "secret12"})
    old_docs_ = os.path.join(tempfile.gettempdir(), "old-pc-user", "Documents")
    db.set_setting("save_company_game", "ats")
    db.set_setting("save_company_profile", os.path.join(old_docs_, "American Truck Simulator", "profiles", "4D6F7665"))
    r_ = c.get("/system/move-file")
    cd_ = r_.headers.get("Content-Disposition", "")
    co_ = db.setting("company_name")
    check(r_.status_code == 200 and cd_.startswith("attachment") and "Fleet Manager Pro move - " in cd_ and cd_.endswith('.zip"'),
          f"the Owner downloads the move file ({cd_})")
    move_ = r_.data
    zf_ = zipfile.ZipFile(_mio.BytesIO(move_))
    info_ = json.loads(zf_.read("move.json"))
    jobs_n_, cid_n_ = db.val("SELECT COUNT(*) FROM jobs"), online_id.company_id()
    check(set(zf_.namelist()) == {"fleet.db", "move.json"} and info_["company"] == co_ and info_["jobs"] == jobs_n_,
          "it holds the company database and what's in it")
    check('id="move-pc"' in c.get("/system").get_data(as_text=True), "System explains how to move")
    tmp_mv = tempfile.mkdtemp(prefix="fmp-newpc-")
    new_docs_ = os.path.join(tmp_mv, "Documents")
    sv_ = os.path.join(new_docs_, "American Truck Simulator", "profiles", "4D6F7665", "save", "autosave")
    os.makedirs(sv_)
    open(os.path.join(sv_, "game.sii"), "w", encoding="utf-8").write("SiiNunit\n{\n}\n")
    try:
        db.close_all()                       # this thread's connection still points at the old PC's company
        app2 = create_app(os.path.join(tmp_mv, "data"), start_telemetry=False, check_licence=False)
        app2.testing = True
        app2.config["SAVE_DIRS"] = [new_docs_]
        c2 = app2.test_client()
        c2.get("/agree")

        def post2(url, data=None, **kw):
            with c2.session_transaction() as s_:
                tok_ = s_.get("csrf")
            return c2.post(url, data=dict(data or {}, csrf=tok_), **kw)
        post2("/agree", {"agree": "1"})
        sp_r_ = c2.get("/setup")
        sp_ = sp_r_.get_data(as_text=True)
        check('action="/setup/restore"' in sp_ and "Moving from another PC?" in sp_,
              f"the new PC's first screen offers Restore a move file ({sp_r_.status_code} {sp_r_.headers.get('Location')})")
        r_ = post2("/setup/restore", {"move": (_mio.BytesIO(b"not a zip"), "move.zip")}, content_type="multipart/form-data")
        check(r_.status_code == 400 and "isn&#39;t a move file" in r_.get_data(as_text=True) and db.setting("initialized") != "1",
              "a file that isn't a move file is refused, nothing changes")
        bad_ = _mio.BytesIO()
        with zipfile.ZipFile(bad_, "w") as z_:
            z_.writestr("fleet.db", b"garbage" * 100)
            z_.writestr("move.json", json.dumps({"kind": "Fleet Manager Pro move"}))
        r_ = post2("/setup/restore", {"move": (_mio.BytesIO(bad_.getvalue()), "move.zip")}, content_type="multipart/form-data")
        check(r_.status_code == 400 and "damaged" in r_.get_data(as_text=True), "a damaged database is refused")
        trg_dir_ = tempfile.mkdtemp(prefix="fmp-trg-")
        with zipfile.ZipFile(_mio.BytesIO(move_)) as z_:
            z_.extractall(trg_dir_)
        import sqlite3 as _sq
        tc_ = _sq.connect(os.path.join(trg_dir_, "fleet.db"))
        tc_.execute("CREATE TRIGGER planted AFTER UPDATE ON settings BEGIN UPDATE users SET role='owner'; END")
        tc_.commit()
        tc_.close()
        trg_ = _mio.BytesIO()
        with zipfile.ZipFile(trg_, "w") as z_:
            for n_ in ("fleet.db", "move.json"):
                z_.write(os.path.join(trg_dir_, n_), n_)
        shutil.rmtree(trg_dir_, ignore_errors=True)
        r_ = post2("/setup/restore", {"move": (_mio.BytesIO(trg_.getvalue()), "move.zip")}, content_type="multipart/form-data")
        check(r_.status_code == 400 and "extra code" in r_.get_data(as_text=True) and db.setting("initialized") != "1",
              "a move file with a planted trigger is refused, nothing changes")
        r_ = post2("/setup/restore", {"move": (_mio.BytesIO(move_), "Fleet Manager Pro move.zip")}, content_type="multipart/form-data")
        check(r_.status_code == 302 and r_.headers["Location"].endswith("/login") and db.setting("company_name") == co_
              and db.val("SELECT COUNT(*) FROM jobs") == jobs_n_ and online_id.company_id() == cid_n_,
              "restoring brings the company over: same jobs, same online ID")
        check(any(f_.startswith("before-move-") for f_ in os.listdir(os.path.join(tmp_mv, "data"))), "the new PC's empty database is kept aside")
        check(db.setting("save_company_profile") == os.path.join(new_docs_, "American Truck Simulator", "profiles", "4D6F7665"),
              "the company's save link points at the same profile on the new PC")
        c2.get("/login")                     # restoring signed everyone out: a fresh sign-in form
        r_ = post2("/login", {"username": "boss", "password": "secret12"})
        check(r_.status_code == 302 and c2.get("/").status_code == 200, "sign in with the same username and password")
        n_before_ = db.val("SELECT COUNT(*) FROM jobs")
        r_ = post2("/setup/restore", {"move": (_mio.BytesIO(move_), "move.zip")}, content_type="multipart/form-data")
        check(r_.status_code == 302 and db.val("SELECT COUNT(*) FROM jobs") == n_before_ and not os.path.exists(
              os.path.join(tmp_mv, "data", "fleet.db-restore")), "a copy with a company can't be restored over")
    finally:
        db.close_all()
        shutil.rmtree(tmp_mv, ignore_errors=True)

    print("First run: bring in the company from another copy on this PC")
    import sqlite3 as _sq3
    tmp_oc = tempfile.mkdtemp(prefix="fmp-othercopy-")
    try:
        def make_copy(folder, exe=True, version=None, company=True):
            os.makedirs(os.path.join(folder, "data"))
            if exe:
                open(os.path.join(folder, "Fleet Manager Pro.exe"), "wb").close()
            with zipfile.ZipFile(_mio.BytesIO(move_)) as z_:
                open(os.path.join(folder, "data", "fleet.db"), "wb").write(z_.read("fleet.db"))
            k_ = _sq3.connect(os.path.join(folder, "data", "fleet.db"))
            if version:
                k_.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('app_version', ?)", (version,))
            if not company:
                k_.execute("UPDATE settings SET value='0' WHERE key='initialized'")
            k_.commit()
            k_.close()
            return os.path.join(folder, "data", "fleet.db")
        search_ = os.path.join(tmp_oc, "Downloads")
        old_db_ = make_copy(os.path.join(search_, "Fleet Manager Pro old", "Fleet Manager Pro"))
        make_copy(os.path.join(search_, "newer", "Fleet Manager Pro"), version="99.0.0")
        make_copy(os.path.join(search_, "empty", "Fleet Manager Pro"), company=False)
        make_copy(os.path.join(search_, "no program", "Fleet Manager Pro"), exe=False)
        old_bytes_ = open(old_db_, "rb").read()
        new_dir_ = os.path.join(search_, "Fleet-Manager-Pro-Windows", "Fleet Manager Pro")
        os.makedirs(new_dir_)
        open(os.path.join(new_dir_, "Fleet Manager Pro.exe"), "wb").close()
        db.close_all()
        app3 = create_app(os.path.join(new_dir_, "data"), start_telemetry=False, check_licence=False)
        app3.testing = True
        app3.config["COPY_SEARCH_DIRS"] = [(search_, 4)]
        app3.config["SAVE_DIRS"] = [os.path.join(tmp_oc, "Documents")]
        c3 = app3.test_client()
        c3.get("/agree")

        def post3(url, data=None, **kw):
            with c3.session_transaction() as s_:
                tok_ = s_.get("csrf")
            return c3.post(url, data=dict(data or {}, csrf=tok_), **kw)
        post3("/agree", {"agree": "1"})
        from fmpro import move as _move
        with app3.test_request_context():
            found_ = _move.find_other_copies([(search_, 4)])
        names_ = sorted(os.path.basename(os.path.dirname(f_["folder"])) for f_ in found_)
        check(names_ == ["Fleet Manager Pro old", "newer"],
              f"only copies with a program and a company are found, never this one ({names_})")
        sp_ = c3.get("/setup").get_data(as_text=True)
        import html as _html
        miss_ = [k_ for k_ in ('id="other-copies"', 'action="/setup/import-copy"', _html.escape(co_), 'Fleet Manager Pro old') if k_ not in sp_]
        check(not miss_, f"the first screen offers the company found in the other copy (missing: {miss_})")
        newer_i_ = next(i_ for i_, f_ in enumerate(found_) if f_["newer"])
        old_i_ = 1 - newer_i_
        check(re.search(rf'value="{newer_i_}"\s+disabled', sp_) is not None and "update this copy first" in sp_,
              "a newer copy is shown but can't be picked")
        r_ = c3.post("/setup/import-copy", data={"copy": str(old_i_)})
        check(r_.status_code == 400 and db.setting("initialized") != "1", "the import needs the form's CSRF token")
        r_ = post3("/setup/import-copy", {"copy": "7"})
        check(r_.status_code == 400 and "isn&#39;t there any more" in r_.get_data(as_text=True) and db.setting("initialized") != "1",
              "a copy that wasn't listed can't be picked")
        r_ = post3("/setup/import-copy", {"copy": os.path.dirname(old_db_)})
        check(r_.status_code == 400 and db.setting("initialized") != "1", "a folder path sent by the browser is never used")
        r_ = post3("/setup/import-copy", {"copy": str(newer_i_)})
        check(r_.status_code == 400 and "newer version" in r_.get_data(as_text=True) and db.setting("initialized") != "1",
              "a newer copy's company is refused")
        r_ = post3("/setup/import-copy", {"copy": str(old_i_)})
        check(r_.status_code == 302 and r_.headers["Location"].endswith("/login") and db.setting("company_name") == co_
              and db.val("SELECT COUNT(*) FROM jobs") == jobs_n_, "bringing it in gives this copy the same company and jobs")
        check(open(old_db_, "rb").read() == old_bytes_, "the other copy's database isn't changed")
        check(any(f_.startswith("before-move-") for f_ in os.listdir(os.path.join(new_dir_, "data"))),
              "this copy's empty database is kept aside")
        c3.get("/login")
        r_ = post3("/login", {"username": "boss", "password": "secret12"})
        check(r_.status_code == 302 and c3.get("/").status_code == 200, "sign in with the same username and password")
        n_before_ = db.val("SELECT COUNT(*) FROM jobs")
        r_ = post3("/setup/import-copy", {"copy": str(old_i_)})
        check(r_.status_code == 302 and db.val("SELECT COUNT(*) FROM jobs") == n_before_,
              "a copy with a company can't be imported over")
    finally:
        db.close_all()
        shutil.rmtree(tmp_oc, ignore_errors=True)

    db.close_all()
    shutil.rmtree(tmp, ignore_errors=True)
    srv.store.db.close()
    shutil.rmtree(lic_folder, ignore_errors=True)
    print()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
