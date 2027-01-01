# -*- coding: utf-8 -*-
"""Tests for local_scan non-blocking cache and dedup orchestration."""
import os
import tempfile
import time
import unittest
from unittest import mock

from usage import core, local_scan


class LocalScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmp.name, "cache.json")
        self.patcher = mock.patch.object(core, "CACHE_PATH", self.cache_path)
        self.patcher.start()
        with local_scan._lock:
            local_scan._cache["data"] = None
            local_scan._cache["ts"] = 0.0
            local_scan._cache["scanning"] = False

    def tearDown(self):
        # Wait for background scan thread to finish BEFORE unpatching paths or deleting tmp dir.
        for _ in range(60):
            with local_scan._lock:
                if not local_scan._cache["scanning"]:
                    break
            time.sleep(0.05)
        with local_scan._lock:
            still_scanning = local_scan._cache["scanning"]
        self.patcher.stop()
        self.tmp.cleanup()
        self.assertFalse(still_scanning, "background scan thread did not stop in time")

    def test_cold_start_blocks_then_warm_nonblocking(self):
        def fake_scan():
            time.sleep(0.2)
            data = {"roots": [{"key": "codebuddy", "label": "CodeBuddy", "real": True,
                               "days": [{"day": "2026-12-20", "requests": 1, "inTokens": 10, "outTokens": 2}]}]}
            with local_scan._lock:
                local_scan._cache["data"] = data
                local_scan._cache["ts"] = time.time()
            core.atomic_write_json(core.CACHE_PATH, data)

        with mock.patch.object(local_scan, "_run_local_scan", side_effect=fake_scan):
            t0 = time.time()
            d, sc = local_scan.get_local_usage(force=True)
            self.assertGreater(time.time() - t0, 0.15)
            self.assertFalse(sc)
            self.assertIsNotNone(d)

            t0 = time.time()
            d2, sc2 = local_scan.get_local_usage(force=True)
            self.assertLess(time.time() - t0, 0.05)
            self.assertTrue(sc2)

    def test_dedup_and_app_tagging(self):
        def fake_run_collector(script, timeout=60):
            base = os.path.basename(script)
            if script == local_scan.CCSWITCH_PY:
                return {"roots": [{"key": "ccs-claude", "label": "Claude（cc-switch 汇总）", "real": True,
                                   "days": [{"day": "2026-12-20", "requests": 3, "inTokens": 30, "outTokens": 3}]}]}, None
            if script == local_scan.CODEBUDDY_TRACES_PY:
                return {"roots": [{"key": "codebuddy-traces", "days": [
                    {"day": "2026-12-20", "requests": 99, "inTokens": 999, "outTokens": 99},
                    {"day": "2026-12-19", "requests": 2, "inTokens": 200, "outTokens": 20},
                ]}]}, None
            return {"roots": []}, None

        fake_ps = {"roots": [
            {"key": "cc", "label": "Claude Code (.claude)", "days": [
                {"day": "2026-12-20", "requests": 2, "inTokens": 20, "outTokens": 2},
                {"day": "2026-12-21", "requests": 4, "inTokens": 40, "outTokens": 4}]},
            {"key": "codebuddy", "label": "CodeBuddy (.codebuddy)", "days": [
                {"day": "2026-12-20", "requests": 1, "inTokens": 10, "outTokens": 1}]},
            {"key": "ccs-opencode", "label": "OpenCode", "days": [
                {"day": "2026-12-20", "requests": 5, "inTokens": 500, "outTokens": 50}]},
        ]}
        with mock.patch.object(local_scan, "_scan", return_value=fake_ps), \
             mock.patch.object(local_scan, "_run_collector", side_effect=fake_run_collector), \
             mock.patch.object(local_scan, "_model_names", return_value={}):
            local_scan._run_local_scan()
        data, _ = local_scan.get_local_usage()
        keys = {r["key"] for r in data["roots"]}
        self.assertNotIn("ccs-opencode", keys)
        cc = next(r for r in data["roots"] if r["key"] == "cc")
        self.assertEqual([d["day"] for d in cc["days"]], ["2026-12-21"])
        cb = next(r for r in data["roots"] if r["key"] == "codebuddy")
        self.assertEqual([d["day"] for d in cb["days"]], ["2026-12-19", "2026-12-20"])
        self.assertEqual(cc["app"], "Claude Code")
        self.assertEqual(cb["app"], "CodeBuddy")


if __name__ == "__main__":
    unittest.main()
