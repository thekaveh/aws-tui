"""Outcome handling for a remote mutation whose waiting caller was interrupted."""

from __future__ import annotations

import asyncio


def report_abandoned_outcome(task: asyncio.Task[object]) -> None:
    """Report an abandoned mutation's failure through the loop's exception handler.

    Its caller had already been interrupted, so nothing else would read the failure. The loop's
    handler logs it with a message that names the situation.
    """
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        task.get_loop().call_exception_handler(
            {
                "message": "mutation failed after its caller was interrupted",
                "exception": error,
                "task": task,
            }
        )
