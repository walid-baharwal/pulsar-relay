"""Shared stdio MCP transport for read-only sources."""

import json
import shutil
import subprocess
from typing import Any, Sequence

from . import __version__
from .core import SourceRateLimit
from .rpc import JsonRpcProcess, RpcError


def _codex_mcp_transport(server: str) -> tuple[list[str], str | None]:
    codex = shutil.which("codex")
    if not codex:
        raise RuntimeError(
            "codex CLI is required to load configured MCP transport metadata"
        )
    try:
        output = subprocess.run(
            [codex, "mcp", "get", server, "--json"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        config = json.loads(output)
    except Exception:
        raise RuntimeError(
            f"Could not read the configured {server} MCP transport"
        ) from None
    if not config.get("enabled"):
        raise RuntimeError(f"The configured {server} MCP server is disabled")
    transport = config.get("transport") or {}
    if transport.get("type") != "stdio":
        raise RuntimeError(f"The configured {server} MCP server is not stdio")
    command = transport.get("command")
    args = transport.get("args") or []
    cwd = transport.get("cwd")
    if not isinstance(command, str) or not all(isinstance(x, str) for x in args):
        raise RuntimeError(f"The configured {server} MCP command is invalid")
    # Environment values are deliberately not read or copied.
    return [command, *args], cwd if isinstance(cwd, str) else None


class McpStdioClient:
    def __init__(self, command: Sequence[str], *, cwd: str | None = None) -> None:
        self.rpc = JsonRpcProcess(command, cwd=cwd)
        try:
            response = self.rpc.request(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "pulsar-relay", "version": __version__},
                },
                timeout=15,
            )
            version = response.get("protocolVersion", "2025-11-25")
            self.rpc.notify("notifications/initialized", {})
            self.protocol_version = version
        except Exception:
            self.rpc.close()
            raise RuntimeError("MCP initialization failed") from None

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = self.rpc.request(
                "tools/call", {"name": name, "arguments": arguments}, timeout=90
            )
        except RpcError:
            raise RuntimeError(f"MCP call failed: {name}") from None
        if result.get("isError"):
            if "HTTP 429" in str(result.get("content")):
                raise SourceRateLimit()
            raise RuntimeError(f"MCP call failed: {name}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        for block in result.get("content", []):
            if block.get("type") == "text":
                try:
                    parsed = json.loads(block["text"])
                    if isinstance(parsed, dict):
                        return parsed
                except (ValueError, TypeError):
                    continue
        raise RuntimeError(f"Invalid MCP result: {name}")

    def close(self) -> None:
        self.rpc.close()
