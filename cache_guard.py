#!/usr/bin/env python3
"""Guard for the fast-load cache (build_cache.py): never start the game with a stale or broken cache.

  python cache_guard.py check  GAME_DIR   print every check (exit code 1 on errors)
  python cache_guard.py stamp  GAME_DIR   remember the current state as good (build_cache.py does it)
  python cache_guard.py launch GAME_DIR   check, start the game, watch the DLL address, tag saves
  python cache_guard.py setup [GAME_DIR]  first install (install.bat), in Windows dialogs: asks once, writes
                                          the launcher and a desktop shortcut, compiles, builds, starts the game
                                          (no GAME_DIR: the copy the tools lie in, or a folder picked in a dialog)
                                          (a stale cache is rebuilt on request, see rebuild())

Checks:
  1. the cache was built from the latest compile (GOTHIC.EDITED.DAT unchanged);
  2. if the compile was made in another folder: no mod there is newer than the compile and
     the copy has the same mod files;
  3. Data VDFs, System\\Autorun and the loose scripts in _work\\Data\\Scripts were not changed
     after the build (new/updated mod);
  4. zParserExtender.dll is pinned to the address stored in the DAT, ASLR off; the cache, the DLL
     and the event scripts still have the checksums recorded by the build (cache_safety.py);
  5. SystemPack.ini has CompileDat/CompileOU off;
  6. saves: every save slot is tagged with the cache build it was made with; saves from
     another build or of unknown origin are reported before launch, once for each save.
At launch the real load address of zParserExtender.dll is read from the running process;
if Windows put it elsewhere the game is stopped before the scripts run (it would crash anyway).
Then the scripts in the game's memory are compared with the cache, read only,
and again after every new save and every 10 minutes (Watcher).
Saves are copied to _fastload_saves_backup before the start and after the game (backup_saves()).
A damaged cache is rebuilt like a stale one, usually from a kept compile within seconds.
All of it is written to one log, GAME_DIR\\_fastload_launch.log (fastload_log.py).
"""
import contextlib
import ctypes
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fastload_log import ENDED, LOG, NAME as LAUNCH_LOG, STARTED, duration, error_text, exit_text  # noqa: E402

DIS = "_fastload_disabled"
SAVE_TAGS = "_fastload_saves.json"
MANIFEST_COPY = "manifest.copy.json"  # of a finished build, in case manifest.json gets damaged
CACHE_VDF = "zzz_fastload_cache.vdf"
ZPE = Path("System") / "Autorun" / "zParserExtender.dll"
EDITED = Path("_work") / "Data" / "Scripts" / "_compiled" / "GOTHIC.EDITED.DAT"
SCRIPT_TYPES = (".vdf", ".mod", ".d", ".src", ".dll", ".dat", ".bin")
SAVE_BACKUP = "_fastload_saves_backup"
KEEP_SAVES = 3              # versions of each save slot (about 20 MB each)
BACKUP_FREE = 2 * 2**30     # no save copies when less than this is free on the disk
MEMORY_EVERY = 600          # seconds between the memory checks while the game runs
UNKNOWN = "?"               # origin of a save the player accepted without a known build
IGNORE = {"desktop.ini", "thumbs.db"}
ERR, WARN, OK = "ОШИБКА", "внимание", "ok"
STALE = "УСТАРЕЛ"  # an error that a rebuild fixes (see rebuild())
TITLE = "Gothic II — быстрая загрузка"
SEND_LOG = (f"\n\nНужна помощь? Пришлите файл {LAUNCH_LOG} из папки игры: в нём записано всё, "
            "что делал лаунчер.")


# ---------- helpers ----------

def watched_files(game):
    data, auto = game / "Data", game / "System" / "Autorun"
    files = [p for p in data.rglob("*") if p.suffix.lower() in (".vdf", ".mod")
             and "$templates$" not in str(p).lower()]
    if auto.is_dir():
        files += [p for p in auto.rglob("*") if p.is_file()]
    return sorted(p for p in files if p.name.lower() not in IGNORE
                  and p.suffix.lower() not in (".log", ".ini"))


def file_stamp(p):
    st = p.stat()
    return [st.st_size, int(st.st_mtime)]


def fingerprint(game):
    return {str(p.relative_to(game)): file_stamp(p) for p in watched_files(game)}


def loose_scripts(game):
    """Scripts outside the archives: the game compiles on top of these DATs, so replacing one
    (a manual update of a big mod) makes the cache stale just like a changed archive."""
    root = game / "_work" / "Data" / "Scripts"
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SCRIPT_TYPES
                  and ".EDITED." not in p.name.upper()) if root.is_dir() else []


def loose_stamps(game):
    return {str(p.relative_to(game)): file_stamp(p) for p in loose_scripts(game)}


def cache_id(game):
    """Id of the cache build, from what the cached files mean to the game (gothic_formats.dat_digest):
    two compiles of the same scripts give the same id, so saves are not reported as foreign after
    a rebuild with unchanged mods."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gothic_formats import Vdf, dat_digest, ou_body
    h = hashlib.sha1(b"fastload-id-2")
    v = Vdf(game / "Data" / CACHE_VDF)
    try:
        for name in sorted(v.files):
            data = v.read(name)
            h.update(name.encode() + b"\0")
            if name.endswith(".DAT"):
                dat_digest(data, h)
            elif name.endswith("OU.BIN"):
                h.update(ou_body(data))
            else:
                h.update(data)
    finally:
        v.close()
    return h.hexdigest()[:12]


def tools():
    """Let the other modules of these tools be imported, wherever Python was started from."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)


def read_manifest(p):
    tools()
    from cache_safety import safe_rel
    man = json.loads(p.read_text(encoding="utf-8"))
    bad = [r for r in man["moved"] + man["created"] if not safe_rel(r)]
    if bad:  # undo moves and deletes these files: never outside the game folder
        raise ValueError(f"недопустимый путь {bad[0]!r}")
    return man


def load_manifest(game):
    p = game / DIS / "manifest.json"
    if not p.exists():
        return None
    try:
        return read_manifest(p)
    except (ValueError, KeyError, TypeError) as e:
        try:
            return read_manifest(p.with_name(MANIFEST_COPY))
        except (OSError, ValueError, KeyError, TypeError):
            raise SystemExit(f"Повреждён файл {p}:\n{e}\n\nУбранные моды целы, они лежат в {DIS}. Верните их в "
                             "Data вручную или возьмите новую копию игры.") from None


def write_manifest(game, man, finished=False):
    tools()
    from cache_safety import write_atomic
    data = json.dumps(man, indent=1, ensure_ascii=False).encode("utf-8")
    write_atomic(game / DIS / "manifest.json", data)
    if finished:
        write_atomic(game / DIS / MANIFEST_COPY, data)


def own_files(man):
    """What the build made and the game runs: the cache, the pinned DLL and the event scripts."""
    return [r for r in man["created"] if r not in man["moved"] and
            (Path(r).name == CACHE_VDF or Path(r).parts[:2] == ("System", "Autorun"))]


def damaged(game, man):
    """Files of the cache whose content is not what the build wrote (missing ones are found by date)."""
    tools()
    from cache_safety import checksum
    return [r for r, want in man.get("checksums", {}).items()
            if safe_rel_exists(game, r) and checksum(game / r) != want]


def safe_rel_exists(game, rel):
    from cache_safety import safe_rel
    return safe_rel(rel) and (game / rel).is_file()


def compile_flags_on(game):
    ini = game / "System" / "SystemPack.ini"
    if not ini.exists():
        return []
    txt = ini.read_text(encoding="cp1251", errors="replace")
    return [k for k in ("CompileDat", "CompileOU")
            if re.search(rf"^\s*{k}\s*=\s*(true|1)\b", txt, re.I | re.M)]


def pe_info(path):
    d = Path(path).read_bytes()[:4096]
    pe = int.from_bytes(d[0x3C:0x40], "little")
    opt = pe + 24
    return int.from_bytes(d[opt + 28:opt + 32], "little"), int.from_bytes(d[opt + 70:opt + 72], "little")


# ---------- checks ----------

def check(game, with_saves=True):
    res = []
    add = lambda lvl, msg: res.append((lvl, msg))  # noqa: E731
    man = load_manifest(game)
    if man is None:
        add(STALE, "кэш не собран — запустите build_cache.py")
        return res
    if man.get("incomplete"):
        add(STALE, "прошлая сборка кэша прервалась — выполните build_cache.py --undo и соберите кэш снова")
        return res
    source = Path(man["source"])
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_cache

    # 1. latest compile
    dat = source / EDITED
    if not dat.exists():
        add(STALE, f"нет {dat}")
    elif file_stamp(dat) != man.get("edited"):
        add(STALE, "после сборки кэша скрипты компилировались заново — выполните build_cache.py --undo и соберите кэш снова")
    else:
        add(OK, "кэш собран из последней компиляции")

    # 2. compile made in another folder
    if source != game:
        t = dat.stat().st_mtime if dat.exists() else 0
        newer = [p for p in watched_files(source) if p.stat().st_mtime > t + 2]
        if newer:
            add(STALE, "моды в папке компиляции менялись после неё:\n      "
                + "\n      ".join(str(p.relative_to(source)) for p in newer)
                + "\n      скомпилируйте заново и пересоберите кэш")
        diff = []
        for rel in man["moved"]:
            a, b = game / DIS / rel, source / rel
            if not b.exists():
                diff.append(f"{rel} (нет в {source})")
            elif file_stamp(a) != file_stamp(b):
                diff.append(f"{rel} (отличается)")
        if diff:
            add(STALE, "моды в этой папке не совпадают с теми, из которых собран кэш:\n      " + "\n      ".join(diff))
        elif not newer:
            add(OK, f"моды совпадают с папкой компиляции ({len(man['moved'])} файлов)")

    # 3. unchanged since build
    fp = dict(man.get("fingerprint", {}))
    now = fingerprint(game)
    if "loose" in man:  # a cache built by v1.7.0 or older has none: see adopt()
        fp.update(man["loose"])
        now.update(loose_stamps(game))
    added = sorted(set(now) - set(fp))
    gone = sorted(set(fp) - set(now))
    changed = sorted(k for k in set(now) & set(fp) if now[k] != fp[k])
    # a script-only mod lives in _fastload_disabled: deleting it there is how the player removes it
    gone += [k for k, action in build_cache.undo_plan(game, man).items() if action in ("gone", "remove") and k not in gone]
    if added or gone or changed:
        lines = [f"+ {k}" for k in added] + [f"- {k}" for k in gone] + [f"~ {k}" for k in changed]
        add(STALE, "файлы модов изменились после сборки кэша (новый мод? обновление?):\n      "
            + "\n      ".join(lines) + "\n      выполните build_cache.py --undo, скомпилируйте заново и соберите кэш")
    else:
        add(OK, "файлы модов не менялись после сборки кэша")

    # 4. DLL
    zpe = game / ZPE
    if not zpe.exists():
        add(STALE, r"нет System\Autorun\zParserExtender.dll (её мог убрать антивирус)")
    else:
        base, chars = pe_info(zpe)
        if base != man.get("zpe_base"):
            add(STALE, f"zParserExtender.dll закреплена на {base:#x}, а кэш ждёт {man.get('zpe_base', 0):#x}")
        elif chars & 0x40:
            add(STALE, "у zParserExtender.dll включён ASLR")
        else:
            add(OK, f"zParserExtender.dll закреплена на {base:#x}")
    broken = damaged(game, man)
    if broken:
        add(STALE, "файлы кэша повреждены (содержимое не то, что записала сборка):\n      " + "\n      ".join(broken))
    elif "checksums" in man:
        add(OK, "контрольные суммы файлов кэша совпадают")

    # 5. SystemPack.ini
    on = compile_flags_on(game)
    if on:
        add(ERR, f"в SystemPack.ini включено {', '.join(on)} — должно быть false")
    else:
        add(OK, "CompileDat/CompileOU выключены")

    # 6. saves
    if with_saves:
        cid = man.get("cache_id")
        tags = load_tags(game)
        foreign, unknown, accepted = [], [], []
        for slot, mtime in save_slots(game).items():
            tag = tags.get(slot)
            if tag is not None and tag["mtime"] == mtime and cid and tag.get("accepted") == cid:
                accepted.append(slot)
            elif tag is None or tag["mtime"] != mtime or tag["cache"] == UNKNOWN:
                unknown.append(slot)
            elif tag["cache"] != cid:
                foreign.append(f"{slot} (сборка {tag['cache']})")
        if foreign:
            add(WARN, "сохранения сделаны с ДРУГОЙ сборкой кэша, загружать их рискованно:\n      "
                + "\n      ".join(foreign))
        if unknown:
            add(WARN, "сохранения сделаны без кэша или до него (их происхождение неизвестно):\n      "
                + "\n      ".join(unknown))
        if accepted:
            add(OK, "сохранения не из этой сборки, о которых вы уже знаете: " + ", ".join(accepted))
        if not foreign and not unknown and not accepted:
            add(OK, "все сохранения сделаны с текущей сборкой кэша")
    return res


# ---------- saves ----------

def save_slots(game):
    out = {}
    saves = game / "Saves"
    if saves.is_dir():
        for d in saves.iterdir():
            f = d / "SAVEDAT.SAV"
            if d.is_dir() and d.name.lower() != "current" and f.exists():
                out[d.name] = int(f.stat().st_mtime)
    return out


def load_tags(game):
    try:
        tags = json.loads((game / SAVE_TAGS).read_text(encoding="utf-8"))
        return {k: v for k, v in tags.items() if isinstance(v, dict) and {"cache", "mtime"} <= v.keys()}
    except (OSError, ValueError, AttributeError):  # no tags yet, or damaged: the saves count as unknown
        return {}


def tag_new_saves(game, since, cid):
    from cache_safety import write_atomic
    tags = load_tags(game)
    new = []
    for slot, mtime in save_slots(game).items():
        tag = {"cache": cid, "mtime": mtime}
        if mtime >= since - 1 and tags.get(slot) != tag:
            tags[slot] = tag
            new.append(slot)
    if new:
        write_atomic(game / SAVE_TAGS, json.dumps(tags, indent=1, ensure_ascii=False).encode("utf-8"))
    return new


def accept_saves(game, cid):
    """The player was warned about the saves of another origin and went on: do not ask about the same
    saves again. A warning shown at every start is no longer read, and then a new one is missed."""
    from cache_safety import write_atomic
    tags = load_tags(game)
    for slot, mtime in save_slots(game).items():
        tag = tags.get(slot)
        if tag is None or tag["mtime"] != mtime:
            tag = tags[slot] = {"cache": UNKNOWN, "mtime": mtime}
        if tag["cache"] != cid:
            tag["accepted"] = cid
    write_atomic(game / SAVE_TAGS, json.dumps(tags, indent=1, ensure_ascii=False).encode("utf-8"))


def backup_saves(game):
    """Copy every save slot changed since its last copy to _fastload_saves_backup\\SLOT\\DATE, keep the
    last KEEP_SAVES of each. Only while the game is closed (a save is several files). Never stops the
    launch. Copies of a slot the player deleted stay."""
    root, made = game / SAVE_BACKUP, []
    try:
        for slot, mtime in save_slots(game).items():
            src, home = game / "Saves" / slot, root / slot
            dst = home / time.strftime("%Y-%m-%d_%H%M%S", time.localtime(mtime))
            if dst.exists():
                continue
            if shutil.disk_usage(game).free < BACKUP_FREE:
                LOG.note("сохранения не скопированы: на диске мало места")
                break
            tmp = root / "tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(src, tmp)
            home.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, dst)  # complete or not there at all
            made.append(slot)
            for old in sorted((d for d in home.iterdir() if re.fullmatch(r"\d{4}-\d\d-\d\d_\d{6}", d.name)
                               and d != dst), reverse=True)[KEEP_SAVES - 1:]:
                shutil.rmtree(old, ignore_errors=True)
    except OSError as e:
        LOG.note(f"сохранения скопированы не все: {e}")
    if made:
        LOG.note(f"копии сохранений ({SAVE_BACKUP}): " + ", ".join(made))
    return made


def stamp(game):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gothic_formats import Dat, Vdf
    import zpe_patch
    man = load_manifest(game)
    if man is None:
        sys.exit("кэш не собран")
    source = Path(man["source"])
    man["fingerprint"] = fingerprint(game)
    man["loose"] = loose_stamps(game)
    man["edited"] = file_stamp(source / EDITED)
    v = Vdf(game / "Data" / CACHE_VDF)  # the cached DAT (zParserExtender addresses retargeted)
    man["zpe_base"] = zpe_patch.dat_base(Dat(v.read("_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT")))
    v.close()
    man["cache_id"] = cache_id(game)
    add_checksums(game, man)
    print(f"записано: {len(man['fingerprint'])} файлов, адрес DLL {man['zpe_base']:#x}, сборка кэша {man['cache_id']}")


def add_checksums(game, man):
    from cache_safety import checksum
    man["checksums"] = {r: checksum(game / r) for r in own_files(man)}
    write_manifest(game, man, finished=True)


def adopt(game, man):
    """A cache built by an older version lacks something the checks need: checksums (v1.5.0) or the
    dates of the loose scripts (v1.7.0). Check its content the long way once and record them.
    Returns what is wrong with the cache, or None."""
    import build_cache
    if "loose" not in man:
        known = build_cache.compiled_ids(game) if Path(man["source"]) == game else set()
        if known and build_cache.scripts_id(game, man) not in known:
            return "скрипты игры изменились после сборки кэша (файлы в _work\\Data\\Scripts?)"
        man["loose"] = loose_stamps(game)
        if "checksums" in man:
            write_manifest(game, man, finished=True)
    if "checksums" in man:
        return None
    import zpe_patch
    try:
        if cache_id(game) != man.get("cache_id"):
            return "файл кэша повреждён: содержимое не то, что записала сборка"
        with contextlib.suppress(SystemExit):  # the original DLL is not at hand: nothing to compare with
            dll = zpe_patch.rebase(zpe_patch.fix(build_cache.original_zpe(game)), man["zpe_base"])
            if (game / ZPE).read_bytes() != dll:
                return "zParserExtender.dll не та, что записала сборка"
    except (ValueError, IndexError, KeyError, struct.error) as e:
        return f"файл кэша повреждён: {e}"
    add_checksums(game, man)
    return None


# ---------- launch ----------

class MODULEINFO(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("size", wintypes.DWORD), ("entry", ctypes.c_void_p)]


def modules(pid):
    """[(name, base, size)] of every module loaded in process pid, or None if not readable yet."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    psapi.EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE),
                                           wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    psapi.GetModuleBaseNameW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    psapi.GetModuleInformation.argtypes = [wintypes.HANDLE, wintypes.HMODULE, ctypes.POINTER(MODULEINFO),
                                           wintypes.DWORD]
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
    if not h:
        return None
    try:
        arr = (wintypes.HMODULE * 1024)()
        need = wintypes.DWORD()
        if not psapi.EnumProcessModulesEx(h, arr, ctypes.sizeof(arr), ctypes.byref(need), 3):
            return None
        out = []
        buf = ctypes.create_unicode_buffer(260)
        for i in range(min(need.value // ctypes.sizeof(wintypes.HMODULE), 1024)):
            psapi.GetModuleBaseNameW(h, arr[i], buf, 260)
            mi = MODULEINFO()
            psapi.GetModuleInformation(h, arr[i], ctypes.byref(mi), ctypes.sizeof(mi))
            out.append((buf.value, mi.base or 0, mi.size))
        return out
    finally:
        k32.CloseHandle(h)


def module_base(pid, name):
    for n, base, _ in modules(pid) or []:
        if n.lower() == name.lower():
            return base
    return None


def image_size(path):
    d = Path(path).read_bytes()[:4096]
    opt = int.from_bytes(d[0x3C:0x40], "little") + 24
    return int.from_bytes(d[opt + 56:opt + 60], "little")


def msg(text, ask=False, log=None):
    """Show a window (or print in a console); the answer when ask. The window goes to the log too:
    log is a short form of a text whose details are there already."""
    LOG.note("окно: " + (log or text.replace(SEND_LOG, "")))
    if not sys.stdout or not sys.stdout.isatty():
        flags = (0x4 | 0x30) if ask else 0x40
        yes = ctypes.windll.user32.MessageBoxW(None, text, TITLE, flags | 0x10000) == 6
    else:
        print(text)
        yes = input("Продолжить? [y/N] ").strip().lower() in ("y", "д", "yes", "да") if ask else True
    if ask:
        LOG.note(f"ответ игрока: {'да' if yes else 'нет'}")
    return yes


# ---------- automatic rebuild ----------

COMPILE_KEYS = ("CompileDat", "CompileOU")
EDITED_ALL = [Path("_work") / "Data" / "Scripts" / "_compiled" / n
              for n in ("GOTHIC.EDITED.DAT", "PARTICLEFX.EDITED.DAT", "VISUALFX.EDITED.DAT")] + \
             [Path("_work") / "Data" / "Scripts" / "Content" / "Cutscene" / "OU.EDITED.BIN"]
COMPILE_TIMEOUT = 60 * 60   # seconds
SETTLE = 15                 # the compiled files must stay unchanged this long before the game is closed


def set_compile_flags(game, on):
    """Switch CompileDat/CompileOU in SystemPack.ini (the game must be closed: Union rewrites the
    file on exit). A missing key is added to [ZPARSE_EXTENDER] (Union writes both keys there on its
    first exit, so this only matters for a game that never ran). False if there is no ini at all."""
    ini = game / "System" / "SystemPack.ini"
    if not ini.exists():
        return False
    raw = ini.read_bytes()
    val = b"true" if on else b"false"
    for k in COMPILE_KEYS:
        raw, n = re.subn(rb"(?im)^([ \t]*" + k.encode() + rb"[ \t]*=[ \t]*)\w+", lambda m: m.group(1) + val, raw)
        if n == 0:
            line = k.encode() + b" = " + val + b"\r\n"
            m = re.search(rb"(?im)^[ \t]*\[ZPARSE_EXTENDER\][^\n]*\n", raw)
            if m:
                raw = raw[:m.end()] + line + raw[m.end():]
            else:
                raw = raw.rstrip(b"\r\n") + b"\r\n\r\n[ZPARSE_EXTENDER]\r\n" + line
    ini.write_bytes(raw)
    return True


def game_running():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Gothic2.exe", "/NH"], capture_output=True,
                         text=True, errors="replace", creationflags=0x08000000).stdout
    return "gothic2.exe" in out.lower()


def wait_compile(game, proc, started):
    """Wait until the compile has written every *.EDITED.* file and they stopped changing.
    True when they are all newer than `started`."""
    files = [game / p for p in EDITED_ALL]
    last, since = None, 0.0
    while time.time() - started < COMPILE_TIMEOUT:
        st = [(f.stat().st_mtime, f.stat().st_size) if f.exists() else None for f in files]
        done = all(x and x[0] > started for x in st)
        if proc.poll() is not None:
            return done
        if done:
            if st != last:
                last, since = st, time.time()
            elif time.time() - since >= SETTLE:
                return True
        time.sleep(1)
    return False


def compile_scripts(game):
    """Start the game once with CompileDat/CompileOU on and close it when the files are written."""
    if not set_compile_flags(game, True):
        raise SystemExit("не удалось включить CompileDat/CompileOU")
    print("  компиляция...")
    started = time.time()
    proc = subprocess.Popen([str(game / "System" / "Gothic2.exe")], cwd=str(game / "System"))
    try:
        ok = wait_compile(game, proc, started)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        set_compile_flags(game, False)
    print(f"  компиляция {'готова' if ok else 'НЕ завершилась'} за {int(time.time() - started)} с")
    if not ok:
        for f in EDITED_ALL:
            p = game / f
            print(f"    {f.name}:", "записан" if p.exists() and p.stat().st_mtime > started else "НЕ записан")
        game_end(game, proc.returncode, started)
        raise SystemExit("компиляция не завершилась: игра закрылась раньше, или прошло больше "
                         f"{COMPILE_TIMEOUT // 60} минут")
    from cache_safety import check_compiled
    bad = check_compiled([game / p for p in EDITED_ALL])
    if bad:  # the game crashed or the disk filled up while it was writing
        raise SystemExit(f"игра записала скомпилированный файл не полностью ({bad})")


def short_reason(r, limit=12):
    """Drop the manual instructions from a check message and cap long file lists."""
    r = re.split(r"\s+—\s+выполните|\n\s+(?:выполните|скомпилируйте)", r)[0]
    lines = r.split("\n")
    return "\n".join(lines[:limit] + ([f"      … и ещё {len(lines) - limit}"] if len(lines) > limit else []))


def remember_compile(game, man):
    """Keep the compile a good cache was built from, if it is not kept yet: adding a texture mod, or
    trying a script mod and removing it again, then needs no new compile. Never stops the launch."""
    try:
        import build_cache
        from cache_safety import check_compiled
        if Path(man["source"]) == game and not build_cache.compiled_ids(game) \
                and not check_compiled([game / p for p in EDITED_ALL]):
            build_cache.keep_compiled(game, build_cache.scripts_id(game, man))
    except Exception:  # noqa: BLE001 (disk full, unreadable file...: only a later rebuild gets slower)
        pass


def rebuild(game, reasons, confirmed=False):
    """Rebuild the cache; the scripts are compiled again in this folder (CompileDat/CompileOU) only if
    no kept compile fits them (build_cache.scripts_id), and only then the player is asked first.
    True when the cache is ready. On failure the folder is left as a normal (uncached) game.
    confirmed: the player already agreed (first install), do not ask again."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_cache
    sid = build_cache.scripts_id(game, load_manifest(game))
    ready = build_cache.has_compiled(game, sid)
    LOG.note(f"решение: пересобрать кэш; набор скриптов {sid}: "
             + ("уже компилировался, компиляция не нужна" if ready else "новый, нужна компиляция (10–15 минут)"))
    if not ready and not confirmed and not msg("Кэш нужно пересобрать:\n\n• " + "\n\n• ".join(map(short_reason, reasons)) +
               "\n\nПересобрать автоматически?\n\nИгра один раз запустится обычным способом и скомпилирует "
               "скрипты: 10–15 минут, на экране будет заставка загрузки. Ничего не нажимайте. Когда "
               "компиляция закончится, лаунчер сам закроет игру, соберёт кэш и запустит её уже быстро.",
               ask=True, log="вопрос, пересобрать ли кэш (с компиляцией)"):
        return False
    if game_running():
        msg("Сначала закройте игру (Gothic2.exe), потом запустите лаунчер ещё раз.")
        return False
    if not set_compile_flags(game, False):
        msg(r"Нет System\SystemPack.ini — это не игра с Union, или её ни разу не запускали. "
            "Запустите её один раз обычным способом.")
        return False
    bat = game / build_cache.LAUNCHER
    bat_bytes = bat.read_bytes() if bat.exists() else None
    started = time.time()
    with contextlib.redirect_stdout(LOG):
        fail = None
        try:
            if load_manifest(game) is not None:
                build_cache.undo(game)
            if bat_bytes is not None:
                bat.write_bytes(bat_bytes)  # keep the launcher, so a failed rebuild can be retried
            if ready:
                print(f"  скрипты не менялись или такой набор уже компилировался ({sid}): без компиляции")
                build_cache.use_compiled(game, sid)
            else:
                compile_scripts(game)
                if build_cache.scripts_id(game) != sid:
                    raise SystemExit("файлы модов изменились во время компиляции — запустите лаунчер ещё раз")
                try:
                    build_cache.keep_compiled(game, sid)
                except OSError as e:
                    print("  компиляция не сохранена на будущее:", e)
            build_cache.build(game, game)
        except SystemExit as e:
            fail = str(e.code if e.code is not None else e)
        except Exception:
            fail = error_text()
        state = "Копия осталась обычной игрой без кэша (скрипты компилируются при каждом запуске)."
        if fail:
            print("  ОШИБКА:", fail)
            if load_manifest(game) is not None:  # the build stopped half way: put everything back
                try:
                    build_cache.undo(game)
                    if bat_bytes is not None:
                        bat.write_bytes(bat_bytes)
                except BaseException as e:  # noqa: BLE001 (sys.exit inside undo)
                    print("  откат не удался:", e)
                    state = ("Откат тоже не удался: закройте игру и запустите лаунчер ещё раз, "
                             "он предложит пересборку и сначала всё вернёт.")
    if fail:
        msg(f"Пересборка не удалась:\n\n{fail.strip()[-600:]}\n\n{state}{SEND_LOG}", log=f"пересборка не удалась. {state}")
        return False
    LOG.note(f"кэш пересобран за {duration(time.time() - started)}")
    return True


def launch(game, rebuilt=False, confirmed=False):
    res = check(game)
    errs = [m for lvl, m in res if lvl == ERR]
    stale = [m for lvl, m in res if lvl == STALE]
    warns = [m for lvl, m in res if lvl == WARN]
    if not errs and not stale:
        bad = adopt(game, load_manifest(game))
        stale = [bad] if bad else []
    log_state(game, res, stale)
    if errs or (stale and rebuilt):
        msg("Кэш нельзя использовать:\n\n• " + "\n\n• ".join(stale + errs) + f"\n\nИгра не запущена.{SEND_LOG}",
            log="кэш нельзя использовать, игра не запущена")
        return 1
    if stale:
        return launch(game, rebuilt=True) if rebuild(game, stale, confirmed) else 1
    man = load_manifest(game)
    if warns:
        if not msg("• " + "\n\n• ".join(warns) + "\n\nВсё равно запустить игру?\n\nЕсли да, об этих же "
                   "сохранениях лаунчер больше не спросит.", ask=True,
                   log="вопрос, запустить ли игру несмотря на предупреждения"):
            return 1
        with contextlib.suppress(OSError):
            accept_saves(game, man.get("cache_id"))
    backup_saves(game)
    remember_compile(game, man)
    want = man["zpe_base"]
    started = time.time()
    proc = subprocess.Popen([str(game / "System" / "Gothic2.exe")], cwd=str(game / "System"))
    LOG.note(STARTED)
    base = None
    while proc.poll() is None and time.time() - started < 180:
        base = module_base(proc.pid, "zParserExtender.dll")
        if base is not None:
            break
        time.sleep(0.1)
    if base is not None and base != want:
        mods = modules(proc.pid) or []
        proc.kill()
        LOG.note(f"zParserExtender.dll загрузилась на {base:#x}, а нужно {want:#x}. Модули игры:\n"
                 + "\n".join(f"{b:#010x}-{b + s:#010x} {n}" for n, b, s in sorted(mods, key=lambda m: m[1])))
        LOG.note(f"игра остановлена лаунчером{ENDED}{duration(time.time() - started)}")
        end = want + image_size(game / ZPE)
        busy = [f"{n} ({b:#x}-{b + s:#x})" for n, b, s in mods
                if b < end and want < b + s and n.lower() != "zparserextender.dll"]
        msg(f"zParserExtender.dll загрузилась по адресу {base:#x} вместо {want:#x}: место в памяти было "
            f"занято{(': ' + ', '.join(busy)) if busy else ''}. Игра остановлена до загрузки скриптов, "
            f"иначе она бы вылетела. Попробуйте ещё раз.{SEND_LOG}")
        return 1
    if base is None and proc.poll() is None:
        msg("Не удалось увидеть zParserExtender.dll в процессе игры за 3 минуты — адрес не проверен.")
    memory = Watcher(proc)
    if base is not None:
        LOG.note(f"zParserExtender.dll на своём адресе {base:#x}")
        memory.start(game)

    def tag():
        # checked first: a save made with shifted scripts must not pass for a good one later
        fresh = {s: t for s, t in save_slots(game).items() if t >= started - 1}
        memory.check(force=fresh != tag.seen)
        tag.seen = fresh
        new = tag_new_saves(game, started, str(man.get("cache_id")) + ("-сдвиг" if memory.shifted else ""))
        if new:
            LOG.note("новые сохранения: " + ", ".join(new))
    tag.seen = {}
    while proc.poll() is None:
        tag()  # while the game runs: a power cut or a killed launcher must not leave saves unknown
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=20)
    tag()
    memory.summary()
    game_end(game, proc.poll(), started)
    backup_saves(game)
    return 0


def log_state(game, res, stale):
    """The state of this copy before the start: the build, the mods and what the checks found."""
    with contextlib.suppress(Exception):  # only a log: never stops the launch
        man = load_manifest(game)
        if man is None:
            LOG.note("кэш: не собран")
        elif "cache_id" not in man:
            LOG.note("кэш: сборка не закончена")
        else:
            LOG.note(f"кэш: сборка {man['cache_id']}, компиляция от "
                     + time.strftime("%Y-%m-%d %H:%M", time.localtime(man["edited"][1]))
                     + ("" if Path(man["source"]) == game else f" из папки {man['source']}"))
        import build_cache
        LOG.mods([(rel, *file_stamp(p)) for rel, p in build_cache.mod_files(game, man).items()])
        LOG.note(f"сохранений: {len(save_slots(game))}, свободно на диске {shutil.disk_usage(game).free / 2**30:.0f} ГБ")
        found = [f"[{lvl}] {short_reason(m, 60)}" for lvl, m in res if lvl != OK]
        found += [f"[{STALE}] {m}" for m in stale if m not in [x for _, x in res]]
        LOG.note("проверки: " + ("\n".join(["найдено", *found]) if found else "всё в порядке"))


RENDERER_LOG = Path("System") / "Log.txt"  # GD3D11, if the player has it


def game_end(game, code, started):
    """How the game ended. After a bad end also the errors in the renderer's log, if it has any."""
    LOG.note(f"игра {exit_text(code or 0)}{ENDED}{duration(time.time() - started)}")
    if code:
        with contextlib.suppress(OSError):
            p = game / RENDERER_LOG
            if p.stat().st_mtime >= started:
                tail = p.read_bytes().decode("utf-8", "replace").splitlines()[-200:]
                # without what it writes in a healthy game, the list of the loaded DLLs and the user name
                tail = [x[:300] for x in tail
                        if x.strip() and not re.match(r"Info:|Warning:|STACK:.*(SymType|SymInit|UserNam)", x)]
                if tail:
                    LOG.note(f"последние ошибки в {RENDERER_LOG}:\n" + "\n".join(tail[-10:]))


class Watcher:
    """Compares the scripts in the running game with the cache (read only): when they have arrived,
    after every new save and every MEMORY_EVERY seconds. The log gets the first result, any change and
    a summary; the player is told only about a real shift, once. Never stops or disturbs the game."""

    def __init__(self, proc):
        self.proc, self.want, self.state = proc, None, None
        self.shifted, self.count, self.last = False, 0, 0.0

    def start(self, game, limit=600):
        """Wait until the cached scripts are in the game and compare them for the first time."""
        from cache_safety import Expected, memory_ready
        from gothic_formats import Dat, Vdf
        text = "не проверена: скрипты не появились в памяти"
        try:
            with Vdf(game / "Data" / CACHE_VDF) as v:
                want = Expected(Dat(v.read("_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT")))
            end = time.time() + limit
            while self.proc.poll() is None and time.time() < end:
                if memory_ready(self.proc.pid, want.count, len(want.code)):
                    self.want, text = want, None
                    break
                time.sleep(2)
        except Exception as e:  # noqa: BLE001 (a failed check must not disturb the game)
            text = f"не проверена: {e}"
        if text:
            LOG.note(f"память игры: {text}")
        else:
            self.check(force=True)

    def check(self, force=False):
        if self.want is None or self.proc.poll() is not None or (not force and time.time() - self.last < MEMORY_EVERY):
            return
        from cache_safety import memory_report
        self.last = time.time()
        try:
            shifted, text = memory_report(self.proc.pid, self.want)
        except Exception as e:  # noqa: BLE001 (the game is closing, or the memory is not readable)
            if self.state is None and self.proc.poll() is None:
                self.state = "unread"
                LOG.note(f"память игры: не проверена: {e}")
            return
        self.count += 1
        state = (bool(shifted), "байткод совпадает" in text)
        if state != self.state:  # self-changing scripts of a mod are written down once, not every time
            self.state = state
            LOG.note(f"память игры: {text}")
        if shifted and not self.shifted:
            self.shifted = True
            threading.Thread(target=msg, daemon=True, args=(
                "Скрипты в памяти игры не совпадают с кэшем: сдвинуты номера символов.\n\nНЕ СОХРАНЯЙТЕСЬ и закройте "
                f"игру. Прежние сохранения лежат в {SAVE_BACKUP}. Удалите папку _fastload_compiled и соберите кэш "
                f"заново (--undo, затем install.bat).{SEND_LOG}",)).start()

    def summary(self):
        if self.count > 1:
            LOG.note(f"память за игру проверена {self.count} раз(а): " + ("БЫЛ СДВИГ" if self.shifted else "сдвигов не было"))


def is_game(p):
    return (p / "System" / "Gothic2.exe").is_file() and (p / "Data").is_dir()


def tools_game():
    """The game folder the tools were unpacked into (the tools folder itself or up to 3 levels above it)."""
    here = Path(__file__).resolve().parent
    for p in [here, *list(here.parents)[:3]]:
        if is_game(p):
            return p
    return None


SHORTCUT = "Gothic II — быстрая загрузка.lnk"


def powershell(script, **env):
    """Run a PowerShell snippet (values passed through FL_* environment variables, so no quoting)."""
    e = dict(os.environ, **{f"FL_{k}": str(v) for k, v in env.items()})
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script],
                       capture_output=True, env=e, creationflags=0x08000000)
    return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else None


def ask_folder():
    """Windows folder picker; None when cancelled."""
    out = powershell("Add-Type -AssemblyName System.Windows.Forms;"
                     "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
                     "$d.Description=$env:FL_TEXT;"
                     "if($d.ShowDialog() -eq 'OK'){$d.SelectedPath}",
                     TEXT="Выберите папку КОПИИ игры (в ней лежат System и Data)")
    return Path(out) if out else None


def make_shortcut(game):
    """Desktop shortcut that starts the launcher without a console, with the game's icon.
    Returns its path, or None when it could not be made (the .bat in the game folder still works)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_cache
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if pyw.exists():
        target, args = pyw, f'"{Path(__file__).resolve()}" launch "{game}"'
    else:
        target, args = game / build_cache.LAUNCHER, ""
    # WScript.Shell saves only names in the system ANSI code page: save under an ASCII name, rename here
    out = powershell("$d=[Environment]::GetFolderPath('Desktop');$p=Join-Path $d 'gothic2_fastload_tmp.lnk';"
                     "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($p);"
                     "$s.TargetPath=$env:FL_TARGET;$s.Arguments=$env:FL_ARGS;"
                     "$s.WorkingDirectory=$env:FL_DIR;$s.IconLocation=$env:FL_ICON+',0';"
                     "$s.Description=$env:FL_DESC;$s.Save();$d",
                     TARGET=target, ARGS=args, DIR=game, ICON=game / "System" / "Gothic2.exe",
                     DESC="Gothic II: запуск с кэшем скриптов")
    if not out or not (Path(out) / "gothic2_fastload_tmp.lnk").exists():
        return None
    lnk = Path(out) / SHORTCUT
    os.replace(Path(out) / "gothic2_fastload_tmp.lnk", lnk)
    return lnk


def to_windows():
    """Started from install.bat's console: go on in pythonw (only Windows dialogs, the console closes).
    True when the work was handed over."""
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not sys.stdout or not sys.stdout.isatty() or not pyw.exists() or os.environ.get("FL_CONSOLE"):
        return False
    subprocess.Popen([str(pyw), str(Path(__file__).resolve()), *sys.argv[1:]],
                     creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    return True


def install(game=None):
    """install.bat: install the cache into the game copy the tools were unpacked into (or a folder
    dropped onto install.bat, or one picked in a dialog). Making the copy is up to the player."""
    if game_running():
        msg("Игра запущена (Gothic2.exe) — закройте её и запустите install.bat снова.")
        return 1
    game = game or tools_game() or ask_folder()
    if game is None:
        return 1
    return setup(game.resolve())


def setup(game):
    """First install: check the folder, ask once, write the launcher and the desktop shortcut,
    then compile and build the cache right away (no second question) and start the game."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_cache
    if not is_game(game):
        msg(f"{game}\n\nЭто не папка Gothic II: Ночь Ворона (нет System\\Gothic2.exe или Data).\n\n"
            "Распакуйте архив в папку КОПИИ игры и запустите install.bat оттуда.")
        return 1
    LOG.start(game, "установка (install.bat)")
    if not (game / "System" / "SystemPack.ini").exists():
        msg("Нет System\\SystemPack.ini: не установлен Union, или игру ни разу не запускали.\n\n"
            "Запустите её один раз обычным способом, закройте и запустите install.bat снова.")
        return 1
    fresh = load_manifest(game) is None
    if fresh:
        warn = ("ВНИМАНИЕ: папка лежит в библиотеке Steam — похоже, это ОСНОВНАЯ игра, а не копия!\n\n"
                if "steamapps" in (x.lower() for x in game.parts) else "")
        if not msg(f"{warn}Установить быструю загрузку в эту папку?\n\n{game}\n\n"
                   "Это должна быть КОПИЯ игры. Основную игру и её сохранения сюда не используйте.\n\n"
                   "Игра один раз запустится обычным способом и скомпилирует скрипты: 10–15 минут, "
                   "на экране заставка загрузки. Ничего не нажимайте (если Union покажет окно "
                   "«Please restart the game» — просто OK). Потом игра сама закроется и запустится "
                   "уже быстро.\n\n"
                   f"На рабочем столе появится ярлык «{SHORTCUT[:-4]}» — дальше запускайте игру им.",
                   ask=True, log="вопрос, установить ли быструю загрузку в эту папку" + (" (папка Steam!)" if warn else "")):
            return 1
    lock = single_instance(game)
    if lock is None:
        msg("Лаунчер уже работает: идёт игра или пересборка кэша. Дождитесь, пока он закончит.")
        return 1
    LOG.trim()
    LOG.note(LOG.before)
    build_cache.write_launcher(game)
    if make_shortcut(game) is None:
        msg(f"Ярлык на рабочем столе создать не удалось. Запускайте игру через {build_cache.LAUNCHER} "
            "в папке копии.")
    return launch(game, confirmed=fresh)


def single_instance(game):
    """Lock held for the life of this process (Windows drops it when the process ends).
    Returns the open lock file, or None when another launcher holds it."""
    import msvcrt
    f = open(game / "_fastload_launch.lock", "a+")
    f.seek(0)
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        return None
    return f


def guarded(run, what):
    """Exit code of run(). The launcher has no console: an error is shown in a window and logged."""
    try:
        return run()
    except SystemExit as e:
        if not isinstance(e.code, str):
            return e.code or 0
        msg(e.code + SEND_LOG)
    except Exception:  # noqa: BLE001
        text = error_text()
        LOG.note(text)
        msg(f"{what} из-за ошибки:\n\n{text}{SEND_LOG}", log=f"{what} из-за ошибки")
    return 1


def run_launcher(game):
    LOG.start(game, "запуск")
    lock = single_instance(game)
    if lock is None:
        msg("Лаунчер уже работает: идёт игра или пересборка кэша. Дождитесь, пока он закончит.")
        return 1
    LOG.trim()
    LOG.note(LOG.before)
    return launch(game)


def main():
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1:2] == ["setup"] and len(sys.argv) <= 3:
        if to_windows():
            sys.exit(0)
        game = Path(sys.argv[2].strip('"')) if len(sys.argv) == 3 else None
        sys.exit(guarded(lambda: install(game), "Установка остановилась"))
    if len(sys.argv) < 3 or sys.argv[1] not in ("check", "stamp", "launch"):
        sys.exit(__doc__)
    game = Path(sys.argv[2]).resolve()
    if sys.argv[1] == "stamp":
        stamp(game)
    elif sys.argv[1] == "launch":
        sys.exit(guarded(lambda: run_launcher(game), "Лаунчер остановился"))
    else:
        res = check(game)
        for lvl, m in res:
            print(f"[{lvl}] {m}")
        sys.exit(1 if any(lvl in (ERR, STALE) for lvl, _ in res) else 0)


if __name__ == "__main__":
    main()
