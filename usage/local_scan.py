# -*- coding: utf-8 -*-
"""Local collectors orchestration and local-only scan cache.

Depends only on usage.core and subprocess collectors. Never imports HTTP server
or cloud sync modules -- keeps local-only data strictly separated from merged data.
"""
import json
import os
import subprocess
import sys
import threading
import time

from usage import core

COLLECTORS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "collectors")
COLLECT_PS1 = os.path.join(COLLECTORS_DIR, "collect.ps1")
CCSWITCH_PY = os.path.join(COLLECTORS_DIR, "collect-ccswitch.py")
SQLITE_PY = os.path.join(COLLECTORS_DIR, "collect-sqlite.py")
ATOMCODE_PY = os.path.join(COLLECTORS_DIR, "collect-atomcode.py")
DSH_PY = os.path.join(COLLECTORS_DIR, "collect-dsh.py")
KIRO_PY = os.path.join(COLLECTORS_DIR, "collect-kiro.py")
DEVIN_PY = os.path.join(COLLECTORS_DIR, "collect-devin.py")
ANTIGRAVITY_PY = os.path.join(COLLECTORS_DIR, "collect-antigravity.py")
CODEBUDDY_TRACES_PY = os.path.join(COLLECTORS_DIR, "collect-codebuddy-traces.py")

HIDDEN_SOURCE_KEYS = core.HIDDEN_SOURCE_KEYS
CACHE_TTL = 60  # seconds

MODEL_TEXTS = [
    os.path.join(os.path.expanduser("~"), ".qoder", ".auth", "dynamic-texts.json"),
    os.path.join(os.path.expanduser("~"), ".qoder-cn", ".auth", "dynamic-texts.json"),
]
MODEL_ALIAS_FIXUPS = {"glm5.3-flash": "GLM-5.3-Flash"}

_lock = threading.Lock()
_cache = {"data": None, "ts": 0.0, "scanning": False}


def cache_ts():
    with _lock:
        return _cache["ts"]


def load_disk_cache(cache_path=None):
    if cache_path is None:
        core.ensure_default_state_migrated()
    path = core.CACHE_PATH if cache_path is None else cache_path
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        with _lock:
            _cache["data"] = data
            _cache["ts"] = 0.0  # expired: serve stale meanwhile, rescan in background
        return True
    except (OSError, ValueError):
        return False


def _scan():
    """Run collect.ps1 and return parsed JSON."""
    core.ensure_default_state_migrated()
    out = subprocess.check_output(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", COLLECT_PS1, "-StatePath", core.FILES_STATE_PATH],
        stderr=subprocess.STDOUT, timeout=300,
    )
    text = out.decode("utf-8-sig", errors="replace").strip()
    return json.loads(text)


def _run_collector(script, timeout=60):
    """Run a Python collector; return (payload, error). A crash must not become
    an empty roots[] silently -- that is how the cc-switch tabs vanished."""
    name = os.path.basename(script)
    try:
        out = subprocess.check_output(
            [sys.executable, script], stderr=subprocess.STDOUT, timeout=timeout,
        )
        return json.loads(out.decode("utf-8-sig", errors="replace").strip()), None
    except Exception as e:
        return {"roots": []}, "%s: %s" % (name, e)


def _model_names():
    """{alias: product name} from the text bundles plus MODEL_ALIAS_FIXUPS (applied last)."""
    names = {}
    def mt(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0
    for p in sorted(MODEL_TEXTS, key=mt):
        try:
            with open(p, encoding="utf-8-sig") as f:
                locs = (json.load(f).get("locales") or {})
        except (OSError, ValueError):
            continue
        per = {}
        for loc in ("zh-CN", "en"):
            for k, v in (locs.get(loc) or {}).items():
                if k.startswith("modelSelector.item.") and k.count(".") == 2 and isinstance(v, str):
                    per[k.rsplit(".", 1)[1]] = v
        names.update(per)
    names.update(MODEL_ALIAS_FIXUPS)
    return names


def _merge_codebuddy_traces(roots, cbtr):
    """Fold trace-derived CodeBuddy days into codebuddy only for dates NOT already
    covered by session .jsonl (avoids double counting on overlap days)."""
    tr_by_day = {}
    for r in cbtr.get("roots") or []:
        if r.get("key") == "codebuddy-traces":
            for d in r.get("days") or []:
                tr_by_day[d["day"]] = d
    if not tr_by_day:
        return
    cb = next((r for r in roots if r.get("key") == "codebuddy"), None)
    have = {d["day"] for d in (cb.get("days") or [])} if cb is not None else set()
    add = [tr_by_day[k] for k in sorted(tr_by_day) if k not in have]
    if cb is None:
        if not add:
            return
        cb = {"key": "codebuddy", "label": "CodeBuddy (.codebuddy)", "sessions": 0,
              "real": True, "days": [], "requests": 0, "inTokens": 0, "outTokens": 0,
              "realTokens": 0, "estTokens": 0}
        roots.append(cb)
    if add:
        cb["days"] = sorted(list(cb.get("days") or []) + add, key=lambda d: d["day"])
        cb["inTokens"] = sum(d["inTokens"] for d in cb["days"])
        cb["outTokens"] = sum(d["outTokens"] for d in cb["days"])
        cb["realTokens"] = sum(d.get("realTokens", d["inTokens"] + d["outTokens"]) for d in cb["days"])
        cb["estTokens"] = sum(d.get("estTokens", 0) for d in cb["days"])
        cb["requests"] = sum(d["requests"] for d in cb["days"])
        cb["traceBackfilledDays"] = [d["day"] for d in add]


def get_local_usage(force=False):
    """Local-only usage; serves cached data immediately and refreshes in background.

    Blocking scan happens only when there is no cached data at all (cold start).
    """
    now = time.time()
    with _lock:
        if not force and _cache["data"] and now - _cache["ts"] < CACHE_TTL:
            return _cache["data"], False
        if _cache["scanning"]:
            return _cache["data"], True
        _cache["scanning"] = True
        has_data = _cache["data"] is not None
    if has_data:
        threading.Thread(target=_refresh_local_cache, daemon=True).start()
        return _cache["data"], True
    _refresh_local_cache()
    return _cache["data"], False


def _refresh_local_cache():
    try:
        _run_local_scan()
    except Exception:
        pass
    finally:
        with _lock:
            _cache["scanning"] = False


def _run_local_scan():
    """Scan and merge LOCAL sources only; _cache and cache.json stay strictly local-only."""
    data = _scan()
    ccs, ccs_err = _run_collector(CCSWITCH_PY)
    sdb, sdb_err = _run_collector(SQLITE_PY)
    acs, acs_err = _run_collector(ATOMCODE_PY)
    dsh, dsh_err = _run_collector(DSH_PY)
    kiro, kiro_err = _run_collector(KIRO_PY)
    devin, devin_err = _run_collector(DEVIN_PY)
    agy, agy_err = _run_collector(ANTIGRAVITY_PY)
    cbtr, cbtr_err = _run_collector(CODEBUDDY_TRACES_PY)
    errors = [e for e in (ccs_err, sdb_err, acs_err, dsh_err, kiro_err, devin_err, agy_err, cbtr_err) if e]
    roots = list(data.get("roots") or [])
    ccs_claude_days = set()
    for r in ccs.get("roots") or []:
        if r.get("key") == "ccs-claude":
            ccs_claude_days = {d["day"] for d in r.get("days") or []}
    for r in roots:
        if r.get("key") == "cc":
            r["days"] = [d for d in (r.get("days") or []) if d["day"] not in ccs_claude_days]
            r["inTokens"] = sum(d["inTokens"] for d in r["days"])
            r["outTokens"] = sum(d["outTokens"] for d in r["days"])
            r["requests"] = sum(d["requests"] for d in r["days"])
    _merge_codebuddy_traces(roots, cbtr)
    roots += list(ccs.get("roots") or [])
    roots += list(sdb.get("roots") or [])
    roots += list(acs.get("roots") or [])
    roots += list(dsh.get("roots") or [])
    roots += list(kiro.get("roots") or [])
    roots += list(devin.get("roots") or [])
    roots += list(agy.get("roots") or [])
    roots = [r for r in roots if r.get("key") not in core.HIDDEN_SOURCE_KEYS]
    for r in roots:
        r["app"] = core.app_of(r.get("key"), r.get("label") or "")
    data["roots"] = roots
    data["modelNames"] = _model_names()
    data["collectorErrors"] = errors
    data["generatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        _cache["data"] = data
        _cache["ts"] = time.time()
    try:
        core.atomic_write_json(core.CACHE_PATH, data)
    except OSError:
        pass
