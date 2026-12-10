# acevo-eifel-boundarybreak

Remove the artificial map border in Assetto Corsa EVO's **Eifel free roam**:

1. **`kspkg_patch.py`** — deletes the red-striped "map edge" wall by neutralising
   its geometry in `content.kspkg`. The wall mesh is also its own collider, so
   this removes the barrier *and* the wall.
2. **`boundarybreak.py`** — disables the out-of-bounds respawn in
   `AssettoCorsaEVO.exe`, which would otherwise teleport you back to your last
   known position a few metres past where the wall was.

Do both if you want to actually leave the map. Either one alone is useful on
its own.

Both steps are **in-place, byte-count preserving and fully reversible**.

---

## Status / tested build

| | |
|---|---|
| Game build | `0.10.0` / `0.10.0+release.105`, revision `6c4b5f69…`, built `Dec 7 2026` |
| `AssettoCorsaEVO.exe` | 112,482,816 bytes, image base `0x140000000` |
| `content.kspkg` | 105,435,365,376 bytes, 151,838 indexed paths |

If the game updates, both tools re-locate their targets by signature/structure
and refuse to touch anything they cannot positively identify. Re-run
`tools/find_oob_check.py` to see whether the exe patch still matches.

---

## Usage

Close the game first — Windows keeps `AssettoCorsaEVO.exe` and `content.kspkg`
locked while it runs.

```bash
# check what state things are in (works while the game is running)
python kspkg_patch.py  --status
python boundarybreak.py --status

# step 1: remove the border wall geometry
python kspkg_patch.py  --apply

# step 2: stop the out-of-bounds respawn
python boundarybreak.py --apply
```

Dry runs and custom paths:

```bash
python boundarybreak.py --apply --dry-run
python boundarybreak.py --status --exe "D:\other\AssettoCorsaEVO.exe"
python kspkg_patch.py  --status --pkg "D:\other\content.kspkg"
```

Environment variables `AC_EVO_EXE` and `AC_EVO_PKG` work too.

### Reverting

```bash
python boundarybreak.py --revert     # writes back the original 3 bytes
python kspkg_patch.py  --revert      # restores both meshes from backups/
```

Reverting the exe patch restores the file bit-for-bit (verified by SHA-1 in
testing). `kspkg_patch.py` keeps the original mesh blobs under `backups/` and
refuses to revert if the archive layout has changed under it.

Updating the game through Steam will overwrite the exe and usually the package;
that also undoes the patch, which is the safest failure mode. Re-apply after
updates.

---

## How the wall half works

`content.kspkg` is an append-only container: file blobs followed by one or two
32 MB metadata tables at the very end. Each entry is `0x100` bytes:

```
char   path[0xE0]
int32  align
int16  flags        (1 = directory, 0x100 = XOR-ciphered)
int16  path_len
uint64 fnv1a64(lowercased path)      <- lookups are by hash, not by name
uint64 size
uint64 offset
```

Blobs flagged `0x100` are XOR'd with the static key `0x9F9721A97D1135C1`.
This build ships **two** tables (a full 131,072-entry one and a 20,766-entry
one) which is why some assets appear "missing" if you only parse the last
table.

The tool does **not** repack the 98 GB archive or rewrite metadata. It replaces
the mesh bytes in place and pads the replacement up to the original length with
a protobuf *unknown field* (field 4095), which every protobuf parser ignores.
File size, offsets and both metadata tables stay untouched, so nothing else in
the archive can shift or go missing.

Targets:

```
content\tracks\eifel\objects\invisible_walls\perimeter_wall.mesh
content\tracks\eifel\objects\invisible_walls\perimeter_wall_gp.mesh
```

Both are replaced with a 484-byte 2×2 m plane borrowed from the package
(`objects\interactive_locations\wall_plane_2x2.mesh`) plus padding.

## How the respawn half works

The respawn has no working config switch. The engine registers a flag:

```
name        : gameplay_area          (category: free_roam)
description : "Enable to respawn the player when outside the gameplay area.
               DEV ONLY - in RELEASE it is always active"
```

Release builds never read the flag — the global it registers is referenced only
by the registration function itself (see `tools/find_oob_check.py`, section
[1]), so `--gameplay_area=false` is accepted by the argument parser and then
ignored.

What actually happens, in `FreeRoamClient::onGameModeStep`:

```c
if (isOutsideGameplayArea(this, car_pos))      // predicate, called twice
    teleportToLastKnownPosition(...);          // the silent "reset"
```

and the predicate is tiny:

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

It has exactly **two** call sites, both inside that same gamemode function, and
reached only through a linker `jmp` thunk. Nothing else in the binary touches
it.

The patch overwrites the first three bytes with `32 C0 C3` — `xor al, al; ret` —
so the predicate always answers "inside" and the respawn branch is never taken.
The remaining 75 bytes of the function are left intact.

## Update resilience

`boundarybreak.py` hard-codes **no offsets**. Every run it:

* scans `.text` for a wildcarded signature of the predicate head,
* requires the match to be a real function start (present in `.pdata`),
* requires the body to contain `xor al, 1` and end with `add rsp, 0x28; ret`,
* requires exactly one unambiguous candidate.

If any of that fails it exits with an explanation and modifies nothing. The
likely failure mode after a rebuild is that the signature drifts — in that case
`tools/find_oob_check.py` re-derives the function from scratch (it uses
`.pdata`, string cross-references and thunk analysis rather than fixed bytes),
and the new head can be dropped into `HEAD` in `boundarybreak.py`.

## Caveats

* **Single-player / offline only.** Patching the executable is not something to
  take onto other people's servers, and server-side rules will override you
  anyway.
* Steam "verify integrity of game files" will restore both files.
* Back up `AssettoCorsaEVO.exe` before first use if you want belt and braces;
  `--revert` is deterministic, but a copy costs nothing.
* Beyond the old border there is no scenery — it is an artificial edge, not a
  road network. You get the void, not new roads.

## Repository layout

```
boundarybreak.py            exe patch (no dependencies)
kspkg_patch.py              content.kspkg mesh patch (no dependencies)
tools/find_oob_check.py     analysis report, needs capstone + numpy
requirements-dev.txt        capstone, numpy   (analysis only)
backups/                    created by kspkg_patch.py on --apply (git-ignored)
```

## Author

**Blumlaut** — <https://github.com/Blumlaut>

Reverse engineering, patcher and write-up by Blumlaut. Found by dogfooding the
Eifel free roam map and refusing to accept a wall.

## License

MIT — see [`LICENSE`](LICENSE).
