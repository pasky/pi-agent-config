"""Subprocess tests for lazy-mcp.py.  Run: uv run --no-project python -m unittest mcp/test_lazy_mcp.py"""
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROXY = HERE / "lazy-mcp.py"

# A minimal stdio MCP server. Behaviour knobs via env:
#   FAKE_ROOTS=1        ask the client roots/list before answering tools/list
#   FAKE_SLOW_EXIT=S    linger S seconds after stdin EOF
#   FAKE_SLOW_INIT=S    take S seconds to answer initialize
#   FAKE_IGNORE_TERM=1  ignore SIGTERM
#   FAKE_PIDFILE=path   append own pid
#   FAKE_TOOLS=a,b      tool names
FAKE_SERVER = textwrap.dedent(r"""
    import json, os, signal, sys, time
    if os.environ.get("FAKE_IGNORE_TERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if os.environ.get("FAKE_PIDFILE"):
        with open(os.environ["FAKE_PIDFILE"], "a") as f:
            f.write(f"{os.getpid()}\n")
    tools = [{"name": n, "inputSchema": {"type": "object"}} for n in os.environ.get("FAKE_TOOLS", "echo").split(",")]
    def send(m):
        sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
    for line in sys.stdin:
        m = json.loads(line)
        meth, mid = m.get("method"), m.get("id")
        if meth == "initialize":
            time.sleep(float(os.environ.get("FAKE_SLOW_INIT", "0")))
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": m["params"]["protocolVersion"],
                  "capabilities": {"tools": {"listChanged": True}}, "serverInfo": {"name": "fake", "version": "1"}}})
        elif meth == "tools/list":
            if os.environ.get("FAKE_ROOTS"):
                send({"jsonrpc": "2.0", "id": "srv-roots", "method": "roots/list"})
                reply = json.loads(sys.stdin.readline())
                assert reply.get("id") == "srv-roots" and "result" in reply, reply
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}})
        elif meth == "tools/call":
            if m["params"]["name"] == "die":
                os._exit(3)
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"pid {os.getpid()}"}]}})
        elif meth == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
    time.sleep(float(os.environ.get("FAKE_SLOW_EXIT", "0")))
""")

INIT = {"protocolVersion": "2025-06-18", "capabilities": {"roots": {}}, "clientInfo": {"name": "test", "version": "1"}}


class Client:
    def __init__(self, tmp: Path, extra_args=(), env=None):
        self.tmp = tmp
        self.pidfile = tmp / "pids"
        e = {**os.environ, "FAKE_PIDFILE": str(self.pidfile), **(env or {})}
        self.proc = subprocess.Popen(
            [sys.executable, str(PROXY), "--cache", str(tmp / "cache.json"), "--start-timeout", "5", *extra_args,
             "--", sys.executable, str(tmp / "fake.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e, start_new_session=True)
        self.q: queue.Queue = queue.Queue()
        self.stderr = b""
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        self.next_id = 0
        self.notifications: list = []

    def _read(self):
        for line in self.proc.stdout:
            self.q.put(json.loads(line))

    def _read_err(self):
        for line in self.proc.stderr:
            self.stderr += line

    def send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=10, auto_roots=True):
        self.next_id += 1
        rid = self.next_id
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params is not None else {})})
        deadline = time.time() + timeout
        while True:
            m = self.q.get(timeout=max(0.01, deadline - time.time()))
            if m.get("method") == "roots/list" and "id" in m and auto_roots:
                self.send({"jsonrpc": "2.0", "id": m["id"], "result": {"roots": []}})
            elif "method" in m:
                self.notifications.append(m)
            elif m.get("id") == rid:
                return m
            else:
                raise AssertionError(f"unexpected message {m}")

    def connect(self):
        r = self.request("initialize", INIT)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return r, self.request("tools/list", {})

    def pids(self):
        return [int(p) for p in self.pidfile.read_text().split()] if self.pidfile.exists() else []

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        self.proc.wait(timeout=20)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie is not alive for our purposes
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return False


class LazyMcpTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        (self.tmp / "fake.py").write_text(FAKE_SERVER)
        self.clients = []

    def tearDown(self):
        for c in self.clients:
            if c.proc.poll() is None:
                os.killpg(c.proc.pid, signal.SIGKILL)
        for pid in Client.pids(self.clients[0]) if self.clients else []:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
        self.tmpdir.cleanup()

    def client(self, *args, **kw):
        c = Client(self.tmp, *args, **kw)
        self.clients.append(c)
        return c

    def warm_cache(self, **kw):
        c = self.client(**kw)
        c.connect()
        c.close()
        self.assertEqual(len(c.pids()), 1)  # cold cache: started eagerly
        (self.tmp / "pids").unlink()

    def test_warm_connect_does_not_spawn_and_call_does(self):
        self.warm_cache()
        c = self.client()
        init, tools = c.connect()
        self.assertEqual(init["result"]["serverInfo"]["name"], "fake")
        self.assertEqual([t["name"] for t in tools["result"]["tools"]], ["echo"])
        self.assertEqual(c.request("ping")["result"], {})
        time.sleep(0.3)
        self.assertEqual(c.pids(), [])
        r = c.request("tools/call", {"name": "echo", "arguments": {}})
        self.assertIn("pid", r["result"]["content"][0]["text"])
        self.assertEqual(len(c.pids()), 1)
        c.close()
        self.assertFalse(alive(c.pids()[0]))

    def test_tool_list_drift_sends_list_changed(self):
        self.warm_cache()
        c = self.client(env={"FAKE_TOOLS": "echo,new"})
        c.connect()
        c.request("tools/call", {"name": "echo", "arguments": {}})
        c.request("ping")  # let the notification arrive
        self.assertIn("notifications/tools/list_changed", [n["method"] for n in c.notifications])
        self.assertEqual(len(c.request("tools/list", {})["result"]["tools"]), 2)

    def test_server_request_during_startup_refresh(self):
        # The server asks roots/list while the proxy refreshes tools/list at startup; the client's
        # reply must get through (no stall) and no internal id may leak to the client.
        self.warm_cache()
        c = self.client(env={"FAKE_ROOTS": "1"})
        c.connect()
        t = time.time()
        r = c.request("tools/call", {"name": "echo", "arguments": {}}, timeout=4)
        self.assertLess(time.time() - t, 3)
        self.assertIn("result", r)
        c.request("ping")
        self.assertFalse([m for m in c.notifications if str(m.get("id", "")).startswith("lazy-mcp-")])

    def test_idle_restart_while_old_instance_lingers(self):
        self.warm_cache()
        # The old instance exits (~2.5-3.5 s) while the replacement is still initializing (2.2-5.2 s).
        c = self.client(["--idle-timeout", "1"], env={"FAKE_SLOW_EXIT": "1.5", "FAKE_SLOW_INIT": "3"})
        c.connect()
        first = c.request("tools/call", {"name": "echo", "arguments": {}})["result"]["content"][0]["text"]
        time.sleep(2.2)  # idle stop fired (1-2 s); the old instance is still lingering
        r = c.request("tools/call", {"name": "echo", "arguments": {}})
        self.assertIn("result", r, c.stderr)
        self.assertNotEqual(r["result"]["content"][0]["text"], first)
        r = c.request("tools/call", {"name": "echo", "arguments": {}})
        self.assertIn("result", r, c.stderr)

    def test_crash_errors_inflight_then_restarts(self):
        self.warm_cache()
        c = self.client()
        c.connect()
        r = c.request("tools/call", {"name": "die", "arguments": {}})
        self.assertIn("error", r)
        r = c.request("tools/call", {"name": "echo", "arguments": {}})
        self.assertIn("result", r)
        self.assertEqual(len(c.pids()), 2)

    def test_shutdown_reaps_term_ignoring_child_despite_sigterm(self):
        self.warm_cache()
        c = self.client(env={"FAKE_IGNORE_TERM": "1", "FAKE_SLOW_EXIT": "30"})
        c.connect()
        c.request("tools/call", {"name": "echo", "arguments": {}})
        pid = c.pids()[0]
        c.proc.stdin.close()  # like pi: close stdin, then SIGTERM the group
        time.sleep(0.5)
        os.killpg(c.proc.pid, signal.SIGTERM)
        c.proc.wait(timeout=20)
        time.sleep(0.2)
        self.assertFalse(alive(pid))


if __name__ == "__main__":
    unittest.main()
