"""Giải mã / mã hóa AES-256-GCM khớp từng byte với lớp `AudioE2ee` trên ESP32.

Cấu trúc gói binary từ ESP32 (`mbedtls_gcm_crypt_and_tag`):
    packet[0]                       : version (1 byte, mặc định 0x01)
    packet[1 : 13]                  : nonce / IV (12 bytes ngẫu nhiên)
    packet[13 : 13 + plaintext_len] : ciphertext (PCM 16-bit đã mã hóa)
    packet[13 + plaintext_len :]    : authentication tag (16 bytes)

AAD (Additional Authenticated Data):
    header = packet[0 : 13]  (version || nonce)
"""

import os
import re
from typing import Optional, Union

KEY_SIZE = 32
NONCE_SIZE = 12
TAG_SIZE = 16
DEFAULT_VERSION = 1
HEADER_SIZE = 1 + NONCE_SIZE          # 13 bytes
OVERHEAD = HEADER_SIZE + TAG_SIZE     # 29 bytes


class AudioE2eeError(ValueError):
    """Lỗi cấu hình khóa hoặc giải mã gói audio AES-256-GCM."""


def parse_e2ee_key(raw: Union[str, bytes, bytearray]) -> bytes:
    """Chuyển chuỗi hex (64 ký tự hoặc danh sách byte kiểu C `0x01, 0x02, ...`) thành 32 bytes.

    Từ chối khóa sai độ dài hoặc toàn byte 0x00 (khớp kiểm tra `hasNonZeroByte` bên ESP32).
    """
    if isinstance(raw, (bytes, bytearray)):
        key = bytes(raw)
    elif isinstance(raw, str):
        text = raw.strip().strip('"').strip("'").strip()
        if not text:
            raise AudioE2eeError("Khóa WS_AUDIO_E2EE_KEY đang trống.")
        if text == "{":
            raise AudioE2eeError(
                "WS_AUDIO_E2EE_KEY chỉ đọc được dấu '{' — trong file .env không được xuống dòng "
                "nếu không bọc dấu ngoặc kép. Hãy viết toàn bộ khóa trên 1 dòng (khuyến nghị 64 ký tự hex)."
            )
        # Hỗ trợ cả dạng "0123...ef", "0x0123...ef" lẫn mảng C "{0x01, 0x23, ...}" hoặc "01:23:...".
        if re.fullmatch(r"[\s,{]*(?:0[xX][0-9a-fA-F]{1,2}[\s,}]*)+", text):
            key = bytes(int(tok, 16) for tok in re.findall(r"0[xX]([0-9a-fA-F]{1,2})", text))
        else:
            cleaned = re.sub(r"[\s,:\-_{}]", "", text)
            if cleaned.lower().startswith("0x"):
                cleaned = cleaned[2:]
            try:
                key = bytes.fromhex(cleaned)
            except ValueError as exc:
                raise AudioE2eeError("Khóa WS_AUDIO_E2EE_KEY không phải chuỗi hex hợp lệ.") from exc
    else:
        raise AudioE2eeError(f"Kiểu khóa E2EE không hỗ trợ: {type(raw).__name__}")

    if len(key) != KEY_SIZE:
        raise AudioE2eeError(f"Khóa AES-256-GCM phải đúng {KEY_SIZE} bytes (nhận {len(key)} bytes).")
    if not any(key):
        raise AudioE2eeError("Khóa AES-256-GCM không được toàn byte 0x00.")
    return key


class AudioE2ee:
    """Bộ giải mã / mã hóa AES-256-GCM tương thích trực tiếp với firmware ESP32."""

    def __init__(self, key: Union[str, bytes, bytearray], *, version: int = DEFAULT_VERSION):
        self.version = int(version)
        if not (0 <= self.version <= 255):
            raise AudioE2eeError(f"e2ee version phải nằm trong 0..255 (nhận {self.version}).")
        key_bytes = parse_e2ee_key(key)
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError as exc:
            raise RuntimeError(
                "Thiếu gói 'cryptography' để giải mã AES-GCM từ ESP32 (pip install cryptography)."
            ) from exc
        self._aesgcm = AESGCM(key_bytes)

    def decrypt(self, packet: Union[bytes, bytearray]) -> bytes:
        """Giải mã 1 gói binary từ ESP32 -> trả về raw PCM plaintext."""
        raw = bytes(packet)
        if len(raw) <= OVERHEAD:
            raise AudioE2eeError(
                f"Gói audio mã hóa quá ngắn ({len(raw)} bytes, cần > {OVERHEAD} bytes)."
            )
        pkt_ver = raw[0]
        if pkt_ver != self.version:
            raise AudioE2eeError(
                f"Sai phiên bản gói E2EE (nhận 0x{pkt_ver:02x}, kỳ vọng 0x{self.version:02x})."
            )
        header = raw[:HEADER_SIZE]
        nonce = raw[1:HEADER_SIZE]
        ct_and_tag = raw[HEADER_SIZE:]
        try:
            return self._aesgcm.decrypt(nonce, ct_and_tag, header)
        except Exception as exc:
            raise AudioE2eeError("Xác thực tag AES-GCM thất bại (sai khóa, sai AAD hoặc gói hỏng).") from exc

    def encrypt(self, plaintext: Union[bytes, bytearray], *, nonce: Optional[bytes] = None) -> bytes:
        """Mã hóa 1 khung PCM theo đúng định dạng ESP32 (dùng cho test & công cụ giả lập)."""
        raw = bytes(plaintext)
        if not raw:
            raise AudioE2eeError("Plaintext rỗng không thể mã hóa.")
        if nonce is None:
            iv = os.urandom(NONCE_SIZE)
        else:
            iv = bytes(nonce)
            if len(iv) != NONCE_SIZE:
                raise AudioE2eeError(f"Nonce phải đúng {NONCE_SIZE} bytes (nhận {len(iv)} bytes).")
        header = bytes([self.version]) + iv
        ct_and_tag = self._aesgcm.encrypt(iv, raw, header)
        return header + ct_and_tag
