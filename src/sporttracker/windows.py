import ctypes
from contextlib import contextmanager
from pathlib import Path
import os
import subprocess
from ctypes import wintypes


@contextmanager
def process_lock(path: Path, *, wait: bool = False):
    """Yield whether an exclusive process lock was acquired."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as target:
        target.seek(0, os.SEEK_END)
        if target.tell() == 0:
            target.write(b"\0")
            target.flush()
        target.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                mode = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK
                msvcrt.locking(target.fileno(), mode, 1)
            except OSError as exc:
                if exc.errno not in (13, 36):
                    raise
                yield False
                return
            try:
                yield True
            finally:
                target.seek(0)
                msvcrt.locking(target.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            
            try:
                mode = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
                fcntl.flock(target.fileno(), mode)
            except BlockingIOError:
                yield False
                return
            yield True


class PowerStatus(ctypes.Structure):
    _fields_ = [
        ("ac_line", wintypes.BYTE),
        ("battery_flag", wintypes.BYTE),
        ("battery_percent", wintypes.BYTE),
        ("system_status", wintypes.BYTE),
        ("battery_lifetime", wintypes.DWORD),
        ("battery_full_lifetime", wintypes.DWORD),
    ]


def on_battery() -> bool:
    if os.name != "nt":
        return False
    state = PowerStatus()
    return bool(ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(state))) and state.ac_line == 0


def wake_scanner(root: Path) -> bool:
    if os.name != "nt":
        return False
    scheduler = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "schtasks.exe"
    try:
        result = subprocess.run(
            [str(scheduler), "/Run", "/TN", "SportTracker-Scan"],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
