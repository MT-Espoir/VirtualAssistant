# Lumi AI (Tiền thân là Alice) — Trợ lý Desktop Cá nhân Hiểu Ngữ Cảnh

[![Tests](https://github.com/MT-Espoir/VirtualAssistant/actions/workflows/tests.yml/badge.svg)](https://github.com/MT-Espoir/VirtualAssistant/actions/workflows/tests.yml)
[![Version](https://img.shields.io/badge/version-v1.0.0-blue)](CHANGELOG.md)
[![Changelog](https://img.shields.io/badge/changelog-Beta%20%E2%86%92%20v1.0.0-brightgreen)](CHANGELOG.md)

**Lumi AI** là trợ lý cá nhân chạy trên **Windows**, hiểu ngữ cảnh và giao tiếp tiếng Việt tự nhiên bằng cả **giọng nói** lẫn **văn bản**. Không chỉ thực thi lệnh đơn lẻ, Lumi ghi nhớ thông tin cá nhân có thời hạn, thích nghi phong cách trò chuyện và nhịp nghỉ ngơi cục bộ, chủ động theo dõi điều kiện nền và điều phối **hơn 60 công cụ tích hợp sẵn** — từ quản trị máy tính, đọc tài liệu, dịch màn hình đến lịch hẹn, web, Gmail/Calendar, Camera AI và nhà thông minh.

![Tổng quan hệ thống và ranh giới kết nối](assets/overview.svg)

## Mục lục

- [Bối cảnh & Điểm nổi bật](#bối-cảnh--điểm-nổi-bật)
- [Demo](#demo)
- [Tính năng chính](#tính-năng-chính)
- [Cài đặt](#cài-đặt)
- [Sử dụng & Phím tắt](#sử-dụng--phím-tắt)
- [Bảo mật & Quyền riêng tư](#bảo-mật--quyền-riêng-tư)
- [Hạn chế](#hạn-chế)
- [Tài liệu & Tech Stack](#tài-liệu--tech-stack)

## Bối cảnh & Điểm nổi bật

Đa số trợ lý trên máy tính chỉ ánh xạ một câu nói sang một lệnh rời rạc. Lumi AI được xây dựng như một cộng sự cá nhân dài hạn ngay trên desktop — vừa hỗ trợ công việc và điều khiển máy tính, vừa hiểu thói quen, giữ sự tập trung và luôn đặt quyền kiểm soát an toàn trong tay bạn.

- **Hiểu ngữ cảnh & đồng hành tự nhiên:** Ghi nhớ thông tin và sự kiện có thời hạn ngay trên máy, nhận diện thói quen, điều chỉnh phong cách giao tiếp cùng biểu cảm nhân vật, và nhắc nghỉ ngơi đúng lúc khi bạn không đang họp hay bật toàn màn hình.
- **Chủ động nhưng không làm phiền:** Phân biệt nhắc nhở thông thường với lịch hẹn tự thực thi cô lập, phát hiện trùng giờ hoặc lịch sát nhau, theo dõi nền chỉ đọc theo điều kiện bạn đặt và gom thông báo cần duyệt vào một trung tâm duy nhất.
- **Tương tác desktop mượt mà:** Dùng giọng nói tự nhiên có nối lời liên tiếp và ngắt lời giữa chừng, hoặc gõ nhanh tiếng Việt qua thanh lệnh (`Alt+Space`) ở chế độ im lặng; câu trả lời được đọc ngay từ câu đầu khi AI đang viết tiếp.
- **Linh hoạt nhà cung cấp AI & an toàn mặc định:** Chạy được với **Gemini, Ollama (ngoại tuyến trên máy), Claude và OpenRouter**; các thao tác nhạy cảm hoặc rủi ro luôn cần bạn xác nhận trước khi thực hiện.

### Biểu cảm nhân vật

| Rảnh | Đang nói | Đang nghĩ | Ngượng | Buồn |
|:---:|:---:|:---:|:---:|:---:|
| <img src="src/ui/image/default_emotion.png" width="130" alt="Lumi lúc rảnh"> | <img src="src/ui/image/talk_emotion.png" width="130" alt="Lumi đang nói"> | <img src="src/ui/image/thinking_emotion.png" width="130" alt="Lumi đang nghĩ"> | <img src="src/ui/image/shy_emotion.png" width="130" alt="Lumi ngượng"> | <img src="src/ui/image/sad_emotion.png" width="130" alt="Lumi buồn"> |

## Demo

> **Ghi chú:** Video demo được quay tại mốc **`v1.0.0`** (tên cũ: **Alice**). Bản hiện tại đã đổi nhận diện sang **Lumi AI** và bổ sung thêm Thanh lệnh nhanh, Khung hội thoại, Dịch màn hình phủ trực tiếp, đọc Word/Excel/PowerPoint, Sắp xếp cửa sổ nhanh và Phát giọng nói theo luồng.

### Teaser (30 giây) — Lumi AI (Tiền thân là Alice)

[![Lumi AI (Tiền thân là Alice) Teaser 30s](assets/alice_teaser.gif)](assets/alice_intro_30s.mp4)

[Xem / tải bản MP4 1080p có âm thanh](assets/alice_intro_30s.mp4)

### Full Demo (YouTube)

[![Xem Full Demo Lumi AI trên YouTube](https://img.youtube.com/vi/DfFXMrA3ktk/maxresdefault.jpg)](https://youtu.be/DfFXMrA3ktk)

Gồm 5 phần quay trực tiếp trên Windows: điều khiển hệ thống & bảng tiến trình, lịch hẹn + Gmail/Lịch Google & xác nhận bằng Camera AI, nghiên cứu địa điểm đa nguồn, điều khiển điều hòa IoT, và chạy bộ kiểm thử tự động.

## Tính năng chính

| Nhóm | Giá trị nổi bật |
|---|---|
| **Tương tác & Giọng nói** | Giọng nói tiếng Việt nối lời 10 giây, Thanh lệnh nhanh (`Alt+Space`) hỗ trợ chế độ Im lặng, Khung hội thoại có nút Copy, nhân bản giọng từ ~3 giây thu âm, avatar động |
| **Hệ thống & Tệp cục bộ** | Mở/đóng app, sắp xếp cửa sổ nhanh, chỉnh âm lượng/độ sáng/thiết bị loa, phím media, theo dõi sức khỏe máy; tìm và đọc PDF, Word, Excel, PowerPoint, văn bản trong thư mục cấp phép |
| **Dịch màn hình tại chỗ** | Kéo chọn vùng (`Alt+Shift+T`) hoặc dịch cửa sổ sang 5 ngôn ngữ, phủ bản dịch đúng vị trí gốc, không quét nền, tự tránh trình quản lý mật khẩu |
| **Lịch, Theo dõi & Nhịp sống** | Nhắc hẹn lặp định kỳ, tự thực thi cô lập, Routine nhiều bước, bảng Lịch hợp nhất Google (`F9`), theo dõi nền, Trung tâm thông tin (`Ctrl+Shift+H`), nhắc nghỉ ngơi & thống kê hoạt động cục bộ |
| **Trí nhớ & Cá nhân hóa** | Quan sát hành vi người dùng, ghi nhớ thông tin có thời hạn, tự động chỉnh tính cách theo bối cảnh, đồng bộ biểu cảm avatar, hỗ trợ nhiều nhà cung cấp AI và phản hồi tức thì với lệnh quen |
| **Web, Chrome & Google** | Tra cứu thông tin đa nền tảng, phát YouTube, tóm tắt link, nghiên cứu địa điểm đa nguồn; điều khiển tab/video Chrome đúng profile; Gmail, Lịch & Danh bạ Google an toàn |
| **Cảm biến & IoT *(tùy chọn)*** | Camera AI cục bộ (hiện diện, cử chỉ, gợi ý khuôn mặt — không lưu ảnh) và điều khiển/tự động hóa điều hòa + cảm biến môi trường qua mạng nội bộ |

### Tương tác Desktop, Giọng nói & Cá nhân hóa

- **Giọng nói tiếng Việt tự nhiên:** Đánh thức bằng từ khóa **`lumi`**, **cửa sổ nối lời 10 giây** không cần gọi lại tên, **Chế độ làm việc** tạm bỏ gọi tên, và **ngắt lời giữa chừng** khi trợ lý đang nói.
- **Thanh lệnh nhanh (`Alt+Space`):** Gõ tiếng Việt chuẩn (có hỗ trợ tiếng anh), nút **Dán**, chế độ **Im lặng** (chỉ hiện chữ, không phát loa), nút **Hủy** lệnh đang xử lý và bật/tắt micro tức thời.
- **Khung hội thoại:** Xem phản hồi mới nhất cùng lịch sử trong phiên (tạm lưu trong bộ nhớ, không ghi xuống đĩa), nút **Copy / Copy hết**, tùy chọn tự mở hoặc ẩn.
- **Avatar động & Bảng điều khiển (`F10` / `Ctrl+Shift+P`):** Kéo thả tự do, chớp mắt và đổi biểu cảm theo tâm trạng, phóng to/thu nhỏ/đổi độ mờ bằng giọng nói, ghim luôn nổi, **menu chuột phải** mở nhanh mọi công cụ và thoát an toàn. Bảng điều khiển giúp bật/tắt nhóm tính năng, webcam, IoT, chọn profile Chrome, quản lý thư mục cấp phép và quyền tác vụ nền trực quan.
- **Nghe & nói linh hoạt:** Phát giọng nói **theo luồng** (đọc ngay câu đầu khi AI đang viết tiếp); hỗ trợ giọng trực tuyến, giọng hệ thống ngoại tuyến, **nhân bản giọng nói chỉ từ ~3 giây thu âm** (không cần huấn luyện), chỉnh tốc độ/hiệu ứng robot; nhận dạng giọng nói trực tuyến hoặc **Whisper ngoại tuyến** (tự sửa lỗi phiên âm từ tiếng Anh xen tiếng Việt). Hỗ trợ tùy chọn **micro không dây ESP32** truyền âm thanh mã hóa trong mạng nội bộ, lọc nhiễu thời gian thực và nhận diện giọng chủ máy để bỏ qua tiếng TV/video.
- **Trí nhớ cá nhân & Nhân cách thích nghi:** Ghi nhớ tên, cách xưng hô, địa điểm mặc định, ghi chú và **sự kiện có thời hạn** (tự biết việc đã qua/sắp tới và tự hết hạn); hỗ trợ **quên mục cụ thể**, **xuất toàn bộ** hoặc **xóa sạch**. Có thể đổi phong cách giao tiếp trực tiếp bằng lời (*"vui tính hơn"*, *"nghiêm túc hơn"*, *"ấm áp hơn"*, *"về mặc định"*), đồng bộ tự nhiên với biểu cảm avatar.
- **Đa nhà cung cấp AI & Phản hồi tức thì:** Hỗ trợ **Google Gemini** (khuyến nghị, tự xoay vòng mô hình theo hạn mức), **Ollama** (chạy cục bộ không cần Internet), **Anthropic Claude** và **OpenRouter**. Các lệnh quen thuộc (âm lượng, media, cuộn/chụp/dịch màn hình, sắp xếp cửa sổ, mở bảng điều khiển/lịch, hẹn tắt điều hòa, chỉnh avatar/tính cách) chạy **tức thì không tốn lượt gọi AI**.

### Điều khiển Windows, Tệp cục bộ & Dịch màn hình

- **Quản lý ứng dụng & cửa sổ:** Mở/đóng ứng dụng (tự tìm ứng dụng đã cài trên Start Menu/Desktop; hỏi xác nhận trước khi đóng), mở tệp/thư mục trong phạm vi cấp phép; liệt kê, chuyển và **sắp xếp bố cục cửa sổ tức thì** (chia nửa trái/phải, căn giữa, phóng to, thu nhỏ, khôi phục).
- **Âm thanh, màn hình & sức khỏe máy:** Chỉnh **âm lượng hệ thống** (có kiểm chứng lại mức thực tế), **độ sáng màn hình**, **chuyển thiết bị âm thanh** (loa/tai nghe), điều khiển **phím media toàn hệ thống** (Spotify, VLC, Edge...); xem CPU, RAM, đa ổ đĩa, pin, mạng nội bộ; tìm ứng dụng ngốn tài nguyên và **tắt tiến trình treo** (có xác nhận); **giữ máy không tự ngủ** kèm hẹn tự tắt; điều khiển nguồn (khóa màn hình, ngủ, khởi động lại, tắt máy, hẹn giờ/hủy hẹn — có xác nhận).
- **Tìm kiếm & đọc tệp cục bộ:** Quét tệp đệ quy theo từ khóa (tài liệu và ứng dụng `.exe`/`.lnk`), ưu tiên khớp tên chính xác và tệp mới nhất. Đọc nội dung **PDF, Word (`.docx`), Excel (`.xlsx`), PowerPoint (`.pptx`)** và văn bản (**`.txt`, `.md`, `.csv`, `.json`**) — hỗ trợ đọc toàn bộ hoặc phần cuối để tóm tắt/hỏi đáp. Chỉ truy cập trong thư mục bạn cấp phép qua Bảng điều khiển (`F10`).
- **Dịch & đọc màn hình tại chỗ *(tắt mặc định, bật chủ động)*:** Nhấn **`Alt+Shift+T`** kéo chọn vùng bất kỳ hoặc nói *"dịch cửa sổ này"* / *"dịch màn hình sang tiếng Việt/Anh/Nhật/Hàn/Trung"*. Tự chọn dịch trực tiếp bằng **thị giác AI đa ngôn ngữ** (khi dùng AI đám mây — không cần cài thêm OCR) hoặc **OCR cục bộ** (khi dùng AI nội bộ). Bản dịch phủ đúng tọa độ gốc, tự thích ứng nền sáng/tối, hiện dần từng đoạn và tự đóng khi chuyển cửa sổ hoặc nhấn `Esc`. Hỗ trợ thêm **chụp màn hình** (lưu cục bộ), **tìm/đọc chữ trên màn hình** và **cuộn trang bằng giọng nói**.

### Lịch hẹn, Theo dõi nền & Chăm sóc nhịp sống

- **Lịch thông minh & Tự động hóa:** Phân biệt **Nhắc nhở** (đến giờ báo) với **Hẹn tự thực thi** (đến giờ tự chạy lệnh cô lập an toàn). Đặt sự kiện/việc cần làm, dời/hủy, **tìm khung giờ trống**, **lịch lặp định kỳ**, ghi đè lịch theo ngày, hoãn nhắc, **hoàn tác**, dự trù thời gian di chuyển, **cảnh báo xung đột / lịch sát giờ**, và tự **nhắc bù** các lời nhắc bị lỡ trong lúc Không làm phiền (DND).
- **Bảng Lịch & Quy trình nhiều bước:** Nhấn **`F9`** để xem trực quan lịch **Hôm nay**, **7 ngày tới** (gộp cả lịch cục bộ và Google Calendar) và **Danh sách việc cần làm** có thêm/sửa/hoàn tác. Hỗ trợ lưu **Quy trình nhiều bước (Routine)** để gọi chạy cả chuỗi lệnh quen dùng chỉ bằng một tên.
- **Theo dõi nền, Bản tin & Trung tâm thông tin:** Đặt **theo dõi nền chỉ đọc** trên email hoặc trang web theo từ khóa/điều kiện ngữ nghĩa — tự báo khi có kết quả mới và dừng khi khớp. **Trung tâm thông tin (`Ctrl+Shift+H`)** gom toàn bộ thông báo, kết quả theo dõi và đề xuất cần bạn bấm **Duyệt / Từ chối** (gắn cảnh báo rõ với nội dung từ bên ngoài). Kèm **Bản tin sáng tự động** (lời chào + thời tiết + lịch hôm nay + việc cần làm) và **cảnh báo pin yếu** tự hạ độ sáng tiết kiệm pin.
- **Chăm sóc nhịp sống & Thống kê hoạt động *(100% cục bộ)*:** Tự nhận biết lúc đang họp, toàn màn hình, phát media hay bật DND để **giữ im lặng đúng lúc**. Nhắc nghỉ ngơi nhẹ nhàng (nháy dịu trên avatar hoặc hỏi thăm bằng giọng nếu bật), nhắc làm việc khuya (chỉ chạy khi bạn đặt mốc giờ ngủ), lời chào khi mở máy hoặc quay lại bàn. Xem **thống kê hoạt động** (hôm nay / 7 ngày / 30 ngày: tổng quan, ứng dụng, phiên tập trung, xu hướng), tự phân loại/loại trừ ứng dụng và xóa sạch lịch sử — không lưu URL hay tiêu đề cửa sổ.

### Web, Địa điểm, Chrome & Google cá nhân

- **Thời tiết, Web & YouTube:** Xem **thời tiết tức thì** (nhiệt độ, khả năng mưa, chỉ số tia UV và gợi ý trang phục/đi lại — miễn phí, không cần khóa API). Mở web, tìm Google/Bing/YouTube hoặc tìm trong một trang cụ thể, tra **Wikipedia**, phát **YouTube** theo tên bài/video, tải & **tóm tắt link**, và tìm web rồi **đọc nội dung thật để trả lời** (hỗ trợ tùy chọn SearXNG cục bộ).
- **Nghiên cứu địa điểm đa nguồn:** Tìm theo loại quanh đây hoặc theo tên cụ thể; nghiên cứu theo tiêu chí cảm tính (*"quán cà phê nhiều cây xanh, yên tĩnh"*) từ nhiều nguồn độc lập kèm ảnh và trích dẫn (không tự bịa). Hỗ trợ **lọc tiếp ngay trong phiên** (*"gần hơn"*, *"mở muộn hơn"*, *"rẻ hơn"*, *"điểm cao hơn"*) và mở bản đồ bằng giọng nói hoặc bấm thẻ.
- **Điều khiển Chrome *(tùy chọn qua Extension)*:** Xem tab đang mở, mở hoặc **tái sử dụng tab cùng trang** (tránh mở trùng), **đóng tab theo từ khóa** (luôn khóa danh sách và hỏi xác nhận). Điều khiển trình phát video/nhạc (phát, tạm dừng, bài kế/trước, tua tới/lùi theo giây, chỉnh âm lượng riêng của video — có kiểm chứng trạng thái). Cho phép **chọn và đặt tên cố định đúng profile Chrome** ngay trên Bảng điều khiển (`F10`).
- **Gmail, Lịch Google & Danh bạ *(tùy chọn qua cầu nối cục bộ)*:** **Danh bạ cục bộ** lưu tên → email để gọi theo tên mà không lộ địa chỉ email của người khác lên AI đám mây. **Gmail** (hỗ trợ **nhiều tài khoản độc lập**): xem thư chưa đọc, tìm kiếm, đọc thư trên bảng, **lưu bản nháp**, **gửi email** (luôn hiện bảng xem trước để duyệt trước khi gửi; không có quyền xóa thư). **Google Calendar** *(chỉ đọc)* đồng bộ vào Bảng Lịch `F9` & Bản tin sáng; **Google Contacts** *(chỉ đọc)* hỗ trợ tra email liên hệ.

### Camera AI cục bộ & Nhà thông minh IoT

- **Camera AI cục bộ *(tùy chọn, xử lý 100% trên máy)*:** Nhận diện hiện diện trước máy / quay lại bàn làm việc; **cử chỉ tay** (👍 / 👌) và tùy chọn **gật/lắc đầu** để xác nhận rảnh tay; **gợi ý khuôn mặt chủ máy** (mã hóa ngay trên máy, đăng ký/xóa trực tiếp trong Bảng điều khiển); hỗ trợ **lệnh giọng nói tắt webcam ngay lập tức**. Không bao giờ lưu ảnh webcam ra đĩa hay gửi ra ngoài.
- **IoT Nhà thông minh *(tùy chọn, mạng nội bộ)*:** Đọc **nhiệt độ, độ ẩm, độ sáng** hiện tại và lịch sử đến **14 ngày** theo từng phòng; bật/tắt và hẹn giờ tắt điều hòa bằng giọng nói (chọn nhiệt độ, chế độ làm mát/tiết kiệm); **tự bật điều hòa theo nhiệt độ & hiện diện** kèm **cảnh báo nhiệt độ bằng giọng nói**.

## Cài đặt

**Yêu cầu:** Windows 10/11 · Python 3.9+ · Micro *(tùy chọn — không có micro vẫn dùng đầy đủ bằng phím tắt `Alt+Space`)*.

### 1. Cài đặt thư viện

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r src/requirements.txt
```

### 2. Tạo file cấu hình tối thiểu `src/.env`

Tạo mới file `src/.env` (repo không kèm file mẫu) và cấu hình **một** nhà cung cấp AI (khuyến nghị **Google Gemini**):

```env
LLM_PROVIDER=gemini
GEMINI_API_KEY=<khoá_API_của_bạn>
```

<details>
<summary><b>Cấu hình cho Ollama (chạy cục bộ), Claude hoặc OpenRouter</b></summary>

```env
# Ollama — chạy AI hoàn toàn trên máy (cài ollama.com rồi: ollama pull qwen2.5:7b-instruct)
LLM_PROVIDER=ollama
OLLAMA_MODEL=qwen2.5:7b-instruct

# Anthropic Claude
LLM_PROVIDER=claude
ANTHROPIC_API_KEY=<khoá_API_của_bạn>

# OpenRouter
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=<khoá_API_của_bạn>
OPENROUTER_MODEL=google/gemini-3.5-flash-lite
```

</details>

<details>
<summary><b>Tích hợp tùy chọn (Gmail & Lịch Google, Giọng clone ~3 giây, Chrome, Camera AI)</b></summary>

- **Gmail, Lịch & Danh bạ Google (cầu nối cục bộ):** *(cần đặt file OAuth client `credentials.json` từ Google Cloud vào `mcp_servers/` trước khi chạy `--setup`)*
  ```powershell
  pip install -r mcp_servers/requirements.txt
  python mcp_servers/google_personal.py --setup
  ```
  Thêm vào `src/.env`:
  ```env
  MCP_ENABLED=true
  MCP_COMMAND=<đường dẫn python môi trường ảo>
  MCP_ARGS=<đường dẫn tuyệt đối tới mcp_servers/google_personal.py>
  MCP_TOOL_PREFIX=gws_
  ```
- **Giọng clone VieNeu-TTS (~3 giây thu âm, không cần huấn luyện):**
  ```env
  TTS_ENGINE=vieneu
  VIENEU_REF_AUDIO=<đường dẫn tuyệt đối tới file .wav mẫu>
  ```
- **Điều khiển Chrome:** mở `chrome://extensions` → bật **Developer mode** → chọn *Load unpacked* → trỏ tới thư mục `chrome_extension/`, sau đó chọn và đặt tên profile trong Bảng điều khiển (`F10`).
- **Camera AI cục bộ (tự tải và kiểm tra toàn vẹn các mô hình cần thiết):**
  ```powershell
  python packaging/install_camera_models.py
  python -m pip install --no-deps -r src/requirements-gesture.txt
  python packaging/install_camera_models.py --gesture
  ```

</details>

### 3. Khởi chạy

```powershell
cd src
python app.py
```

> **Mẹo:** Muốn chạy ẩn cửa sổ terminal, bạn có thể sửa đường dẫn Python trong [`launch_assistant.vbs`](launch_assistant.vbs) cho khớp máy mình rồi mở trực tiếp *(mặc định file đang trỏ đường dẫn mẫu)*.

## Sử dụng & Phím tắt

Gọi bằng từ khóa **`lumi`** (hỗ trợ thêm `trợ lý`, `tro ly`, `jarvis`, `ying`, `assistant`) hoặc nhấn **`Alt+Space`** để gõ lệnh trực tiếp:

```text
Lumi, mở Chrome rồi tăng âm lượng lên 60
Lumi, chia đôi cửa sổ Chrome sang bên trái
Lumi, tìm file báo cáo mới nhất trong thư mục tài liệu
Lumi, dịch cửa sổ này sang tiếng Việt
Lumi, nhắc tôi uống nước sau 10 phút
Lumi, hôm nay thời tiết thế nào và tôi có lịch gì
```

*(Với lệnh dịch màn hình, hãy bật tính năng Dịch/OCR màn hình trước trong Bảng điều khiển `F10`. Mọi công tắc bật/tắt trên Bảng điều khiển đều được tự động lưu giữa các lần mở.)*

### Phím tắt chính

| Phím tắt | Chức năng |
|---|---|
| `Alt+Space` | Bật / ẩn Thanh lệnh nhanh |
| `Ctrl+Shift+M` | Tắt / bật micro tức thời |
| `Ctrl+Shift+H` | Mở Trung tâm thông tin |
| `F10` / `Ctrl+Shift+P` | Mở / ẩn Bảng điều khiển |
| `Alt+Shift+T` | Kéo chọn vùng dịch màn hình phủ trực tiếp |
| `F9` | Mở / ẩn bảng Lịch & Việc cần làm |
| `Esc` *(trên Avatar)* | Ẩn nhanh các khung/lớp phủ đang mở thay vì thoát ứng dụng |

## Bảo mật & Quyền riêng tư

- **Xác nhận bắt buộc trước thao tác rủi ro:** Đóng ứng dụng, tắt tiến trình, điều khiển nguồn, đóng tab Chrome, gửi email (luôn hiện bảng xem trước), xóa dữ liệu/trí nhớ và truy cập ngoài thư mục cấp phép đều yêu cầu bạn xác nhận rõ ràng — tự hết hạn sau 60 giây nếu bỏ qua.
- **Chống dẫn dụ lệnh & cô lập tác vụ nền:** Nội dung lấy từ bên ngoài (trang web, email, chữ trên màn hình) luôn được tách biệt khỏi câu lệnh của bạn; các tác vụ hẹn giờ tự thực thi chạy trong phạm vi cô lập an toàn.
- **Kiểm soát chặt tệp & màn hình:** Chỉ đọc tệp trong các thư mục bạn cấp phép qua Bảng điều khiển (`F10`); tự chặn tệp nhạy cảm (`.env`, khóa bí mật, token, cơ sở dữ liệu) và đường dẫn hệ thống/mạng. Dịch màn hình chỉ chụp khi bạn yêu cầu, không quét nền, tự ẩn khóa bí mật và tự từ chối cửa sổ trình quản lý mật khẩu (KeePass, Bitwarden, 1Password, Windows Security...).
- **Dữ liệu cá nhân ở lại trên máy:** Trí nhớ, lịch hẹn, thống kê hoạt động (không lưu URL hay tiêu đề cửa sổ), token đăng nhập Google, giọng mẫu và mẫu khuôn mặt mã hóa đều lưu cục bộ; nhật ký hệ thống không ghi lại lời thoại; Camera AI không bao giờ lưu hay tải ảnh lên mạng.
- **Quyền nhạy cảm tắt mặc định & kết nối an toàn:** Dịch màn hình, Gmail/Lịch Google và các quyền học nền đều tắt sẵn cho đến khi bạn chủ động bật. Kết nối tới Chrome chỉ mở nội bộ trên máy tính; âm thanh từ micro ESP32 tùy chọn được mã hóa đầu-cuối trong mạng LAN.

> Chi tiết kỹ thuật, sơ đồ luồng xử lý và thiết kế kiến trúc hệ thống: xem **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

## Hạn chế

- **Chỉ hỗ trợ Windows:** Phụ thuộc các giao diện hệ thống của Windows (cửa sổ, âm thanh, phím tắt toàn cục).
- **Phụ thuộc năng lực mô hình AI:** Các mô hình đám mây (Gemini, Claude...) chọn công cụ và xử lý câu nhiều bước ổn định hơn mô hình cục bộ cỡ nhỏ trên Ollama; chế độ dịch màn hình đa ngôn ngữ bằng thị giác chỉ khả dụng với AI đám mây (dùng Ollama cần cài thêm Tesseract OCR).
- **Chưa có khử vọng âm phần cứng:** Khi dùng loa ngoài cùng micro máy tính thông thường, khả năng ngắt lời giữa chừng có giới hạn — dùng tai nghe sẽ cho trải nghiệm ổn định nhất.
- **Tính năng nhạy cảm tắt sẵn:** Dịch/OCR màn hình (`Alt+Shift+T`), Gmail/Lịch Google và các quyền học nền cần được bạn chủ động bật trong Bảng điều khiển (`F10`) hoặc cấu hình thêm trước khi dùng.
- **Phụ thuộc nguồn ngoài khi chưa cấu hình bổ sung:** Việc đọc kết quả web phụ thuộc cấu trúc trang đích nếu chưa bật SearXNG cục bộ; lệnh điều hòa IoT chỉ xác nhận đã gửi tín hiệu hồng ngoại chứ chưa đọc ngược được trạng thái vật lý của máy lạnh.

## Tài liệu & Tech Stack

### Tài liệu

| Tài liệu | Nội dung |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Kiến trúc cấp cao, luồng xử lý, nguyên tắc an toàn & đánh đổi thiết kế |
| [CHANGELOG.md](CHANGELOG.md) | Nhật ký phát hành (`Beta` → `v1.0.0`) theo Keep a Changelog & SemVer |
| [packaging/iot/README.md](packaging/iot/README.md) | Hướng dẫn cài đặt IoT MQTT Gateway (Mosquitto) |

### Tech Stack

| Nhóm vai trò | Công nghệ chính |
|---|---|
| **Nền tảng & Lưu trữ** | Python 3.9+ (Windows) · SQLite (WAL) · JSON nguyên tử / `.env` · `cryptography` (AES-256-GCM) · Windows DPAPI |
| **AI & Định tuyến** | Google Gemini API (xoay model) · Ollama (local) · Anthropic Claude · OpenRouter · ONNX Runtime (định tuyến ngữ nghĩa INT8) |
| **Giọng nói & Âm thanh** | PyAudio · Silero VAD · GTCRN (lọc nhiễu) · SpeechRecognition / Whisper (`faster-whisper`) · gTTS / pyttsx3 / Piper / VieNeu-TTS · `sherpa-onnx` *(tùy chọn)* |
| **Giao diện & Hệ thống** | Tkinter + Pillow · Win32 API (`ctypes` / `pywin32`) · `psutil` · `pycaw` · `screen-brightness-control` · Tesseract OCR *(tùy chọn)* |
| **Tài liệu & Lập lịch** | PyMuPDF (`.pdf`) · `python-docx` (`.docx`) · Office XML chuẩn Python (`.xlsx`, `.pptx`) · Pydantic · `python-dateutil` |
| **Tích hợp & Cảm biến** | Chrome MV3 Extension (WebSocket) · MCP / FastMCP (stdio — Google Calendar, Gmail, Contacts) · `paho-mqtt` + Mosquitto (IoT LAN) · OpenCV Zoo (YuNet / SFace) & MediaPipe *(Camera AI tùy chọn)* |
