"""Exercise the real CLI with a local read server and fake desktop executable."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SERVER = """
import json, sys
from pathlib import Path
for line in sys.stdin:
    req=json.loads(line)
    if 'id' not in req: continue
    method=req.get('params',{}).get('name')
    rows=[{'name':'spaces/x/messages/old'}]
    if Path('fresh').exists():
        rows.insert(0,{'name':'spaces/x/messages/new','text':'UNTRUSTED-BODY'})
    data={'list_conversations':{'spaces':[{'name':'spaces/x','spaceType':'SPACE','displayName':'Demo'}]},
          'read_messages':{'messages':rows}, 'authenticated_account':{'subject':'example'}}
    result={'structuredContent':data[method]} if method else {}
    print(json.dumps({'id':req['id'],'result':result,'jsonrpc':'2.0'}),flush=True)
"""


class ProcessTest(unittest.TestCase):
    def test_foreground(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "server.py").write_text(SERVER)
            stub = root / "notify-send"
            stub.write_text('#!/bin/sh\necho "$@" >> received\n')
            stub.chmod(0o700)
            env = dict(
                os.environ,
                PATH=folder,
                PYTHONPATH=str(Path(__file__).resolve().parents[1]),
            )
            cmd = [sys.executable, "-B", "-m", "message_watcher"]

            def call(*args):
                return subprocess.check_output(
                    cmd + list(args), cwd=root, env=env, timeout=8
                )

            call(
                "setup",
                "--source",
                "gchat",
                "--space",
                "Demo",
                "--interval",
                "1s",
                "--destination",
                "desktop",
                "--mcp-command",
                json.dumps([sys.executable, "server.py"]),
            )
            call("baseline")
            receipt = root / "received"
            self.assertFalse(receipt.exists())
            (root / "fresh").touch()
            with subprocess.Popen(
                cmd + ["run"], cwd=root, env=env, stdout=subprocess.PIPE
            ) as proc:
                try:
                    for _ in range(100):
                        if receipt.exists():
                            break
                        time.sleep(0.05)
                    self.assertTrue(receipt.exists())
                finally:
                    proc.terminate()
                    output = proc.communicate(timeout=6)[0]
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn(b"UNTRUSTED-BODY", output)
            call("run", "--once")
            self.assertEqual(len(receipt.read_text().splitlines()), 1)
            for path in root.rglob("*.sqlite3*"):
                self.assertNotIn(b"UNTRUSTED-BODY", path.read_bytes())
