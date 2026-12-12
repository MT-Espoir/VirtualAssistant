"""
Fast-path lệnh trực tiếp — logic THUẦN, để test được.
"""

import re

from utils.text_norm import norm as _norm, strip_accents as _strip_accents


def match_control_panel_command(text):
    """Local UI commands, available even when tool fast paths are disabled."""
    words = _norm(text)
    words = re.sub(r"^alice\s+", "", words)
    words = re.sub(r"^(?:hay|vui long|lam on)\s+", "", words)
    words = re.sub(r"\s+(?:giup toi|nhe|voi|di|a)$", "", words)
    match = re.fullmatch(r"(?:(mo|bat|hien|hien thi|dong|tat|an)\s+)?"
                         r"(?:bang dieu khien|bang chuc nang|bang cai dat|control panel)", words)
    if not match:
        return None
    return "hide" if match.group(1) in ("dong", "tat", "an") else "show"


def match_schedule_hud_command(text):
    """Nhận lệnh mở/đóng nhanh HUD Lịch / Timeline / Tasklist (không tốn LLM)."""
    words = _norm(text)
    words = re.sub(r"^alice\s+", "", words)
    words = re.sub(r"^(?:hay|vui long|lam on|cho toi)\s+", "", words)
    words = re.sub(r"\s+(?:giup toi|len man hinh|tren man hinh|nhe|voi|di|a)$", "", words)
    match = re.fullmatch(
        r"(?:(mo|bat|hien|hien thi|xem|dong|tat|an)\s+)?"
        r"(bang lich|lich trinh|timeline|bang tasklist|tasklist|bang viec can lam|lich hom nay|su kien sap toi)",
        words,
    )
    if not match:
        return None
    verb = match.group(1)
    target = match.group(2)
    if verb in ("dong", "tat", "an"):
        return {"action": "hide"}
    if not verb and target not in ("bang lich", "timeline", "bang tasklist", "tasklist"):
        return None
    view = "tasks" if target in ("bang tasklist", "tasklist", "bang viec can lam") else (
        "upcoming" if target == "su kien sap toi" else "today"
    )
    return {"action": "show", "view": view}


def _first_match(text, rules):
    """rules: list tuple mà phần tử [0] là danh sách cụm khoá. Trả tuple khớp đầu tiên."""
    t = _norm(text)
    if not t:
        return None
    for entry in rules:
        if any(p in t for p in entry[0]):
            return entry
    return None


# Mỗi mục: (danh sách cụm khoá đã chuẩn hoá, tool_name, args).
# Khớp nếu text (đã chuẩn hoá) CHỨA một trong các cụm khoá. Đặt cụm dài/đặc thù trước.
_RULES = [
    (["cuon xuong", "luot xuong", "keo xuong", "scroll xuong", "xuong tiep",
      "cuon xuong tiep", "keo xuong tiep"], "scroll_screen", {"direction": "down"}),
    (["cuon len", "luot len", "keo len", "scroll len", "len tren", "keo len tren"],
     "scroll_screen", {"direction": "up"}),
    (["chup man hinh", "chup lai man hinh", "chup hinh man hinh", "chup screen",
      "screenshot"], "take_screenshot", {}),
]


# ĐÃ CHUYỂN ĐI: luật fast-path nhắm vào TOOL (âm lượng, media, cuộn, chụp) nay nằm ở
# `features/<tên>/fast.py` và khai qua `Feature.fast_paths` — xem `features/fast.py`.
# File này chỉ còn các lệnh KHÔNG phải tool: giao diện avatar, chế độ, xác nhận, tính
# cách, routine. Chúng thuộc về chính trợ lý chứ không thuộc tính năng nào.

# Lệnh chỉnh HUD phải có từ chỉ đích rõ ràng để không cướp các câu "phóng to" vốn đang
# điều khiển avatar. Giá trị là số thực liên tục: giọng nói chỉ là một nguồn input; bộ
# nhận diện pinch/gesture sau này có thể phát cùng payload ``scale_delta`` nhỏ tuỳ ý.
_HUD_CONTEXT = ("hud", "panel", "bang thong tin", "ban thong tin", "bang hien thi",
                "bang thong ke", "bang nay", "khung thong tin", "khung nay",
                "cua so thong tin", "cua so nay", "man hinh thong ke", "thong ke nay")
_AVATAR_CONTEXT = ("avatar", "nhan vat", "hinh dai dien")
_HUD_BIGGER = ("to hon", "lon hon", "phong to", "to len", "mo rong")
_HUD_SMALLER = ("nho hon", "nho lai", "thu nho", "be lai", "be hon", "thu gon")
_HUD_RESET = ("mac dinh", "ban dau", "binh thuong", "reset")
_NUMBER = r"(\d+(?:[\.,]\d+)?)"

_COMPOUND_SPLIT_RE = re.compile(
    r"\s+(?:và|va|rồi|roi|sau đó|sau do|xong rồi|xong roi|cộng với|cong voi|đồng thời|dong thoi)\s+"
    r"|(?<!\d)[,;]\s*(?=\S)",
    re.IGNORECASE,
)
_NON_COMMAND_ACCENTED_RE = re.compile(r"\bđừng\b", re.IGNORECASE)
_NON_COMMAND_NORM_RE = re.compile(
    r"\b(?:khong|chua|neu|gia su|tai sao|vi sao|lam sao|the nao|la gi|co phai|co nen|bao nhieu|o dau)\b"
)
_FILLER_TOKENS = frozenset({
    "alice", "hay", "vui", "long", "lam", "on", "giup", "gium", "ho",
    "toi", "minh", "ban", "em", "anh", "chi", "cho", "voi", "nhe", "nha",
    "di", "a", "len", "xuong", "lai", "ra", "vao", "them", "bot", "ve",
    "o", "tren", "trong", "cua", "cai", "nay", "kia", "no", "noi",
    "bang", "muc", "con", "so", "phan", "tram", "lan", "chut", "xiu", "nua",
    "vua", "nhat", "duoc",
})
_CONFLICTING_VERBS = frozenset({
    "tim", "kiem", "tra", "hoi", "ke", "doc", "viet", "gui", "soan",
    "dich", "giai", "thich", "tom", "nhac", "chay",
})
_UI_ACTION_VERBS = (
    "phong to", "thu nho", "thu gon", "lam mo", "lam nho", "tang", "giam",
    "dat", "dua", "bot mo", "reset", "mo rong",
)
_DEFERRED_NUM = r"(?:\d+(?:[.,]\d+)?|mot|hai|ba|bon|nam|sau|bay|tam|chin|muoi)"
_DEFERRED_UNIT = r"(?:giay|phut|gio|tieng|ngay)"
_DEFERRED_SCHEDULE_RE = re.compile(
    rf"\bsau\s+{_DEFERRED_NUM}\s*{_DEFERRED_UNIT}\b"
    rf"|\b{_DEFERRED_NUM}\s*(?:giay|phut|gio|tieng)\s+(?:nua|sau)\b"
    rf"|\b(?:doi|cho|trong)\s+{_DEFERRED_NUM}\s*(?:giay|phut|gio|tieng)\b"
    r"|\b(?:luc|vao luc|den|toi|hen)\s+\d{1,2}\s*(?:gio|g|h|:)\b"
    r"|\bhen\s+(?:gio|tu lam|lenh)\b"
)


def has_deferred_schedule(text):
    """True khi câu chứa mốc hẹn giờ / trì hoãn ('sau 5 giây', '5 phút nữa', 'lúc 8 giờ')."""
    t = _norm(text)
    if not t:
        return False
    return bool(_DEFERRED_SCHEDULE_RE.search(t))


def is_simple_fast_clause(text, matched_phrases=(), extra_tokens=(), max_leftover=3):
    """Kiểm tra câu/vế có thật sự là MỘT lệnh ngắn gọn thay vì câu phức/hỏi/phủ định."""
    raw = (text or "").strip()
    if not raw or raw.endswith("?") or any(q in raw for q in ('"', "“", "”")):
        return False
    if has_deferred_schedule(raw):
        return False
    if _NON_COMMAND_ACCENTED_RE.search(raw):
        return False
    t = _norm(raw)
    if not t or _NON_COMMAND_NORM_RE.search(t):
        return False

    matched_tokens = set(extra_tokens)
    for phrase in matched_phrases:
        matched_tokens.update(_norm(phrase).split())

    leftover = [
        tok for tok in t.split()
        if tok not in matched_tokens
        and tok not in _FILLER_TOKENS
        and not re.fullmatch(r"\d+(?:[.,]\d+)?", tok)
    ]
    if len(leftover) > max_leftover:
        return False
    if any(tok in _CONFLICTING_VERBS for tok in leftover):
        return False
    return True


def split_compound_clauses(text):
    """Tách câu ghép thành danh sách vế; câu đơn, có dấu ngoặc hoặc hẹn giờ giữ nguyên [text]."""
    raw = (text or "").strip()
    if not raw or any(q in raw for q in ('"', "“", "”")) or has_deferred_schedule(raw):
        return [raw] if raw else []
    parts = [p.strip() for p in _COMPOUND_SPLIT_RE.split(raw) if p and p.strip()]
    return parts if len(parts) >= 2 else [raw]


def has_ui_action_or_target(text):
    """Trong câu ghép, phân biệt lệnh UI thực sự ('phóng to bảng') với tính từ ('và to hơn')."""
    t = _norm(text)
    if not t:
        return False
    if explicit_ui_target(text) is not None:
        return True
    if any(v in t for v in _UI_ACTION_VERBS):
        return True
    return bool(re.search(_NUMBER + r"\s*(?:%|phan tram|lan)", _strip_accents(text.lower())))


def _number(raw):
    try:
        return float(raw.replace(",", "."))
    except (AttributeError, TypeError, ValueError):
        return None


def _mentions_hud(text, normalized):
    # Giữ chữ có dấu để phân biệt "bảng" (HUD) với "bằng" trong "phóng to bằng 120%".
    raw = (text or "").lower()
    return (re.search(r"(?<!\w)bảng(?!\w)", raw) is not None or
            any(marker in normalized for marker in _HUD_CONTEXT))


def explicit_ui_target(text):
    """Đích UI được người dùng gọi tên rõ ràng: ``hud`` / ``avatar`` / ``None``."""
    t = _norm(text)
    if not t:
        return None
    if _mentions_hud(text, t):
        return "hud"
    if any(marker in t for marker in _AVATAR_CONTEXT):
        return "avatar"
    return None


def match_hud_command(text, contextual_target=False):
    """Nhận lệnh scale HUD linh hoạt, trả payload UI hoặc ``None``.

    Ví dụ: ``HUD 137%`` đặt tuyệt đối; ``tăng panel thêm 12%`` cộng 0.12;
    ``HUD 1,25 lần`` đặt 1.25. Biên an toàn được áp ở tầng UI, không lượng tử hoá.
    """
    t = _norm(text)
    if not t or (not contextual_target and not _mentions_hud(text, t)):
        return None
    raw = _strip_accents((text or "").lower())

    if any(word in t for word in _HUD_RESET):
        matched = [w for w in _HUD_RESET if w in t]
        if is_simple_fast_clause(text, (*_HUD_CONTEXT, *matched)):
            return {"target": "hud", "scale": 1.0}
        return None

    percent = re.search(_NUMBER + r"\s*(?:%|phan tram)", raw)
    if percent:
        amount = _number(percent.group(1))
        if amount is None:
            return None
        delta = amount / 100.0
        for words, sign in ((("giam", "bot", "thu nho", "nho di"), -1.0),
                            (("tang", "phong to", "to them", "lon them"), 1.0)):
            hit = [w for w in words if w in t]
            if hit:
                if is_simple_fast_clause(text, (*_HUD_CONTEXT, *hit)):
                    return {"target": "hud", "scale_delta": sign * delta}
                return None
        if is_simple_fast_clause(text, _HUD_CONTEXT):
            return {"target": "hud", "scale": delta}
        return None

    multiple = re.search(_NUMBER + r"\s*lan", raw)
    if multiple:
        amount = _number(multiple.group(1))
        if amount is not None and is_simple_fast_clause(text, _HUD_CONTEXT):
            return {"target": "hud", "scale": amount}
        return None

    for words, delta in ((_HUD_SMALLER, -0.10), (_HUD_BIGGER, 0.10)):
        hit = [w for w in words if w in t]
        if hit:
            if is_simple_fast_clause(text, (*_HUD_CONTEXT, *hit)):
                return {"target": "hud", "scale_delta": delta}
            return None
    return None


# Lệnh chỉnh GIAO DIỆN avatar (đổi kích thước / độ mờ) — trả dict lệnh UI cho bus.
_UI_RULES = [
    (["nho hon", "nho lai", "thu nho", "be lai", "be hon", "nho di"],
     {"scale_delta": -0.15}),
    (["to hon", "lon hon", "phong to", "to len", "to ra"],
     {"scale_delta": 0.15}),
    (["mo hon", "mo di", "mo hon nua", "trong suot hon", "lam mo"],
     {"opacity_delta": -0.15}),
    (["ro hon", "dam hon", "bot mo", "ro rang hon", "net hon"],
     {"opacity_delta": 0.15}),
]


def match_avatar_command(text):
    """Trả dict lệnh giao diện (vd {'scale_delta': -0.15}) nếu khớp; ngược lại None."""
    m = _first_match(text, _UI_RULES)
    if not m:
        return None
    t = _norm(text)
    hit = [p for p in m[0] if p in t]
    if not is_simple_fast_clause(text, (*_AVATAR_CONTEXT, *hit)):
        return None
    return dict(m[1])


# Chuyển chế độ nghe: "làm việc" (tắt wake word, ra lệnh trực tiếp) vs "bình thường"
# (bật lại wake word). Cụm "bình thường"/"thoát"/"tắt" phải kiểm TRƯỚC vì chúng chứa
# luôn cụm "che do lam viec" -> nếu kiểm 'work' trước sẽ khớp nhầm thành bật.
_MODE_NORMAL_KWS = ["binh thuong", "thoat che do lam viec", "tat che do lam viec",
                    "tat lam viec", "ket thuc lam viec", "che do thuong",
                    "quay lai binh thuong", "khong lam viec nua", "thoi lam viec"]
_MODE_WORK_KWS = ["che do lam viec", "sang lam viec", "bat lam viec", "vao lam viec",
                  "bat dau lam viec", "che do cong viec", "sang cong viec"]


def match_mode_command(text):
    """Trả 'work' (vào chế độ làm việc) / 'normal' (về bình thường) / None."""
    t = _norm(text)
    if not t:
        return None
    if any(k in t for k in _MODE_NORMAL_KWS):
        return "normal"
    if any(k in t for k in _MODE_WORK_KWS):
        return "work"
    return None


# Xác nhận có/không cho hành động khó hoàn tác (vd đóng app). Dùng để CHỐT TRONG CODE
# việc thực thi — chỉ một câu "có" rõ ràng mới cho chạy. Cố ý BỎ QUA cụm mơ hồ (trả
# None -> coi như yêu cầu mới, huỷ chờ), thà bắt lặp lại còn hơn lỡ tay làm nhầm.
# Không nhận token "dung" (đúng/đừng/dừng bị bỏ dấu trùng nhau -> nhập nhằng).
_CONFIRM_YES_TOKENS = {"co", "u", "um", "uh", "ok", "oke", "okay", "duoc", "phai", "vang", "yes"}
_CONFIRM_YES_PHRASES = ("dong y", "dong di", "dong luon", "lam di", "lam luon", "cu lam",
                        "chinh xac", "xac nhan", "phai roi", "dung roi", "duoc roi",
                        "co chu", "tien hanh", "chac chan")
# LƯU Ý va chạm dấu: "thời" (thời tiết/thời gian) bỏ dấu = "thoi" trùng "thôi" -> câu
# hỏi thời tiết lúc đang chờ xác nhận sẽ bị coi là 'no'. Chấp nhận: huỷ là chiều AN TOÀN
# (chỉ mất công hỏi lại), còn nhận nhầm 'yes' mới nguy hiểm nên siết chặt phía 'yes'.
_CONFIRM_NO_TOKENS = {"khong", "thoi", "huy", "khoi"}
_CONFIRM_NO_PHRASES = ("khong can", "khong lam", "khong dong", "khong muon", "thoi khoi",
                       "bo di", "de sau", "dung lai", "khoan da")


# Chỉnh NÚM tính cách bằng lời (học tường minh). Mỗi lệnh nhích một núm ±0.15 (có biên,
# kẹp [0,1]). Đặt cụm đặc thù trước. 'say' = câu xác nhận thân thiện đọc lại.
_PERSONA_RULES = [
    (["vui tinh hon", "hai huoc hon", "hai hon", "dua nhieu hon", "vui hon chut", "vui ve hon"],
     {"trait": "humor", "delta": 0.15, "say": "Vâng, tôi sẽ giữ nét dí dỏm tinh tế hơn khi trao đổi ạ."}),
    (["bot dua", "nghiem tuc hon", "dung dan hon", "it dua di", "bot hai"],
     {"trait": "humor", "delta": -0.15, "say": "Rõ, tôi sẽ giữ thái độ nghiêm túc và chuẩn mực hơn ạ."}),
    (["than thien hon", "am ap hon", "gan gui hon", "diu dang hon", "tinh cam hon"],
     {"trait": "warmth", "delta": 0.15, "say": "Vâng, tôi sẽ điều chỉnh giọng điệu ân cần và gần gũi hơn ạ."}),
    (["lanh lung hon", "bot than", "xa cach hon", "lanh hon"],
     {"trait": "warmth", "delta": -0.15, "say": "Rõ, tôi sẽ giữ tác phong tiết chế và chừng mực hơn ạ."}),
    (["trang trong hon", "lich su hon", "trinh trong hon"],
     {"trait": "formality", "delta": 0.15, "say": "Vâng, tôi sẽ trình bày theo lối trang trọng hơn ạ."}),
    (["thoai mai hon", "suong sa hon", "bot trang trong", "tu nhien hon", "than mat hon"],
     {"trait": "formality", "delta": -0.15, "say": "Vâng, tôi sẽ điều chỉnh lời nói tự nhiên và cởi mở hơn ạ."}),
    (["nang dong hon", "soi noi hon", "hao hung hon", "nhiet hon"],
     {"trait": "energy", "delta": 0.15, "say": "Vâng, tôi sẽ phản hồi với nhịp điệu sôi nổi hơn ạ."}),
    (["tram hon", "binh tinh hon", "nhe nhang hon", "diu lai", "cham lai"],
     {"trait": "energy", "delta": -0.15, "say": "Rõ, tôi sẽ giữ nhịp nói điềm tĩnh và chậm rãi hơn ạ."}),
]
_PERSONA_RESET_KWS = ["reset tinh cach", "ve tinh cach mac dinh", "tinh cach mac dinh",
                      "tinh cach binh thuong", "khoi phuc tinh cach", "tinh cach ban dau"]


def match_persona_command(text):
    """Lệnh chỉnh tính cách trợ lý -> dict {trait,delta,say} | {reset,say} | None.

    Kiểm 'reset' TRƯỚC (cụm reset không chứa núm nào ở trên)."""
    t = _norm(text)
    if not t:
        return None
    if any(k in t for k in _PERSONA_RESET_KWS):
        hit = [k for k in _PERSONA_RESET_KWS if k in t]
        if is_simple_fast_clause(text, hit):
            return {"reset": True, "say": "Rõ, tôi đã khôi phục lại phong cách ban đầu ạ."}
        return None
    m = _first_match(text, _PERSONA_RULES)
    if not m:
        return None
    hit = [p for p in m[0] if p in t]
    if not is_simple_fast_clause(text, hit):
        return None
    return dict(m[1])


# Chạy routine bằng lời: "chạy routine X" -> trả tên X (đã chuẩn hoá). YÊU CẦU có từ
# "routine"/"quy trình" để KHÔNG cướp nhầm "chạy chrome". Tên khớp bỏ dấu ở RoutineStore.
_ROUTINE_RUN_KWS = ("chay routine", "khoi dong routine", "thuc hien routine",
                    "chay quy trinh", "khoi dong quy trinh", "thuc hien quy trinh")


def match_routine_command(text):
    """'chạy routine X' -> 'X' (chuẩn hoá bỏ dấu); None nếu không phải lệnh chạy routine."""
    t = _norm(text)
    if not t:
        return None
    for kw in _ROUTINE_RUN_KWS:
        if kw in t:
            name = t[t.find(kw) + len(kw):].strip()
            return name or None
    return None


def match_confirmation(text):
    """Phân loại câu trả lời xác nhận: 'yes' | 'no' | None (không rõ).

    An toàn là ưu tiên: 'no' kiểm TRƯỚC và THAM (huỷ hành động nguy hiểm); còn 'yes' bằng
    token trần ("có", "ừ", "ok") CHỈ tính khi câu NGẮN (<=3 từ) để câu dài mở đầu bằng
    "có..." (vd 'có xem giúp tôi...') không bị nhận nhầm là đồng ý. Cụm rõ nghĩa (đồng ý,
    làm đi, đúng rồi...) thì luôn tính. Không rõ -> None (coi như yêu cầu mới).
    """
    t = _norm(text)
    if not t:
        return None
    tokens = set(t.split())
    if tokens & _CONFIRM_NO_TOKENS or any(p in t for p in _CONFIRM_NO_PHRASES):
        return "no"
    if any(p in t for p in _CONFIRM_YES_PHRASES):
        return "yes"
    if len(tokens) <= 3 and tokens & _CONFIRM_YES_TOKENS:
        return "yes"
    return None
