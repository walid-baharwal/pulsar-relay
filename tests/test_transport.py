from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from message_watcher.adapters import CodexAppServerNotifier, GChatMcpSource, McpStdioClient
from message_watcher.cli import _private_lock
from message_watcher.core import Alert


FAKE_SERVER = r'''#!{python}
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        result = {{"protocolVersion": request.get("params", {{}}).get("protocolVersion", "2025-11-25"), "capabilities": {{}}}}
    elif method == "thread/resume":
        result = {{"thread": {{"id": request["params"]["threadId"]}}}}
    elif method == "turn/start":
        open({capture!r}, "a", encoding="utf-8").write(json.dumps(request["params"]) + "\n")
        result = {{"turn": {{"id": "fake-turn", "status": "inProgress"}}}}
    elif method == "tools/call":
        result = {{"structuredContent": {{"spaces": [{{"name": "spaces/fake", "spaceType": "DIRECT_MESSAGE"}}]}}}}
    else:
        result = {{}}
    if "id" in request:
        print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": result}}), flush=True)
'''


class TransportAndLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.capture = self.root / "turns.jsonl"
        self.server = self.root / "fake-codex"
        self.server.write_text(FAKE_SERVER.format(python=sys.executable, capture=str(self.capture)))
        self.server.chmod(0o700)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_mcp_stdio_initialize_tool_call_and_close(self):
        source = GChatMcpSource.__new__(GChatMcpSource)
        source.client = McpStdioClient([sys.executable, str(self.server)], cwd=str(self.root))
        try:
            result = source.client.call_tool("list_conversations", {})
            self.assertEqual(result["spaces"][0]["name"], "spaces/fake")
            self.assertEqual(source.client.protocol_version, "2025-11-25")
        finally:
            source.close()

    def test_codex_notifier_subprocess_lifecycle_and_minimal_prompt(self):
        alert = Alert(
            event_id="event-safe", provider="gchat", conversation_id="spaces/fake",
            conversation_label="Test DM", new_message_ids=("message-2", "message-1"),
        )
        notifier = CodexAppServerNotifier("test-thread", command=str(self.server))
        notifier.notify(alert)
        process = notifier.process.process
        self.assertIsNone(process.poll())
        notifier.close()
        self.assertIsNotNone(process.poll())
        sent = json.loads(self.capture.read_text().splitlines()[0])
        self.assertEqual(sent["clientUserMessageId"], "event-safe")
        text = sent["input"][0]["text"]
        self.assertIn("message-2", text)
        self.assertNotIn("message body", text)

    def test_single_process_state_lock_rejects_second_writer(self):
        path = self.root / "state" / "watcher.sqlite3"
        first = _private_lock(path)
        try:
            with self.assertRaises(RuntimeError):
                _private_lock(path)
        finally:
            first.close()
        second = _private_lock(path)
        second.close()


if __name__ == "__main__":
    unittest.main()
