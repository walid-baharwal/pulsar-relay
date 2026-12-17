"""Google Chat MCP discovery and incremental message reads."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from typing import Any, Sequence

from .. import __version__
from ..core import Conversation, Message, MessagePage, SourceRateLimit
from ..rpc import JsonRpcProcess, RpcError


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
    # Environment values are deliberately not read or copied. The GChat server loads its
    # OAuth grant from the operating system Secret Service.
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
            raise RuntimeError("Google Chat MCP initialization failed") from None

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = self.rpc.request(
                "tools/call", {"name": name, "arguments": arguments}, timeout=90
            )
        except RpcError:
            raise RuntimeError(f"Google Chat MCP call failed: {name}") from None
        if result.get("isError"):
            if "HTTP 429" in str(result.get("content")):
                raise SourceRateLimit()
            raise RuntimeError(f"Google Chat MCP call failed: {name}")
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
        raise RuntimeError(f"Invalid Google Chat MCP result: {name}")

    def close(self) -> None:
        self.rpc.close()


class GChatMcpSource:
    provider = "gchat"

    def __init__(
        self,
        *,
        internal_space_names: Sequence[str],
        include_space_ids: Sequence[str] = (),
        max_conversation_pages: int = 100,
        include_dms: bool = True,
        mcp_server: str = "gchat",
        mcp_command: Sequence[str] = (),
        ignore_own: bool = False,
        refresh_seconds: int = 0,
        digest: bool = False,
    ) -> None:
        command, cwd = (
            (list(mcp_command), None)
            if mcp_command
            else _codex_mcp_transport(mcp_server)
        )
        self.client = McpStdioClient(command, cwd=cwd)
        self.internal_names = {name.casefold() for name in internal_space_names}
        self.include_space_ids = set(include_space_ids)
        self.max_conversation_pages = max_conversation_pages
        self.include_dms = include_dms
        self.digest = digest
        self.ignore_own = ignore_own
        self.refresh_seconds = refresh_seconds
        self._expires = 0.0

    def discover(self) -> list[Conversation]:
        found = []
        token = ""
        for _ in range(self.max_conversation_pages):
            result = self.client.call_tool(
                "list_conversations", {"page_size": 1000, "page_token": token}
            )
            for space in result.get("spaces", []):
                resource = space["name"]
                kind = space.get("spaceType", "")
                if kind == "DIRECT_MESSAGE" and space.get("singleUserBotDm"):
                    continue
                if kind in {"SPACE", "DIRECT_MESSAGE", "GROUP_CHAT"}:
                    found.append(
                        Conversation(
                            resource, space.get("displayName") or resource, kind
                        )
                    )
            token = result.get("nextPageToken") or ""
            if not token:
                return found
        raise RuntimeError(
            "Conversation pagination limit reached; inventory is incomplete"
        )

    def list_conversations(self) -> Sequence[Conversation]:
        if time.monotonic() < getattr(self, "_expires", 0):
            return self._selected
        inventory = self.discover()
        names = [c.label.casefold() for c in inventory if c.kind == "SPACE"]
        if self.include_space_ids - {c.id for c in inventory} or any(
            names.count(name) != 1 for name in self.internal_names
        ):
            raise RuntimeError(
                "A configured Google Chat space is ambiguous or not membership-visible"
            )
        self._selected = [
            c
            for c in inventory
            if c.id in self.include_space_ids
            or (c.kind == "DIRECT_MESSAGE" and getattr(self, "include_dms", True))
            or (c.kind == "SPACE" and c.label.casefold() in self.internal_names)
        ]
        self._expires = time.monotonic() + getattr(self, "refresh_seconds", 0)
        return self._selected

    def read_page(self, conversation_id: str, page_token: str | None) -> MessagePage:
        return self._read(conversation_id, page_token, {})

    def read_since(
        self, conversation_id: str, cursor: Message, page_token: str | None
    ) -> MessagePage:
        filters = {}
        if cursor.created_at:
            stamp = datetime.fromisoformat(cursor.created_at.replace("Z", "+00:00"))
            # Chat's lower bound is exclusive. Keep the exact cursor and any ties.
            filters["after"] = (stamp - timedelta(seconds=1)).isoformat()
        return self._read(conversation_id, page_token, filters)

    def _read(
        self, conversation_id: str, page_token: str | None, filters: dict
    ) -> MessagePage:
        if getattr(self, "ignore_own", False) and not hasattr(self, "_self_id"):
            subject = self.client.call_tool("authenticated_account", {}).get("subject")
            self._self_id = f"users/{subject}" if subject else None
        result = self.client.call_tool(
            "read_messages",
            {
                "space": conversation_id,
                "page_size": 50,
                "page_token": page_token or "",
                **filters,
            },
        )
        own = getattr(self, "_self_id", None)
        messages = [
            Message(
                m["name"].rsplit("/", 1)[-1],
                m.get("createTime", ""),
                bool(own and m.get("sender", {}).get("name") == own),
                (
                    m.get("sender", {}).get("displayName")
                    or m.get("sender", {}).get("name")
                    or "Unknown"
                )
                if getattr(self, "digest", False)
                else "",
                (m.get("text") or "") if getattr(self, "digest", False) else "",
            )
            for m in result.get("messages", [])
        ]
        return MessagePage(messages, result.get("nextPageToken") or None)

    def close(self) -> None:
        self.client.close()


def build_google(config, *, digest):
    return GChatMcpSource(
        digest=digest,
        mcp_command=config.get("mcp_command", []),
        internal_space_names=config.get(
            "spaces", config.get("internal_space_names", [])
        ),
        include_space_ids=config.get("include_space_ids", []),
        include_dms=config.get("include_dms", False),
        max_conversation_pages=config.get("max_conversation_pages", 100),
        ignore_own=config.get("ignore_own", True),
        refresh_seconds=config.get("refresh_seconds", 900),
        mcp_server=config.get("mcp_server", "gchat"),
    )
