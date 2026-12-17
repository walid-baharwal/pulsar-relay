from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from typing import Any, Sequence


class RpcError(RuntimeError):
    pass


class RpcTimeout(RpcError):
    pass


class RpcRejected(RpcError):
    pass


class JsonRpcProcess:
    """Small stdio JSON-RPC client for the documented MCP and Codex transports."""

    def __init__(self, command: Sequence[str], *, cwd: str | None = None) -> None:
        self.process = subprocess.Popen(
            list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1, cwd=cwd,
        )
        self._next_id = 0
        self._write_lock = threading.Lock()
        self._incoming: queue.Queue[dict[str, Any] | BaseException] = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                packet = json.loads(line)
                # Discard streaming turn content immediately. Only RPC requests and
                # responses have IDs. No notification payload is needed by this client.
                if "id" in packet:
                    self._incoming.put(packet)
        except BaseException as exc:
            self._incoming.put(exc)
        finally:
            self._incoming.put(RpcError("RPC peer closed its output"))

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 60) -> Any:
        if self.process.stdin is None:
            raise RpcError("RPC process has no stdio pipes")
        with self._write_lock:
            self._next_id += 1
            request_id = self._next_id
            body = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                body["params"] = params
            self.process.stdin.write(json.dumps(body, separators=(",", ":")) + "\n")
            self.process.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RpcTimeout(f"RPC request timed out: {method}")
            try:
                packet = self._incoming.get(timeout=remaining)
            except queue.Empty:
                raise RpcTimeout(f"RPC request timed out: {method}") from None
            if isinstance(packet, BaseException):
                raise RpcError("RPC peer failed") from None
            if "method" in packet and "id" in packet:
                # This client does not grant approval to tools or local actions.
                with self._write_lock:
                    self.process.stdin.write(json.dumps({
                        "jsonrpc": "2.0", "id": packet["id"],
                        "error": {"code": -32000, "message": "Watcher does not handle approvals"},
                    }) + "\n")
                    self.process.stdin.flush()
                continue
            if packet.get("id") != request_id:
                continue
            if "error" in packet:
                # Do not print peer error text, which can contain private remote data.
                raise RpcRejected(f"RPC request failed ({packet['error'].get('code', 'unknown')})")
            return packet.get("result")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self.process.stdin is None:
            raise RpcError("RPC process has no stdin pipe")
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        with self._write_lock:
            self.process.stdin.write(json.dumps(body, separators=(",", ":")) + "\n")
            self.process.stdin.flush()

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        self._reader.join(timeout=1)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def __enter__(self) -> "JsonRpcProcess":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
