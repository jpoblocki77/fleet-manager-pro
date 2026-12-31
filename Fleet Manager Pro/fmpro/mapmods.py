"""Map-mod depots and mod cargo: companies and cities that a map mod adds (ProMods, Reforma, Sierra Nevada ...), and
cargo that a cargo mod adds (read from its def/cargo files, English names from its locale/en_us files).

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
    layout TEXT DEFAULT '',
    PRIMARY KEY (game, company_id, city_id)
);
CREATE TABLE IF NOT EXISTS map_cargo (
    game TEXT NOT NULL, cargo_id TEXT NOT NULL, name TEXT DEFAULT '', found_at REAL,
    PRIMARY KEY (game, cargo_id)
);
CREATE TABLE IF NOT EXISTS map_cities (
    game TEXT NOT NULL, city_id TEXT NOT NULL, PRIMARY KEY (game, city_id)
);
"""
_DEPOT_RX = re.compile(r"^company : company\.volatile\.([a-z0-9_]{1,40})\.([a-z0-9_]{1,40}) \{", re.M)
_SAVE_CARGO_RX = re.compile(r"^\s*cargo: cargo\.([a-z0-9_]{1,40})\s*$", re.M)
MAX_ROWS = 20000


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(map_depots)")}
    if "layout" not in cols:
        c.execute("ALTER TABLE map_depots ADD COLUMN layout TEXT DEFAULT ''")     # 2.2.68: the depot's yard layout (companytypes.py)
    if "region" not in cols:
        c.execute("ALTER TABLE map_depots ADD COLUMN region TEXT DEFAULT ''")     # 2.2.06: state/province from the mod
    c.commit()


# ------------------------------------------------------------------------------------ names from the mods' own files
STEAM_APPS = {"ats": "270880", "ets2": "227300"}
_PKG_RX = re.compile(r"^[\w .,'()&+\-]{1,128}$")
_ACTIVE_RX = re.compile(r'^\s*active_mods\[\d+\]\s*:\s*"([^"|]*)', re.M)
_CITY_DEF = re.compile(r"city_data\s*:\s*city\.(\w+)\s*\{(.*?)\}", re.S)
_COUNTRY_DEF = re.compile(r"country_data\s*:\s*country\.data\.(\w+)\s*\{(.*?)\}", re.S)
_COMPANY_DEF = re.compile(r"company_permanent\s*:\s*company\.permanent\.(\w+)\s*\{(.*?)\}", re.S)
_CARGO_DEF = re.compile(r"cargo_data\s*:\s*cargo\.(\w+)\s*\{(.*?)\}", re.S)
_LOCALE_PAIR = re.compile(r'key\[\]\s*:\s*"([^"]{1,80})"\s*val\[\]\s*:\s*"((?:[^"\\]|\\.){1,128})"')
_KINDS = ("city", "country", "company", "cargo")
LOCALE_DIR = "locale/en_us"             # a mod's English names for "@@key@@" (cargo names are often only there)
MAX_FILES = 20000          # per mod
MAX_FILE_BYTES = 2 << 20


def _field(body, key, quoted=True):
    m = re.search(r'(?m)^\s*' + key + (r'\s*:\s*"((?:[^"\\]|\\.)*)"' if quoted else r"\s*:\s*(\w+)"), body)
    v = (m.group(1).strip() if m else "")[:64]
    return "" if v.startswith("@@") else v       # "@@key@@" is a locale key, not a name


def _wanted(rel, kinds=_KINDS):
    """def/city.x.sii, def/city/x.sui and the same for country, company and cargo (the files a mod names things
    in), plus locale/en_us/*.sii for names a mod gives only as a "@@key@@" (when cargo is one of the kinds)."""
    parts = rel.lower().split("/")
    if "cargo" in kinds and len(parts) == 3 and "/".join(parts[:2]) == LOCALE_DIR:
        return parts[2].endswith((".sii", ".sui"))
    if parts[0] != "def":
        return False
    if len(parts) == 2:
        return parts[1].endswith(".sii") and parts[1].split(".")[0] in kinds
    return len(parts) == 3 and parts[1] in kinds and parts[2].endswith((".sui", ".sii"))


def _dirs(kinds):
    return ["def"] + ["def/" + k for k in kinds] + ([LOCALE_DIR] if "cargo" in kinds else [])


def _files(path, kinds=_KINDS):
    """The wanted files of one mod (a zip .scs, a HashFS .scs or an unpacked folder) as bytes."""
    if os.path.isdir(path):
        n = 0
        for rel_d in _dirs(kinds):
            d = os.path.join(path, *rel_d.split("/"))
            if not os.path.isdir(d):
                continue
            for f in sorted(os.listdir(d)):
                full = os.path.join(d, f)
                if n < MAX_FILES and os.path.isfile(full) and _wanted(rel_d + "/" + f, kinds) \
                        and os.path.getsize(full) <= MAX_FILE_BYTES:
                    n += 1
                    with open(full, "rb") as fh:
                        yield fh.read()
        return
    with open(path, "rb") as fh:
        magic = fh.read(4)
    if magic == b"PK\x03\x04":
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if _wanted(i.filename, kinds) and i.file_size <= MAX_FILE_BYTES][:MAX_FILES]
            for i in infos:
                yield z.read(i)
    elif magic == b"SCS#":
        from .mapspots import Archive
        a = Archive(path)
        n = 0
        for d in _dirs(kinds):
            if not a.has(d):
                continue
            for f in a.listdir(d):
                rel = d + "/" + f
                if n < MAX_FILES and not f.startswith("/") and _wanted(rel, kinds):
                    n += 1
                    data = a.read(rel)
                    if len(data) <= MAX_FILE_BYTES:
                        yield data


def _empty():
    return {"cities": {}, "countries": {}, "companies": {}, "cargo": {}, "locale": {}}


def names_in(path, into=None, kinds=_KINDS):
    """Add one mod's names to into = {"cities": {id: (name, country id)}, "countries": {id: name}, "companies": {id: name},
    "cargo": {id: name or "@@key@@"}, "locale": {key: English text}}.
    A name already there is kept (the caller reads the highest-priority mod first)."""
    out = into if into is not None else _empty()
    for k, v in _empty().items():
        out.setdefault(k, v)
    for data in _files(path, kinds):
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
        for gid, body in _CARGO_DEF.findall(text):
            m = re.search(r'(?m)^\s*name\s*:\s*"((?:[^"\\]|\\.)*)"', body)
            raw = (m.group(1).strip() if m else "")[:80]
            if raw and gid.lower() not in out["cargo"]:
                out["cargo"][gid.lower()] = raw
        for key, val in _LOCALE_PAIR.findall(text):
            out["locale"].setdefault(key, val.strip()[:64])
    return out


_LAYOUT_RX = re.compile(rb'\bcity\s*:\s*"?\.?(?:city\.)?([a-z0-9_]+).*?\bprefab\s*:\s*"?([\w.]+)', re.S)
_EDITOR_RX = re.compile(r"def/company/([a-z0-9_]{1,40})/editor/[^/]+\.sii$", re.I)


def layouts_in(path, ids, into=None):
    """{(company id, city id): yard layout} from one mod's def/company/<company>/editor files, for these companies only.
    A depot already there is kept (the caller reads the highest-priority mod first)."""
    out = into if into is not None else {}
    ids, n = set(ids), 0

    def add(co, data):
        if data[:4] not in (b"ScsC", b"BSII"):
            for city, layout in _LAYOUT_RX.findall(data):
                out.setdefault((co, city.decode()), layout.decode("ascii", "ignore")[:40])
    if os.path.isdir(path):
        for co in sorted(ids):
            d = os.path.join(path, "def", "company", co, "editor")
            for f in sorted(os.listdir(d)) if os.path.isdir(d) else ():
                full = os.path.join(d, f)
                if n < MAX_FILES and f.lower().endswith(".sii") and os.path.isfile(full) and os.path.getsize(full) <= MAX_FILE_BYTES:
                    n += 1
                    with open(full, "rb") as fh:
                        add(co, fh.read())
        return out
    with open(path, "rb") as fh:
        magic = fh.read(4)
    if magic == b"PK\x03\x04":
        with zipfile.ZipFile(path) as z:
            for i in z.infolist():
                m = _EDITOR_RX.match(i.filename)
                if m and m.group(1).lower() in ids and i.file_size <= MAX_FILE_BYTES and n < MAX_FILES:
                    n += 1
                    add(m.group(1).lower(), z.read(i))
    elif magic == b"SCS#":
        from .mapspots import Archive
        a = Archive(path)
        for co in sorted(ids):
            d = f"def/company/{co}/editor"
            for f in a.listdir(d) if a.has(d) else ():
                if n < MAX_FILES and f.endswith(".sii"):
                    n += 1
                    add(co, a.read(d + "/" + f)[:MAX_FILE_BYTES])
    return out


def mod_layouts(game, profile_dir, ids, steam_libraries=()):
    """layouts_in() over the profile's active mods."""
    out = {}
    try:
        pkgs = active_packages(profile_dir) if ids else []
    except Exception:  # nosec B110  # no readable profile
        pkgs = []
    for pkg in pkgs:
        for p in package_paths(game, profile_dir, pkg, steam_libraries):
            try:
                layouts_in(p, ids, out)
            except Exception:  # nosec B112  # one unreadable mod doesn't stop the others
                continue
    return out


def cargo_name(raw, locale):
    """A mod cargo's shown name: its own text, or the English text of its "@@key@@" ('' when the mod has none)."""
    if raw.startswith("@@") and raw.endswith("@@"):
        return (locale.get(raw[2:-2]) or "")[:64]
    return raw[:64]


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
    out = _empty()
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
                for kid, name in names_in(os.path.join(gdir, f), kinds=("country",))["countries"].items():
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


def scan(game, save_path, base, names=None, layouts=None):
    """Read one save and store the depots the base lists don't have. base = the raw cargo_list.json dict,
    names = mod_names() (optional), layouts = a function from company ids to mod_layouts() (optional), asked only for
    the companies whose id doesn't say what kind of place they are. Returns (new depots, mod cities, mod companies, cities named from the mods)."""
    from . import savegame
    text = savegame.read_sii(save_path, binary=True, units={"company", "job_offer_data"})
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
    from . import companytypes
    unclear = {co for co, _city in extra if not companytypes.of_id(game, co)}
    layout = layouts(unclear) if layouts and unclear else {}
    for co, city in extra:
        cname, region = city_row(city)
        rows_.append((game, co, city, co_names.get(co) or mod_co.get(co) or nice(co), cname, region, now, layout.get((co, city), "")))
    c.executemany("INSERT INTO map_depots (game, company_id, city_id, company, city, region, found_at, layout) VALUES (?,?,?,?,?,?,?,?)",
                  rows_)
    # every city with a company in this save: what the driver's own map has, DLC they don't own left out
    c.execute("DELETE FROM map_cities WHERE game=?", (game,))
    c.executemany("INSERT INTO map_cities (game, city_id) VALUES (?,?)", [(game, x) for x in sorted({city for _co, city in found})[:MAX_ROWS]])
    c.commit()
    db.set_setting(f"map_mods_scanned_{game}", str(int(now)))
    mod_cities = {x[1] for x in extra if x[1] not in city_names}
    n_cargo = store_cargo(game, text, base, names)
    return (len(extra), len(mod_cities), len({x[0] for x in extra if x[0] not in co_names}),
            len({cid for cid in mod_cities if mod_city.get(cid, ("",))[0]}), n_cargo)


def store_cargo(game, text, base, names=None):
    """Store the cargo the base list doesn't have: what the active mods define, and what the save's jobs carry
    (a mod whose files can't be read still shows up there, by its id). A new scan replaces the list."""
    known = {c["id"] for c in base.get(game, [])}
    names = names or {}
    locale = names.get("locale", {})
    found = {g: cargo_name(raw, locale) for g, raw in names.get("cargo", {}).items()}
    for g in _SAVE_CARGO_RX.findall(text or ""):
        found.setdefault(g, "")
    rows_ = [(game, g, name or nice(g), time.time()) for g, name in sorted(found.items())
             if g not in known and re.fullmatch(r"[a-z0-9_]{1,40}", g)][:MAX_ROWS]
    c = db.conn()
    c.execute("DELETE FROM map_cargo WHERE game=?", (game,))
    c.executemany("INSERT INTO map_cargo (game, cargo_id, name, found_at) VALUES (?,?,?,?)", rows_)
    c.commit()
    return len(rows_)


def cargo_rows(game):
    """[[cargo id, name]] of this game's mod cargo, for the Dispatch list."""
    return [[r["cargo_id"], r["name"]] for r in
            db.q("SELECT cargo_id, name FROM map_cargo WHERE game=? ORDER BY name COLLATE NOCASE", (game,))]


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
    """Mod companies, cities and cargo added to the save writer's lists, so a contract to a mod depot or with a mod
    cargo can be sent to the game."""
    found = rows(game)
    mod_cargo = cargo_rows(game)
    lists = dict(lists)
    if mod_cargo:
        have = {c["id"] for c in lists.get(game, [])}
        lists[game] = list(lists.get(game, [])) + [{"id": i, "name": n} for i, n in mod_cargo if i not in have]
    if not found:
        return lists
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
