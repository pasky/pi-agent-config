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
  `dist/index.js` invalidates it) and the values of `--key-env` variables.
  On a cache miss the server is started eagerly (once) to fill the cache.
* Only "pristine" list results — obtained before any state-changing request
  hit that server instance — are cached.  Whenever the server (re)starts, the
  lists the client has seen are re-fetched and `notifications/*/list_changed`
  is sent if they differ, so a stale cache costs one list refresh, nothing else.
* `--idle-timeout SECS` stops the real server after SECS without traffic and
  no in-flight requests; the next request restarts it.  Only use this for
  servers that keep no session state you care about.
* If the server dies, in-flight requests get an error and the next request
  restarts it.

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


def log(msg: str) -> None:
    sys.stderr.write(f"lazy-mcp: {msg}\n")
    sys.stderr.flush()


def id_key(msg_id) -> str:
    return json.dumps(msg_id, sort_keys=True)


def list_key(method: str, params) -> str:
    p = dict(params or {})
    p.pop("_meta", None)
    return method + " " + json.dumps(p, sort_keys=True, separators=(",", ":"))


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
            tmp = self.path.with_suffix(f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(data, indent=1))
            os.replace(tmp, self.path)
        except OSError as e:
            log(f"cannot write cache {self.path}: {e}")


class Child:
    """One running instance of the real server."""

    def __init__(self, cmd: list[str]):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None, bufsize=0)
        self.write_lock = threading.Lock()
        self.pristine = True
        self.stopping = False  # we asked it to stop; its exit is not an error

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
        try:
            self.proc.stdin.close()
        except OSError:
            pass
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
        self.child: Child | None = None
        self.starting = False
        self.client_init: dict | None = None
        self.answered_version: str | None = None
        self.log_level: dict | None = None
        self.inflight: dict[str, tuple[object, str | None]] = {}  # client request id -> (raw id, list key)
        self.internal: dict[str, tuple[threading.Event, dict]] = {}
        self.next_internal = 0
        self.last_sent: dict[str, object] = {}  # list key -> last result the client saw
        self.last_activity = time.monotonic()

    # ---- output to the client -------------------------------------------------
    def to_client(self, msg) -> None:
        data = (msg if isinstance(msg, bytes) else json.dumps(msg, separators=(",", ":")).encode()) + b"\n"
        with self.out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def respond(self, msg_id, result) -> None:
        self.to_client({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def respond_error(self, msg_id, message: str, code: int = -32603) -> None:
        self.to_client({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})

    # ---- internal requests to the child ----------------------------------------
    def internal_request(self, child: Child, method: str, params, timeout: float) -> dict | None:
        with self.lock:
            self.next_internal += 1
            rid = f"lazy-mcp-{self.next_internal}"
            ev, box = threading.Event(), {}
            self.internal[id_key(rid)] = (ev, box)
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        ok = child.send(msg) and ev.wait(timeout)
        with self.lock:
            self.internal.pop(id_key(rid), None)
        return box.get("msg") if ok else None

    # ---- child lifecycle ------------------------------------------------------
    def ensure_child(self) -> Child:
        """Return a running, initialized child; called only from the client-reader thread."""
        with self.lock:
            if self.child is not None:
                return self.child
            self.starting = True
        try:
            log(f"starting {' '.join(self.cmd)}")
            child = Child(self.cmd)
            with self.lock:
                self.child = child
                self.last_activity = time.monotonic()
            threading.Thread(target=self.read_child, args=(child,), daemon=True).start()
            params = self.client_init or DEFAULT_INIT_PARAMS
            resp = self.internal_request(child, "initialize", params, self.start_timeout)
            if resp is None or "result" not in resp:
                err = (resp or {}).get("error") or "no response"
                self.drop_child(child)
                raise RuntimeError(f"server failed to initialize: {err}")
            result = resp["result"]
            self.cache.init[params.get("protocolVersion", "")] = result
            if self.answered_version and result.get("protocolVersion") != self.answered_version:
                log(f"warning: answered protocol {self.answered_version} from cache, server says {result.get('protocolVersion')}")
            self.answered_version = result.get("protocolVersion")
            child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            if self.log_level is not None:
                self.internal_request(child, "logging/setLevel", self.log_level, self.start_timeout)
            self.refresh_lists(child)
            self.cache.save()
            return child
        finally:
            with self.lock:
                self.starting = False

    def refresh_lists(self, child: Child) -> None:
        """Re-fetch every list the client has seen; notify it of changes and refresh the cache."""
        notify: set[str] = set()
        for key in list(self.last_sent):
            method, _, params = key.partition(" ")
            resp = self.internal_request(child, method, json.loads(params) or None, self.start_timeout)
            if resp is None or "result" not in resp:
                continue
            result = resp["result"]
            self.cache.lists[key] = result
            if result != self.last_sent[key]:
                self.last_sent[key] = result
                notify.add(LIST_METHODS[method])
        for n in sorted(notify):
            log(f"list changed after start, sending {n}")
            self.to_client({"jsonrpc": "2.0", "method": n})

    def drop_child(self, child: Child) -> None:
        with self.lock:
            if self.child is child:
                self.child = None
        child.stop()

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
                if isinstance(msg, dict) and "id" in msg and "method" not in msg:
                    k = id_key(msg["id"])
                    if k in self.internal:
                        ev, box = self.internal[k]
                        box["msg"] = msg
                        ev.set()
                        continue
                    entry = self.inflight.pop(k, None)
                    if entry and entry[1] and "result" in msg:
                        self.last_sent[entry[1]] = msg["result"]
                        if child.pristine:
                            self.cache.lists[entry[1]] = msg["result"]
                            self.cache.save()
            self.to_client(line)
        # EOF: the server exited
        code = child.proc.wait()
        with self.lock:
            if self.child is child:
                self.child = None
            failed = list(self.inflight.values()) if not child.stopping else []
            self.inflight.clear()
            for ev, _ in self.internal.values():
                ev.set()
        if not child.stopping:
            log(f"server exited with code {code}")
        for raw_id, _ in failed:
            self.respond_error(raw_id, f"MCP server exited (code {code}); retry to restart it")

    def idle_loop(self) -> None:
        while True:
            time.sleep(max(1.0, min(self.idle_timeout / 4, 30)))
            with self.lock:
                child = self.child
                idle = (child is not None and not self.starting and not self.inflight
                        and time.monotonic() - self.last_activity > self.idle_timeout)
                if idle:
                    self.child = None
                    child.stopping = True
            if idle:
                log(f"idle for {self.idle_timeout:.0f}s, stopping server")
                child.stop()

    # ---- client messages ------------------------------------------------------
    def forward(self, msg, raw: bytes) -> None:
        msg_id = msg.get("id")
        method = msg.get("method", "")
        try:
            child = self.ensure_child()
        except Exception as e:  # noqa: BLE001 — report any start failure to the client
            log(str(e))
            self.respond_error(msg_id, f"lazy-mcp: {e}")
            return
        with self.lock:
            if method not in PASSIVE_METHODS:
                child.pristine = False
            self.inflight[id_key(msg_id)] = (msg_id, list_key(method, msg.get("params")) if method in LIST_METHODS else None)
            self.last_activity = time.monotonic()
        if not child.send(raw):
            with self.lock:
                self.inflight.pop(id_key(msg_id), None)
            self.respond_error(msg_id, "lazy-mcp: MCP server is not running; retry to restart it")

    def handle(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            self.to_client({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        with self.lock:
            self.last_activity = time.monotonic()
            child = self.child
        if not isinstance(msg, dict):  # JSON-RPC batch (old protocol versions): no caching, just pass through
            self.ensure_child().send(raw)
            return
        method = msg.get("method")
        if method is None:  # a response to a request the server sent
            if child:
                child.send(raw)
            return
        if "id" not in msg:  # notification
            if method != "notifications/initialized" and child:
                child.send(raw)
            return
        msg_id, params = msg["id"], msg.get("params")
        if method == "initialize":
            self.client_init = params or DEFAULT_INIT_PARAMS
            cached = self.cache.init.get(self.client_init.get("protocolVersion", ""))
            if child is None and cached is not None:
                self.answered_version = cached.get("protocolVersion")
                self.respond(msg_id, cached)
                return
            try:
                self.ensure_child()
            except Exception as e:  # noqa: BLE001
                self.respond_error(msg_id, f"lazy-mcp: {e}")
                return
            self.respond(msg_id, self.cache.init[self.client_init.get("protocolVersion", "")])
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
                key = list_key(method, params)
                if key in self.cache.lists:
                    self.last_sent[key] = self.cache.lists[key]
                    self.respond(msg_id, self.cache.lists[key])
                    return
        self.forward(msg, raw)

    def run(self) -> None:
        if self.idle_timeout > 0:
            threading.Thread(target=self.idle_loop, daemon=True).start()
        for line in sys.stdin.buffer:
            line = line.strip()
            if line:
                self.handle(line)
        self.shutdown()

    def shutdown(self, *_):
        with self.lock:
            child, self.child = self.child, None
        if child:
            child.stop()
        os._exit(0)


def identity_of(cmd: list[str], key_env: list[str]) -> str:
    files = {}
    for a in cmd:
        try:
            st = os.stat(a)
            if os.path.isfile(a):
                files[a] = [st.st_size, st.st_mtime_ns]
        except OSError:
            pass
    # Not the cwd: clients spawn servers in each session's directory, which would defeat the cache.
    blob = json.dumps({"cmd": cmd, "files": files, "env": {k: os.environ.get(k) for k in key_env}}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--idle-timeout", type=float, default=0, help="stop the server after SECS idle (default: never)")
    ap.add_argument("--start-timeout", type=float, default=60, help="seconds to wait for the server to initialize")
    ap.add_argument("--key-env", action="append", default=[], help="env var whose value is part of the cache key")
    ap.add_argument("--cache", help="cache file (default: ~/.cache/lazy-mcp/<hash>.json)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        ap.error("missing server command after --")
    identity = identity_of(cmd, a.key_env)
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "lazy-mcp"
    cache_path = Path(a.cache) if a.cache else cache_dir / f"{identity[:16]}.json"
    proxy = Proxy(cmd, Cache(cache_path, identity), a.idle_timeout, a.start_timeout)
    signal.signal(signal.SIGTERM, proxy.shutdown)
    signal.signal(signal.SIGINT, proxy.shutdown)
    proxy.run()


if __name__ == "__main__":
    main()
