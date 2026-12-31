"""Load brokers: extra pay on top of the game's for hauling a lane you already run, and haggling over it.

Every couple of hours (up to MAX_OPEN offers at a time per game) a broker offers a premium for one load on a lane the
company delivered in the last month: "Prairie Freight Brokers pays $640 extra for a load Denver → Phoenix". An Admin
can accept it, decline it, or counter with a higher ask. Each offer has a limit the broker won't tell you:
  * an ask up to the limit: accepted at the ask;
  * an ask up to 30% over the limit (the first time): the broker counters at its limit;
  * otherwise, or a second ask over the limit: the broker walks away, and likes you a bit less.
An accepted offer is good for one delivery of that lane (any cargo) within DEADLINE_H hours; a lapsed one costs
standing with the broker. A broker you've let down too often stops offering.

When the load is delivered (economy.settle_job → match) the premium is booked as "broker premium" and invoiced to the
broker on its own payment terms (invoices.py), so it arrives as cash on the day the broker pays.

The save game: the game pays only its own price. The premium is Fleet Manager Pro's money, kept on top of a linked save
(savemoney KEPT) and settled into the save with "Put it in the save" on the Save game page.
"""
import logging
import random
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import companyrep, db, perms
from .auth import game_sql, login_required, user

bp = Blueprint("brokers", __name__)
log = logging.getLogger("fmpro.finance")
HOUR = 3600
DAY = 86400
MAX_OPEN = 3
OFFER_H = 24
DEADLINE_H = 72
EVERY_H = 2
HISTORY_DAYS = 30
OVER = 1.3

# fictional brokers: (name, pays after days, (low, high) days late, how generous, how far it can be pushed)
BROKERS = (
    ("Prairie Freight Brokers", 15, (0, 3), 1.00, 0.20),
    ("Lone Star Load Board", 30, (0, 10), 1.15, 0.15),
    ("Coastline Logistics", 7, (0, 0), 0.85, 0.25),
    ("Summit Cargo Partners", 21, (0, 5), 1.00, 0.30),
    ("Redline Brokerage", 45, (3, 14), 1.30, 0.10),
    ("Great Lakes Freight Exchange", 14, (0, 2), 0.95, 0.20),
)
BY_NAME = {b[0]: b for b in BROKERS}

SCHEMA = """
CREATE TABLE IF NOT EXISTS broker_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL DEFAULT 'ats', broker TEXT NOT NULL,
    from_city TEXT NOT NULL, to_city TEXT NOT NULL, cargo TEXT, premium REAL NOT NULL, first_premium REAL NOT NULL,
    lim REAL NOT NULL, asked REAL, countered INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'offer',
    created_at REAL NOT NULL, expires_at REAL NOT NULL, accepted_at REAL, deadline REAL, ended_at REAL, job_id INTEGER,
    invoice_id INTEGER);
CREATE TABLE IF NOT EXISTS broker_relations (
    broker TEXT PRIMARY KEY, score REAL NOT NULL DEFAULT 50, loads INTEGER NOT NULL DEFAULT 0,
    walked INTEGER NOT NULL DEFAULT 0, lapsed INTEGER NOT NULL DEFAULT 0);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "event" not in {r[1] for r in c.execute("PRAGMA table_info(broker_offers)")}:      # the world event (worldevents.KINDS) that raised it
        c.execute("ALTER TABLE broker_offers ADD COLUMN event TEXT NOT NULL DEFAULT ''")
    c.commit()


def on():
    return db.setting("brokers_on", "1") != "0"


def _cur():
    return db.setting("currency", "$") or "$"


def score(broker):
    return db.val("SELECT score FROM broker_relations WHERE broker=?", (broker,), 50.0)


def standing(s):
    if s >= 70:
        return {"key": "trusted", "label": "Trusted"}
    if s >= 40:
        return {"key": "good", "label": "Good"}
    if s >= 20:
        return {"key": "fair", "label": "Fair"}
    return {"key": "poor", "label": "Poor"}


def _relate(broker, delta, **counts):
    db.ex("INSERT OR IGNORE INTO broker_relations(broker) VALUES (?)", (broker,))
    sets = ", ".join(f"{k}={k}+?" for k in counts)
    db.ex(f"UPDATE broker_relations SET score=MAX(0, MIN(100, score+?)){', ' + sets if sets else ''} WHERE broker=?",  # nosec B608  # column names are this function's own keyword names
          (delta, *counts.values(), broker))


def _admins():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status='active'")]


def _lane(o):
    return f"{o['from_city']} → {o['to_city']}"


# ------------------------------------------------------------------------------------------- offers
def make_offers(now=None, force=False):
    """New offers on the company's lanes, at most one every EVERY_H hours (force: now), up to MAX_OPEN per game."""
    now = now or time.time()
    if not on():
        return 0
    from . import careers, market, marketing, rivals, training, upgrades, weather, worldevents
    every = min(upgrades.offer_every(EVERY_H), min([marketing.offer_every(g, EVERY_H, now) for g in ("ats", "ets2")]))
    if not force and now - db.setting_f("brokers_last_offer", 0.0) < every * HOUR:
        return 0
    lanes = db.q("SELECT game, source_city a, destination_city b, COUNT(*) n, AVG(COALESCE(NULLIF(revenue,0), income, 0)) "
                 "rev FROM jobs WHERE status='delivered' AND source_city!='' AND destination_city!='' AND "
                 "COALESCE(finished_at, started_at)>=? GROUP BY game, source_city COLLATE NOCASE, destination_city "
                 "COLLATE NOCASE ORDER BY n DESC LIMIT 30", (now - upgrades.history_days(HISTORY_DAYS) * DAY,))
    if not lanes:
        return 0
    busy = {(r["game"], r["from_city"].lower(), r["to_city"].lower()) for r in
            db.q("SELECT game, from_city, to_city FROM broker_offers WHERE status IN ('offer','accepted')")}
    rng = random.Random(f"fmp-broker-{int(now // HOUR)}")  # nosec B311  # game randomness, not security
    made = []
    for game in sorted({(r["game"] or "ats") for r in lanes}):
        open_ = db.val("SELECT COUNT(*) FROM broker_offers WHERE status='offer' AND game=?", (game,), 0)
        if open_ >= upgrades.max_open(MAX_OPEN):            # a second dispatcher keeps more open
            continue
        pool = [r for r in lanes if (r["game"] or "ats") == game and (r["rev"] or 0) > 0
                and (game, r["a"].lower(), r["b"].lower()) not in busy]
        brokers = [b for b in BROKERS if score(b[0]) >= 20]
        if not pool or not brokers:
            continue
        # a marketing campaign makes the lanes from its area come up more often
        often = worldevents.lanes(game)                      # so do the ones into or out of a world event's area
        lane = rng.choices(pool, weights=[r["n"] * marketing.weight(game, r["a"], now)
                                     * rivals.offer_weight(game, r["a"]) * often(r["a"], r["b"]) for r in pool])[0]
        name, _days, _late, generous, room = rng.choice(brokers)
        s = score(name)
        premium = max(100.0, round(lane["rev"] * rng.uniform(0.08, 0.18) * generous / 10) * 10)
        boost, campaign = marketing.boost(game, lane["a"], now)
        rep = marketing.rep_bonus(now)
        needs = None                         # a load only a driver with the hazmat or heavy-haul course may carry
        special = [c for c in training.SPECIAL if any(careers.special_ok(u) for u in training.holders(c, now))]
        if special and rng.random() < 0.3:
            needs = rng.choice(special)
            premium *= 1.5
        premium *= rivals.premium_factor(game, lane["a"])    # a rival that holds the region keeps rates down
        premium *= market.factor(game, lane["a"]) if market.on() else 1.0   # busy regions pay more
        premium *= 1 + weather.pay_boost(game, lane["a"], lane["b"])          # brokers pay extra to move it in a storm
        extra, event = worldevents.booster(game)(lane["a"], lane["b"])
        premium *= 1 + extra                                                  # and into a disaster area
        premium *= companyrep.broker_factor(game)                             # a reliable company is paid more
        premium = max(100.0, round(premium * (1 + boost) * (1 + rep) / 10) * 10)
        lim = round(premium * (1 + room * rng.uniform(0.4, 1.0) + (s - 50) / 500) * (1 + rep), 2)
        oid = db.insert("broker_offers", game=game, broker=name, from_city=lane["a"], to_city=lane["b"],
                        premium=premium, first_premium=premium, lim=max(premium, lim), status="offer", created_at=now,
                        expires_at=now + OFFER_H * HOUR, campaign_id=campaign if boost else None, needs=needs, event=event["kind"] if event else "")
        busy.add((game, lane["a"].lower(), lane["b"].lower()))
        made.append((oid, name, lane, premium, game))
    db.set_setting("brokers_last_offer", str(now))
    for oid, name, lane, premium, game in made:
        for uid in _admins():
            db.notify(uid, f"{name} offers {_cur()}{premium:,.0f} extra for a load {lane['a']} → {lane['b']} "
                           f"({game.upper()}). Accept, decline or counter within {OFFER_H} hours.", "/brokers", "info")
    return len(made)


def accept(oid, now=None):
    """Take an offer at its current premium. Returns (ok, message)."""
    now = now or time.time()
    o = db.one("SELECT * FROM broker_offers WHERE id=?", (oid,))
    if not o or o["status"] != "offer" or o["expires_at"] < now:
        return False, "That offer isn't open any more."
    return _book(o, o["premium"], now)


def _book(o, premium, now):
    c = db.conn()
    with c:
        ok = c.execute("UPDATE broker_offers SET status='accepted', premium=?, accepted_at=?, deadline=? WHERE id=? AND "
                       "status='offer'", (premium, now, now + DEADLINE_H * HOUR, o["id"])).rowcount == 1
    if not ok:
        return False, "That offer isn't open any more."
    text = (f"Broker load: {o['broker']} pays {_cur()}{premium:,.0f} extra for one load {_lane(o)} "
            f"({o['game'].upper()}), any cargo, delivered within {DEADLINE_H} hours.")
    for r in db.q("SELECT id FROM users WHERE status='active'"):
        db.notify(r["id"], text, "/brokers", "success")
    return True, f"Booked: {_cur()}{premium:,.0f} extra for a load {_lane(o)} within {DEADLINE_H} hours."


def counter(oid, ask, now=None):
    """Ask for more. Returns (result, message): result is 'accepted', 'countered', 'walked' or 'error'."""
    now = now or time.time()
    o = db.one("SELECT * FROM broker_offers WHERE id=?", (oid,))
    if not o or o["status"] != "offer" or o["expires_at"] < now:
        return "error", "That offer isn't open any more."
    try:
        ask = round(float(ask), 2)
    except (TypeError, ValueError):
        return "error", "Enter the premium to ask for."
    if ask <= 0:
        return "error", "Enter the premium to ask for."
    cur = _cur()
    if ask <= o["lim"] + 0.001:
        got = max(ask, o["premium"])
        ok, msg = _book(o, got, now)
        return ("accepted", f"{o['broker']} agreed to {cur}{got:,.0f}. " + msg) if ok else ("error", msg)
    if ask <= o["lim"] * OVER and not o["countered"]:
        db.ex("UPDATE broker_offers SET premium=?, asked=?, countered=1 WHERE id=? AND status='offer'",
              (o["lim"], ask, oid))
        return "countered", (f"{o['broker']} can't do {cur}{ask:,.0f}, but comes up to {cur}{o['lim']:,.0f}. "
                             "Accept that, or push your luck once more.")
    db.ex("UPDATE broker_offers SET status='walked', asked=?, ended_at=? WHERE id=? AND status='offer'", (ask, now, oid))
    _relate(o["broker"], -5, walked=1)
    return "walked", f"{o['broker']} walked away from {cur}{ask:,.0f}. The offer is gone."


def decline(oid, now=None):
    now = now or time.time()
    db.ex("UPDATE broker_offers SET status='declined', ended_at=? WHERE id=? AND status='offer'", (now, oid))


def process(now=None):
    """Expire old offers, lapse booked loads that weren't delivered in time, and make new offers."""
    now = now or time.time()
    if not on():
        return
    db.ex("UPDATE broker_offers SET status='expired', ended_at=? WHERE status='offer' AND expires_at<?", (now, now))
    for o in db.q("SELECT * FROM broker_offers WHERE status='accepted' AND deadline<?", (now,)):
        db.ex("UPDATE broker_offers SET status='lapsed', ended_at=? WHERE id=? AND status='accepted'", (now, o["id"]))
        _relate(o["broker"], -10, lapsed=1)
        for uid in _admins():
            db.notify(uid, f"The {o['broker']} load {_lane(o)} wasn't delivered in time. They'll remember it.",
                      "/brokers", "warning")
    make_offers(now)


def match(job, now=None):
    """A delivered load on a booked broker lane: book the premium, invoice the broker, and return the premium."""
    if not on() or not job.get("source_city") or not job.get("destination_city"):
        return 0.0
    from . import economy, invoices
    now = now or time.time()
    game = job.get("game") or "ats"
    from . import careers, training
    o = next((r for r in db.q(
        "SELECT * FROM broker_offers WHERE status='accepted' AND game=? AND from_city=? COLLATE NOCASE AND "
        "to_city=? COLLATE NOCASE AND deadline>=? AND (cargo IS NULL OR cargo='' OR cargo=? COLLATE NOCASE) "
        "ORDER BY accepted_at", (game, job["source_city"], job["destination_city"], now, job.get("cargo") or ""))
        if not r.get("needs") or (training.has(job.get("user_id"), r["needs"], now) and careers.special_ok(job.get("user_id")))), None)   # hazmat / heavy: certified only
    if not o:
        return 0.0
    c = db.conn()
    with c:
        if c.execute("UPDATE broker_offers SET status='delivered', ended_at=?, job_id=? WHERE id=? AND status='accepted'",
                     (now, job.get("id"), o["id"])).rowcount != 1:
            return 0.0
    p = round(o["premium"], 2)
    economy.post("broker premium", p, f"{o['broker']}: broker load {_lane(o)}", job_id=job.get("id"))
    _name, days, late, _g, _r = BY_NAME.get(o["broker"], (o["broker"], 30, (0, 5), 1, 0))
    iid = invoices.issue("broker", o["broker"], p, days, late, job_id=job.get("id"), game=game,
                         description=f"Broker load {_lane(o)}", now=now)
    db.ex("UPDATE broker_offers SET invoice_id=? WHERE id=?", (iid, o["id"]))
    _relate(o["broker"], 3, loads=1)
    if job.get("user_id"):
        db.notify(job["user_id"], f"That was a broker load: {_cur()}{p:,.0f} extra for the company from {o['broker']}.",
                  "/brokers", "success")
    log.info("broker load %s delivered by job #%s: %.2f", o["id"], job.get("id"), p)
    return p


# ------------------------------------------------------------------------------------------- page
def _break_even(offers, now):
    """Mark the offers that would lose money: what the lane usually pays plus the premium, against the break-even
    rate x the lane's usual distance. Adds "lane_pay", "lane_km" and "loses" to each offer."""
    from . import breakeven
    be = {}
    for o in offers:
        lane = db.one("SELECT AVG(COALESCE(NULLIF(revenue,0), income, 0)) rev, AVG(COALESCE(NULLIF(driven_km,0), planned_km, 0)) km "
                      "FROM jobs WHERE status='delivered' AND game=? AND source_city=? COLLATE NOCASE AND "
                      "destination_city=? COLLATE NOCASE AND COALESCE(NULLIF(driven_km,0), planned_km, 0)>0",
                      (o["game"], o["from_city"], o["to_city"]))
        o["lane_pay"], o["lane_km"], o["loses"] = None, None, False
        if lane and lane["km"]:
            g = o["game"] or "ats"
            if g not in be:
                be[g] = breakeven.info(g, now)
            o["lane_pay"], o["lane_km"] = round((lane["rev"] or 0) + o["premium"], 2), lane["km"]
            o["loses"] = breakeven.loses(be[g], o["lane_pay"], lane["km"])
            o["be_unit"], o["be_rate"] = be[g]["unit"], be[g]["per_unit"]


@bp.route("/brokers")
@login_required
def page():
    now = time.time()
    if perms.has("loads"):
        process(now)
    gw, ga = game_sql()     # ATS only / ETS2 only in the top bar shows just that game's offers
    offers = [dict(o) for o in db.q(f"SELECT * FROM broker_offers WHERE status='offer'{gw} ORDER BY expires_at", ga)]  # nosec B608  # game_sql() is a fixed fragment
    from .worldevents import KINDS
    for o in offers:
        o["why"] = KINDS.get(o["event"])
    _break_even(offers, now)
    booked = db.q(f"SELECT * FROM broker_offers WHERE status='accepted'{gw} ORDER BY deadline", ga)  # nosec B608  # game_sql() is a fixed fragment
    past = db.q(f"SELECT * FROM broker_offers WHERE status NOT IN ('offer','accepted'){gw} ORDER BY COALESCE(ended_at, "  # nosec B608  # game_sql() is a fixed fragment
                "created_at) DESC LIMIT 25", ga)
    rel = {r["broker"]: r for r in db.q("SELECT * FROM broker_relations")}
    table = []
    for name, days, late, _g, _r in BROKERS:
        r = rel.get(name) or {"score": 50.0, "loads": 0, "walked": 0, "lapsed": 0}
        table.append(dict(r, broker=name, days=days, late=late[1], standing=standing(r["score"])))
    table.sort(key=lambda r: -r["score"])
    return render_template("brokers.html", offers=offers, booked=booked, past=past, table=table, now=now, on=on(),
                           deadline_h=DEADLINE_H, over=round((OVER - 1) * 100))


@bp.route("/brokers/<int:oid>/accept", methods=["POST"])
@login_required(role="admin")
def accept_view(oid):
    ok, msg = accept(oid)
    if ok:
        db.audit(user()["id"], "broker load", f"#{oid} accepted")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("brokers.page"))


@bp.route("/brokers/<int:oid>/counter", methods=["POST"])
@login_required(role="admin")
def counter_view(oid):
    res, msg = counter(oid, request.form.get("ask"))
    if res != "error":
        db.audit(user()["id"], "broker counter-offer", f"#{oid} {request.form.get('ask')}: {res}")
    flash(msg, {"accepted": "success", "countered": "info", "walked": "error"}.get(res, "error"))
    return redirect(url_for("brokers.page"))


@bp.route("/brokers/<int:oid>/decline", methods=["POST"])
@login_required(role="admin")
def decline_view(oid):
    decline(oid)
    flash("Offer declined.", "success")
    return redirect(url_for("brokers.page"))
