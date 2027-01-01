# -*- coding: utf-8 -*-
"""Command-line interface for cloud sync (python cloud_sync.py ... or python -m usage.cli)."""
import argparse
import os
from usage.core import CloudError, MACHINE_RE
import json
import sys
import time
import urllib.error
import urllib.request

from usage import core
from usage import local_scan
from usage.cloud.config import (
    resolve_config, read_raw_config, save_raw_config,
    DEFAULT_OWNER, DEFAULT_REPO, DEFAULT_BRANCH, DEFAULT_LOCAL_PORT,
)
from usage.cloud.ledger import load_ledger, update_ledger, ledger_to_shard, merge_shards
from usage.cloud.github import GitHubClient, push_shard, pull_shards, fetch_remote_self_shard

_atomic_write_json = core.atomic_write_json
_read_json_file = core.read_json_file


def local_base_url(port=None):
    if port is None:
        port = resolve_config().get("localPort", DEFAULT_LOCAL_PORT)
    return "http://127.0.0.1:%s" % int(port)


def _fetch_local_from_server(url=None, port=None):
    url = url or (local_base_url(port) + "/api/usage?local=1")
    req = urllib.request.Request(url, headers={"User-Agent": "agent-usage-cloud-sync"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        d = json.loads(resp.read().decode("utf-8-sig"))
    if not isinstance(d, dict) or d.get("localOnly") is not True or not isinstance(d.get("roots"), list):
        raise CloudError("本机 server.py 不支持 ?local=1（可能是旧进程）。"
                         "请先重启 server.py 再推送，或加 --scan 独立扫描。")
    return d


def _scan_direct_local():
    data, _ = local_scan.get_local_usage(force=True)
    for _ in range(90):
        if data is not None:
            return data
        time.sleep(2)
        data, _ = local_scan.get_local_usage(force=False)
    raise CloudError("本地扫描超时未完成")


def get_local_payload_for_push(scan_direct=False, local_port=None):
    if scan_direct:
        return _scan_direct_local()
    try:
        return _fetch_local_from_server(port=local_port)
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
            return _scan_direct_local()
        raise CloudError("访问本机 server.py 失败: %s（如未启动可加 --scan 直接本地扫描）" % e)
    except TimeoutError:
        raise CloudError("本机 server.py 扫描超时（可能正在全量扫描），请稍后再推送")


def _print_token_help():
    print("未找到可用 GitHub 凭证（本机 git 凭证和配置文件均无 Token）。步骤：")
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
        local = get_local_payload_for_push(scan_direct=args.scan, local_port=args.port)
        hk = core.HIDDEN_SOURCE_KEYS
        ledger = load_ledger()
        update_ledger(ledger, local.get("roots") or [], hidden_keys=hk)
        client = GitHubClient(cfg["token"], cfg["owner"], cfg["repo"])
        old_self = fetch_remote_self_shard(client, cfg["branch"], cfg["machineId"])
        if old_self:
            update_ledger(ledger, merge_shards([old_self], hidden_keys=hk), hidden_keys=hk)
        _atomic_write_json(core.LEDGER_PATH, ledger)
        shard = ledger_to_shard(ledger, cfg["machineId"], machine_label=cfg.get("machineLabel"))
        size, csha, path = push_shard(client, cfg["branch"], cfg["machineId"], shard)
        print("已上传 %s（%.1f KB，commit %s），包含 %d 个来源。"
              % (path, size / 1024.0, (csha or "")[:8], len(shard["sources"])))
        return 0
    except (CloudError, OSError, ValueError) as e:
        print("推送失败: %s" % e)
        return 1


def _cmd_pull(args):
    cfg = resolve_config()
    if not cfg["token"]:
        _print_token_help()
        return 2
    client = GitHubClient(cfg["token"], cfg["owner"], cfg["repo"])
    try:
        remote, warns = pull_shards(client, cfg["branch"])
        _atomic_write_json(core.REMOTE_CACHE_PATH, {"version": 1, "shards": remote})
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
    cache = _read_json_file(core.REMOTE_CACHE_PATH)
    remote = cache.get("shards") if isinstance(cache.get("shards"), dict) else {}
    print("云端配置: %s" % ("已启用" if cfg["enabled"] else "未启用（本机独立模式）"))
    if cfg.get("configError"):
        print("配置错误: %s" % cfg["configError"])
    print("仓库/分支: %s/%s @ %s" % (cfg["owner"], cfg["repo"], cfg["branch"]))
    mid_disp = cfg["machineId"] if (cfg["token"] or os.path.exists(core.CLOUD_CONFIG_PATH)) else "（首次同步时自动生成或用 --machine-id 指定）"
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
    core.ensure_default_state_migrated()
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
    sp.add_argument("--port", type=int, help="本地 server.py 端口（默认读配置 localPort 或 8765）")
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
