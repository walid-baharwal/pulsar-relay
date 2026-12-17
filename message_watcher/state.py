from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import Alert, Conversation, Message


class StateStore:
    """Private SQLite cursors and transactional notification outbox."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Create privately before SQLite opens WAL and shared-memory files.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                provider TEXT PRIMARY KEY,
                baseline_complete INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS baseline_times (
                provider TEXT PRIMARY KEY,
                started_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS conversations (
                provider TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                cursor_id TEXT,
                cursor_created_at TEXT,
                PRIMARY KEY (provider, conversation_id)
            );
            CREATE TABLE IF NOT EXISTS outbox (
                event_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                latest_id TEXT NOT NULL,
                latest_created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE INDEX IF NOT EXISTS outbox_status ON outbox(status);
            """
        )

    def baseline_time(self, provider: str) -> float:
        """Retain first discovery time across retries, including an empty inbox."""
        with self.db:
            row = self.db.execute(
                "SELECT started_at FROM baseline_times WHERE provider=?", (provider,)
            ).fetchone()
            if row is not None:
                return row[0]
            started = time.time()
            self.db.execute("INSERT INTO baseline_times VALUES(?,?)", (provider, started))
            return started

    def blocked(self, provider: str) -> set[str]:
        return {row[0] for row in self.db.execute(
            "SELECT conversation_id FROM outbox WHERE provider=? AND status IN ('pending','uncertain')",
            (provider,),
        )}

    def close(self) -> None:
        self.db.close()

    def is_baselined(self, provider: str) -> bool:
        row = self.db.execute("SELECT baseline_complete FROM meta WHERE provider=?", (provider,)).fetchone()
        return bool(row and row[0])

    def finish_baseline(self, provider: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO meta(provider, baseline_complete) VALUES(?,1) "
                "ON CONFLICT(provider) DO UPDATE SET baseline_complete=1",
                (provider,),
            )

    def has_conversation(self, provider: str, conversation_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM conversations WHERE provider=? AND conversation_id=?",
            (provider, conversation_id),
        ).fetchone() is not None

    def get_cursor(self, provider: str, conversation_id: str) -> Message | None:
        from .core import Message

        row = self.db.execute(
            "SELECT cursor_id,cursor_created_at FROM conversations WHERE provider=? AND conversation_id=?",
            (provider, conversation_id),
        ).fetchone()
        if row is None or row["cursor_id"] is None:
            return None
        return Message(row["cursor_id"], row["cursor_created_at"] or "")

    def set_baseline(self, provider: str, conversation: Conversation, newest: Message | None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO conversations(provider,conversation_id,label,kind,cursor_id,cursor_created_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(provider,conversation_id) DO UPDATE SET "
                "label=excluded.label,kind=excluded.kind,cursor_id=excluded.cursor_id,"
                "cursor_created_at=excluded.cursor_created_at",
                (provider, conversation.id, conversation.label, conversation.kind,
                 newest.id if newest else None, newest.created_at if newest else None),
            )

    def enqueue(self, alert: Alert, latest: Message) -> bool:
        with self.db:
            return self.insert_alert(alert, latest)

    def insert_alert(self, alert: Alert, latest: Message) -> bool:
        """Caller owns the transaction containing the alert and its source state."""
        payload = json.dumps({
            "provider": alert.provider,
            "conversation_id": alert.conversation_id,
            "conversation_label": alert.conversation_label,
            "new_message_ids": list(alert.new_message_ids),
        }, separators=(",", ":"), sort_keys=True)
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO outbox(event_id,provider,conversation_id,payload,latest_id,latest_created_at) "
            "VALUES(?,?,?,?,?,?)",
            (alert.event_id, alert.provider, alert.conversation_id, payload,
             latest.id, latest.created_at),
        )
        return cursor.rowcount == 1

    def pending(self, provider: str | None = None) -> list[tuple[Alert, Message]]:
        from .core import Alert, Message

        rows = self.db.execute(
            "SELECT o.event_id,o.provider,o.conversation_id,o.payload,o.latest_id,o.latest_created_at,c.kind "
            "FROM outbox o LEFT JOIN conversations c USING(provider,conversation_id) "
            "WHERE o.status='pending' AND (? IS NULL OR o.provider=?) ORDER BY o.rowid",
            (provider, provider),
        ).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row["payload"])
            result.append((Alert(
                event_id=row["event_id"], provider=row["provider"],
                conversation_id=row["conversation_id"],
                conversation_label=payload["conversation_label"],
                kind=row["kind"] or "",
                new_message_ids=tuple(payload["new_message_ids"]),
            ), Message(row["latest_id"], row["latest_created_at"])))
        return result

    def mark_attempting(self, event_ids: list[str]) -> None:
        with self.db:
            for event_id in event_ids:
                result = self.db.execute(
                    "UPDATE outbox SET status='uncertain' WHERE event_id=? AND status='pending'",
                    (event_id,),
                )
                if result.rowcount != 1:
                    raise RuntimeError("Outbox event is no longer pending")

    def finish_attempt(self, event_ids: list[str], *, delivered: bool) -> None:
        # A single notification can cover several conversations. Commit all or none.
        with self.db:
            for event_id in event_ids:
                if not self._resolve(event_id, delivered):
                    raise RuntimeError("Outbox event is no longer in flight")

    def uncertain_events(self) -> list[dict[str, str]]:
        return [dict(row) for row in self.db.execute(
            "SELECT event_id,provider,conversation_id FROM outbox WHERE status='uncertain' ORDER BY rowid"
        ).fetchall()]

    def _resolve(self, event_id: str, delivered: bool) -> bool:
        result = self.db.execute(
            "UPDATE outbox SET status=? WHERE event_id=? AND status='uncertain'",
            ("delivered" if delivered else "pending", event_id),
        )
        if result.rowcount != 1:
            return False
        if delivered:
            row = self.db.execute(
                "SELECT provider,conversation_id,latest_id,latest_created_at FROM outbox WHERE event_id=?",
                (event_id,),
            ).fetchone()
            self.db.execute(
                "UPDATE conversations SET cursor_id=?,cursor_created_at=? "
                "WHERE provider=? AND conversation_id=?",
                (row["latest_id"], row["latest_created_at"], row["provider"], row["conversation_id"]),
            )
        return True

    def resolve_uncertain_as_delivered(self, event_id: str) -> bool:
        with self.db:
            return self._resolve(event_id, True)

    def resolve_uncertain_as_pending(self, event_id: str) -> bool:
        with self.db:
            return self._resolve(event_id, False)

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
