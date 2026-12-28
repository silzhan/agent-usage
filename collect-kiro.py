#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""collect-kiro.py - ESTIMATED token usage from kiro-cli session storage.

kiro-cli writes two formats and neither contains real token counts:

1. Live format (current CLI): ~/.kiro/sessions/<hash>/cli_<uuid>_<suffix>/
   messages.jsonl + session.json. Every completed request ends with a
   session_metadata key "contextUsage" carrying the server-computed
   usagePercentage; assistant entries carry reasoningModelId (e.g.
   "qdev::auto"). Replayed history at the top of the file has no
   reasoningModelId and no turn_start, so only entries after the first
   turn_start are counted. Output chars are assistant content + tool_call
   args of the request.

2. Legacy state: ~/.kiro/sessions/cli/<id>.json + <id>.jsonl. Per user turn
   (session_state.conversation_metadata.user_turn_metadatas[]) it records:
     - total_request_count           real number of LLM requests in the turn
     - context_usage_percentage      % of the model's context window in use at
                                     the end of the turn (system prompt + tool
                                     schemas + full history included)
     - metering_usage[]              Kiro's billing units (credits), NOT tokens
     - end_timestamp                 ISO-8601 UTC
   and input_token_count / output_token_count are always 0 (checked on every
   session on this machine, 2026-12).

The dashboard therefore treats this root as estimated:
  - input side: context percentage x model context window. Live format has
    one server-computed percentage per request; the window comes from
    session.json skillCatalogueContextWindow.tokens (e.g. claude-sonnet-5.6
    and claude-opus-5.5 are 1M), then from legacy model_info by model name,
    then DEFAULT_WINDOW. Legacy turns only have end
    percentages: input = n * (prev + cur) / 2 with
    cur = pct/100 * context_window_tokens; the first turn starts at `cur`;
    turns without a percentage carry the last known value forward (leading
    gaps borrow the first known value).
  - output side: assistant content chars x 0.32 (same coefficient as the
    Qoder estimate). For thinking blocks only the logged text is counted;
    signatures and encrypted redactedContent are excluded. Hidden reasoning
    is not logged, so output is a lower bound.
  - live format models are per request (qdev:: prefix stripped); legacy state
    only keeps the LATEST rts_model_state.model_info, so a legacy session that
    switched models mid-way is attributed to its final model.
  - legacy turns already covered by live-format entries (same session uuid,
    turn end >= first live turn_start) are skipped to avoid double counting.

Emits the same roots[] schema as collect-ccswitch.py.
"""
import glob
import json
import os
import re
import sys
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

SESSIONS = os.path.join(os.path.expanduser("~"), ".kiro", "sessions", "cli")
DEFAULT_WINDOW = 200000
CONV = 0.32  # chars -> tokens, same coefficient as the Qoder estimate

_MODEL_DATE_RE = re.compile(r"(-[a-z]{1,4})?-[0-9]{4,8}$")
_MODEL_TAIL_RE = re.compile(r"[-_.]+$")
_DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")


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


def live_model(s):
    """New-format reasoningModelId looks like "qdev::auto"; keep the model part."""
    t = str(s or "")
    if "::" in t:
        t = t.rsplit("::", 1)[1]
    return norm_model(t)


def parse_ts(s):
    """Epoch seconds of an ISO-8601 timestamp; accepts any fraction length so
    kiro's 9-digit fractional seconds parse on Python < 3.11 too."""
    m = _TS_RE.match(s or "")
    if not m:
        return None
    try:
        dt = datetime(*(int(m.group(i)) for i in range(1, 7)),
                      int((m.group(7) or "")[:6].ljust(6, "0")))
    except ValueError:
        return None
    ts = (dt - datetime(1970, 1, 1)).total_seconds()
    tz = m.group(8)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        ts -= sign * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    return ts


def utc_day(s):
    """Date prefix of an ISO-8601 timestamp; kiro writes UTC with a trailing Z.
    The 9-digit fractional seconds break datetime.fromisoformat before 3.11,
    so only the date part is parsed."""
    m = _DAY_RE.match(s or "")
    return m.group(1) if m else "unknown"


def assistant_chars(jsonl_path):
    """message_id -> chars of assistant output (text + tool_use input)."""
    out = {}
    try:
        fh = open(jsonl_path, encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("kind") != "AssistantMessage":
                continue
            d = o.get("data") or {}
            n = 0
            for c in d.get("content") or []:
                k, v = c.get("kind"), c.get("data")
                if k == "text":
                    n += len(v or "")
                elif k == "thinking":
                    if isinstance(v, dict):
                        n += len(v.get("text") or "")
                    elif isinstance(v, str):
                        n += len(v)
                elif isinstance(v, dict) and "input" in v:
                    n += len(json.dumps(v.get("input"), ensure_ascii=False))
                else:
                    n += len(json.dumps(v, ensure_ascii=False))
            out[d.get("message_id")] = n
    return out


def resolve_pcts(turns):
    """Fill missing context_usage_percentage: carry the previous value forward,
    and let leading gaps borrow the first known value."""
    pcts = [t.get("context_usage_percentage") for t in turns]
    last = None
    for i, p in enumerate(pcts):
        if p is None:
            pcts[i] = last
        else:
            last = p
    first = next((p for p in pcts if p is not None), None)
    return [p if p is not None else first for p in pcts]


def scan_new_session(path, windows, states):
    """Per-request stats from one live-format messages.jsonl.

    Returns (uid, live_start, stats): live_start is the first turn_start
    epoch (replayed history before it is ignored) and stats maps
    (day, model) -> [requests, inTokens, outTokens].
    """
    sdir = os.path.dirname(path)
    sj = {}
    try:
        with open(os.path.join(sdir, "session.json"), encoding="utf-8") as fh:
            sj = json.load(fh) or {}
    except (OSError, ValueError):
        pass
    sid = sj.get("id") or ""
    m = re.match(r"^cli_([0-9a-fA-F-]{36})_", os.path.basename(sdir))
    uid = m.group(1).lower() if m else (sid or os.path.basename(sdir))
    state = states.get(uid) or {}
    fallback_model = state.get("model") or live_model(sj.get("modelId"))
    session_window = ((sj.get("skillCatalogueContextWindow") or {}).get("tokens")
                      or state.get("window") or DEFAULT_WINDOW)

    stats = {}
    live_start = None
    started = False
    current_model = None
    pending_model = None
    pending_chars = 0
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return uid, live_start, stats
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            pl = o.get("payload") or {}
            t = pl.get("type")
            if t == "turn_start":
                if not started:
                    started = True
                    live_start = parse_ts(o.get("timestamp"))
                continue
            if not started:
                continue
            if t == "assistant":
                rm = pl.get("reasoningModelId")
                if rm:
                    pending_model = live_model(rm)
                content = pl.get("content")
                if isinstance(content, str):
                    pending_chars += len(content)
                elif content is not None:
                    pending_chars += len(json.dumps(content, ensure_ascii=False))
            elif t == "tool_call":
                pending_chars += len(json.dumps(pl.get("args"), ensure_ascii=False))
            elif t == "session_metadata" and pl.get("key") == "contextUsage":
                pct = (pl.get("value") or {}).get("usagePercentage")
                if pct is None:
                    continue
                model = pending_model or current_model or fallback_model
                current_model = model
                window = windows.get(model) or session_window
                tin = int(round(pct / 100.0 * window))
                tout = int(round(pending_chars * CONV))
                pending_chars = 0
                pending_model = None
                key = (utc_day(o.get("timestamp")), model)
                d = stats.setdefault(key, [0, 0, 0])
                d[0] += 1
                d[1] += tin
                d[2] += tout
    return uid, live_start, stats


def main():
    by_day = {}
    states = []
    windows = {}

    for state_path in sorted(glob.glob(os.path.join(SESSIONS, "*.json"))):
        try:
            with open(state_path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        st = d.get("session_state") or {}
        turns = (st.get("conversation_metadata") or {}).get("user_turn_metadatas") or []
        mi = (st.get("rts_model_state") or {}).get("model_info") or {}
        model = live_model(mi.get("model_id") or mi.get("model_name"))
        window = mi.get("context_window_tokens") or DEFAULT_WINDOW
        if mi and mi.get("context_window_tokens"):
            windows[model] = mi["context_window_tokens"]
        states.append({
            "uid": os.path.basename(state_path)[:-len(".json")],
            "path": state_path,
            "turns": turns,
            "model": model,
            "window": window,
            "updated_at": d.get("updated_at"),
        })
    state_by_uid = dict((s["uid"], s) for s in states)

    # Live sessions record the model window in session.json; learn it by model
    # name so sessions that omit the field still get the right window.
    for sess_path in sorted(glob.glob(os.path.join(os.path.dirname(SESSIONS), "*", "*", "session.json"))):
        try:
            with open(sess_path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        win = (d.get("skillCatalogueContextWindow") or {}).get("tokens")
        model = live_model(d.get("modelId"))
        if win and model != "unknown":
            windows.setdefault(model, win)

    live_starts = {}
    live_stats = {}
    for path in sorted(glob.glob(os.path.join(os.path.dirname(SESSIONS), "*", "*", "messages.jsonl"))):
        uid, live_start, stats = scan_new_session(path, windows, state_by_uid)
        if live_start is not None:
            old = live_starts.get(uid)
            live_starts[uid] = live_start if old is None else min(old, live_start)
        if stats:
            merged = live_stats.setdefault(uid, {})
            for key, v in stats.items():
                cur = merged.get(key)
                if cur is None:
                    merged[key] = list(v)
                else:
                    cur[0] += v[0]
                    cur[1] += v[1]
                    cur[2] += v[2]

    def add(day, model, req, tin, tout):
        d = by_day.setdefault(day, {"requests": 0, "inTokens": 0, "outTokens": 0, "byModel": {}})
        m = d["byModel"].setdefault(model, {"requests": 0, "inTokens": 0, "outTokens": 0})
        for t in (d, m):
            t["requests"] += req
            t["inTokens"] += tin
            t["outTokens"] += tout

    used_sessions = set()
    for s in states:
        turns = s["turns"]
        if not turns:
            continue
        uid = s["uid"]
        model = s["model"]
        window = s["window"]
        live_start = live_starts.get(uid)
        a_chars = assistant_chars(s["path"][:-len(".json")] + ".jsonl")
        pcts = resolve_pcts(turns)

        used = False
        prev = None
        for t, pct in zip(turns, pcts):
            if live_start is not None:
                end_ts = parse_ts(t.get("end_timestamp"))
                if end_ts is not None and end_ts >= live_start:
                    break
            n = int(t.get("total_request_count") or 0) or 1
            cur = pct / 100.0 * window if pct is not None else 0.0
            start = prev if prev is not None else cur
            tin = int(round(n * (start + cur) / 2.0))
            chars = sum(a_chars.get(mid, 0) for mid in (t.get("message_ids") or []))
            tout = int(round(chars * CONV))
            prev = cur
            if not (tin or tout):
                continue
            day = utc_day(t.get("end_timestamp"))
            if day == "unknown":
                day = utc_day(s["updated_at"])
            add(day, model, n, tin, tout)
            used = True

        if used:
            used_sessions.add(uid)

    for uid, stats in live_stats.items():
        if not stats:
            continue
        for (day, model), (req, tin, tout) in stats.items():
            add(day, model, req, tin, tout)
        used_sessions.add(uid)
    sessions = len(used_sessions)

    if not by_day:
        print(json.dumps({"generatedAt": None, "roots": [],
                          "note": "kiro: no session usage found"}, ensure_ascii=False))
        return

    days = [dict(day=k, **by_day[k]) for k in sorted(by_day)]
    for d in days:
        d["realTokens"] = 0
        d["estTokens"] = d["inTokens"] + d["outTokens"]
    print(json.dumps({
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": "kiro stores no real tokens (input_token_count/output_token_count are always 0); "
                "input estimated from context usage percentage x context window (per request in new-format "
                "messages.jsonl, per turn in legacy state), output from assistant/tool content chars x0.32, requests are real",
        "roots": [{
            "key": "kiro", "label": "Kiro CLI (.kiro)", "sessions": sessions,
            "real": False, "source": "session-state",
            "requests": sum(d["requests"] for d in days),
            "inTokens": sum(d["inTokens"] for d in days),
            "outTokens": sum(d["outTokens"] for d in days),
            "realTokens": 0,
            "estTokens": sum(d["estTokens"] for d in days),
            "days": days,
        }],
    }, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
