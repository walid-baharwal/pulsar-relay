import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from message_watcher.core import (
    Conversation,
    Message,
    Watcher,
    DeliveryRejected,
    alert_json,
)
from message_watcher.destinations import payload
from message_watcher.sources import build_source
from message_watcher.state import StateStore
from test_core import FakeSource


class DigestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = StateStore(Path(folder.name) / "state.db")
        self.addCleanup(self.db.close)
        self.source = FakeSource(page_size=2)
        self.sink = Mock()
        self.watch = Watcher(self.source, self.sink, self.db, digest=True)
        for cid in ["x", "y"]:
            self.source.add_conversation(
                Conversation(cid, "Room " + cid, "SPACE"),
                Message("old", text="historic"),
            )
        self.watch.baseline()

    def test_digest(self):
        self.source.append(
            "x",
            Message("4", sender="Ali", text="last"),
            Message("3", ignored=True, text="mine"),
            Message("2", sender="Sam", text="middle"),
            Message("1", sender="Ali", text="first"),
        )
        self.source.append("y", Message("5", sender="Casey", text="other"))
        self.watch.poll_once()
        self.watch.poll_once()
        self.sink.notify_batch.assert_called_once()
        alerts = self.sink.notify_batch.call_args.args[0]
        self.assertEqual([a.kind for a in alerts], ["SPACE", "SPACE"])
        x, y = payload(alerts)["events"]
        self.assertEqual(x["count"], 3)
        self.assertEqual(
            x["messages"],
            [
                {"from": "Ali", "text": "first"},
                {"from": "Sam", "text": "middle"},
                {"from": "Ali", "text": "last"},
            ],
        )
        self.assertEqual(y["messages"], [{"from": "Casey", "text": "other"}])
        self.assertNotIn("middle", alert_json(alerts[0]))
        self.assertNotIn(
            "middle",
            self.db.db.execute(
                "SELECT payload FROM outbox WHERE conversation_id='x'"
            ).fetchone()[0],
        )
        self.assertFalse(self.watch._bodies)

    def test_default(self):
        self.source.append("x", Message("1", sender="Sara", text="private"))
        Watcher(self.source, self.sink, self.db).poll_once()
        event = payload(self.sink.notify_batch.call_args.args[0])["events"][0]
        self.assertFalse({"label", "messages"} & event.keys())
        self.assertNotIn("private", json.dumps(event))

    def test_restart_and_rejection(self):
        self.source.append("x", Message("1", sender="Sara", text="secret"))
        self.sink.notify_batch.side_effect = DeliveryRejected("busy")
        for _ in range(2):
            with self.assertRaises(DeliveryRejected):
                self.watch.poll_once()
            self.assertIn(
                "secret", json.dumps(payload(self.sink.notify_batch.call_args.args[0]))
            )
        self.sink.notify_batch.side_effect = None
        Watcher(self.source, self.sink, self.db, digest=True).poll_once()
        event = payload(self.sink.notify_batch.call_args.args[0])["events"][0]
        self.assertEqual(event["omitted"], 1)
        self.assertEqual(event["oldest"], "1")

    def test_oversized(self):
        self.source.append(
            "x", Message("2", text="z" * 14000), Message("1", text="short")
        )
        self.watch.poll_once()
        event = payload(self.sink.notify_batch.call_args.args[0])["events"][0]
        self.assertEqual(event["omitted"], 1)
        self.assertEqual(len(event["messages"]), 1)

    @patch("message_watcher.providers.gchat.McpStdioClient")
    def test_google(self, mcp):
        source = build_source(
            dict(provider="gchat", mcp_command=["stub"], ignore_own=False), digest=True
        )
        mcp.return_value.call_tool.return_value = {
            "messages": [
                {
                    "name": "spaces/x/messages/1",
                    "sender": {"displayName": "Sara"},
                    "text": "hi",
                },
                {"name": "spaces/x/messages/2", "sender": {"name": "users/123"}},
            ]
        }
        a, b = source.read_page("spaces/x", None).messages
        self.assertEqual((a.sender, a.text, b.sender), ("Sara", "hi", "users/123"))

    def test_clickup(self):
        source = build_source(
            dict(provider="clickup", channels=["abc"], ignore_own=False), digest=True
        )
        source._get = Mock(
            side_effect=[
                {
                    "teams": [
                        {
                            "id": 1,
                            "name": "Studio",
                            "members": [{"user": {"id": 9, "username": "Sam"}}],
                        }
                    ]
                },
                {"data": [{"id": 44, "date": 123, "user_id": "9", "content": "hi"}]},
            ]
        )
        a = source.read_page("abc", None).messages[0]
        self.assertEqual((a.sender, a.text), ("Sam", "hi"))
