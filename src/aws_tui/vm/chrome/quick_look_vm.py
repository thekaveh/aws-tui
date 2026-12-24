"""QuickLookVM — modal file-preview overlay.

The VM owns the overlay state (open and content) and exposes
commands the view layer binds to. The actual streamed bytes live on
:class:`QuickLookContent`; consuming them is the view layer's job (so we
don't pull file-I/O concerns into the VM tier).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from vmx import (
    Dispatcher,
    Message,
    MessageHub,
    RelayCommand,
    RelayCommandOf,
)

from aws_tui.domain.preview import PreviewResult
from aws_tui.vm._component import IsolatedComponentVM


@dataclass(frozen=True, slots=True)
class QuickLookContent:
    """Immutable preview payload.

    ``chunks`` is an async iterator over up-to-64-KB chunks the view layer
    consumes lazily on first render. We keep it ``None`` when the body is
    not yet known (e.g. a streaming preview that hasn't been kicked off).
    """

    title: str
    mime: str
    chunks: AsyncIterator[bytes] | None
    line_count_estimate: int | None
    load_preview: Callable[[], Awaitable[PreviewResult]] | None = None


class QuickLookVM(IsolatedComponentVM):
    """Reactive Quick Look viewmodel."""

    def __init__(
        self,
        *,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
    ) -> None:
        super().__init__(name="quick_look", hub=hub, dispatcher=dispatcher)

        self._content: QuickLookContent | None = None
        self._is_open: bool = False

        self._open_command: RelayCommandOf[QuickLookContent] = (
            RelayCommandOf[QuickLookContent]
            .builder()
            .predicate(lambda _content: True)
            .task(self._open)
            .build()
        )
        self._own(self._open_command)
        self._close_command: RelayCommand = (
            RelayCommand.builder().predicate(lambda: self._is_open).task(self._close).build()
        )
        self._own(self._close_command)

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def content(self) -> QuickLookContent | None:
        return self._content

    @property
    def open_command(self) -> RelayCommandOf[QuickLookContent]:
        return self._open_command

    @property
    def close_command(self) -> RelayCommand:
        return self._close_command

    # ── Command implementations ────────────────────────────────────────────

    def _open(self, content: QuickLookContent | None) -> None:
        if content is None:
            return
        self._set_content(content)
        self._set_open(True)

    def _close(self) -> None:
        self._set_open(False)
        self._set_content(None)

    # ── State helpers ──────────────────────────────────────────────────────

    def _set_open(self, value: bool) -> None:
        if self._is_open == value:
            return
        self._is_open = value
        self._publish("is_open")

    def _set_content(self, value: QuickLookContent | None) -> None:
        if self._content is value:
            return
        self._content = value
        self._publish("content")


__all__ = ["QuickLookContent", "QuickLookVM"]
