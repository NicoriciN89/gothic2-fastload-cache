"""Safety checks of the fast-load cache: checksums, safe writes, sanity of compiled files, memory check.

  * checksum():        content of the cache files, so damage that keeps size and date is noticed;
  * write_atomic():    a small state file is either the old or the new one, never half of it;
  * safe_rel():        paths read from manifest.json must stay inside the game folder;
  * check_compiled():  the compiled files are whole before the build touches any mod;
  * memory_report():   the scripts in the running game are the cached ones and no index is shifted.
Nothing here writes into the game process.
"""
import ctypes
import hashlib
import os
import struct
from ctypes import wintypes
from pathlib import PureWindowsPath

from gothic_formats import F_EXTERNAL, T_FUNC, T_INST, T_PROTO, Dat


def checksum(path):
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while chunk := f.read(1 << 22):
            h.update(chunk)
    return h.hexdigest()


def write_atomic(path, data):
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def safe_rel(rel):
    """Is rel a plain path inside the game folder (no drive, no root, no "..")?"""
    if not isinstance(rel, str):
        return False
    p = PureWindowsPath(rel)
    return bool(p.parts) and not p.drive and not p.root and ".." not in p.parts and ":" not in rel


# ---------- compiled files ----------

def check_dat(dat):
    """Raise ValueError if a parsed DAT (gothic_formats.Dat) is not whole or points outside itself."""
    n, size = len(dat.symbols), len(dat.code)
    if not n or not size or dat.code_offset + size != len(dat.d):
        raise ValueError("wrong file length")
    if max(struct.unpack_from(f"<{n}I", dat.d, 5)) >= n:
        raise ValueError("damaged symbol index")
    for s in dat.symbols:
        if s.type in (T_FUNC, T_PROTO, T_INST) and not s.flags & F_EXTERNAL and s.address is not None \
                and s.address > size and s.address != 0xFFFFFFFF:
            raise ValueError(f"{s.name}: address outside the bytecode")


def check_ou(data):
    """Raise ValueError if OU.BIN (a BIN_SAFE archive) is cut off: its key table must end at the file end."""
    e = data.find(b"\nEND\n", 0, 4096)
    if not data.startswith(b"ZenGin Archive") or e < 0:
        raise ValueError("not an OU archive")
    pos = struct.unpack_from("<I", data, e + 5 + 8)[0]
    count = struct.unpack_from("<I", data, pos)[0]
    pos += 4
    for _ in range(count):
        pos += 8 + struct.unpack_from("<H", data, pos)[0]
    if pos != len(data):
        raise ValueError("wrong file length")


def check_compiled(paths):
    """None if every compiled file (*.DAT, *.BIN) is whole, else what is wrong."""
    for p in paths:
        try:
            if p.suffix.upper() == ".DAT":
                check_dat(Dat(p))
            else:
                check_ou(p.read_bytes())
        except (OSError, ValueError, IndexError, struct.error) as e:
            return f"{p.name}: {e}"
    return None


# ---------- memory of the running game (read only) ----------

PARSER = 0x00AB40C0      # Gothic2.exe (NotR 2.6): zCParser parser
SYMTAB, STACK = 24, 72   # offsets in it: {symbols, allocated, count}, {code, ptr, end, allocated}
SAMPLE = 64              # every 64th symbol is compared: one inserted symbol shifts all after it


class Memory:
    def __init__(self, pid):
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.OpenProcess.restype = wintypes.HANDLE
        self.k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.LPVOID,
                                               ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        self.h = self.k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
        if not self.h:
            raise OSError("OpenProcess")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.k32.CloseHandle(self.h)

    def read(self, addr, n):
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_size_t()
        if not self.k32.ReadProcessMemory(self.h, addr, buf, n, ctypes.byref(got)) or got.value != n:
            raise OSError(f"read {addr:#x}+{n}")
        return buf.raw


def parser_state(mem):
    """(symbol array, symbol count, code address, code size) of the game's script parser."""
    par = mem.read(PARSER, STACK + 16)
    syms, _alloc, count = struct.unpack_from("<III", par, SYMTAB)
    code, _ptr, end, _size = struct.unpack_from("<4I", par, STACK)
    return syms, count, code, end - code


def memory_ready(pid, symbols, code_size):
    """Have all cached scripts arrived in the game? None if the memory cannot be read."""
    try:
        with Memory(pid) as mem:
            _, count, _, size = parser_state(mem)
            return count >= symbols and size >= code_size
    except OSError:
        return None


class Expected:
    """What memory_report() needs of the cached DAT, without the 300 000 symbols themselves:
    small enough to be kept while the game runs."""

    def __init__(self, dat):
        self.count, self.code = len(dat.symbols), dat.code
        self.names = [(i, dat.symbols[i].name) for i in [*range(0, self.count, SAMPLE), self.count - 1]]


def memory_report(pid, want):
    """Compare the scripts in the game with the cached DAT (Dat or Expected): (shifted, text).
    shifted: names of symbols that are not at their index (the one thing that would break saves)."""
    dat = want if isinstance(want, Expected) else Expected(want)
    with Memory(pid) as mem:
        syms, count, code, size = parser_state(mem)
        if count < dat.count or size < len(dat.code):
            return ["<end>"], f"в памяти меньше скриптов, чем в кэше ({count} символов, {size} байт)"
        ptrs = struct.unpack(f"<{dat.count}I", mem.read(syms, 4 * dat.count))
        shifted = []
        for i, want_name in dat.names:
            ptr, length = struct.unpack("<II", mem.read(ptrs[i] + 8, 8))
            name = mem.read(ptr, length) if ptr and 0 < length < 4096 else b""
            if name.decode("cp1251", "replace").upper() != want_name.upper() and not want_name.startswith("<noname"):
                shifted.append(want_name)
        live = b"".join(mem.read(code + o, min(1 << 20, len(dat.code) - o)) for o in range(0, len(dat.code), 1 << 20))
    diff = 0 if live == dat.code else sum(a != b for a, b in zip(live, dat.code))
    text = f"символов {count} (в кэше {dat.count}), сдвинуто {len(shifted)} из {len(dat.names)} проверенных, "
    return shifted, text + (f"байткод отличается в {diff} байтах из {len(live)} (мод правит скрипты во время игры?)"
                            if diff else f"байткод совпадает ({len(live)} байт)")
