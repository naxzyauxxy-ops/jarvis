"""Desktop actions executed on behalf of Jarvis. Permission checks happen in brain.tools."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

import psutil

MAX_READ = 200_000
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def list_dir(path: Path, limit: int = 200) -> str:
    if not path.exists():
        return f"Not found: {path}"
    if path.is_file():
        st = path.stat()
        return f"{path} (file, {st.st_size} bytes)"
    rows = []
    for i, entry in enumerate(sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))):
        if i >= limit:
            rows.append(f"… ({limit} shown)")
            break
        try:
            size = "" if entry.is_dir() else f" {entry.stat().st_size}B"
        except OSError:
            size = ""
        rows.append(("[dir] " if entry.is_dir() else "      ") + entry.name + size)
    return f"{path}\n" + ("\n".join(rows) if rows else "(empty)")


def read_text(path: Path, max_bytes: int = MAX_READ) -> str:
    with path.open("rb") as f:
        data = f.read(max_bytes + 1)
    text = data[:max_bytes].decode("utf-8", "replace")
    if len(data) > max_bytes:
        text += f"\n… [truncated at {max_bytes} bytes]"
    return text


def write_text(path: Path, content: str, append: bool = False) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as f:
        f.write(content)
    return f"{'Appended' if append else 'Wrote'} {len(content)} chars to {path}"


def move(src: Path, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return f"Moved {src} -> {dst}"


def copy(src: Path, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)
    return f"Copied {src} -> {dst}"


def delete_to_recycle_bin(path: Path) -> str:
    if not path.exists():
        return f"Not found: {path}"
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                        ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

        FO_DELETE, FOF_ALLOWUNDO, FOF_NOCONFIRMATION, FOF_SILENT, FOF_NOERRORUI = 3, 0x40, 0x10, 0x4, 0x400
        op = SHFILEOPSTRUCTW(None, FO_DELETE, str(path) + "\0", None,
                             FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI, False, None, None)
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc != 0:
            raise OSError(f"SHFileOperation failed ({rc})")
        return f"Moved {path} to the Recycle Bin"
    trash = Path.home() / ".local" / "share" / "Trash" / "files"
    trash.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(trash / path.name))
    return f"Moved {path} to {trash}"


def top_processes(n: int = 15, sort: str = "memory") -> str:
    procs = []
    for p in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
        try:
            procs.append((p.info["pid"], p.info["name"] or "?", p.info["memory_info"].rss if p.info["memory_info"] else 0,
                          p.info["cpu_percent"] or 0.0))
        except (psutil.Error, AttributeError):
            continue
    key = (lambda r: r[3]) if sort == "cpu" else (lambda r: r[2])
    procs.sort(key=key, reverse=True)
    lines = [f"{pid:>7}  {name[:32]:<32} {rss / 1_048_576:8.1f} MB  {cpu:5.1f}% CPU" for pid, name, rss, cpu in procs[:n]]
    return "PID      NAME                              MEMORY      CPU\n" + "\n".join(lines)


def kill_process(target: str) -> str:
    killed = []
    pids = []
    if target.isdigit():
        pids = [int(target)]
    else:
        t = target.lower().removesuffix(".exe")
        pids = [p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower().removesuffix(".exe") == t]
    me = os.getpid()
    for pid in pids:
        if pid == me:
            continue
        try:
            p = psutil.Process(pid)
            name = p.name()
            p.terminate()
            killed.append(f"{name} ({pid})")
        except psutil.Error as e:
            killed.append(f"{pid}: {e}")
    return ("Terminated: " + ", ".join(killed)) if killed else f"No process matched '{target}'"


def find_start_menu_app(name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    name_l = name.lower()
    dirs = [Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
            Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "Microsoft/Windows/Start Menu/Programs"]
    best = None
    for d in dirs:
        if not d.exists():
            continue
        for lnk in d.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem == name_l:
                return lnk
            if name_l in stem and (best is None or len(stem) < len(best.stem)):
                best = lnk
    return best


def launch(target: Path | str, args: list[str] | None = None) -> str:
    target = str(target)
    if sys.platform == "win32":
        if args:
            subprocess.Popen([target, *args], creationflags=0x00000008)  # DETACHED_PROCESS
        else:
            os.startfile(target)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open" if not args else target, *(args or [target])], start_new_session=True)
    return f"Launched {target}"


def open_url(url: str) -> str:
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("Only http(s) URLs may be opened")
    webbrowser.open(url)
    return f"Opened {url}"


async def run_shell(command: str, shell: str = "powershell", timeout: float = 120, cwd: str | None = None) -> str:
    if sys.platform == "win32":
        if shell == "cmd":
            argv = ["cmd.exe", "/d", "/s", "/c", command]
        else:
            exe = shutil.which("pwsh") or "powershell.exe"
            argv = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
    else:
        argv = ["/bin/bash", "-lc", command]
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=cwd,
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        kill_tree(proc.pid)
        return f"[timed out after {timeout:.0f}s]"
    text = out.decode("utf-8", "replace")
    if len(text) > 20_000:
        text = text[:10_000] + "\n…[output truncated]…\n" + text[-8_000:]
    return f"[exit {proc.returncode}]\n{text}"


def kill_tree(pid: int) -> None:
    try:
        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for c in children:
            try:
                c.kill()
            except psutil.Error:
                pass
        parent.kill()
    except psutil.Error:
        pass
