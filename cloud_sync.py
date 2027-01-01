#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Compatibility entry point for cloud sync.

Commands work unchanged:
    python cloud_sync.py setup|push|pull|status ...
Implementation lives under usage/cloud/ and usage/cli.py.
"""
import sys

from usage.core import CloudError, BranchNotFoundError  # noqa: F401
from usage.cloud.config import resolve_config, read_raw_config, save_raw_config  # noqa: F401
from usage.cloud.ledger import (  # noqa: F401
    load_ledger, update_ledger, ledger_to_shard, merge_shards,
)
from usage.cloud.github import (  # noqa: F401
    GitHubClient, push_shard, pull_shards, fetch_remote_self_shard,
)
from usage.cloud.manager import CloudSyncManager  # noqa: F401
from usage.cli import main, local_base_url, get_local_payload_for_push  # noqa: F401

__all__ = [
    "CloudError", "BranchNotFoundError", "resolve_config", "read_raw_config", "save_raw_config",
    "load_ledger", "update_ledger", "ledger_to_shard", "merge_shards", "GitHubClient",
    "push_shard", "pull_shards", "fetch_remote_self_shard", "CloudSyncManager",
    "main", "local_base_url", "get_local_payload_for_push",
]

if __name__ == "__main__":
    sys.exit(main())
