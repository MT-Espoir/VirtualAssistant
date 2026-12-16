"""Proactive speech and reminder delivery helpers extracted from src/app.py."""

import threading

from utils.attention import Intervention


def submit_proactive_speech(
    dispatcher, synth, bus, text, emotion, kind,
    on_delivered=None, on_drop=None, *, blocked_fn, say_fn,
):
    """Submit a proactive utterance through AttentionDispatcher; drop cleanly if gated."""
    cancelled = threading.Event()
    finished = threading.Event()
    done_lock = threading.Lock()

    def finish_once(cb, *args):
        with done_lock:
            if finished.is_set():
                return
            finished.set()
        if cb is not None:
            cb(*args)

    def present(resolved=None):
        if cancelled.is_set() or blocked_fn(dispatcher):
            finish_once(on_drop, "dnd")
            return
        if resolved is None:
            resolved = text() if callable(text) else text
        if cancelled.is_set() or blocked_fn(dispatcher):
            finish_once(on_drop, "dnd")
            return
        say_fn(synth, bus, resolved, emotion, proactive=True)
        bus.emit(state="idle", proactive=True)
        finish_once(on_delivered)

    def cancel():
        cancelled.set()
        if synth is not None:
            synth.stop()

    accepted = bool(dispatcher.submit(Intervention(
        kind=kind, present=present, cancel=cancel,
        prepare=(text if callable(text) else None),
        valid_if=lambda: not cancelled.is_set() and not blocked_fn(dispatcher),
        on_drop=lambda reason="dnd": finish_once(on_drop, reason),
    )))
    if not accepted:
        finish_once(on_drop, "dnd")
    return accepted


def start_with_greeting(
    dispatcher, synth, bus, on_complete, welcome_dialogue=None,
    *, timeout_s, fallback_text, blocked_fn, say_fn, logger,
):
    """Wait for primary voice readiness, greet via AttentionDispatcher, then unlock input."""
    completed = threading.Event()
    cancelled = threading.Event()
    complete_lock = threading.Lock()

    def complete_once():
        with complete_lock:
            if completed.is_set():
                return
            completed.set()
        on_complete()

    def present():
        try:
            if synth is None:
                logger.warning("Bỏ lời chào khởi động: TTS không khả dụng.")
                return
            waiter = getattr(synth, "wait_until_voice_ready", None)
            if waiter is not None and not waiter(timeout_s):
                logger.warning("Bỏ lời chào khởi động: giọng chính nạp lỗi hoặc chưa sẵn sàng trong %.0fs.", timeout_s)
                return
            if cancelled.is_set():
                return
            text = welcome_dialogue.generate("startup") if welcome_dialogue is not None else fallback_text
            if cancelled.is_set() or blocked_fn(dispatcher):
                return
            say_fn(synth, bus, text, "happy", proactive=True)
            bus.emit(state="idle", proactive=True)
        finally:
            complete_once()

    def cancel():
        cancelled.set()
        if synth is not None:
            synth.stop()

    accepted = dispatcher.submit(Intervention(
        kind="startup_greeting", scope="global", present=present,
        cancel=cancel, on_drop=complete_once,
    ))
    if not accepted:
        complete_once()
    return accepted


def fire_core_reminder(
    dispatcher, synth, bus, scheduler_service, reminder, item,
    closing_event=None, schedule_hud=None, reminder_engine=None, agent=None,
    *, blocked_fn, frame_fn, submit_fn, stale_fn,
):
    """Deliver a ReminderEngine reminder via InterventionGate; defer or mark MISSED if DND."""
    scheduler_service.target_resolver.remember(item_id=item.id, reminder_id=reminder.id)
    if schedule_hud is not None:
        schedule_hud.refresh_if_open()
    if closing_event is not None and closing_event.is_set():
        return False
    if blocked_fn(dispatcher):
        return False
    print(f"\n🔔 Nhắc: {item.title}")
    if reminder_engine is None:
        return bool(submit_fn(dispatcher, synth, bus, frame_fn(item.title), "happy", "scheduled_reminder"))

    def _on_drop(_reason="dnd"):
        if reminder_engine.defer_due_to_dnd(reminder.id) == "missed_dnd":
            stale_fn(agent, bus, item.title)

    submit_fn(
        dispatcher, synth, bus, frame_fn(item.title), "happy", "scheduled_reminder",
        on_delivered=lambda: reminder_engine.mark_fired(reminder.id),
        on_drop=_on_drop,
    )
    return "deferred_async"


def handle_missed_core_reminders(
    dispatcher, synth, bus, scheduler_service, summary_text,
    missed_reminders=None, closing_event=None, schedule_hud=None, *, submit_fn,
):
    """Emit missed-reminder summary to bus and voice."""
    if missed_reminders:
        last_rem = missed_reminders[-1]
        scheduler_service.target_resolver.remember(item_id=last_rem.item_id, reminder_id=last_rem.id)
    if schedule_hud is not None:
        schedule_hud.refresh_if_open()
    if closing_event is not None and closing_event.is_set():
        return
    bus.emit(text=summary_text, proactive=True)
    submit_fn(dispatcher, synth, bus, summary_text, "neutral", "missed_reminders_summary")
