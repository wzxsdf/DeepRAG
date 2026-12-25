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

# A fresh deployment has no Qdrant collection until the first document is
# indexed (the collection is created lazily).  Encoding that state as a small
# marker instead of an HTTP error keeps `backup.sh` working on a fresh stack
# and lets restore remove any collection created after the backup was taken.
EMPTY_COLLECTION_MARKER = b"DEEPRAG_QDRANT_EMPTY_COLLECTION_V1\n"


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


async def create_snapshot_bytes() -> tuple[str | None, bytes]:
    from src.core.config import get_settings
    from src.storage.qdrant_store import QdrantWriter

    s = get_settings()
    q = QdrantWriter(cfg=s.qdrant_cfg)
    exists = await asyncio.to_thread(q.client.collection_exists, q.collection_name)
    if not exists:
        return None, EMPTY_COLLECTION_MARKER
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
    if data == EMPTY_COLLECTION_MARKER:
        # The backup predates the first indexed document.  Restoring it must
        # also drop points/collections created after the backup, otherwise
        # they would outlive the restored MySQL metadata as orphans.
        from src.storage.qdrant_store import QdrantWriter

        q = QdrantWriter(cfg=s.qdrant_cfg)
        if await asyncio.to_thread(q.client.collection_exists, q.collection_name):
            await asyncio.to_thread(q.client.delete_collection, q.collection_name)
        return
    base = _base_url(s.qdrant_host, s.qdrant_port)
    url = f"{base}/collections/{s.qdrant_collection_name}/snapshots/upload?priority=snapshot&wait=true"
    async with httpx.AsyncClient(timeout=300) as client:
        # Qdrant exposes snapshot recovery as POST .../snapshots/upload.
        r = await client.post(url, headers=_headers(s.qdrant_api_key),
                              files={"snapshot": ("snapshot.snapshot", data, "application/octet-stream")})
        if r.is_error:
            raise RuntimeError(f"Qdrant snapshot upload failed: HTTP {r.status_code} {r.text[:500]}")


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
