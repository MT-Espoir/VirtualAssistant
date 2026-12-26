"""Kho profile Chrome mà Alice được điều khiển (R2.1).

Chỉ lưu ID ẩn danh do extension tự sinh (UUID installation, không phải tên tài khoản hay
đường dẫn profile), tên gợi nhớ người dùng tự đặt, và profile đang được chọn. Lựa chọn
sống qua restart; ghi đĩa TRƯỚC rồi mới đổi RAM, ghi lỗi thì ném cho nơi gọi.
"""

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from utils.atomic_json import write_json
from utils.logger import get_logger

logger = get_logger(__name__)

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
MAX_PROFILES = 16
MAX_ALIAS = 40
# Client bị từ chối thử kết nối lại vài giây một lần; chỉ ghi đĩa khi lần thấy trước đã cũ.
_SEEN_WRITE_EVERY = timedelta(hours=1)


def clean_alias(alias):
    text = " ".join(str(alias or "").split())
    if not text or len(text) > MAX_ALIAS or any(ord(ch) < 32 for ch in text):
        raise ValueError(f"Tên gợi nhớ cần 1–{MAX_ALIAS} ký tự.")
    return text


class BrowserProfileStore:
    def __init__(self, path):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._selected = None
        self._profiles = {}              # id -> {"alias": str|None, "last_seen": iso}
        self._load()

    @property
    def selected(self):
        with self._lock:
            return self._selected

    def profiles(self):
        with self._lock:
            return {pid: dict(info) for pid, info in self._profiles.items()}

    def alias(self, profile_id):
        with self._lock:
            return (self._profiles.get(profile_id) or {}).get("alias")

    def seen(self, profile_id, now=None):
        """Ghi nhận một profile đã xác thực. Chỉ quan sát: lỗi ghi bị nuốt kèm log."""
        if not _UUID.match(str(profile_id or "")):
            return
        now = now or datetime.now()
        with self._lock:
            info = self._profiles.get(profile_id)
            stale = (info is None or now - datetime.fromisoformat(info["last_seen"])
                     >= _SEEN_WRITE_EVERY)
            if not stale:
                return
            profiles = dict(self._profiles)
            profiles[profile_id] = {"alias": (info or {}).get("alias"),
                                    "last_seen": now.isoformat(timespec="seconds")}
            if len(profiles) > MAX_PROFILES:
                oldest = min((p for p in profiles if p != self._selected),
                             key=lambda p: profiles[p]["last_seen"])
                profiles.pop(oldest)
            try:
                self._commit(self._selected, profiles)
            except OSError as e:
                logger.warning("Không lưu được profile Chrome đã thấy: %s", e)

    def select(self, profile_id):
        with self._lock:
            if profile_id not in self._profiles:
                raise ValueError("Profile Chrome này chưa từng kết nối với Alice.")
            self._commit(profile_id, self._profiles)

    def set_alias(self, profile_id, alias):
        alias = clean_alias(alias)
        with self._lock:
            if profile_id not in self._profiles:
                raise ValueError("Profile Chrome này chưa từng kết nối với Alice.")
            profiles = dict(self._profiles)
            profiles[profile_id] = dict(profiles[profile_id], alias=alias)
            self._commit(self._selected, profiles)

    def _commit(self, selected, profiles):
        if self.path is not None:
            write_json(str(self.path), {"version": 1, "selected": selected,
                                        "profiles": profiles})
        self._selected, self._profiles = selected, profiles

    def _load(self):
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            profiles = {pid: {"alias": info.get("alias"), "last_seen": str(info["last_seen"])}
                        for pid, info in (data.get("profiles") or {}).items()
                        if _UUID.match(pid) and isinstance(info, dict)}
            selected = data.get("selected")
            self._profiles = profiles
            self._selected = selected if selected in profiles else None
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as e:
            # Hỏng thì không ghim gì: bridge chờ người dùng chọn lại, không đoán.
            logger.warning("Bỏ qua kho profile Chrome hỏng: %s", e)


def make_browser_bridge(cfg, log=None):
    """Dựng + khởi động cầu nối Chrome nếu bật (BROWSER_BRIDGE_ENABLED)."""
    if not cfg.BROWSER_BRIDGE_ENABLED:
        return None
    try:
        from services.browser_bridge import BrowserBridge
        bridge = BrowserBridge(
            host=cfg.BROWSER_BRIDGE_HOST, port=cfg.BROWSER_BRIDGE_PORT,
            token=cfg.BROWSER_BRIDGE_TOKEN,
            profiles=BrowserProfileStore(cfg.BROWSER_PROFILES_PATH or None),
        )
        if bridge.start():
            print(f"🌐 Cầu nối Chrome bật ở ws://{cfg.BROWSER_BRIDGE_HOST}:"
                  f"{cfg.BROWSER_BRIDGE_PORT} (chờ extension).")
            return bridge
    except Exception as exc:
        if log is not None:
            log.warning("Không bật được cầu nối Chrome: %s", exc)
    return None
