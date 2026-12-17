"""Local integration tests. The Codex and Chat processes only see synthetic data."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from message_watcher.relay import main

FAKE = r"""
from pathlib import Path
import sys,json
for line in sys.stdin:
    r=json.loads(line)
    if 'id' not in r: continue
    m,p=r['method'],r.get('params',{})
    result={}
    if m=='thread/list':
        result={'data':[{'id':'tid','name':'Inbox'}]}
    if m=='thread/read':
        result={'thread':{'id':'tid','status':{'type':'idle'}}}
    if m=='thread/queue/add':
        with open('turns','a') as f: print(json.dumps(p),file=f)
        result={'queuedSubmission':{'id':'ok','clientUserMessageId':p['clientUserMessageId']}}
    if m=='tools/call':
        name=p['name']
        args=p['arguments']
        if name=='list_conversations':
            data={'spaces':[{'spaceType':'SPACE','displayName':'Team','name':'spaces/t'}]}
        elif name=='authenticated_account': data={'subject':'self'}
        elif name=='read_messages':
            def row(i,user,text):
                return {'name':'spaces/t/messages/'+str(i),'sender':{'name':'users/'+user,'displayName':user},'text':text}
            rows=[row(0,'Sam','old private')]
            if Path('new').exists():
                rows=[row(4,'Sam','last'),row(3,'self','own text'),row(2,'Jo','مرحبا 👋'),row(1,'Sam','first')]+rows
            i=int(args.get('page_token') or 0)
            data={'messages':rows[i:i+2]}
            if i+2<len(rows): data['nextPageToken']=str(i+2)
        else: raise AssertionError(name)
        result={'structuredContent':data}
    print(json.dumps({'id':r['id'],'result':result}),flush=True)
"""


class DeliveryFlow(unittest.TestCase):
    def test_codex_digest_and_counts(self):
        for digest, analyze in ((False, False), (True, False), (True, True)):
            with self.subTest(digest=digest, analyze=analyze), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                codex = root / "codex"
                codex.write_text("#!" + sys.executable + "\n" + FAKE)
                codex.chmod(0o700)
                env = dict(
                    PATH=folder,
                    HOME=folder,
                    PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                    PYTHONUTF8="1",
                )
                cmd = [sys.executable, "-B", "-m", "message_watcher"]
                if os.environ.get("PULSAR_TEST_CLI"):
                    cmd = [str(Path(os.environ["PULSAR_TEST_CLI"]).resolve())]
                    del env["PYTHONPATH"]

                def call(*args):
                    return subprocess.check_output(
                        cmd + list(args), cwd=root, env=env, timeout=8
                    )

                call(
                    "setup",
                    "--source",
                    "gchat",
                    "--space",
                    "Team",
                    "--destination",
                    "codex",
                    "--target",
                    "Inbox",
                    "--mcp-command",
                    json.dumps([str(codex)]),
                    "--interval",
                    "1s",
                    *([] if digest else ["--notify-only"]),
                    *(["--agent-mode", "analyze", "--trusted-conversation", "spaces/t"] if analyze else []),
                )
                call("baseline")
                self.assertFalse((root / "turns").exists())
                (root / "new").touch()
                with subprocess.Popen(
                    cmd + ["run"], cwd=root, env=env, stdout=subprocess.PIPE
                ) as proc:
                    try:
                        for _ in range(100):
                            if (root / "turns").exists():
                                break
                            time.sleep(0.05)
                        self.assertTrue((root / "turns").exists())
                        time.sleep(1.25)
                    finally:
                        proc.terminate()
                        log = proc.communicate(timeout=6)[0]
                    self.assertEqual(proc.returncode, 0)
                self.assertEqual(json.loads(call("status"))["outbox"], {"delivered": 1})
                turns = (root / "turns").read_text().splitlines()
                self.assertEqual(len(turns), 1)
                params = json.loads(turns[0])
                self.assertEqual(
                    set(params), {"threadId", "clientUserMessageId", "input"}
                )
                prompt = params["input"][0]["text"]
                self.assertEqual(len(params["clientUserMessageId"]),64)
                self.assertNotIn(params["clientUserMessageId"],prompt)
                self.assertIn("Investigate read-only" if analyze else "No actions authorized", prompt)
                self.assertNotIn("old private", prompt)
                self.assertNotIn("own text", prompt)
                self.assertIn("Do not refetch",prompt)
                if digest:
                    self.assertEqual(prompt.splitlines()[-4:], ["GChat | Team","Sam: first","Jo: مرحبا 👋","Sam: last"])
                    self.assertNotIn("spaces/t", prompt)
                else:
                    self.assertIn("spaces/t | 3 new | latest 4", prompt)
                    self.assertNotIn("first", prompt)
                for raw in [log] + [
                    file.read_bytes() for file in root.rglob("*.sqlite3*")
                ]:
                    self.assertNotIn(b"own text", raw)
                    self.assertNotIn(b"first", raw)

    @patch.dict(os.environ, CLICKUP_TOKEN="stub", ALERT_URL="https://example.invalid")
    @patch("message_watcher.destinations.http.client.HTTPSConnection")
    @patch("message_watcher.sources.ClickUpSource._get")
    def test_clickup_channel_and_thread_to_https(self, get, https):
        fresh = False

        def response(path, **params):
            if path == "v2/team":
                return {
                    "teams": [
                        {
                            "id": 1,
                            "name": "Studio",
                            "members": [{"user": {"id": 5, "username": "A"}}],
                        }
                    ]
                }
            if path == "v2/user":
                return {"user": {"id": 7}}
            if path.endswith("/channels"):
                return {"data": [{"id": "abc", "name": "Team"}]}
            parent = path.endswith("/replies")
            rows = [
                {
                    "id": ("r" if parent else "p"),
                    "user_id": 5,
                    "date": 1234,
                    "content": "old",
                }
            ]
            if fresh:
                rows.insert(
                    0,
                    {
                        "id": ("r2" if parent else "p2"),
                        "user_id": 5,
                        "date": 2345,
                        "content": "reply" if parent else "post",
                    },
                )
            return {"data": rows}

        get.side_effect = response
        client = https.return_value
        client.getresponse.return_value.status = 202
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "relay.json"
            cfg.write_text(
                json.dumps(
                    {
                        "routes": {
                            "team": {"source": "s", "destination": "d", "digest": True}
                        },
                        "sources": {
                            "s": {
                                "provider": "clickup",
                                "channels": ["abc"],
                                "threads": ["abc/p"],
                                "interval": "5m",
                            }
                        },
                        "destinations": {
                            "d": {"provider": "webhook", "url_env": "ALERT_URL"}
                        },
                    }
                )
            )

            def call(*args):
                self.assertEqual(main(["--config", str(cfg), *args]), 0)

            call("baseline")
            client.request.assert_not_called()
            fresh = True
            call("run", "--once")
            call("run", "--once")
            client.request.assert_called_once()
            events = json.loads(client.request.call_args.args[2])["events"]
            self.assertEqual(
                [(e["conversation"], e["messages"]) for e in events],
                [
                    ("abc", [{"from": "A", "text": "post"}]),
                    ("abc/p", [{"from": "A", "text": "reply"}]),
                ],
            )


class Scheduling(unittest.TestCase):
    def test_uncertain_or_missing_cursor_does_not_slow_other_chats(self):
        from message_watcher.runtime import operate
        from message_watcher.core import CursorNotFound, DeliveryUncertain
        from message_watcher.state import StateStore
        from unittest.mock import Mock

        with (
            tempfile.TemporaryDirectory() as d,
            patch("message_watcher.runtime.build_source") as build,
            patch("message_watcher.runtime.build_watcher") as watch,
            patch("message_watcher.runtime.emit"),
        ):
            db = Path(d) / "test.db"
            with StateStore(db) as state:
                state.finish_baseline("gchat")
            build.return_value.provider = "gchat"
            watch.return_value.poll_once.side_effect = [
                DeliveryUncertain(),
                CursorNotFound(),
                CursorNotFound(),
            ]
            stop, wake = Mock(), Mock()
            stop.is_set.side_effect = [False, False, False, True]
            wake.wait.return_value = False
            operate(
                "run",
                "team",
                {"provider": "gchat", "interval": "2m"},
                {"provider": "desktop"},
                {},
                db,
                Mock(once=False),
                stop,
                wake,
                None,
            )
            self.assertEqual(
                [c.args[0] for c in wake.wait.call_args_list], [120, 120, 120]
            )
            stop.wait.assert_not_called()

    def test_provider_cooldown_still_blocks_wakes(self):
        from message_watcher.runtime import operate
        from message_watcher.sources import SourceRateLimit
        from message_watcher.state import StateStore
        from unittest.mock import Mock

        with (
            tempfile.TemporaryDirectory() as d,
            patch("message_watcher.runtime.build_source") as build,
            patch("message_watcher.runtime.build_watcher") as watch,
            patch("message_watcher.runtime.emit"),
        ):
            db = Path(d) / "test.db"
            with StateStore(db) as state:
                state.finish_baseline("gchat")
            build.return_value.provider = "gchat"
            watch.return_value.poll_once.side_effect = SourceRateLimit(600)
            stop, wake = Mock(), Mock()
            stop.is_set.side_effect = [False, True]
            operate(
                "run",
                "team",
                {"provider": "gchat", "interval": "2m"},
                {"provider": "desktop"},
                {},
                db,
                Mock(once=False),
                stop,
                wake,
                None,
            )
            stop.wait.assert_called_once_with(600)
            wake.wait.assert_not_called()

    def test_cursor_and_claude_digest(self):
        from message_watcher.destinations import make_destination
        from message_watcher.claude_channel import serve
        from message_watcher.core import Alert, Message
        import io

        alert = Alert(
            "e",
            "gchat",
            "x",
            "Sample",
            ["1"],
            [Message("1", sender="Jo", text="hello")],
        )
        with (
            patch.dict(os.environ, URL="https://example.invalid", TOKEN="stub"),
            patch("message_watcher.destinations.http.client.HTTPSConnection") as conn,
        ):
            client = conn.return_value
            client.getresponse.return_value.status = 202
            make_destination(
                dict(provider="cursor", url_env="URL", token_env="TOKEN")
            ).notify_batch([alert])
            data = json.loads(client.request.call_args.args[2])
            self.assertEqual(
                data["events"][0]["messages"], [{"from": "Jo", "text": "hello"}]
            )
        with tempfile.TemporaryDirectory() as d:
            socket = Path(d) / "relay.sock"
            sink = make_destination(
                dict(provider="claude_code", socket_path=str(socket))
            )

            def inputs():
                yield '{"method":"notifications/initialized"}'
                sink.notify_batch([alert])

            output = io.StringIO()
            serve(socket, inputs(), output)
            content = json.loads(output.getvalue())["params"]["content"]
            self.assertEqual(content.splitlines()[1:], ["GChat | Sample", "Jo: hello"])
