"""No live GitHub, auth or agent required."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from message_watcher.providers.github_api import (
    GitHubAPI,
    GitHubError,
    GitHubThrottle,
    IncompleteResults,
    iso,
    plan,
    graphql,
)
from message_watcher.providers.github import GitHubSource, GitHubWatcher
from message_watcher.state import StateStore
from message_watcher.relay import main
from message_watcher.runtime import operate, database
from message_watcher.core import DeliveryUncertain, PendingReconciliation
from message_watcher.config import read_config

NOW = 1800000000


def history(*nodes, more=False):
    return dict(
        nodes=list(nodes), pageInfo=dict(hasPreviousPage=more, startCursor="prev")
    )


def page(*nodes, more=False):
    return dict(
        nodes=list(nodes),
        issueCount=len(nodes) + int(more),
        pageInfo=dict(hasNextPage=more, endCursor="next"),
    )


def pr(**fields):
    return dict(
        id="pr1",
        url="https://github.com/studio/app/pull/42",
        title="Private title",
        **fields,
    )


def request(key, login="me"):
    return dict(
        id=key,
        actor=dict(login="dev"),
        createdAt=iso(NOW),
        requestedReviewer=dict(login=login),
    )


def result(**fields):
    return (
        dict(
            viewer=dict(login="me"),
            rateLimit=dict(cost=1, remaining=3000, resetAt=iso(NOW + 3600)),
        )
        | fields
    )


class GitHubTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name) / "relay.json"
        self.state = StateStore(self.path.parent / "db")
        self.addCleanup(self.state.close)
        self.cfg = dict(
            provider="github",
            interval="5m",
            features=["review_requested", "review_requested_again"],
        )
        self.source = GitHubSource(self.cfg, digest=True)
        self.dest = Mock()
        self.w = GitHubWatcher(self.source, self.dest, self.state, digest=True)
        self.api = self.enterContext(patch("message_watcher.providers.github_api.graphql"))
        self.clock = self.enterContext(
            patch("message_watcher.providers.github.time.time", return_value=NOW)
        )

    def tick(self, **data):
        self.api.return_value = result(**data)
        self.clock.return_value += 60
        return self.w.poll_once()

    def query(self):
        return self.api.call_args.args[0]

    def test_requests_change_even_without_intervening_poll(self):
        one = pr(timelineItems=history(request("a")))
        self.api.return_value = result(direct=page(one))
        self.w.baseline()
        self.assertNotIn("statusCheckRollup", self.query())
        self.assertNotIn("comments(", self.query())
        self.tick(direct=page(one))
        self.dest.notify_batch.assert_not_called()
        two = pr(
            timelineItems=history(request("a"), request("b"), request("c", "other"))
        )
        self.assertEqual(self.tick(direct=page(two))["delivered"], 1)
        alert = self.dest.notify_batch.call_args.args[0][0]
        self.assertEqual(alert.new_message_ids, ("b",))
        self.assertIn("again", alert.digest[0].text)
        self.tick(direct=page(two))
        self.tick(direct=page())
        self.tick(direct=page(pr(timelineItems=history(request("x")))))
        self.assertEqual(self.dest.notify_batch.call_count, 2)

    def test_only_rerequests_and_extra_history(self):
        self.cfg["features"] = ["review_requested_again"]
        self.api.return_value = result(direct=page())
        self.w.baseline()
        self.tick(direct=page(pr(timelineItems=history(request("x")))))
        self.dest.notify_batch.assert_not_called()
        self.api.side_effect = [
            result(direct=page(pr(timelineItems=history(request("y"), more=True)))),
            result(node=dict(timelineItems=history(request("x")))),
        ]
        self.assertEqual(self.w.poll_once()["delivered"], 1)

    def test_team_and_pr_filter(self):
        self.cfg.update(
            features=["team_review_requested"],
            teams=["studio/web"],
            pull_requests=["studio/app#42"],
        )
        self.api.return_value = result(team0=page())
        self.w.baseline()
        self.assertIn("team-review-requested:studio/web", self.query())
        self.assertNotIn("user-review-requested", self.query())
        item = request("z")
        item["requestedReviewer"] = {"combinedSlug": "studio/web"}
        self.tick(team0=page(dict(pr(), url="https://github.com/studio/app/pull/43")))
        self.assertEqual(
            self.tick(team0=page(pr(timelineItems=history(item))))["delivered"], 1
        )

    def test_query_fields(self):
        for feature, required, excluded in [
            ("closed", "closedAt", "statusCheckRollup"),
            ("ci_failure", "statusCheckRollup", "mergeable"),
            ("merge_conflicts", "mergeable", "statusCheckRollup"),
            ("approvals", "reviews(", "comments("),
            ("mentions", "mentions:@me", "statusCheckRollup"),
        ]:
            q = str(plan({}, {feature}, NOW, False))
            self.assertIn(required, q)
            self.assertNotIn(excluded, q)
        self.assertEqual(plan({}, set(), NOW, True), {})

    def test_unknown_merge_and_ci(self):
        self.cfg.update(features=["merge_conflicts", "ci_failure"])

        def check(status, ci, head="a"):
            return page(
                pr(mergeable=status, statusCheckRollup=dict(state=ci), headRefOid=head)
            )

        self.api.return_value = result(checks=check("MERGEABLE", "PENDING"))
        self.w.baseline()
        self.tick(checks=check("UNKNOWN", "SUCCESS"))
        self.dest.notify_batch.assert_not_called()
        self.tick(checks=check("CONFLICTING", "FAILURE"))
        self.assertEqual(len(self.dest.notify_batch.call_args.args[0][0].digest), 2)
        self.tick(checks=check("UNKNOWN", "FAILURE"))
        self.tick(checks=check("CONFLICTING", "FAILURE"))
        self.dest.notify_batch.assert_called_once()
        self.tick(checks=check("MERGEABLE", "FAILURE", "b"))
        self.assertEqual(self.dest.notify_batch.call_count, 2)

    def test_reviews_inline_dedup_privacy_and_mentions(self):
        self.cfg.update(
            features=[
                "approvals",
                "changes_requested",
                "review_received",
                "comments",
                "mentions",
                "merged",
                "closed",
            ]
        )
        self.api.return_value = result(activity=page(), mentions=page())
        self.w.baseline()

        def msg(key):
            return dict(
                id=key,
                author=dict(login="Jo"),
                viewerDidAuthor=False,
                body="secret @me",
                createdAt=iso(NOW + 1),
            )

        p = pr(
            comments=history(msg("c"), dict(msg("own"), viewerDidAuthor=True)),
            reviews=history(dict(msg("r"), state="APPROVED", submittedAt=iso(NOW + 1))),
            mergedAt=iso(NOW + 2),
            state="MERGED",
            body="no",
            createdAt=iso(NOW - 100),
        )
        response = result(activity=page(p), mentions=page(p))
        self.api.side_effect = [
            response,
            result(nodes=[dict(id="r", comments=history(msg("inline")))]),
            response,
        ]
        self.w.poll_once()
        self.w.poll_once()
        self.dest.notify_batch.assert_called_once()
        events = self.dest.notify_batch.call_args.args[0][0].digest
        self.assertEqual(len(events), 4)
        self.assertEqual(self.api.call_count, 4)
        sql = "".join(self.state.db.iterdump())
        self.assertNotIn("secret", sql)
        self.assertNotIn("Private title", sql)

    def test_partial_does_not_commit_and_switch_account_rejected(self):
        self.api.return_value = result(direct=page())
        self.w.baseline()

        def saved():
            return self.state.db.execute(
                "SELECT snapshot FROM github_state"
            ).fetchone()[0]

        before = saved()
        with self.assertRaises(IncompleteResults):
            self.tick(direct=dict(page(), issueCount=2))
        with self.assertRaises(GitHubError):
            self.tick(direct=page(), viewer=dict(login="someone-else"))
        self.assertEqual(saved(), before)

    def test_pagination(self):
        self.api.side_effect = [
            result(direct=page(pr(), more=True)),
            result(direct=dict(page(dict(pr(), id="other")), issueCount=2)),
        ]
        self.assertEqual(len(list(GitHubAPI().search({"direct": ("is:pr", "")}))), 2)
        self.assertIn('after:"next"', self.query())

    def test_reenable_and_disabled(self):
        self.cfg.update(features=[])
        self.w.baseline()
        self.w.poll_once()
        self.api.assert_not_called()
        self.cfg.update(features=["review_requested"])
        self.tick(direct=page(pr(timelineItems=history(request("old")))))
        self.dest.notify_batch.assert_not_called()
        self.cfg.update(features=[])
        self.api.reset_mock()
        self.w.poll_once()
        self.api.assert_not_called()
        self.cfg.update(features=["review_requested"])
        self.tick(direct=page(pr(timelineItems=history(request("new")))))
        self.dest.notify_batch.assert_not_called()

    def test_uncertain_not_replayed(self):
        self.api.return_value = result(direct=page())
        self.w.baseline()
        self.dest.notify_batch.side_effect = TimeoutError()
        with self.assertRaises(DeliveryUncertain):
            self.tick(direct=page(pr(timelineItems=history(request("x")))))
        self.assertEqual(len(self.state.uncertain_events()), 1)
        with self.assertRaises(PendingReconciliation):
            self.tick(direct=page(pr(timelineItems=history(request("x")))))
        self.dest.notify_batch.assert_called_once()

    @patch("message_watcher.providers.github_api.subprocess.run")
    def test_gh_cli(self, run):
        run.return_value = Mock(returncode=0, stdout=json.dumps({"data": result()}))
        graphql("query{viewer{login}}")
        self.assertEqual(
            run.call_args.args[0],
            ["gh", "api", "--hostname", "github.com", "graphql", "--input", "-"],
        )
        run.return_value = Mock(returncode=1, stderr="rate limit exceeded", stdout="")
        with self.assertRaises(GitHubThrottle):
            graphql("query{viewer{login}}")

    def cli(self, *args, expected=0):
        s = io.StringIO()
        with contextlib.redirect_stdout(s), contextlib.redirect_stderr(s):
            self.assertEqual(
                main(["--config", str(self.path), *args]), expected, s.getvalue()
            )
        return json.loads(s.getvalue()) if expected == 0 else None

    def test_preferences(self):
        self.cli(
            "setup",
            "--source",
            "github",
            "--repo",
            "studio/app",
            "--destination",
            "desktop",
        )
        self.api.return_value = result(direct=page())
        self.cli("baseline")
        self.assertEqual(self.cli("settings")["interval"], "5m")
        self.cli("disable", "github.review_requested", "github.review_requested_again")
        self.cli("interval", "github", "10m")
        self.api.reset_mock()
        self.cli("run", "--once")
        self.api.assert_not_called()
        self.cli("enable", "github.ci_failure")
        self.assertTrue(self.cli("status")["ready"])
        self.cli("enable", "github.unsupported", expected=1)
        self.assertEqual(self.cli("settings")["features"], ["ci_failure"])
        self.cli("enable", "github.team_review_requested", expected=1)
        self.assertEqual(self.cli("settings")["interval"], "10m")

    def test_reload(self):
        self.cli("setup", "--source", "github", "--destination", "desktop")
        self.api.return_value = result(direct=page())
        self.cli("baseline")
        self.api.reset_mock()
        cfg = read_config(self.path)
        src, dest, route = [
            cfg[key]["github"] for key in ("sources", "destinations", "routes")
        ]
        stop, wake = Mock(), Mock()

        def reconfigure(interval):
            if interval == 300:
                self.cli(
                    "disable",
                    "github.review_requested",
                    "github.review_requested_again",
                )
                self.cli("interval", "github", "10m")
            return False

        wake.wait.side_effect = reconfigure
        stop.is_set.side_effect = [False, False, True]
        operate(
            "run",
            "github",
            src,
            dest,
            route,
            database(self.path, "github", src, dest),
            Mock(config=str(self.path), once=False),
            stop,
            wake,
            None,
        )
        self.assertEqual(
            [call.args[0] for call in wake.wait.call_args_list], [300, 600]
        )
        self.api.assert_called_once()
