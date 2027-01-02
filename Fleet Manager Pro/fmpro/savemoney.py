"""The save game is the truth about money.

The Owner links game profiles on this PC to Fleet Manager Pro accounts (Save game page):
  company   the company account follows the bank balance in one profile's newest save (the Owner's, one game);
  driver    a driver's My Bank follows the bank balance in their own profile's newest save.
Every time the game saves (autosaves too), the account's balance as it was when the save was written is compared with
the save's bank balance, and the difference is booked as one "adjustment" entry dated at the save, so the account
equals the game. Anything Fleet Manager Pro booked that the game doesn't know about is undone that way, and anything
the game did that telemetry couldn't see (truck and garage purchases, game loans, repairs at real prices) comes in.
Entries made by hand (Finance > Entry, Expenses > Add expense) after the profile was linked are kept on top of the
save's balance: the game can't know about them, and undoing them would make manual entries pointless. So are the
company's own maintenance and wear charges (Fleet > Record maintenance, DVIR repairs, and the repair charge for wear
removed in the game), and the fines Fleet Manager Pro itself gives (ELD and HOS violations, roadside inspections,
licence points cleared, traffic tickets): they are Fleet Manager Pro's charges, and a save must not hand that money
back. Fines the game gives are in the save's bank already, so those are still matched to it.

Those fees can also be taken out of the game's own bank (pay_fees): a new save slot "Fleet Manager Pro - Fees paid" is
written from the newest save with the bank lowered by what's owed, and the player loads it in the game. The game
can't be changed while it runs, so that's the only way. Whether the slot was loaded is told by the next saves: a save
written after the slot whose bank is lower than expected by about the fees (at least half of them) came from it. From
then on the paid amount is no longer kept on top (it's in the save). Until then nothing changes, so a slot that is
never loaded costs nothing. A big game expense Fleet Manager Pro can't see (a truck bought, say) in the old save could
be taken for it; the Save game page says when it decided, and "That wasn't the Fees paid slot" undoes it (undo_paid).

Money Fleet Manager Pro earns that the game never paid (customer and contract bonuses, broker premiums, fuel savings,
investment returns; a driver's savings interest and retirement growth) is kept on top the same way, and so are its
customer penalties. When those earnings come to more than the fees, Fleet Manager Pro owes the save money: every time
the game saves, the slot "Fleet Manager Pro Fees Received" is written by itself (auto_settle; Settings:
fees_received_auto) from that newest save with the bank raised by what's owed, ready to load. The Fees paid slot is
written by itself the same way whenever its charges come to AUTO_MIN or more (Settings: fees_paid_auto). Since 2.1.22
that's everything it charges that the game never sees (garage upkeep, insurance, taxes, a driver's household bills too),
not only maintenance and fines; entries made by hand stay on top of the save and are never taken out of it.

Reading saves is read-only: the game's files are never changed. The first adjustment ever made is preceded by a backup
of the company database.
"""
import logging
import math
import os
import re
import struct
import threading
import time

from . import db, savegame

log = logging.getLogger("fmpro.savemoney")
CATEGORY = "save game"
LATE = 5            # seconds: telemetry may book an event just after the game saved it
SETTLE = 2          # seconds: a save younger than this may still be being written
EVERY = 5           # seconds between checks for a newer save (only file times are read)
GAMES = ("ats", "ets2")
# ledger categories that stay on top of the save, like entries made by hand: Fleet Manager Pro's own charges, which the
# game never sees. Not "fines": those are the game's own fines, already taken from the save's bank.
# Also kept: money Fleet Manager Pro adds that the game never paid (a broker's premium on a load, negative fees) and its
# other charges (factoring an invoice, the company's retirement match, an early retirement withdrawal's penalty).
# The company growth spending too (training, marketing, upgrades, fuel contracts and savings, investments, the reserve):
# money moved to the investment and reserve accounts leaves the game's bank, and comes back when it returns.
KEPT = ("maintenance", "repairs", "compliance fine", "inspection fine", "licence fine", "traffic ticket",
        "factoring fee", "invoice late fee", "broker premium", "retirement match", "retirement penalty", "retirement forfeit",
        "training", "marketing", "sponsorship", "office upgrade", "office costs", "truck upgrade", "fuel contract",
        "fuel savings", "investment", "investment return", "reserve", "reserve cover",
        "cargo stock", "cargo trading", "storage rent", "site purchase", "site sale", "site costs", "site repairs", "site upgrade", "supply deals", "deal penalty", "project pay", "project penalty", "rival shares", "share trading", "lawyer fees", "crew wages", "crew freight", "crew fuel", "crew repairs", "crew fines", "crew training",
        "contract bonus", "customer bonus", "customer penalty",
        "dividend", "fuel card", "truck market sale", "trailer market sale", "warranty",
        "cargo claim", "paid time off", "expense claim", "fuel bonus", "shop repair credit", "medical exam",
        # 2.2.07: scorecard, roadside, mergers and shares money the game never sees
        "safe trip bonus", "safety rating", "cargo theft", "tow and roadside repair", "due diligence",
        "rival acquisition", "acquisition hidden costs", "acquisition integration", "trucks sold to a rival",
        "share issue", "shareholder dividend", "stock options",
        # 2.2.12: money a load earns on top that the game never pays (they used to be undone at the next save)
        "hazard pay", "terminal bonus", "market premium", "event pay", "event fuel", "relief bonus",
        # 2.2.66: terminal upgrades and their upkeep (buildings.py)
        "terminal building", "terminal upkeep", "terminal parking", "rival research",
        # 2.2.16: the delivery reputation's bonus or penalty on every load
        "reputation bonus", "reputation penalty",
        # 2.2.44: bankruptcy: without these the next save would bring the debt back
        "bankruptcy fee", "bankruptcy settlement", "bankruptcy sale", "bankruptcy payment")
# on a driver's own profile (not sharing the company's save), also kept: interest and growth Fleet Manager Pro pays into
# their savings and retirement accounts, which count as part of the game's bank but the game never paid
# (and a home of their own: what they paid for it, its rent and its sale; rainy-day surprises, vacations, hobby vehicles and side businesses)
DRIVER_KEPT = ("savings interest", "retirement growth", "retirement match", "house", "house income", "surprise", "vacation",
               "hobby", "hobby sale", "side business", "side income", "credit card", "card payment", "tuition", "family", "truck show", "show prize", "vehicle inspection", "vehicle registration")
# 2.1.22: everything else Fleet Manager Pro charges that the game never sees comes out of the save too (it used to be
# undone at the next save). Counted only from when that began (setting save_spend_from), so older charges aren't billed
# afterwards. Not leases, loans or truck/trailer/garage purchases (the game charges those itself, or they come in
# pairs), not driver pay (other drivers' loads aren't in the save either) and never entries made by hand.
SPENT = ("garage upkeep", "insurance", "corporate tax", "fuel tax", "registration", "permits")
DRIVER_SPENT = ("income tax", "household")
# 2.2.66: more that only Fleet Manager Pro knows about and a save used to hand back (a tender's better rate: take away).
# Counted only from the first start of that version (setting save_costs_from), so older costs aren't billed afterwards.
# STAFF is what the company pays members on top of their loads, on their next payday.
STAFF = ("profit share", "season bonus", "referral bonus", "driver bonus")
COSTS = ("terminal fee", "terminal rent", "terminal garage", "terminal transfer", "mechanic wages", "mechanic training",
         "shop parts", "tender penalty", "tender rate", "rival buyout", "home time", "per diem", "accident charge", *STAFF)
# the same for a whole company bought from or sold to a player: the other company's name is in the category
# (buyout_merge.merge, buyout._seller_progress)
SALES = ("acquisition: %", "sold to %")
# the same money on the member's pay slip, with the other extras the company pays (their company side is in KEPT). Not
# load pay and overtime: the game paid the load itself. See staff_paid. Holiday, safety and sign-on bonuses ("driver bonus")
# are in perk_paid instead: a holiday bonus can have any name.
PAY_EXTRAS = ("Profit share %", "Season % bonus: %", "Referral bonus: %", "Fuel-efficiency bonus for %", "Safe-trip bonus, job #%",
              "Paid time off: %", "Expense claim #%")
DRIVER_ACCOUNTS = "('driver','savings','retirement')"
# 2.2.12: money Fleet Manager Pro earns (every line above that adds money: broker premiums, contract bonuses, hazard
# pay, insurance paid back, a driver's holiday bonus...) is never netted against its fees: it goes into the Fees
# Received slot in full, and the fees come out through the Fees paid slot on their own. Earnings of these kinds from
# the BACKPAY_DAYS before the company's save was linked never reached the game's bank: they're put in once too.
EARNED = ("broker premium", "invoice late fee", "contract bonus", "customer bonus", "hazard pay", "terminal bonus", "market premium", "event pay", "relief bonus",
          "fuel savings", "fuel card", "fuel bonus", "safety rating", "safe trip bonus", "investment return", "cargo trading", "supply deals", "project pay", "share trading", "crew freight",
          "dividend", "cargo claim", "warranty", "shop repair credit", "reputation bonus", "green bonus", "tender rate")
BACKPAY_DAYS = 30
AUTO_MIN = 100      # the Fees Received slot is written by itself from this much (a smaller one could be mistaken)
FEES_TITLE = "Fleet Manager Pro - Fees paid"     # the slot that takes those fees out of the game's bank
SETTLE_TITLE = "Fleet Manager Pro Fees Received"  # the slot when Fleet Manager Pro owes the save money instead
OLD_TITLES = ("Fleet Manager Pro - Settle up",)   # that slot's name before 2.1.13: still not a real save
WEAR_PARTS = ("engine", "transmission", "cabin", "chassis")
WORN_AT = 15.0      # % permanent wear on any part: a hired driver's truck worth thinking about replacing
lock = threading.RLock()
_errors = {}        # link key -> what went wrong at the last check
_names = {}         # save folder -> (info.sii time, slot name)
_details = {}       # game.sii path -> (time, details) for the Save game page
_last_run = [0.0]

# --------------------------------------------------------------------------------------------- reading a save
UNIT_RE = re.compile(r"^(\w+) : ([\w.]+) \{\r?\n(.*?)^\}", re.M | re.S)
FIELD_RE = re.compile(r"^ ([\w\[\]]+): ?(.*?)\r?$", re.M)
PART_RE = re.compile(r"^/def/vehicle/truck/([\w.]{1,80})/(engine|transmission|chassis|cabin)/(\w{1,80})\.sii$")
TAG_RE = re.compile(r"<[^>]*>")


def parse_units(text, wanted=None):
    """{unit id: (type, {field: value})} for the wanted unit types."""
    units = {}
    for m in UNIT_RE.finditer(text):
        typ, uid, body = m.group(1), m.group(2), m.group(3)
        if wanted and typ not in wanted:
            continue
        fields = {}
        for k, v in FIELD_RE.findall(body):
            v = v.strip()
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                v = v[1:-1]
            fields[k] = v
        units[uid] = (typ, fields)
    return units


def num(v, default=0):
    """A number from the save, or default. NaN, infinity and absurd values (damaged saves) count as missing."""
    try:
        x = int(v)
    except (TypeError, ValueError):
        try:
            x = float(v)
        except (TypeError, ValueError):
            return default
    if isinstance(x, float) and not math.isfinite(x) or abs(x) > 10 ** 15:
        return default
    return x


def arr(fields, name):
    """An array field. Its count comes from the file, so it's capped: a damaged save can't make a huge list."""
    n = num(fields.get(name, 0))
    n = max(0, min(int(n) if isinstance(n, (int, float)) else 0, len(fields)))
    return [fields.get(f"{name}[{i}]") for i in range(n)]


def sii_float(v):
    """A decimal: plain ('0.1') or SCS's hex float ('&3dcccccd'). None when it's neither or not sane."""
    v = (v or "").strip() if isinstance(v, str) else v
    if isinstance(v, str) and v.startswith("&"):
        try:
            x = struct.unpack(">f", bytes.fromhex(v[1:].rjust(8, "0")[-8:]))[0]
        except ValueError:
            return None
    else:
        x = num(v, None)
    return float(x) if x is not None and math.isfinite(x) and abs(x) < 10 ** 6 else None


def nice(token):
    """'company.volatile.gld_frm.dodge_city' / 'dodge_city' -> 'Dodge City'."""
    return (token or "").split(".")[-1].replace("_", " ").title()


def plate_text(v):
    return " ".join(TAG_RE.sub("", str(v or "")).split("|")[0].split())[:40]


BANK_UNITS = {"economy", "bank"}
DETAIL_UNITS = {"economy", "bank", "player", "driver_ai", "driver_player", "profit_log", "profit_log_entry", "garage",
                "bank_loan", "vehicle", "vehicle_accessory"}
HIRED_UNITS = {"economy", "player", "driver_ai", "profit_log", "profit_log_entry"}


def bank_of(text):
    """The money in a save: {"balance", "game_time"}. Raises SaveError when the save has no bank."""
    units = parse_units(text, {"economy", "bank"})
    econ = next((f for t, f in units.values() if t == "economy"), None)
    if econ is None:
        raise savegame.SaveError("The save has no economy section (damaged, or not a game save).")
    bank = units.get(econ.get("bank"), ("", None))[1]
    if bank is None or num(bank.get("money_account"), None) is None:
        raise savegame.SaveError("The save has no bank balance.")
    return {"balance": float(num(bank.get("money_account"))), "game_time": num(econ.get("game_time"), None)}


def details(text):
    """Everything about money and the business in a save, for the Save game page: bank, game loans, your hired
    (AI) drivers with what they earned and cost, garages and your trucks (with the hired driver in its garage slot and
    its wear: repairable, and permanent, which only replacing the truck clears)."""
    units = parse_units(text, DETAIL_UNITS)
    econ = next((f for t, f in units.values() if t == "economy"), None)
    if econ is None:
        raise savegame.SaveError("The save has no economy section (damaged, or not a game save).")
    bank = units.get(econ.get("bank"), ("", {}))[1]
    player = units.get(econ.get("player"), ("", {}))[1]
    loans = []
    for lid in arr(bank, "loans"):
        lf = units.get(lid, ("", {}))[1]
        loans.append({"amount": num(lf.get("amount")), "original": num(lf.get("original_amount")),
                      "rate": sii_float(lf.get("interest_rate")), "months": num(lf.get("duration")),
                      "left": num(lf.get("time_left"))})

    def entries(log_id):
        lf = units.get(log_id, ("", {}))[1]
        out = []
        for eid in arr(lf, "stats_data"):
            e = units.get(eid, ("", {}))[1]
            if e:
                out.append({k: num(e.get(k)) for k in ("revenue", "wage", "maintenance", "fuel", "distance")}
                           | {"cargo": nice(e.get("cargo", "")), "from": nice(e.get("source_city", "")),
                              "to": nice(e.get("destination_city", "")), "day": num(e.get("timestamp_day"))})
        return out

    drivers, you = [], []
    for did in arr(player, "drivers"):
        typ, df = units.get(did, ("", {})) if did and did != "null" else ("", {})
        if typ == "driver_player":
            you = entries(df.get("profit_log"))
        elif typ == "driver_ai":
            es = entries(df.get("profit_log"))
            drivers.append({"id": did.split(".")[-1], "xp": num(df.get("experience_points")),
                            "home": nice(df.get("hometown")), "city": nice(df.get("current_city")),
                            "skills": {k: num(df.get(k)) for k in ("adr", "long_dist", "heavy", "fragile", "urgent",
                                                                   "mechanical")},
                            "jobs": sum(1 for e in es if e["revenue"] > 0), "revenue": sum(e["revenue"] for e in es),
                            "costs": sum(e["wage"] + e["maintenance"] + e["fuel"] for e in es),
                            "wage": sum(e["wage"] for e in es), "fuel": sum(e["fuel"] for e in es),
                            "maintenance": sum(e["maintenance"] for e in es),
                            "km": sum(e["distance"] for e in es)})
    garages = []
    slot = {}                                   # truck unit -> (hired driver, garage): a garage pairs them by slot
    for uid, (t, f) in units.items():
        if t == "garage" and num(f.get("status")) > 0:
            ds = arr(f, "drivers")
            for i, vid in enumerate(arr(f, "vehicles")):
                d = ds[i] if i < len(ds) else None
                if vid and vid != "null":
                    slot[vid] = (d.split(".")[-1] if d and d != "null" else None, nice(uid))
            garages.append({"city": nice(uid), "drivers": len([x for x in arr(f, "drivers") if x and x != "null"]),
                            "driver_ids": [x.split(".")[-1] for x in arr(f, "drivers") if x and x != "null"],
                            "trucks": len([x for x in arr(f, "vehicles") if x and x != "null"]),
                            "slots": max(len(arr(f, "vehicles")), len(arr(f, "drivers")))})
    garages.sort(key=lambda g: g["city"])
    trucks = []
    ids = []
    for tid in [player.get("assigned_truck"), player.get("my_truck")] + arr(player, "trucks"):
        if tid and tid != "null" and tid not in ids:
            ids.append(tid)
    for tid in ids[:100]:
        typ, vf = units.get(tid, ("", {}))
        if typ != "vehicle":
            continue
        model = None
        for aid in arr(vf, "accessories"):
            at, af = units.get(aid, ("", {}))
            m = PART_RE.match(af.get("data_path", "")) if at == "vehicle_accessory" else None
            if m:
                model = m.group(1)
                break
        if model:
            odo = num(vf.get("odometer"))
            wear = {p: sii_float(vf.get(f"{p}_wear")) or 0.0 for p in WEAR_PARTS}
            gone = {p: sii_float(vf.get(f"{p}_wear_unfixable")) or 0.0 for p in WEAR_PARTS}
            part = max(gone, key=gone.get)
            driver, garage = slot.get(tid, (None, None))
            trucks.append({"plate": plate_text(vf.get("license_plate")), "model": model.replace(".", " ").title(),
                           "odo_km": odo if 0 < odo < 10 ** 8 else None, "driver": driver, "garage": garage,
                           "yours": tid in (player.get("assigned_truck"), player.get("my_truck")),
                           "wear": round(max(wear.values()) * 100, 1),          # repairable (the game services hired trucks)
                           "worn": round(gone[part] * 100, 1), "worn_part": part})  # permanent, the most-worn part
    return {"balance": num(bank.get("money_account")), "game_time": num(econ.get("game_time"), None),
            "loans": loans, "loan_total": sum(x["amount"] for x in loans), "deductible": num(bank.get("coinsurance_fixed")),
            "coinsurance": sii_float(bank.get("coinsurance_ratio")),
            "drivers": drivers, "you": {"jobs": sum(1 for e in you if e["revenue"] > 0),
                                         "revenue": sum(e["revenue"] for e in you),
                                         "repairs": sum(e["maintenance"] for e in you),
                                         "fuel": sum(e["fuel"] for e in you)},
            "garages": garages, "trucks": trucks}


# --------------------------------------------------------------------------------------------- finding the newest save
def hired_loads(text):
    """What your hired (AI) drivers earned, from their job logs in the save: {"drivers": n, "loads": n,
    "revenue": total, "km": loaded km, "cargo": {cargo id: [revenue, km, loads]}}.

    The game's log isn't one line per job: pay, distance, fuel and repairs are separate entries, and a long job's
    distance can be split over days. So the overall rate is total pay over total loaded distance; a cargo gets its
    own rate only from entries that name the cargo and carry both pay and distance."""
    units = parse_units(text, HIRED_UNITS)
    econ = next((f for t, f in units.values() if t == "economy"), None)
    out = {"drivers": 0, "loads": 0, "revenue": 0.0, "km": 0.0, "cargo": {}}
    if econ is None:
        return out
    player = units.get(econ.get("player"), ("", {}))[1]
    for did in arr(player, "drivers"):
        typ, df = units.get(did, ("", {})) if did and did != "null" else ("", {})
        if typ != "driver_ai":
            continue
        out["drivers"] += 1
        log_ = units.get(df.get("profit_log"), ("", {}))[1]
        for eid in arr(log_, "stats_data"):
            e = units.get(eid, ("", {}))[1]
            if not e:
                continue
            rev, km = num(e.get("revenue")), num(e.get("distance"))
            on_job = (e.get("distance_on_job") or "").strip() == "true"
            out["revenue"] += max(0, rev)
            if on_job:
                out["km"] += max(0, km)
            if rev > 0:
                out["loads"] += 1
            cargo = (e.get("cargo") or "").strip().strip('"')
            cargo = cargo[6:] if cargo.startswith("cargo.") else cargo
            if cargo and rev > 0 and km > 0:
                c = out["cargo"].setdefault(cargo, [0.0, 0.0, 0])
                c[0] += rev
                c[1] += km
                c[2] += 1
    return out


def _slot_name(folder):
    info = os.path.join(folder, "info.sii")
    try:
        t = os.path.getmtime(info)
    except OSError:
        t = None
    hit = _names.get(folder)
    if hit and hit[0] == t:
        return hit[1]
    name = savegame._slot_name(folder)
    _names[folder] = (t, name)
    return name


def newest_save(profile_dir):
    """The newest real save in a profile: {"path", "slot", "name", "mtime"}, or None. This app's own slots (contracts:
    copies of a save with a job added; fees paid: a copy with the bank lowered) don't count."""
    sdir = os.path.join(profile_dir, "save")
    try:
        names = os.listdir(sdir)
    except OSError:
        return None
    found = []
    for s in names:
        if s.startswith(savegame.SLOT_PREFIX) or s.endswith(".tmp"):
            continue
        g = os.path.join(sdir, s, "game.sii")
        try:
            found.append((os.path.getmtime(g), s, g))
        except OSError:
            pass
    for mtime, s, g in sorted(found, reverse=True):
        name = _slot_name(os.path.join(sdir, s))
        if not name.startswith(savegame.TITLE_PREFIX) and name not in (FEES_TITLE, SETTLE_TITLE, savegame.REST_TITLE, *OLD_TITLES):
            return {"path": g, "slot": s, "name": name, "mtime": mtime}
    return None


def profiles(game, base_dirs=None):
    """This PC's profiles for a game: [{dir, name, latest}], newest first."""
    return [{"dir": p["dir"], "name": p["name"], "latest": p["latest"]} for p in savegame.list_profiles(game, base_dirs)]


# --------------------------------------------------------------------------------------------- links
def _same(a, b):
    return bool(a and b) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def links():
    """Every linked profile: [{key, account, user_id, label, game, profile}]. The company first.

    A driver's My Bank may follow the company's own profile (one player who is both): then the game's bank holds the
    company account and that My Bank together. The company link carries "with" (the driver's id) and "with_label", and
    the driver's link "shared": True; they're matched as one, with the difference booked to the company."""
    out = []
    g, p = db.setting("save_company_game", "") or "", db.setting("save_company_profile", "") or ""
    if g in GAMES and p:
        out.append({"key": "company", "account": "company", "user_id": None, "game": g, "profile": p,
                    "label": db.setting("company_name", "") or "Company", "with": None, "with_label": None})
    for r in db.q("""SELECT s.user_id, s.game, s.profile_dir, u.display_name FROM save_links s JOIN users u ON u.id=s.user_id
                     WHERE u.status!='removed' ORDER BY u.display_name COLLATE NOCASE"""):
        shared = bool(out) and out[0]["account"] == "company" and _same(r["profile_dir"], p) \
            and int(db.setting_f("save_shared_uid", 0)) == r["user_id"]
        out.append({"key": f"driver:{r['user_id']}", "account": "driver", "user_id": r["user_id"], "game": r["game"],
                    "profile": r["profile_dir"], "label": r["display_name"], "shared": shared})
        if shared:
            out[0]["with"], out[0]["with_label"] = r["user_id"], r["display_name"]
    return out


FROM_GAME = ("payday", "fines", "save game")    # on a My Bank sharing the company's save: what the game's bank has


def repair_payer(uid):
    """Whose linked save paid for a game repair this member made: ("company", None) when they play on the company's
    profile (sharing it, or the Owner without a profile of their own), ("driver", uid) for their own linked profile,
    None when the save they play in isn't linked (nothing of it can be put back)."""
    ls = links()
    mine = next((x for x in ls if x["account"] == "driver" and x["user_id"] == uid), None)
    if mine:
        return ("company", None) if mine.get("shared") else ("driver", uid)
    if any(x["key"] == "company" for x in ls) and db.val("SELECT role FROM users WHERE id=?", (uid,)) == "owner":
        return ("company", None)
    return None


def main_link(link):
    """The link that's matched to the save: the company's, for a My Bank that shares the company's profile."""
    if link and link.get("shared"):
        return next((x for x in links() if x["key"] == "company"), link)
    return link


def driver_total(uid, cutoff=None):
    """A driver's money in Fleet Manager Pro: My Bank plus pay earned and not paid yet (the wages pot), so pay moving
    from the company to them, and payday, don't change the total."""
    cutoff = time.time() + 1 if cutoff is None else cutoff
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account IN ('driver','wages','savings','retirement') AND user_id=? "
                        "AND created_at<=?", (uid, cutoff), 0.0) or 0.0, 2)


def _reshare():
    """After any link change: does a driver's My Bank share the company's profile? Sharing starts afresh when it begins
    (or the company is linked again): what that driver had then isn't in the game's bank, so it's set aside."""
    p = db.setting("save_company_profile", "") or ""
    uid = next((r["user_id"] for r in db.q("SELECT user_id, profile_dir FROM save_links") if _same(r["profile_dir"], p)), 0)
    if uid == int(db.setting_f("save_shared_uid", 0)) and not _reshare_all[0]:
        return
    _reshare_all[0] = False
    now = time.time()
    db.set_setting("save_shared_uid", uid or 0)
    db.set_setting("save_shared_at", now if uid else 0)
    db.set_setting("save_shared_base", driver_total(uid, now) if uid else 0)
    db.ex("DELETE FROM save_sync WHERE key='company'")
    if uid:
        db.ex("DELETE FROM save_sync WHERE key=?", (f"driver:{uid}",))
        log.info("save money: driver #%s's My Bank shares the company's profile (set aside %s)", uid,
                 db.setting("save_shared_base", 0))


_reshare_all = [False]


def shared_info():
    """The game's bank when a My Bank shares the company's save, for My Bank and Finance: {"uid", "label", "since",
    "company", "bank", "pending", "base", "holds", "save" (the bank in the last save read), "save_at"}; else None."""
    link = next((x for x in links() if x["key"] == "company"), None)
    if not link or not link.get("with"):
        return None
    uid = link["with"]
    last = db.one("SELECT bank, mtime FROM save_sync WHERE key='company'")
    company = account_balance(link)
    mine = round(db.val("SELECT SUM(amount) FROM ledger WHERE account IN ('driver','savings','retirement') AND user_id=?", (uid,),
                        0.0) or 0.0, 2)                    # savings is the driver's money too
    pending = round(db.val("SELECT SUM(amount) FROM ledger WHERE account='wages' AND user_id=?", (uid,), 0.0) or 0.0, 2)
    base = db.setting_f("save_shared_base", 0)
    return {"uid": uid, "label": link["with_label"], "since": db.setting_f("save_shared_at", 0), "company": company,
            "bank": mine, "pending": pending, "base": base, "holds": round(company + mine + pending - base, 2),
            "save": last["bank"] if last else None, "save_at": last["mtime"] if last else None}


def shared_part(link):
    """For a company link shared with a driver: (uid, since, set aside); else None."""
    if link.get("account") != "company" or not link.get("with"):
        return None
    return link["with"], db.setting_f("save_shared_at", 0), db.setting_f("save_shared_base", 0)


def link_company(game, profile_dir):
    """The company account follows this profile ('' / None: stop)."""
    with lock:
        if not profile_dir:
            db.set_setting("save_company_game", "")
            db.set_setting("save_company_profile", "")
            _reshare()
            return
        db.set_setting("save_company_game", game)
        db.set_setting("save_company_profile", profile_dir)
        db.set_setting("save_company_linked_at", time.time())
        db.ex("DELETE FROM save_sync WHERE key='company'")
        _reshare_all[0] = True                              # a driver on this profile: the bank holds both (links())
        _reshare()


def link_driver(uid, game, profile_dir):
    """A driver's My Bank follows this profile ('' / None: stop)."""
    with lock:
        db.ex("DELETE FROM save_links WHERE user_id=?", (uid,))
        db.ex("DELETE FROM save_sync WHERE key=?", (f"driver:{uid}",))
        if not profile_dir:
            _reshare()
            return
        db.ex("DELETE FROM save_links WHERE profile_dir=?", (profile_dir,))       # one My Bank per profile
        db.ex("INSERT INTO save_links(user_id, game, profile_dir, created_at) VALUES (?,?,?,?)",
              (uid, game, profile_dir, time.time()))
        if int(db.setting_f("save_shared_uid", 0)) == uid:
            _reshare_all[0] = True                          # linked again: start the sharing afresh
        _reshare()


def linked_at(link):
    """When this account was linked to its profile (older links: the first adjustment ever booked for it)."""
    if link["account"] == "company":
        t = db.setting_f("save_company_linked_at", 0)
    else:
        t = db.val("SELECT created_at FROM save_links WHERE user_id=?", (link["user_id"],), 0) or 0
    if t:
        return t
    t = db.val("SELECT MIN(created_at) FROM ledger WHERE category=? AND account=? AND COALESCE(user_id,0)=?",
               (CATEGORY, link["account"], link["user_id"] or 0), 0) or time.time()
    if link["account"] == "company":
        db.set_setting("save_company_linked_at", t)     # linked before this was kept: from now on it's fixed
    return t


def spend_from(name="save_spend_from"):
    """When SPENT and DRIVER_SPENT began to be kept on top of the save (the first run of 2.1.22 or later); with
    "save_costs_from", when COSTS did."""
    t = db.setting_f(name, 0)
    if not t:
        t = time.time()
        db.set_setting(name, t)
    return t


def _cats(start, driver=False):
    """SQL and parameters for the ledger lines kept on top of the save since start (not those entered by hand)."""
    old = KEPT + (DRIVER_KEPT if driver else ())
    new = SPENT + (DRIVER_SPENT if driver else ())
    sql = (f"((category IN ({','.join('?' * len(old))}) AND created_at>?) "
           f"OR (category IN ({','.join('?' * len(new))}) AND created_at>?) "
           f"OR ((category IN ({','.join('?' * len(COSTS))}) OR {' OR '.join(['category LIKE ?'] * len(SALES))}) AND created_at>?))")
    return sql, (*old, start, *new, max(start, spend_from()), *COSTS, *SALES, max(start, spend_from("save_costs_from")))


def perks_paid(uid, start, cutoff=None):
    """Bonuses Fleet Manager Pro paid the driver (holiday, safety, sign-on, and the PAY_EXTRAS) on a payday after start:
    kept on top of their own save and put into it by the Fees Received slot (the payday itself isn't, the game pays the
    loads)."""
    from .bank import last_payday
    cut = last_payday(time.time() if cutoff is None else cutoff)
    return round((db.val("SELECT SUM(amount) FROM perk_paid WHERE user_id=? AND created_at>? AND created_at<=?",
                        (uid, start, cut), 0.0) or 0.0) + staff_paid(uid, start, cut), 2)


def staff_paid(uid, start, cutoff=None):
    """The PAY_EXTRAS a member earned after start (and since save_costs_from), up to cutoff, without what's in perk_paid."""
    return round(db.val("SELECT SUM(amount) FROM ledger WHERE account='wages' AND user_id=? AND category='earnings' "  # nosec B608  # fixed text; every value is a ? parameter
                        f"AND ({' OR '.join(['description LIKE ?'] * len(PAY_EXTRAS))}) AND created_at>? AND created_at<=? "
                        "AND NOT EXISTS (SELECT 1 FROM perk_paid p WHERE p.user_id=ledger.user_id AND p.note=ledger.description)",
                        (uid, *PAY_EXTRAS, max(start, spend_from("save_costs_from")), time.time() + 1 if cutoff is None else cutoff),
                        0.0) or 0.0, 2)


def staff_share(sh, start, cutoff=None):
    """The extras and bonuses of the driver sharing the company's save (sh: shared_part): that money only moved from the company to
    them, so the game's bank still has it, and it isn't a cost to keep on top of the save or to take out of it."""
    start = max(start, sh[1], spend_from("save_costs_from"))
    perks = db.val("SELECT SUM(amount) FROM perk_paid WHERE user_id=? AND created_at>? AND created_at<=?",
                   (sh[0], start, time.time() + 1 if cutoff is None else cutoff), 0.0) or 0.0
    return round(staff_paid(sh[0], start, cutoff) + perks, 2)


def manual_since(link, start, cutoff):
    """What was entered by hand, or charged by Fleet Manager Pro itself (maintenance, wear, its own fines), on the
    account after it was linked (up to cutoff): kept on top of the save. Fees already taken out of the save's bank
    (a Fees paid slot that was loaded) are in the save, so they're not kept twice."""
    if link["account"] == "company":
        cs, cp = _cats(start)
        v = db.val(f"SELECT SUM(amount) FROM ledger WHERE account='company' AND (manual=1 OR {cs}) AND created_at>? AND created_at<=?",  # nosec B608  # fixed text; every value is a ? parameter
                   (*cp, start, cutoff), 0.0)
    else:
        cs, cp = _cats(start, driver=True)
        v = db.val(f"SELECT SUM(amount) FROM ledger WHERE account IN {DRIVER_ACCOUNTS} AND user_id=? AND (manual=1 OR {cs}) "  # nosec B608  # fixed text; every value is a ? parameter
                   "AND created_at>? AND created_at<=?", (link["user_id"], *cp, start, cutoff), 0.0)
        v = (v or 0.0) + perks_paid(link["user_id"], start, cutoff)
    sh = shared_part(link)
    if sh:      # the driver sharing the save: all of My Bank is kept (loans, its fines...) except pay and the game's fines
        v = (v or 0.0) + (db.val(f"SELECT SUM(amount) FROM ledger WHERE account IN ('driver','savings','retirement') AND user_id=? AND category NOT IN "  # nosec B608  # fixed text; every value is a ? parameter
                                 f"({','.join('?' * len(FROM_GAME))}) AND created_at>? AND created_at<=?",
                                 (sh[0], *FROM_GAME, max(start, sh[1]), cutoff), 0.0) or 0.0) + staff_share(sh, start, cutoff)
    return round((v or 0.0) + paid_into_save(link, start, cutoff), 2)


# --------------------------------------------------------------------------------------------- fees into the save
def paid_into_save(link, start, cutoff=None):
    """What Fees paid slots that were loaded took out of the save's bank since the account was linked."""
    cutoff = time.time() + 1 if cutoff is None else cutoff
    return round(db.val("SELECT SUM(amount + COALESCE(extra,0)) FROM save_fee_slots WHERE key=? AND status='paid' "
                        "AND created_at>? AND settled_at<=?", (link["key"], start, cutoff), 0.0) or 0.0, 2)


def backpay(link):
    """Money of the EARNED kinds made in the BACKPAY_DAYS before the company's save was linked: the link made the save
    the truth, so it never reached the game's bank. Put into the save once; returns what's left."""
    link = main_link(link)
    if link["account"] != "company":
        return 0.0
    start = linked_at(link)
    name = f"save_backpay_{link['key']}"
    st, _, amt = (db.setting(name, "") or "").partition("|")
    if st != f"{start:.3f}":
        amt = db.val(f"SELECT SUM(amount) FROM ledger WHERE account='company' AND COALESCE(manual,0)=0 AND category IN "  # nosec B608  # fixed text; every value is a ? parameter
                     f"({','.join('?' * len(EARNED))}) AND created_at>? AND created_at<=?",
                     (*EARNED, start - BACKPAY_DAYS * 86400, start), 0.0) or 0.0
        db.set_setting(name, f"{start:.3f}|{max(0.0, amt):.2f}")
    done = db.val("SELECT SUM(extra) FROM save_fee_slots WHERE key=? AND status='paid' AND created_at>?",
                  (link["key"], start), 0.0) or 0.0
    return round(max(0.0, float(amt or 0) - done), 2)


def earned_owed(link):
    """Everything Fleet Manager Pro earned on the account since it was linked that the game's bank doesn't have yet
    (with the money from before the link): what the Fees Received slot puts in, in full, whatever the fees."""
    link = main_link(link)
    start = linked_at(link)
    if link["account"] == "company":
        cs, cp = _cats(start)
        e = db.val(f"SELECT SUM(amount) FROM ledger WHERE account='company' AND COALESCE(manual,0)=0 AND amount>0 AND {cs}",  # nosec B608  # fixed text; every value is a ? parameter
                   cp, 0.0) or 0.0
    else:
        cs, cp = _cats(start, driver=True)
        e = (db.val(f"SELECT SUM(amount) FROM ledger WHERE account IN {DRIVER_ACCOUNTS} AND user_id=? AND COALESCE(manual,0)=0 AND amount>0 AND {cs}",  # nosec B608  # fixed text; every value is a ? parameter
                    (link["user_id"], *cp), 0.0) or 0.0) + perks_paid(link["user_id"], start)
    sh = shared_part(link)
    if sh:
        cs, cp = _cats(max(start, sh[1]), driver=True)
        e += db.val(f"SELECT SUM(amount) FROM ledger WHERE account='driver' AND user_id=? AND COALESCE(manual,0)=0 AND amount>0 AND {cs}",  # nosec B608  # fixed text; every value is a ? parameter
                    (sh[0], *cp), 0.0) or 0.0
    got = -(db.val("SELECT SUM(amount + COALESCE(extra,0)) FROM save_fee_slots WHERE key=? AND status='paid' "
                   "AND amount<0 AND created_at>?", (link["key"], start), 0.0) or 0.0)
    return round(max(0.0, e - got) + backpay(link), 2)


def split(link):
    """(receive, pay): what the Fees Received slot puts into the save (broker and contract money in full, plus any
    other earnings left over after the fees) and what the Fees paid slot takes out (the fees, not netted with them)."""
    net = fees_owed(link)
    rec = earned_owed(link)
    rest = round(net + rec, 2)              # the fees less the other earnings (fuel savings, investment returns...)
    if rest <= 0:
        return round(-net, 2), 0.0
    return rec, rest


def fees_owed(link):
    """What Fleet Manager Pro charged on the account since it was linked that the game never saw and its bank doesn't
    have yet: maintenance, repairs, its fines, garage upkeep, insurance, taxes... (positive: what a Fees paid slot
    would take out; less what it earned that the game never paid). Entries made by hand are never taken out of the
    save, only kept on top of it. A shared save: the driver's too."""
    link = main_link(link)
    start = linked_at(link)
    if link["account"] == "company":
        cs, cp = _cats(start)
        v = db.val(f"SELECT SUM(amount) FROM ledger WHERE account='company' AND COALESCE(manual,0)=0 AND {cs}", cp, 0.0)  # nosec B608  # fixed text; every value is a ? parameter
    else:
        cs, cp = _cats(start, driver=True)
        v = db.val(f"SELECT SUM(amount) FROM ledger WHERE account IN {DRIVER_ACCOUNTS} AND user_id=? AND COALESCE(manual,0)=0 AND {cs}",  # nosec B608  # fixed text; every value is a ? parameter
                   (link["user_id"], *cp), 0.0)
        v = (v or 0.0) + perks_paid(link["user_id"], start)
    sh = shared_part(link)
    if sh:
        cs, cp = _cats(max(start, sh[1]), driver=True)
        v = (v or 0.0) + (db.val(f"SELECT SUM(amount) FROM ledger WHERE account='driver' AND user_id=? AND COALESCE(manual,0)=0 AND {cs}",  # nosec B608  # fixed text; every value is a ? parameter
                                 (sh[0], *cp), 0.0) or 0.0) + staff_share(sh, start)
    return round(-(v or 0.0) - paid_into_save(link, start) - backpay(link), 2)


def fee_state(link):
    """For the Save game page: {"owed", "pending" (a slot waiting to be loaded), "paid" (the last one loaded)}."""
    link = main_link(link)
    rec, pay = split(link)
    return {"owed": fees_owed(link), "receive": rec, "pay": pay,
            "pending": db.one("SELECT * FROM save_fee_slots WHERE key=? AND status='pending' AND created_at>? "
                              "ORDER BY id DESC LIMIT 1", (link["key"], linked_at(link))),
            "paid": db.one("SELECT * FROM save_fee_slots WHERE key=? AND status='paid' ORDER BY id DESC LIMIT 1",
                           (link["key"],))}


def history(link, limit=20):
    """The Fees paid / Fees Received slots written for a link, newest first (for the Save game page)."""
    link = main_link(link)
    return db.q("SELECT * FROM save_fee_slots WHERE key=? ORDER BY id DESC LIMIT ?", (link["key"], limit))


def _to_recycle_bin(path):
    """Move a folder to the Windows Recycle Bin (it can be put back from there). False when it couldn't be."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
    op = SHFILEOPSTRUCTW()
    op.wFunc = 3                                              # FO_DELETE
    op.pFrom = os.path.abspath(path) + "\0\0"
    op.fFlags = 0x40 | 0x10 | 0x4 | 0x400                     # allow undo (Recycle Bin), no confirm, silent, no error UI
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return rc == 0 and not op.fAnyOperationsAborted and not os.path.exists(path)


_recycle = _to_recycle_bin                                    # the tests swap this for a temp folder


def _still_ours(folder, row):
    """True when the slot at folder is still the one written for row: it carries this app's name and either its file
    wasn't touched since, or it still holds the bank and game time that were written (the game, a cloud sync or an
    antivirus touched the file, but nobody played on in it and saved over it)."""
    if savegame._slot_name(folder) not in (FEES_TITLE, SETTLE_TITLE):
        return False
    game = os.path.join(folder, "game.sii")
    try:
        written = os.path.getmtime(game)
    except OSError:
        return False
    if written <= row["created_at"] + 5:
        return True
    if row["bank_before"] is None:
        return False
    try:
        m = bank_of(savegame.read_sii(game, binary=True, units=BANK_UNITS))
    except Exception:                                         # unreadable: leave it alone
        return False
    return (abs(m["balance"] - (row["bank_before"] - row["amount"])) < 0.5
            and (m["game_time"] or 0) == (row["game_time"] or 0))


def recycle_slot(link, row):
    """A Fees paid / Fees Received slot the game has loaded is moved to the Recycle Bin, so it can't be loaded a second
    time (that would undo the progress made since and pay the fees, or the money, twice). Only a slot still carrying
    this app's name and still holding what it wrote is touched; anything else is left alone. Returns True when moved."""
    if not row or not row["slot"]:
        return False
    folder = os.path.join(link["profile"], "save", row["slot"])
    if not _still_ours(folder, row):
        return False                                          # gone, or the player saved over it since: theirs now
    try:
        ok = _recycle(folder)
    except Exception as e:                                    # never stops the matching
        log.warning("save money: moving %s to the Recycle Bin failed: %s", folder, e)
        ok = False
    _names.pop(folder, None)
    if ok:
        db.ex("UPDATE save_fee_slots SET recycled_at=? WHERE id=?", (time.time(), row["id"]))
        log.info("save money: %s: the loaded slot %s went to the Recycle Bin", link["label"], folder)
    return ok


RETRY_DAYS = 30


def recycle_leftovers(link):
    """Loaded Fees paid / Fees Received slots that couldn't be moved when they were found loaded (the move failed, or
    the file looked changed) are tried again, and slots a newer one replaced before they were loaded go too (loading
    one later would pay the old amount again), so none stays in the Load menu. A slot a waiting row uses is never
    touched. Returns how many were moved."""
    key = main_link(link)["key"]
    busy = {r["slot"] for r in db.q("SELECT slot FROM save_fee_slots WHERE key=? AND status='pending'", (key,))}
    moved = 0
    for row in db.q("SELECT * FROM save_fee_slots WHERE key=? AND status IN ('paid','replaced') AND recycled_at IS NULL "
                    "AND slot IS NOT NULL AND created_at>? ORDER BY id DESC", (key, time.time() - RETRY_DAYS * 86400)):
        if row["slot"] in busy:
            continue
        busy.add(row["slot"])                                # the newest row for a slot is the one its file holds
        if recycle_slot(link, row):
            moved += 1
            db.ex("UPDATE save_fee_slots SET recycled_at=? WHERE key=? AND slot=? AND recycled_at IS NULL "
                  "AND status IN ('paid','replaced') AND id<?", (time.time(), key, row["slot"], row["id"]))
    return moved


def undo_paid(link):
    """The last save taken as coming from the Fees paid slot didn't: the fees are kept on top again, and the account is
    matched to the save at once. Returns the amount."""
    link = main_link(link)
    with lock:
        r = db.one("SELECT * FROM save_fee_slots WHERE key=? AND status='paid' ORDER BY id DESC LIMIT 1", (link["key"],))
        if not r:
            raise savegame.SaveError("There's nothing to undo.")
        db.ex("UPDATE save_fee_slots SET status='undone' WHERE id=?", (r["id"],))
        log.info("save money: %s: the Fees paid slot (%s) wasn't loaded after all", link["label"], r["amount"])
        sync(link, force=True)
        return r["amount"]


def reminders():
    """Dashboard: one line per linked account that needs the Owner, [{"key", "label", "account", "owed", "kind", ...}]:
    kind "waiting" when a Fees paid or Fees Received slot was written and not loaded yet ("amount": above 0 fees to come
    out, below 0 money to go in; "title": the slot's name), "fees" when fees not in the game's bank reached the amount set
    on the Save game page (Settings: fees_remind_at, 0 = never), "earned" when Fleet Manager Pro earned AUTO_MIN or more
    the game never paid and that slot isn't written by itself (Settings: fees_received_auto)."""
    at = db.setting_f("fees_remind_at", 1000)
    auto_in = db.setting("fees_received_auto", "1") == "1"
    out = []
    for link in links():
        if link.get("shared"):
            continue                                    # the company's reminder covers it
        f = fee_state(link)
        row = {"key": link["key"], "label": link["label"], "account": link["account"], "owed": f["owed"]}
        if f["pending"]:
            p = f["pending"]
            out.append(row | {"kind": "waiting", "amount": p["amount"], "created_at": p["created_at"],
                              "title": FEES_TITLE if p["amount"] > 0 else SETTLE_TITLE})
        elif not auto_in and f["receive"] >= AUTO_MIN:
            out.append(row | {"kind": "earned", "owed": -f["receive"]})
        elif at > 0 and f["pay"] >= at:
            out.append(row | {"kind": "fees", "owed": f["pay"]})
        elif not auto_in and f["owed"] <= -AUTO_MIN:
            out.append(row | {"kind": "earned"})
    return out


def set_bank(text, delta):
    """The save's text with delta added to the player's bank, and the bank before. Only the one number changes."""
    units = parse_units(text, {"economy"})
    econ = next((f for t, f in units.values() if t == "economy"), None)
    bid = (econ or {}).get("bank")
    if not bid:
        raise savegame.SaveError("The save has no bank balance.")
    m = re.search(rf"^bank : {re.escape(bid)} \{{\r?\n(.*?)^\}}", text, re.M | re.S)
    mm = m and re.search(r"^ money_account: (-?\d+)\r?$", m.group(1), re.M)
    if not mm:
        raise savegame.SaveError("The save's bank balance has a layout Fleet Manager Pro doesn't know.")
    before = int(mm.group(1))
    a, b = m.start(1) + mm.start(1), m.start(1) + mm.end(1)
    return text[:a] + str(before + int(delta)) + text[b:], before


def pay_fees(link, kind=None):
    """Write the Fees Received slot (kind "receive": the newest save with what Fleet Manager Pro earned added to the
    bank) or the Fees paid slot (kind "pay": the fees taken out). No kind: Fees Received first when there's money to
    put in. Returns what was done; raises SaveError with a message for the player when it can't be done."""
    link = main_link(link)
    with lock:
        rec, pay = split(link)
        if kind is None:
            kind = "receive" if rec >= 1 else "pay"
        amount = -int(round(rec)) if kind == "receive" else int(round(pay))     # below 0: money goes into the save
        extra = min(backpay(link), -amount) if amount < 0 else 0.0
        cur = db.setting("currency", "$") or "$"
        if abs(amount) < 1:
            raise savegame.SaveError("There is nothing to settle with the save: the game's bank already has it all.")
        s = newest_save(link["profile"])
        if not s:
            raise savegame.SaveError("No saves found in this profile yet.")
        text = savegame.read_sii(s["path"])                  # a binary save is refused, with how to switch
        new, before = set_bank(text, -amount)
        if amount > 0 and before < amount:
            raise savegame.SaveError(f"The bank in your save has {cur}{before:,}, less than the {cur}{amount:,} "
                                     "in fees. Earn some more in the game first.")
        savegame.Save(new)                                    # the result must still parse
        after = bank_of(new)
        if after["balance"] != before - amount:
            raise savegame.SaveError("Couldn't change the bank in the save.")
        folder = savegame.write_slot(link["profile"], os.path.dirname(s["path"]), 0, new,
                                     FEES_TITLE if amount > 0 else SETTLE_TITLE)
        info = os.path.join(folder, "info.sii")
        try:
            with open(info, encoding="utf-8") as f:
                t = f.read()
            t = re.sub(r"\binfo_money_account: -?\d+", f"info_money_account: {before - amount}", t, count=1)
            with open(info, "w", encoding="utf-8", newline="") as f:
                f.write(t)
        except OSError:
            pass                                              # only the Load menu's preview of the money
        _names.pop(folder, None)
        db.ex("UPDATE save_fee_slots SET status='replaced' WHERE key=? AND status='pending'", (link["key"],))
        db.insert("save_fee_slots", key=link["key"], amount=amount, extra=round(extra, 2), bank_before=before, game_time=after["game_time"],
                  source=s["name"], slot=os.path.basename(folder), status="pending", created_at=time.time())
        log.info("save money: %s fees %s%s written into slot %s (bank %s -> %s)", link["label"], cur, amount,
                 folder, before, before - amount)
        try:
            recycle_leftovers(link)                          # the slot this one replaced, if it was elsewhere
        except Exception:
            log.exception("save money: retrying the Recycle Bin failed")
        return {"amount": amount, "before": before, "after": before - amount, "source": s["name"],
                "source_mtime": s["mtime"], "slot": folder}


def account_balance(link, cutoff=None):
    """The linked account's balance, counting only what was booked up to cutoff (a time)."""
    cutoff = time.time() + 1 if cutoff is None else cutoff
    if link["account"] == "company":
        v = db.val("SELECT SUM(amount) FROM ledger WHERE account IN ('company','receivable') AND created_at<=?",
                   (cutoff,), 0.0)                    # an invoice not paid yet: the game paid the load at delivery
    else:
        v = db.val("SELECT SUM(amount) FROM ledger WHERE account IN ('driver','savings','retirement') AND user_id=? AND created_at<=?",
                   (link["user_id"], cutoff), 0.0)            # savings is part of the driver's money in the game's bank
    return round(v or 0.0, 2)


def save_holds(link, cutoff=None):
    """What the game's bank should hold by Fleet Manager Pro's books: the account, plus for a shared save the driver's
    money (My Bank and pay not paid yet) gained since the sharing began."""
    have = account_balance(link, cutoff)
    sh = shared_part(link)
    if sh:
        have = round(have + driver_total(sh[0], cutoff) - sh[2], 2)
    return have


# --------------------------------------------------------------------------------------------- matching
def sync(link, force=False):
    """Match one linked account to its profile's newest save. Returns what happened ({"diff", ...}), or None when
    there was nothing new to read. A My Bank sharing the company's save is matched with the company."""
    link = main_link(link)
    key = link["key"]
    with lock:
        s = newest_save(link["profile"])
        if not s:
            _errors[key] = "No saves found in this profile yet."
            return None
        st = db.one("SELECT * FROM save_sync WHERE key=?", (key,))
        if not force and st and st["path"] == s["path"] and abs((st["mtime"] or 0) - s["mtime"]) < 0.001:
            return None
        if not force and time.time() - s["mtime"] < SETTLE:
            return None                                       # the game may still be writing it
        try:
            money = bank_of(savegame.read_sii(s["path"], binary=True, units=BANK_UNITS))
        except (savegame.SaveError, OSError, ValueError) as e:
            _errors[key] = str(e)
            log.warning("save money: %s: %s", link["label"], e)
            return None
        except Exception as e:                                # e.g. 'cryptography' missing in a source copy
            _errors[key] = f"Couldn't read the save ({e})."
            log.exception("save money: reading %s failed", s["path"])
            return None
        _errors.pop(key, None)
        cutoff = s["mtime"] + LATE
        have = save_holds(link, cutoff)
        start = linked_at(link)
        keep = manual_since(link, start, cutoff)
        diff = round(money["balance"] + keep - have, 2)
        cur = db.setting("currency", "$") or "$"
        pend = db.one("SELECT * FROM save_fee_slots WHERE key=? AND status='pending' AND created_at>? "
                      "ORDER BY id DESC LIMIT 1", (key, start))
        matching = db.setting("save_balance_sync", "1") == "1"
        # with balance matching off the account isn't kept equal to the save, so the slot is told by the bank of the
        # save it was written from instead: a save from the slot has about the fees less (or the earnings more)
        moved = diff if matching or not pend else round(money["balance"] - (pend["bank_before"] or 0), 2)
        if (pend and s["mtime"] > pend["created_at"] and (money["game_time"] or 0) >= (pend["game_time"] or 0)
                and ((pend["amount"] > 0 and moved <= -pend["amount"] / 2)
                     or (pend["amount"] < 0 and moved >= -pend["amount"] / 2))):
            # the bank is lower (or higher) by about the fees: this save comes from the Fees paid (Settle up) slot
            db.ex("UPDATE save_fee_slots SET status='paid', settled_at=? WHERE id=?", (s["mtime"], pend["id"]))
            part = pend["amount"] + (pend.get("extra") or 0)     # money from before the link stays in the account
            keep, diff = round(keep + part, 2), round(diff + part, 2)
            log.info("save money: %s loaded the Fees paid slot (%s%s)", link["label"], cur, pend["amount"])
            gone = recycle_slot(link, pend)
            who = link["user_id"] or db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
            if who:
                db.notify(who, (f"Fees paid in the game: {cur}{pend['amount']:,.0f} came out of your save's bank, so "
                                "Fleet Manager Pro no longer keeps them on top." if pend["amount"] > 0 else
                                f"Fees received in the game: {cur}{-pend['amount']:,.0f} went into your save's bank.")
                          + (" The slot went to the Recycle Bin so it can't be loaded twice." if gone else ""),
                          "/savegame", "success")
        try:
            recycle_leftovers(link)
        except Exception:                                     # never stops the matching
            log.exception("save money: retrying the Recycle Bin failed")
        if abs(diff) >= 0.005 and matching:                  # off: fee saves only, no matching
            if not db.val("SELECT 1 FROM ledger WHERE category=? LIMIT 1", (CATEGORY,)):
                try:
                    from .ops import backup_database
                    backup_database("before-save-sync")
                except Exception as e:                        # a failed backup must not stop the sync
                    log.warning("backup before the first save adjustment failed: %s", e)
            desc = (f"Matched to the save game ({s['name']}): bank {cur}{money['balance']:,.0f}, "
                    f"Fleet Manager Pro had {cur}{have:,.2f}"
                    + (f" (the company and {link['with_label']}'s My Bank)" if link.get("with") else "")
                    + (f", keeping {cur}{keep:,.2f} entered by hand or charged by Fleet Manager Pro"
                       if abs(keep) >= 0.005 else ""))
            db.insert("ledger", account=link["account"], user_id=link["user_id"], category=CATEGORY, amount=diff,
                      description=desc, created_at=s["mtime"])
            log.info("save money: %s %s%s%s (save %s%s)", link["label"], "+" if diff > 0 else "-", cur, f"{abs(diff):,.2f}",
                     cur, f"{money['balance']:,.0f}")
            who = link["user_id"] or db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
            if who and abs(diff) >= 1:
                where = "/finance" if link["account"] == "company" else "/bank"
                db.notify(who, f"{'Company account' if link['account'] == 'company' else 'My Bank'} matched to your save game: "
                               f"{'+' if diff > 0 else '-'}{cur}{abs(diff):,.0f} (bank {cur}{money['balance']:,.0f}).",
                          where, "info")
        db.ex("INSERT OR REPLACE INTO save_sync(key, path, slot, mtime, bank, had, diff, game_time, checked_at) "
              "VALUES (?,?,?,?,?,?,?,?,?)", (key, s["path"], s["name"], s["mtime"], money["balance"], have, diff,
                                            money["game_time"], time.time()))
        return {"diff": diff, "bank": money["balance"], "had": have, "slot": s["name"], "mtime": s["mtime"]}


def process(force=False):
    """Check every link (the telemetry loop calls this every few seconds). Never raises."""
    if not force and time.time() - _last_run[0] < EVERY:
        return []
    _last_run[0] = time.time()
    out = []
    for link in links():
        if link.get("shared"):
            continue                                         # matched with the company
        try:
            r = sync(link, force=force)
            if r:
                out.append((link, r))
                auto_settle(link)                            # a new save: settle up in a copy of it
        except Exception:                                    # one bad profile must not stop the others
            log.exception("save money: %s failed", link["key"])
    return out


def auto_settle(link):
    """After the game saved: write the slot that settles Fleet Manager Pro with the save from that newest save, so it's
    always ready to load. The Fees Received slot when Fleet Manager Pro owes the save money (its earnings are more than
    its fees, by AUTO_MIN or more; Settings: fees_received_auto), the Fees paid slot when its charges come to AUTO_MIN or
    more (Settings: fees_paid_auto). Rewritten at every save, so loading it never
    loses play. Returns pay_fees' result, or None when nothing was written."""
    rec, pay = split(link)
    if rec >= AUTO_MIN and db.setting("fees_received_auto", "1") == "1":
        kind, title = "receive", SETTLE_TITLE
    elif pay >= AUTO_MIN and db.setting("fees_paid_auto", "1") == "1":
        kind, title = "pay", FEES_TITLE
    else:
        return None
    main = main_link(link)
    pend = db.one("SELECT amount FROM save_fee_slots WHERE key=? AND status='pending' AND created_at>? "
                  "ORDER BY id DESC LIMIT 1", (main["key"], linked_at(main)))
    try:
        r = pay_fees(link, kind)
    except (savegame.SaveError, OSError) as e:
        _errors[main["key"]] = f"Couldn't write the save \"{title}\": {e}"
        log.warning("save money: %s: %s slot not written: %s", link["label"], title, e)
        return None
    if not pend or (pend["amount"] > 0) != (r["amount"] > 0):   # say so once, not at every autosave
        cur = db.setting("currency", "$") or "$"
        who = main["user_id"] or db.val("SELECT id FROM users WHERE role='owner' ORDER BY id LIMIT 1")
        if who:
            db.notify(who, f"{cur}{-r['amount']:,} Fleet Manager Pro earned is ready for your game: load the save "
                           f"\"{SETTLE_TITLE}\" to put it in your bank." if r["amount"] < 0 else
                           f"{cur}{r['amount']:,} in Fleet Manager Pro's fees is ready to come out of your game's bank: "
                           f"load the save \"{FEES_TITLE}\".", "/savegame", "success" if r["amount"] < 0 else "info")
    return r


def preview(link):
    """What matching would book now, without booking: {"bank", "have", "diff", "slot", "mtime"} or {"error"}."""
    link = main_link(link)
    s = newest_save(link["profile"])
    if not s:
        return {"error": "No saves found in this profile yet."}
    try:
        money = bank_of(savegame.read_sii(s["path"], binary=True, units=BANK_UNITS))
    except Exception as e:
        return {"error": str(e)}
    have = save_holds(link)
    keep = manual_since(link, linked_at(link), time.time() + 1) if link in links() else 0.0
    return {"bank": money["balance"], "have": have, "keep": keep, "diff": round(money["balance"] + keep - have, 2),
            "slot": s["name"], "mtime": s["mtime"]}


def save_details(link):
    """details() of the link's newest save (kept while the save doesn't change), or {"error"}."""
    s = newest_save(link["profile"])
    if not s:
        return {"error": "No saves found in this profile yet."}
    hit = _details.get(s["path"])
    if hit and hit[0] == s["mtime"]:
        return hit[1]
    try:
        d = details(savegame.read_sii(s["path"], binary=True, units=DETAIL_UNITS)) | {"slot": s["name"], "mtime": s["mtime"]}
    except Exception as e:
        return {"error": str(e)}
    _details.clear()
    _details[s["path"]] = (s["mtime"], d)
    return d


def status():
    """Each link with its last match and any problem, for the Save game page."""
    rows = {r["key"]: r for r in db.q("SELECT * FROM save_sync")}
    out = []
    for link in links():
        k = "company" if link.get("shared") else link["key"]
        out.append(dict(link, last=rows.get(k), error=_errors.get(k),
                        profile_name=savegame._profile_name(link["profile"]), balance=account_balance(link),
                        fees=fee_state(link), history=history(link), holds=save_holds(link) if link.get("with") else None))
    return out
