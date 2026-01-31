import atexit
import os
from datetime import datetime
from typing import Optional


class InstanceLockError(RuntimeError):
    pass


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            OpenProcess = kernel32.OpenProcess
            OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            OpenProcess.restype = wintypes.HANDLE

            GetExitCodeProcess = kernel32.GetExitCodeProcess
            GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            GetExitCodeProcess.restype = wintypes.BOOL

            CloseHandle = kernel32.CloseHandle
            CloseHandle.argtypes = [wintypes.HANDLE]
            CloseHandle.restype = wintypes.BOOL

            handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                CloseHandle(handle)

        os.kill(pid, 0)
        return True
    except BaseException:
        return False


def acquire_lock(lock_path: str) -> str:
    """
    Creates a lock file with the current PID.
    If a lock already exists and the PID is alive, raises InstanceLockError.
    If the lock is stale, it will be replaced.
    """
    lock_path = os.path.abspath(lock_path)

    def write_lock():
        content = f"{os.getpid()}\n{datetime.utcnow().isoformat()}Z\n"
        with open(lock_path, "x", encoding="utf-8") as f:
            f.write(content)

    try:
        write_lock()
    except FileExistsError:
        existing_pid: Optional[int] = None
        try:
            with open(lock_path, "r", encoding="utf-8") as f:
                first = (f.readline() or "").strip()
                existing_pid = int(first) if first.isdigit() else None
        except Exception:
            existing_pid = None

        if existing_pid and _pid_exists(existing_pid):
            raise InstanceLockError(
                f"Another bot instance is running (pid={existing_pid}). Stop it and try again."
            )

        # Stale lock: remove and retry once
        try:
            os.remove(lock_path)
        except OSError:
            pass
        write_lock()

    def _cleanup():
        try:
            os.remove(lock_path)
        except OSError:
            pass

    atexit.register(_cleanup)
    return lock_path
