import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock

from message_watcher.config import ConfigError
from message_watcher.doctor import destination_check
from message_watcher.mappings import bind, inventory, MappedClient
from message_watcher.relay import main
from message_watcher.sources import build_source

BRIDGE = """
import sys,json
for line in sys.stdin:
 req=json.loads(line)
 if "id" not in req: continue
 method=req["method"]
 args=req["params"]
 with open(sys.argv[1],"a") as f: print(args.get("name",method),file=f)
 if method=="initialize": result={"protocolVersion":"2025-11-25"}
 elif method=="tools/list":
    second=args.get("cursor")=="two"
    props={"pageToken":{},"pageSize":{}}
    if second: props["parent"]={}
    result={"tools":[{"name":"list_messages" if second else "list_spaces","inputSchema":{"properties":props}}]}
    if not second: result["nextCursor"]="two"
 elif method=="tools/call":
    a=args["arguments"]
    if args["name"]=="list_spaces":
        data={"spaces":[{"name":"spaces/1","spaceType":"SPACE","displayName":"Engineering"}]}
    else:
        assert args["name"]=="list_messages" and a["parent"]=="spaces/1" and "after" not in a
        second=a["pageToken"]=="older"
        data={"messages":[{"name":"spaces/1/messages/"+("b" if second else "a"),"createTime":"2026-01-01T00:00:00Z","text":"private-body","sender":{"name":"users/2" if second else "users/1"}}]}
        if not second:data["nextPageToken"]="older"
    result={"structuredContent":data}
 else: raise ValueError()
 print(json.dumps({"jsonrpc":"2.0","id":req["id"],"result":result}),flush=True)
"""


def tool(*args):
    return {"inputSchema": {"properties": {k: {} for k in args}}}


class MappingTests(unittest.TestCase):
    def setUp(self):
        self.tools = {
            "list_spaces": tool("pageToken"),
            "list_messages": tool("space", "page_token"),
        }
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.log = root / "calls"
        self.cfg = root / "config.json"
        self.mapping = root / "mapping.json"
        self.command = [
            "--mcp-command",
            json.dumps([sys.executable, "-c", BRIDGE, str(self.log)]),
        ]

    def cli(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            rc = main(["--config", str(self.cfg), *args])
        self.assertEqual(rc, code, out.getvalue())
        self.assertNotIn("private-body", out.getvalue())
        return out.getvalue()

    def test_alternate_bridge_without_codex(self):
        self.cli("doctor", "gchat", *self.command, "--tools")
        self.assertNotIn("list_spaces", self.log.read_text())
        self.assertIn("self-user", self.cli("doctor", "gchat", *self.command, code=1))
        self.cli(
            "doctor",
            "gchat",
            *self.command,
            "--self-user",
            "users/1",
            "--save-mapping",
            str(self.mapping),
        )
        self.assertEqual(self.mapping.stat().st_mode & 0o777, 0o600)
        self.cli(
            "setup",
            "--source",
            "gchat",
            *self.command,
            "--mcp-mapping",
            str(self.mapping),
            "--self-user",
            "users/1",
            "--space",
            "Engineering",
            "--destination",
            "claude_code",
            "--socket",
            str(self.cfg.parent / "relay.sock"),
        )
        self.mapping.unlink()
        before = self.cfg.read_bytes()
        cfg = json.loads(before)["sources"]["gchat"]
        self.log.write_text("")
        source = build_source(cfg, digest=True)
        try:
            room = source.list_conversations()[0].id
            first = source.read_page(room, None)
            self.assertTrue(first.messages[0].ignored)
            older = source.read_since(room, first.messages[0], first.next_page_token)
            self.assertFalse(older.messages[0].ignored)
            self.assertEqual(older.messages[0].text, "private-body")
        finally:
            source.close()
        self.assertNotIn("tools/list", self.log.read_text())
        self.assertIn("socket", self.cli("doctor", "--route", "gchat", code=1))
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.cfg.parent / "relay.sock"))
            result = json.loads(self.cli("doctor"))
            self.assertEqual(result["messages"], "two pages")
            self.assertEqual(result["delivery"], "not attempted")
        self.assertEqual(before, self.cfg.read_bytes())

    def test_auto_requires_identity_and_never_writes_config_on_failure(self):
        self.assertIn(
            "self-user",
            self.cli(
                "setup",
                "--source",
                "gchat",
                *self.command,
                "--mcp-mapping",
                "auto",
                "--dms",
                "--destination",
                "desktop",
                code=1,
            ),
        )
        self.assertFalse(self.cfg.exists())

    def test_private_socket_rejects_regular_file(self):
        self.cfg.touch()
        with self.assertRaises(ConfigError):
            destination_check({"provider": "claude_code", "socket_path": str(self.cfg)})

    def test_malformed_discovery(self):
        client = Mock()
        client.rpc.request.return_value = {"tools": [], "nextCursor": "loop"}
        with self.assertRaises(ConfigError):
            inventory(client)
        for bad in (
            {"list_conversations": tool("page_token")},
            {"list_messages": tool("space")},
            {
                "list_messages": dict(
                    tool("space", "cursor"), annotations={"readOnlyHint": False}
                )
            },
            {
                "list_messages": dict(
                    inputSchema={
                        "properties": {"space": {}, "cursor": {}},
                        "required": ["extra"],
                    }
                )
            },
        ):
            with self.assertRaises(ConfigError):
                bind("gchat", self.tools | bad)

    def test_custom_result_and_cursor(self):
        cfg = bind("gchat", self.tools)
        cfg["results"] = {
            "messages": {"messages": "data.items", "nextPageToken": "next_cursor"}
        }
        cfg["rows"] = {
            "messages": {
                "sender.name": "author.id",
                "name": "resource",
                "createTime": "when",
            }
        }
        base = Mock()
        base.call_tool.return_value = {
            "data": {
                "items": [
                    {
                        "resource": "spaces/1/messages/1",
                        "author": {"id": "users/7"},
                        "when": "2026-01-01T00:00:00Z",
                    }
                ]
            },
            "next_cursor": "b",
        }
        client = MappedClient(base, "gchat", cfg)
        out = client.call_tool(
            "read_messages", {"space": "spaces/1", "page_token": "a"}
        )
        self.assertEqual(out["messages"][0]["sender"]["name"], "users/7")
        self.assertEqual(out["nextPageToken"], "b")
        del cfg["results"]["messages"]["nextPageToken"]
        with self.assertRaises(ConfigError):
            client.call_tool("read_messages", {})

    def test_clickup_optional_replies_and_custom_keys(self):
        cfg = bind(
            "clickup",
            {
                "get_current_user": tool("workspaceId"),
                "list_channels": tool("workspaceId", "cursor"),
                "list_channel_messages": tool("workspaceId", "channelId", "cursor"),
            },
        )
        base = Mock()
        base.call_tool.return_value = {"messages": [], "has_more": False}
        client = MappedClient(base, "clickup", cfg)
        client.call_tool(
            "clickup_get_chat_channel_messages",
            {"channel_id": "id", "workspace_id": "1", "limit": 50, "cursor": "next"},
        )
        base.call_tool.assert_called_once_with(
            "list_channel_messages",
            {"channelId": "id", "workspaceId": "1", "cursor": "next"},
        )
        with self.assertRaises(ConfigError):
            client.call_tool("clickup_get_chat_message_replies", {})

    def test_cannot_skip_present_identity_or_call_write_tool(self):
        cfg = bind("gchat", self.tools)
        with self.assertRaises(ConfigError):
            bind("gchat", self.tools | {"authenticated_account": tool()}, cfg)
        cfg["tools"]["messages"] = "send_message"
        with self.assertRaises(ConfigError):
            MappedClient(Mock(), "gchat", cfg)

    def test_webhook_credentials_only(self):
        from unittest.mock import patch

        with (
            patch.dict("os.environ", {"TEST_URL": "https://example.org/relay"}),
            patch("http.client.HTTPSConnection") as connect,
        ):
            destination_check({"provider": "webhook", "url_env": "TEST_URL"})
            connect.assert_not_called()
