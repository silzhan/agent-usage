# -*- coding: utf-8 -*-
"""Enforce layering rules, module completeness and collector state paths."""
import ast
import builtins
import importlib.util
import os
import symtable
import tempfile
import unittest
from unittest import mock

from usage import core


def imports_of(path):
    with open(path, encoding="utf-8-sig") as f:
        tree = ast.parse(f.read(), filename=path)
    mods = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    return mods


def assert_no_missing_globals(tc, path):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    top = symtable.symtable(src, path, "exec")
    defined = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
    bset = set(dir(builtins)) | {"__file__", "__name__", "__package__", "__doc__", "__path__", "__spec__"}
    missing = set()

    def walk(tbl):
        for sym in tbl.get_symbols():
            if sym.is_global() and sym.is_referenced() and not sym.is_declared_global():
                if sym.get_name() not in defined and sym.get_name() not in bset:
                    missing.add(sym.get_name())
        for ch in tbl.get_children():
            walk(ch)

    walk(top)
    tc.assertEqual(sorted(missing), [], "undefined module globals in " + path)


class LayeringTest(unittest.TestCase):
    def test_one_way_dependencies(self):
        u = os.path.join(core.ROOT_DIR, "usage")
        for root, _, files in os.walk(u):
            for fn in files:
                if not fn.endswith(".py") or "__pycache__" in root:
                    continue
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, u).replace("\\", "/")
                mods = imports_of(p)
                if rel == "core.py":
                    for m in mods:
                        self.assertFalse(m.startswith("usage") or m in ("cloud_sync", "server"), (rel, m))
                if rel.startswith("cloud/"):
                    for m in mods:
                        self.assertNotIn(m, ("server", "usage.server", "local_scan", "usage.local_scan", "usage.cli"), (rel, m))
                if rel == "local_scan.py":
                    for m in mods:
                        self.assertFalse(m.startswith("usage.cloud") or m in ("server", "usage.server"), (rel, m))
                if fn.startswith("collect-") and rel.startswith("collectors/"):
                    for m in mods:
                        self.assertNotIn(m, ("server", "usage.server", "cloud_sync"), (rel, m))

    def test_no_missing_module_globals(self):
        u = os.path.join(core.ROOT_DIR, "usage")
        for root, _, files in os.walk(u):
            for fn in files:
                if fn.endswith(".py") and "__pycache__" not in root:
                    assert_no_missing_globals(self, os.path.join(root, fn))

    def test_codebuddy_traces_state_roundtrip_in_temp(self):
        rel = os.path.join("usage", "collectors", "collect-codebuddy-traces.py")
        path = os.path.join(core.ROOT_DIR, rel)
        spec = importlib.util.spec_from_file_location("cb_traces_collector", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            st_path = os.path.join(tmp, "cb.json")
            with mock.patch.object(core, "CB_TRACES_STATE_PATH", st_path):
                st = {"version": mod.STATE_VERSION, "completions": {"c1": ["2026-12-20", "m", 10, 2]}, "files": {}}
                mod._save_state(st)
                loaded = mod._load_state()
                self.assertEqual(loaded["completions"]["c1"], ["2026-12-20", "m", 10, 2])


if __name__ == "__main__":
    unittest.main()
