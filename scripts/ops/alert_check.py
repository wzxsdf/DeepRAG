#!/usr/bin/env python3
"""Compatibility wrapper; production API image runs `python -m src.ops.alert_check`."""

from src.ops.alert_check import main

if __name__ == "__main__":
    import asyncio
    raise SystemExit(asyncio.run(main()))
