# acevo-eifel-boundarybreak

Removes the artificial map border in Assetto Corsa EVO's **Eifel free roam**, so
you can drive out past the edge instead of being teleported back.

Two changes, both handled by the patcher:

| Change | File it touches |
| --- | --- |
| Deletes the red-striped "map edge" wall geometry | `content.kspkg` |
| Disables the out-of-bounds respawn | `AssettoCorsaEVO.exe` |

Both are in-place, byte-length preserving and fully reversible.

## Download

**[ACEVO-Eifel-BoundaryBreak.exe](https://github.com/Blumlaut/acevo-eifel-boundarybreak/releases/latest/download/ACEVO-Eifel-BoundaryBreak.exe)**

**[All releases](https://github.com/Blumlaut/acevo-eifel-boundarybreak/releases)** —
single-file Windows x64 executable, no Python required, click and run.

## Using the patcher

1. Close Assetto Corsa EVO
2. Run the exe and accept the UAC prompt
3. The game folder is detected from your Steam libraries. If it cannot be found,
   the patcher asks you to select the folder containing `AssettoCorsaEVO.exe`.
4. Click **Patch**. Once both changes are applied you can click the "Revert" button to undo.

The original meshes are kept in
`%LOCALAPPDATA%\acevo-eifel-boundarybreak\backups`; the exe patch rewrites three
bytes and restores them exactly on revert.

If a half reads **patched, no backup** — the archive was patched without a
recorded backup, or the backups folder was deleted — the patcher cannot restore
it and says so instead of failing quietly. Steam can rebuild it: right-click
Assetto Corsa EVO → **Properties** → **Installed Files** → **Verify integrity of
game files**. The same advice appears whenever a revert cannot finish, for
example while Steam or the game still has the files open.

### Building manually

```bash
python -m pip install -r requirements-build.txt
pyinstaller --noconfirm --clean --onefile --windowed --noupx ^
    --name ACEVO-Eifel-BoundaryBreak patcher_gui.py
```


## Using the scripts

```bash
python kspkg_patch.py  --status
python boundarybreak.py --status

python kspkg_patch.py  --apply     # border wall
python boundarybreak.py --apply    # respawn
```

Dry runs and custom paths:

```bash
python boundarybreak.py --apply --dry-run
python boundarybreak.py --status --exe "D:\other\AssettoCorsaEVO.exe"
python kspkg_patch.py  --status --pkg "D:\other\content.kspkg"
```

Environment variables `AC_EVO_EXE`, `AC_EVO_PKG`, `AC_EVO_DIR` and
`AC_EVO_BACKUPS` are honoured.

### Reverting

```bash
python boundarybreak.py --revert   # writes back the original 3 bytes
python kspkg_patch.py  --revert    # restores both meshes from the backups
```

The exe revert restores the file bit-for-bit (SHA-1 verified in testing).
`kspkg_patch.py` refuses to revert if the archive layout has changed under it,
and prints the Steam verification steps whenever it cannot restore a mesh.

Steam updates overwrite the exe and usually the package, which undoes the patch.
Re-apply after an update.

## Tested build

| | |
|---|---|
| Game build | `0.10.0` / `0.10.0+release.105`, revision `6c4b5f69…`, built `Dec 7 2026` |
| `AssettoCorsaEVO.exe` | 112,482,816 bytes, image base `0x140000000` |
| `content.kspkg` | 105,435,365,376 bytes, 151,838 indexed paths |

After a game update both tools re-locate their targets by signature and
structure, and refuse to touch anything they cannot positively identify. Run
`tools/find_oob_check.py` to check whether the exe patch still matches.

## Technical notes

### The border wall (`content.kspkg`)

`content.kspkg` is an append-only container: file blobs followed by one or two
32 MB metadata tables at the end. Each entry is `0x100` bytes:

```
char   path[0xE0]
int32  align
int16  flags        (1 = directory, 0x100 = XOR-ciphered)
int16  path_len
uint64 fnv1a64(lowercased path)      <- lookups go through the hash
uint64 size
uint64 offset
```

Blobs flagged `0x100` are XOR'd with the static key `0x9F9721A97D1135C1`. This
build ships two tables (a full 131,072-entry one and a 20,766-entry one), so a
parser that only reads the last table sees some assets as missing.

The 98 GB archive is not repacked and its metadata is not rewritten. The mesh
bytes are replaced in place and padded up to the original length with a protobuf
*unknown field* (field 4095), which every parser ignores. File size, offsets and
both metadata tables stay untouched, so no other asset can shift.

Targets:

```
content\tracks\eifel\objects\invisible_walls\perimeter_wall.mesh
content\tracks\eifel\objects\invisible_walls\perimeter_wall_gp.mesh
```

Both are replaced with a 484-byte 2×2 m plane borrowed from the package
(`objects\interactive_locations\wall_plane_2x2.mesh`) plus padding. The wall mesh
is its own collider, so the barrier goes with it.

### The respawn (`AssettoCorsaEVO.exe`)

The respawn has no working config switch. The engine registers a flag:

```
name        : gameplay_area          (category: free_roam)
description : "Enable to respawn the player when outside the gameplay area.
               DEV ONLY - in RELEASE it is always active"
```

Release builds never read that flag: the global it registers is referenced only
by the registration function itself (see `tools/find_oob_check.py`, section [1]).
`--gameplay_area=false` is accepted by the argument parser and then ignored.

What runs instead, in `FreeRoamClient::onGameModeStep`:

```c
if (isOutsideGameplayArea(this, car_pos))      // predicate, called twice
    teleportToLastKnownPosition(...);          // the silent "reset"
```

The predicate is small:

```asm
14891f0  sub  rsp, 0x28
14891f4  cmp  qword ptr [rcx+0x18], 0
14891f9  je   1489237                ; -> return false
14891fb  cmp  byte ptr [rcx+0x1210], 0
1489202  je   1489237                ; -> return false
1489204  vmovss xmm0, [rdx]          ; pos.x
1489208  vmovss xmm1, [rdx+8]        ; pos.z
148920d  lea  rdx, [rip+…]           ; area data
1489214  mov  r8d, 0x14b
148921b  call <spatial query>        ; inside?
1489230  xor  al, 1                  ; -> return !inside
1489232  add  rsp, 0x28
1489236  ret
```

It has two call sites, both inside that gamemode function and reached through a
linker `jmp` thunk. The patch overwrites the first three bytes with `32 C0 C3`
(`xor al, al; ret`), so the predicate always answers "inside" and the respawn
branch never runs. The remaining 75 bytes stay intact.

### Update resilience

`boundarybreak.py` hard-codes no offsets. Every run it:

* scans `.text` for a wildcarded signature of the predicate head,
* requires the match to be a real function start (present in `.pdata`),
* requires the body to contain `xor al, 1` and end with `add rsp, 0x28; ret`,
* requires exactly one unambiguous candidate.

If any check fails it exits with an explanation and modifies nothing. After a
rebuild the signature is the part most likely to drift; `tools/find_oob_check.py`
re-derives the function from `.pdata`, string cross-references and thunk
analysis, and the new head can be dropped into `HEAD` in `boundarybreak.py`.

## Patreon

There is nothing to buy here and no Patreon. If the mod is useful to you, donate
to a local animal shelter instead of spending it on Patreon-exclusive shitmods.

## Author

**Blumlaut** — <https://github.com/Blumlaut>

## License

MIT — see [`LICENSE`](LICENSE).
