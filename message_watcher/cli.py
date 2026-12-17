from __future__ import annotations

import argparse
import fcntl
import json
import signal
import sys
import time
from pathlib import Path

from .adapters import CodexAppServerNotifier, GChatMcpSource
from .core import Watcher, WatcherError
from .state import StateStore


def _private_lock(path: Path):
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = lock_path.open("a+")
    lock_path.chmod(0o600)
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise RuntimeError("Another watcher process holds the state lock") from None
    return lock


def _load_config(path: Path) -> dict:
    config = json.loads(path.read_text())
    if not config.get("supervisor_thread_id"):
        raise ValueError("config must set supervisor_thread_id")
    config.setdefault("internal_space_names", [])
    config.setdefault("include_space_ids", [])
    config.setdefault("poll_seconds", 30)
    config.setdefault("max_conversation_pages", 100)
    config.setdefault("max_message_pages", 100)
    config.setdefault("state_path", "./state/watcher.sqlite3")
    if config["poll_seconds"] < 1:
        raise ValueError("poll_seconds must be positive")
    return config


def run(config_path: Path, *, once: bool = False) -> int:
    config = _load_config(config_path)
    state_path = (config_path.parent / config["state_path"]).resolve()
    lock = _private_lock(state_path)
    state = StateStore(state_path)
    source = None
    notifier = None
    stop = False
    consecutive_failures = 0

    def request_stop(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        source = GChatMcpSource(
            internal_space_names=config["internal_space_names"],
            include_space_ids=config["include_space_ids"],
            max_conversation_pages=config["max_conversation_pages"],
        )
        notifier = CodexAppServerNotifier(config["supervisor_thread_id"])
        watcher = Watcher(source, notifier, state, max_message_pages=config["max_message_pages"])
        while not stop:
            try:
                result = watcher.poll_once()
                print(json.dumps(result, sort_keys=True), flush=True)
                consecutive_failures = 0
            except WatcherError as exc:
                print(f"watcher stopped safely: {exc}", file=sys.stderr, flush=True)
                return 2
            except Exception as exc:
                # Adapter exceptions are deliberately reduced to type names; never log message content.
                print(f"poll failed ({type(exc).__name__}); cursors were not advanced", file=sys.stderr, flush=True)
                consecutive_failures += 1
                if once:
                    return 1
            if once:
                return 0
            delay = min(config["poll_seconds"] * (2 ** min(consecutive_failures, 4)), 300)
            deadline = time.monotonic() + delay
            while not stop and time.monotonic() < deadline:
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        return 0
    finally:
        if source is not None:
            source.close()
        if notifier is not None:
            notifier.close()
        state.close()
        lock.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Foreground local Google Chat message watcher")
    parser.add_argument("--config", type=Path, default=Path("watcher.json"))
    parser.add_argument("--once", action="store_true", help="baseline or poll once, then exit")
    parser.add_argument("--show-uncertain", action="store_true", help="list ambiguous outbox event IDs for manual verification")
    parser.add_argument("--resolve-uncertain", metavar="EVENT_ID", help="mark a manually verified notification delivered")
    parser.add_argument("--retry-uncertain", metavar="EVENT_ID", help="retry only after verifying the notice is absent")
    args = parser.parse_args()
    config = _load_config(args.config)
    state_path = (args.config.parent / config["state_path"]).resolve()
    if args.resolve_uncertain or args.retry_uncertain or args.show_uncertain:
        lock = _private_lock(state_path)
        try:
            with StateStore(state_path) as state:
                if args.show_uncertain:
                    print(json.dumps(state.uncertain_events(), sort_keys=True))
                    return 0
                if args.retry_uncertain:
                    if state.resolve_uncertain_as_pending(args.retry_uncertain):
                        print("uncertain notification returned to pending")
                        return 0
                    print("uncertain event not found", file=sys.stderr)
                    return 1
                assert args.resolve_uncertain
                if state.resolve_uncertain_as_delivered(args.resolve_uncertain):
                    print("uncertain notification resolved")
                    return 0
        finally:
            lock.close()
        print("uncertain event not found", file=sys.stderr)
        return 1
    try:
        return run(args.config, once=args.once)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"watcher could not start ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
