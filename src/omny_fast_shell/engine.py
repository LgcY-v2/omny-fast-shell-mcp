"""Fast hidden shell engine: zero-spawn built-ins, direct native binaries, warm POSIX worker pool, DAG batching, and read-only session monitoring."""
from __future__ import annotations

import ast
import atexit
from collections import OrderedDict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
import difflib
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat as stat_mod
import subprocess
import tempfile
import threading
import time
from typing import Any, Mapping, Sequence

from .digest import (
    DEFAULT_MAX_INLINE_BYTES,
    clip_utf8_bytes,
    search_log_fts5,
    smart_digest,
    utf8_len,
)
from .policy import (
    CommandPolicy,
    final_path_for_fd,
    has_link_component,
    is_link_or_junction,
)
from .win_job import (
    CREATE_SUSPENDED,
    STATUS_DLL_INIT_FAILED,
    WIN_CREATIONFLAGS,
    ContainmentError,
    WindowsJob,
    bounded_post_kill_wait,
    build_allowlisted_child_env,
    kill_process_tree,
    resolve_windows_bash,
    scrub_bash_env,
)

MAX_CAPTURE_BYTES = 256 * 1024
MAX_BATCH_COMMANDS = 16
MAX_BATCH_WORKERS = 4
MAX_SESSIONS = 8
SESSION_RING_BYTES = 262_144
RAM_CACHE_MAX_BYTES = 64 * 1024 * 1024
MAX_BUILTIN_FILE_BYTES = 4 * 1024 * 1024
MAX_FIND_RESULTS = 500
MAX_GREP_RESULTS = 200

SKIP_WALK_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "target", "dist", "build", ".mypy_cache", ".pytest_cache",
})
SAFE_DIRECT_GIT_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "rev-parse", "branch", "show", "ls-files", "describe", "tag",
})
FORBIDDEN_DIRECT_GIT_FLAGS = frozenset({
    "-c", "--git-dir", "--work-tree", "--exec-path", "--config-env", "--namespace",
})
FORBIDDEN_DIRECT_SEARCH_FLAGS = frozenset({
    "--pre", "--pre-glob", "--search-zip", "-z", "-x", "--exec", "-X", "--exec-batch",
    "-f", "--file", "--ignore-file", "--path-separator",
})
INTERACTIVE_SESSION_BINS = frozenset({
    "bash", "sh", "dash", "zsh", "fish", "cmd", "powershell", "pwsh",
})

_BASH_VAR_EXPANSION = " ".join(f'"${{!{c}@}}"' for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_BASH_SKIP_VARS = (
    "BASH*|UID|EUID|PPID|SHLVL|RANDOM|LINENO|SECONDS|EPOCH*|SRANDOM|"
    "FUNCNAME|GROUPS|PIPESTATUS|OPTIND|OPTARG|PWD|OLDPWD|_"
)

OUTLINE_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    ".js": (
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)")),
        ("fn", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)")),
        ("const_fn", re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")),
    ),
    ".rs": (
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|type)\s+([A-Za-z_]\w*)")),
        ("impl", re.compile(r"^\s*impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<>\s]+?)\s*\{")),
        ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)")),
    ),
    ".go": (
        ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("fn", re.compile(r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Za-z_]\w*)\s*\(")),
    ),
    ".md": (
        ("heading", re.compile(r"^(#{1,4})\s+(.+?)\s*$")),
    ),
}
for _ext in (".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
    OUTLINE_PATTERNS[_ext] = OUTLINE_PATTERNS[".js"]


def _sh_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _bash_cwd_arg(path: Path) -> str:
    text = str(path)
    return text.replace("\\", "/") if os.name == "nt" else text


def _has_unquoted_shell_meta(cmd: str) -> bool:
    """Return True if cmd contains shell control, comment, brace, glob, or expansion operators outside quotes."""
    in_sq = False
    in_dq = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
            elif ch in ("$", "`"):
                return True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
        elif ch == "#" and (i == 0 or cmd[i - 1].isspace()):
            return True
        elif ch in ("|", "&", ";", "<", ">", "`", "\r", "\n", "*", "?", "~", "$", "(", ")", "{", "}", "!"):
            return True
        i += 1
    return in_sq or in_dq


@dataclass(frozen=True)
class BashRunResult:
    command: str
    cwd: str
    stdout: str
    stderr: str
    exit_code: int
    duration_s: float
    timed_out: bool = False
    blocked: bool = False
    block_reason: str = ""
    truncated: bool = False
    worker_restarted: bool = False
    tree_killed: bool | None = None


class _StreamWaiter:
    """Bounded sentinel detector for a single command on a persistent stdout or stderr pipe."""

    def __init__(self, marker: bytes, *, parse_rc: bool, max_bytes: int) -> None:
        self.marker = marker
        self.parse_rc = parse_rc
        self.max_bytes = max(1024, int(max_bytes))
        self._tail_keep = len(marker) + 64
        self._pending = bytearray()
        self._captured = bytearray()
        self.truncated = False
        self.matched = False
        self.eof = False
        self.exit_code: int | None = None
        self.done = threading.Event()

    def _append_captured(self, data: bytes | bytearray | memoryview) -> None:
        n = len(data)
        if n <= 0:
            return
        room = self.max_bytes - len(self._captured)
        if room > 0:
            self._captured.extend(data[:room])
        if n > room:
            self.truncated = True

    def feed(self, chunk: bytes) -> None:
        if self.done.is_set() or not chunk:
            return
        self._pending.extend(chunk)
        idx = self._pending.find(self.marker)
        if idx != -1:
            if not self.parse_rc:
                self._append_captured(memoryview(self._pending)[:idx])
                del self._pending[: idx + len(self.marker)]
                self.matched = True
                self.done.set()
                return
            nl = self._pending.find(b"\n", idx + len(self.marker))
            if nl != -1:
                rc_raw = bytes(self._pending[idx + len(self.marker) : nl]).strip()
                try:
                    self.exit_code = int(rc_raw.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    self.exit_code = None
                self._append_captured(memoryview(self._pending)[:idx])
                del self._pending[: nl + 1]
                self.matched = True
                self.done.set()
                return
        flush_len = len(self._pending) - self._tail_keep
        if flush_len > 0:
            self._append_captured(memoryview(self._pending)[:flush_len])
            del self._pending[:flush_len]

    def finish_eof(self) -> None:
        if not self.done.is_set():
            if self._pending:
                self._append_captured(self._pending)
                self._pending.clear()
            self.eof = True
            self.done.set()

    def text(self) -> str:
        return self._captured.decode("utf-8", errors="replace")


class PersistentBashSession:
    """Reusable hidden POSIX shell worker with per-command state reset and atomic Win32 Job Object containment."""

    def __init__(
        self,
        *,
        workdir: str | Path | None = None,
        allowed_root: str | Path | None = None,
        bash_path: str | Path | None = None,
        session_id: str = "persistent",
        base_env: Mapping[str, str] | None = None,
        policy: CommandPolicy | None = None,
        max_output_bytes: int = 4_000_000,
    ) -> None:
        self.workdir = Path(workdir or Path.cwd()).expanduser().resolve()
        self.allowed_root = Path(allowed_root).expanduser().resolve() if allowed_root is not None else None
        self._real_allowed_root = Path(os.path.realpath(self.allowed_root)) if self.allowed_root is not None else None
        self.session_id = str(session_id or "persistent")
        self._base_env = dict(base_env) if base_env is not None else None
        self._policy = policy or CommandPolicy.default()
        self.max_output_bytes = max(4096, int(max_output_bytes))
        self._lock = threading.Lock()
        self._abort_lock = threading.Lock()
        self._waiter_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._job: WindowsJob | None = None
        self._out_thread: threading.Thread | None = None
        self._err_thread: threading.Thread | None = None
        self._out_waiter: _StreamWaiter | None = None
        self._err_waiter: _StreamWaiter | None = None
        self._closed = False
        self._aborted_event = threading.Event()
        self._restarts = 0
        self._fn_tmp_path: Path | None = None
        self._shell_path: str | None = str(bash_path) if bash_path is not None else None

    def abort_active(self) -> bool:
        self._aborted_event.set()
        with self._abort_lock:
            proc, job = self._proc, self._job
        killed = (
            kill_process_tree(proc.pid, proc, job=job)
            if proc is not None
            else (job.terminate() if job is not None else True)
        )
        with self._waiter_lock:
            if self._out_waiter is not None:
                self._out_waiter.finish_eof()
            if self._err_waiter is not None:
                self._err_waiter.finish_eof()
        return killed

    def is_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _reader_loop(self, stream: Any, is_stdout: bool) -> None:
        fd = stream.fileno()
        while True:
            try:
                chunk = os.read(fd, 8192)
            except OSError:
                chunk = b""
            if not chunk:
                with self._waiter_lock:
                    waiter = self._out_waiter if is_stdout else self._err_waiter
                if waiter is not None:
                    waiter.finish_eof()
                return
            with self._waiter_lock:
                waiter = self._out_waiter if is_stdout else self._err_waiter
            if waiter is not None:
                waiter.feed(chunk)

    def _teardown_worker(self) -> bool:
        with self._abort_lock:
            proc, job = self._proc, self._job
            self._proc = None
            self._job = None
        out_t, err_t = self._out_thread, self._err_thread
        self._out_thread = self._err_thread = None
        tree_ok = True
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            tree_ok = kill_process_tree(proc.pid, proc, job=job)
            bounded_post_kill_wait(proc, timeout_s=2.0)
        elif job is not None:
            tree_ok = job.terminate()
        with self._waiter_lock:
            if self._out_waiter is not None:
                self._out_waiter.finish_eof()
            if self._err_waiter is not None:
                self._err_waiter.finish_eof()
            self._out_waiter = self._err_waiter = None
        for t in (out_t, err_t):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=1.0)
        if proc is not None:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        if job is not None:
            job.close()
        if self._fn_tmp_path is not None:
            try:
                self._fn_tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._fn_tmp_path = None
        return tree_ok

    def close(self) -> None:
        self.abort_active()
        with self._lock:
            self._closed = True
            self._teardown_worker()

    def _spawn_worker(self) -> None:
        shell = self._shell_path or resolve_windows_bash()
        self._shell_path = shell
        env = (
            scrub_bash_env(self._base_env, shell_path=shell)
            if self._base_env is not None
            else build_allowlisted_child_env(shell_path=shell)
        )
        argv = [shell, "--noprofile", "--norc"]
        idle_cwd = tempfile.gettempdir()
        spawn_cwd = idle_cwd if Path(idle_cwd).is_dir() else (str(self.workdir) if self.workdir.is_dir() else None)
        last_err: Exception | None = None

        for attempt in range(3):
            job = WindowsJob.create() if os.name == "nt" else None
            if os.name == "nt" and job is None:
                raise ContainmentError("Windows Job Object containment unavailable")
            job_transferred = False
            proc: subprocess.Popen[bytes] | None = None
            popen_kwargs: dict[str, Any] = {
                "cwd": spawn_cwd,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "env": env,
                "bufsize": 0,
            }
            if os.name == "nt":
                assert job is not None
                flags = WIN_CREATIONFLAGS | (CREATE_SUSPENDED if job.can_suspend else 0)
                popen_kwargs["creationflags"] = flags
            else:
                popen_kwargs["start_new_session"] = True

            try:
                proc = subprocess.Popen(argv, **popen_kwargs)
                if os.name == "nt":
                    assert job is not None
                    assigned = job.assign_proc(proc)
                    resumed = job.resume(proc) if job.can_suspend else True
                    if not assigned or not resumed:
                        kill_process_tree(proc.pid, proc, job=job)
                        bounded_post_kill_wait(proc, timeout_s=2.0)
                        raise ContainmentError("Windows Job Object assignment or resume failed")

                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                nonce = secrets.token_hex(16)
                ready_marker = f"\n__FSHELL_READY_{nonce}__\n".encode("ascii")
                waiter = _StreamWaiter(ready_marker, parse_rc=False, max_bytes=8192)
                with self._abort_lock:
                    if self._aborted_event.is_set():
                        kill_process_tree(proc.pid, proc, job=job)
                        bounded_post_kill_wait(proc, timeout_s=2.0)
                        raise RuntimeError("persistent bash worker aborted during startup")
                    self._proc, self._job = proc, job
                    job_transferred = True
                with self._waiter_lock:
                    self._out_waiter = waiter
                    self._err_waiter = None
                self._out_thread = threading.Thread(
                    target=self._reader_loop, args=(proc.stdout, True), name="fshell-psh-out", daemon=True
                )
                self._err_thread = threading.Thread(
                    target=self._reader_loop, args=(proc.stderr, False), name="fshell-psh-err", daemon=True
                )
                self._out_thread.start()
                self._err_thread.start()

                fn_tmp = Path(tempfile.gettempdir()) / f".fshell-fn-{os.getpid()}-{nonce}.tmp"
                self._fn_tmp_path = fn_tmp
                fn_tmp_sh = _sh_single_quote(_bash_cwd_arg(fn_tmp))
                init_script = (
                    "exec 7>&1 8>&2 9<>/dev/null\n"
                    '__FSHELL_BASE_PATH="$PATH"\n'
                    '__FSHELL_INIT_CWD="$PWD"\n'
                    f"__FSHELL_FN_TMP={fn_tmp_sh}\n"
                    "declare -A __FSHELL_BASE_VALS=()\n"
                    "declare -A __FSHELL_BASE_EXP=()\n"
                    f"for __fshell_k in {_BASH_VAR_EXPANSION}; do\n"
                    '  [[ $__fshell_k == __FSHELL_* || $__fshell_k == __fshell_* ]] && continue\n'
                    f'  case "$__fshell_k" in {_BASH_SKIP_VARS}) continue ;; esac\n'
                    '  eval "__fshell_a=\\${${__fshell_k}@a}" 2>&9 || continue\n'
                    '  [[ $__fshell_a == *[rAa]* ]] && continue\n'
                    '  __FSHELL_BASE_VALS["$__fshell_k"]="${!__fshell_k}"\n'
                    '  [[ $__fshell_a == *x* ]] && __FSHELL_BASE_EXP["$__fshell_k"]=1\n'
                    "done\n"
                    "unset -v __fshell_k __fshell_a 2>&9 || true\n"
                    f"builtin printf '\\n__FSHELL_READY_{nonce}__\\n' >&7\n"
                ).encode("utf-8")
                proc.stdin.write(init_script)
                proc.stdin.flush()
                if waiter.done.wait(timeout=10.0) and waiter.matched:
                    with self._waiter_lock:
                        self._out_waiter = None
                    return

                rc = proc.poll()
                self._teardown_worker()
                if os.name == "nt" and rc in STATUS_DLL_INIT_FAILED and attempt < 2:
                    time.sleep(0.15 * (attempt + 1))
                    continue
                raise RuntimeError(f"persistent bash worker failed handshake (rc={rc})")
            except ContainmentError:
                self._teardown_worker()
                raise
            except Exception as exc:
                last_err = exc
                self._teardown_worker()
                if attempt < 2:
                    time.sleep(0.15 * (attempt + 1))
                    continue
            finally:
                if job is not None and not job_transferred:
                    job.close()
        raise RuntimeError(f"could not start persistent bash worker: {last_err}")

    def run(self, command: str, *, cwd: str | Path | None = None, timeout: float = 60.0) -> BashRunResult:
        t0 = time.perf_counter()
        resolved_cwd = Path(cwd).expanduser().resolve() if cwd is not None else self.workdir
        cwd_str = str(resolved_cwd)
        if not resolved_cwd.is_dir():
            return BashRunResult(
                command, cwd_str, "", f"working directory does not exist: {cwd_str}", 126,
                round(time.perf_counter() - t0, 6), blocked=True, block_reason="invalid cwd",
            )
        if self._real_allowed_root is not None and not Path(os.path.realpath(resolved_cwd)).is_relative_to(self._real_allowed_root):
            return BashRunResult(
                command, cwd_str, "", f"cwd escapes allowed_root: {cwd_str}", 126,
                round(time.perf_counter() - t0, 6), blocked=True, block_reason="cwd escape",
            )

        with self._lock:
            if self._closed:
                raise RuntimeError("PersistentBashSession is closed")
            self._aborted_event.clear()
            policy_block = self._policy.check_command(command, cwd_str)
            if policy_block:
                return BashRunResult(
                    command, cwd_str, "", policy_block, 126,
                    round(time.perf_counter() - t0, 6), blocked=True, block_reason=policy_block,
                )

            restarted = False
            if not self.is_alive():
                if self._proc is not None:
                    self._teardown_worker()
                self._spawn_worker()
                restarted = self._restarts > 0
                self._restarts += 1
            assert self._proc is not None and self._proc.stdin is not None
            proc = self._proc

            nonce = secrets.token_hex(16)
            out_marker = f"\n__FSHELL_OUT_{nonce}__:".encode("ascii")
            err_marker = f"\n__FSHELL_ERR_{nonce}__\n".encode("ascii")
            out_waiter = _StreamWaiter(out_marker, parse_rc=True, max_bytes=self.max_output_bytes)
            err_waiter = _StreamWaiter(err_marker, parse_rc=False, max_bytes=self.max_output_bytes)
            with self._waiter_lock:
                self._out_waiter, self._err_waiter = out_waiter, err_waiter

            bash_cwd = _sh_single_quote(_bash_cwd_arg(resolved_cwd))
            escaped_cmd = _sh_single_quote(command)
            frame = (
                '[ "$PATH" = "$__FSHELL_BASE_PATH" ] || PATH="$__FSHELL_BASE_PATH"\n'
                "{ true >&7; } 2>&9 && exec 1>&7\n"
                "{ true >&8; } 2>&9 && exec 2>&8\n"
                "__fshell_rc=0\n"
                f"if builtin cd -- {bash_cwd}; then\n"
                f"  eval {escaped_cmd} <&9\n"
                "  __fshell_rc=$?\n"
                "else\n"
                "  __fshell_rc=$?\n"
                "fi\n"
                "builtin unset -f builtin printf unalias set cd eval declare unset read export 2>&9 || true\n"
                "builtin unalias -a 2>&9 || true\n"
                "builtin set +e +u +f +o pipefail 2>&9 || true\n"
                "IFS=$' \\t\\n'\n"
                'builtin cd -- "$__FSHELL_INIT_CWD" 2>&9 || true\n'
                'builtin declare -F >"$__FSHELL_FN_TMP" 2>&9 || true\n'
                'if [ -s "$__FSHELL_FN_TMP" ]; then\n'
                '  while builtin read -r _ _ __fshell_fn; do builtin unset -f "$__fshell_fn" 2>&9 || true; done <"$__FSHELL_FN_TMP"\n'
                "fi\n"
                f"for __fshell_k in {_BASH_VAR_EXPANSION}; do\n"
                '  [[ $__fshell_k == __FSHELL_* || $__fshell_k == __fshell_* ]] && continue\n'
                f'  case "$__fshell_k" in {_BASH_SKIP_VARS}) continue ;; esac\n'
                '  if [[ -v __FSHELL_BASE_VALS[$__fshell_k] ]]; then\n'
                '    [[ "${!__fshell_k}" == "${__FSHELL_BASE_VALS[$__fshell_k]}" ]] || builtin printf -v "$__fshell_k" "%s" "${__FSHELL_BASE_VALS[$__fshell_k]}" 2>&9 || true\n'
                '    if [[ -v __FSHELL_BASE_EXP[$__fshell_k] ]]; then builtin export "$__fshell_k" 2>&9 || true; else builtin export -n "$__fshell_k" 2>&9 || true; fi\n'
                "  else\n"
                '    builtin unset -v "$__fshell_k" 2>&9 || true\n'
                "  fi\n"
                "done\n"
                'for __fshell_k in "${!__FSHELL_BASE_VALS[@]}"; do\n'
                '  if [[ ! -v $__fshell_k ]]; then\n'
                '    builtin printf -v "$__fshell_k" "%s" "${__FSHELL_BASE_VALS[$__fshell_k]}" 2>&9 || true\n'
                '    [[ -v __FSHELL_BASE_EXP[$__fshell_k] ]] && builtin export "$__fshell_k" 2>&9 || true\n'
                "  fi\n"
                "done\n"
                "builtin unset -v __fshell_k __fshell_fn 2>&9 || true\n"
                f"builtin printf '\\n__FSHELL_ERR_{nonce}__\\n' >&8 2>&9 || builtin printf '\\n__FSHELL_ERR_{nonce}__\\n' >&2\n"
                f"builtin printf '\\n__FSHELL_OUT_{nonce}__:%d\\n' \"$__fshell_rc\" >&7 2>&9 || builtin printf '\\n__FSHELL_OUT_{nonce}__:%d\\n' \"$__fshell_rc\" >&1\n"
            ).encode("utf-8")

            deadline = time.monotonic() + float(timeout)
            try:
                proc.stdin.write(frame)
                proc.stdin.flush()
            except OSError:
                tree_ok = self._teardown_worker()
                return BashRunResult(
                    command, cwd_str, out_waiter.text(), err_waiter.text() or "persistent bash write failed", 125,
                    round(time.perf_counter() - t0, 6), worker_restarted=restarted, tree_killed=tree_ok,
                )

            out_done = out_waiter.done.wait(timeout=max(0.0, deadline - time.monotonic()))
            err_done = err_waiter.done.wait(timeout=max(0.0, deadline - time.monotonic()))
            with self._waiter_lock:
                self._out_waiter = self._err_waiter = None

            if not (out_done and err_done):
                tree_ok = self._teardown_worker()
                return BashRunResult(
                    command, cwd_str, out_waiter.text(), err_waiter.text(), 124,
                    round(time.perf_counter() - t0, 6), timed_out=True,
                    truncated=(out_waiter.truncated or err_waiter.truncated),
                    worker_restarted=restarted, tree_killed=tree_ok,
                )
            if out_waiter.matched and err_waiter.matched and out_waiter.exit_code is not None:
                return BashRunResult(
                    command, cwd_str, out_waiter.text(), err_waiter.text(), out_waiter.exit_code,
                    round(time.perf_counter() - t0, 6),
                    truncated=(out_waiter.truncated or err_waiter.truncated),
                    worker_restarted=restarted,
                )
            rc = bounded_post_kill_wait(proc, timeout_s=2.0)
            tree_ok = self._teardown_worker()
            return BashRunResult(
                command, cwd_str, out_waiter.text(), err_waiter.text(), rc,
                round(time.perf_counter() - t0, 6), worker_restarted=restarted, tree_killed=tree_ok,
            )


def _eval_jq_expr(data: Any, expr: str) -> Any:
    """In-process JSON query supporting ., .[0], .[], .a.b[0], .items[].name, keys, length, and pipes."""
    clean = expr.strip()
    if not clean:
        raise ValueError("empty jq expression")
    if "|" in clean:
        raw_parts = clean.split("|")
        if any(not p.strip() for p in raw_parts):
            raise ValueError(f"empty pipeline stage in jq expression: {expr!r}")
        cur = data
        for part in raw_parts:
            cur = _eval_jq_expr(cur, part.strip())
        return cur

    if clean == ".":
        return data
    if clean == "keys":
        if isinstance(data, dict):
            return sorted(data.keys())
        if isinstance(data, list):
            return list(range(len(data)))
        raise ValueError("keys requires object or array")
    if clean == "length":
        if isinstance(data, (dict, list, str)):
            return len(data)
        raise ValueError("length requires object, array, or string")

    if not clean.startswith("."):
        raise ValueError(f"unsupported jq expression: {expr!r}")

    body = clean[1:]
    if not body:
        return data
    toks: list[str] = []
    pos = 0
    n = len(body)
    while pos < n:
        if body[pos] == "[":
            m = re.match(r"\[(\d*)\]", body[pos:])
            if not m:
                raise ValueError(f"unsupported jq subscript at {body[pos:]!r}")
            toks.append(m.group(0))
            pos += m.end()
        elif body[pos] == ".":
            if pos == 0:
                raise ValueError(f"unexpected leading '..' in jq expression: {expr!r}")
            m = re.match(r"\.([A-Za-z0-9_$-]+)", body[pos:])
            if not m:
                raise ValueError(f"unsupported jq field at {body[pos:]!r}")
            toks.append("." + m.group(1))
            pos += m.end()
        elif pos == 0:
            m = re.match(r"([A-Za-z0-9_$-]+)", body[pos:])
            if not m:
                raise ValueError(f"unsupported jq token at {body[pos:]!r}")
            toks.append("." + m.group(1))
            pos += m.end()
        else:
            raise ValueError(f"unsupported jq syntax at {body[pos:]!r}")

    def _step(val: Any, rem: list[str]) -> Any:
        if not rem:
            return val
        tok, rest = rem[0], rem[1:]
        if tok == "[]":
            if not isinstance(val, list):
                raise ValueError("cannot iterate non-list with []")
            return [_step(item, rest) for item in val]
        if tok.startswith("[") and tok.endswith("]"):
            idx = int(tok[1:-1])
            if not isinstance(val, list) or idx >= len(val):
                return None
            return _step(val[idx], rest)
        key = tok[1:]
        if not isinstance(val, dict):
            return None
        return _step(val.get(key), rest)

    return _step(data, toks)


def _extract_outline(path: Path, text: str) -> list[str]:
    ext = path.suffix.casefold()
    out: list[str] = []
    if ext == ".py":
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    kind = "class" if isinstance(node, ast.ClassDef) else ("async def" if isinstance(node, ast.AsyncFunctionDef) else "def")
                    end_ln = getattr(node, "end_lineno", node.lineno)
                    out.append(f"L{node.lineno}-L{end_ln}: {kind} {node.name}")
            out.sort(key=lambda s: int(s.split("-", 1)[0][1:]))
            return out
        except SyntaxError:
            pass
    patterns = OUTLINE_PATTERNS.get(ext, ())
    for idx, line in enumerate(text.splitlines(), 1):
        for kind, pat in patterns:
            m = pat.match(line)
            if m:
                if kind == "heading":
                    out.append(f"L{idx}: {m.group(1)} {m.group(2)}")
                else:
                    out.append(f"L{idx}: {kind} {m.group(1).strip()}")
                break
    return out


class _BoundedRamCache:
    """Thread-safe LRU cache invalidated by (realpath, mtime_ns, size) capped at 64 MiB."""

    def __init__(self, max_bytes: int = RAM_CACHE_MAX_BYTES) -> None:
        self._max_bytes = max(1024 * 1024, int(max_bytes))
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str], tuple[tuple[int, int], int, Any]] = OrderedDict()
        self._used_bytes = 0
        self.hits = 0
        self.misses = 0

    def get(self, namespace: str, path: Path, stat_sig: tuple[int, int]) -> tuple[bool, Any]:
        key = (namespace, os.path.normcase(os.path.realpath(path)))
        with self._lock:
            entry = self._items.get(key)
            if entry is None or entry[0] != stat_sig:
                self.misses += 1
                if entry is not None:
                    self._used_bytes -= entry[1]
                    self._items.pop(key, None)
                return False, None
            self._items.move_to_end(key)
            self.hits += 1
            return True, entry[2]

    def put(self, namespace: str, path: Path, stat_sig: tuple[int, int], value: Any, size_bytes: int) -> None:
        weight = max(64, int(size_bytes))
        if weight > self._max_bytes // 4:
            return
        key = (namespace, os.path.normcase(os.path.realpath(path)))
        with self._lock:
            prev = self._items.pop(key, None)
            if prev is not None:
                self._used_bytes -= prev[1]
            while self._items and (self._used_bytes + weight > self._max_bytes):
                _, evicted = self._items.popitem(last=False)
                self._used_bytes -= evicted[1]
            self._items[key] = (stat_sig, weight, value)
            self._used_bytes += weight


class _SessionReservation:
    """Sentinel inserted under _sessions_lock while a managed session is starting."""


@dataclass
class _ManagedSession:
    name: str
    cmd: str
    cwd: str
    proc: subprocess.Popen[bytes]
    job: WindowsJob | None
    started_at: float
    lock: threading.Lock = field(default_factory=threading.Lock)
    unread: bytearray = field(default_factory=bytearray)
    threads: list[threading.Thread] = field(default_factory=list)

    def append_output(self, data: bytes) -> None:
        if not data:
            return
        with self.lock:
            self.unread.extend(data)
            if len(self.unread) > SESSION_RING_BYTES:
                del self.unread[: len(self.unread) - SESSION_RING_BYTES]

    def read_unread(self, max_bytes: int = 8000) -> bytes:
        cap = max(256, min(SESSION_RING_BYTES, int(max_bytes)))
        with self.lock:
            if not self.unread:
                return b""
            data = bytes(self.unread[:cap])
            del self.unread[:cap]
            return data


def _bounded_capture_run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_s: float,
    max_bytes: int = MAX_CAPTURE_BYTES,
    stop_after_stdout_lines: int | None = None,
) -> tuple[int, str, str, bool]:
    """Spawn a child atomically inside a Win32 Job Object (CREATE_SUSPENDED) with bounded stream drain."""
    job = WindowsJob.create() if os.name == "nt" else None
    if os.name == "nt" and job is None:
        return 126, "", "Windows Job Object containment unavailable", False

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
        "bufsize": 0,
    }
    if os.name == "nt":
        assert job is not None
        popen_kwargs["creationflags"] = WIN_CREATIONFLAGS | (CREATE_SUSPENDED if job.can_suspend else 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] | None = None
    out_buf = bytearray()
    err_buf = bytearray()
    out_dropped = [0]
    err_dropped = [0]
    line_cap_hit = threading.Event()

    def _drain(stream: Any, buf: bytearray, dropped: list[int], count_lines: bool) -> None:
        fd = stream.fileno()
        seen_lines = 0
        while True:
            try:
                chunk = os.read(fd, 8192)
            except OSError:
                break
            if not chunk:
                break
            rem = max_bytes - len(buf)
            if rem > 0:
                take = chunk[:rem]
                buf.extend(take)
                if len(chunk) > rem:
                    dropped[0] += len(chunk) - rem
            else:
                dropped[0] += len(chunk)
            if count_lines and stop_after_stdout_lines is not None:
                seen_lines += chunk.count(b"\n")
                if seen_lines >= stop_after_stdout_lines:
                    line_cap_hit.set()
                    break

    threads: list[threading.Thread] = []
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
        if os.name == "nt":
            assert job is not None
            assigned = job.assign_proc(proc)
            resumed = job.resume(proc) if job.can_suspend else True
            if not assigned or not resumed:
                kill_process_tree(proc.pid, proc, job=job)
                bounded_post_kill_wait(proc, timeout_s=2.0)
                return 126, "", "failed atomic Job Object assignment or resume", False

        assert proc.stdout is not None and proc.stderr is not None
        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf, out_dropped, True), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf, err_dropped, False), daemon=True)
        threads = [t_out, t_err]
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + float(timeout_s)
        timed_out = False
        while True:
            if line_cap_hit.is_set():
                kill_process_tree(proc.pid, proc, job=job)
                bounded_post_kill_wait(proc, timeout_s=2.0)
                break
            if proc.poll() is not None:
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                kill_process_tree(proc.pid, proc, job=job)
                bounded_post_kill_wait(proc, timeout_s=2.0)
                break
            time.sleep(min(0.01, rem))

        for t in threads:
            t.join(timeout=1.0)
        rc = 124 if timed_out else (0 if line_cap_hit.is_set() else int(proc.returncode or 0))
        out_s = bytes(out_buf).decode("utf-8", "replace")
        err_s = bytes(err_buf).decode("utf-8", "replace")
        if out_dropped[0] > 0:
            out_s += f"\n... [{out_dropped[0]} additional stdout bytes dropped at capture cap]"
        if err_dropped[0] > 0:
            err_s += f"\n... [{err_dropped[0]} additional stderr bytes dropped at capture cap]"
        if timed_out and not err_s:
            err_s = f"timed out after {timeout_s}s"
        return rc, out_s, err_s, timed_out
    except OSError as exc:
        return 127, "", f"launch failed: {exc}", False
    finally:
        if proc is not None:
            if proc.poll() is None:
                kill_process_tree(proc.pid, proc, job=job)
                bounded_post_kill_wait(proc, timeout_s=2.0)
            for t in threads:
                if t.is_alive() and t is not threading.current_thread():
                    t.join(timeout=0.5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        if job is not None:
            job.close()


class FastShell:
    """Fast hidden shell engine with zero-spawn built-ins, direct native binaries, warm bash pool, DAG batching, and read-only session monitoring."""

    def __init__(
        self,
        *,
        workdir: str | Path | None = None,
        allowed_root: str | Path | None = None,
        policy: CommandPolicy | None = None,
        pool_size: int = MAX_BATCH_WORKERS,
        spill_dir: str | Path | None = None,
        session_id: str = "omny-fast-shell",
        extra_env_allowlist: frozenset[str] = frozenset(),
    ) -> None:
        self.workdir = Path(workdir).expanduser().resolve() if workdir is not None else Path.cwd().resolve()
        self.allowed_root = Path(allowed_root).expanduser().resolve() if allowed_root is not None else None
        self._real_allowed_root = Path(os.path.realpath(self.allowed_root)) if self.allowed_root is not None else None
        self._real_allowed_root_norm = (
            os.path.normcase(str(self._real_allowed_root)) if self._real_allowed_root is not None else None
        )
        self._policy = policy or CommandPolicy.default()
        self._session_id = session_id
        self._extra_env_allowlist = extra_env_allowlist
        self._pool_size = max(1, min(MAX_BATCH_WORKERS, int(pool_size)))
        self._pool_lock = threading.Lock()
        self._pool: list[PersistentBashSession] = []
        self._in_use: set[int] = set()
        self._closed = False
        self._cache = _BoundedRamCache()
        self._spill_dir = (
            Path(spill_dir).expanduser().resolve()
            if spill_dir is not None
            else (Path(tempfile.gettempdir()) / "omny-fast-shell-logs")
        )
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, _ManagedSession | _SessionReservation] = {}
        self._direct_bins: dict[str, str] = {}
        for _b in ("git", "rg", "fd"):
            _found = shutil.which(_b)
            if _found:
                self._direct_bins[_b] = _found
        atexit.register(self.close)

    def _filtered_child_env(self) -> dict[str, str]:
        return build_allowlisted_child_env(extra_allowlist=self._extra_env_allowlist)

    def _path_in_roots(self, target: Path, extra_roots: Sequence[Path] = (), *, already_real: bool = False) -> bool:
        if self._real_allowed_root is None:
            return True
        real_target = target if already_real else Path(os.path.realpath(target))
        if real_target.is_relative_to(self._real_allowed_root):
            return True
        for root in extra_roots:
            if real_target.is_relative_to(Path(os.path.realpath(root))):
                return True
        return False

    def _resolve_safe_dir_or_path(
        self,
        raw_path: str,
        cwd: Path,
        *,
        must_exist: bool = True,
        recursive: bool = False,
        extra_roots: Sequence[Path] = (),
        verified_parent: Path | None = None,
    ) -> tuple[Path | None, str | None, bool]:
        raw = str(raw_path or "").strip()
        if not raw or "\x00" in raw:
            return None, "invalid empty or NUL path", True
        if raw.startswith("\\\\") and not raw.startswith("\\\\?\\"):
            return None, "UNC/network paths are refused", True
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        abs_cand = Path(os.path.abspath(str(candidate)))
        if has_link_component(abs_cand, stop_at=verified_parent):
            return None, f"refusing symlink or junction path: {raw}", True
        if not self._path_in_roots(abs_cand, extra_roots, already_real=(verified_parent is not None)):
            return None, f"path escapes allowed_root: {raw}", True
        policy_err = self._policy.check_path(abs_cand, cwd, recursive=recursive)
        if policy_err:
            return None, policy_err, True
        if verified_parent is not None and not must_exist:
            return abs_cand, None, False
        try:
            resolved = abs_cand if (verified_parent is not None and abs_cand.exists()) else abs_cand.resolve(strict=must_exist)
        except OSError:
            return None, f"path does not exist: {raw}", False
        if verified_parent is None:
            if not self._path_in_roots(resolved, extra_roots, already_real=True):
                return None, f"path escapes allowed_root: {raw}", True
            final_err = self._policy.check_path(resolved, cwd, recursive=recursive)
            if final_err:
                return None, final_err, True
        return resolved, None, False

    def _read_verified_file(
        self,
        raw_path: str,
        cwd: Path,
        *,
        extra_roots: Sequence[Path] = (),
        cache: bool = True,
        verified_parent: Path | None = None,
    ) -> tuple[Path | None, bytes | None, tuple[int, int] | None, str | None, bool]:
        """Open file once, verify kernel final path against allowed_root and policy, then read from the same handle."""
        resolved, err, blocked = self._resolve_safe_dir_or_path(
            raw_path, cwd, must_exist=True, recursive=False, extra_roots=extra_roots, verified_parent=verified_parent
        )
        if err or resolved is None:
            return None, None, None, err, blocked
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(str(resolved), flags)
        except OSError as exc:
            return None, None, None, f"cannot open {raw_path}: {exc}", False
        try:
            st = os.fstat(fd)
            if not stat_mod.S_ISREG(st.st_mode):
                return None, None, None, f"not a regular file: {raw_path}", False
            final_path = final_path_for_fd(fd, resolved)
            if final_path is None:
                return None, None, None, f"refusing unverifiable handle path: {raw_path}", True
            if not self._path_in_roots(final_path, extra_roots, already_real=True):
                return None, None, None, f"path escapes allowed_root: {raw_path}", True
            final_err = self._policy.check_path(final_path, cwd, recursive=False)
            if final_err:
                return None, None, None, final_err, True
            if st.st_size > MAX_BUILTIN_FILE_BYTES:
                return None, None, None, f"file exceeds built-in {MAX_BUILTIN_FILE_BYTES} byte limit: {raw_path}", False
            sig = (int(st.st_mtime_ns), int(st.st_size))
            hit, cached_bytes = self._cache.get("bytes", final_path, sig) if cache else (False, None)
            if hit:
                return final_path, cached_bytes, sig, None, False
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BUILTIN_FILE_BYTES:
                    return None, None, None, f"file exceeds built-in {MAX_BUILTIN_FILE_BYTES} byte limit: {raw_path}", False
                chunks.append(chunk)
            data = b"".join(chunks)
            if cache:
                self._cache.put("bytes", final_path, sig, data, len(data))
            return final_path, data, sig, None, False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _read_verified_text(
        self,
        raw_path: str,
        cwd: Path,
        *,
        extra_roots: Sequence[Path] = (),
        verified_parent: Path | None = None,
    ) -> tuple[Path | None, str | None, tuple[int, int] | None, str | None, bool]:
        final_path, data, sig, err, blocked = self._read_verified_file(
            raw_path, cwd, extra_roots=extra_roots, verified_parent=verified_parent
        )
        if err or data is None or final_path is None or sig is None:
            return None, None, None, err, blocked
        if b"\x00" in data[:8192]:
            return None, None, None, f"binary file cannot be read as text: {raw_path}", False
        return final_path, data.decode("utf-8", "replace"), sig, None, False

    def _borrow_bash(self) -> PersistentBashSession:
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("FastShell is closed")
            for sess in self._pool:
                if id(sess) not in self._in_use:
                    self._in_use.add(id(sess))
                    return sess
            if len(self._pool) < self._pool_size:
                sess = PersistentBashSession(
                    workdir=self.workdir,
                    allowed_root=self.allowed_root,
                    policy=self._policy,
                    base_env=self._filtered_child_env(),
                    session_id=f"{self._session_id}-{len(self._pool)}",
                )
                self._pool.append(sess)
                self._in_use.add(id(sess))
                return sess
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            time.sleep(0.005)
            with self._pool_lock:
                if self._closed:
                    raise RuntimeError("FastShell is closed")
                for sess in self._pool:
                    if id(sess) not in self._in_use:
                        self._in_use.add(id(sess))
                        return sess
        raise TimeoutError("timed out waiting for a persistent bash worker slot")

    def _return_bash(self, sess: PersistentBashSession) -> None:
        with self._pool_lock:
            self._in_use.discard(id(sess))

    def _resolve_cwd(self, cwd: str | Path | None) -> tuple[Path | None, str | None]:
        if cwd is None or str(cwd).strip() == "":
            target = self.workdir
        else:
            raw = Path(cwd).expanduser()
            target = raw if raw.is_absolute() else (self.workdir / raw)
        abs_t = Path(os.path.abspath(str(target)))
        if has_link_component(abs_t):
            return None, f"refusing symlink or junction cwd: {cwd}"
        try:
            resolved = abs_t.resolve(strict=True)
        except OSError:
            return None, f"working directory does not exist: {cwd or self.workdir}"
        if not resolved.is_dir():
            return None, f"working directory is not a directory: {resolved}"
        if self._real_allowed_root is not None:
            if not Path(os.path.realpath(resolved)).is_relative_to(self._real_allowed_root):
                return None, f"cwd escapes allowed_root: {resolved}"
        return resolved, None

    def _try_builtin(self, cmd: str, cwd: Path, timeout_s: float) -> tuple[bool, int, str, str, bool]:
        """Execute safe single-stage commands in-process without spawning any child process."""
        del timeout_s
        stripped = cmd.strip()
        if not stripped or _has_unquoted_shell_meta(stripped):
            return False, 0, "", "", False
        try:
            argv = shlex.split(stripped, posix=True)
        except ValueError:
            return False, 0, "", "", False
        if not argv:
            return False, 0, "", "", False

        op = argv[0].casefold()
        args = argv[1:]

        if op == "true" and not args:
            return True, 0, "", "", False
        if op == "false" and not args:
            return True, 1, "", "", False
        if op == "pwd" and not args:
            return True, 0, str(cwd) + "\n", "", False
        if op == "echo":
            if any("$" in a for a in args):
                return False, 0, "", "", False
            if args and args[0] == "-n":
                return True, 0, " ".join(args[1:]), "", False
            return True, 0, " ".join(args) + "\n", "", False

        if op == "stat" and len(args) == 1:
            resolved, err, blocked = self._resolve_safe_dir_or_path(args[0], cwd)
            if err or resolved is None:
                return True, (126 if blocked else 1), "", err or "stat failed", blocked
            if resolved.is_dir():
                st = resolved.stat()
                info = {"path": str(resolved), "is_dir": True, "bytes": st.st_size, "mtime_ns": st.st_mtime_ns}
                return True, 0, json.dumps(info, ensure_ascii=False) + "\n", "", False
            fpath, data, sig, rerr, rblk = self._read_verified_file(args[0], cwd)
            if rerr or data is None or fpath is None or sig is None:
                return True, (126 if rblk else 1), "", rerr or "stat failed", rblk
            info = {
                "path": str(fpath),
                "is_dir": False,
                "bytes": sig[1],
                "mtime_ns": sig[0],
                "sha256_16": hashlib.sha256(data).hexdigest()[:16],
            }
            if b"\x00" not in data[:4096]:
                info["lines"] = data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
            return True, 0, json.dumps(info, ensure_ascii=False) + "\n", "", False

        if op == "slice" and 2 <= len(args) <= 3:
            try:
                start = max(1, int(args[1]))
                end = int(args[2]) if len(args) == 3 else (start + 120)
            except ValueError:
                return True, 2, "", "usage: slice <path> <start_line> [end_line]", False
            if end < start:
                end = start
            end = min(end, start + 500)
            fpath, text, _, err, blocked = self._read_verified_text(args[0], cwd)
            if err or text is None or fpath is None:
                return True, (126 if blocked else 1), "", err or "read error", blocked
            lines = text.splitlines()
            body = [f"L{i}: {lines[i - 1]}" for i in range(start, min(end, len(lines)) + 1)]
            header = f"# {fpath.name} (L{start}-L{min(end, len(lines))} of {len(lines)})\n"
            return True, 0, header + "\n".join(body) + ("\n" if body else ""), "", False

        if op == "outline" and len(args) == 1:
            fpath, text, sig, err, blocked = self._read_verified_text(args[0], cwd)
            if err or text is None or fpath is None or sig is None:
                return True, (126 if blocked else 1), "", err or "read error", blocked
            hit, cached = self._cache.get("outline", fpath, sig)
            if hit:
                syms = cached
            else:
                syms = _extract_outline(fpath, text)
                self._cache.put("outline", fpath, sig, syms, sum(len(s) for s in syms) + 64)
            out_text = "\n".join(syms) + ("\n" if syms else "(no symbols found)\n")
            return True, 0, out_text, "", False

        if op == "jq" and len(args) == 2:
            expr, file_arg = args[0], args[1]
            _, text, _, err, blocked = self._read_verified_text(file_arg, cwd)
            if err or text is None:
                return True, (126 if blocked else 1), "", err or "read error", blocked
            try:
                parsed = json.loads(text)
                res = _eval_jq_expr(parsed, expr)
            except (ValueError, json.JSONDecodeError) as exc:
                return True, 2, "", str(exc), False
            return True, 0, json.dumps(res, indent=2, ensure_ascii=False) + "\n", "", False

        if op == "diff" and len(args) == 2:
            _, ta, _, ea, ba = self._read_verified_text(args[0], cwd)
            if ea or ta is None:
                return True, (126 if ba else 1), "", ea or "read error", ba
            _, tb, _, eb, bb = self._read_verified_text(args[1], cwd)
            if eb or tb is None:
                return True, (126 if bb else 1), "", eb or "read error", bb
            diff_lines = list(
                difflib.unified_diff(
                    ta.splitlines(keepends=True),
                    tb.splitlines(keepends=True),
                    fromfile=str(args[0]),
                    tofile=str(args[1]),
                )
            )
            return True, (1 if diff_lines else 0), "".join(diff_lines), "", False

        if op == "find":
            root_arg = "."
            glob_pat = "*"
            ext_filter = ""
            max_items = 200
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok in ("--glob", "-g") and idx + 1 < len(args):
                    glob_pat = args[idx + 1]
                    idx += 2
                elif tok in ("--ext", "-e") and idx + 1 < len(args):
                    ext_filter = "." + args[idx + 1].lstrip(".").casefold()
                    idx += 2
                elif tok in ("--max", "-m") and idx + 1 < len(args):
                    try:
                        max_items = max(1, min(MAX_FIND_RESULTS, int(args[idx + 1])))
                    except ValueError:
                        return True, 2, "", "invalid --max integer", False
                    idx += 2
                elif not tok.startswith("-"):
                    root_arg = tok
                    idx += 1
                else:
                    return False, 0, "", "", False
            root_path, err, blocked = self._resolve_safe_dir_or_path(root_arg, cwd, recursive=True)
            if err or root_path is None or not root_path.is_dir():
                return True, (126 if blocked else 1), "", err or f"not a directory: {root_arg}", blocked
            found: list[str] = []
            stack: list[Path] = [root_path]
            truncated = False
            while stack:
                cur = stack.pop()
                try:
                    entries = sorted(os.scandir(cur), key=lambda e: e.name)
                except OSError:
                    continue
                dirs_next: list[Path] = []
                for entry in entries:
                    if entry.name in SKIP_WALK_DIRS:
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        p = Path(entry.path)
                        if is_link_or_junction(p):
                            continue
                        if self._policy.check_path(p, cwd, recursive=False):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            dirs_next.append(p)
                            continue
                    except OSError:
                        continue
                    if ext_filter and Path(entry.name).suffix.casefold() != ext_filter:
                        continue
                    if glob_pat != "*" and not fnmatch.fnmatch(entry.name, glob_pat):
                        continue
                    rel = p.relative_to(root_path).as_posix()
                    found.append(rel)
                    if len(found) >= max_items:
                        truncated = True
                        break
                if truncated:
                    break
                for d in reversed(dirs_next):
                    stack.append(d)
            out = "\n".join(found) + ("\n" if found else "")
            if truncated:
                out += f"# (capped at {max_items} files)\n"
            return True, 0, out, "", False

        if op == "search-log":
            max_hits = 6
            max_b = 4000
            pos_sl: list[str] = []
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok in ("--limit", "-n") and idx + 1 < len(args):
                    try:
                        max_hits = max(1, min(20, int(args[idx + 1])))
                    except ValueError:
                        return True, 2, "", "invalid --limit integer", False
                    idx += 2
                elif tok == "--max-bytes" and idx + 1 < len(args):
                    try:
                        max_b = max(512, min(16000, int(args[idx + 1])))
                    except ValueError:
                        return True, 2, "", "invalid --max-bytes integer", False
                    idx += 2
                elif not tok.startswith("-"):
                    pos_sl.append(tok)
                    idx += 1
                else:
                    return True, 2, "", "usage: search-log <path> <query> [--limit N] [--max-bytes B]", False
            if len(pos_sl) < 2:
                return True, 2, "", "usage: search-log <path> <query> [--limit N] [--max-bytes B]", False
            spill_extra: tuple[Path, ...] = ()
            if (
                Path(pos_sl[0]).suffix.casefold() == ".log"
                and self._spill_dir is not None
                and self._spill_dir.is_dir()
                and not has_link_component(Path(os.path.abspath(str(self._spill_dir))))
            ):
                spill_extra = (self._spill_dir,)
            fpath, text, _, err, blocked = self._read_verified_text(pos_sl[0], cwd, extra_roots=spill_extra)
            if err or text is None or fpath is None:
                return True, (126 if blocked else 1), "", err or "read error", blocked
            query_str = " ".join(pos_sl[1:])
            res_sl = search_log_fts5(text, query_str, limit=max_hits, max_bytes=max_b, source_label=fpath.name)
            if not res_sl["ok"]:
                return True, 2, "", str(res_sl.get("error") or "invalid query"), False
            return True, (0 if res_sl["match_count"] > 0 else 1), res_sl["text"] + "\n", "", False

        if op == "grep":
            fixed = False
            ignore_case = False
            glob_pat = ""
            max_hits = 100
            pos: list[str] = []
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok in ("--fixed", "-F"):
                    fixed = True
                    idx += 1
                elif tok in ("--ignore-case", "-i"):
                    ignore_case = True
                    idx += 1
                elif tok in ("--glob", "-g") and idx + 1 < len(args):
                    glob_pat = args[idx + 1]
                    idx += 2
                elif tok in ("--max", "-m") and idx + 1 < len(args):
                    try:
                        max_hits = max(1, min(MAX_GREP_RESULTS, int(args[idx + 1])))
                    except ValueError:
                        return True, 2, "", "invalid --max integer", False
                    idx += 2
                elif not tok.startswith("-"):
                    pos.append(tok)
                    idx += 1
                else:
                    return False, 0, "", "", False
            if not (1 <= len(pos) <= 2):
                return False, 0, "", "", False
            pattern = pos[0]
            target_arg = pos[1] if len(pos) == 2 else "."
            target, err, blocked = self._resolve_safe_dir_or_path(target_arg, cwd, recursive=True)
            if err or target is None:
                return True, (126 if blocked else 1), "", err or f"invalid path: {target_arg}", blocked
            flags = re.IGNORECASE if ignore_case else 0
            try:
                rx = re.compile(re.escape(pattern) if fixed else pattern, flags)
            except re.error as exc:
                return True, 2, "", f"invalid regex: {exc}", False

            if target.is_file():
                fpath, text, _, rerr, rblk = self._read_verified_text(target_arg, cwd)
                if rerr or text is None or fpath is None:
                    return True, (126 if rblk else 1), "", rerr or "read error", rblk
                hits = []
                for ln_no, line in enumerate(text.splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{fpath.name}:{ln_no}:{line[:240]}")
                        if len(hits) >= max_hits:
                            break
                return True, (0 if hits else 1), ("\n".join(hits) + ("\n" if hits else "")), "", False

            if target.is_dir():
                hits = []
                stack_g: list[Path] = [target]
                while stack_g and len(hits) < max_hits:
                    cur = stack_g.pop()
                    try:
                        entries = sorted(os.scandir(cur), key=lambda e: e.name)
                    except OSError:
                        continue
                    dirs_next_g: list[Path] = []
                    for entry in entries:
                        if entry.name in SKIP_WALK_DIRS:
                            continue
                        try:
                            if entry.is_symlink():
                                continue
                            p = Path(entry.path)
                            if is_link_or_junction(p):
                                continue
                            if self._policy.check_path(p, cwd, recursive=False):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                dirs_next_g.append(p)
                                continue
                        except OSError:
                            continue
                        if glob_pat and not fnmatch.fnmatch(entry.name, glob_pat):
                            continue
                        fpath, text, _, rerr, _ = self._read_verified_text(str(p), cwd, verified_parent=cur)
                        if rerr or text is None or fpath is None:
                            continue
                        rel = p.relative_to(target).as_posix()
                        for ln_no, line in enumerate(text.splitlines(), 1):
                            if rx.search(line):
                                hits.append(f"{rel}:{ln_no}:{line[:240]}")
                                if len(hits) >= max_hits:
                                    break
                        if len(hits) >= max_hits:
                            break
                    for d in reversed(dirs_next_g):
                        stack_g.append(d)
                return True, (0 if hits else 1), ("\n".join(hits) + ("\n" if hits else "")), "", False

            return False, 0, "", "", False

        return False, 0, "", "", False

    def _try_direct_exec(self, cmd: str, cwd: Path, timeout_s: float) -> tuple[bool, int, str, str, bool, bool]:
        """Run safe single-stage native binaries (read-only git, rg, fd) directly inside a Win32 Job Object."""
        stripped = cmd.strip()
        if not stripped or _has_unquoted_shell_meta(stripped):
            return False, 0, "", "", False, False
        try:
            argv = shlex.split(stripped, posix=True)
        except ValueError:
            return False, 0, "", "", False, False
        if not argv:
            return False, 0, "", "", False, False
        op = argv[0].casefold()
        exe = self._direct_bins.get(op)
        if not exe:
            return False, 0, "", "", False, False

        if op == "git":
            if len(argv) < 2:
                return False, 0, "", "", False, False
            subcmd = argv[1].casefold()
            if subcmd not in SAFE_DIRECT_GIT_SUBCOMMANDS:
                return False, 0, "", "", False, False
            for tok in argv[1:]:
                low = tok.casefold()
                if low == "-c" or any(low == f or low.startswith(f + "=") for f in FORBIDDEN_DIRECT_GIT_FLAGS):
                    return False, 0, "", "", False, False
                if tok == "-C":
                    return False, 0, "", "", False, False
        elif op in ("rg", "fd"):
            non_flag_pos = 0
            for tok in argv[1:]:
                low = tok.casefold()
                if any(low == f or low.startswith(f + "=") for f in FORBIDDEN_DIRECT_SEARCH_FLAGS):
                    return False, 0, "", "", False, False
                if tok.startswith("-"):
                    continue
                non_flag_pos += 1
                if non_flag_pos >= 2:
                    _, perr, pblk = self._resolve_safe_dir_or_path(tok, cwd, must_exist=False, recursive=True)
                    if perr:
                        return True, 126, "", perr, False, pblk

        rc, out_s, err_s, timed_out = _bounded_capture_run(
            [exe, *argv[1:]],
            cwd=cwd,
            env=self._filtered_child_env(),
            timeout_s=float(timeout_s),
        )
        return True, rc, out_s, err_s, timed_out, (rc == 126 and "blocked" in err_s.lower())

    def run(
        self,
        cmd: str,
        *,
        cwd: str | Path | None = None,
        timeout_s: float = 30.0,
        digest: bool = True,
        max_inline_bytes: int = DEFAULT_MAX_INLINE_BYTES,
    ) -> dict[str, Any]:
        """Run one command via zero-spawn built-ins, direct native binaries, or warm persistent bash."""
        t0 = time.perf_counter()
        with self._pool_lock:
            if self._closed:
                return {
                    "ok": False,
                    "exit_code": 126,
                    "backend": "closed",
                    "blocked": True,
                    "validation_error": False,
                    "block_reason": "FastShell is closed",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "output": "",
                    "stderr": "FastShell is closed",
                    "truncated": False,
                    "saved_path": None,
                }
        if not isinstance(cmd, str) or not cmd.strip():
            return {
                "ok": False,
                "exit_code": 2,
                "backend": "validation",
                "blocked": True,
                "validation_error": True,
                "block_reason": "cmd must be a non-empty string",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": "",
                "stderr": "cmd must be a non-empty string",
                "truncated": False,
                "saved_path": None,
            }
        if "\x00" in cmd:
            return {
                "ok": False,
                "exit_code": 126,
                "backend": "policy",
                "blocked": True,
                "validation_error": True,
                "block_reason": "command must not contain NUL bytes",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": "",
                "stderr": "command must not contain NUL bytes",
                "truncated": False,
                "saved_path": None,
            }
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or not (0.2 <= float(timeout_s) <= 300.0)
        ):
            return {
                "ok": False,
                "exit_code": 2,
                "backend": "validation",
                "blocked": True,
                "validation_error": True,
                "block_reason": "timeout_s must be in [0.2, 300]",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": "",
                "stderr": "timeout_s must be in [0.2, 300]",
                "truncated": False,
                "saved_path": None,
            }

        resolved_cwd, cwd_err = self._resolve_cwd(cwd)
        if cwd_err or resolved_cwd is None:
            return {
                "ok": False,
                "exit_code": 126,
                "backend": "policy",
                "blocked": True,
                "validation_error": True,
                "block_reason": cwd_err or "invalid cwd",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": "",
                "stderr": cwd_err or "invalid cwd",
                "truncated": False,
                "saved_path": None,
            }

        # 1. policy check before any built-in, direct binary, or bash execution
        policy_block = self._policy.check_command(cmd, str(resolved_cwd))
        if policy_block:
            return {
                "ok": False,
                "exit_code": 126,
                "backend": "policy",
                "blocked": True,
                "validation_error": False,
                "block_reason": policy_block,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": "",
                "stderr": policy_block,
                "truncated": False,
                "saved_path": None,
            }

        # 2. zero-spawn in-process built-ins
        handled, rc, out, err, b_blocked = self._try_builtin(cmd, resolved_cwd, float(timeout_s))
        if handled:
            combined = out if not err else (f"{out}\n[stderr]\n{err}" if out else err)
            if digest:
                dig = smart_digest(combined, max_bytes=max_inline_bytes, spill_dir=self._spill_dir, label="builtin")
                final_out, truncated, saved_path = dig["text"], dig["truncated"], dig["saved_path"]
            else:
                final_out, truncated, saved_path = combined, False, None
            return {
                "ok": (rc == 0 and not b_blocked),
                "exit_code": rc,
                "backend": "builtin",
                "blocked": b_blocked,
                "validation_error": False,
                "block_reason": err if b_blocked else "",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": final_out,
                "stderr": err if not digest else "",
                "truncated": truncated,
                "saved_path": saved_path,
            }

        # 3. direct native binary execution (read-only git, rg, fd)
        d_handled, d_rc, d_out, d_err, d_to, d_blk = self._try_direct_exec(cmd, resolved_cwd, float(timeout_s))
        if d_handled:
            combined = d_out if not d_err else (f"{d_out}\n[stderr]\n{d_err}" if d_out else d_err)
            if digest:
                dig = smart_digest(combined, max_bytes=max_inline_bytes, spill_dir=self._spill_dir, label="direct")
                final_out, truncated, saved_path = dig["text"], dig["truncated"], dig["saved_path"]
            else:
                final_out, truncated, saved_path = combined, False, None
            return {
                "ok": (d_rc == 0 and not d_to and not d_blk),
                "exit_code": int(d_rc),
                "backend": "direct-native",
                "blocked": d_blk,
                "validation_error": False,
                "block_reason": d_err if d_blk else "",
                "timed_out": d_to,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": final_out,
                "stderr": d_err if not digest else "",
                "truncated": truncated,
                "saved_path": saved_path,
            }

        # 4. warm persistent hidden POSIX shell
        sess = self._borrow_bash()
        try:
            res = sess.run(cmd, cwd=resolved_cwd, timeout=float(timeout_s))
        finally:
            self._return_bash(sess)

        combined = res.stdout if not res.stderr else (f"{res.stdout}\n[stderr]\n{res.stderr}" if res.stdout else res.stderr)
        if digest:
            dig = smart_digest(combined, max_bytes=max_inline_bytes, spill_dir=self._spill_dir, label="bash")
            final_out, truncated, saved_path = dig["text"], dig["truncated"], dig["saved_path"]
        else:
            final_out, truncated, saved_path = combined, False, None
        return {
            "ok": (res.exit_code == 0 and not res.blocked and not res.timed_out),
            "exit_code": int(res.exit_code),
            "backend": "persistent-bash",
            "blocked": bool(res.blocked),
            "validation_error": False,
            "block_reason": str(res.block_reason or ""),
            "timed_out": bool(res.timed_out),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "output": final_out,
            "stderr": res.stderr if not digest else "",
            "truncated": truncated,
            "saved_path": saved_path,
        }

    def run_batch(
        self,
        commands: Sequence[str | Mapping[str, Any]],
        *,
        cwd: str | Path | None = None,
        parallel: bool = True,
        fail_fast: bool = False,
        timeout_s: float = 30.0,
        digest: bool = True,
        max_total_bytes: int = DEFAULT_MAX_INLINE_BYTES,
    ) -> dict[str, Any]:
        """Run up to 16 commands in validated topological DAG order (sequential or parallel) in one round-trip."""
        t0 = time.perf_counter()
        with self._pool_lock:
            if self._closed:
                return {"ok": False, "validation_error": False, "error": "FastShell is closed", "results": [], "elapsed_ms": 0.0}
        if not isinstance(commands, (list, tuple)) or not commands:
            return {"ok": False, "validation_error": True, "error": "commands must be a non-empty list", "results": [], "elapsed_ms": 0.0}
        if len(commands) > MAX_BATCH_COMMANDS:
            return {
                "ok": False,
                "validation_error": True,
                "error": f"commands length {len(commands)} exceeds cap {MAX_BATCH_COMMANDS}",
                "results": [],
                "elapsed_ms": 0.0,
            }

        specs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        allowed_keys = {"id", "cmd", "cwd", "timeout_s", "depends_on"}
        for idx, raw_item in enumerate(commands):
            if isinstance(raw_item, str):
                spec = {
                    "id": f"c{idx}",
                    "cmd": raw_item,
                    "cwd": cwd,
                    "timeout_s": timeout_s,
                    "depends_on": [],
                }
            elif isinstance(raw_item, Mapping):
                extra = set(raw_item.keys()) - allowed_keys
                if extra:
                    return {"ok": False, "validation_error": True, "error": f"unknown keys in batch item {idx}: {sorted(extra)}", "results": [], "elapsed_ms": 0.0}
                item_id = str(raw_item.get("id") or f"c{idx}").strip()
                if not item_id or len(item_id) > 48:
                    return {"ok": False, "validation_error": True, "error": f"invalid item id at index {idx}", "results": [], "elapsed_ms": 0.0}
                deps_raw = raw_item.get("depends_on")
                if deps_raw is None:
                    deps: list[str] = []
                elif isinstance(deps_raw, str):
                    deps = [deps_raw.strip()] if deps_raw.strip() else []
                elif isinstance(deps_raw, (list, tuple)) and all(isinstance(d, str) for d in deps_raw):
                    deps = [d.strip() for d in deps_raw if d.strip()]
                else:
                    return {"ok": False, "validation_error": True, "error": f"invalid depends_on for {item_id}", "results": [], "elapsed_ms": 0.0}
                spec = {
                    "id": item_id,
                    "cmd": raw_item.get("cmd", ""),
                    "cwd": raw_item.get("cwd") if raw_item.get("cwd") not in (None, "") else cwd,
                    "timeout_s": raw_item.get("timeout_s", timeout_s),
                    "depends_on": deps,
                }
            else:
                return {"ok": False, "validation_error": True, "error": f"invalid batch entry at index {idx}", "results": [], "elapsed_ms": 0.0}
            if spec["id"] in seen_ids:
                return {"ok": False, "validation_error": True, "error": f"duplicate batch id: {spec['id']}", "results": [], "elapsed_ms": 0.0}
            seen_ids.add(spec["id"])
            specs.append(spec)

        by_id = {s["id"]: s for s in specs}
        for s in specs:
            for dep in s["depends_on"]:
                if dep not in by_id:
                    return {"ok": False, "validation_error": True, "error": f"unknown depends_on {dep!r} in {s['id']!r}", "results": [], "elapsed_ms": 0.0}
                if dep == s["id"]:
                    return {"ok": False, "validation_error": True, "error": f"self dependency in {s['id']!r}", "results": [], "elapsed_ms": 0.0}

        # kahn topological sort validates acyclicity and yields valid sequential execution order
        indeg: dict[str, int] = {s["id"]: len(s["depends_on"]) for s in specs}
        dependents: dict[str, list[str]] = {s["id"]: [] for s in specs}
        for s in specs:
            for dep in s["depends_on"]:
                dependents[dep].append(s["id"])
        ready_q: deque[str] = deque(s["id"] for s in specs if indeg[s["id"]] == 0)
        topo_order: list[str] = []
        while ready_q:
            nid = ready_q.popleft()
            topo_order.append(nid)
            for child in dependents[nid]:
                indeg[child] -= 1
                if indeg[child] == 0:
                    ready_q.append(child)
        if len(topo_order) != len(specs):
            return {"ok": False, "validation_error": True, "error": "dependency cycle detected in batch", "results": [], "elapsed_ms": 0.0}

        per_item_budget = max(512, int((max_total_bytes - 600) // max(1, len(specs))))
        results_map: dict[str, dict[str, Any]] = {}
        aborted = False

        if not parallel:
            for sid in topo_order:
                s = by_id[sid]
                if aborted or any(not results_map[d]["ok"] for d in s["depends_on"]):
                    results_map[sid] = {
                        "id": sid,
                        "ok": False,
                        "skipped": True,
                        "blocked": False,
                        "exit_code": 125,
                        "backend": "skipped",
                        "duration_ms": 0.0,
                        "output": "",
                        "stderr": "skipped due to failed dependency or fail_fast",
                    }
                    continue
                res = self.run(
                    s["cmd"],
                    cwd=s["cwd"],
                    timeout_s=s["timeout_s"],
                    digest=digest,
                    max_inline_bytes=per_item_budget,
                )
                results_map[sid] = {"id": sid, "skipped": False, **res}
                if fail_fast and not res["ok"]:
                    aborted = True
        else:
            in_flight: dict[Any, str] = {}
            remaining = list(topo_order)
            max_workers = self._pool_size
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="fshell-batch") as pool:
                while remaining or in_flight:
                    still_waiting: list[str] = []
                    for sid in remaining:
                        s = by_id[sid]
                        deps = s["depends_on"]
                        if all(d in results_map for d in deps):
                            if aborted or any(not results_map[d]["ok"] for d in deps):
                                results_map[sid] = {
                                    "id": sid,
                                    "ok": False,
                                    "skipped": True,
                                    "blocked": False,
                                    "exit_code": 125,
                                    "backend": "skipped",
                                    "duration_ms": 0.0,
                                    "output": "",
                                    "stderr": "skipped due to failed dependency or fail_fast",
                                }
                            elif len(in_flight) < max_workers:
                                fut = pool.submit(
                                    self.run,
                                    s["cmd"],
                                    cwd=s["cwd"],
                                    timeout_s=s["timeout_s"],
                                    digest=digest,
                                    max_inline_bytes=per_item_budget,
                                )
                                in_flight[fut] = sid
                            else:
                                still_waiting.append(sid)
                        else:
                            still_waiting.append(sid)
                    remaining = still_waiting
                    if not in_flight:
                        if not remaining:
                            break
                        continue
                    done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done_futs:
                        sid = in_flight.pop(fut)
                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = {
                                "ok": False,
                                "exit_code": 1,
                                "backend": "error",
                                "blocked": False,
                                "block_reason": "",
                                "duration_ms": 0.0,
                                "output": "",
                                "stderr": f"{type(exc).__name__}: {exc}",
                                "truncated": False,
                                "saved_path": None,
                            }
                        results_map[sid] = {"id": sid, "skipped": False, **res}
                        if fail_fast and not res["ok"]:
                            aborted = True

        ordered = [results_map[s["id"]] for s in specs]
        passed = sum(1 for r in ordered if r.get("ok"))
        blocked = sum(1 for r in ordered if r.get("blocked"))
        skipped = sum(1 for r in ordered if r.get("skipped"))
        failed = len(ordered) - passed
        payload = {
            "ok": failed == 0,
            "validation_error": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "total": len(ordered),
            "passed": passed,
            "failed": failed,
            "blocked": blocked,
            "skipped": skipped,
            "results": ordered,
        }
        if digest and utf8_len(json.dumps(payload, ensure_ascii=False)) > max_total_bytes:
            for item in ordered:
                if item.get("output") and utf8_len(item["output"]) > 400:
                    item["output"] = clip_utf8_bytes(item["output"], 380) + "\n... [batch trimmed]"
                    item["truncated"] = True
        return payload

    def session(
        self,
        action: str,
        *,
        name: str = "",
        cmd: str = "",
        cwd: str | Path | None = None,
        max_bytes: int = 8000,
    ) -> dict[str, Any]:
        """Manage Job-Object-contained read-only background servers and watchers (start, read, kill, list)."""
        act = str(action or "").strip().casefold()
        if act == "list":
            with self._sessions_lock:
                items = [
                    {
                        "name": s.name,
                        "pid": s.proc.pid,
                        "alive": s.proc.poll() is None,
                        "exit_code": s.proc.poll(),
                        "cwd": s.cwd,
                        "uptime_s": round(time.monotonic() - s.started_at, 1),
                    }
                    for s in self._sessions.values()
                    if isinstance(s, _ManagedSession)
                ]
            return {"ok": True, "action": "list", "sessions": items}

        clean_name = str(name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,48}", clean_name):
            return {"ok": False, "validation_error": True, "action": act, "error": "name must match [A-Za-z0-9._-]{1,48}"}

        if act == "start":
            if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
                return {"ok": False, "validation_error": True, "action": "start", "error": "cmd must be a valid non-empty string"}
            try:
                head_toks = shlex.split(cmd.strip(), posix=True)
            except ValueError:
                head_toks = []
            if head_toks and Path(head_toks[0]).stem.casefold() in INTERACTIVE_SESSION_BINS and len(head_toks) == 1:
                return {"ok": False, "blocked": True, "action": "start", "error": "interactive shell sessions are disallowed"}
            resolved_cwd, cwd_err = self._resolve_cwd(cwd)
            if cwd_err or resolved_cwd is None:
                return {"ok": False, "validation_error": True, "action": "start", "error": cwd_err or "invalid cwd"}
            policy_block = self._policy.check_command(cmd, str(resolved_cwd))
            if policy_block:
                return {"ok": False, "blocked": True, "action": "start", "error": policy_block}

            evict_old: list[_ManagedSession] = []
            reservation = _SessionReservation()
            max_sessions_hit = False
            with self._sessions_lock:
                if self._closed:
                    return {"ok": False, "action": "start", "error": "shell is closed"}
                existing = self._sessions.get(clean_name)
                if isinstance(existing, _SessionReservation):
                    return {"ok": False, "action": "start", "error": f"session {clean_name!r} is starting"}
                if isinstance(existing, _ManagedSession):
                    if existing.proc.poll() is None:
                        return {"ok": False, "action": "start", "error": f"session {clean_name!r} is already running"}
                    evict_old.append(existing)
                    self._sessions.pop(clean_name, None)
                if len(self._sessions) >= MAX_SESSIONS:
                    completed_keys = [
                        k for k, v in self._sessions.items()
                        if isinstance(v, _ManagedSession) and v.proc.poll() is not None
                    ]
                    for k in completed_keys:
                        done_sess = self._sessions.pop(k, None)
                        if isinstance(done_sess, _ManagedSession):
                            evict_old.append(done_sess)
                if len(self._sessions) >= MAX_SESSIONS:
                    max_sessions_hit = True
                else:
                    self._sessions[clean_name] = reservation

            for old_sess in evict_old:
                self._kill_session(old_sess)
            if max_sessions_hit:
                return {"ok": False, "action": "start", "error": f"max {MAX_SESSIONS} active sessions reached"}

            job: WindowsJob | None = None
            proc: subprocess.Popen[bytes] | None = None
            try:
                shell_bin = resolve_windows_bash()
                env = self._filtered_child_env()
                job = WindowsJob.create() if os.name == "nt" else None
                if os.name == "nt" and job is None:
                    raise RuntimeError("Windows Job Object containment unavailable")
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(resolved_cwd),
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "env": env,
                    "bufsize": 0,
                }
                if os.name == "nt":
                    assert job is not None
                    popen_kwargs["creationflags"] = WIN_CREATIONFLAGS | (CREATE_SUSPENDED if job.can_suspend else 0)
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen([shell_bin, "--noprofile", "--norc", "-c", cmd], **popen_kwargs)
                if os.name == "nt":
                    assert job is not None
                    assigned = job.assign_proc(proc)
                    resumed = job.resume(proc) if job.can_suspend else True
                    if not assigned or not resumed:
                        raise RuntimeError("failed atomic Job Object assignment or resume")

                ms = _ManagedSession(
                    name=clean_name,
                    cmd=cmd,
                    cwd=str(resolved_cwd),
                    proc=proc,
                    job=job,
                    started_at=time.monotonic(),
                )

                def _pump() -> None:
                    assert proc.stdout is not None
                    fd = proc.stdout.fileno()
                    while True:
                        try:
                            chunk = os.read(fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        ms.append_output(chunk)

                t = threading.Thread(target=_pump, name=f"fshell-sess-{clean_name}", daemon=True)
                t.start()
                ms.threads.append(t)

                with self._sessions_lock:
                    if self._closed or self._sessions.get(clean_name) is not reservation:
                        if self._sessions.get(clean_name) is reservation:
                            self._sessions.pop(clean_name, None)
                        abort_now = True
                    else:
                        self._sessions[clean_name] = ms
                        abort_now = False
                if abort_now:
                    self._kill_session(ms)
                    return {"ok": False, "action": "start", "error": "shell closed during session startup"}
                return {"ok": True, "action": "start", "name": clean_name, "pid": proc.pid, "cwd": str(resolved_cwd)}
            except BaseException as exc:
                with self._sessions_lock:
                    if self._sessions.get(clean_name) is reservation:
                        self._sessions.pop(clean_name, None)
                if proc is not None:
                    kill_process_tree(proc.pid, proc, job=job)
                    bounded_post_kill_wait(proc, timeout_s=2.0)
                    if proc.stdout is not None:
                        try:
                            proc.stdout.close()
                        except OSError:
                            pass
                if job is not None:
                    job.close()
                if isinstance(exc, Exception):
                    return {"ok": False, "action": "start", "error": f"session start failed: {exc}"}
                raise

        if act == "read":
            with self._sessions_lock:
                ms = self._sessions.get(clean_name)
            if not isinstance(ms, _ManagedSession):
                return {"ok": False, "action": "read", "error": f"unknown session {clean_name!r}"}
            raw = ms.read_unread(max_bytes=max_bytes)
            return {
                "ok": True,
                "action": "read",
                "name": clean_name,
                "alive": ms.proc.poll() is None,
                "exit_code": ms.proc.poll(),
                "output": raw.decode("utf-8", "replace"),
            }

        if act == "kill":
            with self._sessions_lock:
                ms = self._sessions.pop(clean_name, None)
            if not isinstance(ms, _ManagedSession):
                return {"ok": False, "action": "kill", "error": f"unknown session {clean_name!r}"}
            self._kill_session(ms)
            return {"ok": True, "action": "kill", "name": clean_name}

        return {"ok": False, "validation_error": True, "action": act, "error": "action must be one of: start, read, kill, list"}

    def _kill_session(self, ms: _ManagedSession) -> None:
        kill_process_tree(ms.proc.pid, ms.proc, job=ms.job)
        bounded_post_kill_wait(ms.proc, timeout_s=2.0)
        for t in ms.threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=1.0)
        if ms.proc.stdout is not None:
            try:
                ms.proc.stdout.close()
            except OSError:
                pass
        if ms.job is not None:
            ms.job.close()
            ms.job = None

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._pool_lock:
            if self._closed:
                return
            self._closed = True
            pool_copy = list(self._pool)
            self._pool.clear()
            self._in_use.clear()
        with self._sessions_lock:
            sess_copy = [s for s in self._sessions.values() if isinstance(s, _ManagedSession)]
            self._sessions.clear()
        for sess in pool_copy:
            try:
                sess.close()
            except Exception:
                pass
        for ms in sess_copy:
            try:
                self._kill_session(ms)
            except Exception:
                pass

    def __enter__(self) -> FastShell:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


OmnyFastShell = FastShell
