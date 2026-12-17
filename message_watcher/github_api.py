"""Read-only GitHub GraphQL transport and paginated, feature-selected queries."""

from datetime import datetime, timezone
import json
import math
import subprocess
import time


class GitHubError(RuntimeError):
    """Do not expose private response bodies or CLI diagnostics in logs."""


class IncompleteResults(GitHubError):
    pass


class GitHubThrottle(GitHubError):
    def __init__(self, seconds):
        self.retry_after = max(60, math.ceil(seconds))


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def graphql(document):
    # Keep tokens, private scopes and pagination cursors off the command line.
    proc = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "graphql", "--input", "-"],
        input=json.dumps({"query": document}),
        capture_output=True,
        text=True,
        timeout=45,
    )
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = {}
    if proc.returncode or result.get("errors") or not result.get("data"):
        error = (proc.stderr + str(result.get("errors", ""))).lower()
        if "rate limit" in error or "rate_limit" in error:
            raise GitHubThrottle(300)
        raise GitHubError("Check gh authentication, scope and GraphQL availability")
    return result["data"]


REQUESTS = {"review_requested", "review_requested_again"}
REVIEWS = {"approvals", "changes_requested", "review_received"}
ACTIVITY = REVIEWS | {"comments", "merged", "closed"}
STATUS = {"ci_failure", "ci_success", "merge_conflicts"}
BASE = "id url title"
AUTHOR = "author{login} viewerDidAuthor"
PAGE = "pageInfo{hasPreviousPage startCursor}"
REVIEW_FIELDS = f"id state submittedAt url {AUTHOR}"
COMMENT_FIELDS = f"id createdAt url {AUTHOR}"


def connection(field, fields, before=None, extra=""):
    cursor = "before:" + json.dumps(before) if before else ""
    return f"{field}(last:20 {cursor} {extra}){{{PAGE} nodes{{{fields}}}}}"


class GitHubAPI:
    def __init__(self):
        self.cost = 0
        self.remaining = None
        self.reset = 0
        self.login = None

    def read(self, fields):
        if (
            self.remaining is not None
            and self.remaining <= 5
            and self.reset > time.time()
        ):
            raise GitHubThrottle(self.reset - time.time())
        data = graphql(
            "query{viewer{login} rateLimit{cost remaining resetAt} " + fields + "}"
        )
        limit = data["rateLimit"]
        self.cost += limit["cost"]
        self.remaining = limit["remaining"]
        self.reset = timestamp(limit["resetAt"])
        login = data["viewer"]["login"]
        if self.login and self.login != login:
            raise GitHubError("GitHub account changed")
        self.login = login
        return data

    def history(self, node, kind, field, fields, extra="", since=None):
        """Newest first. Stop at the watermark or fetch older pages on demand."""
        page = node[field]
        seen = set()
        while True:
            for item in reversed(page["nodes"]):
                if not item:
                    raise IncompleteResults()
                stamp = item.get("createdAt") or item.get("submittedAt")
                if (
                    since is not None
                    and stamp
                    and timestamp(stamp) < since
                    and field == "comments"
                ):
                    return
                yield item
            info = page["pageInfo"]
            if not info["hasPreviousPage"]:
                return
            cursor = info["startCursor"]
            if not cursor or cursor in seen or len(seen) >= 100:
                raise IncompleteResults()
            seen.add(cursor)
            selection = connection(field, fields, cursor, extra)
            target = self.read(
                f"node(id:{json.dumps(node['id'])}){{...on {kind}{{{selection}}}}}"
            )["node"]
            if not target:
                raise IncompleteResults()
            page = target[field]

    def inline(self, ids, body):
        fields = COMMENT_FIELDS + (" body" if body else "")
        for i in range(0, len(ids), 50):
            chunk = ids[i : i + 50]
            comments = connection("comments", fields)
            nodes = self.read(
                "nodes(ids:"
                + json.dumps(chunk)
                + "){...on PullRequestReview{id "
                + comments
                + "}}"
            )["nodes"]
            if not nodes or {node["id"] for node in nodes if node} != set(chunk):
                raise IncompleteResults()
            for node in nodes:
                for item in self.history(node, "PullRequestReview", "comments", fields):
                    yield node["id"], item

    def search(self, plans):
        """Batch independent search connections and request only outstanding pages."""
        pending = dict.fromkeys(plans)
        seen = {alias: set() for alias in plans}
        totals = {}
        while pending:
            chunks = []
            for alias, cursor in pending.items():
                query, fields = plans[alias]
                chunks.append(
                    f"{alias}:search(type:ISSUE first:50 after:{json.dumps(cursor)} query:{json.dumps(query)})"
                    "{issueCount pageInfo{hasNextPage endCursor} nodes{...on PullRequest{"
                    + BASE
                    + " "
                    + fields
                    + "}}}"
                )
            data = self.read(" ".join(chunks))
            for alias in list(pending):
                result = data[alias]
                count = result["issueCount"]
                if count > 1000 or totals.setdefault(alias, count) != count:
                    raise IncompleteResults()
                for node in result["nodes"]:
                    if not node or node["id"] in seen[alias]:
                        raise IncompleteResults()
                    seen[alias].add(node["id"])
                    yield alias, node
                info = result["pageInfo"]
                if info["hasNextPage"]:
                    cursor = info["endCursor"]
                    if not result["nodes"] or not cursor or cursor == pending[alias]:
                        raise IncompleteResults()
                    pending[alias] = cursor
                else:
                    if len(seen[alias]) != count:
                        raise IncompleteResults()
                    del pending[alias]


def request_selection():
    return "...on ReviewRequestedEvent{id createdAt actor{login} requestedReviewer{...on User{login} ...on Team{combinedSlug}}}"


def activity_fields(features, digest, mention=False):
    fields = []
    text = " body" if digest or mention else ""
    if mention:
        fields.append(f"createdAt body {AUTHOR}")
    if "comments" in features or mention:
        fields.append(connection("comments", COMMENT_FIELDS + text))
    if features & (REVIEWS | {"comments"}) or mention:
        details = REVIEW_FIELDS + (text if features & REVIEWS or mention else "")
        fields.append(connection("reviews", details))
    if features & {"closed", "merged"}:
        fields.append("state closedAt mergedAt")
    return " ".join(fields)


def plan(config, features, since, digest):
    scope = " ".join(
        [f"org:{v}" for v in config.get("organizations", [])]
        + [f"repo:{v}" for v in config.get("repositories", [])]
    )
    if config.get("pull_requests"):
        scope = " ".join(
            "repo:" + v
            for v in sorted({p.split("#")[0] for p in config["pull_requests"]})
        )
    prefix = f"is:pr {scope} "
    jobs = {}
    if features & REQUESTS or "team_review_requested" in features:
        events = connection(
            "timelineItems",
            request_selection(),
            extra="itemTypes:[REVIEW_REQUESTED_EVENT]",
        )
        if features & REQUESTS:
            jobs["direct"] = (prefix + "is:open user-review-requested:@me", events)
        if "team_review_requested" in features:
            for i, team in enumerate(config["teams"]):
                jobs[f"team{i}"] = (
                    prefix + "is:open team-review-requested:" + team,
                    events,
                )
    if features & STATUS:
        fields = []
        if "merge_conflicts" in features:
            fields.append("mergeable")
        if features & {"ci_failure", "ci_success"}:
            fields.append("headRefOid statusCheckRollup{state}")
        jobs["checks"] = (prefix + "is:open author:@me", " ".join(fields))
    updated = " updated:>=" + iso(since)
    if features & ACTIVITY:
        jobs["activity"] = (
            prefix + "author:@me" + updated,
            activity_fields(features, digest),
        )
    if "mentions" in features:
        jobs["mentions"] = (
            prefix + "mentions:@me" + updated,
            activity_fields(set(), digest, True),
        )
    return jobs
