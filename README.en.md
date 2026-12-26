# Fast startup for Gothic II with Union add-ons

[Русская версия](README.md)

With New Balance, Ethernal Breeze, QuestPack and other script add-ons installed, zParserExtender recompiles all their scripts on every launch. This takes several minutes, and the window shows "not responding" the whole time.

These tools compile the scripts **once** (`CompileDat` / `CompileOU`) and then load the precompiled result. With them, the game reaches the main menu in seconds. If you change any mod, the launcher notices and rebuilds the cache; it compiles again only when the scripts really changed.

> ⚠️ **This is an experiment.** It is supported neither by the mod authors nor by the Union authors. Use it only on a **separate copy of the game**, and play your main playthrough in the normal build. Do not move savegames between the copy and the normal game.

## Requirements

- Gothic II: Night of the Raven with Union. Tested with the zParserExtender built into Union (release Union.vdf, DLL built 2022-06-23; FileVersion field 1.2.0.1). With any other build, `build_cache.py` refuses to run.
- Python. The `…-with-python-mini.zip` release archive already contains the official embeddable Python from python.org, and nothing is installed system-wide. With the plain archive you need Python 3.8+ on PATH.
- Free disk space for a copy of the game.

## Install

1. **Copy the whole game folder**, e.g. to `D:\Gothic II fast`. Do not touch the original game: the cache goes into the copy only.
2. **Unpack the release archive into the copy folder** (where `System` and `Data` are) and **double-click `install.bat`**. (Or drag the copy folder onto `install.bat`, or pick it in the window it opens.)
3. One window asks "install fast loading into this folder?". Click **Yes** and **leave the PC alone for 15–20 minutes**. During that time:
   - the copy compiles the scripts once;
   - the game closes by itself;
   - the cache is built;
   - the game starts again, this time fast.
4. From then on, start the game with the **desktop shortcut "Gothic II — быстрая загрузка"** (or `Start_Gothic_fastload.bat` in the copy folder).

On its first start, Union may show a window in the copy: "Game system settings have been updated… Please restart the game". Just click OK; the compile goes on.

If anything fails, the copy stays a normal game, and the shortcut offers to try again on the next launch.

To undo everything: `python build_cache.py "D:\Gothic II fast" --undo`.

## Changing mods

Install and update mods as usual, in the copy's `Data`. On the next launch:
- **The scripts did not change** (textures, sounds, meshes), **or this set of scripts was compiled before** (you tried a mod and removed it): the cache is rebuilt from the kept compile in seconds, without a question. The last three compiles are kept in `_fastload_compiled`, about 60 MB each.
- **The scripts changed:** the launcher offers to compile them again (10–15 minutes) and does the rest by itself.

To remove a script-only mod, delete its file in `_fastload_disabled\Data`, because the build moves such mods there. If the mod is still in `Data` (it also has textures or sounds), delete it there.

When you update or delete a mod, the version the cache was built from goes to `_fastload_replaced`. To force a new compile, delete `_fastload_compiled`, run `--undo`, then run `install.bat`.

## What `build_cache.py` does

- **Removes the add-ons' game scripts** from the VDFs in `Data` and from `System\Autorun`. Otherwise Union would compile them again on top of the cache. Menu and music scripts stay. Everything removed goes to `_fastload_disabled` with a `manifest.json` for `--undo`.
- **Adds `Data\zzz_fastload_cache.vdf`** with the precompiled GOTHIC/PARTICLEFX/VISUALFX.DAT and OU.BIN. Its timestamp (2099) makes it newer than every mod archive.
- **Fixes broken hook chains in the DAT.** When a function is defined three times, `X_OLD` calls itself instead of `X_OLD_OLD`, and the game crashes with endless recursion (e.g. on a second pickpocket). The same bytecode is in memory in the normal game too, so this is a compiler bug, not a saving bug.
- **Puts a patched zParserExtender.dll into `System\Autorun`.** It is your own copy of the plugin from `Data\$Templates$` or `Union.vdf`; the tools do not ship the DLL. The patch:
  - fixes the externals rebinding in `Load_Union` (`zSymbolTable.cpp`, lines 225–229 in master, where the stale DAT address is copied into the fresh symbol);
  - zeroes two uninitialised fields of the internal `ParserExternals` parser;
  - pins the DLL at 0x50000000 with ASLR disabled, and moves the addresses of its externals in the cached DAT to that base.
- **Writes `System\Autorun\FASTLOAD_EV_NN_<file>.D`.** `func event` handlers (GameInit, GameLoop, Ethernal Breeze events) are registered only while scripts are parsed, so they are re-declared here, one file per source file.

## Checks before every launch

The launcher does not start the game with a bad cache. A stale or damaged cache is rebuilt, a damaged one usually within seconds from a kept compile. It checks whether:
- the cache is older than the last compile;
- mod files in `Data` or `System\Autorun` changed;
- the DLL is not pinned or is missing;
- the cache, the DLL or the event scripts are damaged (checksums, so damage that keeps size and date is found too);
- CompileDat or CompileOU is still on.

Savegames are tagged with the cache build they were made with, and you get a warning before the start if some are from another build (once for each save). Before the start and after the game, changed saves are copied to `_fastload_saves_backup` (the last three versions of each); to restore one, close the game and copy the contents of its dated folder back into `Saves\<slot>`. After start, the launcher checks where Windows actually loaded `zParserExtender.dll`. If the address is wrong, it stops the game before the scripts load. Once the scripts are loaded, it compares them in the game's memory with the cache (read only): symbol order and bytecode. The result is written to `_fastload_launch.log`; a message appears only if symbols are really shifted.

Compiled files are checked for completeness before the build touches any mod, kept compiles have checksums, and `manifest.json` is written atomically with a spare copy.

## If something goes wrong

Send `_fastload_launch.log` from the copy folder, in the forum thread or in [Issues](https://github.com/NicoriciN89/gothic2-fastload-cache/issues). The launcher writes there what would otherwise have to be asked:
- the versions of the tools and of Windows, and the list of mods with dates and sizes;
- what the checks found, whether a compile was needed and why, and how the build went;
- every window you saw and your answer;
- how the game ended: a normal exit, closed by force, or a crash and its code.

The log is written by itself on every start through the shortcut or `Start_Gothic_fastload.bat`. If you open `Gothic2.exe` directly, nobody writes it, but the launcher notices that on its next start and says so in the log.

The Windows user name is cut out of the paths. The file stays small, old entries are removed. Earlier versions also wrote `_fastload_rebuild.log`; it is no longer used and can be deleted.

## Files

| File | Purpose |
|---|---|
| `install.bat` | Simple install |
| `build_cache.py` | Build the cache / undo (`--undo`) |
| `cache_guard.py` | Checks, launcher, savegame tags |
| `zpe_patch.py` | Patch and pin zParserExtender.dll |
| `fastload_log.py` | The log for the player |
| `cache_safety.py` | Checksums, checks of compiled files, memory check |
| `gothic_formats.py` | Read/write VDF and DAT |
| `zpe_sigs.txt` | zParserExtender externals with argument types |

## zParserExtender bugs found

See [docs/union_report_en.md](docs/union_report_en.md).

## License

MIT, see `LICENSE`. Union and zParserExtender belong to their authors and are not distributed with these tools.
