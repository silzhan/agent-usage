#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""collect-codebuddy-traces.py - real token usage from CodeBuddy local trace logs.

Reads ~/.codebuddy/traces/**/*.jsonl. Every generation span carries the model's final
chat.completion response (array JSON) in span.toolOutput; each item has 'usage'
(prompt_tokens / completion_tokens, prompt_tokens already includes cached_tokens)
and a globally unique completion 'id'.

Why this source is needed: older CodeBuddy versions deleted session .jsonl transcripts
older than cleanupPeriodDays (default 30d, by mtime) on startup. Newer versions keep
session .jsonl on automatic cleanup, but still prune traces on that TTL and
'codebuddy cleanup' deletes session jsonl too. So:
  - deduplicate by completion 'id' across all trace files/spans;
  - persist every seen completion in codebuddy-traces-state.json and NEVER drop a
    completion when its source trace file is later deleted;
  - cache per-file (size, mtime_ns) so incremental runs only parse new/changed traces.

server.py merges these days into the 'codebuddy' root ONLY for dates not already present
in the session .jsonl root (mirrors the cc-switch day-level dedup for Claude Code).

Emits the same roots[] schema as collect-antigravity.py.
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRACE_DIR = os.path.join(os.path.expanduser("~"), ".codebuddy", "traces")
STATE_PATH = os.path.join(BASE_DIR, "codebuddy-traces-state.json")
STATE_VERSION = 1

_MODEL_DATE_RE = re.compile(r"(-[a-z]{1,4})?-[0-9]{4,8}$")
_MODEL_TAIL_RE = re.compile(r"[-_.]+$")
# Auxiliary LLM calls are not written as assistant usage in session .jsonl; exclude them
# so trace-backfilled days use the exact same scope as transcript-covered days.
_AUX_PURPOSES = frozenset({"prompt_suggestion", "conversation_topic", "summary"})


def norm_model(s):
    """Byte-identical to NormModel in collect.ps1 and norm_model in the other collectors."""
    t = ("" if s is None else str(s)).strip().lower()
    if not t or t == "<synthetic>":
        return "unknown"
    i = t.rfind("/")
    if i >= 0:
        t = t[i + 1:]
    t = _MODEL_DATE_RE.sub("", t)
    t = _MODEL_TAIL_RE.sub("", t)
    return t if t and t != "<synthetic>" else "unknown"


def _day_from_created(created):
    try:
        return datetime.fromtimestamp(int(created), timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _day_from_iso(s):
    if not s or len(s) < 10:
        return "unknown"
    return s[:10]


def _parse_tool_usage(sp):
    """Yield (key, day, model, in_tokens, out_tokens) from one merged generation span."""
    out = []
    arr = None
    to = sp.get("toolOutput")
    if isinstance(to, str) and to.startswith("["):
        try:
            arr = json.loads(to)
        except ValueError:
            arr = None
    elif isinstance(to, list):
        arr = to

    if arr:
        for idx, item in enumerate(arr):
            if not isinstance(item, dict):
                continue
            u = item.get("usage")
            if not isinstance(u, dict):
                continue
            tin = u.get("prompt_tokens")
            if tin is None:
                tin = u.get("input_tokens")
            tout = u.get("completion_tokens")
            if tout is None:
                tout = u.get("output_tokens")
            tin = int(tin or 0)
            tout = int(tout or 0)
            cid = item.get("id") or "noid:%s:%d" % (sp.get("spanId"), idx)
            day = _day_from_created(item.get("created")) or _day_from_iso(sp.get("startedAt"))
            model = norm_model(item.get("model") or sp.get("model"))
            out.append((str(cid), day, model, tin, tout))

    if not out:
        # Fallback for spans that only carry top-level counters and no parseable toolOutput.
        if sp.get("inputTokens") is not None or sp.get("outputTokens") is not None:
            sid = sp.get("spanId")
            if sid:
                tin = int(sp.get("inputTokens") or 0)
                tout = int(sp.get("outputTokens") or 0)
                out.append(("span:" + str(sid), _day_from_iso(sp.get("startedAt")),
                            norm_model(sp.get("model")), tin, tout))
    return out


def _purpose_of_trace(tr):
    if not isinstance(tr, dict):
        return None
    ag = tr.get("agent")
    if isinstance(ag, dict) and ag.get("purpose"):
        return ag.get("purpose")
    return None


def parse_trace_file(path):
    """Return {key: [day, model, in, out]} for one trace jsonl file."""
    spans = {}
    trace_purposes = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"traceId"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue  # trailing partial line while a live process is writing
            if not isinstance(o, dict):
                continue
            tr = o.get("trace")
            if isinstance(tr, dict):
                purp = _purpose_of_trace(tr)
                if purp and tr.get("traceId"):
                    trace_purposes[tr["traceId"]] = purp
            sp = o.get("span")
            if not isinstance(sp, dict):
                continue
            sid = sp.get("spanId")
            if not sid:
                continue
            if sp.get("type") and sp.get("type") != "generation":
                continue
            attrs = sp.get("attributes") or {}
            if isinstance(attrs, dict) and attrs.get("agent.purpose") in _AUX_PURPOSES:
                trace_purposes[sp.get("traceId")] = attrs["agent.purpose"]
            cur = spans.setdefault(sid, {})
            for k, v in sp.items():
                if v is not None:
                    cur[k] = v

    recs = {}
    for sp in spans.values():
        if sp.get("type") != "generation":
            continue
        attrs = sp.get("attributes") or {}
        purp = (attrs.get("agent.purpose") if isinstance(attrs, dict) else None) or trace_purposes.get(sp.get("traceId"))
        if purp in _AUX_PURPOSES:
            continue
        for key, day, model, tin, tout in _parse_tool_usage(sp):
            # One completion id = one API response; keep first non-zero record.
            if key not in recs or (recs[key][2] == 0 and recs[key][3] == 0 and (tin or tout)):
                recs[key] = [day, model, tin, tout]
    return recs


def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        if st.get("version") == STATE_VERSION and isinstance(st.get("completions"), dict):
            return st
    except (OSError, ValueError):
        pass
    return {"version": STATE_VERSION, "completions": {}, "files": {}}


def _save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)


def main():
    st = _load_state()
    completions = st["completions"]  # key -> [day, model, in, out]; never pruned
    files = st.setdefault("files", {})

    paths = sorted(glob.glob(os.path.join(TRACE_DIR, "**", "*.jsonl"), recursive=True))
    seen_paths = set()
    failed = []
    for path in paths:
        ap = os.path.abspath(path)
        seen_paths.add(ap)
        try:
            stat = os.stat(ap)
            sig = [stat.st_size, stat.st_mtime_ns]
            ent = files.get(ap)
            if ent and ent.get("sig") == sig:
                continue  # unchanged: all of its completions are already in completions
            recs = parse_trace_file(ap)
            for cid, rec in recs.items():
                prev = completions.get(cid)
                if prev is None or (prev[2] == 0 and prev[3] == 0 and (rec[2] or rec[3])):
                    completions[cid] = rec
            files[ap] = {"sig": sig}
        except OSError as e:
            failed.append("%s: %s" % (os.path.basename(ap), e))

    # Drop bookkeeping for deleted trace files, but KEEP their completions forever.
    for k in list(files.keys()):
        if k not in seen_paths:
            del files[k]

    try:
        _save_state(st)
    except OSError as e:
        failed.append("state save failed: %s" % e)

    by_day = {}
    for day, model, tin, tout in completions.values():
        d = by_day.setdefault(day, {"requests": 0, "inTokens": 0, "outTokens": 0, "byModel": {}})
        m = d["byModel"].setdefault(model, {"requests": 0, "inTokens": 0, "outTokens": 0})
        for t in (d, m):
            t["requests"] += 1
            t["inTokens"] += tin
            t["outTokens"] += tout

    days = [dict(day=k, **by_day[k]) for k in sorted(by_day)]
    for d in days:
        d["realTokens"] = d["inTokens"] + d["outTokens"]
        d["estTokens"] = 0

    roots = [] if not days else [{
        "key": "codebuddy-traces", "label": "CodeBuddy（traces 历史）", "sessions": None,
        "real": True, "source": "traces",
        "requests": sum(d["requests"] for d in days),
        "inTokens": sum(d["inTokens"] for d in days),
        "outTokens": sum(d["outTokens"] for d in days),
        "realTokens": sum(d["realTokens"] for d in days),
        "estTokens": 0,
        "days": days,
    }]
    print(json.dumps({
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": "codebuddy traces: real chat.completion usage deduplicated by completion id; "
                "persisted across trace cleanup; merge only into dates missing from session jsonl",
        "failed": failed,
        "roots": roots,
    }, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
