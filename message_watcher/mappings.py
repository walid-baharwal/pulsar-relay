"""Bind trusted MCP read tools to Pulsar's existing chat contracts."""

import re

from .config import ConfigError

# Canonical names first. Only these exact alternatives are auto-selected.
TOOLS = {
    "gchat": {
        "conversations": ("list_conversations", "list_spaces"),
        "messages": ("read_messages", "list_messages"),
        "identity": ("authenticated_account", "get_current_user"),
    },
    "clickup": {
        "conversations": ("clickup_get_chat_channels", "list_channels"),
        "messages": ("clickup_get_chat_channel_messages", "list_channel_messages"),
        "replies": ("clickup_get_chat_message_replies", "list_message_replies"),
        "identity": ("clickup_get_user", "get_current_user"),
    },
}
PARAMS = {
    "gchat": {
        "conversations": "page_size page_token",
        "messages": "space page_size page_token after",
        "identity": "",
    },
    "clickup": {
        "conversations": "workspace_id limit cursor",
        "messages": "workspace_id channel_id limit cursor",
        "replies": "workspace_id message_id limit cursor",
        "identity": "workspace_id",
    },
}
ALIASES = {
    "space": ("space_name", "spaceName", "parent"),
    "page_token": ("pageToken", "cursor"),
    "page_size": ("pageSize", "limit"),
    "workspace_id": ("workspaceId",),
    "channel_id": ("channelId",),
    "message_id": ("messageId",),
}
OPTIONAL = {"page_size", "after", "limit"}
KEY = re.compile(r"[a-zA-Z0-9_-]+(?:[.][a-zA-Z0-9_-]+)*")


def inventory(client):
    tools = {}
    seen = set()
    args = {}
    for _ in range(100):
        page = client.rpc.request("tools/list", args, timeout=20)
        for tool in page["tools"]:
            name = tool["name"]
            if name in tools:
                raise ConfigError("Duplicate MCP tool name.")
            tools[name] = tool
        cursor = page.get("nextCursor")
        if cursor is None:
            return tools
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        args = {"cursor": cursor}
    raise ConfigError("Incomplete MCP tool inventory.")


def validate(provider, mapping):
    if (
        provider not in TOOLS
        or not isinstance(mapping, dict)
        or mapping.get("provider") != provider
        or set(mapping) - {"provider", "tools", "params", "results", "rows"}
    ):
        raise ConfigError("Invalid MCP mapping or provider mismatch.")
    ops = TOOLS[provider]
    names = mapping.get("tools")
    if not isinstance(names, dict) or names.keys() != ops.keys():
        raise ConfigError("Map every operation in the provider profile.")
    for op, name in names.items():
        if name is None and (provider, op) in {
            ("gchat", "identity"),
            ("clickup", "replies"),
        }:
            continue
        if (
            not isinstance(name, str)
            or not KEY.fullmatch(name)
            or not re.search(
                r"(?:^|[._-])(list|get|read|authenticated|fetch)(?:[._-]|[A-Z])", name
            )
            or re.search(
                r"(?:^|[._-])(send|delete|create|update|post|write|modify|remove|mark)(?:[._-]|$)",
                name,
                re.I,
            )
        ):
            raise ConfigError(f"Expected a read tool for {op}.")
    if len(set(names.values())) != len(names):
        raise ConfigError("Use distinct MCP tools for each operation.")
    for part in ("params", "results", "rows"):
        sections = mapping.get(part, {})
        if not isinstance(sections, dict) or sections.keys() - ops.keys():
            raise ConfigError(f"Invalid MCP {part} operations.")
        for op, fields in sections.items():
            if not isinstance(fields, dict):
                raise ConfigError(f"Invalid MCP {part} fields.")
            for key, value in fields.items():
                if part == "params":
                    if key not in PARAMS[provider][op].split():
                        raise ConfigError(f"Unknown parameter for {op}.")
                    if value is None and key in OPTIONAL:
                        continue
                if (
                    not KEY.fullmatch(key)
                    or not isinstance(value, str)
                    or not KEY.fullmatch(value)
                ):
                    raise ConfigError(f"Invalid {op} mapping path.")


def bind(provider, tools, mapping=None):
    """Resolve only unambiguous aliases and reject unsupported required inputs."""
    if mapping is None:
        names = {}
        for op, aliases in TOOLS[provider].items():
            matches = [name for name in aliases if name in tools]
            if len(matches) > 1:
                raise ConfigError(f"Ambiguous {op} tools. Specify --mcp-mapping.")
            names[op] = matches[0] if matches else None
        mapping = {"provider": provider, "tools": names}
    validate(provider, mapping)
    if (
        provider == "gchat"
        and not mapping["tools"]["identity"]
        and any(name in tools for name in TOOLS[provider]["identity"])
    ):
        raise ConfigError(
            "Map the available Google account tool to check the signed-in identity."
        )
    params = {}
    for op, name in mapping["tools"].items():
        if name is None:
            continue
        tool = tools.get(name)
        hints = (tool or {}).get("annotations") or {}
        if (
            not tool
            or hints.get("readOnlyHint") is False
            or hints.get("destructiveHint") is True
        ):
            raise ConfigError(f"Missing or unsafe {op} tool.")
        schema = tool["inputSchema"]
        props = schema.get("properties", {})
        required = set(schema.get("required", []))
        mapped = {}
        for key in PARAMS[provider][op].split():
            choices = [k for k in (key, *ALIASES.get(key, ())) if k in props]
            explicit = mapping.get("params", {}).get(op, {})
            if key in explicit:
                target = explicit[key]
            elif len(choices) == 1:
                target = choices[0]
            elif not choices and key in OPTIONAL:
                target = None
            else:
                raise ConfigError(
                    f"Missing or ambiguous {op}.{key} input. Check the server schema."
                )
            if target is not None:
                if target not in props or target in mapped.values():
                    raise ConfigError(f"Invalid {op}.{key} input.")
                expected = "integer" if key in {"limit", "page_size"} else "string"
                kind = props[target].get("type")
                if (
                    kind
                    and kind != expected
                    and not (expected == "integer" and kind == "number")
                ):
                    raise ConfigError(f"Incompatible {op}.{key} type.")
                if key in {"cursor", "after"} and target in required:
                    raise ConfigError(f"{op}.{key} must be optional.")
            mapped[key] = target
        if required - set(mapped.values()):
            raise ConfigError(f"Additional required inputs for {op}.")
        params[op] = mapped
    return {**mapping, "params": params}


def project(data, fields):
    if not isinstance(data, dict):
        raise ConfigError("Expected an MCP object.")
    result = dict(data)
    for key, path in fields.items():
        value = data
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                value = None
                break
            value = value[part]
        target = result
        *parents, leaf = key.split(".")
        for part in parents:
            nested = target.get(part)
            target[part] = dict(nested) if isinstance(nested, dict) else {}
            target = target[part]
        target[leaf] = value
    return result


class MappedClient:
    def __init__(self, client, provider, mapping):
        validate(provider, mapping)
        self.client = client
        self.mapping = mapping
        self.ops = {names[0]: op for op, names in TOOLS[provider].items()}

    def close(self):
        self.client.close()

    def call_tool(self, name, arguments):
        op = self.ops[name]
        cfg = self.mapping
        tool = cfg["tools"][op]
        if tool is None:
            if op == "identity":
                return {}
            raise ConfigError(f"Bridge has no {op} tool.")
        params = cfg.get("params", {}).get(op, {})
        args = {
            params.get(k, k): v
            for k, v in arguments.items()
            if params.get(k, k) is not None
        }
        raw = self.client.call_tool(tool, args)
        data = project(raw, cfg.get("results", {}).get(op, {}))
        if op == "identity":
            if cfg["provider"] == "gchat" and "subject" not in data:
                raise ConfigError("Map the account identifier to subject.")
            return data
        google = cfg["provider"] == "gchat"
        key = ("spaces" if google else "channels") if op == "conversations" else op
        if not isinstance(data.get(key), list):
            raise ConfigError(f"Missing {op} array. Check the results mapping.")
        fields = cfg.get("rows", {}).get(op, {})
        data[key] = [project(row, fields) for row in data[key]]
        if google:
            token = data.get("nextPageToken")
            if raw.get("nextPageToken") and raw["nextPageToken"] != token:
                raise ConfigError("Conflicting pagination fields.")
            if (
                (token is not None and not isinstance(token, str))
                or (token and token == arguments.get("page_token"))
                or (
                    not token
                    and any(
                        raw.get(k)
                        for k in (
                            "next_page_token",
                            "next_cursor",
                            "nextCursor",
                            "has_more",
                            "hasMore",
                        )
                    )
                )
            ):
                raise ConfigError(f"Invalid {op} pagination. Map nextPageToken.")
            for row in data[key]:
                if (
                    not row.get("name")
                    or (key == "spaces" and not row.get("spaceType"))
                    or (
                        key == "messages"
                        and (
                            not row.get("createTime")
                            or not (row.get("sender") or {}).get("name")
                        )
                    )
                ):
                    raise ConfigError(f"Incomplete {op} row. Check the rows mapping.")
        return data
