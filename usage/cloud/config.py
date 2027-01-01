# -*- coding: utf-8 -*-
"""Cloud sync local configuration and git credential resolution."""
import os
import subprocess
import secrets

from usage import core

CloudError = core.CloudError
MACHINE_RE = core.MACHINE_RE
REPO_PART_RE = core.REPO_PART_RE
BRANCH_RE = core.BRANCH_RE
DEFAULT_OWNER = core.DEFAULT_OWNER
DEFAULT_REPO = core.DEFAULT_REPO
DEFAULT_BRANCH = core.DEFAULT_BRANCH
DEFAULT_LOCAL_PORT = core.DEFAULT_LOCAL_PORT
_read_json_file = core.read_json_file
_atomic_write_json = core.atomic_write_json


def read_raw_config(config_path=None):
    if config_path is None:
        core.ensure_default_state_migrated()
    return _read_json_file(core.CLOUD_CONFIG_PATH if config_path is None else config_path)


def save_raw_config(cfg, config_path=None):
    if config_path is None:
        core.ensure_default_state_migrated()
    config_path = core.CLOUD_CONFIG_PATH if config_path is None else config_path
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


def resolve_config(config_path=None):
    """Resolve config/env/git-credential into runtime settings (token never persisted by us)."""
    if config_path is None:
        core.ensure_default_state_migrated()
    config_path = core.CLOUD_CONFIG_PATH if config_path is None else config_path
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
    local_port = _safe_int(raw.get("localPort") or os.environ.get("USAGE_LOCAL_PORT"), 8765)
    enabled = bool(token) and raw.get("enabled", True) is not False and not err
    return {
        "enabled": enabled,
        "token": token,
        "tokenSource": token_source,
        "machineLabel": mlabel,
        "localPort": local_port if 1 <= local_port <= 65535 else 8765,
        "owner": owner,
        "repo": repo,
        "branch": branch,
        "machineId": mid,
        "pushIntervalSec": push_iv,
        "pullIntervalSec": pull_iv,
        "configError": err,
    }
