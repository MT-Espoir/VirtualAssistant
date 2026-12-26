"""
Chuẩn hoá văn bản dùng chung (DRY) — bỏ dấu tiếng Việt, thường hoá.

Gom về một chỗ thay vì lặp ở nhiều module; nhờ vậy lỗi kiểu 'đ' chỉ sửa một lần.
"""

import re
import string
import unicodedata

GENERAL_CASE = "general"


def strip_accents(s):
    """Bỏ dấu tiếng Việt. 'đ'/'Đ' (U+0111/0110) không bị NFD tách nên map tay.

    Map cả 'ð'/'Ð' (U+00F0/00D0 — chữ ETH): nhiều nguồn dữ liệu ngoài dùng nhầm ký tự này
    thay cho 'đ'/'Đ'. Không map thì "Ðà Lạt" (từ Open-Meteo) KHÔNG khớp "Đà Lạt" người
    dùng gõ, dù nhìn y hệt nhau.
    """
    s = (s or "").replace("đ", "d").replace("Đ", "D").replace("ð", "d").replace("Ð", "D")
    nfd = unicodedata.normalize("NFD", s)
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn")


def norm(s):
    """Chuẩn hoá để so khớp: thường hoá + bỏ dấu + bỏ dấu câu ở rìa."""
    return strip_accents((s or "").lower()).strip().strip(string.punctuation).strip()


_RAW_NEG_PHRASES = (
    "không còn", "không bao giờ", "từ bỏ", "bỏ thói quen",
    "khong con", "khong bao gio", "no longer", "do not", "don't",
)
_RAW_NEG_TOKENS = frozenset({
    "không", "khong", "đừng", "tránh", "ngừng", "never", "avoid", "stop", "don't", "dont",
})
_CORE_STOPWORDS = frozenset({
    "toi", "minh", "em", "anh", "chi", "ban", "khong", "con", "bao", "gio",
    "thuong", "hay", "muon", "thich", "co", "dang", "se", "van", "rat", "luon",
    "la", "bi", "duoc", "cua", "cho", "vao", "o", "va", "voi", "mot",
    "never", "avoid", "stop", "no", "longer", "dont", "don't", "do", "not",
})


def _fact_polarity_and_core(text: str):
    raw_low = " ".join(re.sub(r"[^\w\s']", " ", (text or "").lower()).split())
    raw_tokens = raw_low.split()
    neg = any(p in raw_low for p in _RAW_NEG_PHRASES) or any(t in _RAW_NEG_TOKENS for t in raw_tokens)
    cleaned = re.sub(r"[^a-z0-9\s']", " ", norm(text or ""))
    core = {t for t in cleaned.split() if t not in _CORE_STOPWORDS}
    return neg, core


def facts_contradict(text_a: str, text_b: str) -> bool:
    """Return True if two memory texts express opposite negation polarity over the same proposition."""
    neg_a, core_a = _fact_polarity_and_core(text_a)
    neg_b, core_b = _fact_polarity_and_core(text_b)
    if neg_a == neg_b or not core_a or not core_b:
        return False
    shared = len(core_a & core_b)
    return shared >= 2 and (shared / min(len(core_a), len(core_b))) >= 0.75
