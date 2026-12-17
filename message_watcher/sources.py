"""Read-only provider discovery and message metadata for Pulsar Relay."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException
import json
import math
import os
import re
import time
from urllib.parse import urlencode

from .adapters import GChatMcpSource, SourceRateLimit
from .core import Conversation, Message, MessagePage, Watcher
from .github import GitHubSource, GitHubWatcher


def _id(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not re.fullmatch(r"[a-zA-Z0-9_-]+", str(value)):
        raise ValueError("Invalid ClickUp resource identifier")
    return str(value)


def _select(items, key, kind):
    exact = [item for item in items if item.id == str(key)]
    matches = exact or [item for item in items if item.label.casefold() == str(key).casefold()]
    if len(matches) != 1:
        raise ValueError(f"Missing or ambiguous ClickUp {kind}. Use discovery to select it.")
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
                        self._names[(str(team["id"]), str(user["id"]))] = user["username"]
        return [Conversation(_id(w["id"]), w["name"], "WORKSPACE") for w in teams]

    def _chat(self, path, token=None, *, limit=50):
        if self._workspace is None:
            key = self.config.get("workspace")
            options = self.workspaces()
            if not key and len(options) == 1:
                self._workspace = options[0].id
            else:
                self._workspace = _select(options, key, "workspace").id
        result = self._get(f"v3/workspaces/{self._workspace}/chat/{path}",
                           limit=limit, **({"cursor": token} if token else {}))
        rows = result["data"]
        next_token = result.get("next_cursor") or None
        if not isinstance(rows, list) or (next_token and (not isinstance(next_token, str) or next_token == token)):
            raise RuntimeError("Invalid ClickUp page")
        return rows, next_token

    def discover(self):
        found = {}
        token = None
        for _ in range(self.config.get("max_conversation_pages", 100)):
            rows, token = self._chat("channels", token, limit=100)
            for row in rows:
                key = _id(row["id"])
                found[key] = Conversation(key, row.get("name") or key, "CHANNEL")
            if not token:
                return list(found.values())
        raise RuntimeError("ClickUp channel inventory incomplete")

    def list_conversations(self):
        if time.monotonic() < self._expires:
            return self._selected
        inventory = self.discover()
        channels = [_select(inventory, key, "channel") for key in self.config["channels"]]
        selected = {c.id: c for c in channels}
        for key in self.config.get("threads", []):
            channel, _, parent = key.partition("/")
            if channel not in selected or not parent:
                raise ValueError("Choose a thread in a selected ClickUp channel")
            selected[key] = Conversation(f"{channel}/{_id(parent)}", selected[channel].label, "THREAD")
        self._selected = list(selected.values())
        self._expires = time.monotonic() + self.config.get("refresh_seconds", 900)
        return self._selected

    def read_page(self, conversation_id, page_token):
        if self.config.get("ignore_own", True) and self._self_id is None:
            self._self_id = _id(self._get("v2/user")["user"]["id"])
        channel, sep, parent = conversation_id.partition("/")
        path = f"messages/{_id(parent)}/replies" if sep else f"channels/{_id(channel)}/messages"
        rows, token = self._chat(path, page_token)
        messages = []
        for row in rows:
            if "parent_channel" in row and str(row["parent_channel"]) != channel:
                raise RuntimeError("Unexpected ClickUp message channel")
            if sep and "parent_message" in row and str(row["parent_message"]) != parent:
                raise RuntimeError("Unexpected ClickUp parent message")
            messages.append(Message(_id(row["id"]), str(row["date"]),
                                    str(row.get("user_id")) == self._self_id,
                                    str(self._names.get((self._workspace, str(row.get("user_id"))))
                                        or row.get("user_id") or "Unknown")
                                    if self.digest else "",
                                    (row.get("content") or "") if self.digest else ""))
        return MessagePage(messages, token)

    # ClickUp exposes only a pagination cursor. The engine stops at the saved ID.
    def close(self):
        pass


def build_source(config: dict, *, digest=False):
    for name in ("include_dms", "ignore_own"):
        if name in config and not isinstance(config[name], bool):
            raise ValueError(f"{name} must be a boolean")
    for name in ("spaces", "internal_space_names", "include_space_ids", "channels", "threads", "mcp_command"):
        values = config.get(name, [])
        if not isinstance(values, list) or not all(isinstance(x, str) and x for x in values):
            raise ValueError(f"{name} must be a list of nonempty strings")
    try:
        factory,_=PROVIDERS[config["provider"]]
    except KeyError:
        raise ValueError("Unknown provider") from None
    return factory(config,digest=digest)


def _google(config,*,digest):
    return GChatMcpSource(
        digest=digest,
        mcp_command=config.get("mcp_command", []),
        internal_space_names=config.get("spaces", config.get("internal_space_names", [])),
        include_space_ids=config.get("include_space_ids", []),
        include_dms=config.get("include_dms", False),
        max_conversation_pages=config.get("max_conversation_pages", 100),
        ignore_own=config.get("ignore_own", True),
        refresh_seconds=config.get("refresh_seconds", 900),
        mcp_server=config.get("mcp_server", "gchat"),
    )


def discover(config: dict) -> list[Conversation]:
    with closing(build_source(config)) as source:
        return source.discover()


def discover_workspaces(config: dict) -> list[Conversation]:
    return ClickUpSource(config).workspaces()


def discover_threads(config: dict) -> list[Conversation]:
    """Selectable recent parents, even before the first reply. Never expose bodies."""
    source = ClickUpSource(config)
    found = []
    for channel in source.list_conversations():
        if channel.kind != "CHANNEL":
            continue
        rows, _ = source._chat(f"channels/{channel.id}/messages")
        for row in rows:
            key = _id(row["id"])
            stamp = datetime.fromtimestamp(row["date"] / 1000, timezone.utc)
            label = f"{channel.label} {stamp.isoformat()} #{key}"
            found.append(Conversation(f"{channel.id}/{key}", label, "THREAD"))
    return found

# Chat feeds have ordered cursors. PRs use snapshots and the same delivery loop.
PROVIDERS={
    "gchat":(_google,Watcher),
    "google_chat":(_google,Watcher),
    "clickup":(ClickUpSource,Watcher),
    "github":(GitHubSource,GitHubWatcher),
}


def build_watcher(source, notifier, state, **options):
    _,watcher=PROVIDERS[source.provider]
    return watcher(source, notifier, state, **options)
