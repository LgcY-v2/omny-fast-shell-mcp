"""Standalone command and path containment policy, symlink rejection, and kernel handle path verification."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import ntpath
import os
from pathlib import Path
import posixpath
import re
from typing import Any, Callable, Sequence


@dataclass(frozen=True)
class PolicyRule:
    """Regex-based command block rule."""

    rule_id: str
    pattern: re.Pattern[str]
    message: str


@dataclass(frozen=True)
class CommandPolicy:
    """Optional standalone fail-closed command and path policy."""

    protected_paths: tuple[str, ...] = ()
    blocked_rules: tuple[PolicyRule, ...] = ()
    custom_checker: Callable[[str, str], str | None] | None = None

    @classmethod
    def default(cls) -> CommandPolicy:
        return cls()

    @classmethod
    def from_json_file(cls, path: str | Path) -> CommandPolicy:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("policy file must be a JSON object")
        protected_raw = raw.get("protected_paths") or []
        if not isinstance(protected_raw, list) or not all(isinstance(p, str) for p in protected_raw):
            raise ValueError("protected_paths must be a list of strings")
        rules: list[PolicyRule] = []
        for idx, item in enumerate(raw.get("blocked_rules") or []):
            if not isinstance(item, dict):
                raise ValueError(f"blocked_rules[{idx}] must be an object")
            rid = str(item.get("id") or f"rule-{idx}")
            pat = item.get("pattern")
            msg = str(item.get("message") or f"blocked by policy rule {rid}")
            if not isinstance(pat, str) or not pat:
                raise ValueError(f"blocked_rules[{idx}] requires a non-empty pattern string")
            rules.append(PolicyRule(rule_id=rid, pattern=re.compile(pat), message=msg))
        return cls(protected_paths=tuple(protected_raw), blocked_rules=tuple(rules))

    def check_command(self, command: str, cwd: str) -> str | None:
        if not isinstance(command, str):
            return "command must be a string"
        if "\x00" in command:
            return "command must not contain NUL bytes"
        if not isinstance(cwd, str) or not cwd:
            return "cwd must be a non-empty string"
        for rule in self.blocked_rules:
            if rule.pattern.search(command):
                return f"{rule.rule_id}: {rule.message}"
        if self.custom_checker is not None:
            try:
                reason = self.custom_checker(command, cwd)
            except Exception as exc:
                return f"policy checker failed closed: {type(exc).__name__}"
            if reason:
                return str(reason)[:1000]
        return None

    def check_path(self, path: Path, cwd: Path, *, recursive: bool = False) -> str | None:
        if not self.protected_paths:
            return None
        if is_protected_path(str(path), str(cwd), self.protected_paths, recursive=recursive):
            return f"blocked by policy: protected path {path.name}"
        return None


def _normalized_path(path: str, cwd: str) -> str:
    path = os.path.expanduser(path)
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    else:
        path = path.removeprefix("\\\\?\\").removeprefix("\\\\.\\")
    if ntpath.splitdrive(cwd)[0] or os.name == "nt":
        path = re.sub(r"^/(?:mnt/|cygdrive/)?([a-z])(?:/|$)", r"\1:/", path, flags=re.I)
    if ntpath.splitdrive(path)[0] or ntpath.splitdrive(cwd)[0] or path.startswith("\\"):
        return ntpath.normcase(ntpath.normpath(ntpath.join(cwd, path))).replace("\\", "/")
    return posixpath.normpath(posixpath.join(cwd, path))


def is_protected_path(path: str, cwd: str, roots: Sequence[str], *, recursive: bool = False) -> bool:
    """Return True if path falls inside (or recursively covers) any configured protected root."""
    if not isinstance(path, str) or not path:
        return False
    target = _normalized_path(path, cwd).rstrip("/").split("/")
    for root in roots:
        if not root:
            continue
        is_abs = root.startswith("/") or bool(ntpath.splitdrive(root)[0])
        parts = _normalized_path(root, cwd).rstrip("/").split("/") if not is_abs else _normalized_path(root, root).rstrip("/").split("/")
        if len(target) >= len(parts) and target[: len(parts)] == parts:
            return True
        if recursive and len(target) < len(parts) and parts[: len(target)] == target:
            return True
    return False


_K32_FINAL_PATH: Any = None


def _get_k32_final_path() -> Any:
    global _K32_FINAL_PATH
    if _K32_FINAL_PATH is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        _K32_FINAL_PATH = k32.GetFinalPathNameByHandleW
    return _K32_FINAL_PATH


def final_path_for_fd(fd: int, fallback: Path) -> Path | None:
    """Verify the kernel-resolved filesystem path of an already-open file descriptor."""
    if os.name != "nt":
        try:
            return fallback.resolve(strict=True)
        except OSError:
            return None
    try:
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        fn = _get_k32_final_path()
        buf = ctypes.create_unicode_buffer(1024)
        length = int(fn(wintypes.HANDLE(handle), buf, len(buf), 0))
        if length >= len(buf):
            buf = ctypes.create_unicode_buffer(length + 1)
            length = int(fn(wintypes.HANDLE(handle), buf, len(buf), 0))
        if length <= 0 or length >= len(buf):
            return None
        raw = buf.value
        if raw.startswith("\\\\?\\UNC\\"):
            return None
        if raw.startswith("\\\\?\\"):
            raw = raw[4:]
        if raw.startswith("\\\\"):
            return None
        return Path(raw)
    except Exception:
        return None


def is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    fn = getattr(os.path, "isjunction", None)
    if callable(fn):
        try:
            if fn(path):
                return True
        except OSError:
            return True
    return False


def has_link_component(path: Path, *, stop_at: Path | None = None) -> bool:
    cur = Path(os.path.abspath(str(path)))
    stop_norm = os.path.normcase(os.path.abspath(str(stop_at))) if stop_at is not None else None
    for part in (cur, *cur.parents):
        if stop_norm is not None and os.path.normcase(str(part)) == stop_norm:
            return False
        if is_link_or_junction(part):
            return True
    return False
