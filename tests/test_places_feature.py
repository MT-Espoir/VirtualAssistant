"""Test feature `place` sau khi chuyển sang hợp đồng feature-module."""

from conftest import registry_with, full_report

from unittest.mock import MagicMock

from conftest import full_case_tools

CT = full_case_tools()
from agent.tools import ToolRegistry
from features.contract import FeatureContext, load_features
from features.places.feature import FEATURE
from llm import prompts


def _ctx(**kwargs):
    base = dict(places=MagicMock(), location=MagicMock(), browser=MagicMock(),
                bus=MagicMock())
    base.update(kwargs)
    return FeatureContext(**base)


def _load(ctx=None):
    reg = ToolRegistry()
    report = load_features(reg, ctx or _ctx(), [FEATURE])
    return reg, report


# --- khai báo -----------------------------------------------------------------------

def test_ten_feature_khop_ten_router_case():
    """Tên feature DÙNG LUÔN làm tên case; lệch là router không tìm ra fragment prompt."""
    assert FEATURE.name == "place"
    assert FEATURE.name in CT


def test_dang_ky_du_sau_tool():
    reg, report = _load()
    assert len(report.loaded[0].tools) == 6
    for name in ("find_nearby", "find_place", "research_places",
                 "open_place_result", "refine_places", "set_my_location"):
        assert reg.has(name)


def test_thieu_nguon_du_lieu_thi_tu_tat():
    """Đúng điều kiện cũ trong `build_default_registry`: cần CẢ places lẫn location."""
    for thieu in ("places", "location"):
        reg, report = _load(_ctx(**{thieu: None}))
        assert report.loaded == []
        assert report.skipped == [("place", f"thiếu {thieu}")]
        assert reg.names() == []


def test_thieu_browser_van_chay():
    """browser/bus là TUỲ CHỌN — thiếu thì mất mở link và panel, không mất tra cứu.

    Khai chúng vào `requires` sẽ làm cả tính năng tắt oan mỗi khi Chrome chưa chạy.
    """
    reg, report = _load(_ctx(browser=None, bus=None))
    assert [f.name for f in report.loaded] == ["place"]
    assert reg.has("find_nearby")


# --- bắc cầu sang việc xoá CASE_TOOLS viết tay ---------------------------------------

def test_tool_suy_ra_trung_khop_bang_case_tools_viet_tay():
    """Bảng `CT["place"]` chép tay phải khớp thứ registry thật nhận.

    Đây là bằng chứng để xoá bảng đó (việc 5): nếu hai bên đã trùng thì thay bảng chép
    tay bằng bảng suy ra không đổi hành vi. So bằng TẬP HỢP vì bảng cũ liệt kê theo thứ
    tự khác thứ tự đăng ký.
    """
    _, report = _load()
    assert set(report.case_tools()["place"]) == set(CT["place"])


def test_doan_prompt_giu_nguyen_van():
    """Text đã chuyển sang `features/places/prompt.py`; `CASES` nhập ngược nên phải y hệt."""
    assert FEATURE.prompt == prompts.load(full_report())["cases"]["place"]
    assert FEATURE.prompt.strip(), "fragment rỗng -> router mất chỉ dẫn riêng cho case place"


# --- ngân sách ----------------------------------------------------------------------

def test_nam_trong_tran_da_khai():
    """Feature nặng nhất hệ thống (đo 2026-08-25: 3.341 chars). Trần khai 3.500."""
    _, report = _load()
    assert report.spec_chars <= FEATURE.max_spec_chars


def test_place_tools_khong_bi_voice_late_o_luot_sach_va_co_confirm_message():
    from voice.recovery import VoiceUtterance
    reg, _ = _load()
    voice_ok = VoiceUtterance("tìm quán cà phê nhiều cây", confidence=0.95, engine="google")
    assert reg.gate("research_places", {"need": "quán cà phê nhiều cây"},
                    user_text=voice_ok, voice_late=True) is None
    assert reg.gate("find_nearby", {"query": "quán cà phê"},
                    user_text=voice_ok, voice_late=True) is None

    voice_low = VoiceUtterance("tìm quán cà phê nhiều cây", confidence=0.5, engine="google")
    g = reg.gate("research_places", {"need": "quán cà phê nhiều cây"}, user_text=voice_low)
    assert g is not None and g["phrase"] == "tìm trên mạng về 'quán cà phê nhiều cây'"


def test_find_nearby_va_find_place_fallback_sang_research_khi_nguon_ban_do_hong(monkeypatch):
    from features.places import deep_research
    from utils.config import config

    places = MagicMock()
    places.resolve_area.return_value = (10.8486, 106.7721, "Thủ Đức")
    places.find_nearby.return_value = {
        "outcome": "SOURCE_UNAVAILABLE", "results": [], "diagnostics": {}, "source": "maps"
    }
    places.find_place.return_value = {
        "outcome": "SOURCE_UNAVAILABLE", "results": [], "diagnostics": {}, "source": "maps"
    }
    loc = MagicMock()
    loc.coords.return_value = (10.8486, 106.7721)
    loc.coarse.return_value = "Hồ Chí Minh"
    bus = MagicMock()

    seen = []

    def _fake_research(need, area=None, places=None, **_kw):
        seen.append((need, area, places))
        return {
            "outcome": "OK",
            "results": [{"name": "Boom Music Box", "sources": 2, "resolved": False}],
            "diagnostics": {"consensus": {"independent_sources": 3}},
        }

    monkeypatch.setattr(config, "SEARXNG_URL", "http://127.0.0.1:8080")
    monkeypatch.setattr(deep_research, "research", _fake_research)

    reg, _ = _load(_ctx(places=places, location=loc, bus=bus))
    out_nearby = reg.get("find_nearby").handler(query="box karaoke", near="Thủ Đức")
    assert "Boom Music Box" in out_nearby
    assert seen[0] == ("box karaoke", "Thủ Đức", None)
    bus.emit_places.assert_called_once()

    out_place = reg.get("find_place").handler(name="Boom Music Box", in_area="Thủ Đức")
    assert "Boom Music Box" in out_place
    assert seen[1] == ("Boom Music Box", "Thủ Đức", None)


def test_find_place_van_hoi_vi_tri_khi_chua_biet_o_dau(monkeypatch):
    from features.places import deep_research

    places = MagicMock()
    places.find_place.return_value = {
        "outcome": "SOURCE_UNAVAILABLE", "results": [],
        "diagnostics": {"reason": "chưa biết vị trí để tra"}, "source": None,
    }
    loc = MagicMock()
    loc.coords.return_value = None
    monkeypatch.setattr(deep_research, "research",
                        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not research")))

    reg, _ = _load(_ctx(places=places, location=loc))
    out = reg.get("find_place").handler(name="Boom Music Box")
    assert "ở đâu" in out.lower()
