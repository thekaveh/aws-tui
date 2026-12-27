# src/aws_tui/ui/widgets/emr_serverless/job_run_detail_pane.py
"""JobRunDetailPane — RIGHT pane of the EMR page.

PR-A renders the static detail (state, timings, IAM, entry point,
args, Spark params). PR-B adds the log surface below the KV table
as a child widget; PR-A leaves the bottom empty so PR-B's layout
slot is reserved."""

from __future__ import annotations

from datetime import UTC
from typing import ClassVar

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.message import Message as TextualMessage
from textual.widget import Widget
from textual.widgets import Static

from aws_tui.domain.emr_serverless import JobRunDetail, JobRunSummary
from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.widgets._focus_guard import is_on_active_screen
from aws_tui.vm.emr_serverless.job_run_detail_vm import JobRunDetailVM
from aws_tui.vm.file_manager.pane_vm import PaneState

#: One glyph per job-run state, the same shapes as the runs list chips
#: (``job_runs_pane._STATE_GLYPH``).
_TERMINAL_GLYPH: dict[str, str] = {
    "SUCCESS": "✓",
    "FAILED": "✗",
    "CANCELLED": "⊘",
    "CANCELLING": "⊘",
    "RUNNING": "●",
    "PENDING": "⏸",
    "SUBMITTED": "↻",
    "SCHEDULED": "↻",
    "QUEUED": "↻",
}


class JobRunDetailPane(Widget, can_focus=True):
    DEFAULT_CSS: ClassVar[str] = """
    JobRunDetailPane {
        height: 1fr;
        layout: vertical;
    }
    JobRunDetailPane > VerticalScroll {
        height: 1fr;
    }
    JobRunDetailPane .detail-row {
        height: auto;
        padding: 0 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("r", "request_refresh", "Refresh", show=False),
    ]

    class RefreshRequested(TextualMessage):
        """User pressed r to refresh the focused detail pane."""

        pass

    def __init__(
        self,
        vm: JobRunDetailVM,
        *,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm: JobRunDetailVM = vm
        self._sub: DisposableBase | None = None
        # The body rows the last rebuild mounted, in order, and the run they show.
        self._row_widgets: list[Static] = []
        self._rows_run: tuple[str, str] | None = None

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="detail-body")

    def on_mount(self) -> None:
        self.border_title = "detail"
        self._refresh()
        # Round-3 / PR #103 retirement: subscribe to the VM's
        # per-instance Observable instead of filtering the shared
        # hub by sender_object.
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)

    def on_unmount(self) -> None:
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    def on_focus(self) -> None:
        # Keep the page's detail slot while native page/home/end bindings
        # operate on its stable scroll body. Ignore superseded focus events.
        if is_on_active_screen(self) and self.screen.focused is self:
            self.app.set_focus(self.query_one("#detail-body", VerticalScroll))

    def action_scroll_up(self) -> None:
        self.query_one("#detail-body", VerticalScroll).scroll_up(animate=False)

    def action_scroll_down(self) -> None:
        self.query_one("#detail-body", VerticalScroll).scroll_down(animate=False)

    def action_request_refresh(self) -> None:
        self.post_message(self.RefreshRequested())

    # ── Internal ────────────────────────────────────────────────────────────

    def _on_vm_property_changed(self, prop: str) -> None:
        """Round-3 directive: per-VM Observable subscription. The
        cross-VM `state` collisions PR #103 hub-filter was guarding
        against can't reach here because this Subject is scoped to
        JobRunDetailVM only."""
        if prop in {"detail", "state", "summary"}:
            self.call_after_refresh(self._refresh)

    def _refresh(self) -> None:
        try:
            body = self.query_one("#detail-body", VerticalScroll)
        except Exception:
            return
        # Job-run fields are AWS-returned content: show their control characters
        # as escapes, never as terminal sequences.
        rows = [
            (escape_controls(text, keep_newlines=True), classes) for text, classes in self._rows()
        ]
        metadata = self._vm.detail or self._vm.summary
        run = None if metadata is None else (metadata.application_id, metadata.job_run_id)
        shown = self._row_widgets
        if (
            run is not None
            and run == self._rows_run
            and len(shown) == len(rows)
            and all(
                widget.parent is body and widget.has_class(classes)
                for widget, (_text, classes) in zip(shown, rows, strict=True)
            )
        ):
            # A poll of the same run keeps its rows: updating them in place
            # keeps the scroll offset, where a remount would reset it.
            for widget, (text, _classes) in zip(shown, rows, strict=True):
                widget.update(text)
            return
        self._rows_run = run
        body.remove_children()
        # All rows that render AWS-returned content are mounted
        # with ``markup=False`` so square brackets in user-supplied
        # job-run fields (entry_point, args, spark params, IAM ARN,
        # error/state-details text) are NOT parsed as Rich markup
        # tags. Pre-fix the user hit a crash when a failed job's
        # error text contained ``[ContainerError(ContainerGroupId=
        # cecf82cd-c71a-…)]`` — Rich's parser saw the leading ``[``,
        # tried to read the GUID as a tag value, and failed with
        # ``MarkupError: Expected markup value (found '-c71a-…')``
        # in the compositor reflow path, crashing the whole app.
        # The detail rows are plain text only; we never use markup
        # here, so disabling it is a safe defensive default.
        self._row_widgets = [Static(text, classes=classes, markup=False) for text, classes in rows]
        body.mount_all(self._row_widgets)

    def _rows(self) -> list[tuple[str, str]]:
        """The ``(text, CSS class)`` of each body row for the VM's current state."""
        rows: list[tuple[str, str]] = []
        state = self._vm.state
        d = self._vm.detail
        metadata = d or self._vm.summary
        if metadata is not None:
            summary = self._vm.summary
            listed_name = (
                summary.name
                if summary is not None
                and (summary.application_id, summary.job_run_id)
                == (metadata.application_id, metadata.job_run_id)
                else None
            )
            if d is None:
                rows.append(("From runs list", "detail-placeholder"))
            for key, value in (
                ("Name", metadata.name or listed_name or metadata.job_run_id),
                ("Run ID", metadata.job_run_id),
                ("State", _state_label(metadata)),
                (
                    "Submitted",
                    metadata.created_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
                ),
            ):
                rows.append((_format_kv(key, value), "detail-row"))
        # A background poll of a running job reloads while keeping its detail;
        # the retained rows stay on screen and "loading…" is only for a first read.
        if state is PaneState.LOADING and d is None:
            rows.append(("loading…", "detail-placeholder"))
            return rows
        if state is PaneState.UNREACHABLE:
            rows.append(
                (
                    self._vm.error_text or "endpoint unreachable — press r to retry",
                    "detail-placeholder",
                )
            )
            return rows
        if state is PaneState.AUTH_REQUIRED:
            rows.append(
                ("authentication required — aws sso login --profile <X>", "detail-placeholder")
            )
            return rows
        if state is PaneState.FORBIDDEN:
            rows.append(
                (
                    self._vm.error_text or "permission denied — check IAM policy",
                    "detail-placeholder",
                )
            )
            return rows
        if state is PaneState.ERROR:
            rows.append((self._vm.error_text or "error — press r to retry", "detail-placeholder"))
            return rows
        if d is None:
            rows.append(("(no run selected)", "detail-placeholder"))
            return rows
        rows.append(
            (
                _format_kv(
                    "Duration",
                    f"{d.duration_ms // 1000} s" if d.duration_ms is not None else "—",
                ),
                "detail-row",
            )
        )
        rows.append((_format_kv("IAM", d.execution_role_arn or "—"), "detail-row"))
        rows.append((_format_kv("Entry point", d.entry_point or "—"), "detail-row"))
        # Args + Spark are typically the longest values in a job-run
        # detail. Per user feedback the previous single-line ``Args
        # --in s3://… --out s3://… --partitions 200`` was unreadable
        # on the EMR right pane, so each argument and each
        # ``--conf k=v`` gets its own indented line below a single
        # key header.
        for line in _multiline_kv("Args", _pair_args(list(d.entry_point_arguments or ()))):
            rows.append((line, "detail-row"))
        for line in _multiline_kv("Spark", _split_spark_params(d.spark_submit_parameters)):
            rows.append((line, "detail-row"))
        return rows


def _state_label(d: JobRunDetail | JobRunSummary) -> str:
    glyph = _TERMINAL_GLYPH.get(d.state.value, "?")
    return f"{glyph} {d.state.value}"


def _format_kv(key: str, value: str) -> str:
    return f"{key:<12}  {value}"


def _multiline_kv(key: str, values: list[str]) -> list[str]:
    """Render a list-valued KV as a header line + one indented row
    per value. Empty list collapses to a single ``key  —`` row.

    >>> _multiline_kv("Args", ["--in", "s3://bucket/in"])
    ['Args        ', '              --in', '              s3://bucket/in']
    """
    if not values:
        return [_format_kv(key, "—")]
    header = f"{key:<12}"
    indent = " " * 14  # 12-char key column + 2-space gap
    return [header] + [f"{indent}{v}" for v in values]


def _pair_args(args: list[str]) -> list[str]:
    """Group a flat positional-arg list into ``--option value`` pairs.

    Job-run arguments come from boto as a flat tuple
    (e.g. ``("--debug", "true", "--input", "s3://bucket/in/")``).
    User feedback after PR #80: rendering each element on its own
    line splits ``--debug`` from its value ``true`` — unreadable.

    Heuristic: an arg that starts with ``--`` AND is followed by
    a non-``--`` arg is treated as the option's value and rendered
    on the same line. ``--flag`` followed by another ``--flag``
    stays on its own line (boolean flag with no value). Positional
    args that don't start with ``--`` also stay on their own line.

    >>> _pair_args(["--debug", "true", "--in", "s3://x", "--verbose", "--out", "s3://y"])
    ['--debug true', '--in s3://x', '--verbose', '--out s3://y']
    """
    out: list[str] = []
    i = 0
    while i < len(args):
        cur = args[i]
        if cur.startswith("--") and i + 1 < len(args) and not args[i + 1].startswith("--"):
            out.append(f"{cur} {args[i + 1]}")
            i += 2
        else:
            out.append(cur)
            i += 1
    return out


def _split_spark_params(raw: str | None) -> list[str]:
    """Split a Spark submit parameter string into one element per
    ``--conf k=v`` (or other ``--option`` chunk).

    EMR returns the params as one space-joined string, e.g.
    ``"--conf spark.executor.instances=8 --conf spark.executor.memory=4g"``.
    Splitting on ``" --"`` and reattaching the leading ``--`` gives
    one line per option.

    Returns ``[]`` when the input is empty/None so
    :func:`_multiline_kv` falls back to the single-line ``—`` form.
    """
    if not raw:
        return []
    pieces = raw.split(" --")
    return [pieces[0]] + [f"--{p}" for p in pieces[1:]]


__all__ = ["JobRunDetailPane"]
