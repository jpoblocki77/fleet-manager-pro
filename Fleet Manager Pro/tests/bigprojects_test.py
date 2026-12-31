"""Big Projects: customers' projects, bids against rivals, and the review that says what to bid.

    python tests/bigprojects_test.py
"""
import os
import random
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import bigprojects as bp, cargomarket as cm, db, gametime  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def days(n):
    db.ex("UPDATE cargo_market SET minute=minute+? WHERE id=1", (n * gametime.DAY,))


def one(pid):
    return db.one("SELECT * FROM big_projects WHERE id=?", (pid,))


def lines(pid):
    return db.q("SELECT * FROM big_project_lines WHERE project_id=? ORDER BY stage, id", (pid,))


def drop(where, args=()):
    for t in ("big_project_lines", "big_project_bids", "big_project_loads", "big_project_pays"):
        db.ex(f"DELETE FROM {t} WHERE project_id IN (SELECT id FROM big_projects WHERE {where})", args)
    db.ex(f"DELETE FROM big_projects WHERE {where}", args)


def fake(est=10000, n_days=20, km=500, loads=10, rivals=("A", "B"), game="ats"):
    """A project with round numbers."""
    pid = db.insert("big_projects", game=game, kind="road", size=1, client="Test", city_id="reno", city="Reno", loads=loads, days=n_days, est=est,
                    closes=cm.state()["minute"] + 3 * gametime.DAY, created_at=time.time())
    db.insert("big_project_lines", project_id=pid, stage=0, cargo_id="gravel", cargo="Gravel", loads=loads, from_city_id="elko", from_city="Elko", from_company="X", to_company="Y", km=km)
    for r in rivals:
        db.insert("big_project_bids", project_id=pid, bidder=r, created_at=time.time())
    return pid


def hauling(c, post, boss, rng, folder):
    """A won project's loads, driven with the real tracker."""
    from fmpro import auth, contracts, crewloads
    from fmpro.telemetry import reader, service
    odo, ft = [20_000.0], [0]

    def feed(tr, v):
        ft[0] += 1
        tr.feed(reader.parse(reader.pack(dict(v, render_time=ft[0], simulated_time=ft[0]))))

    def drive(cid, end="delivered", during=None, who=boss, km=0):
        k = db.one("SELECT * FROM contracts WHERE id=?", (cid,))
        tr = service.JobTracker(who)
        v = {"sdk_active": True, "game_id": 2, "plugin_revision": 12, "truck_id": "vehicle.kw.w900", "truck_brand": "Kenworth", "truck_name": "W900", "license_plate": "PROJ1",
             "truck_wheel_count": 6, "fuel_capacity": 900.0, "fuel": 700.0, "odometer": odo[0], "x": 100.0, "z": 200.0, "game_time_abs": int(5000 + odo[0])}
        feed(tr, v)
        v.update(on_job=True, cargo=k["cargo"], cargo_id=k["cargo_id"], cargo_mass=20000, source_city=k["source_city"], source_city_id=k["source_city_id"], source_company=k["source_company"],
                 destination_city=k["destination_city"], destination_city_id=k["destination_city_id"], destination_company=k["destination_company"], job_income=4000, planned_distance_km=km,
                 job_market="freight_market", cargo_loaded=True, job_starting_time=int(5000 + odo[0]))
        feed(tr, v)
        jid = tr.job_id
        if during:
            during()
        odo[0] += 3
        v.update(on_job=False, odometer=odo[0], cargo="", cargo_mass=0)
        if end == "delivered":
            v.update(job_delivered=True, job_delivered_revenue=4000, job_delivered_earned_xp=10, job_delivered_distance_km=3.0, job_finished_time=int(5000 + odo[0]))
        else:
            v.update(job_cancelled=True, job_cancelled_penalty=500, job_finished_time=int(5000 + odo[0]))
        feed(tr, v)
        bp.process(rng)
        return jid

    def win(size=1, game="ats", n_days=None):
        pid = bp.post(game, cm.state()["minute"], rng, size)
        if n_days:
            db.update("big_projects", pid, days=n_days)
        db.update("big_projects", pid, status="won", winner="us", our_bid=9000, win_bid=9000, start_min=cm.state()["minute"])
        bp.process(rng)
        return pid
    here = lambda pid: [x for x in bp._loads(pid) if x["now"] != "off"]  # noqa: E731
    waits = lambda pid: [x["contract_id"] for x in here(pid) if x["now"] == "waiting"]  # noqa: E731
    got = lambda pid: sum(x["done"] for x in lines(pid))  # noqa: E731
    page = lambda url: " ".join(c.get(url).get_data(as_text=True).split())  # noqa: E731
    told = lambda text: db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE ?", (f"%{text}%",))  # noqa: E731

    pays = lambda pid: [(r["part"], round(r["amount"], 2), round(r["taken"], 2)) for r in db.q("SELECT * FROM big_project_pays WHERE project_id=? ORDER BY rowid", (pid,))]  # noqa: E731
    booked = lambda pid: round(db.val("SELECT SUM(amount) FROM ledger WHERE category IN ('project pay','project penalty') AND description LIKE ?", (f"%: {bp.title(one(pid))}",), 0) or 0, 2)  # noqa: E731

    pid = win()
    first = waits(pid)
    k = db.one("SELECT * FROM contracts WHERE id=?", (first[0],))
    line = lines(pid)[0]
    check(len(first) == 3 and all(x["stage"] == 0 for x in lines(pid) if x["id"] in {y["line_id"] for y in here(pid)}), "a won project has three loads in Dispatch, all of its first stage")
    check((k["cargo_id"], k["source_city_id"], k["source_company"], k["destination_company"], k["bonus"]) == (line["cargo_id"], line["from_city_id"], line["from_company"], line["to_company"], 0), "each is an ordinary contract with the line's cargo, companies and cities")
    if len([x for x in lines(pid) if x["stage"] == 0]) > 1:
        check(len({x["line_id"] for x in here(pid)}) > 1, "and every cargo gets its turn")
    bp.process(rng)
    check(waits(pid) == first, "looking again posts nothing more")
    check(f'href="/projects/{pid}"' in page("/dispatch") and "Stage 1 of" in page("/dispatch"), "Dispatch says which project and stage it's for")
    check("Loads now" in page(f"/projects/{pid}") and "Waiting in Dispatch" in page(f"/projects/{pid}") and "Give it back" in page(f"/projects/{pid}") and f"0 of {one(pid)['loads']} delivered" in page("/projects"), "the project's pages show its loads and progress")
    post(f"/dispatch/{first[0]}/claim")
    bp.process(rng)
    check(len(waits(pid)) == 3 and len(here(pid)) == 4, "once one is claimed, the next is posted")

    def on_road():
        bp.process(rng)
        check("On the road" in page(f"/projects/{pid}") and "Give it back" not in page(f"/projects/{pid}") and not bp.give_back(pid, boss)[0], "with a load on the road, the project can't be given back any more")
    cash = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company'")
    drive(first[0], during=on_road)
    check(got(pid) == 1 and len(waits(pid)) == 3, "delivered: it counts for the stage")
    check(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company'") > cash and pays(pid) == [("start", 900, 0)] and booked(pid) == 900, "it paid its freight, and of the project's price only the 10% at the start is paid")
    bp.process(rng)
    check(got(pid) == 1, "and only once")

    cid = waits(pid)[0]
    drive(cid, end="cancelled")
    check(got(pid) == 1 and cid in waits(pid), "cancelled in the game: the same load waits again")
    html = post(f"/dispatch/{cid}/cancel")
    bp.process(rng)
    check(html.status_code == 302 and cid not in waits(pid) and len(waits(pid)) == 3 and "goes back on the project" in page("/dispatch"), "cancelled in Dispatch: another one takes its place, and it says so")
    post(f"/dispatch/{cid}/reopen")
    bp.process(rng)
    s0 = [x for x in lines(pid) if x["stage"] == 0]
    check(all(x["done"] + sum(y["line_id"] == x["id"] for y in here(pid)) <= x["loads"] for x in s0), "opened again: never more loads than the project needs")
    cid = waits(pid)[0]
    contracts.complete(db.one("SELECT * FROM contracts WHERE id=?", (cid,)), boss)
    bp.process(rng)
    check(got(pid) == 1 and cid not in [x["contract_id"] for x in here(pid)], "closed by hand without a delivery: it doesn't count and goes back on the list")

    jid = drive(waits(pid)[0], km=100)                         # too fast for that distance: held for a manager
    check(got(pid) == 1 and db.val("SELECT status FROM jobs WHERE id=?", (jid,)) == "pending_review" and "Waiting for approval" in page(f"/projects/{pid}"), "a delivery that needs approval waits for it")
    post(f"/jobs/{jid}/review", {"action": "reject"})
    bp.process(rng)
    check(got(pid) == 1 and "Waiting for approval" not in page(f"/projects/{pid}"), "rejected: it goes back on the list")
    jid = drive(waits(pid)[0], km=100)
    post(f"/jobs/{jid}/review", {"action": "approve"})
    bp.process(rng)
    check(got(pid) == 2, "approved: it counts")

    post(f"/projects/{pid}/loads", {"at_once": "0"})
    check(not waits(pid) and "No loads are posted" in page(f"/projects/{pid}") and "Loads stopped" in page("/projects"), "set to 0, the waiting loads are taken back and none are posted")
    post(f"/projects/{pid}/loads", {"at_once": "1"})
    check(len(waits(pid)) == 1, "set to 1, there's one")
    post(f"/projects/{pid}/loads", {"at_once": "10"})
    check(len(waits(pid)) == min(10, sum(x["loads"] - x["done"] for x in lines(pid) if x["stage"] == 0)), "set to 10, all that's left of the stage, and nothing of the next one")
    check(post(f"/projects/{pid}/loads", {"at_once": "11"}).status_code == 302 and one(pid)["at_once"] == 10 and post(f"/projects/{pid}/loads", {"at_once": "x"}).status_code == 400, "more than ten, or nonsense, is refused")
    db.set_setting("bigprojects_on", "0")
    n = len(here(pid))
    drive(waits(pid)[0])
    check(got(pid) == 3 and len(here(pid)) == n - 1, "turned off in Settings, a delivery still counts but nothing new is posted")
    db.set_setting("bigprojects_on", "1")

    print("Stages")
    while one(pid)["stage"] == 0 and waits(pid):
        drive(waits(pid)[0])
    st = {s: sum(x["done"] for x in lines(pid) if x["stage"] == s) for s in (0, 1)}
    check(one(pid)["stage"] == 1 and st[1] == 0 and waits(pid) and {x["stage"] for x in lines(pid) if x["id"] in {y["line_id"] for y in here(pid)}} == {1} and told("A stage is finished") == 1 and told("It paid") == 1, "the next stage begins when the last load of this one is delivered, and managers hear about it")
    share = round(8100 * sum(x["loads"] for x in lines(pid) if x["stage"] == 0) / one(pid)["loads"], 2)
    check(pays(pid)[1:] == [("stage0", share, 0)] and booked(pid) == round(900 + share, 2), "the finished stage paid its share of the other 90%")
    check(f"Paid ${share:,.0f}" in page(f"/projects/{pid}") and "Finish at least one game day early" in page(f"/projects/{pid}"), "the project's page shows what each stage pays, and the bonus")
    bills = page("/bills")
    check('id="bills-projects"' in bills and f"${8100 - share:,.2f}" in bills, "Bills shows what the current stage will pay")
    from fmpro import compliance_views as cv
    due = [x for x in cv.load_deadlines(boss, "ats", 50_000) if x["by"] == "the project"]
    check(len(due) == 1 and due[0]["what"] == bp.title(one(pid)) and abs(due[0]["min"] - 50_000 - one(pid)["days"] * 1440) < 2 and not due[0]["late"], "the in-game calendar has its deadline")
    mia = auth.create_user("mia", "Mia", "preview12", "driver")
    cid = waits(pid)[0]
    contracts.assign(cid, mia, boss)
    db.ex("UPDATE contracts SET status='completed', assigned_user_id=NULL, crew_id=NULL WHERE id=?", (cid,))
    db.insert("crew_trips", crew_id=1, name="Bo", contract_id=cid, game="ats", src="A", dst="B", cargo="C", km=500, tons=20, truck_id=1, pay=1, fuel=1, wear=0, status="delivered", started_at=time.time() - 9, arrive_at=time.time() - 5)
    before = got(pid)
    check(crewloads.job(cid) and (bp.process(rng) or got(pid) == before + 1), "a load the crew brought counts too")
    guard = 0
    while one(pid)["status"] == "won" and guard < 60:
        guard += 1
        drive(waits(pid)[0])
    p = one(pid)
    check(p["status"] == "done" and got(pid) == p["loads"] and p["end_min"] is not None and not [x for x in here(pid)] and told("A project is finished early") == 1, "after the last load the project is finished")
    check(sum(x[1] for x in pays(pid)) == 9450 and pays(pid)[-1] == ("early", 450, 0) and booked(pid) == 9450, "the whole price is paid to the cent, with 5% for being early")
    bp.process(rng)
    check(booked(pid) == 9450 and "It paid $9,450" in page(f"/projects/{pid}"), "and never again")
    check(not [x for x in cv.load_deadlines(boss, "ats", 50_000) if x["by"] == "the project"] and 'id="bills-projects"' not in page("/bills"), "Bills and the calendar forget it")

    print("Late")
    db.set_setting("bigprojects_day", str(cm.state()["day"] + 90))      # no new offers in between
    pid = win(n_days=6)
    days(3.9)
    bp.process(rng)
    check(not told("due soon"), "more than two days left: no warning")
    days(.2)
    bp.process(rng)
    bp.process(rng)
    check(told("due soon") == 1, "two game days before the deadline managers are warned, once")
    db.set_setting("bigprojects_on", "0")
    left = one(pid)["days"] - (cm.state()["minute"] - one(pid)["start_min"]) / 1440
    days(30)
    bp.process(rng)
    check(one(pid)["status"] == "won" and abs(one(pid)["days"] - (cm.state()["minute"] - one(pid)["start_min"]) / 1440 - left) < .01, "while Big Projects is off, the deadline waits")
    db.set_setting("bigprojects_on", "1")
    days(4.5)                                                  # 1.9 left, so 2.6 late: the third late day has begun
    bp.process(rng)
    check(told("A project is late") == 1 and "Each late game day takes 2% off the pay of a stage you" in page(f"/projects/{pid}"), "past the deadline they hear it's late")
    while one(pid)["stage"] == 0:
        drive(waits(pid)[0])
    share = round(8100 * sum(x["loads"] for x in lines(pid) if x["stage"] == 0) / one(pid)["loads"], 2)
    check(pays(pid)[1] == ("stage0", share, round(share * .06, 2)) and told("off for being late") == 1 and booked(pid) == round(900 + share - round(share * .06, 2), 2), "a stage finished three days late pays 6% less")
    days(5)
    bp.process(rng)
    check(told("about to lose a project") == 1 and one(pid)["status"] == "won", "three days before it's lost they hear that too")
    cid, kept = waits(pid)[0], booked(pid)

    def gone():
        days(3)
        bp.process(rng)
        check(one(pid)["status"] == "failed" and not waits(pid) and one(pid)["winner"] not in (None, "us") and told("too late with a project") == 1, "more than ten days late: a rival gets the rest, and the waiting loads are gone")
    n_led = db.val("SELECT COUNT(*) FROM ledger")
    drive(cid, during=gone)
    check(booked(pid) == kept and pays(pid)[-1][0] == "stage0" and db.val("SELECT COUNT(*) FROM ledger") > n_led, "what was paid stays, and the load on the road still pays its freight")
    check("hauls the rest" in page(f"/projects/{pid}") and "Too late, went to" in page("/projects") and bp.finished(1) == 1 and bp.won() == 0, "the pages say so, and it doesn't count as finished")
    pid = win(n_days=20)
    days(29.5)
    db.ex("UPDATE big_project_lines SET done=loads WHERE project_id=?", (pid,))
    bp.process(rng)
    check(one(pid)["status"] == "done" and sum(x[1] for x in pays(pid)) == 9000 and booked(pid) == 900 + 8100 * .8, "finished on the tenth late day: 20% off what was left, and no bonus")
    check("This project is finished: all" in page(f"/projects/{pid}") and "Finished" in page("/projects") and bp.finished(1) == 2, "the pages say so, and it counts toward the bigger ones")

    print("Around it")
    pid = win()
    cid = waits(pid)[0]
    contracts.assign(cid, mia, boss)
    post(f"/projects/{pid}/back")
    check(one(pid)["status"] == "returned" and not db.val("SELECT 1 FROM contracts c JOIN big_project_loads l ON l.contract_id=c.id WHERE l.project_id=? AND c.status IN ('open','assigned')", (pid,))
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE ?", (mia, f"Contract #{cid} isn't needed%")) == 1, "given back before the work begins: its loads are gone, and the driver who had one hears it")
    db.insert("jobs", user_id=boss, game="ets2", status="delivered", cargo="Gravel", source_city="Berlin", destination_city="Praha", started_at=time.time(), finished_at=time.time())
    for game in ("ats", "ets2"):
        for size in (1, 2, 3):
            pid = win(size, game)
            check(all(db.one("SELECT * FROM contracts WHERE id=?", (x,))["game"] == game for x in waits(pid)) and len(waits(pid)) == 3, f"{game}, {bp.SIZES[size][0]}: {bp.title(one(pid))} posts its loads")
            db.update("big_projects", pid, status="returned")
            for x in here(pid):
                bp._drop(x)
    pid = win()
    for lang in ("de", "pl", "es", "fr"):
        db.ex("UPDATE users SET lang=? WHERE id=?", (lang, boss))
        text = page(f"/projects/{pid}") + page("/projects") + page("/dispatch") + page("/bills")
        english = [w for w in ("Loads now", "Waiting in Dispatch", "game days left", "When a driver takes", "Stage 1", " delivered<", "Groundwork", "Foundations", "Running<", "(stopped)", "Paid so far", "It has paid", "Pays $", "Finish at least", "Each late") if w in text]
        check(not english, f"the project's loads are in {lang} {english or ''}")
    db.ex("UPDATE users SET lang='en' WHERE id=?", (boss,))
    from fmpro import i18n
    said = [r["text"] for r in db.q("SELECT DISTINCT text FROM notifications WHERE text LIKE '%A stage is%' OR text LIKE '%A project is%' OR text LIKE '%lose a project%' OR text LIKE '%late with a project%'")]
    said += [r["description"] for r in db.q("SELECT DISTINCT description FROM ledger WHERE category LIKE 'project%'")]
    check(len(said) >= 12 and not [(t, lang) for t in said for lang in ("de", "pl", "es", "fr") if i18n.tr(t, lang) == t or " game days" in i18n.tr(t, lang) or "paid" in i18n.tr(t, lang)] and all(i18n.tr(t, lang) != t for t in said for lang in ("de", "pl", "es", "fr")), "and the notices")
    from fmpro import buyout_merge as bm
    copy = os.path.join(folder, "copy.db")
    with open(copy, "wb") as fh:
        fh.write(bm.snapshot())
    top, n = db.val("SELECT MAX(id) FROM contracts"), len(waits(pid))
    bm.merge(copy, 1, "Twin Freight")
    check(n == 3 and not db.val("SELECT 1 FROM contracts WHERE id>? AND status IN ('open','assigned')", (top,)) and len(waits(pid)) == 3, "a company that's bought brings none of its project's waiting loads, and ours stay")
    db.ex("DELETE FROM contracts WHERE status='open'")
    bp.process(rng)
    check(len(waits(pid)) == 3, "contracts wiped away are posted again")
    db.ex("UPDATE contracts SET status='cancelled' WHERE status IN ('open','assigned')")


def main():
    folder = tempfile.mkdtemp(prefix="fmp-bp-")
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Bridge Freight", "BF")
        boss = db.val("SELECT id FROM users WHERE role='owner'")
        rng = random.Random(4)
        print("Off until the Owner turns it on")
        bp.process(rng)
        html = c.get("/projects").get_data(as_text=True)
        check(not db.val("SELECT COUNT(*) FROM big_projects") and 'id="bp-off"' in html, "nothing is offered, and the page says it's off")
        db.set_setting("bigprojects_on", "1")

        print("Projects")
        bp.process(rng)
        up = db.q("SELECT * FROM big_projects")
        check(len(up) == 3 and all(p["size"] == 1 for p in up), "three small projects at first")
        bp.process(rng)
        check(db.val("SELECT COUNT(*) FROM big_projects") == 3, "and no more the same day")
        made = cm._lists()["projects"]
        for game in ("ats", "ets2"):
            _c, at, _n = bp._places(game)
            for size in (1, 2, 3):
                pid = bp.post(game, cm.state()["minute"], rng, size)
                p, ls = one(pid), lines(pid)
                want = bp.SIZES[size][1]
                check(want[0] <= p["loads"] <= want[1] and sum(x["loads"] for x in ls) == p["loads"] and all(x["loads"] >= 1 for x in ls), f"{game}, {bp.SIZES[size][0]}: {bp.title(p)}, {p['loads']} loads")
                check(all(at[x["from_city_id"]] & set(made[game][x["cargo_id"]]["out"]) and at[p["city_id"]] & set(made[game][x["cargo_id"]]["in"]) for x in ls), "   every load comes from a company that ships it, to a city that takes it in")
                check({x["stage"] for x in ls} == set(range(len(bp.KINDS[p["kind"]][3]))) and all(x["km"] > 100 for x in ls), "   every stage has loads, none of them just around the corner")
                check(p["days"] >= bp.driver_days(ls) * bp.SPARE and 2 <= len(bp.rivals_on(p)) <= 4, f"   one driver can do it in time ({bp.driver_days(ls):.1f} of {p['days']} days), with 2 to 4 rivals")
        check(all(v[game] in made[game] and made[game][v[game]]["out"] and made[game][v[game]]["in"] for v in bp.CARGO.values() for game in v), "every building cargo is shipped and taken in by companies in both games")
        check(bp.sizes() == [1], "only small ones may be offered")
        for _ in range(2):
            db.update("big_projects", fake(), status="done")
        check(bp.sizes() == [1, 2], "two finished small ones open medium ones")
        drop("status='done'")

        print("What to bid")
        base = {"fuel": .3, "wear": .1, "tolls": .05, "pay": .4, "avg": 2.0, "cargo": {}, "guess": [], "drivers": 1}
        p = one(fake())
        r = bp.review(p, c=base, empty=50)
        check(abs(r["cost"] - (5000 * .4 * 1.5 + 5000 * .45)) < .01 and abs(r["freight"] - 10000) < .01, "costs count the way back empty, and tolls and pay only with a load")
        check(abs(sum(v for _n, v in r["parts"]) - r["cost"]) < .01 and abs(sum(x["cost"] for x in r["rows"]) - r["cost"]) < .01, "the parts and the lines add up to it")
        check(r["need"] == 0 and r["verdict"] == "good", "freight that covers its costs needs nothing from the price")
        names = [x["name"] for x in r["prices"]]
        amounts, odds = [x["amount"] for x in r["prices"]], [x["chance"] for x in r["prices"]]
        check("Suggested" in names and amounts == sorted(amounts) and odds == sorted(odds, reverse=True), f"prices go up while the chance goes down ({list(zip(names, amounts, odds))})")
        usuals, e = [bp._usual(p, x) for x in bp.rivals_on(p)], bp.edge()
        gain = lambda a, need=0: bp.chance(a, usuals, e) * (a - need - 3500)  # noqa: E731
        check(gain(r["pick"]["amount"]) >= max(gain(a) for a in range(r["lo"], r["hi"], 10)) * .995, "no other price does better on average than the suggested one")
        check(60 <= r["pick"]["chance"] <= 90 and amounts[0] < r["pick"]["amount"] < amounts[-1], "it is a contest: the suggested price can lose, with a safer and a higher one beside it")
        wins, n = 0, 4000
        for _ in range(n):
            wins += r["pick"]["amount"] * e < min(bp.rival_bid(x, rng) for x in usuals)
        check(abs(wins / n * 100 - r["pick"]["chance"]) < 3, f"the chance is right: {r['pick']['chance']}% said, {wins / n:.0%} in {n} tries")
        dear = bp.review(p, c=dict(base, avg=.5), empty=50)
        check(abs(dear["need"] - 2750) < .01 and all(x["amount"] >= 2750 for x in dear["prices"]), "freight that doesn't cover its costs: never a price under the difference")
        poor = bp.review(p, c=dict(base, avg=.05, pay=5), empty=50)
        check(poor["verdict"] == "leave" and not poor["prices"], "costs above anything the customer would pay: leave it, and no price")
        own = bp.review(p, c=dict(base, cargo={"gravel": (3.0, 5, 0)}), empty=50)
        few = bp.review(p, c=dict(base, cargo={"gravel": (3.0, 1, 0)}), empty=50)
        check(own["freight"] == 15000 and few["freight"] == 10000, "what gravel really paid counts from three loads on")
        kept = bp.review(p, c=base, keep=9000)
        check(kept["need"] == 9000 and all(x["amount"] >= 9000 for x in kept["prices"]), "the least the reader wants to keep is kept")
        tight = one(fake(n_days=5))
        r1, r3 = bp.review(tight, c=base), bp.review(tight, c=dict(base, drivers=3))
        check(r1["late"] > 0 and r1["verdict"] != "good" and r1["prices"][0]["late"] > 0 and r3["late"] == 0 and r3["verdict"] == "good", "too little time is a warning and costs money; with three drivers it fits")
        check(bp.review(one(fake(n_days=1, loads=40)), c=base)["verdict"] == "leave", "far too little time: leave it")

        print("Pages")
        pid = up[0]["id"]
        html = c.get("/projects").get_data(as_text=True)
        check("Suggested bid" in html and html.count("Best of these") == 1 and "Medium projects open once you finish 2 more of the small ones" in " ".join(html.split()), "every offer shows its suggested bid, and one is the best")
        html = c.get(f"/projects/{pid}?empty=100&keep=nan").get_data(as_text=True)
        check('id="bp-review"' in html and "What it costs you" in html and 'name="empty" type="number" min="0" max="100" step="5" value="100"' in html, "the review opens and takes other numbers")
        check("usual numbers are used" in html, "it says where it had to use usual numbers")
        check(c.get("/projects/999999").status_code == 404, "an unknown project isn't there")
        for lang in ("de", "pl", "es", "fr"):
            db.ex("UPDATE users SET lang=? WHERE id=?", (lang, boss))
            a, b = c.get("/projects"), c.get(f"/projects/{pid}")
            text = a.get_data(as_text=True) + b.get_data(as_text=True)
            english = [w for w in ("Suggested bid", "What to bid", "Up for bids", "Customers put", "Driver pay", "Groundwork", ">Safer<") if w in text]
            check(a.status_code == b.status_code == 200 and not english, f"both pages are in {lang} {english or ''}")
        db.ex("UPDATE users SET lang='en' WHERE id=?", (boss,))

        print("Bidding")
        p = one(pid)
        lo, hi = bp.limits(p)
        for bad in ("", "abc", "nan", "inf", str(lo - 50), str(hi + 50)):
            post(f"/projects/{pid}/bid", {"amount": bad})
        check(db.val("SELECT 1 FROM big_project_bids WHERE bidder='us'") is None, "nonsense and silly prices are refused")
        post(f"/projects/{pid}/bid", {"amount": str(hi)})
        post(f"/projects/{pid}/bid", {"amount": str(lo)})
        check(db.q("SELECT amount FROM big_project_bids WHERE bidder='us'")[0]["amount"] == lo, "a new bid replaces the old one")
        post(f"/projects/{pid}/withdraw")
        check(db.val("SELECT 1 FROM big_project_bids WHERE bidder='us'") is None, "and it can be withdrawn")
        db.ex("UPDATE users SET role='driver' WHERE id=?", (boss,))
        html = c.get(f"/projects/{pid}").get_data(as_text=True)
        r = post(f"/projects/{pid}/bid", {"amount": str(lo)})
        check("bp-review" not in html and "What it needs" in html and r.status_code == 403, "a driver can look, but gets no review and can't bid")
        db.ex("UPDATE users SET role='owner' WHERE id=?", (boss,))
        drop("id NOT IN (?,?,?)", tuple(x["id"] for x in up))
        cash = db.val("SELECT COALESCE(SUM(amount),0) FROM ledger")
        bp.bid(up[0]["id"], lo, boss)
        bp.bid(up[1]["id"], bp.limits(up[1])[1], boss)
        days(2)
        bp.process(rng)
        check(one(pid)["status"] == "open", "bids are open for three game days")
        days(1.1)
        bp.process(rng)
        check([one(x["id"])["status"] for x in up] == ["won", "lost", "missed"], "the lowest price wins, the highest loses, and one without a bid goes to a rival")
        check(one(pid)["our_bid"] == lo and db.val("SELECT COUNT(*) FROM notifications WHERE text LIKE '%You won a project%'") == 1, "managers hear about it once")
        check(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger") == round(cash + round(lo * .1, 2), 2), "10% of the price is paid right away")
        from fmpro import i18n
        said = [r["text"] for r in db.q("SELECT text FROM notifications WHERE link='/projects'")]
        check(len(said) >= 3 and all(i18n.tr(t, lang) != t and "project" not in i18n.tr(t, lang).split(":")[0] for t in said for lang in ("de", "pl", "es")), "the notices come in every language")
        check(not bp.bid(pid, lo, boss)[0], "a closed project takes no bids")
        check("You won this project" in c.get(f"/projects/{pid}").get_data(as_text=True) and "All bids" in c.get(f"/projects/{up[1]['id']}").get_data(as_text=True), "the pages show how it went")
        b, d = fake(), fake()
        bp.bid(b, bp.limits(one(b))[0], boss)
        bp.bid(d, bp.limits(one(d))[0], boss)
        days(3.1)
        bp.process(rng)
        check(sorted((one(b)["status"], one(d)["status"])) == ["lost", "won"] and bp.won() == 2, "never more than two projects at once")
        free = fake()
        check(not bp.bid(free, 9000, boss)[0] and "Finish one" in c.get(f"/projects/{free}").get_data(as_text=True), "with two running, there's no bidding")
        db.ex("DELETE FROM ledger WHERE category LIKE 'project%' AND description NOT LIKE ?", (f"%: {bp.title(one(pid))}",))
        post(f"/projects/{pid}/back")
        check(round(db.val("SELECT SUM(amount) FROM ledger WHERE category='project pay'"), 2) == 0 and db.val("SELECT COUNT(*) FROM ledger WHERE category='project pay'") == 2, "given back, the 10% goes back too")
        check(one(pid)["status"] == "returned" and not bp.give_back(pid, boss)[0] and bp.bid(free, 9000, boss)[0], "one given back makes room, and only once")
        for _ in range(6):
            days(1)
            bp.process(rng)
        check(db.val("SELECT COUNT(*) FROM big_projects WHERE status='open'") == 3, "new projects come up again, three at most")

        print("The loads of a won project")
        db.ex("UPDATE big_projects SET status='returned' WHERE status IN ('open','won')")
        db.ex("UPDATE contracts SET status='cancelled'")
        db.set_setting("bigprojects_day", str(cm.state()["day"]))
        hauling(c, post, boss, rng, folder)
    finally:
        try:
            db.conn().close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
