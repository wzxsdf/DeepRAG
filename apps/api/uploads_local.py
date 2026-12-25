# ponytail: local存储后端的预签名承接路由(20261204) — STORAGE_BACKEND=local时, 前端presign拿到的
# URL指向本模块: PUT直传(带exp+sig查询签名) / GET预览下载。镜像OSS"签名URL免鉴权直传"语义,
# 签名=HMAC(JWT_SECRET, op|key|exp); 仅local后端启用(OSS模式走OSS自己的签名URL, 本模块404)。
# key白名单校验(raw/parsed/chunks/parent_chunks前缀, 防路径穿越), 单文件大小可配上限。

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.responses import FileResponse

from src.core.config import get_settings
from src.core.lifespan import get_oss
from src.storage.local_store import object_key_allowed, verify_object_key_signature

router = APIRouter(prefix="/api/v1/uploads/local", tags=["documents"])

_MEDIA_TYPES = {".pdf": "application/pdf", ".txt": "text/plain", ".json": "application/json"}


def _verify_request_sig(op: str, key: str, request: Request) -> None:
    s = get_settings()
    try:
        exp = int(request.query_params.get("exp", "0"))
    except ValueError:
        raise HTTPException(403, "签名参数非法")
    sig = request.query_params.get("sig", "")
    if not verify_object_key_signature(s.jwt_secret, op, key, exp, sig):
        raise HTTPException(403, "签名无效或已过期")


@router.put("/{key:path}")
async def put_local_object(key: str, request: Request, store=Depends(get_oss)):
    """预签名直传(镜像OSS presigned PUT): 前端XHR PUT到presign返回的URL.
    WP-06: 按块流式落盘临时文件, 按实际接收字节数超限中止 — 不再整包request.body()进内存;
    Content-Length只是优化(缺失/伪造不绕过校验, 以实际字节为准)."""
    s = get_settings()
    if s.storage_backend != "local":
        raise HTTPException(404, "当前存储后端非local")
    if not object_key_allowed(key):
        raise HTTPException(400, "对象key非法")
    _verify_request_sig("PUT", key, request)
    max_bytes = s.local_upload_max_mb * 1024 * 1024
    cl = request.headers.get("content-length", "")
    if cl.isdigit() and int(cl) > max_bytes:  # 申报超限提前拒(不发413中间还能省流量); 实际校验在分块读取
        raise HTTPException(413, f"文件超过上限{s.local_upload_max_mb}MB")
    import os
    import tempfile

    from src.storage.local_store import LocalObjectStore
    tmp_dir = getattr(store, "base_dir", None)
    if tmp_dir:
        # FIX-08A(集成smoke发现): 全新部署数据目录不存在 → mkstemp FileNotFoundError → 首传必500
        # (LocalObjectStore.put_file落位才建目录, 但临时文件先于它创建)
        os.makedirs(str(tmp_dir), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="deeprag_upload_", suffix=".part",
                                    dir=str(tmp_dir) if tmp_dir else None)
    received = 0
    try:
        with os.fdopen(fd, "wb") as out:
            async for chunk in request.stream():
                received += len(chunk)
                if received > max_bytes:
                    raise HTTPException(413, f"文件超过上限{s.local_upload_max_mb}MB")
                out.write(chunk)
        if received == 0:
            raise HTTPException(400, "请求体为空")
        if isinstance(store, LocalObjectStore):
            await store.put_file(key, tmp_path)  # 原子换名落位(临时文件同目录, 无跨盘拷贝)
        else:
            raise HTTPException(404, "当前存储后端非local")
    except HTTPException:
        raise
    finally:
        if os.path.exists(tmp_path):  # 失败/超限的临时文件必须清理(不留孤儿)
            os.unlink(tmp_path)
    return {"ok": True, "size": received}


@router.get("/{key:path}")
async def get_local_object(key: str, request: Request, store=Depends(get_oss)):
    """预签名下载/预览(镜像OSS presigned GET): 前端'查看原文'新标签直达."""
    if get_settings().storage_backend != "local":
        raise HTTPException(404, "当前存储后端非local")
    if not object_key_allowed(key):
        raise HTTPException(400, "对象key非法")
    _verify_request_sig("GET", key, request)
    suffix = "." + key.rsplit(".", 1)[-1].lower() if "." in key else ""
    media_type = _MEDIA_TYPES.get(suffix, "application/octet-stream")
    from src.storage.local_store import LocalObjectStore
    if isinstance(store, LocalObjectStore):
        path = store.local_path(key)
        if not path.is_file():
            raise HTTPException(404, "对象不存在")
        # v1.1: stream from disk with HTTP Range (PDF viewers need byte ranges); never load whole PDF.
        return FileResponse(path, media_type=media_type)
    try:
        data = await store.get(key)
    except FileNotFoundError:
        raise HTTPException(404, "对象不存在") from None
    return Response(content=data, media_type=media_type)
