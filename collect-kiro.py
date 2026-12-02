#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""collect-kiro.py - ESTIMATED token usage from kiro-cli session state.

kiro-cli keeps one state file per session at ~/.kiro/sessions/cli/<id>.json.
Per user turn (session_state.conversation_metadata.user_turn_metadatas[]) it
records:
  - total_request_count           real number of LLM requests in the turn
  - context_usage_percentage      % of the model's context window in use at
                                  the end of the turn (system prompt + tool
                                  schemas + full history included)
  - metering_usage[]              Kiro's billing units (credits), NOT tokens
  - end_timestamp                 ISO-8601 UTC
input_token_count / output_token_count exist on every turn but are always 0
(checked on every session on this machine, 2026-12), so Kiro cannot report
real tokens locally. The dashboard therefore treats this root as estimated:

  - input side: the CLI re-sends the whole context on every request, and the
    context grows from the previous turn's end percentage to this turn's end
    percentage, so a turn's input is n * (prev + cur) / 2 with
    cur = pct/100 * context_window_tokens. The first turn starts at `cur`
    (system prompt + first message are already inside it).
  - output side: assistant content in the sibling <id>.jsonl
    (kind:"AssistantMessage", joined to a turn via the turn's message_ids),
    0.32 token/char like the Qoder estimate. Thinking blocks are not logged,
    so output is a lower bound.
  - turns without context_usage_percentage carry the last known value
    forward (leading gaps borrow the first known value).

The session state only keeps the LATEST rts_model_state.model_info, so a
session that switched models mid-way is attributed to its final model.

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


def main():
    by_day = {}
    sessions = 0

    def add(day, model, req, tin, tout):
        d = by_day.setdefault(day, {"requests": 0, "inTokens": 0, "outTokens": 0, "byModel": {}})
        m = d["byModel"].setdefault(model, {"requests": 0, "inTokens": 0, "outTokens": 0})
        for t in (d, m):
            t["requests"] += req
            t["inTokens"] += tin
            t["outTokens"] += tout

    for state_path in sorted(glob.glob(os.path.join(SESSIONS, "*.json"))):
        try:
            with open(state_path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        st = d.get("session_state") or {}
        turns = (st.get("conversation_metadata") or {}).get("user_turn_metadatas") or []
        if not turns:
            continue
        mi = (st.get("rts_model_state") or {}).get("model_info") or {}
        model = norm_model(mi.get("model_id") or mi.get("model_name"))
        window = mi.get("context_window_tokens") or DEFAULT_WINDOW
        a_chars = assistant_chars(state_path[:-len(".json")] + ".jsonl")
        pcts = resolve_pcts(turns)

        used = False
        prev = None
        for t, pct in zip(turns, pcts):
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
                day = utc_day(d.get("updated_at"))
            add(day, model, n, tin, tout)
            used = True

        if used:
            sessions += 1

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
        "note": "kiro session state has no real tokens (input_token_count/output_token_count are always 0); "
                "input estimated from context_usage_percentage x context window, output from jsonl char count x0.32, requests are real",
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
