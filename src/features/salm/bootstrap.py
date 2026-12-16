"""Composition-root helpers for SALM welcome dialogue and background runtime."""

from features.salm import SalmRuntime
from features.salm.storage import SalmStorage
from features.salm.welcome import WelcomeDialogue


def build_welcome_dialogue(cfg, *, llm, profile, persona):
    """Build WelcomeDialogue bound to gateway, profile address form, and persona."""
    return WelcomeDialogue(
        llm if cfg.SALM_LIFECYCLE_GREETING_LLM_ENABLED else None,
        timeout_seconds=cfg.SALM_WELCOME_LLM_TIMEOUT_SECONDS,
        address_form_provider=profile.get_address_form,
        persona_context_provider=(persona.render if persona is not None else None),
        proactive_text_provider=(persona.proactive_text if persona is not None else None),
    )


def build_salm_runtime(
    cfg, *, llm, database, profile, persona, browser, bus, voice_turn, synth,
    say_fn, intervention_gate, proactive_dispatcher, return_coordinator, emit_debug, logger,
):
    """Initialize and start SalmRuntime when SALM_ENABLED is true."""
    if not cfg.SALM_ENABLED:
        return None
    try:
        def on_return(event):
            return_coordinator.on_desktop_return(event)

        def on_salm_prompt(action, item_obj, text):
            token = item_obj.candidate_id
            if action == "cancel":
                voice_turn.cancel(token, (lambda: synth.stop()) if synth is not None else None)
                bus.emit(state="idle", proactive=True)
                return True
            if synth is None:
                return False

            def speak():
                say_fn(synth, bus, text, "happy", proactive=True)
                bus.emit(state="idle", proactive=True)

            return voice_turn.present(token, speak)

        salm_storage = SalmStorage(
            cfg.SALM_DATA_DIR, ttl_days=14, daily_ttl_days=90, database=database, recording=False,
        )
        salm = SalmRuntime(
            data_dir=cfg.SALM_DATA_DIR,
            storage=salm_storage,
            browser=browser,
            poll_seconds=cfg.SALM_POLL_SECONDS,
            wasapi_fallback=cfg.SALM_WASAPI_MEDIA_FALLBACK,
            ttl_days=14,
            gate=intervention_gate,
            dispatcher=proactive_dispatcher,
            policy_shadow=cfg.SALM_POLICY_SHADOW_ENABLED,
            silent_care=cfg.SALM_SILENT_CARE_ENABLED,
            on_care=bus.emit_care,
            on_return=(on_return if cfg.SALM_WELCOME_BACK_ENABLED else None),
            on_activity=return_coordinator.observe_activity,
            gentle_checkin=cfg.SALM_GENTLE_CHECKIN_ENABLED,
            on_checkin=on_salm_prompt,
            care_llm=llm,
            care_llm_intent=cfg.SALM_CARE_LLM_INTENT_ENABLED,
            care_llm_language=cfg.SALM_CARE_LLM_LANGUAGE_ENABLED,
            care_language_timeout=cfg.SALM_CARE_LLM_TIMEOUT_SECONDS,
            address_form_provider=profile.get_address_form,
            persona_context_provider=(persona.render if persona is not None else None),
            proactive_text_provider=(persona.proactive_text if persona is not None else None),
            user_dnd=cfg.SALM_USER_DND_ENABLED,
            care_style_enabled=cfg.SALM_CARE_STYLE_LEARNING_ENABLED,
            on_care_style=bus.emit_care_style,
            on_debug=emit_debug,
            late_night_enabled=cfg.SALM_LATE_NIGHT_ENABLED,
            late_night_language_enabled=cfg.SALM_LATE_NIGHT_LLM_LANGUAGE_ENABLED,
            late_night_min_active_seconds=cfg.SALM_LATE_NIGHT_MIN_ACTIVE_MINUTES * 60.0,
            on_late_night=on_salm_prompt,
        )
        salm.start()
        return salm
    except Exception as e:
        logger.warning("Không bật được SALM-0A shadow: %s", e)
        return None
