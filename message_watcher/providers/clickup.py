"""ClickUp Chat REST and MCP discovery, channel messages and thread replies."""

from __future__ import annotations

import json
import math
import os
import re
import time
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from ..config import ConfigError
from ..mappings import MappedClient
from ..mcp import McpStdioClient, _codex_mcp_transport
from ..core import Conversation, Message, MessagePage, SourceRateLimit


def _id(value) -> str:
    if (
        isinstance(value, bool)
        or not isinstance(value, (str, int))
        or not re.fullmatch(r"[a-zA-Z0-9_-]+", str(value))
    ):
        raise ValueError("Invalid ClickUp resource identifier")
    return str(value)


def _select(items, key, kind):
    exact = [item for item in items if item.id == str(key)]
    matches = exact or [
        item for item in items if item.label.casefold() == str(key).casefold()
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Missing or ambiguous ClickUp {kind}. Use discovery to select it."
        )
    return matches[0]


def _retry_seconds(headers):
    try:
        if headers.get("Retry-After"):
            return max(1, math.ceil(float(headers["Retry-After"])))
        return max(1, math.ceil(float(headers["X-RateLimit-Reset"]) - time.time()))
    except (ValueError, TypeError, KeyError, OverflowError):
        return 60


class ClickUpSource:
    provider = "clickup"

    def __init__(self, config, *, digest=False):
        self.digest = digest
        self.config = config
        self._workspace = None
        self._names = {}
        self._expires = 0.0
        self._self_id = None
        self._dm_ids = set()

    def _get(self, path, **params):
        token = os.environ.get(self.config.get("token_env", "CLICKUP_TOKEN"))
        if not token:
            raise ValueError("Set the configured ClickUp token environment variable")
        if params:
            path += "?" + urlencode(params)
        # Fixed origin. Never follow HTTP redirects with the credential.
        with closing(HTTPSConnection("api.clickup.com", timeout=30)) as conn:
            try:
                conn.request("GET", "/api/" + path, headers={"Authorization": token})
                res = conn.getresponse()
                if res.status == 429:
                    raise SourceRateLimit(_retry_seconds(res.headers))
                if res.status != 200:
                    raise RuntimeError(f"ClickUp read returned HTTP {res.status}")
                data = json.load(res)
            except (HTTPException, OSError, ValueError):
                raise RuntimeError("ClickUp transport or response error") from None
        if not isinstance(data, dict):
            raise RuntimeError("Invalid ClickUp response")
        return data

    def workspaces(self):
        teams = self._get("v2/team")["teams"]
        if self.digest:
            for team in teams:
                for member in team.get("members") or []:
                    user = member.get("user") or {}
                    if user.get("username") and user.get("id") is not None:
                        self._names[(str(team["id"]), str(user["id"]))] = user[
                            "username"
                        ]
        return [Conversation(_id(w["id"]), w["name"], "WORKSPACE") for w in teams]

    def _chat(self, key, token=None, *, resource=None, limit=50):
        if self._workspace is None:
            key = self.config.get("workspace")
            options = self.workspaces()
            if not key and len(options) == 1:
                self._workspace = options[0].id
            else:
                self._workspace = _select(options, key, "workspace").id
        path = "channels"
        if key == "messages":
            path = f"channels/{_id(resource)}/messages"
        elif key == "replies":
            path = f"messages/{_id(resource)}/replies"
        result = self._get(
            f"v3/workspaces/{self._workspace}/chat/{path}",
            limit=limit,
            **({"cursor": token} if token else {}),
        )
        rows = result["data"]
        next_token = result.get("next_cursor") or None
        if not isinstance(rows, list) or (
            next_token and (not isinstance(next_token, str) or next_token == token)
        ):
            raise RuntimeError("Invalid ClickUp page")
        return rows, next_token

    def discover(self):
        found = {}
        token = None
        for _ in range(self.config.get("max_conversation_pages", 100)):
            rows, token = self._chat("channels", token, limit=100)
            for row in rows:
                key = _id(row["id"])
                kind = {"DM": "DIRECT_MESSAGE", "GROUP_DM": "GROUP_CHAT"}.get(
                    row.get("type"), "CHANNEL"
                )
                found[key] = Conversation(key, row.get("name") or key, kind)
            if not token:
                return list(found.values())
        raise RuntimeError("ClickUp channel inventory incomplete")

    def list_conversations(self):
        if time.monotonic() < self._expires:
            return self._selected
        inventory = self.discover()
        channels = [
            _select(inventory, key, "channel") for key in self.config["channels"]
        ]
        self._dm_ids = {c.id for c in channels if c.kind == "DIRECT_MESSAGE"}
        selected = {c.id: c for c in channels}
        for key in self.config.get("threads", []):
            channel, _, parent = key.partition("/")
            if channel not in selected or not parent:
                raise ValueError("Choose a thread in a selected ClickUp channel")
            selected[key] = Conversation(
                f"{channel}/{_id(parent)}", selected[channel].label, "THREAD"
            )
        self._selected = list(selected.values())
        self._expires = time.monotonic() + self.config.get("refresh_seconds", 900)
        return self._selected

    def _user_id(self):
        return _id(self._get("v2/user")["user"]["id"])

    def read_page(self, conversation_id, page_token):
        ignore_own = self.config.get("ignore_own", True)
        mentions = (
            self.config.get("mentions_only", False)
            and conversation_id.partition("/")[0] not in self._dm_ids
        )
        if (ignore_own or mentions) and self._self_id is None:
            self._self_id = self._user_id()
        channel, sep, parent = conversation_id.partition("/")
        rows, token = self._chat(
            "replies" if sep else "messages",
            page_token,
            resource=parent if sep else channel,
        )
        messages = []
        for row in rows:
            if "parent_channel" in row and str(row["parent_channel"]) != channel:
                raise RuntimeError("Unexpected ClickUp message channel")
            if sep and "parent_message" in row and str(row["parent_message"]) != parent:
                raise RuntimeError("Unexpected ClickUp parent message")
            messages.append(
                Message(
                    _id(row["id"]),
                    str(row["date"]),
                    (ignore_own and str(row.get("user_id")) == self._self_id)
                    or (
                        mentions
                        and not re.search(
                            r"\[@[^\]\n]+\]\(#user_mention#"
                            + re.escape(self._self_id)
                            + r"\)",
                            row["content"],
                        )
                    ),
                    str(
                        self._names.get((self._workspace, str(row.get("user_id"))))
                        or row.get("user_id")
                        or "Unknown"
                    )
                    if self.digest
                    else "",
                    (row.get("content") or "") if self.digest else "",
                    sender_id=str(row.get("user_id") or ""),
                )
            )
        return MessagePage(messages, token)

    # ClickUp exposes only a pagination cursor. The engine stops at the saved ID.
    def close(self):
        pass


def uses_mcp(config):
    return "mcp_server" in config or "mcp_command" in config


def validate_connection(config):
    if not uses_mcp(config):
        if config.get("mentions_only"):
            raise ConfigError("ClickUp mention filtering requires MCP.")
        return
    if "token_env" in config or ("mcp_server" in config and "mcp_command" in config):
        raise ConfigError("Choose one ClickUp connection method.")
    if "mcp_server" in config and (
        not isinstance(config["mcp_server"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", config["mcp_server"])
    ):
        raise ConfigError("Invalid ClickUp MCP registration.")
    if "mcp_command" in config:
        cmd = config["mcp_command"]
        if (
            not isinstance(cmd, list)
            or not cmd
            or not all(isinstance(x, str) and x for x in cmd)
        ):
            raise ConfigError("Use a nonempty MCP command argument list.")
    if not re.fullmatch(r"[0-9]+", str(config.get("workspace"))):
        raise ConfigError("ClickUp MCP needs the workspace number from a ClickUp link.")


class ClickUpMcpSource(ClickUpSource):
    """Use the official ClickUp MCP tool contract. Never fall back to REST."""

    def __init__(self, config, *, digest=False):
        super().__init__(config, digest=digest)
        validate_connection(config)
        self._workspace = str(config["workspace"])
        command, cwd = (
            (config["mcp_command"], None)
            if "mcp_command" in config
            else _codex_mcp_transport(config["mcp_server"])
        )
        self.client = McpStdioClient(command, cwd=cwd)
        if config.get("mcp_mapping") is not None:
            self.client = MappedClient(
                self.client, "clickup", config.get("mcp_mapping")
            )

    def close(self):
        self.client.close()

    def _call(self, tool, **args):
        args["workspace_id"] = self._workspace
        return self.client.call_tool("clickup_get_" + tool, args)

    def workspaces(self):
        raise ConfigError("Select the MCP workspace using a ClickUp link.")

    def _user_id(self):
        return _id(self._call("user")["id"])

    def _chat(self, key, token=None, *, resource=None, limit=50):
        args = {"limit": limit}
        if token:
            args["cursor"] = token
        if key == "channels":
            tool = "chat_channels"
        elif key == "messages":
            tool = "chat_channel_messages"
            args["channel_id"] = _id(resource)
        else:
            tool = "chat_message_replies"
            args["message_id"] = _id(resource)
        result = self._call(tool, **args)
        rows = result.get(key)
        cursor = result.get("next_cursor")
        if (
            not isinstance(rows, list)
            or type(result.get("has_more")) is not bool
            or result["has_more"] != bool(cursor)
            or (
                cursor is not None
                and (not isinstance(cursor, str) or cursor == token or not rows)
            )
        ):
            raise RuntimeError("Incomplete ClickUp MCP page")
        if key != "channels":
            for row in rows:
                _id(row["user_id"])
                _id(row["id"])
                if type(row["date"]) is not int or (
                    self.digest and not isinstance(row.get("content"), str)
                ):
                    raise RuntimeError("Invalid ClickUp MCP message")
        return rows, cursor


def build_clickup(config, *, digest=False):
    return (ClickUpMcpSource if uses_mcp(config) else ClickUpSource)(
        config, digest=digest
    )


def discover_workspaces(config: dict) -> list[Conversation]:
    if uses_mcp(config):
        raise ConfigError("Select the MCP workspace using a ClickUp link.")
    return ClickUpSource(config).workspaces()


def discover_threads(config: dict) -> list[Conversation]:
    """Selectable recent parents, even before the first reply. Never expose bodies."""
    with closing(build_clickup(config)) as source:
        return thread_options(source, source.list_conversations())


def thread_options(source, channels):
    found = []
    for channel in channels:
        if channel.kind == "THREAD":
            continue
        rows, _ = source._chat("messages", resource=channel.id)
        for row in rows:
            key = _id(row["id"])
            stamp = datetime.fromtimestamp(row["date"] / 1000, timezone.utc)
            label = f"{channel.label} {stamp.isoformat()} #{key}"
            found.append(Conversation(f"{channel.id}/{key}", label, "THREAD"))
    return found
