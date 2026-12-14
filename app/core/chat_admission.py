"""Defer Chat's HTTP success until the browser accepts the requested options.

The first assistant-role frame and heartbeats are transport scaffolding, not a
successful generation. Once a model has been selected we must still stream real
deltas/keepalives immediately; errors after that point stay in the SSE protocol.
"""

from __future__ import annotations

import json
import time
from contextlib import aclosing

from fastapi.responses import JSONResponse, StreamingResponse

from app.core.browser_worker_client import safe_admission_code
from app.core.request_timing import openai_chat_has_content, track_first_content
from app.core.stream import SSE_KEEPALIVE_FRAME, chat_admission

# The worker bounds preparation at 20s. Don't hold HTTP headers indefinitely on
# older workers, buffered tools, fallback providers, or a saturated request queue.
MAX_PRELUDE_SECONDS = 25.0
READY_FRAME = ": gateway-ready\n\n"
SELECTION_PARAMS = {"model_unavailable": "model", "thinking_level_unavailable": "reasoning_effort"}


def _early_error(frame: str, headers: dict[str, str]) -> JSONResponse | None:
    # Parse only the first *structured gateway* error. A content delta containing
    # the word "error" (or a JSON example) is never interpreted as an error.
    if not frame.startswith('data: {"error":'):
        return None
    error = json.loads(frame.partition("\n")[0][6:])["error"]
    status = error.get("code")
    if type(status) is not int or not 400 <= status < 600:
        status = 502
    code = safe_admission_code(status, error.pop("reason", None))
    if code:
        error.update(code=code, param=SELECTION_PARAMS.get(code))
        headers["X-Gateway-Error"] = code
    return JSONResponse({"error": error}, status_code=status, headers=headers)


class BrowserChatResponse(StreamingResponse):
    """Wrap only the browser-backed OpenAI chat generator, which emits role first."""

    async def __call__(self, scope, receive, send):
        # ASGI <2.4 cancels stream_response if receive reports a disconnect.
        # If no headers were sent yet, BaseHTTPMiddleware would mistake this
        # expected cancellation for a crashed app ("No response returned").
        disconnected = started = False

        async def observe_disconnect():
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def observe_start(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        await super().__call__(scope, observe_disconnect, observe_start)
        if disconnected and not started:
            # Complete the internal middleware exchange, not a new delivery
            # attempt to the disconnected client. Never retry generation.
            error = {"message": "Client disconnected before generation", "type": "client_disconnected"}
            await JSONResponse({"error": error}, status_code=499)(scope, receive, send)

    async def stream_response(self, send):
        # Run in Starlette's response task, not the request handler. Its normal
        # disconnect cancellation now also covers the pre-header wait.
        async with aclosing(self.body_iterator) as source:
            role = await anext(source)
            until = time.monotonic() + MAX_PRELUDE_SECONDS
            with chat_admission() as ready:
                async for frame in source:
                    if frame == SSE_KEEPALIVE_FRAME and not ready.is_set() and time.monotonic() < until:
                        continue
                    break
                else:
                    frame = (
                        'data: {"error":{"code":502,"type":"api_error","message":"Stream ended before generation"}}\n\n'
                    )

            error = _early_error(frame, {k: v for k, v in self.headers.items() if k.startswith("x-context-")})
            if error is not None:
                await send({"type": "http.response.start", "status": error.status_code, "headers": error.raw_headers})
                await send({"type": "http.response.body", "body": error.body})
                return

            async def accepted():
                yield role
                if frame != READY_FRAME:
                    yield frame
                async for chunk in source:
                    if chunk != READY_FRAME:
                        yield chunk

            self.body_iterator = track_first_content(accepted(), openai_chat_has_content)
            await super().stream_response(send)
