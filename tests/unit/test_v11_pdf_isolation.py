"""v1.1: PDF parsing runs in resettable subprocess with page/text/time bounds."""

import pytest


def _pdf(pages: int = 1, text: str = "DeepRAG sandbox test") -> bytes:
    import fitz

    doc = fitz.open()
    try:
        for i in range(pages):
            page = doc.new_page()
            page.insert_text((72, 72), text, fontname="china-s")
        return doc.tobytes()
    finally:
        doc.close()


@pytest.mark.asyncio
async def test_isolated_parser_returns_page_blocks():
    from apps.worker.ingestion_core import _extract_pdf_isolated
    from src.core.config import Settings

    settings = Settings(_env_file=None, pdf_parse_timeout_seconds=20)
    out = await _extract_pdf_isolated(_pdf(), settings)
    assert len(out) == 1 and out[0]["page"] == 1 and "DeepRAG" in out[0]["text"]


@pytest.mark.asyncio
async def test_isolated_parser_page_limit_and_invalid_pdf_are_contained():
    from apps.worker.ingestion_core import _extract_pdf_isolated
    from src.core.config import Settings

    with pytest.raises(ValueError, match="超过上限"):
        await _extract_pdf_isolated(_pdf(pages=2), Settings(_env_file=None, pdf_max_pages=1))
    with pytest.raises(ValueError, match="PDF解析失败"):
        await _extract_pdf_isolated(b"%PDF-not-a-real-document", Settings(_env_file=None))


@pytest.mark.asyncio
async def test_local_preview_returns_file_response_not_whole_bytes(tmp_path, monkeypatch):
    import time

    from apps.api import uploads_local
    from src.core.config import get_settings
    from src.storage.local_store import LocalObjectStore, sign_object_key

    store = LocalObjectStore(base_dir=str(tmp_path), secret="k")
    await store.put("confirmed/v/v.pdf", b"%PDF-1.4\n" + b"x" * 5000)
    s = get_settings()
    monkeypatch.setattr(s, "storage_backend", "local")
    exp = int(time.time()) + 60
    sig = sign_object_key(s.jwt_secret, "GET", "confirmed/v/v.pdf", exp)
    req = type("Req", (), {"headers": {}, "query_params": {"exp": str(exp), "sig": sig}})()
    resp = await uploads_local.get_local_object("confirmed/v/v.pdf", req, store)
    assert str(resp.path).replace("\\", "/") == str(store.local_path("confirmed/v/v.pdf")).replace("\\", "/")
    assert resp.media_type == "application/pdf"
