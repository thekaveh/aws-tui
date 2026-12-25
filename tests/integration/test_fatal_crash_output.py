"""A fatal crash prints only redacted text to the terminal.

Textual 8.2.8 ends a fatal error by printing to stderr after the terminal is
restored: ``App._fatal_error`` renders a traceback with frame locals, and an
exception with ``__rich__`` goes to ``App.panic`` and prints its own rendering.
``main()`` redacts its "aws-tui crashed." summary, so the text Textual prints
next to it must be redacted too. The values below are placeholders.
"""

from __future__ import annotations

import contextlib

import pytest

from aws_tui.app import AwsTuiApp
from tests.helpers import wait_until
from tests.integration.conftest import AppContextBuilder

_MESSAGE_SECRET = "placeholder-message-value"
_LOCAL_SECRET = "placeholder-frame-local-value"


class _RichCrash(RuntimeError):
    """An error Textual sends to ``App.panic`` instead of ``App._fatal_error``."""

    def __rich__(self) -> str:
        return f"rich crash: {self}"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, _RichCrash], ids=["traceback", "rich"])
async def test_a_fatal_crash_prints_no_secret_from_its_message_or_frame_locals(
    app_context_factory: AppContextBuilder,
    capsys: pytest.CaptureFixture[str],
    error_type: type[RuntimeError],
) -> None:
    app = AwsTuiApp(app_context_factory())

    def crash() -> None:
        held_credential = _LOCAL_SECRET  # a frame local Textual would print
        message = f"request failed secret_access_key={_MESSAGE_SECRET}"
        assert held_credential
        raise error_type(message)

    async def run_until_the_crash() -> None:
        async with app.run_test(size=(80, 24)):
            assert app.return_code is None
            app.call_later(crash)
            await wait_until(lambda: app.return_code == 1, what="the crash reached Textual")

    # The pilot re-raises the fatal error after Textual prints its exit output.
    with pytest.raises(error_type):
        await run_until_the_crash()

    stderr = capsys.readouterr().err
    assert _MESSAGE_SECRET not in stderr
    assert _LOCAL_SECRET not in stderr
    assert error_type.__name__ in stderr, "the terminal still names the error"
    assert "[REDACTED]" in stderr


class _BrokenCssApp(AwsTuiApp):
    """A packaged stylesheet with one invalid value, as a developer could ship."""

    CSS = AwsTuiApp.CSS + "\nScreen { color: definitely-not-a-color; }\n"


@pytest.mark.asyncio
async def test_a_packaged_css_error_still_prints_textuals_stylesheet_report(
    app_context_factory: AppContextBuilder,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The report holds packaged stylesheet source and the invalid CSS values. A
    # value can come from a custom theme or the overlay: CSS that the user
    # writes, not credentials. So the report prints without redaction.
    app = _BrokenCssApp(app_context_factory())
    with contextlib.suppress(Exception):
        async with app.run_test(size=(80, 24)):
            pass

    stderr = capsys.readouterr().err
    assert "CSS parsing failed" in stderr
    assert "definitely-not-a-color" in stderr
    assert "StylesheetErrors object at" not in stderr
