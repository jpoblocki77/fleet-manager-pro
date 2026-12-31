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
    for t in ("big_project_lines", "big_project_bids"):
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
        check(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger") == cash, "no money moves yet")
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
        post(f"/projects/{pid}/back")
        check(one(pid)["status"] == "returned" and not bp.give_back(pid, boss)[0] and bp.bid(free, 9000, boss)[0], "one given back makes room, and only once")
        for _ in range(6):
            days(1)
            bp.process(rng)
        check(db.val("SELECT COUNT(*) FROM big_projects WHERE status='open'") == 3, "new projects come up again, three at most")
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
