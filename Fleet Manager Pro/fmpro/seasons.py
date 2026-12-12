"""VTC seasons: each calendar quarter is a season with standings for loads, distance, revenue, Safety and kudos.
When a quarter ends, the top three in each category get a season badge and XP (gold, silver, bronze), the Hall of
Fame records them, and Discord gets one post (through the achievement webhook setting). A cash bonus for the
winners is optional: it waits on the Seasons page until the Owner approves or skips it. A new quarter starts the
standings from zero by itself."""
import datetime as dt
import time

from flask import Blueprint, flash, redirect, render_template, url_for

from . import db
from .auth import login_required, user

bp = Blueprint("seasons", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS season_awards (
    season TEXT NOT NULL, category TEXT NOT NULL, place INTEGER NOT NULL, user_id INTEGER NOT NULL,
    value REAL NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0, bonus REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (season, category, place));
CREATE TABLE IF NOT EXISTS season_closes (
    season TEXT PRIMARY KEY, closed_at REAL NOT NULL, bonus_status TEXT NOT NULL DEFAULT 'none',
    bonus_total REAL NOT NULL DEFAULT 0, decided_by INTEGER, decided_at REAL);
"""
# key: (label, value SQL over jobs j, unit kind, minimum loads to be ranked)
CATEGORIES = {
    "loads": ("Loads", "COUNT(*)", "count"),
    "distance": ("Distance", "COALESCE(SUM(j.driven_km), 0)", "dist"),
    "revenue": ("Revenue", "COALESCE(SUM(j.revenue), 0)", "money"),
    "safety": ("Safety", None, "pct"),
    "kudos": ("Kudos", None, "count"),
}
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
XP_SHARE = {1: 1.0, 2: 0.6, 3: 0.3}
SAFETY_MIN_LOADS = 3       # Safety needs a few loads to mean anything


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("seasons_on", "1") == "1"


# ------------------------------------------------------------------------------------------------ periods
def season_key(t=None):
    d = dt.datetime.fromtimestamp(t or time.time())
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def bounds(key):
    """(start, end, label) of a season 'YYYY-Qn' on this PC's clock. ValueError when it isn't one."""
    y, q = key.split("-Q")
    y, q = int(y), int(q)
    if not (2000 <= y <= 2100 and 1 <= q <= 4):
        raise ValueError(key)
    m = (q - 1) * 3 + 1
    start = dt.datetime(y, m, 1).timestamp()
    end = dt.datetime(y + (q == 4), (m + 3 - 1) % 12 + 1, 1).timestamp()
    return start, end, f"Season {y} Q{q}"


def prev_season(key):
    y, q = key.split("-Q")
    y, q = int(y), int(q)
    return f"{y - (q == 1)}-Q{(q - 2) % 4 + 1}"


# ------------------------------------------------------------------------------------------------ standings
def standings(key=None, n=10):
    """{category: [rows best first]} for a season. Each row: id, display_name, color, value, loads."""
    key = key or season_key()
    start, end, _l = bounds(key)
    from .pages import METRICS
    base = ("FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.status='delivered' AND j.finished_at>=? "
            "AND j.finished_at<? AND u.status!='removed' GROUP BY u.id")
    out = {}
    for cat, (label, sql, _kind) in CATEGORIES.items():
        if cat == "kudos":
            rows = db.q("""SELECT u.id, u.display_name, u.color, COUNT(*) value, 0 loads FROM kudos k
                           JOIN users u ON u.id=k.to_id WHERE k.created_at>=? AND k.created_at<? AND u.status!='removed'
                           GROUP BY u.id ORDER BY value DESC, u.display_name COLLATE NOCASE LIMIT ?""", (start, end, n))
        elif cat == "safety":
            rows = db.q(f"SELECT u.id, u.display_name, u.color, {METRICS['safety'][1]} value, COUNT(*) loads {base} "  # nosec B608  # fixed SQL fragments
                        f"HAVING COUNT(*) >= ? ORDER BY value DESC, loads DESC LIMIT ?", (start, end, SAFETY_MIN_LOADS, n))
        else:
            rows = db.q(f"SELECT u.id, u.display_name, u.color, {sql} value, COUNT(*) loads {base} "  # nosec B608  # fixed SQL fragments
                        f"ORDER BY value DESC, loads DESC LIMIT ?", (start, end, n))
        out[cat] = [r for r in rows if (r["value"] or 0) > 0]
    return out


def my_places(uid, key=None):
    """{category: place} where this member stands in the top 10 this season."""
    return {cat: i + 1 for cat, rows in standings(key).items() for i, r in enumerate(rows) if r["id"] == uid}


# ------------------------------------------------------------------------------------------------ closing a season
def close(key, now=None):
    """Award a finished season once: badges and XP for the top 3 of each category, a Hall of Fame entry, one
    Discord post, and a pending cash bonus when one is set. Returns the number of awards (0 if already closed)."""
    if db.val("SELECT 1 FROM season_closes WHERE season=?", (key,)):
        return 0
    now = now or time.time()
    _s, end, label = bounds(key)
    if now < end:
        return 0
    from . import economy
    xp_top = int(db.setting_f("season_xp", 1000))
    bonus_top = max(0.0, db.setting_f("season_bonus", 0))
    table = standings(key, 3)
    awards, bonus_total, lines = 0, 0.0, []
    for cat, rows in table.items():
        names = []
        for place, r in enumerate(rows[:3], start=1):
            xp = int(round(xp_top * XP_SHARE[place]))
            bonus = round(bonus_top * XP_SHARE[place], 2) if bonus_top > 0 else 0.0
            db.ex("INSERT OR IGNORE INTO season_awards(season, category, place, user_id, value, xp, bonus) "
                  "VALUES (?,?,?,?,?,?,?)", (key, cat, place, r["id"], r["value"] or 0, xp, bonus))
            if xp > 0:
                economy.add_xp(r["id"], xp, f"{label}: {CATEGORIES[cat][0]} #{place}")
            db.notify(r["id"], f"{MEDALS[place]} {label}: you finished #{place} in {CATEGORIES[cat][0]}!"
                               + (f" (+{xp} XP)" if xp > 0 else ""), "/seasons#hall", "success")
            bonus_total += bonus
            awards += 1
            names.append(f"{MEDALS[place]} {r['display_name']}")
        if names:
            lines.append(f"**{CATEGORIES[cat][0]}**: " + ", ".join(names))
    status = "pending" if bonus_total > 0 else "none"
    db.insert("season_closes", season=key, closed_at=now, bonus_status=status, bonus_total=round(bonus_total, 2))
    for uid in {r["user_id"] for r in db.q("SELECT user_id FROM season_awards WHERE season=?", (key,))}:
        economy.check_achievements(uid)
    if lines:
        economy.webhook("achievement", f"🏁 {label} is over! Hall of Fame:\n" + "\n".join(lines))
    if status == "pending":
        for m in db.q("SELECT id FROM users WHERE role='owner' AND status!='removed'"):
            db.notify(m["id"], f"{label} closed. Season bonuses of {economy_money(bonus_total)} are waiting for "
                               "your approval.", "/seasons#bonus", "info")
    db.audit(None, "season", f"{label} closed: {awards} awards, bonus {bonus_total:.2f} ({status})")
    return awards


def economy_money(v):
    from . import reports
    return reports.money_txt(v)


def process(now=None):
    """From the background loop: close the season that just ended."""
    if not on():
        return 0
    return close(prev_season(season_key(now)), now)


def decide_bonus(key, approve, uid):
    """The Owner pays (bank.earn, held to payday, taken from the company) or skips a season's pending bonus.
    Returns (ok, message)."""
    c = db.one("SELECT * FROM season_closes WHERE season=?", (key,))
    if not c or c["bonus_status"] != "pending":
        return False, "There's no season bonus waiting for approval."
    from . import bank, economy
    _s, _e, label = bounds(key)
    if not approve:
        db.ex("UPDATE season_closes SET bonus_status='skipped', decided_by=?, decided_at=? WHERE season=? "
              "AND bonus_status='pending'", (uid, time.time(), key))
        return True, f"{label} bonuses skipped. Nothing was paid."
    cur = db.conn().execute("UPDATE season_closes SET bonus_status='paid', decided_by=?, decided_at=? WHERE season=? "
                            "AND bonus_status='pending'", (uid, time.time(), key))
    db.conn().commit()
    if cur.rowcount != 1:
        return False, "That bonus was already decided."
    total = 0.0
    for a in db.q("SELECT * FROM season_awards WHERE season=? AND bonus>0", (key,)):
        bank.earn(a["user_id"], a["bonus"], f"{label} bonus: {CATEGORIES[a['category']][0]} #{a['place']}")
        db.notify(a["user_id"], f"💰 {label} bonus: {economy_money(a['bonus'])} for #{a['place']} in "
                                f"{CATEGORIES[a['category']][0]}. It comes with your next pay.", "/bank", "success")
        total += a["bonus"]
    if total:
        economy.post("season bonus", -round(total, 2), f"{label} bonuses")
    return True, f"{label} bonuses paid: {economy_money(total)}."


def hall_of_fame(n=8):
    """[{season, label, categories: {cat: [awards]}, close}] newest first."""
    seasons = [r["season"] for r in db.q("SELECT season FROM season_closes ORDER BY season DESC LIMIT ?", (n,))]
    out = []
    for s in seasons:
        rows = db.q("""SELECT a.*, u.display_name, u.color FROM season_awards a JOIN users u ON u.id=a.user_id
                       WHERE a.season=? ORDER BY a.category, a.place""", (s,))
        cats = {}
        for r in rows:
            cats.setdefault(r["category"], []).append(r)
        out.append({"season": s, "label": bounds(s)[2], "categories": cats,
                    "close": db.one("SELECT * FROM season_closes WHERE season=?", (s,))})
    return out


def badges(uid):
    """Season medals for a profile: [{season label, category label, place, medal}]."""
    return [{"label": bounds(r["season"])[2], "category": CATEGORIES.get(r["category"], (r["category"],))[0],
             "place": r["place"], "medal": MEDALS[r["place"]]}
            for r in db.q("SELECT * FROM season_awards WHERE user_id=? ORDER BY season DESC, place", (uid,))]


@bp.route("/seasons")
@login_required
def page():
    key = season_key()
    start, end, label = bounds(key)
    now = time.time()
    return render_template("seasons.html", key=key, label=label, table=standings(key), cats=CATEGORIES,
                           days_left=max(0, int((end - now) // 86400) + 1), hall=hall_of_fame(), on=on(),
                           medals=MEDALS, mine=my_places(user()["id"], key),
                           pending=db.q("SELECT * FROM season_closes WHERE bonus_status='pending' ORDER BY season"),
                           bounds=bounds)


@bp.route("/seasons/<key>/bonus/<what>", methods=["POST"])
@login_required(role="owner")
def bonus_view(key, what):
    if what not in ("approve", "skip"):
        return "Not found", 404
    try:
        bounds(key)
    except (ValueError, TypeError):
        return "Not found", 404
    ok, msg = decide_bonus(key, what == "approve", user()["id"])
    if ok:
        db.audit(user()["id"], "season bonus", f"{key}: {what}")
    flash(msg, "success" if ok else "error")
    return redirect(url_for("seasons.page") + "#bonus")
