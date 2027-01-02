"""Buying another player's company (2.2.14): two throw-away companies and a throw-away licence server on this PC.

    python tests/buyout_test.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from e2e_test import start_licence_server  # noqa: E402
from fmpro import create_app, db, economy, online_id  # noqa: E402
from fmpro import buyout, buyout_merge as bm, cargomarket, shares  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def open_company(folder):
    db.close_all()
    app = create_app(folder, start_telemetry=False, check_licence=False)
    app.testing = True
    app.config["SAVE_DIRS"] = [os.path.join(folder, "no saves")]           # never the real game saves of the PC the tests run on
    return app


def client(app):
    c = app.test_client()

    def post(url, data=None):
        with c.session_transaction() as s:
            tok = s.get("csrf")
        if not tok:
            c.get("/login")
            with c.session_transaction() as s:
                tok = s.get("csrf")
        return c.post(url, data=dict(data or {}, csrf=tok))
    return c, post


def setup(app, name, tag):
    c, post = client(app)
    c.get("/agree")
    post("/agree", {"agree": "1"})
    c.get("/setup")
    r = post("/setup", {"company_name": name, "company_tag": tag, "username": "boss", "display_name": f"{tag} Boss",
                        "password": "secret12", "password2": "secret12", "units": "imperial", "currency": "$",
                        "default_game": "ats", "starting_balance": "300000"})
    assert r.status_code == 302 and db.setting("initialized") == "1", f"setup {name}"
    for k in ("weather_on", "market_on"):
        db.set_setting(k, "0")
    return c, post


def main():
    buyout._bg = lambda fn, args: fn(*args)       # run the work at once, so the test sees each step finish
    srv, lic_folder = start_licence_server()
    fa, fb = tempfile.mkdtemp(prefix="fmp-buyer-"), tempfile.mkdtemp(prefix="fmp-seller-")
    try:
        print("Table map")
        conn_ = sqlite3.connect(":memory:")
        conn_.executescript(db.SCHEMA)
        check(not bm.unmapped(conn_), f"every table is merged or skipped on purpose ({bm.unmapped(conn_)})")

        print("Sealing")
        priv, pub = bm.new_keypair()
        blob = bm.seal(b"company bytes" * 100, pub, "a" * 24)
        check(blob.startswith(bm.MAGIC) and b"company bytes" not in blob, "the package is sealed (the server can't read it)")
        check(bm.unseal(blob, priv, "a" * 24) == b"company bytes" * 100, "the buyer's key opens it")
        for bad, why in ((lambda: bm.unseal(blob, bm.new_keypair()[0], "a" * 24), "another key"),
                         (lambda: bm.unseal(blob, priv, "b" * 24), "another offer"),
                         (lambda: bm.unseal(blob[:-1] + bytes([blob[-1] ^ 1]), priv, "a" * 24), "a changed byte")):
            try:
                bad()
                check(False, f"{why} can't open it")
            except Exception:
                check(True, f"{why} can't open it")

        print("Seller lists its company")
        sapp = open_company(fb)
        sc, spost = setup(sapp, "Blue Ridge Haulers", "BRH")
        now = __import__("time").time()
        drv = db.insert("users", username="sam", display_name="Sam", password_hash="x", role="dispatcher",
                        created_at=now)
        for i in range(3):
            db.insert("trucks", brand="Kenworth", model="W900", plate=f"BR{i}", purchase_price=150000,
                      assigned_user_id=drv if i == 0 else None, created_at=now)
        check(not bm.unmapped(), f"and every table a running company has, not just the first ones ({bm.unmapped()})")
        tr0 = db.val("SELECT id FROM trucks WHERE plate='BR0'")
        jb0 = db.insert("jobs", user_id=drv, truck_id=tr0, game="ats", status="delivered", started_at=now, finished_at=now)
        db.insert("job_emissions", job_id=jb0, user_id=drv, truck_id=tr0, game="ats", litres=100, co2_kg=268, created_at=now)
        db.insert("truck_permits", truck_id=tr0, kind="registration", cost=1500, starts=now, expires=now + 9e6, created_by=drv, created_at=now)
        tl0 = db.insert("trailers", name="Flatbed", plate="BRT", owned=1, created_at=now)
        db.insert("trailer_permits", trailer_id=tl0, kind="registration", cost=300, starts=now, expires=now + 9e6, created_by=drv, created_at=now)
        db.insert("maint_plans", scope="trucks", job_type="service", kind="BR service", interval_days=30, active=1, created_at=now)
        db.insert("maint_plans", scope="trailer", trailer_id=tl0, job_type="wash", kind="BR wash", interval_days=30, active=1, created_at=now)
        db.update("users", drv, career_step=4); db.update("trucks", tr0, career_step=3)
        db.ex("UPDATE career_ranks SET name='BR rank' WHERE step=1")
        db.insert("career_moves", user_id=drv, from_name="A", to_name="BR rank", by_id=drv, created_at=now)
        seller_cid = online_id.identity()["company_id"]
        check(sc.get("/buyout").status_code == 200, "the buyout page opens")
        spost("/settings", {"buyout_open": "1"})
        db.set_setting("buyout_open", "1")
        check(buyout.sync() is None, "the sync sends the listing")
        # cargo in storage: 100 t of flour (2 units) bought 5 days ago and 30 t of meat 41 days ago, and it's market day 25 there
        cargomarket.process()
        less = bm.valuation()
        book0 = shares.book_value()
        db.ex("UPDATE cargo_market SET minute=25*1440+30, rent_day=25 WHERE id=1")
        pl = db.insert("cargo_storage", game="ats", city_id="denver", city="Denver", region="Colorado", company="Venture", dry=3, cold=0)
        pc = db.insert("cargo_storage", game="ats", city_id="reno", city="Reno", region="Nevada", company="", dry=0, cold=1, fuel=1, fuel_company="Vortex")
        db.insert("cargo_storage", game="ats", city_id="omaha", city="Omaha", region="Nebraska", company="Enterpriser", dry=2, cold=0)
        db.insert("cargo_lots", place=pl, good="flour", tons=100, price=300, since=now - 5 * 86400, created_at=now)
        db.insert("cargo_lots", place=pc, good="crude", tons=10, price=500, since=now - 5 * 86400, created_at=now)
        db.insert("cargo_lots", place=pc, good="meat", tons=30, price=3000, since=now - 41 * 86400, created_at=now)
        db.insert("cargo_orders", good="tires", tons=15, price=2000, since=now, game="ats", city_id="reno", city="Reno", place=pl, created_at=now)
        db.insert("cargo_orders", good="steel", tons=5, price=1500, since=now, game="ats", city_id="denver", city="Denver", place=pl, created_at=now, sale=1, to_id="reno", to_city="Reno")
        db.insert("contracts", title="Crew run", destination_city="Denver", status="assigned", crew_id=3, crew_at=now, created_at=now)
        k = db.insert("contracts", title="Our tires", destination_city="Denver", status="open", created_at=now)
        db.ex("INSERT INTO cargo_loads(contract_id, order_id) SELECT ?, MAX(id) FROM cargo_orders", (k,))
        cargo, theirs = cargomarket.stock_value(), {r["good"]: cargomarket.worth(r, cargomarket.state()) for r in db.q("SELECT * FROM cargo_lots")}
        check(cargo > 50_000 and bm.valuation()["cargo"] == cargo and less["cargo"] == 0, f"cargo in storage has its own line in the valuation ({cargo:,.0f})")
        check(abs(bm.valuation()["price"] - less["price"] - cargo) <= 100, "and counts in the price")
        check(abs(shares.book_value() - book0 - cargo) < 0.02, "and in the book value the share price comes from")
        db.insert("industry_sites", kind="grain", good="wheat", game="ats", city_id="denver", city="Denver", region="Colorado", paid=200_000, day=25, created_at=now)
        db.ex("UPDATE cargo_storage SET silo_company='Grain Co' WHERE city_id='denver'")
        db.insert("cargo_lots", place=pl, good="wheat", tons=50, price=0, since=now, created_at=now)
        check(bm.valuation()["sites"] == 140_000, "its own sites have a line too, at what they sell for")
        db.ex("UPDATE industry_sites SET size=1, cond=.4, broken=1")
        yard = db.insert("cargo_storage", game="ats", city_id="elko", city="Elko", silo_company="Mill Co", silo=1)
        db.insert("cargo_orders", good="rye", tons=12, price=0, since=now, game="ats", city_id="denver", city="Denver", place=yard, from_place=pl, created_at=now)
        check(buyout.sync() is None, "the listing goes out again with it")
        price = bm.valuation()["price"]
        row = srv.store.db.execute("SELECT price FROM buyout_listing WHERE cid=?", (seller_cid,)).fetchone()
        check(row and abs(row["price"] - price) < 1, f"the server lists it at its value ({price:,.0f})")

        print("Buyer offers")
        bapp = open_company(fa)
        bc, bpost = setup(bapp, "Crimson Line Freight", "CLF")
        economy.post("capital", 5_000_000, "test money")
        bal0 = economy.balance()
        r = bpost("/buyout/lookup", {"target": "FMC-nope"})
        check(r.status_code == 302, "a malformed company ID is refused")
        r = bpost("/buyout/lookup", {"target": seller_cid.lower()})
        page = r.get_data(as_text=True)
        check(r.status_code == 200 and "Blue Ridge Haulers" in page and "Offer" in page, "the lookup shows the company and price")
        check("cargo in storage" in page, "and what its cargo is worth")
        r = bpost("/buyout/offer", {"target": seller_cid, "price": str(price)})
        mine = buyout.mine()
        check(r.status_code == 302 and len(mine) == 1 and mine[0]["status"] == "open", "the offer is made")
        oid = mine[0]["id"]
        check(len(db.setting(f"buyout_priv_{oid}", "")) == 64, "the buyer keeps its private key")
        r = bpost("/buyout/offer", {"target": seller_cid, "price": str(price)})
        check(len(buyout.mine()) == 1, "a second offer for the same company is refused")
        own = online_id.identity()["company_id"]
        bpost("/buyout/offer", {"target": own, "price": "1"})
        check(len(buyout.mine()) == 1, "a company can't buy itself")

        print("Seller answers")
        sapp = open_company(fb)
        sc, spost = client(sapp)
        spost("/login", {"username": "boss", "password": "secret12"})
        buyout.sync()
        inbox = buyout.inbox()
        check(len(inbox) == 1 and inbox[0]["buyer_name"] == "Crimson Line Freight", "the offer reaches the seller")
        check(any("offers" in n["text"] for n in db.q("SELECT text FROM notifications")), "the Owner is told")
        sc2, spost2 = client(sapp)
        spost2("/login", {"username": "sam", "password": "nope"})
        spost("/buyout/%s/answer" % oid, {"accept": "1", "confirm": "Wrong Name"})
        check(buyout.state() == "", "accepting needs the company name typed")
        before_settings = db.setting("company_tag")
        spost("/buyout/%s/answer" % oid, {"accept": "1", "confirm": "blue ridge haulers"})
        check(buyout.state() == "pending", "accepted: the sale is pending")
        st = srv.store.db.execute("SELECT status FROM buyout_offers WHERE id=?", (oid,)).fetchone()["status"]
        check(st == "ready", f"the sealed company is on the server ({st})")
        pkg = srv.store.db.execute("SELECT blob FROM buyout_packages WHERE offer_id=?", (oid,)).fetchone()["blob"]
        check(b"Blue Ridge" not in bytes(pkg) and b"SQLite format" not in bytes(pkg), "the server holds it sealed")
        r = spost("/settings", {"company_tag": "ZZZ"})
        check(r.status_code == 302 and db.setting("company_tag") == before_settings, "a pending sale locks the company")
        check(sc.get("/buyout").status_code == 200 and "Sale pending" in sc.get("/").get_data(as_text=True)
              or "sale of this company is pending" in sc.get("/").get_data(as_text=True), "and says so on every page")

        print("Buyer receives it")
        bapp = open_company(fa)
        users0 = db.val("SELECT COUNT(*) FROM users")
        trucks0 = db.val("SELECT COUNT(*) FROM trucks")
        db.ex("UPDATE cargo_market SET minute=3*1440, rent_day=3 WHERE id=1")
        db.insert("cargo_storage", game="ets2", city_id="lyon", city="Lyon", region="France", company="Posped", dry=1, cold=0)
        pl = db.insert("cargo_storage", game="ats", city_id="denver", city="Denver", region="Colorado", company="Venture", dry=1, cold=0)
        db.insert("cargo_lots", place=pl, good="lumber", tons=50, price=600, since=now, created_at=now)
        buyout.sync()
        check(abs(economy.balance() - (bal0 - price)) < 0.01, f"the price is paid once ({bal0:,.0f} -> {economy.balance():,.0f})")
        check(db.val("SELECT COUNT(*) FROM users") == users0 + 2, "its members join")
        got = {r["good"]: r for r in db.q("SELECT * FROM cargo_lots")}
        rye = got.pop("rye")
        check(rye["tons"] == 12 and db.val("SELECT city FROM cargo_storage WHERE id=?", (rye["place"],)) == "Denver", "a supply run's load is still where it came from")
        wheat, site = got.pop("wheat"), db.one("SELECT * FROM industry_sites")
        check((site["size"], site["cond"], site["broken"]) == (1, .4, 1), "its farm comes with its upgrades, and as it was")
        check(site and (site["kind"], site["paid"], site["day"]) == ("grain", 140_000, 3), "its grain farm joins, on the buyer's own clock")
        check(wheat["tons"] == 50 and wheat["price"] > 0 and db.val("SELECT silo FROM cargo_storage WHERE city_id='denver'") == 0, "what's in its yard comes along without renting storage")
        check({k: v["tons"] for k, v in got.items()} == {"lumber": 50, "flour": 100, "meat": 30, "tires": 15, "crude": 10, "steel": 5} and got["lumber"]["price"] == 600, "its cargo joins the buyer's own in storage")
        check(db.one("SELECT crew_id, status FROM contracts WHERE title='Crew run'") == {"crew_id": None, "status": "open"}, "a contract its crew had is open to everyone")
        check(got["tires"]["place"] == got["flour"]["place"] and not db.one("SELECT 1 FROM cargo_orders") and db.val("SELECT status FROM contracts WHERE title='Our tires'") == "cancelled", "cargo it still had to haul is in storage, its load called off")
        check(all(abs(got[k]["price"] - theirs[k]) < 0.01 for k in theirs), "at what the buyer paid for it")
        check(cargomarket.age(got["flour"]) == 5 and cargomarket.age(got["meat"]) == 41, "as old as it was")
        st = {p["city"]: p for p in cargomarket.places()}
        check({k: (p["dry"], p["cold"]) for k, p in st.items()} == {"Denver": (3, 0), "Lyon": (1, 0), "Reno": (0, 1)}, "in the cities it was in, with just enough storage rented for all of it")
        check(got["flour"]["place"] == got["lumber"]["place"] == st["Denver"]["id"] and got["meat"]["place"] == st["Reno"]["id"], "each lot in its own city")
        check((st["Reno"]["fuel"], st["Reno"]["fuel_company"], st["Denver"]["fuel"]) == (1, "Vortex", 0) and got["crude"]["place"] == st["Reno"]["id"], "its tanks too, with the company that rents them out")
        check(any(f"{222000 / 0.45359237:,.0f} lb" in n["text"] and "Industries page" in n["text"] for n in db.q("SELECT text FROM notifications")), "and the buyer is told")
        check(db.val("SELECT COUNT(*) FROM trucks") == trucks0 + 3, "its trucks join")
        boss2 = db.one("SELECT * FROM users WHERE username='boss-2'")
        check(boss2 and boss2["role"] == "driver", "its Owner arrives as a driver, renamed past the clash")
        sam = db.one("SELECT * FROM users WHERE username='sam'")
        check(sam and sam["role"] == "driver", "its managers arrive as drivers")
        t = db.one("SELECT * FROM trucks WHERE plate='BR0'")
        check(t and t["assigned_user_id"] == sam["id"], "links between rows follow the new ids")
        reg = db.one("SELECT * FROM truck_permits WHERE truck_id=?", (t["id"],))
        check(reg and reg["created_by"] == sam["id"], "a bought truck keeps its registration")
        check(sam["career_step"] == 1 and t["career_step"] == 0 and not db.val("SELECT 1 FROM career_ranks WHERE name='BR rank'")
              and db.val("SELECT user_id FROM career_moves WHERE to_name='BR rank'") == sam["id"],
              "its drivers start on the buyer's own career ladder, with their history")
        _mp = {r["kind"]: r for r in db.q("SELECT p.*, v.plate FROM maint_plans p LEFT JOIN trailers v ON v.id=p.trailer_id")}
        check(set(_mp) == {"BR service", "BR wash"} and not any(r["active"] for r in _mp.values()) and _mp["BR wash"]["plate"] == "BRT",
              "its maintenance plans came along paused, on the right trailer")
        check(db.val("SELECT p.created_by FROM trailer_permits p JOIN trailers v ON v.id=p.trailer_id WHERE v.plate='BRT'") == sam["id"],
              "and so does a bought trailer")
        em = db.one("SELECT * FROM job_emissions WHERE truck_id=?", (t["id"],))
        check(em and em["user_id"] == sam["id"] and db.val("SELECT user_id FROM jobs WHERE id=?", (em["job_id"],)) == sam["id"],
              "and its loads keep their CO2 records")
        check(db.val("PRAGMA foreign_key_check") is None, "no broken links")
        check(not db.setting(f"buyout_priv_{oid}"), "the private key is thrown away")
        check(os.path.isdir(os.path.join(fa, "data", "acquired")) or
              os.path.isdir(os.path.join(os.path.dirname(db.DB_PATH), "acquired")), "the bought database is kept for reference")
        st = srv.store.db.execute("SELECT status FROM buyout_offers WHERE id=?", (oid,)).fetchone()["status"]
        check(st == "done", "the server hears it's done")
        check(srv.store.db.execute("SELECT 1 FROM buyout_packages WHERE offer_id=?", (oid,)).fetchone() is None,
              "the server deletes the package")
        sold = srv.store.db.execute("SELECT sold FROM companies WHERE cid=?", (seller_cid,)).fetchone()
        check(sold and sold["sold"], "the server marks the seller sold (hidden from the Finder)")
        bal1 = economy.balance()
        buyout.sync()
        check(abs(economy.balance() - bal1) < 0.01, "a second sync doesn't pay again")

        print("Seller is closed")
        sapp = open_company(fb)
        buyout.sync()
        check(buyout.state() == "sold", "the seller's copy knows it was sold")
        check(db.val("SELECT COUNT(*) FROM ledger WHERE amount=?", (round(price, 2),)) == 1, "the sale is booked once")
        buyout.sync()
        check(db.val("SELECT COUNT(*) FROM ledger WHERE amount=?", (round(price, 2),)) == 1, "and only once")
        sc, spost = client(sapp)
        spost("/login", {"username": "boss", "password": "secret12"})
        check(sc.get("/").status_code == 200, "the Owner can still sign in")
        r = spost("/settings", {"company_tag": "ZZZ"})
        check(db.setting("company_tag") != "ZZZ", "the sold company stays read-only")
        check(spost("/system/backup").status_code in (200, 302) and buyout.state() == "sold", "backups still work")

        print("A failed purchase charges nothing")
        bapp = open_company(fa)
        bal = economy.balance()
        n = db.val("SELECT COUNT(*) FROM users")
        junk = os.path.join(fa, "junk.db")
        with open(junk, "wb") as fh:
            fh.write(b"not a database" * 100)
        try:
            bm.merge(junk, 1000, "Junk")
            check(False, "a damaged company is refused")
        except Exception:
            check(True, "a damaged company is refused")
        good = os.path.join(fa, "copy.db")
        with open(good, "wb") as fh:
            fh.write(bm.snapshot())
        try:
            bm.merge(good, bal + 1_000_000, "Too dear")
            check(False, "a company the account can't cover is refused")
        except Exception:
            check(True, "a company the account can't cover is refused")
        check(abs(economy.balance() - bal) < 0.01 and db.val("SELECT COUNT(*) FROM users") == n,
              "nothing changed after either failure")
    finally:
        db.close_all()
        shutil.rmtree(fa, ignore_errors=True)
        shutil.rmtree(fb, ignore_errors=True)
        srv.store.db.close()
        shutil.rmtree(lic_folder, ignore_errors=True)
    print()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
