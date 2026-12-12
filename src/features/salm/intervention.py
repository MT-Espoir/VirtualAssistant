"""Cổng an toàn cho output chủ động (GateSnapshot & InterventionGate)."""

import threading
import time
from dataclasses import dataclass, replace
from typing import Optional

from features.salm.models import ActivityKind, Confidence, DisplayState, Presence
from utils.attention import Intervention
from utils.logger import get_logger

logger = get_logger(__name__)

MEETING_DND_EXIT_GRACE = 10.0
POST_DND_GRACE = 30.0


@dataclass(frozen=True)
class GateSnapshot:
    salm_enabled: bool = True
    work_mode: bool = False
    meeting_open: bool = False
    meeting_signal: Optional[bool] = None
    assistant_busy: bool = False
    listening: bool = False
    presence: Presence = Presence.UNKNOWN
    display: DisplayState = DisplayState.UNKNOWN
    activity: ActivityKind = ActivityKind.NONE
    confidence: Confidence = Confidence.LOW
    session_locked: bool = False
    foreground_fullscreen: bool = False
    post_dnd_until: float = 0.0
    user_care_dnd: bool = False


class InterventionGate:
    def __init__(self, salm_enabled=True, meeting_exit_grace=MEETING_DND_EXIT_GRACE,
                 post_dnd_grace=POST_DND_GRACE):
        self.meeting_exit_grace = float(meeting_exit_grace)
        self.post_dnd_grace = float(post_dnd_grace)
        self._snapshot = GateSnapshot(salm_enabled=bool(salm_enabled))
        self._meeting_false_since = None
        self._lock = threading.RLock()
        self._listeners = []

    def subscribe(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def snapshot(self):
        with self._lock:
            return self._snapshot

    def _commit(self, **changes):
        with self._lock:
            updated = replace(self._snapshot, **changes)
            if updated == self._snapshot:
                return updated
            self._snapshot = updated
            listeners = tuple(self._listeners)
        for callback in listeners:
            try:
                callback(updated)
            except Exception:
                logger.debug("InterventionGate listener lỗi", exc_info=True)
        return updated

    def set_salm_enabled(self, enabled):
        return self._commit(salm_enabled=bool(enabled))

    def set_work_mode(self, enabled):
        return self._commit(work_mode=bool(enabled))

    def set_assistant_state(self, state):
        return self._commit(assistant_busy=state in ("thinking", "speaking"))

    def set_listening(self, listening):
        return self._commit(listening=bool(listening))

    def set_user_care_dnd(self, enabled):
        """Chỉ chặn Break Care; các producer global/direct reply vẫn hoạt động."""
        return self._commit(user_care_dnd=bool(enabled))

    def update_activity(self, snapshot, state, now=None):
        now = time.monotonic() if now is None else float(now)
        meeting = snapshot.meeting_open
        current = self.snapshot()
        meeting_open = current.meeting_open
        post_until = current.post_dnd_until

        if meeting is True:
            meeting_open = True
            self._meeting_false_since = None
            post_until = 0.0
        elif meeting is False:
            if meeting_open:
                if self._meeting_false_since is None:
                    self._meeting_false_since = now
                elif now - self._meeting_false_since >= self.meeting_exit_grace:
                    meeting_open = False
                    self._meeting_false_since = None
                    post_until = now + self.post_dnd_grace
            else:
                self._meeting_false_since = None
        # UNKNOWN không được tự tắt một DND đang active do bridge vừa rớt.

        return self._commit(
            meeting_open=meeting_open,
            meeting_signal=meeting,
            presence=state.presence,
            display=state.display,
            activity=state.activity,
            confidence=state.confidence,
            session_locked=snapshot.session_locked is True,
            foreground_fullscreen=bool(snapshot.foreground_fullscreen),
            post_dnd_until=post_until,
        )

    def reasons(self, scope="global", now=None, snapshot=None):
        now = time.monotonic() if now is None else float(now)
        value = snapshot or self.snapshot()
        reasons = []
        if value.work_mode:
            reasons.append("work_mode")
        if value.meeting_open:
            reasons.append("meeting_open")
        if value.assistant_busy:
            reasons.append("assistant_busy")
        if value.listening:
            reasons.append("listening")

        if scope == "break_care":
            if not value.salm_enabled:
                reasons.append("salm_disabled")
            if value.presence == Presence.AWAY:
                reasons.append("away")
            elif value.presence == Presence.SUSPENDED:
                reasons.append("suspended")
            elif value.presence == Presence.UNKNOWN:
                reasons.append("presence_unknown")
            if value.session_locked:
                reasons.append("locked")
            if value.display == DisplayState.OFF:
                reasons.append("display_off")
            elif value.display == DisplayState.UNKNOWN:
                reasons.append("display_unknown")
            if value.foreground_fullscreen:
                reasons.append("foreground_fullscreen")
            if value.activity == ActivityKind.PASSIVE_VIEWING:
                reasons.append("passive_viewing")
            if now < value.post_dnd_until:
                reasons.append("post_dnd_grace")
            if value.user_care_dnd:
                reasons.append("user_care_dnd")
        return tuple(reasons)


__all__ = ["GateSnapshot", "Intervention", "InterventionGate", "MEETING_DND_EXIT_GRACE", "POST_DND_GRACE"]
