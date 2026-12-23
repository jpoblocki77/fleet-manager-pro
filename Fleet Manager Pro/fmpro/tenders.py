"""Shipper tenders: a large shipper puts a lane out to tender, for example 40 loads from Reno to Phoenix over
12 weeks. The company bids a rate per mile (or km) against the rival companies. When bidding closes the lowest bid
wins, with a small edge for a company that delivers on time. A won tender becomes a contract: every load on that lane
is paid at least the bid rate (the shipper tops up what the game paid), and at the end the company owes a penalty for
each load short of the volume and for an on-time rate under the target."""
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, units
from .auth import game_sql, login_required, user

bp = Blueprint("tenders", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenders (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, shipper TEXT NOT NULL, from_city TEXT NOT NULL, to_city TEXT NOT NULL,
    km REAL NOT NULL, loads INTEGER NOT NULL, weeks INTEGER NOT NULL, est_rate REAL NOT NULL,
    min_on_time INTEGER NOT NULL DEFAULT 90, penalty REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open', created_at REAL NOT NULL, closes_at REAL NOT NULL,
    starts_at REAL, ends_at REAL, winner TEXT, our_bid REAL, win_rate REAL,
    delivered INTEGER NOT NULL DEFAULT 0, on_time INTEGER NOT NULL DEFAULT 0, paid REAL NOT NULL DEFAULT 0,
    owed REAL NOT NULL DEFAULT 0, settled_at REAL);
CREATE TABLE IF NOT EXISTS tender_bids (
    tender_id INTEGER NOT NULL, bidder TEXT NOT NULL, rate REAL NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (tender_id, bidder));
CREATE TABLE IF NOT EXISTS tender_loads (
    job_id INTEGER PRIMARY KEY, tender_id INTEGER NOT NULL, on_time INTEGER NOT NULL, topup REAL NOT NULL,
    created_at REAL NOT NULL);
"""
DAY = 86400
WEEK = 7 * DAY
US = "us"                         # our bid's bidder name
OPEN_DAYS = 3                     # bidding stays open this long
MAX_OPEN = 2                      # open tenders per game at once
MAX_ACTIVE = 3                    # contracts from tenders running at once (all games)
BID_RANGE = (0.5, 2.0)            # a bid between half and twice the shipper's estimate
SHIPPERS = ("Great Plains Foods", "Cascade Paper", "Sunbelt Building Supply", "Northline Steel", "Harbor Imports",
            "Valley Produce", "Summit Beverages", "Keystone Chemicals", "Redwood Timber", "Atlas Appliances",
            "Continental Auto Parts", "Meridian Retail")
FALLBACK = {"ats": (("Sacramento", "Las Vegas", 900), ("Reno", "Phoenix", 1180), ("Portland", "Boise", 690),
                    ("Dallas", "El Paso", 1020), ("Salt Lake City", "Denver", 830)),
            "ets2": (("Berlin", "Praha", 350), ("Paris", "Lyon", 465), ("Milano", "München", 490),
                     ("Warszawa", "Gdańsk", 340), ("Madrid", "Barcelona", 620))}


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("tenders_on", "1") == "1"


def base_rate(game):
    """The shipper's estimate per km: what this company's loads paid in that game, else the setting."""
    try:
        from . import nextload
        avg = nextload.rates(game).get("avg")
    except Exception:  # noqa: BLE001  # outside a request or no history
        avg = None
    return round(avg or db.setting_f("tender_base_rate", 1.8), 3)


def penalty_per_load():
    return db.setting_f("tender_penalty", 1500)


def _lanes(game, rng):
    """(from, to, km) lanes a shipper might tender: lanes this company drives, else random map cities, else a few."""
    rows = db.q("""SELECT source_city a, destination_city b, AVG(COALESCE(NULLIF(driven_km,0), planned_km)) k, COUNT(*) n
                   FROM jobs WHERE status='delivered' AND game=? AND source_city!='' AND destination_city!=''
                   GROUP BY LOWER(source_city), LOWER(destination_city) HAVING k > 150 ORDER BY n DESC LIMIT 20""",
                (game,))
    lanes = [(r["a"], r["b"], round(r["k"])) for r in rows]
    if len(lanes) < 3:
        try:
            from . import nextload, trips
            names = sorted(set(nextload._names(game)[0].values()))
            xy = trips._xy(game)
            for _ in range(30):
                a, b = rng.sample(names, 2)
                km = trips._km(game, a.lower(), b.lower(), xy)
                if km and 250 <= km <= 1800:
                    lanes.append((a, b, round(km)))
                if len(lanes) >= 6:
                    break
        except Exception:  # nosec B110  # noqa: BLE001  # no bundled map: the fixed lanes
            pass
    return lanes or list(FALLBACK.get(game, FALLBACK["ats"]))


def post_tender(game, now=None, rng=None):
    """A shipper puts a lane out to tender. Returns the new tender's id."""
    rng = rng or random.Random()  # nosec B311  # game randomness, not security
    now = now or time.time()
    a, b, km = rng.choice(_lanes(game, rng))
    weeks = rng.choice((4, 8, 12))
    loads = max(4, int(weeks * rng.uniform(2, 4)))
    tid = db.insert("tenders", game=game, shipper=rng.choice(SHIPPERS), from_city=a, to_city=b, km=float(km),
                    loads=loads, weeks=weeks, est_rate=base_rate(game) * rng.uniform(0.95, 1.15),
                    min_on_time=rng.choice((85, 90, 95)), penalty=penalty_per_load(), status="open",
                    created_at=now, closes_at=now + OPEN_DAYS * DAY)
    return tid


def bid(tid, rate_per_km, uid, now=None):
    """Our bid on an open tender (a new bid replaces the old). Returns (ok, message)."""
    now = now or time.time()
    t = db.one("SELECT * FROM tenders WHERE id=?", (tid,))
    if not t or t["status"] != "open" or t["closes_at"] <= now:
        return False, "Bidding on that tender has closed."
    try:
        rate = float(rate_per_km)
    except (TypeError, ValueError):
        return False, "Type your rate as a number."
    lo, hi = t["est_rate"] * BID_RANGE[0], t["est_rate"] * BID_RANGE[1]
    if not lo <= rate <= hi:
        return False, "That rate is too far from the shipper's estimate to be taken seriously."
    db.ex("INSERT OR REPLACE INTO tender_bids(tender_id, bidder, rate, created_at) VALUES (?,?,?,?)",
          (tid, US, round(rate, 4), now))
    db.audit(uid, "tender bid", f"Tender #{tid} ({t['shipper']}): "
             + f"{units.rate_val(rate, t['game']):.3f}/{units.dist_unit(t['game'])}")
    return True, f"Bid placed. Bidding closes in {max(1, round((t['closes_at'] - now) / 3600))} hours."


def withdraw(tid, uid, now=None):
    now = now or time.time()
    t = db.one("SELECT * FROM tenders WHERE id=?", (tid,))
    if not t or t["status"] != "open" or t["closes_at"] <= now:
        return False, "Bidding on that tender has closed."
    db.ex("DELETE FROM tender_bids WHERE tender_id=? AND bidder=?", (tid, US))
    db.audit(uid, "tender bid withdrawn", f"Tender #{tid}")
    return True, "Bid withdrawn."


def on_time_pct(days=60, now=None):
    """The company's on-time rate on loads with a deadline, recently: what a shipper looks at."""
    from .ops import _timing
    since = (now or time.time()) - days * DAY
    rows = db.q("SELECT game_time_deadline, game_time_end, finished_at FROM jobs WHERE status='delivered' "
                "AND finished_at>=? AND game_time_deadline IS NOT NULL", (since,))
    marks = [_timing(r)[0] for r in rows]
    marks = [m for m in marks if m != "none"]
    return round(100 * marks.count("on_time") / len(marks)) if marks else None


def _claim(sql, args):
    """An UPDATE that must happen once (two loops can't both win or settle a tender): True when it changed a row."""
    c = db.conn()
    cur = c.execute(sql, args)
    c.commit()
    return cur.rowcount == 1


def _close(t, now, rng):
    """Bidding is over: the rivals bid, the best bid wins."""
    from . import rivals
    for r in rivals.active(t["game"]):
        if r["status"] != "active":
            continue
        keen = 1 - min(r["share"] or 0, 0.5) * 0.2                # a big rival can bid a little lower
        db.ex("INSERT OR IGNORE INTO tender_bids(tender_id, bidder, rate, created_at) VALUES (?,?,?,?)",
              (t["id"], r["name"], round(t["est_rate"] * keen * rng.uniform(0.88, 1.12), 4), now))
    bids = db.q("SELECT * FROM tender_bids WHERE tender_id=?", (t["id"],))
    if not bids:
        db.ex("UPDATE tenders SET status='lapsed' WHERE id=? AND status='open'", (t["id"],))
        return
    ot = on_time_pct(now=now)
    edge = 1 - max(0, ((ot or 0) - 80)) / 20 * 0.05               # up to 5% off our bid's score at 100% on time

    def score(b):
        return b["rate"] * (edge if b["bidder"] == US else 1.0)
    best = min(bids, key=score)
    ours = next((b for b in bids if b["bidder"] == US), None)
    if best["bidder"] == US:
        active = db.val("SELECT COUNT(*) FROM tenders WHERE status='active'", (), 0) or 0
        if active >= MAX_ACTIVE:                                  # can't take more: the next best wins
            others = [b for b in bids if b["bidder"] != US]
            best = min(others, key=score) if others else None
    if best and best["bidder"] == US:
        if _claim("UPDATE tenders SET status='active', winner=?, our_bid=?, win_rate=?, starts_at=?, ends_at=? "
                 "WHERE id=? AND status='open'", (US, ours["rate"], ours["rate"], now, now + t["weeks"] * WEEK,
                                                  t["id"])):
            _tell_staff(f"🏆 You won {t['shipper']}'s tender: {t['loads']} loads {t['from_city']} → {t['to_city']} "
                        f"in {t['weeks']} weeks.", "success")
            from .economy import webhook
            webhook("achievement", f"🏆 Won a tender from **{t['shipper']}**: {t['loads']} loads "
                                f"{t['from_city']} → {t['to_city']}")
    else:
        db.ex("UPDATE tenders SET status=?, winner=?, our_bid=?, win_rate=? WHERE id=? AND status='open'",
              ("lost" if ours else "missed", best["bidder"] if best else None, ours["rate"] if ours else None,
               best["rate"] if best else None, t["id"]))
        if ours:
            _tell_staff(f"{t['shipper']}'s tender went to {best['bidder'] if best else 'another carrier'}.", "info")


def _settle(t, now):
    """A won tender's contract has ended: the penalty for loads short and for a poor on-time rate."""
    from . import economy, reports
    short = max(0, t["loads"] - t["delivered"])
    pct = round(100 * t["on_time"] / t["delivered"]) if t["delivered"] else 0
    late_short = 0
    if t["delivered"] and pct < t["min_on_time"]:
        late_short = round(t["delivered"] * (t["min_on_time"] - pct) / 100)
    owed = round((short + late_short) * t["penalty"], 2)
    status = "done" if owed == 0 else "failed"
    if not _claim("UPDATE tenders SET status=?, owed=?, settled_at=? WHERE id=? AND status='active'",
                  (status, owed, now, t["id"])):
        return
    if owed:
        economy.post("tender penalty", -owed, f"{t['shipper']} tender: {short} loads short, {pct}% on time")
        _tell_staff(f"⚠️ {t['shipper']}'s tender ended {short} loads short with {pct}% on time: "
                    f"{reports.money_txt(owed)} penalty.", "warning")
    else:
        _tell_staff(f"✅ {t['shipper']}'s tender is complete: all {t['loads']} loads, {pct}% on time.", "success")


def _tell_staff(text, kind):
    for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin','dispatcher') AND status!='removed'"):
        db.notify(r["id"], text, "/tenders", kind)


def process(now=None, rng=None):
    """From the background loop: close bidding, settle ended contracts and post new tenders (about one a week per
    game, MAX_OPEN open at once)."""
    if not on():
        return
    rng = rng or random.Random()  # nosec B311  # game randomness, not security
    now = now or time.time()
    for t in db.q("SELECT * FROM tenders WHERE status='open' AND closes_at<=?", (now,)):
        _close(t, now, rng)
    for t in db.q("SELECT * FROM tenders WHERE status='active' AND ends_at<=?", (now,)):
        _settle(t, now)
    from . import rivals
    wk = rivals.week_key(now)
    if db.setting("tenders_last_week", "") == wk:
        return
    db.set_setting("tenders_last_week", wk)
    games = {r["game"] for r in db.q("SELECT DISTINCT game FROM jobs WHERE game IN ('ats','ets2')")} or {"ats"}
    for g in sorted(games):
        if (db.val("SELECT COUNT(*) FROM tenders WHERE status='open' AND game=?", (g,), 0) or 0) < MAX_OPEN:
            t = db.one("SELECT * FROM tenders WHERE id=?", (post_tender(g, now, rng),))
            _tell_staff(f"📑 New tender from {t['shipper']}: {t['loads']} loads {t['from_city']} → {t['to_city']} "
                        f"over {t['weeks']} weeks. Bids close in {OPEN_DAYS} days.", "info")


def on_delivery(job):
    """A load on a won tender's lane: counts toward its volume, and the shipper tops the pay up to the bid rate.
    Returns the top-up booked."""
    if not job or db.val("SELECT 1 FROM tender_loads WHERE job_id=?", (job["id"],)):
        return 0.0
    now = job.get("finished_at") or time.time()
    t = db.one("""SELECT * FROM tenders WHERE status='active' AND game=? AND LOWER(from_city)=LOWER(?)
                  AND LOWER(to_city)=LOWER(?) AND starts_at<=? AND ends_at>? AND delivered<loads ORDER BY ends_at""",
               (job.get("game") or "ats", (job.get("source_city") or "").strip(),
                (job.get("destination_city") or "").strip(), now, now))
    if not t:
        return 0.0
    from .ops import _timing
    ok = 1 if _timing(job)[0] != "late" else 0
    km = job.get("driven_km") or job.get("planned_km") or t["km"]
    paid = job.get("revenue") or job.get("income") or 0
    topup = round(max(0.0, t["our_bid"] * min(km, t["km"] * 1.25) - paid), 2)
    db.ex("INSERT INTO tender_loads(job_id, tender_id, on_time, topup, created_at) VALUES (?,?,?,?,?)",
          (job["id"], t["id"], ok, topup, time.time()))
    db.ex("UPDATE tenders SET delivered=delivered+1, on_time=on_time+?, paid=paid+? WHERE id=?", (ok, topup, t["id"]))
    if topup:
        from . import economy
        economy.post("tender rate", topup, f"{t['shipper']} tender rate, job #{job['id']}", job_id=job["id"])
    return topup


# ------------------------------------------------------------------------------------------------ pages
def _per_unit():
    """(unit name, km per unit) for showing a per-km rate in the company's units."""
    from .reports import _units
    return _units()


@bp.route("/tenders")
@login_required
def page():
    unit, per = _per_unit()
    now = time.time()
    gw, ga = game_sql()     # ATS only / ETS2 only in the top bar shows just that game's lanes
    rows = db.q("SELECT * FROM tenders WHERE 1=1" + gw + " ORDER BY CASE status WHEN 'open' THEN 0 "  # nosec B608  # game_sql() is a fixed fragment
                "WHEN 'active' THEN 1 ELSE 2 END, COALESCE(closes_at, 0) DESC LIMIT 60", ga)
    for t in rows:
        t["mine"] = db.val("SELECT rate FROM tender_bids WHERE tender_id=? AND bidder=?", (t["id"], US))
        t["bidders"] = db.val("SELECT COUNT(*) FROM tender_bids WHERE tender_id=?", (t["id"],), 0)
        t["hours_left"] = max(0, round((t["closes_at"] - now) / 3600)) if t["status"] == "open" else None
        t["days_left"] = max(0, round(((t["ends_at"] or now) - now) / DAY)) if t["status"] == "active" else None
        t["pct"] = round(100 * t["on_time"] / t["delivered"]) if t["delivered"] else None
    return render_template("tenders.html", tenders=rows, unit=unit, per=per, on=on(), ot=on_time_pct(),
                           penalty=penalty_per_load(), lo=BID_RANGE[0], hi=BID_RANGE[1], max_active=MAX_ACTIVE)


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("tenders.page"))


@bp.route("/tenders/<int:tid>/bid", methods=["POST"])
@login_required(role="dispatcher")
def bid_view(tid):
    if not db.val("SELECT 1 FROM tenders WHERE id=?", (tid,)):
        abort(404)
    _unit, per = _per_unit()
    try:
        rate = float(request.form.get("rate") or "") / per       # typed per mile (or km): stored per km
    except ValueError:
        return _back(False, "Type your rate as a number.")
    return _back(*bid(tid, rate, user()["id"]))


@bp.route("/tenders/<int:tid>/withdraw", methods=["POST"])
@login_required(role="dispatcher")
def withdraw_view(tid):
    if not db.val("SELECT 1 FROM tenders WHERE id=?", (tid,)):
        abort(404)
    return _back(*withdraw(tid, user()["id"]))
