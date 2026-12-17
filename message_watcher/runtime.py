"""Run configured routes, coordinate shared destinations and manage polling."""

import hashlib
import json
import os
import signal
import threading
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from .cli import _private_lock
from .config import ConfigError, busy_mode, read_config, seconds
from .core import (
    CursorNotFound,
    DeliveryRejected,
    DeliveryUncertain,
    PendingReconciliation,
    WatcherError,
)
from .destinations import AgentNotices, make_destination
from .providers.clickup import uses_mcp
from .providers.github import DEFAULT
from .sources import (
    build_source,
    build_watcher,
)
from .state import StateStore
from .wake import listener


def emit(**fields):
    print(json.dumps(fields, separators=(",", ":")), flush=True)


def require_env(key):
    if not os.environ.get(key):
        raise ConfigError(
            f"Missing environment variable {key}. Set it privately before connecting."
        )


def database(path, name, src, dest):
    scope = [
        {
            k: v
            for k, v in src.items()
            if k != "interval" and not (src["provider"] == "github" and k == "features")
        },
        {k: v for k, v in dest.items() if k not in ("busy", "notice_format")},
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
        if src["provider"] == "clickup" and not uses_mcp(src):
            require_env(src.get("token_env", "CLICKUP_TOKEN"))
        if cmd == "run":
            for key in ("url_env", "token_env"):
                if key in dest:
                    require_env(dest[key])
        notifier = None if cmd == "baseline" else (shared or make_destination(dest))
        if not shared and hasattr(notifier, "close"):
            stack.callback(notifier.close)
        if notifier is not None and "handling" in route:
            notifier = AgentNotices(notifier, route["handling"])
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

    def notify_batch(self, alerts, **options):
        with self.lock:
            self.target.notify_batch(alerts, **options)


def _codex_key(dest):
    return dest["thread_id"], busy_mode(dest), dest.get("notice_format", "compact")


def run_routes(a, path):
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
                key = _codex_key(dest)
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
                shared.get(_codex_key(jobs[name][1]))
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
