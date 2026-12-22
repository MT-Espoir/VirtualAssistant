"""Closed-loop Acoustic STT Simulation & Real-Audio Evaluation Pipeline for ALICE.

Pipeline:
  1. Source PCM 16 kHz mono int16 from either:
       - `gtts` (decoded in-memory via headless `pygame.mixer` under `SDL_AUDIODRIVER=dummy`)
       - `pyttsx3` (saved to temp WAV and normalized to 16 kHz mono)
       - `wav-dir` (real recordings such as phone voice memos `<id>.wav`)
  2. Apply deterministic NumPy acoustic degradation (speed perturbation, band-limited room
     noise at target SNR, mild 1-pole microphone low-pass, subtle VAD boundary clip + padding),
     seeded via `hashlib.sha256` per row ID.
  3. Transcribe through ALICE's production `SpeechRecognizer` (`src/voice/speech_recognizer.py`),
     supporting both `google` and `whisper`.
  4. Compute WER/CER against `clean_query` and output evaluation JSONL + summary metrics.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import sys
import tempfile
import time
import wave
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

ML_DIR = Path(__file__).resolve().parent
REPO_ROOT = ML_DIR.parents[1]
SRC_DIR = REPO_ROOT / "src"
for p in (str(SRC_DIR), str(ML_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from audit_dataset import read_jsonl, sha256_file  # noqa: E402

SAMPLE_RATE = 16000
VALID_PROFILES = ("clean", "mild", "medium", "mixed")


def _row_rng(seed: int, row_id: str) -> np.random.Generator:
    digest = hashlib.sha256(f"{seed}:{row_id}".encode("utf-8")).digest()
    seed_int = int.from_bytes(digest[:8], "little")
    return np.random.default_rng(seed_int)


def _levenshtein(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    if not seq_a:
        return len(seq_b)
    if not seq_b:
        return len(seq_a)
    prev = list(range(len(seq_b) + 1))
    for i, item_a in enumerate(seq_a, 1):
        curr = [i]
        for j, item_b in enumerate(seq_b, 1):
            cost = 0 if item_a == item_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _norm_eval_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def word_error_rate(ref: str, hyp: str) -> float:
    ref_w = _norm_eval_text(ref).split()
    hyp_w = _norm_eval_text(hyp).split()
    if not ref_w:
        return 0.0 if not hyp_w else 1.0
    return round(_levenshtein(ref_w, hyp_w) / len(ref_w), 4)


def char_error_rate(ref: str, hyp: str) -> float:
    ref_c = list(_norm_eval_text(ref))
    hyp_c = list(_norm_eval_text(hyp))
    if not ref_c:
        return 0.0 if not hyp_c else 1.0
    return round(_levenshtein(ref_c, hyp_c) / len(ref_c), 4)


def resample_pcm(samples: np.ndarray, orig_rate: int, target_rate: int) -> np.ndarray:
    if orig_rate == target_rate or samples.size == 0:
        return samples.astype(np.float32, copy=False)
    new_len = max(1, int(round(samples.size * (target_rate / float(orig_rate)))))
    x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
    return np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.float32)


def read_wav_pcm16(wav_path: Path, target_rate: int = SAMPLE_RATE) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sampwidth != 2:
        raise ValueError(f"Unsupported WAV sample width {sampwidth} in {wav_path.name}; expected 16-bit PCM")
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if n_channels > 1:
        arr = arr.reshape(-1, n_channels).mean(axis=1)
    if rate != target_rate:
        arr = resample_pcm(arr, rate, target_rate)
    return np.clip(np.round(arr), -32768, 32767).astype(np.int16)


def write_wav_pcm16(wav_path: Path, pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    pcm16 = np.asarray(pcm, dtype=np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


def _one_pole_lowpass(x: np.ndarray, alpha: float) -> np.ndarray:
    if alpha <= 0.0 or x.size == 0:
        return x
    y = np.empty_like(x, dtype=np.float32)
    acc = float(x[0])
    one_m = 1.0 - alpha
    for i in range(x.size):
        acc = alpha * acc + one_m * float(x[i])
        y[i] = acc
    return y


def _pinkish_noise(rng: np.random.Generator, n: int) -> np.ndarray:
    white = rng.standard_normal(n).astype(np.float32)
    return _one_pole_lowpass(white, alpha=0.65)


def degrade_pcm16(
    pcm: np.ndarray,
    row_id: str,
    profile: str = "mild",
    seed: int = 42,
    sample_rate: int = SAMPLE_RATE,
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Apply deterministic speed, noise SNR, low-pass EQ, and VAD boundary perturbations."""
    if profile not in VALID_PROFILES:
        raise ValueError(f"Unknown acoustic profile '{profile}'")
    rng = _row_rng(seed, row_id)
    effective_profile = profile
    if profile == "mixed":
        roll = float(rng.random())
        effective_profile = "clean" if roll < 0.25 else ("mild" if roll < 0.75 else "medium")

    if effective_profile == "clean" or pcm.size == 0:
        pad = np.zeros(int(sample_rate * 0.10), dtype=np.int16)
        out = np.concatenate([pad, np.asarray(pcm, dtype=np.int16), pad])
        return out, {"effective_profile": effective_profile, "snr_db": None, "speed_factor": 1.0}

    if effective_profile == "mild":
        speed = float(rng.uniform(0.95, 1.07))
        snr_db = float(rng.uniform(22.0, 28.0))
        alpha = float(rng.uniform(0.08, 0.20))
        clip_ms = float(rng.uniform(0.0, 35.0))
    else:
        speed = float(rng.uniform(0.90, 1.14))
        snr_db = float(rng.uniform(15.0, 21.0))
        alpha = float(rng.uniform(0.18, 0.35))
        clip_ms = float(rng.uniform(15.0, 60.0))

    sig = np.asarray(pcm, dtype=np.float32)
    if abs(speed - 1.0) > 1e-3:
        new_len = max(1, int(round(sig.size / speed)))
        sig = np.interp(
            np.linspace(0.0, 1.0, num=new_len, endpoint=False),
            np.linspace(0.0, 1.0, num=sig.size, endpoint=False),
            sig,
        ).astype(np.float32)

    sig = _one_pole_lowpass(sig, alpha=alpha)

    clip_samples = min(int(round(sample_rate * (clip_ms / 1000.0))), max(0, sig.size // 8))
    if clip_samples > 0:
        if rng.random() < 0.5:
            sig = sig[clip_samples:]
        else:
            sig = sig[:-clip_samples]

    active = np.abs(sig) > (0.02 * max(1.0, float(np.max(np.abs(sig)))))
    rms_sig = float(np.sqrt(np.mean(np.square(sig[active])))) if np.any(active) else float(np.sqrt(np.mean(np.square(sig))))
    rms_sig = max(rms_sig, 1.0)

    noise = _pinkish_noise(rng, sig.size)
    rms_noise = max(float(np.sqrt(np.mean(np.square(noise)))), 1e-6)
    target_noise_rms = rms_sig / (10.0 ** (snr_db / 20.0))
    sig = sig + noise * (target_noise_rms / rms_noise)

    pad_n = int(sample_rate * 0.12)
    bg_rms = target_noise_rms * 0.4
    lead = _pinkish_noise(rng, pad_n) * (bg_rms / rms_noise)
    trail = _pinkish_noise(rng, pad_n) * (bg_rms / rms_noise)
    full = np.concatenate([lead, sig, trail])
    out = np.clip(np.round(full), -32768, 32767).astype(np.int16)

    return out, {
        "effective_profile": effective_profile,
        "snr_db": round(snr_db, 2),
        "speed_factor": round(speed, 3),
        "lowpass_alpha": round(alpha, 3),
        "clip_ms": round(clip_ms, 1),
    }


def _detect_gtts_lang(text: str, lang_opt: str) -> str:
    if lang_opt != "auto":
        return lang_opt.split("-")[0]
    has_vi = bool(re.search(r"[^\x00-\x7F]", text or ""))
    return "vi" if has_vi else "en"


class AudioSynthesizer:
    """Headless TTS-to-PCM16 synthesizer supporting gTTS, pyttsx3, and pre-recorded WAV directories."""

    def __init__(self, engine: str, lang: str = "vi", wav_dir: Optional[Path] = None, sample_rate: int = SAMPLE_RATE):
        self.engine = engine
        self.lang = lang
        self.wav_dir = wav_dir
        self.sample_rate = sample_rate
        self._pygame = None
        self._pyttsx3_engine = None

        if engine == "gtts":
            os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
            import pygame  # type: ignore

            if not pygame.mixer.get_init():
                pygame.mixer.init(frequency=sample_rate, size=-16, channels=1)
            self._pygame = pygame
        elif engine == "pyttsx3":
            import pyttsx3  # type: ignore

            self._pyttsx3_engine = pyttsx3.init()
        elif engine == "wav-dir":
            if wav_dir is None or not wav_dir.exists():
                raise FileNotFoundError(f"--wav-dir not found: {wav_dir}")
        else:
            raise ValueError(f"Unsupported tts-engine: {engine}")

    def get_pcm16(self, row_id: str, text: str) -> np.ndarray:
        if self.engine == "wav-dir":
            assert self.wav_dir is not None
            wav_file = self.wav_dir / f"{row_id}.wav"
            if not wav_file.exists():
                raise FileNotFoundError(f"Missing WAV recording for {row_id}: {wav_file}")
            return read_wav_pcm16(wav_file, target_rate=self.sample_rate)

        if self.engine == "gtts":
            from gtts import gTTS  # type: ignore

            tts_lang = _detect_gtts_lang(text, self.lang)
            with tempfile.TemporaryDirectory() as td:
                mp3_path = Path(td) / f"{row_id}.mp3"
                gTTS(text=text, lang=tts_lang).save(str(mp3_path))
                raw = self._pygame.mixer.Sound(str(mp3_path)).get_raw()
                return np.frombuffer(raw, dtype=np.int16).copy()

        # pyttsx3 fallback
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / f"{row_id}.wav"
            self._pyttsx3_engine.save_to_file(text, str(wav_path))
            self._pyttsx3_engine.runAndWait()
            return read_wav_pcm16(wav_path, target_rate=self.sample_rate)


def build_stt_recognizer(stt_engine: str, language: str, whisper_model: Optional[str]) -> Any:
    from voice.speech_recognizer import SpeechRecognizer  # type: ignore

    return SpeechRecognizer(
        language=language,
        engine=stt_engine,
        sample_rate=SAMPLE_RATE,
        whisper_model=whisper_model,
    )


def run_stt_simulation(
    input_jsonl: Path,
    output_jsonl: Path,
    summary_json: Path,
    tts_engine: str = "gtts",
    stt_engine: str = "google",
    language: str = "vi-VN",
    tts_lang: str = "vi",
    whisper_model: Optional[str] = None,
    profile: str = "mixed",
    seed: int = 42,
    limit: Optional[int] = None,
    resume: bool = False,
    delay_sec: float = 0.35,
    wav_dir: Optional[Path] = None,
    save_wav_dir: Optional[Path] = None,
    synthesizer: Optional[Any] = None,
    recognizer: Optional[Any] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    rows = read_jsonl(input_jsonl)
    if limit is not None and limit > 0:
        rows = rows[:limit]

    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    summary_json.parent.mkdir(parents=True, exist_ok=True)

    done_ids = set()
    existing_rows: List[Dict[str, Any]] = []
    if resume and output_jsonl.exists():
        existing_rows = read_jsonl(output_jsonl)
        done_ids = {str(r.get("id") or "") for r in existing_rows}

    synth = synthesizer or AudioSynthesizer(engine=tts_engine, lang=tts_lang, wav_dir=wav_dir, sample_rate=SAMPLE_RATE)
    rec = recognizer or build_stt_recognizer(stt_engine=stt_engine, language=language, whisper_model=whisper_model)

    all_out: List[Dict[str, Any]] = list(existing_rows)
    mode = "a" if (resume and output_jsonl.exists()) else "w"
    processed_now = 0

    with output_jsonl.open(mode, encoding="utf-8") as f_out:
        for row in rows:
            rid = str(row.get("id") or "")
            if resume and rid in done_ids:
                continue
            clean_text = str(row.get("clean_query") or row.get("query") or "").strip()
            if not clean_text and tts_engine != "wav-dir":
                continue

            if processed_now > 0 and delay_sec > 0 and stt_engine == "google":
                sleep_fn(delay_sec)

            stt_status = "ok"
            hyp_text = ""
            meta: Dict[str, Any] = {"effective_profile": profile, "snr_db": None, "speed_factor": 1.0}
            try:
                pcm = synth.get_pcm16(rid, clean_text)
                if tts_engine == "wav-dir" and profile == "clean":
                    degraded = pcm
                else:
                    degraded, meta = degrade_pcm16(pcm, row_id=rid, profile=profile, seed=seed, sample_rate=SAMPLE_RATE)
                if save_wav_dir is not None:
                    write_wav_pcm16(save_wav_dir / f"{rid}.wav", degraded, sample_rate=SAMPLE_RATE)
                transcript = rec.recognize_speech_from_data(degraded.tobytes())
                if transcript is None or not str(transcript).strip():
                    stt_status = "no_input"
                    hyp_text = ""
                else:
                    hyp_text = str(transcript).strip()
            except Exception as exc:
                stt_status = f"error:{type(exc).__name__}"
                hyp_text = ""

            wer = word_error_rate(clean_text, hyp_text) if clean_text else 0.0
            cer = char_error_rate(clean_text, hyp_text) if clean_text else 0.0

            out_row = dict(row)
            out_row["clean_query"] = clean_text
            out_row["query"] = hyp_text
            out_row["stt_status"] = stt_status
            out_row["provenance"] = "phone_wav_stt" if tts_engine == "wav-dir" else "acoustic_simulated_stt"
            out_row["synthetic_audio"] = tts_engine != "wav-dir"
            out_row["tts_engine"] = tts_engine
            out_row["stt_engine"] = stt_engine
            out_row["acoustic_profile"] = meta.get("effective_profile", profile)
            out_row["snr_db"] = meta.get("snr_db")
            out_row["speed_factor"] = meta.get("speed_factor")
            out_row["wer"] = wer
            out_row["cer"] = cer

            f_out.write(json.dumps(out_row, ensure_ascii=False) + "\n")
            f_out.flush()
            all_out.append(out_row)
            processed_now += 1

    ok_rows = [r for r in all_out if r.get("stt_status") == "ok"]
    wers = [float(r["wer"]) for r in ok_rows]
    cers = [float(r["cer"]) for r in ok_rows]
    exact_matches = sum(1 for r in ok_rows if _norm_eval_text(r.get("clean_query", "")) == _norm_eval_text(r.get("query", "")))

    summary = {
        "input_jsonl": str(input_jsonl),
        "output_jsonl": str(output_jsonl),
        "tts_engine": tts_engine,
        "stt_engine": stt_engine,
        "requested_profile": profile,
        "total_rows": len(all_out),
        "processed_this_run": processed_now,
        "status_counts": dict(Counter(str(r.get("stt_status")) for r in all_out)),
        "profile_counts": dict(Counter(str(r.get("acoustic_profile")) for r in all_out)),
        "exact_match_rate_on_ok": round(exact_matches / max(1, len(ok_rows)), 4) if ok_rows else 0.0,
        "mean_wer_on_ok": round(statistics.mean(wers), 4) if wers else None,
        "median_wer_on_ok": round(statistics.median(wers), 4) if wers else None,
        "mean_cer_on_ok": round(statistics.mean(cers), 4) if cers else None,
        "median_cer_on_ok": round(statistics.median(cers), 4) if cers else None,
        "output_sha256": sha256_file(output_jsonl) if output_jsonl.exists() else "",
    }
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Simulate acoustic STT degradation via ALICE's SpeechRecognizer.")
    parser.add_argument("--input-jsonl", type=Path, default=REPO_ROOT / "data" / "semantic_router_v2" / "real_eval" / "test_real_human_clean.jsonl")
    parser.add_argument("--output-jsonl", type=Path, default=REPO_ROOT / "data" / "semantic_router_v2" / "real_eval" / "test_real_stt_sim.jsonl")
    parser.add_argument("--summary-json", type=Path, default=REPO_ROOT / "data" / "semantic_router_v2" / "real_eval" / "stt_sim_summary.json")
    parser.add_argument("--tts-engine", choices=("gtts", "pyttsx3", "wav-dir"), default="gtts")
    parser.add_argument("--stt-engine", choices=("google", "whisper"), default="google")
    parser.add_argument("--language", default="vi-VN")
    parser.add_argument("--tts-lang", default="vi", help="gTTS language ('vi', 'en', or 'auto').")
    parser.add_argument("--whisper-model", default=None)
    parser.add_argument("--profile", choices=VALID_PROFILES, default="mixed")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--delay-sec", type=float, default=0.35)
    parser.add_argument("--wav-dir", type=Path, default=None, help="Directory of <id>.wav files when --tts-engine wav-dir.")
    parser.add_argument("--save-wav-dir", type=Path, default=None, help="Optional directory to save degraded 16kHz WAVs.")
    args = parser.parse_args(argv)

    summary = run_stt_simulation(
        input_jsonl=args.input_jsonl,
        output_jsonl=args.output_jsonl,
        summary_json=args.summary_json,
        tts_engine=args.tts_engine,
        stt_engine=args.stt_engine,
        language=args.language,
        tts_lang=args.tts_lang,
        whisper_model=args.whisper_model,
        profile=args.profile,
        seed=args.seed,
        limit=args.limit,
        resume=args.resume,
        delay_sec=args.delay_sec,
        wav_dir=args.wav_dir,
        save_wav_dir=args.save_wav_dir,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
