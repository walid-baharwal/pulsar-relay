"""Bind each source to a reader and the loop suited to its event model."""

from contextlib import closing

from .core import Conversation, Watcher
from .core import SourceRateLimit as SourceRateLimit
from .providers.clickup import ClickUpSource as ClickUpSource, build_clickup
from .providers.clickup import discover_threads as discover_threads
from .providers.clickup import discover_workspaces as discover_workspaces
from .providers.gchat import GChatMcpSource as GChatMcpSource
from .providers.gchat import build_google
from .providers.github import GitHubSource, GitHubWatcher

# Chat feeds have ordered cursors. PRs use snapshots and the same delivery loop.
PROVIDERS = {
    "gchat": (build_google, Watcher),
    "google_chat": (build_google, Watcher),
    "clickup": (build_clickup, Watcher),
    "github": (GitHubSource, GitHubWatcher),
}


def build_watcher(source, notifier, state, **options):
    _, watcher = PROVIDERS[source.provider]
    return watcher(source, notifier, state, **options)


def build_source(config: dict, *, digest=False):
    for name in ("include_dms", "ignore_own", "mentions_only"):
        if name in config and not isinstance(config[name], bool):
            raise ValueError(f"{name} must be a boolean")
    for name in (
        "spaces",
        "internal_space_names",
        "include_space_ids",
        "channels",
        "threads",
        "mcp_command",
    ):
        values = config.get(name, [])
        if not isinstance(values, list) or not all(
            isinstance(x, str) and x for x in values
        ):
            raise ValueError(f"{name} must be a list of nonempty strings")
    try:
        factory, _ = PROVIDERS[config["provider"]]
    except KeyError:
        raise ValueError("Unknown provider") from None
    return factory(config, digest=digest)


def discover(config: dict) -> list[Conversation]:
    with closing(build_source(config)) as source:
        return source.discover()
