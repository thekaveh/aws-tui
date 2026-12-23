"""Run a blocking settings write off the event loop and always publish what landed."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TypeVar

import anyio

_T = TypeVar("_T")


async def write_then_publish(write: Callable[[], _T], publish: Callable[[_T], None]) -> _T:
    """Run ``write`` in a worker thread, then call ``publish`` with its result on the loop.

    A worker thread cannot be stopped. If the caller is cancelled while the
    thread runs, the write still lands, so skipping ``publish`` would leave
    every subscriber with stale state. This function owns the write task,
    waits for it while shielded from the cancellation, publishes a write that
    succeeded, and then re-raises the cancellation.
    """
    task = asyncio.ensure_future(anyio.to_thread.run_sync(write))
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and task.exception() is None:
            publish(task.result())
        raise
    publish(result)
    return result


__all__ = ["write_then_publish"]
