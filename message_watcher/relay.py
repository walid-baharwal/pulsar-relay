"""User and agent interface to Pulsar Relay."""

import argparse
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .cli import _private_lock
from .config import busy_mode
from .config import ConfigError, codex_threads, read_config, save_new, seconds, select
from .core import (
    WatcherError,
    DeliveryRejected,
    DeliveryUncertain,
    CursorNotFound,
    PendingReconciliation,
)
from .destinations import make_destination
from .github import DEFAULT, FEATURES
from .sources import (
    build_watcher,
    build_source,
    discover,
    discover_threads,
    discover_workspaces,
)
from .state import StateStore
from .wake import listener


def emit(**fields):
    print(json.dumps(fields, separators=(",", ":")), flush=True)


def options(items):
    return [(item.label, item.id) for item in items]


def pick(items, names, kind):
    return list(
        dict.fromkeys(select(options(items), name, kind)[1] for name in names or [None])
    )


def require_env(key):
    if not os.environ.get(key):
        raise ConfigError(
            f"Missing environment variable {key}. Set it privately before connecting."
        )


def source_config(a):
    cfg = dict(
        provider=a.source,
        interval=a.interval or ("5m" if a.source == "github" else "2m"),
    )
    if a.source == "github":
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
    seconds(cfg["interval"])
    if a.source == "gchat":
        if a.mcp_command:
            cfg["mcp_command"] = a.mcp_command
        if a.workspace or a.channel or a.thread:
            raise ConfigError("Use --space or --dms for Google Chat.")
        cfg.update(
            mcp_server=a.mcp_server, include_dms=a.dms, spaces=[], include_space_ids=[]
        )
        if a.space or not a.dms:
            spaces = [c for c in discover(cfg) if c.kind == "SPACE"]
            cfg["include_space_ids"] = pick(spaces, a.space, "space")
    else:
        if a.space or a.dms:
            raise ConfigError("Use --channel for ClickUp.")
        require_env(a.token_env)
        cfg["token_env"] = a.token_env
        workspaces = options(discover_workspaces(cfg))
        cfg["workspace"] = (
            workspaces[0]
            if len(workspaces) == 1 and not a.workspace
            else select(workspaces, a.workspace, "workspace")
        )[1]
        cfg["channels"] = pick(discover(cfg), a.channel, "channel")
        if a.thread:
            cfg["threads"] = pick(discover_threads(cfg), a.thread, "thread")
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


def database(path, name, src, dest):
    scope = [
        {
            k: v
            for k, v in src.items()
            if k != "interval" and not (src["provider"] == "github" and k == "features")
        },
        {k: v for k, v in dest.items() if k != "busy"},
    ]
    digest = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:20]
    return path.parent / ".relay-state" / path.name / (name + "-" + digest + ".sqlite3")


def active(route, now):
    if not route.get("active_hours"):
        return True
    start, end = route["active_hours"].split("-")
    return start <= now < end if start < end else now >= start or now < end


def delay(src, route, quiet, failures, retry):
    base = seconds(src["interval"])
    if failures:
        return max(base, retry, min(3600, base * 2 ** min(8, failures)))
    return seconds(route.get("idle_interval", base)) if quiet else base


def operate(cmd, name, src, dest, route, db, a, stop, wake, shared):
    github = src["provider"] == "github"
    with ExitStack() as stack:
        if cmd != "status":
            stack.enter_context(_private_lock(db))
        if cmd == "status" and not db.exists():
            emit(
                route=name,
                busy=busy_mode(dest),
                ready=False,
                mode="digest" if route.get("digest") else "counts",
            )
            return
        state = stack.enter_context(StateStore(db))
        if cmd == "status":
            extra = {}
            if github and state.is_baselined("github"):
                snap = json.loads(
                    state.db.execute(
                        "SELECT snapshot FROM github_state WHERE id=1"
                    ).fetchone()[0]
                )
                extra = dict(
                    features=src.get("features", DEFAULT),
                    last_points=snap["cost"],
                    remaining=snap["remaining"],
                    last_poll=snap["time"],
                    pending_requests=len(snap["requests"]),
                )
            else:
                extra["conversations"] = state.db.execute(
                    "SELECT count(*) FROM conversations"
                ).fetchone()[0]
            emit(
                **extra,
                route=name,
                mode="digest" if route.get("digest") else "counts",
                busy=busy_mode(dest),
                ready=bool(
                    state.db.execute(
                        "SELECT 1 FROM meta WHERE baseline_complete=1"
                    ).fetchone()
                ),
                outbox=dict(
                    state.db.execute(
                        "SELECT status,count(*) FROM outbox GROUP BY status"
                    )
                ),
                uncertain=[e["event_id"] for e in state.uncertain_events()],
            )
            return
        if cmd == "resolve":
            resolve = (
                state.resolve_uncertain_as_delivered
                if a.delivered
                else state.resolve_uncertain_as_pending
            )
            if not resolve(a.event):
                raise ConfigError("No matching uncertain event.")
            emit(route=name, resolved=True)
            return
        if src["provider"] == "clickup":
            require_env(src.get("token_env", "CLICKUP_TOKEN"))
        if cmd == "run":
            for key in ("url_env", "token_env"):
                if key in dest:
                    require_env(dest[key])
        notifier = None if cmd == "baseline" else (shared or make_destination(dest))
        if not shared and hasattr(notifier, "close"):
            stack.callback(notifier.close)
        connection_stack = stack.enter_context(ExitStack())
        source = None
        failures = 0
        while not stop.is_set():
            if github and cmd == "run" and not a.once:
                # Re-read only editable options. Never silently switch account scope or recipients.
                fresh = read_config(Path(a.config).expanduser().absolute())
                updated = fresh["routes"].get(name)
                if not updated:
                    raise ConfigError("Route removed. Restart to reload routes.")
                updated_src = fresh["sources"][updated["source"]]
                if (
                    updated != route
                    or fresh["destinations"][updated["destination"]] != dest
                    or database(
                        Path(a.config).expanduser().absolute(), name, updated_src, dest
                    )
                    != db
                ):
                    raise ConfigError(
                        "Scope or destination changed. Check settings and restart."
                    )
                src.update(
                    features=updated_src.get("features", DEFAULT),
                    interval=updated_src["interval"],
                )
            if (
                cmd == "run"
                and not a.once
                and source is not None
                and not active(route, datetime.now().strftime("%H:%M"))
            ):
                stop.wait(15)
                continue
            try:
                if source is None:
                    digest = cmd == "run" and route.get("digest", False)
                    source = build_source(src, digest=digest)
                    if hasattr(source, "close"):
                        connection_stack.callback(source.close)
                    if cmd == "run" and not state.is_baselined(source.provider):
                        raise ConfigError(
                            "Run baseline first for this route and scope."
                        )
                    watcher = build_watcher(
                        source, notifier, state, max_message_pages=100, digest=digest
                    )
                if cmd == "baseline":
                    emit(route=name, **watcher.baseline())
                    return
                if not a.once and not active(route, datetime.now().strftime("%H:%M")):
                    continue
                stats = watcher.poll_once()
                if (
                    a.once
                    or failures
                    or any(v for k, v in stats.items() if k != "points")
                ):
                    emit(route=name, **stats)
                if a.once:
                    return
                failures = 0
                wait = delay(src, route, not stats["queued"], 0, 0)
            except (DeliveryUncertain, PendingReconciliation, CursorNotFound) as exc:
                if cmd != "run" or a.once:
                    raise
                # Only this conversation is blocked. Keep normal cadence and wake
                # handling for its peers. Provider throttles still take precedence.
                failures = 0
                wait = seconds(src["interval"])
                emit(route=name, error=type(exc).__name__, retry_seconds=wait)
            except ConfigError:
                raise
            except Exception as exc:
                if cmd != "run" or a.once:
                    raise
                if not isinstance(
                    exc, (WatcherError, DeliveryRejected, DeliveryUncertain)
                ) and not hasattr(exc, "retry_after"):
                    connection_stack.close()
                    source = None
                failures += 1
                wait = delay(
                    src, route, False, failures, getattr(exc, "retry_after", 0)
                )
                emit(route=name, error=type(exc).__name__, retry_seconds=wait)
                stop.wait(wait)
                wake.clear()
                continue
            if wake.wait(wait) and not stop.is_set():
                stop.wait(seconds(route.get("batch_window", "5s")))
                wake.clear()


class LockedDestination:
    """Use one app server and serialize delivery to the same thread across routes."""

    def __init__(self, target):
        self.target = target
        self.lock = threading.Lock()

    def notify_batch(self, alerts):
        with self.lock:
            self.target.notify_batch(alerts)


def preferences(path, a):
    with _private_lock(path):
        original = path.read_bytes()
        cfg = read_config(path)
        matches = {
            n: r
            for n, r in cfg["routes"].items()
            if (not a.route or n == a.route)
            and cfg["sources"][r["source"]]["provider"] == "github"
        }
        if not matches:
            raise ConfigError("No matching GitHub route.")
        if a.command == "settings":
            for n, r in matches.items():
                src = cfg["sources"][r["source"]]
                emit(
                    route=n,
                    interval=src["interval"],
                    features=src.get("features", DEFAULT),
                )
            return 0
        if len(matches) != 1:
            raise ConfigError("Choose one GitHub route with --route.")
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
            route=name, features=src.get("features", DEFAULT), interval=src["interval"]
        )
        return 0


def execute(a):
    path = Path(a.config).expanduser().absolute()
    if a.command == "discover" and a.source == "github":
        emit(features=sorted(FEATURES), defaults=DEFAULT, interval="5m")
        return 0
    if a.command == "discover":
        cfg = {
            "provider": a.source,
            "mcp_server": a.mcp_server,
            "mcp_command": a.mcp_command or [],
            "token_env": a.token_env,
        }
        if a.source == "clickup":
            require_env(a.token_env)
        if a.source == "codex":
            emit(chats=[n for n, _ in codex_threads()])
        elif a.source == "clickup" and not a.workspace:
            emit(workspaces=[c.label for c in discover_workspaces(cfg)])
        elif a.source == "clickup":
            cfg["workspace"] = select(
                options(discover_workspaces(cfg)), a.workspace, "workspace"
            )[1]
            channels = discover(cfg)
            if a.channel:
                cfg["channels"] = pick(channels, a.channel, "channel")
                emit(threads=[c.label for c in discover_threads(cfg)])
            else:
                emit(channels=[c.label for c in channels])
        else:
            items = discover(cfg)
            emit(
                spaces=[c.label for c in items if c.kind == "SPACE"],
                dms=sum(c.kind == "DIRECT_MESSAGE" for c in items),
            )
        return 0
    if a.command == "setup":
        with _private_lock(path):
            setup(path, a)
        return 0
    if a.command in ("settings", "enable", "disable", "interval"):
        return preferences(path, a)
    cfg = read_config(path)
    routes = cfg["routes"]
    if a.route:
        if a.route not in routes:
            raise ConfigError("Unknown route.")
        routes = {a.route: routes[a.route]}
    if a.command == "check":
        emit(valid=True, routes=list(routes))
        return 0
    continuous = a.command == "run" and not a.once
    jobs = {}
    for name, r in routes.items():
        src, dest = cfg["sources"][r["source"]], cfg["destinations"][r["destination"]]
        if a.command == "run" and a.once and dest["provider"] == "codex":
            raise ConfigError(
                "Use continuous run for Codex to keep its app server alive."
            )
        jobs[name] = (src, dest, r, database(path, name, src, dest))
    stop = threading.Event()
    events = {name: threading.Event() for name in routes}
    failed = threading.Event()
    shared = {}
    if continuous:
        for _, dest, _, _ in jobs.values():
            if dest["provider"] == "codex":
                key = (dest["thread_id"], busy_mode(dest))
                if key not in shared:
                    shared[key] = LockedDestination(make_destination(dest))

    def shutdown(*_):
        stop.set()
        for event in events.values():
            event.set()

    def worker(name):
        try:
            operate(
                a.command,
                name,
                *jobs[name],
                a,
                stop,
                events[name],
                shared.get((jobs[name][1].get("thread_id"), busy_mode(jobs[name][1])))
                if jobs[name][1]["provider"] == "codex"
                else None,
            )
        except Exception as exc:
            emit(
                route=name,
                error=str(exc) if isinstance(exc, ConfigError) else type(exc).__name__,
            )
            failed.set()

    if not continuous:
        for name in jobs:
            worker(name)
    else:
        server = listener(cfg.get("listen_port", 8787), routes, events)
        handlers = {
            s: signal.signal(s, shutdown) for s in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            threads = [threading.Thread(target=worker, args=(name,)) for name in jobs]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            shutdown()
            if server:
                server.shutdown()
                server.server_close()
            for sink in shared.values():
                sink.target.close()
            for s, h in handlers.items():
                signal.signal(s, h)
    return int(failed.is_set())


def connection(p):
    p.add_argument("--workspace")
    p.add_argument("--channel", action="append")
    p.add_argument("--mcp-server", default="gchat")
    p.add_argument(
        "--mcp-command", type=json.loads, help="Trusted stdio argument vector as JSON"
    )
    p.add_argument("--token-env", default="CLICKUP_TOKEN")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pulsar-relay")
    parser.add_argument("--config", default="relay.json")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("discover", help="List names without sending alerts")
    d.add_argument("source", choices=["codex", "gchat", "clickup", "github"])
    connection(d)
    p = sub.add_parser(
        "setup", help="Resolve readable names and save a private configuration"
    )
    connection(p)
    p.add_argument("--source", choices=["gchat", "clickup", "github"], required=True)
    for opt in ("org", "repo", "pr", "team"):
        p.add_argument("--" + opt, action="append")
    p.add_argument("--event", choices=sorted(FEATURES), action="append")
    p.add_argument("--space", action="append")
    p.add_argument("--dms", action="store_true")
    p.add_argument("--thread", action="append")
    p.add_argument(
        "--destination",
        choices=["codex", "desktop", "cursor", "claude_code", "webhook"],
        required=True,
    )
    p.add_argument("--target")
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
            subcmd.add_argument("provider", choices=["github"])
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
