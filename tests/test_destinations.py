import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from message_watcher.claude_channel import serve
from message_watcher.destinations import make_destination, payload
from message_watcher.core import Alert, DeliveryRejected, DeliveryUncertain
from message_watcher.rpc import RpcTimeout


A = Alert("a", "gchat", "s", "private label", ["m1", "m0"])
B = Alert("b", "clickup", "c", "private label", ["m2"])


class DestinationTest(unittest.TestCase):
    @patch("message_watcher.destinations.subprocess.run")
    def test_desktop(self, run):
        make_destination({"provider": "desktop"}).notify_batch([A, B])
        self.assertEqual(
            run.call_args.args[0], ["notify-send", "Pulsar Relay", "3 new messages"]
        )

    @patch.dict(
        os.environ, DEMO_URL="https://example.invalid/path?q=1", DEMO_TOKEN="stub"
    )
    @patch("message_watcher.destinations.http.client.HTTPSConnection")
    def test_http(self, connection):
        dest = make_destination(
            {"provider": "cursor", "url_env": "DEMO_URL", "token_env": "DEMO_TOKEN"}
        )
        client = connection.return_value
        client.getresponse.return_value.status = 202
        dest.notify_batch([A, B])
        method, path, body, headers = client.request.call_args.args
        self.assertEqual((method, path), ("POST", "/path?q=1"))
        self.assertEqual(headers["Authorization"], "Bearer stub")
        self.assertEqual(headers["Idempotency-Key"], payload([B, A])["event_id"])
        self.assertNotIn(b"private label", body)
        self.assertEqual(json.loads(body)["events"][0]["count"], 2)
        for status, expected in [
            (302, DeliveryUncertain),
            (429, DeliveryRejected),
            (503, DeliveryUncertain),
        ]:
            client.getresponse.return_value.status = status
            with self.assertRaises(expected):
                dest.notify(A)
        self.assertEqual(client.request.call_count, 4)

    @patch.dict(os.environ, BAD="http://example.invalid")
    def test_bad_destination(self):
        with self.assertRaises(DeliveryRejected):
            make_destination({"provider": "webhook", "url_env": "BAD"}).notify(A)
        with self.assertRaises(ValueError):
            make_destination({"provider": "cursor", "url_env": "BAD"})

    def test_codex_queue_without_resume(self):
        dest = make_destination({"provider": "codex", "thread_id": "tid"})
        rpc = dest.process = Mock()
        rpc.request.return_value = {
            "queuedSubmission": {
                "id": "q",
                "clientUserMessageId": payload([A, B])["event_id"],
            }
        }
        dest.notify_batch([A, B])
        rpc.request.assert_called_once()
        self.assertEqual(rpc.request.call_args.args[0], "thread/queue/add")
        self.assertEqual(
            set(rpc.request.call_args.args[1]),
            {"threadId", "clientUserMessageId", "input"},
        )
        with self.assertRaises(DeliveryUncertain):
            dest.notify(A)
        rpc.request.side_effect = RpcTimeout()
        with self.assertRaises(DeliveryUncertain):
            dest.notify(A)

    def test_codex_steer_only_verified_turn(self):
        dest = make_destination(
            {"provider": "codex", "thread_id": "tid", "busy": "interrupt"}
        )
        rpc = dest.process = Mock()

        def status(kind, flags=None):
            return {
                "thread": {
                    "id": "tid",
                    "status": {"type": kind, "activeFlags": flags or []},
                }
            }

        receipt = {
            "queuedSubmission": {
                "id": "q",
                "clientUserMessageId": payload([A])["event_id"],
            }
        }
        rpc.request.side_effect = [
            status("notLoaded"),
            status("active"),
            {"data": []},
            status("active"),
            {"data": [{"id": "current", "status": "inProgress"}]},
            {"turnId": "current"},
            status("idle"),
            receipt,
            status("active", ["waitingOnApproval"]),
            receipt,
        ]
        for _ in range(2):
            with self.assertRaises(DeliveryRejected):
                dest.notify(A)
        dest.notify(A)
        method, params = rpc.request.call_args.args
        self.assertEqual(method, "turn/steer")
        self.assertEqual(params["expectedTurnId"], "current")
        self.assertEqual(
            set(params), {"threadId", "expectedTurnId", "clientUserMessageId", "input"}
        )
        for _ in range(2):
            dest.notify(A)
            self.assertEqual(rpc.request.call_args.args[0], "thread/queue/add")
        self.assertFalse(
            {"turn/start", "thread/resume", "turn/interrupt"}
            & {c.args[0] for c in rpc.request.call_args_list}
        )

    def test_unsupported_modes(self):
        for provider, mode in [
            ("cursor", "queue"),
            ("desktop", "interrupt"),
            ("claude_code", "interrupt"),
            ("codex", "bad"),
        ]:
            with self.assertRaisesRegex(ValueError, "Unsupported busy"):
                make_destination({"provider": provider, "busy": mode})

    @patch.dict(os.environ, DEMO_URL="https://example.invalid")
    @patch("message_watcher.destinations.http.client.HTTPSConnection")
    def test_custom_busy_ack(self, connection):
        dest = make_destination(
            {"provider": "webhook", "url_env": "DEMO_URL", "busy": "queue"}
        )
        client = connection.return_value
        reply = client.getresponse.return_value
        reply.status = 202
        reply.getheader.return_value = "queue"
        dest.notify(A)
        self.assertEqual(client.request.call_args.args[3]["Pulsar-Busy"], "queue")
        reply.getheader.return_value = None
        with self.assertRaises(DeliveryUncertain):
            dest.notify(A)

    def test_channel(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo.sock"
            dest = make_destination(
                {"provider": "claude_code", "socket_path": str(path)}
            )
            output = io.StringIO()

            def source():
                yield '{"id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}'
                with self.assertRaises(DeliveryRejected):
                    dest.notify(A)
                yield '{"method":"notifications/initialized"}'
                dest.notify(A)

            serve(path, source(), output)
            init, event = map(json.loads, output.getvalue().splitlines())
            self.assertIn(
                "claude/channel", init["result"]["capabilities"]["experimental"]
            )
            self.assertEqual(event["method"], "notifications/claude/channel")
            self.assertNotIn("private label", event["params"]["content"])
            self.assertFalse(path.exists())
