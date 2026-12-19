"""Win32 Job Object process-tree containment, hidden launch flags, Git Bash resolution, and env allowlisting."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from typing import Any, Mapping

QUIET_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
WIN_CREATIONFLAGS = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if os.name == "nt"
    else 0
)
CREATE_SUSPENDED = 0x00000004
STATUS_DLL_INIT_FAILED = {0xC0000142, -1073741502}

WINDOWS_REQUIRED_ENV_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("SystemRoot", r"C:\Windows"),
    ("WINDIR", r"C:\Windows"),
    ("SystemDrive", "C:"),
    ("COMSPEC", r"C:\Windows\System32\cmd.exe"),
    ("PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.VBE;.JS;.JSE;.WSF;.WSH;.MSC"),
    ("OS", "Windows_NT"),
)
WINDOWS_PRESERVED_ENV_KEYS: tuple[str, ...] = (
    "SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "ProgramData", "ProgramFiles",
    "ProgramFiles(x86)", "CommonProgramFiles", "CommonProgramFiles(x86)",
    "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
)
SAFE_CHILD_ENV_ALLOWLIST = frozenset({
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "PATH", "PATHEXT",
    "TEMP", "TMP", "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "OS", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "LANG", "LC_ALL", "TERM",
    "PYTHONUTF8", "PYTHONIOENCODING", "MSYSTEM",
    "GIT_TERMINAL_PROMPT", "GIT_PAGER", "GIT_CONFIG_NOSYSTEM",
})
_SECRET_ENV_KEY_RE = re.compile(r"(?i)(?:KEY|TOKEN|SECRET|PASS(?:WORD|WD)?|CREDENTIAL|COOKIE|AUTH)")


class ContainmentError(RuntimeError):
    """Raised when mandatory Windows Job Object process-tree containment cannot be established."""


_JOB_API_CACHE: tuple[Any, Any] | None = None


def _get_job_apis() -> tuple[Any, Any]:
    global _JOB_API_CACHE
    if _JOB_API_CACHE is not None:
        return _JOB_API_CACHE
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, res_t, arg_t in (
        ("CreateJobObjectW", wintypes.HANDLE, [ctypes.c_void_p, wintypes.LPCWSTR]),
        ("SetInformationJobObject", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]),
        ("AssignProcessToJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE]),
        ("TerminateJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT]),
        ("OpenProcess", wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]),
        ("CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
    ):
        fn = getattr(api, name)
        fn.restype, fn.argtypes = res_t, arg_t

    resume_fn = None
    try:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        ntdll.NtResumeProcess.restype = ctypes.c_long
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        resume_fn = ntdll.NtResumeProcess
    except Exception:
        resume_fn = None
    _JOB_API_CACHE = (api, resume_fn)
    return _JOB_API_CACHE


class WindowsJob:
    """Kill-on-close Win32 Job Object containing an entire spawned process tree."""

    def __init__(self, api: Any, handle: int, resume_fn: Any = None) -> None:
        self._api = api
        self._job: int | None = handle
        self._resume_fn = resume_fn

    @property
    def can_suspend(self) -> bool:
        return bool(self._job and self._resume_fn is not None)

    @classmethod
    def create(cls) -> WindowsJob | None:
        if os.name != "nt":
            return None
        try:
            class Limits(ctypes.Structure):
                _fields_ = [
                    ("cpu", ctypes.c_int64 * 2),
                    ("flags", wintypes.DWORD),
                    ("low", ctypes.c_size_t),
                    ("high", ctypes.c_size_t),
                    ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t),
                    ("priority", wintypes.DWORD),
                    ("schedule", wintypes.DWORD),
                ]

            class Extended(ctypes.Structure):
                _fields_ = [
                    ("basic", Limits),
                    ("io", ctypes.c_uint64 * 6),
                    ("memory", ctypes.c_size_t * 4),
                ]

            api, resume_fn = _get_job_apis()
            job = api.CreateJobObjectW(None, None)
            if not job:
                return None
            try:
                limits = Extended()
                # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE terminates all descendants when handle closes.
                limits.basic.flags = 0x2000
                if not api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                    api.CloseHandle(job)
                    return None
                return cls(api, job, resume_fn=resume_fn)
            except BaseException:
                api.CloseHandle(job)
                raise
        except Exception:
            return None

    def assign(self, pid: int) -> bool:
        if not self._job or pid <= 0:
            return False
        # PROCESS_SET_QUOTA (0x100) | PROCESS_TERMINATE (0x1)
        handle = self._api.OpenProcess(0x100 | 0x1, False, int(pid))
        if not handle:
            return False
        try:
            return bool(self._api.AssignProcessToJobObject(self._job, handle))
        finally:
            self._api.CloseHandle(handle)

    def assign_proc(self, proc: Any) -> bool:
        if not self._job or proc is None:
            return False
        raw_handle = getattr(proc, "_handle", None)
        if raw_handle is not None:
            try:
                return bool(self._api.AssignProcessToJobObject(self._job, int(raw_handle)))
            except Exception:
                return False
        return self.assign(int(getattr(proc, "pid", 0) or 0))

    def resume(self, proc: Any) -> bool:
        if self._resume_fn is None or proc is None:
            return False
        raw_handle = getattr(proc, "_handle", None)
        if raw_handle is None:
            return True
        try:
            return int(self._resume_fn(int(raw_handle))) == 0
        except Exception:
            return False

    def terminate(self, exit_code: int = 1) -> bool:
        if not self._job:
            return False
        return bool(self._api.TerminateJobObject(self._job, int(exit_code)))

    def close(self) -> None:
        if self._job:
            self._api.CloseHandle(self._job)
            self._job = None


def _is_wsl_bash(path_str: str) -> bool:
    norm = path_str.replace("/", "\\").casefold()
    return (
        norm.endswith("\\system32\\bash.exe")
        or norm.endswith("\\sysnative\\bash.exe")
        or norm.endswith("\\syswow64\\bash.exe")
        or "\\windowsapps\\bash.exe" in norm
        or norm.endswith("\\wsl.exe")
    )


def _is_verified_git_bash(resolved: Path) -> bool:
    if not resolved.is_file() or resolved.name.casefold() != "bash.exe":
        return False
    if _is_wsl_bash(str(resolved)):
        return False
    return (
        (resolved.parent / "msys-2.0.dll").is_file()
        or (resolved.parent.parent / "usr" / "bin" / "msys-2.0.dll").is_file()
    )


def resolve_windows_bash() -> str:
    """Resolve verified Git Bash on Windows (excluding WSL bash), or bash/sh on POSIX."""
    if os.name != "nt":
        return shutil.which("bash") or shutil.which("sh") or "bash"

    override = (os.environ.get("OMNY_FAST_SHELL_BASH") or "").strip()
    if override:
        raw_path = Path(override).expanduser()
        if _is_wsl_bash(str(raw_path)):
            raise FileNotFoundError(f"OMNY_FAST_SHELL_BASH points to excluded WSL bash: {override}")
        resolved = raw_path.resolve(strict=True)
        if not _is_verified_git_bash(resolved) or resolved.suffix.casefold() != ".exe":
            raise FileNotFoundError(f"OMNY_FAST_SHELL_BASH resolved to invalid binary: {resolved}")
        return str(resolved)

    bases = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
    ]
    for base in bases:
        if not base:
            continue
        for rel in (r"Git\usr\bin\bash.exe", r"Git\bin\bash.exe"):
            candidate = Path(base) / rel
            if not candidate.is_file() or _is_wsl_bash(str(candidate)):
                continue
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if _is_verified_git_bash(resolved):
                return str(resolved)

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        found = shutil.which("bash", path=entry)
        if not found or _is_wsl_bash(found):
            continue
        try:
            resolved = Path(found).resolve(strict=True)
        except OSError:
            continue
        if _is_verified_git_bash(resolved):
            return str(resolved)

    raise FileNotFoundError(
        "Verified Git Bash not found on Windows (install Git for Windows or set OMNY_FAST_SHELL_BASH)"
    )


def _git_root_for_bash(shell_path: str | None) -> Path | None:
    if not shell_path:
        return None
    p = Path(shell_path).resolve()
    if p.parent.name.casefold() == "bin" and p.parent.parent.name.casefold() == "usr":
        return p.parent.parent.parent
    if p.parent.name.casefold() == "bin":
        return p.parent.parent
    return None


def scrub_bash_env(
    raw_env: Mapping[str, str],
    shell_path: str | None = None,
) -> dict[str, str]:
    """Scrub secret env keys while preserving Windows and MSYS2 DLL-init variables (prevents 0xC0000142)."""
    filtered = {
        k: str(v)
        for k, v in raw_env.items()
        if isinstance(k, str)
        and v is not None
        and (k in WINDOWS_PRESERVED_ENV_KEYS or k.upper() == "PATH" or not _SECRET_ENV_KEY_RE.search(k))
    }
    if os.name != "nt":
        return filtered

    raw_ci = {k.upper(): str(v) for k, v in raw_env.items() if isinstance(k, str) and v}
    canon: dict[str, str] = {}
    key_map: dict[str, str] = {}

    def _set_ci(name: str, value: str) -> None:
        up = name.upper()
        prev = key_map.get(up)
        if prev and prev != name:
            canon.pop(prev, None)
        key_map[up] = name
        canon[name] = value

    def _get_ci(name: str) -> str:
        k = key_map.get(name.upper())
        return canon.get(k, "") if k else ""

    for k, v in filtered.items():
        _set_ci(k, v)
    for key in WINDOWS_PRESERVED_ENV_KEYS:
        if not _get_ci(key) and raw_ci.get(key.upper()):
            _set_ci(key, raw_ci[key.upper()])
    for key, fallback in WINDOWS_REQUIRED_ENV_DEFAULTS:
        if not _get_ci(key):
            _set_ci(key, raw_ci.get(key.upper()) or fallback)

    tmp_val = _get_ci("TEMP") or _get_ci("TMP") or raw_ci.get("TEMP") or raw_ci.get("TMP") or tempfile.gettempdir()
    try:
        Path(tmp_val).mkdir(parents=True, exist_ok=True)
    except OSError:
        tmp_val = tempfile.gettempdir()
    _set_ci("TEMP", tmp_val)
    _set_ci("TMP", tmp_val)

    user_profile = _get_ci("USERPROFILE") or raw_ci.get("USERPROFILE") or str(Path.home())
    _set_ci("USERPROFILE", user_profile)
    if not _get_ci("HOME"):
        _set_ci("HOME", user_profile)
    if not _get_ci("MSYSTEM"):
        _set_ci("MSYSTEM", "MINGW64")

    wanted: list[str] = []
    git_root = _git_root_for_bash(shell_path)
    if git_root is not None:
        for sub in (r"mingw64\bin", r"usr\bin", "cmd"):
            d = git_root / sub
            if d.is_dir():
                wanted.append(str(d))
    elif shell_path:
        wanted.append(str(Path(shell_path).resolve().parent))
    sys32 = Path(_get_ci("SystemRoot") or r"C:\Windows") / "System32"
    if sys32.is_dir():
        wanted.append(str(sys32))

    existing = [p for p in (_get_ci("PATH") or raw_ci.get("PATH") or "").split(os.pathsep) if p]
    seen: set[str] = set()
    merged: list[str] = []
    for entry in (*wanted, *existing):
        norm = os.path.normcase(os.path.normpath(entry))
        if norm not in seen:
            seen.add(norm)
            merged.append(entry)
    _set_ci("PATH", os.pathsep.join(merged))
    return canon


def build_allowlisted_child_env(
    source_env: Mapping[str, str] | None = None,
    *,
    extra_allowlist: frozenset[str] = frozenset(),
    shell_path: str | None = None,
) -> dict[str, str]:
    """Build an explicit allowlisted child environment so API keys and tokens never leak to child processes."""
    src = os.environ if source_env is None else source_env
    allowed = SAFE_CHILD_ENV_ALLOWLIST | frozenset(k.upper() for k in extra_allowlist)
    raw = {k: str(v) for k, v in src.items() if isinstance(k, str) and k.upper() in allowed}
    raw.setdefault("PYTHONUTF8", "1")
    raw.setdefault("GIT_TERMINAL_PROMPT", "0")
    raw.setdefault("GIT_PAGER", "cat")
    return scrub_bash_env(raw, shell_path=shell_path)


def pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is still running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        # PROCESS_QUERY_LIMITED_INFORMATION (0x1000)
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            # STILL_ACTIVE == 259
            return bool(ok and code.value == 259)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_process_tree(
    pid: int,
    proc: subprocess.Popen[Any] | None = None,
    *,
    job: WindowsJob | None = None,
) -> bool:
    """Terminate pid and all descendants silently without flashing a console window."""
    if pid <= 0:
        return True
    job_killed = job.terminate() if job is not None else False
    if os.name == "nt":
        taskkill_ok = False
        if not job_killed:
            try:
                done = subprocess.run(
                    ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=QUIET_FLAGS,
                    timeout=10,
                    check=False,
                )
                taskkill_ok = done.returncode == 0
            except (OSError, subprocess.SubprocessError):
                taskkill_ok = False
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        dead = (proc.poll() is not None) if proc is not None else (not pid_alive(pid))
        return bool(job_killed or taskkill_ok or dead)

    try:
        os.killpg(int(pid), signal.SIGKILL)
        return True
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                return False
        return (proc.poll() is not None) if proc is not None else (not pid_alive(pid))


def bounded_post_kill_wait(proc: subprocess.Popen[Any], *, timeout_s: float = 5.0) -> int:
    try:
        return int(proc.wait(timeout=max(0.1, timeout_s)))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            return int(proc.wait(timeout=1.0))
        except subprocess.TimeoutExpired:
            return -9
