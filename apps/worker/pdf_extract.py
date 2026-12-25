"""Isolated PDF extraction process (v1.1).

Reads a PDF path and writes a JSON list of page text blocks to stdout. Runs as a child
process so a malformed PDF can be killed by wall timeout / cgroup limits; on POSIX the
child also applies CPU and address-space rlimits inherited by libraries.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _apply_posix_limits() -> None:
    if os.name != "posix":
        return
    try:
        import resource

        cpu = max(1, int(os.environ.get("DEEPRAG_PDF_CPU_SECONDS", "30")))
        mem = max(64, int(os.environ.get("DEEPRAG_PDF_MEMORY_MB", "1024")))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        resource.setrlimit(resource.RLIMIT_AS, (mem * 1024 * 1024, mem * 1024 * 1024))
    except Exception:
        # Windows / hardened runtimes without rlimit still have parent timeout + container memory cap.
        pass


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = argv or sys.argv[1:]
    if len(argv) != 1:
        print("usage: python -m apps.worker.pdf_extract <pdf-path>", file=sys.stderr)
        return 2
    path = Path(argv[0])
    max_pages = max(1, int(os.environ.get("DEEPRAG_PDF_MAX_PAGES", "500")))
    max_chars = max(1000, int(os.environ.get("DEEPRAG_PDF_MAX_CHARS", "2000000")))
    _apply_posix_limits()
    import fitz

    doc = fitz.open(str(path))
    try:
        if len(doc) > max_pages:
            raise ValueError(f"PDF页数{len(doc)}超过上限{max_pages}")
        texts: list[dict] = []
        total = 0
        for page_no, page in enumerate(doc, 1):
            for block in page.get_text("blocks"):
                text = block[4].strip() if len(block) > 4 else ""
                if not text:
                    continue
                total += len(text)
                if total > max_chars:
                    raise ValueError(f"PDF提取文本超过上限{max_chars}字符")
                texts.append({"text": text, "page": page_no})
        sys.stdout.write(json.dumps(texts, ensure_ascii=False))
        return 0
    finally:
        doc.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
