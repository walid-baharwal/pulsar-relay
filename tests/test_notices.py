import json
import unittest
from unittest.mock import Mock

from message_watcher.core import Alert, Message
from message_watcher.destinations import make_destination, payload


def notice(alerts, style="compact"):
    sink = make_destination(
        dict(provider="codex", thread_id="test", notice_format=style)
    )
    rpc = sink.process = Mock()
    rpc.request.return_value = {
        "queuedSubmission": {
            "id": "q",
            "clientUserMessageId": payload(alerts)["event_id"],
        }
    }
    sink.notify_batch(alerts)
    return rpc.request.call_args.args[1]["input"][0]["text"]


class NoticeTests(unittest.TestCase):
    def test_compact_and_original(self):
        dm = Alert(
            "event-123",
            "gchat",
            "spaces/private",
            "spaces/private",
            ["m1"],
            [Message("m1", sender="Sam", text="hello")],
            "DIRECT_MESSAGE",
        )
        group = Alert(
            "event-456",
            "clickup",
            "private",
            "Team",
            ["m2"],
            [Message("m2", sender="Jo", text="line 1\nline 2")],
            "GROUP_CHAT",
        )
        text = notice([dm, group])
        self.assertEqual(
            text.splitlines()[1:],
            ["GChat DM", "Sam: hello", "ClickUp group | Team", r"Jo: line 1\nline 2"],
        )
        self.assertNotIn("private", text)
        self.assertNotIn("event-", text)
        original = notice([dm, group], "json")
        self.assertEqual(
            json.loads(original[original.index("{") :]), payload([dm, group])
        )
        self.assertLess(len(text), len(original) / 2)

    def test_missing_or_recovered_digest(self):
        for rows in [[], [Message("last", text="x" * 13000)]]:
            text = notice(
                [
                    Alert(
                        "e",
                        "gchat",
                        "spaces/d",
                        "DM",
                        ["last", "first"],
                        rows,
                        "DIRECT_MESSAGE",
                    )
                ]
            )
            self.assertIn("2 omitted | spaces/d | oldest first | latest last", text)
            self.assertNotIn("x" * 100, text)
        missing = notice(
            [
                Alert(
                    "e",
                    "gchat",
                    "spaces/d",
                    "DM",
                    ["last"],
                    [Message("last")],
                    "DIRECT_MESSAGE",
                )
            ]
        )
        self.assertIn("Missing text | spaces/d | latest last", missing)

    def test_github_keeps_pull_request_url(self):
        url = "https://github.com/example/project/pull/42"
        text = notice(
            [
                Alert(
                    "e",
                    "github",
                    url,
                    url,
                    ["hash"],
                    [Message("hash", sender="Jo", text="review requested")],
                )
            ]
        )
        self.assertEqual(text.count(url), 1)
        self.assertNotIn("hash", text)
