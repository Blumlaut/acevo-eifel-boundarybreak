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

Backups of the original meshes are written to
%LOCALAPPDATA%\\acevo-eifel-boundarybreak\\backups (override with AC_EVO_BACKUPS).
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

# shown whenever a revert cannot be completed; Steam restores the depot files
STEAM_FIX = ("Steam: right-click Assetto Corsa EVO -> Properties -> Installed Files "
             "-> Verify integrity of game files.")

HERE = os.path.dirname(os.path.abspath(__file__))
# older versions of this tool kept backups next to the script; keep reading them
LEGACY_BACKUP_DIR = os.path.join(HERE, "backups")


class PatchError(Exception):
    """Raised instead of SystemExit so the GUI can show the reason."""


def backup_root() -> str:
    """Persistent location for the original mesh blobs and their manifest."""
    env = os.environ.get("AC_EVO_BACKUPS")
    if env:
        return os.path.abspath(env)
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "acevo-eifel-boundarybreak", "backups")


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
    """Merge the current manifest with any legacy one, remembering where it came from."""
    out = {}
    for d in (backup_root(), LEGACY_BACKUP_DIR):
        p = os.path.join(d, "manifest.json")
        if not os.path.isfile(p):
            continue
        try:
            with open(p) as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        for k, rec in m.items():
            if k in out:
                continue
            rec = dict(rec)
            rec.setdefault("backup_dir", d)
            out[k] = rec
    return out


def save_manifest(m: dict):
    os.makedirs(backup_root(), exist_ok=True)
    with open(os.path.join(backup_root(), "manifest.json"), "w") as f:
        json.dump(m, f, indent=1)


def backup_name(path: str) -> str:
    return path.replace("\\", "_").replace("/", "_")


def execute(pkg_path: str, action: str, dry_run: bool = False, log=print) -> dict:
    """Run `status` / `apply` / `revert` against `pkg_path`.

    Returns a dict describing the package and the state of every target.
    Raises PatchError when it refuses to act.
    """
    if action not in ("status", "apply", "revert"):
        raise ValueError(f"unknown action {action!r}")
    if not os.path.isfile(pkg_path):
        raise PatchError(f"package not found: {pkg_path}")

    writable = action in ("apply", "revert") and not dry_run
    try:
        pkg = Package(pkg_path, writable=writable)
    except PermissionError:
        raise PatchError("content.kspkg is locked - is the game running?")
    except OSError as e:
        raise PatchError(f"cannot open {pkg_path}: {e}")

    try:
        repl_e = pkg.index.get(REPLACEMENT.lower().encode())
        if not repl_e:
            raise PatchError(f"replacement mesh missing from package: {REPLACEMENT}")
        repl = pkg.read(repl_e)

        log(f"package  : {pkg_path}")
        log(f"entries  : {len(pkg.index)} (index)")
        log(f"template : {REPLACEMENT} ({len(repl)} bytes)")
        log("")

        manifest = load_manifest()
        plan = []
        for path in TARGETS:
            e = pkg.index.get(path.lower().encode())
            if not e:
                log(f"  [skip] not in package: {path}")
                plan.append({"path": path, "in_package": False, "patched": None,
                             "size": 0, "offset": 0})
                continue
            cur = pkg.read(e)
            patched = cur[:len(repl)] == repl and len(cur) == e.size
            rec = manifest.get(path.lower())
            backup_file = os.path.join(rec.get("backup_dir") or backup_root(), rec.get("backup", "")) \
                if rec else ""
            revertable = bool(rec and rec.get("offset") == e.offs
                              and rec.get("size") == e.size
                              and os.path.isfile(backup_file))
            plan.append({"path": path, "in_package": True, "patched": patched,
                         "revertable": revertable,
                         "size": e.size, "offset": e.offs, "xored": e.xored})
            note = "" if (not patched or revertable) else "  (no backup - revert needs Steam)"
            log(f"  {'patched' if patched else 'clean  '}  {e.size:>9} B @ {e.offs:#012x}"
                f"  {path}{note}")

        result = {
            "path": pkg_path,
            "action": action,
            "entries": len(pkg.index),
            "template": REPLACEMENT,
            "template_size": len(repl),
            "targets": plan,
            "changed": False,
        }

        if action == "status":
            return result

        if action == "apply":
            for item in plan:
                if not item["in_package"]:
                    continue
                e = pkg.index[item["path"].lower().encode()]
                if item["patched"]:
                    if item.get("revertable"):
                        log(f"  already patched: {item['path']}")
                    else:
                        log(f"  already patched, no backup recorded: {item['path']}")
                        log(f"    this tool cannot revert it. {STEAM_FIX}")
                    continue
                new = pad_protobuf(repl, e.size)
                if len(new) != e.size:
                    raise PatchError("internal error: size mismatch")
                if dry_run:
                    log(f"  [dry-run] would replace {item['path']} ({e.size} B)")
                    continue
                cur = pkg.read(e)
                root = backup_root()
                os.makedirs(root, exist_ok=True)
                bpath = os.path.join(root, backup_name(item["path"]))
                with open(bpath, "wb") as f:
                    f.write(cur)
                manifest[item["path"].lower()] = {
                    "path": item["path"], "offset": e.offs, "size": e.size,
                    "xored": bool(e.xored), "sha1": hashlib.sha1(cur).hexdigest(),
                    "backup": os.path.basename(bpath), "backup_dir": root,
                }
                save_manifest(manifest)
                pkg.fh.seek(e.offs)
                pkg.fh.write(xor_bytes(new) if e.xored else new)
                result["changed"] = True
                log(f"  patched: {item['path']}")
            if result["changed"]:
                pkg.fh.flush()
                os.fsync(pkg.fh.fileno())
            return result

        # revert
        for item in plan:
            if not item["in_package"]:
                continue
            e = pkg.index[item["path"].lower().encode()]
            if not item["patched"]:
                log(f"  not patched: {item['path']}")
                continue
            rec = manifest.get(item["path"].lower())
            if not rec:
                raise PatchError(
                    f"no backup recorded for {item['path']}. {STEAM_FIX}")
            if rec["offset"] != e.offs or rec["size"] != e.size:
                raise PatchError(f"layout changed for {item['path']}. {STEAM_FIX}")
            bpath = os.path.join(rec.get("backup_dir") or backup_root(), rec["backup"])
            if not os.path.isfile(bpath):
                raise PatchError(f"backup missing: {bpath}. {STEAM_FIX}")
            with open(bpath, "rb") as f:
                orig = f.read()
            if hashlib.sha1(orig).hexdigest() != rec["sha1"]:
                raise PatchError(f"backup checksum mismatch for {item['path']}. {STEAM_FIX}")
            if dry_run:
                log(f"  [dry-run] would restore {item['path']}")
                continue
            pkg.fh.seek(e.offs)
            pkg.fh.write(xor_bytes(orig) if e.xored else orig)
            result["changed"] = True
            log(f"  restored: {item['path']}")
        if result["changed"]:
            pkg.fh.flush()
            os.fsync(pkg.fh.fileno())
        return result
    finally:
        pkg.fh.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="remove the Eifel map-border wall meshes")
    ap.add_argument("--pkg", default=os.environ.get("AC_EVO_PKG", DEFAULT_PKG))
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--revert", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    action = "status" if a.status else ("apply" if a.apply else "revert")
    try:
        execute(a.pkg, action, dry_run=a.dry_run)
    except PatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
