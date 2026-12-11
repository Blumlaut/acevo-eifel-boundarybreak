#!/usr/bin/env python3
"""
acevo-eifel-boundarybreak - patcher front-end
=============================================

One window, one button. Finds the game, reports whether the border wall and the
out-of-bounds respawn are patched, and toggles between **Patch** and **Revert**.

Both changes come from the command line tools in this repository:

    boundarybreak.py   -> AssettoCorsaEVO.exe   (out-of-bounds respawn)
    kspkg_patch.py     -> content.kspkg         (map-border wall geometry)

Reversible: the exe keeps its original bytes in `--revert`, the meshes are backed
up to %LOCALAPPDATA%\\acevo-eifel-boundarybreak\\backups before they are replaced.

Build a standalone exe with:

    pyinstaller --noconfirm --clean --onefile --windowed ^
        --name ACEVO-Eifel-BoundaryBreak patcher_gui.py
"""
from __future__ import annotations

import argparse
import ctypes
import os
import queue
import re
import struct
import sys
import threading

APP_NAME = "AC EVO - Eifel Boundary Break"
APP_VERSION = "1.0.0"
REPO_URL = "https://github.com/Blumlaut/acevo-eifel-boundarybreak"

GAME_DIR_NAME = "Assetto Corsa EVO"
GAME_EXE = "AssettoCorsaEVO.exe"
GAME_PKG = "content.kspkg"

IS_WINDOWS = sys.platform == "win32"

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import boundarybreak as bb
import kspkg_patch as kp


# ---------------------------------------------------------------------------
# game discovery
# ---------------------------------------------------------------------------
def steam_roots() -> list[str]:
    roots = []
    if IS_WINDOWS:
        try:
            import winreg
        except ImportError:
            winreg = None
        if winreg is not None:
            probes = (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            )
            for hive, key, value in probes:
                try:
                    with winreg.OpenKey(hive, key) as k:
                        path = winreg.QueryValueEx(k, value)[0]
                except OSError:
                    continue
                if path:
                    roots.append(str(path))
    roots += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]
    return list(dict.fromkeys(roots))


def library_dirs(steam_root: str) -> list[str]:
    """Extra library folders from steamapps/libraryfolders.vdf."""
    out = []
    for vdf in (os.path.join(steam_root, "steamapps", "libraryfolders.vdf"),
                os.path.join(steam_root, "config", "libraryfolders.vdf")):
        if not os.path.isfile(vdf):
            continue
        try:
            with open(vdf, encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        out += [m.replace("\\\\", "\\") for m in re.findall(r'"path"\s+"([^"]+)"', text)]
    return out


def find_game_dir() -> str | None:
    """Best-effort lookup: env vars, Steam libraries, then the shipped default."""
    env_dir = os.environ.get("AC_EVO_DIR")
    if env_dir and os.path.isfile(os.path.join(env_dir, GAME_EXE)):
        return os.path.abspath(env_dir)
    env_exe = os.environ.get("AC_EVO_EXE")
    if env_exe and os.path.isfile(env_exe):
        return os.path.dirname(os.path.abspath(env_exe))

    candidates = []
    for root in steam_roots():
        candidates.append(os.path.join(root, "steamapps", "common", GAME_DIR_NAME))
        for lib in library_dirs(root):
            candidates.append(os.path.join(lib, "steamapps", "common", GAME_DIR_NAME))
    candidates.append(os.path.dirname(os.path.abspath(bb.DEFAULT_EXE)))
    for c in candidates:
        if os.path.isfile(os.path.join(c, GAME_EXE)):
            return os.path.abspath(c)
    return None


# ---------------------------------------------------------------------------
# windows odds and ends
# ---------------------------------------------------------------------------
def is_admin() -> bool:
    if not IS_WINDOWS:
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    """Start an elevated copy of ourselves. True means this one should exit."""
    if not IS_WINDOWS:
        return False
    try:
        import subprocess
        if getattr(sys, "frozen", False):
            exe, args = sys.executable, sys.argv[1:]
            workdir = os.path.dirname(os.path.abspath(exe))
        else:
            exe = sys.executable
            args = [os.path.abspath(__file__)] + sys.argv[1:]
            workdir = os.path.dirname(os.path.abspath(__file__))
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, subprocess.list2cmdline(args), workdir, 1)
        return int(rc) > 32
    except Exception:
        return False


if IS_WINDOWS:
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_ulong),
            ("cntUsage", ctypes.c_ulong),
            ("th32ProcessID", ctypes.c_ulong),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_ulong),
            ("cntThreads", ctypes.c_ulong),
            ("th32ParentProcessID", ctypes.c_ulong),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_ulong),
            ("szExeFile", ctypes.c_char * 260),
        ]


def game_running() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE:
            return False
        try:
            entry = PROCESSENTRY32()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
            more = k32.Process32First(snap, ctypes.byref(entry))
            while more:
                if entry.szExeFile.decode("latin1").lower() == GAME_EXE.lower():
                    return True
                more = k32.Process32Next(snap, ctypes.byref(entry))
            return False
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
STATE_TEXT = {
    None: ("checking...", "#777777"),
    "clean": ("not patched", "#777777"),
    "patched": ("patched", "#1f9d55"),
    "partial": ("partially patched", "#b9770e"),
    "unrevertable": ("patched, no backup", "#b9770e"),
    "missing": ("file not found", "#c0392b"),
    "unsupported": ("unsupported build", "#c0392b"),
}


class PatcherApp(tk.Tk):
    def __init__(self, game_dir: str | None):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.minsize(660, 420)

        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.refresh_after = False
        self.thanks_shown = False
        self.states = {"exe": None, "pkg": None}
        self.game_dir = game_dir

        self.var_dir = tk.StringVar(value=game_dir or "")
        self.exe_state = tk.StringVar(value="checking...")
        self.pkg_state = tk.StringVar(value="checking...")

        self._build()
        self.after(60, self._startup)

    # -- layout ------------------------------------------------------------
    def _build(self):
        style = ttk.Style(self)
        for theme in ("vista", "winnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
        style.configure("Primary.TButton", font=("Segoe UI", 11, "bold"), padding=(20, 10))
        style.configure("Head.TLabel", font=("Segoe UI", 13, "bold"))
        style.configure("Dim.TLabel", foreground="#666666")

        root = ttk.Frame(self, padding=14)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)

        ttk.Label(root, text="Boundary Break", style="Head.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 10))

        folder = ttk.Frame(root)
        folder.grid(row=1, column=0, sticky="ew")
        folder.columnconfigure(1, weight=1)
        ttk.Label(folder, text="Game folder").grid(row=0, column=0, padx=(0, 8))
        ttk.Entry(folder, textvariable=self.var_dir).grid(row=0, column=1, sticky="ew")
        ttk.Button(folder, text="Browse...", command=self._browse).grid(row=0, column=2, padx=(8, 0))

        status = ttk.LabelFrame(root, text="State", padding=10)
        status.grid(row=2, column=0, sticky="ew", pady=10)
        status.columnconfigure(1, weight=1)
        ttk.Label(status, text="Border wall (content.kspkg)").grid(row=0, column=0, sticky="w")
        self.pkg_label = ttk.Label(status, textvariable=self.pkg_state)
        self.pkg_label.grid(row=0, column=1, sticky="w", padx=(12, 0))
        ttk.Label(status, text="Respawn (AssettoCorsaEVO.exe)").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.exe_label = ttk.Label(status, textvariable=self.exe_state)
        self.exe_label.grid(row=1, column=1, sticky="w", padx=(12, 0), pady=(4, 0))

        actions = ttk.Frame(root)
        actions.grid(row=3, column=0, sticky="ew")
        self.action_btn = ttk.Button(actions, text="Patch", style="Primary.TButton",
                                     command=self._toggle)
        self.action_btn.pack(side="left")
        self.refresh_btn = ttk.Button(actions, text="Refresh", command=self.refresh)
        self.refresh_btn.pack(side="left", padx=(8, 0))

        log_frame = ttk.Frame(root)
        log_frame.grid(row=4, column=0, sticky="nsew", pady=(10, 0))
        root.rowconfigure(4, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = tk.Text(log_frame, height=11, wrap="word", state="disabled",
                                relief="solid", borderwidth=1)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=bar.set)

        ttk.Label(root, text=REPO_URL, style="Dim.TLabel").grid(
            row=5, column=0, sticky="w", pady=(10, 0))

    # -- startup -----------------------------------------------------------
    def _startup(self):
        self._poll()
        if not self.game_dir:
            self.game_dir = find_game_dir()
            self.var_dir.set(self.game_dir or "")
        if not self.game_dir:
            self._prompt_for_folder()
        self.refresh()

    def _prompt_for_folder(self) -> None:
        """Steam lookup failed - ask the user to point at the install."""
        messagebox.showinfo("Game folder not found",
                            f"Select the folder containing {GAME_EXE}.", parent=self)
        self._browse()

    def _browse(self):
        start = self.var_dir.get().strip() or self.game_dir
        if not start or not os.path.isdir(start):
            start = os.path.join(
                os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                "Steam", "steamapps", "common")
        path = filedialog.askdirectory(parent=self, title="Select the Assetto Corsa EVO folder",
                                       initialdir=start if os.path.isdir(start) else None,
                                       mustexist=True)
        if not path:
            return
        path = os.path.normpath(path)
        while not os.path.isfile(os.path.join(path, GAME_EXE)):
            retry = messagebox.askretrycancel(
                "Wrong folder", f"{GAME_EXE} is not in this folder.", parent=self)
            if not retry:
                return
            path = filedialog.askdirectory(parent=self, title="Select the Assetto Corsa EVO folder",
                                           initialdir=path, mustexist=True)
            if not path:
                return
            path = os.path.normpath(path)
        self.game_dir = path
        self.var_dir.set(path)
        self.refresh()

    # -- worker plumbing ---------------------------------------------------
    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append(payload)
                elif kind == "states":
                    self.states.update(payload)
                    self._render_states()
                elif kind == "error":
                    self._append(f"ERROR: {payload}")
                elif kind == "done":
                    self.busy = False
                    self._render_controls()
                    self._finish(payload)
                    if self.refresh_after:
                        self.refresh_after = False
                        self.refresh()
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _log(self, *parts):
        self.q.put(("log", " ".join(str(p) for p in parts)))

    def _append(self, msg: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _start(self, work, *args):
        if self.busy:
            return
        self.busy = True
        self._render_controls()
        threading.Thread(target=self._worker, args=(work, args), daemon=True).start()

    def _worker(self, work, args):
        result = None
        try:
            result = work(*args)
        except Exception as e:  # noqa: BLE001 - surfaced in the log pane
            self.q.put(("error", str(e) or e.__class__.__name__))
        finally:
            self.q.put(("done", result))

    # -- state -------------------------------------------------------------
    def _current_dir(self) -> str:
        return self.var_dir.get().strip()

    def refresh(self):
        game_dir = self._current_dir()
        if not game_dir or not os.path.isdir(game_dir):
            self.states = {"exe": "missing", "pkg": "missing"}
            self._render_states()
            self._render_controls()
            self._append("No game folder selected - use Browse...")
            return
        self.game_dir = game_dir
        self.states = {"exe": None, "pkg": None}
        self._render_states()
        self._start(self._scan, game_dir)

    def _scan(self, game_dir: str):
        exe = os.path.join(game_dir, GAME_EXE)
        pkg = os.path.join(game_dir, GAME_PKG)

        if os.path.isfile(exe):
            try:
                info = bb.inspect(exe)
                self.q.put(("states", {"exe": info["state"]}))
                self._log(f"exe: RVA {info['rva']:#x}  state={info['state']}")
            except bb.PatchError as e:
                self.q.put(("states", {"exe": "unsupported"}))
                self.q.put(("error", f"exe: {e}"))
        else:
            self.q.put(("states", {"exe": "missing"}))
            self._log(f"exe: not found at {exe}")

        if os.path.isfile(pkg):
            try:
                res = kp.execute(pkg, "status", log=self._log)
                self.q.put(("states", {"pkg": pkg_state(res)}))
            except kp.PatchError as e:
                self.q.put(("states", {"pkg": "unsupported"}))
                self.q.put(("error", f"content.kspkg: {e}"))
        else:
            self.q.put(("states", {"pkg": "missing"}))
            self._log(f"content.kspkg: not found at {pkg}")

    def _should_revert(self) -> bool:
        usable = [s for s in self.states.values()
                  if s in ("clean", "patched", "partial", "unrevertable")]
        return bool(usable) and all(s in ("patched", "partial", "unrevertable")
                                    for s in usable)

    def _render_states(self):
        for key, var, label in (("pkg", self.pkg_state, self.pkg_label),
                                ("exe", self.exe_state, self.exe_label)):
            text, colour = STATE_TEXT.get(self.states[key], STATE_TEXT[None])
            var.set(text)
            label.configure(foreground=colour)

    def _render_controls(self):
        no_folder = not self._current_dir()
        if self.busy:
            self.action_btn.configure(text="Working...", state="disabled")
            self.refresh_btn.configure(state="disabled")
            return
        usable = any(s in ("clean", "patched", "partial", "unrevertable")
                     for s in self.states.values())
        self.action_btn.configure(text="Revert" if self._should_revert() else "Patch",
                                  state="disabled" if (no_folder or not usable) else "normal")
        self.refresh_btn.configure(state="normal")

    # -- actions -----------------------------------------------------------
    def _toggle(self):
        game_dir = self._current_dir()
        if not game_dir:
            self._prompt_for_folder()
            return
        if game_running():
            messagebox.showwarning("Close the game first",
                                   "Please close Assetto Corsa EVO first.", parent=self)
            return
        if not is_admin():
            messagebox.showwarning("Administrator rights required",
                                   "Please restart this application as an administrator.",
                                   parent=self)
            return
        revert = self._should_revert()
        self.refresh_after = True
        self._append("")
        self._append(f"== {'Reverting' if revert else 'Patching'} ==")
        self._start(self._apply, game_dir, revert)

    def _apply(self, game_dir: str, revert: bool) -> dict:
        exe = os.path.join(game_dir, GAME_EXE)
        pkg = os.path.join(game_dir, GAME_PKG)
        errors: list[str] = []
        notes: list[str] = []
        changed = False

        if self.states.get("exe") in ("clean", "patched"):
            try:
                res = (bb.revert if revert else bb.apply)(exe, log=self._log)
                changed = changed or bool(res.get("changed"))
            except bb.PatchError as e:
                errors.append(f"exe: {e}")
                self.q.put(("error", f"exe: {e}"))
        elif self.states.get("exe") == "missing":
            self._log("exe: skipped (file not found)")
        elif self.states.get("exe") is not None:
            self._log(f"exe: skipped ({self.states.get('exe')})")

        pkg_now = self.states.get("pkg")
        if revert and pkg_now == "unrevertable":
            note = "content.kspkg: no backup to revert from - left as is."
            notes.append(note)
            self._log(f"content.kspkg: skipped - {note}")
        elif pkg_now in ("clean", "patched", "partial", "unrevertable"):
            try:
                res = kp.execute(pkg, "revert" if revert else "apply", log=self._log)
                changed = changed or bool(res.get("changed"))
            except kp.PatchError as e:
                errors.append(f"content.kspkg: {e}")
                self.q.put(("error", f"content.kspkg: {e}"))
        elif pkg_now == "missing":
            self._log("content.kspkg: skipped (file not found)")
        elif pkg_now is not None:
            self._log(f"content.kspkg: skipped ({pkg_now})")

        if not errors and not notes:
            self._log("done.")
        return {"changed": changed, "failures": len(errors), "errors": errors,
                "notes": notes, "revert": revert}

    def _finish(self, payload):
        """Never leave a half-reverted install without telling the user what to do."""
        if not isinstance(payload, dict):
            return
        errors = payload.get("errors") or []
        notes = payload.get("notes") or []
        revert = bool(payload.get("revert"))
        if errors:
            text = "\n\n".join(errors)
            if kp.STEAM_FIX not in text:
                text += "\n\n" + kp.STEAM_FIX
            messagebox.showerror(
                "Revert incomplete" if revert else "Patch incomplete",
                text, parent=self)
        elif notes:
            text = "\n\n".join(notes)
            if kp.STEAM_FIX not in text:
                text += "\n\n" + kp.STEAM_FIX
            messagebox.showwarning("Revert incomplete", text, parent=self)
        elif payload.get("changed") and not revert:
            self._thanks()

    def _thanks(self):
        """Shown once, after a successful patch. There is no donation link on purpose."""
        if self.thanks_shown:
            return
        self.thanks_shown = True
        messagebox.showinfo(
            "All done",
            "Patches applied.\n\n"
            "If you like this mod, consider donating to a local animal shelter instead "
            "of spending it on Patreon-exclusive mods.",
            parent=self)


def pkg_state(result: dict) -> str:
    targets = [t for t in result["targets"] if t["in_package"]]
    if not targets:
        return "unsupported"
    patched = [t for t in targets if t["patched"]]
    if not patched:
        return "clean"
    if any(not t.get("revertable") for t in patched):
        return "unrevertable"
    return "patched" if len(patched) == len(targets) else "partial"


# ---------------------------------------------------------------------------
# self test (used by CI to prove the built exe is intact)
# ---------------------------------------------------------------------------
def selftest() -> int:
    problems = []

    try:
        import tkinter as _tk  # noqa: F401
    except Exception as e:  # noqa: BLE001
        problems.append(f"tkinter unavailable: {e}")

    if kp.fnv1a64(b"a") != 0xAF63DC4C8601EC8C:
        problems.append("fnv1a64 mismatch")
    padded = kp.pad_protobuf(b"abc", 64)
    if len(padded) != 64 or not padded.startswith(b"abc"):
        problems.append("pad_protobuf mismatch")
    if len(kp.XOR_KEY) != 8:
        problems.append("xor key length")
    if bb.PATCH != bytes.fromhex("32C0C3") or bb.ORIG_HEAD3 != bytes.fromhex("4883EC"):
        problems.append("patch constants")

    raw = bytearray(0x100)
    name = b"content\\test.mesh"
    raw[:len(name)] = name
    struct.pack_into("<h", raw, 0xE6, len(name))
    struct.pack_into("<Q", raw, 0xE8, 0x1122334455667788)
    struct.pack_into("<Q", raw, 0xF0, 1234)
    struct.pack_into("<Q", raw, 0xF8, 5678)
    entry = kp.Entry(bytes(raw))
    if entry.path != name or entry.size != 1234 or entry.offs != 5678:
        problems.append("Entry parsing")

    probe = bytearray(b"\x00" * 16 + bb.HEAD + b"\x00" * 16)
    for i in bb.WILD:
        probe[16 + i] = 0xA5
    if bb.masked_find(bytes(probe), bb.HEAD, bb.WILD, 4, 3) != [16]:
        problems.append("masked_find")

    for mod, names in ((bb, ("inspect", "apply", "revert")),
                       (kp, ("execute",))):
        for n in names:
            if not callable(getattr(mod, n, None)):
                problems.append(f"{mod.__name__}.{n} missing")

    if problems:
        msg = "selftest failed:\n  " + "\n  ".join(problems)
        try:
            print(msg, file=sys.stderr)
        except Exception:
            pass
        return 1
    try:
        print(f"{APP_NAME} {APP_VERSION}: selftest ok")
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--dir", help="Assetto Corsa EVO install folder")
    ap.add_argument("--no-elevate", action="store_true", help="do not request admin rights")
    ap.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    if a.selftest:
        return selftest()

    if not IS_WINDOWS:
        print("this tool targets Windows", file=sys.stderr)
        return 1

    if not a.no_elevate and not is_admin():
        if relaunch_as_admin():
            return 0

    game_dir = os.path.normpath(a.dir) if a.dir else find_game_dir()
    if game_dir and not os.path.isdir(game_dir):
        game_dir = None

    app = PatcherApp(game_dir)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
