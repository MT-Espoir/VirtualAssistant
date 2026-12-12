"""Đoạn prompt riêng của feature `schedule` (router case "schedule").

Chuyển nguyên văn từ `llm/prompt_texts.py::CASE_SCHEDULE` (2026-08-25).
Hai hằng ở đây phục vụ hai lượt LLM khác nhau — xem chú thích ở
`ROUTER_HINT` bên dưới.
"""

CASE_SCHEDULE = (
    "HẸN GIỜ & LỊCH. 'nhắc tôi X lúc T' -> schedule_reminder (chỉ NHẮC). "
    "'lúc T hãy mở/làm Y' -> schedule_action (command=Y, TỰ LÀM). "
    "Lịch/giờ trống/dời/huỷ/xem/ghi đè/hoãn/hoàn tác -> smart_schedule "
    "(add_task|add_event|move_item|cancel_item|complete_task|query_free_slots|"
    "set_day_override|snooze_reminder|list_schedule|undo); date:{type:...}, time:{type:...}. "
    "Đừng bịa giờ; dùng bảng 14 ngày. "
    "Xem lịch/sắp tới: gọi CẢ smart_schedule(list_schedule) (chứa EVENT) LẪN gws_calendar_* nếu có; "
    "Google lỗi vẫn KHÔNG dừng, báo lịch nội bộ (kèm list_reminders/list_tasks nếu có). "
    "Khoảng 'từ A đến B': truyền duration_min (phút) hoặc {start_time,end_time}; "
    "giờ 12h ('11:30 đến 2 giờ'->14:00) quy 24h rồi gọi thẳng move_item."
)

# Dòng mô tả case gửi cho BỘ PHÂN LOẠI (prompt ROUTER), khác `CASE_*` ở trên là
# chỉ dẫn gửi cho lượt LÀM VIỆC. Hai vai trò khác nhau nên tách hẳn hai hằng.
ROUTER_HINT = "- schedule: hẹn GIỜ / LỊCH — nhắc việc, dời/huỷ/xem lịch, tìm giờ trống, hoãn nhắc, hoặc hẹn TỰ LÀM việc vào giờ đó"
