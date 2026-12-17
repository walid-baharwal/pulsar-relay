import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock
from message_watcher import relay, runtime
from message_watcher.config import ConfigError, seconds, read_config
from message_watcher.core import Conversation, Message, MessagePage
from message_watcher.wake import listener


class Source:
    provider = "gchat"

    def __init__(self):
        self.items = [Message("old")]

    def list_conversations(self):
        return [Conversation("spaces/a", "Sample", "SPACE")]

    def read_page(self, *args):
        return MessagePage(self.items)


class Setup(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "relay.json"
        self.src = Source()
        self.dest = Mock()
        self.args = [
            "setup",
            "--source",
            "gchat",
            "--space",
            "Sample",
            "--destination",
            "desktop",
        ]
        for name, value in (
            ("discover", self.src.list_conversations()),
            ("build_source", self.src),
            ("make_destination", self.dest),
            ("codex_threads", [("Agent", "abc")]),
        ):
            target = runtime if name in ("build_source","make_destination") else relay
            p = patch.object(target, name, return_value=value)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def cmd(self, *args, code=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = relay.main(["--config", str(self.path), *args])
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def test_name_to_baseline_to_restart(self):
        self.cmd(*self.args)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            read_config(self.path)["sources"]["gchat"]["include_space_ids"],
            ["spaces/a"],
        )
        self.cmd("run", "--once", code=1)
        self.cmd("baseline")
        self.cmd("run", "--once")
        self.dest.notify_batch.assert_not_called()
        self.src.items.insert(0, Message("fresh"))
        self.cmd("baseline")
        self.cmd("run", "--once")
        self.cmd("run", "--once")
        self.dest.notify_batch.assert_called_once()
        self.assertEqual(
            self.dest.notify_batch.call_args.args[0][0].new_message_ids, ("fresh",)
        )
        self.assertTrue(json.loads(self.cmd("status"))["ready"])
        cfg = read_config(self.path)
        cfg["sources"]["gchat"]["interval"] = "10m"
        self.path.write_text(json.dumps(cfg))
        self.assertTrue(json.loads(self.cmd("status"))["ready"])
        cfg["sources"]["gchat"]["include_dms"] = True
        self.path.write_text(json.dumps(cfg))
        self.assertFalse(json.loads(self.cmd("status"))["ready"])
        self.cmd("run", "--once", code=1)

    def test_setup_defaults_and_explicit_modes(self):
        for destination in ("codex", "claude_code", "cursor", "webhook", "desktop"):
            for flag in ("", "--notify-only", "--digest"):
                if destination == "desktop" and flag == "--digest":
                    continue
                with self.subTest(destination=destination, flag=flag):
                    name = (
                        destination
                        + {
                            "": "default",
                            "--notify-only": "alerts",
                            "--digest": "full",
                        }[flag]
                    )
                    args = [*self.args[:-1], destination, "--route", name]
                    if self.path.exists():
                        args.append("--add")
                    if destination == "codex":
                        args.extend(["--target", "Agent"])
                    if flag:
                        args.append(flag)
                    result = json.loads(self.cmd(*args))
                    expected = flag == "--digest" or (
                        not flag and destination in ("codex", "claude_code", "cursor")
                    )
                    self.assertEqual(result["mode"], "digest" if expected else "counts")
                    self.assertIs(
                        read_config(self.path)["routes"][name]["digest"], expected
                    )

    def test_existing_route_without_mode_does_not_forward_text(self):
        self.cmd(*self.args[:-1], "codex", "--target", "Agent")
        cfg = read_config(self.path)
        del cfg["routes"]["gchat"]["digest"]
        self.path.write_text(json.dumps(cfg))
        self.assertEqual(json.loads(self.cmd("status"))["mode"], "counts")

    def test_notice_format_preserves_state(self):
        self.cmd(*self.args, "--notice-format", "json", code=1)
        self.cmd(*self.args[:-1], "codex", "--target", "Agent", "--notice-format", "json")
        self.cmd("baseline")
        self.assertEqual(json.loads(self.cmd("settings"))["notice_format"], "json")
        cfg = read_config(self.path)
        del cfg["destinations"]["gchat"]["notice_format"]
        self.path.write_text(json.dumps(cfg))
        self.assertEqual(json.loads(self.cmd("settings"))["notice_format"], "compact")
        self.assertTrue(json.loads(self.cmd("status"))["ready"])

    def test_policy_keeps_cursor(self):
        self.cmd(*self.args, "--busy", "queue", code=1)
        self.cmd(*self.args[:-1], "codex", "--target", "Agent", "--busy", "queue")
        self.cmd("baseline")
        cfg = read_config(self.path)
        self.assertEqual(json.loads(self.cmd("status"))["busy"], "queue")
        cfg["destinations"]["gchat"]["busy"] = "interrupt"
        self.path.write_text(json.dumps(cfg))
        status = json.loads(self.cmd("status"))
        self.assertTrue(status["ready"])
        self.assertEqual(status["busy"], "interrupt")

    def test_digest_mode_switch_keeps_cursor(self):
        self.cmd(*self.args, "--digest", code=1)
        self.assertFalse(self.path.exists())
        self.cmd(*self.args[:-1], "codex", "--target", "Agent", "--digest")
        self.cmd("baseline")
        self.assertEqual(json.loads(self.cmd("status"))["mode"], "digest")
        cfg = read_config(self.path)
        cfg["routes"]["gchat"]["digest"] = False
        self.path.write_text(json.dumps(cfg))
        status = json.loads(self.cmd("status"))
        self.assertTrue(status["ready"])
        self.assertEqual(status["mode"], "counts")
        cfg["routes"]["gchat"]["digest"] = "false"
        self.path.write_text(json.dumps(cfg))
        self.cmd("check", code=1)

    def test_private_google_identity(self):
        self.cmd(*self.args, "--self-user", "users/all", code=1)
        self.cmd(*self.args, "--self-user", "users/123")
        self.assertEqual(read_config(self.path)["sources"]["gchat"]["self_user"], "users/123")
        self.assertNotIn("users/123", self.cmd("settings"))

    def test_selected_google_chats_and_settings(self):
        self.discover.return_value += [
            Conversation("spaces/b", "Sam", "DIRECT_MESSAGE"),
            Conversation("spaces/c", "Others", "DIRECT_MESSAGE"),
            Conversation("spaces/d", "Team", "GROUP_CHAT"),
        ]
        self.cmd(*self.args, "--dm", "https://chat.google.com/chat/u/0/dm/b",
                 "--group", "Team", "--mentions-only")
        cfg = read_config(self.path)["sources"]["gchat"]
        self.assertEqual(cfg["include_space_ids"], ["spaces/a", "spaces/b", "spaces/d"])
        self.assertFalse(cfg["include_dms"])
        self.cmd("interval", "gchat", "6m")
        settings = json.loads(self.cmd("settings"))
        self.assertEqual((settings["selected"], settings["interval"], settings["shared"]),
                         (3, "6m", "mentions"))
        self.assertNotIn("Sam", str(settings))

    @patch.object(relay, "build_clickup")
    def test_private_clickup_links(self, source):
        source.return_value.discover.return_value = [
            Conversation("d1", "d1", "DIRECT_MESSAGE"),
            Conversation("d2", "d2", "DIRECT_MESSAGE"),
            Conversation("g1", "g1", "GROUP_CHAT"),
        ]
        args = ["setup", "--source", "clickup", "--workspace", "42",
                "--mcp-server", "clickup", "--destination", "desktop", "--mentions-only"]
        self.cmd(*args, "--dm", "https://app.clickup.com/41/chat/r/d1", code=1)
        self.cmd(*args, "--dm", "https://app.clickup.com/42/chat/r/g1", code=1)
        self.cmd(*args, "--dm", "https://app.clickup.com/42/chat/r/d1",
                 "--group", "https://app.clickup.com/42/chat/r/g1")
        self.assertEqual(read_config(self.path)["sources"]["clickup"]["channels"], ["d1","g1"])
        source.return_value.read_page.assert_not_called()

    def test_ambiguous(self):
        self.discover.return_value *= 2
        self.cmd(*self.args, code=1)
        self.assertFalse(self.path.exists())

    def test_codex(self):
        self.cmd(*self.args[:-1], "codex", "--target", "Agent")
        self.assertEqual(
            read_config(self.path)["destinations"]["gchat"]["thread_id"], "abc"
        )
        self.cmd("baseline")
        self.cmd("run", "--once", code=1)
        self.make_destination.assert_not_called()

    @patch.dict(os.environ, {"CLICKUP_TOKEN": "fake-secret"})
    @patch.object(
        relay,
        "discover_workspaces",
        return_value=[Conversation("123", "Studio", "WORKSPACE")],
    )
    @patch.object(
        relay,
        "thread_options",
        return_value=[Conversation("abc/1234", "post", "THREAD")],
    )
    @patch.object(relay, "build_clickup")
    def test_add(self, source, *_):
        self.cmd(*self.args)
        previous = self.path.read_bytes()
        self.cmd(*self.args, code=1)
        self.cmd(*self.args, "--add", code=1)
        self.assertEqual(previous, self.path.read_bytes())
        source.return_value.discover.return_value = [Conversation("abc", "General", "CHANNEL")]
        self.cmd(
            "setup",
            "--add",
            "--source",
            "clickup",
            "--channel",
            "General",
            "--thread",
            "post",
            "--destination",
            "desktop",
        )
        cfg = read_config(self.path)
        self.assertEqual(len(cfg["routes"]), 2)
        self.assertEqual(cfg["sources"]["clickup"]["threads"], ["abc/1234"])
        self.assertNotIn("fake-secret", self.path.read_text())

    def test_config_errors(self):
        for val in ("0s", "-1", "2 minutes", "25h"):
            with self.assertRaises(ConfigError):
                seconds(val)
        self.cmd(*self.args, "--route", "../bad", code=1)
        self.assertFalse(self.path.exists())

    def test_timing(self):
        route = {"active_hours": "21:30-06:00", "idle_interval": "10m"}
        self.assertTrue(runtime.active(route, "01:00"))
        self.assertFalse(runtime.active(route, "06:00"))
        src = {"interval": "2m"}
        self.assertEqual(runtime.delay(src, route, True, 0, 0), 600)
        self.assertEqual(runtime.delay(src, route, False, 0, 0), 120)
        self.assertEqual(runtime.delay(src, route, False, 1, 800), 800)

    @patch.dict(os.environ, {"TEST_KEY": "a" * 32})
    def test_wakes(self):
        event = threading.Event()
        s = listener(0, {"team": {"wake_token_env": "TEST_KEY"}}, {"team": event})
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        for name, key, status in [
            ("team", "bad", 403),
            ("other", "a" * 32, 403),
            ("team", "a" * 32, 202),
        ]:
            with contextlib.closing(
                http.client.HTTPConnection(*s.server_address, timeout=3)
            ) as c:
                c.request(
                    "POST", "/wake/" + name, headers={"Authorization": "Bearer " + key}
                )
                self.assertEqual(c.getresponse().status, status)
                self.assertEqual(event.is_set(), status == 202)
