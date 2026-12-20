"""
Lõi eval — logic THUẦN (không mạng, không LLM thật), test được.

- RecordingRegistry: bọc một registry thật, GHI LẠI tool nào được gọi nhưng KHÔNG thực
  thi (trả stub) -> chạy agent mà không gây tác dụng phụ.
- RecordingRouter: bọc router thật, ghi lại case đã phân loại (chỉ classify 1 lần/lượt).
- CountingLLM: bọc LLM, ĐẾM số lần gọi + cộng dồn thời gian -> đo chi phí mỗi lượt.
- run_case / score_case / summarize: chạy một ca, chấm điểm, tổng hợp.

Agent + LLM được TIÊM vào nên test được bằng LLM giả; run_eval.py mới ráp LLM thật.
"""

import json
import time

from agent.agent import Agent
from agent.results import ActionResult


class RecordingRegistry:
    """Bọc registry: giữ nguyên specs() để LLM thấy đúng bộ tool, nhưng run() chỉ GHI
    LẠI (name, args) rồi trả stub — tool KHÔNG chạy thật (không mở app/đổi âm lượng...)."""

    def __init__(self, inner):
        self._inner = inner
        self.calls = []                 # danh sách (tool_name, args) theo thứ tự

    def specs(self):
        return self._inner.specs()

    def has(self, name):
        return self._inner.has(name)

    def is_enabled(self, name):
        return self._inner.is_enabled(name)

    def register(self, tool):
        """Chuyển tiếp: `IndexedTools` đăng ký lười meta-tool `mo_nhom` lúc `select()`.

        Bọc mà không chuyển tiếp thì bề mặt đó chết ngay ở lượt đầu — và chết theo kiểu
        eval báo 0% tool-acc chứ không báo lỗi cấu hình, tức là dễ đọc nhầm thành
        "IndexedTools kém".
        """
        return self._inner.register(tool)

    def get(self, name):
        return self._inner.get(name)          # để Agent đọc metadata tool (vd cờ destructive)

    def gate(self, name, arguments, nhiem=False, user_text=None, voice_late=False, ctx=None):
        """Chuyển tiếp NGUYÊN VẸN, kể cả cờ vết nhiễm: eval phải thấy đúng cổng duyệt của
        bản thật, nếu không ca "xoá hết việc" sẽ chạy trong eval mà ngoài đời thì dừng lại hỏi."""
        return self._inner.gate(name, arguments, nhiem=nhiem,
                                user_text=user_text, voice_late=voice_late, ctx=ctx)

    def tu_choi(self, name, arguments, nhiem=False, tu_dong=False,
                user_text=None, same_turn_nhiem=False, ctx=None):
        """Cùng lý do với `gate`: eval phải thấy đúng luật từ chối của bản thật."""
        return self._inner.tu_choi(name, arguments, nhiem=nhiem, tu_dong=tu_dong,
                                   user_text=user_text, same_turn_nhiem=same_turn_nhiem, ctx=ctx)

    def run(self, name, arguments, confirmed=False, nhiem=False, tu_dong=False,
            user_text=None, same_turn_nhiem=False, ctx=None):
        self.calls.append((name, dict(arguments or {})))
        # Trả câu NHƯ THỂ thành công để model coi bước đã xong (giảm gọi lặp vô ích —
        # production tool trả xác nhận thật; stub "trống nghĩa" khiến model tưởng chưa xong).
        return f"Đã thực hiện {name} thành công."

    def run_result(self, name, arguments, **options):
        """Như `run()`; stub là kết quả legacy để Agent đối xử y như trước (không tag)."""
        return ActionResult(self.run(name, arguments, **options), name=name,
                            status="unknown", reason="legacy_unclassified", layer="local",
                            legacy=True)


class RecordingRouter:
    """Bọc router: ghi lại case đã phân loại; chỉ gọi classify 1 lần mỗi lượt."""

    def __init__(self, inner):
        self._inner = inner
        self.cases = []

    def select(self, text, registry):
        case = self._inner.classify(text)
        self.cases.append(case)
        return self._inner.select_for_case(case, registry)


class CountingLLM:
    """Bọc LLM: đếm SỐ LẦN gọi `generate`, thời gian, và KÍCH THƯỚC ĐẦU VÀO. Dùng để đo
    chi phí thật mỗi lượt (router classify + decide + respond đều tính) — cơ sở so sánh
    A/B khi cắt bớt lượt. Không đổi hành vi, chỉ quan sát.

    Vì sao đếm cả đầu vào: đo trên máy này (`docs/latency_optimization_spec.md`) thấy
    `prompt_eval` chiếm ~83% chi phí một lượt. Số call chỉ nói được phần SINH RA; phần
    ĐỌC VÀO mới là chỗ đắt, và nó phình theo mỗi tính năng thêm vào. Đếm ở đây đo được
    payload THẬT — gồm cả phần router đã thu hẹp — khác với phép đo tĩnh trên registry
    đầy đủ ở `tests/test_spec_budget.py`.
    """

    def __init__(self, inner):
        self._inner = inner
        self.calls = 0
        self.seconds = 0.0
        self.input_chars = 0

    def reset(self):
        self.calls = 0
        self.seconds = 0.0
        self.input_chars = 0

    @staticmethod
    def _do_lon(system, messages, tools):
        """Số ký tự đầu vào một lượt: system + lịch sử + đặc tả tool."""
        n = len(system or "")
        for m in messages or []:
            n += len(getattr(m, "text", "") or "")
        return n + len(json.dumps(tools or [], ensure_ascii=False))

    def generate(self, **kwargs):
        self.calls += 1
        self.input_chars += self._do_lon(kwargs.get("system"), kwargs.get("messages"),
                                         kwargs.get("tools"))
        t0 = time.time()
        try:
            return self._inner.generate(**kwargs)
        finally:                       # lỗi vẫn tính thời gian đã tiêu
            self.seconds += time.time() - t0


def score_case(case, called, got_case, error=None, calls=None, seconds=None,
               input_chars=None):
    """Chấm một ca. `called`: list tên tool đã gọi. `got_case`: case router chọn.

    tool_ok: nếu ca kỳ vọng tool -> mọi tool kỳ vọng phải nằm trong danh sách đã gọi;
    nếu kỳ vọng KHÔNG gọi tool (expect rỗng) -> không được gọi tool nào.
    """
    expected = list(case.get("expect", []))
    expect_any = list(case.get("expect_any", []))
    exp_set, called_set = set(expected), set(called)
    if expect_any:
        tool_ok = bool(set(expect_any) & called_set)
    elif expected:
        tool_ok = exp_set.issubset(called_set)
    else:
        tool_ok = (len(called_set) == 0)

    case_ok = None
    if case.get("case") is not None and got_case is not None:
        case_ok = (got_case == case["case"])

    return {
        "id": case.get("id"),
        "text": case["text"],
        "expect": expected,
        "called": list(called),
        "tool_ok": bool(tool_ok) and error is None,
        "expect_case": case.get("case"),
        "got_case": got_case,
        "case_ok": case_ok,
        "error": error,
        "calls": calls,          # số lần gọi LLM cho ca này (None = không đo)
        "seconds": seconds,      # tổng thời gian chờ LLM (giây)
        "input_chars": input_chars,  # tổng ký tự ĐẦU VÀO đã gửi lên LLM trong ca này
    }


def run_case(llm, registry, router, case, max_iterations=4, system=None):
    """Chạy một ca qua agent thật (LLM tiêm vào) với registry/ router ghi-lại.

    `system`: prompt dùng khi KHÔNG có router (vd prompts.merged()). None -> mặc định của
    Agent. Có tham số này để eval đo ĐÚNG cấu hình production sẽ chạy, không phải base trần.

    Trả dict kết quả đã chấm điểm. Không gây tác dụng phụ (tool không thực thi).
    """
    rec_reg = RecordingRegistry(registry)
    # CHỈ bọc Router. Các bề mặt khác (`AllTools`, `IndexedTools`) đi thẳng vì hai lẽ:
    # `RecordingRouter` gọi `inner.classify()` — API riêng của Router — và nó không
    # chuyển tiếp `expand()`, nên bọc `IndexedTools` là làm chết hẳn việc mở nhóm.
    rec_router = RecordingRouter(router) if hasattr(router, "classify") else router
    # Đếm lần gọi LLM. Nếu nơi gọi đã bọc sẵn CountingLLM và đưa CHUNG cho router thì tái
    # dùng -> đếm được CẢ lượt classify; chưa bọc thì tự bọc (chỉ đếm lượt của agent).
    counting = llm if isinstance(llm, CountingLLM) else CountingLLM(llm)
    counting.reset()
    kwargs = {"system": system} if system is not None else {}
    agent = Agent(llm=counting, registry=rec_reg, surface=rec_router,
                  max_history_turns=0, max_iterations=max_iterations, **kwargs)

    error = None
    try:
        agent.run(case["text"])
    except Exception as e:                      # ca lỗi -> ghi nhận, không làm vỡ cả eval
        error = f"{type(e).__name__}: {e}"

    called = [name for name, _ in rec_reg.calls]
    # Tool khó hoàn tác bị agent HOÃN để hỏi xác nhận (không chạy) -> vẫn tính là model ĐÃ
    # CHỌN đúng tool, vì eval đo độ tin cậy CHỌN tool, không đo việc thực thi.
    if agent.pending is not None:
        called.append(agent.pending["name"])
    cases_da_ghi = getattr(rec_router, "cases", None)     # chỉ RecordingRouter mới có
    got_case = cases_da_ghi[-1] if cases_da_ghi else None
    return score_case(case, called, got_case, error,
                      calls=counting.calls, seconds=round(counting.seconds, 2),
                      input_chars=counting.input_chars)


def summarize(results):
    """Tổng hợp: độ chính xác (tool/case) + CHI PHÍ trung bình (số call LLM, giây) mỗi lượt.

    Chi phí là thước đo chính khi cắt bớt lượt LLM: tối ưu chỉ được chấp nhận nếu call/giây
    giảm mà độ chính xác KHÔNG tụt.
    """
    n = len(results)
    tool_pass = sum(1 for r in results if r["tool_ok"])
    case_scored = [r for r in results if r["case_ok"] is not None]
    case_pass = sum(1 for r in case_scored if r["case_ok"])
    counted = [r for r in results if r.get("calls") is not None]
    timed = [r for r in results if r.get("seconds") is not None]
    sized = [r for r in results if r.get("input_chars") is not None]
    return {
        "total": n,
        "tool_pass": tool_pass,
        "tool_acc": tool_pass / n if n else 0.0,
        "case_total": len(case_scored),
        "case_pass": case_pass,
        "case_acc": (case_pass / len(case_scored)) if case_scored else None,
        "total_calls": sum(r["calls"] for r in counted) if counted else None,
        "avg_calls": (sum(r["calls"] for r in counted) / len(counted)) if counted else None,
        "avg_seconds": (sum(r["seconds"] for r in timed) / len(timed)) if timed else None,
        "avg_input_chars": ((sum(r["input_chars"] for r in sized) / len(sized))
                            if sized else None),
    }
