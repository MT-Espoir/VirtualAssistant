# Yêu cầu riêng tư và bảo mật cho Camera AI

**Trạng thái:** Chủ máy đã báo camera thử ổn, duyệt lời chào LLM và xác nhận tay/đầu. LLM camera chỉ viết lời chào text qua quota riêng; Face Auth/Emotion giữ phạm vi local. Phần tích hợp mới chưa được chạy thử trong phiên chỉnh sửa.
**Phiên bản:** 0.6 · 2026-09-28
**Tài liệu liên quan:** [Đặc tả](camera_ai_spec.md) · [Kiến trúc](camera_ai_architecture.md)

## 1. Nguyên tắc

1. Webcam chỉ xử lý trên máy Alice; frame không mặc định rời process/máy.
2. Camera đang hoạt động phải nhìn thấy được và có thao tác pause/disable dễ tìm.
3. Face Auth và expression là các capability opt-in độc lập. Gesture mặc định chạy khi camera chạy theo quyết định chủ máy; bật camera presence không đồng nghĩa đồng ý enrollment/face template.
4. Chỉ giữ dữ liệu cần cho một thao tác đang diễn ra. Không lưu video/ảnh/face crop mặc định.
5. Tách kết quả nhận diện khỏi danh tính cho tới khi user consent; không đưa biometric data vào log, IoT, LLM, telemetry hoặc crash dump do ứng dụng tạo.
6. Không dùng confidence model làm bảo đảm an ninh. Hành động nhạy cảm cần cổng riêng, fallback và xác nhận rõ.
7. Camera observation và log không phải lời gọi LLM. Camera Return đi qua temporal filter, policy gate và coordinator trong RAM; owner đã duyệt mode `llm` cho lời chào text với quota SQLite và client riêng. Raw frame/label không vào prompt; có local fallback. Xem [thiết kế tích hợp](camera_llm_integration.md).
8. Loại thiết bị và vai trò camera được tách riêng. Capability workstation không chạy trên camera phòng hoặc source chưa phân loại.

## 2. Phân loại dữ liệu

| Dữ liệu | Mục đích | Nơi xử lý | Thời gian giữ mặc định | Được gửi đi? |
|---|---|---|---|---|
| Raw camera frame | CV inference/preview | Memory trong capture process; shared reference trong cùng process | Chỉ đủ xử lý frame; không persist | Không |
| Debug preview JPEG | Kiểm tra ảnh/overlay | Memory khi CAMERA tab visible | Xóa khi ẩn panel/dừng service | Không |
| Face crop | Face/Auth/expression inference | Memory module provider | Hủy sau inference | Không |
| Face embedding/template | Face Auth nếu user bật và enrol | Kho local bảo vệ riêng | Tồn tại tới khi chủ máy xóa enrollment; tắt matching chỉ ngừng dùng, không tự xóa template hiện tại | Không |
| Profile-match suggestion | Chỉ hiển thị gợi ý local | UI nội bộ; không đổi hồ sơ chủ máy | Event TTL ngắn; không lưu lịch sử mặc định | Không |
| Expression estimate | Chẩn đoán model khi opt-in | Provider local → chỉ debug panel | Estimate hiện tại có TTL ngắn; log phiên giới hạn trong RAM, xóa khi clear/thoát | Không |
| Hand landmarks | Phân loại thumbs-up/OK khi camera chạy | Local worker memory | Frame hiện tại; không persist | Không |
| Proximity band `near/far/unknown` (future) | Loại bớt tín hiệu ở xa cho workstation return | Reducer local theo calibration từng camera | TTL ngắn; calibration metadata nhỏ nếu bật, không có ảnh | Không |
| Head pose/gesture `yes/no/unknown` (future) | Pending confirmation của Alice | Local worker memory | Chuỗi landmark/góc chỉ tồn tại trong lúc phân loại; event ID ngắn hạn | Không |
| Workstation near candidate / camera absence episode | Quyết định một lần thử chào | RAM tại ReturnCoordinator; debug chỉ ghi reason/counter | Trong phiên; không vào SALM storage | Observation/episode không gửi; có thể yêu cầu LLM viết lời chào generic |
| Camera LLM quota ledger | Giới hạn số camera welcome attempt qua restart | SQLite local độc lập | Attempt giữ tối đa cửa sổ 24 giờ; high-water clock giữ tới khi xóa store | Không; chỉ hash khóa attempt và timestamp |
| Desktop ReturnEvent (hiện có) | SALM chào khi desktop AWAY/SUSPENDED → PRESENT | SALM runtime/storage | Theo chính sách lưu trữ SALM hiện có | Lời chào desktop có thể dùng text LLM theo cấu hình hiện tại |
| Camera source metadata (future) | Chọn webcam/camera và capability | Config local | Tới khi chủ máy đổi cấu hình; tránh serial/IP nhạy cảm | Không |
| Presence event | IoT room policy | IoT API loopback có token | Gateway giữ state volatile theo TTL hiện tại | Có, chỉ `room_id/present/confidence` tới 127.0.0.1 |
| Debug log | Vận hành | Debug panel/in-memory queue | Panel giới hạn dòng; producer bus hiện giới hạn 1024 event và báo số bị bỏ | Không |

Embedding là dữ liệu nhạy cảm có thể liên kết danh tính, dù không phải ảnh gốc. Chỉ cho phép lưu template mã hóa trong kho local được bảo vệ theo user OS; không lưu raw source image/crop, template trong log, network payload, roaming/cloud backup, hoặc bản sao file không bảo vệ.

### Cơ chế bảo vệ template Windows v1 (hiện thực)

- Lưu một template đã enrol trong thư mục dữ liệu cục bộ của Alice dưới `%LOCALAPPDATA%`; đặt ACL giới hạn user Windows hiện tại.
- Mã hóa bytes template bằng Windows DPAPI với scope `CurrentUser` qua `CryptProtectData`; không tự sinh/lưu khóa mã hóa trong config. Không dùng scope `LocalMachine` vì mọi user/process trên máy có thể giải mã dữ liệu theo scope này.
- Chỉ ghi ciphertext ra đĩa; giải mã trong memory ngay trước inference, xóa buffer tạm best-effort sau đó. Không lưu ảnh enrol/crop. Tắt Face Auth chỉ ngừng inference; thao tác xóa enrollment mới xóa record template.
- Tắt roaming/cloud backup mặc định. Nếu DPAPI không giải mã được sau đổi user/máy/profile, fail closed và yêu cầu enrol lại; tuyệt đối không hạ cấp sang plaintext. Xóa record không được quảng bá như secure erase vật lý trên SSD.
- Giới hạn cần hiểu: DPAPI `CurrentUser` ngăn user OS khác hoặc bản sao file đơn lẻ giải mã trong điều kiện thông thường, nhưng ứng dụng/malware chạy dưới cùng Windows user có thể yêu cầu DPAPI giải mã. Vì vậy vẫn cần bảo vệ account và không coi Face Auth v1 là security boundary.

Face Auth v1 hiện lưu ciphertext bằng DPAPI `CurrentUser`, ACL theo SID và không lưu ảnh enrol. Đây là bảo vệ local cho ứng dụng cá nhân, không phải ranh giới bảo mật trước process/malware chạy dưới cùng Windows user; mất khả năng giải mã thì yêu cầu enrol lại, không fallback plaintext. Khi thay runtime/installer/Windows profile, cần giữ kiểm tra compatibility như release gate. Microsoft mô tả `CurrentUser` gắn dữ liệu với cùng user; scope `LocalMachine` cho phép user khác trên máy giải mã. Xem [DPAPI .NET guide](https://learn.microsoft.com/en-us/dotnet/standard/security/how-to-use-data-protection), [DataProtectionScope](https://learn.microsoft.com/en-us/dotnet/api/system.security.cryptography.dataprotectionscope) và [CryptProtectData](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata).

## 3. Ranh giới tin cậy và luồng được phép

```mermaid
flowchart LR
    W[Phần cứng webcam]
    CAP[Capture + frame giới hạn trong memory]
    V[Vision worker local]
    UI[UI Alice local / AssistantBus]
    COORD[ReturnCoordinator trong memory]
    DESK[SALM ReturnEvent desktop hiện có]
    LOCAL[Lời chào camera local]
    CAM_POLICY[Adapter text camera + quota bền]
    AUTH[Kho enrollment/template local]
    GW[IoT Gateway 127.0.0.1]
    DESK_POLICY[Chính sách lời chào desktop hiện có]
    LLM[Nhà cung cấp LLM]
    NET[Mạng / cloud]

    W --> CAP --> V
    V -->|observation local có kiểu| UI
    V -->|template auth chỉ khi opt-in| AUTH
    V -->|presence boolean + phòng + confidence| GW
    V -->|tương lai: chỉ near candidate| COORD
    DESK --> COORD
    COORD -->|mode camera local| LOCAL
    COORD -->|mode camera llm| CAM_POLICY
    CAM_POLICY -->|text lời chào chung có giới hạn| LLM
    CAM_POLICY -->|bị từ chối hoặc lỗi| LOCAL
    COORD -->|nguồn desktop| DESK_POLICY
    DESK_POLICY -->|khi được cấu hình| LLM
    CAP -. không có đường frame .-> LLM
    CAP -. không có đường frame .-> NET
    V -. không embedding, emotion hay gesture .-> GW
```

Ứng dụng chỉ có hai đường ra ngoài được phép: presence qua IoT API loopback có xác thực, và yêu cầu viết lời chào text chung chung (đã được chủ máy duyệt) qua adapter camera welcome có quota. Presence IoT vẫn volatile theo TTL và không được chuyển tiếp tới MQTT/LAN/cloud. Schema IoT của camera từ chối frame/base64, crop, embedding, danh tính, emotion và gesture. Adapter text LLM không nhận frame camera, score, proximity band, pose, camera ID, metadata episode hay log; nó chỉ gửi greeting contract/persona/cách xưng hô/kind/style. Desktop Return giữ chính sách hiện có. Truy vấn vision-language vẫn là một phạm vi đồng ý riêng do người dùng chủ động kích hoạt.

[Điều khoản API MediaPipe của Google](https://developers.google.com/edge/mediapipe/legal/tos) nêu rằng đầu vào ảnh/video ở lại trên thiết bị, nhưng API đóng gói có thể liên hệ Google và gửi số liệu sử dụng/hiệu năng. Ví dụ Google liệt kê gồm số lần inference/phiên, hiệu năng phần cứng, app ID, loại media chung và hệ thống/phiên bản host. Request mạng cũng có thể làm lộ metadata IP theo chính sách riêng tư của Google. Điều khoản này không mô tả việc gửi ảnh webcam hay dùng ảnh để huấn luyện model; nhưng chưa xác lập được rằng wheel này hoạt động hoàn toàn không dùng mạng.

Ghi chú nhiều camera: chỉ nguồn local hướng vào bàn làm việc được chọn tường minh mới được dùng cho Face Auth/Emotion/Hand/Head/Workstation Return. Camera quan sát phòng hoặc camera IP/RTSP trong tương lai không thừa hưởng các quyền đó. Hỗ trợ camera mạng sẽ kéo theo thông tin đăng nhập stream, metadata LAN và hành vi kết nối lại; cần review riêng trước khi hiện thực. Ứng dụng hiện chỉ hỗ trợ một nguồn webcam, chưa có registry camera hay stream mạng.

## 4. Kịch bản đe doạ và biện pháp kiểm soát

| Mối đe doạ/kịch bản | Tác động | Biện pháp bắt buộc |
|---|---|---|
| Người dùng không biết webcam đang bật | Bất ngờ về riêng tư | Chỉ báo camera thường trực, trạng thái capability có tên, có pause/disable; riêng panel debug không được coi là chỉ báo hoạt động |
| Preview debug vô tình được lưu hoặc ghi vào log | Lộ ảnh | API preview không có đường dẫn file/phương thức ghi; chỉ giữ một frame trong memory; ẩn panel xóa frame ở UI/service; test kiểm tra không có artifact/payload mạng |
| Client IoT hoặc model tương lai nhận raw frame | Rò rỉ dữ liệu / giao diện phình dần | Schema có kiểu theo allowlist; frame không bao giờ vào AssistantBus/LLM/IoT; validate schema tại ranh giới consumer |
| Giả mạo khuôn mặt bằng ảnh/video/phát lại | Gợi ý hồ sơ sai hoặc tuyên bố an ninh sai | Với gợi ý hồ sơ: nói rõ giới hạn và giữ lựa chọn hồ sơ thủ công; trước mọi mục đích bảo vệ: yêu cầu liveness/challenge, kiểm thử tấn công, giới hạn số lần thử và fallback |
| Khớp sai hoặc chất lượng thấp | Sai hồ sơ/hành động | Đánh giá chất lượng matching và giữ lựa chọn thủ công cho phạm vi tiện ích; trước mục đích bảo vệ: duyệt ngưỡng FAR/FRR và cấm hành động tác động lớn chỉ dựa vào khuôn mặt |
| Kho embedding bị đánh cắp | Liên kết sinh trắc học | Lưu mã hóa theo user, ACL chặt, không có template thô trong log, có hành vi xóa và xoay khóa |
| Gói model độc hại/bị thay đổi | Thực thi code/rò rỉ dữ liệu | Pin checksum dependency/model, nguồn cài và license tường minh, không tải lúc khởi động, kiểm tra quy trình cập nhật |
| Gesture false trigger | Có thể xác nhận nhầm pending action | Một tay, pose rõ, temporal debounce, chống lặp, cooldown, pause camera; cần QA ảnh/video và người khác trong khung |
| Provider crash/treo | App suy giảm hoặc output cũ không an toàn | Theo dõi sức khỏe process/thread, timeout inference, hết hạn, restart có backoff; kết quả cũ trở thành unknown |
| Presence cũ sau khi mất camera | Tự động hóa IoT tiếp tục sai | Trạng thái local thành unknown/unavailable; với API boolean hiện tại, chỉ gửi `false` để thu hồi trạng thái dương cũ/fail closed. Auto-on hiện chỉ nhận `present=true` còn mới; false hoặc presence hết hạn sẽ chặn nó và không kích hoạt hành động nào dựa trên vắng mặt. Quy tắc dựa trên vắng mặt trong tương lai cần trạng thái `present/absent/unknown` |
| Máy dùng chung/nhiều người | Đăng ký nhầm hoặc capture ngoài ý muốn | Enrollment gắn với tài khoản chủ máy; tính năng danh tính tắt được; quyết định có bỏ qua người chưa đăng ký hay không |
| Nhãn biểu cảm bị hiểu thành sự thật về trạng thái tinh thần | Can thiệp không phù hợp | Dùng cụm "ước lượng biểu cảm", không bao giờ suy ra sức khỏe tinh thần/ý định, mặc định không có can thiệp chăm sóc tự động |
| Có người đi ngang phía sau hoặc bên cạnh bàn | "Chào mừng trở lại" ngoài ý muốn | Chỉ nguồn hướng bàn làm việc được chọn; cần camera đã ghi near trước đó và một episode vắng mặt đáng tin kéo dài, ROI near local + dwell + số mẫu tối thiểu + chất lượng; mơ hồ thì unknown; không gọi người đó là chủ máy |
| Proxy kích thước mặt bị mô tả thành khoảng cách thật | Tuyên bố sai rằng ai đó ở gần/trong vùng an toàn | Chỉ phát `near/far/unknown` tương đối đã hiệu chỉnh; không bao giờ dùng làm số đo mét hay ranh giới an ninh |
| Camera/nhãn dao động tạo ra lời gọi LLM chủ động lặp lại | Chi phí API bất ngờ và nói lặp | Mẫu/log không thể gọi LLM; mỗi episode một lần thử chào; mode llm dùng quota bền tính từ lúc bắt đầu gọi (900 giây, 3/giờ, 12/24 giờ), một model không retry, có fallback local |
| Camera mới âm thầm có quyền AI workstation | Kết quả face/gesture đến từ sai phòng/nguồn | Tách `device_kind` khỏi `role`; allowlist capability tường minh theo từng camera; role chưa biết thì từ chối tính năng tương tác |
| Log camera tràn queue hoặc chặn capture | Trễ voice/UI và tăng RAM | Giới hạn/gộp `AssistantBus._debug_q` ngay ở bus producer, không chỉ ở panel; nhịp log theo module, bộ đếm tổng hợp; không làm I/O/API trên thread capture |

## 5. Đồng ý và vòng đời dữ liệu

### Camera presence

Ứng dụng hiện khởi động `CameraService` khi `CAMERA_ENABLED` là true, và mặc định hiện là true. Trước khi mở rộng việc dùng camera, trạng thái hoạt động phải nhìn thấy được ngoài chế độ debug và có pause/disable. Tắt camera sẽ dừng capture và vô hiệu presence; các consumer local báo unavailable/unknown. Vì IoT API hiện chỉ nhận boolean, chỉ gửi `false` để thu hồi trạng thái dương trước đó/fail closed; đây không phải bằng chứng phòng trống. Auto-on hiện chỉ được mở bởi `present=true` còn mới, nên false/hết hạn sẽ chặn nó và không có hành động nào dựa trên vắng mặt được chạy. Mọi quy tắc dựa trên vắng mặt trong tương lai phải nâng hợp đồng lên `present/absent/unknown` trước. Gateway giữ trạng thái trong memory volatile có TTL và hiện không chuyển tiếp tới MQTT/LAN/cloud. Ẩn panel debug dừng mã hóa preview và xóa frame preview, nhưng không dừng camera.

### Face Auth

1. Người dùng bật Face Auth tách biệt với webcam/presence.
2. Màn hình enrollment giải thích model, lưu trữ local, mục đích và yêu cầu xác nhận rõ ràng.
3. Chỉ capture đủ mẫu enrollment cần cho chất lượng; hiện nút hủy và trạng thái camera đang bật.
4. Tạo template ngay trên máy; xóa crop nguồn ngay lập tức.
5. Lưu template được bảo vệ theo user OS. Không đồng bộ cloud nhiều người dùng, không ghi vào log ứng dụng.
6. Có hai điều khiển riêng "tắt Face Auth" và "xóa enrollment". Tắt sẽ dừng inference và xóa gợi ý hiện tại nhưng giữ template đã mã hóa để chủ máy có thể bật lại; xóa sẽ loại bỏ bản ghi đã mã hóa. UI phải giải thích sự khác biệt này.
7. `unknown`, lỗi provider và mẫu chất lượng thấp không bao giờ được map vào hồ sơ đã đăng ký; không có khuôn mặt đạt điều kiện thì trả `not_matched`. Liveness không thuộc gợi ý hồ sơ v1.

Enrollment không được xảy ra từ frame presence thông thường mà không có thao tác riêng của người dùng. Mặc định các lần thử khớp hồ sơ không được lưu thành dòng thời gian danh tính; luồng tiện ích này không xác minh danh tính và không bảo vệ tài sản hay hành động nào.

### Emotion / expression

Opt-in riêng; mọi công tắc, trạng thái sức khỏe và hiển thị kết quả Emotion chỉ nằm trong panel debug. UI Alice thông thường, avatar, HUD, thông báo và giọng nói không hiển thị hay hành động theo ước lượng biểu cảm. v1 chỉ phát một ước lượng chẩn đoán ngắn hạn trong panel đó; nhãn phải thể hiện độ không chắc chắn và có `unknown` khi chất lượng không đủ. Nó không cá nhân hóa hành vi. Không huấn luyện, không lưu lâu dài hay xuất lịch sử biểu cảm; có thể có log debug giới hạn trong memory cho phiên hiện tại. Kết quả không thể tự động đổi DND, lời nhắc chăm sóc, điều hòa, nhắc việc hay quy tắc an toàn/nghiệp vụ khác. Đóng panel debug không tạo ra đường hiển thị nào khác.

### Gesture

Xử lý gesture mặc định chạy mỗi khi camera đang capture, kể cả khi Alice thu nhỏ. Pause/stop camera sẽ kết thúc inference. Frame và landmark ở lại trên máy và chỉ tồn tại tạm thời. Chỉ chấp nhận thumbs-up và OK. Cả hai pose xác nhận một hành động đã chờ sẵn trước khi phát hiện, qua cùng đường `agent.confirm_pending("yes")` như voice/UI; thumbs-up còn cập nhật mood persona trong memory như một lời khen. Gesture không thể tạo lệnh mới. Chính sách luôn bật này nghĩa là một bàn tay khác hoặc ảnh/video trong khung hình có thể xác nhận hành động đang chờ; đừng coi gợi ý Face Auth là bằng chứng an ninh. Cần review các lần kích hoạt nhầm trên webcam đích trước khi dựa vào kiểu nhập này cho hành động có hậu quả.

### Proximity và Workstation Return (đã có code shadow, kích hoạt ở tương lai)

Chỉ camera local hướng vào bàn làm việc mới được ước lượng proximity. Kết quả là vùng tương đối `near/far/unknown`, gắn với hiệu chỉnh của từng camera; không phải mét vật lý hay khoảng cách an ninh. Dùng lại bounding box của detector presence; không mở detector riêng cho việc này. Chưa hiệu chỉnh, frame cũ, chất lượng thấp, nhiều khuôn mặt, bị che, ánh sáng/tư thế không ổn định đều cho `unknown`; unknown không bao giờ được hiểu là vắng mặt hay far. Thay đổi độ phân giải/zoom/model có thể tự động vô hiệu hiệu chỉnh. Việc dời camera vật lý không phát hiện tin cậy được từ metadata nên cần hiệu chỉnh lại thủ công hoặc xử lý drift thận trọng. Hiệu chỉnh chỉ lưu ngưỡng/phiên bản/metadata nguồn, không lưu frame.

`workstation_near_candidate` là bằng chứng local tạm thời, không phải danh tính và không phải lời chào. Để nhận ra việc ngồi xuống trước khi có thao tác bàn phím, một episode vắng mặt của camera phải ghi nhận `near` trước đó, rồi `far` đáng tin kéo dài hoặc `no_face` với frame tốt, rồi `near` ổn định mới; khởi động camera, pause, kết nối lại, mờ và `unknown` không tính là vắng mặt. Episode `no_face` là bằng chứng yếu, cần chất lượng frame tốt và không có tương tác desktop gần đây. Riêng camera không xác định được chủ máy. ReturnCoordinator gộp sự kiện camera và desktop theo episode vắng mặt, dùng lock/suspend làm quyền phủ quyết, và không sửa presence, clock, care của SALM hay IoT. Nếu camera lỗi, hành vi SALM chỉ dựa trên desktop như hiện tại vẫn tiếp tục. Candidate chỉ nằm trong RAM/debug; ReturnEvent desktop hiện có vẫn được SALM lưu. Tính năng này không được cảnh báo, báo động, theo dõi người lạ hay kích hoạt hành động an ninh nơi công cộng; những việc đó nằm ngoài phạm vi hiện tại một cách tường minh.

### Cử chỉ đầu (đã có code shadow, xác nhận là opt-in)

Head pose/landmark ở lại trên máy và chỉ tồn tại tạm thời. Chỉ một chuỗi gật/lắc được phân loại đầy đủ mới phát ra kết quả `yes`/`no` trong allowlist, và chỉ khi có pending confirmation tương ứng bắt đầu trước chuyển động đầu. Một arbiter xác nhận thị giác dùng chung kiểm tra kết quả đầu/tay theo cùng chính sách pending-ID/thời điểm pose/lock; yes/no trái nhau trong cửa sổ ngắn đều bị bỏ trước khi có tác dụng phụ. Sự kiện chỉ được dùng một lần và bị bỏ khi pending không khớp hoặc hết hạn. Mờ, bị che, chuyển động mơ hồ, không có hành động đang chờ, camera pause hoặc role không rõ đều không làm gì. Cử chỉ đầu không bao giờ tạo request Agent, tool call hay cảnh báo an ninh. Nhãn/trạng thái tính năng gesture chỉ là chẩn đoán trong panel debug CAMERA.

### Sự kiện camera và quota LLM (tích hợp đã được chủ máy duyệt)

Không mẫu, thay đổi score/nhãn, log debug hay lỗi model nào được gọi LLM. Một episode camera Return được chấp nhận có thể dùng mode `llm`, được duyệt ngày 2026-09-28, để yêu cầu text lời chào chung chung qua client riêng và quota SQLite bền. Ghi nhận lần thử trước khi gọi; tính cả lỗi/timeout, không bao giờ hoàn lại hay retry, và giữ quota qua restart. Mặc định: tối thiểu 900 giây giữa hai lần, 3 lần thử/giờ và 12 lần/24 giờ; cấu hình chỉ được siết chặt hơn các giới hạn này. Từ chối khi storage không khả dụng hoặc đồng hồ bị lùi. Chỉ một lời gọi chạy cùng lúc và deadline mặc định 5 giây là hai kiểm soát độc lập. Chỉ gửi greeting contract, persona hiện có, cách xưng hô đã làm sạch, kind và style; không bao giờ gửi observation, log hay metadata episode/nguồn. ReturnEvent desktop giữ chính sách của nó. Đây là giới hạn lời gọi camera welcome, không phải trần chi phí cho mọi API của Alice. Xem [thiết kế tích hợp](camera_llm_integration.md).

## 6. Chính sách log và chẩn đoán

Các trường được phép: trạng thái camera/module, alias index camera hoặc ID camera local, role nếu đã cấu hình, số thứ tự frame, kích thước, thời gian lấy mẫu/inference, số frame bị bỏ, định danh/phiên bản detector/model, bộ đếm, dải confidence, trạng thái sự kiện/mã lỗi và timestamp. Với chẩn đoán proximity/cử chỉ đầu trong tương lai, chỉ ghi band/nhãn/chất lượng trong allowlist và lý do từ chối sự kiện, không ghi tọa độ box, quỹ đạo kích thước mặt hay giá trị landmark bên dưới. Tránh ghi serial thiết bị thô, địa chỉ stream và thông tin đăng nhập.

Không bao giờ ghi log: bytes frame, đường dẫn ảnh, crop, embedding, mẫu enrollment, tên đối tượng, score auth chính xác hay mô tả cảm xúc tự do. Nếu cần score chính xác để debug khi phát triển, phải có cờ debug riêng chỉ chạy local và che nó khỏi log lâu dài; panel mặc định dùng chi tiết đã giới hạn/làm tròn.

`clear` trên panel debug xóa text log đang hiển thị. Ẩn preview xóa tham chiếu ảnh. Log kết quả/trạng thái/lỗi Emotion đi qua queue sự kiện debug trong memory tới panel debug, nơi text hiển thị có giới hạn; queue producer `AssistantBus._debug_q` hiện giới hạn 1024 event, có bộ đếm số bị bỏ và ưu tiên lỗi/chuyển trạng thái. Chẩn đoán camera không bao giờ được ghi vào file log ứng dụng thông thường, console, user-memory, lịch sử hoạt động, MQTT, SALM hay UI thông thường. Log chẩn đoán là metadata vận hành, không bao giờ kích hoạt API. Việc lưu `ReturnEvent` của SALM desktop là một đường riêng đã có.

## 7. Kiểm soát model, dependency và license

- Lưu manifest cho mọi model: nguồn gốc, URL/văn bản license, checksum, phiên bản, backend, mục đích, giả định dữ liệu/đầu vào và bộ dependency runtime.
- Để dependency vision tùy chọn ngoài phần cài đặt lõi. Chỉ bật một capability khi dependency và manifest model đều hợp lệ.
- Không tự tải weights model khi app khởi động. Bước cài model phải cho thấy weights lấy từ đâu và kiểm SHA-256.
- Đánh giá lại các model đóng gói khi phân phối lại Alice. License code của InsightFace khác với quyền dùng model pretrained; dự án upstream ghi weights pretrained công khai chỉ dùng cho nghiên cứu phi thương mại trừ khi có license riêng. Code EmotiEffLib ghi Apache-2.0; vẫn cần ghi lại chính xác artifact model và dependency. Repository MediaPipe ghi Apache-2.0; cũng cần kiểm tra điều khoản của asset model `.task` được chọn.
- Pin phiên bản và kiểm tra hỗ trợ wheel Python/runtime trên môi trường đóng gói Windows đích.

## 8. Cổng phát hành

### Bảo trì profile-match v1 và trước mọi phạm vi sử dụng rộng hơn

- [ ] Đã định nghĩa mục đích và hành động được phép; v1 không dùng cho đăng nhập OS hay điều khiển tác động lớn.
- [ ] License model và weights đã được duyệt cho mục đích phân phối/sử dụng dự kiến.
- [ ] Đã hiện thực bảo vệ lưu trữ template và ngữ nghĩa xóa.
- [ ] Đã ghi lại phương pháp đánh giá chất lượng matching, mục đích chỉ để tiện lợi, câu chữ nêu giới hạn và fallback thủ công.
- [ ] Chỉ báo camera và điều khiển pause hoạt động ngoài chế độ debug.
- [ ] Xác minh không có ảnh thô hay template không bảo vệ nào tới log, mạng, MQTT, LLM hoặc file thông thường; kho template local theo user có bảo vệ là nơi lưu duy nhất được phép.
- [ ] Xác nhận lớp bọc DPAPI `CurrentUser` chạy được với Python/runtime/installer của app; giải mã thất bại phải fail closed và yêu cầu đăng ký lại.

Trước mọi mục đích tương lai có bảo vệ tài sản/hành động, cần thêm threat model liveness/spoof, xử lý challenge/tấn công đã được kiểm thử, và ngưỡng FAR/FRR được duyệt kèm quần thể và phương pháp kiểm thử. Mục đích đó cần một phạm vi được duyệt riêng.

### Trước khi phát hành expression

- [ ] Opt-in riêng; mọi công tắc, trạng thái và hiển thị kết quả chỉ nằm trong panel debug, với câu chữ ghi rõ là ước lượng biểu cảm.
- [ ] Không kết quả Emotion nào tới `AssistantBus.emotion`, avatar, HUD, thông báo, giọng nói, log ứng dụng, agent, memory hay IoT.
- [ ] Output không được dùng cho tuyên bố về sức khỏe/trạng thái tinh thần hay quyết định chăm sóc tự động.
- [ ] Không có timeline hay xuất dữ liệu lâu dài; log debug giới hạn trong phiên hiện tại, và tắt sẽ dừng inference và bỏ ước lượng hiện tại.

### Trước khi phát hành gesture

- [ ] Panel debug hiện sức khỏe gesture; pause/stop camera dừng inference.
- [ ] Ánh xạ hai pose, giữ/thả/cooldown và từ chối nhiều tay đã được kiểm tra trên webcam đích.
- [ ] Xác nhận chỉ dùng một hành động đang chờ có sẵn qua `agent.confirm_pending`; không có lệnh mới hay đường IoT/tool trực tiếp.

### Trước khi phát hành proximity/Workstation Return

- [ ] Role ngữ nghĩa của camera là tường minh; `device_kind` có thể là `unknown` cho tới khi có liệt kê phần cứng. Chỉ camera local `workstation_facing` được chọn mới tạo candidate; ID phòng IoT không phải role camera.
- [ ] Hiệu chỉnh theo từng nguồn; đổi format/model/zoom tự động vô hiệu, dời camera vật lý cần hiệu chỉnh lại thủ công hoặc bị nghi drift; không giữ ảnh; hiệu chỉnh không hợp lệ trả `unknown`.
- [ ] `near/far/unknown` được mô tả là độ gần tương đối, không phải khoảng cách tính bằng mét hay ranh giới an ninh.
- [ ] Các ca shadow-mode gồm chủ máy ngồi, người đi ngang, mặt xa/một phần, nhiều khuôn mặt, ánh sáng kém, mờ, camera bị dời, camera pause, đọc mà không nhập liệu, video foreground khi vắng mặt, SALM unknown/away/suspended và fallback chỉ dùng desktop.
- [ ] Episode vắng mặt camera không coi startup/unknown/reconnect là vắng mặt, yêu cầu số mẫu hợp lệ tối thiểu cộng dwell, và được gộp với ReturnEvent desktop theo episode ID; không có lời chào chỉ từ camera khi máy đang lock/suspend.
- [ ] Không có cảnh báo an ninh, cảnh báo người lạ hay hành động an ninh nơi công cộng.
- [ ] Lời chào do camera kích hoạt đi qua mode local hoặc adapter llm riêng có quota; quota được ghi trước khi gọi, tính cả lỗi/timeout, giữ qua restart, và không có retry hay payload observation nào lọt ra.
- [ ] Mẫu/log dao động lặp lại không làm tăng số lời gọi API; load test xác nhận queue có giới hạn và capture/UI/voice vẫn phản hồi.

### Trước khi phát hành cử chỉ đầu hoặc thêm gesture

- [ ] Chạy shadow mode trước; kiểm thử chuỗi pose, mờ/bị che, biến thể trung tính, góc nhìn, nhiều khuôn mặt, pending action hết hạn/không khớp và thay đổi role camera.
- [ ] Sự kiện được chấp nhận phải có pending-confirmation ID có trước thời điểm bắt đầu pose và được dùng nguyên tử đúng một lần.
- [ ] Đầu và tay dùng chung một arbiter; yes/no trái nhau trong cửa sổ xung đột bị từ chối trước mọi tác dụng phụ của tool.
- [ ] Không mẫu đầu/tay hay log debug nào gọi LLM hoặc tạo request Agent mới.
- [ ] Mỗi hand gesture thêm vào phải có định nghĩa được chủ máy duyệt tường minh, ánh xạ tác dụng, chính sách false-positive và cờ rollback.

## 9. Các quyết định bảo mật/riêng tư còn mở

Quyết định đã ghi nhận của chủ máy: cài đặt cá nhân/phi thương mại; một hồ sơ host trong Face Auth v1; chấp nhận lưu template và đã hiện thực bằng DPAPI `CurrentUser` cùng ACL theo SID. Face Auth v1 chỉ hiển thị gợi ý; hồ sơ chủ máy vẫn hoạt động bất kể kết quả khớp. Nhiều hồ sơ đăng ký và tính năng danh tính/an ninh thuộc Face Auth v2 và cần đặc tả riêng. Chủ máy đã thử các capability camera AI đang hiện thực; đây không phải chứng nhận liveness hay an ninh. Chỉ báo camera, điều khiển pause hiện có và panel debug preview camera là một phần của baseline hiện tại.

Ngày 2026-09-28, sau khi báo các lần thử camera thành công, chủ máy đã duyệt câu chữ lời chào LLM khi quay lại và việc xác nhận pending bằng tay/đầu. Thiết kế kích hoạt ban đầu và quota được ghi trong [thiết kế tích hợp](camera_llm_integration.md); phiên chỉnh sửa đó không chạy thử tích hợp API trả phí/webcam. Các quyết định tương lai còn lại: mục tiêu chặt hơn cho lời chào sai, UX hiệu chỉnh lại/drift, ánh xạ hand gesture tiếp theo, và nhiều nguồn camera. Cảnh báo an ninh nơi công cộng vẫn nằm ngoài phạm vi. Xem [đặc tả tính năng](camera_ai_spec.md).

## 10. Tài liệu tham khảo

- [Chính sách license/model của InsightFace](https://github.com/deepinsight/insightface/blob/master/README.md) · [model zoo](https://github.com/deepinsight/insightface/blob/master/python-package/docs/model_zoo.md)
- [License và ghi chú backend của EmotiEffLib](https://github.com/sb-ai-lab/EmotiEffLib)
- [Hướng dẫn MediaPipe Hand Landmarker](https://developers.google.cn/edge/mediapipe/solutions/vision/hand_landmarker)
