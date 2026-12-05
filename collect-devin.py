#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""collect-devin.py - real token usage from the Devin CLI session database.

The Devin CLI keeps every session row in %APPDATA%/devin/cli/sessions.db.
Each assistant message node stores its per-request usage in metadata.metrics:

    {"input_tokens": ..., "output_tokens": ..., "cache_read_tokens": ...,
     "context_input_tokens": ..., "generation_model": ...}

input_tokens does NOT include cache reads: input_tokens + cache_read_tokens
equals context_input_tokens, which equals the transcript's prompt_tokens on
every session checked (2026-12), so the input side is the sum of both -- never
add cache on top of prompt/prompt_tokens from the ATIF export.

The same logical message is stored multiple times: message_nodes is a forest of
branches/subagents and repeats rows per node. message_id is stable across those
copies (and so are their metrics, verified on every duplicate), so rows are
deduped on (session_id, message_id).

Every database is opened read-only (`mode=ro`); a read-write connect would
checkpoint the -wal into another live application's data file.

Emits the same roots[] schema as collect-ccswitch.py.
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB_PATH = os.path.join(os.environ.get("APPDATA", ""), "devin", "cli", "sessions.db")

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
    """metadata.created_at is ISO-8601 UTC with a Z suffix; the 9-digit fraction
    breaks datetime.fromisoformat before 3.11, so only the date part is parsed."""
    m = _DAY_RE.match(s or "")
    return m.group(1) if m else "unknown"


def main():
    if not os.path.exists(DB_PATH):
        print(json.dumps({"generatedAt": None, "roots": [],
                          "note": "devin: sessions.db not found"}, ensure_ascii=False))
        return

    con = sqlite3.connect("file:" + DB_PATH.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT n.session_id, n.chat_message, s.model, s.hidden"
            " FROM message_nodes n JOIN sessions s ON s.id = n.session_id"
        ).fetchall()
    finally:
        con.close()

    by_day = {}
    sessions = set()
    seen = set()

    def add(day, model, tin, tout):
        d = by_day.setdefault(day, {"requests": 0, "inTokens": 0, "outTokens": 0, "byModel": {}})
        m = d["byModel"].setdefault(model, {"requests": 0, "inTokens": 0, "outTokens": 0})
        for t in (d, m):
            t["requests"] += 1
            t["inTokens"] += tin
            t["outTokens"] += tout

    for sid, chat_message, sess_model, hidden in rows:
        if hidden:
            continue  # hidden sessions are the CLI's deleted-history rows
        try:
            o = json.loads(chat_message)
        except (ValueError, TypeError):
            continue
        if o.get("role") != "assistant":
            continue
        md = o.get("metadata") or {}
        met = md.get("metrics")
        if not isinstance(met, dict):
            continue  # message was never answered by the model
        key = (sid, o.get("message_id"))
        if key in seen:
            continue
        seen.add(key)
        it = int(met.get("input_tokens") or 0) + int(met.get("cache_read_tokens") or 0)
        ot = int(met.get("output_tokens") or 0)
        if not (it or ot):
            continue
        day = utc_day(md.get("created_at")) or "unknown"
        add(day, norm_model(md.get("generation_model") or sess_model), it, ot)
        sessions.add(sid)

    if not by_day:
        print(json.dumps({"generatedAt": None, "roots": [],
                          "note": "devin: no session usage found"}, ensure_ascii=False))
        return

    days = [dict(day=k, **by_day[k]) for k in sorted(by_day)]
    for d in days:
        d["realTokens"] = d["inTokens"] + d["outTokens"]
        d["estTokens"] = 0
    print(json.dumps({
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": "devin sessions.db message_nodes carry real per-request usage; "
                "input side = input_tokens + cache_read_tokens",
        "roots": [{
            "key": "devin", "label": "Devin CLI (sessions.db)", "sessions": len(sessions),
            "real": True, "source": "sqlite",
            "requests": sum(d["requests"] for d in days),
            "inTokens": sum(d["inTokens"] for d in days),
            "outTokens": sum(d["outTokens"] for d in days),
            "realTokens": sum(d["realTokens"] for d in days),
            "estTokens": 0,
            "days": days,
        }],
    }, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
