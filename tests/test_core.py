# -*- coding: utf-8 -*-
"""Tests for canonical rules in usage.core and cross-language parity."""
import json
import re
import shutil
import subprocess
import unittest

from usage import core


class CoreRulesTest(unittest.TestCase):
    def test_norm_model_vectors(self):
        cases = {
            "xiaomi/mimo-v2.5-pro": "mimo-v2.5-pro",
            "deepseek-v4-flash-ga-260731": "deepseek-v4-flash",
            "GLM-5.3-Flash-20260101": "glm-5.3-flash",
            "<synthetic>": "unknown",
            "": "unknown",
            None: "unknown",
            "openai/GPT-5.2-20251101": "gpt-5.2",
            "claude-sonnet-4-5-20250929": "claude-sonnet-4-5",
        }
        for raw, expected in cases.items():
            self.assertEqual(core.norm_model(raw), expected, raw)

    @unittest.skipUnless(shutil.which("powershell"), "powershell not installed")
    def test_powershell_norm_model_parity(self):
        with open(core.os.path.join(core.ROOT_DIR, "usage", "collectors", "collect.ps1"), encoding="utf-8-sig") as f:
            text = f.read()
        m = re.search(r"function NormModel\(\[string\]\$s\)\s*\{.*?\n\}", text, re.S)
        self.assertIsNotNone(m, "NormModel block not found in collect.ps1")
        samples = ["xiaomi/mimo-v2.5-pro", "deepseek-v4-flash-ga-260731", "GLM-5.3-Flash-20260101",
                   "<synthetic>", "", "claude-sonnet-4-5-20250929", "provider/sub/model--"]
        cmd = m.group(0) + "\n@(" + ",".join("'%s'" % s.replace("'", "''") for s in samples) + ") | ForEach-Object { NormModel $_ } | ConvertTo-Json -Compress"
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", cmd], timeout=20).decode("utf-8-sig").strip()
        got = json.loads(out)
        if isinstance(got, str):
            got = [got]
        self.assertEqual(got, [core.norm_model(s) for s in samples])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_js_parity_for_norm_model_and_app_of(self):
        with open(core.os.path.join(core.ROOT_DIR, "index.html"), encoding="utf-8") as f:
            html = f.read()
        m0 = re.search(r"const MODEL_DATE_RE = [^;]+;", html)
        self.assertIsNotNone(m0)
        m1 = re.search(r"function normModel\(.*?\n\}", html, re.S)
        m2 = re.search(r"function appOf\(r\)\{.*?\n\}", html, re.S)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        samples = ["xiaomi/mimo-v2.5-pro", "deepseek-v4-flash-ga-260731", "GLM-5.3-Flash-20260101",
                   "<synthetic>", "claude-sonnet-4-5-20250929"]
        roots = [
            {"key": "qoder-ide", "label": "anything"},
            {"key": "antigravity", "label": "Antigravity CLI"},
            {"key": "ccs-claude", "label": "Claude（cc-switch 汇总）"},
            {"key": "cc", "label": "Claude Code (.claude)"},
            {"key": "unknown-custom", "label": "Claude via custom"},
            {"key": "codebuddy", "label": "CodeBuddy (.codebuddy)"},
            {"key": "workbuddy", "label": "WorkBuddy (.workbuddy)"},
            {"key": "new-tool", "label": "Some brand new tool"},
        ]
        js = (m0.group(0) + "\n" + m1.group(0) + "\n" + m2.group(0) + "\nconst s=" + json.dumps(samples) +
              "; console.log(JSON.stringify(s.map(normModel)));"
              "const r=" + json.dumps(roots) + "; console.log(JSON.stringify(r.map(appOf)));\n")
        out = subprocess.check_output(["node", "-e", js], timeout=20).decode("utf-8").strip().splitlines()
        self.assertEqual(json.loads(out[0]), [core.norm_model(s) for s in samples])
        self.assertEqual(json.loads(out[1]), [core.app_of(r["key"], r["label"]) for r in roots])


class StateMigrationTest(unittest.TestCase):
    def test_moves_preserving_mtime_bytes_and_collision_safe(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as sdir_parent:
            sdir = os.path.join(sdir_parent, "state")
            fs_file = os.path.join(root, "files-state.json")
            with open(fs_file, "w") as f:
                f.write('{"version": 11, "files": {"keep": {"mtime": "x"}}}')
            with open(fs_file, "rb") as fb:
                payload_before = fb.read()
            old_mtime = 1700000000.0
            os.utime(fs_file, (old_mtime, old_mtime))

            moved = core.migrate_state_files(state_dir=sdir, root_dir=root)
            self.assertEqual(len(moved), 1)
            self.assertFalse(os.path.exists(fs_file))
            dst = os.path.join(sdir, "files-state.json")
            self.assertTrue(os.path.exists(dst))
            with open(dst, "rb") as fb:
                self.assertEqual(fb.read(), payload_before)
            self.assertAlmostEqual(os.path.getmtime(dst), old_mtime, places=3)

            # idempotent: second call moves nothing
            self.assertEqual(core.migrate_state_files(state_dir=sdir, root_dir=root), [])

            # collision: never overwrite active .state file; move stale legacy aside
            with open(fs_file, "w") as f:
                f.write("stale-root-copy")
            moved2 = core.migrate_state_files(state_dir=sdir, root_dir=root)
            self.assertEqual(len(moved2), 1)
            self.assertIn("legacy-", moved2[0][1])
            with open(dst, "rb") as fb:
                self.assertEqual(fb.read(), payload_before)
            self.assertTrue(os.path.exists(moved2[0][1]))

    def test_paths_live_under_state_dir_and_gitignored(self):
        import os
        self.assertEqual(os.path.dirname(core.CLOUD_CONFIG_PATH), core.STATE_DIR)
        self.assertEqual(os.path.dirname(core.FILES_STATE_PATH), core.STATE_DIR)
        self.assertTrue(os.path.basename(core.STATE_DIR) == ".state")
        with open(os.path.join(core.ROOT_DIR, ".gitignore"), encoding="utf-8") as f:
            gi = f.read()
        self.assertIn(".state/", gi)


if __name__ == "__main__":
    unittest.main()
