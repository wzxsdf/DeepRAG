# ponytail: 只实现W1需要的方法,presign_upload+put+get
# 评审修复(20261126): oss2是同步SDK, async def里直调会阻塞事件循环(实测5路并发GET串行1.0s,
# 期间事件循环停摆1002ms); 全部网络调用包asyncio.to_thread. sign_url是本地HMAC无网络IO, 保持同步.

import asyncio

import oss2

from src.core.config import OSSCfg

from .protocol import ObjectInspect, ObjectMeta, ObjectStore, PresignedUpload


class OssStore(ObjectStore):
    def __init__(
        self,
        cfg: OSSCfg | None = None,
        endpoint: str = "",
        bucket: str = "deeprag-dev",
        access_key_id: str = "",
        access_key_secret: str = "",
    ):
        if cfg is not None:  # ponytail: cfg注入(阶段1), 旧kwargs向后兼容
            endpoint, bucket = cfg.endpoint, cfg.bucket
            access_key_id, access_key_secret = cfg.access_key_id, cfg.access_key_secret
        auth = oss2.Auth(access_key_id, access_key_secret)
        self.bucket = oss2.Bucket(auth, endpoint, bucket)

    async def presign_upload(self, key: str, expires: int = 3600) -> PresignedUpload:
        # ponytail: OSS sign_url参数: method, key, expires, headers=None (本地签名, 无网络IO)
        url = self.bucket.sign_url("PUT", key, expires)
        return PresignedUpload(url=url, key=key, headers={})

    async def put(self, key: str, data: bytes) -> ObjectMeta:
        def _put() -> ObjectMeta:
            self.bucket.put_object(key, data)
            meta = self.bucket.head_object(key)
            return ObjectMeta(key=key, size=meta.content_length, etag=meta.etag)
        return await asyncio.to_thread(_put)

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(lambda: self.bucket.get_object(key).read())

    async def inspect(self, key: str) -> ObjectInspect | None:
        """WP-02: 流式分块读对象 → 大小/sha256/头部字节(oss2流读, 不整包进内存). 不存在→None."""
        import hashlib as _hashlib

        def _inspect() -> ObjectInspect | None:
            try:
                stream = self.bucket.get_object(key)
            except oss2.exceptions.NoSuchKey:
                return None
            h = _hashlib.sha256()
            size = 0
            head = b""
            first = True
            try:
                while True:
                    block = stream.read(1024 * 1024)
                    if not block:
                        break
                    if first:
                        head = block[:16]
                        first = False
                    h.update(block)
                    size += len(block)
            finally:
                stream.close()
            return ObjectInspect(size=size, sha256=h.hexdigest(), head=head)
        return await asyncio.to_thread(_inspect)

    async def presign_get(self, key: str, expires: int = 3600) -> str:
        # ponytail: 预签名GET URL, 供前端文档预览(原PDF在线查看) (本地签名, 无网络IO)
        return self.bucket.sign_url("GET", key, expires)

    async def copy_object(self, src_key: str, dst_key: str) -> ObjectMeta:
        """FIX-04: OSS服务端复制(数据不流经客户端; presigned URL覆盖窗口从此与入库字节无关).
        源不存在→KeyError."""
        def _copy() -> ObjectMeta:
            try:
                self.bucket.head_object(src_key)
            except oss2.exceptions.NoSuchKey:
                raise KeyError(src_key)
            self.bucket.copy_object(self.bucket.bucket_name, src_key, dst_key)
            meta = self.bucket.head_object(dst_key)
            return ObjectMeta(key=dst_key, size=meta.content_length, etag=meta.etag)
        return await asyncio.to_thread(_copy)

    async def delete(self, key: str):
        # ponytail: 删单个对象, 幂等(不存在静默)
        try:
            await asyncio.to_thread(self.bucket.delete_object, key)
        except oss2.exceptions.NoSuchKey:
            pass

    async def delete_by_prefix(self, prefix: str):
        # ponytail: 按前缀批量删(list+batch_delete, 1000/批), 清 parsed/{vid}/, chunks/{vid}/ 等
        def _delete_prefix() -> None:
            keys = [obj.key for obj in oss2.ObjectIterator(self.bucket, prefix=prefix)]
            for i in range(0, len(keys), 1000):
                self.bucket.batch_delete_objects(keys[i:i + 1000])
        await asyncio.to_thread(_delete_prefix)

    async def health(self) -> bool:
        """WP-07: bucket可达即健康(to_thread, 不阻塞事件循环)."""
        def _health() -> bool:
            self.bucket.get_bucket_info()
            return True
        try:
            return await asyncio.to_thread(_health)
        except Exception:
            return False
