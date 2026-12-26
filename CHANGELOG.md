# Changelog

Mọi thay đổi đáng chú ý của dự án **Alice — Trợ lý ảo tiếng Việt cho Windows** đều được ghi nhận trong tài liệu này.

Định dạng tài liệu tuân theo chuẩn [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) và quy ước đánh số phiên bản tuân theo [Semantic Versioning (SemVer)](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.0] - 2026-12-26

Bản phát hành chính thức **Alice v1.0.0**, hợp nhất toàn bộ nâng cấp kiến trúc **Cognitive Backbone**, cơ chế **tự suy luận thích ứng**, **theo dõi nền & Universal Hub**, **đọc tài liệu cục bộ an toàn**, **Semantic Router v2** và **pipeline giọng nói ESP32 E2EE** kể từ mốc [`Beta`](#beta---2026-12-11).

### Added

- **Lõi tự suy luận thích ứng & tầng Thinking cho LLM**:
  - Hỗ trợ ngân sách/mức suy nghĩ (`thinking_budget`, `thinking_level`, Claude `adaptive` + `display: summarized` và `output_config.effort`) theo từng dòng model Gemini và Claude; tự động nâng mức suy nghĩ khi xuất hiện tín hiệu lỗi hoặc mâu thuẫn và tự thử lại khi chạm trần token (`src/llm/thinking.py`, `src/utils/reasoning_config.py`).
  - Đóng băng ngữ cảnh môi trường theo từng lượt thoại (`SituationState.ambient_dict`), giới hạn bước chỉ đọc, phát hiện lặp gọi công cụ và tự động phát hiện/xác minh khoảng trống năng lực (`#gap:`) ghi nhận ra nhật ký có giới hạn (`src/agent/reasoning.py`).
  - Chuẩn hóa kết quả `ActionResult` với lý do `unsupported_format`, trường `llm_context` và cờ `untrusted_output`; hỗ trợ ghi vết suy luận chi tiết trên Debug Panel mà vẫn giữ ổn định tiền tố prompt (KV cache).
  - Hỗ trợ thêm nhà cung cấp **OpenRouter** (`src/llm/openrouter.py`) và cấu hình mẫu **SearXNG** chạy cục bộ (`packaging/searxng/`).
- **Cổng đọc tài liệu cục bộ an toàn (`files`)**:
  - Thêm nhóm công cụ liệt kê và đọc tài liệu cục bộ (`list_local_files`, `read_pdf_file`, `read_document_file`) hỗ trợ `.pdf`, `.docx` và văn bản thuần (`src/features/files/`).
- **Hệ thống theo dõi nền (`Standing Watch`) & Bảng điều phối hợp nhất (`Universal Hub Panel`)**:
  - Thêm dịch vụ theo dõi nền 2 tầng (`src/services/watch_service.py`) và công cụ `manage_watch` (`src/features/watch/`) với giới hạn thời gian tầng 1 (`5.0s`), lưu ý định đóng băng bằng SHA-256 trên kho tách biệt `watch_store` (SQLite phiên bản 7).
  - Xây dựng **Universal Hub Panel** (`src/ui/hub.py`, `src/utils/hub_sanitize.py`) hiển thị hợp nhất các phát hiện từ theo dõi nền và đồng bộ đề xuất nền để người dùng xác nhận/xử lý trực tiếp.
- **Cảnh báo lịch sát giờ & tổng hợp lịch đa nguồn**:
  - Phát hiện sự kiện kề cận (`nearby_events`) và cảnh báo rủi ro mềm trước khi xác nhận đặt lịch (`src/scheduler/conflicts.py`).
  - Tách bộ tổng hợp lịch đa nguồn (`src/scheduler/calendar_sources.py`), `SchedulerHudController` và `SchedulerTurnGuard`.
  - Mở rộng `SchedulerStore` lên phiên bản 3 → 5 hỗ trợ mục `ACTION` tự thực thi đơn phát nguyên tử và mục tiêu `GOAL` chạy nền không chặn khe lịch.
- **Pipeline giọng nói ESP32 WebSocket & bảo vệ đầu vào âm thanh**:
  - Đầu nhận âm thanh WebSocket raw binary PCM 16 kHz (`src/voice/ws_audio_source.py`) tương thích ESP32 + INMP441, hỗ trợ ring buffer chống tràn, căn chỉnh byte `int16`, xác thực token/đường dẫn và tự khôi phục khi reconnect.
  - Giải mã đầu-cuối **AES-256-GCM (E2EE)** (`src/voice/audio_e2ee.py`) khớp `mbedtls` phía ESP32 qua biến cấu hình `WS_AUDIO_E2EE_KEY`.
  - Bộ lọc thông cao `HighPassFilter` 90 Hz (`src/voice/audio_filters.py`), khử ồn streaming **GTCRN 16 kHz ONNX** (`src/voice/denoiser.py`), chuyển bộ VAD mặc định sang **Silero VAD ONNX** (`src/voice/silero_vad.py`, tự fallback về RMS) và xác thực người nói **Sherpa-ONNX** (`src/voice/speaker_verifier.py`) kèm công cụ đăng ký giọng (`scripts/enroll_speaker.py`).
- **Kiến trúc Cognitive Backbone & nền tảng vận hành**:
  - Tách trọn vẹn tầng `src/runtime/`: `AudioChannelArbiter` (đồng bộ listening/speaking bằng `Condition`), `AttentionDispatcher` hai tầng ưu tiên nhánh 0-LLM, `UiCommandQueue` không chặn luồng chính, `LifecycleSupervisor` (giới hạn tắt trong 5 giây, không gọi LLM khi thoát), `SituationState` phẳng theo mốc epoch và bộ đánh giá chế độ theo dõi 50 phiên (`src/evals/shadow_mode.py`).
  - Tạo cổng `LLMGateway` (`src/llm/gateway.py`) tách 3 làn `interactive`, `micro`, `background` có hủy streaming và kiểm soát ngân sách nền hằng ngày.
  - Xây dựng cơ chế đồng thuận tự nguyện đóng an toàn (`src/utils/consent.py`), 4 công tắc đồng thuận trực tiếp trên Control Panel, hàng đợi đề xuất nền `ProposalBox` (`src/services/proposals.py`) và dịch vụ tác vụ nền khi rảnh (`src/services/background_jobs.py`).
  - Tích hợp bề mặt `SemanticIndexedTools` (`TOOL_SURFACE=semantic_indexed`), bộ mã hóa ONNX (`src/agent/semantic_encoder.py`), pipeline huấn luyện/đánh giá `ml/semantic_router/` v2 (tập train khóa, audit CLI chống rò rỉ, mô phỏng nhiễu STT) và mở rộng eval harness hỗ trợ `expect_any`.
  - Bổ sung bộ kiểm tra kiến trúc tự động (`tests/test_architecture_guardrails.py`) khóa nguyên tắc **YAGNI → KISS → DRY** (giới hạn LOC, chiều import một chiều 6 tầng, một cổng LLM/tool, ngân sách thread/queue và bảng đóng các loại Attention).

### Changed

- Hợp nhất toàn bộ lịch nhắc và danh sách việc cần làm sang SQLite (`SchedulerStore`), thay thế hoàn toàn luồng lưu trữ JSON rời rạc trước đây.
- Nâng cấp `LocalDatabase` từ schema phiên bản 5 lên phiên bản 6 và 7 (tự sao lưu trước di trú, cột tin cậy nguồn gốc, kiểm soát CAS, bảo vệ sự thật người dùng nêu trực tiếp, tách củng cố trí nhớ khi rảnh ra ngoài giao dịch DB và tích hợp kho `watch_store`).
- Tái cấu trúc và tách module cho các tệp trung tâm (`agent.py`, `app.py`, `avatar.py`, `recorder.py`, `alice_bridge.py`) sang `turn_helpers.py`, `app_wiring.py`, `app_proactive.py`, `schedule_dialogs.py`, `audio_filters.py` và `hub_sanitize.py` để giữ mã nguồn gọn và đạt chuẩn guardrails.
- Bổ sung phụ thuộc tùy chọn vào `src/requirements.txt` cho pipeline giọng nói mới và đọc tài liệu (`onnxruntime`, `silero-vad`, `sherpa-onnx`, `cryptography`, `PyMuPDF`, `python-docx`).
- Mở rộng bộ kiểm thử tự động từ **1.900+** (bản `Beta`) lên **2.360 test**, bao phủ contract test cho `CameraService`, bảo mật file cục bộ, lõi suy luận, Standing Watch/Hub, E2EE/VAD/xác thực người nói và guardrails kiến trúc.

### Removed

- Xóa bỏ bộ lập lịch và kho việc cần làm dựa trên JSON cũ (`src/services/scheduler.py`, `src/services/tasks.py`) sau khi hoàn tất hợp nhất sang SQLite.
- Gỡ bỏ cơ chế đếm lùi nhiễm ngữ cảnh cũ trong `Agent` để chuyển hoàn toàn sang theo dõi nguồn gốc `source_trust` / `tainted` đóng an toàn.

### Fixed

- `ReminderEngine` khi bật chế độ không làm phiền (DND): bổ sung `next_attempt_utc` và `missed_reason`, tự động phát bù sau DND với backoff 60 giây, tách lý do nhỡ (`dnd`/`offline`) và kiểm soát CAS chống bắn trùng.
- Cải thiện độ tin cậy thiết bị và dịch vụ: bộ hẹn giờ tắt điều hòa IoT chờ ACK và thử lại tối đa 3 lần trước khi cảnh báo trạng thái không xác định; tách đóng góp SALM hằng ngày theo `session_id`; tăng cường kiểm tra dữ liệu gửi email; gộp routine và tối ưu hiệu năng camera.
- Vá các lỗi rò rỉ dữ liệu đánh giá, chuẩn hóa dấu câu/tiểu từ và bảo toàn trường eval v1 trong bộ kiểm định `semantic-router` v2.
- Khắc phục `SchedulerTurnGuard` để giữ nguyên cảnh báo rủi ro mềm về mốc giờ lịch kề cận; xử lý đúng `tool.destructive` dạng callable và áp dụng đúng giới hạn vòng lặp suy luận trên lượt thoại giọng nói.

### Security

- **Chống lỗ hổng confused-deputy & nhiễm ngữ cảnh**: theo dõi vết nguồn dữ liệu (`source_trust`, `tainted`) trên `ShortTermMemory` và `Message`; cô lập phiên `scheduled_do` trên STM rỗng và đóng băng ý định hẹn giờ đã xác nhận bằng chữ ký **SHA-256** (`frozen_intent`) chạy không qua LLM.
- **Bảo vệ ranh giới dữ liệu đám mây**: bổ sung bộ phát hiện mâu thuẫn và lọc chiếu trí nhớ (`src/memory/projection.py`) ngăn sự thật đã bị phủ định hoặc dữ liệu nội bộ/nhạy cảm rời khỏi máy.
- **Cứng hóa cổng đọc file cục bộ**: chặn từ trước khi phân giải đối với đường dẫn UNC, device path, NTFS ADS, ký tự null, symlink thoát vùng và danh sách file nhạy cảm (`.env`, khóa bí mật, cơ sở dữ liệu); bắt buộc nằm trong thư mục được người dùng duyệt kèm xác thực hiện diện camera chống TOCTOU và gắn nhãn dữ liệu không tin cậy.
- **Bảo vệ Standing Watch & Universal Hub**: từ chối mặc định nguồn không xác định trong `ToolRegistry`, khóa danh sách công cụ chỉ đọc cho `standing_watch`, chặn tạo watch từ ngữ cảnh bị taint, làm sạch ký tự bidi/điều khiển chống giả mạo nút hành động trên Hub và chỉ cho phép duyệt đề xuất nền từ giao diện (từ chối duyệt bằng giọng nói).
- **Bảo mật luồng giọng nói ESP32**: mã hóa đầu-cuối AES-256-GCM (từ chối khóa toàn `0x00`, tự đóng kết nối mã `1008` khi lỗi giải mã liên tiếp) kết hợp xác thực người nói Sherpa-ONNX trước STT để chặn tiếng TV/video kích hoạt lệnh giả.

## [Beta] - 2026-12-11

Mốc nền **Alice Beta** trên nhánh `main` (tag `Beta`) trước đợt nâng cấp kiến trúc v1.0.0:

- Trợ lý ảo tiếng Việt cho Windows chạy theo kiến trúc LLM tool-calling (Gemini / Claude / Ollama) kèm lệnh nhanh không tốn LLM và avatar biểu cảm theo tâm trạng.
- Hỗ trợ điều khiển hệ thống Windows, tìm kiếm web & YouTube, nghiên cứu địa điểm đa nguồn, cầu nối Chrome extension, Gmail & Lịch Google qua MCP cục bộ, Context-Aware Scheduling Core, IoT Gateway (MQTT), Camera AI cục bộ (hiện diện, cử chỉ tay, khuôn mặt DPAPI), trí nhớ hai tầng, nhân cách tùy chỉnh và giọng clone VieNeu-TTS.
- Cổng xác nhận hành động rủi ro bằng code, đánh dấu nội dung ngoài không tin cậy và hơn 1.900 bài kiểm thử tự động chạy trên Windows CI.

[Unreleased]: https://github.com/MT-Espoir/VirtualAssistant/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/MT-Espoir/VirtualAssistant/compare/Beta...v1.0.0
[Beta]: https://github.com/MT-Espoir/VirtualAssistant/releases/tag/Beta
