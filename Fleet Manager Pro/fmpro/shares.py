"""Going public (2.2.07): an IPO, a weekly share price, driver stock options and quarterly dividends.

- The company has SHARES shares. Once it is big enough (IPO_MIN_LOADS delivered loads, a book value of IPO_MIN_BOOK
  and money in the bank) the Owner can float FLOAT of them; outside investors pay the IPO price into the company.
- Every week the price is worked out again: book value (company cash plus what a dealer pays for the trucks) per
  share, times a growth factor (profit of the last 4 weeks against the 4 before), times the safety rating's factor,
  times a little market noise (fixed per week, so it can't be rerolled).
- The Owner grants a driver stock options: a number of shares at today's price (the strike) that vest after
  VEST_DAYS. A vested option is exercised and sold at once: the driver gets (price - strike) x shares into their own
  bank account, paid by the company. Under water (price at or below the strike) it can't be exercised.
- Each quarter the earnings are recorded and the admins told. The Owner may declare a dividend per share: the outside
  investors' part leaves the company; the Owner's part goes to the Owner's own bank account, as a dividend.

Trading shares between companies would need the License Host and isn't part of this.
"""
import random
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import db
from .auth import can, login_required, user

bp = Blueprint("shares", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS share_prices (week TEXT PRIMARY KEY, price REAL NOT NULL, book REAL NOT NULL,
    growth REAL NOT NULL DEFAULT 1, safety REAL NOT NULL DEFAULT 1, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS share_options (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, shares INTEGER NOT NULL, strike REAL NOT NULL,
    granted_by INTEGER, granted_at REAL NOT NULL, vests_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'granted',
    exercised_at REAL, price REAL, gain REAL);
CREATE INDEX IF NOT EXISTS share_options_user ON share_options(user_id, status);
CREATE TABLE IF NOT EXISTS share_quarters (quarter TEXT PRIMARY KEY, profit REAL NOT NULL, eps REAL NOT NULL,
    price REAL NOT NULL DEFAULT 0, dividend REAL, created_at REAL NOT NULL, paid_at REAL);
"""
DAY = 86400
WEEK = 7 * DAY
SHARES = 1_000_000
FLOAT = 0.2
IPO_MIN_LOADS = 100
IPO_MIN_BOOK = 250000.0
VEST_DAYS = 90
OPTION_MAX = 20000          # shares one grant may cover
OPTIONS_POOL = 0.05         # share of the company all open options may cover together
SAFETY = {"satisfactory": 1.05, "conditional": 0.95, "unsatisfactory": 0.8, "none": 1.0}
GROWTH_MIN, GROWTH_MAX = 0.7, 1.4


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("shares_on", "1") != "0"


def public():
    return bool(db.setting_f("shares_ipo_at", 0.0))


def week_key(t=None):
    import datetime as dt
    iso = dt.date.fromtimestamp(t or time.time()).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def quarter_key(t=None):
    lt = time.localtime(t or time.time())
    return f"{lt.tm_year}-Q{(lt.tm_mon - 1) // 3 + 1}"


def quarter_bounds(key):
    y, q = int(key[:4]), int(key[-1])
    start = time.mktime((y, 3 * (q - 1) + 1, 1, 0, 0, 0, 0, 1, -1))
    end = time.mktime((y + (q == 4), 1 if q == 4 else 3 * q + 1, 1, 0, 0, 0, 0, 1, -1))
    return start, end


def prev_quarter(key):
    y, q = int(key[:4]), int(key[-1])
    return f"{y - 1}-Q4" if q == 1 else f"{y}-Q{q - 1}"


# ------------------------------------------------------------------------------------------------ valuation
def book_value():
    from . import cargomarket, economy, fleetplus, industries, rivalshares
    trucks = 0.0
    for t in db.q("SELECT * FROM trucks WHERE status IN ('active','maintenance')"):
        try:
            v = fleetplus.truck_value(t)
        except Exception:  # noqa: BLE001  # a truck the dealer can't price counts for nothing
            v = None
        trucks += v["offer"] if v else 0.0
    return round(economy.balance() + trucks + cargomarket.stock_value() + industries.value() + rivalshares.value(), 2)


def _profit(start, end):
    from . import reports
    return reports.ledger_totals(start, end)["profit"]


def growth(now=None):
    now = now or time.time()
    last, before = _profit(now - 4 * WEEK, now), _profit(now - 8 * WEEK, now - 4 * WEEK)
    if before <= 0:
        return 1.1 if last > 0 else (0.9 if last < 0 else 1.0)
    return round(min(GROWTH_MAX, max(GROWTH_MIN, 1 + (last - before) / abs(before) * 0.5)), 3)


def safety_factor():
    if db.setting("roadside_on", "1") == "0":
        return 1.0
    return SAFETY.get(db.setting("safety_rating", "none") or "none", 1.0)


def compute_price(now=None):
    now = now or time.time()
    book = book_value()
    g, s = growth(now), safety_factor()
    noise = random.Random(f"fmp-shares-{week_key(now)}").uniform(0.95, 1.05)  # nosec B311  # game randomness
    return {"price": round(max(0.01, book / SHARES * g * s * noise), 2), "book": book, "growth": g, "safety": s}


def price():
    """Today's share price: the last weekly one, or worked out now before the first."""
    p = db.val("SELECT price FROM share_prices ORDER BY created_at DESC LIMIT 1")
    return p if p else compute_price()["price"]


def record_price(now=None):
    now = now or time.time()
    p = compute_price(now)
    db.ex("INSERT OR REPLACE INTO share_prices(week, price, book, growth, safety, created_at) VALUES (?,?,?,?,?,?)",
          (week_key(now), p["price"], p["book"], p["growth"], p["safety"], now))
    return p


# ------------------------------------------------------------------------------------------------ the IPO
def eligibility():
    """[(label, ok, detail)] and whether all pass."""
    from . import economy, reports
    loads = db.val("SELECT COUNT(*) FROM jobs WHERE status='delivered'", (), 0)
    book = book_value()
    bal = economy.balance()
    checks = [(f"{IPO_MIN_LOADS} loads delivered", loads >= IPO_MIN_LOADS, f"{loads}"),
              (f"A book value of {reports.money_txt(IPO_MIN_BOOK)}", book >= IPO_MIN_BOOK, reports.money_txt(book)),
              ("Money in the bank", bal > 0, reports.money_txt(bal))]
    return checks, all(c[1] for c in checks)


def ipo(uid, now=None):
    from . import economy, reports
    now = now or time.time()
    if not on():
        return False, "Shares are off in Settings."
    if public():
        return False, "The company is already public."
    _checks, ok = eligibility()
    if not ok:
        return False, "The company doesn't meet the IPO requirements yet."
    p = record_price(now)
    raised = round(p["price"] * SHARES * FLOAT, 2)
    with db_lock():
        if public():
            return False, "The company is already public."
        db.set_setting("shares_ipo_at", str(now))
        db.set_setting("shares_ipo_price", str(p["price"]))
    economy.post("share issue", raised, f"IPO: {int(SHARES * FLOAT):,} shares at {p['price']:.2f}")
    db.audit(uid, "ipo", f"{int(SHARES * FLOAT)} shares at {p['price']:.2f}, raised {raised:.2f}")
    economy.webhook("achievement", f"🔔 {db.setting('company_name') or 'The company'} is now public.")
    return True, f"The company is public: {int(SHARES * FLOAT):,} shares sold at {reports.money_txt(p['price'], 2)}, raising {reports.money_txt(raised)}."


def db_lock():
    from . import bank
    return bank.lock


# ------------------------------------------------------------------------------------------------ options
def options_open():
    return db.val("SELECT SUM(shares) FROM share_options WHERE status='granted'", (), 0) or 0


def grant(uid, to_id, shares, now=None):
    now = now or time.time()
    if not public():
        return False, "Stock options can be granted once the company is public."
    try:
        n = int(shares)
    except (TypeError, ValueError):
        return False, "Enter a number of shares."
    if n < 1 or n > OPTION_MAX:
        return False, f"A grant covers 1 to {OPTION_MAX:,} shares."
    if options_open() + n > SHARES * OPTIONS_POOL:
        return False, f"Open options can cover at most {int(SHARES * OPTIONS_POOL):,} shares in all."
    m = db.one("SELECT id, display_name FROM users WHERE id=? AND status='active'", (to_id,))
    if not m:
        return False, "Pick an active member."
    strike = price()
    db.insert("share_options", user_id=m["id"], shares=n, strike=strike, granted_by=uid, granted_at=now,
              vests_at=now + VEST_DAYS * DAY, status="granted")
    db.notify(m["id"], f"📈 You were granted options on {n:,} shares at {strike:.2f}. They vest in {VEST_DAYS} days.",
              "/shares", "success")
    db.audit(uid, "stock options", f"{n} shares at {strike:.2f} to #{m['id']}")
    return True, f"Granted {m['display_name']} options on {n:,} shares at {strike:.2f}."


def exercise(oid, uid, now=None):
    from . import economy, reports
    now = now or time.time()
    o = db.one("SELECT * FROM share_options WHERE id=?", (oid,))
    if not o or o["user_id"] != uid or o["status"] != "granted":
        return False, "That option isn't yours to exercise."
    if o["vests_at"] > now:
        return False, "That option hasn't vested yet."
    p = price()
    gain = round((p - o["strike"]) * o["shares"], 2)
    if gain <= 0:
        return False, "The share price is at or below the strike: exercising would gain nothing."
    with db_lock():
        cur = db.conn().execute("UPDATE share_options SET status='exercised', exercised_at=?, price=?, gain=? "
                                "WHERE id=? AND status='granted'", (now, p, gain, oid))
        db.conn().commit()
        if cur.rowcount != 1:
            return False, "That option was already exercised."
        economy.post("stock options", -gain, f"{economy.user_name(uid)} exercised options on {o['shares']:,} shares")
        economy.post("stock options", gain, f"Options on {o['shares']:,} shares: {p:.2f} against a {o['strike']:.2f} strike",
                     account="driver", user_id=uid)
    db.audit(uid, "options exercised", f"#{oid}: {gain:.2f}")
    return True, f"You exercised and sold {o['shares']:,} shares: {reports.money_txt(gain, 2)} went into your bank account."


# ------------------------------------------------------------------------------------------------ dividends
def record_quarter(key, now=None):
    """The quarter's earnings (once). Returns the row or None when it was already recorded."""
    if db.val("SELECT 1 FROM share_quarters WHERE quarter=?", (key,)):
        return None
    profit = _profit(*quarter_bounds(key))
    eps = round(profit / SHARES, 4)
    db.ex("INSERT OR IGNORE INTO share_quarters(quarter, profit, eps, price, created_at) VALUES (?,?,?,?,?)",
          (key, profit, eps, price(), now or time.time()))
    from . import reports
    for m in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(m["id"], f"📊 {key} earnings: {reports.money_txt(profit)} profit, {eps:.4f} a share.", "/shares", "info")
    return db.one("SELECT * FROM share_quarters WHERE quarter=?", (key,))


def declare(key, uid, per_share, now=None):
    from . import economy, reports
    now = now or time.time()
    if not public():
        return False, "Dividends per share are paid once the company is public."
    from . import bankruptcy
    if bankruptcy.blocked("pay a dividend"):
        return False, bankruptcy.blocked("pay a dividend")
    q = db.one("SELECT * FROM share_quarters WHERE quarter=?", (key,))
    if not q:
        return False, "That quarter's earnings aren't in yet."
    if q["paid_at"]:
        return False, "That quarter's dividend was already paid."
    try:
        d = round(float(per_share), 4)
    except (TypeError, ValueError):
        return False, "Enter the dividend per share."
    if d <= 0 or d > 1000:
        return False, "Enter the dividend per share."
    total = round(d * SHARES, 2)
    outside, own = round(total * FLOAT, 2), round(total * (1 - FLOAT), 2)
    with db_lock():
        if economy.balance() < total:
            return False, f"A {d:.4f} dividend costs {reports.money_txt(total)}; the company doesn't have it."
        cur = db.conn().execute("UPDATE share_quarters SET dividend=?, paid_at=? WHERE quarter=? AND paid_at IS NULL",
                                (d, now, key))
        db.conn().commit()
        if cur.rowcount != 1:
            return False, "That quarter's dividend was already paid."
        economy.post("shareholder dividend", -outside, f"{key} dividend to outside shareholders ({d:.4f} a share)")
        economy.post("dividend", -own, f"{key} dividend on the Owner's shares")
        economy.post("dividend", own, f"{key} dividend on the Owner's shares", account="driver", user_id=uid)
    db.audit(uid, "share dividend", f"{key}: {d:.4f} a share, {total:.2f}")
    return True, (f"Paid {d:.4f} a share for {key}: {reports.money_txt(outside)} to outside shareholders and "
                  f"{reports.money_txt(own)} to you.")


# ------------------------------------------------------------------------------------------------ background
def process(now=None):
    """Weekly price, quarterly earnings. Returns what was done."""
    if not on() or not public():
        return None
    now = now or time.time()
    done = []
    if not db.val("SELECT 1 FROM share_prices WHERE week=?", (week_key(now),)):
        record_price(now)
        done.append("price")
    prev = prev_quarter(quarter_key(now))
    if quarter_bounds(prev)[1] > db.setting_f("shares_ipo_at", now) - 92 * DAY and record_quarter(prev, now):
        done.append("quarter")
    return done


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/shares")
@login_required
def page():
    me = user()
    checks, eligible = eligibility() if can("admin") and not public() else ([], False)
    hist = list(reversed(db.q("SELECT * FROM share_prices ORDER BY created_at DESC LIMIT 26")))
    mine = db.q("SELECT * FROM share_options WHERE user_id=? ORDER BY granted_at DESC", (me["id"],))
    p = price() if public() else None
    for o in mine:
        o["value"] = round(max(0.0, (p or 0) - o["strike"]) * o["shares"], 2)
    admin = can("admin")
    return render_template(
        "shares.html", on=on(), public=public(), price=p, hist=hist, mine=mine, now=time.time(), checks=checks,
        eligible=eligible, admin=admin, owner=can("owner"), SHARES=SHARES, FLOAT=FLOAT, VEST_DAYS=VEST_DAYS,
        ipo_price=db.setting_f("shares_ipo_price", 0.0),
        quarters=db.q("SELECT * FROM share_quarters ORDER BY quarter DESC LIMIT 8") if admin else [],
        grants=db.q("""SELECT o.*, u.display_name FROM share_options o JOIN users u ON u.id=o.user_id
                       ORDER BY o.granted_at DESC LIMIT 50""") if admin else [],
        members=db.q("SELECT id, display_name FROM users WHERE status='active' ORDER BY display_name") if admin else [],
        open_options=options_open() if admin else 0, pool=int(SHARES * OPTIONS_POOL))


def _back(ok, msg):
    flash(msg, "success" if ok else "error")
    return redirect(url_for("shares.page"))


@bp.route("/shares/ipo", methods=["POST"])
@login_required(role="owner")
def ipo_view():
    return _back(*ipo(user()["id"]))


@bp.route("/shares/options", methods=["POST"])
@login_required(role="owner")
def grant_view():
    try:
        to = int(request.form.get("user_id") or 0)
    except ValueError:
        to = 0
    return _back(*grant(user()["id"], to, request.form.get("shares")))


@bp.route("/shares/options/<int:oid>/exercise", methods=["POST"])
@login_required
def exercise_view(oid):
    return _back(*exercise(oid, user()["id"]))


@bp.route("/shares/dividend", methods=["POST"])
@login_required(role="owner")
def dividend_view():
    return _back(*declare((request.form.get("quarter") or "")[:7], user()["id"], request.form.get("per_share")))
