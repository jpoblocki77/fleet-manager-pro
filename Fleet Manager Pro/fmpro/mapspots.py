"""Company delivery and pickup spots, read from the game's own map files (read-only).

The game drops a Cargo Market job whose placements are blank, so a job written into a save needs the real spots:
where the trailer was picked up (source_placement) and where it can be parked at the delivery (target_placement,
_medium, _hard). Those are nodes listed by each company item in the map sectors (map/<map>/sec*.base) inside the
game's .scs archives (HashFS v2, paths hashed with CityHash64 v1.0.3).
"""
import json
import os
import struct
import zlib

_M = (1 << 64) - 1
_K0, _K1, _K2, _K3 = 0xc3a5c85c97cb3127, 0xb492b66fbe98f273, 0x9ae16a3b2f90404f, 0xc949d7c7509e6557
_TOKEN_CHARS = "\0" + "0123456789abcdefghijklmnopqrstuvwxyz_"
_NODE = 56  # uid u64, position 3 x int32 (1/256 m), rotation 4 x float (w, x, y, z), back u64, fwd u64, flags u32
SPOT_KINDS = {1: "easy", 2: "medium", 3: "hard", 5: "pickup"}  # low 4 bits of a company spot's flag


# --- CityHash64 v1.0.3, as the game hashes archive paths ---

def _rot(v, s):
    return ((v >> s) | (v << (64 - s))) & _M if s else v


def _smix(v):
    return v ^ (v >> 47)


def _u64(s, i):
    return struct.unpack_from("<Q", s, i)[0]


def _u32(s, i):
    return struct.unpack_from("<I", s, i)[0]


def _h16(u, v):
    mul = 0x9ddfea08eb382d69
    a = ((u ^ v) * mul) & _M
    a ^= a >> 47
    b = ((v ^ a) * mul) & _M
    b ^= b >> 47
    return (b * mul) & _M


def _weak(s, i, a, b):
    w, x, y, z = _u64(s, i), _u64(s, i + 8), _u64(s, i + 16), _u64(s, i + 24)
    a = (a + w) & _M
    b = _rot((b + a + z) & _M, 21)
    c = a
    a = (a + x + y) & _M
    b = (b + _rot(a, 44)) & _M
    return (a + z) & _M, (b + c) & _M


def cityhash64(s):
    n = len(s)
    if n <= 16:
        if n > 8:
            a, b = _u64(s, 0), _u64(s, n - 8)
            return _h16(a, _rot((b + n) & _M, n)) ^ b
        if n >= 4:
            return _h16((n + (_u32(s, 0) << 3)) & _M, _u32(s, n - 4))
        if n:
            y = s[0] + (s[n >> 1] << 8)
            z = n + (s[n - 1] << 2)
            return (_smix(((y * _K2) ^ (z * _K3)) & _M) * _K2) & _M
        return _K2
    if n <= 32:
        a = (_u64(s, 0) * _K1) & _M
        b = _u64(s, 8)
        c = (_u64(s, n - 8) * _K2) & _M
        d = (_u64(s, n - 16) * _K0) & _M
        return _h16((_rot((a - b) & _M, 43) + _rot(c, 30) + d) & _M, (a + _rot(b ^ _K3, 20) - c + n) & _M)
    if n <= 64:
        z = _u64(s, 24)
        a = (_u64(s, 0) + (n + _u64(s, n - 16)) * _K0) & _M
        b = _rot((a + z) & _M, 52)
        c = _rot(a, 37)
        a = (a + _u64(s, 8)) & _M
        c = (c + _rot(a, 7)) & _M
        a = (a + _u64(s, 16)) & _M
        vf, vs = (a + z) & _M, (b + _rot(a, 31) + c) & _M
        a = (_u64(s, 16) + _u64(s, n - 32)) & _M
        z = _u64(s, n - 8)
        b = _rot((a + z) & _M, 52)
        c = _rot(a, 37)
        a = (a + _u64(s, n - 24)) & _M
        c = (c + _rot(a, 7)) & _M
        a = (a + _u64(s, n - 16)) & _M
        wf, ws = (a + z) & _M, (b + _rot(a, 31) + c) & _M
        r = _smix(((vf + ws) * _K2 + (wf + vs) * _K0) & _M)
        return (_smix((r * _K0 + vs) & _M) * _K2) & _M
    x = _u64(s, n - 40)
    y = (_u64(s, n - 16) + _u64(s, n - 56)) & _M
    z = _h16((_u64(s, n - 48) + n) & _M, _u64(s, n - 24))
    v = _weak(s, n - 64, n, z)
    w = _weak(s, n - 32, (y + _K1) & _M, x)
    x = (x * _K1 + _u64(s, 0)) & _M
    left, pos = (n - 1) & ~63, 0
    while True:
        x = (_rot((x + y + v[0] + _u64(s, pos + 8)) & _M, 37) * _K1) & _M
        y = (_rot((y + v[1] + _u64(s, pos + 48)) & _M, 42) * _K1) & _M
        x ^= w[1]
        y = (y + v[0] + _u64(s, pos + 40)) & _M
        z = (_rot((z + w[0]) & _M, 33) * _K1) & _M
        v = _weak(s, pos, (v[1] * _K1) & _M, (x + w[0]) & _M)
        w = _weak(s, pos + 32, (z + w[1]) & _M, (y + _u64(s, pos + 16)) & _M)
        z, x = x, z
        pos += 64
        left -= 64
        if not left:
            break
    return _h16((_h16(v[0], w[0]) + _smix(y) * _K1 + z) & _M, (_h16(v[1], w[1]) + x) & _M)


def token(s):
    """A game token (company, city, cargo id) as the 64-bit number the binary files store."""
    return sum(_TOKEN_CHARS.index(c) * 38 ** i for i, c in enumerate(s))


class Archive:
    """One HashFS v2 .scs archive, read-only."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            h = f.read(64)
            magic, ver, self.salt, method = struct.unpack_from("<4sHH4s", h)
            if magic != b"SCS#" or ver != 2 or method != b"CITY":
                raise ValueError("not a HashFS v2 archive")
            n_ent, ent_csize, _n_meta, meta_csize, ent_at, meta_at = struct.unpack_from("<IIIIQQ", h, 12)
            f.seek(ent_at)
            table = zlib.decompress(f.read(ent_csize))
            f.seek(meta_at)
            self.meta = zlib.decompress(f.read(meta_csize))
        self.entries = {}
        for i in range(n_ent):
            hsh, mi, mc, _fl = struct.unpack_from("<QIHH", table, i * 16)
            self.entries[hsh] = (mi, mc)

    def _key(self, path):
        p = path.strip("/").encode()
        return cityhash64((str(self.salt).encode() + p) if self.salt else p)

    def has(self, path):
        return self._key(path) in self.entries

    def read(self, path):
        mi, mc = self.entries[self._key(path)]
        for k in range(mc):
            hdr = _u32(self.meta, (mi + k) * 4)
            if hdr >> 24 in (0x80, 0x81):
                csz, sz, _u, off = struct.unpack_from("<IIII", self.meta, (hdr & 0xFFFFFF) * 4)
                comp, csz = csz >> 28, csz & 0x0FFFFFFF
                with open(self.path, "rb") as f:
                    f.seek(off * 16)
                    data = f.read(csz)
                if comp == 1:
                    return zlib.decompress(data)
                if comp == 0:
                    return data
                raise ValueError(f"unsupported compression {comp}")
        raise ValueError("no data")

    def listdir(self, path):
        d = self.read(path)
        n = _u32(d, 0)
        names, at = [], 4 + n
        for ln in d[4:4 + n]:
            names.append(d[at:at + ln].decode("utf-8", "replace"))
            at += ln
        return names


def _node_table(d):
    """(start, count) of a sector's node table: u32 count, count x 56-byte nodes, then a trailing u32."""
    for tail in (4, 8, 0, 12):
        end = len(d) - tail
        n_max = (end - 4) // _NODE
        for n in range(n_max, -1, -1):
            start = end - n * _NODE
            if _u32(d, start - 4) == n and (n == 0 or _is_node(d, start)) and (n == 0 or _is_node(d, end - _NODE)):
                return start, n
    return None


def _is_node(d, j):
    q = struct.unpack_from("<4f", d, j + 20)
    return abs(sum(v * v for v in q) - 1) < 1e-3


def _sectors(game_dir, map_name):
    """[(archive name, sector name, bytes)] of every map sector, base game first, then the DLCs in name order."""
    names = sorted(f for f in os.listdir(game_dir) if f.lower().endswith(".scs"))
    names.sort(key=lambda f: (not f.lower().startswith("base"), f.lower()))
    out = []
    for f in names:
        try:
            a = Archive(os.path.join(game_dir, f))
            if not a.has(f"map/{map_name}"):
                continue
            for s in a.listdir(f"map/{map_name}"):
                if s.endswith(".base"):
                    out.append((f, s, a.read(f"map/{map_name}/{s}")))
        except (OSError, ValueError, KeyError, struct.error, zlib.error):
            continue
    return out


def _signature(game_dir):
    sig = []
    for f in sorted(os.listdir(game_dir)):
        if f.lower().endswith(".scs"):
            st = os.stat(os.path.join(game_dir, f))
            sig.append([f, st.st_size, int(st.st_mtime)])
    return sig


def _hexf(x):
    return "&" + struct.pack(">f", x).hex()


def placement(pos, quat):
    """A save-file placement: (x, y, z) (w; x, y, z), as hex floats like the game writes."""
    (x, y, z), (qw, qx, qy, qz) = pos, quat
    f = lambda v: str(int(v)) if v == int(v) and abs(v) < 1e7 else _hexf(v)
    return f"({f(x)}, {f(y)}, {f(z)}) ({f(qw)}; {f(qx)}, {f(qy)}, {f(qz)})"


def find_spots(game_dir, map_name, pairs):
    """{(company, city): [(kind, flag, (x, y, z), (w, x, y, z)), ...]} for the wanted (company, city) pairs.
    A later archive's copy of a company (a map DLC reworking a sector) replaces an earlier one."""
    sectors = _sectors(game_dir, map_name)
    tables = {}
    want = {(token(c), token(t)): (c, t) for c, t in pairs}
    found = {}
    for idx, (_arc, _sec, d) in enumerate(sectors):
        for (tc, tt), key in want.items():
            pc, pt = struct.pack("<Q", tc), struct.pack("<Q", tt)
            i = d.find(pc)
            while i >= 16:
                if d[i - 16:i - 8] == pt:
                    try:
                        n = _u32(d, i + 16)
                        if 0 < n <= 256:
                            uids = struct.unpack_from(f"<{n}Q", d, i + 20)
                            flags = struct.unpack_from(f"<{n}I", d, i + 20 + 8 * n)
                            found[key] = (idx, list(zip(uids, flags)))
                    except struct.error:
                        pass
                i = d.find(pc, i + 1)
    out = {}
    for key, (idx, spots) in found.items():
        rows = []
        for uid, flag in spots:
            kind = SPOT_KINDS.get(flag & 0xF)
            if not kind:
                continue
            node = _find_node(sectors, tables, idx, uid)
            if node:
                rows.append((kind, flag, node[0], node[1]))
        out[key] = rows
    return out


def _find_node(sectors, tables, first, uid):
    pat = struct.pack("<Q", uid)
    order = [first] + [i for i in range(len(sectors) - 1, -1, -1) if i != first]
    for i in order:
        d = sectors[i][2]
        if i not in tables:
            tables[i] = _node_table(d)
        t = tables[i]
        if not t:
            continue
        start, n = t
        j = d.find(pat, start)
        while j >= 0:
            if (j - start) % _NODE == 0 and j < start + n * _NODE:
                x, y, z = struct.unpack_from("<3i", d, j + 8)
                return (x / 256, y / 256, z / 256), struct.unpack_from("<4f", d, j + 20)
            j = d.find(pat, j + 1)
    return None


_MAPS = {"ats": "usa", "ets2": "europe"}
_CACHE = {}     # (game folder, archives signature, company, city) -> spot rows


def company_spots(game, game_dirs, pairs):
    """{(company, city): spot rows} for pairs found in the first installed game folder that has the map."""
    map_name = _MAPS.get(game)
    for gdir in game_dirs or ():
        try:
            if not map_name or not os.path.isfile(os.path.join(gdir, "base_map.scs")):
                continue
            sig = json.dumps(_signature(gdir))
        except OSError:
            continue
        missing = [p for p in pairs if (gdir, sig) + tuple(p) not in _CACHE]
        if missing:
            found = find_spots(gdir, map_name, missing)
            for p in missing:
                _CACHE[(gdir, sig) + tuple(p)] = found.get(tuple(p), [])
        return {tuple(p): _CACHE[(gdir, sig) + tuple(p)] for p in pairs}
    return {}


def _best(rows, kind):
    """The spot of a kind that suits the most trailer lengths (the high bits of its flag)."""
    rows = [r for r in rows if r[0] == kind]
    return max(rows, key=lambda r: bin(r[1] >> 4).count("1"), default=None)


def job_placements(source_rows, target_rows):
    """The save fields of a running job: pickup spot, easy and hard parking at the delivery (the game itself
    leaves medium and rigid blank). None when the map has no pickup or no parking spot for one of them."""
    pick, easy, hard = _best(source_rows, "pickup"), _best(target_rows, "easy"), _best(target_rows, "hard")
    easy = easy or _best(target_rows, "medium") or hard
    if not pick or not easy:
        return None
    out = {"source_placement": placement(pick[2], pick[3]), "target_placement": placement(easy[2], easy[3])}
    if hard:
        out["target_placement_hard"] = placement(hard[2], hard[3])
    return out
