<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.png">
    <img alt="omny-fast-shell-mcp: hidden Windows MCP shell showing 430.02 ms cold PowerShell 5.1 vs 13.22 ms warm hidden bash and 5.58 ms in-process built-ins" src="docs/assets/hero-dark.png" width="100%">
  </picture>

  <p>
    <strong>Hidden Windows MCP shell runtime for coding agents.</strong><br>
    Warm POSIX workers, zero-spawn in-process built-ins, 16-command topological DAG batches, diagnostic-first 8.2 KB log digests, and atomic Win32 Job Object cleanup.
  </p>

  <p>
    <code>Python 3.10+</code> · <code>Zero Required Dependencies</code> · <code>MIT License</code> · <code>3-Tool MCP Surface</code>
  </p>

  <p>
    <a href="#quick-start">Quick Start</a> ·
    <a href="#measured-benchmarks">Benchmarks</a> ·
    <a href="#mcp-configuration">MCP Config</a> ·
    <a href="#three-tool-surface">3-Tool API</a> ·
    <a href="#security-and-containment">Containment</a>
  </p>
</div>

---

## Why This Exists

On Windows, coding agents that spawn `powershell.exe` per command pay roughly 400 ms of cold-start latency on every call, flash console windows, leak orphan child processes on timeouts, and dump tens of kilobytes of raw build logs directly into the model context window.

`omny-fast-shell-mcp` replaces that spawn loop with a three-tier hidden execution engine behind a strict 3-tool stdio MCP server (`run`, `run_batch`, `session`):

1. **In-process zero-spawn built-ins** (`stat`, `slice`, `outline`, `jq`, `diff`, `find`, `grep`, `search-log`, `pwd`, `echo`) run inside the Python server with kernel handle verification (`GetFinalPathNameByHandleW`) and an mtime-invalidated 64 MiB LRU cache.
2. **Direct native binaries** (read-only `git`, `rg`, `fd`) launch directly via `CreateProcess` inside an atomic Win32 Job Object without an intermediate shell fork.
3. **Warm hidden POSIX worker pool** (up to 4 persistent Git Bash workers with `CREATE_NO_WINDOW`) executes arbitrary pipelines using nonce-framed stdout/stderr sentinels and resets `PATH`, file descriptors, aliases, functions, shell options, and variables after every command.

---

## Measured Benchmarks

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/bench-light.png">
  <img alt="Measured Windows 11 latency bars comparing cold PowerShell 5.1 against warm hidden bash, zero-spawn built-ins, 4-command DAG batches, smart_digest compression, and Win32 Job Object containment" src="docs/assets/bench-dark.png" width="100%">
</picture>

Measured live on Windows 11 (`10.0.26300`, Python `3.13.3`) with `omny-fast-shell bench --runs 5`:

| Workload | Median (p50) | Speedup | Verified Detail |
| :--- | ---: | ---: | :--- |
| Cold PowerShell 5.1 (single command) | 430.02 ms | 1.0x | baseline (`powershell.exe -NoProfile`) |
| Warm hidden session (`persistent-bash`) | 13.22 ms | 32.5x | 55.5 ms one-time worker start |
| In-process built-ins (`stat`/`find`/`grep`/`jq`/`outline`) | 5.58 ms | 77.1x | `outline` 3.51 ms, `jq` 3.65 ms, `stat` 5.58 ms, `find` 7.72 ms, `grep` 14.71 ms |
| 4x Cold PowerShell 5.1 (sequential repo checks) | 1,922.97 ms | 1.0x | 4-step baseline |
| 4-command parallel DAG (`warm bash pool`, `depends_on`) | 42.64 ms | 45.1x | 1 MCP round-trip across 4 workers |
| 4-command parallel DAG (`in-process built-ins`, `depends_on`) | 21.20 ms | 90.7x | 1 MCP round-trip with dependency edge |

**Log compression and process containment (same `bench` run):**

- **Diagnostic-first `smart_digest`**: 34,977 B (650-line build log) condensed to **3,679 B (-89.5%)**, strictly under the 8,200 B UTF-8 cap, preserving a buried line-420 `AssertionError` traceback inside `--- DIAGNOSTICS ---` and spilling the complete log to disk for 24 hours.
- **Ephemeral SQLite FTS5 `search-log`**: 34,977 B reduced to **1,422 B (-95.9%)** across 2 BM25-ranked excerpts with automatic PEM block and API-key masking.
- **Win32 Job Object process-tree cleanup**: spawned a parent Python process that launched a detached grandchild sleeper, terminated the Job Object in **0.16 ms**, and verified **0 surviving PIDs**.

Reproduce these exact measurements on your own machine:

```bash
pip install -e .
omny-fast-shell bench --runs 5
```

---

## Quick Start

Install from source (zero required third-party dependencies; runs on pure Python 3.10+ stdlib, or install with `[mcp]` to bind the official `mcp` Python SDK):

```bash
git clone https://github.com/LgcY-v2/omny-fast-shell-mcp.git
cd omny-fast-shell-mcp
pip install -e .
```

Optional official MCP SDK extra:

```bash
pip install -e ".[mcp]"
```

Run a single command, a parallel DAG batch, or the local benchmark from the CLI:

```bash
omny-fast-shell run "outline src/omny_fast_shell/engine.py"
omny-fast-shell batch '[{"id":"py","cmd":"find --ext py"},{"id":"st","cmd":"stat pyproject.toml","depends_on":["py"]}]'
omny-fast-shell bench
```

---

## MCP Configuration

Start the stdio MCP server directly with `omny-fast-shell-mcp` (or `python -m omny_fast_shell mcp`). Pass `--allowed-root` to confine all working directories and built-in reads to a repository root, and optionally `--policy-file policy.json` for custom regex or protected-path rules.

### Claude Code (`~/.claude.json` or `.mcp.json`)

```json
{
  "mcpServers": {
    "omny-fast-shell": {
      "command": "omny-fast-shell-mcp",
      "args": ["--allowed-root", "C:/path/to/repo"]
    }
  }
}
```

### Codex CLI (`~/.codex/config.toml`)

```toml
[mcp_servers.omny_fast_shell]
command = "omny-fast-shell-mcp"
args = ["--allowed-root", "C:/path/to/repo"]
```

### Antigravity / Generic MCP Clients

```json
{
  "mcpServers": {
    "omny-fast-shell": {
      "command": "uvx",
      "args": ["omny-fast-shell-mcp", "--allowed-root", "C:/path/to/repo"]
    }
  }
}
```

If the `mcp` Python SDK is not installed in the active environment, the server automatically falls back to its built-in newline-delimited JSON-RPC 2.0 MCP implementation (`2024-11-05`, `2025-03-26`, `2025-06-18`). Pass `--stdlib-mcp` to force zero-dependency stdlib mode explicitly.

---

## Three-Tool Surface

The MCP server exposes exactly three tools to keep tool-schema overhead minimal:

### 1. `run(cmd, cwd="", timeout_s=30.0, digest=True)`

Routes automatically through:

- **In-process built-ins** (`backend: "builtin"`): `true`, `false`, `pwd`, `echo`, `stat`, `slice`, `outline` (Python AST plus JS/TS/Rust/Go/Markdown headings), `jq` (`.`, `.[0]`, `.[]`, `.a.b`, `keys`, `length`, `|`), `diff`, `find`, `grep`, and `search-log`.
- **Direct native binaries** (`backend: "direct-native"`): single-stage read-only `git` (`status`, `diff`, `log`, `rev-parse`, `branch`, `show`, `ls-files`, `describe`, `tag`), `rg`, and `fd`.
- **Warm persistent POSIX shell** (`backend: "persistent-bash"`): any shell pipeline, compound command, or script.

### 2. `run_batch(commands, cwd="", parallel=True, fail_fast=False, timeout_s=30.0, digest=True)`

Executes up to 16 commands in one round-trip. Each entry is a command string or an object `{id, cmd, cwd, timeout_s, depends_on}`.

- Validates DAG acyclicity with Kahn's topological sort before starting any command.
- Executes independent waves concurrently across up to 4 worker slots.
- Skips downstream dependents automatically if an upstream dependency fails, and halts new admissions when `fail_fast=True`.
- Enforces an 8,200-byte total UTF-8 inline response cap when `digest=True`.

### 3. `session(action, name="", cmd="", cwd="", max_bytes=8000)`

Manages up to 8 read-only background watchers or dev servers (`action`: `"start"`, `"read"`, `"kill"`, `"list"`):

- Streams stdout/stderr into a 256 KiB per-session ring buffer (`stdin=DEVNULL`, no ungated stdin injection).
- Rejects bare interactive shells (`bash`, `sh`, `cmd`, `powershell`, `pwsh`).
- Kills the entire child process tree on `kill` or server exit via Win32 Job Objects (or POSIX process groups).

---

## Security and Containment

- **Atomic Win32 Job Objects**: every child process spawns with `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED`, attaches to a Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and resumes via `ntdll.NtResumeProcess`. Grandchildren cannot outlive timeouts, kills, or server shutdown.
- **36-key environment allowlist**: child processes receive only safe OS, Python, Git, and MSYS2 DLL-init variables (`SystemRoot`, `WINDIR`, `PATH`, `TEMP`, `TMP`, etc., preventing `0xC0000142` init failures). Variables matching `KEY`, `TOKEN`, `SECRET`, `PASS`, `CREDENTIAL`, `COOKIE`, or `AUTH` (such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GITHUB_TOKEN`) are never inherited.
- **Handle-verified built-in reads**: in-process built-ins reject UNC paths, symlinks, and NTFS junctions, open files once with `O_NOFOLLOW`, verify the kernel final path via `GetFinalPathNameByHandleW` against `allowed_root`, and read from that same file descriptor.
- **Optional fail-closed JSON policy**: pass `--policy-file policy.json` with `protected_paths` and regex `blocked_rules` to block commands or sensitive directories before execution.

---

## Scope Boundaries and Requirements

- **Windows warm shell requirement**: the persistent POSIX worker pool requires Git for Windows (`Git\usr\bin\bash.exe` or `Git\bin\bash.exe`, verified via `msys-2.0.dll`; WSL `bash.exe` is intentionally excluded). Set `OMNY_FAST_SHELL_BASH` to override the path. In-process built-ins and direct native binaries run without Git Bash.
- **Containment model**: `--allowed-root` enforces strict working directory containment and handle-verified file containment for all in-process built-ins and direct search targets. Arbitrary commands executed inside external shells are governed by `cwd`, the 36-key env allowlist, optional `--policy-file` rules, and Job Object process limits, not an OS filesystem chroot.
- **POSIX support**: runs on Linux and macOS using `/bin/bash` and process-group (`os.killpg`) teardown.

---

## Verification and Regenerating Visuals

Run the unit and integration test suite:

```bash
python -m unittest discover -s tests -v
```

Regenerate the dual-theme `@2x` PNG assets offline using the bundled SIL OFL variable fonts in `docs/assets/fonts/`:

```bash
python docs/assets/render_readme_assets.py
```

---

## License

MIT. See [LICENSE](LICENSE).
