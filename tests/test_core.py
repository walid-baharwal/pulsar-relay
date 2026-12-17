from __future__ import annotations

import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from message_watcher.core import (
    Conversation, CursorNotFound, DeliveryRejected, DeliveryUncertain,
    Message, MessagePage, Watcher, WatcherError,
)
from message_watcher.state import StateStore


class FakeSource:
    provider = "fake-chat"

    def __init__(self, page_size: int = 2) -> None:
        self.page_size = page_size
        self.conversations: dict[str, Conversation] = {}
        self.messages: dict[str, list[Message]] = {}
        self.list_calls = 0

    def add_conversation(self, conversation: Conversation, *messages: Message) -> None:
        self.conversations[conversation.id] = conversation
        self.messages[conversation.id] = list(messages)

    def append(self, conversation_id: str, *messages: Message) -> None:
        self.messages[conversation_id][0:0] = messages

    def list_conversations(self):
        self.list_calls += 1
        return list(self.conversations.values())

    def read_page(self, conversation_id: str, page_token: str | None) -> MessagePage:
        start = int(page_token or "0")
        page = self.messages[conversation_id][start:start + self.page_size]
        next_start = start + self.page_size
        token = str(next_start) if next_start < len(self.messages[conversation_id]) else None
        return MessagePage(page, token)


class FakeNotifier:
    def __init__(self) -> None:
        self.alerts = []
        self.fail = False
        self.uncertain = False
        self.crash_after_accept = False
        self.delivered_ids: set[str] = set()

    def notify(self, alert) -> None:
        if self.uncertain:
            self.uncertain = False
            raise DeliveryUncertain("unknown")
        if self.fail:
            raise DeliveryRejected("offline")
        if alert.event_id not in self.delivered_ids:
            self.alerts.append(alert)
            self.delivered_ids.add(alert.event_id)
        if self.crash_after_accept:
            self.crash_after_accept = False
            raise RuntimeError("connection dropped after accept")


class WatcherCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "private" / "state.sqlite3"
        self.source = FakeSource()
        self.conversation = Conversation("spaces/dm-one", "DM One", "DIRECT_MESSAGE")
        self.source.add_conversation(self.conversation, Message("old", "2026-01-01T00:00:00Z"))
        self.notifier = FakeNotifier()
        self.state = StateStore(self.path)
        self.watcher = Watcher(self.source, self.notifier, self.state, max_message_pages=5)

    def tearDown(self) -> None:
        self.state.close()
        self.temp.cleanup()

    def test_first_run_baselines_without_replay_and_private_permissions(self) -> None:
        result = self.watcher.poll_once()
        self.assertEqual(result["baselined"], 1)
        self.assertEqual(self.notifier.alerts, [])
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "old")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_pagination_dedupes_and_only_notifies_once(self) -> None:
        self.watcher.poll_once()
        self.source.append(self.conversation.id, Message("m3"), Message("m2"), Message("m1"))
        result = self.watcher.poll_once()
        self.assertEqual(result["delivered"], 1)
        self.assertEqual(tuple(self.notifier.alerts[0].new_message_ids), ("m3", "m2", "m1"))
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "m3")
        self.watcher.poll_once()
        self.assertEqual(len(self.notifier.alerts), 1)

    def test_cursor_advances_only_after_outbox_delivery_and_recovers_after_restart(self) -> None:
        self.watcher.poll_once()
        self.source.append(self.conversation.id, Message("new"))
        self.notifier.fail = True
        with self.assertRaises(RuntimeError):
            self.watcher.poll_once()
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "old")
        self.state.close()

        self.state = StateStore(self.path)
        self.watcher = Watcher(self.source, self.notifier, self.state, max_message_pages=5)
        self.notifier.fail = False
        result = self.watcher.poll_once()
        self.assertEqual(result["delivered"], 1)
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "new")
        self.assertEqual(len(self.notifier.alerts), 1)

    def test_new_conversation_is_baselined_then_monitored(self) -> None:
        self.watcher.poll_once()
        later = Conversation("spaces/dm-two", "DM Two", "DIRECT_MESSAGE")
        self.source.add_conversation(later, Message("history"))
        self.watcher.poll_once()
        self.assertEqual(self.notifier.alerts, [])
        self.source.append(later.id, Message("incoming"))
        self.watcher.poll_once()
        self.assertEqual(self.notifier.alerts[0].conversation_id, later.id)
        self.assertEqual(tuple(self.notifier.alerts[0].new_message_ids), ("incoming",))

    def test_missing_cursor_fails_closed(self) -> None:
        self.watcher.poll_once()
        self.source.messages[self.conversation.id] = [Message("other")]
        with self.assertRaises(CursorNotFound):
            self.watcher.poll_once()
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "old")

    def test_page_cap_fails_closed(self) -> None:
        self.watcher.poll_once()
        self.source.page_size = 1
        self.source.append(self.conversation.id, *(Message(f"new-{i}") for i in range(6)))
        watcher = Watcher(self.source, self.notifier, self.state, max_message_pages=2)
        with self.assertRaises(WatcherError):
            watcher.poll_once()
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "old")

    def test_uncertain_delivery_blocks_until_manually_reconciled(self) -> None:
        self.watcher.poll_once()
        self.source.append(self.conversation.id, Message("uncertain"))
        self.notifier.uncertain = True
        with self.assertRaises(DeliveryUncertain):
            self.watcher.poll_once()
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "old")
        calls = self.source.list_calls
        with self.assertRaises(WatcherError):
            self.watcher.poll_once()
        self.assertEqual(self.source.list_calls, calls + 1)
        event_id = self.state.uncertain_events()[0]["event_id"]
        self.assertTrue(self.state.resolve_uncertain_as_delivered(event_id))
        self.assertEqual(self.state.get_cursor("fake-chat", self.conversation.id).id, "uncertain")

    def test_accept_then_connection_loss_is_not_retried_automatically(self) -> None:
        self.watcher.poll_once()
        self.source.append(self.conversation.id, Message("accepted"))
        self.notifier.crash_after_accept = True
        with self.assertRaises(DeliveryUncertain):
            self.watcher.poll_once()
        event_id = self.state.uncertain_events()[0]["event_id"]
        with self.assertRaises(WatcherError):
            self.watcher.poll_once()
        self.assertEqual(len(self.notifier.alerts), 1)
        self.assertTrue(self.state.resolve_uncertain_as_delivered(event_id))

    def test_uncertain_can_be_requeued_only_after_manual_absence_check(self) -> None:
        self.watcher.poll_once()
        self.source.append(self.conversation.id, Message("not-sent"))
        self.notifier.uncertain = True
        with self.assertRaises(DeliveryUncertain):
            self.watcher.poll_once()
        event_id = self.state.uncertain_events()[0]["event_id"]
        self.assertTrue(self.state.resolve_uncertain_as_pending(event_id))
        self.notifier.uncertain = False
        self.watcher.poll_once()
        self.assertEqual(len(self.notifier.alerts), 1)

    def test_new_dm_after_empty_baseline_catches_first_message_and_skips_old(self):
        self.source.conversations.clear()
        with patch("message_watcher.state.time.time", return_value=1700000000):
            self.watcher.baseline()
        self.source.add_conversation(
            self.conversation, Message("newest", "2023-11-14T22:13:22Z"),
            Message("fresh", "1700000001000"), Message("older", "1699999999"),
        )
        self.watcher.poll_once()
        self.assertEqual(self.notifier.alerts[0].new_message_ids, ("newest", "fresh"))

    def test_ambiguous_event_does_not_block_another_conversation(self):
        self.watcher.baseline()
        self.source.append(self.conversation.id, Message("ambiguous"))
        self.notifier.uncertain = True
        with self.assertRaises(DeliveryUncertain):
            self.watcher.poll_once()
        self.source.add_conversation(Conversation("second", "second", "dm"),
                                     Message("first", "2099-01-01T00:00:00Z"))
        with self.assertRaises(WatcherError):
            self.watcher.poll_once()
        self.assertEqual([a.conversation_id for a in self.notifier.alerts], ["second"])
        self.assertEqual(self.watcher.last_stats["uncertain"], 1)
        self.assertEqual(self.watcher.last_stats["delivered"], 1)

    def test_cursor_error_does_not_starve_other_conversations(self):
        self.source.add_conversation(Conversation("good", "good", "dm"))
        self.watcher.baseline()
        self.source.messages[self.conversation.id].clear()
        self.source.append("good", Message("new"))
        with self.assertRaises(CursorNotFound):
            self.watcher.poll_once()
        self.assertEqual(self.notifier.alerts[0].new_message_ids, ("new",))
        self.assertEqual(self.state.get_cursor(self.source.provider, self.conversation.id).id, "old")

    def test_ignored_messages_advance_cursor_after_incremental_read(self):
        self.watcher.baseline()
        old = self.source.messages[self.conversation.id][0]
        mine = Message("mine", ignored=True)
        self.source.read_since = Mock(side_effect=[
            MessagePage([mine, old]), MessagePage([Message("bot", ignored=True), Message("new")], "p"),
            MessagePage([mine]),
        ])
        self.assertEqual(self.watcher.poll_once()["filtered"], 1)
        self.source.read_since.assert_called_once_with(self.conversation.id, old, None)
        self.assertEqual(self.notifier.alerts, [])
        self.assertEqual(self.watcher.poll_once()["filtered"], 1)
        self.assertEqual(self.notifier.alerts[0].new_message_ids, ("new",))
        self.assertEqual(self.state.get_cursor(self.source.provider, self.conversation.id).id, "bot")

    def test_batch_rejection_retries_identical_event_ids_and_no_overlapping_messages(self):
        self.source.add_conversation(Conversation("two", "two", "dm"))
        self.watcher.baseline()
        self.source.append(self.conversation.id, Message("one"))
        self.source.append("two", Message("two"))
        self.notifier.notify_batch = Mock(side_effect=[DeliveryRejected("busy"), None, None])
        with self.assertRaises(DeliveryRejected):
            self.watcher.poll_once()
        self.source.append("two", Message("later"))
        self.watcher.baseline()
        self.assertEqual(self.notifier.notify_batch.call_count, 1)
        self.assertEqual(self.watcher.poll_once()["delivered"], 2)
        calls = self.notifier.notify_batch.call_args_list
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(self.watcher.poll_once()["delivered"], 1)
        self.assertEqual(calls[2].args[0][0].new_message_ids, ("later",))

    def test_baseline_rate_limit_retries_only_missing_heads(self):
        failure = RuntimeError("rate limit")
        failure.retry_after = 60
        self.source.add_conversation(Conversation("two", "two", "dm"))
        self.source.add_conversation(Conversation("three", "three", "dm"))
        read = self.source.read_page
        self.source.read_page = Mock(side_effect=[read(self.conversation.id, None), failure])
        with self.assertRaises(RuntimeError) as caught:
            self.watcher.baseline()
        self.assertEqual(caught.exception.retry_after, 60)
        self.assertEqual(self.source.read_page.call_count, 2)
        self.source.read_page = read
        self.source.append(self.conversation.id, Message("during"))
        self.assertEqual(self.watcher.baseline()["baselined"], 2)
        self.assertEqual(self.notifier.alerts, [])
        self.watcher.poll_once()
        self.assertEqual(self.notifier.alerts[0].new_message_ids, ("during",))

    def test_shared_parent_permissions_remain_intact(self):
        shared = Path(self.temp.name)
        shared.chmod(0o755)
        with StateStore(shared / "other.db"):
            self.assertEqual(shared.stat().st_mode & 0o777, 0o755)

    def test_batch_uncertainty_survives_restart_and_does_not_cross_providers(self):
        self.source.add_conversation(Conversation("two", "two", "dm"))
        self.watcher.baseline()
        self.source.append(self.conversation.id, Message("one"))
        self.source.append("two", Message("two"))
        self.notifier.notify_batch = Mock(side_effect=DeliveryUncertain())
        with self.assertRaises(DeliveryUncertain):
            self.watcher.poll_once()
        self.state.close()
        self.state = StateStore(self.path)
        uncertain = self.state.uncertain_events()
        self.assertEqual(len(uncertain), 2)
        self.state.resolve_uncertain_as_pending(uncertain[0]["event_id"])
        other = FakeSource()
        other.provider = "other"
        watcher = Watcher(other, self.notifier, self.state)
        self.assertEqual(watcher.poll_once()["uncertain"], 0)
        self.assertEqual(self.notifier.notify_batch.call_count, 1)
        self.assertEqual(len(self.state.pending()), 1)


if __name__ == "__main__":
    unittest.main()
