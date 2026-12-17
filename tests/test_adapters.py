from __future__ import annotations

import unittest
from unittest.mock import patch

from message_watcher.adapters import CodexAppServerNotifier, GChatMcpSource
from message_watcher.core import Alert


class FakeMcp:
    def __init__(self) -> None:
        self.calls = []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "list_conversations" and not arguments["page_token"]:
            return {
                "spaces": [
                    {"name": "spaces/dm-human", "spaceType": "DIRECT_MESSAGE"},
                    {"name": "spaces/dm-bot", "spaceType": "DIRECT_MESSAGE", "singleUserBotDm": True},
                    {"name": "spaces/internal", "spaceType": "SPACE", "displayName": "Operations"},
                    {"name": "spaces/other", "spaceType": "SPACE", "displayName": "Other"},
                ],
                "nextPageToken": "page-2",
            }
        if name == "list_conversations":
            return {"spaces": [{"name": "spaces/dm-later", "spaceType": "DIRECT_MESSAGE"}]}
        if name == "read_messages":
            return {"messages": [{"name": f"{arguments['space']}/messages/msg-1", "createTime": "2026-01-01T00:00:00Z"}]}
        raise AssertionError(name)

    def close(self):
        pass


class FakeRpc:
    last = None

    def __init__(self, command, **kwargs):
        self.calls = []
        self.notifications = []
        self.closed = False
        FakeRpc.last = self

    def request(self, method, params=None, timeout=60):
        self.calls.append((method, params))
        return {"turn": {"id": "turn-1"}} if method == "turn/start" else {}

    def notify(self, method, params=None):
        self.notifications.append((method, params))

    def close(self):
        self.closed = True


class AdapterTests(unittest.TestCase):
    def test_gchat_source_filters_human_dms_and_selected_internal_space(self):
        source = GChatMcpSource.__new__(GChatMcpSource)
        source.client = FakeMcp()
        source.internal_names = {"operations"}
        source.include_space_ids = set()
        source.max_conversation_pages = 3
        conversations = source.list_conversations()
        self.assertEqual(
            [c.id for c in conversations],
            ["spaces/dm-human", "spaces/internal", "spaces/dm-later"],
        )

    def test_gchat_message_adapter_discards_body_and_keeps_resource_id(self):
        source = GChatMcpSource.__new__(GChatMcpSource)
        source.client = FakeMcp()
        page = source.read_page("spaces/dm-human", None)
        self.assertEqual(page.messages[0].id, "msg-1")
        self.assertEqual(page.messages[0].created_at, "2026-01-01T00:00:00Z")

    def test_codex_adapter_posts_only_notification_metadata(self):
        alert = Alert(
            event_id="event-1", provider="gchat", conversation_id="spaces/dm-human",
            conversation_label="DM One", new_message_ids=("msg-2", "msg-1"),
        )
        with patch("message_watcher.adapters.JsonRpcProcess", FakeRpc):
            notifier = CodexAppServerNotifier("thread-1")
            notifier.notify(alert)
            rpc = FakeRpc.last
            methods = [method for method, _ in rpc.calls]
            self.assertEqual(methods, ["initialize", "thread/resume", "turn/start"])
            turn = rpc.calls[-1][1]
            self.assertEqual(turn["clientUserMessageId"], "event-1")
            self.assertIn("msg-2", turn["input"][0]["text"])
            self.assertNotIn("message body", turn["input"][0]["text"])
            notifier.close()
            self.assertTrue(rpc.closed)


if __name__ == "__main__":
    unittest.main()
