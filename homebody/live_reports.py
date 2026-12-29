"""Reports the host asks Reachy to give once: a finished background job or a project milestone.

A milestone is one fixed sentence in the owner's language. A finished job opens a short conversation
when Reachy is awake with GPT-Live; in Standby it is only spoken, so nothing moves or listens by itself.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime

from .initiative import _inside_quiet_hours

_OPEN_WINDOW_SECONDS = 15.0
_NOTICES = {
    "nl": {
        "approval": "Het projectwerk wacht op jouw toestemming. Je vindt de vraag in Hermes.",
        "ready": "Het projectwerk is klaar om te testen. De controles zijn geslaagd.",
        "unverified": "Het projectwerk is gestopt, maar de controles zijn niet geslaagd. Het is nog niet klaar.",
        "failed": "Het projectwerk is mislukt. Er is niets als klaar gemeld.",
    },
    "en": {
        "approval": "The project work is waiting for your approval. You can find the question in Hermes.",
        "ready": "The project work is ready to test. Its checks passed.",
        "unverified": "The project work stopped, but its checks did not pass. It is not ready yet.",
        "failed": "The project work failed. Nothing was reported as ready.",
    },
}
_FINISHED = {"nl": "Ik heb het voor je uitgezocht. ", "en": "I finished looking that up for you. "}


class LiveReportsMixin:
    def _init_live_reports_state(self) -> None:
        self._report_lock = threading.Lock()
        self._reported: dict[str, None] = {}
        self._pending_report = ("", 0.0)

    def _report_refusal(self) -> str:
        config = self.config_loader()
        with self._kids_lock:
            if self._kids_active or self._kids_locked:
                return "Reports wait until Kids Mode ends"
        if self._privacy_requested.is_set() or self._effective_power_mode() in {"meeting", "sleep"}:
            return "Reports wait until Reachy is available"
        if config.initiative_quiet_hours_enabled and _inside_quiet_hours(
            datetime.now(), config.initiative_quiet_hours_start, config.initiative_quiet_hours_end
        ):
            return "Reports wait until quiet hours end"
        if self._voice_activity_lock.locked():
            return "Reports wait until this conversation ends"
        return ""

    def give_report(self, item_id: str, *, text: str = "", notice: str = "") -> str:
        """``done`` when spoken or already given, ``opening`` when a conversation will collect it."""
        generation = self._conversation_stop_generation
        memory_epoch = self._recent_conversation.epoch()
        with self._report_lock:
            if item_id in self._reported:
                return "done"
        refusal = self._report_refusal()
        if refusal:
            raise RuntimeError(refusal)
        config = self.config_loader()
        language = "nl" if str(config.language).lower().startswith("nl") else "en"
        live = config.conversation_mode == "live" and self._capability_profile == "conversation"
        if text and live and self._effective_power_mode() == "awake":
            with self._report_lock:
                self._request_automatic_wake(generation, threading.Event(), report=True)
                self._pending_report = (item_id, time.monotonic() + _OPEN_WINDOW_SECONDS)
            return "opening"
        if generation != self._conversation_stop_generation or self._report_refusal():
            raise RuntimeError("Report cancelled")
        spoken = _FINISHED[language] + text if text else _NOTICES[language][notice]
        self.queue_announcement(spoken, behavior="voice_only", repeat=1, pause_seconds=0.0)
        with self._report_lock:
            self._reported[item_id] = None
            while len(self._reported) > 64:
                del self._reported[next(iter(self._reported))]
        if text and config.live_memory_enabled:
            self._recent_conversation.store([("assistant", spoken)], visual=False, epoch=memory_epoch)
        return "done"

    def _take_job_report(self) -> str:
        with self._report_lock:
            (item_id, deadline), self._pending_report = self._pending_report, ("", 0.0)
            if not item_id or time.monotonic() > deadline:
                return ""
            return item_id  # the host counts it only when that conversation collects the text
