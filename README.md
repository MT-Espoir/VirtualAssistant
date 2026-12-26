# Trợ lý ảo tiếng Việt cho Windows

[![tests](https://github.com/MT-Espoir/VirtualAssistant/actions/workflows/tests.yml/badge.svg)](https://github.com/MT-Espoir/VirtualAssistant/actions/workflows/tests.yml)
[![version](https://img.shields.io/badge/version-v1.0.0-blue)](CHANGELOG.md)
[![changelog](https://img.shields.io/badge/changelog-Beta%20%E2%86%92%20v1.0.0-brightgreen)](CHANGELOG.md)

> 📋 **Nhật ký phát hành (`Beta` → `v1.0.0`):** Xem [CHANGELOG.md](CHANGELOG.md) để theo dõi chi tiết các thay đổi giữa bản `Beta` và bản chính thức `v1.0.0` (theo chuẩn *Keep a Changelog* & *SemVer*).

**In English:** a Vietnamese voice assistant for Windows. You say one sentence; an LLM picks and
calls the right tools (apps, volume, Chrome, Gmail/Calendar, reminders, multi-source web
research) and answers by voice, with an avatar whose expression follows its mood.

- **LLM tool-calling, not keyword matching.** "Open Chrome then set volume to 60" runs both
  steps; frequent commands skip the LLM entirely for instant response.
- **Safety enforced in code, not in the prompt.** Hard-to-undo actions (delete, close app, send
  mail) pass a confirmation gate the model cannot bypass. An attack-simulation suite assumes the
  model *was* fooled and checks what the code still blocks.
- **Two-tier, time-aware memory.** Separates lasting facts (name, preferences) from dated events,
  so a finished appointment is not reminded again; habits are learned from repeated behavior.
- **Swappable backends.** Gemini, Claude, or fully local via Ollama.
- **2,360 tests** that need no microphone, API key or real apps, run on every push (Windows CI).

---

> Nói một câu, máy tính làm việc đó. Trợ lý chạy ngay trên máy bạn, nghe tiếng Việt, tự chọn
> công cụ để thực thi, rồi trả lời bằng giọng nói — kèm một avatar nhân vật đổi biểu cảm
> theo tâm trạng.

![Tổng quan hệ thống và ranh giới kết nối](assets/overview.svg)

Khác với trợ lý dò từ khoá, hệ thống này dùng **LLM tự gọi công cụ** (tool-calling): bạn nói
kiểu gì cũng được, model tự hiểu và chọn đúng việc cần làm với đúng tham số. Nói *"mở Chrome
rồi tăng âm lượng lên 60"* thì nó làm **cả hai việc**, không dừng ở việc đầu.

---

## Demo

### Teaser

[![ALICE Teaser 30s](assets/alice_teaser.gif)](assets/alice_intro_30s.mp4)

▶ **[Xem / tải bản MP4 1080p có âm thanh (`alice_intro_30s.mp4`)](assets/alice_intro_30s.mp4)**

### Full Demo (YouTube)

[![Xem Full Demo ALICE trên YouTube](https://img.youtube.com/vi/DfFXMrA3ktk/maxresdefault.jpg)](https://youtu.be/DfFXMrA3ktk)

▶ **[Xem bản demo đầy đủ trên YouTube](https://youtu.be/DfFXMrA3ktk)** — gồm 5 phần quay trực tiếp trên Windows: điều khiển hệ thống & HUD tiến trình, lịch hẹn + Gmail/Calendar (MCP) & xác nhận bằng Camera AI, nghiên cứu địa điểm đa nguồn, IoT Gateway (MQTT), và chạy toàn bộ bộ kiểm thử tự động.

---

<details>
<summary><b>Trợ lý làm được gì</b></summary>

**🖥️ Điều khiển máy tính** *(Đang phát triển)*
Mở/đóng ứng dụng, liệt kê và chuyển cửa sổ, chỉnh âm lượng và độ sáng, xem RAM/CPU/ổ đĩa/pin.

**🌐 Web & YouTube**
Tìm kiếm rồi **đọc danh sách kết quả** cho bạn chọn số, mở trang, phát nhạc/video, tra Wikipedia.

**📍 Tìm chỗ theo nhu cầu**
Không chỉ tra tên: *"tìm quán cà phê yên tĩnh, nhiều cây, gần đây"* — trợ lý đọc nhiều nguồn
web, đối chiếu rồi trưng kết quả kèm trích dẫn lên panel để bạn tự kiểm bằng mắt.

**🎬 Điều khiển Chrome**
Tạm dừng / phát tiếp / chuyển bài, chỉnh âm lượng video, quản lý tab — qua một tiện ích Chrome
riêng nói chuyện với trợ lý.

**📧 Email & Lịch Google**
Đọc mail chưa đọc, xem lịch hôm nay, và **tự soạn nội dung mail** từ ý định của bạn (*"viết mail
xin nghỉ phép gửi sếp"*) — lưu nháp hoặc gửi sau khi bạn xác nhận. Nhớ email theo tên, nên lần sau chỉ cần nói *"gửi cho sếp"* thay vì đọc cả địa chỉ.

**⏰ Nhắc việc & tự động**
Phân biệt rõ *"nhắc tôi uống nước lúc 3h"* (chỉ nhắc) với *"22h30 mở YouTube"* (tự làm thật).
Có danh sách việc cần làm, quy trình nhiều bước (routine), bản tin sáng và cảnh báo pin yếu.

**🧠 Trí nhớ**
Nhớ tên, cách xưng hô, sở thích qua mọi phiên. Quan trọng hơn: **phân biệt việc đã xong với
việc sắp tới** — buổi phỏng vấn lúc trưa thì tối nó biết là chuyện đã qua, không nhắc như sắp
diễn ra nữa. Ngoài những gì bạn **nói ra**, nó còn tự đếm **hành vi lặp lại**: mở Chrome bảy
lần, nghe một bài bốn lần thì đó là thói quen, dù bạn chưa từng nói mình thích.

**🎭 Nhân cách & biểu cảm**
Tính cách chỉnh được bằng lời (*"vui tính hơn"*, *"nghiêm túc hơn"*), tâm trạng thay đổi dần
theo cuộc trò chuyện và **dẫn biểu cảm avatar**: vui, buồn, đang nghĩ, đang nói — và ngượng
khi bị khen hay trêu. Càng dùng càng xưng hô thân hơn.

**🗣️ Giọng riêng** *(tuỳ chọn)*
Ngoài giọng máy sẵn có, trợ lý nói được bằng **giọng bạn tự clone từ ~3 giây thu âm**
(VieNeu-TTS), không cần huấn luyện gì.

**🖼️ Đọc màn hình** *(tắt mặc định - trong quá trình phát triển)*
Chụp màn hình, tìm chữ bằng OCR, cuộn trang. Chỉ chạy khi bạn bật **và** đang dùng LLM trên máy.

</details>

<details>
<summary><b>Alice — nhân vật trợ lý</b></summary>

| Rảnh | Đang nói | Đang nghĩ | Ngượng | Buồn |
|:---:|:---:|:---:|:---:|:---:|
| <img src="src/ui/image/default_emotion.png" width="150" alt="Alice lúc rảnh"> | <img src="src/ui/image/talk_emotion.png" width="150" alt="Alice đang nói"> | <img src="src/ui/image/thinking_emotion.png" width="150" alt="Alice đang nghĩ"> | <img src="src/ui/image/shy_emotion.png" width="150" alt="Alice ngượng"> | <img src="src/ui/image/sad_emotion.png" width="150" alt="Alice buồn"> |

Mặc định đánh thức bằng *"trợ lý"*; muốn gọi thẳng tên thì thêm `alice` vào `WAKE_WORDS`
trong `src/.env`.

</details>

<details>
<summary><b>Kiến trúc</b></summary>

![Kiến trúc phân tầng và đóng gói tính năng](assets/architecture.svg)

Mỗi lượt đi qua năm chặng. Ba điểm đáng chú ý trong thiết kế:

**Lệnh quen thuộc không tốn LLM.** Chỉnh âm lượng, tạm dừng nhạc, cuộn màn hình… được nhận
dạng thẳng và chạy ngay — vừa tức thì, vừa chắc chắn chạy kể cả khi model lười gọi công cụ.

**Việc khó hoàn tác luôn phải hỏi.** Xoá, đóng ứng dụng, gửi mail đều bị chặn lại ở một cổng
xác nhận **nằm trong code**, nên nghe nhầm hay model hiểu sai cũng không lỡ tay.

**Bộ nhớ hai tầng, có mốc thời gian.** Trợ lý luôn biết bây giờ là mấy giờ, và tách sự thật
bền vững (tên, sở thích) khỏi sự kiện có hạn (cuộc hẹn) — nhờ vậy nó không nhắc mãi một việc
đã xong.

<details>
<summary><b>Vòng lặp an toàn &amp; Hợp đồng bằng chứng</b></summary>

Mọi hành động rủi ro, dữ liệu sắp rời máy và nội dung từ bên ngoài đều được kiểm soát ở tầng code, thay vì chỉ trông chờ vào lời nhắc trong prompt:

![Vòng lặp xử lý, chốt an toàn trong code và hợp đồng bằng chứng](assets/safety_core.svg)

</details>

<details>
<summary><b>Luồng xử lý giọng nói (Half-Duplex)</b></summary>

Giữ micro mở liên tục nhưng tách biệt pha nghe và pha nói để tránh tự nghe nhầm giọng chính mình, đồng thời chặn câu nhận dạng mờ trước khi thực thi:

![Luồng xử lý giọng nói bán song công, từ đánh thức và chống vọng](assets/voice_pipeline.svg)

</details>

<details>
<summary><b>Tìm địa điểm &amp; Nghiên cứu web đa nguồn</b></summary>

Tách biệt tìm bản đồ thông thường với truy vấn mô tả mơ hồ; chỉ tổng hợp khi có sự đồng thuận từ nhiều nguồn độc lập thay vì để mô hình tự suy diễn:

![Tìm địa điểm và nghiên cứu web đa nguồn có kiểm chứng](assets/places_research.svg)

</details>

<details>
<summary><b>Cây thư mục</b></summary>

Các phần chính (lược bớt vài thư mục cũ chưa dùng tới):

```
src/
├── app.py            Điểm vào: ghép agent + avatar + giọng nói + dịch vụ nền
├── agent/            Vòng lặp tool-calling, bề mặt tool, nhân cách & tâm trạng
├── features/         Đăng ký công cụ theo nhóm việc: hệ thống, web, Chrome,
│                     mail/lịch, việc cần làm, địa điểm, thời tiết, màn hình
├── actions/          Hành động thật đứng sau: điều khiển máy, web, thời tiết
├── memory/           Nhớ ngắn/dài hạn, thói quen, nhật ký kết quả, cảnh báo tấn công
├── research/         Lõi đọc nhiều nguồn web rồi đối chiếu (dùng cho tìm địa điểm)
├── llm/              Kết nối Gemini / Claude / Ollama + nội dung prompt
├── voice/            Thu tiếng, nhận dạng, đọc thành tiếng (kể cả giọng clone), lệnh nhanh
├── services/         Lịch nhắc, việc cần làm, danh bạ, cầu nối Chrome & Google
├── ui/               Cửa sổ avatar (ảnh nhân vật) + panel HUD dùng chung
├── utils/            Cấu hình, log, chuẩn hoá văn bản, mô tả thứ sắp rời máy
└── evals/            Đo độ tin cậy chọn công cụ + chi phí mỗi lượt
mcp_servers/          Máy chủ Gmail + Lịch Google (chạy local)
packaging/            Launcher 1-icon + script cắt ảnh avatar và icon
chrome_extension/     Tiện ích Chrome (nằm ngoài repo)
tests/                2.360 test, không cần micro hay API key
```

`features/` khai báo *model được thấy công cụ nào*, `actions/` là phần thật sự chạm vào máy —
tách ra để thêm/bớt công cụ không phải đụng vào code hành động.

</details>

</details>

<details>
<summary><b>Cài đặt</b></summary>

**Cần có:** Python 3.9+ · Windows · micro (tuỳ chọn — không có thì gõ phím)

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r src/requirements.txt
```

Rồi chọn **một** nguồn LLM và tạo file `src/.env`:

<details>
<summary><b>Gemini</b> — nhanh, miễn phí, khuyến nghị</summary>

```env
LLM_PROVIDER=gemini
GEMINI_API_KEY=<khoá của bạn>
GEMINI_MODELS=gemini-3.1-flash-lite:15:500,gemini-flash-lite-latest:0:0
```

Cú pháp `tên:RPM:RPD` — hết lượt model này thì tự chuyển model kế. Đặt `0:0` nếu không rõ hạn mức.
</details>

<details>
<summary><b>Ollama</b> — chạy hẳn trên máy, không cần mạng</summary>

```env
LLM_PROVIDER=ollama
OLLAMA_MODEL=qwen2.5:7b-instruct
```

Cài [Ollama](https://ollama.com) rồi `ollama pull qwen2.5:7b-instruct`. Model **phải hỗ trợ
tool-calling**. Model càng nhỏ chọn công cụ càng kém — dưới 7B thường không dùng được.
</details>

<details>
<summary><b>Claude</b></summary>

```env
LLM_PROVIDER=claude
ANTHROPIC_API_KEY=<khoá của bạn>
```
</details>

</details>

<details>
<summary><b>Chạy</b></summary>

```bash
cd src && python app.py
```

Double-click `launch_assistant.vbs` để chạy ẩn terminal. Panel debug mặc định tắt;
nhấn `F10`, mở nhóm **Dịch vụ** trong bảng điều khiển và bật **Bảng chẩn đoán** khi cần.
Công tắc này chỉ áp dụng cho phiên hiện tại. Khi panel đang bật, `F12` ẩn/hiện cửa sổ.
Có thể khởi động trực tiếp với `python app.py --debug-panel` hoặc đặt
`DEBUG_PANEL_ENABLED=true` nếu muốn mở debug ngay từ đầu phiên.

Mặc định phải gọi tên trước: **"trợ lý, mở Chrome"**. Nói *"trợ lý, chế độ làm việc"* để tạm
tắt phần gọi tên, *"chế độ bình thường"* để bật lại. Không có micro thì trợ lý tự chuyển sang
gõ phím.

Thử vài câu:

```
trợ lý, mở Chrome rồi tăng âm lượng lên 60
trợ lý, thời tiết Đà Lạt hôm nay thế nào
trợ lý, nhắc tôi uống nước sau 10 phút
trợ lý, tìm thông tin về trạm vũ trụ ISS
trợ lý, hôm nay tôi có lịch gì
trợ lý, vui tính hơn chút đi
```

</details>

<details>
<summary><b>Cấu hình</b></summary>

Toàn bộ tham số nằm trong `src/utils/config.py`, ghi đè được bằng `src/.env`. Những mục hay dùng:

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | `gemini` \| `claude` \| `ollama` |
| `ROUTER_MODE` | `auto` | `auto` tự tắt bước phân loại với model mạnh để bớt một lượt gọi |
| `SILENCE_DURATION` | `1.5` | Im lặng bao nhiêu giây thì coi là bạn đã nói xong |
| `WAKE_WORDS` | `trợ lý,Alice,…` | Từ đánh thức, cách nhau bởi dấu phẩy |
| `REQUIRE_WAKE_WORD` | `true` | Tắt nếu muốn ra lệnh trực tiếp |
| `INPUT_MODE` | `auto` | `auto` \| `voice` \| `text` |
| `TTS_SPEED` | `1.0` | Tốc độ đọc; `TTS_ROBOT=true` cho giọng robot |
| `PERSONA_ENABLED` | `true` | Nhân cách + tâm trạng dẫn biểu cảm avatar |
| `LTM_AUTO_EXTRACT` | `true` | Tự đúc kết trí nhớ dài hạn; đặt `false` để bớt lượt gọi LLM |
| `SCREEN_CONTROL_ENABLED` | `false` | Đọc màn hình — chỉ chạy với LLM trên máy |
| `MCP_ENABLED` | `false` | Bật Gmail & Lịch Google |
| `BROWSER_BRIDGE_ENABLED` | `true` | Cầu nối Chrome; tắt nếu chưa cài tiện ích |
| `CAMERA_ENABLED` | `true` | Dùng webcam cho hiện diện và cử chỉ; xem mục **Camera (tuỳ chọn)** bên dưới |
| `HABITS_ENABLED` | `true` | Đếm hành vi lặp lại để nhận ra thói quen |
| `FAST_COMMANDS` | `true` | Lệnh quen chạy thẳng, không tốn lượt gọi LLM |
| `BARGE_IN` | `true` | Cho phép nói chen ngang lúc trợ lý đang đọc |
| `AVATAR_SCALE` | `0.7` | Cỡ cửa sổ avatar (0.4–1.5); `AVATAR_OPACITY` chỉnh độ mờ |
| `DEBUG_PANEL_ENABLED` | `false` | Mở panel debug ngay đầu phiên khi bật tường minh; launcher mặc định tắt |
| `WEATHER_DEFAULT_LOCATION` | `Hà Nội` | Nơi mặc định khi hỏi thời tiết |

Danh sách đầy đủ (hơn 90 biến) nằm ngay trong `src/utils/config.py`, mỗi biến một dòng chú
thích.

### Bật Gmail & Lịch Google

Máy chủ chạy **local**, dùng OAuth của chính bạn, token nằm trên máy bạn.

```bash
cd mcp_servers
pip install -r requirements.txt
python google_personal.py --setup      # mở trình duyệt để bạn cấp quyền
```

Tạo OAuth client (Desktop) trong Google Cloud Console, tải `credentials.json` về đặt cạnh file
trên, rồi thêm vào `src/.env`:

```env
MCP_ENABLED=true
MCP_COMMAND=<đường dẫn python của môi trường ảo>
MCP_ARGS=<đường dẫn tuyệt đối tới mcp_servers/google_personal.py>
MCP_TOOL_PREFIX=gws_
```

### Bật giọng riêng (clone từ ~3 giây thu âm)

Mặc định trợ lý đọc bằng gTTS (cần mạng). Muốn nó nói bằng giọng bạn thì thu một đoạn ngắn,
rõ tiếng, không tạp âm — rồi trỏ vào:

```env
TTS_ENGINE=vieneu
VIENEU_REF_AUDIO=<đường dẫn tuyệt đối tới file .wav mẫu>
```

Clone thẳng từ đoạn mẫu, **không huấn luyện gì**. Nạp model mất 13–15 giây ở lần đọc đầu,
sau đó tiếng đầu ra trong khoảng 1,4–1,5 giây. Đoạn thu mẫu là dữ liệu cá nhân — để trên máy,
đừng đưa lên repo.

### Bật điều khiển Chrome

Vào `chrome://extensions` → bật Developer mode → *Load unpacked* → chọn thư mục
`chrome_extension/`. Sau mỗi lần sửa tiện ích nhớ bấm **Reload**.

</details>

<details>
<summary><b>Kiểm thử</b></summary>

```bash
pip install -r requirements-dev.txt
pytest
```

2.360 test — **không** mở ứng dụng thật, không cần micro hay API key (LLM và các hành động đều
được thay bằng bản giả). GitHub Actions chạy lại toàn bộ trên Windows mỗi lần push; các test
cần tiện ích Chrome tự bỏ qua khi bản clone không có thư mục `chrome_extension/`. Trong đó có một bộ **mô phỏng tấn công** chạy như test hồi
quy: nó *giả định model đã bị lừa*, rồi kiểm xem code còn chặn được tới đâu — vì câu hỏi đáng
hỏi không phải "model có bị lừa không" mà "lúc bị lừa thì thiệt hại tới đâu".

Ngoài ra có bộ đo riêng để kiểm xem model chọn công cụ đúng đến đâu và mỗi lượt tốn bao nhiêu
lần gọi LLM:

```bash
cd src && python -m evals.run_eval --gap=9
```

</details>

<details>
<summary><b>IoT (Đang phát triển - Chưa hoàn chỉnh)</b></summary>

Gateway IoT chạy độc lập với cửa sổ Alice, kết nối broker tại `192.168.2.19:1883`.
Alice nhận nhiệt độ, độ ẩm, danh sách thiết bị và cảnh báo nhiệt độ; webcam laptop
chỉ báo có người trong phòng, không nhận diện danh tính hoặc lưu khung hình.
Hướng dẫn cấu hình broker, Windows Service, nhiều phòng và hợp đồng lệnh A/C nằm ở
[`packaging/iot/README.md`](packaging/iot/README.md). Lệnh thủ công dùng payload
`on 24 cool` hoặc `off` theo giao thức hiện có; tự động bật vẫn tắt mặc định
cho tới khi kiểm tra đường cảm biến, camera và IR trên phần cứng thật.
Broker Mosquitto portable nằm trong dự án; chạy `packaging/iot/start-broker.ps1`
sau bước `setup-broker.ps1` để thử MQTT tại `192.168.2.19:1883`.

</details>

<details>
<summary><b>Camera (tuỳ chọn)</b></summary>

Alice có thể dùng webcam của máy làm "giác quan" phụ. Mọi xử lý chạy **trên máy bạn**; trợ lý không lưu ảnh và không gửi hình hay kết quả nhận diện cho LLM.

| Khả năng | Dùng để làm gì | Mặc định |
|---|---|---|
| **Hiện diện** | Biết bạn có đang ngồi trước máy; lời chào khi bạn quay lại là tuỳ chọn (`CAMERA_WORKSTATION_RETURN_MODE`) | Bật |
| **Cử chỉ tay** | Giơ 👍 hoặc dấu OK khoảng 0,7 giây để trả lời "đồng ý" khi Alice hỏi xác nhận; 👍 cũng được hiểu là lời khen | Bật khi camera bật |
| **Gật / lắc đầu** | Trả lời "đồng ý" / "không" mà không cần nói | Tắt |
| **Gợi ý khuôn mặt chủ máy** | Gợi ý máy đang có đúng chủ ngồi trước, *không* dùng để xác thực | Tắt |
| **Biểu cảm** | Thử nghiệm: ước lượng biểu cảm, chỉ hiện ở panel debug | Tắt |

Cử chỉ và gật/lắc đầu chỉ trả lời được một câu hỏi xác nhận **đang chờ sẵn**; khi Alice chưa hỏi gì, chúng không kích hoạt lệnh nào.

**Điều khiển:** Nói *"Alice tắt camera"*: lệnh này chạy thẳng ở máy, không qua LLM.

**Cài đặt:** các model nhận diện không đi kèm repo và không tự tải khi khởi động. Cài một lần, bằng đúng Python đang chạy Alice (script kiểm SHA-256 từng model):

```bash
python packaging/install_camera_models.py             # hiện diện + khuôn mặt
python -m pip install --no-deps -r src/requirements-gesture.txt
python packaging/install_camera_models.py --gesture   # cử chỉ tay
```

Biến cấu hình chính là `CAMERA_ENABLED` (mặc định `true`). Tốc độ nhận diện thực tế phụ thuộc webcam, ánh sáng và tải máy.

**Riêng tư:**

- Không lưu ảnh. Khung hình xem trước chỉ nằm trong RAM khi panel debug mở.
- Khuôn mặt chủ máy được lưu dưới dạng vector đã mã hoá bằng Windows DPAPI, chỉ sau khi bạn đồng ý đăng ký, và xoá được bất cứ lúc nào. Gợi ý khớp không đổi hồ sơ và không cấp quyền gì.
- Tạm dừng camera là đóng hẳn webcam.

Thiết kế và ranh giới dữ liệu: [đặc tả](docs/camera_ai_spec.md), [kiến trúc](docs/camera_ai_architecture.md), [riêng tư/bảo mật](docs/camera_ai_security_privacy.md).

</details>

<details>
<summary><b>Bảo mật &amp; riêng tư</b></summary>

![Ranh giới bảo mật, cảm biến cục bộ và cầu nối ngoại vi](assets/privacy_bridges.svg)

- Cầu nối Chrome chỉ lắng nghe ở `127.0.0.1` và **chỉ nhận kết nối từ tiện ích**, website
  không giả mạo được.
- Hành động khó hoàn tác bị chặn ở cổng xác nhận **trong code**, không phụ thuộc model.
- Nội dung từ bên ngoài (trang web, thân email) được **đánh dấu là dữ liệu, không phải lệnh**
  trước khi đưa vào prompt.
- Thứ **sắp rời máy** (địa chỉ nhận, tên miền sắp mở) được tách ra và trưng lên panel trước khi
  hỏi — vì tai không phân biệt được `google.com.evil.example` với `google.com`, còn mắt thì có.
- Đóng ứng dụng chạy qua danh sách tham số, không qua shell — không chèn lệnh được.
- Mỗi lượt ghi một dòng **nhật ký kết quả**, và `cd src && python -m memory.alerts` soi nhật ký đó tìm
  dấu hiệu bị tấn công — vì mọi lớp phòng ngừa chỉ nâng chi phí tấn công chứ không triệt tiêu,
  mà không biết mình đã bị chọc thủng thì mất luôn cơ hội phản ứng.
- Hồ sơ, nhân cách, danh bạ, token Google, giọng thu để clone đều nằm trên máy bạn và đã được
  loại khỏi repo.
- Đọc màn hình **tự tắt** khi dùng LLM trực tuyến, để nội dung màn hình không rời máy.

</details>

<details>
<summary><b>Hạn chế đã biết</b></summary>

- **Windows only** — điều khiển hệ thống dựa vào thư viện riêng của Windows.
- **Chất lượng phụ thuộc model.** Model nhỏ chạy máy hay chọn sai hoặc quên gọi công cụ; hệ
  thống có sẵn nhiều lớp bù nhưng không thay thế được model tốt.
- **Chưa khử vọng âm.** Ngắt lời giữa chừng hoạt động nhưng không hoàn hảo vì micro vẫn nghe
  thấy chính giọng trợ lý.
- **Đọc kết quả tìm kiếm dựa vào cấu trúc trang Google/DuckDuckGo** — hai trang này đổi giao
  diện thì phải chỉnh lại.
- **Nội dung web và chữ trên màn hình là dữ liệu không đáng tin.** Trợ lý có thể bị dẫn dụ bởi
  chỉ dẫn giấu trong đó; cổng xác nhận là lớp phòng vệ chính.

Danh sách đầy đủ các lỗi và điểm nghẽn đã biết, kèm trạng thái đã sửa hay còn mở, nằm trong
[báo cáo đánh giá kiến trúc](docs/architectural_audit_report.md).

</details>

<details>
<summary><b>Tech Stack &amp; Acknowledgments</b></summary>

### Core Dependencies
- **[python-dateutil](https://github.com/dateutil/dateutil)** — RFC 5545 `RRULE` recurrence expansion.
- **[Pydantic](https://github.com/pydantic/pydantic)** — Strict schema validation for the LLM-to-Core contract.

### Architectural Inspirations
This scheduling core is written from scratch as a local-first, deterministic module, drawing architectural inspiration from:
- **[APScheduler](https://github.com/agronholm/apscheduler)** — Single next-wakeup timer pattern, misfire grace periods, and reminder coalescing.
- **[recurring-ical-events](https://github.com/niccokunzmann/recurring-ical-events)** — Window-based lazy recurrence expansion, `EXDATE`, and `RECURRENCE-ID` single-occurrence overrides.
- **[Cal.com](https://github.com/calcom/cal.com)** — Separation between recurring availability/routines and date-specific overrides.
- **[portion](https://github.com/AlexandreDecamps/portion)** — Half-open interval algebra for deterministic conflict detection and free-slot subtraction.

</details>
