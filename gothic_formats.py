"""Minimal readers/writers for Gothic VDF archives (PSVDSC_V2.00) and compiled Daedalus DATs."""
import bisect
import struct
import zlib
from datetime import datetime

ENC = "cp1251"

# ---------------- VDF ----------------

HEADER_SIZE = 296
ENTRY_SIZE = 80
FLAG_DIR = 0x80000000
FLAG_LAST = 0x40000000
VER_ZIPPED = 0xA0   # last header field: 0x50 = plain archive, 0xA0 = packed by Union (zlib blocks)


def dos_time(t):
    return ((t.year - 1980) << 25) | (t.month << 21) | (t.day << 16) | (t.hour << 11) | (t.minute << 5) | (t.second // 2)


class Vdf:
    def __init__(self, path):
        self.f = open(path, "rb")
        try:
            self._open(path)
        except Exception:
            self.f.close()  # an open handle would keep the archive from being moved
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _open(self, path):
        h = self.f.read(HEADER_SIZE)
        if len(h) != HEADER_SIZE or not h[256:272].startswith(b"PSVDSC_V2.00"):
            raise ValueError(f"{path}: not a PSVDSC_V2.00 archive")
        self.comment = h[:256].decode(ENC, "replace").split("\x1a")[0].rstrip("\0 \r\n")
        self.count, _nfiles, self.timestamp, _size, catalog, ver = struct.unpack_from("<6I", h, 272)
        self.zipped = ver == VER_ZIPPED
        self.f.seek(catalog)
        raw = self.f.read(self.count * ENTRY_SIZE)
        self.entries = [struct.unpack_from("<64sIIII", raw, i * ENTRY_SIZE) for i in range(self.count)]
        self.files = {}
        if self.count:
            self._walk(0, "", set())

    def _walk(self, start, prefix, seen):
        i = start
        while i < self.count:
            if i in seen:
                raise ValueError("catalog loop detected")
            seen.add(i)
            name, off, size, typ, _attr = self.entries[i]
            name = name.decode(ENC, "replace").rstrip(" \0")
            if typ & FLAG_DIR:
                self._walk(off, prefix + name + "/", seen)
            else:
                self.files[prefix + name] = (off, size)
            if typ & FLAG_LAST:
                return
            i += 1

    def read(self, name):
        off, size = self.files[name]
        self.f.seek(off)
        if self.zipped and size and not name.upper().endswith((".WAV", ".OGG")):  # sounds are stored plain
            return self._unzip(name, size)
        return self.f.read(size)

    def _unzip(self, name, size):
        """Union's packed file: {size, block size, blocks}, then per block {size, packed size, size, zlib data}."""
        total, _block, blocks = struct.unpack("<3I", self.f.read(12))
        if total != size:
            raise ValueError(f"{name}: unknown packed format")
        out = []
        left = size
        for _ in range(blocks):
            _plain, packed, _plain2 = struct.unpack("<3I", self.f.read(12))
            # never unpack more than the catalog promises (a damaged or hostile archive)
            out.append(zlib.decompressobj().decompress(self.f.read(packed), left + 1))
            left -= len(out[-1])
            if left < 0:
                raise ValueError(f"{name}: damaged packed file")
        data = b"".join(out)
        if len(data) != size:
            raise ValueError(f"{name}: damaged packed file")
        return data

    def close(self):
        self.f.close()


def pack_tree(files, out, comment="", timestamp=None):
    """files: dict 'A/B/C.EXT' -> bytes, or (Vdf, name) to copy a file from an open archive without
    keeping it all in memory. Writes an uncompressed PSVDSC_V2.00 archive."""
    tree = {}
    for path, data in files.items():
        node = tree
        parts = path.upper().replace("\\", "/").split("/")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = data
    entries = []  # [name, off_or_child, size, type, attr, (data)]

    def emit(node):
        start = len(entries)
        keys = sorted(node, key=lambda k: (not isinstance(node[k], dict), k))
        for k in keys:
            entries.append([k, 0, 0, 0, 0])
        for i, k in enumerate(keys):
            e = entries[start + i]
            last = FLAG_LAST if i == len(keys) - 1 else 0
            if isinstance(node[k], dict):
                e[3], e[4] = FLAG_DIR | last, 0x10
                e[1] = emit(node[k])
            else:
                e[3], e[4] = last, 0x20
                src = node[k]
                e[2] = src[0].files[src[1]][1] if isinstance(src, tuple) else len(src)
                e.append(node[k])
        return start

    emit(tree)
    offset = HEADER_SIZE + len(entries) * ENTRY_SIZE
    blobs = []
    for e in entries:
        if not e[3] & FLAG_DIR:
            e[1] = offset
            blobs.append(e[5])
            offset += e[2]
    cat = b"".join(struct.pack("<64sIIII", e[0].encode(ENC).ljust(64, b" "), e[1], e[2], e[3], e[4])
                   for e in entries)
    head = comment.encode(ENC)[:256].ljust(256, b"\x1a") + b"PSVDSC_V2.00\n\r\n\r"
    head += struct.pack("<6I", len(entries), len(blobs),
                        timestamp if timestamp is not None else dos_time(datetime.now()),
                        sum(e[2] for e in entries), HEADER_SIZE, ENTRY_SIZE)
    with open(out, "wb") as f:
        f.write(head + cat)
        for b in blobs:
            f.write(b[0].read(b[1]) if isinstance(b, tuple) else b)


# ---------------- DAT ----------------

T_FLOAT, T_INT, T_STRING, T_CLASS, T_FUNC, T_PROTO, T_INST = 1, 2, 3, 4, 5, 6, 7
F_MEMBER, F_EXTERNAL = 4, 8
OP_CALL = 61
OPS_WITH_ARG = (61, 62, 64, 65, 67, 75, 76, 80, 245)


class Sym:
    __slots__ = ("id", "name", "count", "type", "flags", "address", "address_pos")


class Dat:
    def __init__(self, path_or_bytes):
        if isinstance(path_or_bytes, (bytes, bytearray)):
            self.d = bytes(path_or_bytes)
        else:
            with open(path_or_bytes, "rb") as f:
                self.d = f.read()
        self.p = 1  # version byte
        n = self.u32()
        self.p += 4 * n  # sort table
        self.symbols = [self.read_symbol(i) for i in range(n)]
        size = self.u32()
        self.code_offset = self.p
        self.code = self.d[self.p:self.p + size]
        if len(self.code) != size:
            raise ValueError("truncated bytecode")
        self.by_name = {s.name.upper(): s for s in self.symbols}
        self.addrs = sorted({s.address for s in self.symbols
                             if s.type in (T_FUNC, T_PROTO, T_INST) and s.address is not None
                             and 0 <= s.address < size and not s.flags & F_EXTERNAL})

    def u32(self):
        v = struct.unpack_from("<I", self.d, self.p)[0]
        self.p += 4
        return v

    def line(self):
        e = self.d.index(b"\n", self.p)
        v = self.d[self.p:e].decode(ENC, "replace")
        self.p = e + 1
        return v

    def read_symbol(self, i):
        s = Sym()
        s.id = i
        s.name = self.line() if self.u32() else f"<noname{i}>"
        self.p += 4  # offset / return type
        bits = self.u32()
        s.count, s.type, s.flags = bits & 0xFFF, (bits >> 12) & 0xF, (bits >> 16) & 0x3F
        self.p += 20  # file index, line and char ranges
        s.address = s.address_pos = None
        if not s.flags & F_MEMBER:
            if s.type in (T_FLOAT, T_INT):
                self.p += 4 * s.count
            elif s.type == T_STRING:
                for _ in range(s.count):
                    self.line()
            elif s.type == T_CLASS:
                self.p += 4
            elif s.type in (T_FUNC, T_PROTO, T_INST):
                s.address_pos = self.p
                s.address = self.u32()
        self.p += 4  # parent
        return s

    def instructions(self, sym):
        pc = sym.address
        i = bisect.bisect_right(self.addrs, pc)
        end = self.addrs[i] if i < len(self.addrs) else len(self.code)
        c = self.code
        while pc < end:
            start, op = pc, c[pc]
            pc += 1
            arg = None
            if op in OPS_WITH_ARG:
                arg = struct.unpack_from("<i", c, pc)[0]
                pc += 4
                if op == 245:
                    pc += 1
            yield start, op, arg


def dat_digest(data, h):
    """Feed hashlib object h with what a DAT means to the game, skipping what differs between two
    compiles of the same scripts: addresses of externals (re-bound by name at load), the
    offset field of instances (a heap pointer), the unused upper bits of the bit field and the
    debug fields (file, lines, chars), which hold uninitialised memory for generated symbols."""
    p = 1
    u32 = lambda q: struct.unpack_from("<I", data, q)[0]  # noqa: E731
    n = u32(p)
    p += 4 + 4 * n
    h.update(struct.pack("<I", n))
    for _ in range(n):
        named = u32(p)
        p += 4
        if named:
            e = data.index(b"\n", p)
            h.update(data[p:e + 1])
            p = e + 1
        else:
            h.update(b"\0")
        offset, bits = u32(p), u32(p + 4)
        p += 28
        typ, flags, count = (bits >> 12) & 0xF, (bits >> 16) & 0x3F, bits & 0xFFF
        h.update(struct.pack("<II", bits & 0x3FFFFF, 0 if typ == T_INST else offset))
        if not flags & F_MEMBER:
            if typ in (T_FLOAT, T_INT):
                h.update(data[p:p + 4 * count])
                p += 4 * count
            elif typ == T_STRING:
                for _ in range(count):
                    e = data.index(b"\n", p)
                    h.update(data[p:e + 1])
                    p = e + 1
            elif typ == T_CLASS:
                h.update(data[p:p + 4])
                p += 4
            elif typ in (T_FUNC, T_PROTO, T_INST):
                if not flags & F_EXTERNAL:
                    h.update(data[p:p + 4])
                p += 4
        h.update(data[p:p + 4])  # parent
        p += 4
    size = u32(p)
    h.update(data[p:p + 4 + size])
    if p + 4 + size != len(data):
        raise ValueError("unexpected data after the bytecode")


def ou_body(data):
    """OU.BIN without its archive header (compile date, user name) and the absolute offset that
    follows it (its value depends on the header length)."""
    e = data.find(b"\nEND\n")
    return data[e + 5 + 12:] if e >= 0 else data
