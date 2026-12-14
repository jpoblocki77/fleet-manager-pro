"""Map-mod depots: companies and cities that a map mod adds (ProMods, Reforma, Sierra Nevada ...).

The app's own lists (cargo_list.json) come from the base game and its DLC. A player's save names every company
depot on the map they drive, mods included ("company : company.volatile.<company>.<city> {"), so a scan of the
newest save on this PC finds the ones the base lists don't have. They're kept in the database so every member's
Dispatch screen (on any PC or phone) can use them. A new scan replaces the game's list: a removed mod drops off.

A save holds only ids ("kalma"), so the scan also reads the mods switched on in that save's profile (profile.sii's
active_mods: Documents\\<game>\\mod files and folders, and Steam Workshop items) for their real city, state/province
and company names ("Alma", "Quebec"). The mod files are only read, never changed.
"""
import os
import re
import time
import zipfile

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS map_depots (
    game TEXT NOT NULL, company_id TEXT NOT NULL, city_id TEXT NOT NULL,
    company TEXT DEFAULT '', city TEXT DEFAULT '', region TEXT DEFAULT '', found_at REAL,
    PRIMARY KEY (game, company_id, city_id)
);
"""
_DEPOT_RX = re.compile(r"^company : company\.volatile\.([a-z0-9_]{1,40})\.([a-z0-9_]{1,40}) \{", re.M)
MAX_ROWS = 20000


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "region" not in {r[1] for r in c.execute("PRAGMA table_info(map_depots)")}:
        c.execute("ALTER TABLE map_depots ADD COLUMN region TEXT DEFAULT ''")     # 2.2.06: state/province from the mod
    c.commit()


# ------------------------------------------------------------------------------------ names from the mods' own files
STEAM_APPS = {"ats": "270880", "ets2": "227300"}
_PKG_RX = re.compile(r"^[\w .,'()&+\-]{1,128}$")
_ACTIVE_RX = re.compile(r'^\s*active_mods\[\d+\]\s*:\s*"([^"|]*)', re.M)
_CITY_DEF = re.compile(r"city_data\s*:\s*city\.(\w+)\s*\{(.*?)\}", re.S)
_COUNTRY_DEF = re.compile(r"country_data\s*:\s*country\.data\.(\w+)\s*\{(.*?)\}", re.S)
_COMPANY_DEF = re.compile(r"company_permanent\s*:\s*company\.permanent\.(\w+)\s*\{(.*?)\}", re.S)
_KINDS = ("city", "country", "company")
MAX_FILES = 20000          # per mod
MAX_FILE_BYTES = 2 << 20


def _field(body, key, quoted=True):
    m = re.search(r'(?m)^\s*' + key + (r'\s*:\s*"((?:[^"\\]|\\.)*)"' if quoted else r"\s*:\s*(\w+)"), body)
    v = (m.group(1).strip() if m else "")[:64]
    return "" if v.startswith("@@") else v       # "@@key@@" is a locale key, not a name


def _wanted(rel):
    """def/city.x.sii, def/city/x.sui and the same for country and company (the files a map mod names things in)."""
    parts = rel.lower().split("/")
    if parts[0] != "def":
        return False
    if len(parts) == 2:
        return parts[1].endswith(".sii") and parts[1].split(".")[0] in _KINDS
    return len(parts) == 3 and parts[1] in _KINDS and parts[2].endswith((".sui", ".sii"))


def _files(path):
    """The wanted files of one mod (a zip .scs, a HashFS .scs or an unpacked folder) as bytes."""
    if os.path.isdir(path):
        n = 0
        for kind in ("",) + _KINDS:
            d = os.path.join(path, "def", kind)
            if not os.path.isdir(d):
                continue
            for f in sorted(os.listdir(d)):
                full = os.path.join(d, f)
                if n < MAX_FILES and os.path.isfile(full) and _wanted("/".join(x for x in ("def", kind, f) if x)) \
                        and os.path.getsize(full) <= MAX_FILE_BYTES:
                    n += 1
                    with open(full, "rb") as fh:
                        yield fh.read()
        return
    with open(path, "rb") as fh:
        magic = fh.read(4)
    if magic == b"PK\x03\x04":
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if _wanted(i.filename) and i.file_size <= MAX_FILE_BYTES][:MAX_FILES]
            for i in infos:
                yield z.read(i)
    elif magic == b"SCS#":
        from .mapspots import Archive
        a = Archive(path)
        n = 0
        for kind in ("",) + _KINDS:
            d = "/".join(x for x in ("def", kind) if x)
            if not a.has(d):
                continue
            for f in a.listdir(d):
                rel = d + "/" + f
                if n < MAX_FILES and not f.startswith("/") and _wanted(rel):
                    n += 1
                    data = a.read(rel)
                    if len(data) <= MAX_FILE_BYTES:
                        yield data


def names_in(path, into=None):
    """Add one mod's names to into = {"cities": {id: (name, country id)}, "countries": {id: name}, "companies": {id: name}}.
    A name already there is kept (the caller reads the highest-priority mod first)."""
    out = into if into is not None else {"cities": {}, "countries": {}, "companies": {}}
    for data in _files(path):
        if data[:4] in (b"ScsC", b"BSII"):          # encrypted or binary: no names to read
            continue
        text = data.decode("utf-8", "replace")
        for cid, body in _CITY_DEF.findall(text):
            if cid not in out["cities"] and (_field(body, "city_name") or _field(body, "country", False)):
                out["cities"][cid] = (_field(body, "city_name"), _field(body, "country", False))
        for kid, body in _COUNTRY_DEF.findall(text):
            if _field(body, "name"):
                out["countries"].setdefault(kid, _field(body, "name"))
        for coid, body in _COMPANY_DEF.findall(text):
            if _field(body, "name"):
                out["companies"].setdefault(coid, _field(body, "name"))
    return out


def active_packages(profile_dir):
    """The mods switched on in a profile, highest priority first (profile.sii's active_mods, before the '|')."""
    from . import savegame
    text = savegame.read_sii(os.path.join(profile_dir, "profile.sii"), binary=True)
    return [p.strip() for p in _ACTIVE_RX.findall(text) if p.strip()]


def package_paths(game, profile_dir, package, steam_libraries=()):
    """Where a profile's mod package is on this PC: Documents\\<game>\\mod\\<name>.scs/.zip/folder, or a
    Steam Workshop item (its zips, .scs files and unpacked version folders)."""
    if not _PKG_RX.match(package) or ".." in package:
        return []
    if package.startswith("mod_workshop_package."):
        try:
            wid = str(int(package.split(".", 1)[1], 16))
        except ValueError:
            return []
        out = []
        for lib in steam_libraries or ():
            d = os.path.join(lib, "steamapps", "workshop", "content", STEAM_APPS.get(game, ""), wid)
            if not os.path.isdir(d):
                continue
            for top, dirs, files in os.walk(d):
                if top[len(d):].count(os.sep) >= 2:
                    dirs[:] = []
                if "def" in dirs:
                    out.append(top)
                    dirs.remove("def")
                out += [os.path.join(top, f) for f in sorted(files) if f.lower().endswith((".scs", ".zip"))]
            break
        return out
    mod = os.path.join(os.path.dirname(os.path.dirname(profile_dir)), "mod")
    for p in (os.path.join(mod, package + ".scs"), os.path.join(mod, package + ".zip"), os.path.join(mod, package)):
        if os.path.isfile(p) or os.path.isdir(os.path.join(p, "def")):
            return [p]
    return []


def mod_names(game, profile_dir, steam_libraries=(), game_dirs=()):
    """Names from the profile's active mods, plus the base game's state/country names for cities a mod puts there."""
    out = {"cities": {}, "countries": {}, "companies": {}}
    try:
        pkgs = active_packages(profile_dir)
    except Exception:  # nosec B110  # no readable profile: no mod names, the scan still works
        pkgs = []
    for pkg in pkgs:
        for p in package_paths(game, profile_dir, pkg, steam_libraries):
            try:
                names_in(p, out)
            except Exception:  # nosec B112  # one unreadable mod doesn't stop the others
                continue
    for gdir in game_dirs or ():
        try:
            base = sorted(f for f in os.listdir(gdir) if f.endswith(".scs") and (f == "def.scs" or f.startswith("dlc_")))
        except OSError:
            continue
        for f in base:
            try:
                for kid, name in names_in(os.path.join(gdir, f))["countries"].items():
                    out["countries"].setdefault(kid, name)
            except Exception:  # nosec B112
                continue
        break
    return out


def nice(token):
    """'rfm_cement' -> 'Rfm Cement' (a mod's ids are all the save has)."""
    return " ".join(w.capitalize() for w in (token or "").split("_") if w)[:64]


def depots_in(text):
    """{(company id, city id)} named in a save's text."""
    return set(_DEPOT_RX.findall(text or ""))


def scan(game, save_path, base, names=None):
    """Read one save and store the depots the base lists don't have. base = the raw cargo_list.json dict,
    names = mod_names() (optional). Returns (new depots, mod cities, mod companies, cities named from the mods)."""
    from . import savegame
    text = savegame.read_sii(save_path, binary=True, units={"company"})
    found = depots_in(text)
    known = {(co, city) for city, cos in base.get("depots", {}).get(game, {}).items() for co in cos}
    co_names = {c["id"]: c["name"] for c in base.get("companies", {}).get(game, [])}
    city_names = {c["id"]: c["name"] for c in base.get("cities", {}).get(game, [])}
    extra = sorted(found - known)[:MAX_ROWS]
    now = time.time()
    c = db.conn()
    c.execute("DELETE FROM map_depots WHERE game=?", (game,))
    names = names or {}
    mod_city, mod_co, mod_country = names.get("cities", {}), names.get("companies", {}), names.get("countries", {})

    def city_row(city):
        name, kid = mod_city.get(city, ("", ""))
        return city_names.get(city) or name or nice(city), (mod_country.get(kid) or nice(kid)) if kid else ""
    rows_ = []
    for co, city in extra:
        cname, region = city_row(city)
        rows_.append((game, co, city, co_names.get(co) or mod_co.get(co) or nice(co), cname, region, now))
    c.executemany("INSERT INTO map_depots (game, company_id, city_id, company, city, region, found_at) VALUES (?,?,?,?,?,?,?)",
                  rows_)
    c.commit()
    db.set_setting(f"map_mods_scanned_{game}", str(int(now)))
    mod_cities = {x[1] for x in extra if x[1] not in city_names}
    return (len(extra), len(mod_cities), len({x[0] for x in extra if x[0] not in co_names}),
            len({cid for cid in mod_cities if mod_city.get(cid, ("",))[0]}))


def rows(game):
    return db.q("SELECT company_id, city_id, company, city, region FROM map_depots WHERE game=? ORDER BY city, company",
                (game,))


def merge(game, cities, companies, depots, base_city_ids):
    """Add this game's mod depots to the Dispatch lists (copies, the cached base lists aren't changed).
    cities: [[id, name, label]], companies: [names], depots: {city id: [company names]}."""
    found = rows(game)
    if not found:
        return cities, companies, depots
    cities, companies, depots = list(cities), set(companies), {k: list(v) for k, v in depots.items()}
    added = set()
    for r in found:
        if r["city_id"] not in base_city_ids and r["city_id"] not in added:
            added.add(r["city_id"])
            cities.append([r["city_id"], r["city"], r["city"] + " (map mod)" + (", " + r["region"] if r["region"] else "")])
        companies.add(r["company"])
        lst = depots.setdefault(r["city_id"], [])
        if r["company"] not in lst:
            lst.append(r["company"])
    for k in depots:
        depots[k].sort(key=str.lower)
    cities.sort(key=lambda c: c[2].lower())
    return cities, sorted(companies, key=str.lower), depots


def for_save_writer(game, lists):
    """Mod companies and cities added to the save writer's lists, so a contract to a mod depot can be sent to the game."""
    found = rows(game)
    if not found:
        return lists
    lists = dict(lists)
    cos = list(lists.get("companies", {}).get(game, []))
    have = {c["id"] for c in cos}
    cos += [{"id": r["company_id"], "name": r["company"]} for r in {r["company_id"]: r for r in found}.values()
            if r["company_id"] not in have]
    cities = list(lists.get("cities", {}).get(game, []))
    have = {c["id"] for c in cities}
    cities += [{"id": r["city_id"], "name": r["city"], "country": r["region"] or ""} for r in {r["city_id"]: r for r in found}.values()
               if r["city_id"] not in have]
    lists["companies"] = dict(lists.get("companies", {}), **{game: cos})
    lists["cities"] = dict(lists.get("cities", {}), **{game: cities})
    return lists
