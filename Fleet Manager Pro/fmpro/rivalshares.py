"""Shares in the rival companies (rivals.py), and the hostile takeover they lead to.

* Every rival has SHARES shares. They're worth what the company is worth (mergers.valuation: its trucks, its cash and
  what its share of the market earns), times a little market noise that's fixed for the week.
* The more of a company you own, the dearer the next share: from the plain price with none to 1 + RUNUP times it with all
  of them. Selling walks the same line back down, less FEE, so buying and selling at once never pays.
* From NEED of the shares on, the Owner can take the company over against its will. Only the lawyers have to be paid then:
  LAWYER of the company's worth, LAWYER_MIN at least. Its trucks join the fleet and its hold on its region ends.
* A friendly deal (mergers.py) or buying a broke rival (rivals.py) costs only the part that isn't owned yet.
* A broke rival's shares can't be traded. When it closes for good they're worth nothing.

On the ledger what shares cost is "rival shares" (money moved, not a cost: it comes back when they're sold), what was made
or lost on them "share trading" and the lawyers "lawyer fees"."""
import random
import time

from flask import Blueprint, abort, flash, redirect, request, url_for

from . import bank, db
from .auth import login_required, user

bp = Blueprint("rivalshares", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_shares (
    rival_id INTEGER PRIMARY KEY, shares INTEGER NOT NULL, paid REAL NOT NULL, updated_at REAL NOT NULL);
"""
SHARES = 10_000
NEED = 0.6
RUNUP = 1.0
FEE = 0.02
NOISE = 0.08
LAWYER, LAWYER_MIN = 0.05, 10_000.0


def init():
    db.conn().executescript(SCHEMA)
    db.conn().commit()


# ------------------------------------------------------------------------------------------------ prices
def base(r, now=None):
    """The price of the first share: the company's worth over all its shares, with this week's noise."""
    from . import mergers, rivals
    rng = random.Random(f"fmp-rivalshares-{r['id']}-{r['name']}-{rivals.week_key(now)}")  # nosec B311  # game randomness, not security
    return mergers.valuation(r) / SHARES * rng.uniform(1 - NOISE, 1 + NOISE)


def holding(rid):
    """(shares owned, what they cost)."""
    h = db.one("SELECT shares, paid FROM rival_shares WHERE rival_id=?", (rid,))
    return (h["shares"], h["paid"]) if h else (0, 0.0)


def part(rid):
    """How much of a rival the company owns, 0 to 1."""
    return holding(rid)[0] / SHARES


def pct(n):
    """n shares as a percent of the company, rounded down: 5,999 of them are 59.9%, never the 60% a takeover needs."""
    return f"{n * 1000 // SHARES / 10:.1f}%"


def many(n):
    return f"{n:,} share{'' if n == 1 else 's'}"


def rest(r, price):
    """What a deal for the whole company costs when part of it is owned already."""
    return round(price * (1 - part(r["id"])), 2)


def span(p, have, n):
    """What n shares cost on top of the ones owned, before any fee."""
    return p * (n + RUNUP * ((have + n) ** 2 - have ** 2) / (2 * SHARES))


def worth(r, n=None):
    """What n of the owned shares (all of them) sell for now, after the fee. Nothing once the rival isn't trading."""
    have = holding(r["id"])[0]
    n = have if n is None else n
    return round(span(base(r), have - n, n) * (1 - FEE), 2) if r["status"] == "active" and 0 < n <= have else 0.0


def value():
    """What all the shares in rivals would sell for now."""
    return round(sum(worth(r) for r in db.q("SELECT r.* FROM rivals r JOIN rival_shares s ON s.rival_id=r.id WHERE r.status='active'")), 2)


def lawyer_fee(r):
    from . import mergers
    return round(max(LAWYER_MIN, mergers.valuation(r) * LAWYER), -2)


# ------------------------------------------------------------------------------------------------ trading
def _count(v):
    s = str(v or "").replace(",", "").strip()
    return int(s) if s.isdecimal() and len(s) < 7 else 0


def buy(uid, rid, n):
    from . import bankruptcy, economy, reports, rivals
    n = _count(n)
    with bank.lock:
        r = db.one("SELECT * FROM rivals WHERE id=?", (rid,))
        if not rivals.on():
            return False, "Rival companies are off in Settings."
        if not r or r["status"] != "active":
            return False, "Only shares of a rival that is still trading can be bought."
        if not n:
            return False, "Enter how many shares to buy."
        if bankruptcy.blocked("buy shares"):
            return False, bankruptcy.blocked("buy shares")
        have, paid = holding(rid)
        if have + n > SHARES:
            return False, f"Only {many(SHARES - have)} of {r['name']} {'is' if SHARES - have == 1 else 'are'} left to buy." if have < SHARES else f"The company owns all of {r['name']}'s shares already."
        cost = round(span(base(r), have, n), 2)
        if economy.balance() < cost:
            return False, f"{many(n)} of {r['name']} cost{'s' if n == 1 else ''} {reports.money_txt(cost)}; the company doesn't have it."
        db.ex("INSERT INTO rival_shares(rival_id, shares, paid, updated_at) VALUES (?,?,?,?) ON CONFLICT(rival_id) DO UPDATE SET "
              "shares=excluded.shares, paid=excluded.paid, updated_at=excluded.updated_at", (rid, have + n, round(paid + cost, 2), time.time()))
        economy.post("rival shares", -cost, f"Bought {many(n)} of {r['name']}")
        db.audit(uid, "rival shares bought", f"{n} of {r['name']} for {cost:.2f}")
    own = (have + n) / SHARES
    return True, (f"Bought {many(n)} of {r['name']} for {reports.money_txt(cost)}. The company owns {pct(have + n)} of it now."
                  + (f" That's enough for a hostile takeover: the lawyers cost {reports.money_txt(lawyer_fee(r))}." if have / SHARES < NEED <= own else ""))


def sell(uid, rid, n):
    from . import reports
    n = _count(n)
    with bank.lock:
        r = db.one("SELECT * FROM rivals WHERE id=?", (rid,))
        have = holding(rid)[0]
        if not r or r["status"] != "active":
            return False, "Its shares aren't traded any more."
        if not n or n > have:
            return False, f"The company owns {many(have)} of {r['name']}. Enter that or fewer." if have else f"The company owns no shares of {r['name']}."
        got, gain = _sell(r, n)
        db.audit(uid, "rival shares sold", f"{n} of {r['name']} for {got:.2f}")
    return True, f"Sold {many(n)} of {r['name']} for {reports.money_txt(got)}: {reports.money_txt(abs(gain))} {'made' if gain >= 0 else 'lost'}."


def _sell(r, n):
    """(what came in, what was made)"""
    from . import economy
    have, paid = holding(r["id"])
    got, cost = worth(r, n), round(paid * n / have, 2) if n < have else paid
    _keep(r["id"], have - n, paid - cost)
    economy.post("rival shares", cost, f"Sold {many(n)} of {r['name']}")
    economy.post("share trading", got - cost, f"Sold {many(n)} of {r['name']}")
    return got, round(got - cost, 2)


def _keep(rid, n, paid):
    if n:
        db.ex("UPDATE rival_shares SET shares=?, paid=?, updated_at=? WHERE rival_id=?", (n, round(paid, 2), time.time(), rid))
    else:
        db.ex("DELETE FROM rival_shares WHERE rival_id=?", (rid,))


def used_up(r, category, text):
    """The shares are gone, because the rival was bought or closed: what they cost becomes a real cost."""
    from . import economy
    paid = holding(r["id"])[1]
    _keep(r["id"], 0, 0)
    economy.post("rival shares", paid, text)
    economy.post(category, -paid, text)
    return paid


def closed(r):
    """A broke rival closed for good. Returns what its shares had cost."""
    with bank.lock:
        return used_up(r, "share trading", f"{r['name']} closed: its shares are worth nothing")


def liquidate():
    """Bankruptcy: every share that can still be sold is sold."""
    with bank.lock:
        for r in db.q("SELECT r.* FROM rivals r JOIN rival_shares s ON s.rival_id=r.id WHERE r.status='active'"):
            _sell(r, holding(r["id"])[0])


# ------------------------------------------------------------------------------------------------ the takeover
def takeover(uid, rid, now=None):
    """Take over a rival with NEED of its shares, for the lawyers' fee. Returns (ok, message)."""
    from . import bankruptcy, economy, mergers, reports, rivalsites
    now = now or time.time()
    with bank.lock:
        r = db.one("SELECT * FROM rivals WHERE id=?", (rid,))
        if not r or r["status"] not in ("active", "broke"):
            return False, "That company can't be taken over any more."
        have, need = holding(rid)[0], round(SHARES * NEED)
        if have < need:
            return False, (f"A hostile takeover needs {NEED:.0%} of {r['name']}'s shares. The company owns {pct(have)}, "
                           f"so it needs {need - have:,} more share{'' if need - have == 1 else 's'}.")
        if bankruptcy.blocked("buy another company"):
            return False, bankruptcy.blocked("buy another company")
        fee = lawyer_fee(r)
        if economy.balance() < fee:
            return False, f"The lawyers cost {reports.money_txt(fee)}; the company doesn't have it."
        cur = db.conn().execute("UPDATE rivals SET status='bought', ended_at=? WHERE id=? AND status=?", (now, rid, r["status"]))
        db.conn().commit()
        if cur.rowcount != 1:
            return False, "That company was already bought."
        economy.post("lawyer fees", -fee, f"Hostile takeover of {r['name']}")
        used_up(r, "rival acquisition", f"Hostile takeover of {r['name']}: the shares bought for it")
        db.insert("rival_bids", rival_id=rid, kind="hostile", amount=fee, result="accepted", user_id=uid, created_at=now)
        n = mergers.trucks_join(r, now, f"From the hostile takeover of {r['name']}")
        more = rivalsites.join(r, now)
        db.audit(uid, "hostile takeover", f"{r['name']} with {pct(have)} of its shares, lawyers {fee:.2f}, {n} trucks")
    economy.webhook("achievement", f"⚖️ {db.setting('company_name') or 'The company'} took over {r['name']} ({r['home']}) "
                                   f"against its will, {n} trucks included.")
    return True, (f"{r['name']} is yours. The lawyers cost {reports.money_txt(fee)}. {n} truck{'' if n == 1 else 's'} joined the "
                  f"fleet and its share of {r['home']} is gone." + more)


# ------------------------------------------------------------------------------------------------ page
def view(r):
    """What the Rivals page shows about a rival's shares."""
    from . import rivals
    have, paid = holding(r["id"])
    p, now_worth = base(r), worth(r)
    last = db.one("SELECT * FROM rival_history WHERE rival_id=? AND week<? ORDER BY week DESC LIMIT 1", (r["id"], rivals.week_key()))
    was = None
    if last:                                             # its price a week ago, from what it had then
        t = time.time() - rivals.WEEK
        was = base({**r, "fleet": last["fleet"], "share": last["share"], "cash": last["cash"]}, t)
    return {"have": have, "own": have / SHARES, "pct": pct(have), "need": round(SHARES * NEED) - have, "paid": paid, "worth": now_worth, "gain": round(now_worth - paid, 2), "base": p, "price": p * (1 + RUNUP * have / SHARES),
            "change": round((p / was - 1) * 100, 1) if was else None, "left": SHARES - have, "ready": have / SHARES >= NEED, "fee": lawyer_fee(r)}


@bp.route("/rivals/<int:rid>/shares", methods=["POST"])
@login_required(role="admin")
def trade_view(rid):
    what = request.form.get("what")
    if what not in ("buy", "sell") or not db.val("SELECT 1 FROM rivals WHERE id=?", (rid,)):
        abort(404)
    ok, msg = (buy if what == "buy" else sell)(user()["id"], rid, request.form.get("shares"))
    flash(msg, "success" if ok else "error")
    return redirect(url_for("rivals.page", _anchor="rival-shares"))


@bp.route("/rivals/<int:rid>/takeover", methods=["POST"])
@login_required(role="owner")
def takeover_view(rid):
    if not db.val("SELECT 1 FROM rivals WHERE id=?", (rid,)):
        abort(404)
    ok, msg = takeover(user()["id"], rid)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("rivals.page", _anchor="rival-shares"))
