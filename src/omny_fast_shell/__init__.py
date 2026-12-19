"""Standalone fast hidden Windows MCP shell engine."""
from .bench import run_benchmark
from .digest import DEFAULT_MAX_INLINE_BYTES, search_log_fts5, smart_digest
from .engine import (
    BashRunResult,
    FastShell,
    MAX_BATCH_COMMANDS,
    MAX_BATCH_WORKERS,
    OmnyFastShell,
    PersistentBashSession,
)
from .mcp_server import serve_mcp
from .policy import CommandPolicy, PolicyRule
from .win_job import (
    ContainmentError,
    SAFE_CHILD_ENV_ALLOWLIST,
    WindowsJob,
    build_allowlisted_child_env,
    kill_process_tree,
    pid_alive,
    resolve_windows_bash,
)

__version__ = "0.1.0"

__all__ = [
    "BashRunResult",
    "CommandPolicy",
    "ContainmentError",
    "DEFAULT_MAX_INLINE_BYTES",
    "FastShell",
    "MAX_BATCH_COMMANDS",
    "MAX_BATCH_WORKERS",
    "OmnyFastShell",
    "PersistentBashSession",
    "PolicyRule",
    "SAFE_CHILD_ENV_ALLOWLIST",
    "WindowsJob",
    "__version__",
    "build_allowlisted_child_env",
    "kill_process_tree",
    "pid_alive",
    "resolve_windows_bash",
    "run_benchmark",
    "search_log_fts5",
    "serve_mcp",
    "smart_digest",
]
