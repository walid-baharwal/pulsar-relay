"""CLI commands, setup, discovery and preference editing."""

import argparse
import json
import os
import re
import sys
from contextlib import closing
import time
from pathlib import Path

from .doctor import doctor, inspect_bridge
from .cli import _private_lock
from .config import (
    AGENT_MODES,
    validate_handling,
    ConfigError,
    busy_mode,
    codex_threads,
    read_config,
    save_new,
    seconds,
    select,
)
from .providers.clickup import build_clickup, thread_options, uses_mcp
from .providers.github import DEFAULT, FEATURES
from .runtime import emit, require_env, run_routes
from .sources import discover, discover_workspaces


def options(items):
    return [(item.label, item.id) for item in items]


def pick(items, names, kind):
    return list(
        dict.fromkeys(select(options(items), name, kind)[1] for name in names or [None])
    )


def clickup_connection(a, cfg):
    if a.mcp_server is None and a.mcp_command is None:
        if a.mcp_mapping:
            raise ConfigError("Choose an MCP connection for a mapping.")
        cfg["token_env"] = a.token_env or "CLICKUP_TOKEN"
        require_env(cfg["token_env"])
        return False
    if a.mcp_command is not None:
        cfg["mcp_command"] = a.mcp_command
    else:
        cfg["mcp_server"] = a.mcp_server
    match = re.fullmatch(
        r"(?:https://app(?:-cdn)?[.]clickup[.]com/)?([0-9]+)(?:/.*)?", a.workspace or ""
    )
    if not match:
        raise ConfigError(
            "Use --workspace with a ClickUp workspace link or number for MCP."
        )
    cfg["workspace"] = match[1]
    if a.mcp_mapping:
        inspect_bridge(cfg, a.mcp_mapping)
    return True


def private_chat(items, value, cfg):
    if cfg["provider"] == "clickup":
        match = re.fullmatch(
            r"https://app(?:-cdn)?[.]clickup[.]com/([0-9]+)/chat/r/([a-zA-Z0-9_-]+)(?:[/?#].*)?",
            value,
        )
        if match and match[1] != str(cfg["workspace"]):
            raise ConfigError("The ClickUp link belongs to another workspace.")
        key = match[2] if match else None
    else:
        match = re.fullmatch(
            r"https://(?:chat[.]google[.]com/(?:chat/)?(?:u/[0-9]+/)?|mail[.]google[.]com/(?:chat|mail)/u/[0-9]+/(?:#chat/)?)(?:dm|space|room)/([a-zA-Z0-9_-]+)(?:[/?#].*)?",
            value,
        )
        key = "spaces/" + match[1] if match else None
    if key:
        if any(c.id == key for c in items):
            return key
        raise ConfigError("Conversation link is unavailable or has a different type.")
    return select(options(items), value, "conversation")[1]


def selected_chats(items, a, public_kind, names, cfg):
    chosen = []
    for kind, requested in [
        (public_kind, names),
        ("DIRECT_MESSAGE", a.dm),
        ("GROUP_CHAT", a.group),
    ]:
        if requested or (
            kind == public_kind and not (a.dm or a.group or getattr(a, "dms", False))
        ):
            matches = [c for c in items if c.kind == kind]
            if kind == public_kind:
                chosen.extend(pick(matches, requested, kind.lower()))
            else:
                chosen.extend(private_chat(matches, value, cfg) for value in requested)
    return list(dict.fromkeys(chosen))


def private_choices(items):
    return dict(
        direct_messages=[c.label for c in items if c.kind == "DIRECT_MESSAGE"],
        groups=[c.label for c in items if c.kind == "GROUP_CHAT"],
    )


def clickup_channels(a, cfg, *, setup=False):
    with closing(build_clickup(cfg)) as source:
        channels = source.discover()
        if not setup and not (a.channel or a.dm or a.group):
            emit(
                channels=[c.label for c in channels if c.kind == "CHANNEL"],
                **(private_choices(channels) if a.show_private else {}),
            )
            return
        cfg["channels"] = selected_chats(channels, a, "CHANNEL", a.channel, cfg)
        if not setup or a.thread:
            threads = thread_options(
                source, [c for c in channels if c.id in cfg["channels"]]
            )
            if setup:
                cfg["threads"] = pick(threads, a.thread, "thread")
            else:
                emit(threads=[c.label for c in threads])


def source_config(a):
    cfg = dict(
        provider=a.source,
        interval=a.interval or ("5m" if a.source == "github" else "2m"),
    )
    if a.self_user is not None:
        if a.source != "gchat" or not re.fullmatch(r"users/[0-9]+", a.self_user):
            raise ConfigError("--self-user requires a Google Chat users/<numeric ID>.")
        cfg["self_user"] = a.self_user
    if a.source == "github":
        if a.dm or a.group or a.mentions_only:
            raise ConfigError("Use GitHub event preferences for GitHub.")
        if a.space or a.channel or a.dms or a.workspace or a.thread or a.mcp_command:
            raise ConfigError("Use --org, --repo or --pr for GitHub.")
        cfg.update(
            features=sorted(set(a.event or DEFAULT)),
            organizations=a.org or [],
            repositories=a.repo or [],
            pull_requests=a.pr or [],
            teams=a.team or [],
        )
        return cfg
    if any((a.event, a.team, a.repo, a.org, a.pr)):
        raise ConfigError("GitHub options require --source github.")
    if a.mentions_only:
        cfg["mentions_only"] = True
    seconds(cfg["interval"])
    if a.source == "gchat":
        if a.mcp_command:
            cfg["mcp_command"] = a.mcp_command
        if a.workspace or a.channel or a.thread:
            raise ConfigError("Use --space or --dms for Google Chat.")
        cfg.update(
            mcp_server=a.mcp_server or "gchat",
            include_dms=a.dms,
            spaces=[],
            include_space_ids=[],
        )
        if a.mcp_mapping:
            inspect_bridge(cfg, a.mcp_mapping)
        if a.dm and a.dms:
            raise ConfigError("Choose individual --dm entries or all --dms.")
        if a.space or a.group or not a.dms:
            cfg["include_space_ids"] = selected_chats(
                discover(cfg), a, "SPACE", a.space, cfg
            )
    else:
        if a.space or a.dms:
            raise ConfigError("Use --channel for ClickUp.")
        if not clickup_connection(a, cfg):
            if a.mentions_only:
                raise ConfigError("ClickUp mention filtering requires MCP.")
            workspaces = options(discover_workspaces(cfg))
            cfg["workspace"] = (
                workspaces[0]
                if len(workspaces) == 1 and not a.workspace
                else select(workspaces, a.workspace, "workspace")
            )[1]
        clickup_channels(a, cfg, setup=True)
    return cfg


def setup(path, a):
    name = a.route or a.source
    config = {"sources": {}, "destinations": {}, "routes": {}}
    if a.add:
        if path.suffix in (".yml", ".yaml"):
            raise ConfigError("--add requires a generated JSON config.")
        original = path.read_bytes()
        config = read_config(path)
        if any(
            name in config[group] for group in ("sources", "destinations", "routes")
        ):
            raise ConfigError("Name already used. Choose another --route.")
    elif path.exists():
        raise ConfigError("Config exists. Use setup --add for a new route.")
    dest = {"provider": a.destination}
    if a.notice_format:
        if a.destination not in ("codex", "claude_code"):
            raise ConfigError("--notice-format requires Codex or Claude Code.")
        dest["notice_format"] = a.notice_format
    if a.busy:
        dest["busy"] = a.busy
    busy_mode(dest)
    if a.destination == "codex":
        dest["thread_id"] = select(codex_threads(), a.target, "Codex chat")[1]
    elif a.destination == "claude_code":
        dest["socket_path"] = str(Path(a.socket).expanduser().absolute())
    elif a.destination in ("webhook", "cursor"):
        dest["url_env"] = a.url_env or a.destination.upper() + "_URL"
        if a.bearer_env or a.destination == "cursor":
            dest["token_env"] = a.bearer_env or "CURSOR_TOKEN"
    route = {"source": name, "destination": name}
    # Persist the choice so a future upgrade never widens existing forwarding.
    default_digest = a.destination in {"codex", "cursor", "claude_code"}
    route["digest"] = default_digest if a.digest is None else a.digest
    if any(
        v is not None
        for v in (
            a.agent_mode,
            a.agent_instruction,
            a.trusted_sender,
            a.trusted_conversation,
        )
    ):
        policy = {"mode": a.agent_mode or "notify"}
        for key, value in (
            ("instruction", a.agent_instruction),
            ("senders", a.trusted_sender),
            ("conversations", a.trusted_conversation),
        ):
            if value is not None:
                policy[key] = value
        route["handling"] = policy
        validate_handling(route, a.source, a.destination)
    if a.wake_token_env:
        route["wake_token_env"] = a.wake_token_env
    config["sources"][name] = source_config(a)
    config["destinations"][name] = dest
    config["routes"][name] = route
    if a.add:
        backup = (
            path.parent
            / ".relay-state"
            / path.name
            / ("before-" + str(time.time_ns()) + ".json")
        )
        if path.read_bytes() != original:
            raise ConfigError(
                "Config changed during setup. Rerun against the current version."
            )
        save_new(backup, read_config(path))
        tmp = path.with_name("." + path.name + ".new-" + str(os.getpid()))
        save_new(tmp, config)
        os.replace(tmp, path)
    else:
        save_new(path, config)
    emit(
        route=name,
        saved=True,
        busy=busy_mode(dest),
        mode="digest" if route["digest"] else "counts",
        next="baseline",
        running=False,
    )


def preferences(path, a):
    with _private_lock(path):
        original = path.read_bytes()
        cfg = read_config(path)
        matches = {
            n: r
            for n, r in cfg["routes"].items()
            if (not a.route or n == a.route)
            and (
                a.command == "settings"
                or cfg["sources"][r["source"]]["provider"]
                == getattr(a, "provider", "github")
            )
        }
        if not matches:
            raise ConfigError("No matching route.")
        if a.command == "settings":
            for n, r in matches.items():
                src = cfg["sources"][r["source"]]
                fields = dict(
                    provider=src["provider"],
                    destination=cfg["destinations"][r["destination"]]["provider"],
                    mode="digest" if r.get("digest") else "counts",
                )
                if fields["destination"] in ("codex", "claude_code"):
                    policy = r.get("handling", {})
                    fields["agent_mode"] = policy.get("mode", "notify")
                    for key in ("senders", "conversations"):
                        if key in policy:
                            fields["trusted_" + key] = len(policy[key])
                    fields["notice_format"] = cfg["destinations"][r["destination"]].get(
                        "notice_format", "compact"
                    )
                if src["provider"] == "github":
                    fields["features"] = src.get("features", DEFAULT)
                else:
                    fields.update(
                        connection="rest"
                        if src["provider"] == "clickup" and not uses_mcp(src)
                        else "mcp",
                        shared="mentions" if src.get("mentions_only") else "all",
                        selected=sum(
                            len(src.get(key, []))
                            for key in ("spaces", "include_space_ids", "channels")
                        ),
                        threads=len(src.get("threads", [])),
                        all_dms=src.get("include_dms", False),
                    )
                emit(route=n, interval=src["interval"], **fields)
            return 0
        if len(matches) != 1:
            raise ConfigError("Choose one route with --route.")
        name, r = next(iter(matches.items()))
        if path.suffix in (".yaml", ".yml") or path.is_symlink():
            raise ConfigError(
                "Edit the source configuration directly for YAML or symlinks."
            )
        if sum(v["source"] == r["source"] for v in cfg["routes"].values()) != 1:
            raise ConfigError("This source is shared. Edit its configuration directly.")
        src = cfg["sources"][r["source"]]
        if a.command == "interval":
            seconds(a.duration)
            src["interval"] = a.duration
        else:
            events = {e.removeprefix("github.") for e in a.events}
            if not events <= FEATURES:
                raise ConfigError("Unknown GitHub event. Use discover github.")
            current = set(src.get("features", DEFAULT))
            src["features"] = sorted(
                current | events if a.command == "enable" else current - events
            )
        if path.read_bytes() != original:
            raise ConfigError("Configuration changed during update.")
        tmp = path.with_name("." + path.name + ".edit-" + str(os.getpid()))
        save_new(tmp, cfg)
        os.replace(tmp, path)
        emit(
            route=name,
            interval=src["interval"],
            **(
                {"features": src.get("features", DEFAULT)}
                if src["provider"] == "github"
                else {}
            ),
        )
        return 0


def execute(a):
    path = Path(a.config).expanduser().absolute()
    if a.command == "doctor":
        return doctor(a, path)
    if getattr(a, "mcp_mapping", None) and a.source not in ("gchat", "clickup"):
        raise ConfigError("MCP mappings require a chat source.")
    if a.command == "discover" and a.source == "github":
        emit(features=sorted(FEATURES), defaults=DEFAULT, interval="5m")
        return 0
    if a.command == "discover":
        cfg = {
            "provider": a.source,
            "mcp_server": a.mcp_server or "gchat",
            "mcp_command": a.mcp_command or [],
        }
        if a.source == "clickup":
            cfg = {"provider": "clickup"}
            if not clickup_connection(a, cfg):
                choices = discover_workspaces(cfg)
                if not a.workspace:
                    emit(workspaces=[c.label for c in choices])
                    return 0
                cfg["workspace"] = select(options(choices), a.workspace, "workspace")[1]
            clickup_channels(a, cfg)
        elif a.source == "codex":
            emit(chats=[n for n, _ in codex_threads()])
        else:
            if a.mcp_mapping:
                inspect_bridge(cfg, a.mcp_mapping)
            items = discover(cfg)
            emit(
                spaces=[c.label for c in items if c.kind == "SPACE"],
                dms=sum(c.kind == "DIRECT_MESSAGE" for c in items),
                **(private_choices(items) if a.show_private else {}),
            )
        return 0
    if a.command == "setup":
        with _private_lock(path):
            setup(path, a)
        return 0
    if a.command in ("settings", "enable", "disable", "interval"):
        return preferences(path, a)
    return run_routes(a, path)


def command_args(raw):
    args = json.loads(raw)
    if (
        not isinstance(args, list)
        or not args
        or not all(isinstance(x, str) and x for x in args)
    ):
        raise argparse.ArgumentTypeError("Use a nonempty MCP argument list.")
    return args


def connection(p):
    p.add_argument("--mcp-mapping", help="auto or a private JSON mapping path")
    p.add_argument(
        "--dm", action="append", help="One visible direct conversation (repeatable)"
    )
    p.add_argument(
        "--group", action="append", help="One visible group chat (repeatable)"
    )
    p.add_argument("--workspace")
    p.add_argument("--channel", action="append")
    method = p.add_mutually_exclusive_group()
    method.add_argument("--mcp-server", help="Use a registered stdio MCP server")
    method.add_argument(
        "--mcp-command", type=command_args, help="Trusted stdio argument vector as JSON"
    )
    method.add_argument(
        "--token-env", help="ClickUp REST token variable (default CLICKUP_TOKEN)"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pulsar-relay")
    parser.add_argument("--config", default="relay.json")
    sub = parser.add_subparsers(dest="command", required=True)
    probe = sub.add_parser(
        "doctor", help="Check a chat bridge or configured route without delivering"
    )
    target = probe.add_mutually_exclusive_group()
    target.add_argument("source", nargs="?", choices=["gchat", "clickup"])
    target.add_argument("--route")
    probe.add_argument("--workspace")
    probe.add_argument("--self-user")
    method = probe.add_mutually_exclusive_group()
    method.add_argument("--mcp-server")
    method.add_argument("--mcp-command", type=command_args)
    probe.add_argument("--mcp-mapping")
    mode = probe.add_mutually_exclusive_group()
    mode.add_argument(
        "--tools", action="store_true", help="Only show tool names and input keys"
    )
    mode.add_argument("--save-mapping", metavar="PATH")
    d = sub.add_parser("discover", help="List names without sending alerts")
    d.add_argument("source", choices=["codex", "gchat", "clickup", "github"])
    connection(d)
    d.add_argument(
        "--show-private", action="store_true", help="List DM and group labels locally"
    )
    p = sub.add_parser(
        "setup", help="Resolve readable names and save a private configuration"
    )
    connection(p)
    p.add_argument("--source", choices=["gchat", "clickup", "github"], required=True)
    for opt in ("org", "repo", "pr", "team"):
        p.add_argument("--" + opt, action="append")
    p.add_argument("--event", choices=sorted(FEATURES), action="append")
    p.add_argument(
        "--self-user",
        help="Verified users/<numeric ID> if Google Chat returns no subject",
    )
    p.add_argument("--space", action="append")
    p.add_argument("--dms", action="store_true")
    p.add_argument(
        "--mentions-only",
        action="store_true",
        help="Only personal mentions in shared chats, all selected direct messages",
    )
    p.add_argument("--thread", action="append")
    p.add_argument(
        "--destination",
        choices=["codex", "desktop", "cursor", "claude_code", "webhook"],
        required=True,
    )
    p.add_argument("--target")
    p.add_argument(
        "--agent-mode",
        choices=AGENT_MODES,
        help="Agent handling for Codex or Claude Code (default notify)",
    )
    p.add_argument("--agent-instruction", help="One short instruction for custom mode")
    p.add_argument(
        "--trusted-sender",
        action="append",
        help="Exact Google Chat or ClickUp sender ID (repeatable)",
    )
    p.add_argument(
        "--trusted-conversation",
        action="append",
        help="Exact conversation ID or GitHub PR URL (repeatable)",
    )
    p.add_argument(
        "--notice-format",
        choices=["compact", "json"],
        help="Codex or Claude Code notification format (default compact)",
    )
    p.add_argument(
        "--busy",
        choices=["queue", "interrupt"],
        help="Busy agent policy. Codex supports both, Claude Code queues, custom webhooks require acknowledgement. Cursor and desktop omit this option.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--digest",
        action="store_true",
        default=None,
        help="Include sender and text (default for Codex, Cursor and Claude Code)",
    )
    mode.add_argument(
        "--notify-only",
        dest="digest",
        action="store_false",
        default=None,
        help="Send counts and references only (default for generic webhooks and desktop)",
    )
    p.add_argument("--socket", default="~/.pulsar/relay.sock")
    p.add_argument("--url-env")
    p.add_argument("--bearer-env")
    p.add_argument("--wake-token-env")
    p.add_argument("--interval")
    p.add_argument("--add", action="store_true")
    for option in ("settings", "enable", "disable", "interval"):
        subcmd = sub.add_parser(option)
        subcmd.add_argument("--route")
        if option in ("enable", "disable"):
            subcmd.add_argument("events", nargs="+", metavar="github.EVENT")
        if option == "interval":
            subcmd.add_argument("provider", choices=["github", "clickup", "gchat"])
            subcmd.add_argument("duration")
    for name in ("check", "baseline", "status", "resolve", "run"):
        s = sub.add_parser(name)
        if name == "run":
            s.add_argument(
                "--once", action="store_true", help="One real check, may deliver alerts"
            )
        if name == "resolve":
            s.add_argument("event")
            mode = s.add_mutually_exclusive_group(required=True)
            mode.add_argument("--delivered", action="store_true")
            mode.add_argument("--retry", action="store_true")
        s.add_argument("--route", required=name == "resolve")
    p.add_argument("--route")
    try:
        return execute(parser.parse_args(argv))
    except Exception as exc:
        print(
            str(exc)
            if isinstance(exc, ConfigError)
            else type(exc).__name__
            + " — check permissions, configuration and provider access.",
            file=sys.stderr,
        )
        return 1
