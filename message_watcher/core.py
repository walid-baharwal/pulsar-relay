from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Protocol, Sequence

from .state import StateStore


@dataclass(frozen=True)
class Conversation:
    id: str
    label: str
    kind: str


@dataclass(frozen=True)
class Message:
    id: str
    created_at: str = ""
    ignored: bool = False
    sender: str = field(default="", repr=False)
    text: str = field(default="", repr=False)
    sender_id: str = field(default="", repr=False, compare=False)


@dataclass(frozen=True)
class MessagePage:
    messages: Sequence[Message]
    next_page_token: str | None = None


@dataclass(frozen=True)
class Alert:
    event_id: str
    provider: str
    conversation_id: str
    conversation_label: str
    new_message_ids: Sequence[str]
    digest: Sequence[Message] | None = field(default=None, repr=False)
    kind: str = ''


class SourceAdapter(Protocol):
    provider: str

    def list_conversations(self) -> Sequence[Conversation]: ...

    def read_page(self, conversation_id: str, page_token: str | None) -> MessagePage: ...


class NotificationAdapter(Protocol):
    def notify(self, alert: Alert) -> None:
        """Return only after the notification is durably accepted."""


class SourceRateLimit(RuntimeError):
    def __init__(self, retry_after: int = 60) -> None:
        self.retry_after = retry_after
        super().__init__("Source rate limit reached")


class WatcherError(RuntimeError):
    pass


class DeliveryUncertain(RuntimeError):
    """The sink may have accepted the notification; do not retry automatically."""


class DeliveryRejected(RuntimeError):
    """The sink definitely rejected the notification; a safe retry is allowed."""


class PendingReconciliation(WatcherError):
    """One conversation is paused until its delivery is verified."""


class CursorNotFound(WatcherError):
    pass


def _timestamp(value: str) -> float | None:
    try:
        number = float(value)
        return number / 1000 if number >= 10**12 else number
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.timestamp() if parsed.tzinfo else None
        except (ValueError, OverflowError, OSError):
            return None


class DeliveryLoop:
    def __init__(
        self,
        source,
        notifier: NotificationAdapter,
        state: StateStore,
        *,
        max_message_pages: int = 100,
        digest: bool = False,
    ) -> None:
        if max_message_pages < 1:
            raise ValueError("max_message_pages must be at least 1")
        self.digest = digest
        # Keep content in memory only until the destination accepts or becomes uncertain.
        self._bodies: dict[str,tuple[Message,...]] = {}
        self.source = source
        self.notifier = notifier
        self.state = state
        self.max_message_pages = max_message_pages

        self.last_stats: dict[str, int] = {}

    def _flush_outbox(self, stats: dict[str, int], errors: list[Exception]) -> None:
        alerts = [alert for alert, _ in self.state.pending(self.source.provider)]
        if not alerts:
            return
        if self.digest:
            alerts = [replace(a,digest=self._bodies.get(a.event_id, ())) for a in alerts]
        batch = getattr(self.notifier, "notify_batch", None)
        for group in ([alerts] if batch else [[alert] for alert in alerts]):
            event_ids = [alert.event_id for alert in group]
            self.state.mark_attempting(event_ids)
            try:
                if batch:
                    batch(group)
                else:
                    self.notifier.notify(group[0])
            except DeliveryRejected as exc:
                self.state.finish_attempt(event_ids, delivered=False)
                errors.append(exc)
                continue
            except Exception:
                # Acceptance may have preceded a crash. Never automatically replay.
                errors.append(DeliveryUncertain("Notification outcome needs manual reconciliation"))
            else:
                self.state.finish_attempt(event_ids, delivered=True)
                stats["delivered"] += len(group)
            for key in event_ids:
                self._bodies.pop(key, None)


class Watcher(DeliveryLoop):
    """Monitor a message stream using one saved cursor per conversation."""

    def baseline(self) -> dict[str, int]:
        """Capture initial heads once. Never notify, flush, or reset existing cursors."""
        return self._poll(baseline_only=True)

    def poll_once(self) -> dict[str, int]:
        return self._poll(baseline_only=False)

    def _poll(self, *, baseline_only: bool) -> dict[str, int]:
        provider = self.source.provider
        stats = self.last_stats = dict(baselined=0, queued=0, delivered=0, uncertain=0, filtered=0)
        initial = not self.state.is_baselined(provider)
        if baseline_only and not initial:
            return stats
        cutoff = self.state.baseline_time(provider)
        errors: list[Exception] = []
        blocked = self.state.blocked(provider)
        try:
            conversations = self.source.list_conversations()
        except Exception as exc:
            errors.append(exc)
            conversations = []

        for conversation in conversations:
            if conversation.id in blocked:
                continue
            blocked.add(conversation.id)
            try:
                known = self.state.has_conversation(provider, conversation.id)
                if not (baseline_only and known):
                    self._scan(conversation, None if known else cutoff, stats,
                               seed_only=initial and not known)
            except Exception as exc:
                if getattr(exc, "retry_after", None) is not None:
                    errors.insert(0, exc)
                    break
                errors.append(exc)

        if initial and not errors:
            self.state.finish_baseline(provider)
        if not baseline_only:
            self._flush_outbox(stats, errors)
        stats["uncertain"] = sum(
            event["provider"] == provider for event in self.state.uncertain_events()
        )
        if errors:
            raise errors[0]
        if stats["uncertain"] and not baseline_only:
            raise PendingReconciliation("Uncertain notifications need manual reconciliation")
        return stats

    def _scan(
        self, conversation: Conversation, cutoff: float | None,
        stats: dict[str, int], *, seed_only: bool,
    ) -> None:
        provider = self.source.provider
        cursor = self.state.get_cursor(provider, conversation.id) if cutoff is None else None
        messages = self._messages_since(conversation.id, cursor, cutoff)
        if cutoff is not None:
            # A newly discovered DM may already contain the message that created it.
            # Seed the cursor just before that message, never at the unseen head.
            boundary = None
            if messages and (_timestamp(messages[-1].created_at) or 0) <= cutoff:
                boundary = messages.pop()
            self.state.set_baseline(provider, conversation, boundary)
            stats["baselined"] += 1
        if seed_only or not messages:
            return
        latest = messages[0]
        ids = tuple(message.id for message in messages if not message.ignored)
        stats["filtered"] += len(messages) - len(ids)
        if not ids:
            self.state.set_baseline(provider, conversation, latest)
            return
        event_id = hashlib.sha256(
            f"{provider}\0{conversation.id}\0{latest.id}".encode()
        ).hexdigest()
        alert = Alert(event_id, provider, conversation.id, conversation.label, ids)
        if self.state.enqueue(alert, latest):
            stats["queued"] += 1
            if self.digest:
                self._bodies[event_id] = tuple(m for m in reversed(messages) if not m.ignored)

    def _messages_since(
        self, conversation_id: str, cursor: Message | None, cutoff: float | None = None
    ) -> list[Message]:
        messages: list[Message] = []
        seen_messages: set[str] = set()
        token: str | None = None
        seen_tokens: set[str] = set()
        read_since = getattr(self.source, "read_since", None)
        for _ in range(self.max_message_pages):
            page = (read_since(conversation_id, cursor, token) if cursor and read_since
                    else self.source.read_page(conversation_id, token))
            for message in page.messages:
                if cursor and message.id == cursor.id:
                    return messages
                if message.id not in seen_messages:
                    messages.append(message)
                    seen_messages.add(message.id)
                    if cutoff is not None and (_timestamp(message.created_at) or 0) <= cutoff:
                        return messages

            next_token = page.next_page_token
            if not next_token:
                if cursor is not None:
                    raise CursorNotFound(
                        f"Saved cursor was not found in conversation {conversation_id}; cursor left unchanged"
                    )
                return messages
            if next_token in seen_tokens:
                raise WatcherError(f"Repeated pagination token for conversation {conversation_id}")
            seen_tokens.add(next_token)
            token = next_token

        raise WatcherError(
            f"Message page limit reached for conversation {conversation_id}; cursor left unchanged"
        )

def alert_json(alert: Alert) -> str:
    return json.dumps(asdict(replace(alert, digest=None)), separators=(",", ":"), sort_keys=True)
