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
#   FAKE_SLOW_LIST=S    take S seconds to answer tools/list
#   FAKE_GATE_DIR=dir   on initialize write init-<pid> and wait while hold-init exists;
#                       after stdin EOF write eof-<pid> and wait until release-old exists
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
    gate = os.environ.get("FAKE_GATE_DIR")
    def wait_while(cond, limit=15):
        t = time.time()
        while cond() and time.time() - t < limit:
            time.sleep(0.02)
    tools = [{"name": n, "inputSchema": {"type": "object"}} for n in os.environ.get("FAKE_TOOLS", "echo").split(",")]
    def send(m):
        sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
    for line in sys.stdin:
        m = json.loads(line)
        meth, mid = m.get("method"), m.get("id")
        if meth == "initialize":
            time.sleep(float(os.environ.get("FAKE_SLOW_INIT", "0")))
            if gate:
                open(os.path.join(gate, f"init-{os.getpid()}"), "w").close()
                wait_while(lambda: os.path.exists(os.path.join(gate, "hold-init")))
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": m["params"]["protocolVersion"],
                  "capabilities": {"tools": {"listChanged": True}}, "serverInfo": {"name": "fake", "version": "1"}}})
        elif meth == "tools/list":
            time.sleep(float(os.environ.get("FAKE_SLOW_LIST", "0")))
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
    if gate:
        open(os.path.join(gate, f"eof-{os.getpid()}"), "w").close()
        wait_while(lambda: not os.path.exists(os.path.join(gate, "release-old")))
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

    def send_request(self, method, params=None, rid=None):
        if rid is None:
            self.next_id += 1
            rid = self.next_id
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params is not None else {})})
        return rid

    def request(self, method, params=None, timeout=10, rid=None):
        return self.wait(self.send_request(method, params, rid), timeout)

    def wait(self, rid, timeout=10, auto_roots=True):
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

    def kill(self):
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait(timeout=10)
        for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                f.close()
            except OSError:
                pass


def wait_for(cond, timeout):
    t = time.time()
    while not cond():
        if time.time() - t > timeout:
            raise AssertionError("condition not reached")
        time.sleep(0.02)


def alive(pid):
    """Linux-only (/proc): a zombie counts as dead."""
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


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs Linux /proc")
class LazyMcpTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        (self.tmp / "fake.py").write_text(FAKE_SERVER)
        self.clients = []

    def tearDown(self):
        gate = self.tmp / "gate"
        if gate.is_dir():
            (gate / "release-old").touch()
            (gate / "hold-init").unlink(missing_ok=True)
        for c in self.clients:
            c.kill()
        for pid in self.clients[0].pids() if self.clients else []:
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
        c.request("ping")  # wait() raises on any message with an id we did not ask for

    def test_late_internal_reply_is_dropped(self):
        # The startup tools/list refresh times out (1 s) and its reply arrives later (2 s).
        self.warm_cache()
        c = self.client(["--start-timeout", "1"], env={"FAKE_SLOW_LIST": "2"})
        c.connect()
        self.assertIn("result", c.request("tools/call", {"name": "echo", "arguments": {}}))
        time.sleep(1.5)
        self.assertEqual(c.request("ping")["result"], {})  # wait() raises on a leaked internal reply

    def test_client_ids_that_look_like_ours(self):
        c = self.client()
        c.connect()  # cold: the proxy issued its own initialize to the server
        self.assertEqual(c.request("ping", rid="lazy-mcp-1")["result"], {})
        self.assertIn("result", c.request("tools/call", {"name": "echo", "arguments": {}}, rid="lazy-mcp-i1"))

    def test_idle_restart_while_old_instance_lingers(self):
        # The idle-stopped instance A exits while its replacement B is still initializing; B and its
        # call must be unaffected.
        self.warm_cache()
        gate = self.tmp / "gate"
        gate.mkdir()
        c = self.client(["--idle-timeout", "1"], env={"FAKE_GATE_DIR": str(gate)})
        c.connect()
        first = c.request("tools/call", {"name": "echo", "arguments": {}})["result"]["content"][0]["text"]
        a = c.pids()[0]
        wait_for(lambda: (gate / f"eof-{a}").exists(), 10)  # idle stop reached A; A lingers
        (gate / "hold-init").touch()
        rid = c.send_request("tools/call", {"name": "echo", "arguments": {}})
        wait_for(lambda: len(c.pids()) == 2 and (gate / f"init-{c.pids()[1]}").exists(), 10)
        (gate / "release-old").touch()
        wait_for(lambda: not alive(a), 10)
        time.sleep(0.3)  # let the proxy process A's EOF
        (gate / "hold-init").unlink()
        r = c.wait(rid)
        self.assertIn("result", r, c.stderr)
        self.assertNotEqual(r["result"]["content"][0]["text"], first)
        self.assertIn("result", c.request("tools/call", {"name": "echo", "arguments": {}}))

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
