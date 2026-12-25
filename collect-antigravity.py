#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""collect-antigravity.py - real token usage from the Antigravity CLI (agy).

Each conversation is a SQLite file in ~/.gemini/antigravity-cli/conversations.
Its tables hold protobuf blobs (no published schema; field numbers verified
against this data in 2026-12):

    steps.metadata      1 = created_at {1: seconds}, 9 = usage
    usage               1 = model enum, 2 = input, 3 = output, 5 = cache read,
                        11 = response id   (3 == 9 thinking + 10 reply)
    gen_metadata.data   1 = {4: usage, 19: model name}

input does NOT include cache reads, so the input side is 2 + 5.

Every database is opened read-only (`mode=ro`); a read-write connect would
checkpoint the -wal into another live application's data file.

Emits the same roots[] schema as collect-ccswitch.py.
"""
import glob
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB_DIR = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "conversations")

_MODEL_DATE_RE = re.compile(r"(-[a-z]{1,4})?-[0-9]{4,8}$")
_MODEL_TAIL_RE = re.compile(r"[-_.]+$")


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


def varint(b, i):
    r = shift = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 127) << shift
        if x < 128:
            return r, i
        shift += 7


def decode(b):
    """One protobuf level -> {field number: first value (int or bytes)}."""
    i, out = 0, {}
    while i < len(b):
        k, i = varint(b, i)
        wire = k & 7
        if wire == 0:
            v, i = varint(b, i)
        else:
            if wire == 2:
                n, i = varint(b, i)
            elif wire in (1, 5):
                n = 8 if wire == 1 else 4
            else:
                raise ValueError("unsupported wire type %d" % wire)
            v, i = b[i:i + n], i + n
        out.setdefault(k >> 3, v)
    return out


def read_db(path):
    con = sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        steps = con.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL").fetchall()
        gens = con.execute("SELECT data FROM gen_metadata WHERE data IS NOT NULL").fetchall()
    finally:
        con.close()
    return steps, gens


def main():
    by_day = {}
    sessions = set()
    seen = set()
    failed = []
    paths = glob.glob(os.path.join(DB_DIR, "*.db"))

    for path in paths:
        sid = os.path.basename(path)[:-3]
        try:
            steps, gens = read_db(path)
            names = {}  # model enum -> name
            for (data,) in gens:
                gen = decode(decode(data).get(1, b""))
                enum = decode(gen.get(4, b"")).get(1)
                if enum and gen.get(19):
                    names[enum] = gen[19].decode("utf-8", "replace")
            for idx, metadata in steps:
                md = decode(metadata)
                if 9 not in md:
                    continue
                u = decode(md[9])
                tin = u.get(2, 0) + u.get(5, 0)
                tout = u.get(3, 0)
                if not (tin or tout):
                    continue
                key = u.get(11) or (sid, idx)  # response id: copied conversations count once
                if key in seen:
                    continue
                seen.add(key)
                ts = decode(md.get(1, b"")).get(1)
                day = datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d") if ts else "unknown"
                model = norm_model(names.get(u.get(1)))
                d = by_day.setdefault(day, {"requests": 0, "inTokens": 0, "outTokens": 0, "byModel": {}})
                m = d["byModel"].setdefault(model, {"requests": 0, "inTokens": 0, "outTokens": 0})
                for t in (d, m):
                    t["requests"] += 1
                    t["inTokens"] += tin
                    t["outTokens"] += tout
                sessions.add(sid)
        except (sqlite3.Error, ValueError, IndexError) as e:
            failed.append("%s: %s" % (sid, e))

    if failed and len(failed) == len(paths):
        raise RuntimeError("every conversation failed to parse, e.g. " + failed[0])

    days = [dict(day=k, **by_day[k]) for k in sorted(by_day)]
    for d in days:
        d["realTokens"] = d["inTokens"] + d["outTokens"]
        d["estTokens"] = 0
    roots = [] if not days else [{
        "key": "antigravity", "label": "Antigravity CLI", "sessions": len(sessions),
        "real": True, "source": "sqlite",
        "requests": sum(d["requests"] for d in days),
        "inTokens": sum(d["inTokens"] for d in days),
        "outTokens": sum(d["outTokens"] for d in days),
        "realTokens": sum(d["realTokens"] for d in days),
        "estTokens": 0,
        "days": days,
    }]
    print(json.dumps({
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": "antigravity cli: real per-request usage; input side = input + cache read",
        "failed": failed,
        "roots": roots,
    }, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
