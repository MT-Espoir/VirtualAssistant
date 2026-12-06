"""
Nhật ký KẾT QUẢ mỗi lượt — nguyên liệu thô để sau này rút ra kinh nghiệm.

Đây là việc 0 của `docs/learning_from_experience_spec.md`: trước khi cho trợ lý "học từ
kinh nghiệm", phải đo được đã. Không có mốc nền thì sau này không cách nào trả lời câu
hỏi duy nhất đáng hỏi — *nó có thật sự tốt lên không, hay chỉ khác đi?*

CHỈ ghi tín hiệu CỨNG — thứ quan sát được, không do model tự khai:

    xong           không có tool nào nổ, lượt kết thúc bình thường
    loi_tool       có tool nổ (hoặc model gọi tên tool không tồn tại)
    tu_choi        người dùng đáp "không" ở cổng duyệt
    bo_giua_chung  đang chờ duyệt thì người dùng nói sang chuyện khác
    het_vong       chạm `max_iterations` mà chưa xong
    hong           lượt ném ngoại lệ ra ngoài

CỐ Ý KHÔNG dùng thẻ `#emotion: happy` do chính model gắn, dù nó có sẵn: đó là model TỰ
CHẤM ĐIỂM MÌNH. Học từ nó sẽ dạy model cách *tuyên bố* thành công thay vì *đạt* thành
công — hỏng theo đúng kiểu khó phát hiện nhất, vì mọi số liệu đều đẹp.

LUẬT ƯU TIÊN: một lượt có tool nổ được tính `loi_tool` KỂ CẢ khi model gỡ lại được ở vòng
sau. Thứ đáng học là cú nổ đó, không phải việc cuối cùng vẫn trả lời được.

Mỗi bản ghi có CẢ `cau` (người dùng nói gì) lẫn `dap` (trợ lý đáp gì) — không phải để đọc
cho vui: ca thất bại khó thấy nhất là **yêu cầu một việc không tool nào làm được**. Lúc đó
model chỉ trả lời suông, `ket_qua` vẫn là `xong`, và nhìn từ tín hiệu cứng thì nó không
khác gì một lượt trò chuyện bình thường. Chỉ khi đọc `cau` + `dap` + phản ứng của người
dùng ở bản ghi KẾ TIẾP mới nhận ra được. Vì vậy mới có `phien`: chỉ được nối hai bản ghi
liền nhau khi chúng cùng một lần chạy.

`tool` và `nhom` là hai danh sách THẲNG HÀNG: mỗi lời gọi giữ cả tên tool lẫn feature sở
hữu nó. `nhom` được gắn ở bộ nạp feature, không suy đoán lại từ tên lúc đọc log. Bản ghi
cũ chưa có trường này vẫn đọc bình thường.

Production dùng SQLite có transaction/WAL. JSONL nối thêm vẫn được giữ làm đường rollback,
import legacy và fallback khi database tạm lỗi; không dual-write khi SQLite hoạt động bình thường.

RIÊNG TƯ: file chứa nguyên văn câu người dùng nói. Chỉ nằm trên máy, đã gitignore, không
gửi đi đâu. `clear()` xoá sạch.
"""

import io
import json
import os
import threading
import uuid
from datetime import datetime, timedelta

from utils.logger import get_logger

logger = get_logger(__name__)

KET_QUA = ("xong", "loi_tool", "tu_choi", "bo_giua_chung", "het_vong", "hong")

# Cắt câu người dùng cho khỏi phình file vì một lần đọc nhầm cả đoạn văn vào mic.
MAX_CAU = 300
# Câu trợ lý đáp dài hơn (đọc kết quả tìm kiếm, tóm tắt trang) nhưng vẫn phải có trần.
MAX_DAP = 600

# Bản ghi hợp đồng kết quả R1 (spec §9.1). Không có trường này = bản ghi legacy.
CONTRACT_VERSION = 1
# Thời gian giữ outcome (D2); job purge chạy lúc mở sink và mỗi ngày một lần sau đó.
OUTCOME_RETENTION = timedelta(days=90)
_PURGE_EVERY = timedelta(days=1)


def outcome_label(record):
    """Nhãn kết quả của một bản ghi, đọc theo `contract_version` (spec R1 §9.1, R1.4).

    Bản ghi cũ không bao giờ thành `verified`: "xong" cũ chỉ nói không có tool nào nổ,
    không nói hậu điều kiện đã đạt, nên đọc là `legacy_completed_unverified`.
    """
    if record.get("contract_version"):
        return record.get("status")
    if record.get("ket_qua") == "xong":
        return "legacy_completed_unverified"
    return record.get("ket_qua")


def is_verified_outcome(record):
    """Nhãn dương dùng được để học/đo: chỉ task hợp đồng mới, `verified`, không legacy."""
    return (bool(record.get("contract_version")) and record.get("status") == "verified"
            and not record.get("legacy"))


def task_record(task, nguon_ngoai=False, memory_retrieval=None):
    """Task -> payload một dòng `interaction_outcomes`. Chỉ metadata đã allowlist.

    Không có câu người dùng, câu trả lời, đối số tool hay `render` của action: những thứ
    đó có thể chứa nội dung cá nhân và không cần để biết kết quả (spec §9.1, §11).
    """
    return {
        "contract_version": CONTRACT_VERSION,
        "task_id": task.task_id,
        "entry_point": task.entry_point,
        "parent_task_id": task.parent_task_id,
        "status": task.status,
        "reason": task.reason,
        "legacy": task.legacy,
        "nguon_ngoai": bool(nguon_ngoai),
        # Trace truy hồi trí nhớ đã ẩn danh (hash/source/score, Phase 4-lite); None nếu
        # entry point không truy hồi trí nhớ.
        "memory_retrieval": memory_retrieval,
        "actions_summary": [
            {"action_id": a.action_id, "name": a.name, "status": a.status,
             "reason": a.reason, "layer": a.layer,
             "side_effect_possible": a.side_effect_possible, "legacy": a.legacy,
             # Mốc monotonic chỉ có nghĩa trong một process -> lưu thời lượng (R1.5).
             "evidence_policy": a.evidence_policy, "duration_ms": a.duration_ms,
             "evidence": [{k: v for k, v in e.items() if k != "observed_at"}
                          for e in a.evidence]}
            for a in task.actions],
    }


class TaskOutcomeSink:
    """Ghi một dòng mỗi task vào SQLite và giữ hạn 90 ngày (R1.4).

    Chỉ quan sát: lỗi ghi/purge bị nuốt kèm log, không bao giờ làm hỏng lượt trò chuyện.
    """

    def __init__(self, database, clock=datetime.now):
        self.database = database
        self.clock = clock
        self.phien = uuid.uuid4().hex[:8]
        self._lock = threading.Lock()
        self._purged_at = None
        self._maybe_purge()

    def record(self, task, tools=(), groups=(), nguon_ngoai=False, memory_retrieval=None):
        if task is None:
            return
        try:
            self.database.record_task_outcome(
                task_record(task, nguon_ngoai, memory_retrieval),
                occurred_at=self.clock().isoformat(timespec="seconds"),
                session_id=self.phien,
                tools=tools or [a.name for a in task.actions], groups=groups)
        except Exception as e:
            logger.warning("Không ghi được outcome task: %s", e)
        self._maybe_purge()

    def _maybe_purge(self):
        now = self.clock()
        with self._lock:
            if self._purged_at is not None and now - self._purged_at < _PURGE_EVERY:
                return
            self._purged_at = now
        try:
            removed = self.database.purge_outcomes_before(
                (now - OUTCOME_RETENTION).isoformat(timespec="seconds"))
            if removed:
                logger.info("Đã xóa %d outcome quá %d ngày", removed,
                            OUTCOME_RETENTION.days)
        except Exception as e:
            logger.warning("Không purge được outcome: %s", e)


class OutcomeLog:
    """Outcome repository; SQLite in production, JSONL compatibility for rollback/tests."""

    def __init__(self, path=None, max_bytes=1_000_000, database=None,
                 import_legacy=True):
        self.path = path or None
        self.max_bytes = int(max_bytes)
        self.database = database
        # Định danh MỘT LẦN CHẠY. Bộ dò lỗ hổng năng lực đọc bản ghi kế bên để biết người
        # dùng phản ứng thế nào sau đó — nhưng chỉ được nối khi hai bản ghi CÙNG phiên.
        # Không có trường này thì lượt cuối hôm qua sẽ bị nối với lượt đầu hôm nay.
        # (Nhờ vậy khỏi phải lưu sẵn "câu lượt kế tiếp": thứ tự trong file đã mang tin đó.)
        self.phien = uuid.uuid4().hex[:8]
        if self.path and self.database is not None and import_legacy:
            try:
                self.database.import_outcome_files((self.path + ".1", self.path))
            except Exception as e:
                logger.warning("Không import được outcome legacy vào SQLite: %s", e)

    def record(self, ban_ghi: dict):
        """Ghi một lượt. Hỏng ở đây KHÔNG được làm vỡ lượt nói chuyện — nuốt kèm log."""
        if not self.path:
            return
        try:
            dong = dict(ban_ghi)
            dong["khi"] = datetime.now().isoformat(timespec="seconds")
            dong["phien"] = self.phien
            dong["cau"] = (dong.get("cau") or "")[:MAX_CAU]
            dong["dap"] = (dong.get("dap") or "")[:MAX_DAP]
            if self.database is not None:
                try:
                    self.database.record_outcome(dong)
                    return
                except Exception as e:
                    logger.warning("SQLite outcome lỗi; fallback JSONL: %s", e)
            self._xoay_neu_day()
            thu_muc = os.path.dirname(self.path)
            if thu_muc:
                os.makedirs(thu_muc, exist_ok=True)
            with io.open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(dong, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.warning("Không ghi được nhật ký kết quả: %s", e)

    def _xoay_neu_day(self):
        """Quá trần -> đẩy sang `.1` (đè bản `.1` cũ). Giữ ĐÚNG MỘT bản lưu.

        Một bản là đủ: cửa sổ phân tích của việc 0 là 30 ngày, mà trần 1 MB chứa được
        hàng chục nghìn lượt. Giữ nhiều bản chỉ tổ để dữ liệu riêng tư nằm lại lâu hơn
        mức cần.
        """
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return                      # chưa có file -> chưa cần xoay
        os.replace(self.path, self.path + ".1")

    def doc(self):
        """Mọi bản ghi đọc được, cũ trước mới sau. Dòng hỏng bị BỎ QUA, không ném.

        Bỏ qua dòng hỏng là có chủ đích: file có thể bị cắt giữa dòng cuối nếu máy tắt
        đúng lúc ghi, và một dòng cụt không được phép làm mù cả nhật ký.
        """
        if self.database is not None:
            try:
                return self.database.outcomes()
            except Exception as e:
                logger.warning("Không đọc được outcome SQLite; fallback JSONL: %s", e)
        ban_ghi = []
        for p in (self.path + ".1", self.path) if self.path else ():
            if not os.path.exists(p):
                continue
            try:
                with io.open(p, encoding="utf-8") as f:
                    for dong in f:
                        dong = dong.strip()
                        if not dong:
                            continue
                        try:
                            ban_ghi.append(json.loads(dong))
                        except ValueError:
                            continue
            except OSError as e:
                logger.warning("Không đọc được nhật ký kết quả '%s': %s", p, e)
        return ban_ghi

    def clear(self):
        """Xoá sạch nhật ký (cả bản lưu). Dữ liệu riêng tư -> phải có đường xoá."""
        if not self.path:
            return
        if self.database is not None:
            try:
                self.database.clear_outcomes()
            except Exception as e:
                logger.warning("Không xóa được outcome SQLite: %s", e)
        for p in (self.path, self.path + ".1"):
            try:
                os.remove(p)
            except OSError:
                pass
