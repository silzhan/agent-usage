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


if __name__ == "__main__":
    unittest.main()
