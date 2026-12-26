# Changelog

Mọi thay đổi đáng chú ý của dự án **Alice — Trợ lý ảo tiếng Việt cho Windows** đều được ghi nhận trong tài liệu này.

Định dạng tuân theo chuẩn [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) và quy ước đánh số phiên bản tuân theo [Semantic Versioning (SemVer)](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.0] - 2026-12-26

Bản phát hành chính thức **Alice v1.0.0**, tổng hợp toàn bộ nâng cấp từ mốc [`Beta`](#beta---2026-12-11) về kiến trúc nền tảng, khả năng tự suy luận, theo dõi nền, bảo mật và pipeline giọng nói phần cứng.

### Added

- **Cơ chế tự suy luận thích ứng cho LLM**:
  - Hỗ trợ điều chỉnh mức độ suy nghĩ theo từng dòng model Gemini và Claude; tự động tăng độ sâu suy luận khi gặp lỗi công cụ hoặc thông tin mâu thuẫn và tự thử lại khi chạm giới hạn token.
  - Cố định ngữ cảnh môi trường trong từng lượt thoại, giới hạn số bước tra cứu chỉ đọc, phát hiện lặp thao tác và tự ghi nhận các khoảng trống năng lực chưa có công cụ hỗ trợ.
  - Bổ sung kết nối nhà cung cấp OpenRouter và hỗ trợ cấu hình máy tìm kiếm cục bộ SearXNG.
- **Đọc tài liệu cục bộ có kiểm soát**:
  - Cho phép liệt kê và đọc nội dung tệp văn bản, PDF và DOCX trên máy tính của người dùng.
- **Theo dõi nền & Bảng điều phối hợp nhất**:
  - Bổ sung cơ chế theo dõi sự kiện nền hai tầng có giới hạn thời gian kiểm tra tầng đầu, lưu trạng thái bền vững trên SQLite.
  - Ra mắt bảng thông báo hợp nhất (Universal Hub) gom tập trung các phát hiện từ theo dõi nền và đề xuất tự động để người dùng xem và xác nhận trực tiếp.
- **Lập lịch thông minh hơn**:
  - Cảnh báo sớm rủi ro mềm khi khung giờ đặt lịch nằm quá sát các sự kiện kề cận.
  - Tổng hợp lịch trình từ nhiều nguồn và hỗ trợ thêm mục tiêu dài hạn chạy nền cùng hành động hẹn giờ tự thực thi một lần.
- **Pipeline giọng nói ESP32 & xử lý âm thanh đầu vào**:
  - Hỗ trợ nhận âm thanh trực tiếp qua WebSocket từ thiết bị ESP32 kèm bộ đệm chống tràn và tự phục hồi kết nối.
  - Tích hợp giải mã đầu-cuối AES-256-GCM cho luồng âm thanh truyền từ ESP32.
  - Bổ sung bộ lọc thông cao, khử ồn thời gian thực GTCRN, chuyển bộ phát hiện tiếng nói mặc định sang Silero VAD và thêm xác thực người nói bằng giọng mẫu để lọc tạp âm truyền hình/video.
- **Kiến trúc nền tảng & vận hành tin cậy**:
  - Tách riêng tầng điều phối chạy nền gồm điều phối kênh âm thanh, phân phối thông báo chủ động ưu tiên không tốn LLM, hàng đợi lệnh giao diện không chặn luồng chính, giám sát tắt ứng dụng trong thời hạn cố định và theo dõi trạng thái ngữ cảnh theo mốc.
  - Đưa toàn bộ lời gọi mô hình về một cổng tập trung tách riêng luồng tương tác, tác vụ nhỏ và tác vụ nền có giới hạn ngân sách hằng ngày.
  - Bổ sung cơ chế đồng thuận tự nguyện đóng mặc định kèm công tắc bật/tắt trực tiếp trên bảng điều khiển và quy trình duyệt đề xuất nền qua giao diện.
  - Bổ sung lớp chọn công cụ theo ngữ nghĩa (Semantic Router) chạy cục bộ bằng ONNX cùng bộ đánh giá chất lượng và bộ kiểm tra tự động khóa nguyên tắc kiến trúc (YAGNI → KISS → DRY).

### Changed

- Hợp nhất toàn bộ lịch nhắc và danh sách việc cần làm về một kho SQLite duy nhất thay cho các tệp JSON rời rạc.
- Nâng cấp cấu trúc cơ sở dữ liệu nội bộ qua nhiều phiên bản có tự động sao lưu trước khi di trú, hỗ trợ kiểm soát ghi đồng thời và tách việc tổng hợp trí nhớ sang lúc hệ thống nhàn rỗi để không làm chậm hội thoại.
- Tái cấu trúc và chia nhỏ các thành phần trung tâm (lõi tác nhân, khởi tạo ứng dụng, giao diện, bộ thu âm và cầu nối lịch) nhằm giữ mã nguồn gọn và dễ bảo trì lâu dài.
- Bổ sung các gói phụ thuộc tùy chọn cho pipeline giọng nói mới và đọc tài liệu PDF/DOCX.
- Mở rộng bộ kiểm thử tự động từ hơn 1.900 lên 2.360 bài kiểm thử, bao phủ kiểm thử hợp đồng camera, bảo mật tệp cục bộ, lõi suy luận, theo dõi nền, mã hóa giọng nói và quy tắc kiến trúc.

### Removed

- Gỡ bỏ bộ lập lịch và kho việc cần làm lưu bằng tệp JSON cũ sau khi hoàn tất hợp nhất sang SQLite.
- Loại bỏ cơ chế đếm lùi đánh dấu ngữ cảnh nhiễu cũ trong lõi tác nhân để chuyển hẳn sang cơ chế theo dõi độ tin cậy nguồn dữ liệu.

### Fixed

- Bộ nhắc lịch khi bật chế độ không làm phiền (DND) tự động ghi nhận lý do nhỡ, chờ hết DND và phát bù có giãn cách an toàn, tránh bắn trùng.
- Cải thiện độ ổn định của bộ hẹn giờ điều hòa IoT (chờ phản hồi xác nhận và thử lại tối đa 3 lần), tách thống kê chăm sóc hằng ngày theo phiên, tăng cường kiểm tra dữ liệu trước khi gửi email và tối ưu hiệu năng xử lý camera.
- Khắc phục các lỗi rò rỉ dữ liệu đánh giá và chuẩn hóa văn bản tiếng Việt trong quy trình huấn luyện bộ định tuyến ngữ nghĩa.
- Khắc phục cơ chế kiểm tra đầu ra lịch trình để bảo toàn cảnh báo lịch sát giờ, đồng thời áp dụng đúng giới hạn số vòng suy luận trên lượt thoại giọng nói.

### Security

- **Chống dẫn dụ lệnh & lạm quyền khi hẹn giờ**: theo dõi nguồn gốc và độ tin cậy của dữ liệu trong toàn bộ hội thoại; cô lập tác vụ hẹn giờ tự thực thi trên bộ nhớ tạm rỗng và đóng băng ý định đã xác nhận bằng chữ ký SHA-256 chạy không qua LLM.
- **Bảo vệ ranh giới dữ liệu đám mây**: phát hiện mâu thuẫn thông tin và lọc bỏ dữ liệu nhạy cảm hoặc sự thật đã bị phủ định trước khi gửi ngữ cảnh trí nhớ ra ngoài máy.
- **Bảo vệ quyền đọc tệp cục bộ**: chặn đường dẫn mạng, đường dẫn thiết bị, luồng dữ liệu ẩn của hệ thống tệp, liên kết tượng trưng vượt phạm vi và danh sách tệp nhạy cảm; yêu cầu nằm trong thư mục được cấp phép kèm xác thực người dùng đang ngồi trước camera.
- **Kiểm soát tác vụ nền & giao diện hợp nhất**: giới hạn danh sách công cụ chỉ đọc cho theo dõi nền, chặn khởi tạo từ ngữ cảnh kém tin cậy, làm sạch ký tự điều khiển chống giả mạo hành động hiển thị và chỉ cho phép duyệt đề xuất nền trực tiếp trên giao diện.
- **Bảo mật kênh âm thanh ESP32**: áp dụng mã hóa đầu-cuối AES-256-GCM (tự từ chối khóa không hợp lệ và ngắt kết nối khi lỗi giải mã liên tiếp) kết hợp xác thực giọng nói chủ máy trước khi nhận dạng lệnh.

## [Beta] - 2026-12-11

Mốc nền **Alice Beta** trên nhánh `main` (tag `Beta`) trước đợt nâng cấp kiến trúc v1.0.0:

- Trợ lý ảo tiếng Việt cho Windows hoạt động theo mô hình LLM tự gọi công cụ (Gemini, Claude, Ollama) kết hợp lệnh nhanh không tốn lượt gọi mô hình và avatar đổi biểu cảm theo tâm trạng.
- Hỗ trợ điều khiển hệ thống Windows, tìm kiếm web và YouTube, nghiên cứu địa điểm đa nguồn, điều khiển trình duyệt Chrome, quản lý Gmail và Lịch Google cục bộ, lập lịch nhận thức ngữ cảnh, kết nối thiết bị IoT (MQTT), cảm biến Camera AI chạy cục bộ, trí nhớ hai tầng, nhân cách tùy chỉnh và đọc bằng giọng clone.
- Trang bị cổng xác nhận bằng mã nguồn cho hành động rủi ro, đánh dấu nội dung bên ngoài không tin cậy và hơn 1.900 bài kiểm thử tự động trên Windows CI.

[Unreleased]: https://github.com/MT-Espoir/VirtualAssistant/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/MT-Espoir/VirtualAssistant/compare/Beta...v1.0.0
[Beta]: https://github.com/MT-Espoir/VirtualAssistant/releases/tag/Beta
