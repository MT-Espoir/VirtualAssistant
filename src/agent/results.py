"""Kết quả có cấu trúc của một lần gọi tool (hợp đồng R0.6/R1.2).

Từ vựng, danh mục mã lý do và quy tắc ở đây theo `docs/alice_result_contract_spec.md`
§3–§5, §7. Danh mục là tập đóng: thêm mã mới phải sửa cả spec.

`ActionResult` kế thừa `str` để mọi nơi đang dùng output như một câu (fast path, panel,
`describe_ac_result`, test) vẫn chạy nguyên trong lúc migration; trạng thái đi kèm theo
thuộc tính, không nằm trong câu.
"""

import time
import uuid

STATUSES = frozenset({"verified", "dispatched", "unknown", "failed", "refused",
                      "declined", "not_attempted"})

# Trạng thái mà Agent phải báo LLM là lỗi và không được chốt lượt là "xong".
ERROR_STATUSES = frozenset({"failed", "refused", "unknown", "not_attempted", "declined"})

REASONS = frozenset({
    "ok", "accepted_unverified", "no_client", "selected_profile_disconnected",
    "connection_changed", "connection_lost", "transport_error", "deadline_exceeded",
    "data_scope_not_authorized", "target_changed", "target_not_found", "target_ambiguous",
    "dependency_unavailable", "publish_failed", "ack_timeout_unknown", "remote_error",
    "process_exit_nonzero", "storage_error", "policy_refused", "user_declined",
    "superseded_by_new_request", "suppressed_by_dnd", "invalid_arguments",
    "handler_exception", "unexpected_response", "legacy_unclassified",
    "confirmation_expired", "unsupported_format",
})

LAYERS = frozenset({"local", "bridge", "extension", "page", "gateway", "mqtt", "node",
                    "device", "mcp", "provider"})

EVIDENCE_POLICIES = frozenset({"read", "local_commit", "read_after_write", "dispatch_only"})

# Khóa được phép trong bằng chứng (spec §11): không title, URL đầy đủ, nội dung hay render.
_TARGET_KEYS = frozenset({"tab_id", "domain", "profile_id", "room_id", "device_id", "app",
                          "reminder_id", "record_id"})
_VALUE_KEYS = frozenset({"paused", "is_playing", "volume", "exit_code", "command_status",
                         "enabled", "cutoff_minute", "closed_count", "failed_count"})


def observation(kind, layer, target=None, value=None):
    """Một quan sát làm bằng chứng (spec §3.3), chỉ giữ khóa đã allowlist (§11)."""
    if layer not in LAYERS:
        raise ValueError(f"Tầng ngoài danh mục: {layer}")
    return {"kind": kind, "layer": layer, "observed_at": time.monotonic(),
            "target": {k: v for k, v in (target or {}).items() if k in _TARGET_KEYS},
            "value": {k: v for k, v in (value or {}).items() if k in _VALUE_KEYS}}


class ActionResult(str):
    """Câu trả lời của tool kèm trạng thái, mã lý do và tầng xa nhất đã biết chắc.

    `started_at`/`ended_at` là `time.monotonic()` của process (R1.5), do registry điền khi
    handler không tự điền; `evidence_policy` là khai báo của tool đã sinh kết quả.
    """

    def __new__(cls, render, *, name, status, reason, layer,
                side_effect_possible=False, request_id=None, legacy=False, action_id=None,
                evidence=(), llm_context=(), has_untrusted_context=False):
        if status not in STATUSES or reason not in REASONS or layer not in LAYERS:
            raise ValueError(f"ActionResult sai hợp đồng: {status}/{reason}/{layer}")
        result = super().__new__(cls, render)
        # Mỗi lần thử một id (spec §3.5): phân biệt retry khi ghi outcome.
        result.action_id = action_id or uuid.uuid4().hex
        result.name = name
        result.status = status
        result.reason = reason
        result.layer = layer
        result.side_effect_possible = side_effect_possible
        result.request_id = request_id
        result.legacy = legacy
        result.evidence = tuple(evidence)
        result.llm_context = tuple(dict(blk) for blk in (llm_context or ()) if isinstance(blk, dict))
        result.has_untrusted_context = bool(has_untrusted_context)
        result.evidence_policy = None
        result.started_at = result.ended_at = 0.0
        return result

    @property
    def render(self):
        return str.__str__(self)

    @property
    def duration_ms(self):
        if not self.started_at or self.ended_at < self.started_at:
            return None
        return round((self.ended_at - self.started_at) * 1000, 1)

    def with_render(self, render):
        """Cùng kết quả (cùng action_id, bằng chứng, mốc), câu diễn đạt khác."""
        copy = ActionResult(render, name=self.name, status=self.status, reason=self.reason,
                            layer=self.layer)
        copy.__dict__.update(self.__dict__)
        return copy

    @property
    def is_error(self):
        # Tool cũ chưa migration giữ đúng hành vi trước đây (D5): không bị đánh lỗi.
        return self.status in ERROR_STATUSES and not self.legacy

    def for_llm(self, content=None):
        """Nội dung gửi LLM: câu (đã bọc nếu là nội dung ngoài) + một dòng trạng thái.

        Dòng trạng thái nằm trong ToolResult chứ không trong system prompt, để prefix
        prompt không đổi và cache Gemini còn trúng. Tool cũ không có dòng này (D5).
        """
        content = self.render if content is None else content
        if self.legacy:
            return content
        return f"{content}\n[kết quả: {self.status}/{self.reason}]"


TASK_STATUSES = frozenset({"answered", "cancelled", "declined", "partial", "unknown",
                           "failed", "dispatched", "verified"})

_DONE = frozenset({"verified", "dispatched"})
_NOT_DONE = frozenset({"failed", "unknown", "not_attempted", "declined", "refused"})


def aggregate(actions, cancelled_reason=None):
    """Trạng thái task từ các action của nó -> (status, reason). Hàm thuần, spec §3.2.

    Action `legacy=True` không tham gia: "unknown" của nó nghĩa là chưa migration, không
    phải hệ thống không chắc. Task chỉ có action legacy thì giữ `unknown` như spec §9.2.
    """
    if cancelled_reason is not None:
        return "cancelled", cancelled_reason
    if not actions:
        return "answered", "ok"
    counted = [a for a in actions if not a.legacy]
    if not counted:
        return "unknown", "legacy_unclassified"
    statuses = [a.status for a in counted]
    if all(s == "declined" for s in statuses):
        return "declined", "user_declined"
    misses = [a for a in counted if a.status in _NOT_DONE]
    # `user_declined` chỉ khi người dùng là lý do DUY NHẤT; có lỗi thì nêu lỗi, để chỉ số
    # lỗi hệ thống không bị che bởi một lần từ chối.
    fault = next((a for a in misses if a.status != "declined"), None)
    if misses and any(s in _DONE for s in statuses):
        return "partial", fault.reason if fault else "user_declined"
    unknown = next((a for a in counted if a.status == "unknown"), None)
    if unknown is not None:
        return "unknown", unknown.reason
    if fault is not None:
        return "failed", fault.reason
    if "dispatched" in statuses:
        return "dispatched", "accepted_unverified"
    return "verified", "ok"


class Task:
    """Một yêu cầu từ một entry point và các action nó sinh ra (spec §3.3, §6).

    Trạng thái luôn tính lại từ `actions` qua `aggregate`, không lưu riêng, để không có
    hai nguồn sự thật lệch nhau khi action được nối thêm sau (lượt xác nhận).
    """

    def __init__(self, entry_point, actions=(), parent_task_id=None, task_id=None):
        # `task_id` truyền vào khi task đã được cấp từ trước và phải sống qua restart
        # (mục lịch lưu đĩa, spec §3.5); còn lại cấp mới.
        self.task_id = task_id or str(uuid.uuid4())
        self.entry_point = entry_point
        self.actions = list(actions)
        self.parent_task_id = parent_task_id
        self.cancelled_reason = None

    def add(self, result):
        self.actions.append(result)

    def cancel(self, reason):
        if reason not in REASONS:
            raise ValueError(f"Mã hủy ngoài danh mục: {reason}")
        self.cancelled_reason = reason

    @property
    def legacy(self):
        # Task có action legacy không vào chỉ số completion hay dữ liệu học (§9.2).
        return any(a.legacy for a in self.actions)

    @property
    def status(self):
        return aggregate(self.actions, self.cancelled_reason)[0]

    @property
    def reason(self):
        return aggregate(self.actions, self.cancelled_reason)[1]


class RemoteError(Exception):
    """Lỗi từ hệ ngoài mà nơi ném biết rõ đã tới tầng nào và hậu quả ra sao.

    Ví dụ timeout sau khi gửi là `unknown` chứ không phải `failed`: thư có thể đã đi,
    báo thất bại dễ khiến người dùng gửi lại lần nữa.
    """

    def __init__(self, message, *, status="failed", reason="remote_error", layer="provider"):
        super().__init__(message)
        if status not in STATUSES or reason not in REASONS or layer not in LAYERS:
            raise ValueError(f"RemoteError sai hợp đồng: {status}/{reason}/{layer}")
        self.status, self.reason, self.layer = status, reason, layer
