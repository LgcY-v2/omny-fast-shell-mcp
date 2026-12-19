"""CLI entry points for `omny-fast-shell` and `omny-fast-shell-mcp`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from .bench import format_benchmark_report, run_benchmark
from .digest import search_log_fts5
from .engine import FastShell
from .mcp_server import serve_mcp
from .policy import CommandPolicy


def _load_policy(policy_file: str) -> CommandPolicy | None:
    if not policy_file:
        return None
    return CommandPolicy.from_json_file(policy_file)


def main_mcp(argv: Sequence[str] | None = None) -> int:
    """Direct stdio MCP server entry point (`omny-fast-shell-mcp` / `uvx omny-fast-shell-mcp`)."""
    parser = argparse.ArgumentParser(
        prog="omny-fast-shell-mcp",
        description="Run the 3-tool stdio MCP server (run, run_batch, session).",
    )
    parser.add_argument("--workdir", default="", help="Default working directory")
    parser.add_argument("--allowed-root", default="", help="Optional strict root directory containment")
    parser.add_argument("--pool-size", type=int, default=4, help="Max warm worker slots (1-4)")
    parser.add_argument("--policy-file", default="", help="Optional JSON command/path policy file")
    parser.add_argument("--stdlib-mcp", action="store_true", help="Force zero-dependency stdlib JSON-RPC 2.0 mode")
    args = parser.parse_args(list(argv) if argv is not None else None)
    serve_mcp(
        workdir=args.workdir or None,
        allowed_root=args.allowed_root or None,
        policy=_load_policy(args.policy_file),
        pool_size=args.pool_size,
        use_stdlib=args.stdlib_mcp,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Main CLI entry point (`omny-fast-shell`)."""
    parser = argparse.ArgumentParser(
        prog="omny-fast-shell",
        description="Fast hidden Windows MCP shell, DAG runner, log digest tool, and local benchmark.",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    p_mcp = sub.add_parser("mcp", help="Run the 3-tool stdio MCP server")
    p_mcp.add_argument("--workdir", default="")
    p_mcp.add_argument("--allowed-root", default="")
    p_mcp.add_argument("--pool-size", type=int, default=4)
    p_mcp.add_argument("--policy-file", default="")
    p_mcp.add_argument("--stdlib-mcp", action="store_true")

    p_run = sub.add_parser("run", help="Run one command")
    p_run.add_argument("cmd", help="Command string")
    p_run.add_argument("--cwd", default="")
    p_run.add_argument("--allowed-root", default="")
    p_run.add_argument("--policy-file", default="")
    p_run.add_argument("--timeout", type=float, default=30.0)
    p_run.add_argument("--no-digest", action="store_true")
    p_run.add_argument("--json", action="store_true")

    p_batch = sub.add_parser("batch", help="Run a DAG batch of up to 16 commands from JSON")
    p_batch.add_argument("spec_json", nargs="?", default=None, help="JSON array string (or '-' for stdin)")
    p_batch.add_argument("--file", dest="spec_file", default="", help="UTF-8 JSON file containing the array")
    p_batch.add_argument("--stdin", dest="from_stdin", action="store_true", help="Read JSON array from stdin")
    p_batch.add_argument("--cwd", default="")
    p_batch.add_argument("--allowed-root", default="")
    p_batch.add_argument("--policy-file", default="")
    p_batch.add_argument("--sequential", action="store_true")
    p_batch.add_argument("--fail-fast", action="store_true")
    p_batch.add_argument("--timeout", type=float, default=30.0)

    p_sl = sub.add_parser("search-log", help="Search a spilled or large log file using ephemeral SQLite FTS5")
    p_sl.add_argument("file", help="Path to log or text file inside --cwd")
    p_sl.add_argument("query", help="Search query terms")
    p_sl.add_argument("--limit", type=int, default=6)
    p_sl.add_argument("--max-bytes", type=int, default=4000)
    p_sl.add_argument("--cwd", default="")
    p_sl.add_argument("--json", action="store_true")

    p_bench = sub.add_parser("bench", help="Run reproducible local hardware benchmark")
    p_bench.add_argument("--runs", type=int, default=5, help="Iterations per workload (default 5)")
    p_bench.add_argument("--json", action="store_true", help="Emit JSON results")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.verb == "mcp":
        serve_mcp(
            workdir=args.workdir or None,
            allowed_root=args.allowed_root or None,
            policy=_load_policy(args.policy_file),
            pool_size=args.pool_size,
            use_stdlib=args.stdlib_mcp,
        )
        return 0

    if args.verb == "bench":
        data = run_benchmark(runs=args.runs)
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(format_benchmark_report(data))
        return 0 if data["job_object_containment"]["passed"] else 1

    if args.verb == "search-log":
        target = Path(args.file).expanduser()
        anchor = Path(args.cwd).expanduser() if args.cwd else Path.cwd()
        with FastShell(workdir=anchor, allowed_root=anchor) as sh:
            fpath, text, _, err, blocked = sh._read_verified_text(str(target), anchor.resolve())
        if err or text is None or fpath is None:
            payload = {"ok": False, "blocked": blocked, "allowed_root": str(anchor.resolve()), "error": err or "read error"}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(f"omny-fast-shell search-log: {payload['error']}", file=sys.stderr)
            return 126 if blocked else 1
        res_sl = search_log_fts5(text, args.query, limit=args.limit, max_bytes=args.max_bytes, source_label=fpath.name)
        if args.json:
            print(json.dumps(res_sl, ensure_ascii=False))
        else:
            if not res_sl["ok"]:
                print(f"omny-fast-shell search-log: {res_sl.get('error', 'error')}", file=sys.stderr)
                return 2
            print(res_sl["text"])
        if not res_sl["ok"]:
            return 2
        return 0 if res_sl["match_count"] > 0 else 1

    if args.verb == "run":
        with FastShell(
            workdir=args.cwd or None,
            allowed_root=args.allowed_root or None,
            policy=_load_policy(args.policy_file),
        ) as sh:
            res = sh.run(args.cmd, cwd=args.cwd or None, timeout_s=args.timeout, digest=not args.no_digest)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            if res["output"]:
                sys.stdout.write(res["output"])
                if not res["output"].endswith("\n"):
                    sys.stdout.write("\n")
            if res["stderr"]:
                sys.stderr.write(res["stderr"] + "\n")
        return 0 if res["ok"] else int(res.get("exit_code") or 1)

    if args.verb == "batch":
        max_spec_bytes = 256 * 1024
        use_stdin = bool(args.from_stdin or args.spec_json == "-")
        sources_count = int(bool(args.spec_file)) + int(use_stdin) + int(args.spec_json is not None and args.spec_json != "-")
        if sources_count != 1:
            print(json.dumps({"ok": False, "error": "Provide exactly one batch input: spec_json, --file PATH, or --stdin."}, ensure_ascii=False))
            return 2
        try:
            if args.spec_file:
                raw_bytes = Path(args.spec_file).read_bytes()
                if len(raw_bytes) > max_spec_bytes:
                    raise ValueError("batch spec file exceeds 256 KiB limit")
                raw_spec = raw_bytes.decode("utf-8")
            elif use_stdin:
                raw_bytes = sys.stdin.buffer.read(max_spec_bytes + 1)
                if len(raw_bytes) > max_spec_bytes:
                    raise ValueError("batch stdin JSON exceeds 256 KiB limit")
                raw_spec = raw_bytes.decode("utf-8")
            else:
                raw_spec = str(args.spec_json)
            specs = json.loads(raw_spec)
            if not isinstance(specs, list):
                raise ValueError("batch spec must be a JSON array")
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"ok": False, "error": f"invalid batch spec: {exc}"}, ensure_ascii=False))
            return 2
        with FastShell(
            workdir=args.cwd or None,
            allowed_root=args.allowed_root or None,
            policy=_load_policy(args.policy_file),
        ) as sh:
            res = sh.run_batch(
                specs,
                cwd=args.cwd or None,
                parallel=not args.sequential,
                fail_fast=args.fail_fast,
                timeout_s=args.timeout,
            )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 1

    return 2
