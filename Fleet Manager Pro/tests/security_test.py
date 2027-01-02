"""Security tests for Fleet Manager Pro. Throw-away data and licence server; never touches ./data.

    python tests/security_test.py
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from e2e_test import start_licence_server  # noqa: E402
from fmpro import create_app, db  # noqa: E402
from fmpro.auth import create_user  # noqa: E402
from fmpro.telemetry.service import HUB  # noqa: E402

FAILS = []
XSS = '<script>alert(1)</script>'


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Browser:
    """A test client that behaves like one browser (own cookies, CSRF token from the session)."""

    def __init__(self, app):
        self.c = app.test_client()

    def token(self):
        with self.c.session_transaction() as s:
            return s.get("csrf")

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, data=None, **kw):
        d = dict(data or {})
        d["csrf"] = self.token()
        return self.c.post(url, data=d, **kw)

    def login(self, name, pw):
        self.c.get("/login")
        r = self.post("/login", {"username": name, "password": pw})
        self.c.get("/")
        return r


def main():
    srv, lic_folder = start_licence_server()
    tmp = tempfile.mkdtemp(prefix="fmp-sec-")
    app = create_app(tmp, start_telemetry=False, check_licence=False)
    app.testing = True

    anon = Browser(app)
    print("Closed until the licence agreement is accepted (no licence key)")
    check(anon.get("/").headers.get("Location", "").endswith("/agree"), "pages redirect to the licence agreement")
    check(anon.get("/activate").headers.get("Location", "").endswith("/agree"), "the old /activate address goes there too")
    check(anon.get("/api/live").status_code == 403, "the API is refused until then")
    check(anon.c.post("/api/agent/frame", json={"frame": None}, headers={"X-Agent-Token": "x"}).status_code == 403,
          "and the agent endpoint")
    check(b"Agree and continue" in anon.get("/agree").data and anon.get("/licence-agreement").status_code == 200,
          "the agreement screen and the agreement itself can be read")
    anon.c.post("/agree", data={"agree": "1"})
    check(not db.setting("eula_accepted"), "accepting needs the page's security token")
    anon.post("/agree", {})
    check(not db.setting("eula_accepted"), "and the tick box")
    anon.post("/agree", {"agree": "1"})
    check(db.setting("eula_accepted"), "accepted for the rest of the tests")
    check(not os.path.exists(os.path.join(tmp, "licence.json")), "no licence file is made or needed")

    anon.get("/setup")
    anon.post("/setup", {"company_name": "SecCo", "username": "boss", "password": "ownerpw1", "password2": "ownerpw1"})
    boss_id = db.val("SELECT id FROM users WHERE username='boss'")
    mgr_id = create_user("mgr", "Manager", "managerpw1", role="admin")
    drv_id = create_user("drv", "Driver", "driverpw1", role="driver")
    boss, mgr, drv = Browser(app), Browser(app), Browser(app)
    boss.login("boss", "ownerpw1"), mgr.login("mgr", "managerpw1"), drv.login("drv", "driverpw1")
    anon = Browser(app)

    print("Unauthenticated access")
    public = {"/login", "/apply", "/agree", "/activate", "/setup", "/overlay", "/licence-agreement", "/forgot", "/forgot/usernames",
              # the phone app: browsers fetch the manifest without the sign-in cookie; the worker and no-connection page hold no data
              "/manifest.webmanifest", "/sw.js", "/offline"}
    gets = sorted({str(r) for r in app.url_map.iter_rules() if "GET" in r.methods and "<" not in str(r)
                   and not str(r).startswith("/static")})
    leaks = []
    for url in gets:
        r = anon.get(url)
        ok = r.status_code in (401, 403) or (url in ("/relay/hello", "/relay/linked", "/relay/linked/ack", "/relay/linked/state", "/relay/copy") and r.status_code == 404) or (r.status_code == 302 and ("/login" in r.headers["Location"] or url in public))
        if url in public and r.status_code == 200:
            ok = True
        if not ok:
            leaks.append(f"{url}->{r.status_code}")
    check(not leaks, f"all {len(gets)} pages/APIs need a login ({leaks or 'none leak'})")
    for url in ("/jobs/1", "/drivers/1", "/fleet/truck/1", "/events/1", "/fleet/lease/1", "/reports/2026-01/statement"):
        check(anon.get(url).status_code == 302, f"anonymous {url} redirected to login")
    posts = sorted({str(r) for r in app.url_map.iter_rules() if "POST" in r.methods and "<" not in str(r)})
    open_posts = []
    for url in posts:
        if url in ("/login", "/apply", "/setup", "/setup/restore", "/setup/import-copy", "/agree", "/activate", "/api/agent/frame", "/logout", "/forgot",
                   "/forgot/this-pc", "/account/language"):         # the language box on the sign-in page: checked below
            continue
        anon.get("/login")
        r = anon.post(url, {})
        if url in ("/relay/linked", "/relay/linked/ack", "/relay/ask") and r.status_code == 404:      # answered inside a join-code link only
            continue
        if not (r.status_code in (401, 403) or (r.status_code == 302 and "/login" in r.headers.get("Location", ""))):
            open_posts.append(f"{url}->{r.status_code}")
    check(not open_posts, f"all {len(posts)} form actions need a login ({open_posts or 'none open'})")
    langs = db.q("SELECT id, lang FROM users ORDER BY id")
    r = anon.post("/account/language", {"lang": "de", "next": "https://evil.example/"})
    check(r.status_code == 302 and "evil.example" not in r.headers["Location"], "the sign-in page's language box never sends anyone to another site")
    check(db.q("SELECT id, lang FROM users ORDER BY id") == langs and anon.post("/account/language", {"lang": "../x"}).status_code == 400,
          "and signed out it changes no member's language, and takes only the languages there are")
    anon.post("/account/language", {"lang": "en"})
    # Restore a move file is on the first screen (no one exists yet to sign in), so it must refuse once a company exists
    import io
    import zipfile
    users_before = db.val("SELECT COUNT(*) FROM users")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z_:
        z_.writestr("move.json", json.dumps({"kind": "Fleet Manager Pro move"}))
        z_.writestr("fleet.db", b"not a database")
    anon.get("/login")
    r = anon.c.post("/setup/restore", data={"csrf": anon.token(), "move": (io.BytesIO(buf.getvalue()), "move.zip")},
                    content_type="multipart/form-data")
    check(r.status_code == 302 and "/setup" not in r.headers.get("Location", "") and db.setting("initialized") == "1"
          and db.setting("company_name") == "SecCo" and db.val("SELECT COUNT(*) FROM users") == users_before,
          "Restore a move file refuses to run over an existing company (no sign-in needed, nothing changes)")
    anon.get("/login")
    r = anon.c.post("/setup/import-copy", data={"csrf": anon.token(), "copy": "0"})
    check(r.status_code == 302 and "/setup" not in r.headers.get("Location", "") and db.setting("company_name") == "SecCo"
          and db.val("SELECT COUNT(*) FROM users") == users_before,
          "Bring in another copy's company refuses to run over an existing company (nothing changes)")

    print("Translations: hostile text can't slow pages down")
    from fmpro import i18n
    i18n.tr("warm up", "de")
    slowest = 0.0
    for text in ("loads · " * 700, "{0} " * 1500, ("1 matched to your save game: " + "$" * 50 + " (bank $") * 40,
                 "No driver called “" + "“x" * 3000, "a" * 20000):
        for lang in ("de", "pl", "es", "fr"):
            t0 = time.perf_counter()
            i18n.tr(text, lang)
            slowest = max(slowest, time.perf_counter() - t0)
    check(slowest < 0.1, f"translating long text built to look like a sentence stays fast ({slowest * 1000:.1f} ms)")

    print("Signing in with the name the app shows")
    who = db.one("SELECT * FROM users WHERE username='drv'")
    db.ex("DELETE FROM login_failures")
    db.update("users", who["id"], display_name="Minister Of Wolves")

    def signs_in(name, pw="driverpw1"):
        p = Browser(app)
        p.get("/login")
        r_ = p.post("/login", {"username": name, "password": pw})
        return r_.status_code == 302 and "/login" not in r_.headers["Location"]
    check(all(signs_in(n) for n in ("drv", "DRV", "Minister Of Wolves", "ministerofwolves", " minister  of wolves ")), "a member gets in with their username or the name the app shows, capitals and spaces aside")
    check(not signs_in("Minister Of Wolves", "wrong") and not signs_in("Minister") and not signs_in("") and not signs_in("   "), "but not with a wrong password, half a name or none")
    other = db.val("SELECT id FROM users WHERE username='mgr'")
    shown = db.val("SELECT display_name FROM users WHERE id=?", (other,))
    db.update("users", other, display_name="Minister of Wolves")
    check(not signs_in("Minister Of Wolves") and signs_in("drv") and signs_in("mgr", "managerpw1"), "a name two members share fits neither of them; their usernames still work")
    db.update("users", other, display_name="drv")
    check(signs_in("drv") and not signs_in("drv", "managerpw1"), "nobody can take over a username by showing it as their name")
    db.update("users", other, display_name=shown)
    db.ex("DELETE FROM login_failures")
    for n in ("drv", "Minister Of Wolves", "MINISTEROFWOLVES", "minister of  wolves", "Drv"):
        signs_in(n, "wrong")
    check(not signs_in("M inister Of Wolves"), "typing the name another way gives no extra tries")
    db.ex("DELETE FROM login_failures")
    db.update("users", who["id"], display_name=who["display_name"])

    print("Role checks (driver must not reach manager functions)")
    drv.get("/bank")                 # opens the bank accounts (once)
    before = db.val("SELECT COUNT(*) FROM ledger"), db.val("SELECT COUNT(*) FROM users")
    admin_posts = ["/settings", "/fleet/maintenance", "/finance/entry", "/finance/loan", "/drivers/new", "/fleet/truck/save",
                   "/fleet/garage/save", "/fleet/trailer/save", "/dispatch/new", "/events/save", "/announcements",
                   "/settings/licence", "/settings/plugin-install", "/settings/webhook-test", "/jobs/1/review",
                   "/compliance/inspect", "/compliance/dvir/1/repair", "/divisions", "/recruitment/1",
                   f"/drivers/{boss_id}/edit", f"/drivers/{boss_id}/token", f"/drivers/{boss_id}/remove",
                   f"/drivers/{mgr_id}/edit", f"/drivers/{mgr_id}/remove", "/finance/loan/1/payoff",
                   "/fleet/truck/1/sell", "/events/1/manage", "/events/1/edit", "/leasing/new", "/leasing/plans/save",
                   "/leasing/plans/1/toggle", "/fleet/lease/1/end", f"/drivers/{mgr_id}/fire",
                   "/fleet/truck/1/delete", "/fleet/trailer/1/delete", "/fleet/clear-sold", "/drivers/purge-former",
                   "/settings/update", "/settings/stop", "/settings/new-company", "/settings/game-start", "/settings/autostart", "/telemetry/restart", "/savegame/company", "/savegame/driver", "/reports/post", "/reports/goals", "/settings/tray-notify", "/cdl/issue-all", f"/cdl/driver/{boss_id}",
                   "/settings/reset", "/settings/import", "/settings/history/1/undo"]
    bad = [u for u in admin_posts if drv.post(u, {"title": "x", "body": "y", "amount": "999", "plan": "standard",
                                                  "username": "evil", "password": "evilpw12", "brand": "a", "model": "b",
                                                  "city": "c", "name": "n", "destination_city": "d", "action": "delete",
                                                  "role": "owner"}).status_code not in (403, 404)]
    check(not bad, f"driver refused on {len(admin_posts)} manager actions ({bad or 'all 403'})")
    check("Bank account" not in drv.get(f"/drivers/{boss_id}").get_data(as_text=True) and "Driver accounts" not in drv.get("/bank").get_data(as_text=True),
          "a driver never sees anyone else's bank account")
    db.insert("personal_loans", user_id=boss_id, principal=500, apr=5, weeks=4, installment=126, balance=500,
              next_due=time.time() + 9e6, created_at=time.time())
    bl = db.val("SELECT id FROM personal_loans WHERE user_id=?", (boss_id,))
    drv.post(f"/bank/loan/{bl}/payoff")
    check(db.val("SELECT balance FROM personal_loans WHERE id=?", (bl,)) == 500, "a driver can't touch someone else's loan")
    db.ex("DELETE FROM personal_loans WHERE id=?", (bl,))
    for u in (f"/bank?driver={boss_id}", "/settings", "/recruitment", "/api/export/ledger.csv", "/api/telemetry/raw",
              "/reports/2026-01/statement", "/settings/export"):
        check(drv.get(u).status_code == 403, f"driver can't open {u}")
    check((db.val("SELECT COUNT(*) FROM ledger"), db.val("SELECT COUNT(*) FROM users")) == before, "nothing changed by refused requests")

    print("Kudos, Driver of the Month, referral, profit share")
    db.set_setting("profit_share_on", "1")
    db.ex("INSERT OR IGNORE INTO profit_share_runs(month, profit, pct, pool, split, status, created_at) VALUES "
          "('2024-07', 1000, 10, 100, 'loads', 'pending', ?)", (time.time(),))
    check(drv.get("/profit-share").status_code == 403, "driver can't open the profit share")
    for u in ("/profit-share/approve", "/profit-share/skip"):
        check(drv.post(u, {"month": "2024-07"}).status_code == 403, f"driver can't post {u}")
    check(db.val("SELECT status FROM profit_share_runs WHERE month='2024-07'") == "pending", "the run is untouched")
    check(boss.c.post("/profit-share/approve", data={"month": "2024-07"}).status_code in (400, 403)
          and db.val("SELECT status FROM profit_share_runs WHERE month='2024-07'") == "pending", "approving needs the form token")
    ap_ = db.insert("applications", name="Sec Ref", contact="x", status="pending", created_at=time.time())
    check(drv.post(f"/recruitment/{ap_}/referrer", {"referred_by": str(drv_id)}).status_code == 403
          and db.val("SELECT referred_by FROM applications WHERE id=?", (ap_,)) is None, "driver can't set a referrer")
    n_k = db.val("SELECT COUNT(*) FROM kudos")
    check(drv.c.post("/kudos", data={"to": str(boss_id)}).status_code in (400, 403) and db.val("SELECT COUNT(*) FROM kudos") == n_k,
          "kudos need the form token")
    check(drv.c.post("/driver-of-the-month/vote", data={"nominee": str(boss_id)}).status_code in (400, 403),
          "a vote needs the form token")
    for u in ("/kudos", "/driver-of-the-month/vote", "/profit-share/approve"):
        r_ = Browser(app).c.post(u, data={})
        check(r_.status_code in (302, 400, 401, 403), f"{u} needs a login")
    for u in ("/driver-of-the-month", "/profit-share"):
        check(Browser(app).get(u).status_code in (302, 401), f"{u} needs a login")
    db.set_setting("profit_share_on", "0")

    print("Terminals, tenders, repair shop, weather, freight market")
    tn_ = db.insert("terminals", game="ats", city="Sec City", region="", name="Sec Yard", slots=4, status="open",
                    created_at=time.time())
    td_ = db.insert("tenders", game="ats", shipper="Sec Co", from_city="A", to_city="B", km=100.0, loads=4, weeks=4,
                    est_rate=1.8, min_on_time=90, penalty=100, status="open", created_at=time.time(),
                    closes_at=time.time() + 86400)
    mc_ = db.insert("mechanics", name="Sec Mech", wage=900, hired_at=time.time())
    tk_ = db.insert("trucks", brand="Sec", model="T", plate="SEC1", status="maintenance", created_at=time.time())
    rq_ = db.insert("repair_queue", truck_id=tk_, wear_pct=5, kits=5, cost=100, status="queued", prev_status="active",
                    created_by=boss_id, created_at=time.time())
    tq_ = db.insert("terminal_requests", kind="garage", terminal_id=tn_, user_id=boss_id, created_at=time.time())
    new_posts = [("/terminals/new", {"game": "ats", "city": "Evil", "slots": "4"}),
                 (f"/terminals/{tn_}/edit", {"name": "Hacked", "slots": "5"}), (f"/terminals/{tn_}/close", {}),
                 ("/terminals/assign", {"kind": "driver", "id": str(drv_id), "terminal_id": str(tn_)}),
                 (f"/terminals/{tn_}/garage", {}), (f"/terminals/{tn_}/expand", {"add": "3"}), ("/terminals/transfer", {"truck_id": str(tk_), "terminal_id": str(tn_)}),
                 (f"/terminals/{tn_}/request", {"kind": "garage"}), (f"/terminals/requests/{tq_}/approve", {}),
                 (f"/terminals/requests/{tq_}/decline", {}),
                 (f"/tenders/{td_}/bid", {"rate": "2"}), (f"/tenders/{td_}/withdraw", {}),
                 ("/shop/hire", {"cand": "1"}), (f"/shop/mechanics/{mc_}/fire", {}), (f"/shop/mechanics/{mc_}/train", {}), ("/shop/parts", {"qty": "5"}),
                 ("/shop/send", {"truck_id": str(tk_)}), ("/shop/send", {"trailer_id": "1"}), (f"/shop/{rq_}/cancel", {}),
                 ("/dispatch/scan-mods", {})]
    led_ = db.val("SELECT COUNT(*) FROM ledger")
    bad = [u for u, d in new_posts if drv.post(u, d).status_code != 403]
    check(not bad, f"driver refused on the terminal, tender and shop actions ({bad or 'all 403'})")
    bad = [u for u, d in new_posts if boss.c.post(u, data=d).status_code not in (400, 403)]
    check(not bad, f"the terminal, tender and shop actions need the form token ({bad or 'all refused'})")
    bad = [u for u, d in new_posts if Browser(app).c.post(u, data=d).status_code not in (302, 400, 401, 403)]
    check(not bad, f"and a login ({bad or 'all refused'})")
    check(tuple(db.one("SELECT name, slots, status FROM terminals WHERE id=?", (tn_,)).values()) == ("Sec Yard", 4, "open")
          and db.val("SELECT COUNT(*) FROM terminals") == 1 and db.q("SELECT status FROM terminal_requests") == [{"status": "pending"}] and not db.val("SELECT COUNT(*) FROM tender_bids")
          and db.val("SELECT COUNT(*) FROM mechanics WHERE fired_at IS NULL") == 1
          and db.val("SELECT status FROM repair_queue WHERE id=?", (rq_,)) == "queued"
          and db.val("SELECT COUNT(*) FROM ledger") == led_ and db.val("SELECT terminal_id FROM users WHERE id=?", (drv_id,)) is None
          and not db.val("SELECT garage FROM terminals WHERE id=?", (tn_,)) and db.val("SELECT terminal_id FROM trucks WHERE id=?", (tk_,)) is None,
          "nothing changed by the refused requests")
    for u in ("/terminals", "/tenders", "/shop", "/weather", "/market"):
        check(drv.get(u).status_code == 200 and Browser(app).get(u).status_code in (302, 401), f"{u} opens for members only")
    db.ex("DELETE FROM repair_queue WHERE id=?", (rq_,))
    db.ex("DELETE FROM trucks WHERE id=?", (tk_,))

    print("Permissions grid, polls, handbook, welcome, accidents")
    check(drv.post("/roles/permissions", {"present_finance": "1", "finance_driver": "1"}).status_code == 403
          and db.setting("perm_finance", "") == "", "driver can't change the permissions grid")
    check(boss.c.post("/roles/permissions", data={"present_finance": "1", "finance_driver": "1"}).status_code in (400, 403)
          and db.setting("perm_finance", "") == "", "the grid needs the form token")
    n_p = db.val("SELECT COUNT(*) FROM polls")
    check(drv.post("/polls/new", {"question": "Q", "options": "a\nb"}).status_code == 403
          and db.val("SELECT COUNT(*) FROM polls") == n_p, "driver can't start a poll")
    pid_ = db.insert("polls", question="Sec", options='["a","b"]', created_by=boss_id, created_at=time.time(),
                     closes_at=time.time() + 9999, post_discord=0)
    for u in (f"/polls/{pid_}/close", f"/polls/{pid_}/delete"):
        check(drv.post(u).status_code == 403, f"driver can't post {u}")
    check(drv.c.post(f"/polls/{pid_}/vote", data={"option": "0"}).status_code in (400, 403)
          and not db.val("SELECT COUNT(*) FROM poll_votes WHERE poll_id=?", (pid_,)), "a vote needs the form token")
    check(drv.get("/handbook/edit").status_code == 403 and drv.post("/handbook/edit", {"body": "hacked"}).status_code == 403
          and not db.one("SELECT 1 FROM handbook_versions WHERE body='hacked'"), "driver can't write the handbook")
    check(drv.get("/welcome").status_code == 403, "driver can't open the welcome status page")
    aid_ = db.insert("accident_reports", user_id=boss_id, happened_at=time.time(), what="x", created_at=time.time())
    check(drv.post(f"/accidents/{aid_}/review", {"status": "dismissed"}).status_code == 403
          and db.val("SELECT status FROM accident_reports WHERE id=?", (aid_,)) == "open", "driver can't review accident reports")
    check(f'id="acc-{aid_}"' not in drv.get("/accidents").get_data(as_text=True), "driver can't see others' accident reports")
    check(drv.post("/roles/permissions/preset", {"role": "driver", "preset": "manager"}).status_code == 403
          and db.setting("perm_finance", "") == "", "driver can't fill a role from a preset")
    check(boss.c.post("/roles/permissions/preset", data={"role": "driver", "preset": "manager"}).status_code in (400, 403)
          and db.setting("perm_finance", "") == "", "a preset needs the form token")
    ws_ = db.setting("welcome_steps", "")
    check(drv.post("/welcome/setup", {"on_game": "1"}).status_code == 403 and db.setting("welcome_steps", "") == ws_,
          "driver can't set up the welcome checklist")
    check(boss.c.post("/welcome/setup", data={"on_game": "1"}).status_code in (400, 403)
          and db.setting("welcome_steps", "") == ws_, "the checklist setup needs the form token")
    check(drv.post("/welcome/tick/424242").status_code == 404, "ticking a step that doesn't exist is refused")
    check(drv.c.post("/welcome/tick/1", data={}).status_code in (400, 403), "ticking a step needs the form token")
    aid2_ = db.insert("accident_reports", user_id=drv_id, happened_at=time.time(), what="y", created_at=time.time())
    check(drv.post(f"/accidents/{aid2_}/review", {"status": "reviewed", "fault": "1"}).status_code == 403
          and not db.val("SELECT driver_fault FROM accident_reports WHERE id=?", (aid2_,)), "driver can't find fault on a report")
    for u in ("/polls/new", "/handbook/sign", "/accidents/new", "/roles/permissions", "/roles/permissions/preset",
              "/welcome/setup", "/welcome/tick/1"):
        check(Browser(app).c.post(u, data={}).status_code in (302, 400, 401, 403), f"{u} needs a login")
    for u in ("/polls", "/handbook", "/accidents", "/welcome"):
        check(Browser(app).get(u).status_code in (302, 401), f"{u} needs a login")

    print("Dividends, Truck Market, retirement deposit")
    n_div = db.val("SELECT COUNT(*) FROM ledger WHERE category='dividend'")
    check(drv.get("/dividends").status_code == 403 and drv.post("/dividends/pay", {"amount": "10"}).status_code == 403,
          "a driver can't open Dividends or pay one")
    check(boss.c.post("/dividends/pay", data={"amount": "10"}).status_code in (400, 403)
          and db.val("SELECT COUNT(*) FROM ledger WHERE category='dividend'") == n_div, "a dividend needs the form token")
    st_ = db.insert("trucks", brand="Sec", model="Truck", plate="SEC1", purchase_price=1000, odometer=0, status="active",
                    created_at=time.time())
    check(drv.post("/truck-market/list", {"truck": str(st_), "price": "1"}).status_code == 403
          and db.val("SELECT market_price FROM trucks WHERE id=?", (st_,)) is None, "a driver can't list a truck")
    db.ex("UPDATE trucks SET market_price=5 WHERE id=?", (st_,))
    check(drv.post(f"/truck-market/{st_}/unlist").status_code == 403, "a driver can't take a truck off the market")
    check(drv.c.post(f"/truck-market/{st_}/buy", data={}).status_code in (400, 403)
          and db.val("SELECT status FROM trucks WHERE id=?", (st_,)) == "active", "buying needs the form token")
    check(drv.c.post("/retirement/deposit", data={"amount": "1"}).status_code in (400, 403), "a deposit needs the form token")
    for u in ("/dividends/pay", "/truck-market/list", f"/truck-market/{st_}/buy", "/retirement/deposit"):
        check(Browser(app).c.post(u, data={}).status_code in (302, 400, 401, 403), f"{u} needs a login")
    for u in ("/dividends", "/truck-market"):
        check(Browser(app).get(u).status_code in (302, 401), f"{u} needs a login")
    db.ex("UPDATE trucks SET market_price=NULL WHERE id=?", (st_,))
    sl_ = db.insert("trailers", name="Sec Trailer", plate="SECT1", status="active", created_at=time.time())
    check(drv.post("/trailer-market/list", {"trailer": str(sl_), "price": "1"}).status_code == 403
          and db.val("SELECT market_price FROM trailers WHERE id=?", (sl_,)) is None, "a driver can't list a trailer")
    db.ex("UPDATE trailers SET market_price=5 WHERE id=?", (sl_,))
    check(drv.post(f"/trailer-market/{sl_}/unlist").status_code == 403, "a driver can't take a trailer off the market")
    check(drv.c.post(f"/trailer-market/{sl_}/buy", data={}).status_code in (400, 403)
          and db.val("SELECT status FROM trailers WHERE id=?", (sl_,)) == "active", "buying a trailer needs the form token")
    for u in ("/trailer-market/list", f"/trailer-market/{sl_}/buy", f"/trailer-market/{sl_}/unlist"):
        check(Browser(app).c.post(u, data={}).status_code in (302, 400, 401, 403), f"{u} needs a login")
    check(Browser(app).get("/trailer-market").status_code in (302, 401), "/trailer-market needs a login")
    db.ex("UPDATE trailers SET market_price=NULL WHERE id=?", (sl_,))

    print("Pay raises, warranties, diesel alerts, reviews")
    drv_uid = drv_id
    rate0 = db.val("SELECT pay_per_km FROM users WHERE id=?", (drv_uid,))
    check(drv.post(f"/drivers/{drv_uid}/raise", {"pct": "50"}).status_code == 403
          and drv.post(f"/drivers/{boss_id}/raise", {"pct": "50"}).status_code == 403, "a driver can't change anyone's pay")
    check(boss.c.post(f"/drivers/{drv_uid}/raise", data={"pct": "50"}).status_code in (400, 403)
          and db.val("SELECT pay_per_km FROM users WHERE id=?", (drv_uid,)) == rate0, "a raise needs the form token")
    check(boss.post(f"/drivers/{boss_id}/raise", {"pct": "50"}).status_code == 403
          and boss.post(f"/drivers/{boss_id}/review", {"safety": "5", "ontime": "5", "fuel": "5"}).status_code == 403,
          "nobody raises or reviews themself")
    check(drv.post(f"/drivers/{drv_uid}/review", {"safety": "5", "ontime": "5", "fuel": "5"}).status_code == 403
          and boss.c.post(f"/drivers/{drv_uid}/review", data={"safety": "5", "ontime": "5", "fuel": "5"}).status_code in (400, 403)
          and db.val("SELECT COUNT(*) FROM perf_reviews") == 0, "a driver can't review; a review needs the form token")
    check(drv.post(f"/fleet/truck/{st_}/warranty").status_code == 403
          and boss.c.post(f"/fleet/truck/{st_}/warranty", data={}).status_code in (400, 403)
          and db.val("SELECT COUNT(*) FROM truck_warranties") == 0, "a driver can't buy a warranty; buying needs the form token")
    check(drv.c.post("/fuel/alert", data={"game": "ats", "price": "3"}).status_code in (400, 403)
          and db.val("SELECT COUNT(*) FROM fuel_alerts") == 0, "a diesel alert needs the form token")
    for u in (f"/drivers/{drv_uid}/raise", f"/drivers/{drv_uid}/review", f"/fleet/truck/{st_}/warranty", "/fuel/alert"):
        check(Browser(app).c.post(u, data={}).status_code in (302, 400, 401, 403), f"{u} needs a login")

    print("Expense claims")
    check(drv.c.post("/expense-claims", data={"category": "meals", "amount": "5"}).status_code in (400, 403)
          and db.val("SELECT COUNT(*) FROM expense_claims") == 0, "an expense claim needs the form token")
    drv.post("/expense-claims", {"category": "meals", "amount": "5"})
    ecid = db.val("SELECT id FROM expense_claims WHERE user_id=?", (drv_uid,))
    check(ecid and drv.post(f"/expense-claims/{ecid}/approve").status_code == 403
          and drv.post(f"/expense-claims/{ecid}/reject").status_code == 403
          and db.val("SELECT status FROM expense_claims WHERE id=?", (ecid,)) == "pending", "a driver can't decide a claim")
    check(boss.c.post(f"/expense-claims/{ecid}/approve", data={}).status_code in (400, 403)
          and db.val("SELECT status FROM expense_claims WHERE id=?", (ecid,)) == "pending", "approving needs the form token")
    boss.post("/expense-claims", {"category": "tools", "amount": "9"})
    own = db.val("SELECT id FROM expense_claims WHERE user_id=?", (boss_id,))
    check(boss.post(f"/expense-claims/{own}/reject").status_code == 302
          and db.val("SELECT status FROM expense_claims WHERE id=?", (own,)) == "rejected"
          and boss.post("/expense-claims/999999/approve").status_code == 404, "the Owner may decide their own claim; an unknown one is 404")
    check("claims-pending" not in drv.get("/expense-claims").get_data(as_text=True), "a driver doesn't see the claims to decide")
    for u in ("/expense-claims", f"/expense-claims/{ecid}/approve", f"/expense-claims/{ecid}/reject"):
        check(Browser(app).c.post(u, data={}).status_code in (302, 400, 401, 403), f"{u} needs a login")
    check(Browser(app).c.get("/expense-claims").status_code in (302, 401), "the claims page needs a login")

    print("System & Backups")
    from fmpro import insights
    for u in ("/system", "/system/logs.zip"):
        check(drv.get(u).status_code == 403, f"driver can't open {u}")
    for u in ("/system/backup", "/system/auto-backup"):
        check(drv.post(u, {"on": "0"}).status_code == 403, f"driver can't post {u}")
    check(db.setting("auto_backup", "1") == "1", "driver couldn't turn automatic backups off")
    db.set_setting("auto_update", "0")
    check(drv.post("/settings/update", {"action": "auto_on"}).status_code == 403 and db.setting("auto_update") == "0",
          "driver can't turn on automatic updates")
    db.set_setting("auto_update", "1")
    check(drv.post("/settings/update", {"action": "auto_off"}).status_code == 403 and db.setting("auto_update") == "1",
          "driver can't turn off automatic updates")
    check(drv.get("/updates").status_code == 403, "driver can't open the Updates page")
    nb = len(insights.list_backups())
    boss.post("/system/backup", {})
    bk = insights.list_backups()
    check(len(bk) == nb + 1, "(owner made a backup)")
    name = bk[0]["name"]
    boss.post("/system/backup", {})
    check(len(insights.list_backups()) == nb + 1, "a second manual backup within a minute is refused (no disk filling)")
    r = boss.get("/system/logs.zip")
    check(r.status_code == 200 and r.data[:2] == b"PK", "logs download as a real zip (owner)")
    r.close()
    check(mgr.get(f"/system/backup/{name}").status_code == 403, "manager can't download a database backup")
    check(drv.get(f"/system/backup/{name}").status_code == 403, "driver can't download a database backup")
    check(mgr.post(f"/system/backup/{name}/delete").status_code == 403 and len(insights.list_backups()) == nb + 1,
          "manager can't delete a backup")
    r = boss.c.post(f"/system/backup/{name}/delete", data={})
    check(r.status_code == 400 and len(insights.list_backups()) == nb + 1, "deleting a backup needs the CSRF token")
    for evil in ("..%2Ffleet.db", "..%5Cfleet.db", "fleet.db", "secret.key", "fleet-x-20260101-000000.db%00.txt",
                 "..%2F..%2Fsecret.key"):
        check(boss.get(f"/system/backup/{evil}").status_code == 404, f"backup download refuses {evil}")
    for evil in ("../secret.key", "..\\fleet.db", "fleet.db", "C:\\Windows\\win.ini", "/etc/passwd"):
        page = boss.get("/system", query_string={"log": evil}).get_data(as_text=True)
        check("Fleet Manager" in page and "SQLite format" not in page, f"log viewer refuses {evil!r}")
    check(b"<script>alert(1)</script>" not in boss.get("/system", query_string={"q": "<script>alert(1)</script>"}).data,
          "log filter text is escaped")
    check(b"<script>alert(1)</script>" not in boss.get("/planner", query_string={"from": "<script>alert(1)</script>", "to": "x"}).data,
          "route planner escapes city names")
    mp_ = boss.get("/map", query_string={"route": "1,2;3,4", "names": "</script><script>alert(1)</script>|x"}).data
    check(b"<script>alert(1)</script>" not in mp_, "Fleet Map route names are escaped")

    print("Privilege escalation")
    drv.post(f"/drivers/{drv_id}/edit", {"display_name": "Driver", "role": "owner", "status": "active", "pay_per_km": "99"})
    d = db.one("SELECT role, pay_per_km FROM users WHERE id=?", (drv_id,))
    check(d["role"] == "driver" and d["pay_per_km"] is None, "driver can't change their own role or pay")
    mgr.post(f"/drivers/{mgr_id}/edit", {"display_name": "Manager", "role": "owner"})
    check(db.val("SELECT role FROM users WHERE id=?", (mgr_id,)) == "admin", "manager can't promote themself")
    check(mgr.post(f"/drivers/{boss_id}/edit", {"display_name": "pwned", "new_password": "hacked123"}).status_code == 403,
          "manager can't edit the owner")
    mgr.post("/drivers/new", {"username": "m2", "password": "secondpw1", "role": "admin"})
    check(db.val("SELECT role FROM users WHERE username='m2'") == "driver", "manager can't create another manager")
    mgr.post("/drivers/new", {"username": "o2", "password": "secondpw1", "role": "owner"})
    check(db.val("SELECT role FROM users WHERE username='o2'") == "driver", "nobody can create a second owner")
    tok = db.val("SELECT agent_token FROM users WHERE id=?", (boss_id,))
    check(mgr.post(f"/drivers/{boss_id}/token").status_code == 403 and
          db.val("SELECT agent_token FROM users WHERE id=?", (boss_id,)) == tok, "manager can't reset the owner's agent token")
    # the connection line (with the token) is only on the page while other PCs are let in: check it open, then closed
    drv_tok = db.val("SELECT agent_token FROM users WHERE id=?", (drv_id,))
    had_lan, had_addr = app.config.get("LAN"), db.setting("public_address", "") or ""
    app.config["LAN"] = {"scheme": "https", "port": 8760}
    db.set_setting("public_address", "vtc.example.com")
    line = b"https://vtc.example.com:8760 --token "
    check(tok.encode() not in mgr.get(f"/drivers/{boss_id}").data, "manager can't see the owner's agent token")
    check(tok.encode() not in drv.get(f"/drivers/{boss_id}").data, "driver can't see the owner's agent token")
    check(line + tok.encode() in boss.get(f"/drivers/{boss_id}").data, "owner sees their own token")
    check(line + drv_tok.encode() in mgr.get(f"/drivers/{drv_id}").data, "manager sees a driver's connection line")
    check(line + drv_tok.encode() in drv.get(f"/drivers/{drv_id}").data, "driver sees their own connection line")
    check(b"/drivers/connect" not in drv.get(f"/drivers/{drv_id}").data, "driver gets no Connect a Driver link (internet line)")
    db.set_setting("public_address", "")
    with mock.patch("fmpro.tablet.lan_addresses", return_value=["192.168.1.5"]):
        pg = drv.get(f"/drivers/{drv_id}").data
        check(b"https://192.168.1.5:8760 --token " + drv_tok.encode() in pg and b"/drivers/connect" not in pg,
              "driver gets no Connect a Driver link (home line)")
        check(b"/drivers/connect" in mgr.get(f"/drivers/{drv_id}").data, "manager gets the Connect a Driver link")
    app.config["LAN"] = None
    pg = drv.get(f"/drivers/{drv_id}").data
    check(drv_tok.encode() not in pg.replace(b"/overlay?key=" + drv_tok.encode(), b"") and b"--token" not in pg
          and b"/drivers/connect" not in pg, "closed: driver gets no line and no Connect a Driver link")
    check(b"/drivers/connect" in boss.get(f"/drivers/{drv_id}").data and drv.get("/drivers/connect").status_code == 403,
          "closed: owner gets the link, and drivers are refused at that page")
    app.config["LAN"] = had_lan
    db.set_setting("public_address", had_addr)
    check(mgr.post(f"/drivers/{boss_id}/remove").status_code == 403, "manager can't remove the owner")
    check(mgr.post(f"/drivers/{boss_id}/fire", {"confirm": "Boss"}).status_code == 403, "manager can't fire the owner")
    m3 = create_user("mgr3", "Manager Three", "managerpw3", role="admin")
    check(mgr.post(f"/drivers/{m3}/fire", {"confirm": "Manager Three"}).status_code == 403 and
          db.val("SELECT COUNT(*) FROM users WHERE id=?", (m3,)) == 1, "only the owner can fire a manager")
    check(mgr.post(f"/drivers/{mgr_id}/fire", {"confirm": "Manager"}).status_code == 403, "nobody can fire themself")
    check(mgr.post("/drivers/purge-former").status_code == 403, "only the owner can bulk-delete former members")
    fl = drv.get("/fleet").get_data(as_text=True)
    check("Trucks" in fl and 'id="maint-form"' not in fl and 'action="/fleet/maintenance"' not in fl, "drivers don't get the Record maintenance form")
    n_m = db.val("SELECT COUNT(*) FROM maintenance")
    check(drv.post("/fleet/maintenance", {"kind": "tyres", "cost": "0"}).status_code == 403 and
          db.val("SELECT COUNT(*) FROM maintenance") == n_m, "drivers can't record maintenance")
    before_p = db.setting("maint_price_tyres")
    check(drv.post("/settings", {"section": "economy", "maint_price_tyres": "0"}).status_code == 403 and
          db.setting("maint_price_tyres") == before_p, "drivers can't change maintenance prices")
    check(mgr.post("/fleet/maintenance", {"kind": "wash", "cost": "-999999"}).status_code == 302 and
          db.val("SELECT cost FROM maintenance ORDER BY id DESC LIMIT 1") == db.setting_f("maint_price_wash"),
          "a forged cost (even negative) can't change what a wash costs")
    mgr.post("/fleet/maintenance", {"kind": "repair", "cost": "-999999"})
    check(db.val("SELECT cost FROM maintenance ORDER BY id DESC LIMIT 1") >= 0, "a forged repair cost is ignored")
    before_r = db.setting("dvir_repair_per_defect")
    check(drv.post("/settings", {"section": "economy", "dvir_repair_per_defect": "0", "repair_cost_per_pct": "0"}).status_code == 403
          and db.setting("dvir_repair_per_defect") == before_r, "drivers can't change repair prices")
    check(mgr.post("/finance/loan", {"plan": "standard", "amount": "50000"}).status_code == 403, "only the owner takes loans")
    about_ = mgr.get("/settings?tab=licence").data
    check(b"Online company ID" in about_ and b"online_secret" not in about_
          and (db.setting("online_secret") or "zz-none").encode() not in about_,
          "the old Licence tab opens About, which never shows the company secret")
    check(boss.post("/settings/licence", {"action": "deactivate"}).status_code in (404, 405), "there's nothing to deactivate any more")

    print("Cross-site request forgery")
    n = db.val("SELECT COUNT(*) FROM announcements")
    check(boss.c.post("/announcements", data={"title": "x", "body": "y"}).status_code == 400, "form without a token refused")
    check(boss.c.post("/announcements", data={"title": "x", "body": "y", "csrf": "guess"}).status_code == 400, "wrong token refused")
    check(boss.c.post("/announcements", data={"title": "x", "body": "y", "csrf": drv.token()}).status_code == 400,
          "another user's token refused")
    check(db.val("SELECT COUNT(*) FROM announcements") == n, "no announcement created")
    check(boss.get("/logout").status_code == 405, "state-changing routes don't answer GET")

    print("Host header (DNS rebinding)")
    check(anon.get("/login", headers={"Host": "evil.example"}).status_code == 400, "foreign host name refused")
    check(anon.get("/login", headers={"Host": "evil.example:8760"}).status_code == 400, "foreign host name with port refused")
    for h in ("127.0.0.1:8760", "192.168.1.20:8760", "localhost", "[::1]:8760", socket.gethostname()):
        check(anon.get("/login", headers={"Host": h}).status_code == 200, f"own address {h} accepted")

    print("Open redirect")
    for nxt in ("//evil.example", "/\\evil.example", "https://evil.example", "/\tevil", "javascript:alert(1)"):
        b = Browser(app)
        b.c.get("/login")
        r = b.c.post("/login?next=" + __import__("urllib.parse").parse.quote(nxt, safe=""),
                     data={"username": "drv", "password": "driverpw1", "csrf": b.token()})
        loc = r.headers.get("Location", "")
        check(r.status_code == 302 and loc == "/", f"next={nxt!r} goes to the dashboard ({loc})")

    print("Injection")
    r = anon.c.get("/login")
    r = anon.post("/login", {"username": "' OR '1'='1' --", "password": "x"})
    check(b"Wrong username" in r.data, "SQL injection in login fails")
    for q in ("' OR 1=1 --", "%'; DROP TABLE jobs; --", '" UNION SELECT password_hash FROM users --'):
        r = boss.get("/jobs", query_string={"q": q, "driver": "1 OR 1=1", "status": "x' OR '1'='1", "page": "-5"})
        check(r.status_code == 200 and b"pbkdf2" not in r.data and b"scrypt" not in r.data, f"logbook search survives {q[:14]!r}")
    check(db.val("SELECT COUNT(*) FROM sqlite_master WHERE name='jobs'") == 1, "jobs table still exists")
    check(boss.get("/leaderboard?metric=1;DROP TABLE users&period=x&game=y").status_code == 200, "leaderboard ignores unknown metric")
    check(boss.get("/api/telemetry/raw?offset=abc&length=-9").status_code in (200, 404), "raw viewer survives bad numbers")
    check(boss.get("/static/../../data/fleet.db").status_code == 404 and boss.get("/static/..%2f..%2fdata%2ffleet.db").status_code == 404,
          "can't read the database through /static")

    print("Stored script injection (XSS)")
    a2 = Browser(app)
    a2.get("/apply")
    a2.post("/apply", {"age": "30", "name": XSS, "contact": XSS, "experience": XSS, "message": XSS, "discord": XSS})
    drv.post("/messages", {"body": XSS})
    drv.post(f"/drivers/{drv_id}/edit", {"display_name": XSS, "bio": XSS, "country": XSS, "color": '"><script>'})
    drv.post("/jobs/new", {"cargo": XSS, "source_city": XSS, "destination_city": XSS, "driven_km": "10", "revenue": "10", "notes": XSS})
    boss.post("/announcements", {"title": XSS, "body": XSS})
    boss.post("/dispatch/new", {"title": XSS, "destination_city": XSS, "notes": XSS})
    boss.post("/leasing/plans/save", {"name": XSS[:40], "weeks": "10", "allowed": "5000", "down_pct": "5", "apr": "5",
                                      "residual_pct": "50", "excess_rate": "0.2", "early_fee_pct": "20"})
    xplan = db.val("SELECT id FROM lease_plans WHERE name=?", (XSS[:40],))
    boss.post("/leasing/new", {"plan_id": str(xplan), "price": "50000", "source": "new", "brand": XSS, "model": XSS,
                               "plate": XSS, "game": "ats"})
    xlease = db.val("SELECT MAX(id) FROM leases")
    check(xplan and xlease, "lease with hostile names created for the XSS check")
    boss.post("/events/save", {"title": "Plain", "start_at": "2031-05-05T10:00"})
    xev = db.val("SELECT MAX(id) FROM events")
    boss.post(f"/events/{xev}/edit", {"title": XSS[:100], "start_at": "2031-05-05T10:00", "meetup": XSS[:100], "departure": XSS[:100],
                                      "destination": XSS[:100], "server": XSS[:64], "dlc": XSS, "description": XSS})
    check(db.val("SELECT title FROM events WHERE id=?", (xev,)) == XSS[:100], "event edited with hostile text for the XSS check")
    n_ev = db.val("SELECT title FROM events WHERE id=?", (xev,))
    check(drv.post(f"/events/{xev}/edit", {"title": "pwned", "start_at": "2031-05-05T10:00"}).status_code == 403
          and db.val("SELECT title FROM events WHERE id=?", (xev,)) == n_ev, "drivers can't edit events")
    boss.post("/events/save", {"title": "Closed", "start_at": "2031-06-06T10:00"})
    cev = db.val("SELECT MAX(id) FROM events")
    boss.post(f"/events/{cev}/manage", {"action": "cancel"})
    drv.post(f"/events/{cev}/rsvp", {"status": "going"})
    check(not db.val("SELECT 1 FROM event_rsvps WHERE event_id=?", (cev,)), "drivers can't sign up for a cancelled event by posting the form")
    check(drv.post(f"/events/{cev}/manage", {"action": "complete", "attended": str(drv_id)}).status_code == 403
          and db.val("SELECT status FROM events WHERE id=?", (cev,)) == "cancelled", "drivers can't complete events or award themselves XP")
    n_m = db.insert("notifications", user_id=mgr_id, text="mgr only", created_at=time.time())
    drv.post(f"/notifications/{n_m}/delete")
    drv.c.post(f"/notifications/{n_m}/delete", headers={"X-CSRF": drv.token()})
    drv.post("/notifications/clear")
    check(db.val("SELECT 1 FROM notifications WHERE id=?", (n_m,)) == 1, "drivers can't delete someone else's notifications")
    r_ = mgr.c.post(f"/notifications/{n_m}/delete")
    check(r_.status_code in (400, 403) and db.val("SELECT 1 FROM notifications WHERE id=?", (n_m,)) == 1,
          "deleting a notification needs the CSRF token")
    r_ = mgr.c.post("/notifications/clear", headers={"X-CSRF": "wrong"})
    check(r_.status_code in (400, 403) and db.val("SELECT 1 FROM notifications WHERE id=?", (n_m,)) == 1,
          "delete all refuses a wrong CSRF token")
    r_ = anon.c.post(f"/notifications/{n_m}/delete", data={"csrf": "x"})
    check(r_.status_code in (302, 400, 403) and db.val("SELECT 1 FROM notifications WHERE id=?", (n_m,)) == 1,
          "signed-out visitors can't delete notifications")
    r_ = anon.c.get("/company-finder")
    check(r_.status_code == 302 and "/login" in r_.headers.get("Location", ""), "the Company & City Finder needs a sign-in")
    check(mgr.c.get(f"/notifications/{n_m}/delete").status_code == 405, "deleting a notification can't be done with a link (GET)")
    db.insert("notifications", user_id=mgr_id, text=XSS, link="javascript:alert(1)", created_at=time.time())
    j_ = mgr.get("/api/notifications").get_json()
    check(any(n["text"] == XSS for n in j_["items"]), "notification text comes back as data (the dropdown escapes it)")
    jid = db.val("SELECT id FROM jobs WHERE source='manual'")
    pages = ["/leasing", f"/fleet/lease/{xlease}", "/fleet", "/", "/recruitment", "/messages", "/drivers", f"/drivers/{drv_id}", "/jobs", f"/jobs/{jid}", "/announcements",
             "/dispatch", "/company-finder", "/leaderboard?period=all", "/compliance", "/cdl", f"/cdl?driver={drv_id}", "/bank", f"/bank?driver={drv_id}", "/finance", "/settings?tab=audit",
             "/events", f"/events/{xev}", f"/events/{xev}?edit=1"]
    raw = [u for u in pages if XSS.encode() in boss.get(u).data]
    check(not raw, f"script text is escaped on {len(pages)} pages ({raw or 'none raw'})")
    check(db.val("SELECT color FROM users WHERE id=?", (drv_id,)) == "#c8102e", "invalid colour value rejected")
    cur0 = db.setting("currency", "$")
    db.set_setting("currency", "');alert(1)//")
    lp = boss.get(f"/fleet/lease/{xlease}").get_data(as_text=True) + boss.get("/leasing").get_data(as_text=True)
    db.set_setting("currency", cur0)
    check("');alert(1)" not in lp and "confirm('" not in lp, "a hostile currency symbol can't break out of the leasing page scripts")

    print("Remote agent input")
    atok = db.val("SELECT agent_token FROM users WHERE id=?", (drv_id,))
    evil = {"frame": {"values": {"sdk_active": True, "game": XSS, "game_id": 2, "gear_label": XSS, "game_clock": XSS,
                                 "truck_brand": XSS + "A" * 500, "truck_wheel_count": XSS, "plugin_revision": XSS,
                                 "speed": float("nan"), "fuel": float("inf"), "odometer": 1e300, "x": "DROP",
                                 "wheel_powered": [XSS] * 40, "license_plate": {"a": 1}, "unknown_field": XSS,
                                 "job_delivered_revenue": 10 ** 30},
                      "trailers": [{"attached": True, "wheel_count": XSS, "name": XSS, "id": 5, "wear_body": "x",
                                    "slot": XSS, "extra": XSS}] * 30,
                      "substances": [XSS, 5, None] * 30}}
    r = anon.c.post("/api/agent/frame", data=json.dumps(evil), content_type="application/json", headers={"X-Agent-Token": atok})
    check(r.status_code == 200, "malformed agent frame handled without an error")
    live = boss.get(f"/api/live?user={drv_id}")
    text = live.get_data(as_text=True)
    try:
        d = json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        strict = True
    except ValueError:
        d, strict = {}, False
    v = d.get("values", {})
    check(strict, "live API stays valid JSON (no NaN / Infinity)")
    check(v.get("game") == "ats" and v.get("gear_label") == "N" and XSS not in str(v.get("game_clock")),
          "derived text is recomputed by the server, not taken from the agent")
    check(v.get("truck_wheel_count") == 0 and v.get("plugin_revision") == 0 and v.get("speed") == 0 and v.get("fuel") == 0
          and v.get("x") == 0, "wrong-typed and non-finite numbers become 0")
    check(len(v.get("truck_brand", "")) <= 64 and "unknown_field" not in v and v.get("license_plate") == ""
          and v.get("wheel_powered") in ([], [False] * 16), "strings capped, unknown fields dropped")
    t = d.get("trailers", [])
    check(len(t) == 10 and all(isinstance(x["wheel_count"], int) and isinstance(x["slot"], int) and "extra" not in x for x in t),
          "trailers limited to 10 and typed")
    check(len(d.get("substances", [])) <= 25, "substances limited")
    check(anon.c.post("/api/agent/frame", json={"frame": {"values": {}}}, headers={"X-Agent-Token": "wrong"}).status_code == 401,
          "wrong agent token refused")
    check(anon.c.post("/api/agent/frame", data=b"x" * (3 * 1024 * 1024), content_type="application/json",
                      headers={"X-Agent-Token": atok}).status_code in (400, 413), "oversized upload refused")
    check(anon.get("/api/overlay?key=wrong").status_code == 401 and anon.get(f"/api/overlay?key={atok}").status_code == 200,
          "overlay needs a valid key")

    print("Spreadsheet formula injection")
    boss.post("/jobs/new", {"cargo": "=cmd|' /C calc'!A0", "source_city": "+SUM(1)", "destination_city": "@x",
                            "driven_km": "5", "revenue": "5"})
    csv_text = boss.get("/api/export/jobs.csv").get_data(as_text=True)
    check("'=cmd|" in csv_text and ",=cmd" not in csv_text and ",+SUM" not in csv_text and ",@x" not in csv_text,
          "formula cells are neutralised in the CSV export")
    mine = drv.get("/api/export/jobs.csv").get_data(as_text=True)
    import csv as _csv, io as _io
    rows = list(_csv.DictReader(_io.StringIO(mine)))
    check(drv.get("/api/export/jobs.csv").status_code == 200 and "=cmd" not in mine and "+SUM" not in mine
          and all(r["driver"] == db.val("SELECT display_name FROM users WHERE id=?", (drv_id,)) for r in rows),
          "a driver's CSV export holds only their own deliveries")
    check(mgr.get("/api/export/jobs.csv").get_data(as_text=True).count("=cmd") == 1, "a manager's export holds every driver")
    bj = db.val("SELECT id FROM jobs WHERE cargo LIKE '%cmd%' ORDER BY id DESC LIMIT 1")
    page = drv.get(f"/jobs/{bj}").get_data(as_text=True)
    check("only for the driver and dispatchers" in page and "Driver pay" not in page, "a driver can't see another driver's job money")
    check("Driver pay" in mgr.get(f"/jobs/{bj}").get_data(as_text=True), "a manager can")
    check("Only the driver and dispatchers see" in drv.get("/jobs").get_data(as_text=True), "the Logbook hides other drivers' money from a driver")

    print("Numbers")
    bal = db.val("SELECT SUM(amount) FROM ledger WHERE account='company'")
    for amt in ("-1000000", "nan", "inf", "1e999", "abc"):
        boss.post("/finance/entry", {"direction": "income", "amount": amt, "category": "test"})
    check(db.val("SELECT SUM(amount) FROM ledger WHERE account='company'") == bal, "negative / NaN / infinite amounts add nothing")
    boss.post("/finance/loan", {"plan": "standard", "amount": "nan"})
    boss.post("/finance/loan", {"plan": "../../etc", "amount": "50000"})
    check(db.val("SELECT COUNT(*) FROM loans") == 0, "bad loan requests refused")

    print("Private messages")
    boss.post("/messages", {"body": "secret-for-manager", "to": str(mgr_id)})
    check(b"secret-for-manager" in mgr.get(f"/messages?with={boss_id}").data, "recipient can read a private message")
    check(b"secret-for-manager" not in drv.get(f"/messages?with={boss_id}").data and
          b"secret-for-manager" not in drv.get(f"/messages?with={mgr_id}").data and
          b"secret-for-manager" not in drv.get("/messages").data, "a third driver can't read it")

    print("Sessions and passwords")
    drv2 = Browser(app)
    drv2.login("drv", "driverpw1")
    check(drv2.get("/jobs").status_code == 200, "second browser signed in")
    drv.post("/account/password", {"current": "driverpw1", "new": "newdriverpw2"})
    check(drv.get("/jobs").status_code == 200, "browser that changed the password stays signed in")
    check(drv2.get("/jobs").status_code == 302, "other browser is signed out after the password change")
    check(drv.post("/account/password", {"current": "wrong", "new": "x" * 10}).status_code == 302 and
          Browser(app).login("drv", "newdriverpw2").status_code == 302, "wrong current password can't change it")
    check(drv.post("/account/password", {"current": "newdriverpw2", "new": "123"}).status_code == 302 and
          Browser(app).login("drv", "123").status_code != 302, "short password refused")
    h = db.val("SELECT password_hash FROM users WHERE id=?", (drv_id,))
    check(h.startswith(("scrypt:", "pbkdf2:")) and "newdriverpw2" not in h, "passwords are stored hashed")
    for bad_pw, why in (("short12", "7 characters"), ("password123", "common password"), ("aaaaaaaaaa", "one repeated letter"),
                        ("boss2024", "the username plus digits")):
        boss.post("/account/password", {"current": "ownerpw1", "new": bad_pw})
        check(Browser(app).login("boss", bad_pw).status_code != 302, f"weak password refused ({why})")
    mgr.post("/drivers/new", {"username": "weak", "password": "1234567"})
    check(db.val("SELECT id FROM users WHERE username='weak'") is None, "new member with a 7-character password refused")
    db.ex("DELETE FROM login_failures")
    lock = Browser(app)
    lock.c.get("/login")
    for _ in range(5):
        lock.post("/login", {"username": "mgr", "password": "nope"})
    check(b"Too many" in lock.post("/login", {"username": "mgr", "password": "managerpw1"}).data,
          "5 wrong passwords block that PC for that account")
    other = Browser(app)
    other.c.get("/login", environ_base={"REMOTE_ADDR": "192.168.1.77"})
    r = other.post("/login", {"username": "mgr", "password": "managerpw1"}, environ_base={"REMOTE_ADDR": "192.168.1.77"})
    check(r.status_code == 302, "the real owner of the account still gets in from their own PC (no account lock-out)")
    check(lock.post("/login", {"username": "boss", "password": "nope"}).status_code == 200 and
          b"Too many" not in lock.post("/login", {"username": "boss", "password": "nope"}).data, "other accounts aren't blocked yet")
    spray = Browser(app)
    spray.c.get("/login", environ_base={"REMOTE_ADDR": "10.9.9.9"})
    for i in range(20):
        spray.post("/login", {"username": f"user{i}", "password": "guess"}, environ_base={"REMOTE_ADDR": "10.9.9.9"})
    check(b"Too many" in spray.post("/login", {"username": "boss", "password": "ownerpw1"}, environ_base={"REMOTE_ADDR": "10.9.9.9"}).data,
          "20 wrong guesses across names block that PC entirely")
    print("Password reset without email")
    import re as _re
    from fmpro.recovery import recovery_left
    CODE = _re.compile(r"\b([A-HJ-NP-Z2-9]{5}-[A-HJ-NP-Z2-9]{5})\b")
    db.ex("DELETE FROM login_failures")
    check(b'href="/forgot"' in Browser(app).get("/login").data, "the sign-in page links to the password reset")
    check(drv.post(f"/drivers/{mgr_id}/reset-code").status_code == 403, "a driver can't make a reset code")
    check(mgr.post(f"/drivers/{boss_id}/reset-code").status_code == 403 and mgr.post(f"/drivers/{mgr_id}/reset-code").status_code == 403,
          "a manager can't make one for the owner, or for themself")
    mcode = CODE.search(mgr.post(f"/drivers/{drv_id}/reset-code", follow_redirects=True).get_data(as_text=True))
    mcode = mcode and mcode.group(1)
    stored = db.val("SELECT code_hash FROM reset_codes WHERE user_id=? AND kind='manager'", (drv_id,))
    check(mcode and stored and mcode not in stored and mcode.replace("-", "") not in stored and len(stored) == 64,
          "a manager makes a one-time code for their driver; only its hash is stored")
    f = Browser(app)
    f.get("/forgot")
    r = f.post("/forgot", {"username": "mgr", "code": mcode, "password": "brandnewpw9", "password2": "brandnewpw9"})
    check(b"doesn&#39;t work" in r.data and Browser(app).login("mgr", "brandnewpw9").status_code != 302,
          "a code only works for the account it was made for")
    r = f.post("/forgot", {"username": "nobody", "code": mcode, "password": "brandnewpw9", "password2": "brandnewpw9"})
    check(b"doesn&#39;t work" in r.data, "an unknown username gets the same answer (names aren't revealed)")
    r = f.post("/forgot", {"username": "drv", "code": mcode, "password": "password123", "password2": "password123"})
    check(b"at least" in r.data and db.val("SELECT used_at FROM reset_codes WHERE user_id=? AND kind='manager'", (drv_id,)) is None,
          "a weak new password is refused and the code isn't used up")
    other_drv = Browser(app)
    other_drv.login("drv", "newdriverpw2")
    check(other_drv.get("/jobs").status_code == 200, "the driver is signed in on another browser")
    r = f.post("/forgot", {"username": "drv", "code": " " + mcode.lower().replace("-", " ") + " ", "password": "freshdriverpw3",
                           "password2": "freshdriverpw3"})
    check(r.status_code == 302 and f.get("/jobs").status_code == 200 and Browser(app).login("drv", "freshdriverpw3").status_code == 302,
          "the driver sets a new password with the code (typed loosely) and is signed in")
    check(other_drv.get("/jobs").status_code == 302 and drv.get("/jobs").status_code == 302, "every other browser is signed out by the reset")
    check(db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE '%used the reset code%'", (mgr_id,)) == 1
          and db.val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND text LIKE 'Your password was reset%'", (drv_id,)) == 1,
          "the driver and the manager who made the code are told")
    f2 = Browser(app)
    f2.get("/forgot")
    r = f2.post("/forgot", {"username": "drv", "code": mcode, "password": "anotherpw44", "password2": "anotherpw44"})
    check(b"doesn&#39;t work" in r.data, "a code works once")
    c2 = CODE.search(mgr.post(f"/drivers/{drv_id}/reset-code", follow_redirects=True).get_data(as_text=True)).group(1)
    db.ex("UPDATE reset_codes SET expires_at=? WHERE user_id=? AND kind='manager' AND used_at IS NULL", (time.time() - 1, drv_id))
    r = f2.post("/forgot", {"username": "drv", "code": c2, "password": "anotherpw44", "password2": "anotherpw44"})
    check(b"doesn&#39;t work" in r.data, "an expired manager code doesn't work")
    db.ex("DELETE FROM login_failures")
    g_ = Browser(app)
    g_.get("/forgot")
    for _ in range(5):
        g_.post("/forgot", {"username": "boss", "code": "AAAAA-AAAAA", "password": "guessedpw77", "password2": "guessedpw77"})
    check(b"Too many wrong codes" in g_.post("/forgot", {"username": "boss", "code": "AAAAA-AAAAA", "password": "guessedpw77",
                                                         "password2": "guessedpw77"}).data, "5 wrong codes block that PC for that account")
    db.ex("DELETE FROM login_failures")
    check(b'id="recovery-prompt"' in boss.get("/").data and b"Nobody outranks the Owner" in boss.get("/").data
          and b'id="recovery-prompt"' not in f.get("/").data, "the Dashboard asks the Owner (not a driver) to make recovery codes")
    check(boss.post("/account/recovery-codes/later").status_code == 302 and b'id="recovery-prompt"' not in boss.get("/").data,
          "Later hides the recovery-code reminder")
    db.ex("DELETE FROM settings WHERE key=?", (f"recovery_prompt_until_{boss_id}",))
    r = boss.post("/account/recovery-codes", {"current": "wrong"})
    check(r.status_code == 302 and not recovery_left(boss_id), "recovery codes need the current password")
    r = boss.post("/account/recovery-codes", {"current": "ownerpw1"})
    codes = CODE.findall(r.get_data(as_text=True))
    check(len(set(codes)) == 8 and r.headers.get("Cache-Control") == "no-store" and recovery_left(boss_id) == 8,
          "8 recovery codes, shown once and never cached")
    check(b'id="recovery-prompt"' not in boss.get("/").data, "the reminder goes once the codes are made")
    codes2 = CODE.findall(boss.post("/account/recovery-codes", {"current": "ownerpw1"}).get_data(as_text=True))
    f3 = Browser(app)
    f3.get("/forgot")
    r = f3.post("/forgot", {"username": "boss", "code": codes[0], "password": "ownerpw2x", "password2": "ownerpw2x"})
    check(b"doesn&#39;t work" in r.data, "making new recovery codes retires the old ones")
    r = f3.post("/forgot", {"username": "boss", "code": codes2[3], "password": "ownerpw2x", "password2": "ownerpw2x"})
    check(r.status_code == 302 and Browser(app).login("boss", "ownerpw2x").status_code == 302 and recovery_left(boss_id) == 7,
          "the owner gets back in with a recovery code (7 left)")
    rem = Browser(app)
    rem.c.get("/forgot", environ_base={"REMOTE_ADDR": "192.168.1.60"})
    check(rem.post("/forgot/this-pc", {"username": "boss"}, environ_base={"REMOTE_ADDR": "192.168.1.60"}).status_code == 403
          and b"/forgot/this-pc" not in rem.c.get("/forgot", environ_base={"REMOTE_ADDR": "192.168.1.60"}).data,
          "only the PC that runs Fleet Manager Pro can write a reset code to its data folder")
    loc = Browser(app)
    loc.get("/forgot")
    code_file = os.path.join(os.path.dirname(db.DB_PATH), "Password reset code.txt")
    r = loc.post("/forgot/this-pc", {"username": "boss"}, follow_redirects=True)
    lcode = CODE.search(open(code_file, encoding="utf-8").read()).group(1) if os.path.exists(code_file) else None
    check(lcode and lcode not in r.get_data(as_text=True) and b"its code is in" in r.data,
          "the PC's code goes to a file in the data folder, never onto the page")
    r = loc.post("/forgot/this-pc", {"username": "nobody"}, follow_redirects=True)
    check(b"its code is in" in r.data, "an unknown name gets the same answer at the PC")
    r = loc.post("/forgot", {"username": "boss", "code": lcode, "password": "ownerpw3x", "password2": "ownerpw3x"})
    check(r.status_code == 302 and not os.path.exists(code_file) and Browser(app).login("boss", "ownerpw3x").status_code == 302,
          "the owner resets the password at the PC, and the code file is deleted")
    boss.login("boss", "ownerpw3x")
    boss.post("/account/password", {"current": "ownerpw3x", "new": "ownerpw1"})
    # forgot the username too
    check(b"Forgot your username?" in Browser(app).get("/login").data, "the sign-in page helps with a forgotten username")
    ucode = CODE.search(boss.post(f"/drivers/{mgr_id}/reset-code", follow_redirects=True).get_data(as_text=True)).group(1)
    fu = Browser(app)
    fu.get("/forgot")
    r = fu.post("/forgot", {"username": "", "code": "BBBBB-BBBBB", "password": "managerpw7", "password2": "managerpw7"})
    check(b"doesn&#39;t match any account" in r.data, "a wrong code with no username matches nobody")
    r = fu.post("/forgot", {"username": "", "code": ucode, "password": "managerpw7", "password2": "managerpw7"}, follow_redirects=True)
    check(b"Your username is mgr." in r.data and Browser(app).login("mgr", "managerpw7").status_code == 302,
          "with no username, the code finds the account, sets the password and says the username")
    mgr.login("mgr", "managerpw7")
    mgr.post("/account/password", {"current": "managerpw7", "new": "managerpw1"})
    remote_ = {"REMOTE_ADDR": "192.168.1.61"}
    ru = Browser(app)
    check(ru.c.get("/forgot/usernames", environ_base=remote_).status_code == 403
          and b"/forgot/usernames" not in ru.c.get("/forgot", environ_base=remote_).data,
          "another PC can't list the usernames")
    lu = Browser(app).get("/forgot/usernames")
    check(lu.status_code == 200 and b"<b>mgr</b>" in lu.data and b"<b>boss</b>" in lu.data and b"password_hash" not in lu.data,
          "the PC that runs Fleet Manager Pro lists every member's username")
    drv.login("drv", "freshdriverpw3")
    db.ex("DELETE FROM login_failures")
    boss.post(f"/drivers/{drv_id}/fire", {"confirm": db.val("SELECT display_name FROM users WHERE id=?", (drv_id,))})
    check(not db.val("SELECT COUNT(*) FROM reset_codes WHERE user_id=?", (drv_id,)), "a fired member's reset codes go with them")
    check(drv.get("/jobs").status_code == 302, "removed member is signed out at once")
    check(anon.c.post("/api/agent/frame", json={"frame": None}, headers={"X-Agent-Token": atok}).status_code == 401,
          "removed member's agent token stops working")
    r = boss.get("/")
    cookie = r.headers.get("Set-Cookie", "") or boss.c.get("/login").headers.get("Set-Cookie", "")
    sc = [x for x in boss.login("boss", "ownerpw1").headers.getlist("Set-Cookie") if x.startswith("fmp_session=")]
    check(sc and "HttpOnly" in sc[0] and "SameSite=Lax" in sc[0], "session cookie is HttpOnly and SameSite")
    with open(os.path.join(tmp, "secret.key")) as f:
        check(len(f.read().strip()) == 64, "session signing key is random 256-bit")
    forged = Browser(app)
    forged.c.set_cookie("fmp_session", "eyJ1aWQiOjF9.forged.signature")
    check(forged.get("/jobs").status_code == 302, "forged session cookie rejected")

    print("Response headers")
    hd = boss.get("/").headers
    check(hd.get("X-Frame-Options") == "SAMEORIGIN" and hd.get("X-Content-Type-Options") == "nosniff", "framing and sniffing headers set")
    csp = hd.get("Content-Security-Policy", "")
    check("default-src 'self'" in csp and "connect-src 'self'" in csp and "form-action 'self' https://discord.com;" in csp and "object-src 'none'" in csp,
          "Content-Security-Policy limits scripts, connections and form targets to this site")
    check(b"Traceback" not in boss.get("/jobs/999999").data and boss.get("/jobs/999999").status_code == 404, "missing pages give a plain 404")

    print("Server-side file write (plugin installer)")
    fake = os.path.join(tmp, "Game")
    os.makedirs(os.path.join(fake, "bin", "win_x64"))
    r = boss.post("/settings/plugin-install", {"game_dir": fake}, environ_base={"REMOTE_ADDR": "192.168.1.50"})
    check(not os.path.exists(os.path.join(fake, "bin", "win_x64", "plugins")), "plugin install refused from another PC")
    check(boss.post("/settings/plugin-install", {"dir": r"C:\Windows\System32"}).status_code == 400, "arbitrary target folder refused")
    check(boss.post("/settings/plugin-install", {"game_dir": tmp}).status_code == 302 and
          not os.path.exists(os.path.join(tmp, "bin")), "folder that isn't a game refused")
    boss.post("/settings", {"section": "integrations", "discord_webhook": "http://127.0.0.1:22/"})
    boss.post("/settings", {"section": "integrations", "discord_webhook": "file:///etc/passwd"})
    check(db.setting("discord_webhook") == "", "webhook must be an https address")

    print("Anti-cheat holds")
    from fmpro.telemetry import reader, service
    cheat = {"sdk_active": True, "game_id": 2, "truck_id": "t", "license_plate": "CHEAT", "on_job": True, "cargo": "Gold",
             "cargo_id": "gold", "source_city": "A", "destination_city": "B", "job_income": 5000, "planned_distance_km": 900,
             "job_starting_time": 500, "game_time_abs": 500, "odometer": 1000.0, "fuel": 300.0, "fuel_capacity": 500.0}
    seq = [0]

    def cfeed(tr, vals, source="agent"):
        seq[0] += 1
        f = reader.parse(reader.pack(dict(vals, render_time=seq[0])))
        f["source"] = source
        tr.feed(f)

    tr = service.JobTracker(mgr_id)
    cfeed(tr, dict(cheat, on_job=False))
    cfeed(tr, cheat)
    cfeed(tr, dict(cheat, x=90000.0, odometer=1900.0))                      # jumps 90 km in one frame
    cfeed(tr, dict(cheat, on_job=False, job_delivered=True, job_delivered_revenue=999999, job_finished_time=520,
                   job_delivered_distance_km=900.0, x=90000.0, odometer=1900.0))
    cj = db.one("SELECT * FROM jobs WHERE cargo='Gold'")
    fl = set((cj["flags"] or "").split(","))
    check(cj["status"] == "pending_review", "faked delivery is held, not paid")
    check({"teleport", "odometer", "unobserved", "too-fast", "revenue"} <= fl, f"all five cheat checks fire ({sorted(fl)})")
    check(db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category IN ('freight','driver pay','earnings','contract bonus')", (cj["id"],), 0) == 0 and
          db.val("SELECT xp FROM users WHERE id=?", (mgr_id,)) == 0, "no money or XP until a manager approves")
    check(drv.post(f"/jobs/{cj['id']}/review", {"action": "approve"}).status_code in (302, 403) and
          db.val("SELECT status FROM jobs WHERE id=?", (cj["id"],)) == "pending_review", "a driver can't approve it")
    boss.post(f"/jobs/{cj['id']}/review", {"action": "reject"})
    check(db.val("SELECT status FROM jobs WHERE id=?", (cj["id"],)) == "rejected" and
          db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category IN ('freight','driver pay','earnings','contract bonus')", (cj["id"],), 0) == 0,
          "manager rejects it; nothing is ever paid")
    import threading as _th
    from fmpro import economy as _eco
    row = {k: v for k, v in cj.items() if k != "id"}
    row.update(status="pending_review", cargo="Twice")
    jt = db.insert("jobs", **row)
    _settle = _eco.settle_job
    def _slow(jid):                    # widen the gap a second click would fall into
        time.sleep(0.3)
        _settle(jid)
    _eco.settle_job = _slow
    try:
        ts = [_th.Thread(target=b.post, args=(f"/jobs/{jt}/review", {"action": "approve"})) for b in (boss, mgr)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        _eco.settle_job = _settle
    check(db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (jt,), 0) == 1,
          "approving the same job twice at once pays it once")
    db.set_setting("agent_jobs_need_approval", "1")
    class _Clock:                      # one second per frame, so the short drive counts as observed
        t = time.time()

        def time(self):
            return self.t
    clk = _Clock()
    service.time = clk
    honest = dict(cheat, cargo="Milk", cargo_id="milk", planned_distance_km=1, job_starting_time=900, license_plate="OK")
    tr2 = service.JobTracker(mgr_id)
    cfeed(tr2, dict(honest, on_job=False))
    for i in range(12):
        clk.t += 1
        cfeed(tr2, dict(honest, speed=25.0, x=i * 30.0, odometer=1000.0 + i * 0.1))
    cfeed(tr2, dict(honest, on_job=False, job_delivered=True, job_delivered_revenue=4000, job_finished_time=950,
                    job_delivered_distance_km=1.2, odometer=1001.2))
    service.time = time
    hj = db.one("SELECT * FROM jobs WHERE cargo='Milk'")
    check(hj["status"] == "pending_review" and not set(hj["flags"].split(",")) - {"", "joined-late"},
          f"with the setting on, a clean remote delivery is held too (flags {hj['flags']!r})")
    boss.post(f"/jobs/{hj['id']}/review", {"action": "approve"})
    check(db.val("SELECT status FROM jobs WHERE id=?", (hj["id"],)) == "delivered" and
          db.val("SELECT COUNT(*) FROM ledger WHERE job_id=? AND category='freight'", (hj["id"],), 0) == 1, "approval pays it out")
    db.set_setting("agent_jobs_need_approval", "0")

    print("Fleet Map learning (tampered telemetry)")
    db.ex("DELETE FROM road_points")
    db.ex("DELETE FROM map_places")
    clk.t = time.time()
    service.time = clk
    t3 = service.JobTracker(mgr_id)
    roam = dict(cheat, on_job=False, license_plate="MAP", speed=20.0)
    for i in range(30):                                      # honest driving: 20 m/s, one frame a second
        clk.t += 1
        cfeed(t3, dict(roam, x=1000.0 + i * 300.0, z=500.0))
    honest = db.val("SELECT COUNT(*) FROM road_points", (), 0)
    check(honest >= 20, f"real driving is learned ({honest} road points over 9 km)")
    for i in range(200):                                     # teleporting: 50 km between frames
        clk.t += 1
        cfeed(t3, dict(roam, x=float(100000 + i * 50000), z=float(-i * 40000)))
    check(db.val("SELECT COUNT(*) FROM road_points", (), 0) == honest, "teleport jumps add no fake roads")
    t3._road_today = t3.ROAD_DAILY_CAP
    t3._road_cap_t = clk.t
    for i in range(20):
        clk.t += 1
        cfeed(t3, dict(roam, x=1000.0 + i * 300.0, z=9000.0))
    check(db.val("SELECT COUNT(*) FROM road_points", (), 0) == honest, "daily per-driver cap stops a road flood")
    for i in range(5):
        cfeed(t3, dict(roam, x=float("1e9"), z=float("1e9")))
    check(db.val("SELECT COUNT(*) FROM road_points WHERE ABS(x) > 3000000", (), 0) == 0, "out-of-world positions ignored")
    t4 = service.JobTracker(mgr_id)
    fake = dict(cheat, cargo="Fake", cargo_id="fake", source_city="Denver", destination_city="Atlantis",
                job_starting_time=61000, license_plate="FAKE")
    clk.t += 1
    cfeed(t4, dict(fake, on_job=False))
    clk.t += 1
    cfeed(t4, fake)
    clk.t += 1
    cfeed(t4, dict(fake, on_job=False, job_delivered=True, job_delivered_revenue=999999, job_finished_time=61010,
                   x=5e5, z=5e5))
    check(db.val("SELECT COUNT(*) FROM map_places", (), 0) == 0, "a faked delivery can't plant or move a city on the map")
    service.time = time
    d3_id = create_user("drv3", "Driver Three", "driverpw33", role="driver")
    d3 = Browser(app)
    d3.login("drv3", "driverpw33")
    r = d3.get("/api/map?game=ats")
    check(r.status_code == 200 and Browser(app).get("/api/map").status_code == 401, "map data needs a login")
    check(d3.get("/api/map?game=../../etc").get_json()["game"] in ("ats", "ets2"), "map game parameter is whitelisted")

    print("Dispatch dropdowns")
    db.insert("jobs", user_id=d3_id, game="ats", source="telemetry", status="delivered", cargo=XSS, source_city=XSS,
              destination_city="Reno", source_company=XSS, destination_company="X", started_at=1, finished_at=1)
    page = boss.get("/dispatch").get_data(as_text=True)
    check(XSS not in page and "<\\/script>" not in page.replace("\\u003c", ""), "driver-reported names are escaped inside the page's data")
    before = db.val("SELECT COUNT(*) FROM contracts", (), 0)
    boss.post("/dispatch/new", {"destination_city_pick": "x'); DROP TABLE contracts;--|Reno", "game": "ats",
                                "cargo_pick": "a b|C", "source_city": "Modville", "source_company_pick": "Z" * 500})
    row = db.one("SELECT * FROM contracts ORDER BY id DESC LIMIT 1")
    check(db.val("SELECT COUNT(*) FROM contracts", (), 0) == before + 1 and row["destination_city_id"] in ("", "reno")
          and row["cargo_id"] == "" and len(row["source_company"]) <= 64, "dropdown values are validated and length-capped")
    check(d3.post("/dispatch/new", {"destination_city_pick": "|Reno", "game": "ats"}).status_code == 403,
          "drivers can't post contracts")

    print("HTTPS front door (LAN mode)")
    import hashlib
    import http.client
    import ssl
    import threading
    import waitress
    from fmpro import tlsfront
    cert, keyf, pin = tlsfront.ensure_cert(tmp)
    check(os.path.exists(cert) and len(pin) == 64, "self-signed certificate created")
    app.wsgi_app = tlsfront.Middleware(app.wsgi_app)
    back = waitress.create_server(app, host="127.0.0.1", port=0)
    threading.Thread(target=back.run, daemon=True).start()
    fs = socket.socket()
    fs.bind(("127.0.0.1", 0))
    fport = fs.getsockname()[1]
    fs.close()
    front = tlsfront.start("127.0.0.1", fport, back.effective_port, cert, keyf)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    hc = http.client.HTTPSConnection("127.0.0.1", fport, context=ctx, timeout=10)
    hc.connect()
    check(hashlib.sha256(hc.sock.getpeercert(binary_form=True)).hexdigest() == pin and hc.sock.version() in ("TLSv1.2", "TLSv1.3"),
          "TLS handshake works and the certificate matches the fingerprint")
    hc.request("GET", "/login")
    r = hc.getresponse()
    body = r.read()
    cookie = r.getheader("Set-Cookie") or ""
    check(r.status == 200 and b"Sign in" in body and "Secure" in cookie, "page served over HTTPS with a Secure cookie")
    hc.request("GET", "/static/css/app.css")
    r = hc.getresponse()
    check(r.status == 200 and len(r.read()) > 5000, "second request on the same encrypted connection works")
    hc.close()
    pc = http.client.HTTPConnection("127.0.0.1", fport, timeout=10)
    pc.request("GET", "/login")
    r = pc.getresponse()
    r.read()
    check(r.status == 200 and "Secure" not in (r.getheader("Set-Cookie") or ""), "plain HTTP still works from this PC itself")
    pc.close()
    a_sock, b_sock = socket.socketpair()
    b_sock.sendall(b"GET /jobs?x=1 HTTP/1.1\r\nHost: 192.168.1.20:8760\r\n\r\n")
    tlsfront._redirect_to_https(a_sock, 8760)
    reply = b_sock.recv(4096).decode()
    b_sock.close()
    check(reply.startswith("HTTP/1.1 308") and "Location: https://192.168.1.20:8760/jobs?x=1" in reply and "Sign in" not in reply,
          "plain HTTP from another PC gets only a redirect to https")
    old = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    old.check_hostname, old.verify_mode = False, ssl.CERT_NONE
    try:
        old.maximum_version = ssl.TLSVersion.TLSv1_1
        s2 = old.wrap_socket(socket.create_connection(("127.0.0.1", fport), timeout=5))
        s2.close()
        weak = True
    except (ssl.SSLError, OSError, ValueError):
        weak = False
    check(not weak, "old TLS versions (1.0 / 1.1) are refused")
    with open(keyf) as f:
        check("PRIVATE KEY" in f.read(), "certificate key stays in the data folder")
    from fmpro.telemetry.service import _agent_connection
    try:
        _agent_connection(f"https://127.0.0.1:{fport}", "00" * 32)
        pinned = False
    except ConnectionError:
        pinned = True
    c2, _u = _agent_connection(f"https://127.0.0.1:{fport}", pin)
    c2.close()
    check(pinned, "agent refuses a server whose certificate doesn't match its pin")
    front.close()
    back.close()

    HUB.live.clear()
    db.close_all()
    srv.store.db.close()
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(lic_folder, ignore_errors=True)
    print()
    print("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
