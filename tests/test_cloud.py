# -*- coding: utf-8 -*-
"""Tests for cloud ledger, shard merge, GitHub API handling and CloudSyncManager."""
import ast
import base64
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from usage import core
import cloud_sync as cs


def mk_root(key, day, in_tok, out_tok=10, model="m1", cost=None, real=True, label=None):
    bm = {model: {"requests": 1, "inTokens": in_tok, "outTokens": out_tok}}
    d = {"day": day, "requests": 1, "inTokens": in_tok, "outTokens": out_tok,
         "realTokens": (in_tok + out_tok) if real else 0,
         "estTokens": 0 if real else (in_tok + out_tok), "byModel": bm}
    if cost is not None:
        d["costUsd"] = cost
        bm[model]["costUsd"] = cost
    return {"key": key, "label": label or ("L-" + key), "real": real, "days": [d]}


class FakeGitHub(cs.GitHubClient):
    def __init__(self):
        super().__init__(token="FAKE_SECRET_TOKEN", owner="silzhan", repo="agent-usage")
        self.refs = {"main": "main-sha"}
        self.trees_by_branch = {"main": {}}
        self.lock = threading.Lock()
        self.inject_409_once = False

    def _request(self, method, path, body=None, timeout=20):
        with self.lock:
            if method == "GET" and "/branches/" in path:
                br = urllib.parse.unquote(path.split("/branches/")[1])
                return (200, {"name": br}) if br in self.refs else (404, {"message": "Not Found"})
            if method == "POST" and path.endswith("/git/trees"):
                assert body["tree"] and body["tree"][0]["path"] == "machines/.gitkeep"
                return 201, {"sha": "tree1"}
            if method == "POST" and path.endswith("/git/commits"):
                assert body["parents"] == [], "data branch must have no parent commits"
                return 201, {"sha": "cm1"}
            if method == "POST" and path.endswith("/git/refs"):
                br = body["ref"].split("refs/heads/")[1]
                if br in self.refs:
                    return 422, {"message": "exists"}
                self.refs[br] = body["sha"]
                self.trees_by_branch[br] = {}
                return 201, {}
            if method == "GET" and "/contents/" in path:
                sub = path.split("/contents/")[1]
                p, qs = sub.split("?")
                p = urllib.parse.unquote(p)
                ref = urllib.parse.parse_qs(qs)["ref"][0]
                if ref not in self.refs:
                    return 404, {"message": "Not Found"}
                t = self.trees_by_branch[ref]
                if p in t:
                    raw, sha = t[p]
                    return 200, {"type": "file", "path": p, "sha": sha, "encoding": "base64",
                                 "content": base64.b64encode(raw.encode("utf-8")).decode("ascii")}
                prefix = p + "/"
                items = [{"type": "file", "name": fp[len(prefix):], "path": fp}
                         for fp in t if fp.startswith(prefix) and "/" not in fp[len(prefix):]]
                return (200, items) if items else (404, {"message": "Not Found"})
            if method == "PUT" and "/contents/" in path:
                p = urllib.parse.unquote(path.split("/contents/")[1])
                assert p.startswith("machines/") and body["branch"] == "usage-data"
                t = self.trees_by_branch[body["branch"]]
                if self.inject_409_once:
                    self.inject_409_once = False
                    t[p] = ("concurrent", "other-sha")
                cur = t.get(p)
                if (cur and body.get("sha") != cur[1]) or (not cur and body.get("sha")):
                    return 409, {"message": "sha mismatch"}
                raw = base64.b64decode(body["content"]).decode("utf-8")
                assert "FAKE_SECRET_TOKEN" not in raw
                t[p] = (raw, "sha-new")
                return 200, {"commit": {"sha": "c" + p}, "content": {"sha": "sha-new"}}
            raise AssertionError("unexpected call %s %s" % (method, path))


class CloudLedgerTest(unittest.TestCase):
    def test_architecture_no_reverse_import(self):
        with open(os.path.join(core.ROOT_DIR, "cloud_sync.py"), encoding="utf-8-sig") as f:
            s = f.read()
        tree = ast.parse(s)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.assertNotIn(a.name, ("server", "usage.server"))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn(node.module, ("server", "usage.server"))

    def test_merge_whitelist_anti_rollback_and_sum(self):
        l1 = cs.load_ledger("nonexistent-a.json")
        cs.update_ledger(l1, [mk_root("codebuddy", "2026-12-20", 100, cost=0.1),
                              mk_root("ccs-opencode", "2026-12-20", 999)])
        l1["sources"]["codebuddy"]["secret"] = "TOP_SECRET"
        s1 = cs.ledger_to_shard(l1, "home")
        self.assertNotIn("TOP_SECRET", json.dumps(s1))
        self.assertNotIn("ccs-opencode", s1["sources"])

        l2 = cs.load_ledger("nonexistent-b.json")
        cs.update_ledger(l2, [mk_root("codebuddy", "2026-12-20", 200, cost=0.2)])
        # shrink + deleted day must not roll back
        cs.update_ledger(l2, [mk_root("codebuddy", "2026-12-20", 30, cost=0.05)])
        assert_day = l2["sources"]["codebuddy"]["days"]["2026-12-20"]
        self.assertEqual(assert_day["inTokens"], 200)

        m = cs.merge_shards([s1, cs.ledger_to_shard(l2, "work")])
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0]["inTokens"], 300)
        self.assertEqual(m[0]["app"], "CodeBuddy")

    def test_github_push_pull_and_self_heal(self):
        fg = FakeGitHub()
        fg.ensure_branch("usage-data")
        l = cs.load_ledger("none.json")
        cs.update_ledger(l, [mk_root("codebuddy", "2026-12-20", 100, label="中文标签")])
        fg.inject_409_once = True
        cs.push_shard(fg, "usage-data", "pc-1", cs.ledger_to_shard(l, "pc-1", machine_label="家里"))
        txt, _ = fg.get_file("machines/pc-1.json", "usage-data")
        self.assertEqual(json.loads(txt)["machineLabel"], "家里")
        self.assertEqual(fg.trees_by_branch["main"], {}, "main tree must never be modified")

        # corrupt extra shard skipped with warning
        fg.trees_by_branch["usage-data"]["machines/bad.json"] = ("{bad", "shab")
        remote, warns = cs.pull_shards(fg, "usage-data")
        self.assertEqual(list(remote.keys()), ["pc-1"])
        self.assertEqual(len(warns), 1)

        # deleted local ledger recovers from cloud self shard on push
        mgr_cfg = {"branch": "usage-data", "machineId": "pc-1", "machineLabel": ""}
        empty_l = cs.load_ledger("none2.json")
        old_self = cs.fetch_remote_self_shard(fg, mgr_cfg["branch"], "pc-1")
        cs.update_ledger(empty_l, cs.merge_shards([old_self]))
        self.assertEqual(empty_l["sources"]["codebuddy"]["days"]["2026-12-20"]["inTokens"], 100)


class ManagerCombineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmp.name, "cloud-config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump({"token": "explicit-tok", "machineId": "me", "machineLabel": "本机A",
                       "localPort": 9123}, f)
        self.mgr = cs.CloudSyncManager(
            config_path=self.cfg_path,
            ledger_path=os.path.join(self.tmp.name, "ledger.json"),
            remote_cache_path=os.path.join(self.tmp.name, "remote.json"),
            client_factory=lambda c: (_ for _ in ()).throw(RuntimeError("no network in test")),
        )
        with self.mgr._lock:
            self.mgr._push_running = True
            self.mgr._pull_running = True
            self.mgr._load_state_locked()

    def tearDown(self):
        self.tmp.cleanup()

    def test_combine_breakdown_and_port(self):
        rl = cs.load_ledger(os.path.join(self.tmp.name, "r-empty.json"))
        cs.update_ledger(rl, [mk_root("codebuddy", "2026-12-20", 100)])
        self.mgr._remote = {"other": cs.ledger_to_shard(rl, "other", machine_label="另一台")}
        local = {"roots": [mk_root("codebuddy", "2026-12-20", 50)]}
        out = self.mgr.combine(local)
        self.assertEqual(out["roots"][0]["inTokens"], 150)
        self.assertEqual([(m["machineId"], m["label"], m["self"]) for m in out["machines"]],
                         [("me", "本机A", True), ("other", "另一台", False)])
        self.assertEqual(self.mgr._current_config()["localPort"], 9123)
        self.assertEqual(cs.resolve_config(self.cfg_path)["localPort"], 9123)
        self.assertEqual(cs.local_base_url(port=9123), "http://127.0.0.1:9123")
        # token never persisted into ledger / remote cache
        with open(os.path.join(self.tmp.name, "ledger.json"), encoding="utf-8") as f:
            self.assertNotIn("explicit-tok", f.read())



class PermProbeRetryTest(unittest.TestCase):
    def test_transient_failure_is_retried_not_cached_forever(self):
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as tmp:
            cfg_p = os.path.join(tmp, "cloud-config.json")
            with open(cfg_p, "w") as f:
                json.dump({"machineId": "m1", "autoGitCredential": True}, f)
            with mock.patch("usage.cloud.config._token_from_git_credential", return_value="ambient-tok"):
                state = {"fail": True, "calls": 0}

                class C:
                    def get_repo_info(self):
                        state["calls"] += 1
                        if state["fail"]:
                            raise RuntimeError("simulated proxy reset")
                        return 200, {"permissions": {"push": True}}

                mgr = cs.CloudSyncManager(
                    config_path=cfg_p,
                    ledger_path=os.path.join(tmp, "l.json"),
                    remote_cache_path=os.path.join(tmp, "r.json"),
                    client_factory=lambda cfg: C(),
                )
                self.assertFalse(mgr.enabled())
                deadline = time.time() + 3
                while time.time() < deadline and state["calls"] < 1:
                    time.sleep(0.02)
                time.sleep(0.05)
                self.assertIsNone(mgr._perm_token_checked, "transient failure must not be permanently cached")
                state["fail"] = False
                mgr._perm_retry_at = 0  # skip 30s backoff for unit test speed
                mgr.enabled()  # triggers second probe (async thread may finish immediately)
                deadline = time.time() + 3
                while time.time() < deadline and not mgr.enabled():
                    time.sleep(0.02)
                self.assertTrue(mgr.enabled())
                self.assertEqual(state["calls"], 2)


if __name__ == "__main__":
    unittest.main()
