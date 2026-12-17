"""Configuration and local, name-based setup. No secret values go into a config."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from . import __version__
from .rpc import JsonRpcProcess


class ConfigError(ValueError):
    pass


def seconds(value: Any) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)([smh]?)", str(value))
    if not match:
        raise ConfigError("Use a positive interval such as 30s, 2m, 5m or 1h.")
    n, unit = match.groups()
    result = int(n) * {"s": 1, "": 1, "m": 60, "h": 3600}[unit]
    if result > 86400:
        raise ConfigError("Maximum interval is 24h.")
    return result


def read_config(path: Path) -> dict:
    if path.suffix in (".yaml", ".yml"):
        import yaml

        try:
            config = yaml.safe_load(path.read_text())
        except yaml.YAMLError:
            raise ConfigError("Invalid YAML. Check indentation.") from None
    else:
        config = json.loads(path.read_text())
    validate(config)
    return config


# Only advertise behavior the receiver can provide. An explicit webhook
# preference requires a cooperating endpoint to acknowledge the policy.
BUSY_MODES = {
    "codex": ("queue", "interrupt"),
    "claude_code": ("queue",),
    "webhook": ("queue", "interrupt"),
    "cursor": (),
    "desktop": (),
}


def busy_mode(dest):
    provider = dest["provider"]
    default = "queue" if provider in ("codex", "claude_code") else None
    mode = dest.get("busy", default)
    if "busy" in dest and mode not in BUSY_MODES[provider]:
        raise ConfigError(f"Unsupported busy policy for {provider}.")
    return mode


AGENT_MODES = ("notify", "analyze", "act", "custom")


def validate_handling(route, source, destination):
    if "handling" not in route:
        return
    if destination not in ("codex", "claude_code"):
        raise ConfigError("Agent handling requires Codex or Claude Code.")
    policy = route["handling"]
    if not isinstance(policy, dict) or set(policy) - {
        "mode",
        "instruction",
        "senders",
        "conversations",
    }:
        raise ConfigError("Invalid agent handling settings.")
    mode = policy.get("mode")
    if mode not in AGENT_MODES:
        raise ConfigError("Choose notify, analyze, act or custom.")
    if mode == "custom":
        text = policy.get("instruction")
        if (
            not isinstance(text, str)
            or not text.strip()
            or not text.isprintable()
            or len(text) > 500
        ):
            raise ConfigError(
                "Custom handling needs one printable instruction of at most 500 characters."
            )
    elif "instruction" in policy:
        raise ConfigError("Only custom mode accepts an agent instruction.")
    if mode != "notify" and not route.get("digest"):
        raise ConfigError("Agent handling beyond notify requires a message digest.")
    google = source in ("gchat", "google_chat")
    for key in ("senders", "conversations"):
        if key not in policy:
            continue
        if mode == "notify":
            raise ConfigError("Notify mode does not use trust lists.")
        values = policy[key]
        if key == "senders":
            if source == "github":
                raise ConfigError(
                    "GitHub handling supports PR URLs, not sender restrictions."
                )
            pattern = r"users/[0-9]+" if google else r"[0-9]+"
        elif source == "github":
            pattern = r"https://github\.com/[\w.-]+/[\w.-]+/pull/[0-9]+"
        else:
            pattern = r"spaces/[\w-]+" if google else r"[\w-]+(?:/[\w-]+)?"
        if (
            not isinstance(values, list)
            or not values
            or any(
                not isinstance(v, str) or not re.fullmatch(pattern, v, re.ASCII)
                for v in values
            )
        ):
            raise ConfigError(f"Use a nonempty list of exact provider IDs for {key}.")


def validate(config: dict) -> None:
    if not isinstance(config, dict) or set(config) - {
        "sources",
        "destinations",
        "routes",
        "listen_port",
    }:
        raise ConfigError(
            "Expected sources, destinations, routes and optional listen_port."
        )
    for key in ("sources", "destinations", "routes"):
        if not isinstance(config.get(key), dict) or not config[key]:
            raise ConfigError(f"Missing or empty {key}.")
    port = config.get("listen_port", 8787)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("Invalid listen_port.")
    for name, route in config["routes"].items():
        if not isinstance(name, str) or not re.fullmatch(
            "[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name
        ):
            raise ConfigError(
                "Route names use letters, digits, hyphens and underscores."
            )
        if not isinstance(route, dict) or set(route) - {
            "source",
            "destination",
            "handling",
            "wake_token_env",
            "batch_window",
            "active_hours",
            "idle_interval",
            "digest",
        }:
            raise ConfigError("Unknown route option.")
        src = config["sources"].get(route.get("source"))
        dest = config["destinations"].get(route.get("destination"))
        from .sources import PROVIDERS

        if not isinstance(src, dict) or src.get("provider") not in PROVIDERS:
            raise ConfigError("Unknown source or provider.")
        if not isinstance(dest, dict) or dest.get("provider") not in (
            "desktop",
            "codex",
            "claude_code",
            "webhook",
            "cursor",
        ):
            raise ConfigError("Unknown destination or provider.")
        if "mcp_mapping" in src:
            from .mappings import validate as validate_mapping

            validate_mapping(src["provider"], src["mcp_mapping"])
            tools = src["mcp_mapping"]["tools"]
            if src["provider"] == "clickup":
                if not (src.get("mcp_server") or src.get("mcp_command")) or (
                    src.get("threads") and not tools["replies"]
                ):
                    raise ConfigError(
                        "ClickUp mappings need MCP and a replies tool for threads."
                    )
            elif (
                not tools["identity"]
                and not src.get("self_user")
                and (src.get("ignore_own", True) or src.get("mentions_only"))
            ):
                raise ConfigError("Missing identity tool. Supply verified --self-user.")
        busy_mode(dest)
        validate_handling(route, src["provider"], dest["provider"])
        if "notice_format" in dest and (
            dest["provider"] not in ("codex", "claude_code")
            or dest["notice_format"] not in ("compact", "json")
        ):
            raise ConfigError("Use compact or json notices with Codex or Claude Code.")
        if type(route.get("digest", False)) is not bool:
            raise ConfigError("digest must be true or false.")
        if route.get("digest") and dest["provider"] == "desktop":
            raise ConfigError("Desktop alerts only support counts.")
        if {"token", "secret", "url", "password", "api_key", "access_token"} & (
            src.keys() | dest.keys()
        ):
            raise ConfigError(
                "Use environment variable names for secrets and webhook URLs."
            )
        if dest["provider"] == "codex" and not dest.get("thread_id"):
            raise ConfigError("Choose a Codex chat using setup.")
        if not (
            src.get("include_dms") or src.get("spaces") or src.get("include_space_ids")
        ) and src["provider"] in ("gchat", "google_chat"):
            raise ConfigError("Select a space or enable DMs.")
        if src["provider"] == "github":
            from .providers.github import validate_source

            validate_source(src)
        if src["provider"] == "clickup":
            from .providers.clickup import validate_connection

            validate_connection(src)
            if not src.get("channels"):
                raise ConfigError("Select at least one ClickUp channel.")
        if "self_user" in src and (
            src["provider"] not in ("gchat", "google_chat")
            or not isinstance(src["self_user"], str)
            or not re.fullmatch(r"users/[0-9]+", src["self_user"])
        ):
            raise ConfigError(
                "Use a verified Google Chat users/<numeric ID> for self_user."
            )
        if "mentions_only" in src and src["provider"] == "github":
            raise ConfigError("Use GitHub event preferences for GitHub mentions.")
        for key in ("include_dms", "ignore_own", "mentions_only"):
            if key in src and type(src[key]) is not bool:
                raise ConfigError(f"{key} must be true or false.")
        for key in (
            "channels",
            "threads",
            "spaces",
            "include_space_ids",
            "mcp_command",
        ):
            if key in src and (
                not isinstance(src[key], list)
                or any(not isinstance(x, str) or not x for x in src[key])
            ):
                raise ConfigError(f"{key} must be a list of names or IDs.")
        for key in ("refresh_seconds", "max_conversation_pages"):
            if key in src and (
                type(src[key]) is not int
                or src[key] < int(key == "max_conversation_pages")
            ):
                raise ConfigError(f"Invalid {key}.")
        for obj in (src, dest):
            for key in ("token_env", "url_env"):
                if key in obj and not re.fullmatch(
                    "[A-Za-z_][A-Za-z0-9_]*", str(obj[key])
                ):
                    raise ConfigError(f"Use a variable name for {key}.")
        if dest["provider"] in ("webhook", "cursor") and not dest.get("url_env"):
            raise ConfigError("Missing url_env.")
        if dest["provider"] == "cursor" and not dest.get("token_env"):
            raise ConfigError("Missing token_env.")
        if dest["provider"] == "claude_code" and not dest.get("socket_path"):
            raise ConfigError("Missing socket_path.")
        n = seconds(src.get("interval"))
        if seconds(route.get("idle_interval", n)) < n:
            raise ConfigError("idle_interval must be at least the regular interval.")
        if "active_hours" in route and not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d",
            str(route["active_hours"]),
        ):
            raise ConfigError("Use HH:MM-HH:MM local time.")
        seconds(route.get("batch_window", "5s"))
        if "wake_token_env" in route and not re.fullmatch(
            "[A-Za-z_][A-Za-z0-9_]*", str(route["wake_token_env"])
        ):
            raise ConfigError("Use an environment variable name for wake_token_env.")


def save_new(path: Path, config: dict) -> None:
    validate(config)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Exclusive create, never silently replace an existing setup.
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(config, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def codex_threads():
    """Read titles only. Don't resume, start or send a turn during discovery."""
    with JsonRpcProcess(["codex", "app-server", "--listen", "stdio://"]) as rpc:
        rpc.request(
            "initialize",
            {
                "clientInfo": {"name": "pulsar_relay", "version": __version__},
                "capabilities": {},
            },
            timeout=12,
        )
        rpc.notify("initialized", {})
        cursor = None
        seen = set()
        for _ in range(100):
            args = {"limit": 50, "archived": False, "useStateDbOnly": True}
            if cursor:
                args["cursor"] = cursor
            page = rpc.request("thread/list", args, timeout=60)
            for t in page["data"]:
                if t.get("name") and not t.get("ephemeral") and t["id"] not in seen:
                    seen.add(t["id"])
                    yield t["name"], t["id"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
        raise ConfigError(
            "Incomplete Codex inventory. Narrow the account before setup."
        )


def select(options, wanted, kind):
    """Require a single exact match. Interactive selection uses numbers, never raw IDs."""
    choices = list(options)
    if wanted:
        matches = [
            (name, key) for name, key in choices if name.casefold() == wanted.casefold()
        ]
        if len(matches) != 1:
            raise ConfigError(
                f"Expected one exact {kind} name. Found {len(matches)}. Use discover to check names."
            )
        return matches[0]
    if not choices:
        raise ConfigError(f"No available {kind}.")
    import sys

    if not sys.stdin.isatty():
        raise ConfigError(f"Specify an exact {kind} name in noninteractive setup.")
    for i, (label, _) in enumerate(choices, 1):
        print(i, json.dumps(label))
    index = input(f"Choose {kind} number: ").strip()
    if not index.isdecimal() or not 1 <= int(index) <= len(choices):
        raise ConfigError("No selection saved.")
    return choices[int(index) - 1]
