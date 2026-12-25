# ponytail: 本地磁盘对象存储(20261204) — ObjectStore协议的零云依赖实现, 拆掉阿里云OSS硬依赖。
# 预签名语义承接: OSS的presign是"签名URL直传/直下"; local后端由API自托管同构路由承接
# (apps/api/uploads_local.py), 用HMAC(JWT_SECRET, op|key|exp)签名, 前端上传/预览代码零改动。
# 磁盘IO与OSS同样包asyncio.to_thread, 不阻塞事件循环。

import asyncio
import hashlib
import hmac
import os
import time
from pathlib import Path
from urllib.parse import quote

from .protocol import ObjectInspect, ObjectMeta, PresignedUpload

# 允许经签名路由访问的key前缀(与OssStore实际使用的key布局一致; presign_upload只产raw/)
# FIX-04: confirmed/ 是确认后的不可变副本(只读给签名GET预览; presign_upload永不产出该前缀, 不可经URL写)
ALLOWED_KEY_PREFIXES = ("raw/", "confirmed/", "parsed/", "chunks/", "parent_chunks/")


def object_key_allowed(key: str) -> bool:
    """key白名单校验: 必须命中已知布局前缀, 且无路径穿越(仅ASCII/无..//反斜杠)."""
    if not key or not key.startswith(ALLOWED_KEY_PREFIXES):
        return False
    if ".." in key or "\\" in key or key != key.strip() or not key.isascii():
        return False
    return True


def sign_object_key(secret: str, op: str, key: str, exp: int) -> str:
    """HMAC-SHA256(secret, f"{op}|{key}|{exp}") — 签名绑定操作/对象/过期时刻."""
    msg = f"{op}|{key}|{exp}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_object_key_signature(secret: str, op: str, key: str, exp: int, sig: str) -> bool:
    """验签+过期检查; constant-time比较防时序侧信道."""
    if exp <= 0 or int(time.time()) > exp or not sig:
        return False
    expected = sign_object_key(secret, op, key, exp)
    return hmac.compare_digest(expected, sig)


class LocalObjectStore:
    """磁盘版ObjectStore: 与OssStore同接口(含presign/delete_by_prefix), 目录布局即key布局."""

    def __init__(self, base_dir: str = "data/objects", base_url: str = "http://localhost:8000",
                 secret: str = "", expires: int = 3600):
        self.base_dir = Path(base_dir)
        self.base_url = base_url.rstrip("/")
        self.secret = secret
        self.expires = expires

    # ---------- 内部: 路径解析(校验后落盘, 拒绝穿越) ----------
    def _resolve(self, key: str) -> Path:
        if not object_key_allowed(key):
            raise ValueError(f"非法对象key: {key!r}")
        path = (self.base_dir / key).resolve()
        if self.base_dir.resolve() not in path.parents:
            raise ValueError(f"对象key越界: {key!r}")
        return path

    def local_path(self, key: str) -> Path:
        """Validated on-disk path for streaming/FileResponse (never returns bytes)."""
        return self._resolve(key)

    # ---------- ObjectStore协议 ----------
    async def presign_upload(self, key: str, expires: int | None = None) -> PresignedUpload:
        exp = int(time.time()) + (expires or self.expires)
        sig = sign_object_key(self.secret, "PUT", key, exp)
        url = f"{self.base_url}/api/v1/uploads/local/{quote(key, safe='/')}?exp={exp}&sig={sig}"
        return PresignedUpload(url=url, key=key, headers={})

    async def put(self, key: str, data: bytes) -> ObjectMeta:
        def _put() -> ObjectMeta:
            path = self._resolve(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return ObjectMeta(key=key, size=len(data),
                              etag=hashlib.sha256(data).hexdigest())
        return await asyncio.to_thread(_put)

    async def put_file(self, key: str, src_path: str) -> ObjectMeta:
        """WP-06: 从已落盘的临时文件落位(流式上传承接) — os.replace原子换名, 不把大文件读进内存."""
        def _put_file() -> ObjectMeta:
            path = self._resolve(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src_path, path)
            size = path.stat().st_size
            return ObjectMeta(key=key, size=size)
        return await asyncio.to_thread(_put_file)

    async def get(self, key: str) -> bytes:
        def _get() -> bytes:
            path = self._resolve(key)
            if not path.is_file():
                raise FileNotFoundError(key)
            return path.read_bytes()
        return await asyncio.to_thread(_get)

    async def copy_object(self, src_key: str, dst_key: str) -> ObjectMeta:
        """FIX-04: 磁盘分块复制(1MB块, 不整包进内存). 源不存在→FileNotFoundError."""
        def _copy() -> ObjectMeta:
            src = self._resolve(src_key)
            if not src.is_file():
                raise FileNotFoundError(src_key)
            dst = self._resolve(dst_key)
            dst.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            with src.open("rb") as fin, dst.open("wb") as fout:
                while True:
                    block = fin.read(1024 * 1024)
                    if not block:
                        break
                    fout.write(block)
                    h.update(block)
            return ObjectMeta(key=dst_key, size=dst.stat().st_size, etag=h.hexdigest())
        return await asyncio.to_thread(_copy)

    async def inspect(self, key: str) -> ObjectInspect | None:
        """WP-02: 分块流式读一遍 → 大小/sha256/头部字节(不为校验整读进内存). 不存在→None."""
        def _inspect() -> ObjectInspect | None:
            path = self._resolve(key)
            if not path.is_file():
                return None
            h = hashlib.sha256()
            size = 0
            head = b""
            with path.open("rb") as f:
                first = True
                while True:
                    block = f.read(1024 * 1024)
                    if not block:
                        break
                    if first:
                        head = block[:16]
                        first = False
                    h.update(block)
                    size += len(block)
            return ObjectInspect(size=size, sha256=h.hexdigest(), head=head)
        return await asyncio.to_thread(_inspect)

    async def presign_get(self, key: str, expires: int | None = None) -> str:
        exp = int(time.time()) + (expires or self.expires)
        sig = sign_object_key(self.secret, "GET", key, exp)
        return f"{self.base_url}/api/v1/uploads/local/{quote(key, safe='/')}?exp={exp}&sig={sig}"

    async def delete(self, key: str):
        def _delete() -> None:
            path = self._resolve(key)
            try:
                path.unlink()
            except FileNotFoundError:
                pass  # 幂等(与OssStore.NoSuchKey静默一致)
        await asyncio.to_thread(_delete)

    async def delete_by_prefix(self, prefix: str):
        def _delete_prefix() -> None:
            root = self.base_dir.resolve()
            target = (root / prefix).resolve()
            if root not in target.parents and target != root:
                raise ValueError(f"前缀越界: {prefix!r}")
            if not target.exists():
                return
            if target.is_dir():
                import shutil
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink()
        await asyncio.to_thread(_delete_prefix)

    async def health(self) -> bool:
        """WP-07: 目录可写即健康(探测写探针文件后删除, 不污染对象布局)."""
        def _health() -> bool:
            try:
                self.base_dir.mkdir(parents=True, exist_ok=True)
                probe = self.base_dir / ".health_probe"
                probe.write_bytes(b"ok")
                probe.unlink()
                return True
            except Exception:
                return False
        return await asyncio.to_thread(_health)
