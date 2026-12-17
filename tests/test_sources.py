import os
import unittest
from unittest.mock import Mock, patch

from message_watcher.adapters import McpStdioClient
from message_watcher.core import Message
from message_watcher.sources import (
    ClickUpSource, SourceRateLimit, build_source, discover, discover_threads, discover_workspaces,
)


class SourceTests(unittest.TestCase):
    def test_string_false_does_not_opt_into_all_dms(self):
        with self.assertRaises(ValueError):
            build_source({"provider": "gchat", "include_dms": "false"})

    def test_google_selection_and_overlap(self):
        with patch("message_watcher.providers.gchat.McpStdioClient") as client:
            cfg = dict(provider="google_chat", spaces=["News"], mcp_command=["chat-server"])
            source = build_source(cfg)
            client.assert_called_once_with(["chat-server"], cwd=None)
            call = client.return_value.call_tool
            call.side_effect = [
                {"spaces": [
                    {"name": "spaces/1", "spaceType": "SPACE", "displayName": "News"},
                    {"name": "spaces/2", "spaceType": "DIRECT_MESSAGE"},
                ]},
                {"subject": "me"},
                {"messages": [
                    {"name": "spaces/1/messages/x", "sender": {"name": "users/me"}, "text": "secret"},
                    {"name": "spaces/1/messages/y", "sender": {"name": "users/other"}},
                ], "nextPageToken": "more"},
                {},
            ]
            self.assertEqual([c.id for c in source.list_conversations()], ["spaces/1"])
            source.list_conversations()
            cursor = Message("saved", "2026-12-11T00:00:00Z")
            page = source.read_since("spaces/1", cursor, None)
            self.assertEqual(list(page.messages), [Message("x", "", True), Message("y")])
            source.read_since("spaces/1", cursor, page.next_page_token)
            first, second = (c.args[1] for c in call.call_args_list[-2:])
            self.assertEqual(first["after"], "2026-12-10T23:59:59+00:00")
            self.assertEqual(second, dict(first, page_token="more"))

    def test_google_mcp_429(self):
        client = McpStdioClient.__new__(McpStdioClient)
        client.rpc = Mock()
        client.rpc.request.return_value = {"isError": True, "content": [{"text": "HTTP 429"}]}
        with self.assertRaises(SourceRateLimit):
            client.call_tool("read_messages", {})

    @patch.object(ClickUpSource, "_get")
    def test_clickup_channel_and_parent_pagination(self, get):
        cfg = dict(provider="clickup", workspace="Office", channels=["lobby"], threads=["abc-1/42"])
        get.side_effect = [
            {"teams": [{"id": 2, "name": "Office"}]},
            {"data": [], "next_cursor": "second"},
            {"data": [{"name": "Lobby", "id": "abc-1"}]},
            {"user": {"id": 7}},
            {"data": [{"id": "42", "date": 123, "user_id": "7", "content": "secret"}]},
            {"data": [{"id": "45", "date": 124, "parent_message": "42", "parent_channel": "abc-1"}],
             "next_cursor": "more"},
        ]
        src = build_source(cfg)
        self.assertEqual([c.id for c in src.list_conversations()], ["abc-1", "abc-1/42"])
        get.assert_called_with("v3/workspaces/2/chat/channels", cursor="second", limit=100)
        src.list_conversations()
        self.assertEqual(src.read_page("abc-1", None).messages, [Message("42", "123", True)])
        get.assert_called_with("v3/workspaces/2/chat/channels/abc-1/messages", limit=50)
        replies = src.read_page("abc-1/42", "next")
        get.assert_called_with("v3/workspaces/2/chat/messages/42/replies", limit=50, cursor="next")
        self.assertEqual(replies.next_page_token, "more")
        self.assertEqual(replies.messages, [Message("45", "124")])

    @patch.object(ClickUpSource, "_get")
    def test_clickup_discovery_private_metadata(self, get):
        cfg = dict(provider="clickup", channels=["lobby"])
        teams = {"teams": [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}]}
        channels = {"data": [{"id": "1", "name": "Lobby"}]}
        get.side_effect = [teams, teams, teams, channels, teams, channels,
                           {"data": [{"id": "9", "date": 1000, "content": "private"}]}]
        self.assertEqual(len(discover_workspaces(cfg)), 2)
        with self.assertRaises(ValueError):
            discover(cfg)
        cfg["workspace"] = "B"
        self.assertEqual(discover(cfg)[0].id, "1")
        posts = discover_threads(cfg)
        self.assertEqual(posts[0].id, "1/9")
        self.assertNotIn("private", repr(posts))

    @patch.dict(os.environ, CLICKUP_TOKEN="fake-token")
    @patch("message_watcher.providers.clickup.HTTPSConnection")
    def test_clickup_throttle_and_no_redirect(self, conn):
        response = conn.return_value.getresponse.return_value
        response.status = 429
        response.headers = {"Retry-After": "75"}
        with self.assertRaises(SourceRateLimit) as rate:
            discover_workspaces({})
        self.assertEqual(rate.exception.retry_after, 75)
        response.headers = {"X-RateLimit-Reset": "180"}
        with patch("message_watcher.providers.clickup.time.time", return_value=100):
            with self.assertRaises(SourceRateLimit) as rate:
                discover_workspaces({})
            self.assertEqual(rate.exception.retry_after, 80)
        response.status = 302
        with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
            discover_workspaces({})
        self.assertEqual(conn.return_value.request.call_count, 3)
        conn.assert_called_with("api.clickup.com", timeout=30)
