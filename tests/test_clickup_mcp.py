"""No live accounts, network, or desktop notifications."""

from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from message_watcher.config import ConfigError
from message_watcher.relay import main
from message_watcher.sources import build_source, discover_workspaces

CONFIG = dict(
    provider="clickup", workspace="42", mcp_server="clickup", channels=["abc"]
)
ROW = dict(id="p", user_id="7", content="private", date=1000)


class ClickUpMcpTests(unittest.TestCase):
    def test_registered_server_pagination_reply_and_self(self):
        with (
            patch(
                "message_watcher.providers.clickup._codex_mcp_transport",
                return_value=(["bridge"], None),
            ) as lookup,
            patch("message_watcher.providers.clickup.McpStdioClient") as client,
        ):
            tool = client.return_value.call_tool
            tool.side_effect = [
                dict(
                    channels=[dict(id="abc", name="Lobby")],
                    has_more=True,
                    next_cursor="c",
                ),
                dict(channels=[dict(id="xyz")], has_more=False),
                dict(id=7),
                dict(messages=[ROW], has_more=True, next_cursor="more"),
                dict(messages=[dict(ROW, id="old", user_id="8")], has_more=False),
                dict(replies=[dict(ROW, id="r")], has_more=False),
            ]
            with closing(
                build_source(dict(CONFIG, threads=["abc/p"]), digest=True)
            ) as source:
                self.assertEqual(
                    [c.id for c in source.list_conversations()], ["abc", "abc/p"]
                )
                first = source.read_page("abc", None)
                self.assertTrue(first.messages[0].ignored)
                other = source.read_page("abc", first.next_page_token).messages[0]
                self.assertEqual(
                    (other.ignored, other.sender, other.text), (False, "8", "private")
                )
                self.assertEqual(source.read_page("abc/p", None).messages[0].id, "r")
            lookup.assert_called_once_with("clickup")
            self.assertEqual(tool.call_args_list[1].args[1]["cursor"], "c")
            self.assertEqual(tool.call_args_list[4].args[1]["cursor"], "more")
            tool.assert_called_with(
                "clickup_get_chat_message_replies",
                dict(workspace_id="42", message_id="p", limit=50),
            )
            client.return_value.close.assert_called_once()

    def test_incomplete_pages_do_not_fall_back(self):
        with (
            patch("message_watcher.providers.clickup.McpStdioClient") as client,
            patch("message_watcher.providers.clickup.HTTPSConnection") as http,
        ):
            cfg = dict(
                provider="clickup",
                workspace="42",
                ignore_own=False,
                mcp_command=["fake"],
            )
            with closing(build_source(cfg)) as source:
                for page in [
                    dict(has_more=True),
                    dict(has_more=False, next_cursor="x"),
                    dict(has_more=True, next_cursor="old"),
                    {},
                ]:
                    client.return_value.call_tool.return_value = dict(
                        messages=[ROW], **page
                    )
                    with self.assertRaises(RuntimeError):
                        source.read_page("abc", "old")
                client.return_value.call_tool.side_effect = RuntimeError("offline")
                with self.assertRaises(RuntimeError):
                    source.discover()
            with self.assertRaises(ConfigError):
                discover_workspaces(CONFIG)
            http.assert_not_called()

    def test_ambiguous_or_invalid_connection(self):
        for extra in [
            dict(token_env="TOKEN"),
            dict(mcp_command=["example"]),
            dict(workspace="ambiguous"),
            dict(mcp_server=""),
        ]:
            with self.assertRaises(ConfigError):
                build_source(dict(CONFIG, **extra))

    def test_stdio_discovery_setup_and_baseline_without_token(self):
        script = """
import json,sys
for line in sys.stdin:
    req=json.loads(line)
    if 'id' not in req: continue
    result={}
    if req['method']=='tools/call':
        params=req['params']
        assert params['arguments']['workspace_id']=='42'
        data={
            'clickup_get_chat_channels':dict(channels=[dict(name='Lobby',id='abc')],has_more=False),
            'clickup_get_user':dict(id=7),
            'clickup_get_chat_channel_messages':dict(messages=[dict(id='p',user_id='9',date=1000,content='private')],has_more=False),
            'clickup_get_chat_message_replies':dict(replies=[],has_more=False),
        }[params['name']]
        result={'content':[dict(type='text',text=json.dumps(data))]}
    print(json.dumps(dict(id=req['id'],result=result)),flush=True)
"""
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, CLICKUP_TOKEN=""),
            redirect_stdout(io.StringIO()) as out,
        ):
            root = Path(folder)
            server = root / "server.py"
            server.write_text(script)
            path = root / "relay.json"
            cli = ["--config", str(path)]
            opts = [
                "--workspace",
                "https://app.clickup.com/42/chat/example",
                "--mcp-command",
                json.dumps([sys.executable, str(server)]),
                "--channel",
                "Lobby",
            ]
            self.assertEqual(main(cli + ["discover", "clickup"] + opts), 0)
            label = json.loads(out.getvalue())["threads"][0]
            self.assertNotIn("private", label)
            self.assertEqual(
                main(
                    cli
                    + [
                        "setup",
                        "--source",
                        "clickup",
                        "--destination",
                        "desktop",
                        "--thread",
                        label,
                    ]
                    + opts
                ),
                0,
            )
            cfg = json.loads(path.read_text())["sources"]["clickup"]
            self.assertEqual((cfg["workspace"], cfg["threads"]), ("42", ["abc/p"]))
            self.assertNotIn("token_env", cfg)
            self.assertEqual(main(cli + ["baseline"]), 0)
            self.assertEqual(
                json.loads(out.getvalue().splitlines()[-1])["baselined"], 2
            )
