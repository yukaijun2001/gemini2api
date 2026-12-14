"""One monotonic deadline across queueing, browser work and tool passes."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from app.config import settings
from app.core.request_timing import current_request_timing

logger = logging.getLogger(__name__)


class WorkerBudgetExceeded(TimeoutError):
    """The outer request ran out of time, not an account health failure."""


def worker_deadline(pool, attachments, gem_id) -> float | None:
    if getattr(pool, "_browser_worker", None) is None or attachments or gem_id:
        return None
    timing = current_request_timing()
    seconds = max(1.0, settings.browser_worker_timeout)
    if timing is None:  # direct pool call, outside the HTTP middleware
        return time.perf_counter() + seconds
    if timing.worker_deadline is None:
        timing.worker_deadline = timing.start + seconds
    return timing.worker_deadline


def _exhausted(stage: str) -> WorkerBudgetExceeded:
    timing = current_request_timing()
    logger.warning(
        "worker budget exhausted stage=%s attempts=%s elapsed_ms=%.0f",
        stage,
        timing.worker_attempts if timing else "-",
        (time.perf_counter() - timing.start) * 1000 if timing else 0,
    )
    return WorkerBudgetExceeded(f"Browser request time budget exhausted during {stage}")


@asynccontextmanager
async def within_budget(deadline: float | None, stage: str):
    # asyncio.timeout takes a duration. Do not pass perf_counter timestamps to
    # loop.time(), and never keep a timeout scope active across a stream yield.
    if deadline is None:
        yield
        return
    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise _exhausted(stage)
    timer = asyncio.timeout(remaining)
    try:
        async with timer:
            yield
    except TimeoutError:
        if timer.expired():
            raise _exhausted(stage) from None
        raise


def next_attempt_ms(deadline: float, cap_ms: int | None = None) -> int:
    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise _exhausted("generation")
    # GenerateRequest accepts 1000..300000 ms. The outer timeout still
    # cancels a sub-second remainder, independently of the worker's timers.
    timeout_ms = max(1000, min(300_000, int(remaining * 1000), cap_ms or 300_000))
    timing = current_request_timing()
    if timing:
        timing.worker_attempts += 1
        logger.info(
            "worker attempt=%d elapsed_ms=%.0f remaining_ms=%.0f",
            timing.worker_attempts,
            (time.perf_counter() - timing.start) * 1000,
            remaining * 1000,
        )
    return timeout_ms
