#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""cloud_sync.py - multi-machine usage aggregation via GitHub Contents API.

Each machine keeps a local ledger (usage-ledger.json) of whitelisted numeric aggregates
per (source key, UTC day, model), retaining the historical MAX of each counter so local
transcript cleanup never rolls back already-recorded history.

The ledger is uploaded to a dedicated data branch (default: usage-data) at
    machines/<machineId>.json
using the GitHub Contents API. Local git working tree and main branch are never touched.
Cross-machine totals are produced by SUMMING shards across different machineIds.

Only whitelisted numeric fields and labels (source key/label, model name, token/request/cost
counters, UTC date) ever leave the machine. Prompts, file paths and transcript text are never
included. Token lives only in local cloud-config.json (gitignored) or env USAGE_CLOUD_TOKEN.
"""
import argparse
import base64
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "cloud-config.json")
LEDGER_PATH = os.path.join(BASE_DIR, "usage-ledger.json")
REMOTE_CACHE_PATH = os.path.join(BASE_DIR, "cloud-remote-cache.json")
LOCAL_SERVER_URL = "http://127.0.0.1:8765"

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


class CloudError(Exception):
    pass


class BranchNotFoundError(CloudError):
    pass


def _now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _num(v, is_float=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return 0.0 if is_float else 0
    return round(float(v), 4) if is_float else int(v)


def _atomic_write_json(path, obj, indent=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent,
                  separators=None if indent else (",", ":"))
        f.write("\n" if indent else "")
    os.replace(tmp, path)


def _read_json_file(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def read_raw_config(config_path=CONFIG_PATH):
    return _read_json_file(config_path)


def save_raw_config(cfg, config_path=CONFIG_PATH):
    d = os.path.dirname(os.path.abspath(config_path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    _atomic_write_json(config_path, cfg, indent=2)


def _safe_int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _token_from_git_credential(host="github.com"):
    """Reuse an already-stored git credential for github.com, without any interactive prompt."""
    try:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
        p = subprocess.run(
            ["git", "-c", "credential.interactive=false", "credential", "fill"],
            input=("protocol=https\nhost=%s\n\n" % host).encode("utf-8"),
            capture_output=True, timeout=8, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if p.returncode != 0:
        return ""
    for line in p.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("password="):
            return line[len("password="):].strip()
    return ""


def resolve_config(config_path=CONFIG_PATH):
    """Resolve config/env/git-credential into runtime settings (token never persisted by us)."""
    raw = read_raw_config(config_path)
    token = (os.environ.get("USAGE_CLOUD_TOKEN") or os.environ.get("GITHUB_TOKEN")
             or raw.get("token") or "").strip()
    token_source = "explicit" if token else ""
    if not token and raw.get("autoGitCredential", True) is not False:
        token = _token_from_git_credential()
        if token:
            token_source = "credential"
    err = None
    raw_mid = str(raw.get("machineId") or "").strip()
    mid = raw_mid
    if raw_mid and not MACHINE_RE.match(raw_mid):
        err = "cloud-config.json 里的 machineId 只能包含字母、数字、下划线、连字符（1-40 位）"
    elif not raw_mid:
        mid = "pc-" + secrets.token_hex(4)
        # Only persist when cloud is actually configured (or config file already exists);
        # pure-local users running server.py / status must see zero new files in the repo dir.
        if token or os.path.exists(config_path):
            raw["machineId"] = mid
            try:
                save_raw_config(raw, config_path)
            except OSError as e:
                err = "无法写入本机 cloud-config.json: %s" % e

    owner = str(raw.get("owner") or DEFAULT_OWNER).strip()
    repo = str(raw.get("repo") or DEFAULT_REPO).strip()
    branch = str(raw.get("branch") or DEFAULT_BRANCH).strip()
    if not REPO_PART_RE.match(owner) or not REPO_PART_RE.match(repo):
        err = err or "cloud-config.json 里的 owner/repo 格式不正确"
    if not BRANCH_RE.match(branch) or ".." in branch or branch.endswith("/"):
        err = err or "cloud-config.json 里的 branch 格式不正确"

    mlabel = "".join(ch for ch in str(raw.get("machineLabel") or "") if ord(ch) >= 32).strip()[:24]
    push_iv = max(30, _safe_int(raw.get("pushIntervalSec"), 300))
    pull_iv = max(20, _safe_int(raw.get("pullIntervalSec"), 120))
    enabled = bool(token) and raw.get("enabled", True) is not False and not err
    return {
        "enabled": enabled,
        "token": token,
        "tokenSource": token_source,
        "machineLabel": mlabel,
        "owner": owner,
        "repo": repo,
        "branch": branch,
        "machineId": mid,
        "pushIntervalSec": push_iv,
        "pullIntervalSec": pull_iv,
        "configError": err,
    }


# ---------------------------------------------------------------------------
# Ledger & shard math (pure functions)
# ---------------------------------------------------------------------------

def load_ledger(path=LEDGER_PATH):
    st = _read_json_file(path)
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


def update_ledger(ledger, roots, hidden_keys=()):
    """Fold one local scan's roots into ledger using per-counter historical MAX.

    Days/models absent from the current scan are NEVER removed: once a local source file
    is cleaned up, previously recorded days stay in the ledger (and in cloud history).
    Returns True when the ledger changed.
    """
    hidden = set(hidden_keys or ())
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


def merge_shards(shards, hidden_keys=()):
    """Sum usage across DIFFERENT machines' shards per (key, day, model).

    Caller is responsible for deduplicating same-machine entries before passing shards in
    (i.e. pass at most one shard per machine). Builds brand-new dicts, never aliases inputs.
    """
    hidden = set(hidden_keys or ())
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


# ---------------------------------------------------------------------------
# GitHub REST client (standard library only)
# ---------------------------------------------------------------------------

def _quote_path(p):
    return "/".join(urllib.parse.quote(seg, safe="") for seg in p.split("/"))


class GitHubClient:
    def __init__(self, token="", owner=DEFAULT_OWNER, repo=DEFAULT_REPO,
                 api_base="https://api.github.com"):
        self.token = token or ""
        self.owner = owner
        self.repo = repo
        self.api_base = api_base.rstrip("/")

    def _repo_path(self, suffix=""):
        return "/repos/%s/%s%s" % (
            urllib.parse.quote(self.owner, safe=""),
            urllib.parse.quote(self.repo, safe=""), suffix)

    def _request(self, method, path, body=None, timeout=20):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-usage-cloud-sync",
        }
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.api_base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.getcode()
                raw = resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read() or b""
            except OSError:
                raw = b""
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            raise CloudError("GitHub 网络请求失败 (%s %s): %s" % (method, path, reason))
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                parsed = None
        return status, parsed

    @staticmethod
    def _err_msg(parsed, status):
        if isinstance(parsed, dict) and parsed.get("message"):
            return "%s (HTTP %s)" % (parsed["message"], status)
        return "HTTP %s" % status

    def get_repo_info(self):
        """GET /repos/{owner}/{repo} -> (status, parsed_json)."""
        return self._request("GET", self._repo_path())

    def branch_exists(self, branch):
        st, parsed = self._request(
            "GET", self._repo_path("/branches/" + urllib.parse.quote(branch, safe="/")))
        if st == 200:
            return True
        if st == 404:
            return False
        raise CloudError("检查分支 %s 失败: %s（请检查仓库名、Token 是否有效）"
                         % (branch, self._err_msg(parsed, st)))

    def ensure_branch(self, branch=DEFAULT_BRANCH):
        """Create an orphan data branch if missing; never touches local git or main."""
        if self.branch_exists(branch):
            return True
        # Preferred: orphan branch whose tree only holds machines/.gitkeep (no code files).
        # Note GitHub rejects {"tree": []} with 422 "Invalid tree info", so seed one tiny file.
        st1, tree = self._request("POST", self._repo_path("/git/trees"), {
            "tree": [{"path": "machines/.gitkeep", "mode": "100644", "type": "blob",
                      "content": "Machine usage shards live in machines/<machineId>.json.\n"}],
        })
        if 200 <= st1 < 300 and isinstance(tree, dict) and tree.get("sha"):
            st2, commit = self._request("POST", self._repo_path("/git/commits"), {
                "message": "chore: init %s branch for usage shards" % branch,
                "tree": tree["sha"], "parents": [],
            })
            if 200 <= st2 < 300 and isinstance(commit, dict) and commit.get("sha"):
                st3, res = self._request("POST", self._repo_path("/git/refs"), {
                    "ref": "refs/heads/" + branch, "sha": commit["sha"],
                })
                if (200 <= st3 < 300) or st3 == 422 or self.branch_exists(branch):
                    return True
        # Fallback: create branch pointing at default branch head (Contents API only adds machines/*.json).
        st_r, info = self.get_repo_info()
        if not (200 <= st_r < 300 and isinstance(info, dict)):
            raise CloudError("无法读取仓库信息: %s。请确认 Token 对该仓库有 Contents: Read and write 权限，"
                             "且仓库路径 owner/repo 正确" % self._err_msg(info, st_r))
        default_branch = info.get("default_branch") or "main"
        st_ref, ref_info = self._request(
            "GET", self._repo_path("/git/ref/heads/" + urllib.parse.quote(default_branch, safe="/")))
        sha = ((ref_info or {}).get("object") or {}).get("sha") if isinstance(ref_info, dict) else None
        if not sha:
            raise CloudError("读取默认分支 %s 失败: %s" % (default_branch, self._err_msg(ref_info, st_ref)))
        st_c, res = self._request("POST", self._repo_path("/git/refs"), {
            "ref": "refs/heads/" + branch, "sha": sha,
        })
        if (200 <= st_c < 300) or st_c == 422 or self.branch_exists(branch):
            return True
        raise CloudError("创建数据分支 %s 失败: %s（Token 需要 Contents: Read and write 权限）"
                         % (branch, self._err_msg(res, st_c)))

    def get_contents(self, path, ref):
        q = urllib.parse.urlencode({"ref": ref})
        st, parsed = self._request("GET", self._repo_path("/contents/" + _quote_path(path)) + "?" + q)
        if st == 404:
            return None
        if st != 200:
            raise CloudError("读取 %s 失败: %s" % (path, self._err_msg(parsed, st)))
        return parsed

    def get_file(self, path, ref):
        obj = self.get_contents(path, ref)
        if obj is None:
            return None, None
        if isinstance(obj, list):
            raise CloudError("%s 是目录而不是文件" % path)
        sha = obj.get("sha")
        content = obj.get("content")
        if obj.get("encoding") == "base64" and isinstance(content, str):
            try:
                text = base64.b64decode(content.encode("ascii")).decode("utf-8")
            except (ValueError, UnicodeDecodeError) as e:
                raise CloudError("解码 %s 内容失败: %s" % (path, e))
            return text, sha
        raise CloudError("无法读取 %s 文本内容（文件可能超过 1MB）" % path)

    def put_file(self, path, text, branch, message):
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        ep = self._repo_path("/contents/" + _quote_path(path))
        last_err = None
        for attempt in range(3):
            meta = self.get_contents(path, ref=branch)
            sha = meta.get("sha") if isinstance(meta, dict) else None
            body = {"message": message, "content": b64, "branch": branch}
            if sha:
                body["sha"] = sha
            st, parsed = self._request("PUT", ep, body)
            if 200 <= st < 300:
                csha = ((parsed or {}).get("commit") or {}).get("sha") if isinstance(parsed, dict) else None
                return csha, sha
            if st == 404:
                raise BranchNotFoundError("上传 %s 返回 404（数据分支 %s 不存在）" % (path, branch))
            last_err = self._err_msg(parsed, st)
            if st in (409, 422) and attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            break
        raise CloudError("上传 %s 失败: %s" % (path, last_err))

    def list_files(self, dir_path, branch):
        obj = self.get_contents(dir_path, ref=branch)
        if obj is None:
            return None
        if not isinstance(obj, list):
            raise CloudError("%s 不是目录" % dir_path)
        return obj


def fetch_remote_self_shard(client, branch, machine_id):
    """Fetch this machine's previously uploaded shard (None when not yet uploaded)."""
    text, _ = client.get_file("machines/%s.json" % machine_id, ref=branch)
    if text is None:
        return None
    try:
        old = json.loads(text)
    except ValueError:
        return None
    if not isinstance(old, dict) or old.get("version") != SHARD_VERSION or not isinstance(old.get("sources"), dict):
        return None
    return old


def push_shard(client, branch, machine_id, shard):
    text = json.dumps(shard, ensure_ascii=False, separators=(",", ":"))
    size = len(text.encode("utf-8"))
    if size > MAX_FILE_BYTES:
        raise CloudError("用量分片已达 %.2f MB，超过 GitHub Contents API 1MB 限制" % (size / 1000000.0,))
    path = "machines/%s.json" % machine_id
    client.ensure_branch(branch)
    try:
        csha, _ = client.put_file(path, text, branch, "data(%s): update usage snapshot" % machine_id)
    except BranchNotFoundError:
        client.ensure_branch(branch)
        csha, _ = client.put_file(path, text, branch, "data(%s): update usage snapshot" % machine_id)
    return size, csha, path


def pull_shards(client, branch):
    """Fetch all machine shards. Network/API errors raise (keeping caller's old cache);
    malformed individual JSON files are skipped with a warning instead of breaking all."""
    items = client.list_files("machines", branch)
    if items is None:
        return {}, []
    remote = {}
    warns = []
    for it in items:
        if not isinstance(it, dict) or it.get("type") != "file":
            continue
        name = str(it.get("name") or "")
        if not name.endswith(".json"):
            continue
        text, _ = client.get_file(it.get("path") or ("machines/" + name), ref=branch)
        if text is None:
            continue
        try:
            d = json.loads(text)
        except ValueError:
            warns.append("%s: JSON 解析失败，已跳过" % name)
            continue
        if (not isinstance(d, dict) or d.get("version") != SHARD_VERSION
                or not isinstance(d.get("machineId"), str) or not MACHINE_RE.match(d["machineId"])
                or not isinstance(d.get("sources"), dict)):
            warns.append("%s: 分片格式不正确，已跳过" % name)
            continue
        remote[d["machineId"]] = d
    return remote, warns


# ---------------------------------------------------------------------------
# Background coordinator used by server.py
# ---------------------------------------------------------------------------

class CloudSyncManager:
    def __init__(self, config_path=CONFIG_PATH, ledger_path=LEDGER_PATH,
                 remote_cache_path=REMOTE_CACHE_PATH, client_factory=None):
        self.config_path = config_path
        self.ledger_path = ledger_path
        self.remote_cache_path = remote_cache_path
        self.client_factory = client_factory or (
            lambda cfg: GitHubClient(cfg["token"], cfg["owner"], cfg["repo"]))
        self._lock = threading.RLock()
        self._cfg_cache = None
        self._cfg_stamp = None
        self._loaded = False
        self._ledger = None
        self._remote = {}
        self._last_push_ts = 0.0
        self._last_pull_ts = 0.0
        self._push_running = False
        self._pull_running = False
        self._push_error = None
        self._pull_error = None
        self._last_push_at = None
        self._last_pull_at = None
        self._perm_token_checked = None
        self._perm_ok = False
        self._perm_probe_running = False

    def _current_config(self):
        try:
            st = os.stat(self.config_path)
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        env_tok = bool(os.environ.get("USAGE_CLOUD_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        key = (stamp, env_tok)
        with self._lock:
            if self._cfg_cache is None or self._cfg_stamp != key:
                new_cfg = resolve_config(self.config_path)
                old = self._cfg_cache
                if (old is None or old.get("token") != new_cfg.get("token")
                        or old.get("tokenSource") != new_cfg.get("tokenSource")):
                    self._perm_token_checked = None
                    self._perm_ok = False
                    self._perm_probe_running = False
                self._cfg_cache = new_cfg
                try:
                    st2 = os.stat(self.config_path)
                    key = ((st2.st_mtime_ns, st2.st_size), env_tok)
                except OSError:
                    key = (None, env_tok)
                self._cfg_stamp = key
            return self._cfg_cache

    def _ensure_perm_probe(self, cfg):
        with self._lock:
            if self._perm_probe_running or self._perm_token_checked == cfg["token"]:
                return
            self._perm_probe_running = True
            t = threading.Thread(target=self._run_perm_probe, args=(cfg,), daemon=True)
        t.start()

    def _run_perm_probe(self, cfg):
        """Only auto-sync via ambient git credential when token can actually push to this repo."""
        ok = False
        try:
            client = self.client_factory(cfg)
            st, info = client.get_repo_info()
            if st == 200 and isinstance(info, dict):
                perms = info.get("permissions") or {}
                ok = bool(perms.get("push") or perms.get("admin"))
        except Exception:
            ok = False
        with self._lock:
            if self._cfg_cache and self._cfg_cache.get("token") == cfg.get("token"):
                self._perm_token_checked = cfg["token"]
                self._perm_ok = ok
            self._perm_probe_running = False

    def enabled(self):
        cfg = self._current_config()
        if not cfg["enabled"]:
            return False
        if cfg.get("tokenSource") == "credential":
            # Ambient git credential: verify push permission in background first, so
            # someone cloning without write access stays in pure-local mode silently.
            self._ensure_perm_probe(cfg)
            with self._lock:
                return self._perm_ok
        return True

    def config_error(self):
        return self._current_config().get("configError")

    def _load_state_locked(self):
        if self._loaded:
            return
        self._ledger = load_ledger(self.ledger_path)
        raw = _read_json_file(self.remote_cache_path)
        shards = raw.get("shards") if isinstance(raw.get("shards"), dict) else {}
        self._remote = {k: v for k, v in shards.items() if isinstance(v, dict) and isinstance(v.get("sources"), dict)}
        self._loaded = True

    def _do_push(self, cfg, shard_snapshot, hidden_keys=()):
        try:
            client = self.client_factory(cfg)
            old_self = fetch_remote_self_shard(client, cfg["branch"], cfg["machineId"])
            with self._lock:
                self._load_state_locked()
                if old_self:
                    update_ledger(self._ledger, merge_shards([old_self], hidden_keys=hidden_keys), hidden_keys)
                    try:
                        _atomic_write_json(self.ledger_path, self._ledger)
                    except OSError:
                        pass
                shard_snapshot = ledger_to_shard(self._ledger, cfg["machineId"],
                                                 machine_label=cfg.get("machineLabel"))
            _, _, _ = push_shard(client, cfg["branch"], cfg["machineId"], shard_snapshot)
            with self._lock:
                self._last_push_at = _now_str()
                self._push_error = None
                self._remote[cfg["machineId"]] = shard_snapshot
                self._save_remote_locked()
        except Exception as e:
            with self._lock:
                self._push_error = str(e)[:300]
        finally:
            with self._lock:
                self._push_running = False

    def _do_pull(self, cfg):
        try:
            client = self.client_factory(cfg)
            remote, warns = pull_shards(client, cfg["branch"])
            with self._lock:
                self._remote = remote
                self._save_remote_locked()
                self._last_pull_at = _now_str()
                self._pull_error = ("部分云端分片被跳过: " + "; ".join(warns[:3])) if warns else None
        except Exception as e:
            with self._lock:
                self._pull_error = str(e)[:300]
        finally:
            with self._lock:
                self._pull_running = False

    def _save_remote_locked(self):
        try:
            _atomic_write_json(self.remote_cache_path,
                               {"version": 1, "shards": self._remote})
        except OSError:
            pass

    def combine(self, local_data, force=False, hidden_keys=()):
        """Merge local ledger + cached remote shards; schedule due background push/pull."""
        cfg = self._current_config()
        if not cfg["enabled"] or local_data is None:
            return local_data
        threads = []
        with self._lock:
            self._load_state_locked()
            changed = update_ledger(self._ledger, local_data.get("roots") or [], hidden_keys)
            local_shard = ledger_to_shard(self._ledger, cfg["machineId"],
                                          machine_label=cfg.get("machineLabel"))
            if changed or force:
                try:
                    _atomic_write_json(self.ledger_path, self._ledger)
                except OSError as e:
                    self._push_error = "写入本机账本失败: %s" % e

            now = time.time()
            push_due = (force and now - self._last_push_ts >= 30) or (
                now - self._last_push_ts >= cfg["pushIntervalSec"])
            pull_due = (force and now - self._last_pull_ts >= 20) or (
                now - self._last_pull_ts >= cfg["pullIntervalSec"])
            if push_due and not self._push_running:
                self._push_running = True
                self._last_push_ts = now
                t = threading.Thread(target=self._do_push, args=(cfg, local_shard, tuple(hidden_keys or ())),
                                     daemon=True)
                threads.append(t)
            if pull_due and not self._pull_running:
                self._pull_running = True
                self._last_pull_ts = now
                t = threading.Thread(target=self._do_pull, args=(cfg,), daemon=True)
                threads.append(t)

            others = [s for mid, s in self._remote.items() if mid != cfg["machineId"]]
            merged_roots = merge_shards([local_shard] + others, hidden_keys)
            machines = sorted(set(self._remote.keys()) | {cfg["machineId"]})
            errors = []
            for e in (self._push_error, self._pull_error):
                if e and e not in errors:
                    errors.append(e)
            status = {
                "enabled": True,
                "repo": "%s/%s" % (cfg["owner"], cfg["repo"]),
                "branch": cfg["branch"],
                "machineId": cfg["machineId"],
                "machines": machines,
                "pushing": self._push_running,
                "pulling": self._pull_running,
                "lastPushAt": self._last_push_at,
                "lastPullAt": self._last_pull_at,
                "errors": errors,
            }

        # Per-machine breakdown so the UI's "按电脑" view can attribute usage to each PC.
        machines_info = [{
            "machineId": cfg["machineId"],
            "label": cfg.get("machineLabel") or cfg["machineId"],
            "self": True,
            "updatedAt": local_shard.get("updatedAt") or "",
            "roots": merge_shards([local_shard], hidden_keys),
        }]
        for mid in sorted(self._remote.keys()):
            if mid == cfg["machineId"]:
                continue
            s = self._remote[mid]
            ml = s.get("machineLabel")
            machines_info.append({
                "machineId": mid,
                "label": ml if isinstance(ml, str) and ml else mid,
                "self": False,
                "updatedAt": s.get("updatedAt") or "",
                "roots": merge_shards([s], hidden_keys),
            })
        machines_info[1:] = sorted(machines_info[1:], key=lambda m: (m["label"], m["machineId"]))

        payload = dict(local_data)
        payload["roots"] = merged_roots
        payload["cloud"] = status
        payload["machines"] = machines_info
        for t in threads:
            t.start()
        return payload


# ---------------------------------------------------------------------------
# Standalone CLI (works without browser open; scheduled tasks can call push)
# ---------------------------------------------------------------------------

def _fetch_local_from_server(url=LOCAL_SERVER_URL + "/api/usage?local=1"):
    req = urllib.request.Request(url, headers={"User-Agent": "agent-usage-cloud-sync"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        d = json.loads(resp.read().decode("utf-8-sig"))
    if not isinstance(d, dict) or d.get("localOnly") is not True or not isinstance(d.get("roots"), list):
        raise CloudError("本机 8765 端口运行的 server.py 不支持 ?local=1（可能是旧进程）。"
                         "请先重启 server.py 再推送，或加 --scan 独立扫描。")
    return d


def _scan_direct_local():
    import server
    data, _ = server.get_local_usage(force=True)
    for _ in range(90):
        if data is not None:
            return data
        time.sleep(2)
        data, _ = server.get_local_usage(force=False)
    raise CloudError("本地扫描超时未完成")


def get_local_payload_for_push(scan_direct=False):
    if scan_direct:
        return _scan_direct_local()
    try:
        return _fetch_local_from_server()
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
            return _scan_direct_local()
        raise CloudError("访问本机 server.py 失败: %s（如未启动可加 --scan 直接本地扫描）" % e)
    except TimeoutError:
        raise CloudError("本机 server.py 扫描超时（可能正在全量扫描），请稍后再推送")


def _print_token_help():
    print("未配置 GitHub Token。步骤：")
    print("  1. GitHub 网页 -> Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens")
    print("  2. Repository access 选 Only select repositories -> %s/%s" % (DEFAULT_OWNER, DEFAULT_REPO))
    print("  3. Permissions -> Repository permissions -> Contents 设为 Read and write，生成 Token")
    print("  4. 然后运行（或设环境变量 USAGE_CLOUD_TOKEN）：")
    print('     python cloud_sync.py setup --token <你的Token> --machine-id <本机别名>')


def _cmd_setup(args):
    raw = read_raw_config()
    if args.token:
        raw["token"] = args.token.strip()
    if args.machine_id:
        if not MACHINE_RE.match(args.machine_id):
            print("machineId 只能包含字母、数字、_、-（1-40 位）")
            return 2
        raw["machineId"] = args.machine_id
    for k, val in (("owner", args.owner), ("repo", args.repo), ("branch", args.branch)):
        if val:
            raw[k] = val.strip()
    try:
        save_raw_config(raw)
    except OSError as e:
        print("写入 cloud-config.json 失败: %s" % e)
        return 1
    cfg = resolve_config()
    if not cfg["token"]:
        _print_token_help()
        return 2
    if not cfg["enabled"]:
        print("配置无效: %s" % cfg.get("configError"))
        return 2
    client = GitHubClient(cfg["token"], cfg["owner"], cfg["repo"])
    try:
        client.ensure_branch(cfg["branch"])
    except CloudError as e:
        print("初始化数据分支失败: %s" % e)
        return 1
    print("已就绪：仓库 %s/%s 的数据分支 %s 已存在。" % (cfg["owner"], cfg["repo"], cfg["branch"]))
    print("本机 machineId = %s（注意：每台电脑的 machineId 必须不同！）" % cfg["machineId"])
    print("下一步：运行 python cloud_sync.py push 上传一次，或启动 python server.py 自动定时同步。")
    if cfg.get("tokenSource") == "credential":
        print("Token 来源：自动复用本机 git 凭证（未写入 cloud-config.json，不会落盘）。")
    else:
        print("提醒：cloud-config.json 已在 .gitignore 中，切勿把 Token 发到公开地方。")
    return 0


def _cmd_push(args):
    cfg = resolve_config()
    if not cfg["enabled"]:
        if cfg.get("configError"):
            print("配置错误: %s" % cfg["configError"])
        else:
            _print_token_help()
        return 2
    try:
        local = get_local_payload_for_push(scan_direct=args.scan)
        hk = _hidden_keys()
        ledger = load_ledger()
        update_ledger(ledger, local.get("roots") or [], hidden_keys=hk)
        client = GitHubClient(cfg["token"], cfg["owner"], cfg["repo"])
        old_self = fetch_remote_self_shard(client, cfg["branch"], cfg["machineId"])
        if old_self:
            update_ledger(ledger, merge_shards([old_self], hidden_keys=hk), hidden_keys=hk)
        _atomic_write_json(LEDGER_PATH, ledger)
        shard = ledger_to_shard(ledger, cfg["machineId"], machine_label=cfg.get("machineLabel"))
        size, csha, path = push_shard(client, cfg["branch"], cfg["machineId"], shard)
        print("已上传 %s（%.1f KB，commit %s），包含 %d 个来源。"
              % (path, size / 1024.0, (csha or "")[:8], len(shard["sources"])))
        return 0
    except (CloudError, OSError, ValueError) as e:
        print("推送失败: %s" % e)
        return 1


def _hidden_keys():
    try:
        import server
        return getattr(server, "HIDDEN_SOURCE_KEYS", set())
    except Exception:
        return {"ccs-opencode"}


def _cmd_pull(args):
    cfg = resolve_config()
    if not cfg["token"]:
        _print_token_help()
        return 2
    client = GitHubClient(cfg["token"], cfg["owner"], cfg["repo"])
    try:
        remote, warns = pull_shards(client, cfg["branch"])
        _atomic_write_json(REMOTE_CACHE_PATH, {"version": 1, "shards": remote})
    except (CloudError, OSError) as e:
        print("拉取失败: %s" % e)
        return 1
    for w in warns:
        print("警告: " + w)
    print("已拉取 %d 个机器分片并写入本地缓存（server.py 下一轮自动拉取后生效）：" % len(remote))
    for mid, shard in sorted(remote.items()):
        roots = merge_shards([shard])
        in_tok = sum(r.get("inTokens", 0) for r in roots)
        out_tok = sum(r.get("outTokens", 0) for r in roots)
        days = sorted({d["day"] for r in roots for d in r.get("days", [])})
        span = ("%s ~ %s" % (days[0], days[-1])) if days else "无数据"
        tag = "（本机）" if mid == cfg["machineId"] else ""
        print("  - %s%s: %d 天 (%s)，累计输入 %d / 输出 %d tokens，更新于 %s"
              % (mid, tag, len(days), span, in_tok, out_tok, shard.get("updatedAt", "")))
    return 0


def _cmd_status(args):
    cfg = resolve_config()
    ledger = load_ledger()
    days = {day for src in ledger["sources"].values() for day in (src.get("days") or {})}
    cache = _read_json_file(REMOTE_CACHE_PATH)
    remote = cache.get("shards") if isinstance(cache.get("shards"), dict) else {}
    print("云端配置: %s" % ("已启用" if cfg["enabled"] else "未启用（本机独立模式）"))
    if cfg.get("configError"):
        print("配置错误: %s" % cfg["configError"])
    print("仓库/分支: %s/%s @ %s" % (cfg["owner"], cfg["repo"], cfg["branch"]))
    mid_disp = cfg["machineId"] if (cfg["token"] or os.path.exists(CONFIG_PATH)) else "（首次同步时自动生成或用 --machine-id 指定）"
    src_label = {"explicit": "配置文件/环境变量", "credential": "本机 git 凭证自动复用（不落盘）"}.get(cfg.get("tokenSource"), "无")
    print("本机 machineId: %s，Token 来源: %s" % (mid_disp, src_label))
    print("本机账本: %d 个来源，%d 个日期" % (len(ledger["sources"]), len(days)))
    print("本地缓存的云端机器: %s" % (", ".join(sorted(remote.keys())) or "（暂无）"))
    try:
        d = _fetch_local_from_server()
        print("本机 server.py: 正在运行（支持 ?local=1）")
    except Exception:
        print("本机 server.py: 未运行或版本较旧")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="多电脑用量云端同步（GitHub 数据分支）")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("setup", help="保存 Token / machineId 并初始化 usage-data 分支")
    sp.add_argument("--token", help="GitHub fine-grained PAT（也可设环境变量 USAGE_CLOUD_TOKEN）")
    sp.add_argument("--machine-id", help="本机别名（每台电脑必须不同，如 home / work / laptop）")
    sp.add_argument("--owner")
    sp.add_argument("--repo")
    sp.add_argument("--branch")
    sp.set_defaults(fn=_cmd_setup)

    sp = sub.add_parser("push", help="立即把本机用量账本上传到云端自己名下")
    sp.add_argument("--scan", action="store_true", help="不经过本地 server.py，直接独立扫描本机")
    sp.set_defaults(fn=_cmd_push)

    sp = sub.add_parser("pull", help="立即拉取所有机器分片到本地缓存并打印摘要")
    sp.set_defaults(fn=_cmd_pull)

    sp = sub.add_parser("status", help="查看本机同步配置与缓存状态（不显示 Token）")
    sp.set_defaults(fn=_cmd_status)

    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return 0
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
