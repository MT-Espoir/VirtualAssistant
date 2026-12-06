"""
Hợp đồng cho một "feature" (tính năng) và bộ nạp chúng.

Một feature gom TOÀN BỘ mảnh của một tính năng vào một chỗ: service, tool, đoạn
prompt riêng, panel giao diện. Trước đây các mảnh này nằm rải ở `agent/tools.py`,
`agent/router.py`, `llm/prompt_texts.py` và `app.py` — thêm một tính năng phải sờ
5-6 file ở 5 thư mục. Bảng `CASE_TOOLS` còn chép lại tên tool đã khai trong registry
(hai nguồn sự thật) — và đã sinh lỗi thật: `research_places` từng có trong registry
nhưng thiếu trong bảng, nên với router bật thì model không bao giờ nhìn thấy nó.

Xem `docs/module_refactor_sprint.md`.
"""

import json
from dataclasses import dataclass, field, fields
from typing import Callable, Dict, List, Optional, Tuple

from utils.logger import get_logger

logger = get_logger(__name__)

# Trần TỔNG kích thước tool specs của cả catalog.
#
# Ý NGHĨA ĐÃ ĐỔI ngày 2026-09-12, đọc kỹ trước khi dùng con số này để lập luận. Trước đó
# nó là "thứ LLM đọc lại mỗi lượt", vì bề mặt mặc định `AllTools` gửi hết. `IndexedTools`
# đã tách được chi phí mỗi lượt khỏi cả catalog, nhưng hiện TẮT mặc định sau eval thật
# (`docs/indexed_tools_spec.md` §7f); payload của nó vẫn được canh riêng để sẵn sàng bật lại
# ở `tests/test_bo_loi.py` và `test_spec_budget.py::test_payload_moi_luot_*`.
#
# Nên từ nay con số dưới đây canh ĐƯỜNG DỰ PHÒNG: `AllTools`, và case `general` của Router
# (đường mặc định của model local). Nó vẫn phải có trần — bỏ hẳn thì đường dự phòng âm
# thầm phình tới mức không dùng được — nhưng nó không còn là ràng buộc chặn tính năng.
#
# 20.000 -> 21.500 ngày 2026-09-12 để nhận trọn Tầng 1 quản trị (52 tool, 20.515).
# Đây chính là kết cục `docs/system_admin_spec.md` §2 dự đoán: bộ quản trị đẩy N qua ngưỡng
# của `AllTools`, và cách đi tiếp là đổi bề mặt chứ không phải nén mô tả thêm nữa.
# The 56-tool catalog with composite A/C arguments measured 22,378 chars before
# camera added its compact turn_off_webcam control tool on 2026-09-29.
SPEC_CHARS_BUDGET = 23_150

# Case "mọi thứ còn lại": không thu hẹp tool, không thuộc feature nào. Đặt ở hợp đồng
# (chứ không ở router hay prompts) vì cả hai nơi đó đều cần, và cả hai đều nói về cùng
# một khái niệm — case không do feature nào sinh ra.
GENERAL_CASE = "general"


@dataclass
class FeatureContext:
    """Các dịch vụ dùng chung mà feature có thể xin. Feature KHÔNG tự dựng chúng.

    Trường nào cũng có thể là None: tính năng tương ứng bị tắt bằng config, hoặc
    không dựng được (Chrome chưa chạy, MCP chưa OAuth). Feature khai `requires` để
    tự tắt khi thiếu — xem `Feature.requires`.
    """
    actions: object = None       # AssistantActions — điều khiển máy (app, âm lượng, web)
    activity_insights: object = None  # ActivityInsightsService — đọc SALM daily aggregate
    bus: object = None           # AssistantBus — kênh sự kiện sang UI
    browser: object = None       # BrowserBridge — cầu nối Chrome extension
    camera: object = None        # CameraService — local webcam / presence
    contacts: object = None      # ContactStore
    habits: object = None        # HabitLog — observations hành vi lặp lại
    iot: object = None           # IoTClient — gateway service on loopback
    location: object = None      # LocationStore — toạ độ chính xác, tách khỏi hồ sơ
    mcp: object = None           # MCPClient — lịch/email qua server ngoài
    places: object = None        # PlacesService
    profile: object = None       # UserProfile
    routines: object = None      # RoutineStore
    scheduler: object = None     # ReminderScheduler
    scheduler_core: object = None  # SchedulerService
    schedule_hud: object = None    # ScheduleHudController
    screen: object = None        # ScreenController
    tasks: object = None         # TaskStore


_CONTEXT_FIELDS = frozenset(f.name for f in fields(FeatureContext))


@dataclass
class Feature:
    """Khai báo một tính năng. Mỗi feature là MỘT package dưới `features/`."""

    # Tên feature — DÙNG LUÔN làm tên router case, nên `CASE_TOOLS` suy ra được từ
    # registry thay vì chép tay (việc 5 của sprint).
    name: str

    # Đăng ký tool vào registry: (registry, ctx) -> None. Đây là phần bắt buộc duy nhất
    # ngoài `name`; feature không có tool (chỉ góp prompt hoặc panel) truyền None.
    register: Optional[Callable] = None

    # Tên các trường của FeatureContext mà feature CẦN. Thiếu bất kỳ cái nào (None) thì
    # feature tự tắt kèm log, KHÔNG crash. Tránh ảo tưởng "mọi module đều độc lập":
    # places thật sự cần browser + location, khai ra thì lúc thiếu còn biết đường lần.
    requires: Tuple[str, ...] = ()

    # Cổng bật/tắt bằng config: () -> bool. None = luôn bật (khi đủ `requires`).
    enabled: Optional[Callable] = None

    # Đoạn prompt riêng của feature, gửi kèm ở lượt LÀM VIỆC (thay `prompt_texts.CASES`).
    prompt: str = ""

    # MỘT DÒNG mô tả case, gửi cho lượt PHÂN LOẠI (thay phần thân của `prompt_texts.ROUTER`).
    # Khác `prompt` ở trên về cả người đọc lẫn mục đích: `prompt` dạy model LÀM, dòng này
    # dạy model NHẬN RA. Feature có tool mà thiếu dòng này thì bộ phân loại không bao giờ
    # chọn tới nó — `test_prompt_derived.py` bắt trường hợp đó.
    router_hint: str = ""

    # Trần ký tự cho phần tool specs của RIÊNG feature này. Cộng dồn phải nằm trong
    # SPEC_CHARS_BUDGET. Đặt sát mức thật để một tool phình ra là thấy ngay.
    max_spec_chars: int = 2_000

    # Fast-path: các mẫu khớp thẳng ra tool, KHÔNG tốn lượt LLM nào. Xem `features/fast.py`.
    fast_paths: Tuple = ()

    # Chia sẻ tool chéo case cho Router: {case_đích -> (tên_tool, ...)}.
    # Khai báo tại chính feature SỞ HỮU tool và lọc theo tập `added` lúc nạp,
    # tránh tạo bảng chép tay thứ hai trong `agent/router.py`.
    share_with_cases: Dict[str, Tuple[str, ...]] = field(default_factory=dict)

    # Hook dựng panel UI. CHƯA CÓ AI DÙNG — `_open_place_from_panel` vẫn ở `app.py` vì gom
    # được nó đòi thiết kế hook UI chung. Giữ trường ở đây là ghi nợ có tên, không phải
    # thiết kế đã chốt.
    panel: Optional[Callable] = None

    # ĐÃ CÂN NHẮC VÀ BỎ: trường `build` dựng service kiểu lười. Đo 2026-08-25 cho thấy
    # tiền đề sai — dựng mọi service tốn <= 1ms, nạp cả 10 feature + 47 tool tốn 14ms, và
    # những thứ thật sự đắt (`bridge.start()` mở WebSocket, `mcp.start()` spawn tiến trình)
    # đã được cổng bằng config sẵn. Làm lười chúng còn ĐÁNH ĐỔI một tính chất đang có:
    # thiếu dependency thì feature vắng mặt, model không bao giờ thấy tool dùng không được.

    def __post_init__(self):
        # `requires` gõ sai tên trường sẽ làm feature TẮT VĨNH VIỄN trong im lặng —
        # lỗi lập trình, không phải tình huống chạy máy, nên ném ngay lúc nạp.
        unknown = set(self.requires) - _CONTEXT_FIELDS
        if unknown:
            raise ValueError(
                f"Feature {self.name!r} khai requires không có trong FeatureContext: "
                f"{sorted(unknown)}. Trường hợp lệ: {sorted(_CONTEXT_FIELDS)}")

    def missing(self, ctx: FeatureContext) -> List[str]:
        """Các dependency đang thiếu trong ctx. Rỗng = đủ điều kiện chạy."""
        return [name for name in self.requires if getattr(ctx, name, None) is None]


@dataclass
class LoadedFeature:
    """Kết quả nạp một feature — nguồn dữ liệu cho CASE_TOOLS và cho các test ngân sách."""
    name: str
    tools: Tuple[str, ...] = ()      # tên tool feature này đăng ký, THEO THỨ TỰ đăng ký
    spec_chars: int = 0
    prompt: str = ""
    router_hint: str = ""
    fast_paths: Tuple = ()
    shared_tools: Dict[str, Tuple[str, ...]] = field(default_factory=dict)


@dataclass
class LoadReport:
    """Toàn cảnh một lần nạp. Thay cho `CASE_TOOLS` viết tay."""
    loaded: List[LoadedFeature] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)   # (tên, lý do)

    @property
    def spec_chars(self) -> int:
        return sum(f.spec_chars for f in self.loaded)

    def case_tools(self) -> dict:
        """{tên case -> [tên tool]} suy ra từ ĐÚNG thứ đã đăng ký.

        Đây là điểm chính của cả đợt refactor: router không còn bảng chép tay lệch pha
        với registry được nữa. Feature không có tool bị bỏ qua (case rỗng vô nghĩa).
        """
        return {f.name: list(f.tools) for f in self.loaded if f.tools}

    def case_companions(self) -> dict:
        """{case_đích -> [tên tool]} được các feature khác chia sẻ thêm cho Router."""
        out: Dict[str, List[str]] = {}
        for f in self.loaded:
            for target_case, names in f.shared_tools.items():
                if not names:
                    continue
                bucket = out.setdefault(target_case, [])
                for name in names:
                    if name not in bucket:
                        bucket.append(name)
        return out

    def prompt_fragments(self) -> List[Tuple[str, str]]:
        """[(tên case, đoạn prompt)] theo thứ tự nạp — thứ tự này phải ỔN ĐỊNH."""
        return [(f.name, f.prompt) for f in self.loaded if f.prompt.strip()]

    def cases(self) -> dict:
        """{tên case -> đoạn prompt} cho lượt làm việc. Thay `prompt_texts.CASES`."""
        return {f.name: f.prompt for f in self.loaded}

    def router_hints(self) -> List[str]:
        """Dòng mô tả case của từng feature, theo thứ tự nạp."""
        return [f.router_hint for f in self.loaded if f.router_hint.strip()]

    def fast_paths(self) -> List[Callable]:
        """Luật fast-path của các feature ĐÃ NẠP, theo thứ tự nạp.

        Feature bị bỏ qua thì luật của nó không có mặt — đúng ý: luật khớp ra một tool
        không tồn tại chỉ tổ làm người dùng tưởng lệnh chạy rồi.
        """
        return [rule for f in self.loaded for rule in f.fast_paths]

    def case_names(self) -> List[str]:
        """Tên các case đến từ feature, theo thứ tự nạp (chưa gồm 'general')."""
        return [f.name for f in self.loaded]


def load_features(registry, ctx: FeatureContext, features) -> LoadReport:
    """Nạp `features` vào `registry` THEO ĐÚNG THỨ TỰ danh sách truyền vào.

    THỨ TỰ LÀ MỘT RÀNG BUỘC HIỆU SUẤT, không phải chuyện thẩm mỹ. Tool specs được
    nối vào prompt gửi lên model; Ollama tái dùng KV cache theo TIỀN TỐ, nên chỉ cần
    thứ tự đổi giữa hai lần chạy là tiền tố lệch và mất sạch cache — đo được ~16-20s
    mỗi lượt (`docs/latency_optimization_spec.md`). Vì vậy nơi gọi phải truyền một
    DANH SÁCH tường minh; tuyệt đối không quét thư mục hay duyệt set ở đây.
    """
    report = LoadReport()

    for feature in features:
        if feature.enabled is not None and not feature.enabled():
            report.skipped.append((feature.name, "tắt bằng config"))
            logger.info("feature %s: bỏ qua (tắt bằng config)", feature.name)
            continue

        missing = feature.missing(ctx)
        if missing:
            reason = "thiếu " + ", ".join(missing)
            report.skipped.append((feature.name, reason))
            logger.info("feature %s: bỏ qua (%s)", feature.name, reason)
            continue

        before = set(registry.names())
        if feature.register is not None:
            feature.register(registry, ctx)
        added = tuple(n for n in registry.names() if n not in before)

        # Gắn nguồn sở hữu ngay lúc thông tin còn chắc chắn. Outcome log cần biết NHÓM
        # của tool để đo phân bố dùng thật; suy lại từ tên ở một bảng chép tay sẽ lệch
        # ngay khi feature thêm/đổi tool. `Tool.spec()` không chứa trường này nên payload
        # và tiền tố gửi LLM không đổi.
        for name in added:
            registry.get(name).group = feature.name

        spec_chars = sum(len(json.dumps(registry.get(n).spec(), ensure_ascii=False))
                         for n in added)
        if spec_chars > feature.max_spec_chars:
            # Cảnh báo chứ KHÔNG ném: vượt trần làm prompt đắt lên, không làm sai chức
            # năng — ném ở đây là bắt người dùng cuối chịu một lỗi thuộc về lúc phát
            # triển. Cổng cứng nằm ở test (việc 7 của sprint).
            logger.warning("feature %s vượt trần specs: %d/%d chars",
                           feature.name, spec_chars, feature.max_spec_chars)

        added_set = set(added)
        shared_tools = {
            target_case: tuple(n for n in tool_names if n in added_set)
            for target_case, tool_names in (feature.share_with_cases or {}).items()
        }
        shared_tools = {k: v for k, v in shared_tools.items() if v}

        report.loaded.append(LoadedFeature(name=feature.name, tools=added,
                                           spec_chars=spec_chars, prompt=feature.prompt,
                                           router_hint=feature.router_hint,
                                           fast_paths=feature.fast_paths,
                                           shared_tools=shared_tools))
        logger.debug("feature %s: %d tool, %d chars", feature.name, len(added), spec_chars)

    if report.spec_chars > SPEC_CHARS_BUDGET:
        logger.warning("TỔNG specs vượt ngân sách: %d/%d chars — mỗi lượt LLM đọc lại "
                       "toàn bộ chỗ này", report.spec_chars, SPEC_CHARS_BUDGET)

    logger.info("đã nạp %d feature (%d bỏ qua), specs %d chars",
                len(report.loaded), len(report.skipped), report.spec_chars)
    return report
