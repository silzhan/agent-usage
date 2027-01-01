# -*- coding: utf-8 -*-
"""Local usage ledger and cross-machine shard math (pure functions; no network I/O)."""
from usage import core

CloudError = core.CloudError
LEDGER_VERSION = core.LEDGER_VERSION
SHARD_VERSION = core.SHARD_VERSION
INT_FIELDS = core.INT_FIELDS
MODEL_INT_FIELDS = core.MODEL_INT_FIELDS
KEY_RE = core.KEY_RE
MACHINE_RE = core.MACHINE_RE
DAY_RE = core.DAY_RE
_num = core.num_value
_now_str = core.now_str
_atomic_write_json = core.atomic_write_json
_read_json_file = core.read_json_file


def load_ledger(path=None):
    st = _read_json_file(core.LEDGER_PATH if path is None else path)
    if st.get("version") == LEDGER_VERSION and isinstance(st.get("sources"), dict):
        return {"version": LEDGER_VERSION, "sources": st["sources"]}
    return {"version": LEDGER_VERSION, "sources": {}}


def _max_into(dst, src, fields, is_float=False):
    changed = False
    for f in fields:
        nv = _num(src.get(f), is_float)
        ov = _num(dst.get(f), is_float)
        if nv > ov:
            dst[f] = nv
            changed = True
        elif f not in dst:
            dst[f] = ov
    return changed


def update_ledger(ledger, roots, hidden_keys=None):
    """Fold one local scan's roots into ledger using per-counter historical MAX.

    Days/models absent from the current scan are NEVER removed: once a local source file
    is cleaned up, previously recorded days stay in the ledger (and in cloud history).
    Returns True when the ledger changed.
    """
    hidden = set(core.HIDDEN_SOURCE_KEYS if hidden_keys is None else hidden_keys)
    sources = ledger.setdefault("sources", {})
    changed = False
    for r in roots or []:
        if not isinstance(r, dict):
            continue
        key = r.get("key")
        if not isinstance(key, str) or not KEY_RE.match(key) or key in hidden:
            continue
        label = str(r.get("label") or key)[:120]
        real = bool(r.get("real"))
        src = sources.get(key)
        if not isinstance(src, dict) or not isinstance(src.get("days"), dict):
            src = {"label": label, "real": real, "days": {}}
            sources[key] = src
            changed = True
        if src.get("label") != label or src.get("real") != real:
            src["label"] = label
            src["real"] = real
            changed = True
        days = src["days"]
        for d in r.get("days") or []:
            if not isinstance(d, dict):
                continue
            day = d.get("day")
            if not isinstance(day, str) or not DAY_RE.match(day):
                continue
            dst = days.get(day)
            if not isinstance(dst, dict):
                dst = {f: 0 for f in INT_FIELDS}
                days[day] = dst
                changed = True
            if _max_into(dst, d, INT_FIELDS):
                changed = True
            if "costUsd" in d or "costUsd" in dst:
                if "costUsd" not in dst:
                    dst["costUsd"] = 0.0
                nv = _num(d.get("costUsd"), True)
                if nv > _num(dst["costUsd"], True):
                    dst["costUsd"] = nv
                    changed = True
            bm_src = d.get("byModel")
            if not isinstance(bm_src, dict):
                continue
            bm_dst = dst.setdefault("byModel", {})
            if not isinstance(bm_dst, dict):
                bm_dst = {}
                dst["byModel"] = bm_dst
            for mk, mv in bm_src.items():
                if not isinstance(mk, str) or not mk or len(mk) > 120 or not isinstance(mv, dict):
                    continue
                me = bm_dst.get(mk)
                if not isinstance(me, dict):
                    me = {f: 0 for f in MODEL_INT_FIELDS}
                    bm_dst[mk] = me
                    changed = True
                if _max_into(me, mv, MODEL_INT_FIELDS):
                    changed = True
                if "costUsd" in mv or "costUsd" in me:
                    if "costUsd" not in me:
                        me["costUsd"] = 0.0
                    nv = _num(mv.get("costUsd"), True)
                    if nv > _num(me["costUsd"], True):
                        me["costUsd"] = nv
                        changed = True
    return changed


def _clean_model_entry(m):
    out = {f: _num(m.get(f)) for f in MODEL_INT_FIELDS}
    if "costUsd" in m:
        out["costUsd"] = _num(m.get("costUsd"), True)
    return out


def _clean_day_entry(d):
    out = {f: _num(d.get(f)) for f in INT_FIELDS}
    if "costUsd" in d:
        out["costUsd"] = _num(d.get("costUsd"), True)
    bm = d.get("byModel")
    out["byModel"] = ({mk: _clean_model_entry(mv) for mk, mv in sorted(bm.items())
                       if isinstance(mk, str) and mk and len(mk) <= 120 and isinstance(mv, dict)}
                      if isinstance(bm, dict) else {})
    return out


def ledger_to_shard(ledger, machine_id, updated_at=None, machine_label=None):
    """Build an upload-safe shard using a strict field whitelist (no extra keys survive)."""
    if not MACHINE_RE.match(machine_id or ""):
        raise CloudError("非法 machineId: %r" % (machine_id,))
    sources = {}
    raw_sources = ledger.get("sources") if isinstance(ledger, dict) else None
    for key, src in (raw_sources or {}).items():
        if not isinstance(key, str) or not KEY_RE.match(key) or not isinstance(src, dict):
            continue
        days = src.get("days") if isinstance(src.get("days"), dict) else {}
        clean_days = {}
        for day, d in days.items():
            if isinstance(day, str) and DAY_RE.match(day) and isinstance(d, dict):
                clean_days[day] = _clean_day_entry(d)
        sources[key] = {
            "label": str(src.get("label") or key)[:120],
            "real": bool(src.get("real")),
            "days": clean_days,
        }
    out = {
        "version": SHARD_VERSION,
        "machineId": machine_id,
        "updatedAt": updated_at or _now_str(),
        "sources": sources,
    }
    ml = "".join(ch for ch in str(machine_label or "") if ord(ch) >= 32).strip()[:24]
    if ml:
        out["machineLabel"] = ml
    return out


def merge_shards(shards, hidden_keys=None):
    """Sum usage across DIFFERENT machines' shards per (key, day, model).

    Caller is responsible for deduplicating same-machine entries before passing shards in
    (i.e. pass at most one shard per machine). Builds brand-new dicts, never aliases inputs.
    """
    hidden = set(core.HIDDEN_SOURCE_KEYS if hidden_keys is None else hidden_keys)
    acc = {}
    for s in shards or []:
        if not isinstance(s, dict) or not isinstance(s.get("sources"), dict):
            continue
        for key, src in s["sources"].items():
            if not isinstance(key, str) or not KEY_RE.match(key) or key in hidden or not isinstance(src, dict):
                continue
            label = str(src.get("label") or key)[:120]
            a = acc.get(key)
            if a is None:
                a = {"label": label, "real": bool(src.get("real")), "days": {},
                     "costSeen": False, "costSum": 0.0}
                acc[key] = a
            else:
                a["real"] = a["real"] or bool(src.get("real"))
            days = src.get("days")
            if not isinstance(days, dict):
                continue
            for day, d in days.items():
                if not isinstance(day, str) or not DAY_RE.match(day) or not isinstance(d, dict):
                    continue
                da = a["days"].get(day)
                if da is None:
                    da = {f: 0 for f in INT_FIELDS}
                    da["costSeen"] = False
                    da["costUsd"] = 0.0
                    da["byModel"] = {}
                    a["days"][day] = da
                for f in INT_FIELDS:
                    da[f] += _num(d.get(f))
                if "costUsd" in d:
                    cv = _num(d.get("costUsd"), True)
                    da["costSeen"] = True
                    da["costUsd"] += cv
                    a["costSeen"] = True
                    a["costSum"] += cv
                bm = d.get("byModel")
                if isinstance(bm, dict):
                    for mk, mv in bm.items():
                        if not isinstance(mk, str) or not mk or len(mk) > 120 or not isinstance(mv, dict):
                            continue
                        ma = da["byModel"].get(mk)
                        if ma is None:
                            ma = {f: 0 for f in MODEL_INT_FIELDS}
                            ma["costSeen"] = False
                            ma["costUsd"] = 0.0
                            da["byModel"][mk] = ma
                        for f in MODEL_INT_FIELDS:
                            ma[f] += _num(mv.get(f))
                        if "costUsd" in mv:
                            ma["costSeen"] = True
                            ma["costUsd"] += _num(mv.get("costUsd"), True)

    roots = []
    for key, a in acc.items():
        days_out = []
        for day in sorted(a["days"]):
            da = a["days"][day]
            bm_out = {}
            for mk in sorted(da["byModel"]):
                ma = da["byModel"][mk]
                mo = {f: ma[f] for f in MODEL_INT_FIELDS}
                if ma["costSeen"]:
                    mo["costUsd"] = round(ma["costUsd"], 4)
                bm_out[mk] = mo
            do = {
                "day": day,
                "requests": da["requests"],
                "inTokens": da["inTokens"],
                "outTokens": da["outTokens"],
                "realTokens": da["realTokens"],
                "estTokens": da["estTokens"],
                "byModel": bm_out,
            }
            if da["costSeen"]:
                do["costUsd"] = round(da["costUsd"], 2)
            days_out.append(do)
        if not days_out:
            continue
        r = {
            "key": key,
            "label": a["label"],
            "app": core.app_of(key, a["label"]),
            "sessions": None,
            "real": a["real"],
            "requests": sum(d["requests"] for d in days_out),
            "inTokens": sum(d["inTokens"] for d in days_out),
            "outTokens": sum(d["outTokens"] for d in days_out),
            "realTokens": sum(d["realTokens"] for d in days_out),
            "estTokens": sum(d["estTokens"] for d in days_out),
            "days": days_out,
        }
        if a["costSeen"]:
            r["costUsd"] = round(a["costSum"], 2)
        roots.append(r)
    return roots
