#!/usr/bin/env python3
"""
Step 1 of acevo-eifel-boundarybreak: remove the Eifel "map border" wall meshes.

The red-striped wall that wraps the free-roam map is plain geometry:

    content\\tracks\\eifel\\objects\\invisible_walls\\perimeter_wall.mesh
    content\\tracks\\eifel\\objects\\invisible_walls\\perimeter_wall_gp.mesh

Its collision comes from the same mesh (the scene node carries a degenerate
ColliderData), so swapping the geometry away removes both the wall and the
invisible barrier it doubles as.

How the patch works
-------------------
content.kspkg is append-only: file blobs, then one or two 32 MB metadata tables
at the end. Each entry is 0x100 bytes:

    char   path[0xE0]
    int32  align
    int16  flags        (1 = directory, 0x100 = XOR-ciphered)
    int16  path_len
    uint64 fnv1a64(path)
    uint64 size
    uint64 offset

Blobs whose flags contain 0x100 are XOR'd with the static key
0x9F9721A97D1135C1.

Instead of rewriting the archive (98 GB) or its metadata, this tool performs a
byte-length-preserving in-place replacement: the new mesh is padded up to the
original size with a protobuf unknown field (ignored by every protobuf
parser). Nothing about the archive layout changes, so both metadata tables and
every other asset stay exactly as they were, and the patch is reversible.

Usage
-----
    python kspkg_patch.py --status
    python kspkg_patch.py --apply
    python kspkg_patch.py --revert
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys

DEFAULT_PKG = r"C:\Program Files (x86)\Steam\steamapps\common\Assetto Corsa EVO\content.kspkg"

XOR_KEY = bytes.fromhex("c135117da921979f")  # 0x9F9721A97D1135C1, little endian
TABLE_SIZE = 0x2000000
ENTRY_SIZE = 0x100
FLAG_DIR = 1
FLAG_XOR = 0x100

TARGETS = [
    r"content\tracks\eifel\objects\invisible_walls\perimeter_wall.mesh",
    r"content\tracks\eifel\objects\invisible_walls\perimeter_wall_gp.mesh",
]
# A tiny, known-good mesh we borrow as the replacement geometry.
REPLACEMENT = r"content\tracks\eifel\objects\interactive_locations\wall_plane_2x2.mesh"

PAD_FIELD = 4095  # unknown protobuf field number used for padding

HERE = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(HERE, "backups")
MANIFEST = os.path.join(BACKUP_DIR, "manifest.json")


def fnv1a64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def xor_bytes(data: bytes) -> bytes:
    n = len(data)
    rep = (XOR_KEY * (n // 8 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(rep, "little")).to_bytes(n, "little")


class Entry:
    __slots__ = ("path", "flags", "fnv", "size", "offs")

    def __init__(self, raw: bytes):
        self.path = b""
        plen = struct.unpack_from("<h", raw, 0xE6)[0]
        self.fnv = struct.unpack_from("<Q", raw, 0xE8)[0]
        self.size = struct.unpack_from("<Q", raw, 0xF0)[0]
        self.offs = struct.unpack_from("<Q", raw, 0xF8)[0]
        self.flags = struct.unpack_from("<h", raw, 0xE4)[0]
        if 0 < plen <= 0xE0:
            self.path = raw[:plen]

    @property
    def is_dir(self):
        return bool(self.flags & FLAG_DIR)

    @property
    def xored(self):
        return bool(self.flags & FLAG_XOR)


class Package:
    def __init__(self, path: str, writable: bool = False):
        self.path = path
        self.size = os.path.getsize(path)
        self.fh = open(path, "r+b" if writable else "rb")
        self.index = {}
        for n in range(1, 5):
            off = self.size - n * TABLE_SIZE
            if off < 0:
                break
            self.fh.seek(off)
            dec = xor_bytes(self.fh.read(TABLE_SIZE))
            good = 0
            for i in range(64):
                e = Entry(dec[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE])
                if e.fnv and e.path and all(32 <= c < 127 for c in e.path) and b"\\" in e.path:
                    good += 1
            if good < 32:
                continue
            for i in range(TABLE_SIZE // ENTRY_SIZE):
                e = Entry(dec[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE])
                if not e.fnv:
                    break
                if e.path:
                    self.index.setdefault(e.path.lower(), e)

    def read(self, e: Entry) -> bytes:
        self.fh.seek(e.offs)
        data = self.fh.read(e.size)
        return xor_bytes(data) if e.xored else data


def pad_protobuf(data: bytes, size: int) -> bytes:
    """Grow `data` to `size` bytes by appending one unknown protobuf field."""
    if len(data) > size:
        raise ValueError(f"replacement ({len(data)}) larger than original ({size})")
    need = size - len(data)
    if need == 0:
        return data
    key = bytearray()
    v = (PAD_FIELD << 3) | 2
    while True:
        b = v & 0x7F
        v >>= 7
        key.append(b | (0x80 if v else 0))
        if not v:
            break
    for extra in range(len(key) + 1, len(key) + 6):
        payload = need - extra
        if payload <= 0:
            break
        lv = bytearray()
        v = payload
        while True:
            b = v & 0x7F
            v >>= 7
            lv.append(b | (0x80 if v else 0))
            if not v:
                break
        if len(key) + len(lv) + payload == need:
            return data + bytes(key) + bytes(lv) + b"\x00" * payload
    raise RuntimeError("could not pad")


def load_manifest() -> dict:
    if os.path.exists(MANIFEST):
        with open(MANIFEST) as f:
            return json.load(f)
    return {}


def save_manifest(m: dict):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    with open(MANIFEST, "w") as f:
        json.dump(m, f, indent=1)


def backup_name(path: str) -> str:
    return path.replace("\\", "_").replace("/", "_")


def main() -> int:
    ap = argparse.ArgumentParser(description="remove the Eifel map-border wall meshes")
    ap.add_argument("--pkg", default=os.environ.get("AC_EVO_PKG", DEFAULT_PKG))
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--revert", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not os.path.isfile(a.pkg):
        raise SystemExit(f"package not found: {a.pkg}")

    writable = (a.apply or a.revert) and not a.dry_run
    try:
        pkg = Package(a.pkg, writable=writable)
    except PermissionError:
        raise SystemExit("content.kspkg is locked - close Assetto Corsa EVO and retry")
    repl_e = pkg.index.get(REPLACEMENT.lower().encode())
    if not repl_e:
        raise SystemExit(f"replacement mesh missing from package: {REPLACEMENT}")
    repl = pkg.read(repl_e)

    print(f"package  : {a.pkg}")
    print(f"entries  : {len(pkg.index)} (index)")
    print(f"template : {REPLACEMENT} ({len(repl)} bytes)")
    print()

    manifest = load_manifest()
    plan = []
    for path in TARGETS:
        e = pkg.index.get(path.lower().encode())
        if not e:
            print(f"  [skip] not in package: {path}")
            continue
        cur = pkg.read(e)
        key = path.lower()
        patched = cur[:len(repl)] == repl and len(cur) == e.size
        plan.append((path, e, patched))
        print(f"  {'patched' if patched else 'clean  '}  {e.size:>9} B @ {e.offs:#012x}  {path}")

    if a.status:
        return 0

    if a.apply:
        for path, e, patched in plan:
            if patched:
                print(f"  already patched: {path}")
                continue
            new = pad_protobuf(repl, e.size)
            if len(new) != e.size:
                raise SystemExit("internal error: size mismatch")
            if a.dry_run:
                print(f"  [dry-run] would replace {path} ({e.size} B)")
                continue
            os.makedirs(BACKUP_DIR, exist_ok=True)
            bpath = os.path.join(BACKUP_DIR, backup_name(path))
            with open(bpath, "wb") as f:
                f.write(cur := pkg.read(e))
            manifest[path.lower()] = {
                "path": path, "offset": e.offs, "size": e.size,
                "xored": e.xored, "sha1": hashlib.sha1(cur).hexdigest(),
                "backup": os.path.basename(bpath),
            }
            save_manifest(manifest)
            pkg.fh.seek(e.offs)
            pkg.fh.write(xor_bytes(new) if e.xored else new)
            print(f"  patched: {path}")
        return 0

    if a.revert:
        for path, e, patched in plan:
            rec = manifest.get(path.lower())
            if not patched:
                print(f"  not patched: {path}")
                continue
            if not rec:
                raise SystemExit(f"no backup recorded for {path}")
            if rec["offset"] != e.offs or rec["size"] != e.size:
                raise SystemExit(f"layout changed for {path}; cannot safely revert")
            bpath = os.path.join(BACKUP_DIR, rec["backup"])
            with open(bpath, "rb") as f:
                orig = f.read()
            if hashlib.sha1(orig).hexdigest() != rec["sha1"]:
                raise SystemExit(f"backup checksum mismatch for {path}")
            if a.dry_run:
                print(f"  [dry-run] would restore {path}")
                continue
            pkg.fh.seek(e.offs)
            pkg.fh.write(xor_bytes(orig) if e.xored else orig)
            print(f"  restored: {path}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
