from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from typing import Any

from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

logger = logging.getLogger(__name__)

SSE_PROTOCOL_VERSION = 1


def encode_sse(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    # JSON escapes actual CR/LF. Unicode separators stay inside the JSON string.
    return f"event: {event}\ndata: {data}\n\n"


@dataclass(slots=True)
class SseEmitter:
    request_id: str
    campaign_id: int
    sequence: int = 0

    def emit(self, event: str, data: dict[str, Any]) -> str:
        self.sequence += 1
        return encode_sse(
            event,
            {
                "protocol_version": SSE_PROTOCOL_VERSION,
                "request_id": self.request_id,
                "campaign_id": self.campaign_id,
                "sequence": self.sequence,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": data,
            },
        )


def stream_headers(request_id: str) -> dict[str, str]:
    return {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "X-Request-ID": request_id,
    }


class GuardedStreamingResponse(StreamingResponse):
    """A stream that always runs a cleanup when the response ends.

    Operations are marked "processing" before the response starts. If the client leaves
    before the event generator runs, or while it is paused at a yield, no handler inside
    the generator sees it, so the cleanup has to live on the response itself.
    """

    def __init__(self, *args: Any, on_close: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                self._on_close()
            except Exception:
                logger.exception("Stream cleanup failed")
