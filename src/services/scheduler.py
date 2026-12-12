"""
ReminderScheduler — lịch nhắc việc chạy nền trong tiến trình (desktop app).

Đặt/nhắc/hủy nhắc; lưu ra file JSON để sống qua restart. Một thread nền định kỳ
kiểm tra task tới hạn và gọi callback `notify(message)` (main.py nối vào loa/print).

Tách logic thuần (add/cancel/due/persist) khỏi thread để unit test dễ:
`due(now)` là hàm thuần theo mốc thời gian truyền vào.
"""

import inspect
import json
import os
import threading
import uuid
from datetime import datetime, timedelta

from utils.atomic_json import write_json
from utils.logger import get_logger

logger = get_logger(__name__)

_DEFAULT_STORE = os.path.join(os.path.dirname(__file__), "reminders.json")
MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=1)
# Lời nhắc bị chế độ không làm phiền chặn quá chừng này so với giờ hẹn gốc thì bỏ, chỉ hiện
# lặng lẽ: nhắc "uống thuốc lúc 8h" vào 10h dễ gây hại hơn là im (spec R1 §6 E8, D6).
REMINDER_STALE_AFTER = timedelta(minutes=60)


def _local_naive(moment: datetime) -> datetime:
    """Quy mọi mốc về giờ địa phương không kèm tz để so sánh được với nhau.

    Dữ liệu cũ và tool lưu giờ naive; caller khác có thể truyền giờ aware. Trộn hai loại
    thì phép so sánh ném TypeError và làm hỏng cả lượt quét.
    """
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


class ReminderScheduler:
    def __init__(self, notify=None, store_path=None, poll_interval=5, on_stale=None):
        # notify(message, kind, task_id=...): kind = "remind" (đọc nhắc) | "do" (thực thi
        # lệnh theo lịch); task_id là id task gốc cấp lúc hẹn, sống qua restart.
        # Trả False (đúng giá trị False) = lời nhắc bị gate chặn, chưa tới tai người dùng.
        self.notify = notify or (lambda msg, kind="remind", **_: logger.info("🔔 Nhắc: %s", msg))
        # on_stale(message): lời nhắc bị chặn quá REMINDER_STALE_AFTER -> hiện lặng lẽ.
        self.on_stale = on_stale or (lambda msg: logger.info("Bỏ lời nhắc quá hạn: %s", msg))
        self.store_path = store_path or _DEFAULT_STORE
        self.poll_interval = poll_interval
        self._tasks = {}                 # id -> {"id","message","fire_at"(iso)}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._thread = None
        self._load()

    # ------------------------- thao tác dữ liệu ------------------------- #
    def add(self, message: str, fire_at: datetime, kind: str = "remind",
            tainted_at_schedule: bool = None) -> dict:
        at = _local_naive(fire_at).isoformat()
        # `due_at` là giờ hẹn gốc, không đổi; `fire_at` là lần thử kế tiếp.
        # `task_id`: task gốc của lần thực thi về sau, cấp ngay lúc hẹn và lưu đĩa để task
        # con sau restart vẫn nối đúng gốc (spec §3.5, §13).
        task = {"id": uuid.uuid4().hex[:6], "message": message,
                "fire_at": at, "due_at": at, "kind": kind, "task_id": str(uuid.uuid4())}
        if kind == "do":
            task["tainted_at_schedule"] = False if tainted_at_schedule is None else bool(tainted_at_schedule)
        with self._lock:
            self._commit({**self._tasks, task["id"]: task})
        self._wakeup.set()
        logger.info("Đặt nhắc %s lúc %s: %s", task["id"], task["fire_at"], message)
        return task

    def list(self) -> list:
        with self._lock:
            return sorted(self._tasks.values(), key=lambda t: t["fire_at"])

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            if task_id not in self._tasks:
                return False
            tasks = dict(self._tasks)
            del tasks[task_id]
            self._commit(tasks)
        return True

    def due(self, now: datetime) -> list:
        """Các task đã tới hạn (fire_at <= now). Hàm thuần, không đụng thread."""
        now = _local_naive(now)
        with self._lock:
            return [t for t in self._tasks.values()
                    if datetime.fromisoformat(t["fire_at"]) <= now]

    # ------------------------- vòng chạy nền ------------------------- #
    def _fire_due(self, now=None):
        now = now or datetime.now()
        for task in self.due(now):
            try:
                kind = task.get("kind", "remind")
                kwargs = {"task_id": task.get("task_id")}
                if kind == "do" and self._accepts_kwarg("tainted_at_schedule"):
                    # Legacy reminders.json items missing this key fail closed as tainted.
                    kwargs["tainted_at_schedule"] = bool(task.get("tainted_at_schedule", True))
                delivered = self.notify(task["message"], kind, **kwargs)
            except Exception as e:  # notify lỗi không được làm chết scheduler
                logger.error("Lỗi khi nhắc: %s", e)
                if self._retry(task, now):
                    continue
            else:
                if delivered is False and self._postpone(task, now):
                    continue
            self.cancel(task["id"])

    def _accepts_kwarg(self, name: str) -> bool:
        try:
            params = inspect.signature(self.notify).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name for p in params)

    def _postpone(self, task, now) -> bool:
        """Hoãn lời nhắc bị gate chặn tới vòng quét sau. False = không hoãn nữa.

        Chỉ áp cho 'remind': lệnh 'do' đã chạy rồi, chỉ phần báo kết quả bị chặn. Lần hoãn
        không tính vào MAX_ATTEMPTS vì đây không phải lỗi. Quá REMINDER_STALE_AFTER thì
        action là `not_attempted` và task `cancelled`, cùng mã `suppressed_by_dnd`.
        """
        if task.get("kind", "remind") != "remind":
            return False
        now = _local_naive(now)
        if now - datetime.fromisoformat(task["due_at"]) > REMINDER_STALE_AFTER:
            logger.info("Lời nhắc %s: cancelled/suppressed_by_dnd", task["id"])
            try:
                self.on_stale(task["message"])
            except Exception as e:
                logger.error("Không hiện được lời nhắc quá hạn: %s", e)
            return False
        with self._lock:
            if task["id"] not in self._tasks:
                return True
            later = dict(task, fire_at=(now + timedelta(seconds=self.poll_interval)).isoformat())
            self._commit({**self._tasks, task["id"]: later})
        return True

    def _retry(self, task, now) -> bool:
        """Hẹn lại một lời nhắc vừa lỗi. Trả False nếu không được thử lại.

        Chỉ thử lại kind='remind'. Lệnh 'do' có thể đã chạy dở trước khi lỗi, chạy lại
        là lặp side effect.
        """
        attempts = task.get("attempts", 0) + 1
        if task.get("kind", "remind") != "remind" or attempts >= MAX_ATTEMPTS:
            logger.error("Bỏ mục lịch %s sau %d lần lỗi", task["id"], attempts)
            return False
        with self._lock:
            if task["id"] not in self._tasks:
                return True
            retry = dict(task, attempts=attempts,
                         fire_at=(_local_naive(now) + RETRY_DELAY).isoformat())
            self._commit({**self._tasks, task["id"]: retry})
        return True

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wakeup.set()

    def _next_wait_seconds(self, now=None) -> float:
        poll = max(0.05, float(self.poll_interval))
        now_dt = _local_naive(now or datetime.now())
        with self._lock:
            if not self._tasks:
                return poll
            soonest = None
            for task in self._tasks.values():
                try:
                    dt = datetime.fromisoformat(task["fire_at"])
                except (KeyError, TypeError, ValueError):
                    continue
                if soonest is None or dt < soonest:
                    soonest = dt
        if soonest is None:
            return poll
        return max(0.05, min(poll, (soonest - now_dt).total_seconds()))

    def _run(self):
        while not self._stop.is_set():
            self._wakeup.clear()
            self._wakeup.wait(self._next_wait_seconds())
            if self._stop.is_set():
                break
            try:
                self._fire_due()
            except Exception as e:
                logger.error("Lỗi vòng scheduler: %s", e)

    # ------------------------- lưu / nạp ------------------------- #
    def _load(self):
        if not os.path.exists(self.store_path):
            return
        try:
            with open(self.store_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tasks = {}
            for t in data:
                try:
                    fire_at = _local_naive(datetime.fromisoformat(t["fire_at"]))
                    # Mục lưu trước khi có `due_at` lấy giờ hẹn kế tiếp làm giờ gốc.
                    due_at = _local_naive(datetime.fromisoformat(t.get("due_at")
                                                                 or t["fire_at"]))
                except (KeyError, TypeError, ValueError):
                    logger.warning("Bỏ một mục lịch có giờ không hợp lệ")
                    continue
                tasks[t["id"]] = dict(t, fire_at=fire_at.isoformat(),
                                      due_at=due_at.isoformat())
            self._tasks = tasks
        except (OSError, ValueError, KeyError) as e:
            logger.warning("Không đọc được file nhắc việc: %s", e)

    def _commit(self, tasks):
        """Ghi đĩa TRƯỚC rồi mới đổi state RAM. Gọi khi đang giữ self._lock.

        Ghi lỗi thì OSError nổi lên cho tool báo lỗi, state cũ giữ nguyên.
        """
        write_json(self.store_path, list(tasks.values()))
        self._tasks = tasks
