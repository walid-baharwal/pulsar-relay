"""Google Chat MCP discovery and incremental message reads."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Sequence

from ..config import ConfigError
from ..core import Conversation, Message, MessagePage
from ..mappings import MappedClient
from ..mcp import McpStdioClient, _codex_mcp_transport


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
        mentions_only: bool = False,
        self_user: str | None = None,
        mapping=None,
    ) -> None:
        command, cwd = (
            (list(mcp_command), None)
            if mcp_command
            else _codex_mcp_transport(mcp_server)
        )
        self.client = McpStdioClient(command, cwd=cwd)
        if mapping is not None:
            self.client = MappedClient(self.client, "gchat", mapping)
        self.internal_names = {name.casefold() for name in internal_space_names}
        self.include_space_ids = set(include_space_ids)
        self.max_conversation_pages = max_conversation_pages
        self.include_dms = include_dms
        self.digest = digest
        self.mentions_only = mentions_only
        self.self_user = self_user
        self._dm_ids = set()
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
        self._dm_ids = {c.id for c in self._selected if c.kind == "DIRECT_MESSAGE"}
        if getattr(self, "ignore_own", False) or (
            getattr(self, "mentions_only", False)
            and len(self._dm_ids) < len(self._selected)
        ):
            self._identity()
        self._expires = time.monotonic() + getattr(self, "refresh_seconds", 0)
        return self._selected

    def _identity(self):
        if not getattr(self, "_self_id", None):
            subject = self.client.call_tool("authenticated_account", {}).get("subject")
            self.subject_available = bool(subject)
            resolved = (
                "users/" + str(subject).removeprefix("users/") if subject else None
            )
            if resolved and self.self_user and resolved != self.self_user:
                raise ConfigError(
                    "Google Chat account differs from the configured self_user."
                )
            self._self_id = resolved or self.self_user
            if not self._self_id:
                raise ConfigError(
                    "Missing Google Chat identity. Configure a verified self_user or --self-user before filtering."
                )
        return self._self_id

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
        mentions = (
            getattr(self, "mentions_only", False)
            and conversation_id not in self._dm_ids
        )
        ignore_own = getattr(self, "ignore_own", False)
        own = self._identity() if ignore_own or mentions else None
        result = self.client.call_tool(
            "read_messages",
            {
                "space": conversation_id,
                "page_size": 50,
                "page_token": page_token or "",
                **filters,
            },
        )
        messages = [
            Message(
                m["name"].rsplit("/", 1)[-1],
                m.get("createTime", ""),
                bool(ignore_own and own and m.get("sender", {}).get("name") == own)
                or (
                    mentions
                    and not any(
                        a.get("type") == "USER_MENTION"
                        and a.get("userMention", {}).get("user", {}).get("name") == own
                        for a in m.get("annotations", [])
                    )
                ),
                (
                    m.get("sender", {}).get("displayName")
                    or m.get("sender", {}).get("name")
                    or "Unknown"
                )
                if getattr(self, "digest", False)
                else "",
                (m.get("text") or "") if getattr(self, "digest", False) else "",
                sender_id=m.get("sender", {}).get("name") or "",
            )
            for m in result.get("messages", [])
        ]
        return MessagePage(messages, result.get("nextPageToken") or None)

    def close(self) -> None:
        self.client.close()


def build_google(config, *, digest):
    return GChatMcpSource(
        digest=digest,
        mentions_only=config.get("mentions_only", False),
        mapping=config.get("mcp_mapping"),
        self_user=config.get("self_user"),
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
