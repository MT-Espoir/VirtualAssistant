"""Bounded non-blocking UI command queue decoupling Tkinter from locks and DB."""

from dataclasses import dataclass
import queue
import threading
import time
from typing import Any, Callable, Mapping, Optional

from utils.logger import get_logger

logger = get_logger(__name__)
_SENTINEL = object()


@dataclass(frozen=True)
class UiCommand:
    """Single UI interaction event dispatched off the Tkinter main thread."""

    kind: str
    payload: Any = None
    panel_key: str = ""


class UiCommandQueue:
    """Bounded command queue with one worker owning locks and storage I/O."""

    def __init__(
        self,
        handlers: Mapping[str, Callable[[Any], Any]],
        *,
        maxsize: int = 64,
        on_error: Optional[Callable[[UiCommand, Exception], Any]] = None,
    ):
        self._handlers = dict(handlers)
        self._q = queue.Queue(maxsize=max(1, int(maxsize)))
        self._on_error = on_error
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None:
                return False
            self._thread = threading.Thread(target=self._run, name="ui-cmd-worker", daemon=True)
            self._thread.start()
            return True

    def submit(self, cmd: UiCommand) -> bool:
        """Enqueue cmd in <1ms without blocking Tkinter; return False if full/stopped."""
        with self._lock:
            if self._stop.is_set():
                return False
            try:
                self._q.put_nowait(cmd)
                return True
            except queue.Full:
                logger.warning("UiCommandQueue full, dropping %s", cmd.kind)
                return False

    def drain_and_stop(self, timeout: float = 1.5) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._stop.set()
            thread = self._thread
            self._put_sentinel_locked()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def _put_sentinel_locked(self) -> None:
        try:
            self._q.put_nowait(_SENTINEL)
            return
        except queue.Full:
            pass
        try:
            self._q.get_nowait()
        except queue.Empty:
            pass
        try:
            self._q.put_nowait(_SENTINEL)
        except queue.Full:
            pass

    def _run(self) -> None:
        while True:
            cmd = self._q.get()
            if cmd is _SENTINEL:
                return
            self._execute(cmd)

    def _execute(self, cmd: UiCommand) -> None:
        handler = self._handlers.get(cmd.kind)
        if handler is None:
            logger.warning("Unknown UI command kind: %s", cmd.kind)
            return
        try:
            handler(cmd.payload)
        except Exception as exc:
            logger.error("UI command '%s' failed: %s", cmd.kind, exc)
            if self._on_error is not None:
                try:
                    self._on_error(cmd, exc)
                except Exception:
                    logger.debug("UiCommandQueue on_error failed", exc_info=True)
