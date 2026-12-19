"""Strict 3-tool stdio MCP server (`run`, `run_batch`, `session`) with SDK support and zero-dependency JSON-RPC 2.0 fallback."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Annotated, Any, Literal, TypedDict

from .engine import FastShell, MAX_BATCH_COMMANDS
from .policy import CommandPolicy

SERVER_NAME = "omny-fast-shell"
SERVER_VERSION = "0.1.0"

_TOOL_SCHEMAS = [
    {
        "name": "run",
        "description": "Run one shell command or zero-spawn built-in (outline, slice, find, grep, jq, diff, stat, pwd, echo, search-log) inside a hidden Job-Object-contained runtime.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string"},
                "cwd": {"type": "string", "default": ""},
                "timeout_s": {"type": "number", "default": 30.0},
                "digest": {"type": "boolean", "default": True},
            },
            "required": ["cmd"],
        },
    },
    {
        "name": "run_batch",
        "description": "Run up to 16 commands sequentially, in parallel, or as a validated DAG (depends_on) in one round-trip.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "commands": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_COMMANDS,
                    "items": {"anyOf": [{"type": "string"}, {"type": "object"}]},
                },
                "cwd": {"type": "string", "default": ""},
                "parallel": {"type": "boolean", "default": True},
                "fail_fast": {"type": "boolean", "default": False},
                "timeout_s": {"type": "number", "default": 30.0},
                "digest": {"type": "boolean", "default": True},
            },
            "required": ["commands"],
        },
    },
    {
        "name": "session",
        "description": "Manage Job-Object-contained read-only background servers and watchers (start, read, kill, list).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "read", "kill", "list"]},
                "name": {"type": "string", "default": ""},
                "cmd": {"type": "string", "default": ""},
                "cwd": {"type": "string", "default": ""},
                "max_bytes": {"type": "integer", "default": 8000},
            },
            "required": ["action"],
        },
    },
]


def _serve_mcp_stdlib(shell: FastShell) -> None:
    """Zero-dependency newline-delimited JSON-RPC 2.0 MCP server over stdio."""
    supported_protocols = ("2024-11-05", "2025-03-26", "2025-06-18")

    def _reply(msg: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            _reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(req, dict) or not isinstance(req.get("method"), str):
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req.get("id") if isinstance(req, dict) else None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            )
            continue

        req_id = req.get("id")
        is_notification = "id" not in req
        method = req["method"]
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if method.startswith("notifications/"):
            continue
        if method == "ping":
            if not is_notification:
                _reply({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "initialize":
            client_proto = str(params.get("protocolVersion") or "")
            proto = client_proto if client_proto in supported_protocols else "2025-03-26"
            if not is_notification:
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": proto,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                        },
                    }
                )
        elif method == "tools/list":
            if not is_notification:
                _reply({"jsonrpc": "2.0", "id": req_id, "result": {"tools": _TOOL_SCHEMAS}})
        elif method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                if name == "run":
                    res = shell.run(
                        str(args.get("cmd", "")),
                        cwd=args.get("cwd") or None,
                        timeout_s=float(args.get("timeout_s", 30.0)),
                        digest=bool(args.get("digest", True)),
                    )
                    is_err = bool(res.get("validation_error") or res.get("blocked"))
                elif name == "run_batch":
                    res = shell.run_batch(
                        args.get("commands") or [],
                        cwd=args.get("cwd") or None,
                        parallel=bool(args.get("parallel", True)),
                        fail_fast=bool(args.get("fail_fast", False)),
                        timeout_s=float(args.get("timeout_s", 30.0)),
                        digest=bool(args.get("digest", True)),
                    )
                    is_err = bool(res.get("validation_error"))
                elif name == "session":
                    res = shell.session(
                        str(args.get("action", "")),
                        name=str(args.get("name", "")),
                        cmd=str(args.get("cmd", "")),
                        cwd=args.get("cwd") or None,
                        max_bytes=int(args.get("max_bytes", 8000)),
                    )
                    is_err = bool(res.get("validation_error") or res.get("blocked"))
                else:
                    if not is_notification:
                        _reply({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}})
                    continue
                if not is_notification:
                    _reply(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                                "isError": is_err,
                            },
                        }
                    )
            except Exception as exc:
                if not is_notification:
                    _reply(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                        }
                    )
        elif method == "shutdown":
            if not is_notification:
                _reply({"jsonrpc": "2.0", "id": req_id, "result": {}})
            break
        elif not is_notification:
            _reply({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


def serve_mcp(
    *,
    workdir: str | Path | None = None,
    allowed_root: str | Path | None = None,
    policy: CommandPolicy | None = None,
    pool_size: int = 4,
    use_stdlib: bool = False,
) -> None:
    """Expose FastShell over stdio MCP with a strict 3-tool typed surface (`run`, `run_batch`, `session`)."""
    shell = FastShell(workdir=workdir, allowed_root=allowed_root, policy=policy, pool_size=pool_size)

    server_cls = None
    tool_error_cls: type[Exception] = ValueError
    if not use_stdlib:
        try:
            from mcp.server.mcpserver import MCPServer as _MCPServer
            from mcp.server.mcpserver.exceptions import ToolError as _ToolError

            server_cls = _MCPServer
            tool_error_cls = _ToolError
        except ImportError:
            try:
                from mcp.server.fastmcp import FastMCP as _FastMCP

                server_cls = _FastMCP
                try:
                    from mcp.server.fastmcp.exceptions import ToolError as _FastToolError

                    tool_error_cls = _FastToolError
                except ImportError:
                    pass
            except ImportError:
                server_cls = None

    if server_cls is None:
        try:
            _serve_mcp_stdlib(shell)
        finally:
            shell.close()
        return

    try:
        from typing import Required  # type: ignore[attr-defined]
    except ImportError:
        from typing_extensions import Required

    from pydantic import ConfigDict, Field, with_config

    @with_config(ConfigDict(extra="forbid", strict=True))
    class BatchCommandItem(TypedDict, total=False):
        id: Annotated[str, Field(min_length=1, max_length=48)]
        cmd: Required[Annotated[str, Field(min_length=1, max_length=8192)]]
        cwd: Annotated[str, Field(max_length=512)]
        timeout_s: Annotated[float, Field(ge=0.2, le=300.0)]
        depends_on: list[Annotated[str, Field(min_length=1, max_length=48)]]

    # keep postponed annotation names in module globals for mcp schema introspection
    globals().update(
        Annotated=Annotated,
        Literal=Literal,
        Required=Required,
        TypedDict=TypedDict,
        Field=Field,
        BatchCommandItem=BatchCommandItem,
    )

    server = server_cls(SERVER_NAME)

    @server.tool()
    def run(cmd: str, cwd: str = "", timeout_s: float = 30.0, digest: bool = True) -> dict[str, Any]:
        """Run one shell command or zero-spawn built-in (outline, slice, find, grep, jq, diff, stat, pwd, echo, search-log)."""
        res = shell.run(cmd, cwd=cwd or None, timeout_s=timeout_s, digest=digest)
        if res.get("validation_error") or res.get("blocked"):
            raise tool_error_cls(res.get("block_reason") or res.get("stderr") or "command rejected")
        return res

    @server.tool()
    def run_batch(
        commands: Annotated[list[str | BatchCommandItem], Field(min_length=1, max_length=MAX_BATCH_COMMANDS)],
        cwd: str = "",
        parallel: bool = True,
        fail_fast: bool = False,
        timeout_s: float = 30.0,
        digest: bool = True,
    ) -> dict[str, Any]:
        """Run up to 16 commands sequentially, in parallel, or as a validated DAG (depends_on) in one round-trip."""
        res = shell.run_batch(
            commands, cwd=cwd or None, parallel=parallel, fail_fast=fail_fast, timeout_s=timeout_s, digest=digest
        )
        if res.get("validation_error"):
            raise tool_error_cls(res.get("error") or "invalid batch request")
        return res

    @server.tool()
    def session(
        action: Literal["start", "read", "kill", "list"],
        name: str = "",
        cmd: str = "",
        cwd: str = "",
        max_bytes: int = 8000,
    ) -> dict[str, Any]:
        """Manage Job-Object-contained read-only background servers and watchers (start, read, kill, list)."""
        res = shell.session(action, name=name, cmd=cmd, cwd=cwd or None, max_bytes=max_bytes)
        if res.get("validation_error") or res.get("blocked"):
            raise tool_error_cls(res.get("error") or "session action rejected")
        return res

    try:
        server.run()
    finally:
        shell.close()
