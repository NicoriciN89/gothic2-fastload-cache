**zParserExtender: two bugs when loading a CompileDat DAT, plus a script-cache proposal**

Hi!

I play Gothic II with New Balance 8.0.28 + Ethernal Breeze 3.08 + QuestPack and about 50 small script mods, roughly 460 hooks in total. On every launch zParserExtender recompiles all Autorun scripts, which takes 6–8 minutes on a single core.

I tried saving the result with `CompileDat = true` / `CompileOU = true` and loading the ready GOTHIC.EDITED.DAT instead of compiling. The game now reaches the main menu in a few seconds. Along the way I ran into two bugs in zParserExtender and two limitations. Sharing them in case they are useful.

**Versions:** zParserExtender 1.2.0.1 (from Union.vdf), Union 1.0m (build 26 Nov 2026), Gothic II: NotR (Steam).

---

### Bug 1. zParserExtender's own externals keep stale addresses

**What happens.** GOTHIC.EDITED.DAT stores the addresses of zParserExtender's external functions (`Hlp_DoEvent`, `Cast_*`, `Par_*` etc.) from the compile session. Engine externals and other plugins' externals get rebound when the DAT is loaded, but zParserExtender's do not. On the next launch the DLL is loaded at a different address (ASLR) and the game crashes right away with an Access Violation.

**Where I think the bug is** (addresses for image base 0x10000000):
1. `zCPar_SymbolTable::Load_Union`, the rebinding loop, around `0x1006BC72`. The copy direction looks reversed: the stale address from the DAT is copied into the fresh symbol, instead of the fresh address being copied into the DAT symbol.
2. `zCParserExtender::GetExternalFunction`, the `DynamicLoadExternal` call at `0x1006A796`. While the game parser is current, `DefineExternal` refuses to touch the existing symbol during DAT loading, so `GetExternalFunction` returns nothing. Temporarily setting `zCParser::cur_parser` to ParserExternals around this call helped.

**Workaround.** I patched both places, but it only became reliable after I pinned the DLL to the image base of the compile session (applied relocations, cleared DYNAMIC_BASE). That is a workaround, not a fix.

### Bug 2. With a triple definition, `X_OLD` calls itself in the saved DAT

**What happens.** Two mods hook the same stock function X. The chain is: stock → `X_OLD_OLD`, first hook → `X_OLD`, last hook → `X`. The CALL inside `X_OLD` points to `X_OLD` itself instead of `X_OLD_OLD`. (Correction, 2026-12-09: this is not caused by saving. A memory dump of the parser in the normal, non-cached game has the same self-call; the bytecode is identical to GOTHIC.EDITED.DAT.) Result: endless recursion and a stack-overflow crash.

**Affected in my setup:** B_CountStealAsMoney (crash on a second pickpocket), RX_GetThieftChance, Spell_Logic_SumKhub, Spell_Logic_SummonCrait.

**Workaround.** After saving, I redirect such CALLs to `X_OLD_OLD` in the bytecode.

### Limitation 1. `func event` handlers are not registered from a loaded DAT

Events (GameInit, GameLoop and plugin events) are registered only while .d files are parsed. From a loaded DAT they never fire. Workaround: a small extra .d file that re-declares these handlers.

### Limitation 2. Autorun scripts are compiled on top of the loaded DAT

Union picks up every .src/.d from Autorun in all VDFs, so hooks get applied a second time. To use a ready DAT I have to strip the scripts out of the VDFs.

---

### Proposal: built-in script cache

If the set of scripts has not changed, there is no need to recompile them on every launch. Roughly:
1. After a normal compilation, save the DAT and OU together with a fingerprint: the list of all Autorun scripts in all VDFs with sizes and dates, plus plugin versions.
2. On launch, compute the fingerprint. If it matches, load the saved DAT, re-register events and skip Autorun compilation.
3. If anything changed, compile as usual and overwrite the cache.

For setups with many add-ons this saves minutes on every launch. I also checked with the New Balance author: savegames store symbol names, not indices, so such a cache does not endanger saves as long as it is invalidated on any change.

I can share the patch (bytes before/after), the DAT-fixing scripts and a crash dump for bug 2 if needed.

Thanks for Union and zParserExtender!
