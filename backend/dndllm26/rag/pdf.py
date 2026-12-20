from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sys

from pypdf import PdfReader

from dndllm26.core.errors import LoreProcessingError


@dataclass(frozen=True, slots=True)
class ExtractedPdf:
    text: str
    page_count: int
    truncated: bool


def extract_pdf_text(path: Path, *, max_pages: int, max_characters: int) -> ExtractedPdf:
    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream, strict=False)
            if reader.is_encrypted:
                result = reader.decrypt("")
                if not result:
                    raise LoreProcessingError("Password-protected PDFs are not supported.")
            page_count = len(reader.pages)
            if page_count > max_pages:
                raise LoreProcessingError(
                    f"PDF contains {page_count} pages; the configured limit is {max_pages}."
                )
            parts: list[str] = []
            total = 0
            truncated = False
            for page in reader.pages:
                value = page.extract_text() or ""
                remaining = max_characters - total - bool(parts)
                if remaining <= 0:
                    truncated = True
                    break
                if len(value) > remaining:
                    value = value[:remaining]
                    truncated = True
                total += len(value) + bool(parts)
                parts.append(value)
            text = "\n".join(parts).strip()
    except LoreProcessingError:
        raise
    except Exception as exc:
        raise LoreProcessingError("The PDF could not be parsed safely.") from exc

    if not text:
        raise LoreProcessingError(
            "No extractable text was found. Scanned/image-only PDFs require OCR and are not supported."
        )
    return ExtractedPdf(text=text, page_count=page_count, truncated=truncated)


def chunk_text(
    text: str,
    *,
    words_per_chunk: int,
    overlap_words: int,
    max_chunks: int,
) -> list[str]:
    if not 0 <= overlap_words < words_per_chunk:
        raise ValueError("Lore chunk overlap must be below the chunk size.")
    words = text.split()
    chunks: list[str] = []
    start = 0
    while start < len(words) and len(chunks) < max_chunks:
        end = min(start + words_per_chunk, len(words))
        if end < len(words):
            end = _sentence_end(words, start + (words_per_chunk * 3) // 4, end)
        chunk = " ".join(words[start:end]).strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(words):
            break
        start = max(end - overlap_words, start + 1)
    return chunks


def _sentence_end(words: list[str], earliest: int, end: int) -> int:
    """Move a chunk end back to a sentence boundary found in its last quarter, if any."""
    for index in range(end - 1, earliest - 1, -1):
        if words[index].rstrip("\"'”’)]").endswith((".", "!", "?")):
            return index + 1
    return end


async def extract_pdf_isolated(
    path: Path, *, max_pages: int, max_characters: int, timeout: float
) -> ExtractedPdf:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL"}
    }
    worker = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "dndllm26.rag.pdf",
        str(path),
        str(max_pages),
        str(max_characters),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )

    async def read_output() -> bytes:
        limit = max_characters * 8 + 65_536  # escaped JSON can be several bytes a character
        chunks = bytearray()
        while block := await worker.stdout.read(65_536):
            chunks += block
            if len(chunks) > limit:
                worker.kill()
                raise LoreProcessingError("The PDF produced more text than the limit allows.")
        await worker.wait()
        return bytes(chunks)

    transfer = asyncio.create_task(read_output())
    try:
        output = await asyncio.wait_for(asyncio.shield(transfer), timeout)
    except TimeoutError as exc:
        raise LoreProcessingError("PDF extraction exceeded its time limit.") from exc
    finally:
        if worker.returncode is None:
            with suppress(ProcessLookupError):
                worker.kill()
            with suppress(LoreProcessingError):
                await transfer
    try:
        result = json.loads(output)
    except (ValueError, UnicodeError) as exc:
        raise LoreProcessingError("The PDF could not be parsed within the worker limits.") from exc
    if worker.returncode != 0:
        raise LoreProcessingError(result.get("error", "The PDF could not be parsed safely."))
    return ExtractedPdf(**result)


def _run_worker() -> int:
    if sys.platform != "win32":
        import resource

        def cap(kind: int, value: int) -> None:
            soft, hard = resource.getrlimit(kind)
            limit = min(n for n in (soft, hard, value) if n >= 0)
            resource.setrlimit(kind, (limit, hard))

        cap(resource.RLIMIT_CPU, 180)
        if sys.platform == "linux":  # macOS refuses an address-space limit
            cap(resource.RLIMIT_AS, 768 * 1024 * 1024)
    try:
        result = extract_pdf_text(
            Path(sys.argv[1]), max_pages=int(sys.argv[2]), max_characters=int(sys.argv[3])
        )
    except LoreProcessingError as exc:
        print(json.dumps({"error": exc.message}))
        return 1
    print(json.dumps(asdict(result), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_worker())
