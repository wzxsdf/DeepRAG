"""Qdrant snapshot stream used by scripts/ops/{backup,restore}.sh.

Usage (inside the API image so qdrant-client/httpx are available):
  python -m src.ops.qdrant_backup create  > qdrant.snapshot
  python -m src.ops.qdrant_backup restore < qdrant.snapshot
"""

from __future__ import annotations

import asyncio
import sys
from urllib.parse import urlparse

import httpx


def _base_url(host: str, port: int) -> str:
    base = host.rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    netloc = urlparse(base).netloc
    if ":" in netloc.rsplit("]", 1)[-1]:
        return base
    return f"{base}:{port}"


def _headers(key: str) -> dict:
    return {"api-key": key} if key else {}


async def create_snapshot_bytes() -> tuple[str, bytes]:
    from src.core.config import get_settings
    from src.storage.qdrant_store import QdrantWriter

    s = get_settings()
    q = QdrantWriter(cfg=s.qdrant_cfg)
    desc = await asyncio.to_thread(q.client.create_snapshot, q.collection_name, wait=True)
    name = getattr(desc, "name", None)
    if not name:
        raise RuntimeError("Qdrant create_snapshot 未返回快照名称")
    base = _base_url(s.qdrant_host, s.qdrant_port)
    url = f"{base}/collections/{q.collection_name}/snapshots/{name}"
    async with httpx.AsyncClient(timeout=300) as client:
        r = await client.get(url, headers=_headers(s.qdrant_api_key))
        r.raise_for_status()
        data = r.content
    try:
        await asyncio.to_thread(q.client.delete_snapshot, q.collection_name, name, wait=True)
    except Exception:
        pass
    return name, data


async def restore_snapshot_bytes(data: bytes) -> None:
    from src.core.config import get_settings

    s = get_settings()
    base = _base_url(s.qdrant_host, s.qdrant_port)
    url = f"{base}/collections/{s.qdrant_collection_name}/snapshots/upload?priority=snapshot&wait=true"
    async with httpx.AsyncClient(timeout=300) as client:
        r = await client.put(url, headers=_headers(s.qdrant_api_key),
                             files={"snapshot": ("snapshot.snapshot", data, "application/octet-stream")})
        r.raise_for_status()


def main(argv: list[str] | None = None) -> int:
    argv = argv or sys.argv[1:]
    if argv[:1] == ["create"]:
        _name, data = asyncio.run(create_snapshot_bytes())
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return 0
    if argv[:1] == ["restore"]:
        asyncio.run(restore_snapshot_bytes(sys.stdin.buffer.read()))
        return 0
    print("usage: python -m src.ops.qdrant_backup {create|restore}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
