#!/usr/bin/env python3
"""
acevo-eifel-boundarybreak
=========================

Disables the "you left the gameplay area, have a free teleport back"
respawn in Assetto Corsa EVO's Eifel free roam.

Why a binary patch
------------------
The out-of-bounds check has no config switch that survives in release builds:
the engine registers a `gameplay_area` flag whose own description reads
"Enable to respawn the player when outside the gameplay area. DEV ONLY - in
RELEASE it is always active", and release builds never read the flag (verified
by xref: the global it registers is referenced by the registration function
and nothing else). Passing `--gameplay_area=false` therefore does nothing.

What we patch
-------------
`FreeRoamClient::onGameModeStep` calls a tiny predicate twice:

    if (isOutsideGameplayArea(this, car_pos))     // call through ILT thunk
        teleportToLastKnownPosition(...)          // the "reset"

The predicate looks like this:

    bool isOutsideGameplayArea(ctx, Vector2 pos) {
        if (!ctx->[0x18])   return false;
        if (!ctx->[0x1210]) return false;
        inside = spatialQuery(pos.x, pos.z, area);   // call <area query>
        return !inside;                              // xor al, 1
    }

and it has exactly two call sites, both inside `FreeRoamClient::onGameModeStep`.
Nothing else in the binary reaches it.

We overwrite its first three bytes with `xor al, al; ret`, so it always returns
"inside" and the respawn branch never runs. The rest of the function is left
untouched, which makes the patch trivially reversible and easy to re-verify.

Update tolerance
----------------
Nothing here uses hard-coded file offsets. The function is located every run by
a wildcarded byte signature plus structural checks:

  * the match must be the start of a real function (present in .pdata),
  * the body must contain `xor al, 1` and end with `add rsp, 0x28; ret`,
  * the head must be the guard chain shown above.

If a future build changes the code shape, the tool refuses to patch and says so
instead of corrupting the executable.

Usage
-----
    python boundarybreak.py --status
    python boundarybreak.py --apply
    python boundarybreak.py --revert
    python boundarybreak.py --apply --exe "C:\\path\\to\\AssettoCorsaEVO.exe" --dry-run

No third-party dependencies. The game must be closed (Windows keeps a running
image locked).
"""

from __future__ import annotations

import argparse
import os
import struct
import sys

DEFAULT_EXE = r"C:\Program Files (x86)\Steam\steamapps\common\Assetto Corsa EVO\AssettoCorsaEVO.exe"

# ---------------------------------------------------------------------------
# signature of the out-of-bounds predicate head (before any patch)
#
#   48 83 EC 28                sub  rsp, 0x28
#   48 83 79 ?? ??             cmp  qword ptr [rcx+disp8], imm8
#   74 ??                      je   <return false>
#   80 B9 ?? ?? ?? ?? ??       cmp  byte ptr [rcx+disp32], imm8
#   74 ??                      je   <return false>
#   C5 FA 10 02 | F3 0F 10 02  vmovss / movss xmm0, dword ptr [rdx]
# ---------------------------------------------------------------------------
HEAD = bytes.fromhex("4883EC28" "4883790000" "7400" "80B90000000000" "7400" "C5FA1002")
HEAD_SSE = bytes.fromhex("4883EC28" "4883790000" "7400" "80B90000000000" "7400" "F30F1002")
WILD = [7, 10, 13, 14, 15, 16, 19]  # byte positions that are variable

# original first 3 bytes (start of `sub rsp, 0x28`) and our replacement
ORIG_HEAD3 = bytes.fromhex("4883EC")
PATCH = bytes.fromhex("32C0C3")  # xor al, al ; ret

TAIL = bytes.fromhex("83C428C3")  # add rsp, 0x28 ; ret
INVERT = bytes.fromhex("3401")    # xor al, 1


class PatchError(Exception):
    """Raised instead of SystemExit so the GUI can show the reason."""


class PE64:
    def __init__(self, path: str):
        self.path = path
        with open(path, "rb") as f:
            self.data = bytearray(f.read())
        if self.data[:2] != b"MZ":
            raise PatchError("not an MZ executable")
        e = struct.unpack_from("<I", self.data, 0x3C)[0]
        if self.data[e:e + 4] != b"PE\0\0":
            raise PatchError("not a PE image")
        coff = e + 4
        machine, nsec = struct.unpack_from("<HH", self.data, coff)
        opt_size = struct.unpack_from("<H", self.data, coff + 16)[0]
        opt = coff + 20
        if struct.unpack_from("<H", self.data, opt)[0] != 0x20B:
            raise PatchError("not a PE32+ (x64) image")
        self.image_base = struct.unpack_from("<Q", self.data, opt + 24)[0]
        self.size_of_image = struct.unpack_from("<I", self.data, opt + 56)[0]
        self.sections = []
        sec = opt + opt_size
        for i in range(nsec):
            o = sec + i * 40
            name = bytes(self.data[o:o + 8]).rstrip(b"\0").decode("latin1")
            vsize, va, rsize, roff = struct.unpack_from("<IIII", self.data, o + 8)
            self.sections.append(dict(name=name, va=va, vsize=vsize, roff=roff, rsize=rsize))

    def section(self, name: str):
        for s in self.sections:
            if s["name"] == name:
                return s
        return None

    def rva_to_off(self, rva: int) -> int:
        for s in self.sections:
            if s["va"] <= rva < s["va"] + max(s["vsize"], s["rsize"]):
                return s["roff"] + (rva - s["va"])
        raise ValueError(f"rva {rva:#x} outside sections")

    def function_starts(self) -> set[int]:
        pd = self.section(".pdata")
        out = set()
        if not pd:
            return out
        for i in range(pd["rsize"] // 12):
            b, e, u = struct.unpack_from("<III", self.data, pd["roff"] + i * 12)
            if b:
                out.add(b)
        return out


def masked_find(data, pattern, wild, anchor_at, anchor_len, start=0, end=None):
    """Find `pattern` allowing the positions listed in `wild` to differ.

    `anchor_at`/`anchor_len` describe a short literal run inside the pattern
    (without wildcards) that we can search for cheaply first.
    """
    end = len(data) if end is None else end
    plen = len(pattern)
    anchor = bytes(pattern[anchor_at:anchor_at + anchor_len])
    hits = []
    pos = start
    while pos < end:
        i = data.find(anchor, pos, end)
        if i < 0:
            break
        cand = i - anchor_at
        if cand >= start and cand + plen <= end:
            ok = True
            for k in range(plen):
                if k in wild:
                    continue
                if data[cand + k] != pattern[k]:
                    ok = False
                    break
            if ok:
                hits.append(cand)
        pos = i + 1
    return hits


def locate(pe: PE64):
    """Return (file_offset, rva, state) for the predicate, or raise."""
    text = pe.section(".text")
    starts = pe.function_starts()
    lo, hi = text["roff"], text["roff"] + text["rsize"]

    found = []
    for pat in (HEAD, HEAD_SSE):
        found += masked_find(pe.data, pat, WILD, 4, 3, lo, hi)
    found = sorted(set(found))

    clean = []
    for off in found:
        rva = text["va"] + (off - lo)
        if rva not in starts:
            continue
        body = bytes(pe.data[off:off + 0x80])
        if INVERT not in body:
            continue
        if TAIL not in body:
            continue
        clean.append(off)

    if len(clean) == 1:
        off = clean[0]
        return off, text["va"] + (off - lo), "clean"

    # already patched? look for our bytes followed by the remainder of the head
    patched = []
    needle = PATCH + b"\x28"  # "32 C0 C3 28" - 4th original byte is untouched
    pos = lo
    while True:
        i = pe.data.find(needle, pos, hi)
        if i < 0:
            break
        rva = text["va"] + (i - lo)
        if rva in starts:
            body = bytes(pe.data[i:i + 0x80])
            if TAIL in body and b"\x48\x83\x79" in body:
                patched.append(i)
        pos = i + 1
    if len(patched) == 1:
        off = patched[0]
        return off, text["va"] + (off - lo), "patched"

    if not clean and not patched:
        raise PatchError("signature not found - game updated? Nothing was changed.")
    raise PatchError(
        f"ambiguous match ({len(clean)} clean / {len(patched)} patched). Nothing was changed."
    )


def _open(path: str):
    """Open the image and locate the predicate. Returns (pe, offset, rva, state)."""
    if not os.path.isfile(path):
        raise PatchError(f"executable not found: {path}")
    pe = PE64(path)
    off, rva, state = locate(pe)
    return pe, off, rva, state


def _write3(path: str, off: int, data: bytes) -> None:
    """Write three bytes in place (no temp file: nothing else needs rewriting)."""
    try:
        with open(path, "r+b") as f:
            f.seek(off)
            f.write(data)
    except PermissionError:
        raise PatchError("cannot write the executable - is the game running?")


def inspect(path: str) -> dict:
    """Locate the predicate and report its state without touching the file."""
    pe, off, rva, state = _open(path)
    return {
        "path": path,
        "image_base": pe.image_base,
        "size": len(pe.data),
        "rva": rva,
        "offset": off,
        "state": state,
        "head": bytes(pe.data[off:off + 3]).hex(),
    }


def apply(path: str, dry_run: bool = False, log=print) -> dict:
    """Overwrite the predicate head with `xor al, al ; ret`."""
    pe, off, rva, state = _open(path)
    log(f"exe        : {path}")
    log(f"image base : {pe.image_base:#x}")
    log(f"predicate  : RVA {rva:#x}  (file offset {off:#x})")
    log(f"state      : {state}")

    if state == "patched":
        log("already patched, nothing to do")
        return {"changed": False, "state": "patched"}
    if dry_run:
        log(f"[dry-run] would write {PATCH.hex()} over {bytes(pe.data[off:off + 3]).hex()}")
        return {"changed": False, "state": state, "dry_run": True}
    if bytes(pe.data[off:off + 3]) != ORIG_HEAD3:
        raise PatchError("unexpected bytes at function start - nothing written")
    _write3(path, off, PATCH)
    log(f"patched: wrote {PATCH.hex()} (xor al, al ; ret)")
    return {"changed": True, "state": "patched"}


def revert(path: str, dry_run: bool = False, log=print) -> dict:
    """Restore the original `sub rsp, 0x28` bytes."""
    pe, off, rva, state = _open(path)
    log(f"exe        : {path}")
    log(f"predicate  : RVA {rva:#x}  (file offset {off:#x})")
    log(f"state      : {state}")

    if state == "clean":
        log("not patched, nothing to do")
        return {"changed": False, "state": "clean"}
    if dry_run:
        log(f"[dry-run] would restore {ORIG_HEAD3.hex()}")
        return {"changed": False, "state": state, "dry_run": True}
    if bytes(pe.data[off:off + 3]) != PATCH:
        raise PatchError("unexpected bytes at function start - nothing written")
    _write3(path, off, ORIG_HEAD3)
    log(f"reverted: restored {ORIG_HEAD3.hex()} (sub rsp, 0x28)")
    return {"changed": True, "state": "clean"}


def main() -> int:
    ap = argparse.ArgumentParser(description="Disable AC EVO Eifel out-of-bounds respawn")
    ap.add_argument("--exe", default=os.environ.get("AC_EVO_EXE", DEFAULT_EXE))
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--revert", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    try:
        if a.status:
            info = inspect(a.exe)
            print(f"exe        : {info['path']}")
            print(f"image base : {info['image_base']:#x}")
            print(f"predicate  : RVA {info['rva']:#x}  (file offset {info['offset']:#x})")
            print(f"state      : {info['state']}")
        elif a.apply:
            apply(a.exe, dry_run=a.dry_run)
        else:
            revert(a.exe, dry_run=a.dry_run)
    except PatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
