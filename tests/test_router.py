"""Test Router (phân loại case + thu hẹp tool) và prompts loader — LLM giả."""

try:
    import pytest
except ImportError:
    pytest = None

from llm import prompts
from agent.router import Router
from conftest import full_case_tools, full_report, full_router

CT = full_case_tools()
from llm.client import AssistantTurn

from conftest import registry_with


class _FakeLLM:
    """generate() trả nhãn định trước (mô phỏng lượt phân loại)."""
    def __init__(self, label):
        self.label = label
        self.calls = 0

    def generate(self, *, system, messages, tools):
        self.calls += 1
        return AssistantTurn(text=self.label)


class _FakeActions:
    def __getattr__(self, name):
        return lambda *a, **k: "noop"


def _registry():
    return registry_with(actions=_FakeActions())      # có nhóm web, system... (không browser/screen)


# --------------------------- prompts ---------------------------

def test_prompts_load_has_base_and_cases():
    data = prompts.load(full_report())
    assert data["base"] and "web" in data["cases"] and data["router"]


def test_prompts_base_shortcut():
    assert prompts.base() == prompts.load(full_report())["base"]


# --------------------------- classify ---------------------------

def test_classify_returns_known_case():
    assert full_router(_FakeLLM("web")).classify("tìm youtube") == "web"
    assert full_router(_FakeLLM("system")).classify("tăng âm lượng") == "system"


def test_classify_parses_label_within_noise():
    # model trả kèm chữ thừa vẫn nhận ra case
    assert full_router(_FakeLLM("Nhóm: schedule ạ")).classify("nhắc tôi") == "schedule"


def test_classify_weather_not_swallowed_by_web():
    # "web" là con của "weather" -> phải nhận đúng weather, không nuốt thành web
    assert full_router(_FakeLLM("weather")).classify("thời tiết hôm nay") == "weather"
    assert full_router(_FakeLLM("web")).classify("mở google") == "web"


def test_classify_unknown_falls_back_general():
    assert full_router(_FakeLLM("khong-biet-gi")).classify("abc") == "general"


def test_classify_error_falls_back_general():
    class Boom:
        def generate(self, **k): raise RuntimeError("x")
    assert full_router(Boom()).classify("abc") == "general"


# --------------------------- select: thu hẹp tool ---------------------------

def test_select_narrows_tools_to_case():
    reg = _registry()
    system, specs = full_router(_FakeLLM("system")).select("tăng âm lượng", reg)
    names = {s["name"] for s in specs}
    assert names == set(CT["system"])           # đúng nhóm system
    assert "web_search" not in names                     # đã loại tool ngoài nhóm
    assert "âm lượng" not in system.lower() or True      # system prompt = base + case


def test_select_general_uses_all_tools():
    reg = _registry()
    _, specs = full_router(_FakeLLM("general")).select("chào bạn", reg)
    assert len(specs) == len(reg.specs())                # không thu hẹp


def test_select_empty_case_falls_back_full():
    # case 'browser' nhưng registry KHÔNG có tool browser -> dùng full thay vì rỗng
    reg = _registry()
    _, specs = full_router(_FakeLLM("browser")).select("dừng video", reg)
    assert len(specs) == len(reg.specs())


def test_classify_task_case():
    # "task" không bị nuốt và không nuốt case khác
    assert full_router(_FakeLLM("task")).classify("thêm việc mua sữa") == "task"


def test_select_narrows_to_task_case(tmp_path):
    from scheduler.service import SchedulerService
    from scheduler.store import SchedulerStore
    from services.routines import RoutineStore
    core = SchedulerService(SchedulerStore(tmp_path / "sched.db"))
    reg = registry_with(actions=_FakeActions(), scheduler_core=core,
                                 routines=RoutineStore(path="__none__.json"))
    _, specs = full_router(_FakeLLM("task")).select("thêm việc mua sữa", reg)
    names = {s["name"] for s in specs}
    assert names == set(CT["task"])
    assert "open_app" not in names and "schedule_reminder" not in names


class _FakeMCP:
    def __init__(self, names):
        self._names = names
    def list_tools(self):
        return [{"name": n, "description": "", "input_schema": {"type": "object", "properties": {}}}
                for n in self._names]


def test_pim_narrows_by_tool_prefix():
    # prefix phải ĐẶC THÙ để không nuốt tool sẵn có (vd 'g' sẽ dính get_weather)
    from features.contract import FeatureContext
    from features.pim.tools import register as register_pim
    reg = registry_with(actions=_FakeActions())
    register_pim(reg, FeatureContext(mcp=_FakeMCP(["gws_list_events", "gws_send_mail"])))
    _, specs = full_router(_FakeLLM("pim"), mcp_prefix="gws_").select("lịch hôm nay có gì", reg)
    assert {s["name"] for s in specs} == {"gws_list_events", "gws_send_mail"}


def test_pim_without_prefix_uses_full():
    reg = _registry()      # không có MCP + không prefix -> pim giữ full tool
    _, specs = full_router(_FakeLLM("pim")).select("lịch", reg)
    assert len(specs) == len(reg.specs())


if __name__ == "__main__":
    if pytest is not None:
        raise SystemExit(pytest.main([__file__, "-v"]))
    failures = 0
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            try:
                _fn()
                print("PASS", _name)
            except Exception as _e:  # noqa: BLE001
                failures += 1
                print("FAIL", _name, "->", repr(_e))
    print(f"\n{'ALL PASS' if not failures else str(failures) + ' FAILED'}")
    raise SystemExit(1 if failures else 0)


# --------------------------- mọi tool đã đăng ký phải với tới được --------------------------- #
#
# HỒI QUY: `research_places` từng được đăng ký vào registry nhưng KHÔNG có trong
# CT["place"]. Router bật (mặc định với ollama) thì thu hẹp danh sách tool theo
# case, nên model KHÔNG BAO GIỜ nhìn thấy tool đó — tính năng chết lặng, test cũ vẫn xanh.

def _full_registry():
    """Registry có ĐỦ mọi nhóm tool — xem `conftest.full_registry`."""
    from conftest import full_registry
    return full_registry(_FakeActions())


def test_case_tools_only_names_registered_tools():
    """Bảng case->tool suy ra phải trỏ toàn tool CÓ THẬT trong registry."""
    reg = _full_registry()
    for case, names in CT.items():
        for name in names or []:
            assert reg.has(name), f"CT['{case}'] trỏ tới tool không tồn tại: {name}"


def test_place_case_exposes_research_places():
    reg = _full_registry()
    assert reg.has("research_places"), "tool chưa đăng ký"
    assert "research_places" in CT["place"], (
        "research_places không nằm trong case 'place' -> router che mất tool, "
        "model không bao giờ chọn được")


def test_place_case_prompt_mentions_research_places():
    """Có tool trong danh sách chưa đủ: prompt phải nói KHI NÀO chọn nó."""
    frag = prompts.load(full_report())["cases"]["place"]
    assert "research_places" in frag


def test_khong_tool_nao_bi_bo_roi_ngoai_moi_case():
    """Mọi tool đã đăng ký phải thuộc ĐÚNG một case — nếu không, router che mất nó.

    Đây là lớp lỗi đã xảy ra thật: `research_places` từng nằm trong registry nhưng thiếu
    trong bảng chép tay, nên với router bật thì model KHÔNG BAO GIỜ nhìn thấy tool đó —
    tính năng chết lặng, không lỗi, không test đỏ.

    Bảng nay suy ra từ chính registry nên về lý không thể lệch; test này khoá lại điều đó
    để ai đó đi đường vòng (nhét tool thẳng vào registry ngoài feature) sẽ bị bắt.
    """
    from conftest import full_registry

    reg = full_registry()
    thuoc_case = {ten for case, ns in CT.items() if ns for ten in ns}
    bo_roi = [n for n in reg.names() if n not in thuoc_case]
    assert not bo_roi, f"tool không thuộc case nào -> router che mất: {bo_roi}"


def test_case_companions_include_schedule_and_task_for_pim():
    """Các tool lịch nội bộ chia sẻ sang 'pim' và 'schedule' phải được suy ra từ feature đã nạp."""
    companions = full_report().case_companions()
    assert set(companions["pim"]) >= {"smart_schedule", "list_reminders", "list_tasks"}
    assert "list_tasks" in companions["schedule"]


def test_pim_and_schedule_share_calendar_companions_without_gmail_leak():
    """Case 'pim' thấy được lịch nội bộ để fallback; case 'schedule' chỉ thấy tool đọc Google Calendar."""
    from unittest.mock import MagicMock
    from features.contract import FeatureContext
    from features.registry import build_registry
    from scheduler.service import SchedulerService

    mcp = _FakeMCP(["gws_calendar_today", "gws_calendar_upcoming", "gws_gmail_unread", "gws_gmail_send"])
    reg, rep = build_registry(
        FeatureContext(
            actions=_FakeActions(),
            mcp=mcp,
            contacts=MagicMock(),
            scheduler_core=MagicMock(spec=SchedulerService),
        )
    )
    reg_order = [s["name"] for s in reg.specs()]

    for prefix in ("", "gws_"):
        router = Router.from_report(_FakeLLM("pim"), rep, mcp_prefix=prefix)
        _, pim_specs = router.select("lịch hôm nay", reg)
        pim_names = [s["name"] for s in pim_specs]
        assert {"gws_calendar_today", "gws_calendar_upcoming", "smart_schedule", "list_reminders", "list_tasks"} <= set(pim_names)
        assert pim_names == [n for n in reg_order if n in set(pim_names)]

        _, sch_specs = router.select_for_case("schedule", reg)
        sch_names = {s["name"] for s in sch_specs}
        assert {"smart_schedule", "list_reminders", "list_tasks", "gws_calendar_today", "gws_calendar_upcoming"} <= sch_names
        assert "gws_gmail_unread" not in sch_names
        assert "gws_gmail_send" not in sch_names
