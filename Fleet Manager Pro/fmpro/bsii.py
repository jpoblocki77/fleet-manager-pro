"""Reading the games' binary save format ("BSII", g_save_format 0) as the text form ("SiiNunit").

The game writes a save either as text or as this binary form. The binary form is a list of blocks: structure
blocks that declare a unit type (its name and its fields with their value types), and data blocks that hold one unit
of a declared type. This turns it into the same text the game writes with g_save_format 2, so the rest of the app reads
both the same way. It is for reading only: the app never writes a save from this text.

The layout is the one the community save tools describe (SII Decrypt and others). All numbers are little-endian.
  file      "BSII", uint32 version (1-3), blocks..., then a structure block marked invalid (the end)
  block     uint32 type: 0 = structure declaration, else the structure id of a data block
  structure uint8 valid, uint32 id, string name, fields... ending with a value type of 0
  field     uint32 value type, string name (+ for an ordinal string: uint32 count, count x (uint32, string))
  data      unit id, then each field's value in declared order
  string    uint32 length + UTF-8 bytes
  unit id   uint8 parts: 0 = null, 0xFF = a nameless id (uint64), else that many encoded tokens (uint64 each)
  token     a name of up to 12 characters from 0-9 a-z _ packed base 38 into a uint64

wanted = a set of unit type names keeps only those units (the rest are skipped without being formatted, which is
much faster on a large save).
"""
import math
import struct

_CHARS = "0123456789abcdefghijklmnopqrstuvwxyz_"
_U8, _U16, _I32, _U32, _I64, _U64, _F32 = (struct.Struct(f) for f in ("<B", "<H", "<i", "<I", "<q", "<Q", "<f"))
MAX_UNITS = 5_000_000          # a damaged file can't make the loop run forever


class BsiiError(ValueError):
    pass


def token(v):
    """An encoded token (uint64) -> its text ('wal_food')."""
    out = []
    while v:
        v, r = divmod(v, 38)
        if not 1 <= r <= 37:
            raise BsiiError("bad token")
        out.append(_CHARS[r - 1])
    return "".join(out)


def _nameless(v):
    groups = [(v >> s) & 0xFFFF for s in (48, 32, 16, 0)]
    while len(groups) > 1 and groups[0] == 0:
        groups.pop(0)
    return "_nameless." + ".".join([f"{groups[0]:x}"] + [f"{g:04x}" for g in groups[1:]])


def _num(f):
    if not math.isfinite(f):
        return "&" + struct.pack(">f", f).hex()
    if f.is_integer() and abs(f) < 1e9:
        return str(int(f))
    return f"{f:.9g}"


def _quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


class _Reader:
    def __init__(self, raw):
        self.b = raw
        self.o = 0
        self.version = 1

    def take(self, st):
        try:
            v = st.unpack_from(self.b, self.o)[0]
        except struct.error:
            raise BsiiError("the file ends early") from None
        self.o += st.size
        return v

    def floats(self, n):
        try:
            v = struct.unpack_from(f"<{n}f", self.b, self.o)
        except struct.error:
            raise BsiiError("the file ends early") from None
        self.o += 4 * n
        return v

    def string(self):
        n = self.take(_U32)
        if n > len(self.b) - self.o:
            raise BsiiError("the file ends early")
        s = self.b[self.o:self.o + n].decode("utf-8", "replace")
        self.o += n
        return s

    def skip_string(self):
        n = self.take(_U32)
        if n > len(self.b) - self.o:
            raise BsiiError("the file ends early")
        self.o += n

    def uid(self):
        n = self.take(_U8)
        if n == 0xFF:
            return _nameless(self.take(_U64))
        if n == 0:
            return "null"
        return ".".join(token(self.take(_U64)) for _ in range(n))

    def skip_uid(self):
        n = self.take(_U8)
        self.o += 8 if n == 0xFF else 8 * n


def _vec8(r):
    f = list(r.floats(8))
    if r.version > 1:                              # x and z carry a coarse offset in the 4th float
        bias = int(f[3])
        f[0] += ((bias & 0xFFF) - 2048) << 9
        f[2] += (((bias >> 12) & 0xFFF) - 2048) << 9
    return f"({_num(f[0])}, {_num(f[1])}, {_num(f[2])}) ({_num(f[4])}; {_num(f[5])}, {_num(f[6])}, {_num(f[7])})"


# value type -> (read and format one value, size in bytes when fixed, else None)
_SCALARS = {
    0x01: (lambda r, o: _quote(r.string()), None),
    0x03: (lambda r, o: token(r.take(_U64)) or '""', 8),
    0x05: (lambda r, o: _num(r.take(_F32)), 4),
    0x07: (lambda r, o: "(%s, %s)" % tuple(map(_num, r.floats(2))), 8),
    0x09: (lambda r, o: "(%s, %s, %s)" % tuple(map(_num, r.floats(3))), 12),
    0x11: (lambda r, o: "(%d, %d, %d)" % (r.take(_I32), r.take(_I32), r.take(_I32)), 12),
    0x17: (lambda r, o: "(%s; %s, %s, %s)" % tuple(map(_num, r.floats(4))), 16),
    0x19: (lambda r, o: _vec8(r), 32),
    0x25: (lambda r, o: str(r.take(_I32)), 4),
    0x27: (lambda r, o: str(r.take(_U32)), 4),
    0x2B: (lambda r, o: str(r.take(_U16)), 2),
    0x2F: (lambda r, o: str(r.take(_U32)), 4),
    0x31: (lambda r, o: str(r.take(_I64)), 8),
    0x33: (lambda r, o: str(r.take(_U64)), 8),
    0x35: (lambda r, o: "true" if r.take(_U8) else "false", 1),
    0x37: (lambda r, o: (lambda v: o.get(v, str(v)))(r.take(_U32)), 4),
    0x39: (lambda r, o: r.uid(), None),
    0x3B: (lambda r, o: r.uid(), None),
    0x3D: (lambda r, o: r.uid(), None),
}
_ARRAYS = {0x02: 0x01, 0x04: 0x03, 0x06: 0x05, 0x08: 0x07, 0x0A: 0x09, 0x12: 0x11, 0x18: 0x17, 0x1A: 0x19,
           0x26: 0x25, 0x28: 0x27, 0x2C: 0x2B, 0x32: 0x31, 0x34: 0x33, 0x36: 0x35, 0x3A: 0x39, 0x3C: 0x3B, 0x3E: 0x3D}


def _skip(r, vtype, n=1):
    fn, size = _SCALARS[vtype]
    if size is not None:
        r.o += size * n
        if r.o > len(r.b):
            raise BsiiError("the file ends early")
    elif vtype == 0x01:
        for _ in range(n):
            r.skip_string()
    else:
        for _ in range(n):
            r.skip_uid()


def to_text(raw, wanted=None):
    """The text form ("SiiNunit ...") of a binary save (bytes starting with "BSII")."""
    if raw[:4] != b"BSII":
        raise BsiiError("not a binary save")
    r = _Reader(raw)
    r.o = 4
    r.version = r.take(_U32)
    if r.version not in (1, 2, 3):
        raise BsiiError(f"unknown binary save version {r.version}")
    structs = {}
    out = ["SiiNunit", "{"]
    units = 0
    while True:
        btype = r.take(_U32)
        if btype == 0:
            if not r.take(_U8):
                break                                   # the end
            sid = r.take(_U32)
            name = r.string()
            fields = []
            while True:
                vtype = r.take(_U32)
                if vtype == 0:
                    break
                fname = r.string()
                ords = None
                if vtype == 0x37:
                    ords = {}
                    for _ in range(r.take(_U32)):
                        k = r.take(_U32)
                        ords[k] = r.string()
                if vtype not in _SCALARS and vtype not in _ARRAYS:
                    raise BsiiError(f"unknown value type 0x{vtype:02x} in {name}.{fname}")
                fields.append((vtype, fname, ords))
            structs[sid] = (name, fields)
            continue
        if btype not in structs:
            raise BsiiError(f"a unit of an undeclared type ({btype})")
        units += 1
        if units > MAX_UNITS:
            raise BsiiError("too many units")
        name, fields = structs[btype]
        keep = wanted is None or name in wanted
        if not keep:
            r.skip_uid()
            for vtype, _f, _o in fields:
                if vtype in _ARRAYS:
                    _skip(r, _ARRAYS[vtype], r.take(_U32))
                else:
                    _skip(r, vtype)
            continue
        out.append(f"{name} : {r.uid()} {{")
        for vtype, fname, ords in fields:
            if vtype in _ARRAYS:
                n = r.take(_U32)
                if n > len(r.b):
                    raise BsiiError("the file is damaged")
                fn = _SCALARS[_ARRAYS[vtype]][0]
                out.append(f" {fname}: {n}")
                for i in range(n):
                    out.append(f" {fname}[{i}]: {fn(r, ords)}")
            else:
                out.append(f" {fname}: {_SCALARS[vtype][0](r, ords)}")
        out.append("}")
        out.append("")
    out.append("}")
    return "\n".join(out) + "\n"
