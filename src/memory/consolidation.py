"""Củng cố STM -> LTM: rút điều đáng nhớ từ đoạn hội thoại sắp bị quên.

Tách khỏi short_term.py vì là mối quan tâm KHÁC: short_term lo LƯU vài lượt gần đây,
còn đây lo BIẾN chúng thành trí nhớ dài hạn (prompt trích + phân tích kết quả).
Agent điều phối lượt gọi LLM; file này chỉ có prompt + hàm THUẦN.
"""

import hashlib
import re

from llm.gateway import BackgroundLaneBlocked, Message, call_llm
from memory.projection import project_for_llm
from utils.config import config
from utils.logger import get_logger
from utils.text_norm import norm

logger = get_logger(__name__)


EXTRACT_SYSTEM = (
    "Bạn là bộ trích xuất trí nhớ. Từ đoạn hội thoại dưới đây, rút ra những điều đáng nhớ "
    "về NGƯỜI DÙNG. Mỗi điều MỘT DÒNG, ngắn gọn, khách quan.\n"
    "Phân loại mỗi dòng bằng tiền tố:\n"
    "- '[BEN] ' cho SỰ THẬT BỀN VỮNG, không bao giờ hết hạn (tên, sở thích, thói quen, "
    "nghề nghiệp, mục tiêu dài hạn).\n"
    "- '[SUKIEN <thời điểm ISO>] ' cho SỰ KIỆN có thời điểm rồi sẽ qua (phỏng vấn, cuộc "
    "hẹn, deadline, chuyến đi). Suy thời điểm từ ngày giờ hiện tại đã cho, dạng "
    "'YYYY-MM-DDTHH:MM'; không rõ giờ thì ghi '[SUKIEN]'.\n"
    "Ví dụ:\n"
    "[BEN] Thích uống cà phê sữa buổi sáng\n"
    "[SUKIEN 2026-08-08T14:00] Có buổi phỏng vấn với anh Nam\n"
    "TUYỆT ĐỐI không bịa điều không có trong hội thoại; bỏ qua chuyện vặt nhất thời. "
    "Chỉ rút điều có thể đối chiếu với một câu do chính Người dùng nói; không lấy câu "
    "của Trợ lý làm bằng chứng. "
    "Nếu không có gì đáng nhớ, chỉ trả đúng: NONE."
)

_KIND_RE = re.compile(r"^\[\s*(BEN|SUKIEN)\s*([^\]]*)\]\s*", re.IGNORECASE)


def parse_extracted_facts(text, max_facts=3, max_len=120):
    """Tách văn bản model thành danh sách dict {text, kind, when}. [] nếu 'NONE'/rỗng.

    kind: 'event' nếu model gắn [SUKIEN ...], ngược lại 'durable'. `when` = chuỗi thời
    điểm model đưa (có thể rỗng). Thiếu tiền tố -> coi là bền vững (chiều AN TOÀN: sự thật
    bền vững chỉ thừa thông tin, còn coi nhầm thành sự kiện sẽ làm mất trí nhớ sau vài ngày).
    """
    facts = []
    for line in (text or "").splitlines():
        s = re.sub(r"^\s*[-*•]?\s*\d*[.)]?\s*", "", line).strip()
        if not s or s.upper() == "NONE":
            continue
        kind, when = "durable", None
        m = _KIND_RE.match(s)
        if m:
            if m.group(1).upper() == "SUKIEN":
                kind = "event"
                when = (m.group(2) or "").strip() or None
            s = s[m.end():].strip()
        if not s:
            continue
        facts.append({"text": s[:max_len], "kind": kind, "when": when})
        if len(facts) >= max_facts:
            break
    return facts


_EVIDENCE_STOPWORDS = frozenset({
    "toi", "minh", "em", "anh", "chi", "ban", "la", "co", "mot", "nhung",
    "va", "voi", "cua", "cho", "nay", "do", "thi", "hay", "rat", "dang",
})


def supporting_evidence(transcript, fact_text, max_quote=240):
    """Find the strongest exact user utterance supporting an extracted candidate.

    The extractor may paraphrase, but it may not create durable memory from assistant
    text or an unrelated user sentence. The result contains a bounded quote, confidence
    and a transcript fingerprint suitable for ``memory_evidence.source_id``.
    """
    fact_tokens = {token for token in norm(fact_text or "").split()
                   if len(token) > 1 and token not in _EVIDENCE_STOPWORDS}
    if not fact_tokens:
        return None
    best = None
    for line in (transcript or "").splitlines():
        prefix, separator, raw = line.partition(":")
        if not separator or norm(prefix).strip() != "nguoi dung":
            continue
        quote = raw.strip()
        quote_tokens = {token for token in norm(quote).split()
                        if len(token) > 1 and token not in _EVIDENCE_STOPWORDS}
        overlap = len(fact_tokens & quote_tokens)
        if overlap <= 0:
            continue
        coverage = overlap / max(1, len(fact_tokens))
        score = (overlap, coverage, len(quote_tokens))
        if best is None or score > best[0]:
            best = (score, quote)
    if best is None:
        return None
    overlap, coverage, _ = best[0]
    confidence = min(0.9, 0.5 + 0.08 * overlap + 0.22 * coverage)
    source_id = "stm:" + hashlib.sha256(
        (transcript or "").encode("utf-8")).hexdigest()
    return {"quote": best[1][:max_quote], "confidence": round(confidence, 3),
            "source_id": source_id}


def _call_llm_text(llm, system_prompt, user_prompt):
    msgs = [Message(role="user", text=user_prompt)]
    turn = call_llm(llm, lane="interactive", system=system_prompt, messages=msgs, tools=[])
    return turn.text


def extract_facts_from_transcript(transcript, *, llm, profile, extractor=None):
    try:
        raw = extractor(transcript) if extractor is not None else _call_llm_text(llm, EXTRACT_SYSTEM, transcript)
    except Exception as e:
        logger.warning("Củng cố trí nhớ dài hạn lỗi: %s", e)
        return
    facts = parse_extracted_facts(raw)
    ghi = 0
    for fact in facts:
        evidence = supporting_evidence(transcript, fact["text"])
        if evidence is None:
            logger.info("🛡 bỏ candidate không có câu người dùng làm bằng chứng")
            continue
        meta = {
            "evidence": {"quote": evidence["quote"], "extractor_output": fact},
            "confidence": evidence["confidence"],
            "source_id": evidence["source_id"],
        }
        if fact.get("kind") == "event":
            profile.add_event(fact["text"], when=fact.get("when"), **meta)
            ghi += 1
        elif config.LTM_AUTO_FACTS:
            profile.add_auto_fact(fact["text"], **meta)
            ghi += 1
    if ghi:
        logger.info("🧠 củng cố %d điều vào trí nhớ dài hạn", ghi)
    if facts and ghi < len(facts):
        logger.info("🛡 bỏ %d sự thật tự suy (LTM_AUTO_FACTS tắt)", len(facts) - ghi)


def tune_persona_from_transcript(
    transcript, *, llm, persona, mood, persona_tuner=None,
    parse_nudges_fn=None, persona_tune_system="",
):
    traits = persona.data.get("traits", {})
    try:
        if persona_tuner is not None:
            raw = persona_tuner(transcript, traits)
        else:
            tstr = ", ".join(f"{k}={v:.2f}" for k, v in traits.items())
            raw = _call_llm_text(llm, persona_tune_system, f"Núm hiện tại: {tstr}\n\nHội thoại:\n{transcript}")
    except Exception as e:
        logger.warning("Tinh chỉnh nhân cách lỗi: %s", e)
        return
    nudges = parse_nudges_fn(raw) if parse_nudges_fn is not None else {}
    for trait, delta in nudges.items():
        persona.adjust(trait, delta)
    if nudges and mood is not None:
        mood.set_baseline(persona.baseline_valence(), persona.baseline_arousal())
    if nudges:
        logger.info("🎭 tinh chỉnh %d núm tính cách", len(nudges))


def consolidate_turns(
    turns, *, llm, profile, persona, mood, auto_extract, auto_tune,
    extractor=None, persona_tuner=None, parse_nudges_fn=None,
    persona_tune_system="", tainted=False,
):
    """Extract facts and/or tune persona from evicted STM turns; skips if tainted."""
    if not turns:
        return
    if tainted or any(getattr(m, "tainted", False) for m in turns):
        logger.info("🛡 bỏ củng cố trí nhớ: ngữ cảnh có nội dung ngoài")
        return
    transcript = "\n".join(
        f"{'Người dùng' if m.role == 'user' else 'Trợ lý'}: {m.text}"
        for m in turns if m.text
    )
    if not transcript.strip():
        return
    if auto_extract and profile is not None:
        extract_facts_from_transcript(transcript, llm=llm, profile=profile, extractor=extractor)
    if auto_tune and persona is not None:
        tune_persona_from_transcript(
            transcript, llm=llm, persona=persona, mood=mood,
            persona_tuner=persona_tuner, parse_nudges_fn=parse_nudges_fn,
            persona_tune_system=persona_tune_system,
        )


def _persist_idle_facts(raw: str, transcript: str, database) -> int:
    facts = parse_extracted_facts(raw)
    written = 0
    for fact in facts:
        evidence = supporting_evidence(transcript, fact["text"])
        if evidence is None:
            continue
        meta = {
            "evidence": {"quote": evidence["quote"], "extractor_output": fact},
            "confidence": evidence["confidence"],
            "source_id": evidence["source_id"],
        }
        if fact.get("kind") == "event":
            written += int(bool(database.add_profile_event(
                {"text": fact["text"], "when": fact.get("when")}, inferred=True, **meta,
            )))
        elif config.LTM_AUTO_FACTS:
            written += int(bool(database.add_profile_note(fact["text"], inferred=True, **meta)))
    return written


def consolidate_idle_memory(
    database, llm, *, auto_extract: bool = False, auto_tune: bool = False,
    destination: str = "local", extractor=None, persona=None, mood=None,
    persona_tuner=None, parse_nudges_fn=None, persona_tune_system: str = "",
    batch_limit: int = 40,
) -> dict:
    """Idle background consolidation: fetch pending turns -> project -> background LLM -> CAS write."""
    if not (auto_extract or auto_tune) or database is None:
        return {"status": "skipped", "reason": "consent_disabled", "processed": 0, "written": 0}
    database.purge_expired_pending_turns()
    rows = database.fetch_pending_memory_turns(limit=batch_limit)
    if not rows:
        return {"status": "empty", "processed": 0, "written": 0}
    safe_rows = project_for_llm(
        rows, destination=destination, consent=True,
        exclude_tainted=True, exclude_legacy_unknown=True,
    )
    if not safe_rows:
        return {"status": "filtered_empty", "processed": len(rows), "written": 0}
    transcript = "\n".join(
        f"{'Người dùng' if r['role'] == 'user' else 'Trợ lý'}: {r['text']}"
        for r in safe_rows if r.get("text")
    )
    if not transcript.strip():
        database.delete_pending_memory_turns([r["id"] for r in rows])
        return {"status": "empty", "processed": len(rows), "written": 0}

    written = 0
    try:
        if auto_extract:
            if extractor is not None:
                raw = extractor(transcript)
            else:
                turn = call_llm(
                    llm, lane="background", system=EXTRACT_SYSTEM,
                    messages=[Message(role="user", text=transcript)], tools=[],
                )
                raw = turn.text
            written += _persist_idle_facts(raw, transcript, database)
        if auto_tune and persona is not None:
            traits = persona.data.get("traits", {})
            if persona_tuner is not None:
                raw_tune = persona_tuner(transcript, traits)
            else:
                tstr = ", ".join(f"{k}={v:.2f}" for k, v in traits.items())
                turn = call_llm(
                    llm, lane="background", system=persona_tune_system,
                    messages=[Message(role="user", text=f"Núm hiện tại: {tstr}\n\nHội thoại:\n{transcript}")],
                    tools=[],
                )
                raw_tune = turn.text
            nudges = parse_nudges_fn(raw_tune) if parse_nudges_fn is not None else {}
            for trait, delta in nudges.items():
                persona.adjust(trait, delta)
            if nudges and mood is not None:
                mood.set_baseline(persona.baseline_valence(), persona.baseline_arousal())
    except BackgroundLaneBlocked as exc:
        return {"status": "deferred", "reason": str(exc), "processed": 0, "written": 0}

    database.delete_pending_memory_turns([r["id"] for r in rows])
    return {"status": "ok", "processed": len(rows), "written": written}
