# ponytail: 只定义W1需要的方法,不预埋V2

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass
class RetrievalFilter:
    """检索过滤条件"""
    tenant_id: str
    kb_ids: list[str] | None = None  # ponytail: 多KB检索(None=不限)
    acl_tags: list[str] | None = None
    active_version_id: str | None = None
    active_version_ids: list[str] | None = None

@dataclass
class RetrievedDocument:
    """检索结果"""
    chunk_id: str
    document_id: str
    version_id: str
    parent_id: str | None
    content: str
    locator: dict[str, Any]  # {page, heading_path, line, table}
    score: float
    retrieval_source: str  # "dense" / "sparse" / "hybrid_rrf" / "rerank"
    parent_content: str = ""  # W3.2: 父块上下文(parent expansion)
    kb_id: str = ""  # 20261206: 命中片段所属知识库(payload透传; MCP kb_search标注kb用, 原恒空)

@runtime_checkable
class Retriever(Protocol):
    """检索器接口"""
    async def retrieve(
        self,
        query: str,
        filters: RetrievalFilter,
        top_k: int,
    ) -> list[RetrievedDocument]:
        """召回相关文档"""
        ...

@dataclass
class ObjectMeta:
    """对象元数据"""
    key: str
    size: int
    etag: str | None = None

@dataclass
class ObjectInspect:
    """对象校验信息(WP-02): 流式一遍读完得到大小/sha256/头部字节, 不为校验把大文件复制多份"""
    size: int
    sha256: str
    head: bytes  # 前16字节(PDF魔数=%PDF-)

@dataclass
class PresignedUpload:
    """预签名上传信息"""
    url: str
    key: str
    headers: dict[str, str]

@runtime_checkable
class ObjectStore(Protocol):
    """对象存储接口"""
    async def presign_upload(
        self,
        key: str,
        expires: int = 3600,
    ) -> PresignedUpload:
        """生成预签名上传URL"""
        ...

    async def put(
        self,
        key: str,
        data: bytes,
    ) -> ObjectMeta:
        """上传对象"""
        ...

    async def get(self, key: str) -> bytes:
        """获取对象"""
        ...

    async def inspect(self, key: str) -> ObjectInspect | None:
        """流式校验对象(WP-02): 返回大小/sha256/头部字节; 不存在→None"""
        ...

    async def copy_object(self, src_key: str, dst_key: str) -> ObjectMeta:
        """FIX-04: 复制对象到确认区(不经过客户端内存): OSS=服务端copy, local=磁盘分块复制.
        源不存在→KeyError/FileNotFoundError. 入库字节自此只来自已校验的不可变副本."""
        ...

    async def health(self) -> bool:
        """WP-07: 后端可用性探测(就绪探针/监控用) — local=目录可写, oss=bucket可达"""
        ...
