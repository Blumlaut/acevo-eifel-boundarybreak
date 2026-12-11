#!/usr/bin/env python3
"""
Re-derive (or re-locate after a game update) the AC EVO out-of-bounds respawn
check, and print everything needed to judge whether boundarybreak.py patches
the right thing.

Requires: capstone, numpy      (pip install capstone numpy)

Usage:
    python tools/find_oob_check.py [--exe PATH]
"""
import argparse
import bisect
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import boundarybreak as bb  # noqa: E402

try:
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64
    import numpy as np
except ImportError as e:
    raise SystemExit(f"this analysis tool needs: pip install capstone numpy   ({e})")


def find_string_rva(pe, needle: bytes):
    out, pos = [], 0
    while True:
        i = pe.data.find(needle, pos)
        if i < 0:
            return out
        out.append(_off_to_rva(pe, i))
        pos = i + 1


def _off_to_rva(pe, off):
    for s in pe.sections:
        if s["roff"] <= off < s["roff"] + s["rsize"]:
            return s["va"] + (off - s["roff"])
    raise ValueError("offset outside sections")


def xrefs_to_rva(pe, target_rva):
    """All places where a disp32 immediately follows and resolves to target."""
    t = pe.section(".text")
    arr = np.frombuffer(bytes(pe.data[t["roff"]:t["roff"] + t["rsize"]]), dtype=np.uint8)
    win = np.lib.stride_tricks.sliding_window_view(arr, 4).view(np.uint32).ravel()
    end = t["va"] + np.arange(len(win), dtype=np.int64) + 4
    tgt = end + win.astype(np.int32).astype(np.int64)
    return [int(t["va"] + i) for i in np.nonzero(tgt == target_rva)[0]]


def callers_of_rva(pe, target_rva):
    t = pe.section(".text")
    buf = bytes(pe.data[t["roff"]:t["roff"] + t["rsize"]])
    out, i = [], buf.find(b"\xe8")
    while i >= 0 and i + 5 <= len(buf):
        rel = struct.unpack_from("<i", buf, i + 1)[0]
        if t["va"] + i + 5 + rel == target_rva:
            out.append(t["va"] + i)
        i = buf.find(b"\xe8", i + 1)
    return out


def jmps_to(pe, target_rva):
    t = pe.section(".text")
    buf = bytes(pe.data[t["roff"]:t["roff"] + t["rsize"]])
    out, i = [], buf.find(b"\xe9")
    while i >= 0 and i + 5 <= len(buf):
        rel = struct.unpack_from("<i", buf, i + 1)[0]
        if t["va"] + i + 5 + rel == target_rva:
            out.append(t["va"] + i)
        i = buf.find(b"\xe9", i + 1)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", default=os.environ.get("AC_EVO_EXE", bb.DEFAULT_EXE))
    a = ap.parse_args()

    pe = bb.PE64(a.exe)
    md = Cs(CS_ARCH_X86, CS_MODE_64)

    pd = pe.section(".pdata")
    funcs = []
    for i in range(pd["rsize"] // 12):
        b, e, u = struct.unpack_from("<III", pe.data, pd["roff"] + i * 12)
        if b:
            funcs.append((b, e))
    funcs.sort()
    starts = [f[0] for f in funcs]

    def fn_of(rva):
        i = bisect.bisect_right(starts, rva) - 1
        return funcs[i] if i >= 0 and funcs[i][0] <= rva < funcs[i][1] else None

    print("=" * 78)
    print("AC EVO out-of-bounds respawn - analysis report")
    print("=" * 78)
    print(f"exe        : {a.exe}")
    print(f"image base : {pe.image_base:#x}   size of image {pe.size_of_image:#x}")
    print()

    print("[1] the documented-but-dead config switch")
    for needle in (b"Enable to respawn the player when outside the gameplay area",
                   b"gameplay_area\x00\x00\x00free_roam"):
        for rva in find_string_rva(pe, needle):
            print(f"    string {rva:#x}  {needle[:54]!r}")
            for x in xrefs_to_rva(pe, rva):
                f = fn_of(x)
                print(f"        referenced at {x:#x}"
                      + (f"  inside fn {f[0]:#x}-{f[1]:#x}" if f else ""))
    print("    -> only the registration function touches it; no reader exists in")
    print("       the release build. That is why --gameplay_area=false does nothing.")
    print()

    try:
        off, rva, state = bb.locate(pe)
    except bb.PatchError as e:
        print(f"    locate failed: {e}")
        print("    -> nothing to analyse; the code shape changed in this build.")
        return 1
    f = fn_of(rva)
    print("[2] out-of-bounds predicate (located by signature)")
    print(f"    RVA {rva:#x}   file offset {off:#x}   state={state}")
    if f:
        print(f"    .pdata function range {f[0]:#x}-{f[1]:#x} ({f[1]-f[0]} bytes)")
    print()

    print("[3] control flow")
    span = min(0x60, (f[1] - rva) if f else 0x60)
    for ins in md.disasm(bytes(pe.data[off:off + span]), rva):
        print(f"    {ins.address:#08x}  {ins.mnemonic:8s} {ins.op_str}")
    print("    `xor al, 1` inverts the spatial query, so the predicate returns")
    print("    TRUE when the car is OUTSIDE the gameplay area.")
    print()

    print("[4] call sites (reached through linker jmp-thunks)")
    sites = set(callers_of_rva(pe, rva))
    for t in jmps_to(pe, rva):
        print(f"    jmp-thunk {t:#x}")
        sites |= set(callers_of_rva(pe, t))
    for c in sorted(sites):
        cf = fn_of(c)
        print(f"    call site {c:#x}  "
              + (f"inside fn {cf[0]:#x}-{cf[1]:#x} +{c-cf[0]:#x}" if cf else "?"))
    print()
    print("    Expected: 2 call sites, both inside the same FreeRoamClient")
    print("    function. If that changed, re-read the surrounding code first.")
    print()

    print("[5] patch")
    print(f"    original head : {bytes(pe.data[off:off+6]).hex()}")
    print(f"    patched  head : {bb.PATCH.hex()}{bytes(pe.data[off+3:off+6]).hex()}"
          "   (xor al, al ; ret)")
    print("    -> always 'inside', so the respawn branch never runs. 3 bytes,")
    print("       fully reversible with --revert.")


if __name__ == "__main__":
    main()
