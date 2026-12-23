"""Company insurance as a game mod: the Owner picks a policy, and Install mod writes a small mod into the game's
mod folder that sets the game's own repair insurance to it.

Both games already have repair insurance. Each profile's save stores two numbers in its bank (coinsurance_fixed: a
fixed amount, and coinsurance_ratio: your share of the bill), and the game moves them over time: safe deliveries
lower them, accidents raise them. The limits for that are in the game file def/bank_data.sii (its insurance_data
block: base, min, max and the step up/down). The mod replaces that file with the original plus the policy:
  - "Fixed policy": base = min = max and no steps, so the game keeps the policy whatever happens;
  - "Driving record": the policy is the starting point and the game's own steps still apply, within limits that
    include the policy.
The original file is read from the installed game's def.scs (HashFS v2, read-only), so the mod keeps the game's own
loan offers; a copy of the original ships here in case the game isn't found. ETS2's file has no insurance block (the
game uses built-in defaults), so the mod adds one. The mod is global: every profile of that game gets it.

Nothing here touches a save or the game's own files: the mod is one new file, fleet_manager_pro_insurance.scs, in
Documents\\<game>\\mod, and Remove deletes only that file. The player enables it in the game's Mod Manager.
"""
import io
import os
import re
import struct
import time
import zipfile
import zlib

from . import db, savegame

GAMES = ("ats", "ets2")
MOD_FILE = "fleet_manager_pro_insurance.scs"
BANK_HASH = 0xdb6507b90c06f96a           # CityHash64 of "def/bank_data.sii", the key in def.scs (both games)
DEFAULTS = {"fixed_base": 1000, "fixed_min": 200, "fixed_max": 10000, "fixed_inc": 500, "fixed_dec": 100,
            "ratio_base": 0.1, "ratio_min": 0.02, "ratio_max": 1.0, "ratio_inc": 0.05, "ratio_dec": 0.01}
PRESETS = {                               # deductible, share of the bill (%), the game may change it
    "game": (1000, 10.0, True),
    "standard": (500, 5.0, True),
    "low": (250, 2.0, False),
    "full": (0, 0.0, False),
}
MAX_DEDUCTIBLE = 100000

# The games' def/bank_data.sii (1.5x), used only when the installed game can't be read.
_FALLBACK = {
    "ats": "SiiNunit\n{\n\nbank_data : bank.data.storage\n{\n\tmin_after_loan_repay:\t0\n\n"
           "\tloan_offers[]: bank.data.loan1\n\tloan_offers[]: bank.data.loan2\n\tloan_offers[]: bank.data.loan3\n"
           "\tloan_offers[]: bank.data.loan4\n\n\toverdraft_duration:\t5\n\toverdraft_warn_day:\t2\n\n"
           "\tinsurance_data: .insurance\n\n}\n\ninsurance_data : .insurance\n{\n}\n\n"
           "bank_loan_data: bank.data.loan1\n{\n\tamount: 10000\n\tinterest_rate: 0.23\n\tduration: 4\n}\n\n"
           "bank_loan_data: bank.data.loan2\n{\n\tamount: 50000\n\tinterest_rate: 0.20\n\tduration: 6\n}\n\n"
           "bank_loan_data: bank.data.loan3\n{\n\tamount: 100000\n\tinterest_rate: 0.18\n\tduration: 8\n}\n\n"
           "bank_loan_data: bank.data.loan4\n{\n\tamount: 400000\n\tinterest_rate: 0.12\n\tduration: 10\n}\n\n}\n",
    "ets2": "SiiNunit\n{\n\nbank_data : bank.data.storage\n{\n\tmin_after_loan_repay:\t0\n\n"
            "\tloan_offers[]: bank.data.loan1\n\tloan_offers[]: bank.data.loan2\n\tloan_offers[]: bank.data.loan3\n"
            "\tloan_offers[]: bank.data.loan4\n\n\toverdraft_duration:\t5\n\toverdraft_warn_day:\t2\n\n}\n\n"
            "bank_loan_data: bank.data.loan1\n{\n\tamount: 10000\n\tinterest_rate: 0.23\n\tduration: 5\n}\n\n"
            "bank_loan_data: bank.data.loan2\n{\n\tamount: 50000\n\tinterest_rate: 0.2\n\tduration: 5\n}\n\n"
            "bank_loan_data: bank.data.loan3\n{\n\tamount: 100000\n\tinterest_rate: 0.18\n\tduration: 5\n}\n\n"
            "bank_loan_data: bank.data.loan4\n{\n\tamount: 400000\n\tinterest_rate: 0.12\n\tduration: 10\n}\n\n}\n",
}


class InsuranceError(Exception):
    """A problem the Owner can act on (shown as-is)."""


# ------------------------------------------------------------------------------------- the game's original file
def read_hashfs(path, file_hash):
    """One file's bytes from a HashFS v2 .scs archive (the format of the games' def.scs), or None. Read-only."""
    with open(path, "rb") as f:
        head = f.read(64)
        if len(head) < 52 or head[:4] != b"SCS#" or struct.unpack_from("<H", head, 4)[0] != 2:
            return None
        n_entries, et_size, _n_meta, mt_size, et_start, mt_start = struct.unpack_from("<IIIIQQ", head, 12)
        if not (0 < n_entries < 10 ** 7 and 0 < et_size < 1 << 28 and 0 < mt_size < 1 << 28):
            return None
        f.seek(et_start)
        et = zlib.decompress(f.read(et_size))
        f.seek(mt_start)
        mt = zlib.decompress(f.read(mt_size))
        for i in range(min(n_entries, len(et) // 16)):
            h, mi, mc, _fl = struct.unpack_from("<QIHH", et, i * 16)
            if h != file_hash:
                continue
            for k in range(mc):
                word = struct.unpack_from("<I", mt, (mi + k) * 4)[0]
                if word >> 24 != 0x80:                       # 0x80: a plain file (images and folders differ)
                    continue
                csz, size, _zero, off = struct.unpack_from("<IIII", mt, (word & 0xFFFFFF) * 4)
                comp, csz, size = csz >> 28, csz & 0xFFFFFFF, size & 0xFFFFFFF
                if csz > 1 << 26:
                    return None
                f.seek(off * 16)
                raw = f.read(csz)
                return zlib.decompress(raw) if comp else raw
    return None


def original_bank(game, game_dirs=()):
    """(text of the game's def/bank_data.sii, where it came from). game_dirs: the games' install folders."""
    for d in game_dirs:
        p = os.path.join(d, "def.scs")
        try:
            raw = read_hashfs(p, BANK_HASH) if os.path.isfile(p) else None
        except (OSError, zlib.error, struct.error):
            raw = None
        if raw and raw.startswith(b"SiiNunit") and b"bank_data" in raw:
            return raw.decode("utf-8", "replace"), p
    return _FALLBACK[game], None


def game_dirs(game):
    """The game's install folders found on this PC (Steam libraries and any folders added on the Plugin page)."""
    from . import pages
    want = savegame.GAME_FOLDERS[game].lower()
    return [d for _gid, name, d in pages._game_dirs() if name.lower() == want]


# ------------------------------------------------------------------------------------------------ the policy
def clean_policy(deductible, share_pct, adjust):
    """A valid policy from form input: (deductible, share 0..1, adjust). Raises InsuranceError."""
    try:
        ded = int(round(float(deductible)))
        share = float(share_pct) / 100.0
    except (TypeError, ValueError):
        raise InsuranceError("Enter a deductible and a share as numbers.")
    if not 0 <= ded <= MAX_DEDUCTIBLE:
        raise InsuranceError(f"The deductible must be between 0 and {MAX_DEDUCTIBLE:,}.")
    if not 0 <= share <= 1:
        raise InsuranceError("Your share of the bill must be between 0% and 100%.")
    return ded, round(share, 4), bool(adjust)


def active(game):
    """Is the company's insurance mod in force for that game (installed here, not removed since)?"""
    return game in GAMES and bool(db.setting(f"insurance_{game}", "")) and db.setting(f"insurance_{game}_off", "") != "1"


def claim(game, bill):
    """A repair bill under the company's policy for that game, as the game works it out: you pay the deductible plus
    your share of the bill, never more than the bill. Returns (company pays, insurance covers). With no policy saved
    (the mod was never installed, or was removed) the company pays it all."""
    bill = round(max(float(bill or 0), 0.0), 2)
    raw = (db.setting(f"insurance_{game}", "") or "").split("|") if active(game) else []
    try:
        ded, share = float(raw[0]), float(raw[1])
    except (IndexError, ValueError):
        return bill, 0.0
    pays = round(min(bill, ded + share * bill), 2)
    return pays, round(bill - pays, 2)


def insurance_values(ded, share, adjust, original=None):
    """The insurance_data fields for a policy. Fixed: base = min = max, no steps. Driving record: the game's own
    limits and steps (from the original file), widened so the policy itself is within them."""
    o = dict(DEFAULTS, **(original or {}))
    if not adjust:
        return {"fixed_base": ded, "fixed_min": ded, "fixed_max": ded, "fixed_inc": 0, "fixed_dec": 0,
                "ratio_base": share, "ratio_min": share, "ratio_max": share, "ratio_inc": 0, "ratio_dec": 0}
    return {"fixed_base": ded, "fixed_min": min(o["fixed_min"], ded), "fixed_max": max(o["fixed_max"], ded),
            "fixed_inc": o["fixed_inc"], "fixed_dec": o["fixed_dec"],
            "ratio_base": share, "ratio_min": min(o["ratio_min"], share), "ratio_max": max(o["ratio_max"], share),
            "ratio_inc": o["ratio_inc"], "ratio_dec": o["ratio_dec"]}


_INS_RX = re.compile(r"(insurance_data\s*:\s*\.insurance\s*\{)(.*?)(\})", re.S)
_FIELD_RX = re.compile(r"coinsurance_(fixed|ratio)_(base|min|max|inc|dec)\s*:\s*([-\d.eE]+)")


def original_values(text):
    """The insurance_data numbers in a bank_data.sii text ({} when it has none)."""
    m = _INS_RX.search(text)
    out = {}
    for kind, what, v in _FIELD_RX.findall(m.group(2) if m else ""):
        try:
            out[f"{kind}_{what}"] = float(v) if kind == "ratio" else int(float(v))
        except ValueError:
            pass
    return out


def _fmt(k, v):
    return f"{v:.4f}".rstrip("0").rstrip(".") if k.startswith("ratio") and v not in (0, 1) else str(int(v) if float(v).is_integer() else v)


def patched_bank(text, values):
    """The bank_data.sii text with its insurance_data block set to values (added when the file has none)."""
    body = "".join(f"\tcoinsurance_{k} : {_fmt(k, values[k])}\n" for k in
                   ("fixed_base", "fixed_min", "fixed_max", "fixed_inc", "fixed_dec") if k in values) + "\n" + \
           "".join(f"\tcoinsurance_{k} : {_fmt(k, values[k])}\n" for k in
                   ("ratio_base", "ratio_min", "ratio_max", "ratio_inc", "ratio_dec") if k in values)
    block = "insurance_data : .insurance\n{\n" + body + "}"
    if _INS_RX.search(text):
        return _INS_RX.sub(lambda m: block, text, count=1)
    at = text.find("bank_data :")
    end = text.find("\n}", at) if at >= 0 else -1
    if end < 0:
        raise InsuranceError("The game's bank_data.sii has an unexpected layout.")
    text = text[:end] + "\n\tinsurance_data: .insurance\n" + text[end:]
    end = text.find("\n}", text.find("bank_data :")) + 2
    return text[:end] + "\n\n" + block + "\n" + text[end:]


def game_version(game, game_dirs_=()):
    """The installed game's version as "1.62" (from its exe's version resource), or None. Read-only."""
    exe = {"ats": "amtrucks.exe", "ets2": "eurotrucks2.exe"}[game]
    for d in game_dirs_:
        p = os.path.join(d, "bin", "win_x64", exe)
        try:
            with open(p, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        at = raw.find(b"\xbd\x04\xef\xfe\x00\x00\x01\x00")    # VS_FIXEDFILEINFO: signature, then struct version 1.0
        while 0 <= at <= len(raw) - 16:
            ms = struct.unpack_from("<I", raw, at + 8)[0]                  # dwFileVersionMS: major << 16 | minor
            if 0 < ms >> 16 < 100:
                return f"{ms >> 16}.{ms & 0xFFFF}"
            at = raw.find(b"\xbd\x04\xef\xfe\x00\x00\x01\x00", at + 1)
    return None


def build_mod(game, ded, share, adjust, company="", game_dirs_=None):
    """The mod's .scs (a zip) as bytes, and the values it sets."""
    dirs = game_dirs(game) if game_dirs_ is None else game_dirs_
    text, _src = original_bank(game, dirs)
    values = insurance_values(ded, share, adjust, original_values(text))
    bank = patched_bank(text, values)
    what = (f"Repairs: deductible {ded:,}, your share {share * 100:g}% of the bill. "
            + ("Safe driving lowers it and accidents raise it (the game's own rule)." if adjust else
               "Fixed: the game doesn't change it."))
    name = ("Insurance - " + (company or "Fleet Manager Pro")).replace('"', "'").replace("\\", "")[:60]
    manifest = ("SiiNunit\n{\nmod_package : .package_name\n{\n\tpackage_version: \"" + time.strftime("%Y.%m.%d") + "\"\n"
                f"\tdisplay_name: \"{name}\"\n\tauthor: \"Fleet Manager Pro\"\n\tcategory[]: \"other\"\n"
                "\tdescription_file: \"description.txt\"\n"
                + (f"\tcompatible_versions[]: \"{ver}.*\"\n" if (ver := game_version(game, dirs)) else "")
                + "}\n}\n")
    desc = (f"{name}\n\n{what}\n\nMade by Fleet Manager Pro. It replaces def/bank_data.sii, so it applies to every "
            "profile of this game while it is enabled.\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.sii", manifest)
        z.writestr("description.txt", desc)
        z.writestr("def/bank_data.sii", bank)
    return buf.getvalue(), values


# ------------------------------------------------------------------------------------- installing in the game
def mod_dirs(game, base_dirs=None):
    """Documents\\<game>\\mod folders on this PC (only where the game has made its Documents folder)."""
    out = []
    for docs in base_dirs or savegame.documents_dirs():
        root = os.path.join(docs, savegame.GAME_FOLDERS[game])
        if os.path.isdir(root):
            out.append(os.path.join(root, "mod"))
    return out


def install(game, data, base_dirs=None):
    """Write the mod into each of the game's mod folders; returns the files written. Replaces only our own file."""
    dirs = mod_dirs(game, base_dirs)
    if not dirs:
        raise InsuranceError(f"{savegame.GAME_FOLDERS[game]} has no folder in Documents yet. Start the game once, "
                             "then try again.")
    done = []
    for d in dirs:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, MOD_FILE)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        done.append(path)
    return done


def remove(game, base_dirs=None):
    """Delete our mod file from the game's mod folders; returns the files removed."""
    gone = []
    for d in mod_dirs(game, base_dirs):
        path = os.path.join(d, MOD_FILE)
        if os.path.isfile(path):
            os.remove(path)
            gone.append(path)
    return gone


def installed(game, base_dirs=None):
    """The installed mod: {"path", "mtime", "values"} or None (values read back from the file itself)."""
    for d in mod_dirs(game, base_dirs):
        path = os.path.join(d, MOD_FILE)
        if not os.path.isfile(path):
            continue
        try:
            with zipfile.ZipFile(path) as z:
                values = original_values(z.read("def/bank_data.sii").decode("utf-8", "replace"))
        except (OSError, KeyError, zipfile.BadZipFile):
            values = {}
        return {"path": path, "mtime": os.path.getmtime(path), "values": values}
    return None


# ------------------------------------------------------------------ weekly premium
# The company pays for its policy: every Friday, after payday, a premium for each of its trucks in a game whose policy is
# in force. The base (Settings, Economy: truck_insurance_weekly) is for a 500 deductible and 5% share; less cover costs
# less (down to 40% of it), more costs more (up to 160% for no deductible and no share). Owner-operators insure their own
# trucks (owneroperator.py) and aren't counted. Fridays missed while the program was closed are made up.
PREMIUM_MAKE_UP = 52


def premium_factor(ded, share):
    """How a policy's cover moves the base premium: 1.0 for 500 and 5%, 0.4 for 1,000+ and 10%+, 1.6 for 0 and 0%."""
    return round(max(0.5, 2.0 - min(1.0, max(0.0, ded) / 1000) - min(1.0, max(0.0, share) * 10) * 0.5) / 1.25, 4)


def policy_values(game):
    """(deductible, share 0..1) of the policy in force for that game, or None."""
    raw = (db.setting(f"insurance_{game}", "") or "").split("|") if active(game) else []
    try:
        return float(raw[0]), float(raw[1])
    except (IndexError, ValueError):
        return None


def premium(game):
    """This week's premium for one truck under the company's policy for that game (0 with no policy in force)."""
    pol = policy_values(game)
    if not pol:
        return 0.0
    base = max(0.0, min(10000.0, db.setting_f("truck_insurance_weekly", 150.0)))
    from . import investments, training
    cut = training.insurance_factor() * investments.insurance_factor()   # trained drivers, a full reserve
    return round(base * premium_factor(*pol) * cut, 2)


def insured_trucks(game):
    """The company's trucks in that game that the policy covers (not retired, not the game's quick-job trucks)."""
    return db.val("SELECT COUNT(*) FROM trucks WHERE status='active' AND COALESCE(quick_job, 0)=0 "
                  "AND COALESCE(NULLIF(game, ''), 'ats')=?", (game,), 0) or 0


def process_premiums(now=None):
    """Charge the weekly premiums due since the last time. Returns what was charged."""
    from . import bank, economy
    now = now or time.time()
    cut = bank.last_payday(now)
    total = 0.0
    with bank.lock:
        last = db.setting("insurance_premium_week", "")
        if not last:                                  # first run: the first premium is next Friday's
            db.set_setting("insurance_premium_week", str(cut))
            return 0.0
        try:
            week = float(last)
        except ValueError:
            week = cut
        n = 0
        while week < cut and n < PREMIUM_MAKE_UP:
            week = bank.next_payday(week + 60)
            if week > cut:
                break
            n += 1
            when = time.strftime("%b %d", time.localtime(week))
            for g in GAMES:
                p, trucks = premium(g), insured_trucks(g)
                if p >= 0.01 and trucks:
                    amount = round(p * trucks, 2)
                    economy.post("insurance", -amount, f"Truck insurance {g.upper()}: {trucks} truck"
                                                       f"{'s' if trucks != 1 else ''} x {p:,.2f} (week of {when})")
                    total += amount
        db.set_setting("insurance_premium_week", str(cut))
    return round(total, 2)
