"""ProactiveMonitor — vòng NỀN chủ động: bản tin sáng (1 lần/ngày) + quản trị pin yếu.

Trợ lý TỰ khởi xướng thay vì chỉ phản ứng. Tách logic THUẦN (`check_proactive`,
`muc_sang_khi_pin_yeu`) khỏi thread/psutil để test tất định. Fire qua callback
`on_brief()` / `on_battery(pct)` — service không biết TTS (app.py nối vào), giống scheduler.

Đường chạy ở đây KHÔNG có người để hỏi, nên nó không được dùng cổng xác nhận như mọi đường
khác; thay vào đó nó bị chặn bằng danh sách trắng cứng ở tầng registry (`Tool.tu_dong`).
Xem `docs/system_admin_spec.md` §5.3.
"""

import threading
from datetime import datetime

from utils.logger import get_logger

logger = get_logger(__name__)


def check_proactive(now, brief_time, last_brief_date, battery_pct, plugged,
                    battery_threshold, battery_warned):
    """Quyết định (THUẦN) nên fire gì. Trả (events, (last_brief_date_mới, battery_warned_mới)).

    events: danh sách con trong {'brief','battery'}.
    - brief: khi qua mốc giờ bản tin hôm nay và CHƯA đọc bản tin hôm nay.
    - battery: pin <= ngưỡng, ĐANG dùng pin, chưa cảnh báo (dedup tới khi cắm sạc lại).
    """
    events = []
    today = now.date()
    hh, mm = brief_time
    brief_moment = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if last_brief_date != today and now >= brief_moment:
        events.append("brief")
        last_brief_date = today

    if plugged:
        battery_warned = False                      # cắm sạc -> cho phép cảnh báo lại lần sau
    elif battery_pct is not None and battery_pct <= battery_threshold and not battery_warned:
        events.append("battery")
        battery_warned = True

    return events, (last_brief_date, battery_warned)


# Mức sáng hạ xuống khi pin yếu. Hằng số chứ không phải tham số env: thêm một núm cấu hình
# cho thứ chưa ai đòi chỉnh là làm dày `utils/config.py` mà không mua được gì.
MUC_SANG_PIN_YEU = 40


def muc_sang_khi_pin_yeu(do_sang, muc_tieu=MUC_SANG_PIN_YEU):
    """Mức sáng nên ĐẶT khi pin yếu, hoặc None nếu không nên đụng vào. THUẦN.

    Chỉ HẠ, không bao giờ nâng. Người dùng đã để màn hình tối hơn mức này thì họ biết
    mình đang làm gì; tự ý kéo lên "cho đúng chuẩn tiết kiệm pin" vừa vô lý vừa tốn pin.

    Vì sao hạ sáng chứ không phải bật Battery Saver của Windows: đường duy nhất tới cái
    công tắc đó là `PowerSetActiveOverlayScheme`, một API Win32 KHÔNG CÓ TÀI LIỆU, và đây
    là đường chạy không có ai xác nhận. Xem `docs/system_admin_spec.md` §5.2.
    """
    if do_sang is None:                   # không đọc được -> không mò
        return None
    if do_sang <= muc_tieu:               # đã đủ tối, hạ nữa là phiền chứ không tiết kiệm thêm
        return None
    return muc_tieu


def _read_battery():
    """(phần trăm|None, đang_sạc). None nếu máy không có pin/không đọc được."""
    try:
        import psutil
        b = psutil.sensors_battery()
        if b is None:
            return None, True                       # không pin -> coi như luôn 'cắm điện'
        return b.percent, bool(b.power_plugged)
    except Exception as e:
        logger.debug("Không đọc được pin: %s", e)
        return None, True


class ProactiveMonitor:
    def __init__(self, on_brief, on_battery, brief_time=(7, 0),
                 battery_threshold=20, poll_interval=60, on_idle_tick=None):
        self.on_brief = on_brief
        self.on_battery = on_battery
        self.on_idle_tick = on_idle_tick
        self.brief_time = brief_time
        self.battery_threshold = battery_threshold
        self.poll_interval = poll_interval
        # Khởi tạo: nếu đã QUA giờ bản tin lúc bật app -> coi như "đã đọc hôm nay" để KHÔNG
        # đọc bản tin trễ ngay lúc khởi động; còn trước giờ -> để None cho nó đọc đúng giờ.
        now = datetime.now()
        moment = now.replace(hour=brief_time[0], minute=brief_time[1], second=0, microsecond=0)
        self._last_brief_date = now.date() if now >= moment else None
        self._battery_warned = False
        self._stop = threading.Event()
        self._thread = None

    def _tick(self):
        pct, plugged = _read_battery()
        events, (self._last_brief_date, self._battery_warned) = check_proactive(
            datetime.now(), self.brief_time, self._last_brief_date, pct, plugged,
            self.battery_threshold, self._battery_warned)
        for e in events:
            try:
                if e == "brief":
                    self.on_brief()
                elif e == "battery":
                    self.on_battery(pct)
            except Exception as ex:                 # callback lỗi không được làm chết vòng nền
                logger.error("Lỗi khi chủ động '%s': %s", e, ex)
        if self.on_idle_tick is not None:
            try:
                self.on_idle_tick()
            except Exception as ex:
                logger.error("Lỗi khi chạy tác vụ nền opt-in: %s", ex)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(self.poll_interval):
            try:
                self._tick()
            except Exception as e:
                logger.error("Lỗi vòng chủ động: %s", e)


def compose_morning_brief(profile, scheduler_core=None, default_location=None, log=None):
    """Soạn nội dung bản tin sáng: chào + thời tiết + việc hôm nay. (Không qua agent/LLM.)"""
    parts = ["Chào buổi sáng!"]
    try:
        loc = (profile.get_default_location() if profile else None) or default_location
        from actions.weather import get_weather
        parts.append(get_weather(loc))
    except Exception as exc:
        if log is not None:
            log.warning("Bản tin sáng: không lấy được thời tiết: %s", exc)
    task_titles = (
        [it.title for it in scheduler_core.list_items(kind="TASK")
         if it.status in ("UNSCHEDULED", "SCHEDULED")]
        if scheduler_core is not None and hasattr(scheduler_core, "list_items") else []
    )
    if task_titles:
        parts.append(f"Hôm nay bạn có {len(task_titles)} việc cần làm: " + "; ".join(task_titles) + ".")
    else:
        parts.append("Hôm nay bạn chưa có việc nào cần làm.")
    return " ".join(parts)
