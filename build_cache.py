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
"""
import json
import os
import re
import struct
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cache_guard  # noqa: E402
import zpe_patch  # noqa: E402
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
META_RE = re.compile(r"META\s*\{[^}]*?Parser\s*=\s*(\w+)", re.I | re.S)


def parser_of(name, data):
    if name.upper().endswith(".SRC"):
        return "GAME"
    m = META_RE.search(data[:4000].decode(ENC, "replace"))
    return m.group(1).upper() if m else "GAME"


def is_strip(name, data):
    up = name.upper()
    if not up.startswith("SYSTEM/AUTORUN/") or not up.endswith((".D", ".SRC")):
        return False
    return parser_of(name, data) not in KEEP_PARSERS


def func_block(text, header_re):
    m = re.search(header_re, text, re.I)
    if not m:
        return None
    i = text.index("{", m.end() - 1 if text[m.end() - 1] == "{" else m.end())
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                k = text.find(";", j)
                return text[m.start():k + 1]
    raise ValueError("unbalanced braces for " + header_re)


def collect_events(sources):
    out = []
    for label, text in sources:
        clean = re.sub(r"//[^\n]*", "", text)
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
        older = dat.by_name.get(s.name.upper() + "_OLD")
        if older is None or older.address is None:
            continue
        for pos, op, arg in dat.instructions(s):
            if op == OP_CALL and arg == s.address:
                struct.pack_into("<i", raw, dat.code_offset + pos + 1, older.address)
                fixed.append(f"{s.name} -> {older.name}")
    return bytes(raw), fixed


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

    # zParserExtender: the player's own copy, patched and pinned
    zpe_dst = auto_dir / "zParserExtender.dll"
    if zpe_dst.exists():
        sys.exit(r"System\Autorun\zParserExtender.dll уже есть — уберите его")
    orig = game / "Data" / "$Templates$" / "zParserExtender.dll"
    if not orig.exists():
        sys.exit(f"нет {orig}\nзапустите игру один раз обычным способом: Union распакует туда плагин")
    zdata = orig.read_bytes()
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
    event_sources = []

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
        os.replace(src, dst)  # same volume: a rename, nothing is copied and left behind on failure
        manifest["moved"].append(str(rel))
        save()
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
                event_sources.append((p.stem, raw.decode(ENC, "replace")))
                move(p)  # non-standard script archive
            continue
        strip = {n: v.read(n) for n in v.files if is_strip(n, v.read(n))}
        if not strip:
            v.close()
            continue
        for n, d in strip.items():
            event_sources.append((Path(n).stem, d.decode(ENC, "replace")))
        keep = {n: v.read(n) for n in v.files if n not in strip}
        ts, comment = v.timestamp, v.comment
        v.close()
        move(p)
        if keep:
            created(p)
            pack_tree(keep, p, comment, ts)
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
                        event_sources.append((Path(line).stem, (auto_dir / line).read_bytes().decode(ENC, "replace")))
            else:
                event_sources.append((p.stem, d.decode(ENC, "replace")))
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
    for label, text in event_sources:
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
    """GAME_DIR\\Start_Gothic_fastload.bat: starts the game through cache_guard.py (no console)."""
    pyw = Path(sys.executable).with_name("pythonw.exe")
    pyw = f'"{pyw}"' if pyw.exists() else "pythonw"
    bat = game / LAUNCHER
    bat.write_bytes(("@echo off\r\nchcp 65001 >nul\r\n"
                     f'start "" {pyw} "{HERE / "cache_guard.py"}" launch "{game}"\r\n').encode("utf-8"))
    return bat


def undo(game):
    if cache_guard.game_running():
        sys.exit("игра запущена (Gothic2.exe) — закройте её, иначе откат останется сделанным наполовину")
    dis = game / cache_guard.DIS
    man = cache_guard.load_manifest(game)
    if man is None:
        sys.exit("кэш не собран, откатывать нечего")
    for rel in man["created"]:
        p = game / rel
        if p.exists():
            p.unlink()
            print("  удалён   ", rel)
    for rel in man["moved"]:
        os.replace(dis / rel, game / rel)
        print("  возвращён", rel)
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
    if "--undo" in sys.argv:
        undo(game)
        return
    source = game
    if "--source" in sys.argv:
        source = Path(sys.argv[sys.argv.index("--source") + 1]).resolve()
    build(game, source)


if __name__ == "__main__":
    main()
