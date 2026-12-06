"""
Tool của feature `browser` — Điều khiển Chrome qua extension: tab, media, mở-hoặc-dùng-lại.

Đóng tab dùng snapshot một lần, gắn kết nối và revision tại extension (R0.3).
"""

import time
import uuid

from agent.results import ActionResult, observation
from agent.tools import ActionRefused, Tool, ToolRegistry

# Mã lỗi của BrowserBridge -> (status, tầng). Xem `docs/alice_result_contract_spec.md` §4.
_BRIDGE_ERRORS = {
    "no_client": ("failed", "bridge"),
    "selected_profile_disconnected": ("failed", "bridge"),
    "connection_changed": ("not_attempted", "bridge"),
    "connection_lost": ("unknown", "bridge"),
    "transport_error": ("unknown", "bridge"),
    "data_scope_not_authorized": ("refused", "bridge"),
}


def _diagnosis(browser, resp):
    """Câu chỉ dẫn bước kiểm tra tiếp khi bridge không gửi được lệnh (R2.3).

    Chỉ nói điều đã quan sát: bridge không có client thì KHÔNG suy "Chrome đang tắt",
    thiếu profile đã chọn thì không suy "sai profile" khi không có bằng chứng.
    """
    reason = resp.get("reason") if isinstance(resp, dict) else None
    if reason == "no_client":
        return ("Extension AI Assistant Bridge chưa kết nối với Alice. Bạn kiểm tra Chrome "
                "đang mở và extension đã bật nhé.")
    if reason == "selected_profile_disconnected":
        label = getattr(browser, "selected_profile_label", None)
        text = (f"Profile Chrome đã chọn{f' ({label})' if label else ''} đang không kết nối. "
                "Mở Chrome bằng profile đó, hoặc đổi profile trong bảng điều khiển.")
        status = getattr(browser, "connection_status", None) or {}
        if status.get("last_rejection") == "profile_not_selected":
            text += " Một profile khác đang chờ được chọn."
        return text
    return None


def _read(browser, **command):
    """Lệnh chỉ đọc: thử lại đúng một lần khi lỗi vận chuyển (spec §8). Lệnh có side
    effect không bao giờ đi qua đây."""
    resp = browser.send_command(**command)
    if isinstance(resp, dict) and resp.get("reason") == "transport_error":
        resp = browser.send_command(**command)
    return resp


def _bridge_result(name, resp, render, ok_status, mutating, browser=None):
    """Phản hồi bridge/extension -> ActionResult; câu `render` chỉ là phần diễn đạt (K1)."""
    if not isinstance(resp, dict):
        return ActionResult(render, name=name, status="unknown", reason="unexpected_response",
                            layer="bridge", side_effect_possible=mutating)
    if resp.get("type") != "ERROR":
        return ActionResult(render, name=name, status=ok_status,
                            reason="ok" if ok_status == "verified" else "accepted_unverified",
                            layer="extension",
                            side_effect_possible=mutating and ok_status != "verified")
    render = _diagnosis(browser, resp) or render
    reason = resp.get("reason")
    if reason in _BRIDGE_ERRORS:
        status, layer = _BRIDGE_ERRORS[reason]
    else:
        # Extension báo lỗi không kèm mã: không có trình phát/tab khớp, hoặc lỗi tiêm script.
        message = str(resp.get("message", "")).lower()
        missing = any(key in message for key in
                      ("no media", "no active", "no video", "no controllable"))
        status, layer = "failed", "extension"
        reason = "target_not_found" if missing else "remote_error"
    return ActionResult(render, name=name, status=status, reason=reason, layer=layer,
                        side_effect_possible=mutating and status == "unknown")


# Lỗi đóng tab nghĩa là "đích đã khác bản đã duyệt": extension chưa đóng tab nào, và việc
# đúng là xem lại tab rồi hỏi lại, không phải báo lỗi chung (R0.3).
_CLOSE_REVIEW = {"target_changed", "approval_required", "approval_expired",
                 "connection_changed"}
_CLOSE_REVIEW_TEXT = ("Danh sách tab đã thay đổi kể từ lúc tôi hỏi nên tôi chưa đóng tab nào. "
                      "Bạn yêu cầu lại để tôi xem lại tab và hỏi lại nhé.")


def _close_result(status, reason, render, side_effect=False):
    return ActionResult(render, name="browser_close_tab", status=status, reason=reason,
                        layer="extension", side_effect_possible=side_effect)


# Ngân sách đọc lại media (spec §12, D7): fast path chờ đồng bộ 150 ms, hậu kiểm và lượt
# Agent tới 1,5 s tính từ lúc gửi lệnh.
FAST_MEDIA_READBACK_S = 0.15
MEDIA_VERIFY_DEADLINE_S = 1.5
_MEDIA_POLL_S = 0.03
# Đọc trạng thái trước khi ra lệnh: extension treo thì bỏ read-back, không chặn lượt 8 s.
_MEDIA_PREFLIGHT_S = 1.0
# Hành động có hậu điều kiện đọc lại được: pause -> paused, play -> isPlaying (R2.4).
_MEDIA_READBACK = {"pause", "play", "toggle"}


def _media_state(resp):
    """Phản hồi GET_MEDIA_STATE hợp lệ -> dict; thiếu tab/video hoặc sai dạng -> None."""
    if (not isinstance(resp, dict) or resp.get("type") != "MEDIA_STATE"
            or resp.get("found") is not True or type(resp.get("tabId")) is not int
            or not isinstance(resp.get("paused"), bool)):
        return None
    return resp


def _matches(state, want_paused):
    return state["paused"] if want_paused else state.get("isPlaying") is True


def _poll_media(browser, tab_id, want_paused, until):
    """Đọc lại trạng thái phát của đúng tab tới `until` -> (verdict, state cuối).

    verdict: `verified` khi khớp; `contradicted` khi đọc được nhưng chưa khớp; `unknown`
    khi không đọc được lần nào.
    """
    last = None
    while True:
        remaining = until - time.monotonic()
        state = _media_state(browser.send_command(action="GET_MEDIA_STATE", tabId=tab_id,
                                                  timeout=max(remaining, 0.05)))
        if state is not None and state["tabId"] == tab_id:
            if _matches(state, want_paused):
                return "verified", state
            last = state
        if time.monotonic() + _MEDIA_POLL_S >= until:
            return ("contradicted" if last else "unknown"), last
        time.sleep(_MEDIA_POLL_S)


def _media_evidence(state):
    if state is None:
        return ()
    return (observation("media_state", "page",
                        target={"tab_id": state["tabId"], "domain": state.get("domain")},
                        value={"paused": state["paused"],
                               "is_playing": state.get("isPlaying") is True}),)


def _media_result(render, status, reason, state):
    return ActionResult(render, name="browser_media_control", status=status, reason=reason,
                        layer="page" if state is not None else "extension",
                        side_effect_possible=status != "verified",
                        evidence=_media_evidence(state))


def _media_follow_up(browser, tab_id, want_paused, until):
    """Hậu kiểm nền cho fast path -> (status, reason, câu sửa|None, bằng chứng).

    `verified` muộn không nói lại; thấy mâu thuẫn với lệnh vừa gửi thì trả câu sửa ngắn
    để nói qua cổng chủ động (spec §12); không đọc được thì chỉ cập nhật trạng thái.
    """
    verdict, state = _poll_media(browser, tab_id, want_paused, until)
    evidence = _media_evidence(state)
    if verdict == "verified":
        return "verified", "ok", None, evidence
    correction = None
    if verdict == "contradicted":
        correction = ("Video vẫn đang phát, lệnh tạm dừng vừa rồi chưa có tác dụng."
                      if want_paused else "Video vẫn chưa phát, lệnh phát vừa rồi chưa có tác dụng.")
    return "unknown", "deadline_exceeded", correction, evidence


def _invalid(name, message):
    return ActionResult(message, name=name, status="not_attempted",
                        reason="invalid_arguments", layer="local")


def register(reg, ctx):
    """Đăng ký tool của feature `browser` theo đúng thứ tự đăng ký cũ."""
    if ctx.browser is not None:
        _register_browser_tools(reg, ctx.browser)


def _register_browser_tools(reg: ToolRegistry, browser):
    """Tool điều khiển Chrome (media + quản lý tab) qua BrowserBridge/extension."""
    from services.browser_protocol import (
        build_media_command, summarize_media_response,
        summarize_tab_list, summarize_close,
        build_open_or_reuse, summarize_open_or_reuse)

    def media_control(action, value=None, _readback_s=MEDIA_VERIFY_DEADLINE_S):
        """Điều khiển media; pause/play/toggle được đọc lại trên ĐÚNG tab (spec §12, §13).

        `_readback_s` là ngân sách chờ đồng bộ, chỉ code đặt (fast path: 150 ms). Hết ngân
        sách mà chưa xác minh thì trả `dispatched` kèm `follow_up` để hậu kiểm tới 1,5 s.
        """
        try:
            cmd = build_media_command(action, value)
        except ValueError as e:
            return _invalid("browser_media_control", str(e))
        key = str(action).strip().lower()
        target = None
        if key in _MEDIA_READBACK:
            # Chọn đích TRƯỚC khi ra lệnh để đọc lại đúng tab đó, và biết trạng thái cũ để
            # suy kết quả mong đợi của toggle. Không đọc được thì giữ hành vi dispatched.
            target = _media_state(_read(browser, action="GET_MEDIA_STATE",
                                        timeout=_MEDIA_PREFLIGHT_S))
            if target is not None:
                cmd["tabId"] = target["tabId"]
        resp = browser.send_command(**cmd)
        sent = time.monotonic()
        base = _bridge_result("browser_media_control", resp,
                              summarize_media_response(resp, action, value),
                              "dispatched", mutating=True, browser=browser)
        if target is None or base.status != "dispatched":
            return base
        want_paused = {"pause": True, "play": False}.get(key, not target["paused"])
        verb = "tạm dừng" if want_paused else "phát"
        budget = min(_readback_s, MEDIA_VERIFY_DEADLINE_S)
        verdict, state = _poll_media(browser, target["tabId"], want_paused, sent + budget)
        if verdict == "verified":
            return _media_result(f"Đã {verb} video.", "verified", "ok", state)
        if budget >= MEDIA_VERIFY_DEADLINE_S:
            # Hết hạn hậu kiểm của lượt Agent (E1/E2): chưa rõ, nói đúng điều đã thấy.
            seen = (f"video vẫn {'đang phát' if want_paused else 'chưa phát'}"
                    if verdict == "contradicted" else "chưa đọc lại được trạng thái video")
            return _media_result(f"Tôi đã gửi lệnh {verb} nhưng {seen}.", "unknown",
                                 "deadline_exceeded", state)
        result = _media_result(f"Đã gửi lệnh {verb} video.", "dispatched",
                               "accepted_unverified", state)
        result.follow_up = lambda: _media_follow_up(browser, target["tabId"], want_paused,
                                                    sent + MEDIA_VERIFY_DEADLINE_S)
        return result

    def list_tabs():
        resp = _read(browser, action="GET_TABS")
        return _bridge_result("browser_list_tabs", resp, summarize_tab_list(resp),
                              "verified", mutating=False, browser=browser)

    approvals = {}
    approval_ttl = 60.0

    def close_tab(keyword, _close_approval=None):
        """Consume only code-created, connection-bound approval; never re-query keyword."""
        if not keyword or not str(keyword).strip():
            return _invalid("browser_close_tab",
                            "Cần cho biết từ khoá của tab cần đóng (tên trang hoặc tiêu đề).")
        approved = approvals.pop(_close_approval, None)
        if (approved is None or approved["keyword"] != str(keyword).strip()
                or time.monotonic() - approved["created"] >= approval_ttl):
            raise ActionRefused("browser_close_tab", {"keyword": keyword},
                                "Cần xem lại tab và xác nhận mới trước khi đóng.")
        if getattr(browser, "connection_id", None) != approved["connection"]:
            raise ActionRefused("browser_close_tab", {"keyword": keyword},
                                "Kết nối Chrome đã đổi. Cần xem lại tab và xác nhận lại.")
        resp = browser.send_command(action="CLOSE_TAB_BY_KEYWORD", keyword=approved["keyword"],
                                    dryRun=False, previewToken=approved["token"],
                                    tabIds=approved["ids"], expected_connection=approved["connection"])
        if not isinstance(resp, dict):
            resp = {}
        if resp.get("type") == "ERROR":
            if resp.get("reason") in _CLOSE_REVIEW:
                reason = ("connection_changed" if resp["reason"] == "connection_changed"
                          else "target_changed")
                return _close_result("not_attempted", reason, _CLOSE_REVIEW_TEXT)
            return _bridge_result("browser_close_tab", resp,
                                  summarize_close(resp, keyword, True), "verified",
                                  mutating=True, browser=browser)
        proof_fields = [resp.get(key) for key in ("targetIds", "closedIds", "remainingIds", "unknownIds", "failedIds")]
        valid_lists = all(isinstance(values, list) and all(type(i) is int for i in values)
                          and len(set(values)) == len(values) for values in proof_fields)
        if (not valid_lists or resp.get("type") != "STATUS"
                or resp.get("action") != "CLOSE_TAB_BY_KEYWORD" or resp.get("dryRun") is not False
                or set(resp["targetIds"]) != set(approved["ids"])
                or getattr(browser, "connection_id", None) != approved["connection"]):
            return _close_result("unknown", "unexpected_response",
                                 "Đã gửi yêu cầu đóng tab, nhưng chưa có bằng chứng hợp lệ "
                                 "cho đúng tập tab đã duyệt.", side_effect=True)
        closed, remaining, unknown = (set(resp[key]) for key in ("closedIds", "remainingIds", "unknownIds"))
        if (closed & remaining or closed & unknown or remaining & unknown
                or closed | remaining | unknown != set(approved["ids"])
                or not set(resp["failedIds"]).issubset(set(approved["ids"]))
                or type(resp.get("closedCount")) is not int or resp.get("closedCount") != len(closed)):
            return _close_result("unknown", "unexpected_response",
                                 "Đã gửi yêu cầu đóng tab, nhưng bằng chứng kết quả không "
                                 "nhất quán.", side_effect=True)
        text = summarize_close(resp, keyword, True)
        ids = (resp or {}).get("closedIds")
        if (resp.get("type") != "STATUS" or resp.get("outcome") != "verified"
                or resp.get("readBack") is not True or not isinstance(ids, list)
                or len(ids) != len(approved["ids"]) or set(ids) != set(approved["ids"])
                or resp.get("closedCount") != len(ids) or resp["failedIds"]):
            # Chưa đóng đủ: có tab chưa rõ thì `unknown`, còn lại là thất bại thật (đã đọc
            # lại thấy tab vẫn mở). Đã đóng được một phần thì có side effect.
            if unknown or resp.get("readBack") is not True:
                return _close_result("unknown", "unexpected_response", text, side_effect=True)
            return _close_result("failed", "remote_error", text, side_effect=bool(closed))
        return _close_result("verified", "ok", text)

    def _prepare_close(keyword=None, **_):
        """Build phrase and frozen arguments from the same read-only snapshot."""
        kw = str(keyword or "").strip()
        connection = getattr(browser, "connection_id", None)
        if not kw or connection is None:
            raise ValueError("Chưa có kết nối Chrome đáng tin để xem trước tab cần đóng.")
        resp = browser.send_command(action="CLOSE_TAB_BY_KEYWORD", keyword=kw, dryRun=True,
                                    expected_connection=connection)
        ids, token = (resp or {}).get("tabIds"), (resp or {}).get("previewToken")
        targets = (resp or {}).get("targets")
        if (not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids)
                or len(set(ids)) != len(ids) or not isinstance(token, str) or not token
                or resp.get("type") != "STATUS" or resp.get("dryRun") is not True
                or resp.get("action") != "CLOSE_TAB_BY_KEYWORD"
                or not isinstance(targets, list) or [t.get("id") for t in targets] != ids
                or getattr(browser, "connection_id", None) != connection):
            raise ValueError("Chưa có snapshot tab hợp lệ. Cần kiểm tra Chrome rồi yêu cầu lại.")
        now = time.monotonic()
        for key in list(approvals):
            if now - approvals[key]["created"] >= approval_ttl:
                approvals.pop(key)
        if len(approvals) >= 64:
            approvals.pop(next(iter(approvals)))
        ticket = uuid.uuid4().hex
        approvals[ticket] = {"keyword": kw, "ids": list(ids), "token": token,
                             "connection": connection, "created": now}
        labels = ", ".join(f"tab {t['id']} ({t.get('domain') or 'trang nội bộ'})" for t in targets)
        return {"arguments": {"keyword": kw, "_close_approval": ticket},
                "phrase": f"đóng đúng {len(ids)} tab: {labels}"}

    def open_or_reuse(url, match_domain=None):
        try:
            cmd = build_open_or_reuse(url, match_domain)
        except ValueError as e:
            return _invalid("browser_open_or_reuse", str(e))
        resp = browser.send_command(**cmd)
        # Extension trả ngay sau create/update tab, chưa chờ trang tải (K4).
        return _bridge_result("browser_open_or_reuse", resp,
                              summarize_open_or_reuse(resp, url), "dispatched", mutating=True,
                              browser=browser)

    reg.register(Tool(
        name="browser_list_tabs",
        description="Liệt kê tabId và domain của các tab Chrome đang mở. Dùng khi người "
                    "dùng hỏi 'đang mở tab gì', hoặc để biết tab nào trước khi đóng.",
        input_schema={"type": "object", "properties": {}},
        handler=list_tabs,
        untrusted_output=True,   # nội dung do bên ngoài kiểm soát
        evidence_policy="read",
    ))

    reg.register(Tool(
        name="browser_close_tab",
        description=("Đóng (các) tab Chrome có tiêu đề hoặc URL chứa 'keyword'. Trợ lý sẽ "
                     "tự hỏi xác nhận bằng tabId và domain, chỉ đóng tập tab đã duyệt."),
        input_schema={
            "type": "object",
            "properties": {
                "keyword": {"type": "string",
                            "description": "Từ khoá khớp tiêu đề/URL tab, vd 'facebook'"},
            },
            "required": ["keyword"],
        },
        handler=close_tab,
        # Đóng tab = mất thứ đang mở dở, không hoàn tác được. Cổng ở TẦNG CODE thay cho
        # luật viết trong mô tả tool — luật viết trong mô tả thì injection ghi đè được.
        destructive=True,
        prepare_confirmation=_prepare_close,
        # Domain vẫn là dữ liệu bên ngoài, không phải chỉ thị cho model.
        untrusted_output=True,
        evidence_policy="read_after_write",
    ))

    reg.register(Tool(
        name="browser_open_or_reuse",
        description=(
            "Mở một URL trong Chrome, TÁI DÙNG tab cùng trang nếu đã mở (chuyển tab đó "
            "tới URL mới + đưa lên trước) thay vì tạo tab mới. Dùng khi mở/chuyển sang "
            "một trang có thể đã mở sẵn, vd mở video YouTube khác trong tab YouTube đang có."),
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL đầy đủ cần mở"},
                "match_domain": {"type": "string",
                                 "description": "Tên miền để tìm tab tái dùng "
                                                "(mặc định tự suy từ url, vd youtube.com)"},
            },
            "required": ["url"],
        },
        handler=open_or_reuse,
        exfil=True,
        evidence_policy="dispatch_only",
    ))

    reg.register(Tool(
        name="browser_media_control",
        description=(
            "Điều khiển trình phát media (video/nhạc) trên tab Chrome đang mở, ví dụ "
            "YouTube. Dùng khi người dùng nói 'tạm dừng/phát tiếp nhạc', 'tua', 'chỉnh "
            "âm lượng video', 'bài kế/trước'. 'action': play, pause, toggle (đảo phát/dừng), "
            "next, prev (trong playlist), set_volume (cần 'value' 0-100), adjust_volume (cần "
            "'value' = mức thay đổi tương đối, vd +10/-10 để to/nhỏ hơn), seek (cần 'value' "
            "= số giây tua tới; số âm để tua lùi)."),
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["play", "pause", "toggle", "next", "prev",
                                    "set_volume", "adjust_volume", "seek"],
                           "description": "Hành động điều khiển media"},
                "value": {"type": "number",
                          "description": "set_volume (0-100), adjust_volume (±, vd 10/-10), "
                                         "hoặc seek (giây)"},
            },
            "required": ["action"],
        },
        handler=media_control,
        # pause/play/toggle đọc lại trạng thái phát đúng tab (GET_MEDIA_STATE); các hành
        # động khác (next, âm lượng, tua) vẫn chỉ dispatched.
        evidence_policy="read_after_write",
    ))
