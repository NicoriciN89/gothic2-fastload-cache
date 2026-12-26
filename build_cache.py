#!/usr/bin/env python3
"""Fast load for Gothic II + Union mods: turn a game folder into a "precompiled" build.

  python build_cache.py GAME_DIR                    build (compile was done in GAME_DIR)
  python build_cache.py GAME_DIR --source OTHER_DIR build from a compile made in another folder
  python build_cache.py GAME_DIR --undo             put everything back

Before building, compile once with CompileDat/CompileOU = true (see README.md).
What the build does:
  1. Game/PFX/VFX autorun scripts (.d/.src) are taken out of every VDF in Data and out of
     System\\Autorun (Menu/Music scripts stay), otherwise Union compiles them again.
  2. Data\\zzz_fastload_cache.vdf gets GOTHIC/PARTICLEFX/VISUALFX.DAT and OU.BIN from the
     *.EDITED.* files, with broken hook chains repaired (X_OLD calling itself).
  3. System\\Autorun\\zParserExtender.dll: the player's own zParserExtender, patched and pinned
     to zpe_patch.PIN_BASE; its externals in the cached DAT are moved to that address too.
  4. System\\Autorun\\FASTLOAD_EV_NN_<source>.D re-declare every `func event` handler, one file
     per original source file; FASTLOAD_EVENTS.D holds the external rebind helper.
  5. Start_Gothic_fastload.bat in GAME_DIR: starts the game through cache_guard.py.
Everything moved away is kept in GAME_DIR\\_fastload_disabled with manifest.json.

Mods updated or deleted by the player after the build stay updated or deleted on --undo; the
version the cache was built from goes to GAME_DIR\\_fastload_replaced (see undo_plan()).
Compiled scripts are kept in GAME_DIR\\_fastload_compiled, one folder per set of scripts
(scripts_id()), so the launcher compiles again only when the scripts really changed.
"""
import contextlib
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cache_guard  # noqa: E402
import cache_safety  # noqa: E402
import zpe_patch  # noqa: E402
from fastload_log import LOG, Tee, error_text  # noqa: E402
from gothic_formats import ENC, OP_CALL, T_FUNC, F_EXTERNAL, Dat, Vdf, dos_time, pack_tree  # noqa: E402

KEEP_PARSERS = {"MENU", "MUSIC", "SFX", "CAMERA", "FIGHT"}
SKIP_VDF = {"UNION.VDF"}
CACHE_VDF = cache_guard.CACHE_VDF
EVENTS_FILE = "FASTLOAD_EVENTS.D"   # rebind helper
EVENTS_PREFIX = "FASTLOAD_EV_"      # FASTLOAD_EV_NN_<source>.D: event handlers, one file per source
LAUNCHER = "Start_Gothic_fastload.bat"
EDITED = {
    "_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT": "_work/Data/Scripts/_compiled/GOTHIC.EDITED.DAT",
    "_WORK/DATA/SCRIPTS/_COMPILED/PARTICLEFX.DAT": "_work/Data/Scripts/_compiled/PARTICLEFX.EDITED.DAT",
    "_WORK/DATA/SCRIPTS/_COMPILED/VISUALFX.DAT": "_work/Data/Scripts/_compiled/VISUALFX.EDITED.DAT",
    "_WORK/DATA/SCRIPTS/CONTENT/CUTSCENE/OU.BIN": "_work/Data/Scripts/Content/Cutscene/OU.EDITED.BIN",
}
REPLACED = "_fastload_replaced"     # old versions of mods the player updated or deleted
COMPILED = "_fastload_compiled"     # compiled scripts by scripts_id()
SUMS = "checksums.json"             # in each folder of COMPILED
KEEP_COMPILED = 3                   # about 60 MB each
# archive folders that cannot change the compiled scripts; everything else counts as a script change
NOT_SCRIPTS = tuple(f"_WORK/DATA/{d}/" for d in ("ANIMS", "MESHES", "MUSIC", "SOUND", "TEXTURES", "VIDEO", "WORLDS"))
META_RE = re.compile(r"META\s*\{[^}]*?Parser\s*=\s*(\w+)", re.I | re.S)


def parser_of(name, data):
    if name.upper().endswith(".SRC"):
        return "GAME"
    m = META_RE.search(data[:4000].decode(ENC, "replace"))
    return m.group(1).upper() if m else "GAME"


def is_strip(vdf, name):
    up = name.upper()
    if not up.startswith("SYSTEM/AUTORUN/") or not up.endswith((".D", ".SRC")):
        return False  # decided by the name: only scripts are read from the (many GB of) archives
    return parser_of(name, vdf.read(name)) not in KEEP_PARSERS


def strip_comments(text):
    return re.sub(r'"[^"\n]*"|//[^\n]*|/\*.*?\*/', lambda m: m[0] if m[0][0] == '"' else "" if m[0][1] == "/" else " ",
                  text, flags=re.S)


def func_block(text, header_re):
    m = re.search(header_re, text, re.I)
    if not m:
        return None
    i = text.index("{", m.end() - 1 if text[m.end() - 1] == "{" else m.end())
    depth = 0
    for t in re.finditer(r'"[^"\n]*"|[{}]', text[i:]):  # braces inside strings do not count
        if t[0] == "{":
            depth += 1
        elif t[0] == "}":
            depth -= 1
            if depth == 0:
                k = text.find(";", i + t.start())
                return text[m.start():k + 1]
    raise ValueError("unbalanced braces for " + header_re)


def collect_events(sources):
    out = []
    for label, text in sources:
        clean = strip_comments(text)
        for m in re.finditer(r"func\s+(?:void\s+)?event\s+(\w+)\s*\(", clean, re.I):
            block = func_block(clean[m.start():], r"func\s+(?:void\s+)?event\s+\w+\s*\(\s*\)\s*\{?")
            out.append((label, m.group(1), block))
    return out


def rebind_func(dat):
    """A never-called function that mentions every zParserExtender external stored in the DAT."""
    sigs = {}
    for line in (HERE / "zpe_sigs.txt").read_text().splitlines():
        m = re.search(r"BEGIN(?:_EX)?\(\s*\"?(\w+)\"?\s*(?:,\s*\w+\s*)?\)\s*(.*)", line)
        if m:
            sigs[m.group(1).upper()] = [x.strip() for x in m.group(2).split(",") if x.strip()]
    arg = {"INT": "0", "STR": '""', "INST": "hero", "FLT": "f"}
    body = []
    for s in dat.symbols:
        if s.flags & F_EXTERNAL and s.type == T_FUNC and s.name in sigs:
            params = sigs[s.name][1:]
            if all(p in arg for p in params):
                body.append(f"\t{s.name}({', '.join(arg[p] for p in params)});")
    return ["// Never called: makes zParserExtender rebind its externals stored in the cached DAT.",
            "func void FASTLOAD_REBIND_EXTERNALS() {", "\tvar float f;"] + body + ["};", ""]


def fix_hook_chains(dat, raw):
    """X_OLD calling itself instead of X_OLD_OLD (function defined three times): redirect."""
    raw = bytearray(raw)
    fixed = []
    for s in dat.symbols:
        if s.type != T_FUNC or s.flags & F_EXTERNAL or s.address is None or "." in s.name:
            continue
        if not s.name.upper().endswith("_OLD"):  # a mod's own function may call itself on purpose
            continue
        older = dat.by_name.get(s.name.upper() + "_OLD")
        if older is None or older.address is None:
            continue
        for pos, op, arg in dat.instructions(s):
            if op == OP_CALL and arg == s.address:
                struct.pack_into("<i", raw, dat.code_offset + pos + 1, older.address)
                fixed.append(f"{s.name} -> {older.name}")
    return bytes(raw), fixed


# ---------- what the game folder looks like without the cache ----------

def undo_plan(game, man):
    """What undo does with every mod file the build moved away: {rel: action}.
      restore  put the original back (over our repacked archive, if there is one)
      update   the player installed another version since the build: keep it
      remove   the player deleted the mod since the build: keep it deleted
      gone     nothing to put back (deleted from _fastload_disabled, or undo was interrupted here)"""
    dis = game / cache_guard.DIS
    fp, created = man.get("fingerprint", {}), set(man["created"])
    plan = {}
    for rel in man["moved"]:
        old, cur = dis / rel, game / rel
        # our repacked archive, judged by size only: copying the game folder may change the dates
        ours = rel in created and cur.exists() and (rel not in fp or cur.stat().st_size == fp[rel][0])
        if not old.exists():
            plan[rel] = "remove" if ours and rel in fp else "gone"
        elif ours:
            plan[rel] = "restore"
        elif cur.exists():
            plan[rel] = "update"
        else:
            plan[rel] = "remove" if rel in created and rel in fp else "restore"
    return plan


def mod_files(game, man=None):
    """{rel: path} of the files that decide what gets compiled, as they will be after undo."""
    files = {str(p.relative_to(game)): p for p in cache_guard.watched_files(game)}
    if man is not None:
        plan = undo_plan(game, man)
        for rel in man["created"]:
            if rel not in plan:
                files.pop(rel, None)
        for rel, action in plan.items():
            if action == "restore":
                files[rel] = game / cache_guard.DIS / rel
            elif action == "remove":
                files.pop(rel, None)
    files.update((str(p.relative_to(game)), p) for p in cache_guard.loose_scripts(game))
    return {rel: p for rel, p in files.items() if p.suffix.lower() in cache_guard.SCRIPT_TYPES}


def archive_digest(path):
    """Digest of what an archive can change in the compiled scripts, None if nothing."""
    h = hashlib.sha1()
    try:
        with Vdf(path) as v:
            names = sorted(v.files)
            if not names or any(n.startswith("\x1a") for n in names):
                raise ValueError("non-standard archive")
            names = [n for n in names if not n.upper().startswith(NOT_SCRIPTS)]
            if not names:
                return None
            h.update(struct.pack("<I", v.timestamp))  # decides which archive wins
            for n in names:
                data = v.read(n)
                h.update(f"{n.upper()}\0{len(data)}\0".encode(ENC, "replace") + data)
    except Exception:  # not readable: the whole file counts
        st = path.stat()
        h = hashlib.sha1(path.read_bytes() if st.st_size < 1 << 23 else repr((st.st_size, int(st.st_mtime))).encode())
    return h.digest()


def scripts_id(game, man=None):
    """Id of the set of scripts and plugins the game would compile (after undo, if man is given)."""
    h = hashlib.sha1(b"fastload-scripts-1")
    for rel, p in sorted(mod_files(game, man).items(), key=lambda x: x[0].upper()):
        d = archive_digest(p) if p.suffix.lower() in (".vdf", ".mod") else hashlib.sha1(p.read_bytes()).digest()
        if d is not None:
            h.update(rel.upper().encode("utf-8") + b"\0" + d)
    return h.hexdigest()[:16]


# ---------- compiled scripts kept for later ----------

def same_compile(game, folder):
    """Are the *.EDITED.* files in the game the ones kept in folder?"""
    for p in EDITED.values():
        a, b = game / p, folder / Path(p).name
        if not a.exists() or not b.exists() or cache_guard.file_stamp(a) != cache_guard.file_stamp(b):
            return False
    return True


def compiled_ids(game):
    """scripts_id() of every kept compile equal to the *.EDITED.* files in the game (empty: not known)."""
    root = game / COMPILED
    return {d.name for d in root.iterdir() if d.name != "tmp" and same_compile(game, d)} if root.is_dir() else set()


def has_compiled(game, sid):
    """Is there a kept compile of sid, and is it undamaged?"""
    folder = game / COMPILED / sid
    files = [folder / Path(p).name for p in EDITED.values()]
    if not all(p.is_file() for p in files):
        return False
    try:
        sums = json.loads((folder / SUMS).read_text(encoding="utf-8"))
        return all(sums.get(p.name) == cache_safety.checksum(p) for p in files)
    except FileNotFoundError:  # kept by v1.5.0
        return cache_safety.check_compiled(files) is None
    except (OSError, ValueError, AttributeError):
        return False


def keep_compiled(game, sid):
    """Keep the *.EDITED.* files in the game as the compile of sid; drop the oldest ones."""
    root = game / COMPILED
    tmp = root / "tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(root / sid, ignore_errors=True)
    tmp.mkdir(parents=True)
    sums = {}
    for p in EDITED.values():
        sums[Path(p).name] = cache_safety.checksum(game / p)
        shutil.copy2(game / p, tmp / Path(p).name)
        if cache_safety.checksum(tmp / Path(p).name) != sums[Path(p).name]:
            raise OSError(f"{Path(p).name}: copy differs")
    cache_safety.write_atomic(tmp / SUMS, json.dumps(sums, indent=1).encode())
    os.replace(tmp, root / sid)  # complete or not there at all
    os.utime(root / sid)
    for d in sorted(root.iterdir(), key=lambda d: d.stat().st_mtime, reverse=True)[KEEP_COMPILED:]:
        shutil.rmtree(d, ignore_errors=True)


def use_compiled(game, sid):
    """Put the kept compile of sid back as the *.EDITED.* files of the game."""
    folder = game / COMPILED / sid
    for p in EDITED.values():  # always: the files in the game may be damaged without a new date
        (game / p).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(folder / Path(p).name, game / p)
    os.utime(folder)


def original_zpe(game):
    """The player's own zParserExtender.dll: unpacked by Union into $Templates$ on a normal start,
    or straight from Union.vdf (Union removes the unpacked one while ours is in Autorun)."""
    p = game / "Data" / "$Templates$" / "zParserExtender.dll"
    if p.exists():
        return p.read_bytes()
    try:
        with Vdf(game / "Data" / "Union.vdf") as v:
            return v.read("SYSTEM/AUTORUN/ZPARSEREXTENDER.DLL")
    except (OSError, KeyError, ValueError):
        sys.exit(f"нет {p}\nзапустите игру один раз обычным способом: Union распакует туда плагин")


# ---------- build ----------

def build(game, source):
    if cache_guard.game_running():
        sys.exit("игра запущена (Gothic2.exe) — закройте её: Union держит архивы модов открытыми")
    data_dir, auto_dir = game / "Data", game / "System" / "Autorun"
    dis = game / cache_guard.DIS
    old = cache_guard.load_manifest(game)
    if old is not None:
        sys.exit("прошлая сборка кэша прервалась: сначала выполните --undo" if old.get("incomplete")
                 else "кэш уже собран: сначала выполните --undo")
    if not (game / "System" / "Gothic2.exe").exists():
        sys.exit("поддерживается только Gothic II: Ночь Ворона (нет System\\Gothic2.exe)")
    if cache_guard.compile_flags_on(game):
        sys.exit("в System\\SystemPack.ini включены CompileDat/CompileOU — выключите их (при закрытой игре)")
    edited = {k: source / v for k, v in EDITED.items()}
    for p in edited.values():
        if not p.exists():
            sys.exit(f"нет {p}\nсначала скомпилируйте скрипты с CompileDat/CompileOU = true (см. README)")
    bad = cache_safety.check_compiled(edited.values())  # before any mod is moved
    if bad:
        sys.exit(f"скомпилированный файл повреждён ({bad}) — скомпилируйте скрипты заново")
    if source == game:
        known = compiled_ids(game)
        if known and scripts_id(game) not in known:
            sys.exit("скрипты модов менялись после компиляции — скомпилируйте заново (или запустите лаунчер, "
                     "он сделает это сам)")

    # zParserExtender: the player's own copy, patched and pinned
    zpe_dst = auto_dir / "zParserExtender.dll"
    if zpe_dst.exists():
        sys.exit(r"System\Autorun\zParserExtender.dll уже есть — уберите его")
    zdata = original_zpe(game)
    ver = zpe_patch.version_of(zdata)
    if ver is None:
        sys.exit("эта версия zParserExtender не поддерживается (нужна 1.2.0.1)")
    gdat_path = edited["_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT"]
    dat = Dat(gdat_path)
    old_base = zpe_patch.dat_base(dat)  # where zParserExtender was during the compile
    base = zpe_patch.PIN_BASE
    zpe_bytes = zpe_patch.rebase(zpe_patch.fix(zdata), base)
    zpe_size = zpe_patch.image_size(zdata)
    print(f"  zParserExtender {ver}: исправлен и закреплён на {base:#x} (при компиляции был на {old_base:#x})")

    # The manifest is written after every step, marked incomplete until the end: if the build
    # stops half way (a file locked by a running game...), --undo still puts everything back.
    manifest = {"moved": [], "created": [], "source": str(source), "incomplete": True}
    event_sources = {}  # path inside the archive -> (archive time, label, text)

    def add_source(key, label, data, ts=0):
        """The same script in two archives: the game uses the newer archive only."""
        old = event_sources.get(key.upper())
        if old is None or ts > old[0]:
            event_sources[key.upper()] = (ts, label, data.decode(ENC, "replace"))

    def save():
        dis.mkdir(exist_ok=True)
        cache_guard.write_manifest(game, manifest)

    def created(path):
        """Record a file before it is written."""
        manifest["created"].append(str(path.relative_to(game)) if isinstance(path, Path) else path)
        save()

    def move(src):
        rel = src.relative_to(game)
        dst = dis / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        manifest["moved"].append(str(rel))  # recorded first: undo copes with a file that was not moved yet
        save()
        os.replace(src, dst)  # same volume: a rename, nothing is copied and left behind on failure
        print("  убран    ", rel)
        return dst

    # 1a. VDFs in Data
    for p in sorted(data_dir.rglob("*")):
        if p.suffix.lower() not in (".vdf", ".mod") or p.name.upper() in SKIP_VDF or p.name == CACHE_VDF:
            continue
        if "$templates$" in str(p).lower():
            continue
        try:
            v = Vdf(p)
        except Exception as e:
            print("  пропущен (не читается)", p.name, e)
            continue
        broken = not v.files or all(n.startswith("\x1a") for n in v.files)
        if broken and p.stat().st_size < 1_000_000:
            raw = p.read_bytes()
            v.close()
            if b"func" in raw.lower() and b"AUTORUN" in raw.upper():
                add_source(str(p), p.stem, raw)
                move(p)  # non-standard script archive
            continue
        strip = [n for n in v.files if is_strip(v, n)]
        for n in strip:
            add_source(n, Path(n).stem, v.read(n), v.timestamp)
        v.close()
        if not strip:
            continue
        moved = move(p)
        keep = [n for n in v.files if n not in strip]
        if keep:
            created(p)
            with Vdf(moved) as v:
                pack_tree({n: (v, n) for n in keep}, p, v.comment, v.timestamp)
            print(f"  пересобран {p.name}: -{len(strip)} скриптов, осталось {len(keep)} файлов")

    # 1b. loose System\Autorun scripts
    for p in sorted(auto_dir.iterdir()):
        if p.is_file() and p.suffix.lower() in (".d", ".src") and not p.name.upper().startswith("FASTLOAD_"):
            d = p.read_bytes()
            if parser_of(p.name, d) in KEEP_PARSERS:
                continue
            if p.suffix.lower() == ".src":
                for line in d.decode(ENC, "replace").splitlines():
                    line = line.split("//")[0].strip()
                    if line.lower().endswith(".d") and (auto_dir / line).exists():
                        add_source(f"loose/{line}", Path(line).stem, (auto_dir / line).read_bytes())
            else:
                add_source(f"loose/{p.name}", p.stem, d)
            move(p)

    # 2. cache VDF (newest archive date so it wins over every mod archive)
    files = {k: v.read_bytes() for k, v in edited.items()}
    files["_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT"], fixed = fix_hook_chains(dat, files["_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT"])
    for name in [k for k in files if k.endswith(".DAT")]:
        files[name], n = zpe_patch.retarget(files[name], Dat(files[name]), old_base, base, zpe_size)
        if n:
            print(f"  {Path(name).name}: адреса {n} внешних функций zParserExtender перенесены на {base:#x}")
    if zpe_patch.dat_base(Dat(files["_WORK/DATA/SCRIPTS/_COMPILED/GOTHIC.DAT"])) != base:
        sys.exit("внутренняя ошибка: адреса zParserExtender в DAT не перенеслись")
    for line in fixed:
        print("  цепочка хуков:", line)
    out = data_dir / CACHE_VDF
    created(out)
    pack_tree(files, out, "Gothic II fast load cache", dos_time(datetime(2099, 1, 1)))
    print("  создан   ", out.name)

    # 3. zParserExtender
    created(zpe_dst)
    zpe_dst.write_bytes(zpe_bytes)
    print("  создан   ", zpe_dst.name)

    # 4. events: one file per original source file. zParserExtender names a handler
    # EVENT.<event>.<file>; two handlers of the same event in one file would be taken for a
    # redefinition (hook), and a hook redirects every CALL of the old address (0 for a fresh
    # symbol) to the new body -> all unresolved "CALL 0" in the DAT would call that handler.
    events = []
    k = 0
    for _, label, text in event_sources.values():
        found = collect_events([(label, text)])
        if not found:
            continue
        k += 1
        if len({n.upper() for _, n, _ in found}) != len(found):
            sys.exit(f"в {label} одно событие объявлено дважды — такой мод не поддерживается")
        safe = re.sub(r"\W", "_", label, flags=re.A)[:40]
        lines = ["// Generated by build_cache.py: event handlers that a precompiled DAT cannot register.",
                 f"// Verbatim copy of the handlers from {label}.", ""]
        for _, name, block in found:
            lines += [block, ""]
            print(f"  событие  {name}  ({label})")
            events.append((label, name))
        ev = auto_dir / f"{EVENTS_PREFIX}{k:02d}_{safe}.D"
        created(ev)
        ev.write_bytes("\r\n".join(lines).encode(ENC))
    ev = auto_dir / EVENTS_FILE
    created(ev)
    ev.write_bytes("\r\n".join(["// Generated by build_cache.py.", ""] + rebind_func(dat)).encode(ENC))
    manifest["events"] = [f"{n} ({l})" for l, n in events]

    # 5. launcher
    created(LAUNCHER)
    write_launcher(game)

    del manifest["incomplete"]
    save()
    cache_guard.stamp(game)
    print(f"готово: убрано {len(manifest['moved'])}, событий {len(events)}. Запускайте игру через {LAUNCHER}")


def write_launcher(game):
    """GAME_DIR\\Start_Gothic_fastload.bat: starts the game through cache_guard.py (no console).
    Paths inside the game folder are relative to the .bat: a renamed or copied folder starts itself."""
    def place(p):
        return "%~dp0" + str(p.relative_to(game)) if p.is_relative_to(game) else str(p).replace("%", "%%")
    pyw = Path(sys.executable).with_name("pythonw.exe")
    pyw = f'"{place(pyw)}"' if pyw.exists() else "pythonw"
    bat = game / LAUNCHER
    bat.write_bytes(("@echo off\r\nchcp 65001 >nul\r\n"
                     f'start "" {pyw} "{place(HERE / "cache_guard.py")}" launch "%~dp0."\r\n').encode("utf-8"))
    return bat


def undo(game):
    if cache_guard.game_running():
        sys.exit("игра запущена (Gothic2.exe) — закройте её, иначе откат останется сделанным наполовину")
    dis = game / cache_guard.DIS
    man = cache_guard.load_manifest(game)
    if man is None:
        sys.exit("кэш не собран, откатывать нечего")
    cache_guard.write_manifest(game, man)  # first: man may come from the copy of a damaged manifest
    (dis / cache_guard.MANIFEST_COPY).unlink(missing_ok=True)  # out of date from here on
    backup = game / REPLACED / time.strftime("%Y-%m-%d_%H%M%S")

    def set_aside(src, rel):
        (backup / rel).parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, backup / rel)

    # One mod at a time, each recorded in the manifest: an interrupted undo goes on where it stopped.
    plan = undo_plan(game, man)
    for rel, action in plan.items():
        old, cur = dis / rel, game / rel
        if action == "restore":
            cur.parent.mkdir(parents=True, exist_ok=True)
            os.replace(old, cur)
            print("  возвращён", rel)
        elif action == "update":
            set_aside(old, rel)
            print(f"  оставлена ваша новая версия {rel} (прежняя — в {backup.relative_to(game)})")
        elif action == "remove":
            set_aside(old if old.exists() else cur, rel)
            print(f"  вы удалили {rel}: не возвращён (прежний файл — в {backup.relative_to(game)})")
        man["moved"].remove(rel)
        man["created"] = [c for c in man["created"] if c != rel]
        cache_guard.write_manifest(game, man)
    for rel in man["created"]:
        p = game / rel
        if p.exists():
            p.unlink()
            print("  удалён   ", rel)
    (dis / "manifest.json").unlink()
    for d in sorted((p for p in dis.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()
    if not any(dis.iterdir()):
        dis.rmdir()
    print("откат выполнен: игра снова компилирует скрипты сама")


def main():
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    game = Path(args[0]).resolve()
    if not (game / "Data").is_dir():
        sys.exit("это не папка игры (нет Data)")
    source = game
    if "--source" in sys.argv:
        source = Path(sys.argv[sys.argv.index("--source") + 1]).resolve()
    undoing = "--undo" in sys.argv
    LOG.start(game, "откат вручную (--undo)" if undoing else "сборка вручную (build_cache.py)")
    try:
        with contextlib.redirect_stdout(Tee(sys.stdout)):
            undo(game) if undoing else build(game, source)
    except SystemExit as e:
        LOG.note(f"остановлено: {e.code}")
        raise
    except Exception:
        LOG.note(error_text())
        raise


if __name__ == "__main__":
    main()
