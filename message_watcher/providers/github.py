"""GitHub PR monitoring. Durable snapshots contain only IDs, times and states."""

from collections import defaultdict
import hashlib
import json
import re
import time

from ..config import ConfigError
from ..core import Alert, DeliveryLoop, Message, PendingReconciliation
from .github_api import (
    GitHubAPI,
    GitHubError,
    IncompleteResults,
    REQUESTS,
    REVIEWS,
    ACTIVITY,
    STATUS,
    COMMENT_FIELDS,
    REVIEW_FIELDS,
    plan,
    request_selection,
    timestamp,
)

FEATURES = REQUESTS | ACTIVITY | STATUS | {"team_review_requested", "mentions"}
DEFAULT = sorted(REQUESTS)


def validate_source(cfg):
    if set(cfg) - {
        "features",
        "provider",
        "organizations",
        "repositories",
        "pull_requests",
        "teams",
        "interval",
    }:
        raise ConfigError(
            "Unknown GitHub option. Use features and local gh authentication."
        )
    features = cfg.get("features", DEFAULT)
    if not isinstance(features, list) or not all(
        isinstance(f, str) and f in FEATURES for f in features
    ):
        raise ConfigError("Invalid GitHub events. See discover github.")
    if "team_review_requested" in features and not cfg.get("teams"):
        raise ConfigError("Specify at least one --team ORG/SLUG.")
    if (
        sum(
            bool(cfg.get(k)) for k in ("organizations", "repositories", "pull_requests")
        )
        > 1
    ):
        raise ConfigError(
            "Select organizations, repositories or PRs, not multiple scope types."
        )
    name = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"
    for key, pattern in (
        ("organizations", name),
        ("teams", name + "/" + name),
        ("repositories", name + "/" + name),
        ("pull_requests", name + "/" + name + "#[1-9][0-9]*"),
    ):
        values = cfg.get(key, [])
        if not isinstance(values, list) or not all(
            isinstance(v, str) and re.fullmatch(pattern, v) for v in values
        ):
            raise ConfigError(f"Invalid GitHub {key}.")


def author(node):
    return (node.get("author") or node.get("actor") or {}).get("login") or "GitHub"


def token(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class GitHubSource:
    provider = "github"

    def __init__(self, config, *, digest=False):
        validate_source(config)
        self.config = config
        self.api = GitHubAPI()
        self.digest = digest

    def request(self, alias, pr):
        team = alias != "direct"
        who = self.config["teams"][int(alias[4:])] if team else self.api.login
        matches = []
        for item in self.api.history(
            pr,
            "PullRequest",
            "timelineItems",
            request_selection(),
            "itemTypes:[REVIEW_REQUESTED_EVENT]",
        ):
            target = item.get("requestedReviewer") or {}
            if (
                target.get("combinedSlug" if team else "login", "").lower()
                == who.lower()
            ):
                matches.append(item)
                if team or len(matches) == 2:
                    break
        if not matches:
            raise IncompleteResults()
        kind = (
            "team_review_requested"
            if team
            else ("review_requested_again" if len(matches) > 1 else "review_requested")
        )
        return kind, matches[0], who

    def activity(self, pr, features, since, mentions, inline):
        text = " body" if self.digest or mentions else ""
        comments = "comments" in features or mentions
        if mentions:
            yield "mentions", pr, pr["createdAt"]
        if comments:
            for c in self.api.history(
                pr, "PullRequest", "comments", COMMENT_FIELDS + text, since=since
            ):
                yield "comments", c, c["createdAt"]
        if comments or features & REVIEWS:
            fields = REVIEW_FIELDS + (text if features & REVIEWS or mentions else "")
            for review in self.api.history(pr, "PullRequest", "reviews", fields):
                date = review["submittedAt"]
                if not date:
                    continue
                if timestamp(date) < since:
                    break
                kind = {
                    "APPROVED": "approvals",
                    "CHANGES_REQUESTED": "changes_requested",
                    "COMMENTED": "review_received",
                }.get(review["state"])
                if kind:
                    yield kind, review, date
                if comments and not review["viewerDidAuthor"]:
                    inline[review["id"]] = (pr, date)
        if not mentions and features & {"merged", "closed"}:
            if pr["state"] == "MERGED":
                yield "merged", pr, pr["mergedAt"]
            elif pr["state"] == "CLOSED":
                yield "closed", pr, pr["closedAt"]

    def snapshot(self, previous, now):
        features = set(self.config.get("features", DEFAULT))
        enabled = features & set(previous.get("enabled", []))
        # New categories start silently. Do not backfill a long disabled interval.
        since = (previous["time"] if enabled & (ACTIVITY | {"mentions"}) else now) - 300
        old = previous.get("states", {})
        states = {}
        requests = []
        recent = {k: v for k, v in previous.get("recent", {}).items() if v >= since}
        changes = defaultdict(dict)
        inline = {}
        authored = set()
        fetched = {k: v for k, v in previous.get("inline", {}).items() if v >= since}
        starts = {
            feature: previous.get("starts", {}).get(feature, now)
            for feature in features
        }
        repos = {v.lower() for v in self.config.get("repositories", [])}
        orgs = {v.lower() for v in self.config.get("organizations", [])}
        only = {item.lower() for item in self.config.get("pull_requests", [])}
        jobs = plan(self.config, features, since, self.digest)
        self.api.cost = 0
        self.api.login = previous.get("login")

        def record(pr, kind, item, stamp):
            if not stamp or kind not in features or timestamp(stamp) < starts[kind]:
                return
            if item.get("viewerDidAuthor") and kind not in ("closed", "merged"):
                return
            event = token(item["id"], stamp)
            if event not in previous.get("recent", {}) and kind in enabled:
                detail = kind.replace("_", " ")
                body = item.get("body") or ""
                if self.digest and body and kind not in ("closed", "merged"):
                    detail += " · " + body[:800] + ("…" if len(body) > 800 else "")
                if item.get("url") and item["url"] != pr["url"]:
                    detail += " · " + item["url"]
                sender = "GitHub" if kind in ("closed", "merged") else author(item)
                changes[pr["url"]].setdefault(
                    event,
                    Message(event, sender=sender, text=detail + " · " + pr["title"]),
                )
            recent[event] = timestamp(stamp)

        def mentioned(item):
            return re.search(
                r"(?<![\w@])@" + re.escape(self.api.login) + r"(?![\w-])",
                item.get("body") or "",
                re.I,
            )

        for alias, pr in self.api.search(jobs):
            url = pr["url"]
            resource = (
                url.removeprefix("https://github.com/").replace("/pull/", "#").lower()
            )
            if (
                not url.startswith("https://github.com/")
                or (repos and resource.split("#")[0] not in repos)
                or (orgs and resource.split("/")[0] not in orgs)
            ):
                raise IncompleteResults()
            if only and resource not in only:
                continue
            key = pr["id"]

            def add(kind, event, actor, description):
                if kind in enabled:
                    changes[url][event] = Message(
                        event, sender=actor, text=description + " · " + pr["title"]
                    )

            if alias == "direct" or alias.startswith("team"):
                kind, item, target = self.request(alias, pr)
                event = item["id"]
                if event not in previous.get("requests", []):
                    add(
                        kind,
                        event,
                        author(item),
                        kind.replace("_", " ") + " · " + target,
                    )
                requests.append(event)
            elif alias == "checks":
                if "merge_conflicts" in features:
                    k = key + ":merge"
                    status = pr["mergeable"]
                    states[k] = old.get(k) if status == "UNKNOWN" else status
                    if status == "CONFLICTING" and old.get(k) != "CONFLICTING":
                        add(
                            "merge_conflicts", token(k, now), "GitHub", "Merge conflict"
                        )
                if features & {"ci_failure", "ci_success"}:
                    k = key + ":ci"
                    status = (pr.get("statusCheckRollup") or {}).get("state")
                    states[k] = [pr["headRefOid"], status] if status else old.get(k)
                    if status in ("SUCCESS", "FAILURE", "ERROR") and states[
                        k
                    ] != old.get(k):
                        kind = "ci_success" if status == "SUCCESS" else "ci_failure"
                        add(
                            kind,
                            token(k, now),
                            "GitHub",
                            f"CI {status.lower()} at {pr['headRefOid'][:8]}",
                        )
            else:
                mentions = alias == "mentions"
                if not mentions:
                    authored.add(key)
                for kind, item, stamp in self.activity(
                    pr, features, since, mentions, inline
                ):
                    if not mentions:
                        record(pr, kind, item, stamp)
                    elif mentioned(item):
                        record(pr, "mentions", item, stamp)
        ids = [
            k
            for k, (pr, date) in inline.items()
            if k not in fetched
            and any(
                f in enabled and timestamp(date) >= starts[f]
                for f in ("comments", "mentions")
            )
        ]
        for review_id, item in self.api.inline(
            ids, self.digest or "mentions" in features
        ):
            pr, date = inline[review_id]
            # Inline comments may have been drafted days before the review was submitted.
            if "comments" in features and pr["id"] in authored:
                record(pr, "comments", item, date)
            if "mentions" in features and mentioned(item):
                record(pr, "mentions", item, date)
        fetched.update({k: timestamp(inline[k][1]) for k in ids})
        return dict(
            login=self.api.login,
            time=now,
            starts=starts,
            inline=fetched,
            remaining=self.api.remaining,
            cost=self.api.cost,
            enabled=sorted(features),
            states=states,
            requests=requests,
            recent=recent,
        ), changes


class GitHubWatcher(DeliveryLoop):
    """Commit a full poll and each PR's outgoing event together, then deliver."""

    def _tick(self, baseline):
        stats = self.last_stats = dict(
            baselined=0, queued=0, delivered=0, uncertain=0, filtered=0
        )
        db = self.state.db
        db.execute(
            "CREATE TABLE IF NOT EXISTS github_state (id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL)"
        )
        row = db.execute("SELECT snapshot FROM github_state WHERE id=1").fetchone()
        if row and baseline:
            return stats
        prev = json.loads(row[0]) if row else {}
        if not row and not baseline:
            raise GitHubError("Missing snapshot")
        if (
            row
            and not prev["enabled"]
            and not self.source.config.get("features", DEFAULT)
        ):
            return stats
        snapshot, changes = self.source.snapshot(prev, time.time())
        bodies = {}
        with db:
            for url, events in changes.items():
                ids = tuple(sorted(events))
                event = token("github", url, ids)
                alert = Alert(event, "github", url, url, ids)
                if self.state.insert_alert(alert, Message(event)):
                    stats["queued"] += 1
                    if self.digest:
                        bodies[event] = tuple(events.values())
            db.execute(
                "INSERT OR REPLACE INTO github_state VALUES(1,?)",
                (json.dumps(snapshot),),
            )
            db.execute("INSERT OR IGNORE INTO meta VALUES('github',1)")
        self._bodies.update(bodies)
        stats["baselined"] = int(not row)
        stats["points"] = self.source.api.cost
        if not baseline and snapshot["enabled"]:
            errors = []
            self._flush_outbox(stats, errors)
            if errors:
                raise errors[0]
            stats["uncertain"] = len(self.state.uncertain_events())
            if stats["uncertain"]:
                raise PendingReconciliation()
        return stats

    def baseline(self):
        return self._tick(True)

    def poll_once(self):
        return self._tick(False)
