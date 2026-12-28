"""Company bankruptcy: a way back for a company that is far below zero. Off until the Owner turns it on (Settings,
Economy). It never happens by itself: only the Owner can file, typing the company's name.

* When: the company account, plus its reserve, its investments and the invoices customers still owe it, is at or past
  the limit below zero set by the Owner ("bankruptcy_limit", $50,000 to start with). The Owner is told once each time.
* Reorganize: everything is kept. The debt (what the account is below zero, what paying off the company's loans costs
  today, and the filing fee) is cut in half; the rest is paid in 26 weekly payments. The account restarts at zero.
* Close out: one truck and one garage are kept. The other trucks, trailers and garages are sold at 60% of their value,
  leased ones go back without a fee, the money pays what it can and the rest is forgiven. The account restarts at
  $10,000, plus anything the sale left over.
* A week the company can't pay counts as missed and nothing is taken. After 3 in a row the plan has failed: closing
  out is the only way on, and it doesn't have to wait or be past the limit.
* After filing: the credit score loses 120 points (180 for closing out), which fade over two years; no company loan
  for 13 weeks and at least 6 points more interest for 26 weeks after that; the delivery and
  customer reputations drop, so brokers and customers offer less until they recover; while a plan is being paid (or has
  failed) no owner or shareholder dividends and no buying of other companies; and 52 weeks before filing again.

Drivers' own money, homes and vehicles, and the pay they're owed, are other accounts and never touched. Everything is
booked in one transaction, after a backup. The game's save isn't changed: what's sold here is still in the save. The
money lines are kept on top of a linked save (savemoney.KEPT), so the next save doesn't bring the debt back.
"""
import json
import logging
import threading
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import bank, db, economy
from .auth import login_required, user

log = logging.getLogger("fmpro.finance")
bp = Blueprint("bankruptcy", __name__)

DAY = 86400
WEEK = 7 * DAY
FEE = 2500.0
FORGIVEN = 0.5                          # of the debt, when reorganizing
PLAN_WEEKS = 26
SALE_SHARE = 0.60                       # of its value, for what is sold when closing out
FRESH = 10000.0                         # what a closed-out company starts again with
MISSES = 3                              # missed payments in a row that end a plan
NO_LOANS_WEEKS = 13
DEAR_WEEKS, DEAR_APR = 26, 6.0          # after those: this many weeks at this many % points more
WAIT_WEEKS = 52
REP_HIT = {"reorganize": 25, "closeout": 35}            # delivery reputation points
CREDIT_HIT = {"reorganize": 120, "closeout": 180}       # credit score points, fading to nothing over this many weeks
CREDIT_WEEKS = 104
CUSTOMER_HIT = {"reorganize": 10, "closeout": 15}
KINDS = {"reorganize": "Reorganize", "closeout": "Close out and start over"}
_filing = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS bankruptcies (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, debt REAL NOT NULL, forgiven REAL NOT NULL DEFAULT 0,
    sold REAL NOT NULL DEFAULT 0, sold_items TEXT NOT NULL DEFAULT '[]', plan REAL NOT NULL DEFAULT 0,
    owed REAL NOT NULL DEFAULT 0, payment REAL NOT NULL DEFAULT 0, payments_made INTEGER NOT NULL DEFAULT 0,
    missed_row INTEGER NOT NULL DEFAULT 0, missed INTEGER NOT NULL DEFAULT 0, next_due REAL, filed_by INTEGER,
    filed_at REAL NOT NULL, closed_at REAL);
"""


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


def on():
    return db.setting("bankruptcy_on", "0") == "1"


def limit():
    """How far below zero the company has to be, as a positive number."""
    return max(0.0, db.setting_f("bankruptcy_limit", 50000.0))


def _cur(v, places=0):
    v = float(v or 0)
    return f"{'-' if v < 0 else ''}{db.setting('currency', '$') or '$'}{abs(v):,.{places}f}"


def last():
    return db.one("SELECT * FROM bankruptcies ORDER BY id DESC LIMIT 1")


def plan():
    """The plan being paid off, or one that failed and has to be closed out; None otherwise."""
    return db.one("SELECT * FROM bankruptcies WHERE status IN ('active','failed') ORDER BY id DESC LIMIT 1")


def money():
    """What the company has: {balance, reserve, invested, cargo, sites, rivals, invoices, position}. The position is all of them together."""
    from . import cargomarket, industries, investments, rivalshares
    units, paid = investments.holding()                     # the fund counts at today's price
    m = {"balance": economy.balance(), "reserve": investments.balance("reserve"),
         "invested": round(investments.balance("invest") - paid + units * investments.price(), 2),
         "cargo": cargomarket.stock_value(),                # what's in storage, at today's price
         "sites": industries.value(),                       # its farms and wells, at what they sell for
         "rivals": rivalshares.value(),                     # its shares in rival companies
         "invoices": round(db.val("SELECT SUM(amount) FROM ledger WHERE account='receivable'", (), 0.0) or 0.0, 2)}
    m["position"] = round(sum(m.values()), 2)
    return m


def past_limit(m=None):
    p = (m or money())["position"]
    return p < 0 and p <= -limit()


def why_not(kind, now=None):
    """Why this way of filing isn't open now, or "" when it is."""
    now = now or time.time()
    p = plan()
    if p and p["status"] == "failed":
        return "" if kind == "closeout" else "The payment plan failed, so closing out is the only way left."
    if not on():
        return "Bankruptcy is off in Settings, Economy."
    if p:
        return "The company is already paying off a plan."
    prev = last()
    if prev and now < prev["filed_at"] + WAIT_WEEKS * WEEK:
        day = time.strftime("%b %d, %Y", time.localtime(prev["filed_at"] + WAIT_WEEKS * WEEK))
        return f"The company filed less than {WAIT_WEEKS} weeks ago. It can file again from {day}."
    if not past_limit():
        return f"The company has to be {_cur(limit())} or more below zero, counting its reserve, investments, shares in rivals, cargo in storage, its own sites and unpaid invoices."
    return ""


# ------------------------------------------------------------------------------------------- what it holds back
def blocked(what):
    """A message when a plan (being paid or failed) stops this, or ""."""
    p = plan()
    if not p:
        return ""
    if p["status"] == "failed":
        return f"The company's bankruptcy plan failed, so it can't {what} until it is closed out."
    return f"The company is paying off its bankruptcy plan, so it can't {what} until that is paid."


def no_loans_until(now=None):
    """When the bank lends to the company again, or None when it does."""
    now = now or time.time()
    p, prev = plan(), last()
    if not prev:
        return None
    t = prev["filed_at"] + NO_LOANS_WEEKS * WEEK
    if now < t:
        return t
    return now if p and p["status"] == "failed" else None


def loan_note(now=None):
    """Why the bank won't lend, or ""."""
    t = no_loans_until(now)
    if not t:
        return ""
    p = plan()
    if p and p["status"] == "failed":
        return "The bank won't lend to the company until it is closed out: its bankruptcy plan failed."
    return f"The bank won't lend to the company until {time.strftime('%b %d, %Y', time.localtime(t))}, because of its bankruptcy."


def credit_hit(now=None):
    """(points off the company's credit score, when the bankruptcy behind them was filed), or None. The points fade
    evenly; with more than one filing the heaviest counts."""
    now = now or time.time()
    hits = [(round(CREDIT_HIT[r["kind"]] * (1 - max(0.0, now - r["filed_at"]) / (CREDIT_WEEKS * WEEK))), r["filed_at"])
            for r in db.q("SELECT kind, filed_at FROM bankruptcies")]
    best = max(hits, default=(0, 0))
    return best if best[0] > 0 else None


def extra_apr(now=None):
    """The % points added to a new company loan because of a bankruptcy."""
    prev = last()
    now = now or time.time()
    return DEAR_APR if prev and now < prev["filed_at"] + (NO_LOANS_WEEKS + DEAR_WEEKS) * WEEK else 0.0


# ------------------------------------------------------------------------------------------- what filing would do
def trucks():
    """The company's trucks, best first, each with `price`: what closing out sells it for (0 when it's leased)."""
    from . import fleetplus
    rows = db.q("SELECT * FROM trucks WHERE status NOT IN ('sold','returned') AND COALESCE(quick_job,0)=0")
    for t in rows:
        v = None if t.get("leased") else fleetplus.truck_value(t)
        t["price"] = round((v["offer"] if v else 0.0) * SALE_SHARE, 2)
        t["label"] = f"{t['brand'] or ''} {t['model'] or ''}".strip() + (f" ({t['plate']})" if t.get("plate") else "")
    owner = db.val("SELECT id FROM users WHERE role='owner' AND status!='removed' ORDER BY id LIMIT 1")
    return sorted(rows, key=lambda t: (t["assigned_user_id"] != owner or not owner, -t["price"], t["id"]))


def trailers():
    rows = db.q("SELECT * FROM trailers WHERE status NOT IN ('sold','returned') AND owner_user_id IS NULL "
                "AND (COALESCE(owned,1)=1 OR COALESCE(leased,0)=1) ORDER BY id")
    for t in rows:
        t["price"] = 0.0 if t.get("leased") else round((t["purchase_price"] or 0) * SALE_SHARE, 2)
    return rows


def garages():
    rows = db.q("SELECT * FROM garages ORDER BY slots DESC, purchase_price DESC, id")
    for g in rows:
        g["price"] = round((g["purchase_price"] or 0) * SALE_SHARE, 2)
    return rows


def _pick(rows, wanted):
    return next((r for r in rows if str(r["id"]) == str(wanted or "")), rows[0] if rows else None)


def debts(now=None, cash=None):
    """What is owed: {below, loans, plan, fee, debt}. cash: the company's balance to work from."""
    bal = economy.balance() if cash is None else cash
    loans = round(sum(economy.payoff_amount(x, now) for x in db.q("SELECT * FROM loans WHERE status='active'")), 2)
    p = plan()
    d = {"below": round(max(0.0, -bal), 2), "loans": loans, "plan": p["owed"] if p else 0.0, "fee": FEE}
    d["debt"] = round(sum(d.values()), 2)
    return d


def terms(kind, keep_truck=None, keep_garage=None, now=None, cash=None):
    """Exactly what filing does, without doing it. cash: the balance once the reserve and investments are in it."""
    if cash is None:
        m = money()
        cash = round(m["balance"] + m["reserve"] + m["invested"] + m["cargo"] + m["sites"] + m["rivals"], 2)
    t = dict(debts(now, cash), kind=kind, cash=cash)
    if kind == "reorganize":
        t["plan_total"] = round(t["debt"] * (1 - FORGIVEN), 2)
        t["forgiven"] = round(t["debt"] - t["plan_total"], 2)
        t["payment"] = round(t["plan_total"] / PLAN_WEEKS, 2)
        t["weeks"], t["restart"], t["sold"] = PLAN_WEEKS, 0.0, 0.0
        return t
    tr, tl, gr = trucks(), trailers(), garages()
    keep_t, keep_g = _pick(tr, keep_truck), _pick(gr, keep_garage)
    t["keep_truck"], t["keep_garage"] = keep_t, keep_g
    t["sell_trucks"] = [x for x in tr if x is not keep_t]
    t["sell_trailers"], t["sell_garages"] = tl, [g for g in gr if g is not keep_g]
    t["sold"] = round(sum(x["price"] for x in t["sell_trucks"] + tl + t["sell_garages"]), 2)
    pot = round(t["sold"] + max(0.0, cash), 2)
    paid = min(pot, t["debt"])
    t["forgiven"] = round(t["debt"] - paid, 2)
    t["restart"] = round(FRESH + pot - paid, 2)
    return t


# ------------------------------------------------------------------------------------------- filing
def _cash_in(now):
    """The reserve, the investments, the shares in rivals, the cargo in storage and the company's own sites go into the company account first."""
    from . import cargomarket, industries, investments, rivalshares
    cargomarket.liquidate(now)
    industries.liquidate(now)
    rivalshares.liquidate()
    for d in db.q("SELECT id FROM invest_deposits WHERE status='open'"):
        investments.close_deposit(d["id"], now, early=True)
    if investments.holding()[0] > 0:
        investments.sell(1.0, now)
    held = investments.balance("reserve")
    if held > 0:
        investments.reserve_move(-held, now)


def file(uid, kind, typed, keep_truck=None, keep_garage=None, now=None):
    """File for bankruptcy. Returns (ok, message)."""
    from . import ops
    if kind not in KINDS:
        return False, "Pick a way to file."
    name = (db.setting("company_name", "") or "").strip() or "bankruptcy"
    if (typed or "").strip().casefold() != name.casefold():
        return False, f"Type {name} exactly to file."
    now = now or time.time()
    with _filing, bank.lock:
        why = why_not(kind, now)
        if why:
            return False, why
        try:
            ops.backup_database("before-bankruptcy")
        except Exception:                                   # noqa: BLE001  # no backup, no filing
            log.exception("backup before the bankruptcy failed")
            return False, "The backup couldn't be made, so nothing was changed. Check there's room on the disk and try again."
        _cash_in(now)
        t = terms(kind, keep_truck, keep_garage, now, cash=economy.balance())
        c = db.conn()
        with c:                                             # all of it or none of it
            bid = _book(c, t, uid, now)
    db.set_setting("bankruptcy_warned", "0")
    db.audit(uid, "bankruptcy", f"#{bid} {kind}: debt {t['debt']:.2f}, forgiven {t['forgiven']:.2f}, sold {t['sold']:.2f}")
    log.info("bankruptcy #%s (%s): debt %.2f, forgiven %.2f, sold %.2f", bid, kind, t["debt"], t["forgiven"], t["sold"])
    if kind == "reorganize":
        for u in db.q("SELECT id FROM users WHERE role='admin' AND status!='removed' AND id!=?", (uid,)):
            db.notify(u["id"], "The company filed for bankruptcy to reorganize. Nothing is sold and pay carries on as normal.",
                      "/finance", "info")
        return True, (f"The company has reorganized. {_cur(t['forgiven'])} of its debt is forgiven, and "
                      f"{_cur(t['payment'], 2)} a week comes out of the company account for {PLAN_WEEKS} weeks.")
    for u in db.q("SELECT id FROM users WHERE status!='removed' AND id!=?", (uid,)):
        mine = [x["label"] for x in t["sell_trucks"] if x["assigned_user_id"] == u["id"]]
        db.notify(u["id"], "The company closed out in bankruptcy and is starting over. "
                  + (f"Your truck was sold: {', '.join(mine)}. " if mine else "")
                  + "Your own money, and the pay you're owed, are safe.", "/", "warn" if mine else "info")
    return True, (f"The company has closed out and starts over with {_cur(t['restart'])}. "
                  f"{_cur(t['forgiven'])} of its debt is forgiven.")


def _book(c, t, uid, now):
    kind, items = t["kind"], []

    def post(category, amount, text):
        if round(amount, 2):
            c.execute("INSERT INTO ledger(account, category, amount, description, created_at) VALUES ('company',?,?,?,?)",
                      (category, round(amount, 2), text, now))

    reorganize = kind == "reorganize"
    c.execute("UPDATE bankruptcies SET status='converted', owed=0, closed_at=? WHERE status IN ('active','failed')", (now,))
    bid = c.execute("INSERT INTO bankruptcies(kind, status, debt, forgiven, sold, plan, owed, payment, next_due, filed_by, "
                    "filed_at, closed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (kind, "active" if reorganize else "done", t["debt"], t["forgiven"], t["sold"], t.get("plan_total", 0),
                     t.get("plan_total", 0), t.get("payment", 0), now + WEEK if reorganize else None, uid, now,
                     None if reorganize else now)).lastrowid
    post("bankruptcy fee", -FEE, f"Bankruptcy #{bid}: filing fee")
    if not reorganize:
        items = _sell(c, t, post, bid, now)
    c.execute("UPDATE loans SET status='discharged', balance=0 WHERE status='active'")
    bal = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company'").fetchone()[0]
    post("bankruptcy settlement", t["restart"] - bal,
         f"Bankruptcy #{bid}: " + ("the debt moved to the payment plan, half of it forgiven" if reorganize
                                   else "the debts settled, and the money to start over with"))
    c.execute("UPDATE bankruptcies SET sold_items=? WHERE id=?", (json.dumps(items), bid))
    games = {r[0] for r in c.execute("SELECT game FROM company_rep UNION SELECT DISTINCT game FROM jobs "
                                     "WHERE status='delivered' AND game IN ('ats','ets2')") if r[0]}
    hit = REP_HIT[kind]
    for g in games:
        c.execute("INSERT INTO company_rep(game, score, updated_at) VALUES (?,?,?) ON CONFLICT(game) DO UPDATE SET "
                  "score=MAX(0, score-?), updated_at=excluded.updated_at", (g, 50 - hit, now, hit))
    c.execute("UPDATE customer_rep SET score=MAX(0, score-?), updated_at=?", (CUSTOMER_HIT[kind], now))
    return bid


def _sell(c, t, post, bid, now):
    """Close out: everything but the truck and garage kept is sold or, when leased, goes back. Returns [[name, price]]."""
    items = []
    for x in t["sell_trucks"]:
        c.execute("UPDATE trucks SET status=?, leased=0, assigned_user_id=NULL, market_price=NULL, garage_id=NULL WHERE id=?",
                  ("returned" if x.get("leased") else "sold", x["id"]))
        if x.get("leased"):
            c.execute("UPDATE leases SET status='returned', ended_at=?, end_reason='bankruptcy' WHERE truck_id=? AND "
                      "status='active'", (now, x["id"]))
        items.append([x["label"] + (" (lease ended)" if x.get("leased") else ""), x["price"]])
        post("bankruptcy sale", x["price"], f"Bankruptcy #{bid}: sold {x['label']}")
    for x in t["sell_trailers"]:
        c.execute("UPDATE trailers SET status=?, leased=0, market_price=NULL, garage_id=NULL WHERE id=?",
                  ("returned" if x.get("leased") else "sold", x["id"]))
        if x.get("leased"):
            c.execute("UPDATE trailer_leases SET status='returned', ended_at=?, end_reason='bankruptcy' WHERE trailer_id=? "
                      "AND status='active'", (now, x["id"]))
        items.append([x["name"] + (" (lease ended)" if x.get("leased") else ""), x["price"]])
        post("bankruptcy sale", x["price"], f"Bankruptcy #{bid}: sold trailer {x['name']}")
    keep = t["keep_garage"]["id"] if t["keep_garage"] else None
    for g in t["sell_garages"]:
        for table in ("trucks", "trailers", "users"):       # whoever was based there moves to the garage that's kept
            c.execute(f"UPDATE {table} SET garage_id=? WHERE garage_id=?", (keep, g["id"]))  # nosec B608  # fixed table names
        c.execute("DELETE FROM garages WHERE id=?", (g["id"],))
        items.append([f"Garage in {g['city']}", g["price"]])
        post("bankruptcy sale", g["price"], f"Bankruptcy #{bid}: sold the garage in {g['city']}")
    return items


# ------------------------------------------------------------------------------------------- week by week
def _owners():
    return [r["id"] for r in db.q("SELECT id FROM users WHERE role='owner' AND status!='removed'")]


def process(now=None):
    """The plan's weekly payment, and the Owner told once when the company passes the limit."""
    now = now or time.time()
    with bank.lock:
        p = db.one("SELECT * FROM bankruptcies WHERE status='active' ORDER BY id DESC LIMIT 1")
        while p and p["status"] == "active" and p["next_due"] <= now:
            p = _instalment(p, now)
    if not on() or plan() or not past_limit():
        if db.setting("bankruptcy_warned", "0") == "1" and not past_limit():
            db.set_setting("bankruptcy_warned", "0")
        return
    if db.setting("bankruptcy_warned", "0") == "1" or (why_not("reorganize", now) and why_not("closeout", now)):
        return
    db.set_setting("bankruptcy_warned", "1")
    for uid in _owners():
        db.notify(uid, f"The company is {_cur(-money()['position'])} below zero, past your limit of {_cur(limit())}. You can file "
                       "for bankruptcy, or keep trading: nothing happens by itself.", "/bankruptcy", "warn")


def _instalment(p, now):
    pay = min(p["payment"], p["owed"]) if p["payments_made"] + 1 < PLAN_WEEKS else p["owed"]
    if economy.balance() < pay:
        # weeks the app was closed don't each count as a miss: the next try is a week from now
        row = p["missed_row"] + 1
        failed = row >= MISSES
        db.update("bankruptcies", p["id"], missed_row=row, missed=p["missed"] + 1, next_due=now + WEEK,
                  status="failed" if failed else "active")
        text = (f"The company missed {MISSES} bankruptcy payments in a row, so the plan has failed. Closing out is the only way left."
                if failed else f"The company couldn't pay this week's {_cur(pay, 2)} bankruptcy payment. That's {row} missed in a "
                               f"row; after {MISSES} the plan fails.")
        for uid in _owners():
            db.notify(uid, text, "/bankruptcy", "error" if failed else "warn")
    else:
        owed = round(p["owed"] - pay, 2)
        done = owed <= 0.01
        c = db.conn()
        with c:
            c.execute("INSERT INTO ledger(account, category, amount, description, created_at) VALUES ('company',?,?,?,?)",
                      ("bankruptcy payment", -round(pay, 2), f"Bankruptcy #{p['id']}: payment {p['payments_made'] + 1}", now))
            c.execute("UPDATE bankruptcies SET owed=?, payments_made=payments_made+1, missed_row=0, next_due=?, status=?, "
                      "closed_at=? WHERE id=?", (0 if done else owed, p["next_due"] + WEEK, "done" if done else "active",
                                                 now if done else None, p["id"]))
        if done:
            _paid_off()
    return db.one("SELECT * FROM bankruptcies WHERE id=?", (p["id"],))


def _paid_off():
    for uid in _owners():
        db.notify(uid, "The bankruptcy plan is paid off. The company can pay dividends and buy other companies again.",
                  "/finance", "success")


def pay_off(uid, now=None):
    """The rest of a plan, all at once."""
    now = now or time.time()
    with bank.lock:
        p = db.one("SELECT * FROM bankruptcies WHERE status='active' ORDER BY id DESC LIMIT 1")
        if not p:
            return False, "There's no plan being paid off."
        if economy.balance() < p["owed"]:
            return False, f"It takes {_cur(p['owed'], 2)} and the company has {_cur(economy.balance(), 2)}."
        c = db.conn()
        with c:
            c.execute("INSERT INTO ledger(account, category, amount, description, created_at) VALUES ('company',?,?,?,?)",
                      ("bankruptcy payment", -p["owed"], f"Bankruptcy #{p['id']}: the rest paid off", now))
            c.execute("UPDATE bankruptcies SET owed=0, payments_made=payments_made+1, missed_row=0, status='done', closed_at=? "
                      "WHERE id=?", (now, p["id"]))
    db.audit(uid, "bankruptcy", f"#{p['id']} paid off early: {p['owed']:.2f}")
    _paid_off()
    return True, f"The plan is paid off: {_cur(p['owed'], 2)}."


def due(a, b, late=False):
    """[(when, amount)] of the plan's payments in [a, b), for the forecast and the Money Calendar."""
    p = db.one("SELECT * FROM bankruptcies WHERE status='active' ORDER BY id DESC LIMIT 1")
    out = []
    if p:
        t, owed, n = p["next_due"], p["owed"], p["payments_made"]
        while t < b and owed > 0.01:
            pay = min(p["payment"], owed) if n + 1 < PLAN_WEEKS else owed
            if t >= a or late:
                out.append((t, pay))
            owed, n, t = round(owed - pay, 2), n + 1, t + WEEK
    return out


# ------------------------------------------------------------------------------------------- pages
def card():
    """For Finance: {plan, can} when there's something to show, else None."""
    p = plan()
    can = not why_not("closeout")
    return {"plan": p, "can": can} if p or can else None


@bp.route("/bankruptcy")
@login_required(role="owner")
def page():
    now = time.time()
    a = request.args
    return render_template(
        "bankruptcy.html", on=on(), plan=plan(), money=money(), limit=limit(), now=now, kinds=KINDS,
        why={k: why_not(k, now) for k in KINDS}, reorganize=terms("reorganize", now=now),
        closeout=terms("closeout", a.get("truck"), a.get("garage"), now), trucks=trucks(), garages=garages(),
        name=(db.setting("company_name", "") or "").strip() or "bankruptcy", plan_weeks=PLAN_WEEKS, misses=MISSES,
        no_loans=no_loans_until(now), dear=extra_apr(now), synced=db.setting("save_balance_sync", "1") == "1",
        past=[dict(r, items=json.loads(r["sold_items"] or "[]")) for r in db.q("SELECT * FROM bankruptcies ORDER BY id DESC")])


@bp.route("/bankruptcy/file", methods=["POST"])
@login_required(role="owner")
def file_view():
    f = request.form
    ok, msg = file(user()["id"], f.get("kind", ""), f.get("confirm", ""), f.get("truck"), f.get("garage"))
    flash(msg, "success" if ok else "error")
    if ok:
        return redirect(url_for("pages.finance"))
    return redirect(url_for("bankruptcy.page", truck=f.get("truck") or None, garage=f.get("garage") or None))


@bp.route("/bankruptcy/pay-off", methods=["POST"])
@login_required(role="owner")
def pay_off_view():
    ok, msg = pay_off(user()["id"])
    flash(msg, "success" if ok else "error")
    return redirect(url_for("bankruptcy.page"))
