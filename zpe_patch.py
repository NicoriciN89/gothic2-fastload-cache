"""Patch the player's own zParserExtender.dll (Union) so it can run a precompiled GOTHIC.DAT.

Nothing from Union is redistributed: the DLL is read from the player's Data\\$Templates$
(Union unpacks it there on every launch), patched in memory and written to System\\Autorun.

Supported: zParserExtender 1.2.0.1 (image base 0x10000000) on Gothic II: Night of the Raven.

1. zCPar_SymbolTable::Load_Union rebinding loop: copy the FRESH stack position into the DAT
   symbol (the original copies the stale DAT address into the fresh symbol).
2. zCParserExtender::GetExternalFunction: run DynamicLoadExternal with
   zCParser::cur_parser = ParserExternals, so the external is defined fresh there.
   Because of that, ParserExternals' symbol list head/tail are zeroed right after it is
   created (zParserExtender's constructor leaves them uninitialised).
3. Pin to a fixed image base (PIN_BASE) and clear DYNAMIC_BASE (ASLR): the DAT stores absolute
   addresses of zParserExtender's externals, so retarget() moves those to the same base.
   PIN_BASE is outside the band where Windows puts the (ASLR) Union plugins: they are unpacked
   again on every launch and land in a slightly different place each time, so pinning to the
   address of the compile session (inside that band) collided with UNION_ABI.DLL now and then.
"""
import hashlib
import struct

KNOWN = {"25b1c757ee41143840092e0e32954443": "1.2.0.1"}
PIN_BASE = 0x50000000   # free gap between the heap (low) and the plugin/system DLLs (0x68000000+)
# offsets of two externals inside the DLL: address stored in the DAT - offset = load base
EXTERNAL_OFFSETS = {"HLP_DOEVENT": 0x75D50, "PAR_SETSYMBOLVALUEINT": 0x79B90}


def version_of(data):
    return KNOWN.get(hashlib.md5(data).hexdigest())


def _call(va, tgt):
    return b"\xe8" + struct.pack("<i", tgt - (va + 5))


def fix(data):
    d = bytearray(data)
    VA0, RAW0 = 0x10001000, 0x400

    def f(va):
        return va - VA0 + RAW0

    GET, SET = 0x10011AF0, 0x10011B10  # zCPar_Symbol::GetStackPos / SetStackPos thunks
    # 1
    old = bytes.fromhex("6a008d4dd4518b4dd0e8705efaff8b55d46a00528bcee8835efaff")
    at = f(0x1006BC72)
    if bytes(d[at:at + 27]) != old:
        raise ValueError("unexpected bytes in Load_Union (different zParserExtender build?)")
    new = (bytes.fromhex("6a008d4dd451") + bytes.fromhex("8bce") + _call(0x1006BC7A, GET) +
           bytes.fromhex("8b55d46a0052") + bytes.fromhex("8b4dd0") + _call(0x1006BC88, SET))
    d[at:at + 27] = new
    # 2
    CUR_PARSER = 0x00AB628C  # Gothic2.exe (NotR) zCParser::cur_parser
    DLE = 0x1006F000         # zCParser::DynamicLoadExternal
    CALLSITE = 0x1006A796    # its call inside GetExternalFunction (esi = ParserExternals)
    CAVE = 0x1003CDD0        # int3 padding in .text
    if d[f(CALLSITE)] != 0xE8 or struct.unpack_from("<i", d, f(CALLSITE) + 1)[0] != DLE - (CALLSITE + 5):
        raise ValueError("unexpected call site in GetExternalFunction")
    if bytes(d[f(CAVE) - 1:f(CAVE) + 40]) != b"\xcc" * 41:
        raise ValueError("code cave is not free")
    cp = struct.pack("<I", CUR_PARSER)
    cave = b"\xff\x35" + cp              # push [cur_parser]
    cave += b"\x89\x35" + cp             # mov  [cur_parser], esi
    cave += b"\xff\x74\x24\x0c" * 2      # push a2 ; push a1
    cave += _call(CAVE + len(cave), DLE)
    cave += b"\x5a"                      # pop  edx
    cave += b"\x89\x15" + cp             # mov  [cur_parser], edx
    cave += b"\xc2\x08\x00"              # ret  8
    d[f(CAVE):f(CAVE) + len(cave)] = cave
    d[f(CALLSITE):f(CALLSITE) + 5] = _call(CALLSITE, CAVE)
    # 3 (needed because of 2): ParserExternals is created with operator new and its own
    # constructor leaves symtab.lastsym/firstsym (parser+0x34/+0x38) uninitialised. Unpatched,
    # nothing is ever inserted there; after patch 2 DefineExternal inserts new symbols and
    # writes through the garbage lastsym -> random crash at start (or silent heap damage).
    SITE3 = 0x1006A724      # mov esi, eax ; mov dword [ebp-4], -1   (right after the constructor)
    CAVE3 = 0x1005ADB0      # int3 padding in .text (0x1005ADA8, 56 bytes)
    old3 = bytes.fromhex("8bf0c745fcffffffff")
    if bytes(d[f(SITE3):f(SITE3) + 9]) != old3:
        raise ValueError("unexpected bytes after the ParserExternals constructor")
    if bytes(d[f(CAVE3) - 8:f(CAVE3) + 40]) != b"\xcc" * 48:
        raise ValueError("code cave 3 is not free")
    cave3 = old3                                   # the two moved instructions
    cave3 += bytes.fromhex("85f6" "740e")          # test esi, esi ; jz ret
    cave3 += bytes.fromhex("c74634" "00000000")    # mov dword [esi+0x34], 0  (lastsym)
    cave3 += bytes.fromhex("c74638" "00000000")    # mov dword [esi+0x38], 0  (firstsym)
    cave3 += b"\xc3"                               # ret
    d[f(CAVE3):f(CAVE3) + len(cave3)] = cave3
    d[f(SITE3):f(SITE3) + 9] = _call(SITE3, CAVE3) + b"\x90" * 4
    return bytes(d)


def pe_info(data):
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    opt = pe + 24
    return struct.unpack_from("<I", data, opt + 28)[0], struct.unpack_from("<H", data, opt + 70)[0]


def rebase(data, new_base):
    d = bytearray(data)
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    if d[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a PE file")
    opt = pe + 24
    if struct.unpack_from("<H", d, opt)[0] != 0x10B:
        raise ValueError("not PE32")
    old_base = struct.unpack_from("<I", d, opt + 28)[0]
    delta = (new_base - old_base) & 0xFFFFFFFF
    nsec = struct.unpack_from("<H", d, pe + 6)[0]
    optsize = struct.unpack_from("<H", d, pe + 20)[0]
    secs = []
    for i in range(nsec):
        o = opt + optsize + 40 * i
        vsz, va, rsz, raw = struct.unpack_from("<IIII", d, o + 8)
        secs.append((va, max(vsz, rsz), raw, rsz))

    def rva2off(rva):
        for va, size, raw, rsz in secs:
            if va <= rva < va + size:
                if rva - va >= rsz:
                    raise ValueError("relocation outside raw data")
                return raw + rva - va
        raise ValueError(hex(rva))

    reloc_rva, reloc_size = struct.unpack_from("<II", d, opt + 96 + 5 * 8)
    pos = rva2off(reloc_rva)
    end = pos + reloc_size
    while pos < end:
        page, size = struct.unpack_from("<II", d, pos)
        if size == 0:
            break
        for j in range((size - 8) // 2):
            e = struct.unpack_from("<H", d, pos + 8 + 2 * j)[0]
            typ, off = e >> 12, e & 0xFFF
            if typ == 3:  # HIGHLOW
                fo = rva2off(page + off)
                v = struct.unpack_from("<I", d, fo)[0]
                struct.pack_into("<I", d, fo, (v + delta) & 0xFFFFFFFF)
            elif typ != 0:
                raise ValueError(f"unsupported relocation type {typ}")
        pos += size
    struct.pack_into("<I", d, opt + 28, new_base)
    chars = struct.unpack_from("<H", d, opt + 70)[0]
    struct.pack_into("<H", d, opt + 70, chars & ~0x0040)  # clear DYNAMIC_BASE
    struct.pack_into("<I", d, opt + 64, 0)  # checksum
    return bytes(d)


def dat_base(dat):
    """zParserExtender load base in the session that compiled the DAT (gothic_formats.Dat)."""
    bases = set()
    for name, off in EXTERNAL_OFFSETS.items():
        s = dat.by_name.get(name)
        if s is not None and s.address is not None:
            bases.add((s.address - off) & 0xFFFFFFFF)
    if len(bases) != 1:
        raise ValueError(f"cannot tell the zParserExtender address from the DAT: {sorted(map(hex, bases))}")
    return bases.pop()


def image_size(data):
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    return struct.unpack_from("<I", data, pe + 24 + 56)[0]


def retarget(raw, dat, old_base, new_base, size):
    """Move every external stored in the DAT inside [old_base, old_base+size) to new_base.
    raw: the DAT bytes, dat: gothic_formats.Dat of them. Returns (new bytes, count)."""
    from gothic_formats import F_EXTERNAL
    out = bytearray(raw)
    n = 0
    for s in dat.symbols:
        if s.flags & F_EXTERNAL and s.address is not None and old_base <= s.address < old_base + size:
            struct.pack_into("<I", out, s.address_pos, s.address - old_base + new_base)
            n += 1
    return bytes(out), n
