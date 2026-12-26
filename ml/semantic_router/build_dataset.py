"""Build leak-free Vietnamese Tool-Routing & 200-Tool Scale datasets for Contrastive Bi-Encoder training.

Audit-hardened design (docs/semantic_indexed_tools_spec.md):
1. Single source of truth for group/tool passages via `catalog_schema.py`.
2. Every group has >= 15 diverse templates (including >= 4 implicit-intent templates) with
   max slot inflation <= 3.5x and every one of the 59 real tools appearing >= 5 times in train.
3. Strict zero-leakage guard (exact canonical_key disjointness AND token Jaccard < 0.55)
   between `train` and ALL 5 evaluation splits (`val`, `test_seen`, `test_unseen_features`,
   `evals_cases`, `test_scale_200`).
4. `test_unseen_features.jsonl` (60 samples: 20 iot, 20 camera, 20 activity) is 100%
   independent of `val`, `test_seen`, and `evals_cases`.
5. `pim` Gmail/Calendar queries have `positive_tools = []` (never mislabeled to contacts).
6. Near-miss `general` negatives (containing tool keywords but requiring no tool) make up
   >= 50% of `general` rows in `train`, `val`, and `test_seen`.
7. `test_scale_200.jsonl` covers 200/200 tools (59 real + 141 future).
8. `apply_asr_noise()` simulates realistic Whisper/STT noise (>= 70% retain diacritics).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog_schema import load_real_catalog, load_scale_200_catalog  # noqa: E402
from evals.cases import ALL_CASES  # noqa: E402

DATA_DIR = REPO_ROOT / "data" / "semantic_router"
DATA_DIR_V2 = REPO_ROOT / "data" / "semantic_router_v2"
UNSEEN_HOLDOUT_GROUPS: Tuple[str, ...] = ("iot", "camera", "activity")
LGO_FOLDS: Dict[str, Tuple[str, ...]] = {
    "fold1_iot_camera_activity": ("iot", "camera", "activity"),
    "fold2_weather_screen_profile": ("weather", "screen", "profile"),
    "fold3_schedule_task_pim": ("schedule", "task", "pim"),
    "fold4_browser_place_web": ("browser", "place", "web"),
}
JACCARD_THRESHOLD = 0.55


# --------------------------------------------------------------------------- #
# Normalization & Realistic Vietnamese STT/ASR Noise                          #
# --------------------------------------------------------------------------- #

def strip_accents(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")


def canonical_key(text: str) -> str:
    """Normalized key used for strict cross-split exact leakage checks."""
    low = strip_accents((text or "").lower())
    low = re.sub(r"[^a-z0-9\s]", " ", low)
    return re.sub(r"\s+", " ", low).strip()


def token_set(text: str) -> Set[str]:
    k = canonical_key(text)
    return set(k.split()) if k else set()


def jaccard_sim(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def has_vietnamese_diacritics(text: str) -> bool:
    return strip_accents(text).lower() != (text or "").lower()


_PHONETIC_REPLACEMENTS: Tuple[Tuple[str, str], ...] = (
    (r"\bChrome\b", "cờ rôm"),
    (r"\bYouTube\b", "iu túp"),
    (r"\bGmail\b", "gờ meo"),
    (r"\bVS Code\b", "vi ét cốt"),
    (r"\bSpotify\b", "sờ pót ti phai"),
    (r"\bFacebook\b", "phây búc"),
    (r"\bNotepad\b", "nốt pát"),
    (r"\bExcel\b", "ích xeo"),
    (r"\bPhotoshop\b", "phô tô sốp"),
    (r"\bDiscord\b", "đít cót"),
    (r"\bMQTT\b", "mờ quy tê tê"),
    (r"\bGitHub\b", "gít hắp"),
    (r"\bGoogle Calendar\b", "gu gồ lịch"),
    (r"\bWikipedia\b", "uy ki"),
    (r"\bWindows\b", "uyn đâu"),
)

_LOCAL_CONFUSIONS: Tuple[Tuple[str, str], ...] = (
    ("dời", "giời"),
    ("huỷ", "quỷ"),
    ("hủy", "quỷ"),
    ("bật", "bậc"),
    ("cuộn", "cuộc"),
    ("giúp", "dúp"),
    ("xem", "sem"),
    ("chỉnh", "trỉnh"),
    ("tắt", "tấc"),
    ("lịch", "lịt"),
    ("sáng", "xáng"),
    ("ngừng", "ngưng"),
    ("nhắc", "nhắt"),
    ("tìm", "tìn"),
    ("gửi", "gữi"),
    ("xoá", "xóa"),
)

_SPOKEN_NUMS: Dict[str, str] = {
    "15": "mười lăm",
    "20": "hai mươi",
    "24": "hai bốn",
    "25": "hai lăm",
    "26": "hai sáu",
    "27": "hai bảy",
    "28": "hai tám",
    "30": "ba mươi",
    "35": "ba lăm",
    "40": "bốn mươi",
    "45": "bốn lăm",
    "50": "năm mươi",
    "60": "sáu mươi",
    "70": "bảy mươi",
    "75": "bảy lăm",
    "80": "tám mươi",
    "90": "chín mươi",
    "100": "một trăm",
}

_VAD_FILLERS = ("ờ ờ ", "à ", "ừm ", "ơ ", "này ")
_TRAIN_PREFIXES = ("", "trợ lý ơi, ", "alice ơi ", "này ", "cho mình ", "giúp tôi ")
_TRAIN_SUFFIXES = ("", " giúp tôi", " nhé", " với", " đi", " giúp mình nha")
_AUG_STRIP_PREFIXES = (
    "trợ lý ơi,", "trợ lý ơi", "tro ly oi,", "tro ly oi",
    "alice ơi", "alice oi", "cho mình", "cho minh",
    "giúp tôi", "giup toi", "ờ ờ", "o o",
    "ừm", "um", "này", "nay", "à", "ờ", "ơ",
)
_AUG_STRIP_SUFFIXES = (
    "giúp mình nha", "giup minh nha", "giúp tôi", "giup toi",
    "nhé", "nhe", "nha", "với", "voi", "đi",
)


def _seeded_rng(seed: int, *parts: str) -> random.Random:
    """Deterministic per-item RNG via SHA-256 (never uses process-randomized Python hash())."""
    payload = "|".join([str(seed), *parts]).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def strip_aug_affixes(text: str) -> str:
    """Strip polite/wake prefix, VAD filler & suffix wrappers symmetrically so guard cannot be evaded."""
    t = re.sub(r"[,.?!:;…]+$", "", (text or "").strip().lower()).strip()
    changed = True
    while changed:
        changed = False
        for p in _AUG_STRIP_PREFIXES:
            if t.startswith(p + " ") or t.startswith(p + ","):
                t = t[len(p):].lstrip(" ,.?!:;…").strip()
                changed = True
                break
        for s in _AUG_STRIP_SUFFIXES:
            if t.endswith(" " + s):
                t = t[:-len(s)].rstrip(" ,.?!:;…").strip()
                changed = True
                break
    return t


def max_pair_jaccard(text_a: str, text_b: str) -> Tuple[float, float, float]:
    """Return (max_j, raw_j, stripped_j) between two utterances."""
    raw_j = jaccard_sim(token_set(text_a), token_set(text_b))
    str_j = jaccard_sim(token_set(strip_aug_affixes(text_a)), token_set(strip_aug_affixes(text_b)))
    return (max(raw_j, str_j), raw_j, str_j)


def _maybe_wrap_polite_affixes(base_text: str, rng: random.Random) -> str:
    """Wrap polite affixes with zero double-'giúp' or redundant wake/polite collisions."""
    if rng.random() >= 0.18:
        return base_text
    low = base_text.lower()
    has_help = any(w in low for w in ("giúp", "giùm", "hộ", "cho mình", "cho tôi"))
    has_wake = any(w in low for w in ("trợ lý", "alice"))
    has_end_particle = any(low.endswith(" " + w) for w in ("nhé", "nha", "đi", "với", "rồi", "không", "chưa", "vậy", "thế"))

    cand_prefs = [""]
    if not has_wake:
        cand_prefs.extend(["trợ lý ơi, ", "này "])
    if not has_help:
        cand_prefs.extend(["cho mình ", "giúp tôi "])
    pref = rng.choice(cand_prefs)

    pref_has_help = any(w in pref for w in ("giúp", "cho mình"))
    cand_sufs = [""]
    if not has_end_particle:
        cand_sufs.extend([" nhé", " với", " đi"])
        if not has_help and not pref_has_help:
            cand_sufs.extend([" giúp tôi", " giúp mình nha"])
    suf = rng.choice(cand_sufs)
    return f"{pref}{base_text}{suf}".strip()


def _asr_english_phonetic(text: str) -> str:
    out = text
    for pat, repl in _PHONETIC_REPLACEMENTS:
        out = re.sub(pat, repl, out, flags=re.IGNORECASE)
    return out


def _asr_local_homophone(text: str, rng: random.Random) -> str:
    tokens = text.split()
    changed = 0
    cand_indices = list(range(len(tokens)))
    rng.shuffle(cand_indices)
    for idx in cand_indices:
        low = tokens[idx].lower().strip(",.?!:;")
        for src, dst in _LOCAL_CONFUSIONS:
            if low == src:
                tokens[idx] = re.sub(re.escape(src), dst, tokens[idx], count=1, flags=re.IGNORECASE)
                changed += 1
                break
        if changed >= 2:
            break
    out = " ".join(tokens)
    if out == text and len(tokens) >= 4:
        # Drop punctuation + add filler if no confusion pair matched
        out = re.sub(r"[,\.\?!:;]", "", out).lower()
        out = rng.choice(_VAD_FILLERS) + out
    return out


def _asr_spoken_numbers_filler(text: str, rng: random.Random) -> str:
    out = text
    out = out.replace("%", " phần trăm")
    out = re.sub(r"\b(\d+)h(\d+)\b", r"\1 giờ \2", out)
    out = re.sub(r"\b(\d+)h\b", r"\1 giờ", out)
    for num, spoken in _SPOKEN_NUMS.items():
        out = re.sub(rf"\b{num}\b", spoken, out)
    out = re.sub(r"[,\.\?!:;]", "", out).lower()
    if rng.random() < 0.7 or out == text.lower():
        out = rng.choice(_VAD_FILLERS) + out
    return re.sub(r"\s+", " ", out).strip()


def apply_asr_noise(text: str, rng: random.Random) -> str:
    """Simulate realistic Vietnamese Whisper/STT noise (>= 70% keep diacritics)."""
    mode = rng.choices(
        ["english_phonetic", "local_homophone", "spoken_numbers", "no_accent"],
        weights=[0.30, 0.30, 0.20, 0.20],
        k=1,
    )[0]
    if mode == "english_phonetic":
        out = _asr_english_phonetic(text)
        if out != text:
            return out
        out = _asr_local_homophone(text, rng)
        if out != text:
            return out
    elif mode == "local_homophone":
        out = _asr_local_homophone(text, rng)
        if out != text:
            return out
    elif mode == "spoken_numbers":
        out = _asr_spoken_numbers_filler(text, rng)
        if out != text:
            return out
    return strip_accents(text).lower()


# --------------------------------------------------------------------------- #
# Hard-negative neighborhood map                                              #
# --------------------------------------------------------------------------- #

HARD_NEGATIVE_MAP_V1: Dict[str, List[str]] = {
    "system": ["iot", "browser", "screen", "camera", "activity"],
    "web": ["place", "browser", "pim", "weather"],
    "weather": ["place", "iot", "web"],
    "schedule": ["task", "pim", "iot"],
    "browser": ["web", "system", "screen"],
    "screen": ["system", "camera", "browser"],
    "profile": ["place", "task", "pim"],
    "task": ["schedule", "profile", "pim"],
    "pim": ["schedule", "task", "web", "profile"],
    "place": ["web", "weather", "profile"],
    "activity": ["system", "task", "profile"],
    "iot": ["system", "weather", "schedule"],
    "camera": ["screen", "system", "iot"],
}

HARD_NEGATIVE_MAP: Dict[str, List[str]] = {
    "system": ["iot", "browser", "screen", "camera", "activity"],
    "web": ["place", "browser", "pim", "weather"],
    "weather": ["place", "iot", "web"],
    "schedule": ["task", "pim", "iot"],
    "browser": ["web", "system", "screen"],
    "screen": ["system", "camera", "browser"],
    "profile": ["place", "task", "pim", "activity"],
    "task": ["schedule", "profile", "pim", "activity"],
    "pim": ["schedule", "task", "web", "profile"],
    "place": ["web", "weather", "profile"],
    "activity": ["system", "task", "profile"],
    "iot": ["system", "weather", "schedule", "camera"],
    "camera": ["screen", "system", "iot"],
}

_GROUP_DOMAIN_LEXICON: Dict[str, Tuple[str, ...]] = {
    "iot": (
        "mqtt", "may lanh", "dieu hoa", "inverter", "cam bien", "nha thong minh",
        "iot", "nhiet do phong", "do am trong phong", "am ke", "smart home",
        "get_room_environment", "control_room_ac", "configure_climate_automation",
    ),
    "camera": (
        "webcam", "camera", "ong kinh", "ghi hinh", "khuon mat", "thi giac",
        "cu chi", "quay hinh", "bieu cam", "turn_off_webcam",
    ),
    "activity": (
        "activity", "thoi luong", "thoi quen", "dot thoi gian", "screen time",
        "hieu suat tap trung", "thong ke dung app", "dung ung dung",
        "su dung ung dung", "lich su hoat dong", "activity_insights",
    ),
    "weather": (
        "thoi tiet", "du bao", "tia uv", "cuc tim", "giong bao", "suong mu",
        "ret dam", "ao mua", "get_weather",
    ),
    "screen": (
        "screenshot", "chup man hinh", "chup anh man hinh", "ocr", "cuon trang",
        "cuon man hinh", "lan chuot", "take_screenshot", "find_on_screen", "scroll_screen",
    ),
    "profile": (
        "ho so ca nhan", "ho so nguoi dung", "tri nho dai han", "ky uc dai han",
        "di ung", "remember_about_user", "forget_about_user", "manage_user_memory",
    ),
    "schedule": (
        "lich nhac", "nhac nho", "bao thuc", "hen gio", "doi lich",
        "schedule_reminder", "schedule_action", "list_reminders", "cancel_reminder", "smart_schedule",
    ),
    "task": (
        "to do", "dau viec", "viec can lam", "viec ton dong", "routine",
        "add_task", "list_tasks", "complete_task", "remove_task", "create_routine", "list_routines", "delete_routine",
    ),
    "pim": (
        "gmail", "go meo", "google calendar", "hop thu", "danh ba", "so lien he",
        "save_contact", "find_contact", "list_contacts", "remove_contact",
    ),
    "browser": (
        "tab chrome", "the tab", "trinh duyet chrome", "tua nhanh video", "tua lui",
        "browser_media_control", "browser_list_tabs", "browser_close_tab", "browser_open_or_reuse",
    ),
    "place": (
        "quan ca phe", "quan pho", "cay atm", "tram xang", "chi duong", "ban kinh",
        "find_nearby", "find_place", "research_places", "set_my_location", "open_place_result", "refine_places",
    ),
    "web": (
        "wikipedia", "uy ki", "youtube", "iu tup", "vnexpress", "ket qua tim kiem",
        "open_website", "web_search_list", "web_search", "read_search_result", "open_search_result", "web_fetch", "play_youtube", "wikipedia_lookup", "search_on_site",
    ),
    "system": (
        "am luong", "do sang man hinh", "tien trinh", "khoa man hinh", "tat nguon",
        "open_app", "close_app", "set_volume", "set_brightness", "system_info", "list_processes", "kill_process", "power", "keep_awake", "audio_device", "list_windows", "switch_window",
    ),
}


# --------------------------------------------------------------------------- #
# Curated TRAIN templates: >=15 per group, >=4 implicit intent, 59/59 tools >=5#
# --------------------------------------------------------------------------- #

_SLOTS: Dict[str, List[str]] = {
    "app": ["Chrome", "VS Code", "Word", "Excel", "Spotify", "Zalo", "Discord", "Telegram", "Calculator", "Photoshop", "Edge", "Obsidian"],
    "app_hang": ["Photoshop", "Premiere", "Edge", "Figma", "Android Studio", "Blender", "Unity"],
    "vol": ["20", "35", "50", "70", "80", "100"],
    "bright": ["30", "45", "60", "75", "90"],
    "site": ["VnExpress", "Tuổi Trẻ", "GitHub", "Stack Overflow", "Shopee", "Tinhte", "GenK", "Cafef", "Medium"],
    "topic": ["Python asyncio", "ONNX Runtime INT8", "giá xăng hôm nay", "lịch thi đấu bóng đá", "kiến trúc Transformer", "cách pha cà phê phin", "tin công nghệ AI mới nhất", "tỷ giá đô la Mỹ", "lập trình Rust"],
    "song": ["Chạy Ngay Đi", "Lạc Trôi", "See Tình", "Cắt Đôi Nỗi Sầu", "nhạc lofi học bài", "podcast kinh doanh", "nhạc không lời tập trung", "nhạc acoustic chill"],
    "wiki": ["Marie Curie", "Alan Turing", "Vịnh Hạ Long", "Nguyễn Trãi", "đế chế La Mã", "vật lý lượng tử", "Nguyễn Du"],
    "city": ["Hà Nội", "Sài Gòn", "Hải Phòng", "Huế", "Cần Thơ", "Đà Lạt", "Nha Trang", "Vũng Tàu", "Bình Dương"],
    "time_expr": ["7 giờ sáng mai", "9h30 tối nay", "14h chiều thứ Năm", "20 phút nữa", "8 giờ sáng thứ Hai", "16h30 hôm nay", "19h tối mai"],
    "remind_act": ["uống thuốc", "gọi điện cho mẹ", "nộp báo cáo tuần", "ra khỏi nhà kẻo trễ", "kiểm tra nồi cơm", "đóng tiền điện", "gửi slide cho nhóm", "tưới cây ban công"],
    "auto_act": ["mở nhạc thư giãn", "tắt máy tính", "mở trang lịch làm việc", "giảm độ sáng xuống 40", "bật chế độ không ngủ"],
    "task_item": ["đặt vé máy bay", "dọn bàn làm việc", "ôn bài tiếng Anh", "trả sách thư viện", "mua sạc laptop", "cập nhật CV xin việc", "đi cắt tóc", "mua bóng đèn mới"],
    "routine_name": ["đi làm", "buổi tối", "tập trung code", "nghỉ trưa", "học bài", "cuối tuần"],
    "person": ["Minh", "Hùng", "Lan", "Tuấn", "sếp Nam", "chị Hương", "thầy Khoa", "bạn Thảo", "anh Dũng"],
    "email_topic": ["xin nghỉ phép ngày mai", "gửi báo cáo tiến độ dự án", "xác nhận lịch họp tuần tới", "hỏi tài liệu môn học", "cảm ơn buổi phỏng vấn"],
    "place_type": ["quán phở", "cây ATM", "tiệm bánh mì", "trạm xăng", "nhà hàng chay", "siêu thị tiện lợi", "bệnh viện", "phòng gym", "quán bún bò"],
    "place_named": ["Bệnh viện Bạch Mai", "Chợ Bến Thành", "Đại học Bách Khoa", "Aeon Mall Long Biên", "Vincom Đồng Khởi", "Hồ Gươm", "Nhà thờ Đức Bà"],
    "place_vibe": ["quán cà phê yên tĩnh có ổ cắm làm việc", "quán ăn lãng mạn sân thượng thoáng mát", "quán trà sữa decor tối giản chụp ảnh đẹp", "nhà hàng gia đình không gian rộng nhiều cây", "quán bún chả ngon giá sinh viên"],
    "area": ["Quận 1", "Thủ Đức", "Đống Đa", "Ba Đình", "Quận 7", "Bình Thạnh", "Hoàn Kiếm", "Tây Hồ"],
    "fact": ["tôi thích uống cà phê đen không đường", "mình làm kỹ sư phần mềm", "nhà tôi có nuôi một con mèo mướp", "tôi đang học tiếng Nhật N3", "mình quê ở Nam Định", "hãy gọi tôi là Huy", "mình ăn chay vào ngày rằm"],
    "temp": ["24", "25", "26", "27", "28"],
    "duration_m": ["30 phút", "45 phút", "2 tiếng", "3 giờ"],
    "tab_kw": ["YouTube", "Gmail", "Shopee", "GitHub", "ChatGPT", "Notion", "Lazada", "Coursera"],
    "ocr_word": ["Xác nhận", "Tải xuống", "Cài đặt", "Thanh toán", "Tiếp tục", "Lỗi kết nối", "Đăng nhập", "Lưu thay đổi"],
    "room": ["phòng ngủ", "phòng làm việc", "phòng khách", "phòng học"],
    "days_span": ["hôm nay", "hôm qua", "3 ngày qua", "7 ngày gần nhất", "tuần này", "tháng này", "14 ngày qua"],
    "app_cat": ["làm việc", "lập trình", "giải trí", "trình duyệt", "học tập"],
    "cam_context": ["trợ lý", "Alice", "nhận diện khuôn mặt", "nhận diện cử chỉ", "laptop", "theo dõi biểu cảm"],
    "scroll_dir": ["xuống dưới", "lên trên", "xuống cuối trang", "lên đầu trang", "xuống thêm một đoạn"],
    "seek_sec": ["10 giây", "15 giây", "30 giây", "1 phút"],
    "audio_out": ["tai nghe bluetooth", "loa ngoài", "tai nghe có dây", "loa màn hình"],
    "power_mode": ["ngủ sleep", "khởi động lại", "tắt nguồn", "khoá màn hình"],
    "rank_idx": ["đầu tiên", "thứ 2", "thứ 3", "cuối cùng"],
    "url_sample": ["https://example.org/tin-tuc", "https://docs.python.org/3/", "https://vnexpress.net/ai-moi", "https://viblo.asia/p/rag"],
    "engine": ["Bing", "DuckDuckGo", "Google"],
    "phone_num": ["0912345678", "0987654321", "0905112233", "0938998877"],
    "win_scope": ["trên màn hình chính", "đang thu nhỏ dưới taskbar", "đang mở nền", "trên desktop"],
    "proc_metric": ["CPU", "RAM", "ổ đĩa", "bộ nhớ"],
    "task_scope": ["chưa hoàn thành", "trong hôm nay", "của tuần này", "cần làm gấp"],
    "contact_group": ["công ty", "gia đình", "khách hàng", "bạn bè"],
    "sys_res": ["RAM", "CPU", "ổ đĩa C", "pin laptop"],
    "refine_cond": ["bình dân hơn", "mở muộn sau 22h", "gần trong 1 cây số", "có chỗ đỗ xe máy"],
}


TRAIN_TEMPLATES: Dict[str, List[Tuple[str, List[str], List[str]]]] = {
    "system": [
        ("mở phần mềm {app}", ["open_app"], ["web", "browser"]),
        ("khởi chạy ứng dụng {app} trên máy", ["open_app"], ["browser", "activity"]),
        ("tắt ứng dụng {app} đang mở đi", ["close_app"], ["camera", "browser"]),
        ("đóng hẳn cửa sổ phần mềm {app} lại", ["close_app"], ["browser", "iot"]),
        ("xem máy đang mở những cửa sổ phần mềm nào {win_scope}", ["list_windows"], ["browser", "screen"]),
        ("liệt kê danh sách tất cả cửa sổ ứng dụng {win_scope}", ["list_windows"], ["browser", "activity"]),
        ("đưa cửa sổ {app} lên màn hình trước", ["switch_window"], ["browser", "screen"]),
        ("chuyển qua cửa sổ {app} đang chạy", ["switch_window"], ["browser"]),
        ("nhảy sang cửa sổ {app} đang bật ẩn giùm tôi", ["switch_window"], ["browser", "screen"]),
        ("chỉnh âm lượng hệ thống về mức {vol}%", ["set_volume"], ["browser", "iot"]),
        ("tăng tiếng loa máy tính lên {vol}", ["set_volume"], ["browser"]),
        ("ồn quá cho nhỏ tiếng loa lại bớt đi", ["set_volume"], ["browser", "iot"]),  # implicit
        ("đặt độ sáng màn hình laptop là {bright}%", ["set_brightness"], ["iot", "screen"]),
        ("màn hình chói mắt quá giảm tối bớt xuống {bright}", ["set_brightness"], ["screen", "iot"]),  # implicit
        ("kiểm tra thông số {sys_res} hiện tại của máy", ["system_info"], ["activity", "iot"]),
        ("xem dung lượng và tình trạng {sys_res} lúc này còn bao nhiêu", ["system_info"], ["iot", "activity"]),
        ("máy chạy rì rì nặng nề quá xem tiến trình nào đang ngốn {proc_metric}", ["list_processes"], ["activity"]),  # implicit
        ("liệt kê các tiến trình đang chiếm nhiều {proc_metric} nhất", ["list_processes"], ["activity"]),
        ("{app_hang} bị đơ rồi buộc dừng tiến trình đó ngay", ["kill_process"], ["browser", "camera"]),
        ("giết tiến trình {app_hang} bị treo không phản hồi", ["kill_process"], ["browser", "camera"]),
        ("đặt máy tính sang chế độ {power_mode}", ["power"], ["iot", "schedule"]),
        ("thực hiện thao tác nguồn {power_mode} cho máy tính sau 2 phút", ["power"], ["schedule", "iot"]),
        ("giữ màn hình máy tính luôn thức đừng để tự ngủ khi đang tải {app}", ["keep_awake"], ["screen", "iot"]),
        ("đừng cho laptop tự tắt màn hình hay sleep lúc tôi chạy tác vụ", ["keep_awake"], ["screen", "schedule"]),  # implicit
        ("đổi đầu ra âm thanh sang {audio_out}", ["audio_device"], ["browser", "iot"]),
        ("chuyển ngõ phát tiếng của máy tính qua {audio_out}", ["audio_device"], ["browser", "iot"]),
    ],
    "web": [
        ("vào trang web {site}", ["open_website"], ["browser", "system"]),
        ("mở địa chỉ trang chủ {site}", ["open_website"], ["browser", "place"]),
        ("tìm kiếm trên mạng về {topic}", ["web_search_list"], ["place", "profile"]),
        ("lên Google tra danh sách kết quả về {topic}", ["web_search_list"], ["place", "weather"]),
        ("truy vấn công cụ tìm kiếm {engine} với từ khoá {topic}", ["web_search"], ["place", "browser"]),
        ("tìm nhanh trên {engine} thông tin mới về {topic}", ["web_search"], ["place", "general"]),
        ("hỏi mạng xem {topic} hiện tại ra sao rồi giải thích", ["web_search_list", "read_search_result"], ["general", "place"]),
        ("tôi chưa biết gì về {topic}, lên mạng tìm hiểu giúp tôi", ["web_search_list", "read_search_result"], ["general"]),  # implicit
        ("đọc và tóm tắt nội dung bài viết tại địa chỉ {url_sample}", ["web_fetch"], ["browser", "screen"]),
        ("lấy toàn bộ văn bản từ trang {url_sample} để tôi nắm ý chính", ["web_fetch"], ["browser", "general"]),
        ("mở phát bài {song} trên YouTube", ["play_youtube"], ["browser"]),
        ("tôi muốn nghe bài {song} mới trên YouTube", ["play_youtube"], ["browser", "system"]),  # implicit
        ("tra cứu bài viết Wikipedia về {wiki}", ["wikipedia_lookup"], ["general", "place"]),
        ("trên bách khoa Wikipedia ghi gì về {wiki}", ["wikipedia_lookup"], ["general"]),
        ("tìm các bài thảo luận về {topic} trên trang {site}", ["search_on_site"], ["browser"]),
        ("lọc kết quả về {topic} chỉ nằm trong trang {site}", ["search_on_site"], ["browser", "place"]),
        ("đọc chi tiết kết quả tìm kiếm {rank_idx} cho tôi nghe", ["read_search_result"], ["place", "browser"]),
        ("mở thẳng đường link kết quả web {rank_idx} vừa liệt kê", ["open_search_result"], ["place", "browser"]),
        ("truy cập trang web của kết quả {rank_idx} trong danh sách tìm kiếm", ["open_search_result"], ["place", "browser"]),
    ],
    "weather": [
        ("dự báo thời tiết {city} ngày mai ra sao", ["get_weather"], ["place", "iot"]),
        ("ngoài trời ở {city} bây giờ bao nhiêu độ", ["get_weather"], ["iot", "place"]),
        ("chiều nay ở {city} có khả năng đổ mưa không", ["get_weather"], ["place", "web"]),
        ("xem chỉ số tia cực tím và độ ẩm không khí ở {city} hôm nay", ["get_weather"], ["iot"]),
        ("cuối tuần này trời {city} nắng hay lạnh để mặc áo khoác", ["get_weather"], ["place", "schedule"]),
        ("trời sắp có giông bão ở {city} không", ["get_weather"], ["web", "place"]),
        ("ra đường ở {city} lúc này có cần đem theo áo mưa không", ["get_weather"], ["place", "general"]),  # implicit
        ("hôm nay đi dạo ngoài trời ở {city} có bị nắng gắt không", ["get_weather"], ["place", "iot"]),  # implicit
        ("bên ngoài cửa sổ {city} gió và mây thế nào rồi", ["get_weather"], ["iot"]),  # implicit
        ("cập nhật nhiệt độ ngoài trời tại {city} giúp tôi", ["get_weather"], ["iot"]),
        ("sáng sớm mai ở {city} có sương mù hay rét đậm không", ["get_weather"], ["place"]),
        ("kiểm tra xác suất mưa tối nay ở {city}", ["get_weather"], ["place", "schedule"]),
        ("chỉ số chất lượng nắng và UV ở {city} đang ở mức nào", ["get_weather"], ["iot"]),
        ("tối nay đi chơi ở {city} có sợ dính mưa dông bất chợt không", ["get_weather"], ["place"]),  # implicit
        ("độ ẩm ngoài đường ở {city} hôm nay cao hay khô ráo", ["get_weather"], ["iot"]),
    ],
    "schedule": [
        ("đặt lịch nhắc {remind_act} vào lúc {time_expr}", ["schedule_reminder"], ["task", "pim"]),
        ("tới {time_expr} nhớ báo tôi {remind_act}", ["schedule_reminder"], ["task", "pim"]),
        ("sợ quên quá, đến {time_expr} gọi tôi dậy để {remind_act}", ["schedule_reminder"], ["task", "general"]),  # implicit
        ("hẹn giờ {time_expr} tự động {auto_act}", ["schedule_action"], ["system", "iot", "task"]),
        ("đến {time_expr} máy tự {auto_act} nhé", ["schedule_action"], ["system", "task"]),
        ("tôi đang có những nhắc nhở nào đã hẹn sẵn cho {time_expr}", ["list_reminders"], ["task", "pim"]),
        ("kiểm tra danh sách báo thức và lịch nhắc nội bộ của trợ lý", ["list_reminders"], ["pim", "task"]),
        ("từ giờ tới tối có cái hẹn nào sắp tới giờ không", ["list_reminders"], ["pim", "task"]),  # implicit
        ("huỷ bỏ lời nhắc {remind_act} lúc {time_expr}", ["cancel_reminder"], ["task", "pim"]),
        ("thôi không cần báo việc {remind_act} lúc {time_expr} nữa", ["cancel_reminder"], ["task"]),  # implicit
        ("xoá lịch hẹn tự động lúc {time_expr}", ["cancel_reminder"], ["task"]),
        ("tìm giúp tôi khung giờ trống vào {time_expr} để xếp lịch họp", ["smart_schedule"], ["pim", "task"]),
        ("dời buổi {remind_act} sang {time_expr}", ["smart_schedule"], ["pim", "task"]),
        ("hoãn nhắc nhở {remind_act} thêm một chút nữa sang {time_expr}", ["smart_schedule"], ["task"]),
        ("sắp xếp lại lịch {remind_act} tránh bị đè giờ với {time_expr}", ["smart_schedule"], ["pim"]),  # implicit
    ],
    "browser": [
        ("tạm dừng đoạn video đang phát trong Chrome", ["browser_media_control"], ["web", "system"]),
        ("cho video đang chạy trên trình duyệt phát tiếp đi", ["browser_media_control"], ["web"]),
        ("tua nhanh video trên tab Chrome thêm {seek_sec}", ["browser_media_control"], ["web"]),
        ("tua lùi bài giảng đang phát trên Chrome lại {seek_sec}", ["browser_media_control"], ["web"]),
        ("đoạn vừa rồi nói nhanh quá lùi video trên tab lại {seek_sec} giúp tôi", ["browser_media_control"], ["web"]),  # implicit
        ("phát lại từ đầu bài nhạc đang mở trên Chrome", ["browser_media_control"], ["web"]),
        ("giảm tiếng riêng của video trên tab Chrome xuống {vol}%", ["browser_media_control"], ["system", "web"]),
        ("chuyển qua bài kế tiếp đang phát trong Chrome", ["browser_media_control"], ["web"]),
        ("quay lại video trước đó trên tab Chrome", ["browser_media_control"], ["web"]),
        ("im tiếng video đang chạy trong trình duyệt giùm tôi", ["browser_media_control"], ["system", "web"]),  # implicit
        ("Chrome hiện đang mở những thẻ tab nào vậy", ["browser_list_tabs"], ["system", "web"]),
        ("liệt kê toàn bộ các tab trình duyệt Chrome đang chạy", ["browser_list_tabs"], ["system"]),
        ("nãy giờ tôi bật bao nhiêu thẻ trang trên Chrome rồi kiểm tra xem", ["browser_list_tabs"], ["system", "activity"]),  # implicit
        ("đóng bớt tab {tab_kw} trong trình duyệt Chrome", ["browser_close_tab"], ["system", "web"]),
        ("tắt tất cả thẻ liên quan tới {tab_kw} trên Chrome", ["browser_close_tab"], ["system", "web"]),
        ("dẹp hộ cái thẻ {tab_kw} đang mở trên trình duyệt cho gọn", ["browser_close_tab"], ["system"]),  # implicit
        ("chuyển sang tab {tab_kw} nếu Chrome đã mở sẵn, chưa thì mở mới", ["browser_open_or_reuse"], ["web", "system"]),
        ("dùng lại tab {tab_kw} đang có trong Chrome thay vì mở thêm tab", ["browser_open_or_reuse"], ["web", "system"]),
    ],
    "screen": [
        ("chụp ảnh toàn bộ màn hình hiện tại lưu lại", ["take_screenshot"], ["camera", "system"]),
        ("lưu một tấm screenshot cửa sổ {app} đang hiển thị trên màn hình", ["take_screenshot"], ["camera", "system"]),
        ("chụp nhanh ảnh màn hình máy tính để tôi gửi báo cáo", ["take_screenshot"], ["camera", "pim"]),
        ("lưu lại ngay khung hình lỗi đang hiện trước mặt tôi", ["take_screenshot"], ["camera", "system"]),  # implicit
        ("quét xem trên màn hình có hiển thị nút {ocr_word} không", ["find_on_screen"], ["browser", "system"]),
        ("đọc chữ OCR trên màn hình tìm giúp tôi mục {ocr_word}", ["find_on_screen"], ["web", "system"]),
        ("kiểm tra vị trí dòng chữ {ocr_word} trên màn hình lúc này", ["find_on_screen"], ["system", "browser"]),
        ("nút {ocr_word} nằm ở góc nào trước mắt tôi vậy chỉ giùm", ["find_on_screen"], ["browser", "system"]),  # implicit
        ("kéo cuộn trang màn hình {scroll_dir}", ["scroll_screen"], ["browser", "system"]),
        ("lăn chuột cuộn màn hình {scroll_dir} giúp tôi", ["scroll_screen"], ["browser", "system"]),
        ("di chuyển khung nhìn màn hình {scroll_dir} để đọc tiếp", ["scroll_screen"], ["browser"]),
        ("tay đang bận gõ rồi trượt trang đang xem {scroll_dir} hộ tôi", ["scroll_screen"], ["browser"]),  # implicit
        ("đọc xem phần chữ {ocr_word} có xuất hiện trên cửa sổ hiện tại không", ["find_on_screen"], ["browser"]),
        ("kéo màn hình {scroll_dir} xem hết nội dung bài viết", ["scroll_screen"], ["web", "browser"]),
        ("bấm chụp bức ảnh giao diện màn hình {app} làm bằng chứng", ["take_screenshot"], ["camera", "system"]),
    ],
    "profile": [
        ("nhớ kỹ thông tin cá nhân này: {fact}", ["remember_about_user"], ["task", "place"]),
        ("ghi nhớ lâu dài giúp tôi là {fact}", ["remember_about_user"], ["task", "schedule"]),
        ("lưu vào hồ sơ cá nhân của tôi thông tin {fact}", ["remember_about_user"], ["pim", "task"]),
        ("lần sau cứ nhớ là {fact} để khỏi hỏi lại tôi nhé", ["remember_about_user"], ["general", "task"]),  # implicit
        ("quên đi chi tiết rằng {fact}", ["forget_about_user"], ["task", "pim"]),
        ("đừng nhớ thông tin cá nhân về {fact} nữa", ["forget_about_user"], ["task"]),
        ("xoá khỏi hồ sơ người dùng chi tiết {fact}", ["forget_about_user"], ["task", "pim"]),
        ("thông tin về {fact} cũ rồi bỏ khỏi trí nhớ trợ lý đi", ["forget_about_user"], ["task"]),  # implicit
        ("bạn đang lưu những thông tin cá nhân gì về tôi, xuất ra file xem", ["manage_user_memory"], ["activity", "pim"]),
        ("sao lưu toàn bộ hồ sơ trí nhớ người dùng của tôi ra tệp", ["manage_user_memory"], ["activity", "system"]),
        ("dọn sạch toàn bộ trí nhớ cá nhân bạn đã lưu về tôi", ["manage_user_memory"], ["task", "activity"]),
        ("tôi muốn kiểm tra xem bạn biết những gì về sở thích cá nhân của tôi", ["manage_user_memory"], ["general", "activity"]),  # implicit
        ("xem danh sách ký ức dài hạn đã lưu cho tài khoản của tôi", ["manage_user_memory"], ["activity"]),
        ("cập nhật lại thông tin cá nhân mới cho tôi: {fact}", ["remember_about_user"], ["place", "pim"]),
        ("xoá hết mọi dữ liệu cá nhân về tôi trong bộ nhớ trợ lý", ["manage_user_memory"], ["system", "task"]),
    ],
    "task": [
        ("thêm đầu việc {task_item} vào danh sách cần làm", ["add_task"], ["schedule", "profile"]),
        ("ghi vào to-do list việc {task_item}", ["add_task"], ["schedule", "pim"]),
        ("sợ trôi việc mất, note tạm đầu việc {task_item} lại hộ tôi", ["add_task"], ["schedule", "profile"]),  # implicit
        ("hôm nay tôi còn bao nhiêu đầu việc {task_scope} chưa xong", ["list_tasks"], ["schedule", "pim"]),
        ("mở danh sách việc cần làm {task_scope} của tôi xem", ["list_tasks"], ["schedule"]),
        ("liệt kê các việc tồn đọng {task_scope} trong bảng to-do", ["list_tasks"], ["schedule", "activity"]),  # implicit
        ("đánh dấu hoàn thành công việc {task_item} rồi nhé", ["complete_task"], ["schedule"]),
        ("việc {task_item} mình đã làm xong rồi gạch đi", ["complete_task"], ["schedule"]),
        ("tôi vừa giải quyết dứt điểm chuyện {task_item} rồi", ["complete_task"], ["schedule"]),  # implicit
        ("bỏ đầu việc {task_item} ra khỏi danh sách việc", ["remove_task"], ["schedule"]),
        ("không làm việc {task_item} nữa xoá khỏi bảng to-do đi", ["remove_task"], ["schedule"]),
        ("tạo một routine tên là {routine_name} gồm mở {app} và kiểm tra thời tiết", ["create_routine"], ["schedule", "system"]),
        ("thiết lập chuỗi tự động nhiều bước mang tên {routine_name}", ["create_routine"], ["schedule"]),
        ("xem hiện tại tôi đã cài những quy trình routine nào", ["list_routines"], ["schedule", "system"]),
        ("liệt kê toàn bộ các kịch bản routine {routine_name} hiện có", ["list_routines"], ["schedule"]),
        ("cho tôi xem lại các bước trong danh sách routine đã tạo", ["list_routines"], ["schedule"]),  # implicit
        ("xoá quy trình routine {routine_name} không dùng nữa", ["delete_routine"], ["schedule"]),
        ("gỡ bỏ routine {routine_name} khỏi hệ thống", ["delete_routine"], ["schedule"]),
    ],
    "pim": [
        # Gmail & Google Calendar queries -> positive_tools=[] (group-level only; NEVER map to contacts!)
        ("kiểm tra hộp thư Gmail xem có email nào chưa đọc từ {person} không", [], ["web", "schedule"]),
        ("soạn giúp tôi một bức email gửi {person} về việc {email_topic}", [], ["task", "web"]),
        ("đọc các thư mới nhất trong Gmail gửi tới hôm nay", [], ["web", "schedule"]),
        ("có ai mới gửi mail cho tôi trên Gmail không kiểm tra giúp", [], ["web", "schedule"]),  # implicit
        ("xem lịch Google Calendar tuần này có cuộc họp nào với {person} không", [], ["schedule", "task"]),
        ("kiểm tra các sự kiện đã lên lịch trên Google Calendar ngày mai", [], ["schedule"]),
        ("sáng mai trên lịch Google của tôi có trống giờ để gặp {person} không", [], ["schedule"]),  # implicit
        # Contact CRUD queries -> real contact tools
        ("lưu thông tin liên hệ của {person} số {phone_num} vào danh bạ", ["save_contact"], ["profile", "task"]),
        ("thêm số điện thoại {phone_num} của {person} vào danh bạ cá nhân", ["save_contact"], ["profile"]),
        ("nhớ giúp tôi số điện thoại mới của {person} là {phone_num} trong sổ liên hệ", ["save_contact"], ["profile"]),  # implicit
        ("tra cứu địa chỉ email hoặc số điện thoại của {person} trong danh bạ", ["find_contact"], ["profile", "web"]),
        ("tôi quên mất số liên lạc của {person} rồi, tìm lại trong danh bạ hộ", ["find_contact"], ["profile"]),  # implicit
        ("mở danh sách toàn bộ liên hệ nhóm {contact_group} trong danh bạ của tôi", ["list_contacts"], ["profile", "task"]),
        ("xem trong sổ danh bạ hiện đang lưu những ai ở nhóm {contact_group}", ["list_contacts"], ["profile"]),
        ("xoá liên hệ {person} khỏi danh bạ", ["remove_contact"], ["profile", "task"]),
        ("gỡ thông tin liên lạc của {person} không lưu trong danh bạ nữa", ["remove_contact"], ["profile"]),
    ],
    "place": [
        ("gần chỗ tôi có {place_type} nào đang mở cửa không", ["find_nearby"], ["web", "weather"]),
        ("tìm giúp {place_type} gần đây nhất để ghé qua", ["find_nearby"], ["web"]),
        ("đói bụng quá quanh bán kính gần đây có {place_type} nào ăn được không", ["find_nearby"], ["web", "general"]),  # implicit
        ("địa chỉ chính xác của {place_named} nằm ở đường nào", ["find_place"], ["web", "profile"]),
        ("chỉ đường tới {place_named} khu vực {area}", ["find_place"], ["web"]),
        ("tìm {place_vibe} ở khu {area}", ["research_places"], ["web", "weather"]),
        ("gợi ý giúp {place_vibe} được đánh giá cao", ["research_places"], ["web"]),
        ("muốn kiếm góc ngồi chạy deadline yên tĩnh có wifi ở {area}", ["research_places"], ["web"]),  # implicit
        ("cập nhật vị trí hiện tại của tôi đang ở {area}", ["set_my_location"], ["profile", "weather"]),
        ("đặt khu vực mặc định để tìm quán quanh đây là {area}", ["set_my_location"], ["profile"]),
        ("mở bản đồ dẫn tới địa điểm {rank_idx} trong danh sách vừa gợi ý", ["open_place_result"], ["web", "browser"]),
        ("chọn địa điểm {rank_idx} và bật đường đi trên bản đồ cho tôi", ["open_place_result"], ["web", "browser"]),
        ("lấy cho tôi chỗ {rank_idx} trong mấy quán vừa tìm được", ["open_place_result"], ["web"]),  # implicit
        ("lọc lại danh sách quán vừa rồi chỗ nào {refine_cond}", ["refine_places"], ["web"]),
        ("thu hẹp danh sách chỗ vừa tìm sang tiêu chí {refine_cond}", ["refine_places"], ["web"]),
        ("mấy chỗ này chưa ưng lắm, chọn lại quán nào {refine_cond} đi", ["refine_places"], ["web"]),  # implicit
    ],
    "activity": [
        ("cho xem báo cáo thời gian sử dụng các ứng dụng {days_span}", ["activity_insights"], ["system", "profile"]),
        ("trong {days_span} tôi đã dùng {app} hết bao nhiêu tiếng", ["activity_insights"], ["system"]),
        ("thống kê top ứng dụng tôi mở nhiều nhất trong {days_span}", ["activity_insights"], ["system", "task"]),
        ("phân tích thói quen làm việc và thời lượng dùng app nhóm {app_cat}", ["activity_insights"], ["profile", "system"]),
        ("xem lịch sử hoạt động sử dụng máy tính trong {days_span}", ["activity_insights"], ["system", "profile"]),
        ("xuất thống kê hoạt động dùng ứng dụng theo nhóm {app_cat}", ["activity_insights"], ["system", "task"]),
        ("loại trừ ứng dụng {app} khỏi báo cáo thống kê sử dụng máy", ["activity_insights"], ["system", "profile"]),
        ("phân loại phần mềm {app} vào nhóm {app_cat} trong activity insights", ["activity_insights"], ["system", "task"]),
        ("xoá lịch sử thống kê activity dùng ứng dụng cũ của {days_span}", ["activity_insights"], ["profile", "system"]),
        ("dạo này tôi hay đốt thời gian vào ứng dụng nào nhiều nhất {days_span}", ["activity_insights"], ["system", "profile"]),  # implicit
        ("kiểm tra hiệu suất tập trung và số giờ ngồi trước {app} trong {days_span}", ["activity_insights"], ["system", "task"]),  # implicit
        ("so sánh thời lượng dùng app {app_cat} và giải trí trong {days_span}", ["activity_insights"], ["system"]),
        ("tôi muốn biết tổng thời gian mở máy làm việc của mình {days_span}", ["activity_insights"], ["system"]),  # implicit
        ("đưa phần mềm {app} ra khỏi danh sách đo đếm hằng ngày", ["activity_insights"], ["system"]),  # implicit
        ("đặt lại dữ liệu phân loại ứng dụng về mặc định ban đầu", ["activity_insights"], ["system", "profile"]),
    ],
    "iot": [
        ("nhiệt độ và độ ẩm trong {room} lúc này là bao nhiêu", ["get_room_environment"], ["weather", "system"]),
        ("cảm biến trong {room} đang báo bao nhiêu độ C", ["get_room_environment"], ["weather"]),
        ("xem không khí trong {room} có bị ẩm thấp hay nóng quá không", ["get_room_environment"], ["weather"]),  # implicit
        ("bật điều hoà {room} đặt {temp} độ", ["control_room_ac"], ["system", "weather"]),
        ("tắt máy lạnh trong {room} giúp tôi", ["control_room_ac"], ["system", "camera"]),
        ("chỉnh máy lạnh {room} xuống {temp} độ và hẹn tắt sau {duration_m}", ["control_room_ac"], ["schedule", "system"]),
        ("trong {room} ngột ngạt nóng bức quá làm mát xuống {temp} độ đi", ["control_room_ac"], ["weather", "system"]),  # implicit
        ("lạnh cóng cả {room} rồi tắt bớt hơi lạnh đi", ["control_room_ac"], ["weather", "system"]),  # implicit
        ("tạo luật tự động khi {room} nóng hơn 31 độ thì bật điều hoà {temp} độ", ["configure_climate_automation"], ["schedule", "weather"]),
        ("cài kịch bản MQTT nếu độ ẩm {room} thấp hoặc trời nóng tự điều chỉnh máy lạnh", ["configure_climate_automation"], ["schedule", "system"]),
        ("kiểm tra trạng thái thiết bị nhà thông minh máy lạnh ở {room}", ["get_room_environment"], ["system", "camera"]),
        ("hẹn điều hoà {room} chạy trong {duration_m} rồi tự ngắt", ["control_room_ac"], ["schedule", "system"]),
        ("thiết lập quy tắc tự cân bằng nhiệt độ {room} giữ ổn định quanh {temp} độ", ["configure_climate_automation"], ["schedule"]),
        ("bên trong {room} bây giờ cảm biến đo được bao nhiêu phần trăm độ ẩm", ["get_room_environment"], ["weather"]),
        ("tự động ngắt máy lạnh {room} mỗi khi nhiệt độ xuống dưới 23 độ", ["configure_climate_automation"], ["schedule", "weather"]),  # implicit
    ],
    "camera": [
        ("ngắt kết nối webcam {cam_context} ngay lập tức", ["turn_off_webcam"], ["screen", "system", "iot"]),
        ("tắt camera {cam_context} giúp tôi đi", ["turn_off_webcam"], ["screen", "system"]),
        ("ngừng bật webcam {cam_context} không dùng nữa", ["turn_off_webcam"], ["screen", "iot"]),
        ("tôi cần riêng tư, tắt webcam {cam_context} lại ngay", ["turn_off_webcam"], ["screen", "profile"]),
        ("đóng camera {cam_context} ngừng quay khuôn mặt giúp tôi", ["turn_off_webcam"], ["system", "screen"]),
        ("tắt chế độ theo dõi qua webcam {cam_context}", ["turn_off_webcam"], ["screen", "iot"]),
        ("tạm dừng luồng hình ảnh từ webcam {cam_context}", ["turn_off_webcam"], ["browser", "screen"]),
        ("ngừng kích hoạt camera {cam_context} trên máy", ["turn_off_webcam"], ["system", "screen"]),
        ("đừng nhìn tôi nữa đóng ống kính {cam_context} lại ngay", ["turn_off_webcam"], ["screen", "general"]),  # implicit
        ("tôi sắp thay đồ ngưng ghi hình {cam_context} ngay lập tức", ["turn_off_webcam"], ["screen", "profile"]),  # implicit
        ("tắt mắt camera theo dõi hiện diện của {cam_context}", ["turn_off_webcam"], ["screen", "iot"]),
        ("ngưng nhận diện hình ảnh từ {cam_context} để tiết kiệm pin", ["turn_off_webcam"], ["system", "screen"]),
        ("cắt nguồn thu hình của {cam_context} đi đừng để đèn xanh sáng nữa", ["turn_off_webcam"], ["iot", "screen"]),  # implicit
        ("vô hiệu hoá cảm biến thị giác {cam_context} trong phiên này", ["turn_off_webcam"], ["system", "screen"]),
        ("khoá quyền quay hình của {cam_context} cho đến khi tôi bật lại", ["turn_off_webcam"], ["system", "profile"]),
    ],
}

# Multi-intent TRAIN: (query, positive_groups, positive_tools, hard_negative_groups)
MULTI_INTENT_TRAIN: List[Tuple[str, List[str], List[str], List[str]]] = [
    ("mở Chrome lên rồi kiểm tra xem hôm nay trời Hà Nội có mưa không", ["system", "weather"], ["open_app", "get_weather"], ["web", "browser"]),
    ("tăng âm lượng máy lên 60 rồi phát bài Lạc Trôi trên YouTube", ["system", "web"], ["set_volume", "play_youtube"], ["browser"]),
    ("tạm dừng nhạc trên Chrome rồi đặt nhắc nhở gọi cho mẹ lúc 8 giờ tối", ["browser", "schedule"], ["browser_media_control", "schedule_reminder"], ["web", "task"]),
    ("kiểm tra Gmail có thư mới không rồi thêm việc trả lời khách vào danh sách", ["pim", "task"], ["add_task"], ["schedule"]),
    ("chụp ảnh màn hình rồi tìm địa chỉ email của anh Minh trong danh bạ", ["screen", "pim"], ["take_screenshot", "find_contact"], ["system"]),
    ("tìm quán cà phê yên tĩnh quanh Quận 1 và xem ngoài trời có nắng gắt không", ["place", "weather"], ["research_places", "get_weather"], ["web"]),
    ("giảm độ sáng màn hình xuống 40 và bật máy lạnh phòng ngủ lên 25 độ", ["system", "iot"], ["set_brightness", "control_room_ac"], ["weather"]),
    ("đóng tab YouTube trên Chrome xong mở ứng dụng VS Code giúp tôi", ["browser", "system"], ["browser_close_tab", "open_app"], ["web"]),
    ("nhớ giúp tôi là tôi chuyển sang ở Thủ Đức và tìm siêu thị gần đó", ["profile", "place"], ["remember_about_user", "find_nearby"], ["web"]),
    ("xem danh sách việc cần làm hôm nay với các lịch nhắc đã đặt", ["task", "schedule"], ["list_tasks", "list_reminders"], ["pim"]),
    ("tắt webcam của Alice rồi khoá màn hình máy tính lại", ["camera", "system"], ["turn_off_webcam", "power"], ["screen"]),
    ("xem hôm nay tôi dùng ứng dụng nào nhiều nhất và kiểm tra RAM máy tính", ["activity", "system"], ["activity_insights", "system_info"], ["profile"]),
    ("mở trang VnExpress đọc tin rồi cuộn màn hình xuống giúp mình", ["web", "screen"], ["open_website", "scroll_screen"], ["browser"]),
    ("xem nhiệt độ trong phòng và nhiệt độ ngoài trời Sài Gòn chênh nhau mấy độ", ["iot", "weather"], ["get_room_environment", "get_weather"], ["system"]),
    ("tìm email của Lan trong danh bạ và tạo nhắc nhở gửi hợp đồng lúc 3 giờ chiều", ["pim", "schedule"], ["find_contact", "schedule_reminder"], ["task"]),
    ("gạch bỏ việc mua sách khỏi danh sách rồi kiểm tra lịch Google hôm nay", ["task", "pim"], ["complete_task"], ["schedule"]),
    ("mở ứng dụng Spotify trên máy rồi đặt nhắc nhở nghỉ giải lao lúc 10 giờ tối", ["system", "schedule"], ["open_app", "schedule_reminder"], ["browser", "task"]),
    ("đóng ứng dụng Discord và tắt máy lạnh trong phòng sau 30 phút", ["system", "iot"], ["close_app", "control_room_ac"], ["schedule"]),
    ("tra cứu Alan Turing trên Wikipedia rồi lưu ghi nhớ tôi thích lịch sử máy tính", ["web", "profile"], ["wikipedia_lookup", "remember_about_user"], ["task"]),
    ("liệt kê các tab Chrome đang mở và xem tiến trình nào đang ngốn RAM", ["browser", "system"], ["browser_list_tabs", "list_processes"], ["activity"]),
]

# Plain chitchat/conceptual general TRAIN utterances
GENERAL_TRAIN: List[str] = [
    "xin chào bạn hôm nay thế nào",
    "kể cho tôi nghe một câu chuyện cười ngắn đi",
    "giải thích giúp tôi khái niệm đệ quy trong lập trình là gì",
    "viết giúp tôi một đoạn thơ bốn câu về mùa thu Hà Nội",
    "theo bạn học Python hay JavaScript dễ bắt đầu hơn",
    "tôi hơi mệt mỏi vì làm việc cả ngày hôm nay",
    "bạn có thể đóng vai nhà tuyển dụng hỏi tôi câu phỏng vấn không",
    "sự khác biệt giữa học máy có giám sát và không giám sát là gì",
    "cảm ơn sự hỗ trợ nhiệt tình của bạn nhé",
    "chúc bạn ngủ ngon hẹn gặp lại ngày mai",
    "hôm nay tôi vừa hoàn thành dự án nên vui lắm",
    "tư vấn giúp tôi cách quản lý thời gian hiệu quả khi tự học",
    "giải phương trình bậc hai x bình trừ 5x cộng 6 bằng 0",
    "làm sao để hết căng thẳng trước khi thuyết trình trước đám đông",
    "bạn là ai và bạn có thể giúp tôi những chuyện gì",
    "tóm tắt 3 nguyên tắc quan trọng của thiết kế phần mềm sạch",
    "tôi đang phân vân giữa hai lựa chọn nghề nghiệp, bạn nghĩ sao",
    "cho tôi một câu châm ngôn tạo động lực buổi sáng",
    "tạm biệt nhé, lát nữa mình nói chuyện tiếp",
    "vì sao bầu trời ban ngày có màu xanh lam",
    "kể ngắn gọn ý nghĩa của định luật bảo toàn năng lượng",
    "viết hộ tôi lời chúc sinh nhật thân mật gửi cho bạn thân",
    "so sánh ưu nhược điểm giữa làm việc từ xa và lên văn phòng",
    "tôi nên chuẩn bị những gì cho buổi phỏng vấn kỹ sư AI thực tập",
    "ừ cảm ơn nha, vậy là ổn rồi",
    "ổn rồi đó, không cần làm thêm gì nữa đâu",
    "nghe có vẻ hợp lý đấy bạn ạ",
    "bạn nói chuyện dễ thương ghê",
    "cho mình xin thực đơn bữa tối đơn giản dễ nấu tại nhà",
]

# Near-miss general TRAIN utterances: contain domain trigger keywords but NO tool call
GENERAL_NEAR_MISS_TRAIN: List[Tuple[str, List[str]]] = [
    ("vì sao trời mưa thường làm người ta thấy buồn man mác nhỉ", ["weather"]),
    ("trên mạng người ta hay tranh luận về trí tuệ nhân tạo quá bạn thấy sao", ["web"]),
    ("cơ chế hoạt động của trình duyệt Chrome tốn RAM vì sao vậy", ["browser", "system"]),
    ("nghe nói uống cà phê nhiều quá dễ mất ngủ có đúng không", ["place"]),
    ("máy lạnh công nghệ inverter tiết kiệm điện hơn loại thường nhờ đâu", ["iot"]),
    ("lịch sử phát triển của mạng xã hội YouTube bắt đầu từ năm nào", ["web"]),
    ("làm thế nào để vệ sinh ống kính webcam laptop cho hết mờ nhỉ", ["camera"]),
    ("nên chọn màn hình có độ sáng bao nhiêu nit để đọc văn bản ngoài trời", ["system", "weather"]),
    ("tại sao pin điện thoại dùng lâu hay bị chai phồng thế", ["system"]),
    ("cách viết một bức email xin việc chuyên nghiệp bằng tiếng Việt gồm những phần nào", ["pim"]),
    ("người hướng nội hay thích ngồi quán cà phê làm việc vì lý do tâm lý gì", ["place"]),
    ("quy tắc 2 phút trong quản lý danh sách việc cần làm nghĩa là sao", ["task"]),
    ("theo bạn có nên ghi lịch hẹn công việc chung với việc cá nhân không", ["schedule", "pim"]),
    ("cấu tạo cảm biến nhiệt độ phòng hoạt động theo nguyên lý vật lý nào", ["iot"]),
    ("kể tên vài tác hại khi nghe tai nghe ở mức âm lượng quá lớn kéo dài", ["system"]),
    ("tại sao nhiều người thích xem phim trên trình duyệt hơn là tải về máy", ["browser"]),
    ("khái niệm quyền riêng tư dữ liệu cá nhân trong thời đại số là gì", ["profile", "camera"]),
    ("làm sao tập thói quen đi ngủ đúng giờ để sáng hôm sau tỉnh táo", ["schedule"]),
    ("khi chụp màn hình bài giảng trực tuyến thì có vi phạm bản quyền không", ["screen"]),
    ("phân biệt giữa trí nhớ ngắn hạn và trí nhớ dài hạn của não người", ["profile"]),
    ("những món ăn nào hợp với ngày trời se lạnh có gió mùa về", ["weather"]),
    ("vì sao công nghệ OCR nhận diện chữ viết tay lại khó hơn chữ in", ["screen"]),
    ("lợi ích của việc theo dõi thói quen và thời gian làm việc mỗi tuần là gì", ["activity"]),
    ("câu thành ngữ chọn bạn mà chơi chọn quán mà ngồi có ý nghĩa gì", ["place"]),
    ("khi nào thì nên tắt hẳn máy tính thay vì chỉ để chế độ ngủ sleep", ["system"]),
    ("tại sao giao thức MQTT lại phổ biến trong các hệ thống nhà thông minh", ["iot"]),
    ("bộ nhớ RAM khác gì với dung lượng ổ cứng SSD trong máy tính", ["system"]),
    ("nếu lỡ gửi nhầm email cho đồng nghiệp thì nên xử lý khéo léo ra sao", ["pim"]),
    ("cách giữ bình tĩnh khi gặp lỗi phần mềm ngay trước giờ thuyết trình", ["system"]),
    ("âm thanh vòm và loa stereo khác nhau ở điểm nào về trải nghiệm nghe", ["system"]),
    ("trên Wikipedia quy trình kiểm duyệt bài viết cộng đồng diễn ra như thế nào", ["web"]),
    ("tại sao thời tiết giao mùa hay khiến cơ thể mệt mỏi uể oải", ["weather"]),
    ("nên sắp xếp các tab trình duyệt theo nhóm chủ đề như nào cho đỡ rối mắt", ["browser"]),
    ("những sai lầm phổ biến khi đặt mục tiêu và lập danh sách công việc hằng ngày", ["task"]),
    ("độ ẩm không khí bao nhiêu phần trăm thì dễ gây khô da và viêm mũi", ["iot", "weather"]),
    ("tác động của ánh sáng xanh màn hình tới giấc ngủ ban đêm là gì", ["system", "screen"]),
    ("lịch sử hình thành món phở truyền thống của Việt Nam bắt nguồn từ đâu", ["place"]),
    ("hệ thống danh bạ điện thoại ngày xưa lưu trữ số như thế nào trước khi có smartphone", ["pim"]),
    ("làm sao để phân biệt tin tức thật và tin giả khi đọc báo mạng", ["web"]),
    ("vì sao một số phần mềm hay bị treo không phản hồi khi thiếu bộ nhớ ảo", ["system"]),
    ("cảm xúc hoài niệm khi nghe lại một bài hát cũ gọi là gì trong tâm lý học", ["web", "browser"]),
    ("sự khác nhau giữa nhắc nhở mang tính thói quen và kỷ luật tự giác", ["schedule", "task"]),
    ("tại sao camera an ninh thường dùng đèn hồng ngoại vào ban đêm", ["camera"]),
    ("cách chọn quán ăn sạch sẽ an toàn khi đi du lịch ở thành phố lạ", ["place"]),
    ("những thói quen sử dụng máy tính nào dễ làm giảm tuổi thọ màn hình laptop", ["activity", "system"]),
]


# --------------------------------------------------------------------------- #
# DISJOINT VAL (>=150 rows) — completely separate templates from TRAIN & TEST #
# --------------------------------------------------------------------------- #

VAL_SAMPLES: List[Dict[str, Any]] = [
    # system (10)
    {"query": "khởi động giúp mình phần mềm Paint", "positive_groups": ["system"], "positive_tools": ["open_app"], "category": "single"},
    {"query": "đóng cửa sổ chương trình Telegram đang chạy ngầm", "positive_groups": ["system"], "positive_tools": ["close_app"], "category": "single"},
    {"query": "vặn loa máy tính nhỏ xuống còn 25 phần trăm", "positive_groups": ["system"], "positive_tools": ["set_volume"], "category": "single"},
    {"query": "cho màn hình tối bớt đi nhìn đỡ mỏi mắt", "positive_groups": ["system"], "positive_tools": ["set_brightness"], "category": "single"},
    {"query": "kiểm tra ổ cứng còn trống bao nhiêu gigabyte", "positive_groups": ["system"], "positive_tools": ["system_info"], "category": "single"},
    {"query": "ngắt ngay tiến trình trình duyệt bị đứng hình", "positive_groups": ["system"], "positive_tools": ["kill_process"], "category": "hard_neg"},
    {"query": "đưa cửa sổ Photoshop lên phía trước màn hình", "positive_groups": ["system"], "positive_tools": ["switch_window"], "category": "single"},
    {"query": "xem tất cả các cửa sổ phần mềm hiện đang hiện diện", "positive_groups": ["system"], "positive_tools": ["list_windows"], "category": "single"},
    {"query": "chuyển đường tiếng ra loa Bluetooth rời đi", "positive_groups": ["system"], "positive_tools": ["audio_device"], "category": "hard_neg"},
    {"query": "giữ máy tỉnh táo không khoá màn hình khi đang xuất video", "positive_groups": ["system"], "positive_tools": ["keep_awake"], "category": "single"},
    # web (9)
    {"query": "truy cập trang chủ báo Dân Trí giúp mình", "positive_groups": ["web"], "positive_tools": ["open_website"], "category": "single"},
    {"query": "tra mạng xem lịch nghỉ lễ năm nay như thế nào", "positive_groups": ["web"], "positive_tools": ["web_search_list"], "category": "single"},
    {"query": "mở MV âm nhạc mới nhất của Sơn Tùng trên YouTube", "positive_groups": ["web"], "positive_tools": ["play_youtube"], "category": "hard_neg"},
    {"query": "tìm hiểu thông tin về chuỗi rạp phim CGV Việt Nam", "positive_groups": ["web"], "positive_tools": ["web_search_list"], "category": "hard_neg"},
    {"query": "tìm bài viết kỹ thuật về Docker trên trang Medium", "positive_groups": ["web"], "positive_tools": ["search_on_site"], "category": "single"},
    {"query": "đọc trang web https://fastapi.tiangolo.com/ và tóm ý chính", "positive_groups": ["web"], "positive_tools": ["web_fetch"], "category": "single"},
    {"query": "tra bách khoa Wikipedia mục tiểu sử Ngô Bảo Châu", "positive_groups": ["web"], "positive_tools": ["wikipedia_lookup"], "category": "single"},
    {"query": "xem nội dung bài viết ở kết quả tìm kiếm thứ 2", "positive_groups": ["web"], "positive_tools": ["read_search_result"], "category": "hard_neg"},
    {"query": "chạy tìm kiếm Bing cho từ khoá vector database", "positive_groups": ["web"], "positive_tools": ["web_search"], "category": "single"},
    {"query": "mở thẳng trang kết quả thứ tư trong danh sách vừa tìm", "positive_groups": ["web"], "positive_tools": ["open_search_result"], "category": "single"},
    # weather (8)
    {"query": "bầu trời ở Phú Quốc chiều mai có mưa rào không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "ngoài đường bây giờ nắng nóng tới mức nào rồi", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "hard_neg"},
    {"query": "kiểm tra dự báo thời tiết tuần này ở Quy Nhơn", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "sáng mai đi làm ở Biên Hoà trời có lạnh không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "chỉ số UV ngoài trời trưa nay có hại da không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "hôm nay ra khỏi nhà ở Tam Kỳ có sợ ướt mưa không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "đêm nay ở Phan Thiết nhiệt độ hạ xuống khoảng bao nhiêu", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "thời tiết buổi chiều cuối tuần này ở Vĩnh Long thế nào", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    # schedule (9)
    {"query": "đúng 6 giờ chiều nay báo tôi đi đón em", "positive_groups": ["schedule"], "positive_tools": ["schedule_reminder"], "category": "hard_neg"},
    {"query": "hẹn 23h tự động đưa máy về trạng thái nghỉ", "positive_groups": ["schedule"], "positive_tools": ["schedule_action"], "category": "hard_neg"},
    {"query": "tối nay có lịch hẹn nào sắp reo báo không", "positive_groups": ["schedule"], "positive_tools": ["list_reminders"], "category": "single"},
    {"query": "kiếm giúp tôi khung giờ rảnh chiều thứ Tư để họp nhóm", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "single"},
    {"query": "huỷ nhắc nhở đi khám mắt lúc 9 giờ sáng mai", "positive_groups": ["schedule"], "positive_tools": ["cancel_reminder"], "category": "single"},
    {"query": "đặt báo trước 15 phút để chuẩn bị thuyết trình", "positive_groups": ["schedule"], "positive_tools": ["schedule_reminder"], "category": "single"},
    {"query": "tới 21h30 tự mở ứng dụng đọc sách giùm tôi", "positive_groups": ["schedule"], "positive_tools": ["schedule_action"], "category": "hard_neg"},
    {"query": "chuyển giờ hẹn gặp bác sĩ sang chiều thứ Hai", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "single"},
    {"query": "liệt kê các báo thức nhắc việc đang chờ chạy", "positive_groups": ["schedule"], "positive_tools": ["list_reminders"], "category": "single"},
    # browser (8)
    {"query": "dừng tạm bộ phim đang chạy trên Chrome giùm với", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "hard_neg"},
    {"query": "xem trình duyệt Chrome hiện bật bao nhiêu thẻ", "positive_groups": ["browser"], "positive_tools": ["browser_list_tabs"], "category": "single"},
    {"query": "đóng giùm thẻ Lazada đang mở trong Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_close_tab"], "category": "single"},
    {"query": "tua qua đoạn quảng cáo trên video Chrome 20 giây", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "single"},
    {"query": "mở lại thẻ Coursera nếu Chrome đã bật sẵn từ trước", "positive_groups": ["browser"], "positive_tools": ["browser_open_or_reuse"], "category": "hard_neg"},
    {"query": "chỉnh tiếng của clip trên tab trình duyệt nhỏ bớt đi", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "hard_neg"},
    {"query": "nhảy sang bài nhạc tiếp theo đang phát trong Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "single"},
    {"query": "phát tiếp bài giảng bị dừng trên cửa sổ Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "single"},
    # screen (8)
    {"query": "chụp nhanh tấm hình màn hình máy tính bây giờ", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "hard_neg"},
    {"query": "kiểm tra trên màn hình có dòng chữ Xác nhận đơn hàng không", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    {"query": "lăn màn hình xuống đoạn phía dưới", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "single"},
    {"query": "chụp lại giao diện đang hiện trên desktop giúp mình", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "hard_neg"},
    {"query": "tìm vị trí nút Lưu bài trên màn hình giúp tôi", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    {"query": "cuộn trang đang đọc lên trên một khúc", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "single"},
    {"query": "đọc chữ trên màn hình xem thông báo lỗi ghi gì", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    {"query": "kéo khung hình xuống cuối trang web", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "hard_neg"},
    # profile (8)
    {"query": "từ nay cứ gọi mình là Khoa nhé nhớ lấy", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    {"query": "bỏ ghi nhớ chuyện tôi thích ăn đồ cay đi", "positive_groups": ["profile"], "positive_tools": ["forget_about_user"], "category": "single"},
    {"query": "tải xuất hồ sơ những gì trợ lý đã ghi nhớ về tôi", "positive_groups": ["profile"], "positive_tools": ["manage_user_memory"], "category": "single"},
    {"query": "lưu giúp tôi thông tin tôi đang nuôi hai con chó corgi", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    {"query": "quên thông tin cũ về công ty trước đây của tôi đi", "positive_groups": ["profile"], "positive_tools": ["forget_about_user"], "category": "single"},
    {"query": "xóa toàn bộ hồ sơ trí nhớ về tôi từ trước đến nay", "positive_groups": ["profile"], "positive_tools": ["manage_user_memory"], "category": "single"},
    {"query": "ghi nhận giúp mình rằng mình thích đọc sách trinh thám", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    {"query": "bạn đang giữ những dữ kiện cá nhân nào về tôi vậy", "positive_groups": ["profile"], "positive_tools": ["manage_user_memory"], "category": "single"},
    # task (9)
    {"query": "bổ sung việc sửa xe máy vào danh mục việc phải làm", "positive_groups": ["task"], "positive_tools": ["add_task"], "category": "hard_neg"},
    {"query": "xem còn tồn đọng công việc nào chưa tick xong không", "positive_groups": ["task"], "positive_tools": ["list_tasks"], "category": "single"},
    {"query": "tích hoàn thành đầu việc dọn phòng ngủ rồi", "positive_groups": ["task"], "positive_tools": ["complete_task"], "category": "single"},
    {"query": "lập một kịch bản routine cuối ngày gồm tắt đèn và xem lịch mai", "positive_groups": ["task"], "positive_tools": ["create_routine"], "category": "single"},
    {"query": "gỡ bỏ đầu việc mua bàn phím khỏi danh sách", "positive_groups": ["task"], "positive_tools": ["remove_task"], "category": "single"},
    {"query": "hiển thị tất cả các routine hiện có trong hệ thống", "positive_groups": ["task"], "positive_tools": ["list_routines"], "category": "single"},
    {"query": "xoá bỏ routine tập thể dục sáng không chạy nữa", "positive_groups": ["task"], "positive_tools": ["delete_routine"], "category": "single"},
    {"query": "thêm mục gửi bưu kiện vào bảng to-do", "positive_groups": ["task"], "positive_tools": ["add_task"], "category": "single"},
    {"query": "hoàn tất công việc đóng tiền mạng tháng này", "positive_groups": ["task"], "positive_tools": ["complete_task"], "category": "single"},
    # pim (8) — Gmail/Calendar have positive_tools=[]
    {"query": "hộp thư Gmail sáng nay có mail mới từ phòng nhân sự không", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    {"query": "xem Google Calendar sáng mai tôi có sự kiện nào", "positive_groups": ["pim"], "positive_tools": [], "category": "hard_neg"},
    {"query": "lưu giúp số điện thoại mới của anh Đức là 0911223344 vào sổ liên hệ", "positive_groups": ["pim"], "positive_tools": ["save_contact"], "category": "single"},
    {"query": "viết nháp email gửi khách hàng thông báo dời lịch giao hàng", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    {"query": "tra tìm số điện thoại của chị Trang trong danh bạ", "positive_groups": ["pim"], "positive_tools": ["find_contact"], "category": "single"},
    {"query": "xem danh sách mọi liên hệ đang có trong danh bạ", "positive_groups": ["pim"], "positive_tools": ["list_contacts"], "category": "single"},
    {"query": "xoá thông tin liên hệ của anh Bảo khỏi danh bạ", "positive_groups": ["pim"], "positive_tools": ["remove_contact"], "category": "single"},
    {"query": "kiểm tra hộp thư đến Gmail xem có thư xác nhận đơn hàng không", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    # place (9)
    {"query": "quanh khu này có tiệm sửa xe nào còn mở không", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "single"},
    {"query": "bảo tàng Chứng tích Chiến tranh nằm ở địa chỉ nào", "positive_groups": ["place"], "positive_tools": ["find_place"], "category": "hard_neg"},
    {"query": "gợi ý mấy quán ăn tối ấm cúng ít ồn để tiếp bạn", "positive_groups": ["place"], "positive_tools": ["research_places"], "category": "single"},
    {"query": "lọc lại trong các chỗ vừa tìm nơi nào mở khuya tới nửa đêm", "positive_groups": ["place"], "positive_tools": ["refine_places"], "category": "single"},
    {"query": "mở dẫn đường tới quán thứ nhất trong kết quả gợi ý", "positive_groups": ["place"], "positive_tools": ["open_place_result"], "category": "single"},
    {"query": "đặt vị trí mặc định của tôi ở khu vực quận Phú Nhuận", "positive_groups": ["place"], "positive_tools": ["set_my_location"], "category": "single"},
    {"query": "gần đây có cửa hàng tiện lợi nào đi bộ tới được không", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "single"},
    {"query": "tìm quán cà phê rooftop có nhiều cây xanh để chụp hình", "positive_groups": ["place"], "positive_tools": ["research_places"], "category": "single"},
    {"query": "thu hẹp danh sách chỗ ở lại dưới 2 cây số thôi", "positive_groups": ["place"], "positive_tools": ["refine_places"], "category": "single"},
    {"query": "kiểm tra trên lịch Google Calendar tuần sau có buổi đào tạo nào không", "positive_groups": ["pim"], "positive_tools": [], "category": "hard_neg"},
    {"query": "đặt máy tính khởi động lại ngay giúp mình nhé", "positive_groups": ["system"], "positive_tools": ["power"], "category": "single"},
    {"query": "liệt kê lại toàn bộ thẻ đang mở trên Chrome giúp tôi", "positive_groups": ["browser"], "positive_tools": ["browser_list_tabs"], "category": "single"},
    # activity (4) — kept small in val and excluded automatically in unseen_holdout calibration
    {"query": "báo cáo xem tuần vừa rồi tôi dành nhiều giờ nhất cho phần mềm nào", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "xem tổng thời gian sử dụng máy tính trong 5 ngày gần đây", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "thống kê số tiếng mở trình duyệt và app văn phòng hôm qua", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "loại app nghe nhạc khỏi thống kê sử dụng hằng ngày", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    # iot (4)
    {"query": "phòng làm việc bây giờ đang bao nhiêu độ và độ ẩm ra sao", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "hard_neg"},
    {"query": "mở điều hoà trong phòng lên 26 độ giúp tôi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    {"query": "thiết lập tự động hễ phòng nóng quá 30 độ thì chạy máy lạnh", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "single"},
    {"query": "tắt điều hoà phòng khách giùm tôi nha", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    # camera (4)
    {"query": "tắt hẳn camera nhận diện của trợ lý giúp tôi", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "ngưng sử dụng webcam ngay bây giờ", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "ngắt luồng quay webcam trên máy tính đi", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "tắt ống kính camera nhận diện cử chỉ lại", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    # multi-intent (10)
    {"query": "bật ứng dụng Zalo rồi xem hộp thư Gmail có mail nào mới không", "positive_groups": ["system", "pim"], "positive_tools": ["open_app"], "category": "multi_intent"},
    {"query": "tạm ngừng clip trên Chrome và tìm quán bún bò gần đây", "positive_groups": ["browser", "place"], "positive_tools": ["browser_media_control", "find_nearby"], "category": "multi_intent"},
    {"query": "thêm việc đi siêu thị vào danh sách và nhắc tôi lúc 17h30", "positive_groups": ["task", "schedule"], "positive_tools": ["add_task", "schedule_reminder"], "category": "multi_intent"},
    {"query": "xem thời tiết Đà Lạt ngày mai đồng thời bật máy lạnh phòng ngủ 25 độ", "positive_groups": ["weather", "iot"], "positive_tools": ["get_weather", "control_room_ac"], "category": "multi_intent"},
    {"query": "chụp màn hình lại rồi kiểm tra Gmail có thư mới của khách hàng không", "positive_groups": ["screen", "pim"], "positive_tools": ["take_screenshot"], "category": "multi_intent"},
    {"query": "tắt độ sáng xuống 35 và mở trang tin tức Tuổi Trẻ", "positive_groups": ["system", "web"], "positive_tools": ["set_brightness", "open_website"], "category": "multi_intent"},
    {"query": "nhớ giúp tôi là tôi chuyển tới Bình Thạnh rồi tìm hiệu thuốc quanh đây", "positive_groups": ["profile", "place"], "positive_tools": ["remember_about_user", "find_nearby"], "category": "multi_intent"},
    {"query": "kiểm tra các tab Chrome đang bật và xem máy còn bao nhiêu phần trăm pin", "positive_groups": ["browser", "system"], "positive_tools": ["browser_list_tabs", "system_info"], "category": "multi_intent"},
    {"query": "đóng app Discord và dời nhắc nhở họp nhóm sang 4 giờ chiều", "positive_groups": ["system", "schedule"], "positive_tools": ["close_app", "smart_schedule"], "category": "multi_intent"},
    {"query": "cuộn màn hình xuống rồi đọc nội dung kết quả tìm kiếm số 1", "positive_groups": ["screen", "web"], "positive_tools": ["scroll_screen", "read_search_result"], "category": "multi_intent"},
    # realistic ASR-noisy in val (12 — majority keep diacritics like Whisper)
    {"query": "bật phần mềm cờ rôm lên giúp mình nha", "positive_groups": ["system"], "positive_tools": ["open_app"], "category": "asr_noisy"},
    {"query": "kiểm tra gờ meo có thư mới từ khách hàng chưa", "positive_groups": ["pim"], "positive_tools": [], "category": "asr_noisy"},
    {"query": "bật bài nhạc mới trên iu túp giúp tôi", "positive_groups": ["web"], "positive_tools": ["play_youtube"], "category": "asr_noisy"},
    {"query": "tạm dừng cờ rôm đang phát clip giùm tôi", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "asr_noisy"},
    {"query": "ờ ờ chỉnh âm lượng lên năm mươi phần trăm đi", "positive_groups": ["system"], "positive_tools": ["set_volume"], "category": "asr_noisy"},
    {"query": "dự báo thời tiết cần thơ ngày mai có mưa không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "asr_noisy"},
    {"query": "giời lịch họp nhóm sang bốn giờ chiều mai hộ tôi", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "asr_noisy"},
    {"query": "trỉnh độ xáng màn hình xuống bốn mươi phần trăm", "positive_groups": ["system"], "positive_tools": ["set_brightness"], "category": "asr_noisy"},
    {"query": "chụp lịt màn hình hiện tại lưu vào máy", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "asr_noisy"},
    {"query": "tìn quán cơm văn phòng gần chỗ tôi ngồi", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "asr_noisy"},
    {"query": "thêm đầu việc gọi thợ sửa ống nước vào to-do", "positive_groups": ["task"], "positive_tools": ["add_task"], "category": "asr_noisy"},
    {"query": "ghi nhớ thông tin mình làm nghề thiết kế đồ hoạ", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "asr_noisy"},
    # general in val (28 total: 10 plain + 18 near-miss with domain keywords!)
    {"query": "chào buổi tối, hôm nay bạn thấy thế nào", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "bạn giải thích ngắn gọn giúp mình REST API hoạt động ra sao", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "nghĩ hộ mình vài ý tưởng quà sinh nhật cho bạn cùng lớp", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "cảm ơn trợ lý nhiều lắm, thế là đủ rồi", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "theo quan điểm của bạn đọc sách giấy hay sách điện tử thích hơn", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "mình vừa thi đậu môn khó nhất kỳ này rồi vui quá đi", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "kể tóm tắt nội dung truyện ngụ ngôn rùa và thỏ đi", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "đêm nay mình hơi khó ngủ, nói chuyện phiếm chút nhé", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "làm thế nào để rèn luyện kỹ năng phản biện khi tranh luận", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "viết giúp mình ba câu chúc Tết ngắn gọn tặng bố mẹ", "positive_groups": [], "positive_tools": [], "category": "general"},
    # near-miss general in val (18)
    {"query": "vì sao trời sắp mưa thường có mùi đất ẩm đặc trưng nhỉ", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "khi dùng Chrome mở quá nhiều trang thì nguyên lý quản lý bộ nhớ RAM hoạt động sao", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "uống cà phê đen buổi sáng lúc bụng đói có hại dạ dày không bạn", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "vì sao máy lạnh chạy lâu ngày hay bị chảy nước ở dàn lạnh vậy", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "người ta bảo âm lượng trên 85 decibel kéo dài dễ gây ù tai có đúng không", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "kể cho mình nghe tại sao thuật toán gợi ý của YouTube lại gây nghiện thế", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "nên đặt độ sáng màn hình laptop thế nào cho hợp lý khi làm việc ban đêm", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "tiêu chuẩn bảo mật quyền riêng tư khi dùng webcam họp trực tuyến gồm những gì", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "gợi ý cách đặt tiêu đề email xin việc sao cho nhà tuyển dụng ấn tượng", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "cấu trúc một file ảnh chụp màn hình PNG khác gì định dạng JPEG", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "phương pháp lập lịch học tập Pomodoro 25 phút nghỉ 5 phút có hiệu quả không", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "tại sao nhiệt độ cơ thể người lại duy trì quanh mức 37 độ C", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "cách chọn quán ăn vệ sinh khi đi du lịch cùng trẻ nhỏ", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "những thói quen xấu nào khi sạc pin khiến laptop nhanh chai pin", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "trong văn hoá công sở, việc gửi lời nhắc đồng nghiệp nên diễn đạt sao cho khéo", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "ý nghĩa của việc ghi chép nhật ký cá nhân mỗi tối trước khi ngủ là gì", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "lịch sử ra đời của hệ thống định vị GPS và bản đồ số trên điện thoại", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "khi thời tiết hanh khô mùa đông thì nên chăm sóc da mặt ra sao", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
]


# --------------------------------------------------------------------------- #
# DISJOINT TEST_SEEN (>=200 rows)                                             #
# --------------------------------------------------------------------------- #

TEST_SEEN_SAMPLES: List[Dict[str, Any]] = [
    # system (14)
    {"query": "chạy giúp mình trình soạn thảo Notepad++", "positive_groups": ["system"], "positive_tools": ["open_app"], "category": "single"},
    {"query": "tắt giùm cửa sổ Microsoft Word đang chạy", "positive_groups": ["system"], "positive_tools": ["close_app"], "category": "single"},
    {"query": "nhảy qua cửa sổ Terminal đang mở nền phía sau", "positive_groups": ["system"], "positive_tools": ["switch_window"], "category": "single"},
    {"query": "hạ âm lượng máy xuống 15 phần trăm thôi ồn quá", "positive_groups": ["system"], "positive_tools": ["set_volume"], "category": "single"},
    {"query": "tăng độ sáng màn hình laptop lên tối đa giúp mình", "positive_groups": ["system"], "positive_tools": ["set_brightness"], "category": "hard_neg"},
    {"query": "chuyển tiếng ra tai nghe cắm dây thay vì loa laptop", "positive_groups": ["system"], "positive_tools": ["audio_device"], "category": "single"},
    {"query": "không cho Windows tự tắt màn hình lúc mình đang render video", "positive_groups": ["system"], "positive_tools": ["keep_awake"], "category": "single"},
    {"query": "phần mềm dựng phim đứng yên rồi ép dừng tiến trình nó đi", "positive_groups": ["system"], "positive_tools": ["kill_process"], "category": "hard_neg"},
    {"query": "liệt kê các cửa sổ chương trình đang mở trên desktop", "positive_groups": ["system"], "positive_tools": ["list_windows"], "category": "single"},
    {"query": "tình trạng CPU và bộ nhớ máy lúc này đang tải bao nhiêu phần trăm", "positive_groups": ["system"], "positive_tools": ["system_info"], "category": "single"},
    {"query": "xem tiến trình chạy nền nào đang tiêu thụ đĩa và RAM cao nhất", "positive_groups": ["system"], "positive_tools": ["list_processes"], "category": "single"},
    {"query": "tắt nguồn máy tính giúp mình sau 5 phút nữa", "positive_groups": ["system"], "positive_tools": ["power"], "category": "hard_neg"},
    {"query": "loa réo to quá hạ nhỏ tiếng lại một nửa đi", "positive_groups": ["system"], "positive_tools": ["set_volume"], "category": "single"},
    {"query": "đưa màn hình sang chế độ khoá ngay khi tôi rời bàn", "positive_groups": ["system"], "positive_tools": ["power"], "category": "hard_neg"},
    # web (12)
    {"query": "vào thẳng website Stack Overflow giùm tôi", "positive_groups": ["web"], "positive_tools": ["open_website"], "category": "single"},
    {"query": "kiếm trên mạng xem kết quả trận bóng đá tối qua", "positive_groups": ["web"], "positive_tools": ["web_search_list", "read_search_result"], "category": "hard_neg"},
    {"query": "bật một danh sách nhạc không lời mới trên YouTube", "positive_groups": ["web"], "positive_tools": ["play_youtube"], "category": "hard_neg"},
    {"query": "xem bách khoa toàn thư Wikipedia viết gì về Nikola Tesla", "positive_groups": ["web"], "positive_tools": ["wikipedia_lookup"], "category": "single"},
    {"query": "tìm hiểu câu chuyện thương hiệu của cà phê Trung Nguyên", "positive_groups": ["web"], "positive_tools": ["web_search_list"], "category": "hard_neg"},
    {"query": "đọc tóm tắt nội dung đường dẫn https://docs.python.org/3/", "positive_groups": ["web"], "positive_tools": ["web_fetch"], "category": "single"},
    {"query": "tìm kiếm từ khoá fastapi dependency trên DuckDuckGo", "positive_groups": ["web"], "positive_tools": ["web_search"], "category": "single"},
    {"query": "lọc các bài hướng dẫn về Docker trên trang Viblo", "positive_groups": ["web"], "positive_tools": ["search_on_site"], "category": "single"},
    {"query": "mở trang web của mục tìm kiếm thứ 2 vừa hiện ra", "positive_groups": ["web"], "positive_tools": ["open_search_result"], "category": "hard_neg"},
    {"query": "tóm tắt giúp tôi nội dung của kết quả tìm kiếm đầu tiên", "positive_groups": ["web"], "positive_tools": ["read_search_result"], "category": "hard_neg"},
    {"query": "cho mình nghe bản remix mới nổi trên YouTube tuần này", "positive_groups": ["web"], "positive_tools": ["play_youtube"], "category": "hard_neg"},
    {"query": "truy cập vào trang chủ báo Thanh Niên xem tin tức", "positive_groups": ["web"], "positive_tools": ["open_website"], "category": "single"},
    # weather (10)
    {"query": "ngoài trời ở Vinh sáng mai có cần mang ô không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "độ ẩm và nhiệt độ ngoài trời hiện giờ tại Hải Phòng thế nào", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "hard_neg"},
    {"query": "chỉ số nắng UV trưa nay có cao không bạn", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "thời tiết cuối tuần này ở Sapa có sương mù hay lạnh lắm không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "chiều nay ngoài trời có gió giật hay mưa đá không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "dự báo thời tiết ngày mai tại thành phố Buôn Ma Thuột", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "tối nay trời ngoài phố có dịu mát hơn ban trưa không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "hard_neg"},
    {"query": "kiểm tra xem bão có ảnh hưởng đến miền Trung tuần này không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "hard_neg"},
    {"query": "ngày mai đi dã ngoại ở Ba Vì trời có nắng đẹp không", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "single"},
    {"query": "hiện tại ngoài đường đang nắng bao nhiêu độ C thế", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "hard_neg"},
    # schedule (12)
    {"query": "nhớ nhắc mình kiểm tra lò nướng sau 25 phút nữa", "positive_groups": ["schedule"], "positive_tools": ["schedule_reminder"], "category": "hard_neg"},
    {"query": "đặt lịch tự động bật bài tin tức lúc 6h30 sáng mai", "positive_groups": ["schedule"], "positive_tools": ["schedule_action"], "category": "single"},
    {"query": "kiểm tra các lời nhắc hẹn giờ tôi đã tạo trên trợ lý", "positive_groups": ["schedule"], "positive_tools": ["list_reminders"], "category": "single"},
    {"query": "gỡ bỏ lời nhắc uống nước lúc 4 giờ chiều đi", "positive_groups": ["schedule"], "positive_tools": ["cancel_reminder"], "category": "single"},
    {"query": "chuyển lịch hẹn khám răng sang sáng thứ Bảy tuần sau", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "single"},
    {"query": "đến 22 giờ tối nay tự tắt ứng dụng nghe nhạc giúp mình", "positive_groups": ["schedule"], "positive_tools": ["schedule_action"], "category": "hard_neg"},
    {"query": "báo tôi trước 10 phút khi gần tới 3 giờ chiều để vào lớp", "positive_groups": ["schedule"], "positive_tools": ["schedule_reminder"], "category": "single"},
    {"query": "tôi muốn dời cuộc trao đổi sáng mai sang 15h chiều cùng ngày", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "single"},
    {"query": "lùi nhắc nhở họp giao ban sang tuần sau đi", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "single"},
    {"query": "huỷ cái hẹn tự động mở trang báo lúc 7 giờ sáng", "positive_groups": ["schedule"], "positive_tools": ["cancel_reminder"], "category": "single"},
    {"query": "chiều nay có cái nhắc việc nào sắp kêu không kiểm tra hộ", "positive_groups": ["schedule"], "positive_tools": ["list_reminders"], "category": "single"},
    {"query": "tìm giúp 1 tiếng rảnh sáng thứ Năm để hẹn gặp cố vấn", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "hard_neg"},
    # browser (10)
    {"query": "tạm ngưng bài nhạc đang chạy trên tab Chrome đi", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "hard_neg"},
    {"query": "tua lùi video đang phát trong Chrome lại 15 giây", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "single"},
    {"query": "tắt hộ tab Facebook đang mở trên trình duyệt Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_close_tab"], "category": "single"},
    {"query": "xem tôi đang bật những tab web nào trên Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_list_tabs"], "category": "single"},
    {"query": "mở trang Notion hoặc chuyển qua nếu Chrome đã bật sẵn tab đó", "positive_groups": ["browser"], "positive_tools": ["browser_open_or_reuse"], "category": "hard_neg"},
    {"query": "nhảy qua video kế tiếp trên danh sách phát Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "hard_neg"},
    {"query": "bật lại từ đầu đoạn clip đang đứng trên trình duyệt", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "single"},
    {"query": "đóng hết các thẻ tab Shopee thừa đang mở trên Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_close_tab"], "category": "single"},
    {"query": "cho âm lượng video trong tab trình duyệt nhỏ xuống một chút", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "hard_neg"},
    {"query": "kiểm tra xem Chrome có đang mở sẵn tab Google Docs nào không", "positive_groups": ["browser"], "positive_tools": ["browser_list_tabs"], "category": "single"},
    {"query": "dừng ngay phần nhạc nền đang phát trong thẻ Chrome", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "hard_neg"},
    {"query": "mở lại trang Jira nếu Chrome đang bật sẵn tab đó rồi", "positive_groups": ["browser"], "positive_tools": ["browser_open_or_reuse"], "category": "single"},
    # screen (10)
    {"query": "chụp lại khung hình hiện tại trên máy tính giúp tôi", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "hard_neg"},
    {"query": "nhìn trên màn hình xem có thấy dòng thông báo lỗi nào không", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    {"query": "cuộn màn hình lên phía trên một đoạn", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "single"},
    {"query": "lưu ảnh chụp giao diện ứng dụng đang mở ngay lúc này", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "hard_neg"},
    {"query": "quét màn hình tìm giúp chữ Hoàn tất thanh toán", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    {"query": "kéo trang màn hình đi xuống thêm hai nấc nữa", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "single"},
    {"query": "trên màn hình hiện tại nút Gửi báo cáo đang nằm ở đâu", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    {"query": "chụp tấm screenshot màn hình gửi kèm báo cáo lỗi", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "hard_neg"},
    {"query": "lăn chuột trang hiện tại về đầu trang giúp mình", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "hard_neg"},
    {"query": "đọc chữ OCR trên vùng cửa sổ đang hiện diện xem ghi gì", "positive_groups": ["screen"], "positive_tools": ["find_on_screen"], "category": "single"},
    # profile (10)
    {"query": "hãy ghi nhớ giúp mình rằng mình không ăn được hải sản", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    {"query": "xóa khỏi trí nhớ thông tin trước đây tôi ở quận 3", "positive_groups": ["profile"], "positive_tools": ["forget_about_user"], "category": "hard_neg"},
    {"query": "xuất bản sao toàn bộ dữ liệu hồ sơ cá nhân bạn lưu về tôi", "positive_groups": ["profile"], "positive_tools": ["manage_user_memory"], "category": "single"},
    {"query": "lưu giúp tôi rằng tôi thuận tay trái và hay thức khuya", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    {"query": "quên đi việc tôi từng nói muốn mua xe máy điện", "positive_groups": ["profile"], "positive_tools": ["forget_about_user"], "category": "single"},
    {"query": "xoá sạch toàn bộ ký ức dài hạn bạn đang nắm giữ về tôi", "positive_groups": ["profile"], "positive_tools": ["manage_user_memory"], "category": "single"},
    {"query": "từ giờ trợ lý nhớ tên thân mật của tôi là Nam nha", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    {"query": "gỡ thông tin dị ứng phấn hoa khỏi hồ sơ người dùng của tôi", "positive_groups": ["profile"], "positive_tools": ["forget_about_user"], "category": "single"},
    {"query": "tôi muốn xem bạn đang lưu giữ thông tin cá nhân gì của mình", "positive_groups": ["profile"], "positive_tools": ["manage_user_memory"], "category": "single"},
    {"query": "ghi nhận sở thích tôi hay uống trà ô long không đường nhé", "positive_groups": ["profile"], "positive_tools": ["remember_about_user"], "category": "single"},
    # task (11)
    {"query": "ghi thêm đầu việc đi đóng học phí vào list công việc", "positive_groups": ["task"], "positive_tools": ["add_task"], "category": "hard_neg"},
    {"query": "những việc nào trong danh sách cần làm mình chưa xong", "positive_groups": ["task"], "positive_tools": ["list_tasks"], "category": "single"},
    {"query": "đầu việc gửi bản thiết kế xong xuôi rồi đánh dấu hoàn tất", "positive_groups": ["task"], "positive_tools": ["complete_task"], "category": "single"},
    {"query": "xóa bỏ đầu việc mua tai nghe khỏi bảng to-do", "positive_groups": ["task"], "positive_tools": ["remove_task"], "category": "single"},
    {"query": "xem tất cả các quy trình routine mình đã thiết lập", "positive_groups": ["task"], "positive_tools": ["list_routines"], "category": "single"},
    {"query": "tạo routine tập trung gồm tắt tiếng thông báo và mở Spotify", "positive_groups": ["task"], "positive_tools": ["create_routine"], "category": "hard_neg"},
    {"query": "huỷ routine đọc tin buổi sáng không cần dùng nữa", "positive_groups": ["task"], "positive_tools": ["delete_routine"], "category": "single"},
    {"query": "nhét thêm việc gia hạn bảo hiểm xe vào danh sách to-do", "positive_groups": ["task"], "positive_tools": ["add_task"], "category": "single"},
    {"query": "hôm nay tôi đã tick hoàn thành hết các đầu việc chưa", "positive_groups": ["task"], "positive_tools": ["list_tasks"], "category": "single"},
    {"query": "việc đăng ký học phần tôi giải quyết xong rồi gạch bỏ đi", "positive_groups": ["task"], "positive_tools": ["complete_task"], "category": "single"},
    {"query": "loại đầu việc sửa máy in khỏi danh sách công việc", "positive_groups": ["task"], "positive_tools": ["remove_task"], "category": "single"},
    # pim (11) — Gmail/Calendar have positive_tools=[]
    {"query": "đọc giúp mình mấy email mới chưa mở trong hộp thư Gmail", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    {"query": "soạn thư Gmail gửi thầy Hùng xin dời hạn nộp đồ án", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    {"query": "trên lịch Google Calendar thứ Năm tuần này tôi có hẹn gì không", "positive_groups": ["pim"], "positive_tools": [], "category": "hard_neg"},
    {"query": "tìm số liên lạc của chị Mai lưu trong danh bạ", "positive_groups": ["pim"], "positive_tools": ["find_contact"], "category": "single"},
    {"query": "lưu địa chỉ email của đối tác Hoàng vào danh bạ", "positive_groups": ["pim"], "positive_tools": ["save_contact"], "category": "single"},
    {"query": "xem toàn bộ tên và số điện thoại trong danh bạ cá nhân", "positive_groups": ["pim"], "positive_tools": ["list_contacts"], "category": "single"},
    {"query": "xoá người tên Quang khỏi sổ danh bạ của tôi", "positive_groups": ["pim"], "positive_tools": ["remove_contact"], "category": "single"},
    {"query": "viết nháp một bức mail gửi phòng kế toán hỏi hoá đơn đỏ", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    {"query": "hôm nay trên Google Calendar tôi có lịch họp online nào không", "positive_groups": ["pim"], "positive_tools": [], "category": "hard_neg"},
    {"query": "lưu số mới 0909887766 của chú Bình vào danh bạ", "positive_groups": ["pim"], "positive_tools": ["save_contact"], "category": "single"},
    {"query": "kiểm tra xem trong Gmail có thư nào của ngân hàng vừa gửi không", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    {"query": "tìm địa chỉ email của anh Tùng trong sổ liên hệ cá nhân", "positive_groups": ["pim"], "positive_tools": ["find_contact"], "category": "single"},
    {"query": "gửi mail nháp cảm ơn chị Lan về buổi trao đổi hôm nay", "positive_groups": ["pim"], "positive_tools": [], "category": "single"},
    # place (11)
    {"query": "quanh khu tôi ở có cây xăng nào gần nhất không", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "single"},
    {"query": "chỗ nào gần đây trú mưa tạm được không bạn", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "hard_neg"},
    {"query": "rạp chiếu phim Lotte Cinema Gò Vấp nằm ở chỗ nào", "positive_groups": ["place"], "positive_tools": ["find_place"], "category": "hard_neg"},
    {"query": "tìm quán cà phê không gian xanh yên tĩnh để ngồi đọc sách", "positive_groups": ["place"], "positive_tools": ["research_places"], "category": "single"},
    {"query": "chọn lọc trong mấy quán vừa rồi chỗ nào giá bình dân hơn", "positive_groups": ["place"], "positive_tools": ["refine_places"], "category": "single"},
    {"query": "cập nhật toạ độ hiện tại của tôi ở quận Tân Bình để tìm quán quanh đây", "positive_groups": ["place"], "positive_tools": ["set_my_location"], "category": "hard_neg"},
    {"query": "mở chỉ đường cho địa điểm số 3 trong danh sách vừa tìm", "positive_groups": ["place"], "positive_tools": ["open_place_result"], "category": "single"},
    {"query": "gần chỗ này có phòng khám nha khoa nào uy tín đang mở cửa không", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "single"},
    {"query": "gợi ý giúp quán lẩu sân vườn thoáng mát hợp đi tụ tập cuối tuần", "positive_groups": ["place"], "positive_tools": ["research_places"], "category": "single"},
    {"query": "lọc lại chỉ lấy những quán có chỗ đậu xe hơi và còn mở sau 10h tối", "positive_groups": ["place"], "positive_tools": ["refine_places"], "category": "single"},
    {"query": "công viên Tao Đàn cách đây bao xa và nằm trên đường nào", "positive_groups": ["place"], "positive_tools": ["find_place"], "category": "hard_neg"},
    {"query": "mở bản đồ dẫn đường tới quán số 2 trong danh sách vừa tìm", "positive_groups": ["place"], "positive_tools": ["open_place_result"], "category": "single"},
    {"query": "tìm giúp quán trà sữa không gian rộng thoáng quanh quận 10", "positive_groups": ["place"], "positive_tools": ["research_places"], "category": "single"},
    {"query": "đổi khu vực mặc định của tôi sang quận Thanh Xuân", "positive_groups": ["place"], "positive_tools": ["set_my_location"], "category": "single"},
    {"query": "loại đầu việc dọn tủ sách khỏi danh sách cần làm", "positive_groups": ["task"], "positive_tools": ["remove_task"], "category": "single"},
    {"query": "tạo routine nghỉ ngơi buổi tối gồm hạ độ sáng và bật nhạc nhẹ", "positive_groups": ["task"], "positive_tools": ["create_routine"], "category": "hard_neg"},
    {"query": "xem lại danh sách routine làm việc đã thiết lập", "positive_groups": ["task"], "positive_tools": ["list_routines"], "category": "single"},
    {"query": "giảm riêng độ sáng của màn hình phụ xuống 50 phần trăm", "positive_groups": ["system"], "positive_tools": ["set_brightness"], "category": "single"},
    {"query": "bật giữ màn hình luôn sáng trong lúc chạy bài kiểm thử", "positive_groups": ["system"], "positive_tools": ["keep_awake"], "category": "single"},
    {"query": "tìm các bài viết về PyTorch trên trang Viblo giúp tôi", "positive_groups": ["web"], "positive_tools": ["search_on_site"], "category": "single"},
    {"query": "tra cứu trên Wikipedia về định lý Pythagore", "positive_groups": ["web"], "positive_tools": ["wikipedia_lookup"], "category": "single"},
    # activity (4)
    {"query": "thống kê giúp tôi thời lượng dùng các app trên máy 14 ngày gần nhất", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "hôm qua tôi ngồi code VS Code hết mấy tiếng vậy", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "xem báo cáo thói quen mở ứng dụng hàng ngày của tôi", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "xếp phần mềm Figma vào nhóm thiết kế trong báo cáo hoạt động", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    # iot (6)
    {"query": "kiểm tra cảm biến xem trong phòng lúc này nóng bao nhiêu độ", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "hard_neg"},
    {"query": "hạ máy lạnh trong phòng xuống 24 độ cho mát", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    {"query": "tắt điều hoà phòng làm việc ngay giúp tôi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "hard_neg"},
    {"query": "cài luật tự động nếu nhiệt độ phòng vượt 32 độ thì bật điều hoà", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "single"},
    {"query": "hẹn điều hoà chạy thêm 45 phút nữa rồi tắt hẳn đi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "hard_neg"},
    {"query": "xem độ ẩm không khí trong phòng ngủ lúc này đạt bao nhiêu phần trăm", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "hard_neg"},
    # camera (4)
    {"query": "ngắt webcam máy tính ngay, đừng quay nữa", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "tắt camera của Alice đi tôi đang thay đồ", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "đóng luồng webcam theo dõi của trợ lý lại", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "ngừng quét khuôn mặt qua camera laptop giúp tôi", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    # multi-intent (16)
    {"query": "mở ứng dụng Excel rồi kiểm tra thời tiết ngoài trời ở Đà Nẵng", "positive_groups": ["system", "weather"], "positive_tools": ["open_app", "get_weather"], "category": "multi_intent"},
    {"query": "dừng video trên Chrome xong nhắc tôi gọi khách hàng lúc 15h", "positive_groups": ["browser", "schedule"], "positive_tools": ["browser_media_control", "schedule_reminder"], "category": "multi_intent"},
    {"query": "tìm quán ăn trưa gần đây rồi thêm việc mua nước vào to-do list", "positive_groups": ["place", "task"], "positive_tools": ["find_nearby", "add_task"], "category": "multi_intent"},
    {"query": "xem nhiệt độ trong phòng rồi tăng độ sáng màn hình lên 70 phần trăm", "positive_groups": ["iot", "system"], "positive_tools": ["get_room_environment", "set_brightness"], "category": "multi_intent"},
    {"query": "đọc email mới trong Gmail và kiểm tra lịch nhắc nội bộ chiều nay", "positive_groups": ["pim", "schedule"], "positive_tools": ["list_reminders"], "category": "multi_intent"},
    {"query": "chụp màn hình lại rồi tắt webcam của Alice giúp mình", "positive_groups": ["screen", "camera"], "positive_tools": ["take_screenshot", "turn_off_webcam"], "category": "multi_intent"},
    {"query": "vặn loa máy lên 80 và phát bản nhạc chill trên YouTube", "positive_groups": ["system", "web"], "positive_tools": ["set_volume", "play_youtube"], "category": "multi_intent"},
    {"query": "kiểm tra Google Calendar ngày mai rồi thêm việc chuẩn bị tài liệu họp", "positive_groups": ["pim", "task"], "positive_tools": ["add_task"], "category": "multi_intent"},
    {"query": "lưu thông tin tôi ở Hà Nội vào hồ sơ rồi xem thời tiết hôm nay ở đó", "positive_groups": ["profile", "weather"], "positive_tools": ["remember_about_user", "get_weather"], "category": "multi_intent"},
    {"query": "đóng tab Facebook trên Chrome xong kiểm tra CPU máy đang chạy mấy phần trăm", "positive_groups": ["browser", "system"], "positive_tools": ["browser_close_tab", "system_info"], "category": "multi_intent"},
    {"query": "tắt máy lạnh phòng khách và đặt máy tính vào chế độ ngủ sleep", "positive_groups": ["iot", "system"], "positive_tools": ["control_room_ac", "power"], "category": "multi_intent"},
    {"query": "tra cứu thông tin Albert Einstein trên Wikipedia rồi đọc màn hình tìm chữ Tiểu sử", "positive_groups": ["web", "screen"], "positive_tools": ["wikipedia_lookup", "find_on_screen"], "category": "multi_intent"},
    {"query": "xem thời lượng dùng app tuần này rồi dời nhắc nhở tập thể dục sang tối", "positive_groups": ["activity", "schedule"], "positive_tools": ["activity_insights", "smart_schedule"], "category": "multi_intent"},
    {"query": "tìm số điện thoại của anh Minh trong danh bạ rồi hẹn 16h nhắc tôi gọi lại", "positive_groups": ["pim", "schedule"], "positive_tools": ["find_contact", "schedule_reminder"], "category": "multi_intent"},
    {"query": "lọc lại quán cà phê nào gần hơn rồi cuộn màn hình xuống xem đánh giá", "positive_groups": ["place", "screen"], "positive_tools": ["refine_places", "scroll_screen"], "category": "multi_intent"},
    {"query": "mở trang GitHub trên Chrome dùng lại tab cũ và tắt webcam nhận diện", "positive_groups": ["browser", "camera"], "positive_tools": ["browser_open_or_reuse", "turn_off_webcam"], "category": "multi_intent"},
    # realistic ASR-noisy (20 — >=70% retain diacritics, realistic Whisper/STT errors)
    {"query": "mở ứng dụng cờ rôm lên giúp mình", "positive_groups": ["system"], "positive_tools": ["open_app"], "category": "asr_noisy"},
    {"query": "thoi tiet ha noi hom nay co mua khong", "positive_groups": ["weather"], "positive_tools": ["get_weather"], "category": "asr_noisy"},
    {"query": "tam dung nhac dang phat tren chrome", "positive_groups": ["browser"], "positive_tools": ["browser_media_control"], "category": "asr_noisy"},
    {"query": "nhắc tôi nộp bài tập lúc chín giờ tối nay", "positive_groups": ["schedule"], "positive_tools": ["schedule_reminder"], "category": "asr_noisy"},
    {"query": "thêm việc đi mua rau vào danh sách to-do", "positive_groups": ["task"], "positive_tools": ["add_task"], "category": "asr_noisy"},
    {"query": "tìn quán phở ngon gần chỗ tôi đứng", "positive_groups": ["place"], "positive_tools": ["find_nearby"], "category": "asr_noisy"},
    {"query": "bậc máy lạnh phòng ngủ hai lăm độ đi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "asr_noisy"},
    {"query": "kiểm tra gờ meo xem có thư mới nào không", "positive_groups": ["pim"], "positive_tools": [], "category": "asr_noisy"},
    {"query": "phát bài hát mới trên iu túp giúp tôi", "positive_groups": ["web"], "positive_tools": ["play_youtube"], "category": "asr_noisy"},
    {"query": "khởi chạy phần mềm vi ét cốt trên máy", "positive_groups": ["system"], "positive_tools": ["open_app"], "category": "asr_noisy"},
    {"query": "tắt hẳn phây búc đang bật trong cờ rôm", "positive_groups": ["browser"], "positive_tools": ["browser_close_tab"], "category": "asr_noisy"},
    {"query": "ờ ờ chụp lại màn hình hiện tại lưu giúp", "positive_groups": ["screen"], "positive_tools": ["take_screenshot"], "category": "asr_noisy"},
    {"query": "giời lịch họp với sếp sang sáng mai", "positive_groups": ["schedule"], "positive_tools": ["smart_schedule"], "category": "asr_noisy"},
    {"query": "quên thông tin tôi thích ăn bún bò đi nha", "positive_groups": ["profile"], "positive_tools": ["forget_about_user"], "category": "asr_noisy"},
    {"query": "xem thống kê dùng sờ pót ti phai bảy ngày qua", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "asr_noisy"},
    {"query": "tấc webcam của trợ lý đi đừng quay nữa", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "asr_noisy"},
    {"query": "chỉnh độ xáng màn hình lên tám mươi phần trăm", "positive_groups": ["system"], "positive_tools": ["set_brightness"], "category": "asr_noisy"},
    {"query": "cuộc trang màn hình xuống dưới đọc tiếp", "positive_groups": ["screen"], "positive_tools": ["scroll_screen"], "category": "asr_noisy"},
    {"query": "bat dieu hoa phong khach giam xuong hai bon do", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "asr_noisy"},
    {"query": "tim nha hang chay ngon quanh quan ba", "positive_groups": ["place"], "positive_tools": ["research_places"], "category": "asr_noisy"},
    # general in test_seen (28 total: 10 plain + 18 near-miss)
    {"query": "bạn thấy mùa nào trong năm ở Việt Nam dễ chịu nhất", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "giải thích giúp mình sự khác nhau giữa RAM và SSD bằng ví dụ dễ hiểu", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "hôm nay áp lực công việc quá, kể chuyện gì vui vui đi", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "viết giúp tôi lời mở đầu bài thuyết trình về trí tuệ nhân tạo", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "ok tốt rồi đó, cảm ơn bạn nhiều", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "tối nay ăn gì cho nhẹ bụng mà vẫn đủ chất nhỉ", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "theo bạn nên học cấu trúc dữ liệu giải thuật bằng ngôn ngữ nào", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "kể một câu chuyện truyền cảm hứng ngắn cho buổi sáng", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "làm thế nào để vượt qua cảm giác trì hoãn khi làm đồ án", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "tóm tắt 3 điểm khác biệt giữa SQL và NoSQL giúp mình", "positive_groups": [], "positive_tools": [], "category": "general"},
    {"query": "định nghĩa tính đóng gói và đa hình trong lập trình hướng đối tượng", "positive_groups": [], "positive_tools": [], "category": "general"},
    # near-miss general in test_seen (17 more -> total 18 near-miss with RAM/SSD above!)
    {"query": "vì sao mùa thu trời thường ít mưa và bầu trời trong xanh hơn mùa hè", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "tại sao nhiều lập trình viên lại chọn mở nhiều tab Chrome dù biết tốn pin", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "uống cà phê sữa đá vào buổi chiều có ảnh hưởng đến giấc ngủ không", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "nguyên lý làm lạnh của máy lạnh không khí sử dụng môi chất gas ra sao", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "khi nghe nhạc âm lượng cao bằng tai nghe in-ear lâu dài sẽ có nguy cơ gì", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "vì sao các video ngắn trên YouTube Shorts lại dễ thu hút người xem thế", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "làm sao chọn độ sáng màn hình chuẩn màu khi chỉnh sửa ảnh thiết kế", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "mẹo bảo vệ riêng tư khi dùng webcam trên máy tính công ty là gì", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "những lỗi diễn đạt nào cần tránh khi viết email báo cáo sếp", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "độ phân giải màn hình Full HD và 2K khác nhau rõ nhất ở điểm nào", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "vì sao việc lập lịch sinh hoạt cố định giúp cải thiện chất lượng giấc ngủ", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "khái niệm hiệu ứng nhà kính làm tăng nhiệt độ toàn cầu hoạt động ra sao", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "người Việt thường thích ngồi quán ăn vỉa hè hơn nhà hàng sang vì sao", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "cách chia nhỏ đầu việc lớn thành các mục dễ làm để đỡ bị choáng ngợp", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "tại sao bộ nhớ não bộ con người dễ quên những chi tiết không gắn cảm xúc", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "nên ưu tiên trả lời tin nhắn hay email công việc vào khung giờ nào trong ngày", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
    {"query": "hiện tượng sương mù buổi sáng hình thành do sự thay đổi độ ẩm như nào", "positive_groups": [], "positive_tools": [], "category": "general_near_miss"},
]


# --------------------------------------------------------------------------- #
# 100% INDEPENDENT `test_unseen_features.jsonl` (60 brand-new samples)        #
# Zero overlap with `val`, `test_seen`, `evals_cases`, `train`, or `scale200` #
# --------------------------------------------------------------------------- #

UNSEEN_TEST_SAMPLES: List[Dict[str, Any]] = [
    # --- iot (20) ---
    {"query": "cảm biến phòng khách hiện báo nhiệt độ và độ ẩm mức nào", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "hard_neg"},
    {"query": "không khí trong phòng đọc sách bây giờ có bí hay ẩm lắm không", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "single"},
    {"query": "đọc trị số đo môi trường phòng từ gateway IoT giúp tôi", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "single"},
    {"query": "khởi động điều hoà phòng học ở mức 25 độ C giùm tôi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    {"query": "ngắt máy lạnh trong phòng ngủ đi mình chuẩn bị ra ngoài", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "hard_neg"},
    {"query": "phòng này hầm bí quá cho mát lạnh xuống 23 độ đi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    {"query": "chạy điều hoà thêm 90 phút rồi tự tắt giúp mình nha", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "hard_neg"},
    {"query": "nâng nhiệt độ máy lạnh lên 27 độ cho đỡ buốt", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    {"query": "đặt kịch bản tự động hễ phòng nóng vượt 30,5 độ thì khởi chạy máy lạnh", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "single"},
    {"query": "cài quy tắc MQTT tự giảm gió điều hoà khi nhiệt độ xuống dưới 22 độ", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "single"},
    {"query": "tắt luật tự động điều chỉnh máy lạnh theo nhiệt độ phòng đi", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "hard_neg"},
    {"query": "kiểm tra xem thiết bị máy lạnh qua MQTT có đang bật nguồn không", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "single"},
    {"query": "làm dịu nhiệt phòng làm việc xuống còn 24 độ trong 2 giờ", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "single"},
    {"query": "trong phòng lúc này khô hay nồm ẩm vậy đo xem nào", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "hard_neg"},
    {"query": "lập chế độ thông minh tự mở điều hoà nếu độ ẩm và nhiệt độ tăng cao", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "single"},
    {"query": "bậc điều hoà phòng khách lên hai sáu độ giùm nha", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "asr_noisy"},
    {"query": "cảm biến môi trường phòng đang ghi nhận bao nhiêu độ", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "single"},
    {"query": "cho máy lạnh ngừng chạy ngay vì trời bên ngoài mát rồi", "positive_groups": ["iot"], "positive_tools": ["control_room_ac"], "category": "hard_neg"},
    {"query": "nhiet do do am trong phong luc nay may do roi", "positive_groups": ["iot"], "positive_tools": ["get_room_environment"], "category": "asr_noisy"},
    {"query": "thiết lập tự động hoá khí hậu trong phòng ngủ theo ngưỡng 29 độ", "positive_groups": ["iot"], "positive_tools": ["configure_climate_automation"], "category": "single"},
    # --- camera (20) ---
    {"query": "vô hiệu hoá webcam của hệ thống ngay lúc này", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "tắt camera theo dõi hiện diện của trợ lý giúp tôi", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "ngưng quay hình từ webcam laptop đi mình muốn riêng tư", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "đóng thiết bị camera nhận diện cảm xúc trên máy tính lại", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "đừng dùng webcam để đọc cử chỉ tay nữa tắt đi", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "ngắt kết nối mắt camera của Alice ngay lập tức", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "tôi không muốn bị ghi hình nữa, đóng webcam lại hộ", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "dừng thu ảnh từ camera trước máy tính xách tay", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "đèn webcam vẫn đang sáng kìa, tắt nó đi giúp mình", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "tạm ngừng hoàn toàn module nhận diện khuôn mặt qua webcam", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "khoá luồng video từ webcam không cho trợ lý nhìn nữa", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "hãy ngắt camera của bạn để giải phóng cổng thiết bị cho Zoom", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "tắt quyền truy cập webcam của Alice trong phiên làm việc này", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "ngừng quét biểu cảm gương mặt bằng camera laptop", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "đóng ngay ống kính webcam đang bật trên bàn làm việc", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "tấc camera trợ lý đi đừng theo dõi nữa", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "asr_noisy"},
    {"query": "tat webcam may tinh giup toi ngay di", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "asr_noisy"},
    {"query": "ngưng nhận diện thị giác qua webcam để đỡ nóng máy", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    {"query": "dẹp tính năng camera nhận dạng khuôn mặt tắt giùm", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "single"},
    {"query": "tắt luôn webcam đi mình chuẩn bị gọi video cá nhân", "positive_groups": ["camera"], "positive_tools": ["turn_off_webcam"], "category": "hard_neg"},
    # --- activity (20) ---
    {"query": "tổng hợp xem 10 ngày qua tôi dùng phần mềm nào lâu nhất", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "cho biết thời lượng sử dụng từng ứng dụng trong tháng vừa rồi", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "hôm nay tôi mở trình duyệt web tổng cộng bao nhiêu phút rồi", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "phân tích số giờ làm việc và giải trí trên máy tuần vừa qua", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "gạch tên ứng dụng Spotify ra khỏi báo cáo thống kê sử dụng", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "xếp phần mềm Notion vào nhóm công việc trong dữ liệu activity", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "xoá sạch nhật ký thống kê thời gian dùng app cũ trên máy", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "trước giờ tôi dành bao nhiêu phần trăm thời gian cho lập trình", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "kiểm tra biểu đồ hoạt động dùng máy tính từ đầu tuần tới nay", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "dạo gần đây phần mềm nào ngốn nhiều thời gian của tôi nhất", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "xem thống kê tổng thời gian ngồi máy tính ngày hôm kia", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "khôi phục lại phân loại mặc định cho các app trong activity insights", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "báo cáo cho tôi top 5 phần mềm được mở thường xuyên nhất", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "tổng kết số tiếng mình đã làm việc trên Word và Excel tuần này", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
    {"query": "đừng tính trò chơi điện tử vào thống kê thời gian sử dụng app", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "sem thống kê thời gian dùng vi ét cốt tuần vừa rồi", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "asr_noisy"},
    {"query": "thong ke thoi gian dung ung dung bay ngay gan day", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "asr_noisy"},
    {"query": "kiểm tra nhịp độ hoạt động mở ứng dụng hằng ngày của tôi", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "cho mình xem bảng tổng hợp giờ sử dụng app theo nhóm nghề nghiệp", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "single"},
    {"query": "mỗi ngày trung bình tôi dán mắt vào trình duyệt hết mấy tiếng", "positive_groups": ["activity"], "positive_tools": ["activity_insights"], "category": "hard_neg"},
]


# --------------------------------------------------------------------------- #
# 200-Tool Scale Stress Test: EXACTLY 200 queries covering 200/200 tools      #
# Rewritten to keep token Jaccard < 0.55 against train.jsonl                  #
# --------------------------------------------------------------------------- #

SCALE_200_TEST_QUERIES: List[Tuple[str, str, str]] = [
    # --- 13 Real ALICE groups (59 tools, 1 query per tool) ---
    # system (12)
    ("khởi chạy phần mềm Figma giúp mình", "open_app", "system"),
    ("đóng hẳn trình soạn thảo Notepad++ đang chạy đi", "close_app", "system"),
    ("xem danh sách cửa sổ phần mềm hiện có trên màn hình nền", "list_windows", "system"),
    ("đưa cửa sổ Blender đang mở ẩn lên trên cùng", "switch_window", "system"),
    ("vặn âm lượng máy lên mức 75 phần trăm", "set_volume", "system"),
    ("giảm độ chói màn hình laptop xuống 35 phần trăm", "set_brightness", "system"),
    ("kiểm tra thông số pin, dung lượng ổ đĩa và tải CPU", "system_info", "system"),
    ("máy lag quá xem tiến trình nào đang ăn nhiều RAM nhất", "list_processes", "system"),
    ("đưa máy tính về chế độ sleep nghỉ ngay bây giờ", "power", "system"),
    ("ép dừng ngay tiến trình ứng dụng dựng phim đang bị đứng", "kill_process", "system"),
    ("chặn Windows tự khoá màn hình khi đang tải bản dựng lớn", "keep_awake", "system"),
    ("phát âm thanh máy tính qua bộ loa gắn ngoài đi", "audio_device", "system"),
    # web (9)
    ("trích xuất và tóm tắt nội dung bài báo tại link https://arxiv.org/abs/2401.00001", "web_fetch", "web"),
    ("tra cứu tiểu sử Alan Turing trên Wikipedia", "wikipedia_lookup", "web"),
    ("truy cập trang web của trường Đại học Bách Khoa", "open_website", "web"),
    ("chạy truy vấn tìm kiếm DuckDuckGo về kiến trúc microservices", "web_search", "web"),
    ("bật video mới trên YouTube về học máy", "play_youtube", "web"),
    ("tìm các bài viết thảo luận về Rust trên diễn đàn Reddit", "search_on_site", "web"),
    ("lên mạng tìm danh sách tổng hợp khoá học SQL miễn phí", "web_search_list", "web"),
    ("truy cập trang đích của kết quả tìm kiếm đứng vị trí thứ ba", "open_search_result", "web"),
    ("đọc chi tiết toàn văn bài viết từ mục kết quả web số 2", "read_search_result", "web"),
    # weather (1)
    ("dự báo thời tiết Đà Nẵng ngày mai có mưa không", "get_weather", "weather"),
    # schedule (5)
    ("nhớ báo tôi uống thuốc huyết áp lúc 20h tối nay", "schedule_reminder", "schedule"),
    ("hẹn đúng 23h30 máy tự động phát nhạc thiền thư giãn", "schedule_action", "schedule"),
    ("kiểm tra danh sách các báo thức nhắc nhở đã lên lịch", "list_reminders", "schedule"),
    ("huỷ bỏ nhắc hẹn đi nộp hồ sơ sáng thứ Sáu đi", "cancel_reminder", "schedule"),
    ("dời cuộc họp tuần này sang chiều thứ Sáu", "smart_schedule", "schedule"),
    # browser (4)
    ("xem trình duyệt Chrome đang bật bao nhiêu thẻ web", "browser_list_tabs", "browser"),
    ("đóng tab Shopee đang mở trong Chrome", "browser_close_tab", "browser"),
    ("chuyển qua tab Trello nếu Chrome đã mở sẵn từ trước", "browser_open_or_reuse", "browser"),
    ("tạm dừng video đang phát sẵn trên trình duyệt Chrome", "browser_media_control", "browser"),
    # screen (3)
    ("chụp ảnh toàn màn hình máy tính lưu lại", "take_screenshot", "screen"),
    ("quét vùng hiển thị xem có nút Chấp nhận điều khoản không", "find_on_screen", "screen"),
    ("kéo khung đọc văn bản trên màn hình xuống phía cuối trang", "scroll_screen", "screen"),
    # profile (3)
    ("nhớ giúp tôi là tôi bị dị ứng đậu phộng", "remember_about_user", "profile"),
    ("xoá bỏ thông tin tôi làm việc ca đêm khỏi bộ nhớ trợ lý", "forget_about_user", "profile"),
    ("xuất toàn bộ hồ sơ cá nhân mà bạn đang ghi nhớ ra tệp", "manage_user_memory", "profile"),
    # task (7)
    ("ghi chú thêm việc đi khám sức khoẻ vào danh sách cần làm", "add_task", "task"),
    ("xem hôm nay còn công việc tồn đọng nào chưa xong", "list_tasks", "task"),
    ("đánh dấu hoàn thành đầu việc nộp thuế thu nhập rồi", "complete_task", "task"),
    ("bỏ đầu việc mua bàn phím cơ khỏi bảng công việc", "remove_task", "task"),
    ("tạo một quy trình routine buổi sáng", "create_routine", "task"),
    ("liệt kê toàn bộ các kịch bản routine đã cài đặt", "list_routines", "task"),
    ("xoá kịch bản routine tập thể dục cuối tuần không dùng nữa", "delete_routine", "task"),
    # pim (4)
    ("lưu số điện thoại 0901122334 của anh Minh vào danh bạ", "save_contact", "pim"),
    ("tìm email của chị Thảo trong sổ danh bạ cá nhân", "find_contact", "pim"),
    ("liệt kê đầy đủ các người liên hệ trong danh bạ", "list_contacts", "pim"),
    ("xoá mục liên hệ của đối tác cũ khỏi danh bạ", "remove_contact", "pim"),
    # place (6)
    ("xung quanh vị trí này có nhà thuốc nào còn bán hàng không", "find_nearby", "place"),
    ("chỉ đường tới địa chỉ Trung tâm Hội nghị Quốc gia", "find_place", "place"),
    ("tìm quán trà phong cách Nhật Bản yên tĩnh đọc sách", "research_places", "place"),
    ("mở chỉ đường cho địa điểm số 2 vừa được liệt kê", "open_place_result", "place"),
    ("lọc lại các quán vừa gợi ý chỉ giữ chỗ giá bình dân", "refine_places", "place"),
    ("cập nhật vị trí mặc định của tôi sang quận Cầu Giấy", "set_my_location", "place"),
    # activity (1)
    ("báo cáo tổng hợp giờ sử dụng phần mềm máy tính bảy ngày qua", "activity_insights", "activity"),
    # iot (3)
    ("đo nhiệt độ và phần trăm độ ẩm trong phòng lúc này", "get_room_environment", "iot"),
    ("khởi chạy máy lạnh mức 25 độ trong vòng một giờ", "control_room_ac", "iot"),
    ("cài kịch bản tự chạy máy lạnh khi cảm biến phòng vượt 31 độ", "configure_climate_automation", "iot"),
    # camera (1)
    ("tắt webcam nhận diện của Alice ngay", "turn_off_webcam", "camera"),

    # --- 12 Future Domains (141 tools, 1 query per tool) ---
    # git_dev (12)
    ("kiểm tra git status xem những file nào đang sửa dở", "git_status", "git_dev"),
    ("xem thay đổi diff code chưa commit trong repo", "git_diff", "git_dev"),
    ("tạo một Git commit mới cho các thay đổi đã stage", "git_commit", "git_dev"),
    ("đẩy commit mới nhất lên remote Git", "git_push", "git_dev"),
    ("kéo code mới nhất từ nhánh remote về repository local", "git_pull", "git_dev"),
    ("chuyển sang nhánh develop trong kho mã nguồn", "git_checkout_branch", "git_dev"),
    ("liệt kê tất cả các nhánh Git đang tồn tại trong dự án", "git_list_branches", "git_dev"),
    ("lưu tạm code chưa commit vào git stash", "git_stash_changes", "git_dev"),
    ("xem nhật ký 10 commit gần nhất cùng tên tác giả", "git_log_history", "git_dev"),
    ("tạo pull request trên GitHub từ nhánh feature sang main", "git_create_pr", "git_dev"),
    ("xem danh sách các pull request đang chờ review trên GitHub", "git_list_prs", "git_dev"),
    ("gộp pull request đã được duyệt vào nhánh chính", "git_merge_pr", "git_dev"),
    # docker_ops (12)
    ("liệt kê các container Docker đang chạy trên máy", "docker_list_containers", "docker_ops"),
    ("bật khởi chạy một container Docker đang ở trạng thái dừng", "docker_start_container", "docker_ops"),
    ("dừng hoạt động container backend đang chạy trên Docker", "docker_stop_container", "docker_ops"),
    ("khởi động lại container redis bị treo", "docker_restart_container", "docker_ops"),
    ("xem log đầu ra của container postgres bị lỗi", "docker_container_logs", "docker_ops"),
    ("chạy docker compose up khởi động toàn bộ stack", "docker_compose_up", "docker_ops"),
    ("tắt và dọn sạch toàn bộ stack dịch vụ docker compose", "docker_compose_down", "docker_ops"),
    ("xem danh sách các Docker image đang lưu trữ cục bộ", "docker_list_images", "docker_ops"),
    ("dọn dẹp các Docker image thừa cho đỡ đầy ổ cứng", "docker_prune_unused", "docker_ops"),
    ("chạy lệnh kiểm tra biến môi trường bên trong container web", "docker_exec_command", "docker_ops"),
    ("kiểm tra các cổng mạng mà container Docker đang ánh xạ ra ngoài", "docker_inspect_ports", "docker_ops"),
    ("theo dõi lượng CPU và RAM mà từng container Docker đang dùng", "docker_stats_usage", "docker_ops"),
    # pdf_office (12)
    ("rút trích toàn bộ đoạn văn bản từ tập tin PDF hợp đồng", "pdf_extract_text", "pdf_office"),
    ("tóm tắt nội dung từ trang 10 đến trang 18 của tài liệu PDF", "pdf_summarize_pages", "pdf_office"),
    ("ghép ba file PDF báo cáo này thành một file duy nhất", "pdf_merge_files", "pdf_office"),
    ("tách từ trang 5 đến trang 12 của file PDF ra riêng", "pdf_split_pages", "pdf_office"),
    ("nén file PDF cho nhẹ lại để đính kèm gửi mail", "pdf_compress_size", "pdf_office"),
    ("chuyển tài liệu Word hợp đồng sang định dạng PDF", "docx_to_pdf", "pdf_office"),
    ("chuyển đổi tập tin PDF báo cáo sang file Word để chỉnh sửa", "pdf_to_docx", "pdf_office"),
    ("đọc dữ liệu bảng trong sheet DoanhThu của file Excel", "excel_read_sheet", "pdf_office"),
    ("lọc các dòng có giá trị lớn hơn 10 triệu trong bảng Excel", "excel_filter_rows", "pdf_office"),
    ("xuất dữ liệu bảng tính Excel sang tệp định dạng CSV", "excel_export_csv", "pdf_office"),
    ("lấy dàn ý tiêu đề các slide trong bài thuyết trình PowerPoint", "pptx_extract_outline", "pdf_office"),
    ("nhận dạng chữ tiếng Việt từ bản PDF chụp scan", "ocr_scanned_pdf", "pdf_office"),
    # notes_wiki (12)
    ("tạo một ghi chú mới lưu ý tưởng đề tài tốt nghiệp", "note_create", "notes_wiki"),
    ("nối thêm đoạn tổng kết vào cuối ghi chú cuộc họp hôm nay", "note_append", "notes_wiki"),
    ("tìm lại ghi chú cũ về cấu hình server Linux", "note_search", "notes_wiki"),
    ("mở đọc toàn bộ nội dung trong ghi chú kế hoạch quý 3", "note_read", "notes_wiki"),
    ("xoá bỏ ghi chú nháp cũ không cần lưu nữa", "note_delete", "notes_wiki"),
    ("xem danh sách những ghi chú tôi vừa chỉnh sửa tuần này", "note_list_recent", "notes_wiki"),
    ("gắn thêm thẻ #backend vào ghi chú thiết kế hệ thống", "note_tag_add", "notes_wiki"),
    ("tìm kiếm tài liệu hướng dẫn onboarding trong Notion", "notion_search_pages", "notes_wiki"),
    ("tạo trang tài liệu mới trong workspace Notion", "notion_create_page", "notes_wiki"),
    ("cập nhật trạng thái công việc trong bảng dự án Notion", "notion_update_status", "notes_wiki"),
    ("mở ghi chú hằng ngày hôm nay trên Obsidian", "obsidian_daily_note", "notes_wiki"),
    ("lưu biên bản cuộc họp sáng nay vào sổ tay", "meeting_minutes_save", "notes_wiki"),
    # music_spotify (12)
    ("phát bài See Tình trên ứng dụng Spotify", "spotify_play_track", "music_spotify"),
    ("bật playlist nhạc tập trung học bài trên Spotify", "spotify_play_playlist", "music_spotify"),
    ("tạm dừng hoặc phát tiếp bản nhạc đang chạy trên Spotify", "spotify_pause_resume", "music_spotify"),
    ("chuyển sang bài tiếp theo trong ứng dụng Spotify", "spotify_next_previous", "music_spotify"),
    ("thêm bài này vào hàng đợi phát tiếp theo của Spotify", "spotify_add_to_queue", "music_spotify"),
    ("thích bài hát đang nghe trên Spotify lưu vào mục Yêu thích", "spotify_like_current", "music_spotify"),
    ("bài nhạc nào đang phát trên Spotify thế", "spotify_current_track", "music_spotify"),
    ("tạo một playlist Spotify mới chuyên nhạc chạy bộ buổi sáng", "spotify_create_playlist", "music_spotify"),
    ("bật chế độ phát ngẫu nhiên các bài hát trên Spotify", "spotify_shuffle_repeat", "music_spotify"),
    ("giảm riêng âm lượng phát nhạc của ứng dụng Spotify xuống 40%", "spotify_set_volume", "music_spotify"),
    ("chuyển nhạc Spotify đang nghe từ laptop sang loa phòng khách", "spotify_switch_device", "music_spotify"),
    ("bật tập podcast mới nhất về khởi nghiệp", "podcast_play_episode", "music_spotify"),
    # smarthome_ext (12)
    ("tắt đèn trần phòng khách giúp tôi", "light_set_power", "smarthome_ext"),
    ("đổi đèn ngủ sang ánh sáng vàng ấm độ sáng 30 phần trăm", "light_set_brightness_color", "smarthome_ext"),
    ("kéo đóng rèm cửa sổ phòng ngủ lại", "curtain_control", "smarthome_ext"),
    ("bật quạt đứng phòng khách ở tốc độ gió mức 2", "fan_set_speed", "smarthome_ext"),
    ("xem chỉ số bụi mịn PM2.5 trên máy lọc không khí", "air_purifier_mode", "smarthome_ext"),
    ("ngắt điện ổ cắm thông minh nối với bàn là trong phòng", "smart_plug_toggle", "smarthome_ext"),
    ("kiểm tra cửa chính đã khoá thông minh an toàn chưa", "door_lock_status", "smarthome_ext"),
    ("cho robot hút bụi bắt đầu dọn dẹp phòng khách", "robot_vacuum_start", "smarthome_ext"),
    ("kích hoạt kịch bản đi ngủ cho toàn bộ nhà thông minh", "home_scene_activate", "smarthome_ext"),
    ("bật bình nóng lạnh nhà tắm và hẹn tự tắt sau 20 phút", "water_heater_schedule", "smarthome_ext"),
    ("xem báo cáo số điện năng tiêu thụ tháng này của thiết bị trong nhà", "energy_consumption_report", "smarthome_ext"),
    ("kiểm tra nhật ký cảm biến chuyển động ngoài sân đêm qua", "motion_sensor_history", "smarthome_ext"),
    # finance_budget (12)
    ("ghi khoản chi 85 nghìn tiền ăn trưa hôm nay", "expense_log", "finance_budget"),
    ("ghi nhận khoản thu nhập tiền thưởng dự án 15 triệu đồng", "income_log", "finance_budget"),
    ("tổng kết xem tháng này tôi đã tiêu bao nhiêu tiền rồi", "budget_monthly_summary", "finance_budget"),
    ("đặt hạn mức ngân sách ăn uống tháng này tối đa 5 triệu", "budget_set_limit", "finance_budget"),
    ("kiểm tra tháng này quỹ mua sắm còn được tiêu bao nhiêu nữa", "budget_check_remaining", "finance_budget"),
    ("đổi giúp tôi 250 đô la Mỹ sang tiền Việt Nam đồng", "currency_convert", "finance_budget"),
    ("xem giá vàng SJC hôm nay tăng hay giảm", "gold_price_lookup", "finance_budget"),
    ("tra cứu giá cổ phiếu FPT phiên hôm nay", "stock_quote_lookup", "finance_budget"),
    ("xem tỷ giá Bitcoin và Ethereum đang giao dịch ở mức nào", "crypto_price_lookup", "finance_budget"),
    ("liệt kê các hoá đơn tiền điện nước internet sắp đến hạn đóng", "bill_reminder_list", "finance_budget"),
    ("chia hoá đơn bữa ăn 1 triệu 2 cho 5 người mỗi người trả bao nhiêu", "split_bill_calculate", "finance_budget"),
    ("kiểm tra mục tiêu tiết kiệm mua laptop mới đã đạt bao nhiêu phần trăm", "savings_goal_progress", "finance_budget"),
    # translate_lang (11)
    ("dịch đoạn văn bản này từ tiếng Anh sang tiếng Việt", "translate_text", "translate_lang"),
    ("tra nghĩa và ví dụ của từ resilience trong từ điển", "dictionary_define", "translate_lang"),
    ("kiểm tra và sửa lỗi ngữ pháp tiếng Anh cho đoạn email này", "grammar_check_en", "translate_lang"),
    ("viết lại đoạn tin nhắn này theo văn phong trang trọng lịch sự hơn", "rewrite_tone_formal", "translate_lang"),
    ("hướng dẫn phiên âm IPA cách đọc từ entrepreneur", "pronunciation_guide", "translate_lang"),
    ("giải thích ý nghĩa thành ngữ break a leg dùng trong hoàn cảnh nào", "idiom_explain", "translate_lang"),
    ("lưu từ vựng mới vào bộ thẻ flashcard để ôn", "flashcard_add_vocab", "translate_lang"),
    ("lấy thẻ từ vựng tiếp theo trong bộ flashcard ra đố tôi nhớ nghĩa", "flashcard_quiz_next", "translate_lang"),
    ("đoạn văn bản lạ này được viết bằng ngôn ngữ nào vậy", "detect_language", "translate_lang"),
    ("tóm tắt bài báo tiếng Anh dài này sang tiếng Việt trong 5 dòng", "summarize_bilingual", "translate_lang"),
    ("phiên âm toàn bộ câu tiếng Anh này sang ký hiệu IPA chuẩn", "ipa_transcribe_sentence", "translate_lang"),
    # network_vpn (11)
    ("đo tốc độ mạng internet tải lên và tải xuống hiện tại", "net_speedtest", "network_vpn"),
    ("ping thử tới tên miền google.com xem độ trễ bao nhiêu", "net_ping_host", "network_vpn"),
    ("tra cứu bản ghi DNS loại A và MX của tên miền công ty", "net_dns_lookup", "network_vpn"),
    ("quét xem xung quanh có những mạng Wi-Fi nào bắt được", "wifi_list_networks", "network_vpn"),
    ("kết nối máy tính vào mạng Wi-Fi văn phòng tầng 5", "wifi_connect_network", "network_vpn"),
    ("bật kết nối VPN công ty để truy cập hệ thống nội bộ", "vpn_connect_profile", "network_vpn"),
    ("ngắt kết nối VPN chuyển về dùng mạng bình thường", "vpn_disconnect", "network_vpn"),
    ("kiểm tra xem VPN có đang kết nối và IP công khai là gì", "vpn_status", "network_vpn"),
    ("liệt kê các cổng TCP đang lắng nghe trên máy cục bộ", "net_open_ports", "network_vpn"),
    ("xoá bộ nhớ đệm DNS để sửa lỗi không vào được trang web", "net_flush_dns", "network_vpn"),
    ("chạy traceroute xem gói tin đi tới máy chủ Singapore tắc ở nút nào", "net_traceroute", "network_vpn"),
    # clipboard_files (12)
    ("tìm file báo cáo đuôi pdf trên ổ đĩa máy tính", "file_search_local", "clipboard_files"),
    ("liệt kê các tệp và thư mục con trong ổ D dự án", "file_list_directory", "clipboard_files"),
    ("đổi tên tệp bản nháp báo cáo thành phiên bản chính thức", "file_move_rename", "clipboard_files"),
    ("sao chép thư mục tài liệu sang ổ đĩa dự phòng", "file_copy_backup", "clipboard_files"),
    ("nén thư mục ảnh này thành một file ZIP cho gọn", "file_zip_compress", "clipboard_files"),
    ("giải nén file zip tài liệu vừa tải về vào thư mục đích", "file_unzip_extract", "clipboard_files"),
    ("tìm những file nặng nhất đang chiếm đầy ổ cứng để xoá bớt", "file_disk_largest", "clipboard_files"),
    ("xem danh sách các tệp vừa mới tải về nằm trong thư mục Downloads", "file_recent_downloads", "clipboard_files"),
    ("xem các đoạn chữ tôi vừa copy trong lịch sử clipboard", "clipboard_get_history", "clipboard_files"),
    ("sao chép đoạn mã token này vào bộ nhớ tạm clipboard", "clipboard_copy_text", "clipboard_files"),
    ("tính mã băm SHA256 của file bộ cài vừa tải xuống", "file_hash_checksum", "clipboard_files"),
    ("mở thư mục tài liệu hợp đồng trong cửa sổ File Explorer", "folder_open_explorer", "clipboard_files"),
    # comms_chat (11)
    ("kiểm tra tin nhắn chưa đọc trên các kênh Slack", "slack_list_unread", "comms_chat"),
    ("nhắn tin vào kênh engineering trên Slack báo đã deploy xong", "slack_send_message", "comms_chat"),
    ("tìm lại tin nhắn thảo luận cũ về bug Redis trên Slack", "slack_search_messages", "comms_chat"),
    ("đổi trạng thái trên Slack thành đang họp đến 16h", "slack_set_status", "comms_chat"),
    ("xem các đoạn chat mới nhất trên Microsoft Teams", "teams_list_chats", "comms_chat"),
    ("trả lời tin nhắn trong nhóm dự án trên Microsoft Teams", "teams_send_reply", "comms_chat"),
    ("mở tham gia cuộc họp Microsoft Teams sắp bắt đầu", "teams_join_meeting", "comms_chat"),
    ("gửi thông báo phát hành phiên bản mới lên kênh Discord", "discord_send_channel", "comms_chat"),
    ("xem có ai nhắc tên mình chưa đọc trên Discord không", "discord_unread_mentions", "comms_chat"),
    ("kiểm tra xem Zalo trên máy có tin nhắn mới nào chưa đọc không", "zalo_check_unread", "comms_chat"),
    ("mở phòng họp Zoom từ mã cuộc họp này", "meeting_zoom_launch", "comms_chat"),
    # security_vault (12)
    ("tạo giúp tôi một mật khẩu ngẫu nhiên thật mạnh dài 20 ký tự", "password_generate_strong", "security_vault"),
    ("tra cứu tên tài khoản đăng nhập dịch vụ lưu trong kho mật khẩu", "vault_lookup_entry", "security_vault"),
    ("lấy mã xác thực hai lớp 2FA cho tài khoản GitHub", "totp_get_code", "security_vault"),
    ("kiểm tra email của tôi có từng bị lộ trong vụ rò rỉ dữ liệu nào không", "breach_check_email", "security_vault"),
    ("quét đường link lạ này xem có phải web lừa đảo phishing không", "url_safety_scan", "security_vault"),
    ("mã hoá file hợp đồng nhạy cảm bằng AES mật khẩu", "file_encrypt_aes", "security_vault"),
    ("giải mã tệp tài liệu đã khoá AES bằng mật khẩu vừa nhập", "file_decrypt_aes", "security_vault"),
    ("kiểm tra chứng chỉ bảo mật SSL của trang web này còn hạn bao lâu", "ssl_cert_inspect", "security_vault"),
    ("liệt kê các khoá SSH đang lưu trong thư mục người dùng", "ssh_key_list", "security_vault"),
    ("dọn sạch bộ nhớ đệm và file tạm trình duyệt để bảo mật", "privacy_clear_temp", "security_vault"),
    ("kiểm tra chữ ký số nhà phát hành của tiến trình lạ đang chạy", "process_signature_check", "security_vault"),
    ("kiểm tra tường lửa Windows Defender có đang bật không", "firewall_status_check", "security_vault"),
]


# --------------------------------------------------------------------------- #
# Dataset assembly & strict exact + Jaccard leakage verification              #
# --------------------------------------------------------------------------- #

class _LexicalPassageMiner:
    """Pure-NumPy word + bigram + char 3-gram TF-IDF miner for catalog group & tool hard negatives."""

    def __init__(self, real_groups: Sequence[Dict[str, Any]], real_tools: Sequence[Dict[str, Any]]) -> None:
        self.group_names = [g["name"] for g in real_groups]
        self.tool_names = [t["name"] for t in real_tools]
        self.tool_idx = {t["name"]: i for i, t in enumerate(real_tools)}
        self.tool_groups = {t["name"]: t["group"] for t in real_tools}
        group_texts = [g["passage"] for g in real_groups]
        tool_texts = [t["passage"] for t in real_tools]
        corpus = group_texts + tool_texts
        df: Counter[str] = Counter()
        for doc in corpus:
            for tok in set(self._feats(doc)):
                df[tok] += 1
        keys = sorted(df.keys())
        self._vocab = {k: i for i, k in enumerate(keys)}
        n_docs = max(1, len(corpus))
        self._idf = np.array(
            [math.log((1.0 + n_docs) / (1.0 + df[k])) + 1.0 for k in keys],
            dtype=np.float32,
        )
        self._group_mat = self._encode(group_texts)
        self._tool_mat = self._encode(tool_texts)
        self._q_cache: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}

    @staticmethod
    def _feats(text: str) -> List[str]:
        norm = canonical_key(text)
        words = norm.split()
        out = list(words)
        out.extend(f"{words[i]}_{words[i+1]}" for i in range(len(words) - 1))
        pad = f" {norm} "
        out.extend(f"c:{pad[i:i+3]}" for i in range(max(0, len(pad) - 2)))
        return out

    def _encode(self, texts: Sequence[str]) -> np.ndarray:
        mat = np.zeros((len(texts), len(self._vocab)), dtype=np.float32)
        for i, txt in enumerate(texts):
            cnts = Counter(self._feats(txt))
            for tok, cnt in cnts.items():
                col = self._vocab.get(tok)
                if col is not None:
                    mat[i, col] = (1.0 + math.log(cnt)) * self._idf[col]
        norms = np.clip(np.linalg.norm(mat, axis=1, keepdims=True), a_min=1e-12, a_max=None)
        return mat / norms

    def _scores(self, query: str) -> Tuple[np.ndarray, np.ndarray]:
        cached = self._q_cache.get(query)
        if cached is not None:
            return cached
        # Fast sparse dot product without allocating full vocab vector!
        cnts = Counter(self._feats(query))
        cols: List[int] = []
        vals: List[float] = []
        for tok, cnt in cnts.items():
            col = self._vocab.get(tok)
            if col is not None:
                cols.append(col)
                vals.append((1.0 + math.log(cnt)) * float(self._idf[col]))
        if not cols:
            gs = np.zeros(len(self.group_names), dtype=np.float32)
            ts = np.zeros(len(self.tool_names), dtype=np.float32)
        else:
            v = np.asarray(vals, dtype=np.float32)
            v = v / max(float(np.linalg.norm(v)), 1e-12)
            gs = self._group_mat[:, cols] @ v
            ts = self._tool_mat[:, cols] @ v
        res = (gs, ts)
        self._q_cache[query] = res
        return res

    def mine_groups(
        self,
        query: str,
        pos_groups: Sequence[str],
        top_k: int = 3,
        allowed_groups: Optional[Set[str]] = None,
    ) -> List[str]:
        sims, _ = self._scores(query)
        pos_set = set(pos_groups)
        order = np.argsort(-sims)
        out: List[str] = []
        for idx in order:
            g = self.group_names[int(idx)]
            if g in pos_set:
                continue
            if allowed_groups is not None and g not in allowed_groups:
                continue
            out.append(g)
            if len(out) >= top_k:
                break
        return out

    def mine_tools(
        self,
        query: str,
        pos_groups: Sequence[str],
        pos_tools: Sequence[str],
        groups_by_name: Dict[str, List[str]],
        top_k: int = 4,
        allowed_groups: Optional[Set[str]] = None,
    ) -> List[str]:
        pos_t_set = set(pos_tools)
        _, sims = self._scores(query)
        order = np.argsort(-sims)

        siblings: List[str] = []
        for pg in pos_groups:
            if allowed_groups is not None and pg not in allowed_groups:
                continue
            sib_cands = [t for t in groups_by_name.get(pg, []) if t not in pos_t_set]
            sib_scored = sorted(
                sib_cands,
                key=lambda t: float(sims[self.tool_idx[t]]) if t in self.tool_idx else -1.0,
                reverse=True,
            )
            for s in sib_scored[:2]:
                if s not in siblings:
                    siblings.append(s)

        out: List[str] = list(siblings[:2])
        for idx in order:
            t = self.tool_names[int(idx)]
            tg = self.tool_groups[t]
            if t in pos_t_set or t in out:
                continue
            if allowed_groups is not None and tg not in allowed_groups:
                continue
            out.append(t)
            if len(out) >= top_k:
                break
        return out[:top_k]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _expand_template(
    template: str,
    rng: random.Random,
    n_variants: int,
    accept_fn: Optional[Callable[[str], bool]] = None,
) -> List[str]:
    slot_names = re.findall(r"\{([a-z_]+)\}", template)
    if not slot_names:
        return [template] if (accept_fn is None or accept_fn(template)) else []

    seen_local: Set[str] = set()
    outputs: List[str] = []
    max_attempts = max(n_variants * 16, 32)
    for _ in range(max_attempts):
        values = {name: rng.choice(_SLOTS[name]) for name in slot_names}
        rendered = template.format(**values)
        key = canonical_key(rendered)
        if key not in seen_local:
            seen_local.add(key)
            if accept_fn is not None and not accept_fn(rendered):
                continue
            outputs.append(rendered)
            if len(outputs) >= n_variants:
                break
    return outputs


def _hard_negs_for_v1_frozen(pos_groups: Sequence[str], explicit_negs: Sequence[str] = ()) -> List[str]:
    """Exact v1 hard_negative_groups builder so frozen v1 eval splits remain 100% byte-identical (Rule 2.1)."""
    pos_set = set(pos_groups)
    out: List[str] = []
    for g in explicit_negs:
        if g not in pos_set and g not in out:
            out.append(g)
    for pg in pos_groups:
        for cand in HARD_NEGATIVE_MAP_V1.get(pg, ()):
            if cand not in pos_set and cand not in out:
                out.append(cand)
    return out[:4]


def _hard_negs_for(
    pos_groups: Sequence[str],
    explicit_negs: Sequence[str] = (),
    allowed_groups: Optional[Set[str]] = None,
    max_negs: Optional[int] = None,
) -> List[str]:
    pos_set = set(pos_groups)
    cap = max_negs if max_negs is not None else max(4, 2 * max(1, len(pos_groups)))
    out: List[str] = []
    for g in explicit_negs:
        if g not in pos_set and g not in out and (allowed_groups is None or g == "general" or g in allowed_groups):
            out.append(g)
    for pg in pos_groups:
        for cand in HARD_NEGATIVE_MAP.get(pg, ()):
            if cand not in pos_set and cand not in out and (allowed_groups is None or cand in allowed_groups):
                out.append(cand)
    return out[:cap]


def _write_jsonl(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _max_cross_jaccard(
    rows_a: Sequence[Dict[str, Any]],
    rows_b: Sequence[Dict[str, Any]],
) -> Tuple[float, float, float]:
    """Return (max_combined, max_raw, max_stripped) across two row collections."""
    raw_a = [token_set(r["query"]) for r in rows_a]
    raw_b = [token_set(r["query"]) for r in rows_b]
    str_a = [token_set(strip_aug_affixes(r["query"])) for r in rows_a]
    str_b = [token_set(strip_aug_affixes(r["query"])) for r in rows_b]
    best_raw = 0.0
    best_str = 0.0
    for ia in range(len(rows_a)):
        ta_r, ta_s = raw_a[ia], str_a[ia]
        for ib in range(len(rows_b)):
            jr = jaccard_sim(ta_r, raw_b[ib])
            js = jaccard_sim(ta_s, str_b[ib])
            if jr > best_raw:
                best_raw = jr
            if js > best_str:
                best_str = js
    return (round(max(best_raw, best_str), 4), round(best_raw, 4), round(best_str, 4))


def _matches_holdout_lexicon(query: str, holdout_set: Set[str]) -> Dict[str, List[str]]:
    norm = canonical_key(query)
    hits: Dict[str, List[str]] = {}
    for dom in sorted(holdout_set):
        kws = _GROUP_DOMAIN_LEXICON.get(dom, ())
        matched = [kw for kw in kws if re.search(rf"\b{re.escape(canonical_key(kw))}\b", norm)]
        if matched:
            hits[dom] = matched
    return hits


def filter_holdout_train_rows(
    train_rows: Sequence[Dict[str, Any]],
    holdout_groups: Sequence[str],
    groups_by_name: Dict[str, List[str]],
    miner: _LexicalPassageMiner,
    split_name: str = "train_holdout_unseen",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """3-layer non-Goodhart holdout filter + hard-negative replenishment."""
    holdout_set = set(holdout_groups)
    seen_groups = set(groups_by_name.keys()) - holdout_set
    clean_rows: List[Dict[str, Any]] = []
    removed_log: List[Dict[str, Any]] = []

    for r in train_rows:
        pos_overlap = sorted(set(r.get("positive_groups", [])) & holdout_set)
        if pos_overlap:
            removed_log.append({"id": r["id"], "reason": "positive_group_holdout", "domains": pos_overlap})
            continue
        orig_hng = r.get("hard_negative_groups", [])
        if not r.get("positive_groups") and (set(orig_hng) & holdout_set):
            removed_log.append({
                "id": r["id"],
                "reason": "general_near_miss_targets_holdout",
                "domains": sorted(set(orig_hng) & holdout_set),
            })
            continue
        lex_hits = _matches_holdout_lexicon(r["query"], holdout_set)
        if not r.get("positive_groups") and lex_hits:
            removed_log.append({
                "id": r["id"],
                "reason": "general_holdout_domain_lexicon",
                "matched": lex_hits,
            })
            continue
        holdout_tools = {t for g in holdout_set for t in groups_by_name.get(g, [])}
        if set(r.get("positive_tools", [])) & holdout_tools:
            removed_log.append({"id": r["id"], "reason": "positive_tool_holdout"})
            continue

        rc = dict(r)
        kept_explicit = [g for g in orig_hng if g not in holdout_set]
        if rc.get("positive_groups"):
            rc["hard_negative_groups"] = _hard_negs_for(
                rc["positive_groups"], kept_explicit, allowed_groups=seen_groups
            )
            mined_g = miner.mine_groups(rc["query"], rc["positive_groups"], top_k=3, allowed_groups=seen_groups)
            rc["mined_lexical_hard_negative_groups"] = mined_g
            if rc.get("positive_tools"):
                rc["hard_negative_tools"] = miner.mine_tools(
                    rc["query"], rc["positive_groups"], rc["positive_tools"],
                    groups_by_name, top_k=4, allowed_groups=seen_groups,
                )
        else:
            rc["hard_negative_groups"] = kept_explicit or miner.mine_groups(
                rc["query"], [], top_k=2, allowed_groups=seen_groups
            )
            rc["mined_lexical_hard_negative_groups"] = miner.mine_groups(
                rc["query"], [], top_k=3, allowed_groups=seen_groups
            )
        rc["split"] = split_name
        clean_rows.append(rc)

    return clean_rows, removed_log


def _build_passage_perturbations_spec(real_groups: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Generate 4 deterministic passage perturbation suites for F8 unseen robustness testing."""
    from agent.semantic_encoder import format_group_passage
    paraphrase_swaps = [
        ("quản lý", "điều phối"), ("kiểm tra", "xem xét"), ("ứng dụng", "phần mềm"),
        ("tìm kiếm", "tra cứu"), ("thông tin", "dữ liệu"), ("thiết bị", "đồ điện"),
        ("màn hình", "khung hiển thị"), ("lịch nhắc", "lời hẹn giờ"),
    ]
    suites: Dict[str, List[Dict[str, Any]]] = {
        "1_paraphrased_hint": [],
        "2_reversed_tool_order": [],
        "3_anonymized_group_alias": [],
        "4_distractor_clause_appended": [],
    }
    for idx, g in enumerate(real_groups):
        gname = g["name"]
        hint = g["router_hint"]
        phint = hint
        for src, dst in paraphrase_swaps:
            phint = re.sub(src, dst, phint, flags=re.IGNORECASE)
        briefs = [f"{t}: công cụ thuộc nhóm {gname}" for t in g["tools"]]
        suites["1_paraphrased_hint"].append({
            "name": gname,
            "passage": format_group_passage(gname, phint, briefs),
        })
        suites["2_reversed_tool_order"].append({
            "name": gname,
            "passage": format_group_passage(gname, hint, list(reversed(briefs))),
        })
        alias = f"feature_slot_{idx+1:02d}"
        suites["3_anonymized_group_alias"].append({
            "name": gname,
            "alias": alias,
            "passage": format_group_passage(alias, phint, briefs),
        })
        distractor = f"{hint}; lưu ý hỗ trợ tương tác giọng nói tiếng Việt tự nhiên hằng ngày"
        suites["4_distractor_clause_appended"].append({
            "name": gname,
            "passage": format_group_passage(gname, distractor, briefs),
        })
    return {
        "status": "READY_FOR_LOCAL_MODEL (CANNOT-VERIFY scores without neural encoder)",
        "perturbation_suites": suites,
    }


def build_all(
    output_dir: Path = DATA_DIR_V2,
    seed: int = 42,
    extra_train_v2: Optional[Sequence[Dict[str, Any]]] = None,
    extra_eval_splits: Optional[Dict[str, Sequence[Dict[str, Any]]]] = None,
    include_v2_default: bool = True,
) -> Dict[str, Any]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    if include_v2_default and extra_train_v2 is None:
        from v2_train_data import load_train_v2_rows
        extra_train_v2 = load_train_v2_rows()

    # 1. Export catalogs (real 59 tools + scale 200 tools)
    real_groups, real_tools = load_real_catalog()
    scale_groups, scale_tools = load_scale_200_catalog()

    (output_dir / "catalog_groups.json").write_text(
        json.dumps(real_groups, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "catalog_tools.json").write_text(
        json.dumps(real_tools, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "catalog_scale_200.json").write_text(
        json.dumps({"groups": scale_groups, "tools": scale_tools}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    valid_group_names = {g["name"] for g in real_groups}
    valid_tool_names = {t["name"] for t in real_tools}
    groups_by_name_tools = {g["name"]: list(g["tools"]) for g in real_groups}
    miner = _LexicalPassageMiner(real_groups, real_tools)

    # 2. Export held-out `evals/cases.py` (FROZEN v1 byte-identical per Rule 2.1)
    evals_rows: List[Dict[str, Any]] = []
    for c in ALL_CASES:
        case_name = c.get("case")
        pos_groups = [] if (not case_name or case_name == "general") else [case_name]
        evals_rows.append({
            "id": c["id"],
            "query": c["text"],
            "positive_groups": pos_groups,
            "positive_tools": list(c.get("expect") or []),
            "hard_negative_groups": _hard_negs_for_v1_frozen(pos_groups),
            "category": "eval_general" if not pos_groups else "eval_case",
            "split": "evals_cases",
        })

    # 3. Build FROZEN v1 TEST_SEEN, TEST_UNSEEN, SCALE_200 (byte-identical to v1), and clean VAL (Rule 2.1)
    test_seen_rows: List[Dict[str, Any]] = []
    for idx, item in enumerate(TEST_SEEN_SAMPLES):
        pos_g = list(item["positive_groups"])
        test_seen_rows.append({
            "id": f"test-{idx+1:03d}",
            "query": item["query"],
            "positive_groups": pos_g,
            "positive_tools": list(item["positive_tools"]),
            "hard_negative_groups": _hard_negs_for_v1_frozen(pos_g),
            "category": item["category"],
            "split": "test_seen",
        })

    test_unseen_rows: List[Dict[str, Any]] = []
    for idx, item in enumerate(UNSEEN_TEST_SAMPLES):
        pos_g = list(item["positive_groups"])
        test_unseen_rows.append({
            "id": f"unseen-{idx+1:03d}",
            "query": item["query"],
            "positive_groups": pos_g,
            "positive_tools": list(item["positive_tools"]),
            "hard_negative_groups": _hard_negs_for_v1_frozen(pos_g),
            "category": item["category"],
            "split": "test_unseen_features",
        })

    scale_tool_map = {t["name"]: t["group"] for t in scale_tools}
    scale_200_rows: List[Dict[str, Any]] = []
    for idx, (q, tname, gname) in enumerate(SCALE_200_TEST_QUERIES):
        assert tname in scale_tool_map, f"Scale-200 tool missing: {tname}"
        assert scale_tool_map[tname] == gname, f"Group mismatch for {tname}: {gname}"
        scale_200_rows.append({
            "id": f"s200-{idx+1:03d}",
            "query": q,
            "positive_tools": [tname],
            "positive_groups": [gname],
            "is_real_tool": tname in valid_tool_names,
            "split": "test_scale_200",
        })
    assert len({r["positive_tools"][0] for r in scale_200_rows}) == 200, (
        "test_scale_200 must cover all 200 unique tools!"
    )

    frozen_test_splits: Dict[str, List[Dict[str, Any]]] = {
        "test_seen": test_seen_rows,
        "test_unseen_features": test_unseen_rows,
        "evals_cases": evals_rows,
        "test_scale_200": scale_200_rows,
    }

    # Build VAL and remove ONLY rows that are near-duplicates (>=0.55 raw or stripped) of frozen test splits (Rule 2.1)
    val_rows: List[Dict[str, Any]] = []
    val_removed_near_dups: List[Dict[str, Any]] = []
    for idx, item in enumerate(VAL_SAMPLES):
        vid = f"val-{idx+1:03d}"
        vq = item["query"]
        pos_g = list(item["positive_groups"])
        vk_raw = canonical_key(vq)
        vk_str = canonical_key(strip_aug_affixes(vq))

        hit_record: Optional[Dict[str, Any]] = None
        for ts_name, ts_rows in frozen_test_splits.items():
            for tr in ts_rows:
                tk_raw = canonical_key(tr["query"])
                tk_str = canonical_key(strip_aug_affixes(tr["query"]))
                max_j, raw_j, str_j = max_pair_jaccard(vq, tr["query"])
                if vk_raw == tk_raw or (vk_str and vk_str == tk_str) or max_j >= JACCARD_THRESHOLD:
                    hit_record = {
                        "id": vid,
                        "positive_groups": pos_g,
                        "matched_split": ts_name,
                        "matched_id": tr["id"],
                        "jaccard_raw": round(raw_j, 4),
                        "jaccard_stripped": round(str_j, 4),
                        "max_jaccard": round(max_j, 4),
                        "reason": "val_near_dup_with_frozen_test_rule_2_1",
                    }
                    break
            if hit_record is not None:
                break

        if hit_record is not None:
            val_removed_near_dups.append(hit_record)
            continue

        val_rows.append({
            "id": vid,
            "query": vq,
            "positive_groups": pos_g,
            "positive_tools": list(item["positive_tools"]),
            "hard_negative_groups": _hard_negs_for_v1_frozen(pos_g),
            "category": item["category"],
            "split": "val",
        })

    # Collect all eval split keys + token sets (raw & stripped) including Critic's firewall-ingested test_v2
    test_v2_ingest_report: Dict[str, Any] = {}
    if include_v2_default and extra_eval_splits is None:
        from v2_ingest_guard import ingest_critic_test_v2
        all_scale_group_names = {g["name"] for g in scale_groups}
        tool_to_group_all = {t["name"]: t["group"] for t in scale_tools}
        extra_eval_splits, test_v2_ingest_report = ingest_critic_test_v2(
            eval_v1_splits={"val": val_rows, **frozen_test_splits},
            valid_group_names=all_scale_group_names,
            tool_to_group=tool_to_group_all,
            canonical_key_fn=canonical_key,
            strip_aug_fn=strip_aug_affixes,
            max_pair_jaccard_fn=max_pair_jaccard,
            jaccard_threshold=JACCARD_THRESHOLD,
        )

    eval_splits: Dict[str, List[Dict[str, Any]]] = {
        "val": val_rows,
        **frozen_test_splits,
    }
    if extra_eval_splits:
        for es_name, es_rows in extra_eval_splits.items():
            if es_rows:
                eval_splits[es_name] = list(es_rows)

    eval_index: List[Tuple[str, str, str, str, Set[str], Set[str]]] = []
    for es_name, srows in eval_splits.items():
        for r in srows:
            rq = r["query"]
            rk_raw = canonical_key(rq)
            rk_str = canonical_key(strip_aug_affixes(rq))
            eval_index.append((
                es_name,
                str(r.get("id", "")),
                rk_raw,
                rk_str,
                token_set(rq),
                token_set(strip_aug_affixes(rq)),
            ))

    def _find_eval_collision(candidate_text: str) -> Optional[Dict[str, Any]]:
        ck_raw = canonical_key(candidate_text)
        ck_str = canonical_key(strip_aug_affixes(candidate_text))
        ct_raw = token_set(candidate_text)
        ct_str = token_set(strip_aug_affixes(candidate_text))
        if not ck_raw:
            return {"reason": "empty_canonical_key", "matched_split": None, "matched_id": None, "score": 1.0}
        for es_name, eid, rk_raw, rk_str, rt_raw, rt_str in eval_index:
            if ck_raw == rk_raw or (ck_str and ck_str == rk_str):
                return {"reason": "eval_exact_overlap", "matched_split": es_name, "matched_id": eid, "score": 1.0}
            jr = jaccard_sim(ct_raw, rt_raw)
            js = jaccard_sim(ct_str, rt_str) if (ct_str and rt_str) else 0.0
            mj = max(jr, js)
            if mj >= JACCARD_THRESHOLD:
                return {
                    "reason": "eval_jaccard_ge_0.55",
                    "matched_split": es_name,
                    "matched_id": eid,
                    "score": round(mj, 4),
                    "jaccard_raw": round(jr, 4),
                    "jaccard_stripped": round(js, 4),
                }
        return None

    # 4. Build balanced TRAIN set (strictly leak-free raw & stripped, logged guard drops, 59/59 tools >=5)
    train_rows: List[Dict[str, Any]] = []
    seen_train_exact: Set[str] = set()
    train_dropped_by_guard: List[Dict[str, Any]] = []

    def _add_train(
        query: str,
        pos_groups: List[str],
        pos_tools: List[str],
        hard_negs: List[str],
        category: str,
        *,
        dataset_version: str = "v1",
        synthetic: Optional[bool] = None,
        author: Optional[str] = None,
        explicit_id: Optional[str] = None,
        explicit_hard_tools: Optional[Sequence[str]] = None,
    ) -> bool:
        cleaned = query.strip()
        exact_key = re.sub(r"\s+", " ", cleaned.lower()).strip()
        stripped_exact = canonical_key(strip_aug_affixes(cleaned))
        if not exact_key or exact_key in seen_train_exact or (stripped_exact and f"s:{stripped_exact}" in seen_train_exact):
            train_dropped_by_guard.append({
                "candidate_id": explicit_id or f"cand-{len(train_dropped_by_guard)+1:04d}",
                "category": category,
                "positive_groups": list(pos_groups),
                "dataset_version": dataset_version,
                "reason": "train_internal_duplicate",
                "matched_split": "train",
                "matched_id": None,
                "score": 1.0,
            })
            return False

        collision = _find_eval_collision(cleaned)
        if collision is not None:
            train_dropped_by_guard.append({
                "candidate_id": explicit_id or f"cand-{len(train_dropped_by_guard)+1:04d}",
                "category": category,
                "positive_groups": list(pos_groups),
                "dataset_version": dataset_version,
                **collision,
            })
            return False

        seen_train_exact.add(exact_key)
        if stripped_exact:
            seen_train_exact.add(f"s:{stripped_exact}")

        clean_pos_tools = [t for t in pos_tools if t in valid_tool_names]
        mined_g = miner.mine_groups(cleaned, pos_groups, top_k=3)
        if explicit_hard_tools:
            h_tools = [t for t in explicit_hard_tools if t in valid_tool_names and t not in clean_pos_tools]
        elif clean_pos_tools:
            h_tools = miner.mine_tools(cleaned, pos_groups, clean_pos_tools, groups_by_name_tools, top_k=4)
        else:
            h_tools = []

        row_obj: Dict[str, Any] = {
            "id": explicit_id or f"tr-{len(train_rows)+1:04d}",
            "query": cleaned,
            "positive_groups": list(pos_groups),
            "positive_tools": clean_pos_tools,
            "hard_negative_groups": _hard_negs_for(pos_groups, hard_negs),
            "mined_lexical_hard_negative_groups": mined_g,
            "hard_negative_tools": h_tools,
            "category": category,
            "split": "train",
            "dataset_version": dataset_version,
        }
        if synthetic is not None:
            row_obj["synthetic"] = bool(synthetic)
        if author is not None:
            row_obj["author"] = str(author)
        train_rows.append(row_obj)
        return True

    def _running_tool_counts() -> Counter[str]:
        return Counter(t for r in train_rows for t in r["positive_tools"])

    for group_name, templates in TRAIN_TEMPLATES.items():
        assert group_name in valid_group_names, f"Unknown group {group_name}"
        assert len(templates) >= 15, f"Group {group_name} has only {len(templates)} templates (< 15)"
        group_clean_queries: List[Tuple[str, List[str], List[str], int]] = []

        for tpl_idx, (tpl, pos_tools, explicit_negs) in enumerate(templates):
            assert group_name not in explicit_negs, f"Self hard-neg in {group_name}: {tpl}"
            has_slot = "{" in tpl
            tpl_rng = _seeded_rng(seed, "tpl_expand", group_name, tpl)
            variants = _expand_template(
                tpl,
                tpl_rng,
                n_variants=3 if has_slot else 1,
                accept_fn=lambda cand: _find_eval_collision(cand) is None,
            )
            for v_idx, v in enumerate(variants):
                wrap_rng = _seeded_rng(seed, "tpl_wrap", group_name, tpl, str(v_idx))
                wrapped = _maybe_wrap_polite_affixes(v, wrap_rng)
                text = wrapped if _find_eval_collision(wrapped) is None else v
                if _add_train(text, [group_name], pos_tools, explicit_negs, "single", dataset_version="v1"):
                    group_clean_queries.append((v, pos_tools, explicit_negs, tpl_idx))

        # Add realistic ASR-noisy variants while keeping inflation (single+asr)/templates <= 3.5x
        max_asr_allowed = int(len(templates) * 3.4) - len(group_clean_queries)
        n_asr = max(6, min(max_asr_allowed, max(8, len(templates) // 2 + 3)))
        asr_group_rng = _seeded_rng(seed, "asr_order", group_name)
        cur_tc = _running_tool_counts()

        def _rarity_key(item: Tuple[str, List[str], List[str], int]) -> Tuple[int, float]:
            _, ptools, _, _ = item
            min_c = min((cur_tc[t] for t in ptools if t in valid_tool_names), default=999)
            priority_tier = 0 if min_c < 6 else 1
            return (priority_tier, asr_group_rng.random())

        ordered_clean = sorted(group_clean_queries, key=_rarity_key)
        added_asr = 0
        for base_q, pos_tools, explicit_negs, tpl_idx in ordered_clean:
            if added_asr >= n_asr:
                break
            placed = False
            for attempt in range(4):
                noise_rng = _seeded_rng(seed, "asr_noise", group_name, str(tpl_idx), base_q, str(attempt))
                noisy = apply_asr_noise(base_q, noise_rng)
                if _add_train(noisy, [group_name], pos_tools, explicit_negs, "asr_noisy", dataset_version="v1"):
                    added_asr += 1
                    for pt in pos_tools:
                        cur_tc[pt] += 1
                    placed = True
                    break
            if not placed and min((cur_tc[t] for t in pos_tools if t in valid_tool_names), default=999) < 5:
                fallback_noisy = f"ừm {strip_accents(base_q).lower()}"
                if _add_train(fallback_noisy, [group_name], pos_tools, explicit_negs, "asr_noisy", dataset_version="v1"):
                    added_asr += 1
                    for pt in pos_tools:
                        cur_tc[pt] += 1

    # Multi-intent train samples (with per-item SHA-256 RNG)
    for mi_idx, (q, pos_g, pos_tools, hard_negs) in enumerate(MULTI_INTENT_TRAIN):
        assert len(pos_g) >= 2, f"Multi-intent sample must have >=2 groups: {q}"
        _add_train(q, pos_g, pos_tools, hard_negs, "multi_intent", dataset_version="v1")
        mi_rng = _seeded_rng(seed, "multi_intent", str(mi_idx), q)
        if mi_rng.random() < 0.5:
            _add_train(apply_asr_noise(q, mi_rng), pos_g, pos_tools, hard_negs, "multi_intent_asr", dataset_version="v1")

    # General (no-tool) train samples: plain chitchat + near-miss domain-keyword negatives
    for q in GENERAL_TRAIN:
        _add_train(q, [], [], [], "general", dataset_version="v1")
    for nm_idx, (q, hard_negs) in enumerate(GENERAL_NEAR_MISS_TRAIN):
        _add_train(q, [], [], hard_negs, "general_near_miss", dataset_version="v1")
        nm_rng = _seeded_rng(seed, "general_nm", str(nm_idx), q)
        if nm_rng.random() < 0.20:
            _add_train(apply_asr_noise(q, nm_rng), [], [], hard_negs, "general_near_miss_asr", dataset_version="v1")

    # Final coverage safeguard for thin v1 tools (e.g., browser_list_tabs has only 4 distinct clean templates)
    cur_tc_post = _running_tool_counts()
    for group_name, templates in TRAIN_TEMPLATES.items():
        for tpl_idx, (tpl, pos_tools, explicit_negs) in enumerate(templates):
            thin = [t for t in pos_tools if t in valid_tool_names and cur_tc_post[t] < 5]
            if not thin:
                continue
            for fill_idx, filler in enumerate(("ờ ờ ", "à ", "ừm ")):
                cand_rng = _seeded_rng(seed, "thin_boost", group_name, tpl, str(fill_idx))
                expanded = _expand_template(tpl, cand_rng, n_variants=1)
                if not expanded:
                    continue
                boost_q = f"{filler}{strip_accents(expanded[0]).lower()}".strip()
                if _add_train(boost_q, [group_name], pos_tools, explicit_negs, "asr_noisy", dataset_version="v1"):
                    for pt in pos_tools:
                        cur_tc_post[pt] += 1
                    if all(cur_tc_post[t] >= 5 for t in thin):
                        break

    # Append optional Wave 3A-2 v2 train rows (passing through the EXACT SAME strict guard!)
    if extra_train_v2:
        for v2_row in extra_train_v2:
            _add_train(
                v2_row["query"],
                list(v2_row.get("positive_groups", [])),
                list(v2_row.get("positive_tools", [])),
                list(v2_row.get("hard_negative_groups", [])),
                str(v2_row.get("category", "v2_added")),
                dataset_version=str(v2_row.get("dataset_version", "v2")),
                synthetic=bool(v2_row.get("synthetic", True)),
                author=str(v2_row.get("author", "finalizer")),
                explicit_id=v2_row.get("id"),
                explicit_hard_tools=v2_row.get("hard_negative_tools"),
            )

    shuffle_rng = _seeded_rng(seed, "final_train_shuffle")
    shuffle_rng.shuffle(train_rows)

    # 5. Build Open-Set Unseen-Feature Holdout train split + >=4 Leave-Group-Out folds (0% contamination!)
    train_holdout_unseen_clean, holdout_removed_log = filter_holdout_train_rows(
        train_rows, UNSEEN_HOLDOUT_GROUPS, groups_by_name_tools, miner, split_name="train_holdout_unseen"
    )

    folds_dir = output_dir / "folds"
    folds_summary: Dict[str, Any] = {}
    all_eval_pool_for_folds = val_rows + test_seen_rows + test_unseen_rows + evals_rows
    for fold_name, h_groups in LGO_FOLDS.items():
        h_set = set(h_groups)
        f_dir = folds_dir / fold_name
        f_train, f_removed = filter_holdout_train_rows(
            train_rows, h_groups, groups_by_name_tools, miner, split_name=f"{fold_name}_train"
        )
        f_val_seen = [r for r in val_rows if not (set(r["positive_groups"]) & h_set) and not _matches_holdout_lexicon(r["query"], h_set)]
        seen_unseen_keys: Set[str] = set()
        f_test_unseen: List[Dict[str, Any]] = []
        for r in all_eval_pool_for_folds:
            if set(r["positive_groups"]) & h_set:
                ck = canonical_key(r["query"])
                if ck not in seen_unseen_keys:
                    seen_unseen_keys.add(ck)
                    f_test_unseen.append(dict(r))
        _write_jsonl(f_dir / "train_holdout.jsonl", f_train)
        _write_jsonl(f_dir / "val_seen_only.jsonl", f_val_seen)
        _write_jsonl(f_dir / "test_unseen_fold.jsonl", f_test_unseen)
        fold_meta = {
            "fold": fold_name,
            "holdout_groups": list(h_groups),
            "n_train_holdout": len(f_train),
            "n_removed_from_train": len(f_removed),
            "n_val_seen_only": len(f_val_seen),
            "n_test_unseen_fold": len(f_test_unseen),
        }
        (f_dir / "fold_meta.json").write_text(json.dumps(fold_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        folds_summary[fold_name] = fold_meta

    perturb_path = folds_dir / "passage_perturbations.json"
    perturb_path.write_text(
        json.dumps(_build_passage_perturbations_spec(real_groups), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 6. Strict Leakage & Quality Assertions (raw AND stripped!)
    train_keys_raw = {canonical_key(r["query"]) for r in train_rows if canonical_key(r["query"])}
    train_keys_str = {canonical_key(strip_aug_affixes(r["query"])) for r in train_rows if canonical_key(strip_aug_affixes(r["query"]))}
    leakage_checks: Dict[str, Any] = {}
    for sname, srows in eval_splits.items():
        skeys_raw = {canonical_key(r["query"]) for r in srows if canonical_key(r["query"])}
        skeys_str = {canonical_key(strip_aug_affixes(r["query"])) for r in srows if canonical_key(strip_aug_affixes(r["query"]))}
        exact_ov = len(train_keys_raw & skeys_raw) + len(train_keys_str & skeys_str)
        max_comb, max_raw, max_str = _max_cross_jaccard(train_rows, srows)
        assert exact_ov == 0, f"Exact leakage: train vs {sname} ({exact_ov})"
        assert max_comb < JACCARD_THRESHOLD, (
            f"Jaccard leakage (raw={max_raw}, stripped={max_str}): train vs {sname} ({max_comb})"
        )
        leakage_checks[f"train_vs_{sname}_exact_overlap"] = exact_ov
        leakage_checks[f"train_vs_{sname}_max_jaccard"] = max_comb
        leakage_checks[f"train_vs_{sname}_max_jaccard_raw"] = max_raw
        leakage_checks[f"train_vs_{sname}_max_jaccard_stripped"] = max_str

    # Pairwise cross-eval checks: val vs all tests MUST be < 0.55; frozen test vs frozen test logged under Rule 2.1
    frozen_v1_locked_collisions: List[Dict[str, Any]] = []
    eval_names = list(eval_splits.keys())
    for i in range(len(eval_names)):
        for j in range(i + 1, len(eval_names)):
            sa, sb = eval_names[i], eval_names[j]
            ka = {canonical_key(r["query"]) for r in eval_splits[sa] if canonical_key(r["query"])}
            kb = {canonical_key(r["query"]) for r in eval_splits[sb] if canonical_key(r["query"])}
            ov = len(ka & kb)
            max_comb, max_raw, max_str = _max_cross_jaccard(eval_splits[sa], eval_splits[sb])
            leakage_checks[f"{sa}_vs_{sb}_exact_overlap"] = ov
            leakage_checks[f"{sa}_vs_{sb}_max_jaccard"] = max_comb
            if "val" in (sa, sb):
                assert ov == 0, f"Exact overlap between {sa} and {sb}: {ov}"
                assert max_comb < JACCARD_THRESHOLD, f"Val Jaccard leakage {sa} vs {sb}: {max_comb}"
            elif sa in frozen_test_splits and sb in frozen_test_splits and (ov > 0 or max_comb >= JACCARD_THRESHOLD):
                for ra in eval_splits[sa]:
                    for rb in eval_splits[sb]:
                        mj, jr, js = max_pair_jaccard(ra["query"], rb["query"])
                        if mj >= JACCARD_THRESHOLD or canonical_key(ra["query"]) == canonical_key(rb["query"]):
                            frozen_v1_locked_collisions.append({
                                "pair": f"{sa}_vs_{sb}",
                                "id_a": ra["id"],
                                "id_b": rb["id"],
                                "jaccard_raw": round(jr, 4),
                                "jaccard_stripped": round(js, 4),
                                "status": "NOT MET (bị khoá bởi 2.1)",
                            })

    # Verify 0 double-'giúp' broken sentences in train
    double_giup = [
        r["id"] for r in train_rows
        if r["query"].lower().count("giúp tôi") >= 2
        or r["query"].lower().count("giúp mình") >= 2
        or ("giúp tôi" in r["query"].lower() and "giúp mình" in r["query"].lower())
    ]
    assert not double_giup, f"Broken double-giúp sentences in train: {double_giup}"

    # Verify 0 holdout contamination in train_holdout_unseen
    for r in train_holdout_unseen_clean:
        assert not (set(r["positive_groups"]) & set(UNSEEN_HOLDOUT_GROUPS))
        assert not (set(r["hard_negative_groups"]) & set(UNSEEN_HOLDOUT_GROUPS))
        if not r["positive_groups"]:
            assert not _matches_holdout_lexicon(r["query"], set(UNSEEN_HOLDOUT_GROUPS)), (
                f"Holdout lexicon leaked in general row {r['id']}"
            )

    # Verify real tool coverage >= 5 across ALL 59 real tools in train (NEVER loosen!)
    tool_counts = Counter(t for r in train_rows for t in r["positive_tools"])
    missing_tools = sorted(valid_tool_names - set(tool_counts.keys()))
    assert not missing_tools, f"Missing tools in train: {missing_tools}"
    min_tool_count = min(tool_counts[t] for t in valid_tool_names)
    assert min_tool_count >= 5, (
        f"Minimum real tool count in train is {min_tool_count} (< 5): "
        f"{[(t, tool_counts[t]) for t in sorted(valid_tool_names) if tool_counts[t] < 5]}"
    )

    # Verify slot inflation <= 3.5x across all 13 groups on v1 template-expanded rows
    inflation_by_group: Dict[str, float] = {}
    for gname, templates in TRAIN_TEMPLATES.items():
        n_rows_g = sum(
            1 for r in train_rows
            if r.get("dataset_version", "v1") == "v1"
            and r["positive_groups"] == [gname]
            and r["category"] in ("single", "asr_noisy")
        )
        inf = round(n_rows_g / len(templates), 2)
        assert inf <= 3.5, f"Group {gname} slot inflation {inf}x > 3.5x"
        inflation_by_group[gname] = inf

    # Verify ASR diacritic retention >= 70%
    asr_rows = [r for r in train_rows + val_rows + test_seen_rows if "asr_noisy" in r.get("category", "")]
    asr_diacritic_ratio = round(
        sum(1 for r in asr_rows if has_vietnamese_diacritics(r["query"])) / max(1, len(asr_rows)), 4
    )
    assert asr_diacritic_ratio >= 0.70, f"ASR diacritic retention {asr_diacritic_ratio} < 0.70"

    # 7. Write all JSONL files + summary statistics + SHA-256 hashes
    written_files = [
        "train.jsonl",
        "train_holdout_unseen.jsonl",
        "val.jsonl",
        "test_seen.jsonl",
        "test_unseen_features.jsonl",
        "evals_cases.jsonl",
        "test_scale_200.jsonl",
    ]
    _write_jsonl(output_dir / "train.jsonl", train_rows)
    _write_jsonl(output_dir / "train_holdout_unseen.jsonl", train_holdout_unseen_clean)
    _write_jsonl(output_dir / "val.jsonl", val_rows)
    _write_jsonl(output_dir / "test_seen.jsonl", test_seen_rows)
    _write_jsonl(output_dir / "test_unseen_features.jsonl", test_unseen_rows)
    _write_jsonl(output_dir / "evals_cases.jsonl", evals_rows)
    _write_jsonl(output_dir / "test_scale_200.jsonl", scale_200_rows)

    if extra_eval_splits:
        for es_name, es_rows in extra_eval_splits.items():
            if es_rows:
                fname = f"{es_name}.jsonl"
                _write_jsonl(output_dir / fname, es_rows)
                if fname not in written_files:
                    written_files.append(fname)

    def _group_dist(rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        c: Counter[str] = Counter()
        for r in rows:
            if not r["positive_groups"]:
                c["general"] += 1
            else:
                for g in r["positive_groups"]:
                    c[g] += 1
        return dict(sorted(c.items()))

    def _near_miss_ratio(rows: Sequence[Dict[str, Any]]) -> float:
        gens = [r for r in rows if not r["positive_groups"]]
        if not gens:
            return 0.0
        nm = sum(1 for r in gens if "near_miss" in r.get("category", ""))
        return round(nm / len(gens), 4)

    train_v1_only = [r for r in train_rows if r.get("dataset_version", "v1") == "v1"]
    train_v2_only = [r for r in train_rows if r.get("dataset_version") == "v2"]

    file_hashes = {
        fname: _sha256_file(output_dir / fname)
        for fname in sorted(written_files + ["catalog_groups.json", "catalog_tools.json", "catalog_scale_200.json"])
        if (output_dir / fname).exists()
    }

    drop_reasons = dict(sorted(Counter(d["reason"] for d in train_dropped_by_guard).items()))
    stats = {
        "dataset_version": "v2" if train_v2_only or extra_eval_splits else "v2_code_hygiene",
        "seed": seed,
        "rng_mode": "sha256_per_template",
        "hard_negative_mining_mode": "lexical_tfidf_fallback (NOT MET (fallback) for neural retriever)",
        "catalog": {
            "real_groups": len(real_groups),
            "real_tools": len(real_tools),
            "scale_200_groups": len(scale_groups),
            "scale_200_tools": len(scale_tools),
        },
        "splits": {
            "train": len(train_rows),
            "train_v1_only": len(train_v1_only),
            "train_v2_added": len(train_v2_only),
            "train_holdout_unseen": len(train_holdout_unseen_clean),
            "val": len(val_rows),
            "test_seen": len(test_seen_rows),
            "test_unseen_features": len(test_unseen_rows),
            "evals_cases": len(evals_rows),
            "test_scale_200": len(scale_200_rows),
            **({k: len(v) for k, v in extra_eval_splits.items() if v} if extra_eval_splits else {}),
        },
        "version_breakdown": {
            "v1_only": {
                "train_n": len(train_v1_only),
                "train_general_n": sum(1 for r in train_v1_only if not r["positive_groups"]),
                "train_general_ratio": round(
                    sum(1 for r in train_v1_only if not r["positive_groups"]) / max(1, len(train_v1_only)), 4
                ),
                "val_n_after_dedup": len(val_rows),
                "val_removed_near_dup_count": len(val_removed_near_dups),
            },
            "v2_added": {
                "train_n": len(train_v2_only),
                "train_general_n": sum(1 for r in train_v2_only if not r["positive_groups"]),
                "train_general_ratio": round(
                    sum(1 for r in train_v2_only if not r["positive_groups"]) / max(1, len(train_v2_only)), 4
                ) if train_v2_only else 0.0,
            },
            "combined": {
                "train_n": len(train_rows),
                "train_general_n": sum(1 for r in train_rows if not r["positive_groups"]),
                "train_general_ratio": round(
                    sum(1 for r in train_rows if not r["positive_groups"]) / max(1, len(train_rows)), 4
                ),
            },
        },
        "unseen_holdout_groups": list(UNSEEN_HOLDOUT_GROUPS),
        "lgo_folds": folds_summary,
        "train_group_distribution": _group_dist(train_rows),
        "train_category_distribution": dict(sorted(Counter(r["category"] for r in train_rows).items())),
        "template_counts": {g: len(t) for g, t in sorted(TRAIN_TEMPLATES.items())},
        "slot_inflation_by_group": inflation_by_group,
        "max_slot_inflation": max(inflation_by_group.values()),
        "real_tool_coverage": len(tool_counts),
        "real_tool_min_train_count": min_tool_count,
        "scale_200_unique_tools": len({r["positive_tools"][0] for r in scale_200_rows}),
        "general_near_miss_ratio": {
            "train": _near_miss_ratio(train_rows),
            "val": _near_miss_ratio(val_rows),
            "test_seen": _near_miss_ratio(test_seen_rows),
        },
        "asr_diacritic_retention_ratio": asr_diacritic_ratio,
        "guard_logs": {
            "test_v2_ingest": test_v2_ingest_report,
            "val_removed_near_dups_count": len(val_removed_near_dups),
            "val_removed_near_dups": val_removed_near_dups,
            "train_dropped_by_guard_count": len(train_dropped_by_guard),
            "train_dropped_by_reason": drop_reasons,
            "train_dropped_by_guard": train_dropped_by_guard,
            "holdout_removed_from_train_count": len(holdout_removed_log),
            "holdout_removed_from_train": holdout_removed_log,
            "frozen_v1_eval_collisions_locked_by_2_1": frozen_v1_locked_collisions,
        },
        "leakage_checks": leakage_checks,
        "file_sha256": file_hashes,
    }
    (output_dir / "dataset_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return stats


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Build ALICE SemanticIndexedTools dataset (v2 hygiene)")
    parser.add_argument("--output-dir", type=Path, default=DATA_DIR_V2, help="Target output directory (never overwrites v1 by default)")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    summary = build_all(output_dir=args.output_dir, seed=args.seed)
    print(json.dumps({k: v for k, v in summary.items() if k != "guard_logs"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
