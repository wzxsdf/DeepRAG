# ponytail: local存储后端的预签名承接路由(20261204) — STORAGE_BACKEND=local时, 前端presign拿到的
# URL指向本模块: PUT直传(带exp+sig查询签名) / GET预览下载。镜像OSS"签名URL免鉴权直传"语义,
# 签名=HMAC(JWT_SECRET, op|key|exp); 仅local后端启用(OSS模式走OSS自己的签名URL, 本模块404)。
# key白名单校验(raw/parsed/chunks/parent_chunks前缀, 防路径穿越), 单文件大小可配上限。

from fastapi import APIRouter, Depends, HTTPException, Request, Response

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
    """预签名直传(镜像OSS presigned PUT): 前端XHR PUT ArrayBuffer到presign返回的URL."""
    s = get_settings()
    if s.storage_backend != "local":
        raise HTTPException(404, "当前存储后端非local")
    if not object_key_allowed(key):
        raise HTTPException(400, "对象key非法")
    _verify_request_sig("PUT", key, request)
    max_bytes = s.local_upload_max_mb * 1024 * 1024
    if request.headers.get("content-length", "").isdigit() and int(request.headers["content-length"]) > max_bytes:
        raise HTTPException(413, f"文件超过上限{s.local_upload_max_mb}MB")
    body = await request.body()
    if len(body) > max_bytes:
        raise HTTPException(413, f"文件超过上限{s.local_upload_max_mb}MB")
    await store.put(key, body)
    return {"ok": True}


@router.get("/{key:path}")
async def get_local_object(key: str, request: Request, store=Depends(get_oss)):
    """预签名下载/预览(镜像OSS presigned GET): 前端'查看原文'新标签直达."""
    if get_settings().storage_backend != "local":
        raise HTTPException(404, "当前存储后端非local")
    if not object_key_allowed(key):
        raise HTTPException(400, "对象key非法")
    _verify_request_sig("GET", key, request)
    try:
        data = await store.get(key)
    except FileNotFoundError:
        raise HTTPException(404, "对象不存在")
    suffix = "." + key.rsplit(".", 1)[-1].lower() if "." in key else ""
    return Response(content=data, media_type=_MEDIA_TYPES.get(suffix, "application/octet-stream"))
