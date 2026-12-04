"""Đoạn prompt riêng của feature `schedule` (router case "schedule").

Chuyển nguyên văn từ `llm/prompt_texts.py::CASE_SCHEDULE` (2026-08-25).
Hai hằng ở đây phục vụ hai lượt LLM khác nhau — xem chú thích ở
`ROUTER_HINT` bên dưới.
"""

CASE_SCHEDULE = (
    "Nhóm HẸN GIỜ & LỊCH. 'nhắc tôi X lúc T' -> schedule_reminder (chỉ NHẮC, đừng hứa tự làm). "
    "'lúc T hãy mở/làm Y' -> schedule_action với command=Y (trợ lý TỰ LÀM). "
    "Lịch ngữ cảnh, tìm giờ trống, dời/huỷ/xem lịch, ghi đè, hoãn ('hoãn X phút'), hoàn tác -> "
    "smart_schedule (add_task|add_event|move_item|cancel_item|query_free_slots|set_day_override|"
    "snooze_reminder|list_schedule|undo); date:{type:absolute|day_offset|weekday|month_day,...}, "
    "time:{type:clock|window|relative_to,...}. Đừng tự bịa giờ; dùng bảng 14 ngày."
)

# Dòng mô tả case gửi cho BỘ PHÂN LOẠI (prompt ROUTER), khác `CASE_*` ở trên là
# chỉ dẫn gửi cho lượt LÀM VIỆC. Hai vai trò khác nhau nên tách hẳn hai hằng.
ROUTER_HINT = "- schedule: hẹn GIỜ / LỊCH — nhắc việc, dời/huỷ/xem lịch, tìm giờ trống, hoãn nhắc, hoặc hẹn TỰ LÀM việc vào giờ đó"
