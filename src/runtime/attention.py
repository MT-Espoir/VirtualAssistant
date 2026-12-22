"""Two-stage attention dispatcher with priority ready queue and check-at-use."""

import heapq
import inspect
import queue
import threading
import time
from typing import Any, Callable, Optional

from utils.attention import Intervention, policy_for_kind
from utils.logger import get_logger

logger = get_logger(__name__)
MAX_PREPARE_QUEUE = 32
MAX_READY_QUEUE = 64
_NO_PREPARED = object()
_SENTINEL = object()


def _call_drop(cb: Optional[Callable[..., Any]], reason: str) -> None:
    if cb is None:
        return
    try:
        p_kinds = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        takes_arg = any(p.kind in p_kinds for p in inspect.signature(cb).parameters.values())
        cb(reason) if takes_arg else cb()
    except Exception:
        logger.debug("Attention on_drop error", exc_info=True)

def _is_valid(item: Intervention) -> bool:
    try:
        return True if item.valid_if is None else bool(item.valid_if())
    except Exception:
        return False

def _drain_q_nowait(q: queue.Queue) -> list:
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            return items

class AttentionDispatcher:
    """2-stage dispatcher: fast 0-LLM bypass -> ready_priority_queue -> present."""
    def __init__(self, gate, audio=None, poll_seconds: float = 0.05, situation=None):
        self.gate, self.audio, self.poll_seconds, self.situation = gate, audio, max(0.01, float(poll_seconds)), situation
        self._prepare_q = queue.Queue(maxsize=MAX_PREPARE_QUEUE)
        self._lock = threading.Lock()
        self._ready_cond = threading.Condition(self._lock)
        self._ready_heap, self._seq = [], 0
        self._stop = threading.Event()
        self._prepare_thread = self._present_thread = self._active = None
        self._active_cancelled = False
        gate.subscribe(self._on_gate_changed)

    def start(self) -> bool:
        with self._lock:
            if self._present_thread is not None:
                return False
            self._prepare_thread = threading.Thread(target=self._prepare_loop, name="attention-prepare", daemon=True)
            self._present_thread = threading.Thread(target=self._present_loop, name="attention-present", daemon=True)
            self._prepare_thread.start()
            self._present_thread.start()
            return True

    def _block_reason(self, item: Intervention, snapshot=None) -> Optional[str]:
        if item.ttl_s > 0.0 and (time.monotonic() - item.created_at) > item.ttl_s:
            return "stale"
        policy = policy_for_kind(item.kind)
        reasons = self.gate.reasons(item.scope or policy.default_scope, snapshot=snapshot)
        if reasons:
            return str(reasons[0])
        if policy.channel == "voice" and self.audio is not None and self.audio.is_listening:
            return "listening"
        return None

    def _push_ready(self, item: Intervention, prepared: Any) -> Optional[str]:
        urgency = policy_for_kind(item.kind).urgency
        with self._ready_cond:
            if self._stop.is_set():
                return "stopped"
            if len(self._ready_heap) >= MAX_READY_QUEUE:
                return "queue_full"
            self._seq += 1
            heapq.heappush(self._ready_heap, (urgency, item.created_at, self._seq, item, prepared))
            self._ready_cond.notify_all()
            return None

    def _enqueue_prepare(self, intervention: Intervention) -> Optional[str]:
        with self._lock:
            if self._stop.is_set():
                return "stopped"
            try:
                self._prepare_q.put_nowait(intervention)
                return None
            except queue.Full:
                return "queue_full"

    def _emit_drop(self, item: Intervention, reason: str) -> None:
        if self.situation is not None:
            self.situation.record_drop(reason)
        _call_drop(item.on_drop, reason)

    def submit(self, intervention: Intervention) -> bool:
        reason = "stopped" if self._stop.is_set() else self._block_reason(intervention)
        if reason is not None or not _is_valid(intervention):
            self._emit_drop(intervention, reason or "stale")
            return False
        err = self._push_ready(intervention, _NO_PREPARED) if intervention.prepare is None else self._enqueue_prepare(intervention)
        if err is not None:
            self._emit_drop(intervention, err)
            return False
        return True

    def _put_sentinel(self) -> None:
        try:
            self._prepare_q.put_nowait(_SENTINEL)
        except queue.Full:
            pass

    def stop(self, timeout: float = 1.5) -> None:
        deadline, dropped = time.monotonic() + max(0.0, float(timeout)), []
        with self._lock:
            self._stop.set()
            active, prep_t, pres_t = self._active, self._prepare_thread, self._present_thread
            dropped.extend((it, "stopped") for it in _drain_q_nowait(self._prepare_q) if it is not _SENTINEL)
            self._put_sentinel()
            while self._ready_heap:
                dropped.append((heapq.heappop(self._ready_heap)[3], "stopped"))
            self._ready_cond.notify_all()
        if active is not None:
            self._cancel(active)
        for it, reason in dropped:
            self._emit_drop(it, reason)
        for t in (prep_t, pres_t):
            if t is not None and t is not threading.current_thread():
                t.join(timeout=max(0.0, deadline - time.monotonic()))

    def _filter_prepare_locked(self, snapshot) -> list:
        dropped = []
        for it in _drain_q_nowait(self._prepare_q):
            if it is _SENTINEL:
                self._put_sentinel()
                continue
            reason = self._block_reason(it, snapshot=snapshot)
            if reason is not None:
                dropped.append((it, reason))
                continue
            try:
                self._prepare_q.put_nowait(it)
            except queue.Full:
                dropped.append((it, "queue_full"))
        return dropped

    def _filter_ready_locked(self, snapshot) -> list:
        dropped, kept = [], []
        for entry in self._ready_heap:
            reason = self._block_reason(entry[3], snapshot=snapshot)
            dropped.append((entry[3], reason)) if reason is not None else kept.append(entry)
        if len(kept) != len(self._ready_heap):
            self._ready_heap = kept
            heapq.heapify(self._ready_heap)
        return dropped

    def _on_gate_changed(self, snapshot) -> None:
        if self.situation is not None:
            self.situation.sync_gate(snapshot)
        with self._lock:
            if self._stop.is_set():
                return
            active = self._active
            dropped = self._filter_prepare_locked(snapshot) + self._filter_ready_locked(snapshot)
        if active is not None and self._block_reason(active, snapshot=snapshot) is not None:
            self._cancel(active)
        for it, reason in dropped:
            self._emit_drop(it, reason)

    def _cancel(self, intervention: Intervention) -> None:
        with self._lock:
            if self._active is intervention:
                if self._active_cancelled:
                    return
                self._active_cancelled = True
        if intervention.cancel is not None:
            try:
                intervention.cancel()
            except Exception:
                logger.debug("Failed to cancel %s", intervention.kind, exc_info=True)

    def _prepare_loop(self) -> None:
        while not self._stop.is_set():
            item = self._prepare_q.get()
            if item is _SENTINEL:
                return
            self._run_prepare_item(item)

    def _run_prepare_item(self, item: Intervention) -> None:
        reason = "stopped" if self._stop.is_set() else self._block_reason(item)
        if reason is not None or not _is_valid(item):
            self._emit_drop(item, reason or "stale")
            return
        try:
            prepared = item.prepare()
        except Exception:
            logger.warning("Attention prepare '%s' failed", item.kind, exc_info=True)
            self._emit_drop(item, "error")
            return
        reason = "stopped" if self._stop.is_set() else self._block_reason(item)
        err = reason or ("stale" if not _is_valid(item) else self._push_ready(item, prepared))
        if err is not None:
            self._emit_drop(item, err)

    def _pop_next_ready(self):
        with self._ready_cond:
            while not self._ready_heap and not self._stop.is_set():
                self._ready_cond.wait()
            if self._stop.is_set() or not self._ready_heap:
                return None, _NO_PREPARED
            _, _, _, item, prepared = heapq.heappop(self._ready_heap)
            return item, prepared

    def _present_loop(self) -> None:
        while not self._stop.is_set():
            item, prepared = self._pop_next_ready()
            if item is None:
                return
            self._run_present_item(item, prepared)

    def _run_present_item(self, item: Intervention, prepared: Any) -> None:
        reason = self._block_reason(item)
        if reason is not None or not _is_valid(item):
            self._emit_drop(item, reason or "stale")
            return
        with self._lock:
            self._active, self._active_cancelled = item, False
        try:
            item.present() if prepared is _NO_PREPARED else item.present(prepared)
            deadline = time.monotonic() + max(0.0, item.active_seconds)
            while not self._stop.is_set() and time.monotonic() < deadline:
                if self._block_reason(item) is not None or not _is_valid(item):
                    self._cancel(item)
                    return
                self._stop.wait(min(self.poll_seconds, max(0.0, deadline - time.monotonic())))
        except Exception:
            logger.warning("Attention present '%s' failed", item.kind, exc_info=True)
        finally:
            with self._lock:
                if self._active is item:
                    self._active, self._active_cancelled = None, False
