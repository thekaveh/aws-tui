"""EmrServerlessPage — content-host root for the EMR service.

Composes the top strip + 2-pane body and owns the three auto-refresh
intervals via Textual's ``set_interval``. The cadences are fixed, and the
pollers do not back off on throttling; the client's own retries do. When no
run is active, the runs poller refreshes only on every sixth tick."""

from __future__ import annotations

import contextlib
from functools import partial
from typing import TYPE_CHECKING, ClassVar, Literal

from aws_tui.ui.widgets.confirm_modal import ask_confirmation
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot

if TYPE_CHECKING:
    from aws_tui.ui.widgets.emr_serverless.dashboard_modal import DashboardModal
    from aws_tui.vm.chrome.focus_coordinator_vm import FocusCoordinatorVM
    from aws_tui.vm.clipboard_vm import ClipboardChannel

from reactivex.abc import DisposableBase
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import Input, OptionList, TextArea
from vmx import Message, MessageHub

from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.ui import notifications
from aws_tui.ui.widgets._focus_guard import focus_rests_within, is_on_active_screen
from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.ui.widgets.context_picker import ContextPicker
from aws_tui.ui.widgets.emr_serverless.application_picker import ApplicationPicker
from aws_tui.ui.widgets.emr_serverless.clone_modal import JobRunCloneModal
from aws_tui.ui.widgets.emr_serverless.job_run_detail_pane import JobRunDetailPane
from aws_tui.ui.widgets.emr_serverless.job_run_logs_pane import JobRunLogsPane
from aws_tui.ui.widgets.emr_serverless.job_runs_pane import JobRunsPane
from aws_tui.ui.widgets.overlay_option_list import PickerOpenIntent
from aws_tui.ui.widgets.service_source_header import ServiceSourceHeader
from aws_tui.vm.emr_serverless.clone_vm import JobRunCloneVM
from aws_tui.vm.emr_serverless.dashboard_vm import DashboardTarget
from aws_tui.vm.emr_serverless.job_run_logs_vm import LogSource
from aws_tui.vm.emr_serverless.page_vm import EmrServerlessPageVM
from aws_tui.vm.service_source_vm import ServiceSourceContext


class EmrServerlessPage(DeferredWorkerMixin, Widget):
    DEFAULT_CSS: ClassVar[str] = """
    EmrServerlessPage {
        height: 1fr;
        layout: horizontal;
    }
    /* User feedback (post-PR-#92): "I feel like we can further
       reduce the width of the first / left column … to become
       2/7th of the entire width (as opposed to the current 1/3)
       to give more space to the right pane". 2fr / 5fr = 2/7
       LEFT and 5/7 RIGHT. */
    EmrServerlessPage > .emr-left-column {
        width: 2fr;
        height: 1fr;
        layout: vertical;
    }
    /* Source and application sit directly above the runs pane as an
       unbordered, equal-width context row -- the same shape GluePage
       and AthenaPage use. The previous bordered ``.emr-app-box``
       wrapper declared ``border-bottom: none`` so it rendered with no
       lower edge, and it squeezed both children to a single row, which
       left the source picker with no room to draw its label at all.
       ServiceSourceHeader and ApplicationPicker both size themselves at
       ``1fr`` by ``min-height: 3`` already, so the row only has to stay
       out of their way. ``height: auto`` is load-bearing: the picker
       expands inline when opened. */
    EmrServerlessPage > .emr-left-column > .emr-context-row {
        width: 1fr;
        height: auto;
        min-height: 3;
        layout: horizontal;
        border: none;
    }
    EmrServerlessPage > .emr-left-column > .emr-context-row > ServiceSourceHeader,
    EmrServerlessPage > .emr-left-column > .emr-context-row > ApplicationPicker {
        width: 1fr;
        height: auto;
        min-height: 3;
    }
    /* The picker now carries its own border (shared theme layer), so its
       trigger occupies the single content row inside that border rather
       than all three rows of the widget. */
    EmrServerlessPage .emr-context-row > ApplicationPicker > .app-trigger {
        height: 1;
    }
    EmrServerlessPage .emr-context-row > ServiceSourceHeader
        ContextPicker > OverlayOptionList {
        width: 30;
    }
    /* The expanded list is a screen overlay, so it is not bound by the
       width of the trigger cell. Pin it wide enough to keep the application
       name and its state label readable at an 80-column terminal, where the
       equal-width context cell alone is far too narrow for both. */
    EmrServerlessPage .emr-context-row > ApplicationPicker > OverlayOptionList {
        width: 34;
    }
    EmrServerlessPage > .emr-left-column > JobRunsPane {
        height: 1fr;
    }
    EmrServerlessPage > .emr-right-column {
        width: 5fr;
        height: 1fr;
        layout: vertical;
    }
    /* 50/50 vertical split inside the right column. Both halves get
       ``height: 1fr`` so each takes exactly half regardless of how
       tall the detail content is (it scrolls within its half rather
       than pushing the logs pane off-screen). */
    EmrServerlessPage > .emr-right-column > JobRunDetailPane {
        height: 1fr;
    }
    EmrServerlessPage > .emr-right-column > JobRunLogsPane {
        height: 1fr;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("a", "open_application_picker", "Apps"),
        Binding("tab", "cycle_panes_forward", "Tab"),
        Binding("shift+tab", "cycle_panes_back", "←Tab"),
    ]

    def __init__(
        self,
        vm: EmrServerlessPageVM,
        *,
        hub: MessageHub[Message],
        keymap: KeymapStore | None = None,
        source_candidates: tuple[ServiceSourceContext, ...] = (),
        focus_coordinator: FocusCoordinatorVM | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm: EmrServerlessPageVM = vm
        self._clone_active = False
        self._dashboard_modal: DashboardModal | None = None
        self._dashboard_subscriptions: tuple[DisposableBase, ...] = ()
        self._hub: MessageHub[Message] = hub
        self._keymap = keymap or KeymapStore()
        self._source_candidates = source_candidates
        self._focus_coordinator: FocusCoordinatorVM | None = focus_coordinator
        self._source_header: ServiceSourceHeader | None = None
        self._picker: ApplicationPicker | None = None
        self._left: JobRunsPane | None = None
        self._right_detail: JobRunDetailPane | None = None
        self._right_logs: JobRunLogsPane | None = None
        self._runs_tick_counter: int = 0
        self._picker_open_intent = PickerOpenIntent()

    def compose(self) -> ComposeResult:
        self._picker = ApplicationPicker(
            self._vm.applications,
            open_intent=self._picker_open_intent,
            id="emr-app-picker",
        )
        self._left = JobRunsPane(self._vm.job_runs, id="emr-runs-pane")
        self._right_detail = JobRunDetailPane(self._vm.job_run_detail, id="emr-detail-pane")
        self._right_logs = JobRunLogsPane(
            self._vm.job_run_logs,
            keymap=self._keymap,
            id="emr-logs-pane",
        )
        self._source_header = ServiceSourceHeader(
            self._vm.source,
            candidates=self._source_candidates,
            open_intent=self._picker_open_intent,
            id="emr-source-header",
        )
        # Page layout — 1fr:2fr horizontal split with LEFT column
        # containing the picker + runs pane, and RIGHT column
        # containing detail (top, 1fr) + logs (bottom, 1fr) in a
        # 50/50 vertical split.
        with Vertical(classes="emr-left-column"):
            with Horizontal(classes="emr-context-row", id="emr-context-row"):
                yield self._source_header
                yield self._picker
            yield self._left
        with Vertical(classes="emr-right-column"):
            yield self._right_detail
            yield self._right_logs

    def on_mount(self) -> None:
        # ``ContentHostVM.set_content`` already dispatches page setup when the
        # VM is adopted. Launching another setup worker here would race the
        # host and duplicate the boot-time ``list_applications`` request.
        # Set up the three pollers per spec §6.
        # Poller cadence — user feedback (post-PR-#93, restated):
        # "the EMR page still refreshes quite a lot so many times
        # so that it's annoying … Instead of refreshing every 5
        # seconds, let's do every 30 or even 1 min". Applied:
        # apps + runs at 60 s (active), detail at 30 s (active).
        # The cadence-decay path (``_poll_runs_decay``) still skips
        # 5 out of every 6 idle ticks, so an idle EMR page now
        # re-fetches runs at most every ~6 min instead of every
        # ~30 s — orders of magnitude quieter without giving up
        # responsiveness once something is running.
        # Demo poller cadence — user feedback (post-PR-#97): the 5 s
        # demo cadence felt "refreshed every second" because the clone
        # state machine mutates state mid-interval too. Bump apps + runs
        # to 30 s; keep detail at 5 s so the clone state walk
        # (SUBMITTED → SCHEDULED at 1s → RUNNING at 2s → SUCCESS at 5s,
        # ~5 s total) is still visible in the detail pane on the
        # currently-selected run. Prod stays at 60/60/30.
        demo_ctx = getattr(self.app, "app_ctx", None)
        demo_active = bool(demo_ctx and getattr(demo_ctx, "demo", False))
        apps_cadence = 30.0 if demo_active else 60.0
        runs_cadence = 30.0 if demo_active else 60.0
        detail_cadence = 5.0 if demo_active else 30.0
        self.set_interval(apps_cadence, self._tick_applications, name="emr-poll-apps")
        self.set_interval(runs_cadence, self._tick_runs, name="emr-poll-runs")
        self.set_interval(detail_cadence, self._tick_detail, name="emr-poll-detail")
        # Supply an initial runs-pane focus only if no later focus request
        # has landed when this deferred callback runs.
        if self._left is not None:
            self.call_after_refresh(self._maybe_focus_left)

    def on_unmount(self) -> None:
        if self._dashboard_modal is not None:
            self._dashboard_modal.invalidate()
        self._vm.dashboards.invalidate()
        for subscription in self._dashboard_subscriptions:
            subscription.dispose()
        self._dashboard_subscriptions = ()
        self._vm.job_run_logs.stop_follow()
        self._clone_active = False
        self._picker_open_intent.cancel()
        if self._source_header is not None:
            self._source_header.picker.close(refocus=False)
        if self._picker is not None:
            self._picker.close(refocus=False)

    def _maybe_focus_left(self) -> None:
        """Supply default runs focus without replacing a newer focus choice."""
        if self._left is None or not is_on_active_screen(self):
            return
        # App.focused hides loading widgets; they still own focus and must not
        # lose it to this deferred mount callback. Picker overlays and the
        # navigation rail likewise retain any focus established since mount.
        if self.screen.focused is not None:
            return
        # Project synchronously so another deferred focus call cannot outlive
        # the no-focus check above.
        self._project_focus_slot(FocusSlot.EMR_RUNS)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if event.widget is self.app.focused:
            self._sync_focused_widget(event.widget)

    # ── Public accessors ────────────────────────────────────────────────────

    @property
    def vm(self) -> EmrServerlessPageVM:
        return self._vm

    @property
    def left_pane(self) -> JobRunsPane | None:
        """LEFT pane (job runs list). Public so ``AwsTuiApp``'s
        global priority key handlers can forward Up/Down/Enter/r to
        it the same way the S3 path forwards through
        ``dual.focused_pane``."""
        return self._left

    @property
    def right_pane(self) -> JobRunLogsPane | None:
        """RIGHT-bottom job-run logs pane, one slot in the page focus ring."""
        return self._right_logs

    @property
    def right_detail(self) -> JobRunDetailPane | None:
        """RIGHT-top job-run detail pane, one slot in the page focus ring."""
        return self._right_detail

    # ── Pollers ─────────────────────────────────────────────────────────────

    def _tick_applications(self) -> None:
        # The latest tick supersedes any in-flight refresh in this group;
        # cancellation guards keep the older result from mutating the VM.
        self._run_lifecycle_worker(
            partial(self._vm.refresh_focused, "applications"), group="emr-poll-apps"
        )

    def _tick_runs(self) -> None:
        # Cadence-decay: when no active runs, only refresh every 6th tick (~6 min).
        if not self._vm.job_runs.has_active_runs() and self._poll_runs_decay():
            return
        self._run_lifecycle_worker(self._vm.refresh_job_runs, group="emr-poll-runs")

    def _tick_detail(self) -> None:
        # Only poll while the run is non-terminal.
        if self._vm.job_run_detail.is_terminal_state():
            return
        self._run_lifecycle_worker(self._vm.refresh_job_run_detail, group="emr-poll-detail")

    def _poll_runs_decay(self) -> bool:
        """Return True if THIS tick should be skipped (6:1 decay)."""
        self._runs_tick_counter = (self._runs_tick_counter + 1) % 6
        return self._runs_tick_counter != 0

    # ── Actions ─────────────────────────────────────────────────────────────

    def action_open_application_picker(self) -> None:
        if self._picker is not None:
            self._picker.toggle_open()

    def on_context_picker_open_changed(self, event: ContextPicker.OpenChanged) -> None:
        event.stop()
        self._observe_uncoordinated_picker(event.picker, event.is_open)

    def _observe_uncoordinated_picker(
        self,
        picker: ContextPicker | ApplicationPicker,
        is_open: bool,
    ) -> None:
        if not self._picker_coordination_available():
            return
        if picker.open_intent is None:
            self._picker_open_intent.observe(picker, is_open)

    def _picker_coordination_available(self) -> bool:
        return self.is_running and self.is_attached and self.display

    def action_next_application(self) -> None:
        self._run_lifecycle_worker(partial(self._vm.cycle_application, 1), group="emr-select-app")

    def on_application_picker_application_committed(
        self, event: ApplicationPicker.ApplicationCommitted
    ) -> None:
        """The picker posts ``ApplicationCommitted`` when the user
        selects a different application (via Enter or click on a
        row). Cascade through ``page_vm.select_application(id)`` so
        the JobRuns and JobRunDetail panes refresh in lockstep with
        the picker. Without this routing, only the picker's own
        ``_selected_id`` flipped — the user saw the picker label
        change but the runs pane below kept showing the old app's
        runs.
        """
        self._run_lifecycle_worker(
            partial(self._vm.select_application, event.app_id), group="emr-select-app"
        )

    def on_application_picker_open_changed(self, event: ApplicationPicker.OpenChanged) -> None:
        event.stop()
        self._observe_uncoordinated_picker(event.picker, event.is_open)

    def action_cycle_panes_forward(self) -> None:
        self._cycle("right")

    def action_cycle_panes_back(self) -> None:
        self._cycle("left")

    def _activation_target(self, focused: Widget | None) -> Widget | None:
        """Resolve the existing Enter route without activating its target."""
        if focused is None or not self._contains_focus(focused):
            return None
        if isinstance(focused, OptionList):
            return focused
        return next(
            (
                target
                for target in (
                    self._source_header,
                    self._picker,
                    self._left,
                    self._right_logs,
                    self._right_detail,
                )
                if target is not None and self._is_within(focused, target)
            ),
            None,
        )

    def can_activate_focused(self, focused: Widget | None) -> bool:
        """Project actionable Enter targets using the captured underlying focus."""
        if isinstance(focused, (Input, TextArea)):
            return False
        target = self._activation_target(focused)
        if target is None or target.disabled:
            return False
        if isinstance(target, OptionList):
            return (
                target.highlighted is not None
                and not target.get_option_at_index(target.highlighted).disabled
            )
        if isinstance(target, ApplicationPicker):
            return not target.is_open or self.can_activate_focused(target.query_one(OptionList))
        if isinstance(target, JobRunsPane):
            return bool(self._vm.job_runs.runs)
        if isinstance(target, JobRunLogsPane):
            return target.can_load
        return isinstance(target, ServiceSourceHeader)

    def activate_focused(self) -> bool:
        """Activate the focused EMR selector or pane."""
        target = self._activation_target(self.app.focused)
        if isinstance(target, OptionList):
            if self._picker is not None and self._is_within(target, self._picker):
                self._picker.action_commit()
            else:
                target.action_select()
            return True
        if isinstance(target, ServiceSourceHeader):
            target.open()
            return True
        if isinstance(target, ApplicationPicker):
            target.action_activate()
            return True
        if isinstance(target, JobRunsPane):
            target.action_commit_selection()
            return True
        if isinstance(target, JobRunLogsPane):
            target.action_load()
            return True
        # Detail has no activation action but must consume Enter.
        return isinstance(target, JobRunDetailPane)

    def move_focused(self, delta: int) -> bool:
        """Move inside, or open, the currently focused EMR selector or pane."""
        focused = self.app.focused
        if focused is None or not self._contains_focus(focused):
            return False
        if isinstance(focused, OptionList):
            if delta < 0:
                focused.action_cursor_up()
            else:
                focused.action_cursor_down()
            return True
        if isinstance(focused, ContextPicker):
            focused.open()
            return True
        if self._source_header is not None and self._is_within(focused, self._source_header):
            self._source_header.open()
            return True
        if self._picker is not None and self._is_within(focused, self._picker):
            self._picker.toggle_open()
            return True
        if self._left is not None and self._is_within(focused, self._left):
            if delta < 0:
                self._left.action_cursor_up()
            else:
                self._left.action_cursor_down()
            return True
        if self._right_logs is not None and self._is_within(focused, self._right_logs):
            if delta < 0:
                self._right_logs.action_scroll_up()
            else:
                self._right_logs.action_scroll_down()
            return True
        if self._right_detail is not None and self._is_within(focused, self._right_detail):
            if delta < 0:
                self._right_detail.action_scroll_up()
            else:
                self._right_detail.action_scroll_down()
            return True
        return False

    async def action_new_job(self) -> None:
        """Open one blank form for the selected application, including zero runs."""
        if self._clone_active or not self._vm.can_submit_new_job():
            return
        self._clone_active = True

        async def create() -> None:
            try:
                await self._new_job()
            finally:
                self._clone_active = False

        self._run_lifecycle_worker(create, group="emr-new-job", exclusive=False)

    def _invalidate_dashboard(self, _name: str = "") -> None:
        modal = self._dashboard_modal
        if modal is not None and not self._vm.dashboards.available(modal.target):
            modal.invalidate()

    async def action_dashboard(self, mode: Literal["open", "copy"]) -> None:
        from aws_tui.ui.widgets.emr_serverless.dashboard_modal import DashboardModal

        if (
            not self._cancel_owner_current()
            or self._dashboard_modal is not None
            or self._vm.dashboard_target() is None
            or self._vm.dashboards.busy
        ):
            return
        ctx = self.app.app_ctx  # type: ignore[attr-defined]

        async def copy_link(url: str) -> ClipboardChannel:
            return await self.app._put_dashboard_on_clipboard(url)  # type: ignore[attr-defined,no-any-return]

        def closed_open(target: DashboardTarget) -> None:
            notifications.success(
                ctx.root_vm.chrome.toast_stack,
                subject="Job",
                message=(
                    f"browser open request sent for {target.source.label} / "
                    f"{target.application_id} / {target.job_run_id}"
                ),
            )

        modal = DashboardModal(
            self._vm,
            browser=ctx.browser,
            copy_link=copy_link,
            mode=mode,
            on_closed_open=closed_open,
        )
        self._dashboard_modal = modal
        self._dashboard_subscriptions = (
            self._vm.applications.on_property_changed.subscribe(self._invalidate_dashboard),
            self._vm.job_runs.on_property_changed.subscribe(self._invalidate_dashboard),
        )

        def closed(_result: object) -> None:
            for subscription in self._dashboard_subscriptions:
                subscription.dispose()
            self._dashboard_subscriptions = ()
            self._dashboard_modal = None

        await self.app.push_screen(modal, closed)

    def _new_job_source_current(self, application_id: str) -> bool:
        return self._cancel_owner_current() and self._vm.can_submit_new_job(application_id)

    async def _new_job(self) -> None:
        application_id = self._vm.applications.selected_id
        if application_id is None or not self._new_job_source_current(application_id):
            return
        source_label = self._vm.source.label
        vm = JobRunCloneVM(
            None,
            application_id=application_id,
            client=self._vm.client,
            hub=self._hub,
            dispatcher=self._vm.dispatcher,
            source=self._vm.source,
            source_is_current=lambda: self._new_job_source_current(application_id),
        )
        vm.construct()
        modal = JobRunCloneModal(
            vm,
            on_settled=partial(self._settle_new_job, source_label, application_id, vm),
        )
        try:
            try:
                new_id = await self.app.push_screen_wait(modal)
            except Exception:
                self._post_advisory_toast(
                    "Job",
                    "New job form closed unexpectedly; reopen it from the selected application",
                )
                return
            if new_id is None:
                return
        finally:
            if modal.is_attached and modal.is_active:
                modal.action_cancel()
            # A submission that started may still be in flight; its settle callback disposes. A
            # failure the open form showed inline has no settle callback, so the form's close does.
            if not modal.submission_started or modal.inline_failure_shown:
                vm.dispose()

    def _settle_new_job(
        self,
        source_label: str,
        application_id: str,
        vm: JobRunCloneVM,
        new_id: str | None,
        error: str | None,
    ) -> None:
        """Report a submission that settled, even after its form closed."""
        try:
            if new_id is not None:
                with contextlib.suppress(Exception):
                    stack = self.app._app_ctx.root_vm.chrome.toast_stack  # type: ignore[attr-defined]
                    notifications.success(
                        stack,
                        subject="Job",
                        message=(f"job submitted on {source_label} / {application_id} ({new_id})"),
                    )
                if self._new_job_source_current(application_id):
                    self._run_lifecycle_worker(
                        partial(self._select_submitted_job, application_id, new_id),
                        group="emr-new-job-select",
                    )
            elif error is not None:
                # The error may say the job is already queued, so this does not claim a rejection.
                self._post_advisory_toast("Job", f"job submission failed: {error}")
        finally:
            vm.dispose()

    async def _select_submitted_job(self, application_id: str, new_id: str) -> None:
        if not self._new_job_source_current(application_id):
            return
        await self._vm.refresh_job_runs(application_id=application_id)
        if self._new_job_source_current(application_id) and any(
            run.job_run_id == new_id for run in self._vm.job_runs.runs
        ):
            await self._vm.select_job_run(new_id)

    async def action_clone_selected_run(self) -> None:
        """Start one lifecycle-owned worker; push_screen_wait requires one."""
        if self._clone_active:
            return
        self._clone_active = True

        async def clone() -> None:
            try:
                await self._clone_selected_run()
            finally:
                self._clone_active = False

        self._run_lifecycle_worker(clone, group="emr-clone", exclusive=False)

    async def _clone_selected_run(self) -> None:
        """Open the clone modal pre-populated from the currently-
        selected job-run detail.

        Silently no-ops when no detail is loaded (e.g. the user
        pressed ``c`` before the first run was selected). On submit
        the new ``job_run_id`` is surfaced as a success toast; a
        :class:`ProviderError` was already shown inline by the modal
        — we still raise an error toast here for the top-right
        notification channel."""
        detail = self._vm.job_run_detail.detail
        if detail is None:
            return
        clone_vm = JobRunCloneVM(
            detail,
            client=self._vm.client,
            hub=self._hub,
            dispatcher=self._vm.dispatcher,
            source=self._vm.source,
            source_is_current=lambda: (
                self.is_attached
                and self._vm.can_clone_source(detail.application_id, detail.job_run_id)
            ),
        )
        clone_vm.construct()
        unsupported = clone_vm.unsupported_driver_reason
        if unsupported is not None:
            self._post_advisory_toast("Job", unsupported)
            clone_vm.dispose()
            return
        modal = JobRunCloneModal(
            clone_vm,
            on_settled=partial(
                self._settle_clone, detail.application_id, detail.job_run_id, clone_vm
            ),
        )
        # Unified try/finally so cancellation (CancelledError is a
        # BaseException, NOT an Exception) disposes the VM too.
        # Previously the outer try caught only Exception, so an
        # asyncio cancel during push_screen_wait would skip both
        # the dispose AND the second try/finally — leaking the
        # clone_vm's inner VMx component + hub subscriptions +
        # commands. Mirrors s3_connections_panel._do_delete's
        # try/finally pattern.
        try:
            try:
                new_id = await self.app.push_screen_wait(modal)
            except Exception:
                # The modal raised after dismiss (extremely rare —
                # e.g. the test harness disposed the app mid-flight).
                # Surface an advisory toast and bail.
                self._post_advisory_toast(
                    "Job", "Clone form closed unexpectedly; reopen it from the source run"
                )
                return
            if new_id is None:
                # User cancelled — silent (Cancel is intentional UX,
                # not an error to advertise).
                return
        finally:
            if modal.is_attached and modal.is_active:
                modal.action_cancel()
            # A submission that started may still be in flight; its settle callback disposes. A
            # failure the open form showed inline has no settle callback, so the form's close does.
            if not modal.submission_started or modal.inline_failure_shown:
                clone_vm.dispose()

    def _settle_clone(
        self,
        application_id: str,
        job_run_id: str,
        clone_vm: JobRunCloneVM,
        new_id: str | None,
        error: str | None,
    ) -> None:
        """Report a clone submission that settled, even after its form closed."""
        try:
            if new_id is not None:
                # The job exists, so say so even when the source has since moved on.
                self._post_clone_success_toast(new_id)
                if self.is_attached and self._vm.can_clone_source(application_id, job_run_id):
                    # Re-fresh the runs list so the new SUBMITTED row appears immediately
                    # rather than waiting for the next 60-s tick.
                    self._run_lifecycle_worker(self._vm.refresh_job_runs, group="emr-poll-runs")
            elif error is not None:
                self._post_advisory_toast("Job", f"clone submission failed: {error}")
        finally:
            clone_vm.dispose()

    def action_cancel_selected_run(self) -> None:
        if not is_on_active_screen(self):
            return
        self._run_lifecycle_worker(self._cancel_selected_run, group="emr-cancel", exclusive=False)

    def _cancel_owner_current(self) -> bool:
        return (
            self.is_attached and self.app.app_ctx.root_vm.content_host.current is self._vm  # type: ignore[attr-defined]
        )

    async def _cancel_selected_run(self) -> None:
        if not self._cancel_owner_current():
            return
        ctx = self.app.app_ctx  # type: ignore[attr-defined]
        result = await self._vm.cancel_selected_run(
            partial(ask_confirmation, self.app, ctx.confirm_vm, hub=self._hub),
            source_is_current=self._cancel_owner_current,
        )
        if not self._cancel_owner_current() or not result.message:
            return
        if result.status == "requested":
            notifications.announce(
                ctx.root_vm.chrome.toast_stack, subject="Job", message=result.message
            )
        else:
            self._post_advisory_toast("Job", result.message)

    def open_focused_log_filter(self) -> bool:
        focused = self.app.focused
        if (
            focused is None
            or self._right_logs is None
            or not self._is_within(focused, self._right_logs)
        ):
            return False
        self._right_logs.action_open_filter()
        return True

    def cycle_focused_log_source(self) -> bool:
        if (
            self.app.focused is None
            or self._right_logs is None
            or not self._is_within(self.app.focused, self._right_logs)
        ):
            return False
        choices = [
            row.source
            for row in self._vm.job_run_logs.sources
            if self._vm.job_run_logs.source_selectable(row.source)
        ]
        if len(choices) < 2:
            return False
        current = self._vm.job_run_logs.selected_source
        index = choices.index(current) if current in choices else -1
        self._select_log_source(choices[(index + 1) % len(choices)])
        return True

    def toggle_focused_log_follow(self) -> bool:
        if (
            self.app.focused is None
            or self._right_logs is None
            or not self._is_within(self.app.focused, self._right_logs)
        ):
            return False
        return self._toggle_log_follow()

    def _toggle_log_follow(self) -> bool:
        logs = self._vm.job_run_logs
        if not logs.can_follow:
            return False
        if logs.following:
            logs.stop_follow()
            self.workers.cancel_group(self, "emr-logs")
        else:
            logs.stop_follow()
            self._run_lifecycle_worker(logs.follow, group="emr-logs")
        return True

    def _select_log_source(self, source: LogSource) -> None:
        self._vm.job_run_logs.select_source(source)
        self._run_lifecycle_worker(self._vm.job_run_logs.load, group="emr-logs")

    def on_job_run_logs_pane_source_selected(self, event: JobRunLogsPane.SourceSelected) -> None:
        if self._vm.job_run_logs.source_selectable(event.source):
            self._select_log_source(event.source)

    def on_job_run_logs_pane_cloud_watch_stream_selected(
        self, event: JobRunLogsPane.CloudWatchStreamSelected
    ) -> None:
        self._vm.job_run_logs.select_cloudwatch_stream(event.name)
        self._run_lifecycle_worker(self._vm.job_run_logs.load, group="emr-logs")

    def on_job_run_logs_pane_follow_requested(self, event: JobRunLogsPane.FollowRequested) -> None:
        self._toggle_log_follow()

    def select_adjacent_log_file(self, delta: int) -> bool:
        focused = self.app.focused
        if (
            focused is None
            or self._right_logs is None
            or not self._is_within(focused, self._right_logs)
        ):
            return False
        if delta < 0:
            self._right_logs.action_previous_file()
        else:
            self._right_logs.action_next_file()
        return True

    def _post_clone_success_toast(self, new_id: str) -> None:
        """Reach the canonical ``ToastStackVM`` through the running
        app and post the success toast. The :class:`AwsTuiApp` exposes
        ``_app_ctx``; tests that mount the page under a vanilla
        ``App`` may not — in which case we silently skip."""
        with contextlib.suppress(Exception):
            stack = self.app._app_ctx.root_vm.chrome.toast_stack  # type: ignore[attr-defined]
            notifications.success(
                stack,
                subject="Job",
                message=f"clone submitted ({new_id})",
            )

    def _post_advisory_toast(self, subject: notifications.Subject, message: str) -> None:
        """Surface a Warning-level toast for an unexpected failure
        that doesn't have its own in-pane state. Same defensive
        ``_app_ctx`` access pattern as :meth:`_post_clone_success_toast`
        — tests that mount the page under a vanilla ``App`` see no
        toast (the suppress catches the missing ``_app_ctx``)."""
        with contextlib.suppress(Exception):
            stack = self.app._app_ctx.root_vm.chrome.toast_stack  # type: ignore[attr-defined]
            notifications.advise(stack, subject=subject, message=message)

    def _cycle(self, direction: Literal["left", "right"]) -> None:
        """6-slot Tab cycle: NAV → SOURCE → APPLICATION → RUNS → DETAIL → LOGS.

        Direction:
        - ``"right"``: forward through the order above, then NAV
        - ``"left"``: backward through the order above, then NAV

        Pane widgets in the EMR page DO accept Textual focus (unlike
        the S3 file panes), so the slot ID is derived from
        ``has_focus`` / ``has_focus_within`` rather than from a VM
        flag. The NAV slot lives outside this page — when we're
        about to leave one of our five page-owned targets for NAV, we drop our
        focus and ask the App to focus the NavMenu.
        """
        if (
            self._source_header is None
            or self._picker is None
            or self._left is None
            or self._right_detail is None
            or self._right_logs is None
        ):
            return
        slots = [
            self._source_header,
            self._picker,
            self._left,
            self._right_detail,
            self._right_logs,
        ]
        # Find which slot currently owns focus (or focus-within for
        # rare picker-open / dropdown-open cases). -1 marks "NAV
        # owns focus or nothing is focused yet".
        focused_idx = -1
        for idx, slot in enumerate(slots):
            if slot.has_focus or slot.has_focus_within:
                focused_idx = idx
                break
        if direction == "right":
            next_idx = focused_idx + 1
            if next_idx >= len(slots):
                # Last slot → NAV (wrap by handing focus back to
                # the rail).
                self._close_departed_selector(focused_idx)
                self._focus_nav_menu()
                return
        else:
            # NAV (outside this page) reverses into the last page slot.
            next_idx = len(slots) - 1 if focused_idx < 0 else focused_idx - 1
            if next_idx < 0:
                # First slot → NAV (Shift+Tab wraps backwards).
                self._close_departed_selector(focused_idx)
                self._focus_nav_menu()
                return
        self._close_departed_selector(focused_idx)
        slots[next_idx].focus()
        # Project the new slot through the coordinator so the
        # ``-rail-active`` Screen class set by NavMenu.on_focus
        # clears — without this, the per-theme ``.-rail-active
        # Pane.-focused`` rule keeps the EMR panes' focused
        # border dim instead of accent-highlighted. Sibling to
        # DualPane's _sync_focus projection.
        if self._focus_coordinator is not None:
            slot_to_project = (
                FocusSlot.EMR_SOURCE,
                FocusSlot.EMR_APPLICATION,
                FocusSlot.EMR_RUNS,
                FocusSlot.EMR_DETAIL,
                FocusSlot.EMR_LOGS,
            )[next_idx]
            self._focus_coordinator.project_focused_slot(slot_to_project)

    def _close_departed_selector(self, focused_idx: int) -> None:
        if focused_idx == 0 and self._source_header is not None:
            self._source_header.picker.close(refocus=False)
        elif focused_idx == 1 and self._picker is not None:
            self._picker.close(refocus=False)

    def _focus_targets(self) -> tuple[tuple[FocusSlot, Widget], ...]:
        targets: list[tuple[FocusSlot, Widget]] = []
        for slot, widget in (
            (FocusSlot.EMR_SOURCE, self._source_header),
            (FocusSlot.EMR_APPLICATION, self._picker),
            (FocusSlot.EMR_RUNS, self._left),
            (FocusSlot.EMR_DETAIL, self._right_detail),
            (FocusSlot.EMR_LOGS, self._right_logs),
        ):
            if widget is not None:
                targets.append((slot, widget))
        return tuple(targets)

    def _project_focus_slot(self, slot: FocusSlot) -> None:
        target = dict(self._focus_targets()).get(slot)
        if target is None:
            return
        # ``App.set_focus`` writes into ``App.screen`` — the TOP screen —
        # without checking that ``target`` belongs to it. A deferred
        # projection that lands after a modal push would therefore park a
        # base-screen widget in the modal's ``focused`` and the modal could
        # never be escaped. See ``ui/widgets/_focus_guard``.
        if not is_on_active_screen(self):
            return
        if self._focus_coordinator is not None:
            self._focus_coordinator.project_focused_slot(slot)
        # A slot whose target already contains the focus is satisfied. Focusing
        # the target anyway would blur an open descendant -- and a picker's
        # overlay reads its own blur as a dismissal, so the projection would
        # close the picker. See ``ui/widgets/_focus_guard`` and #235.
        #
        # ``self.screen.focused``, NOT ``self.app.focused``: the latter returns
        # None when the focused widget is ``loading``
        # (textual/app.py:1299-1302), and a None here opens the guard and fires
        # the very ``set_focus`` this branch exists to suppress.
        # ``is_on_active_screen`` above has already established that this page's
        # screen is the active one, so the two agree except for that
        # short-circuit.
        if focus_rests_within(target, self.screen.focused):
            return
        self.app.set_focus(target)

    def project_focus_slot(self, slot: FocusSlot) -> None:
        """Project an app-coordinated focus slot onto this page."""
        self._project_focus_slot(slot)

    def _sync_focused_widget(self, focused: Widget) -> None:
        if self._focus_coordinator is None:
            return
        for slot, target in self._focus_targets():
            if focus_rests_within(target, focused):
                self._focus_coordinator.project_focused_slot(slot)
                return

    def _focus_nav_menu(self) -> None:
        """Hand focus back to the App-level NavMenu. The App
        provides ``_focus_active_nav_list`` which lands focus on
        the NavMenu rail widget directly — post-PR-#94 there is
        no internal OptionList; the rail itself is the focusable
        widget. The helper name is kept for back-compat with the
        App and EMR-page call sites."""
        from aws_tui.ui.widgets.nav_menu import NavMenu

        with contextlib.suppress(Exception):
            nav = self.app.query_one("#nav-menu", NavMenu)
            self.app._focus_active_nav_list(nav)  # type: ignore[attr-defined]

    def _contains_focus(self, focused: Widget) -> bool:
        return focus_rests_within(self, focused)

    @staticmethod
    def _is_within(focused: Widget, parent: Widget) -> bool:
        return focus_rests_within(parent, focused)

    # ── Message routing ─────────────────────────────────────────────────────

    def on_job_runs_pane_run_selected(self, event: JobRunsPane.RunSelected) -> None:
        self._run_lifecycle_worker(
            partial(self._vm.select_job_run, event.run_id), group="emr-select-run"
        )

    def on_job_runs_pane_refresh_requested(self, _event: JobRunsPane.RefreshRequested) -> None:
        # Use the same ``emr-poll-runs`` group as ``_tick_runs`` and the
        # clone-success refresh in ``_settle_clone`` so a
        # manual ``r`` press while the periodic poller is mid-flight
        # supersedes the older worker rather than racing it. Both end up
        # calling ``job_runs.refresh()``,
        # which mutates the same VM state and fires the same ``runs``
        # PropertyChangedMessage — two concurrent calls produced a
        # double UI redraw and an extra ``list_job_runs`` round-trip
        # per overlap.
        self._run_lifecycle_worker(partial(self._vm.refresh_focused, "runs"), group="emr-poll-runs")

    def on_job_run_detail_pane_refresh_requested(
        self, _event: JobRunDetailPane.RefreshRequested
    ) -> None:
        """User pressed r while the detail pane owns focus."""
        self._run_lifecycle_worker(
            partial(self._vm.refresh_focused, "detail"), group="emr-poll-detail"
        )

    def on_job_runs_pane_load_more_requested(self, _event: JobRunsPane.LoadMoreRequested) -> None:
        """User asked for the next page of runs (PgDn or click on
        the bottom sentinel). The latest request supersedes an in-flight
        request in the same worker group."""
        self._run_lifecycle_worker(self._vm.load_more_job_runs, group="emr-load-more")

    def on_job_run_logs_pane_load_requested(self, _event: JobRunLogsPane.LoadRequested) -> None:
        """User pressed Enter to load logs."""
        self._vm.job_run_logs.stop_follow()
        self._run_lifecycle_worker(self._vm.job_run_logs.load, group="emr-logs")

    def on_job_run_logs_pane_refresh_requested(
        self, _event: JobRunLogsPane.RefreshRequested
    ) -> None:
        """User pressed r to refresh/reload logs."""
        self._vm.job_run_logs.stop_follow()
        self._run_lifecycle_worker(
            partial(self._vm.job_run_logs.load, use_cache=False), group="emr-logs"
        )

    def on_job_run_logs_pane_log_file_selected(self, event: JobRunLogsPane.LogFileSelected) -> None:
        """User selected a different log file from the chip strip."""
        self._vm.job_run_logs.select_log_file_key(event.key)
        self._run_lifecycle_worker(self._vm.job_run_logs.load, group="emr-logs")

    def on_job_run_logs_pane_open_filter_requested(
        self, _event: JobRunLogsPane.OpenFilterRequested
    ) -> None:
        """User pressed f to open the filter modal."""
        self._run_lifecycle_worker(self._edit_log_filter, group="emr-log-filter")

    async def _edit_log_filter(self) -> None:
        from aws_tui.ui.widgets.emr_serverless.log_filter_modal import LogFilterModal

        logs = self._vm.job_run_logs
        generation = logs._generation
        current_filter = logs.filter
        modal = LogFilterModal(current_filter)
        try:
            new_filter = await self.app.push_screen_wait(modal)
            if not self.is_attached or not logs._current(generation):
                return
            if new_filter is not None and new_filter != current_filter:
                self._vm.job_run_logs.set_filter(new_filter)
                if self._vm.job_run_logs.selected_source is not LogSource.CLOUDWATCH:
                    self._run_lifecycle_worker(self._vm.job_run_logs.load, group="emr-logs")
        except Exception as exc:
            # Modal raised mid-flight (rare — usually a test-harness
            # teardown race). Surface an advisory toast so the user
            # learns the filter didn't apply.
            self._post_advisory_toast("Settings", f"filter aborted ({exc})")
        finally:
            if modal.is_attached and modal.is_active:
                modal.action_cancel()

    def on_job_run_logs_pane_reset_filter_requested(
        self, _event: JobRunLogsPane.ResetFilterRequested
    ) -> None:
        """User pressed Shift+F to reset the log filter to the
        default keyword set without going through the modal."""
        from aws_tui.domain.emr_logs import DEFAULT_LOG_FILTER

        if self._vm.job_run_logs.filter == DEFAULT_LOG_FILTER:
            return
        self._vm.job_run_logs.set_filter(DEFAULT_LOG_FILTER)
        if self._vm.job_run_logs.selected_source is not LogSource.CLOUDWATCH:
            self._run_lifecycle_worker(self._vm.job_run_logs.load, group="emr-logs")


__all__ = ["EmrServerlessPage"]
