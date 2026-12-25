# ponytail: query的dense embedding, 复用SiliconFlow BGE-M3 (单条+重试)

import asyncio

import httpx


def _embed_config() -> tuple[str, dict[str, str], str]:
    """Read embedding endpoint settings dynamically so runtime/test changes take effect."""
    from src.core.config import get_settings

    s = get_settings()
    url = s.embedding_base_url.rstrip("/") + "/embeddings"
    headers = {"Authorization": f"Bearer {s.embedding_api_key}"}
    return url, headers, s.embedding_model


async def embed_query(text: str) -> list[float]:
    """单条query的dense embedding. API偶发ReadError故带重试."""
    url, headers, model = _embed_config()
    payload = {"model": model, "input": [text], "encoding_format": "float"}
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.post(url, headers=headers, json=payload)
            r.raise_for_status()
            embedding = r.json()["data"][0]["embedding"]
            from src.security.usage import record_estimated_usage
            record_estimated_usage("embedding", model, text)
            return embedding
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))
