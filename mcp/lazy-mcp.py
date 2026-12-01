#!/usr/bin/env python3
"""lazy-mcp — start a stdio MCP server only when it is actually used.

pi (like most MCP clients) spawns every enabled stdio server at session start,
even if the session never touches it.  This proxy stands in for the real
server: it answers the connect-time handshake (`initialize`, `tools/list`, and
the other list methods, `ping`, `logging/setLevel`) from a cache, and spawns
the real server on the first request it cannot answer (typically a
`tools/call`).  From then on it is a transparent pipe.

    lazy-mcp.py [--idle-timeout SECS] [--key-env NAME]... -- <server command...>

* Cache: ~/.cache/lazy-mcp/<hash>.json, keyed by the server command, the
  size/mtime of any argv element that is an existing file (so a rebuilt
  `dist/index.js` invalidates it) and the values of `--key-env` variables;
  entries are further partitioned by the client's initialize parameters.
  On a cache miss the server is started eagerly (once) to fill the cache.
* Only "pristine" list results — obtained before any state-changing request
  hit that server instance — are cached.  Whenever the server (re)starts, the
  lists the client has seen are re-fetched and `notifications/*/list_changed`
  is sent if they differ, so a stale cache costs one list refresh.
* `--idle-timeout SECS` stops the real server after SECS without traffic and
  nothing in flight; the next request restarts it.  Only use this for servers
  that keep no session state you care about.
* If the server dies, its in-flight requests get an error and the next request
  restarts it.
* Client input is never blocked by a starting server: messages are queued
  until the server's handshake is done.

Stdlib only; ~20 MB RSS while idle.  Not suitable for servers whose tools
depend on the working directory (the cache is shared across directories).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

LIST_METHODS = {
    "tools/list": "notifications/tools/list_changed",
    "prompts/list": "notifications/prompts/list_changed",
    "resources/list": "notifications/resources/list_changed",
    "resources/templates/list": "notifications/resources/list_changed",
}
# Requests that do not change server state (a server instance stays "pristine").
PASSIVE_METHODS = {"initialize", "ping", "logging/setLevel", *LIST_METHODS}

DEFAULT_INIT_PARAMS = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "lazy-mcp", "version": "1"},
}
# Ids the proxy puts on the wire itself (its own requests to the server, and server->client requests
# re-labelled so that ids reused across server restarts cannot be confused): unique per process.
WIRE_PREFIX = f"lazy-mcp-{uuid.uuid4().hex[:12]}-"


def log(msg: str) -> None:
    try:
        sys.stderr.write(f"lazy-mcp: {msg}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def id_key(msg_id) -> str:
    return dumps(msg_id)


def init_key(params) -> str:
    """The whole initialize params: anything in them may shape the server's answer and lists."""
    return hashlib.sha256(dumps(params).encode()).hexdigest()[:16]


def list_key(ikey: str, method: str, params) -> str:
    p = dict(params) if isinstance(params, dict) else ({} if params is None else {"": params})
    meta = p.get("_meta")
    if isinstance(meta, dict) and "progressToken" in meta:
        meta = {k: v for k, v in meta.items() if k != "progressToken"}
        p["_meta"] = meta
        if not meta:
            del p["_meta"]
    return f"{ikey}\n{method} {dumps(p)}"


def parse_list_key(key: str) -> tuple[str, dict | None]:
    _, rest = key.split("\n", 1)
    method, _, params = rest.partition(" ")
    return method, (json.loads(params) or None)


class Cache:
    def __init__(self, path: Path, identity: str):
        self.path = path
        self.identity = identity
        self.init: dict[str, dict] = {}
        self.lists: dict[str, object] = {}
        try:
            data = json.loads(path.read_text())
            if data.get("identity") == identity:
                self.init = data.get("initialize", {})
                self.lists = data.get("lists", {})
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        data = {"identity": self.identity, "initialize": self.init, "lists": self.lists}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".tmp{os.getpid()}.{threading.get_ident()}")
            tmp.write_text(json.dumps(data, indent=1))
            os.replace(tmp, self.path)
        except OSError as e:
            log(f"cannot write cache {self.path}: {e}")


class Child:
    """One running instance of the real server, with its own request bookkeeping."""

    def __init__(self, cmd: list[str]):
        # Same process group as the proxy, so a client's group kill reaches it too.
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None, bufsize=0)
        self.write_lock = threading.Lock()
        self.pristine = True
        self.stopping = False  # we asked it to stop; its exit is not an error
        self.ready = False  # handshake finished successfully; client traffic flows directly
        self.pending: list = []  # client messages queued until ready: (msg, raw) or ("init-reply", id)
        self.inflight: dict[str, tuple[object, str | None]] = {}  # client request id -> (raw id, list key)
        self.internal: dict[str, tuple[threading.Event, dict]] = {}  # our requests still waited for
        self.internal_ids: set[str] = set()  # every id we issued; late replies are dropped, never leaked
        self.server_reqs: set[str] = set()  # server->client requests awaiting the client's reply
        self.next_internal = 0

    def send(self, msg) -> bool:
        data = (msg if isinstance(msg, bytes) else json.dumps(msg, separators=(",", ":")).encode()) + b"\n"
        with self.write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def stop(self) -> None:
        self.stopping = True
        # A writer may be stuck on a full pipe (or be the thread a signal handler interrupted):
        # don't wait for it, go straight to signals.
        if self.write_lock.acquire(timeout=1):
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            finally:
                self.write_lock.release()
        for sig in (None, signal.SIGTERM, signal.SIGKILL):
            if sig is not None:
                try:
                    self.proc.send_signal(sig)
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=5)
                return
            except subprocess.TimeoutExpired:
                continue


class Proxy:
    def __init__(self, cmd: list[str], cache: Cache, idle_timeout: float, start_timeout: float):
        self.cmd = cmd
        self.cache = cache
        self.idle_timeout = idle_timeout
        self.start_timeout = start_timeout
        self.lock = threading.RLock()
        self.out_lock = threading.Lock()
        self.child: Child | None = None  # the current instance
        self.children: set[Child] = set()  # every instance not yet reaped (current + retiring)
        self.server_reqs: dict[str, tuple[Child, object]] = {}  # wire id -> (instance, its original id)
        self.next_wire = 0
        self.shutting_down = False
        self.shutdown_owner: int | None = None
        self.shutdown_done = threading.Event()
        self.client_init: dict | None = None
        self.answered: dict | None = None  # initialize result the client got
        self.log_level: dict | None = None
        self.last_sent: dict[str, object] = {}  # list key -> last result the client saw
        self.last_activity = time.monotonic()

    @property
    def ikey(self) -> str:
        return init_key(self.client_init or DEFAULT_INIT_PARAMS)

    # ---- output to the client -------------------------------------------------
    def to_client(self, msg) -> None:
        data = (msg if isinstance(msg, bytes) else json.dumps(msg, separators=(",", ":")).encode()) + b"\n"
        with self.out_lock:
            try:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            except (OSError, ValueError):
                pass  # client gone; stdin EOF will shut us down

    def respond(self, msg_id, result) -> None:
        self.to_client({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def respond_error(self, msg_id, message: str, code: int = -32603) -> None:
        self.to_client({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})

    # ---- child lifecycle ------------------------------------------------------
    def start_child(self) -> Child:
        """Spawn a new instance (lock held). Its handshake runs in a separate thread."""
        log(f"starting {' '.join(self.cmd)}")
        child = Child(self.cmd)
        self.child = child
        self.children.add(child)
        self.last_activity = time.monotonic()
        threading.Thread(target=self.read_child, args=(child,), daemon=True).start()
        threading.Thread(target=self.startup, args=(child,), daemon=True).start()
        return child

    def internal_request(self, child: Child, method: str, params) -> dict | None:
        """Send our own request to `child` and wait for its reply (never from the client-reader thread)."""
        with self.lock:
            child.next_internal += 1
            rid = f"{WIRE_PREFIX}i{child.next_internal}"
            k = id_key(rid)
            ev, box = threading.Event(), {}
            child.internal[k] = (ev, box)
            child.internal_ids.add(k)
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        ok = child.send(msg) and ev.wait(self.start_timeout)
        with self.lock:
            child.internal.pop(k, None)
        return box.get("msg") if ok else None

    def startup(self, child: Child) -> None:
        error = None
        try:
            params = self.client_init or DEFAULT_INIT_PARAMS
            resp = self.internal_request(child, "initialize", params)
            if resp is None or "result" not in resp:
                raise RuntimeError(f"server failed to initialize: {(resp or {}).get('error') or 'no response'}")
            result = resp["result"]
            ikey = init_key(params)
            self.cache.init[ikey] = result
            if self.answered is not None and result.get("protocolVersion") != self.answered.get("protocolVersion"):
                log(f"server negotiated {result.get('protocolVersion')}, client was told "
                    f"{self.answered.get('protocolVersion')} from cache; exiting so the client reconnects")
                self.cache.save()
                self.shutdown(1)
                return
            with self.lock:
                if self.answered is None:
                    self.answered = result
            child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            if self.log_level is not None:
                self.internal_request(child, "logging/setLevel", self.log_level)
            self.refresh_lists(child)
            self.cache.save()
        except Exception as e:  # noqa: BLE001 — any start failure is reported to the queued requests
            error = str(e)
            log(error)
        if error is None:
            # Drain the queue without holding the lock while writing (a full pipe must not block the
            # child reader). Messages arriving meanwhile still queue, so ordering is preserved;
            # `ready` flips only once the queue is empty.
            while True:
                with self.lock:
                    pending, child.pending = child.pending, []
                    if not pending:
                        child.ready = True
                        return
                for item in pending:
                    try:
                        if item[0] == "init-reply":
                            self.respond(item[1], self.answered)
                        else:
                            self.send_to(child, *item)
                    except Exception as e:  # noqa: BLE001 — one bad message must not strand the queue
                        log(f"cannot forward queued message: {e}")
                        if isinstance(item[0], dict) and "id" in item[0] and "method" in item[0]:
                            self.respond_error(item[0]["id"], f"lazy-mcp: {e}")
        with self.lock:
            pending, child.pending = child.pending, []
            if self.child is child:
                self.child = None
        child.stop()
        for item in pending:
            if item[0] == "init-reply":
                self.respond_error(item[1], f"lazy-mcp: {error or 'server exited during startup'}")
            elif isinstance(item[0], dict) and "id" in item[0] and "method" in item[0]:
                self.respond_error(item[0]["id"], f"lazy-mcp: {error or 'server exited during startup'}")

    def refresh_lists(self, child: Child) -> None:
        """Re-fetch every list the client has seen; notify it of changes and refresh the cache."""
        notify: set[str] = set()
        for key in list(self.last_sent):
            method, params = parse_list_key(key)
            resp = self.internal_request(child, method, params)
            if resp is None:  # timeout or transport trouble: keep what we have
                continue
            if "result" in resp:
                self.cache.lists[key] = resp["result"]
                if resp["result"] != self.last_sent[key]:
                    self.last_sent[key] = resp["result"]
                    notify.add(LIST_METHODS[method])
            else:  # a definitive error: the cached answer is no longer valid
                self.cache.lists.pop(key, None)
                self.last_sent.pop(key, None)
                notify.add(LIST_METHODS[method])
        for n in sorted(notify):
            log(f"list changed after start, sending {n}")
            self.to_client({"jsonrpc": "2.0", "method": n})

    def read_child(self, child: Child) -> None:
        for line in child.proc.stdout:
            line = line.rstrip(b"\r\n")
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                log(f"non-JSON line from server: {line[:200]!r}")
                continue
            with self.lock:
                self.last_activity = time.monotonic()
                if isinstance(msg, dict) and "id" in msg and "method" not in msg:  # a response
                    k = id_key(msg["id"])
                    if k in child.internal:
                        ev, box = child.internal[k]
                        box["msg"] = msg
                        ev.set()
                        continue
                    if k in child.internal_ids:
                        continue  # late reply to our own timed-out request
                    entry = child.inflight.pop(k, None)
                    if entry is None:
                        log(f"dropping response to unknown id {msg['id']!r}")
                        continue
                    if entry[1] and "result" in msg:
                        self.last_sent[entry[1]] = msg["result"]
                        if child.pristine:
                            self.cache.lists[entry[1]] = msg["result"]
                            self.cache.save()
                    elif entry[1] and self.cache.lists.pop(entry[1], None) is not None:
                        self.cache.save()  # the server now rejects what we had cached
                elif isinstance(msg, dict) and "id" in msg:  # a request from the server to the client
                    # Re-label it: ids may repeat across server instances on our one client connection.
                    self.next_wire += 1
                    wid = f"{WIRE_PREFIX}s{self.next_wire}"
                    child.server_reqs.add(wid)
                    self.server_reqs[wid] = (child, msg["id"])
                    line = json.dumps({**msg, "id": wid}, separators=(",", ":")).encode()
            self.to_client(line)
        code = child.proc.wait()
        with self.lock:
            if self.child is child:
                self.child = None
            self.children.discard(child)
            failed = list(child.inflight.values())
            child.inflight.clear()
            for ev, _ in child.internal.values():
                ev.set()
            for wid in child.server_reqs:
                self.server_reqs.pop(wid, None)
            child.server_reqs.clear()
        if not child.stopping:
            log(f"server exited with code {code}")
        for raw_id, _ in failed:
            self.respond_error(raw_id, f"MCP server exited (code {code}); retry to restart it")

    def idle_loop(self) -> None:
        while True:
            time.sleep(max(1.0, min(self.idle_timeout / 4, 30)))
            with self.lock:
                child = self.child
                idle = (child is not None and child.ready and not child.pending and not child.inflight
                        and not child.server_reqs and time.monotonic() - self.last_activity > self.idle_timeout)
                if idle:
                    self.child = None
                    child.stopping = True
            if idle:
                log(f"idle for {self.idle_timeout:.0f}s, stopping server")
                child.stop()

    # ---- client messages ------------------------------------------------------
    def send_to(self, child: Child, msg, raw: bytes) -> None:
        """Forward a client message to a ready child (lock may or may not be held)."""
        is_request = isinstance(msg, dict) and "id" in msg and "method" in msg
        with self.lock:
            self.last_activity = time.monotonic()
            if not isinstance(msg, dict) or (is_request and msg["method"] not in PASSIVE_METHODS):
                child.pristine = False  # batches are opaque: assume they change state
            if is_request:
                lk = list_key(self.ikey, msg["method"], msg.get("params")) if msg["method"] in LIST_METHODS else None
                child.inflight[id_key(msg["id"])] = (msg["id"], lk)
        if not child.send(raw) and is_request:
            with self.lock:  # the reader's EOF sweep may have answered it already
                removed = child.inflight.pop(id_key(msg["id"]), None)
            if removed:
                self.respond_error(msg["id"], "lazy-mcp: MCP server is not running; retry to restart it")

    def dispatch(self, msg, raw: bytes | None, init_reply_id=None) -> None:
        """Send to the current child, starting one (and queueing until it is ready) if needed."""
        with self.lock:
            child = self.child
            if self.shutting_down:
                if init_reply_id is not None or (isinstance(msg, dict) and "id" in msg and "method" in msg):
                    self.respond_error(init_reply_id if init_reply_id is not None else msg["id"], "lazy-mcp: shutting down")
                return
            if child is None:
                try:
                    child = self.start_child()
                except OSError as e:
                    log(f"cannot start server: {e}")
                    rid = init_reply_id if init_reply_id is not None else (msg.get("id") if isinstance(msg, dict) else None)
                    if init_reply_id is not None or (isinstance(msg, dict) and "id" in msg and "method" in msg):
                        self.respond_error(rid, f"lazy-mcp: cannot start server: {e}")
                    return
            if not child.ready:
                child.pending.append(("init-reply", init_reply_id) if init_reply_id is not None else (msg, raw))
                return
        if init_reply_id is not None:
            self.respond(init_reply_id, self.answered)
        else:
            self.send_to(child, msg, raw)

    def handle(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            self.to_client({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        with self.lock:
            self.last_activity = time.monotonic()
            child = self.child
        if not isinstance(msg, dict):  # JSON-RPC batch (old protocol versions): opaque pass-through
            self.dispatch(msg, raw)
            return
        method = msg.get("method")
        if method is None:  # the client's reply to a server->client request: route to the asking instance
            wid = msg.get("id")
            with self.lock:
                entry = self.server_reqs.pop(wid, None) if isinstance(wid, str) else None
                if entry:
                    entry[0].server_reqs.discard(wid)
            if entry:
                entry[0].send({**msg, "id": entry[1]})
            else:
                log(f"dropping reply to unknown server request {wid!r}")
            return
        if "id" not in msg:  # notification
            if method != "notifications/initialized" and child is not None:
                self.dispatch(msg, raw)
            return
        msg_id, params = msg["id"], msg.get("params")
        if method == "initialize":
            self.client_init = params or DEFAULT_INIT_PARAMS
            cached = self.cache.init.get(self.ikey)
            if child is None and cached is not None:
                self.answered = cached
                self.respond(msg_id, cached)
            else:
                self.dispatch(None, None, init_reply_id=msg_id)
            return
        if child is None:
            if method == "ping":
                self.respond(msg_id, {})
                return
            if method == "logging/setLevel":
                self.log_level = params
                self.respond(msg_id, {})
                return
            if method in LIST_METHODS:
                key = list_key(self.ikey, method, params)
                if key in self.cache.lists:
                    self.last_sent[key] = self.cache.lists[key]
                    self.respond(msg_id, self.cache.lists[key])
                    return
        self.dispatch(msg, raw)

    def run(self) -> None:
        if self.idle_timeout > 0:
            threading.Thread(target=self.idle_loop, daemon=True).start()
        for line in sys.stdin.buffer:
            line = line.strip()
            if line:
                self.handle(line)
        self.shutdown()

    def shutdown(self, code: int = 0) -> None:
        """Single owner: the first caller stops and reaps every instance, then exits.

        A later caller on another thread waits for the owner; a re-entrant call on the owner's own
        thread (a signal handler interrupting it) returns so the owner can finish."""
        me = threading.get_ident()
        with self.lock:
            owner = self.shutdown_owner
            if owner is None:
                self.shutting_down = True  # dispatch() refuses to start new instances from now on
                self.shutdown_owner = me
                children = list(self.children)
                self.child = None
        if owner is not None:
            if owner != me:
                self.shutdown_done.wait(40)
                os._exit(code)
            return
        for c in children:
            c.stop()
        self.shutdown_done.set()
        os._exit(code)


def identity_of(cmd: list[str], key_env: list[str]) -> str:
    files = {}
    for a in cmd:
        try:
            if os.path.isfile(a):
                st = os.stat(a)
                files[a] = [st.st_size, st.st_mtime_ns]
        except OSError:
            pass
    # Not the cwd: clients spawn servers in each session's directory, which would defeat the cache.
    return hashlib.sha256(dumps({"cmd": cmd, "files": files, "env": {k: os.environ.get(k) for k in key_env}}).encode()).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--idle-timeout", type=float, default=0, help="stop the server after SECS idle (default: never)")
    ap.add_argument("--start-timeout", type=float, default=60, help="seconds to wait for each startup request")
    ap.add_argument("--key-env", action="append", default=[], help="env var whose value is part of the cache key")
    ap.add_argument("--cache", help="cache file (default: ~/.cache/lazy-mcp/<hash>.json)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        ap.error("missing server command after --")
    identity = identity_of(cmd, a.key_env)
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "lazy-mcp"
    cache_path = Path(a.cache) if a.cache else cache_dir / f"{identity[:16]}.json"
    proxy = Proxy(cmd, Cache(cache_path, identity), a.idle_timeout, a.start_timeout)
    signal.signal(signal.SIGTERM, lambda *_: proxy.shutdown(0))
    signal.signal(signal.SIGINT, lambda *_: proxy.shutdown(0))
    proxy.run()


if __name__ == "__main__":
    main()
