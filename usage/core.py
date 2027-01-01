# -*- coding: utf-8 -*-
"""Shared constants, exceptions and pure rule functions.

Dependency rule: this module imports ONLY the standard library. Nothing in
usage.core may import server, cloud_sync, local_scan or cloud modules.
"""
import json
import math
import os
import re
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Runtime file paths (step 1: still in repo root; moved to .state/ in step 3).
CACHE_PATH = os.path.join(ROOT_DIR, "cache.json")
FILES_STATE_PATH = os.path.join(ROOT_DIR, "files-state.json")
CB_TRACES_STATE_PATH = os.path.join(ROOT_DIR, "codebuddy-traces-state.json")
CLOUD_CONFIG_PATH = os.path.join(ROOT_DIR, "cloud-config.json")
LEDGER_PATH = os.path.join(ROOT_DIR, "usage-ledger.json")
REMOTE_CACHE_PATH = os.path.join(ROOT_DIR, "cloud-remote-cache.json")
SERVER_LOG_PATH = os.path.join(ROOT_DIR, "server.log")

# Sources hidden from the dashboard by request (2026-10-18): still collected,
# just dropped from the payload. Delete a key to bring its tab back.
HIDDEN_SOURCE_KEYS = {"ccs-opencode"}

DEFAULT_LOCAL_PORT = 8765
DEFAULT_OWNER = "silzhan"
DEFAULT_REPO = "agent-usage"
DEFAULT_BRANCH = "usage-data"
LEDGER_VERSION = 1
SHARD_VERSION = 1
MAX_FILE_BYTES = 900000  # Contents API handles files < 1 MB via base64 content

INT_FIELDS = ("requests", "inTokens", "outTokens", "realTokens", "estTokens")
MODEL_INT_FIELDS = ("requests", "inTokens", "outTokens")

KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MACHINE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_/-]{0,100}$")

_MODEL_DATE_RE = re.compile(r"(-[a-z]{1,4})?-[0-9]{4,8}$")
_MODEL_TAIL_RE = re.compile(r"[-_.]+$")


class CloudError(Exception):
    pass


class BranchNotFoundError(CloudError):
    pass


def norm_model(s):
    """Canonical model normalizer (mirrors NormModel in collect.ps1 and normModel in index.html).

    parity between all three implementations is enforced by tests/test_core.py.
    """
    t = ("" if s is None else str(s)).strip().lower()
    if not t or t == "<synthetic>":
        return "unknown"
    i = t.rfind("/")
    if i >= 0:
        t = t[i + 1:]
    t = _MODEL_DATE_RE.sub("", t)
    t = _MODEL_TAIL_RE.sub("", t)
    return t if t and t != "<synthetic>" else "unknown"


def app_of(key, label=""):
    """Canonical tool-family grouping for tabs (mirrors appOf in index.html)."""
    key = key or ""
    l = label or ""
    if key == "qoder-ide":
        return "Qoder 桌面端"
    if key == "zcode":
        return "ZCode"
    if key == "atomcode":
        return "AtomCode"
    if key == "dsh":
        return "DSH"
    if key == "devin":
        return "Devin"
    if key == "antigravity":
        return "Antigravity"
    low = l.lower()
    if "claude" in low:
        return "Claude Code"
    if "codex" in low:
        return "Codex"
    if "opencode" in low:
        return "OpenCode"
    if "workbuddy" in low:
        return "WorkBuddy"
    if "codebuddy" in low:
        return "CodeBuddy"
    if "reasonix" in low:
        return "Reasonix"
    if "cline" in low:
        return "Cline"
    return "Qoder CLI"


def num_value(v, is_float=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return 0.0 if is_float else 0
    return round(float(v), 4) if is_float else int(v)


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def atomic_write_json(path, obj, indent=None):
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent,
                  separators=None if indent else (",", ":"))
        f.write("\n" if indent else "")
    os.replace(tmp, path)


def read_json_file(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}
