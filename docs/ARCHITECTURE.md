# Kiến trúc hệ thống — Lumi AI

> Tài liệu này trình bày bức tranh kiến trúc cấp cao của **Lumi AI** — trợ lý desktop cá nhân trên Windows bằng tiếng Việt — dành cho người đọc bên ngoài, cộng tác viên mới và nhà tuyển dụng. Có thể nắm trọn thiết kế cốt lõi trong khoảng 3–5 phút.

## Mục lục

- [1. Tổng quan & Triết lý thiết kế](#1-tổng-quan--triết-lý-thiết-kế)
- [2. Hành trình một yêu cầu](#2-hành-trình-một-yêu-cầu)
- [3. Các trụ cột hệ thống](#3-các-trụ-cột-hệ-thống)
- [4. Phân lớp cấp cao](#4-phân-lớp-cấp-cao)
- [5. Các đánh đổi thiết kế đáng chú ý](#5-các-đánh-đổi-thiết-kế-đáng-chú-ý)
- [Danh sách sơ đồ](#danh-sách-sơ-đồ)

---

## 1. Tổng quan & Triết lý thiết kế

**Lumi AI** là trợ lý cá nhân đa phương thức (giọng nói + văn bản) chạy trên Windows, có khả năng ghi nhớ ngữ cảnh dài hạn, chăm sóc nhịp làm việc cục bộ và điều phối hơn 60 công cụ tích hợp sẵn — từ điều khiển hệ thống, đọc tài liệu, dịch màn hình đến lịch hẹn, web, Google cá nhân, Camera AI và IoT.

Kiến trúc xoay quanh **5 triết lý cốt lõi**:

1. **Lõi thuần tách biệt I/O:** Tầng suy luận và điều phối không phụ thuộc trực tiếp vào thư viện giao diện (Tkinter), thu phát âm thanh (PyAudio) hay SDK của từng nhà cung cấp AI. Mọi giao tiếp đi qua hợp đồng rõ ràng và bus sự kiện.
2. **Hai mặt phẳng điều phối (Dual-Plane):** Tương tác trực tiếp của người dùng (làn ưu tiên cao) luôn được bảo vệ về độ trễ và có quyền ngắt các tác vụ nền bất cứ lúc nào.
3. **Tính năng dạng mô-đun tự suy giảm an toàn:** Mỗi nhóm tính năng tự đóng gói công cụ, mô tả hướng dẫn và nhánh phản xạ nhanh. Khi thiếu khóa API, phần cứng hoặc dịch vụ phụ, chỉ đúng tính năng đó tạm nghỉ mà không kéo sập toàn ứng dụng.
4. **An toàn bằng mã nguồn, không chỉ bằng prompt:** Mọi thao tác rủi ro, phạm vi đọc tệp, dữ liệu từ bên ngoài và xác nhận người dùng đều được thực thi tất định ở tầng điều phối.
5. **Local-First & Riêng tư mặc định:** Trí nhớ, lịch hẹn, thống kê hoạt động và dữ liệu cảm biến nằm trên máy tính của bạn; các quyền nhạy cảm (dịch màn hình, Gmail/Lịch Google, gợi ý khuôn mặt, học nền) đều tắt sẵn cho tới khi bạn chủ động bật.

![Toàn cảnh hệ thống và Ranh giới Cục bộ / Đám mây](../assets/system_context.svg)

*Nguồn chỉnh sửa:* [`assets/diagrams/system_context.drawio`](../assets/diagrams/system_context.drawio)

---

## 2. Hành trình một yêu cầu

Một yêu cầu từ giọng nói hay văn bản đều đi qua **một đường ống hợp nhất** để đảm bảo thứ tự xử lý, khả năng hủy giữa chừng và tính nhất quán của hội thoại.

- **Bước 1 — Tiếp nhận hợp nhất:**
  - *Giọng nói:* Micro máy tính (hoặc micro không dây ESP32 mã hóa đầu-cuối) đi qua lọc nhiễu và phát hiện tiếng nói, rồi tới nhận dạng giọng nói (trực tuyến hoặc Whisper ngoại tuyến) kèm sửa lỗi phiên âm và đánh giá độ tin cậy, trước khi qua bộ lọc từ khóa đánh thức hoặc cửa sổ nối lời 10 giây.
  - *Văn bản:* Thanh lệnh nhanh (`Alt+Space`) hỗ trợ gõ tiếng Việt và chế độ Im lặng (chỉ hiện chữ, không phát loa).
  - Cả hai nguồn hội tụ về **một làn điều phối đơn (`TurnController`)** có cơ chế hủy cộng tác và giữ trạng thái bán song công (không tự nghe lại tiếng loa của chính mình).
- **Bước 2 — Nhánh phản xạ tức thì (0-LLM Fast-Path):**
  - Các lệnh quen thuộc và tất định (âm lượng, media, sắp xếp cửa sổ, tắt webcam tức thì, đổi chế độ/phong cách, mở bảng điều khiển) được thực thi ngay mà không tốn lượt gọi AI.
- **Bước 3 — Nhánh suy luận & gọi công cụ (Agent Loop):**
  - Bộ chọn bề mặt công cụ quyết định tập công cụ phù hợp với năng lực mô hình AI hiện tại.
  - System prompt được ghép theo thứ tự từ phần ổn định đến phần biến động nhằm tối ưu bộ nhớ đệm ngữ cảnh (KV-cache).
  - Yêu cầu đi qua **`LLMGateway`** duy nhất (Gemini, Ollama, Claude hoặc OpenRouter).
  - Mọi lệnh thực thi công cụ phải qua **`ToolRegistry`**: kiểm tra cổng rủi ro, phạm vi thư mục cấp phép và nguồn dữ liệu; nếu thao tác nhạy cảm hoặc cần xem trước thì mở **khe xác nhận duy nhất** (hết hạn sau 60 giây).
  - Nội dung thu về từ bên ngoài (web, email, màn hình) được gắn nhãn dữ liệu không tin cậy trước khi đưa ngược lại cho mô hình; kết quả hành động trả về dưới hợp đồng có trạng thái kiểm chứng rõ ràng (`ActionResult`).
- **Bước 4 — Phản hồi & Học ngữ cảnh:**
  - Câu trả lời đầu tiên được phát ngay theo luồng sang bộ tổng hợp giọng nói (Streaming TTS) hoặc hiển thị trên khung hội thoại, đồng thời cập nhật tâm trạng và biểu cảm avatar.
  - Cuối lượt, hội thoại được ghi vào bộ nhớ ngắn hạn và định kỳ trích lọc các sự thật có bằng chứng sang trí nhớ dài hạn cục bộ.

![Vòng đời một yêu cầu](../assets/request_flow.svg)

*Nguồn chỉnh sửa:* [`assets/diagrams/request_flow.drawio`](../assets/diagrams/request_flow.drawio)

---

## 3. Các trụ cột hệ thống

### 3.1. Điều phối Thời gian thực & Cổng Mô hình AI

- **`TurnController`:** Giữ một làn tương tác duy nhất, một khe xác nhận duy nhất và cơ chế hủy cộng tác giúp người dùng cắt ngang hoặc đổi lệnh ngay lập tức mà không gây xung đột trạng thái.
- **`AudioChannelArbiter`:** Điều phối âm thanh bán song công giữa thu âm và phát giọng nói theo luồng, tránh chồng tiếng hoặc vòng lặp tự nghe.
- **`AttentionDispatcher`:** Phân phối thông báo chủ động không tốn lượt AI, tự nhường khi người dùng đang họp, bật toàn màn hình hoặc bật Không làm phiền (DND).
- **`LLMGateway`:** Điểm vào duy nhất cho mọi nhà cung cấp AI (Gemini, Ollama, Claude, OpenRouter), tự xoay vòng mô hình Gemini khi chạm hạn mức, hỗ trợ streaming và tách biệt hoàn toàn làn gọi nền khỏi làn tương tác chính.

![Pipeline Nhận diện và Xử lý Giọng nói](../assets/voice_pipeline.svg)

*Nguồn chỉnh sửa:* [`assets/diagrams/voice_pipeline.drawio`](../assets/diagrams/voice_pipeline.drawio)

### 3.2. Trí nhớ đa tầng, Cá nhân hóa & Nhịp sống cục bộ

- **Trí nhớ phân tầng:** Hội thoại tạm nằm trong bộ nhớ ngắn hạn; định kỳ, hệ thống củng cố các thông tin có bằng chứng (sở thích, thói quen, sự kiện có thời hạn) vào SQLite WAL để biết việc đã qua/sắp tới và hỗ trợ quên/xuất/xóa sạch.
- **Nhân cách & Tâm trạng tất định:** Tính cách trợ lý được mô hình hóa bằng tập tham số có biên an toàn, điều chỉnh mượt theo lời người dùng và đồng bộ với tâm trạng phiên để dẫn biểu cảm avatar.
- **Chăm sóc nhịp sống & Thống kê cục bộ:** Tự nhận biết bối cảnh làm việc (họp, toàn màn hình, phát media) để nhắc nghỉ đúng lúc và tổng hợp thống kê sử dụng ứng dụng theo ngày/tuần/tháng — tuyệt đối không lưu URL hay tiêu đề cửa sổ.
- **Lịch thông minh & Giám sát nền:** Tách bạch rõ *nhắc nhở thuần túy* với *lịch hẹn tự thực thi cô lập*; theo dõi nền chỉ đọc gom kết quả và đề xuất cần duyệt về Trung tâm thông tin (`Ctrl+Shift+H`).

### 3.3. An toàn nhiều lớp & Kết quả có bằng chứng

- **Cổng xác nhận bắt buộc:** Mọi thao tác không thể đảo ngược hoặc nhạy cảm (đóng ứng dụng/tiến trình, điều khiển nguồn, đóng tab Chrome theo danh sách khóa 1 lần, gửi email có bảng xem trước, truy cập ngoài thư mục cấp phép, hoặc nhận dạng giọng nói có độ tin cậy dưới 0,70) đều dừng lại xin xác nhận rõ ràng (hết hạn sau 60 giây).
- **Chống prompt injection:** Dữ liệu lấy từ web, email hoặc màn hình luôn bị bọc ranh giới dữ liệu không tin cậy và làm mất khả năng tự kích hoạt công cụ nhạy cảm ở các bước kế tiếp.
- **Bảo vệ tệp & Dịch màn hình có kiểm soát:** Cổng đọc tệp kiểm tra đường dẫn fail-closed (chặn `.env`, khóa bí mật, cơ sở dữ liệu và thư mục hệ thống). Tính năng dịch màn hình mặc định tắt, chỉ chụp khi người dùng yêu cầu — hỗ trợ cả **Vision LLM đa ngôn ngữ** (với AI đám mây) lẫn **Tesseract OCR cục bộ** (với Ollama), tự chặn cửa sổ trình quản lý mật khẩu và ẩn chuỗi khóa bí mật trước khi xử lý.
- **Hợp đồng kết quả có hậu kiểm (`ActionResult`):** Hệ thống phân biệt minh bạch giữa hành động đã kiểm chứng trạng thái thực tế (`verified`), mới chỉ phát lệnh (`dispatched`), thất bại (`failed`) hay bị từ chối (`refused`) — ngăn trợ lý khẳng định sai khi thao tác chưa hoàn tất.

![Kiến trúc An toàn nhiều lớp và Khe xác nhận duy nhất](../assets/safety_architecture.svg)

*Nguồn chỉnh sửa:* [`assets/diagrams/safety_architecture.drawio`](../assets/diagrams/safety_architecture.drawio)

### 3.4. Camera AI cục bộ & Ranh giới riêng tư

Hệ thống camera được thiết kế **100% cục bộ trên CPU**, không yêu cầu GPU rời và vận hành theo nguyên tắc quyền riêng tư cứng:

- **Một chủ sở hữu camera duy nhất (`CameraService` → `FrameHub`):** Giữ đúng 1 handle webcam và phát khung hình qua khe chứa *chỉ giữ khung hình mới nhất* (dung lượng 1). Module xử lý chậm sẽ tự bỏ qua khung cũ thay vì xếp hàng đợi, đảm bảo không làm nghẽn giọng nói hay giao diện.
- **Các khả năng nhận diện cục bộ:**
  - *Hiện diện & Quay lại bàn làm việc:* Phát tín hiệu hiện diện có thời hạn cho tự động hóa IoT nội bộ và nhận biết khi người dùng quay lại. Mặc định dùng câu chào cục bộ; nếu chủ máy chủ động bật chế độ sinh lời chào qua AI thì áp hạn mức bền vững (tối đa 1 lần/15 phút, 3/giờ, 12/24 giờ) và **chỉ gửi yêu cầu tạo lời chào chung**, tuyệt đối không gửi ảnh.
  - *Cử chỉ rảnh tay:* Nhận 👍 / 👌 (và tùy chọn gật/lắc đầu) với ngưỡng giữ tối thiểu và thời gian chờ hồi. Mọi tín hiệu đi qua trọng tài xác nhận thị giác (`VisualConfirmationArbiter`): **chỉ dùng để trả lời câu xác nhận đang chờ có trước khi cử chỉ bắt đầu**, tiêu thụ đúng một lần (tín hiệu đồng ý/từ chối mâu thuẫn sẽ cùng bị hủy) — tuyệt đối không tự tạo lệnh mới.
  - *Gợi ý khuôn mặt chủ máy (tắt mặc định):* So khớp cục bộ 1 hồ sơ chủ máy chỉ để hiển thị gợi ý nhận diện — không mở khóa hệ điều hành, không cấp quyền thao tác nhạy cảm.
  - *Ước lượng biểu cảm (tắt mặc định):* Chỉ phục vụ chế độ chẩn đoán kỹ thuật, không tác động tới giao diện hay hành vi trợ lý.
- **Ranh giới riêng tư bất biến:** Khung hình gốc, vùng cắt khuôn mặt và điểm mốc chỉ tồn tại tạm trong RAM rồi hủy ngay — **không lưu ảnh ra đĩa, không ghi video, không gửi hình sang LLM, MQTT hay dịch vụ ngoài**. Vector đặc trưng khuôn mặt (nếu đăng ký) được mã hóa bằng **Windows DPAPI** gắn với tài khoản hiện tại; lỗi giải mã sẽ đóng kín (không hạ cấp bản rõ). Giao diện luôn hiển thị trạng thái camera và cho phép tắt tức thì bằng nút bấm hoặc giọng nói (*"Lumi tắt webcam"*), giải phóng phần cứng và hủy ngay mọi xác nhận thị giác đang chờ.

![Pipeline Camera AI cục bộ và Ranh giới riêng tư](../assets/camera_pipeline.svg)

*Nguồn chỉnh sửa:* [`assets/diagrams/camera_pipeline.drawio`](../assets/diagrams/camera_pipeline.drawio)

### 3.5. Hệ sinh thái tích hợp & Nghiên cứu đa nguồn

- **Chrome MV3 Extension:** Giao tiếp qua WebSocket nội bộ có xác thực token và ghim đúng profile trình duyệt do người dùng chọn.
- **Cầu nối Google qua MCP (stdio):** Cô lập tiến trình riêng cho OAuth và truy cập Gmail (đa tài khoản, luôn xem trước trước khi gửi, không có quyền xóa), Google Calendar (chỉ đọc) và Google Contacts (chỉ đọc).
- **IoT MQTT Gateway:** Tiến trình độc lập (hoặc dịch vụ Windows) kết nối Mosquitto trong mạng LAN và cung cấp REST loopback cho điều hòa cùng cảm biến môi trường.
- **Động cơ nghiên cứu địa điểm đa nguồn:** Đối chiếu chéo nhiều nguồn độc lập để tổng hợp đánh giá, ảnh và trích dẫn minh bạch, không tự suy diễn thuộc tính thiếu dữ liệu.

---

## 4. Phân lớp cấp cao

Thay vì trải rộng hàng chục thư mục, toàn bộ kiến trúc Lumi AI quy gọn về **7 khối chức năng** với chiều phụ thuộc một chiều:

| Khối chức năng | Trách nhiệm chính |
|---|---|
| **1. Giao diện & Desktop Shell** | Avatar động, Thanh lệnh nhanh, Khung hội thoại, Bảng điều khiển (`F10`), Bảng Lịch (`F9`), Trung tâm thông tin (`Ctrl+Shift+H`), lớp phủ dịch màn hình — giao tiếp qua sự kiện, không chứa logic nghiệp vụ |
| **2. Đường ống Giọng nói** | Thu âm micro / ESP32 mã hóa đầu-cuối, lọc nhiễu & phát hiện tiếng nói, nhận dạng giọng nói kèm đánh giá độ tin cậy, phát giọng nói theo luồng |
| **3. Tầng Điều phối Thời gian thực** | Quản lý làn tương tác đơn, khe xác nhận duy nhất, trọng tài âm thanh bán song công, phân phối thông báo và vòng đời ứng dụng |
| **4. Lõi Suy luận & Bộ nhớ** | Vòng gọi công cụ, lựa chọn bề mặt công cụ, trí nhớ ngắn/dài hạn, nhân cách & tâm trạng, `ToolRegistry` và hợp đồng `ActionResult` |
| **5. Cổng Mô hình Ngôn ngữ** | Giao diện thống nhất cho Gemini, Ollama, Claude và OpenRouter; streaming, xoay vòng mô hình, hủy cộng tác và cô lập hạn mức nền |
| **6. Tính năng & Dịch vụ nền** | 15 nhóm tính năng mô-đun (hệ thống, hồ sơ cá nhân, tệp cục bộ, web, địa điểm, lịch thông minh, việc cần làm/routine, Chrome, màn hình, danh bạ/Google, thời tiết, thống kê, theo dõi nền, Camera AI, IoT) cùng chăm sóc nhịp sống cục bộ |
| **7. Lưu trữ & Cầu nối ngoài** | Cơ sở dữ liệu SQLite WAL, cấu hình lưu nguyên tử, và các cầu nối cô lập tiến trình (Chrome WebSocket, MCP stdio, IoT MQTT Gateway) |

### Kỷ luật phụ thuộc & 3 điểm giao tiếp duy nhất

Toàn bộ các khối trên tuân theo chiều phụ thuộc một chiều và **không gọi tắt** qua mặt các điểm kiểm soát trung tâm:

- **Bus sự kiện (`AssistantBus`):** Cầu nối một chiều giữa tầng điều phối và giao diện — lõi nghiệp vụ không bao giờ tham chiếu trực tiếp widget hay vòng lặp đồ họa.
- **`LLMGateway`:** Cổng duy nhất cho mọi lời gọi mô hình AI, giúp thống nhất streaming, xoay vòng hạn mức, hủy cộng tác và cô lập làn nền.
- **`ToolRegistry`:** Cổng duy nhất cho mọi lần thực thi công cụ, bảo đảm không nhánh tính năng nào bỏ qua bước kiểm tra rủi ro, phạm vi tệp hay xác nhận người dùng.

![Bản đồ 7 Khối Phân lớp và 3 Cổng Giao tiếp Duy nhất](../assets/layered_architecture.svg)

*Nguồn chỉnh sửa:* [`assets/diagrams/layered_architecture.drawio`](../assets/diagrams/layered_architecture.drawio)

---

## 5. Các đánh đổi thiết kế đáng chú ý

1. **Thích ứng bề mặt công cụ theo ngưỡng KV-Cache ("nhỏ hơn chưa chắc rẻ hơn"):** Mô hình cục bộ cỡ nhỏ cần bộ định tuyến thu hẹp danh sách công cụ để chọn đúng. Ngược lại, với mô hình đám mây lớn như Gemini, việc gửi trọn tập công cụ ổn định vượt ngưỡng bộ nhớ đệm ngầm (~4.096 token) lại tiết kiệm chi phí thực hơn so với lọc trước (vốn rơi xuống dưới ngưỡng cache và tốn thêm một lượt phân loại). Kiến trúc giữ thứ tự tính năng cố định, xếp prompt từ tĩnh đến động và cung cấp thêm chế độ chỉ mục ngữ nghĩa (ONNX INT8) khi quy mô công cụ tăng.
2. **Đơn tiến trình + bán song công thay vì tách microservices sớm:** Giữ giao diện, giọng nói, Camera AI và lõi điều phối trong cùng một tiến trình Windows giúp giảm mạnh độ trễ giao tiếp và chi phí đóng gói, kết hợp xả đệm micro ngắn sau khi phát loa để chống vọng âm khi không có khử vọng phần cứng. Chỉ những phần thực sự cần cô lập vòng đời hoặc bảo mật (IoT Gateway chạy nền, MCP Google chứa OAuth, Chrome Extension) mới tách tiến trình riêng.
3. **Chốt an toàn tất định bằng code thay vì phó mặc cho prompt:** Chấp nhận thêm một bước xác nhận ở thao tác rủi ro (khóa danh sách tab đóng một lần, kiểm tra lại lệnh nghe chưa chắc chắn, hậu kiểm kết quả thực thi) để loại bỏ nguy cơ prompt injection và ảo giác báo cáo thành công.
4. **Khe chứa 1 khung hình ở Camera AI & tách mẫu thô khỏi sự kiện:** Chấp nhận bỏ khung hình khi consumer chậm thay vì tích hàng đợi để giữ RAM cố định và bảo vệ độ trễ giọng nói/UI. Đồng thời mọi tín hiệu thị giác phải đi qua lọc thời gian và hạn mức bền vững trước khi phát sự kiện hay lời chào, ngăn bão gọi API.
5. **Tối ưu độ trễ có kiểm soát mà không làm gãy tác vụ đa bước:** Kết hợp phản xạ nhanh không qua AI, phát giọng nói theo luồng và đường tắt một lượt cho dịch màn hình để người dùng thấy phản hồi gần như tức thì. Tuy nhiên hệ thống mặc định vẫn giữ lượt tổng hợp lời sau khi gọi công cụ nhằm bảo toàn giọng điệu nhân cách và không cắt sớm chuỗi suy luận nhiều bước.

---

## Danh sách sơ đồ

Các sơ đồ được thiết kế mới theo style `corporate` (nguồn chỉnh sửa `.drawio` kèm bản xuất `.svg` có nhúng XML):

| Mã | Vị trí | Tên sơ đồ | Trạng thái | Tệp |
| :---: | :--- | :--- | :---: | :--- |
| **#1** | Mục 1 | Toàn cảnh hệ thống & Ranh giới Cục bộ / Đám mây | Đã hoàn thành | [SVG](../assets/system_context.svg) · [draw.io](../assets/diagrams/system_context.drawio) |
| **#2** | Mục 2 | Vòng đời một yêu cầu (End-to-End Request Flow) | Đã hoàn thành | [SVG](../assets/request_flow.svg) · [draw.io](../assets/diagrams/request_flow.drawio) |
| **#3** | Mục 3.3 | Kiến trúc An toàn nhiều lớp & Khe xác nhận duy nhất | Đã hoàn thành | [SVG](../assets/safety_architecture.svg) · [draw.io](../assets/diagrams/safety_architecture.drawio) |
| **#4** | Mục 4 | Bản đồ 7 Khối phân lớp & 3 Cổng giao tiếp duy nhất | Đã hoàn thành | [SVG](../assets/layered_architecture.svg) · [draw.io](../assets/diagrams/layered_architecture.drawio) |
| **#5** | Mục 3.4 | Pipeline Camera AI cục bộ & Ranh giới riêng tư | Đã hoàn thành | [SVG](../assets/camera_pipeline.svg) · [draw.io](../assets/diagrams/camera_pipeline.drawio) |
| **#6** | Mục 3.1 | Pipeline Nhận diện & Xử lý Giọng nói | Đã hoàn thành | [SVG](../assets/voice_pipeline.svg) · [draw.io](../assets/diagrams/voice_pipeline.drawio) |
