"""Same-origin noVNC proxy for the interactive Gemini login slot.

The iframe cannot send the admin Authorization header, so these two routes are
intentionally not behind ``verify_admin_key``.  Access is gated by the
high-entropy, short-lived login-session id in the path (a bearer token).
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import websockets
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from app.config import settings
from app.core.login_sessions import login_sessions

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Account login VNC"])


def _worker_base() -> str:
    return settings.browser_worker_url.rstrip("/")


def _worker_headers() -> dict[str, str]:
    return {"X-Browser-Worker-Key": settings.browser_worker_key} if settings.browser_worker_key else {}


def _session_or_none(session_id: str):
    return login_sessions.get(session_id)


@router.get("/admin/accounts/login-session/{session_id}/vnc/{path:path}")
async def proxy_vnc_asset(session_id: str, path: str, request: Request):
    if _session_or_none(session_id) is None:
        return JSONResponse(status_code=404, content={"error": "login session not found"})
    target = f"{_worker_base()}/novnc/{path}"
    if request.url.query:
        target += "?" + request.url.query
    try:
        async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
            upstream = await client.get(target, headers=_worker_headers())
    except httpx.HTTPError as exc:
        return JSONResponse(status_code=502, content={"error": f"noVNC proxy failed: {exc}"})
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
        headers={"Cache-Control": "no-store"},
    )


@router.websocket("/admin/accounts/login-session/{session_id}/vnc/ws")
async def proxy_vnc_websocket(websocket: WebSocket, session_id: str) -> None:
    if _session_or_none(session_id) is None:
        await websocket.close(code=4404)
        return
    base = _worker_base().replace("https://", "wss://").replace("http://", "ws://")
    target = f"{base}/login-sessions/{session_id}/vnc/ws"
    protocols = [p.strip() for p in
                 (websocket.headers.get("sec-websocket-protocol") or "").split(",")
                 if p.strip()]
    kwargs: dict = {"max_size": None}
    if protocols:
        kwargs["subprotocols"] = protocols
    try:
        # The worker lives on the compose network; never send this internal
        # WebSocket through an HTTP(S)_PROXY inherited from the host.
        async with websockets.connect(target, proxy=None, **kwargs) as upstream:
            await websocket.accept(subprotocol=upstream.subprotocol)

            async def client_to_worker() -> None:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    data = message.get("bytes")
                    if data is None and message.get("text") is not None:
                        data = message["text"].encode("latin-1")
                    if data:
                        await upstream.send(data)

            async def worker_to_client() -> None:
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)
                logger.debug("noVNC upstream closed for %s code=%s",
                             session_id, upstream.close_code)

            tasks = [asyncio.create_task(client_to_worker()),
                     asyncio.create_task(worker_to_client())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in (*done, *pending):
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as exc:
        logger.warning("noVNC websocket proxy failed for %s (%s: %s)",
                       session_id, type(exc).__name__, exc, exc_info=True)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
