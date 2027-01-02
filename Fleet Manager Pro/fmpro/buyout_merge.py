"""Player buyouts (2.2.14): value a company, seal its database for one buyer, and merge it into the buyer's company.

- valuation(): what the company is worth: its own trucks and trailers at book value, its garages, the cargo it
  has in storage, its cash, less what it still owes on loans. The seller can't haggle; the buyer pays exactly this.
- seal() / unseal(): the seller's database is encrypted to the buyer's one-time X25519 public key (X25519 + HKDF-SHA256
  + AES-256-GCM), so the Fleet Manager server only ever holds bytes it can't read.
- merge(): every table is in TABLES, marked MERGE (rows get new ids; the columns in its map are rewritten through the
  other tables' id offsets) or SKIP (company-level things: settings, the online ID, the seller's own simulation, the
  company ledger). The merge and the payment run in ONE database transaction: either both happen or neither does.
"""
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
import zlib

from . import db

DAY = 86400.0
MAGIC = b"FMPB1"                 # sealed package format
MAX_PACKAGE = 36 * 1024 * 1024    # sealed bytes (base64 in JSON stays under the server's 50 MB limit)
INFO = b"Fleet Manager Pro buyout v1"

U, T, TR, G, J, C = "users", "trucks", "trailers", "garages", "jobs", "contracts"
NULL = None                       # a link into a table that isn't merged: cleared

# table: (mode, {column: table it points at, or NULL to clear}). Tables with an `id` key get new ids.
MERGE, SKIP = "merge", "skip"
TABLES = {
    "accident_reports": (MERGE, {"user_id": U, "job_id": J, "truck_id": T, "reviewer_id": U}),
    "announcements": (SKIP, {}),
    "applications": (SKIP, {}),
    "audit_log": (SKIP, {}),
    "bankruptcies": (SKIP, {}),
    "broker_offers": (SKIP, {}),
    "broker_relations": (SKIP, {}),
    "budget_alerts": (SKIP, {}),
    "cargo_claims": (MERGE, {"job_id": J, "user_id": U}),
    "cargo_lots": (SKIP, {}),                       # moved by cargomarket.take_over: its days are the seller's own clock
    "cargo_market": (SKIP, {}),
    "cargo_loads": (SKIP, {}),
    "cargo_orders": (SKIP, {}),
    "supply_runs": (SKIP, {}),                      # between cities whose storage may not come along: the buyer sets up their own
    "supply_deals": (SKIP, {}),                     # the seller's own customers, on the seller's own clock
    "rival_sites": (SKIP, {}),                      # with the rivals
    "industry_sites": (SKIP, {}),                   # industries.take_over, for the same reason
    "cargo_storage": (SKIP, {}),                    # with the lots: cargomarket.take_over
    "cargo_trades": (SKIP, {}),
    "career_moves": (MERGE, {"user_id": U, "by_id": U}),
    "career_ranks": (SKIP, {}),                     # the buyer's own ladder counts
    "certifications": (MERGE, {"user_id": U}),
    "city_visits": (MERGE, {"user_id": U}),
    "company_rep": (SKIP, {}),                              # the buyer keeps its own delivery reputation
    "company_rep_jobs": (SKIP, {}),
    "company_types": (SKIP, {}),                     # the buyer's own corrections count
    "contracts": (MERGE, {"assigned_user_id": U, "job_id": J, "created_by": U}),
    "credit_marks": (SKIP, {}),
    "custom_roles": (MERGE, {}),
    "customer_deals": (SKIP, {}),
    "customer_loads": (SKIP, {}),
    "customer_rep": (SKIP, {}),
    "customer_rep_jobs": (SKIP, {}),
    "divisions": (MERGE, {}),
    "dotm_votes": (SKIP, {}),
    "dotm_winners": (SKIP, {}),
    "downtime_records": (MERGE, {"truck_id": T, "trailer_id": TR, "work_order_id": "work_orders"}),
    "drive_comments": (MERGE, {"job_id": J, "moment_id": "drive_moments", "author_id": U}),
    "drive_moments": (MERGE, {"job_id": J, "user_id": U}),
    "driver_credit": (MERGE, {"user_id": U}),
    "driver_credit_marks": (MERGE, {"user_id": U}),
    "driver_scorecards": (SKIP, {}),
    "dvirs": (MERGE, {"user_id": U, "truck_id": T, "repaired_by": U}),
    "empty_driving": (MERGE, {"user_id": U, "truck_id": T}),
    "event_rsvps": (SKIP, {}),
    "events": (SKIP, {}),
    "expense_claims": (MERGE, {"user_id": U, "decided_by": U}),
    "farewells": (SKIP, {}),
    "fluid_samples": (MERGE, {"user_id": U}),
    "fuel_alert_sent": (SKIP, {}),
    "fuel_alerts": (SKIP, {}),
    "fuel_contracts": (SKIP, {}),
    "fuel_fills": (MERGE, {"user_id": U, "job_id": J}),
    "garages": (MERGE, {}),
    "handbook_reminders": (SKIP, {}),
    "handbook_signs": (SKIP, {}),
    "handbook_versions": (SKIP, {}),
    "link_peers": (SKIP, {}),
    "link_sent": (SKIP, {}),
    "link_dropped": (SKIP, {}),
    "link_chat": (SKIP, {}),
    "link_offers": (SKIP, {}),                      # what's offered comes along in cargomarket.take_over
    "link_reports": (SKIP, {}),                     # still on its way over the seller's own join-code links
    "link_asks": (SKIP, {}),                        # a driver's requests to companies they joined
    "link_seen": (SKIP, {}),
    "link_state": (SKIP, {}),
    "link_xp": (SKIP, {}),
    "hos_logs": (MERGE, {"user_id": U, "truck_id": T}),
    "hos_violations": (MERGE, {"user_id": U}),
    "homes": (MERGE, {"user_id": U}),
    "show_entries": (MERGE, {"user_id": U, "truck_id": T, "hobby_id": "hobby_vehicles"}),
    "family_members": (MERGE, {"user_id": U}),
    "night_courses": (MERGE, {"user_id": U}),
    "credit_cards": (MERGE, {"user_id": U}),
    "credit_card_lines": (MERGE, {"user_id": U}),
    "side_businesses": (MERGE, {"user_id": U}),
    "hobby_bills": (MERGE, {"user_id": U}),
    "hobby_vehicles": (MERGE, {"user_id": U}),
    "vacations": (MERGE, {"user_id": U, "time_off_id": "time_off"}),
    "surprise_draws": (MERGE, {"user_id": U}),
    "surprises": (MERGE, {"user_id": U}),
    "household_bills": (MERGE, {"user_id": U}),
    "household_choices": (MERGE, {"user_id": U}),
    "household_where": (MERGE, {"user_id": U}),
    "ifta_job_km": (MERGE, {"job_id": J}),
    "ifta_returns": (SKIP, {}),
    "inspections": (MERGE, {"user_id": U, "truck_id": T, "job_id": J}),
    "invest_deposits": (SKIP, {}),
    "invest_fund": (SKIP, {}),
    "invoices": (SKIP, {}),
    "job_emissions": (MERGE, {"job_id": J, "user_id": U, "truck_id": T}),
    "job_events": (MERGE, {"job_id": J, "user_id": U}),
    "job_points": (MERGE, {"job_id": J}),
    "jobs": (MERGE, {"user_id": U, "truck_id": T, "trailer_id": TR, "contract_id": C, "reviewed_by": U,
                     "terminal_id": NULL}),
    "kudos": (MERGE, {"from_id": U, "to_id": U, "job_id": J}),
    "lease_plans": (SKIP, {}),
    "leases": (MERGE, {"truck_id": T, "plan_id": NULL, "created_by": U}),
    "ledger": (MERGE, {"user_id": U, "job_id": J, "truck_id": T, "driver_id": U, "entered_by": U}),  # members' own accounts only
    "licence_points": (MERGE, {"user_id": U, "job_id": J}),
    "licence_tests": (MERGE, {"user_id": U}),
    "licences": (MERGE, {"user_id": U}),
    "loans": (SKIP, {}),
    "login_failures": (SKIP, {}),
    "maint_plan_state": (SKIP, {}),                 # the plans count afresh once the buyer turns them on
    "maint_plans": (MERGE, {"truck_id": T, "trailer_id": TR}),
    "maintenance": (MERGE, {"truck_id": T, "trailer_id": TR, "user_id": U}),
    "map_cargo": (MERGE, {}),
    "map_cities": (SKIP, {}),                       # what the buyer's own save has
    "map_depots": (MERGE, {}),
    "map_places": (SKIP, {}),
    "market_index": (SKIP, {}),
    "market_pay": (SKIP, {}),
    "marketing_campaigns": (SKIP, {}),
    "crew": (SKIP, {}),                             # they stay behind, like the mechanics
    "crew_pool": (SKIP, {}),
    "crew_trips": (SKIP, {}),
    "crew_wages": (SKIP, {}),
    "mechanic_pool": (SKIP, {}),
    "mechanics": (SKIP, {}),
    "medical_exams": (MERGE, {"user_id": U}),
    "medcard_told": (MERGE, {"user_id": U}),
    "mentor_bonus": (MERGE, {"job_id": J, "mentor_id": U, "trainee_id": U}),
    "messages": (MERGE, {"from_id": U, "to_id": U}),
    "newsletter_issues": (SKIP, {}),
    "nl_estimates": (MERGE, {"user_id": U}),
    "notifications": (MERGE, {"user_id": U}),
    "office_upgrades": (SKIP, {}),
    "oo_trucks": (MERGE, {"user_id": U}),
    "parts_inventory": (SKIP, {}),
    "parts_stock": (SKIP, {}),
    "pay_raises": (MERGE, {"user_id": U, "by_id": U}),
    "perdiem_days": (MERGE, {"user_id": U}),
    "perdiem_weeks": (MERGE, {"user_id": U}),
    "perf_reviews": (MERGE, {"user_id": U, "by_id": U}),
    "perk_paid": (MERGE, {"user_id": U}),
    "personal_loans": (MERGE, {"user_id": U}),
    "play_sessions": (MERGE, {"user_id": U}),
    "poll_votes": (SKIP, {}),
    "polls": (SKIP, {}),
    "profit_share_lines": (SKIP, {}),
    "profit_share_runs": (SKIP, {}),
    "pto_used": (MERGE, {"user_id": U, "time_off_id": "time_off"}),
    "push_subs": (SKIP, {}),
    "repair_queue": (MERGE, {"truck_id": T, "trailer_id": TR, "mechanic_id": NULL, "created_by": U}),
    "reset_codes": (SKIP, {}),
    "rest_saves": (SKIP, {}),
    "retire_paid": (SKIP, {}),
    "retire_prefs": (MERGE, {"user_id": U}),
    "rival_bids": (SKIP, {}),
    "rival_dd": (SKIP, {}),
    "rival_history": (SKIP, {}),
    "rival_offers": (SKIP, {}),
    "rival_reports": (SKIP, {}),
    "rival_shares": (SKIP, {}),
    "rivals": (SKIP, {}),
    "road_points": (SKIP, {}),
    "roadside_events": (MERGE, {"user_id": U, "job_id": J, "truck_id": T}),
    "safe_trip_paid": (MERGE, {"job_id": J, "user_id": U}),
    "safety_paid": (MERGE, {"job_id": J}),
    "save_fee_slots": (SKIP, {}),
    "save_links": (SKIP, {}),
    "save_sync": (SKIP, {}),
    "bill_warnings": (SKIP, {}),
    "savings_prefs": (MERGE, {"user_id": U}),
    "season_awards": (SKIP, {}),
    "season_closes": (SKIP, {}),
    "settings": (SKIP, {}),
    "settings_history": (SKIP, {}),
    "share_options": (SKIP, {}),
    "share_prices": (SKIP, {}),
    "share_quarters": (SKIP, {}),
    "sponsorships": (SKIP, {}),
    "tax_paid": (SKIP, {}),
    "income_tax_years": (SKIP, {}),
    "tax_returns": (SKIP, {}),
    "tender_bids": (SKIP, {}),
    "tender_loads": (SKIP, {}),
    "tenders": (SKIP, {}),
    "big_projects": (SKIP, {}),
    "big_project_partners": (SKIP, {}),             # shared over the seller's own join-code links
    "big_joint": (SKIP, {}),
    "big_project_lines": (SKIP, {}),
    "big_project_bids": (SKIP, {}),
    "big_project_pays": (SKIP, {}),
    "world_events": (SKIP, {}),                     # each company has its own news
    "event_links": (SKIP, {}), "event_news": (SKIP, {}),
    "event_pay": (SKIP, {}), "relief": (SKIP, {}), "relief_loads": (SKIP, {}),      # its waiting loads are called off: relief.leave_behind
    "big_project_loads": (SKIP, {}),                # its waiting loads are called off: bigprojects.leave_behind
    "terminal_bonuses": (SKIP, {}),
    "terminal_buildings": (SKIP, {}),
    "terminal_gains": (SKIP, {}),
    "terminal_rent": (SKIP, {}),
    "terminal_requests": (SKIP, {}),
    "terminal_winners": (SKIP, {}),
    "terminals": (SKIP, {}),
    "time_off": (MERGE, {"user_id": U, "created_by": U}),
    "trailer_lease_plans": (SKIP, {}),
    "trailer_leases": (MERGE, {"trailer_id": TR, "plan_id": NULL, "created_by": U}),
    "trailers": (MERGE, {"garage_id": G, "owner_user_id": U, "wear_user": U}),
    "training": (MERGE, {"user_id": U, "by_user": U}),
    "training_records": (MERGE, {"user_id": U}),
    "trip_legs": (MERGE, {"trip_id": "trips", "contract_id": C, "job_id": J}),
    "trips": (MERGE, {"driver_id": U, "created_by": U}),
    "game_clocks": (MERGE, {"user_id": U}),
    "trailer_permits": (MERGE, {"trailer_id": TR, "created_by": U}),
    "truck_permits": (MERGE, {"truck_id": T, "created_by": U}),
    "truck_upgrades": (MERGE, {"truck_id": T}),
    "truck_warranties": (MERGE, {"truck_id": T, "by_id": U}),
    "trucks": (MERGE, {"garage_id": G, "assigned_user_id": U, "game_wear_user": U, "terminal_id": NULL,
                       "last_terminal_id": NULL}),
    "upgrade_savings": (MERGE, {"truck_id": T, "user_id": U}),
    "user_achievements": (MERGE, {"user_id": U}),
    "user_milestones": (MERGE, {"user_id": U}),
    "users": (MERGE, {"division_id": "divisions", "custom_role_id": "custom_roles", "garage_id": G,
                      "mentor_id": U, "referred_by": U, "terminal_id": NULL}),
    "weather_pay": (MERGE, {"job_id": J, "user_id": U}),
    "welcome_done": (MERGE, {"user_id": U}),
    "welcome_ticks": (MERGE, {"user_id": U}),
    "work_order_parts": (SKIP, {}),
    "work_orders": (MERGE, {"truck_id": T, "trailer_id": TR, "plan_id": "maint_plans"}),
}

# Per-company values on a member that can't be shared with the buyer's members (unique, or tied to the seller's PC)
USER_CLEAR = ("agent_token", "ref_code", "cal_token", "locked_until", "failed_logins")


# ------------------------------------------------------------------ valuation
def valuation(now=None):
    """{"trucks", "trailers", "garages", "cargo", "sites", "cash", "loans", "price", "members", "truck_count", "games"} for this company."""
    from . import cargomarket, economy, industries
    from .fleetplus import truck_value
    now = now or time.time()
    trucks = 0.0
    count = 0
    games = set()
    for t in db.q("SELECT * FROM trucks WHERE status NOT IN ('sold', 'returned')"):
        count += 1
        if t.get("game"):
            games.add(t["game"])
        v = truck_value(t, now)
        trucks += v["offer"] if v else 0.0
    trailers = 0.0
    for r in db.q("SELECT purchase_price, market_price FROM trailers WHERE COALESCE(owned, 1)=1 AND COALESCE(leased, 0)=0 "
                  "AND COALESCE(status, '') NOT IN ('sold', 'returned')"):
        trailers += float(r["market_price"] or 0) or float(r["purchase_price"] or 0) * 0.5
    garages = float(db.val("SELECT SUM(purchase_price) FROM garages", (), 0) or 0) * 0.6
    cargo = cargomarket.stock_value()                  # what's in storage, at today's price less the market's fee
    sites = industries.value()                         # its farms and wells, at what they sell for
    cash = economy.balance()
    loans = float(db.val("SELECT SUM(balance) FROM loans WHERE status='active'", (), 0) or 0)
    price = max(10_000.0, round(trucks + trailers + garages + cargo + sites + cash - loans, -2))
    return {"trucks": round(trucks, 2), "trailers": round(trailers, 2), "garages": round(garages, 2),
            "cargo": cargo, "sites": sites, "cash": round(cash, 2), "loans": round(loans, 2), "price": price,
            "members": db.val("SELECT COUNT(*) FROM users WHERE status='active'", (), 0),
            "truck_count": count, "games": sorted(games)}


# ------------------------------------------------------------------ sealing
def new_keypair():
    """(private key as hex, public key as hex) for one offer."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives import serialization as s
    k = X25519PrivateKey.generate()
    raw = k.private_bytes(s.Encoding.Raw, s.PrivateFormat.Raw, s.NoEncryption())
    pub = k.public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw)
    return raw.hex(), pub.hex()


def _key(shared, eph_pub, offer_id):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(hashes.SHA256(), 32, salt=eph_pub, info=INFO + b"/" + str(offer_id).encode()).derive(shared)


def seal(data, buyer_pub_hex, offer_id):
    """Encrypt bytes to the buyer's public key. Only the buyer's private key opens it."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives import serialization as s
    peer = X25519PublicKey.from_public_bytes(bytes.fromhex(buyer_pub_hex))
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw)
    nonce = secrets.token_bytes(12)
    body = AESGCM(_key(eph.exchange(peer), eph_pub, offer_id)).encrypt(nonce, zlib.compress(data, 6),
                                                                       MAGIC + str(offer_id).encode())
    return MAGIC + eph_pub + nonce + body


def unseal(blob, priv_hex, offer_id):
    """The bytes seal() locked; ValueError if they were changed, or sealed for someone else or another offer."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not isinstance(blob, bytes) or len(blob) < len(MAGIC) + 44 or not blob.startswith(MAGIC):
        raise ValueError("The company package is damaged.")
    eph_pub, nonce, body = blob[5:37], blob[37:49], blob[49:]
    me = X25519PrivateKey.from_private_bytes(bytes.fromhex(priv_hex))
    try:
        plain = AESGCM(_key(me.exchange(X25519PublicKey.from_public_bytes(eph_pub)), eph_pub, offer_id)).decrypt(
            nonce, body, MAGIC + str(offer_id).encode())
    except InvalidTag:
        raise ValueError("The company package couldn't be opened (it was changed, or wasn't made for this offer).")
    try:
        d = zlib.decompressobj()
        out = d.decompress(plain, 1024 * 1024 * 1024)
        if d.unconsumed_tail:
            raise ValueError("The company package is too large.")
        return out
    except zlib.error:
        raise ValueError("The company package is damaged.")


def snapshot():
    """This company's database as bytes (a consistent copy, the same way a move file makes one)."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="fmp-buyout-")
    try:
        path = os.path.join(tmp, "fleet.db")
        dst = sqlite3.connect(path)
        db.conn().backup(dst)
        dst.close()
        with open(path, "rb") as fh:
            return fh.read()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ merging
def unmapped(conn=None):
    """Tables in the buyer's database that TABLES doesn't decide about (a new table has to be added to the map)."""
    c = conn or db.conn()
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    return sorted(names - set(TABLES))


def _cols(c, table):
    return [(r[1], r[5]) for r in c.execute(f"PRAGMA table_info({db.ident(table)})")]  # nosec B608  # fixed names


def _unique_name(c, wanted, taken):
    base = re.sub(r"\s+", "", str(wanted or "member"))[:28] or "member"
    name, n = base, 1
    while name.lower() in taken:
        n += 1
        name = f"{base}-{n}"
    taken.add(name.lower())
    return name


def merge(path, price, company, buyer_uid=None, now=None, marker=None):
    """Merge the company database at `path` into this one and pay `price` for it, in one transaction.
    Returns {"members", "trucks", "jobs", "renamed": [(old, new)], "owner_id"}; raises ValueError (nothing changed)."""
    from . import move
    move.check_db(path, "company package")
    now = now or time.time()
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    c = db.conn()
    src_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    dst_tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    work = [t for t, (mode, _m) in TABLES.items() if mode == MERGE and t in src_tables and t in dst_tables]
    # every merged table with an id gets its rows moved past the buyer's highest id (ever used)
    off = {}
    for t in work:
        if any(n == "id" and pk for n, pk in _cols(c, t)):
            hi = c.execute(f"SELECT MAX(id) FROM {db.ident(t)}").fetchone()[0] or 0  # nosec B608  # fixed names
            seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (t,)).fetchone() \
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else None
            off[t] = max(int(hi), int(seq[0]) if seq else 0)
    taken = {r[0].lower() for r in c.execute("SELECT username FROM users")}
    discord_taken = {r[0] for r in c.execute("SELECT discord_id FROM users WHERE discord_id IS NOT NULL")} \
        if "discord_id" in {n for n, _ in _cols(c, "users")} else set()
    renamed, counts, owner_id = [], {}, None
    if c.in_transaction:
        c.commit()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("PRAGMA defer_foreign_keys=ON")
        from . import economy
        if economy.balance() < float(price):          # checked inside the transaction: nothing can spend it meanwhile
            raise ValueError("The company account can't cover the price.")
        for t in work:
            links = TABLES[t][1]
            dcols = [n for n, _pk in _cols(c, t)]
            scols = {n for n, _pk in _cols(src, t)}
            cols = [n for n in dcols if n in scols]
            if not cols:
                continue
            where = " WHERE account<>'company'" if t == "ledger" else ""
            sql = f"SELECT {','.join(cols)} FROM {t}{where}"  # nosec B608  # names come from the databases' own schema
            ins = f"INSERT OR IGNORE INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"  # nosec B608
            n = 0
            for row in src.execute(sql):
                r = dict(zip(cols, row))
                if t in off and isinstance(r.get("id"), int):
                    r["id"] += off[t]
                for col, target in links.items():
                    if col not in r or r[col] is None:
                        continue
                    if target is None or target not in off:
                        r[col] = None              # points into a table that isn't merged
                    elif isinstance(r[col], int):
                        r[col] += off[target]
                if t == "users":
                    old = r.get("username")
                    r["username"] = _unique_name(c, old, taken)
                    if r["username"] != old:
                        renamed.append((old, r["username"], r["id"]))
                    if r.get("role") == "owner":
                        owner_id = r["id"]
                    if r.get("role") in ("owner", "admin", "dispatcher"):
                        r["role"] = "driver"
                    if "custom_role_id" in r:
                        r["custom_role_id"] = None      # the buyer decides who gets extra powers
                    for k in USER_CLEAR:
                        if k in r:
                            r[k] = 0 if k == "failed_logins" else None
                    if r.get("discord_id") in discord_taken:
                        r["discord_id"] = None
                if t == "users" and "career_step" in r:
                    r["career_step"], r["career_told"] = 1, 0        # a step on the seller's ladder means nothing on the buyer's
                if t == "trucks" and "career_step" in r:
                    r["career_step"] = 0
                if t == "contracts" and r.get("crew_id"):               # the crew stays behind
                    r["crew_id"], r["status"] = None, "open" if r["status"] == "assigned" else r["status"]
                if t == "contracts" and r.get("link_uuid"):              # shared with a linked company (linkup.py): the link stays behind
                    if r["status"] in ("open", "assigned") and (r["link_from"] or r["link_by"]):
                        r["status"] = "cancelled"
                    r.update({k: "" for k in ("link_uuid", "link_from", "link_src", "link_state", "link_taken", "link_by", "link_project")})
                if t == "maint_plans":
                    r["active"] = 0                     # "every truck" would now mean the buyer's too: they turn it on
                cur = c.execute(ins, tuple(r[k] for k in cols))
                n += cur.rowcount
            counts[t] = n
        if {"cargo_lots", "cargo_market"} <= src_tables:                 # a package from before the Cargo Market has none
            from . import cargomarket, industries
            if "industry_sites" in src_tables:                              # before the cargo: it may be in their yards
                counts["sites"] = industries.take_over(c, src, now)
            counts["cargo"] = cargomarket.take_over(c, src, now, off.get("contracts", 0))
        if "big_project_loads" in src_tables:
            from . import bigprojects
            bigprojects.leave_behind(c, src, off.get("contracts", 0))
        if "relief_loads" in src_tables:
            from . import relief
            relief.leave_behind(c, src, off.get("contracts", 0))
        for old, new, uid in renamed:
            c.execute("INSERT INTO notifications(user_id, kind, text, link, read, created_at) VALUES (?,?,?,?,0,?)",
                      (uid, "info", f"Your company joined {db.setting('company_name', '') or 'a new company'}. "
                                    f"Your username is now {new} (it was {old}).", "/profile", now))
        c.execute("INSERT INTO ledger(account, user_id, category, amount, description, created_at, entered_by) "
                  "VALUES ('company', NULL, ?, ?, ?, ?, ?)",
                  (f"acquisition: {company}"[:80], -round(float(price), 2),
                   f"Bought {company} (a player's company): its members, fleet and history joined.", now, buyer_uid))
        if marker:                  # "this offer is merged", in the same transaction: never merged twice
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, '1')", (marker,))
        c.commit()                  # deferred foreign keys: a broken link fails here and everything rolls back
    except Exception:
        c.rollback()
        raise
    finally:
        src.close()
    return {"members": counts.get("users", 0), "trucks": counts.get("trucks", 0), "jobs": counts.get("jobs", 0),
            "cargo": counts.get("cargo", 0), "sites": counts.get("sites", 0),
            "renamed": [(o, n) for o, n, _ in renamed], "owner_id": owner_id}


def archive(path, cid):
    """Keep the seller's whole database next to the buyer's, for reference."""
    folder = os.path.join(os.path.dirname(db.DB_PATH), "acquired")
    os.makedirs(folder, exist_ok=True)
    safe = re.sub(r"[^A-Z0-9-]", "", str(cid).upper())[:24] or "company"
    dest = os.path.join(folder, f"{safe}-{time.strftime('%Y-%m-%d')}.db")
    shutil.copyfile(path, dest)
    return dest


def summary_json(v):
    return json.dumps(v, separators=(",", ":"))
