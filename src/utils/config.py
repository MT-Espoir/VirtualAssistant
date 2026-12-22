"""
Cấu hình tập trung cho trợ lý ảo.

Mọi tham số vận hành (audio, ngôn ngữ, engine STT/TTS, LLM) được gom về đây và đọc
từ biến môi trường. Cách override: đặt biến trong file `src/.env` (xem `.env.example`)
hoặc đặt trực tiếp ở shell — KHÔNG cần sửa code.

Với công tắc chức năng: bảng điều khiển (`data/control-settings.json`) > biến shell
> `src/.env` > mặc định. Những tham số kết nối/engine vẫn theo shell > .env > mặc định.

Cách dùng:
    from utils.config import config
    rate = config.SAMPLE_RATE
"""

import os
from pathlib import Path

# Nạp `src/.env` theo ĐƯỜNG DẪN TUYỆT ĐỐI (cạnh các entry point) để không phụ thuộc
# thư mục đang chạy lệnh. Cần `pip install python-dotenv`; không có thì bỏ qua (vẫn
# đọc được biến môi trường thật). override=False: biến shell có sẵn được giữ nguyên.
_ENV_PATH = Path(__file__).resolve().parents[1] / ".env"    # .../src/.env
try:
    from dotenv import load_dotenv
    load_dotenv(_ENV_PATH, override=False)
except ImportError:
    pass


def _get(name: str, default: str) -> str:
    """Đọc biến môi trường, trả về default nếu không có."""
    return os.getenv(name, default)


# Gốc dự án = cha của `src/` — mốc để quy đường dẫn TƯƠNG ĐỐI trong .env về tuyệt đối.
_ROOT = Path(__file__).resolve().parents[2]


def _get_path(name: str, default: str = "") -> str:
    """Đọc một biến môi trường dạng ĐƯỜNG DẪN, quy về tuyệt đối theo GỐC DỰ ÁN.

    Đường dẫn tương đối vốn được đọc theo thư mục ĐANG CHẠY LỆNH, mà thư mục đó khác nhau
    tuỳ cách mở app: gõ tay từ gốc repo thì đúng, còn `launch_assistant.vbs` đặt
    CurrentDirectory = `src/` nên cùng một dòng .env lại trỏ vào chỗ không tồn tại.

    Đã hỏng thật: `VIENEU_REF_AUDIO=my_dataset_builder/ref/...` chạy từ gốc thì có giọng
    riêng, mở bằng shortcut thì thành `src/my_dataset_builder/...` -> không thấy file ->
    im lặng rơi về giọng Google. Cùng lý lẽ với việc nạp `.env` bằng đường dẫn tuyệt đối
    ở trên: cấu hình KHÔNG được phụ thuộc thư mục chạy lệnh.
    """
    raw = (os.getenv(name, default) or "").strip()
    if not raw:
        return ""
    duong_dan = Path(raw)
    return str(duong_dan if duong_dan.is_absolute() else _ROOT / duong_dan)


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# Provider đủ mạnh để tự chọn tool giữa TOÀN BỘ tool mà không cần router thu hẹp.
# Provider mạnh vẫn chọn đúng tool khi bỏ router; model local thì KHÔNG.
STRONG_PROVIDERS = ("gemini", "claude", "openrouter")


def _get_bool(name: str, default: bool) -> bool:
    from utils.control_settings import override
    val = os.getenv(name)
    if val is None:
        return override(name, default)
    return override(name, val.strip().lower() in ("1", "true", "yes", "on"))


class Config:
    """Cấu hình toàn cục (đọc một lần khi khởi động)."""

    # --- Kho dữ liệu cục bộ có cấu trúc ---
    # SQLite là nguồn chính cho SALM/outcomes/profile/habits. File JSON/JSONL cũ được
    # import idempotent và giữ lại trong giai đoạn rollback, không dual-write dữ liệu mới.
    DATA_DATABASE_ENABLED = _get_bool("DATA_DATABASE_ENABLED", True)
    DATA_DATABASE_PATH = _get_path("DATA_DATABASE_PATH", "data/alice.db")

    # --- IoT gateway (broker/IP and storage are configured in features/iot/settings.py) ---
    IOT_ENABLED = _get_bool("IOT_ENABLED", True)
    CAMERA_ENABLED = _get_bool("CAMERA_ENABLED", True)
    CAMERA_FACE_ENABLED = _get_bool("CAMERA_FACE_ENABLED", False)
    CAMERA_GESTURE_ENABLED = _get_bool("CAMERA_GESTURE_ENABLED", True)
    CAMERA_EMOTION_ENABLED = _get_bool("CAMERA_EMOTION_ENABLED", False)
    CAMERA_RETURN_ENABLED = _get_bool("CAMERA_RETURN_ENABLED", True)
    IOT_VOICE_ALERTS_ENABLED = _get_bool("IOT_VOICE_ALERTS_ENABLED", True)
    IOT_CAMERA_ROOM_ID = _get("IOT_CAMERA_ROOM_ID", "bedroom")
    IOT_CAMERA_INDEX = _get_int("IOT_CAMERA_INDEX", 0)
    CAMERA_SOURCE_ID = _get("CAMERA_SOURCE_ID", "workstation-webcam")
    CAMERA_SOURCE_LABEL = _get("CAMERA_SOURCE_LABEL", "Webcam máy tính")
    CAMERA_SOURCE_ROLE = _get("CAMERA_SOURCE_ROLE", "workstation_facing")
    CAMERA_PROXIMITY_CALIBRATION_PATH = _get_path(
        "CAMERA_PROXIMITY_CALIBRATION_PATH", "data/camera-proximity.json")
    # off | shadow | local | llm. The owner's .env activates the accepted rollout.
    CAMERA_WORKSTATION_RETURN_MODE = _get("CAMERA_WORKSTATION_RETURN_MODE", "shadow")
    CAMERA_HEAD_CONFIRMATION_ENABLED = _get_bool(
        "CAMERA_HEAD_CONFIRMATION_ENABLED", False)
    CAMERA_WELCOME_LLM_MODEL = _get("CAMERA_WELCOME_LLM_MODEL", "")
    CAMERA_WELCOME_LLM_TIMEOUT_SECONDS = _get_float(
        "CAMERA_WELCOME_LLM_TIMEOUT_SECONDS", 5.0)
    CAMERA_WELCOME_LLM_MAX_TOKENS = _get_int("CAMERA_WELCOME_LLM_MAX_TOKENS", 256)
    CAMERA_WELCOME_LLM_BUDGET_PATH = _get_path(
        "CAMERA_WELCOME_LLM_BUDGET_PATH", "data/camera-llm-budget.sqlite3")
    CAMERA_WELCOME_LLM_MIN_INTERVAL_SECONDS = _get_float(
        "CAMERA_WELCOME_LLM_MIN_INTERVAL_SECONDS", 900)
    CAMERA_WELCOME_LLM_MAX_PER_HOUR = _get_int("CAMERA_WELCOME_LLM_MAX_PER_HOUR", 3)
    CAMERA_WELCOME_LLM_MAX_PER_DAY = _get_int("CAMERA_WELCOME_LLM_MAX_PER_DAY", 12)

    # --- Audio / ghi âm ---
    AUDIO_FORMAT = _get("AUDIO_FORMAT", "wav")
    SAMPLE_RATE = _get_int("SAMPLE_RATE", 16000)   # 16kHz chuẩn cho nhận dạng giọng nói
    CHUNK_SIZE = _get_int("CHUNK_SIZE", 1024)
    CHANNELS = _get_int("CHANNELS", 1)
    # Im lặng bao nhiêu GIÂY thì coi là người dùng đã nói xong. Tăng nếu hay bị CẮT NGANG
    # lúc đang nghĩ giữa câu; giảm nếu muốn trợ lý đáp nhanh hơn.
    SILENCE_DURATION = _get_float("SILENCE_DURATION", 1.5)
    MAX_UTTERANCE_SECONDS = _get_float("MAX_UTTERANCE_SECONDS", 15.0)  # dài nhất một lượt nói
    SPEECH_START_TIMEOUT_SECONDS = _get_float("SPEECH_START_TIMEOUT_SECONDS", 15.0)
    SPEECH_PRE_ROLL_SECONDS = _get_float("SPEECH_PRE_ROLL_SECONDS", 0.35)
    SPEECH_THRESHOLD_RATIO = _get_float("SPEECH_THRESHOLD_RATIO", 1.2)
    # VAD: silero (mặc định, ONNX; thiếu model/onnxruntime thì tự lùi về rms) | rms (ngưỡng năng lượng)
    VAD_ENGINE = _get("VAD_ENGINE", "silero")
    VAD_THRESHOLD = _get_float("VAD_THRESHOLD", 0.5)   # xác suất Silero coi là tiếng nói
    VAD_MODEL_PATH = _get("VAD_MODEL_PATH", "")        # trống = dùng model trong gói silero-vad
    # Nguồn thu audio: mic (PyAudio nội bộ) | websocket (ESP32 + INMP441 stream raw PCM 16kHz)
    AUDIO_INPUT_SOURCE = _get("AUDIO_INPUT_SOURCE", "mic")
    WS_AUDIO_HOST = _get("WS_AUDIO_HOST", "0.0.0.0")
    WS_AUDIO_PORT = _get_int("WS_AUDIO_PORT", 8766)
    WS_AUDIO_PATH = _get("WS_AUDIO_PATH", "/ws/audio")
    WS_AUDIO_TOKEN = _get("WS_AUDIO_TOKEN", "")
    # Mã hóa đầu-cuối AES-256-GCM cho audio ESP32 (trống = raw PCM; 64 ký tự hex hoặc mảng 0x.. = bật)
    WS_AUDIO_E2EE_KEY = _get("WS_AUDIO_E2EE_KEY", "")
    WS_AUDIO_E2EE_VERSION = _get_int("WS_AUDIO_E2EE_VERSION", 1)
    # Tiền xử lý & khử ồn trước VAD (đồng bộ 16 kHz cho INMP441/mic)
    AUDIO_HPF_ENABLED = _get_bool("AUDIO_HPF_ENABLED", True)
    AUDIO_HPF_CUTOFF_HZ = _get_float("AUDIO_HPF_CUTOFF_HZ", 90.0)
    DENOISE_ENGINE = _get("DENOISE_ENGINE", "gtcrn")      # gtcrn | none
    DENOISE_MODEL_PATH = _get("DENOISE_MODEL_PATH", "")   # trống = src/models/audio/gtcrn_simple.onnx
    DENOISE_FOR_STT = _get_bool("DENOISE_FOR_STT", True)
    # Xác thực người nói (Sherpa-ONNX) đặt sau Silero VAD, trước STT.
    # Mặc định tắt cho tới khi người dùng chạy `python scripts/enroll_speaker.py`.
    SPEAKER_VERIFY_ENABLED = _get_bool("SPEAKER_VERIFY_ENABLED", False)
    SPEAKER_VERIFY_MODEL_PATH = _get("SPEAKER_VERIFY_MODEL_PATH", "")
    SPEAKER_VOICEPRINT_PATH = _get("SPEAKER_VOICEPRINT_PATH", "data/voiceprints/owner.json")
    SPEAKER_VERIFY_THRESHOLD = _get_float("SPEAKER_VERIFY_THRESHOLD", 0.55)
    SPEAKER_VERIFY_MIN_SPEECH_S = _get_float("SPEAKER_VERIFY_MIN_SPEECH_S", 0.8)

    # --- Nhận dạng giọng nói (STT) ---
    STT_LANGUAGE = _get("STT_LANGUAGE", "vi-VN")
    # google (online, nhanh, kém với tiếng Anh) | whisper (offline, chính xác hơn,
    # xử lý tốt câu Việt xen tiếng Anh; lần đầu tải model, chậm hơn khi chạy CPU)
    STT_ENGINE = _get("STT_ENGINE", "google")
    # Cỡ model Whisper: tiny (nhanh nhất) | base | small | medium (chính xác nhất).
    WHISPER_MODEL = _get("WHISPER_MODEL", "base")
    # Giới hạn thời gian (giây) gọi dịch vụ STT (Google) — chống treo khi mạng chập.
    STT_TIMEOUT = _get_int("STT_TIMEOUT", 15)

    # --- Đầu vào cho app.py (launcher hợp nhất) ---
    # auto: thử micro, lỗi (thiếu PyAudio/không có mic) thì tự chuyển sang gõ phím
    # voice: bắt buộc micro (lỗi thì dừng) | text: luôn gõ phím
    INPUT_MODE = _get("INPUT_MODE", "auto")

    # --- Cầu nối điều khiển Chrome (extension qua WebSocket) ---
    # Bật để agent điều khiển media/tab trên Chrome. Cần cài extension trong
    # thư mục chrome_extension/ và `pip install websockets`.
    BROWSER_BRIDGE_ENABLED = _get_bool("BROWSER_BRIDGE_ENABLED", True)
    BROWSER_BRIDGE_HOST = _get("BROWSER_BRIDGE_HOST","127.0.0.1")
    BROWSER_BRIDGE_PORT = _get_int("BROWSER_BRIDGE_PORT","8765")
    # Token bắt tay — PHẢI trùng với TOKEN trong chrome_extension/background.js.
    # CHỈ đọc từ biến môi trường (đặt trong src/.env, KHÔNG hard-code trong code).
    # Rỗng = bỏ kiểm token (chỉ nên vậy khi thử cục bộ); nên đặt token để an toàn.
    BROWSER_BRIDGE_TOKEN = _get("BROWSER_BRIDGE_TOKEN", "")
    # Profile Chrome được phép điều khiển + tên gợi nhớ (R2.1); chỉ ID ẩn danh, local.
    BROWSER_PROFILES_PATH = _get_path("BROWSER_PROFILES_PATH", "data/browser_profiles.json")

    # --- SALM: activity/app lifecycle + policy nghỉ 0B ---
    SALM_ENABLED = _get_bool("SALM_ENABLED", True)
    SALM_DATA_DIR = _get_path("SALM_DATA_DIR", "logs/salm")
    SALM_POLL_SECONDS = _get_float("SALM_POLL_SECONDS", 1.0)
    # GSMTC là nguồn chính. Pilot thật 2026-09-14 chứng minh runtime Python 3.13 không
    # có binding trong khi WASAPI bắt được VLC 22/26 và Chrome 27/31 mẫu, nên fallback
    # per-process được bật mặc định; rolling filter + hang-time 8s chặn peak chập chờn.
    SALM_WASAPI_MEDIA_FALLBACK = _get_bool("SALM_WASAPI_MEDIA_FALLBACK", True)
    # Policy tiếp tục ghi bằng chứng thật. Care pulse đã qua manual visual QA ở opacity
    # 1.0/0.7/0.25 ngày 2026-09-14; cue chỉ tác động avatar và không bao giờ phát TTS.
    SALM_POLICY_SHADOW_ENABLED = _get_bool("SALM_POLICY_SHADOW_ENABLED", True)
    SALM_SILENT_CARE_ENABLED = _get_bool("SALM_SILENT_CARE_ENABLED", True)
    # SALM-1 đã có code nhưng còn chờ pilot sai-lúc/Spotify/Teams trước khi bật rộng.
    # Khi true, L2 TTS thay thế L1 pulse cho opportunity được policy cho phép.
    SALM_GENTLE_CHECKIN_ENABLED = _get_bool("SALM_GENTLE_CHECKIN_ENABLED", False)
    # SALM-1.1a/1.1b/1.2: intent và ngôn ngữ chạy ở hai lane rollback độc lập; User DND
    # chỉ chặn scope break_care. Language vẫn tắt mặc định sau pilot 5/10 generated.
    SALM_CARE_LLM_INTENT_ENABLED = _get_bool("SALM_CARE_LLM_INTENT_ENABLED", False)
    SALM_CARE_LLM_LANGUAGE_ENABLED = _get_bool("SALM_CARE_LLM_LANGUAGE_ENABLED", False)
    SALM_CARE_LLM_TIMEOUT_SECONDS = _get_float(
        "SALM_CARE_LLM_TIMEOUT_SECONDS", 3.5)
    # SALM-2 chỉ học preference cấu trúc từ câu lệnh có phạm vi nhắc nghỉ rõ ràng.
    # Opt-in cho tới khi pilot giọng thật xác nhận matcher không bắt nhầm hội thoại.
    SALM_CARE_STYLE_LEARNING_ENABLED = _get_bool(
        "SALM_CARE_STYLE_LEARNING_ENABLED", False)
    SALM_USER_DND_ENABLED = _get_bool("SALM_USER_DND_ENABLED", False)
    # Late-night Care chỉ hoạt động sau khi người dùng tự đặt cutoff. Collector lưu
    # aggregate circadian từ đầu nhưng không tự suy diễn lịch sinh hoạt hay sức khỏe.
    SALM_LATE_NIGHT_ENABLED = _get_bool("SALM_LATE_NIGHT_ENABLED", True)
    SALM_LATE_NIGHT_LLM_LANGUAGE_ENABLED = _get_bool(
        "SALM_LATE_NIGHT_LLM_LANGUAGE_ENABLED", True)
    SALM_LATE_NIGHT_MIN_ACTIVE_MINUTES = _get_float(
        "SALM_LATE_NIGHT_MIN_ACTIVE_MINUTES", 15.0)
    STARTUP_GREETING_ENABLED = _get_bool("STARTUP_GREETING_ENABLED", True)
    SALM_WELCOME_BACK_ENABLED = _get_bool("SALM_WELCOME_BACK_ENABLED", True)
    # Lời chào lifecycle dùng LLM có deadline ngắn; template ở welcome.py là fallback.
    # Tắt riêng language lane mà không tắt lời chào hoặc collector SALM.
    SALM_LIFECYCLE_GREETING_LLM_ENABLED = _get_bool(
        "SALM_LIFECYCLE_GREETING_LLM_ENABLED", True)
    SALM_WELCOME_LLM_TIMEOUT_SECONDS = _get_float(
        "SALM_WELCOME_LLM_TIMEOUT_SECONDS", 5.0)

    # --- Điều khiển/đọc màn hình (chụp, OCR tìm chữ, cuộn) — NHẠY CẢM, mặc định TẮT ---
    # Bảo mật: chỉ bật khi bạn chủ động cho phép. Nội dung màn hình (chữ OCR) sẽ đi
    # tới LLM -> chỉ hoạt động với LLM LOCAL (ollama); app tự từ chối nếu dùng online.
    SCREEN_CONTROL_ENABLED = _get_bool("SCREEN_CONTROL_ENABLED", False)
    SCREEN_CAPTURE_DIR = _get_path("SCREEN_CAPTURE_DIR")   # rỗng = <gốc dự án>/captures
    TESSERACT_CMD = _get("TESSERACT_CMD", "")             # rỗng = tự dò đường dẫn

    # --- Từ khoá kích hoạt (wake word) — chỉ áp dụng khi nhập bằng giọng nói ---
    # Bật để trợ lý chỉ hành động với câu có chứa từ khoá; giúp bỏ qua lời nhạc/clip
    # phát ra loa (tránh mic thu lại rồi tự trả lời loạn).
    REQUIRE_WAKE_WORD = _get_bool("REQUIRE_WAKE_WORD", True)
    WAKE_WORDS = _get("WAKE_WORDS", "trợ lý,tro ly,jarvis,ying,assistant")
    # Cửa sổ NỐI LỜI: sau khi trợ lý vừa trả lời xong, người dùng có ngần này GIÂY để
    # nói tiếp mà không phải gọi tên (đối thoại qua lại không ai xưng tên mỗi câu). Hết
    # giờ thì từ khoá bắt buộc trở lại. Đổi lại: trong cửa sổ đó, tiếng nhạc/clip lọt
    # mic cũng được nhận -> đặt 0 để tắt hẳn nếu môi trường ồn.
    FOLLOW_UP_SECONDS = _get_float("FOLLOW_UP_SECONDS", 10.0)
    # Barge-in: cho phép ngắt lời AI đang nói bằng wake word (chỉ khi dùng giọng nói
    # + đã bật REQUIRE_WAKE_WORD). Không cần AEC; đánh đổi độ tin cậy (xem docs).
    BARGE_IN = _get_bool("BARGE_IN", True)
    # Fast-path: lệnh trực tiếp (cuộn, chụp màn hình) chạy thẳng tool, không qua LLM
    # -> phản hồi tức thì, đỡ độ trễ "suy nghĩ" của model local.
    FAST_COMMANDS = _get_bool("FAST_COMMANDS", True)
    # Router: 1 lượt LLM phân loại yêu cầu -> thu hẹp prompt+tool trước khi model chọn.
    # ROUTER_MODE: "auto" (mặc định) | "on" (luôn bật) | "off" (luôn tắt).
    #   auto = TẮT với provider mạnh, BẬT với model local (provider mạnh vẫn chọn đúng
    #   gemini-3.1-flash-lite): tắt router vẫn 100% chọn đúng tool mà giảm 35% số call
    #   (2.86 -> 1.86 call/lượt). Ngược lại qwen 7B từng bỏ router và HỎNG (không gọi
    #   tool khi thấy toàn bộ bộ tool, model local thì lạc).
    ROUTER_MODE = _get("ROUTER_MODE", "auto").strip().lower()
    # Bề mặt tool (`agent/surface.py`): "auto" (mặc định) | "all" | "indexed".
    #   all     = gửi TOÀN BỘ tool mỗi lượt. O(N). Rẻ về số vòng, đắt về ký tự.
    #   indexed = bộ lõi + mục lục nhóm; model gọi `mo_nhom` khi cần nhóm khác. O(√N).
    #             Đổi KÝ TỰ lấy THỜI GIAN: lượt phải mở nhóm tốn thêm một vòng LLM.
    #   auto    = ĐO RỒI CHỌN. Hiện là `all` cho mọi provider — xem khối dưới.
    #
    # Vì sao `auto` KHÔNG chọn indexed, dù cơ chế đã chạy đúng: eval thật 2026-09-12 trên
    # Gemini, 54 ca, cùng máy cùng buổi (`docs/indexed_tools_spec.md` §7f):
    #
    #     tool-acc  100% -> 96%      (tiêu chí 2 TRƯỢT)
    #     giây/lượt 7,9  -> 9,1      (tiêu chí 3 TRƯỢT, +15%)
    #     ký tự/ca  59.296 -> 40.602 (−32%, đây là thứ nó MUA được)
    #
    # Ở N = 52 tool, `AllTools` vẫn chọn đúng 54/54 — tức bài toán mà `IndexedTools` sinh
    # ra để giải CHƯA XẢY RA. Nó không hỏng; nó chưa tới lúc. Đặt lại thành `all` theo đúng
    # luật spec §7 tự đặt ra ("không đạt cả ba thì giữ AllTools làm mặc định").
    #
    # Khi nào xét lại: (a) N vượt ~70-80 và tool-acc của `AllTools` bắt đầu tụt, hoặc
    # (b) chi phí token API quan trọng hơn độ trễ — lúc đó −32% ký tự là món hời.
    # Bật bằng `TOOL_SURFACE=indexed` hoặc `semantic_indexed`, không phải sửa code.
    # Với model local thì đừng bật `indexed`: mở nhóm giữa lượt làm nguội KV cache Ollama (16-20s).
    TOOL_SURFACE = _get("TOOL_SURFACE", "auto").strip().lower()
    # Đọc THẲNG kết quả tool khi tool đó đã trả câu hoàn chỉnh (thời tiết, thông tin máy,
    # "Đã mở Chrome") -> bớt 1 lượt LLM soạn lời.
    # MẶC ĐỊNH TẮT vì 2 đánh đổi: (1) câu trả lời mất giọng persona (nghe khô hơn);
    # (2) chỉ an toàn với model phát HẾT tool trong CÙNG một lượt (Gemini làm vậy) — model
    # gọi tool TUẦN TỰ sẽ bị cắt mất bước sau, đúng lỗi đa bước từng phải gỡ lối tắt cũ.
    # Bật khi bạn đã tự kiểm câu đa bước bằng mic và chấp nhận giọng khô.
    SKIP_RESPOND_FOR_SPEAKABLE = _get_bool("SKIP_RESPOND_FOR_SPEAKABLE", False)
    # Gom các bước LLM liên tiếp (không phải fast-path và không thuộc nhóm hành động
    # khó hoàn tác) của một routine vào MỘT lượt `Agent.run` khi bề mặt tool hỗ trợ đa
    # nhóm (`AllTools`/`IndexedTools`), để model gọi nhiều tool cùng lúc thay vì tách
    # từng lượt. Tự động tắt khi dùng `Router` (vốn chỉ chọn 1 case/lượt).
    ROUTINE_BATCH_LLM = _get_bool("ROUTINE_BATCH_LLM", True)

    # --- Avatar (cửa sổ khuôn mặt) ---
    AVATAR_SCALE = _get_float("AVATAR_SCALE", 0.7)     # kích thước (0.4–1.5), nhỏ hơn = gọn
    AVATAR_OPACITY = _get_float("AVATAR_OPACITY", 1.0)  # độ mờ (0.25–1.0)
    # Panel debug có cấu trúc. Launcher truyền --debug-panel nên không cần bật cờ này;
    # dùng cờ khi muốn panel cũng hiện lúc chạy thẳng `python app.py`.
    DEBUG_PANEL_ENABLED = _get_bool("DEBUG_PANEL_ENABLED", False)

    # --- Tổng hợp giọng nói (TTS) ---
    TTS_ENGINE = _get("TTS_ENGINE", "gtts")
    TTS_LANGUAGE = _get("TTS_LANGUAGE", "vi")
    # Giọng robot: áp ring modulation lên giọng gTTS (giữ phát âm tiếng Việt)
    TTS_ROBOT = _get_bool("TTS_ROBOT", False)
    TTS_ROBOT_CARRIER = _get_int("TTS_ROBOT_CARRIER", 80)   # Hz; thấp = robot hơn
    # Tốc độ nói: >1 nhanh hơn (vd 1.3). pyttsx3 giữ cao độ; gTTS nhanh hơn = cao giọng hơn.
    TTS_SPEED = _get_float("TTS_SPEED", 1.0)

    # --- Giọng RIÊNG đã fine-tune (TTS_ENGINE=piper) ---
    # Piper xuất giọng ra CẶP file: `<tên>.onnx` + `<tên>.onnx.json`. Để trống
    # PIPER_CONFIG thì suy ra từ PIPER_MODEL. Thiếu file hoặc chưa cài `piper-tts` ->
    # tự rơi về gtts kèm log nói rõ thiếu gì. Xem `docs/voice_finetune_spec.md`.
    PIPER_MODEL = _get_path("PIPER_MODEL")
    PIPER_CONFIG = _get_path("PIPER_CONFIG")
    PIPER_SPEAKER = _get_int("PIPER_SPEAKER", 0)
    PIPER_LENGTH_SCALE = _get_float("PIPER_LENGTH_SCALE", 1.0)   # >1 nói chậm lại
    PIPER_NOISE_SCALE = _get_float("PIPER_NOISE_SCALE", 0.667)   # thấp = ngữ điệu đều hơn

    # --- Giọng CLONE bằng VieNeu-TTS (TTS_ENGINE=vieneu) ---
    # Chỉ cần MỘT đoạn thu ~3 giây; đổi file là đổi giọng, không huấn luyện lại.
    # Model nạp mất ~20s nên chạy ở NỀN: trợ lý nói bằng gtts trước, tự đổi khi xong.
    VIENEU_REF_AUDIO = _get_path("VIENEU_REF_AUDIO")
    VIENEU_MODE = _get("VIENEU_MODE", "v3turbo")      # 48kHz, ONNX Runtime, torch-free
    VIENEU_PRECISION = _get("VIENEU_PRECISION", "int8")

    # --- LLM: agent tool-calling ---
    # LLM_PROVIDER: "ollama" (local, mặc định) | "claude" (API) | "gemini" (API, xoay model) | "openrouter" (API)
    LLM_PROVIDER = _get("LLM_PROVIDER", "ollama")
    LLM_MODEL = _get("LLM_MODEL", "claude-opus-4-8")   # dùng khi provider=claude
    LLM_MAX_TOKENS = _get_int("LLM_MAX_TOKENS", 1024)

    # --- Bộ nhớ hội thoại ---
    MAX_HISTORY_TURNS = _get_int("MAX_HISTORY_TURNS", 10)
    # Trí nhớ NGẮN HẠN: đường dẫn file lưu các lượt gần đây (rỗng = chỉ nhớ trong phiên,
    # quên khi tắt app — đúng nghĩa ngắn hạn; đặt đường dẫn nếu muốn nối tiếp qua restart)
    MEMORY_PATH = _get_path("MEMORY_PATH")

    # Củng cố STM -> LTM: tự động trích sự thật bền vững từ hội thoại (khi lượt cũ bị đẩy
    # khỏi trí nhớ ngắn hạn, và nốt phần còn lại lúc đóng phiên) vào hồ sơ dài hạn.
    # BẬT mặc định: tắt thì trợ lý chỉ nhớ được điều người dùng ngồi khai báo thành lời,
    # mà gần như không ai làm vậy — hỏi "biết tôi hay nghe nhạc gì không" sẽ luôn là
    # "chưa biết". Giá phải trả là 1 lượt LLM mỗi lần củng cố; máy chạy model local chậm
    # thì đặt LTM_AUTO_EXTRACT=false.
    LTM_AUTO_EXTRACT = _get_bool("LTM_AUTO_EXTRACT", True)

    # Cho phép trợ lý tự SUY RA sự thật bền vững từ hội thoại rồi ghi vào hồ sơ.
    # MẶC ĐẮNH TẮT (2026-08-29): đây là trường dữ liệu TỰ DO — sức khoẻ, tài chính, quan
    # hệ đều rơi vào đây — mà lại được ghi khi người dùng KHÔNG hề bảo nhớ, rồi được bơm
    # vào mọi prompt sau đó. Bật lại thì trợ lý "hiểu" bạn hơn, đổi bằng việc nó tự quyết
    # điều gì đáng nhớ về bạn. SỰ KIỆN có thời điểm KHÔNG bị ảnh hưởng (tự hết hạn).
    LTM_AUTO_FACTS = _get_bool("LTM_AUTO_FACTS", False)
    # Gom bao nhiêu lượt bị đẩy ra rồi mới củng cố một lần (đỡ tốn lượt LLM).
    LTM_CONSOLIDATE_EVERY = _get_int("LTM_CONSOLIDATE_EVERY", 6)

    # THÓI QUEN: đếm hành vi lặp lại (bài hay nghe, app hay mở) -> bơm vào prompt khi đã
    # đủ nhiều lần. Không tốn lượt LLM nào (chỉ cộng số), nhưng là dữ liệu theo dõi hành
    # vi người dùng nên phải có công tắc tắt. Xem `memory/habits.py`.
    HABITS_ENABLED = _get_bool("HABITS_ENABLED", True)

    # --- Persona: nhân cách + tâm trạng ---
    # Bật -> bơm nhân cách (character card, thích nghi provider) + tâm trạng (công thức)
    # vào prompt, và để tâm trạng dẫn khuôn mặt avatar (bỏ tự reset về neutral sau 5s).
    PERSONA_ENABLED = _get_bool("PERSONA_ENABLED", True)
    # Rỗng = dùng components/user/user_data/persona.json (dữ liệu cá nhân, đã gitignore).
    PERSONA_PATH = _get_path("PERSONA_PATH")
    # Phase 2 (opt-in): khi CỦNG CỐ trí nhớ, gọi LLM đề xuất nudge NÚM tính cách (rất nhỏ,
    # có biên). TỐN thêm 1 lượt LLM/lần củng cố -> chỉ bật với provider NHANH (Gemini).
    PERSONA_AUTO_TUNE = _get_bool("PERSONA_AUTO_TUNE", False)

    # --- MCP client (lịch/email qua MCP server) ---
    # Bật khi ĐÃ cài server MCP + cấp OAuth. MCP_COMMAND/MCP_ARGS = lệnh chạy server (stdio).
    MCP_ENABLED = _get_bool("MCP_ENABLED", False)
    MCP_COMMAND = _get("MCP_COMMAND", "")           # vd "npx" hoặc đường dẫn python của server
    MCP_ARGS = _get("MCP_ARGS", "")                 # vd "-y @some/google-workspace-mcp" (cách nhau bởi khoảng trắng)
    # Tiền tố tên tool của server (vd "gcal_") -> router thu hẹp case 'pim' theo tiền tố.
    # Rỗng = không thu hẹp (case pim dùng toàn bộ tool).
    MCP_TOOL_PREFIX = _get("MCP_TOOL_PREFIX", "")

    # --- Chủ động (proactive): bản tin sáng + theo dõi pin ---
    PROACTIVE_ENABLED = _get_bool("PROACTIVE_ENABLED", True)
    MORNING_BRIEF_TIME = _get("MORNING_BRIEF_TIME", "07:00")   # giờ đọc bản tin sáng (HH:MM)
    BATTERY_ALERT_THRESHOLD = _get_int("BATTERY_ALERT_THRESHOLD", 20)  # % pin nhắc cắm sạc

    # --- Việc cần làm (to-do) + Quy trình (routine) — local, bền vững ---
    # Rỗng = dùng file mặc định trong src/services/ (đã gitignore, dữ liệu cá nhân).
    TASKS_PATH = _get_path("TASKS_PATH")
    ROUTINES_PATH = _get_path("ROUTINES_PATH")
    SCHEDULER_DB_PATH = _get_path("SCHEDULER_DB_PATH", "data/scheduler.db")
    # Sổ danh bạ cục bộ (tên -> email) để soạn/gửi mail theo tên. Rỗng = file mặc định.
    CONTACTS_PATH = _get_path("CONTACTS_PATH")

    # --- Hồ sơ NGƯỜI DÙNG bền vững (tên, xưng hô, địa điểm mặc định...) ---
    # Rỗng = dùng vị trí mặc định components/user/user_data/profile.json. Đây là DỮ LIỆU
    # CÁ NHÂN -> đã gitignore, không commit.
    USER_PROFILE_PATH = _get_path("USER_PROFILE_PATH")

    # --- Gemini API (LLM_PROVIDER=gemini) — XOAY VÒNG model theo hạn mức free tier ---
    GEMINI_API_KEY = _get("GEMINI_API_KEY", "")
    # Danh sách model theo THỨ TỰ ưu tiên: "tên:RPM:RPD" cách nhau bởi dấu phẩy. Mỗi lượt
    # dùng model khả dụng đầu tiên; hết RPM chặn ~60s (rơi xuống model kế rồi tự quay lại),
    # hết RPD chặn tới hết ngày. RPM/RPD = 0 nghĩa là không giới hạn. ĐỔI tên model cho
    # khớp ID thật trong Google AI Studio nếu cần.
    # Mặc định dùng model KHẢ DỤNG cho key free tier mới (gemini-2.5-* đã bị chặn 404 cho
    # key mới -> loại bỏ để khỏi tốn round-trip lỗi). rpm/rpd=0 = không giới hạn chủ động,
    # dựa 429 thật. ĐỔI cho khớp hạn mức key của bạn nếu cần.
    GEMINI_MODELS = _get(
        "GEMINI_MODELS",
        "gemini-3.1-flash-lite:15:500,gemini-flash-lite-latest:0:0,gemini-flash-latest:0:0")
    # Timeout HTTP cho MỖI lần gọi model Gemini (cloud). Nhỏ hơn LLM_TURN_CAP_SECONDS (15s)
    # để nếu model đầu treo/chậm thì cắt sớm và vẫn kịp xoay sang model dự phòng trong lượt.
    GEMINI_REQUEST_TIMEOUT = _get_float("GEMINI_REQUEST_TIMEOUT", 7.0)
    # Thời gian (giây) tạm bỏ qua model Gemini sau lỗi 5xx/timeout/mạng (không phải 429).
    GEMINI_ERROR_COOLDOWN_SECONDS = _get_float("GEMINI_ERROR_COOLDOWN_SECONDS", 60.0)

    # --- OpenRouter API (LLM_PROVIDER=openrouter) ---
    OPENROUTER_API_KEY = _get("OPENROUTER_API_KEY", "")
    DEMO_MODEL = _get("DEMO_MODEL", "")
    OPENROUTER_MODEL = _get("OPENROUTER_MODEL", "") or DEMO_MODEL or "google/gemini-3.5-flash-lite"
    OPENROUTER_BASE_URL = _get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    OPENROUTER_REQUEST_TIMEOUT = _get_float("OPENROUTER_REQUEST_TIMEOUT", 15.0)
    # "price" = chọn provider rẻ nhất trên OpenRouter; để rỗng nếu muốn dùng mặc định,
    # hoặc "latency" / "throughput".
    OPENROUTER_PROVIDER_SORT = _get("OPENROUTER_PROVIDER_SORT", "price").strip().lower()

    # --- LLM local qua Ollama ---
    OLLAMA_URL = _get("OLLAMA_URL", "http://localhost:11434")
    # Model local cần hỗ trợ tool-calling (qwen2.5, llama3.1, mistral-nemo...)
    OLLAMA_MODEL = _get("OLLAMA_MODEL", "qwen2.5:3b-instruct")
    # Thời gian chờ tối đa (giây) mỗi lượt gọi model local. Model to (7B) chạy CPU có
    # thể lâu -> tăng nếu hay gặp 'Read timed out'; giảm nếu muốn bỏ sớm khi model treo.
    LLM_TIMEOUT = _get_int("LLM_TIMEOUT", 180)
    # Trần chờ model mỗi vòng của lượt Agent (R3.5): quá trần thì nói đã xử lý lâu, bỏ kết
    # quả đến muộn. Thấp hơn LLM_TIMEOUT (timeout HTTP) để lượt không treo hàng phút.
    LLM_TURN_CAP_SECONDS = _get_float("LLM_TURN_CAP_SECONDS", 15.0)
    # Deadline của lượt GIỌNG NÓI cho lệnh rủi ro cao (R3.4): model đề xuất tool lưu bền/
    # gửi ra ngoài sau mốc này thì hỏi xác nhận lại thay vì chạy.
    VOICE_DEADLINE_SECONDS = _get_float("VOICE_DEADLINE_SECONDS", 10)

    # --- Thời tiết (Open-Meteo) ---
    # Địa điểm mặc định khi người dùng hỏi "thời tiết hôm nay" mà không nói thành phố.
    WEATHER_DEFAULT_LOCATION = _get("WEATHER_DEFAULT_LOCATION", "Hà Nội")

    # --- Tìm web + đọc kết quả (qua extension Chrome đọc DOM) ---
    # Engine mặc định cho web_search_list: google | duckduckgo. Cần extension bật +
    # host_permissions cho miền tương ứng (xem chrome_extension/manifest.json).
    WEB_SEARCH_ENGINE = _get("WEB_SEARCH_ENGINE", "google")

    # --- Tra địa điểm ---
    # Nguồn dữ liệu đổi được bằng cấu hình để việc TỪ BỎ Maps là sửa một dòng,
    # không phải viết lại tính năng: maps (mặc định) | osm | places.
    PLACES_SOURCE = _get("PLACES_SOURCE", "maps")
    # 1 km -> khung 17z. Khung bản đồ quyết định lấy được cụm quán NÀO chứ không quyết
    # định lấy được nhiều hay ít (bảng kết quả luôn bị cắt ở vài mục). Khung rộng KHÔNG
    # cho nhiều lựa chọn hơn — nó chỉ giấu mất cụm quán ngay cạnh người dùng.
    PLACES_RADIUS_KM = _get_float("PLACES_RADIUS_KM", 1.0)    # ràng buộc cho "quanh đây"
    AREA_RADIUS_KM = _get_float("AREA_RADIUS_KM", 10.0)       # khi người dùng nêu khu vực
    PLACES_LIMIT = _get_int("PLACES_LIMIT", 3)     # số chỗ ĐỌC LÊN qua TTS
    PLACES_KEEP = _get_int("PLACES_KEEP", 8)       # số chỗ GIỮ trong phiên cho "mở cái thứ N"
    # Trọng số xếp hạng. Đổi trọng số KHÔNG được đổi hành vi LỌC CỨNG.
    PLACES_W_DISTANCE = _get_float("PLACES_W_DISTANCE", 0.35)
    PLACES_W_QUALITY = _get_float("PLACES_W_QUALITY", 0.35)
    PLACES_W_OPEN = _get_float("PLACES_W_OPEN", 0.20)
    PLACES_W_EVIDENCE = _get_float("PLACES_W_EVIDENCE", 0.10)
    LOCATION_PATH = _get_path("LOCATION_PATH")                 # rỗng = chỉ nhớ trong phiên

    # --- Claim cache của lane research (đọc web) ---
    # Nhớ LỜI CỦA TỪNG NGUỒN theo câu hỏi, không nhớ câu trả lời. Ba tác dụng: bỏ hẳn
    # phần đọc web khi hỏi lại trong cửa sổ tươi; GỘP nguồn giữa các lượt (tập kết quả
    # tìm kiếm vốn không ổn định); và còn cái để trả lời khi máy tìm kiếm chặn, kèm lời
    # nói rõ dữ liệu cũ bao lâu.
    RESEARCH_CACHE_PATH = _get_path("RESEARCH_CACHE_PATH")     # rỗng = <src>/research/data/claims.json
    RESEARCH_CACHE_ENABLED = _get_bool("RESEARCH_CACHE_ENABLED", True)
    RESEARCH_CACHE_FRESH_H = _get_int("RESEARCH_CACHE_FRESH_H", 24)
    # Hạn dùng lấy theo LỚP BIẾN ĐỘNG CHẬM NHẤT: thẩm mỹ của một quán đổi theo năm.
    # Giờ mở cửa/điểm số KHÔNG nằm trong này — chúng tra từ bản đồ lúc bấm vào thẻ.
    RESEARCH_CACHE_TTL_DAYS = _get_int("RESEARCH_CACHE_TTL_DAYS", 90)
    # Tìm kiếm URL cho lane research: Tầng 1 SearXNG local -> Tầng 2 Brave Search API.
    SEARXNG_URL = _get("SEARXNG_URL", "http://127.0.0.1:8080")
    BRAVE_API_KEY = _get("BRAVE_API_KEY", "")
    RESEARCH_SEARCH_TIMEOUT = _get_float("RESEARCH_SEARCH_TIMEOUT", 4.0)
    # Ngữ cảnh vị trí THÔ được phép bơm vào prompt: province | district | none.
    # Mặc định 'none': tầng tool đã giải '@current' thành toạ độ nên LLM không cần biết.
    LOCATION_LLM_GRANULARITY = _get("LOCATION_LLM_GRANULARITY", "none")

    # --- Logging ---
    LOG_LEVEL = _get("LOG_LEVEL", "INFO")

    # File log CỦA LOGGER, có xoay vòng. KHÁC `assistant.log` ở gốc repo và cố ý không
    # trỏ vào đó: `assistant.log` là chỗ `launch_assistant.vbs` đổ stdout+stderr bằng
    # `>` — hai cơ chế cùng mở một file sẽ chèn lẫn nhau. Hai file hai việc:
    #   assistant.log  = đúng những gì màn hình vừa hiện (có cả print()), GHI ĐÈ mỗi lần chạy
    #   logs/app.log   = lịch sử của logger, SỐNG QUA nhiều lần chạy, có trần dung lượng
    # Chạy `python app.py` từ terminal thì chỉ file thứ hai có. Đặt rỗng để tắt hẳn.
    LOG_FILE = _get_path("LOG_FILE", "logs/app.log")
    # 2 MB × (1 + 3 bản lưu) = 8 MB trần, ~29 phiên ở mức 273 KB/phiên đo được 2026-08-28.
    LOG_MAX_BYTES = _get_int("LOG_MAX_BYTES", 2_000_000)
    LOG_BACKUP_COUNT = _get_int("LOG_BACKUP_COUNT", 3)

    # Nhật ký KẾT QUẢ mỗi lượt (`memory/outcomes.py`) — nguyên liệu để đo trợ lý có khá
    # lên không. Khi SQLite bật, đường dẫn này là nguồn import legacy + fallback khẩn cấp;
    # không dual-write lúc DB bình thường. Chứa nguyên văn câu người dùng nói, local-only.
    # Rỗng = tắt hẳn outcome recording ở cả DB lẫn file.
    OUTCOMES_FILE = _get_path("OUTCOMES_FILE", "logs/outcomes.jsonl")
    OUTCOMES_MAX_BYTES = _get_int("OUTCOMES_MAX_BYTES", 1_000_000)
    # Outcome hợp đồng R1 (R1.4): một dòng mỗi task trong SQLite, KHÔNG có câu người dùng
    # hay câu trả lời, giữ 90 ngày. Đặt false để rollback; guard R0 vẫn giữ nguyên.
    TASK_OUTCOMES_ENABLED = _get_bool("TASK_OUTCOMES_ENABLED", True)

    def use_router(self) -> bool:
        """Lượt này có chạy router không. Tính lúc gọi vì 'auto' phụ thuộc LLM_PROVIDER."""
        if self.ROUTER_MODE == "on":
            return True
        if self.ROUTER_MODE == "off":
            return False
        return (self.LLM_PROVIDER or "").strip().lower() not in STRONG_PROVIDERS

    def surface_mode(self) -> str:
        """Bề mặt tool cho phiên này: "router" | "indexed" | "all". MỘT chỗ quyết định.

        Gộp `ROUTER_MODE` và `TOOL_SURFACE` vào một hàm vì cả ba lựa chọn đều là cài đặt
        của CÙNG một hợp đồng `select()` — chỉ được chọn một. Để hai cờ tự quyết riêng thì
        có lúc cả hai cùng "bật" và nơi gọi phải tự bịa thứ tự ưu tiên.

        Luật: đặt tường minh thì thắng đặt tự động. `TOOL_SURFACE=indexed` là một lời yêu
        cầu rõ ràng, nên nó vượt cả `ROUTER_MODE=auto` — còn `ROUTER_MODE=on` vẫn thắng
        `TOOL_SURFACE=auto` theo đúng lý lẽ đó.

        `auto` hiện quy về `all` cho mọi provider mạnh; lý do bằng số ở khối chú thích của
        `TOOL_SURFACE`. Giữ ba giá trị chứ không xoá bớt vì `auto` là chỗ ghi câu trả lời
        ĐANG ĐÚNG — số đo đổi thì sửa đúng một hàm này.
        """
        if self.TOOL_SURFACE == "semantic_indexed":
            return "semantic_indexed"
        if self.TOOL_SURFACE == "indexed":
            return "indexed"
        if self.use_router():
            return "router"
        return "all"


# Instance dùng chung toàn dự án
config = Config()
