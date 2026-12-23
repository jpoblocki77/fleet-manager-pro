"""Marketing campaigns and community sponsorships: spending to make load brokers want the company.

Campaigns, per game:
  * Local (one state or country, 14 days): broker offers on lanes from there come about 4x as often and pay 10% more.
  * Regional (one state or country, 30 days): the same, at 20% more.
  * National (the whole game, 30 days): every lane pays 15% more.
While any campaign runs in a game, brokers there make an offer every hour, not every two hours. Each offer made thanks
to a campaign remembers it, so the page shows what the campaign brought in against what it cost.

Sponsorships (one-off): a gift to a cause gives reputation points that fade out over 90 days. Reputation (0-100)
raises every broker's premium and limit by up to 10%.

Ledger categories (kept on top of a linked save): "marketing", "sponsorship".
"""
import logging
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db, growth
from .auth import login_required, user

bp = Blueprint("marketing", __name__)
log = logging.getLogger("fmpro.finance")
DAY = 86400
FADE_DAYS = 90
REP_MAX_BONUS = 0.10
NATIONAL = "*"

# key: (name, price, days, premium boost, whole game)
LEVELS = {
    "local": ("Local", 2000.0, 14, 0.10, False),
    "regional": ("Regional", 5000.0, 30, 0.20, False),
    "national": ("National", 12000.0, 30, 0.15, True),
}
# key: (what, price, reputation points)
TIERS = {
    "local": ("A local food bank or little-league team", 1000.0, 5),
    "charity": ("A truckers' charity run", 5000.0, 20),
    "major": ("A highway safety foundation", 20000.0, 60),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS marketing_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, region TEXT NOT NULL, level TEXT NOT NULL,
    cost REAL NOT NULL, boost REAL NOT NULL, started_at REAL NOT NULL, ends_at REAL NOT NULL, by_user INTEGER);
CREATE TABLE IF NOT EXISTS sponsorships (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tier TEXT NOT NULL, cause TEXT NOT NULL, cost REAL NOT NULL,
    points REAL NOT NULL, created_at REAL NOT NULL, by_user INTEGER);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for col in ("campaign_id INTEGER", "needs TEXT"):          # the broker offers a campaign or a course brought
        try:
            c.execute(f"ALTER TABLE broker_offers ADD COLUMN {col}")
        except Exception:  # nosec B110  # the column is there already
            pass
    c.commit()


def on():
    return db.setting("growth_on", "1") != "0"


def regions(game):
    from . import fuel_prices
    return sorted({v for v in fuel_prices._data()[1].get(game, {}).values() if v})


def region_of(game, city):
    from . import fuel_prices
    return fuel_prices._data()[1].get(game, {}).get(fuel_prices._fold(city or "")) or ""


def running(now=None, game=None):
    now = now or time.time()
    if not on():
        return []
    if game:
        return db.q("SELECT * FROM marketing_campaigns WHERE started_at<=? AND ends_at>? AND game=?", (now, now, game))
    return db.q("SELECT * FROM marketing_campaigns WHERE started_at<=? AND ends_at>?", (now, now))


def boost(game, city, now=None):
    """(premium boost, campaign id) for a lane starting in that city: the best campaign covering it."""
    best = (0.0, None)
    reg = None
    for c in running(now, game):
        if c["region"] != NATIONAL:
            reg = region_of(game, city) if reg is None else reg
            if not reg or reg.lower() != c["region"].lower():
                continue
        if c["boost"] > best[0]:
            best = (c["boost"], c["id"])
    return best


def weight(game, city, now=None):
    """How much more often a lane from that city is picked for an offer: 4x in a Local or Regional campaign's area."""
    for c in running(now, game):
        if c["region"] != NATIONAL and region_of(game, city).lower() == c["region"].lower():
            return 4.0
    return 1.0


def offer_every(game, default, now=None):
    return min(default, 1) if running(now, game) else default


def reputation(now=None):
    """0-100: each sponsorship's points, fading to nothing over FADE_DAYS."""
    now = now or time.time()
    if not on():
        return 0.0
    total = 0.0
    for s in db.q("SELECT points, created_at FROM sponsorships WHERE created_at>?", (now - FADE_DAYS * DAY,)):
        total += s["points"] * max(0.0, 1 - (now - s["created_at"]) / (FADE_DAYS * DAY))
    return round(min(100.0, total), 1)


def rep_bonus(now=None):
    """What reputation adds to a broker's premium and limit (0..0.10)."""
    return round(REP_MAX_BONUS * reputation(now) / 100, 4)


def start(game, region, level, by=None, now=None):
    now = now or time.time()
    if game not in ("ats", "ets2"):
        return False, "Pick a game."
    if level not in LEVELS:
        return False, "Pick a campaign."
    name, cost, days, b, whole = LEVELS[level]
    if whole:
        region = NATIONAL
    else:
        match = [r for r in regions(game) if r.lower() == (region or "").strip().lower()]
        if not match:
            return False, "Pick a state or country to run the campaign in."
        region = match[0]
    for c in running(now, game):
        if c["region"] == region and c["level"] == level:
            return False, "That campaign is running already."
    cur = growth.cur()
    if growth.company_cash() < cost:
        return False, f"The company account doesn't have {cur}{cost:,.0f} for the campaign."
    where = f"all of {game.upper()}" if whole else f"{region} ({game.upper()})"
    db.insert("marketing_campaigns", game=game, region=region, level=level, cost=cost, boost=b, started_at=now,
              ends_at=now + days * DAY, by_user=by)
    growth.post("marketing", -cost, f"{name} marketing campaign: {where}, {days} days", now)
    return True, f"{name} campaign running in {where} for {days} days ({cur}{cost:,.0f})."


def sponsor(tier, cause="", by=None, now=None):
    now = now or time.time()
    if tier not in TIERS:
        return False, "Pick a sponsorship."
    what, cost, points = TIERS[tier]
    cause = (cause or "").strip()[:80] or what
    cur = growth.cur()
    if growth.company_cash() < cost:
        return False, f"The company account doesn't have {cur}{cost:,.0f} for the sponsorship."
    db.insert("sponsorships", tier=tier, cause=cause, cost=cost, points=points, created_at=now, by_user=by)
    growth.post("sponsorship", -cost, f"Sponsorship: {cause}", now)
    for d in growth.drivers():
        db.notify(d["id"], f"The company sponsored {cause}. Brokers have noticed.", "/marketing", "success")
    return True, f"Sponsored {cause} for {cur}{cost:,.0f}: reputation is {reputation(now):.0f} now."


def results(now=None):
    """Every campaign with what the broker loads it brought in paid."""
    now = now or time.time()
    out = []
    for c in db.q("SELECT * FROM marketing_campaigns ORDER BY started_at DESC LIMIT 30"):
        r = db.one("SELECT COUNT(*) n, SUM(CASE WHEN status='delivered' THEN 1 ELSE 0 END) loads, "
                   "SUM(CASE WHEN status='delivered' THEN premium ELSE 0 END) earned FROM broker_offers WHERE campaign_id=?",
                   (c["id"],))
        out.append(dict(c, label=LEVELS.get(c["level"], (c["level"],))[0], offers=r["n"] or 0, loads=r["loads"] or 0,
                        earned=round(r["earned"] or 0, 2), live=c["ends_at"] > now,
                        where="Whole game" if c["region"] == NATIONAL else c["region"]))
    return out


# ------------------------------------------------------------------------------------------- page
@bp.route("/marketing")
@login_required
def page():
    now = time.time()
    from .auth import game_scope
    scope = game_scope()                    # one game picked in Settings: only its regions and campaigns
    games = [scope] if scope else ([g for g in ("ats", "ets2") if regions(g)] or ["ats", "ets2"])
    spons = db.q("SELECT * FROM sponsorships ORDER BY created_at DESC LIMIT 20")
    for s in spons:
        s["now_points"] = round(s["points"] * max(0.0, 1 - (now - s["created_at"]) / (FADE_DAYS * DAY)), 1)
    return render_template("marketing.html", levels=LEVELS, tiers=TIERS, games=games,
                           regions={g: regions(g) for g in games}, campaigns=[c for c in results(now) if c["game"] in games], spons=spons,
                           rep=reputation(now), bonus=round(rep_bonus(now) * 100, 1), now=now, on=on(),
                           fade=FADE_DAYS)


@bp.route("/marketing/campaign", methods=["POST"])
@login_required(role="admin")
def campaign_view():
    ok, msg = start(request.form.get("game"), request.form.get("region"), request.form.get("level"), by=user()["id"])
    if ok:
        db.audit(user()["id"], "marketing campaign", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("marketing.page"))


@bp.route("/marketing/sponsor", methods=["POST"])
@login_required(role="admin")
def sponsor_view():
    ok, msg = sponsor(request.form.get("tier"), request.form.get("cause"), by=user()["id"])
    if ok:
        db.audit(user()["id"], "sponsorship", msg)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("marketing.page"))
