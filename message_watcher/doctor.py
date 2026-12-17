"""Read-only MCP setup and route diagnostics. Never open relay state."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import stat

from .config import ConfigError, codex_threads, read_config
from .destinations import make_destination, private_socket
from .mappings import TOOLS, bind, inventory
from .mcp import McpStdioClient, _codex_mcp_transport
from .providers.clickup import uses_mcp
from .sources import build_source


def inspect_bridge(cfg, profile, *, show=False):
    provider = cfg["provider"]
    if provider not in TOOLS or (provider == "clickup" and not uses_mcp(cfg)):
        raise ConfigError("Select a Google Chat or ClickUp MCP connection.")
    mapping = (
        None
        if profile == "auto"
        else json.loads(Path(profile).expanduser().read_text())
    )
    command, cwd = (
        (cfg["mcp_command"], None)
        if cfg.get("mcp_command")
        else _codex_mcp_transport(cfg.get("mcp_server", "gchat"))
    )
    with closing(McpStdioClient(command, cwd=cwd)) as client:
        tools = inventory(client)
    if show:
        print(
            json.dumps(
                {
                    name: list(t["inputSchema"].get("properties", {}))
                    for name, t in tools.items()
                }
            )
        )
        return
    cfg["mcp_mapping"] = bind(provider, tools, mapping)


def destination_check(dest):
    provider = dest["provider"]
    destination = make_destination(dest)
    if provider in ("cursor", "webhook"):
        destination.credentials()
    if provider == "claude_code":
        try:
            info = private_socket(dest["socket_path"]).lstat()
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
                return "private socket present, receiver untested"
        except (OSError, ValueError):
            pass
        raise ConfigError(
            "Claude channel socket missing or unsafe. Start the channel in a supported session."
        )
    if provider == "codex":
        with closing(codex_threads()) as threads:
            if not any(key == dest["thread_id"] for _, key in threads):
                raise ConfigError("Codex target not visible.")
        return "thread visible, live delivery untested"
    if provider == "desktop" and not shutil.which("notify-send"):
        raise ConfigError("Missing notify-send.")
    return "local prerequisites only"


def diagnose(cfg, dest=None, *, save=None, digest=False):
    provider = cfg["provider"]
    if provider == "github":
        raise ConfigError("Doctor covers chat routes only.")
    result = {
        "provider": provider,
        "delivery": "not attempted",
        "messages": "not sampled",
    }
    with closing(build_source(cfg, digest=digest)) as source:
        profile = cfg.get("mcp_mapping")
        if dest and hasattr(source, "client"):
            client = source.client.client if profile else source.client
            contract = profile or {
                "provider": source.provider,
                "tools": {k: v[0] for k, v in TOOLS[source.provider].items()},
            }
            resolved = bind(source.provider, inventory(client), contract)
            if any(
                target != contract.get("params", {}).get(op, {}).get(key, key)
                for op, args in resolved["params"].items()
                for key, target in args.items()
            ):
                raise ConfigError(
                    "Saved parameters differ from the bridge. Recheck the mapping."
                )
        if profile:
            result["tools"] = profile["tools"]
        items = source.list_conversations() if dest else source.discover()
        result["conversations"] = len(items)
        if cfg.get("ignore_own", True) or cfg.get("mentions_only"):
            if provider == "clickup":
                source._self_id = source._user_id()
                result["identity"] = "server"
            else:
                source._identity()
                result["identity"] = (
                    "server" if source.subject_available else "configured ID only"
                )
        if dest and items:
            page = source.read_page(items[0].id, None)
            result["messages"] = "one page" if page.messages else "empty page"
            if page.next_page_token:
                source.read_page(items[0].id, page.next_page_token)
                result["messages"] = "two pages"
    if dest:
        result["destination"] = destination_check(dest)
    if save:
        path = Path(save).expanduser()
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            json.dump(profile, f, indent=2)
            f.write("\n")
        result["mapping_saved"] = True
    print(json.dumps(result))


def doctor(a, path):
    if a.source:
        cfg = {"provider": a.source}
        if a.mcp_command:
            cfg["mcp_command"] = a.mcp_command
        else:
            cfg["mcp_server"] = a.mcp_server or a.source
        if a.source == "clickup" and not a.tools:
            match = re.fullmatch(
                r"(?:https://app(?:-cdn)?[.]clickup[.]com/)?([0-9]+)(?:/.*)?",
                a.workspace or "",
            )
            if not match:
                raise ConfigError("Supply --workspace with a ClickUp link or number.")
            cfg["workspace"] = match[1]
        if a.self_user:
            if a.source != "gchat" or not re.fullmatch(r"users/[0-9]+", a.self_user):
                raise ConfigError("Use a verified Google Chat users/<numeric ID>.")
            cfg["self_user"] = a.self_user
        inspect_bridge(cfg, a.mcp_mapping or "auto", show=a.tools)
        if not a.tools:
            diagnose(cfg, save=a.save_mapping)
    else:
        if (
            a.tools
            or a.save_mapping
            or a.mcp_command
            or a.mcp_server
            or a.mcp_mapping
            or a.workspace
            or a.self_user
        ):
            raise ConfigError("Specify gchat or clickup to probe a bridge.")
        config = read_config(path)
        routes = config["routes"]
        key = a.route or (next(iter(routes)) if len(routes) == 1 else None)
        if key not in routes:
            raise ConfigError("Choose an existing --route.")
        route = routes[key]
        diagnose(
            config["sources"][route["source"]],
            config["destinations"][route["destination"]],
            digest=route.get("digest", False),
        )
    return 0
