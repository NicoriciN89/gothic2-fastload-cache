#!/usr/bin/env python3
"""The one log of these tools: GAME_DIR\\_fastload_launch.log.

Every start of the launcher writes a block: versions, mods, what the checks found, what was decided
and why, every window the player saw and the answer, and how the game ended. When something goes
wrong, the player sends this file and nobody has to ask for the same things one by one.

The log never disturbs the launcher (a full disk or a read-only folder only means no log), stays
small, and does not contain the Windows user name (it is cut out of the paths).
"""
import contextlib
import hashlib
import os
import re
import sys
import time
import traceback
from pathlib import Path

VERSION = "1.7.0"
NAME = "_fastload_launch.log"
MAX_SIZE = 600_000   # bytes; a longer log is cut to about the half, whole blocks from the top
HEAD = "======== "   # a block starts with this
INDENT = " " * 9     # under the time: the further lines of a longer text
STARTED, ENDED = "игра запущена", ", работала "   # notes about the game, found again by Log.last_time
GAME_WRITES = ("Gothic.ini", "SystemPack.ini", "Log.txt")   # in System, at every exit or start of the game

# how a Windows program ends when it crashes
CRASHES = {0xC0000005: "обращение к чужой памяти (Access Violation)",
           0xC00000FD: "переполнение стека (бесконечная рекурсия?)",
           0xC0000374: "повреждена куча",
           0xC0000409: "повреждён стек",
           0xC0000017: "не хватило памяти",
           0xC000001D: "недопустимая инструкция процессора",
           0xC0000094: "деление на ноль",
           0xC0000135: "не найдена DLL",
           0xC0000139: "в DLL нет нужной функции",
           0xC0000142: "DLL не смогла запуститься"}


def mask(text):
    """Cut the Windows user name out of the paths. Error texts contain them with doubled backslashes."""
    home = os.environ.get("USERPROFILE", "").rstrip("\\/")
    if len(home) > 3:
        pattern = r"[\\/]+".join(re.escape(x) for x in re.split(r"[\\/]+", home))
        text = re.sub(pattern + r"(?![^\\/\s'\"<>|:;,)])", "%USERPROFILE%", text, flags=re.I)
    return re.sub(r"(?i)\b([a-z]:[\\/]+(?:users|documents and settings)[\\/]+)(?!public[\\/])"
                  r"[^\\/:*?\"<>|\r\n']+(?=[\\/])", r"\1***", text)


def duration(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин {s} с" if m else f"{s} с"


def exit_text(code):
    """What the exit code of the game says."""
    code &= 0xFFFFFFFF
    if code == 0:
        return "закрыта обычным образом"
    if code >= 0xC0000000:
        return f"ВЫЛЕТ: {CRASHES.get(code, 'код Windows')} ({code:#010x})"
    return f"закончилась с кодом {code}: закрыта принудительно или с ошибкой"


def error_text():
    """The exception being handled, with the places in the code. Not traceback.format_exc(): that one
    needs unicodedata for a code line with Russian text, and the small bundled Python has none."""
    e = sys.exc_info()[1]
    places = [f"  {Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(e.__traceback__)]
    return "\n".join([f"{type(e).__name__}: {e}", *places])


class Log:
    """Also a text stream, so the output of a build can be redirected into it."""

    def __init__(self):
        self.path, self.part, self.before = None, "", ""

    def start(self, game, what):
        """Begin a block for this game folder."""
        self.path, self.part = game / NAME, ""
        self.before = self.last_time(game)
        v = sys.getwindowsversion()
        self.raw(f"\n{HEAD}{time.strftime('%Y-%m-%d %H:%M:%S')} {what} {HEAD.strip()}\n")
        self.note(f"инструменты v{VERSION}, Python {sys.version.split()[0]}, "
                  f"Windows {v.major}.{v.minor}.{v.build}, папка игры {game}")

    def last_time(self, game):
        """What the log does not know: the game was started without the launcher (nobody wrote the log
        then), or the last block has no end. Empty when there is nothing to say."""
        try:
            seen = self.path.stat().st_mtime
            block = self.path.read_bytes().decode("utf-8", "replace").rpartition("\n" + HEAD)
        except OSError:
            return ""
        if not block[1]:  # written by v1.6.0 or older
            return ""
        if STARTED in block[2] and ENDED not in block[2].rpartition(STARTED)[2]:
            return ("прошлый запуск записан не до конца: лаунчер закрыли раньше игры, или компьютер "
                    "выключился или завис")
        newer = []
        for name in GAME_WRITES:
            with contextlib.suppress(OSError):
                t = (game / "System" / name).stat().st_mtime
                if t > seen + 2:
                    newer.append(f"{name} {time.strftime('%Y-%m-%d %H:%M', time.localtime(t))}")
        return ("после прошлой записи игру запускали без лаунчера (или меняли настройки вручную): "
                + ", ".join(newer)) if newer else ""

    def trim(self):
        """Keep the log small. Only for the launcher that holds the lock: it rewrites the file."""
        with contextlib.suppress(OSError):
            if self.path is None or self.path.stat().st_size <= MAX_SIZE:
                return
            data = self.path.read_bytes()
            cut = data.find(b"\n" + HEAD.encode(), len(data) - MAX_SIZE // 2)
            if cut < 0:  # one huge last block: cut at a line
                cut = data.find(b"\n", len(data) - MAX_SIZE // 2)
            tmp = self.path.with_name(NAME + ".tmp")
            tmp.write_bytes("(начало лога удалено, чтобы он не разрастался)\n".encode() + data[cut + 1:])
            os.replace(tmp, self.path)

    def raw(self, text):
        if self.path is None:
            return
        with contextlib.suppress(OSError), open(self.path, "ab") as f:
            f.write(mask(text).encode("utf-8", "replace"))

    def note(self, text):
        lines = [x.rstrip() for x in str(text).split("\n") if x.strip()]
        if lines:
            self.raw(time.strftime("%H:%M:%S ") + ("\n" + INDENT).join(lines) + "\n")

    def mods(self, rows):
        """The player's mods, as they are without the cache: [(name, size, mtime)]. The whole list is
        written only when the log does not have it yet, otherwise just its number."""
        lines = [f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(mtime))} {size:>11} {name}"
                 for name, size, mtime in sorted(rows)]
        title = f"моды: файлов {len(lines)}, набор {hashlib.sha1(chr(10).join(lines).encode('utf-8', 'replace')).hexdigest()[:8]}"
        known = False
        with contextlib.suppress(OSError, AttributeError):
            known = (title + ":").encode() in self.path.read_bytes()
        self.note(f"{title} (список есть выше)" if known else title + ":\n" + "\n".join(lines))

    # --- text stream ---
    def write(self, text):
        self.part += text
        *lines, self.part = self.part.split("\n")
        for line in lines:
            if line.strip():
                self.raw(time.strftime("%H:%M:%S ") + line.rstrip() + "\n")
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


class Tee:
    """Console output that also goes into the log (build_cache.py run by hand)."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        LOG.write(text)
        return self.stream.write(text) if self.stream else len(text)

    def flush(self):
        if self.stream:
            self.stream.flush()

    def isatty(self):
        return bool(self.stream) and self.stream.isatty()


LOG = Log()
