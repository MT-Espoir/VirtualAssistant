"""Test fast-path lệnh trực tiếp (voice.fast_commands) — thuần, không I/O."""

try:
    import pytest
except ImportError:
    pytest = None

from conftest import full_report
from features import fast as feature_fast
from voice.fast_commands import (explicit_ui_target, match_avatar_command,
                                 match_hud_command,
                                 match_mode_command, match_confirmation,
                                 match_persona_command, match_routine_command)


_REPORT = full_report()


def match_fast_command(text):
    """Fast-path GHÉP từ các feature đã nạp — thay hàm tập trung cũ.

    Giữ nguyên chữ ký để các khẳng định bên dưới không phải sửa: chúng vẫn kiểm đúng
    hành vi người dùng thấy, chỉ khác là luật nay đến từ `features/<tên>/fast.py`.
    """
    return feature_fast.match(text, _REPORT)



def test_scroll_down_variants():
    for t in ("cuộn xuống", "lướt xuống", "kéo xuống tiếp", "cuon xuong"):
        assert match_fast_command(t) == ("scroll_screen", {"direction": "down"})


def test_scroll_up_variants():
    for t in ("cuộn lên", "lướt lên", "keo len"):
        assert match_fast_command(t) == ("scroll_screen", {"direction": "up"})


def test_screenshot_variants():
    for t in ("chụp màn hình", "chụp lại màn hình", "screenshot"):
        assert match_fast_command(t) == ("take_screenshot", {})


def test_matches_within_longer_sentence():
    # câu có thêm chữ vẫn khớp (vd sau khi bỏ wake word)
    assert match_fast_command("giúp tôi cuộn xuống với") == ("scroll_screen", {"direction": "down"})


def test_ignores_accents_and_case():
    assert match_fast_command("CUỘN XUỐNG") == ("scroll_screen", {"direction": "down"})


def test_non_command_returns_none():
    for t in ("mở chrome", "bật bài lấp lánh", "hôm nay thế nào", "", None):
        assert match_fast_command(t) is None


# --------------------------- fast-path âm lượng --------------------------- #

def test_volume_absolute_level():
    assert match_fast_command("tăng âm lượng lên 35%") == ("set_volume", {"level": 35})
    assert match_fast_command("đặt âm lượng 80") == ("set_volume", {"level": 80})


def test_volume_relative_up_down():
    assert match_fast_command("tăng âm lượng") == ("set_volume", {"change": 10})
    assert match_fast_command("giảm âm lượng") == ("set_volume", {"change": -10})


def test_volume_video_routes_to_browser():
    assert match_fast_command("âm lượng video 50%") == \
        ("browser_media_control", {"action": "set_volume", "value": 50})


def test_volume_video_relative_up_down():
    # âm lượng video tăng/giảm (không số) -> adjust_volume ±10 trên trình phát Chrome
    assert match_fast_command("tăng âm lượng video") == \
        ("browser_media_control", {"action": "adjust_volume", "value": 10})
    assert match_fast_command("âm lượng video to lên") == \
        ("browser_media_control", {"action": "adjust_volume", "value": 10})
    assert match_fast_command("giảm âm lượng video") == \
        ("browser_media_control", {"action": "adjust_volume", "value": -10})


def test_volume_video_vs_avatar_scale():
    # "âm lượng video to lên" KHÔNG được rơi thành lệnh phóng to avatar
    assert match_avatar_command("âm lượng video to lên") is not None  # chứa 'to len'
    # nhưng fast_command (âm lượng) phải giành trước -> đây là lý do app.py ưu tiên fast
    assert match_fast_command("âm lượng video to lên")[0] == "browser_media_control"


def test_non_volume_sentence_not_matched():
    assert match_fast_command("mở chrome giúp tôi") is None


def test_youtube_not_fast_pathed():
    # YouTube CỐ Ý không còn trong fast-path -> để router + LLM lo (không hijack bằng luật)
    assert match_fast_command("tìm clip trên YouTube về Luyện thi Toeic speaking") is None


def test_returns_fresh_args_each_call():
    a = match_fast_command("cuộn xuống")
    a[1]["direction"] = "up"                      # sửa bản trả về
    b = match_fast_command("cuộn xuống")
    assert b == ("scroll_screen", {"direction": "down"})   # không bị dính sửa


# --------------------------- fast-path điều khiển media --------------------------- #

def test_media_pause_variants():
    for t in ("tạm dừng video", "ngừng phát video trên YouTube", "dừng nhạc lại",
              "tạm ngưng clip"):
        assert match_fast_command(t) == ("browser_media_control", {"action": "pause"})


def test_media_play_variants():
    for t in ("tiếp tục phát video trên YouTube", "phát tiếp video", "chơi tiếp nhạc"):
        assert match_fast_command(t) == ("browser_media_control", {"action": "play"})


def test_media_next_prev():
    assert match_fast_command("bài tiếp theo trên youtube") == \
        ("browser_media_control", {"action": "next"})
    assert match_fast_command("video tiếp theo") == \
        ("browser_media_control", {"action": "next"})
    assert match_fast_command("quay lại bài trước") == \
        ("browser_media_control", {"action": "prev"})


def test_media_next_beats_play_when_both_present():
    # 'tiếp theo' (next) phải thắng 'tiếp tục/phát tiếp' (play) — không lẫn
    assert match_fast_command("chuyển bài tiếp theo trong video") == \
        ("browser_media_control", {"action": "next"})


def test_media_requires_context_word():
    # 'dừng lại' KHÔNG có ngữ cảnh media -> None (không cướp lệnh khác)
    assert match_fast_command("dừng lại đi") is None
    assert match_fast_command("tạm dừng") is None
    # 'phát video mới' (mở nội dung mới, không có cụm điều khiển) -> None, để LLM lo
    assert match_fast_command("mở video mèo trên youtube") is None


# --------------------------- match_avatar_command --------------------------- #

def test_avatar_smaller():
    for t in ("nhỏ hơn", "thu nhỏ", "làm nhỏ lại", "nho hon"):
        assert match_avatar_command(t) == {"scale_delta": -0.15}


def test_avatar_bigger():
    for t in ("to hơn", "phóng to", "lớn hơn"):
        assert match_avatar_command(t) == {"scale_delta": 0.15}


def test_avatar_dimmer():
    for t in ("mờ hơn", "làm mờ", "trong suốt hơn"):
        assert match_avatar_command(t) == {"opacity_delta": -0.15}


def test_avatar_clearer():
    for t in ("rõ hơn", "bớt mờ", "đậm hơn"):
        assert match_avatar_command(t) == {"opacity_delta": 0.15}


def test_avatar_none_for_other():
    for t in ("mở chrome", "cuộn xuống", ""):
        assert match_avatar_command(t) is None


# --------------------------- scale HUD liên tục --------------------------- #

def test_hud_scale_accepts_arbitrary_percentage_and_multiplier():
    assert match_hud_command("đặt HUD 137%") == {"target": "hud", "scale": 1.37}
    assert match_hud_command("cho panel 1,25 lần") == {"target": "hud", "scale": 1.25}


def test_hud_scale_accepts_arbitrary_relative_delta():
    assert match_hud_command("tăng panel thêm 12%") == {
        "target": "hud", "scale_delta": 0.12}
    assert match_hud_command("giảm HUD 7,5%") == {
        "target": "hud", "scale_delta": -0.075}


def test_hud_scale_natural_commands_and_reset():
    assert match_hud_command("phóng to HUD") == {"target": "hud", "scale_delta": 0.10}
    assert match_hud_command("thu nhỏ panel") == {"target": "hud", "scale_delta": -0.10}
    assert match_hud_command("phóng to bảng lên") == {
        "target": "hud", "scale_delta": 0.10}
    assert match_hud_command("thu nhỏ cửa sổ thông tin") == {
        "target": "hud", "scale_delta": -0.10}
    assert match_hud_command("đưa HUD về mặc định") == {"target": "hud", "scale": 1.0}


def test_hud_command_requires_explicit_target():
    assert match_hud_command("phóng to") is None
    assert match_avatar_command("phóng to") == {"scale_delta": 0.15}


def test_hud_command_can_use_active_surface_context_including_asr_pronoun_error():
    expected = {"target": "hud", "scale_delta": 0.10}
    assert match_hud_command("phóng to nó lên", contextual_target=True) == expected
    assert match_hud_command("phóng to nói lên", contextual_target=True) == expected
    assert match_hud_command("phóng to nói lên") is None


def test_explicit_vietnamese_ui_targets():
    assert explicit_ui_target("phóng to bảng lên") == "hud"
    assert explicit_ui_target("thu nhỏ khung này") == "hud"
    assert explicit_ui_target("phóng to nhân vật") == "avatar"
    # "bằng" không được nhận nhầm thành "bảng" sau bước bỏ dấu.
    assert explicit_ui_target("phóng to bằng 120 phần trăm") is None


# --------------------------- match_mode_command --------------------------- #

def test_mode_work_variants():
    for t in ("chuyển sang chế độ làm việc", "bật chế độ làm việc",
              "vào làm việc thôi", "bắt đầu làm việc", "chế độ công việc"):
        assert match_mode_command(t) == "work"


def test_mode_normal_variants():
    for t in ("về chế độ bình thường", "thoát chế độ làm việc",
              "tắt chế độ làm việc", "quay lại bình thường", "thôi làm việc"):
        assert match_mode_command(t) == "normal"


def test_mode_normal_beats_work_when_both_present():
    # "thoát chế độ làm việc" chứa cả "che do lam viec" -> phải ra 'normal', không 'work'
    assert match_mode_command("thoát chế độ làm việc") == "normal"


def test_mode_none_for_other():
    for t in ("mở chrome", "thời tiết hôm nay", "", None):
        assert match_mode_command(t) is None


# --------------------------- xác nhận có/không --------------------------- #

def test_confirmation_yes_variants():
    for t in ("có", "ừ", "được", "đồng ý", "ok", "vâng", "đúng rồi", "làm đi", "cứ làm"):
        assert match_confirmation(t) == "yes", t


def test_confirmation_no_variants():
    for t in ("không", "thôi", "hủy", "khỏi", "không cần", "thôi khỏi", "để sau", "bỏ đi"):
        assert match_confirmation(t) == "no", t


def test_confirmation_no_beats_yes_when_mixed():
    # Vừa có phủ định vừa có khẳng định -> ưu tiên huỷ cho an toàn
    assert match_confirmation("có nhưng thôi không cần đâu") == "no"


def test_confirmation_none_for_new_request():
    # Câu không phải xác nhận -> None (để coi là yêu cầu mới)
    for t in ("mở notepad", "phát nhạc trên youtube", "", None):
        assert match_confirmation(t) is None


def test_confirmation_long_co_sentence_not_yes():
    # "có" mở đầu câu DÀI không được nhận nhầm là đồng ý (an toàn)
    assert match_confirmation("có xem giúp tôi mấy giờ rồi") is None


# --------------------------- chỉnh tính cách bằng lời --------------------------- #

def test_persona_command_adjust_traits():
    assert match_persona_command("vui tính hơn đi")["trait"] == "humor"
    assert match_persona_command("vui tính hơn đi")["delta"] > 0
    assert match_persona_command("nghiêm túc hơn chút")["delta"] < 0
    assert match_persona_command("thân thiện hơn nhé")["trait"] == "warmth"
    assert match_persona_command("sôi nổi hơn")["trait"] == "energy"


def test_persona_command_reset():
    r = match_persona_command("reset tính cách")
    assert r["reset"] is True
    assert match_persona_command("về tính cách mặc định")["reset"] is True


def test_persona_command_none_for_other():
    for t in ("mở youtube", "thời tiết hôm nay", "", None):
        assert match_persona_command(t) is None


# --------------------------- chạy routine bằng lời --------------------------- #

def test_routine_command_extracts_name():
    assert match_routine_command("chạy routine buổi sáng") == "buoi sang"
    assert match_routine_command("khởi động routine tối") == "toi"
    assert match_routine_command("thực hiện quy trình làm việc") == "lam viec"


def test_routine_command_none_and_no_hijack():
    # 'chạy chrome' (không có từ 'routine') KHÔNG bị coi là chạy routine
    for t in ("mở chrome", "chạy chrome", "phát nhạc", "", None):
        assert match_routine_command(t) is None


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


# --------------------------- fast-path theo feature --------------------------- #

def test_feature_bi_bo_qua_thi_luat_cua_no_khong_khop():
    """Luật khớp ra một tool KHÔNG tồn tại chỉ tổ làm người dùng tưởng lệnh đã chạy.

    Trước đây luật nằm tập trung nên luôn khớp, rồi `app.py` mới phải chặn bằng
    `registry.has(...)`. Nay feature bị bỏ qua (thiếu dependency / tắt bằng config) thì
    luật của nó cũng vắng mặt ngay từ đầu.
    """
    from unittest.mock import MagicMock

    from features.contract import FeatureContext
    from features.registry import build_registry

    # Không có `screen` -> feature screen tự tắt -> mất luôn fast-path cuộn/chụp.
    khong_screen = build_registry(FeatureContext(actions=MagicMock(), browser=MagicMock()))[1]
    assert feature_fast.match("cuộn xuống", khong_screen) is None
    assert feature_fast.match("tạm dừng video", khong_screen) is not None   # browser vẫn còn


def test_am_luong_may_va_am_luong_trinh_phat_tach_dung_feature():
    """`_match_volume` cũ trả về tool của HAI feature khác nhau tuỳ ngữ cảnh.

    Tách đôi theo điều kiện loại trừ nhau (có/không có từ chỉ media) nên thứ tự nạp
    feature không đổi kết quả — khoá lại để lần tách này không âm thầm lệch.
    """
    assert match_fast_command("tăng âm lượng")[0] == "set_volume"
    assert match_fast_command("tăng âm lượng video")[0] == "browser_media_control"
    assert match_fast_command("âm lượng 50") == ("set_volume", {"level": 50})
    assert match_fast_command("âm lượng video 50") == (
        "browser_media_control", {"action": "set_volume", "value": 50})


# --------------------------- chống cướp câu ghép / câu hỏi --------------------------- #

def test_compound_or_descriptive_sentences_not_hijacked_by_matchers():
    for text in (
        "Tìm quán cà phê Phong Cách Vintage nhiều cây và phóng to bản thông tin",
        "Tìm quán cà phê có không gian to hơn quán cũ",
        "Giải thích nút phóng to bảng thông tin dùng để làm gì?",
        "Đừng phóng to bảng thông tin",
        "Làm sao để chụp màn hình trên Windows?",
        "Tìm quán cà phê ngồi thoải mái hơn",
    ):
        assert match_hud_command(text, contextual_target=True) is None, text
        assert match_avatar_command(text) is None, text
        assert match_fast_command(text) is None, text
        assert match_persona_command(text) is None, text


def test_dispatch_runs_both_ui_fast_path_and_llm_on_compound_request():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import app
    from utils.events import AssistantBus

    agent = MagicMock()
    agent.registry.has.return_value = False
    agent.run.return_value = SimpleNamespace(
        text="Đã tìm thấy 3 quán cà phê vintage.", emotion="neutral", task=None
    )
    bus = AssistantBus()

    text, emo, _ = app._dispatch(
        agent,
        "Tìm quán cà phê Phong Cách Vintage nhiều cây và phóng to bản thông tin",
        bus,
        fast_match=match_fast_command,
    )
    events = bus.drain()
    assert any(e.ui == {"target": "hud", "scale_delta": 0.10} for e in events)
    agent.run.assert_called_once_with(
        "Tìm quán cà phê Phong Cách Vintage nhiều cây", parent_task_id=None
    )
    assert "Đã phóng to bảng thông tin." in text
    assert "Đã tìm thấy 3 quán cà phê vintage." in text
    assert emo == "neutral"


def test_dispatch_runs_both_tool_fast_path_and_llm_on_compound_request():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import app
    from agent.results import ActionResult
    from utils.events import AssistantBus

    agent = MagicMock()
    agent.registry.has.side_effect = lambda name: name == "take_screenshot"
    agent.registry.run_result.return_value = ActionResult(
        "Đã chụp màn hình.", name="take_screenshot", status="verified", reason="ok", layer="local"
    )
    agent.run.return_value = SimpleNamespace(
        text="Thời tiết hôm nay nắng.", emotion="neutral", task=None
    )
    bus = AssistantBus()

    text, _, _ = app._dispatch(
        agent,
        "Kiểm tra thời tiết hôm nay rồi chụp màn hình",
        bus,
        fast_match=match_fast_command,
    )
    agent.registry.run_result.assert_called_once_with("take_screenshot", {})
    agent.run.assert_called_once_with("Kiểm tra thời tiết hôm nay", parent_task_id=None)
    assert "Đã chụp màn hình." in text
    assert "Thời tiết hôm nay nắng." in text


def test_dispatch_keeps_non_command_conjunction_intact_for_llm():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import app
    from utils.events import AssistantBus

    for phrase in (
        "Tìm quán cà phê Sách Và Cây",
        "Tìm quán cà phê rộng và to hơn",
    ):
        agent = MagicMock()
        agent.registry.has.return_value = False
        agent.run.return_value = SimpleNamespace(text="OK", emotion="neutral", task=None)
        bus = AssistantBus()

        app._dispatch(agent, phrase, bus, fast_match=match_fast_command)
        agent.run.assert_called_once_with(phrase, parent_task_id=None)
        assert all(e.ui is None for e in bus.drain())


def test_dispatch_runs_multiple_fast_commands_without_llm():
    from unittest.mock import MagicMock
    import app
    from agent.results import ActionResult
    from utils.events import AssistantBus

    agent = MagicMock()
    agent.registry.has.side_effect = lambda name: name == "set_volume"
    agent.registry.run_result.return_value = ActionResult(
        "Đã tăng âm lượng.", name="set_volume", status="verified", reason="ok", layer="local"
    )
    bus = AssistantBus()

    text, _, _ = app._dispatch(
        agent,
        "Tăng âm lượng và phóng to bảng thông tin",
        bus,
        fast_match=match_fast_command,
    )
    agent.run.assert_not_called()
    assert "Đã tăng âm lượng." in text
    assert "Đã phóng to bảng thông tin." in text
