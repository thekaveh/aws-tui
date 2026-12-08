"""Outcome handling for a remote mutation whose waiting caller was interrupted."""

from __future__ import annotations

import asyncio
import logging

# Under the application's logger name, so the log sink keeps the record. The event loop's default
# handler writes to stderr, which the running app does not keep.
_LOGGER = logging.getLogger("aws_tui.domain.task_outcome")


def report_abandoned_outcome(task: asyncio.Task[object]) -> None:
    """Log an abandoned mutation's failure, because nothing else will read it.

    Its caller had already been interrupted. The record names the situation, and the failure is
    attached as the exception.
    """
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        _LOGGER.error("mutation failed after its caller was interrupted", exc_info=error)
