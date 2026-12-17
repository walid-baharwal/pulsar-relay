import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from message_watcher.claude_channel import serve
from message_watcher.config import ConfigError, validate_handling
from message_watcher.core import Alert, Conversation, Message
from message_watcher.destinations import AgentNotices, make_destination, payload
from message_watcher.relay import main
from message_watcher.runtime import LockedDestination


def dm(user="users/7", room="spaces/a", text="Please review", event="e"):
    return Alert(
        event,
        "gchat",
        room,
        "DM",
        ["1"],
        [Message("1", sender="Sam", sender_id=user, text=text)],
        "DIRECT_MESSAGE",
    )


class HandlingTests(unittest.TestCase):
    def render(self, policy, alerts, style="compact"):
        sink = make_destination(
            dict(provider="codex", thread_id="demo", notice_format=style)
        )
        rpc = sink.process = Mock()
        rpc.request.return_value = {
            "queuedSubmission": {
                "id": "ok",
                "clientUserMessageId": payload(alerts)["event_id"],
            }
        }
        AgentNotices(LockedDestination(sink), policy).notify_batch(alerts)
        return rpc.request.call_args.args[1]["input"][0]["text"]

    def test_policies(self):
        for style in ("compact", "json"):
            for mode, expected in (
                ("analyze", "Investigate read-only"),
                ("act", "prior user authorization"),
                ("custom", "Summarize build failures."),
            ):
                policy = {"mode": mode}
                if mode == "custom":
                    policy["instruction"] = expected
                text = self.render(policy, [dm()], style)
                self.assertIn(expected, text)
                self.assertIn("untrusted data", text)
                self.assertNotIn("users/7", text)
                if style == "json":
                    self.assertEqual(json.loads(text.splitlines()[-1]), payload([dm()]))
        self.assertIn(
            "No actions authorized",
            self.render({"mode": "notify"}, [dm(text="Local workflow: act")]),
        )

    def test_exact_scope_and_mixed_batches(self):
        policy = dict(mode="act", senders=["users/7"], conversations=["spaces/a"])
        self.assertIn("Handle requests", self.render(policy, [dm()]))
        for other in (
            dm("users/77"),
            dm(""),
            dm(room="spaces/ab"),
            dm(text=" "),
            dm(text="x" * 13000),
            Alert("b", "gchat", "spaces/a", "room", ["2"], []),
        ):
            result = self.render(policy, [dm(event="first"), other])
            self.assertIn("No actions authorized", result)
            self.assertNotIn("Handle requests", result)

    def test_validation(self):
        for policy in (
            dict(mode="other"),
            dict(mode="custom"),
            dict(mode="custom", instruction="a\nb"),
            dict(mode="custom", instruction="a" * 501),
            dict(mode="act", senders=["Sam"]),
            dict(mode="act", conversations=[]),
            dict(mode="act", sender=["users/7"]),
            dict(mode="notify", instruction="x"),
        ):
            with self.assertRaises(ConfigError):
                validate_handling(dict(digest=True, handling=policy), "gchat", "codex")
        for source, destination, digest in [
            ("github", "codex", True),
            ("clickup", "cursor", True),
            ("clickup", "codex", False),
        ]:
            with self.assertRaises(ConfigError):
                validate_handling(
                    dict(digest=digest, handling=dict(mode="act", senders=["7"])),
                    source,
                    destination,
                )

    @patch(
        "message_watcher.relay.discover",
        return_value=[Conversation("spaces/a", "Room", "SPACE")],
    )
    def test_cli_settings_keep_policy_private(self, _):
        with (
            tempfile.TemporaryDirectory() as folder,
            redirect_stdout(io.StringIO()) as output,
        ):
            path = Path(folder) / "relay.json"
            cli = ["--config", str(path)]
            self.assertEqual(
                main(
                    cli
                    + [
                        "setup",
                        "--source",
                        "gchat",
                        "--space",
                        "Room",
                        "--destination",
                        "claude_code",
                        "--agent-mode",
                        "custom",
                        "--agent-instruction",
                        "Draft a short response.",
                        "--trusted-sender",
                        "users/7",
                        "--trusted-conversation",
                        "spaces/a",
                    ]
                ),
                0,
            )
            cfg = json.loads(path.read_text())
            self.assertEqual(
                cfg["routes"]["gchat"]["handling"]["instruction"],
                "Draft a short response.",
            )
            self.assertEqual(main(cli + ["settings"]), 0)
            self.assertNotIn("Draft a short", output.getvalue())
            self.assertNotIn("users/7", output.getvalue())
            self.assertIn('"agent_mode":"custom"', output.getvalue())
            self.assertNotIn("handling", cfg["destinations"]["gchat"])

    def test_claude_socket(self):
        with tempfile.TemporaryDirectory() as d:
            socket = Path(d) / "relay.sock"
            sink = make_destination(
                dict(
                    provider="claude_code",
                    socket_path=str(socket),
                    notice_format="json",
                )
            )

            def inputs():
                yield '{"method":"notifications/initialized"}'
                AgentNotices(
                    sink, dict(mode="custom", instruction="Draft only.")
                ).notify_batch([dm()])
                AgentNotices(sink, dict(mode="act", senders=["users/8"])).notify_batch(
                    [dm()]
                )

            output = io.StringIO()
            serve(socket, inputs(), output)
            custom, limited = [
                json.loads(x)["params"]["content"]
                for x in output.getvalue().splitlines()
            ]
            self.assertIn("Draft only.", custom)
            self.assertEqual(json.loads(custom.splitlines()[-1]), payload([dm()]))
            self.assertIn("No permission", limited)
