"""Keep a coalesced deferred refresh alive when a dialog closes.

Views coalesce a burst of view-model changes into one refresh: a pending flag,
then ``call_after_refresh``. Textual hands that callback to whichever screen is
active when the widget handles the request. If that screen is a dialog that
closes before its next refresh, Textual drops the callback. The pending flag then
stays set, and the view never schedules another refresh: it stops repainting.

A screen change is the only moment such a callback can be lost, so a view that
still has a refresh pending queues it again on every screen change. A refresh
that was not lost then runs twice, which is harmless.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from textual.widget import Widget


def requeue_pending_refresh_on_screen_change(
    widget: Widget,
    pending: Callable[[], bool],
    flush: Callable[[], Awaitable[None] | None],
) -> None:
    """Queue ``flush`` again after each screen change while ``pending()`` is true.

    Call it from ``on_mount``. Textual drops the subscription when the widget is
    removed.
    """

    def _screen_changed(_screen: object) -> None:
        if pending():
            widget.call_after_refresh(flush)

    widget.app.screen_change_signal.subscribe(widget, _screen_changed)


__all__ = ["requeue_pending_refresh_on_screen_change"]
