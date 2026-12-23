"""Tests for the settings write helper that publishes a landed write after cancellation."""

from __future__ import annotations

import asyncio
import threading

import pytest

from aws_tui.vm.settings._owned_write import write_then_publish
from tests.helpers import wait_until


async def test_write_is_published_once_when_the_caller_is_cancelled_twice() -> None:
    started = threading.Event()
    release = threading.Event()
    published: list[str] = []

    def write() -> str:
        started.set()
        assert release.wait(10), "the test never released the write"
        return "landed"

    task = asyncio.create_task(write_then_publish(write, published.append))
    try:
        await wait_until(started.is_set, what="the write started")
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert published == ["landed"]
    finally:
        release.set()


async def test_write_result_is_published_and_returned_without_cancellation() -> None:
    published: list[int] = []

    result = await write_then_publish(lambda: 7, published.append)

    assert result == 7
    assert published == [7]


async def test_failed_write_raises_and_publishes_nothing() -> None:
    published: list[object] = []

    def write() -> object:
        raise ValueError("write refused")

    with pytest.raises(ValueError, match="write refused"):
        await write_then_publish(write, published.append)
    assert published == []
