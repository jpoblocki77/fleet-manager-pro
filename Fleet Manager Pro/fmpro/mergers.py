"""Mergers and acquisitions (2.2.07): buy a rival that is still trading, not only one that went broke.

- Every active rival has a valuation (its trucks, its cash, its sites (rivalsites.py) and a few weeks of its share of the market) and an asking
  price a little above it.
- Due diligence costs a small fee and shows the rival's hidden problems (worn trucks, unpaid bills, a pending claim).
  The problems are fixed for each rival, so looking does not change them; skipping the look does not make them go
  away either: they are booked when the deal closes.
- A friendly bid at or above the asking price is accepted. One below it is turned down, and that rival won't talk
  again for a week. The part of the rival the company owns shares of doesn't have to be paid again. A hostile takeover
  goes through its shares (rivalshares.py).
- On a deal: the price, the hidden costs and an integration cost (per truck) go on the ledger, up to ACQ_TRUCKS_MAX
  of its trucks join the fleet, and its market share ends with it (status 'bought').
- The other way round: while the company account is in the red, a rival may offer to buy up to 3 trucks at 70% of
  what a dealer pays. The Owner accepts or declines; the offer lapses after OFFER_DAYS days.
"""
import json
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db
from .auth import game_sql, login_required, user

bp = Blueprint("mergers", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_dd (rival_id INTEGER PRIMARY KEY, paid REAL NOT NULL, user_id INTEGER,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rival_bids (
    id INTEGER PRIMARY KEY, rival_id INTEGER NOT NULL, kind TEXT NOT NULL, amount REAL NOT NULL, result TEXT NOT NULL,
    user_id INTEGER, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS rival_bids_rival ON rival_bids(rival_id, created_at);
CREATE TABLE IF NOT EXISTS rival_offers (
    id INTEGER PRIMARY KEY, rival_id INTEGER NOT NULL, trucks TEXT NOT NULL, amount REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL, expires_at REAL NOT NULL, decided_by INTEGER,
    decided_at REAL);
"""
DAY = 86400
WEEKS_OF_SHARE = 8         # a rival is worth this many weeks of what its share earns, on top of trucks and cash
TRUCK_BOOK = 0.55          # a rival truck's book value, as a share of a new one
INTEGRATION_PER_TRUCK = 2000.0
ACQ_TRUCKS_MAX = 10
DD_PCT, DD_MIN = 0.015, 2500.0
REJECT_COOLDOWN = 7 * DAY
OFFER_DAYS = 7
OFFER_EVERY = 14 * DAY
OFFER_SHARE = 0.7          # a rival offers this share of what a dealer pays
OFFER_TRUCKS = 3
PROBLEMS = (("worn", "Deferred maintenance on {n} trucks", 4000.0), ("fuel", "Unpaid fuel bills", 9000.0),
            ("claim", "A pending cargo claim", 15000.0), ("lease", "An expensive yard lease to buy out", 12000.0),
            ("tax", "Back taxes", 7000.0))


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    from . import rivals
    return rivals.on() and db.setting("mergers_on", "1") != "0"


def _rng(r, what):
    return random.Random(f"fmp-mna-{what}-{r['id']}-{r['name']}")  # nosec B311  # game randomness, not security


def valuation(r):
    from . import rivals, rivalsites
    trucks = r["fleet"] * rivals.TRUCK_PRICE * TRUCK_BOOK
    earning = r["fleet"] * rivals.WEEK_REV * r["share"] * WEEKS_OF_SHARE
    return round(max(10000.0, trucks + max(0.0, r["cash"]) + earning + rivalsites.value(r["id"])), -2)


def asking(r):
    return round(valuation(r) * _rng(r, "ask").uniform(1.05, 1.25), -2)


def problems(r):
    """The rival's hidden problems: [(code, text, cost)]. Fixed for each rival."""
    rng = _rng(r, "problems")
    out = []
    for code, text, cost in rng.sample(PROBLEMS, rng.choice((0, 1, 1, 2, 2, 3))):
        if code == "worn":
            n = max(1, min(r["fleet"], rng.randint(1, 6)))
            out.append((code, text.format(n=n), cost * n))
        else:
            out.append((code, text, round(cost * rng.uniform(0.6, 1.6), -2)))
    return out


def hidden_cost(r):
    return round(sum(p[2] for p in problems(r)), 2)


def integration_cost(r):
    return round(min(ACQ_TRUCKS_MAX, max(1, r["fleet"])) * INTEGRATION_PER_TRUCK, 2)


def dd_fee(r):
    return round(max(DD_MIN, valuation(r) * DD_PCT), -2)


def dd_done(rid):
    return bool(db.val("SELECT 1 FROM rival_dd WHERE rival_id=?", (rid,)))


def cooling(rid, now=None):
    """Seconds until a rival that turned down a bid talks again (0: it will)."""
    now = now or time.time()
    last = db.val("SELECT MAX(created_at) FROM rival_bids WHERE rival_id=? AND result='rejected'", (rid,), 0) or 0
    return max(0.0, last + REJECT_COOLDOWN - now)


def due_diligence(rid, uid, now=None):
    from . import economy, reports
    r = db.one("SELECT * FROM rivals WHERE id=? AND status='active'", (rid,))
    if not r:
        return False, "Only a rival that is still trading can be looked into."
    if dd_done(rid):
        return False, "You already looked into this rival."
    fee = dd_fee(r)
    if economy.balance() < fee:
        return False, f"Due diligence costs {reports.money_txt(fee)}; the company doesn't have it."
    db.ex("INSERT OR IGNORE INTO rival_dd(rival_id, paid, user_id, created_at) VALUES (?,?,?,?)",
          (rid, fee, uid, now or time.time()))
    economy.post("due diligence", -fee, f"Due diligence on {r['name']}")
    db.audit(uid, "due diligence", f"{r['name']} for {fee:.2f}")
    found = problems(r)
    if not found:
        return True, f"Due diligence on {r['name']}: clean books, no hidden problems."
    return True, (f"Due diligence on {r['name']} found {len(found)} problem{'' if len(found) == 1 else 's'} costing "
                  f"{reports.money_txt(hidden_cost(r))} in all.")


def trucks_join(r, now, note):
    """A bought rival's trucks, ACQ_TRUCKS_MAX of them at most, join the fleet. Returns how many."""
    from . import rivals
    n = min(ACQ_TRUCKS_MAX, max(1, r["fleet"]))
    for i in range(n):
        db.insert("trucks", brand=r["name"], model=f"Ex-fleet #{i + 1}", game=r["game"], status="active",
                  purchase_price=round(rivals.TRUCK_PRICE * TRUCK_BOOK, 2), notes=note, created_at=now)
    return n


def bid(rid, uid, amount, now=None):
    """A friendly bid for the whole company. Returns (ok, message)."""
    from . import economy, reports, rivalshares, rivalsites
    now = now or time.time()
    r = db.one("SELECT * FROM rivals WHERE id=?", (rid,))
    if not r or r["status"] != "active":
        return False, "Only a rival that is still trading can be bought this way."
    from . import bankruptcy
    if bankruptcy.blocked("buy another company"):
        return False, bankruptcy.blocked("buy another company")
    try:
        price = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "Enter the amount you want to bid."
    if not 0 < price <= 1e10:
        return False, "Enter the amount you want to bid."
    wait = cooling(rid, now)
    if wait:
        return False, f"{r['name']} turned you down recently; it will talk again in {int(wait // DAY) + 1} days."
    extra, pay = hidden_cost(r) + integration_cost(r), rivalshares.rest(r, price)
    if economy.balance() < pay + extra:
        return False, (f"The company needs {reports.money_txt(pay + extra)} for this deal (the price, the "
                       f"integration cost and any hidden costs).")
    if price < asking(r):
        db.insert("rival_bids", rival_id=rid, kind="friendly", amount=price, result="rejected", user_id=uid,
                  created_at=now)
        return False, f"{r['name']} turned down {reports.money_txt(price)}. It won't talk again for a week."
    cur = db.conn().execute("UPDATE rivals SET status='bought', ended_at=? WHERE id=? AND status='active'", (now, rid))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, "That rival was already bought."
    db.insert("rival_bids", rival_id=rid, kind="friendly", amount=price, result="accepted",
              user_id=uid, created_at=now)
    economy.post("rival acquisition", -pay, f"Acquisition of {r['name']}")
    rivalshares.used_up(r, "rival acquisition", f"Acquisition of {r['name']}: the shares owned before")
    for code, text, cost in problems(r):
        economy.post("acquisition hidden costs", -cost, f"{r['name']}: {text}")
    n = trucks_join(r, now, f"From the acquisition of {r['name']}")
    more = rivalsites.join(r, now)
    economy.post("acquisition integration", -integration_cost(r), f"Bringing {n} trucks from {r['name']} into the fleet")
    db.audit(uid, "rival acquisition", f"{r['name']} for {pay:.2f} (friendly), {n} trucks")
    economy.webhook("achievement", f"🤝 {db.setting('company_name') or 'The company'} "
                                   f"acquired {r['name']} ({r['home']}), "
                                   f"{n} trucks included.")
    return True, (f"{r['name']} is yours for {reports.money_txt(pay)}. {n} truck{'' if n == 1 else 's'} joined the "
                  f"fleet and its share of {r['home']} is gone." + more)


# ------------------------------------------------------------------------------------------------ distress sales
def _sellable(game):
    from . import fleetplus
    out = []
    for t in db.q("""SELECT * FROM trucks WHERE status='active' AND COALESCE(game,'ats')=? AND COALESCE(leased,0)=0
                     AND COALESCE(quick_job,0)=0 ORDER BY assigned_user_id IS NOT NULL, odometer DESC""", (game,)):
        v = fleetplus.truck_value(t)
        if v and v["offer"] > 0:
            out.append((t, v["offer"]))
        if len(out) >= OFFER_TRUCKS:
            break
    return out


def make_offer(now=None):
    """While the company is in the red, a rival with cash offers to buy a few trucks. Returns the offer id or None."""
    from . import economy, reports
    now = now or time.time()
    if economy.balance() >= 0 or db.val("SELECT 1 FROM rival_offers WHERE status='pending'"):
        return None
    if now - (db.val("SELECT MAX(created_at) FROM rival_offers", (), 0) or 0) < OFFER_EVERY:
        return None
    for r in db.q("SELECT * FROM rivals WHERE status='active' ORDER BY cash DESC"):
        trucks = _sellable(r["game"])
        amount = round(sum(v for _, v in trucks) * OFFER_SHARE, -2)
        if not trucks or amount <= 0 or r["cash"] < amount:
            continue
        oid = db.insert("rival_offers", rival_id=r["id"], trucks=json.dumps([t["id"] for t, _ in trucks]),
                        amount=amount, status="pending", created_at=now, expires_at=now + OFFER_DAYS * DAY)
        for m in db.q("SELECT id FROM users WHERE role='owner' AND status!='removed'"):
            db.notify(m["id"], f"📨 {r['name']} offers {reports.money_txt(amount)} for {len(trucks)} of your trucks.",
                      "/mergers", "warn")
        return oid
    return None


def decide_offer(oid, uid, accept, now=None):
    from . import economy, reports
    now = now or time.time()
    o = db.one("SELECT * FROM rival_offers WHERE id=?", (oid,))
    if not o or o["status"] != "pending":
        return False, "That offer is no longer open."
    if o["expires_at"] < now:
        db.update("rival_offers", oid, status="expired")
        return False, "That offer has lapsed."
    r = db.one("SELECT * FROM rivals WHERE id=?", (o["rival_id"],))
    ids = [int(i) for i in json.loads(o["trucks"] or "[]")]
    if accept:
        free = [i for i in ids if db.val("SELECT 1 FROM trucks WHERE id=? AND status='active'", (i,))]
        if len(free) != len(ids):
            db.update("rival_offers", oid, status="expired", decided_by=uid, decided_at=now)
            return False, "One of those trucks is no longer in the fleet, so the offer fell through."
    cur = db.conn().execute("UPDATE rival_offers SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
                            ("accepted" if accept else "declined", uid, now, oid))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, "That offer is no longer open."
    if not accept:
        db.audit(uid, "rival offer declined", f"#{oid}")
        return True, "Offer declined."
    for i in ids:
        db.update("trucks", i, status="sold", assigned_user_id=None)
    economy.post("trucks sold to a rival", o["amount"], f"{len(ids)} trucks sold to {r['name'] if r else 'a rival'}")
    if r:
        db.update("rivals", r["id"], fleet=r["fleet"] + len(ids), cash=round(r["cash"] - o["amount"], 2))
    db.audit(uid, "rival offer accepted", f"#{oid}: {len(ids)} trucks for {o['amount']:.2f}")
    return True, f"Sold {len(ids)} trucks for {reports.money_txt(o['amount'])}."


def process(now=None):
    """From the background loop: lapse old offers, maybe make a new one."""
    if not on():
        return None
    now = now or time.time()
    db.ex("UPDATE rival_offers SET status='expired' WHERE status='pending' AND expires_at<?", (now,))
    return make_offer(now)


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/mergers")
@login_required(role="admin")
def page():
    from . import economy, rivalshares, rivalsites
    rows = []
    gw, ga = game_sql()      # ATS only / ETS2 only in the top bar shows just that game's rivals
    rg, _ = game_sql("r.game")
    for r in db.q("SELECT * FROM rivals WHERE status='active'" + gw + " ORDER BY game, share DESC", ga):  # nosec B608  # game_sql() is a fixed fragment
        seen = dd_done(r["id"])
        rows.append(dict(r, sites=rivalsites.of(r["id"]), value=valuation(r), ask=asking(r), own=rivalshares.part(r["id"]), pct=rivalshares.pct(rivalshares.holding(r["id"])[0]), pay=rivalshares.rest(r, asking(r)), dd=seen, dd_fee=dd_fee(r),
                         problems=problems(r) if seen else None, hidden=hidden_cost(r) if seen else None,
                         integration=integration_cost(r), cooling=cooling(r["id"]),
                         trucks=min(ACQ_TRUCKS_MAX, max(1, r["fleet"]))))
    offers = db.q("""SELECT o.*, r.name FROM rival_offers o LEFT JOIN rivals r ON r.id=o.rival_id WHERE 1=1"""  # nosec B608
                  + rg + " ORDER BY o.created_at DESC LIMIT 10", ga)
    for o in offers:
        ids = [int(i) for i in json.loads(o["trucks"] or "[]")]
        o["truck_rows"] = [t for i in ids for t in db.q("SELECT id, brand, model, plate FROM trucks WHERE id=?", (i,))]
    deals = db.q("""SELECT b.*, r.name FROM rival_bids b LEFT JOIN rivals r ON r.id=b.rival_id WHERE 1=1"""  # nosec B608
                 + rg + " ORDER BY b.created_at DESC LIMIT 20", ga)
    return render_template("mergers.html", rows=rows, offers=offers, deals=deals, balance=economy.balance(),
                           on=on(), need=rivalshares.NEED, now=time.time(), DAY=DAY)


def _rival_or_404(rid):
    if not db.val("SELECT 1 FROM rivals WHERE id=?", (rid,)):
        abort(404)


@bp.route("/mergers/<int:rid>/diligence", methods=["POST"])
@login_required(role="owner")
def diligence_view(rid):
    _rival_or_404(rid)
    ok, msg = due_diligence(rid, user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("mergers.page"))


@bp.route("/mergers/<int:rid>/bid", methods=["POST"])
@login_required(role="owner")
def bid_view(rid):
    _rival_or_404(rid)
    ok, msg = bid(rid, user()["id"], request.form.get("amount"))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("mergers.page"))


@bp.route("/mergers/offers/<int:oid>", methods=["POST"])
@login_required(role="owner")
def offer_view(oid):
    if not db.val("SELECT 1 FROM rival_offers WHERE id=?", (oid,)):
        abort(404)
    ok, msg = decide_offer(oid, user()["id"], request.form.get("decision") == "accept")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("mergers.page"))
