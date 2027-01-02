"""Rival companies: three to ten computer-run haulers per game (Settings), each with a name, a fleet, cash and a home region
(a state or country). A rival takes part of the broker work in its home region: while it holds a big share there,
brokers offer fewer premium loads on lanes starting there, and pay less for them. Every load the company delivers
from a rival's region takes some of that share back. Once a week each rival earns from its share and pays for its
trucks; one that runs out of money goes broke, and the Owner can buy it out (its trucks join the fleet) for a few
weeks before it closes for good. A big world event (worldevents.py) in a rival's home region costs it share and cash once,
its share doesn't grow while the event lasts, and loads delivered from there take twice as much of it. The Rivals page shows everyone's market share week by week."""
import random
import time

from flask import Blueprint, abort, flash, redirect, render_template, url_for

from . import db
from .auth import game_scope, login_required, user

bp = Blueprint("rivals", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rivals (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, name TEXT NOT NULL, home TEXT NOT NULL DEFAULT '',
    fleet INTEGER NOT NULL DEFAULT 5, cash REAL NOT NULL DEFAULT 0, share REAL NOT NULL DEFAULT 0.2,
    status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, broke_at REAL, ended_at REAL);
CREATE TABLE IF NOT EXISTS rival_history (
    rival_id INTEGER NOT NULL, week TEXT NOT NULL, share REAL NOT NULL, ours REAL NOT NULL DEFAULT 0,
    fleet INTEGER NOT NULL DEFAULT 0, cash REAL NOT NULL DEFAULT 0, PRIMARY KEY (rival_id, week));
"""
FEWEST, MOST = 3, 10        # rivals per game
DAY = 86400
WEEK = 7 * DAY
PUSH = 0.01                # share a rival loses for each load the company delivers from its home region
HIT = 0.02                 # share a world event at its home costs a rival, for each step of its strength
HIT_CASH = 400.0           # and money, for each truck
DRIFT = (0.005, 0.03)      # share a rival wins back each week
SHARE_MIN, SHARE_MAX = 0.02, 0.6
DOMINATES = 0.3            # from this share up, broker offers there get rarer and cheaper
WEEK_REV = 9000.0          # what one truck earns a rival in a week at a 100% share
WEEK_COST = 1800.0         # what one truck costs a rival in a week
TRUCK_PRICE = 60000.0      # a rival buys a truck at this; the buyout values its trucks at BUYOUT_SHARE of it
BUYOUT_SHARE = 0.4
BUY_TRUCKS_MAX = 10        # trucks a buyout adds to the fleet at most
GRACE_WEEKS = 4            # a broke rival can be bought for this long
LOADS_PER_TRUCK = 3        # a rival truck's loads a week, for "your share" against it

FIRST = ("Iron", "Blue", "Lone", "Red", "Silver", "Prairie", "Summit", "Atlas", "Eagle", "Northern", "Golden", "Rapid")
LAST = ("Haulage", "Freight", "Logistics", "Transport", "Carriers", "Express", "Lines", "Cargo")
FALLBACK = {"ats": ("California", "Nevada", "Arizona", "Oregon", "Washington", "Texas", "Utah", "Idaho"),
            "ets2": ("Germany", "France", "Poland", "Italy", "Netherlands", "Czechia", "Austria", "Sweden")}


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()
    from . import rivalsites
    c = db.conn()
    if "event_id" not in {r[1] for r in c.execute("PRAGMA table_info(rivals)")}:
        c.execute("ALTER TABLE rivals ADD COLUMN event_id INTEGER")      # the world event that slowed it down last
        c.execute("ALTER TABLE rivals ADD COLUMN event_share REAL NOT NULL DEFAULT 0")
        c.commit()
    rivalsites.init()                                   # adds a column


def on():
    return db.setting("rivals_on", "1") == "1"


def week_key(t=None):
    import datetime as dt
    iso = dt.date.fromtimestamp(t or time.time()).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _regions(game):
    from . import marketing
    try:
        regs = marketing.regions(game)
    except Exception:  # noqa: BLE001  # the bundled lists are missing: use a fixed few
        regs = []
    return list(regs) or list(FALLBACK[game])


def region_of(game, city):
    from . import marketing
    try:
        return marketing.region_of(game, city)
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------------------------------------------ setting up
def seed(game, now=None, rng=None):
    """Make this game's rivals the first time (rivals_count of them). Returns how many were made."""
    if db.val("SELECT COUNT(*) FROM rivals WHERE game=?", (game,), 0):
        return 0
    rng = rng or random.Random(f"fmp-rivals-{game}-{db.setting('company_name', '')}")  # nosec B311  # game randomness, not security
    return _make(game, wanted(), now or time.time(), rng)


def wanted():
    return int(min(MOST, max(FEWEST, db.setting_f("rivals_count", 4))))


def top_up(now=None):
    """The number in Settings went up: new rivals join until there are that many in each game. One that was bought or
    closed isn't replaced by itself, and a lower number takes nobody away. Returns how many joined."""
    n, had = wanted(), db.setting("rivals_counted", "")
    if had == str(n):
        return 0
    db.set_setting("rivals_counted", str(n))
    if n <= int(had or 5):                                  # never counted: 5 was the most there could be before
        return 0
    now, made = now or time.time(), 0
    for game in ("ats", "ets2"):
        there = db.val("SELECT COUNT(*) FROM rivals WHERE game=? AND status IN ('active','broke')", (game,), 0)
        made += _make(game, n - there, now, random.Random())      # nosec B311  # game randomness, not security
    if made:
        _tell_owner(f"{made} new rival compan{'y has' if made == 1 else 'ies have'} started up.", "info")
    return made


def _make(game, n, now, rng):
    """n new rivals, in regions no rival has yet as long as there are any."""
    regs = _regions(game)
    rng.shuffle(regs)
    taken = {r["home"] for r in db.q("SELECT home FROM rivals WHERE game=? AND status IN ('active','broke')", (game,))}
    regs.sort(key=lambda r: r in taken)
    used = {r["name"] for r in db.q("SELECT name FROM rivals WHERE game=?", (game,))}
    for i in range(n):
        while True:
            name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
            if name not in used:
                used.add(name)
                break
        fleet = rng.randint(5, 30)
        db.insert("rivals", game=game, name=name, home=regs[i % len(regs)], fleet=fleet,
                  cash=round(fleet * rng.uniform(4000, 15000), -2), share=round(rng.uniform(0.15, 0.4), 3),
                  status="active", created_at=now)
    return max(0, n)


def active(game=None):
    if game:
        return db.q("SELECT * FROM rivals WHERE status='active' AND game=? ORDER BY share DESC", (game,))
    return db.q("SELECT * FROM rivals WHERE status='active' ORDER BY game, share DESC")


# ------------------------------------------------------------------------------------------------ the market
def squeeze(game, city):
    """The biggest share an active rival holds in this city's region (0 when none, or rivals are off)."""
    if not on() or not city:
        return 0.0
    reg = region_of(game, city)
    if not reg:
        return 0.0
    return db.val("SELECT MAX(share) FROM rivals WHERE status='active' AND game=? AND LOWER(home)=LOWER(?)",
                  (game, reg), 0.0) or 0.0


def weight_at(s):
    """What a rival's share of its region does to how often brokers offer loads there, against none (1.0)."""
    return max(0.2, 1.0 - s) if s >= DOMINATES else 1.0


def premium_at(s):
    """And to what their premium is worth."""
    return max(0.6, 1.0 - (s - DOMINATES + 0.1)) if s >= DOMINATES else 1.0


def offer_weight(game, city):
    """How likely a broker lane from this city comes up, against one with no rival there (1.0)."""
    return weight_at(squeeze(game, city))


def premium_factor(game, city):
    """What a broker premium on a lane from this city is worth against one with no rival there."""
    return premium_at(squeeze(game, city))


def hit(e):
    """A big world event begins: the rivals at home in its area lose part of their share and pay for the damage. Returns how many."""
    if not on():
        return 0
    from . import worldevents as we
    places = {we.SAME.get(p, p).lower() for p in we.json.loads(e["places"])}
    rows = [r for r in active(e["game"]) if we.SAME.get(r["home"], r["home"]).lower() in places]
    for r in rows:
        lost = round(min(HIT * e["strength"], max(0.0, r["share"] - SHARE_MIN)), 4)
        db.update("rivals", r["id"], share=round(r["share"] - lost, 4), cash=round(r["cash"] - HIT_CASH * e["strength"] * r["fleet"], 2), event_id=e["id"], event_share=lost)
    if rows:
        _tell_owner(f"{we.KINDS[e['kind']]['icon']} {', '.join(r['name'] for r in rows)}: slowed down by the {we.KINDS[e['kind']]['name'].lower()} in {we.area(e)}. Loads you deliver from there take twice as much of their share.", "info", game=e["game"])
    return len(rows)


def slowed(eid):
    """The rivals an event slowed down: [{id, name, lost: share in percent}]."""
    return [{"id": r["id"], "name": r["name"], "lost": round(r["event_share"] * 100, 1)} for r in db.q("SELECT id, name, event_share FROM rivals WHERE event_id=? AND status!='closed' ORDER BY name", (eid,))]


def held_up():
    """{rival id: the event} of the rivals whose home a big world event is in right now."""
    from . import worldevents as we
    now = {e["id"]: e for e in we._going() if e["big"] and e["stage"] == "on"}
    return {r["id"]: now[r["event_id"]] for r in db.q("SELECT id, event_id FROM rivals WHERE status='active' AND event_id IS NOT NULL") if r["event_id"] in now} if now else {}


def on_delivery(job):
    """A delivered load from a rival's home region takes share from it. Returns the rivals pushed back."""
    if not on() or not job:
        return []
    game = job.get("game") or "ats"
    reg = region_of(game, job.get("source_city") or "")
    if not reg:
        return []
    near = db.q("SELECT * FROM rivals WHERE status='active' AND game=? AND LOWER(home)=LOWER(?)", (game, reg))
    slow = held_up() if near else {}
    for r in near:
        db.update("rivals", r["id"], share=round(max(SHARE_MIN, r["share"] - PUSH * (2 if r["id"] in slow else 1)), 4))
    return [r["id"] for r in near]


def _our_loads(game, home, since, until):
    n = 0
    for r in db.q("SELECT source_city FROM jobs WHERE status='delivered' AND COALESCE(game,'ats')=? AND finished_at>=? "
                  "AND finished_at<?", (game, since, until)):
        if region_of(game, r["source_city"] or "").lower() == home.lower():
            n += 1
    return n


def week(now=None, rng=None):
    """One week of the rivals' business: share drifts back, cash in and out, trucks bought, the broke and the closed.
    Returns the number of rivals moved."""
    now = now or time.time()
    rng = rng or random.Random(f"fmp-rivals-week-{int(now // WEEK)}")  # nosec B311  # game randomness, not security
    key = week_key(now)
    moved = 0
    from . import reports, rivalshares, rivalsites
    slow = held_up()
    for r in db.q("SELECT * FROM rivals WHERE status IN ('active','broke') ORDER BY id"):
        if r["status"] == "broke":
            if now - (r["broke_at"] or now) >= GRACE_WEEKS * WEEK:
                db.update("rivals", r["id"], status="closed", ended_at=now)
                lost = rivalshares.closed(r)
                rivalsites.gone(r["id"])
                _tell_owner(f"{r['name']} has closed down. Its trucks were sold at auction."
                            + (f" Your shares in it are worth nothing: {reports.money_txt(lost)} lost." if lost else ""), "warn" if lost else "info")
            continue
        drift = rng.uniform(*DRIFT)
        share = min(SHARE_MAX, r["share"] + (0 if r["id"] in slow else drift))
        cash = r["cash"] + r["fleet"] * (WEEK_REV * share - WEEK_COST)
        fleet = r["fleet"]
        if cash > TRUCK_PRICE * 1.5 and fleet < 60:
            fleet += 1
            cash -= TRUCK_PRICE
        cash = rivalsites.week(r, cash, rng, now)
        ours = _our_loads(r["game"], r["home"], now - WEEK, now)
        theirs = fleet * share * LOADS_PER_TRUCK
        upd = {"share": round(share, 4), "cash": round(cash, 2), "fleet": fleet}
        if cash < 0:
            upd.update(status="broke", broke_at=now)
            _tell_owner(f"💥 {r['name']} ({r['home']}, {r['game'].upper()}) has gone broke. You can buy it out, "
                        f"{fleet} trucks included, for {reports.money_txt(rivalshares.rest(r, buyout_price({**r, **upd})))} in the next "
                        f"{GRACE_WEEKS} weeks.", "warn")
            from . import economy
            economy.webhook("achievement", f"💥 Rival {r['name']} has gone broke in {r['home']}.")
        db.update("rivals", r["id"], **upd)
        db.ex("INSERT OR REPLACE INTO rival_history(rival_id, week, share, ours, fleet, cash) VALUES (?,?,?,?,?,?)",
              (r["id"], key, upd["share"], round(ours / (ours + theirs), 4) if ours + theirs else 0, fleet, upd["cash"]))
        moved += 1
    return moved


def _tell_owner(text, kind, game=None):
    from .auth import follows
    cond, args = follows(game) if game else ("", ())
    for m in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'" + cond, args):        # nosec B608  # follows() is a fixed fragment
        db.notify(m["id"], text, "/rivals", kind)


def process(now=None):
    """From the background loop: make the rivals the first time, then one week of business every 7 days."""
    if not on():
        return 0
    now = now or time.time()
    for g in ("ats", "ets2"):
        seed(g, now)
    top_up(now)
    from . import rivalsites
    rivalsites.process(now)
    last = db.setting_f("rivals_last_week", 0.0)
    if not last:
        db.set_setting("rivals_last_week", str(now))
        return 0
    if now - last < WEEK:
        return 0
    db.set_setting("rivals_last_week", str(now))
    return week(now)


# ------------------------------------------------------------------------------------------------ buyouts
def buyout_price(r):
    """A broke rival's price: its trucks and its sites at a fraction of new, less nothing (its debts die with it), at least 10,000."""
    from . import rivalsites
    return round(max(10000.0, r["fleet"] * TRUCK_PRICE * BUYOUT_SHARE + rivalsites.value(r["id"], BUYOUT_SHARE)), -2)


def buy(rid, uid, now=None):
    """The Owner buys a broke rival: the company pays, up to BUY_TRUCKS_MAX of its trucks join the fleet, and its
    region is the company's. The part it owns shares of isn't paid again. Returns (ok, message)."""
    from . import economy, reports, rivalshares, rivalsites
    now = now or time.time()
    r = db.one("SELECT * FROM rivals WHERE id=?", (rid,))
    if not r or r["status"] != "broke":
        return False, "Only a rival that has gone broke can be bought."
    from . import bankruptcy
    if bankruptcy.blocked("buy another company"):
        return False, bankruptcy.blocked("buy another company")
    price = rivalshares.rest(r, buyout_price(r))
    if economy.balance() < price:
        return False, f"The company needs {reports.money_txt(price)} to buy {r['name']}."
    cur = db.conn().execute("UPDATE rivals SET status='bought', ended_at=? WHERE id=? AND status='broke'", (now, rid))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, "That rival was already bought."
    economy.post("rival buyout", -price, f"Bought out {r['name']} ({r['home']})")
    rivalshares.used_up(r, "rival buyout", f"Bought out {r['name']}: the shares owned before")
    n = min(BUY_TRUCKS_MAX, max(1, r["fleet"]))
    for i in range(n):
        db.insert("trucks", brand=r["name"], model=f"Ex-fleet #{i + 1}", game=r["game"], status="active",
                  purchase_price=round(price / n, 2), notes=f"From the buyout of {r['name']}", created_at=now)
    more = rivalsites.join(r, now, BUYOUT_SHARE)
    db.audit(uid, "rival buyout", f"{r['name']} for {price:.2f}, {n} trucks")
    economy.webhook("achievement", f"🤝 {db.setting('company_name') or 'The company'} bought out {r['name']}, "
                                   f"{n} trucks included.")
    return True, f"You bought {r['name']} for {reports.money_txt(price)}. {n} truck{'' if n == 1 else 's'} joined the fleet." + more


# ------------------------------------------------------------------------------------------------ page
def history(rid, weeks=12):
    return list(reversed(db.q("SELECT * FROM rival_history WHERE rival_id=? ORDER BY week DESC LIMIT ?", (rid, weeks))))


@bp.route("/rivals")
@login_required
def page():
    from . import rivalresearch, rivalshares, rivalsites, worldevents
    games, slow, known = {}, held_up(), rivalresearch.latest()
    scope = game_scope()     # ATS only / ETS2 only in the top bar shows just that game's rivals
    for g in ((scope,) if scope else ("ats", "ets2")):
        rows = db.q("SELECT * FROM rivals WHERE game=? AND status!='closed' ORDER BY status='active' DESC, share DESC",
                    (g,))
        for r in rows:
            r["history"], r["report"] = history(r["id"]), known.get(r["id"])
            r["sites"] = rivalsites.of(r["id"])
            r["price"] = rivalshares.rest(r, buyout_price(r)) if r["status"] == "broke" else None
            r["stock"] = rivalshares.view(r) if r["status"] in ("active", "broke") else None
            e = slow.get(r["id"])
            r["event"] = {"icon": worldevents.KINDS[e["kind"]]["icon"], "name": worldevents.KINDS[e["kind"]]["name"], "lost": round(r["event_share"] * 100, 1)} if e else None
            r["dominates"] = r["status"] == "active" and r["share"] >= DOMINATES
        if rows:
            games[g] = rows
    from . import economy
    return render_template("rivals.html", games=games, on=on(), dominates=DOMINATES, grace=GRACE_WEEKS,
                           balance=economy.balance(), SHARES=rivalshares.SHARES, NEED=rivalshares.NEED, RUNUP=rivalshares.RUNUP, FEE=rivalshares.FEE)


@bp.route("/rivals/<int:rid>/buy", methods=["POST"])
@login_required(role="owner")
def buy_view(rid):
    if not db.val("SELECT 1 FROM rivals WHERE id=?", (rid,)):
        abort(404)
    ok, msg = buy(rid, user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("rivals.page"))
