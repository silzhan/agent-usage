# -*- coding: utf-8 -*-
"""Background cloud sync scheduling, permission probe and dashboard merge."""
import threading
import os
import time

from usage import core
from usage.cloud.config import resolve_config
from usage.cloud.ledger import load_ledger, update_ledger, ledger_to_shard, merge_shards
from usage.cloud.github import GitHubClient, push_shard, pull_shards, fetch_remote_self_shard

_now_str = core.now_str
_read_json_file = core.read_json_file
_atomic_write_json = core.atomic_write_json
LEDGER_VERSION = core.LEDGER_VERSION


class CloudSyncManager:
    def __init__(self, config_path=None, ledger_path=None,
                 remote_cache_path=None, client_factory=None):
        if config_path is None:
            core.ensure_default_state_migrated()
        self.config_path = core.CLOUD_CONFIG_PATH if config_path is None else config_path
        self.ledger_path = core.LEDGER_PATH if ledger_path is None else ledger_path
        self.remote_cache_path = core.REMOTE_CACHE_PATH if remote_cache_path is None else remote_cache_path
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
        self._perm_retry_at = 0.0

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
                    self._perm_retry_at = 0.0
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
            if time.time() < self._perm_retry_at:
                return
            self._perm_probe_running = True
            t = threading.Thread(target=self._run_perm_probe, args=(cfg,), daemon=True)
        t.start()

    def _run_perm_probe(self, cfg):
        """Only auto-sync via ambient git credential when token can actually push to this repo.

        Only a definitive API response is cached. Transient network errors / 5xx / rate
        limits must NOT permanently disable cloud sync for this server process.
        """
        ok = False
        transient = False
        try:
            client = self.client_factory(cfg)
            st, info = client.get_repo_info()
            if st == 200 and isinstance(info, dict):
                perms = info.get("permissions") or {}
                ok = bool(perms.get("push") or perms.get("admin"))
            elif st == 401:
                ok = False
            else:
                transient = True  # 403 rate limit, 404 branch/proxy glitch, 5xx, etc.
        except Exception:
            transient = True
        with self._lock:
            if self._cfg_cache and self._cfg_cache.get("token") == cfg.get("token"):
                if transient:
                    self._perm_ok = False
                    self._perm_token_checked = None
                    self._perm_retry_at = time.time() + 30
                else:
                    self._perm_token_checked = cfg["token"]
                    self._perm_ok = ok
                    self._perm_retry_at = 0.0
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

    def combine(self, local_data, force=False, hidden_keys=None):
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
