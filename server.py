#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Entry point kept at repo root; implementation is in usage/server.py.

Usage unchanged: python server.py [port]   (or start.bat)
"""
from usage.server import Handler, get_local_usage, get_usage, main, HIDDEN_SOURCE_KEYS  # noqa: F401

if __name__ == "__main__":
    main()
