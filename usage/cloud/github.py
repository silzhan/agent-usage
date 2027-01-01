# -*- coding: utf-8 -*-
"""GitHub REST / Contents API transport (network I/O only; no ledger math)."""
import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from usage import core

CloudError = core.CloudError
BranchNotFoundError = core.BranchNotFoundError
MAX_FILE_BYTES = core.MAX_FILE_BYTES
SHARD_VERSION = core.SHARD_VERSION
MACHINE_RE = core.MACHINE_RE
DEFAULT_OWNER = core.DEFAULT_OWNER
DEFAULT_REPO = core.DEFAULT_REPO
DEFAULT_BRANCH = core.DEFAULT_BRANCH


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
