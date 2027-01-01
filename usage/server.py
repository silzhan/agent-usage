#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Multi-source AI token usage dashboard - local web server (HTTP layer only).

Usage:
    python server.py [port]     # default 8765

Endpoints:
    GET /               -> dashboard page
    GET /api/usage      -> JSON stats (?refresh=1 background rescan; ?local=1 this machine only)
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from usage.cloud.manager import CloudSyncManager
from usage import core
from usage import local_scan

HIDDEN_SOURCE_KEYS = core.HIDDEN_SOURCE_KEYS
def get_local_usage(force=False):
    return local_scan.get_local_usage(force=force)

_cloud_mgr = None
_cloud_mgr_lock = threading.Lock()


def _get_cloud_mgr():
    global _cloud_mgr
    with _cloud_mgr_lock:
        if _cloud_mgr is None:
            _cloud_mgr = CloudSyncManager()
        return _cloud_mgr


def get_usage(force=False):
    """Local scan plus other machines' cloud shards when cloud sync is enabled."""
    local, scanning = get_local_usage(force=force)
    if local is None:
        return None, scanning
    mgr = _get_cloud_mgr()
    if not mgr.enabled():
        return local, scanning
    return mgr.combine(local, force=force, hidden_keys=HIDDEN_SOURCE_KEYS), scanning


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(core.ROOT_DIR, "index.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError as e:
                self._send(500, json.dumps({"error": str(e)}))
        elif path == "/api/usage":
            force = "refresh=1" in query
            local_only = "local=1" in query
            data, scanning = get_local_usage(force=force) if local_only else get_usage(force=force)
            if data is None:
                self._send(202, json.dumps({"scanning": True, "message": "first scan running"}))
                return
            payload = dict(data)
            if local_only:
                payload["localOnly"] = True
            payload["stale"] = (force and scanning) or (time.time() - local_scan.cache_ts() > local_scan.CACHE_TTL)
            payload["scanning"] = scanning
            self._send(200, json.dumps(payload, ensure_ascii=False))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def log_message(self, fmt, *args):
        pass  # silence access log


def _cloud_bg_loop():
    # Keeps syncing even when no browser tab is open; never triggers scans when cloud is disabled.
    while True:
        time.sleep(15)
        try:
            if _get_cloud_mgr().enabled():
                get_usage(force=False)
        except Exception:
            pass


def main():
    core.ensure_default_state_migrated()
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    local_scan.load_disk_cache()
    threading.Thread(target=get_usage, daemon=True).start()
    threading.Thread(target=_cloud_bg_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("AI token usage dashboard: http://127.0.0.1:%d" % port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()


__all__ = ["Handler", "get_usage", "get_local_usage", "main", "HIDDEN_SOURCE_KEYS"]
