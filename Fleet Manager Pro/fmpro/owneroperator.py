"""Owner-operators: a driver buys or lease-purchases their own truck from My Bank, when the Owner allows it (Settings,
Economy). They're then paid a share of each load's pay (oo_share, 72% to start) instead of pay per distance and
commission, and pay their own fuel, in-game repairs and truck insurance from their own bank account. A lease-purchase
is 10% down and weekly payments for two years, then the truck is theirs; the interest follows their credit score
(drivercredit.py), and Fair or better is needed. Ending early: a leased truck goes back with a fee of 4 weeks'
payments, an owned one is bought back for half what it cost.
"""
import logging
import time

from . import bank, db, economy

log = logging.getLogger("fmpro.bank")
# key, name, price
TRUCKS = [
    ("used", "Used day cab", 45_000),
    ("mid", "Mid-range sleeper", 95_000),
    ("new", "New flagship sleeper", 160_000),
]
BY_KEY = {k: (name, price) for k, name, price in TRUCKS}
BY_KEY["own"] = ("Their own truck", 0)          # brought by an owner-operator hired on contract
DOWN_PCT, LEASE_WEEKS, LEASE_APR = 10, 104, 7.9
END_FEE_WEEKS, BUY_BACK_PCT = 4, 50
MAKE_UP = 52

SCHEMA = """
CREATE TABLE IF NOT EXISTS oo_trucks (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, how TEXT NOT NULL,
    price REAL NOT NULL, down REAL NOT NULL DEFAULT 0, apr REAL NOT NULL DEFAULT 0, weekly REAL NOT NULL DEFAULT 0,
    weeks INTEGER NOT NULL DEFAULT 0, payments_made INTEGER NOT NULL DEFAULT 0, balance REAL NOT NULL DEFAULT 0,
    next_due REAL NOT NULL, status TEXT NOT NULL DEFAULT 'active', started_at REAL NOT NULL, ended_at REAL);
CREATE INDEX IF NOT EXISTS ix_oo_trucks ON oo_trucks(user_id, status);
"""


def init():
    db.conn().executescript(SCHEMA)
    have = {r["name"] for r in db.q("PRAGMA table_info(oo_trucks)")}
    # 2.1.18: an owner-operator hired on contract brings their own truck (how='contract')
    for col, decl in (("truck_name", "TEXT DEFAULT ''"), ("contract_until", "REAL"), ("contract_told", "INTEGER DEFAULT 0")):
        if col not in have:
            db.conn().execute(f"ALTER TABLE oo_trucks ADD COLUMN {col} {decl}")  # nosec B608  # fixed names
    db.conn().commit()


def contract_weeks():
    """How long an owner-operator's contract runs; 0 = no end date."""
    return int(max(0, min(520, db.setting_f("oo_contract_weeks", 26))))


def applications_open():
    return db.setting("oo_apply", "1") == "1"


def hire(uid, truck_name):
    """An accepted owner-operator applicant: on contract with their own truck from today. Returns the oo_trucks id."""
    now = time.time()
    weeks = contract_weeks()
    with bank.lock:
        if active(uid):
            return active(uid)["id"]
        tid = db.insert("oo_trucks", user_id=uid, kind="own", how="contract", price=0, truck_name=(truck_name or "")[:100],
                        next_due=bank.next_payday(now + 3 * 86400), started_at=now,
                        contract_until=now + weeks * 7 * 86400 if weeks else None)
    db.audit(uid, "owner-operator", f"#{tid} contract {weeks or 'open'} weeks")
    return tid


def enabled():
    return db.setting("owner_operators", "0") == "1"


def allowed(uid):
    """Can this member run a truck of their own? Drivers when owner-operators are on; the Owner always, since the
    Owner sets the rules (the setting is about whether drivers may)."""
    if enabled():
        return True
    return bool(uid) and db.val("SELECT role FROM users WHERE id=? AND status!='removed'", (uid,)) == "owner"


def share():
    """The percent of a load's pay an owner-operator keeps."""
    return max(40.0, min(95.0, db.setting_f("oo_share", 72.0)))


def insurance():
    """An owner-operator's truck insurance a week."""
    return round(max(0.0, min(10000.0, db.setting_f("oo_insurance", 120.0))), 2)


def active(uid):
    """The driver's own truck (a row of oo_trucks) while they're an owner-operator, else None."""
    if not uid:
        return None
    return db.one("SELECT * FROM oo_trucks WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1", (uid,))


def weekly(price, apr):
    """The weekly lease-purchase payment on a truck: the price less the down payment over LEASE_WEEKS."""
    owed = price * (1 - DOWN_PCT / 100)
    r = apr / 100 / 52
    return round(owed * r / (1 - (1 + r) ** -LEASE_WEEKS) if r > 0 else owed / LEASE_WEEKS, 2)


def offers(uid):
    """[{key, name, price, down, apr, weekly, total}] the trucks this driver can buy or lease-purchase."""
    from . import drivercredit
    apr = drivercredit.apr(uid, LEASE_APR)
    out = []
    for k, name, price in TRUCKS:
        w = weekly(price, apr)
        down = round(price * DOWN_PCT / 100, 2)
        out.append({"key": k, "name": name, "price": price, "down": down, "apr": apr, "weekly": w,
                    "total": round(down + w * LEASE_WEEKS, 2)})
    return out


def card(uid):
    """What My Bank shows about owning a truck, or None when it's off and the driver never had one."""
    row = active(uid)
    if not allowed(uid) and not row:
        return None
    from . import drivercredit
    c = drivercredit.info(uid, marks=0)
    if row:
        row = dict(row, name=row.get("truck_name") or BY_KEY.get(row["kind"], (row["kind"], 0))[0])
        row["end_fee"] = round(row["weekly"] * END_FEE_WEEKS, 2) if row["how"] == "lease" else 0
        row["buy_back"] = round(row["price"] * BUY_BACK_PCT / 100, 2) if row["how"] != "lease" else 0
    return {"on": allowed(uid), "row": row, "offers": offers(uid), "ok": c["oo"], "score": c["score"], "share": share(),
            "insurance": insurance(), "weeks": LEASE_WEEKS, "down_pct": DOWN_PCT, "fee_weeks": END_FEE_WEEKS,
            "buy_back_pct": BUY_BACK_PCT}


def start(uid, kind, how):
    """Buy (how='buy') or lease-purchase (how='lease') a truck. Returns (ok, message)."""
    from . import drivercredit
    cur = db.setting("currency", "$")
    if not allowed(uid):
        return False, "Owner-operators are turned off in this company."
    if kind not in BY_KEY or how not in ("buy", "lease"):
        return False, "Pick a truck and how to pay for it."
    if not drivercredit.info(uid, marks=0)["oo"]:
        return False, "The bank doesn't back a truck with a Poor credit score. Raise it to Fair (580) first."
    offer = next(o for o in offers(uid) if o["key"] == kind)
    now = time.time()
    with bank.lock:
        if active(uid):
            return False, "You already have your own truck."
        from . import savings
        need = offer["price"] if how == "buy" else offer["down"]
        have = bank.balance(uid) + max(0.0, savings.balance(uid))
        if have < need:
            return False, (f"Not enough money: it takes {cur}{need:,.2f} and your bank account and savings have "
                           f"{cur}{have:,.2f} ({cur}{need - have:,.2f} short).")
        if not savings.cover(uid, need, "own truck"):                 # savings makes up what the bank account lacks
            return False, "Not enough money in your bank account and savings."
        lease = how == "lease"
        tid = db.insert("oo_trucks", user_id=uid, kind=kind, how=how, price=offer["price"], down=offer["down"] if lease else 0,
                        apr=offer["apr"] if lease else 0, weekly=offer["weekly"] if lease else 0,
                        weeks=LEASE_WEEKS if lease else 0, balance=round(offer["weekly"] * LEASE_WEEKS, 2) if lease else 0,
                        next_due=bank.next_payday(now + 3 * 86400), started_at=now)
        text = (f"Own truck #{tid}: {offer['name']}, " +
                (f"lease-purchase down payment ({offer['apr']:g}%)" if lease else "bought outright"))
        economy.post("own truck", -need, text, account="driver", user_id=uid)
        db.audit(uid, "owner-operator", f"#{tid} {how} {kind} {need:.2f}")
    log.info("driver #%s: owner-operator, %s %s", uid, how, kind)
    if lease:
        return True, (f"Welcome, owner-operator. {cur}{need:,.2f} down; {cur}{offer['weekly']:,.2f} a week for "
                      f"{LEASE_WEEKS} weeks, then the truck is yours.")
    return True, f"Welcome, owner-operator. The truck is yours: {cur}{need:,.2f}."


def end(uid):
    """Stop being an owner-operator. Returns (ok, message)."""
    cur = db.setting("currency", "$")
    now = time.time()
    with bank.lock:
        row = active(uid)
        if not row:
            return False, "You don't have a truck of your own."
        name = row.get("truck_name") or BY_KEY.get(row["kind"], (row["kind"], 0))[0]
        if row["how"] == "contract":
            msg = "Your owner-operator contract has ended; the truck stays yours."
        elif row["how"] == "lease":
            fee = round(row["weekly"] * END_FEE_WEEKS, 2)
            economy.post("own truck", -fee, f"Own truck #{row['id']}: lease ended early ({END_FEE_WEEKS} weeks' payments)",
                         account="driver", user_id=uid)
            msg = f"The {name} went back to the bank. Ending the lease early cost {cur}{fee:,.2f}."
        else:
            back = round(row["price"] * BUY_BACK_PCT / 100, 2)
            economy.post("own truck", back, f"Own truck #{row['id']}: sold back to the bank", account="driver", user_id=uid)
            msg = f"The bank bought your {name} back for {cur}{back:,.2f}."
        db.ex("UPDATE oo_trucks SET status='ended', balance=0, ended_at=? WHERE id=?", (now, row["id"]))
        db.audit(uid, "owner-operator", f"#{row['id']} ended")
    return True, msg + " You're a company driver again."


def process(now=None):
    """Friday's truck payments and insurance, after payday. Fridays missed while the program was closed are made up.
    The last lease payment makes the truck the driver's own."""
    from . import cdl, drivercredit
    now = now or time.time()
    ins = insurance()
    done = []
    with bank.lock:
        for row in db.q("SELECT * FROM oo_trucks WHERE status='active' AND next_due<=? ORDER BY id", (now,)):
            uid, due, bal, made, n = row["user_id"], row["next_due"], row["balance"], row["payments_made"], 0
            how = row["how"]
            while due <= now and n < MAKE_UP:
                when = time.strftime("%b %d", time.localtime(due))
                if uid not in cdl.SIMULATED:
                    if ins >= 0.01:
                        economy.post("own truck", -ins, f"Own truck #{row['id']}: insurance (week of {when})",
                                     account="driver", user_id=uid)
                    if how == "lease" and bal > 0.01:
                        pay = min(row["weekly"], bal)
                        economy.post("own truck", -pay, f"Own truck #{row['id']}: lease payment {made + 1}/{row['weeks']}",
                                     account="driver", user_id=uid)
                        bal, made = round(bal - pay, 2), made + 1
                        done.append((uid, "oo_paid" if bank.balance(uid) >= 0 else "oo_short", row["id"]))
                        if bal <= 0.01:
                            how = "owned"
                            done.append((uid, "paid_off", row["id"]))
                n += 1
                due = bank.next_payday(due)
            if due <= now:
                due = bank.next_payday(now)
            db.ex("UPDATE oo_trucks SET next_due=?, balance=?, payments_made=?, how=? WHERE id=?",
                  (due, max(0.0, bal), made, how, row["id"]))
            if how == "owned" and row["how"] == "lease":
                db.notify(uid, "Your last truck payment is in: the truck is yours.", "/bank#own-truck", "success")
        # an owner-operator's contract coming to an end: tell them and the Owner and Managers once, a week before
        for row in db.q("""SELECT * FROM oo_trucks WHERE status='active' AND how='contract' AND contract_until IS NOT NULL
                           AND contract_told=0 AND contract_until<=?""", (now + 7 * 86400,)):
            db.ex("UPDATE oo_trucks SET contract_told=1 WHERE id=?", (row["id"],))
            when = time.strftime("%b %d", time.localtime(row["contract_until"]))
            who = economy.user_name(row["user_id"])
            db.notify(row["user_id"], f"Your owner-operator contract ends {when}. Talk to a Manager about renewing it.",
                      "/bank#own-truck", "info")
            for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
                db.notify(m["id"], f"{who}'s owner-operator contract ends {when}: renew it on their profile.",
                          f"/drivers/{row['user_id']}", "info")
    for uid, kind, tid in done:
        drivercredit.mark(uid, kind, f"truck #{tid}")


TRUCK_COSTS = ("repairs", "maintenance", "tyres")


def compare(uid, days=30, until=None):
    """What this driver's delivered loads of the last `days` would have paid them as a company driver and as an
    owner-operator, at today's settings: {"loads", "km", "revenue", "company", "share", "fuel", "repairs", "insurance",
    "weeks", "trucks": [{key, name, weekly, lease, net, diff, even_km}], "best", "even", "per_week"}. None without a
    delivered load. until: the end of the window (default now)."""
    from . import fuel_prices
    until = time.time() if until is None else until
    since = until - days * 86400
    jobs = db.q("SELECT game, revenue, income, driven_km, planned_km, fuel_used FROM jobs WHERE user_id=? "
                "AND status='delivered' AND finished_at>=? AND finished_at<?", (uid, since, until))
    if not jobs:
        return None
    from .roles import pay_rate
    rate = pay_rate(uid)
    comm = db.setting_f("driver_commission_pct", 0)
    revenue = sum((j["revenue"] or j["income"] or 0) for j in jobs)
    km = sum((j["driven_km"] or j["planned_km"] or 0) for j in jobs)
    company = round(km * rate + revenue * comm / 100, 2)                  # what economy.py pays a company driver
    paid = {}
    fuel = round(sum((j["fuel_used"] or 0) * paid.setdefault(j["game"], fuel_prices.last_paid(uid, j["game"]))
                     for j in jobs), 2)
    repairs = round(-(db.val(
        f"""SELECT SUM(amount) FROM ledger WHERE category IN ({','.join('?' * len(TRUCK_COSTS))}) AND created_at>=? AND created_at<?
            AND (driver_id=? OR (account='driver' AND user_id=?)
                 OR job_id IN (SELECT id FROM jobs WHERE user_id=?))""",  # nosec B608  # only ? placeholders are built
        (*TRUCK_COSTS, since, until, uid, uid, uid), 0.0) or 0.0), 2)
    weeks = days / 7
    sh = round(revenue * share() / 100, 2)
    ins = round(insurance() * weeks, 2)
    # break-even: per distance an owner-operator keeps (share less fuel and repairs) against a company driver's pay;
    # the weekly lease and insurance have to be won back from the difference
    own_km = (revenue * share() / 100 - fuel - repairs) / km if km else 0
    co_km = rate + (revenue / km * comm / 100 if km else 0)
    trucks = []
    for o in offers(uid):
        lease = round(o["weekly"] * weeks, 2)
        net = round(sh - fuel - repairs - ins - lease, 2)
        even = (insurance() + o["weekly"]) / (own_km - co_km) if own_km > co_km else None
        trucks.append({"key": o["key"], "name": o["name"], "weekly": o["weekly"], "lease": lease, "net": net,
                       "diff": round(net - company, 2), "even_km": even and round(even, 1)})
    best = max(trucks, key=lambda t: t["net"])
    even = min((t for t in trucks if t["even_km"]), key=lambda t: t["even_km"], default=None)
    return {"loads": len(jobs), "km": round(km, 1), "revenue": round(revenue, 2), "company": company, "rate": rate,
            "comm": comm, "share_pct": share(), "share": sh, "fuel": fuel, "repairs": repairs, "insurance": ins,
            "weeks": round(weeks, 1), "days": days, "trucks": trucks, "best": best, "even": even,
            "per_week": round(km / weeks, 1) if weeks else 0}


NUDGE_WEEKS = 4                       # owning would have paid more in each of these last weeks...
NUDGE_EVERY = 30 * 86400              # ... and a driver is told at most this often
_nudged = {"t": 0.0}


def nudge(now=None):
    """Tell each company driver (not an owner-operator) once a month when owning their best truck would have paid
    more in every one of the last NUDGE_WEEKS weeks. Looks at most every 6 hours. Returns who was told."""
    now = time.time() if now is None else now
    if not enabled() or now - _nudged["t"] < 6 * 3600:
        return []
    _nudged["t"] = now
    from .reports import money_txt
    told = []
    for u in db.q("SELECT id FROM users WHERE status IN ('active','on_leave')"):
        uid = u["id"]
        if active(uid) or now - db.setting_f(f"oo_nudge_{uid}", 0) < NUDGE_EVERY:
            continue
        weeks = [compare(uid, 7, now - k * 7 * 86400) for k in range(NUDGE_WEEKS)]
        if not all(w and w["best"]["diff"] > 0 for w in weeks):
            continue
        more = sum(w["best"]["diff"] for w in weeks)
        db.notify(uid, f"Owning a truck would have paid you more in each of the last {NUDGE_WEEKS} weeks "
                       f"({money_txt(more)} more in all). See how it adds up.", f"/drivers/{uid}#oo-compare", "info")
        db.set_setting(f"oo_nudge_{uid}", now)
        told.append(uid)
    return told
