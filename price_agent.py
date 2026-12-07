#!/usr/bin/env python3
"""Entrypoint shim for `python price_agent.py` (keeps Task Scheduler and CLI flags working)."""
import sys

from price_agent.cli import main

if __name__ == "__main__":
    sys.exit(main())
