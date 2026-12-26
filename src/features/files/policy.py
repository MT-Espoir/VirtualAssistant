"""Security policy, path hardening, camera anti-TOCTOU, and local document readers."""

from datetime import datetime, timezone
import fnmatch
import os
from pathlib import Path
import re
from typing import Any, Callable, Optional
import xml.etree.ElementTree as ET
import zipfile

from utils.control_settings import ControlSettings, controls
from utils.reasoning_config import FILES_APPROVED_DIRS_KEY, reasoning_config

_BLOCKED_GLOBS = (
    ".env", ".env.*", "*.db", "*.db-*", "*.sqlite", "*.sqlite*",
    "*secret*", "*token*", "*credential*", "*.pem", "*.key", "id_rsa*",
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def has_forbidden_raw_path(raw: str) -> Optional[str]:
    """Reject UNC, device prefixes, NUL bytes, and NTFS ADS BEFORE Path.resolve()."""
    text = str(raw or "").strip()
    if not text:
        return "empty_path"
    if "\x00" in text:
        return "null_byte"
    if text.startswith(("\\\\", "//", "\\\\?\\", "\\\\.\\")):
        return "unc_or_device_path"
    # Reject NTFS Alternate Data Stream ':' anywhere outside Windows drive prefix (e.g. C:\)
    check_part = text[2:] if _WINDOWS_DRIVE_RE.match(text) else text
    if ":" in check_part:
        return "ntfs_ads_forbidden"
    return None


def is_blocked_path(path: Path) -> bool:
    """Block sensitive secret/database files even inside user-approved directories."""
    for part in path.parts:
        low = part.lower()
        if any(fnmatch.fnmatch(low, pat) for pat in _BLOCKED_GLOBS):
            return True
    return False


def resolve_safe_path(raw: str) -> tuple[Optional[Path], Optional[str]]:
    """Validate raw path against UNC/ADS/blocklist and resolve symlinks strictly."""
    raw_err = has_forbidden_raw_path(raw)
    if raw_err is not None:
        return None, raw_err
    try:
        resolved = Path(str(raw).strip()).resolve(strict=True)
    except OSError:
        return None, "not_found"
    if is_blocked_path(resolved):
        return None, "blocked_sensitive_path"
    return resolved, None


def approved_dirs(settings: Optional[ControlSettings] = None) -> list[Path]:
    """Return resolved approved directories from ControlSettings (default [] fail-closed)."""
    store = controls if settings is None else settings
    try:
        raw_list = store.get(FILES_APPROVED_DIRS_KEY, [])
    except Exception:
        return []
    if not isinstance(raw_list, (list, tuple)):
        return []
    out = []
    for entry in raw_list:
        if not isinstance(entry, str) or has_forbidden_raw_path(entry):
            continue
        try:
            p = Path(entry.strip()).resolve(strict=True)
            if p.is_dir() and not is_blocked_path(p):
                out.append(p)
        except OSError:
            continue
    return out


def is_within_approved_dirs(resolved: Path, dirs: list[Path]) -> bool:
    """Case-normalized containment check on Windows/POSIX using normcase + is_relative_to."""
    norm_target = Path(os.path.normcase(str(resolved)))
    for root in dirs:
        norm_root = Path(os.path.normcase(str(root)))
        if norm_target == norm_root or norm_target.is_relative_to(norm_root):
            return True
    return False


def safe_listed_file(child: Path, *, approved: list[Path], require_approved: bool) -> Optional[Path]:
    """Validate directory entry before stat(); blocks UNC/ADS/secret/escape symlinks."""
    try:
        if child.is_symlink():
            if has_forbidden_raw_path(os.readlink(child)) is not None:
                return None
            target = child.resolve(strict=True)
            if not target.is_file() or is_blocked_path(target):
                return None
            if require_approved and not is_within_approved_dirs(target, approved):
                return None
            return target
        if not child.is_file() or is_blocked_path(child):
            return None
        return child
    except OSError:
        return None


def _parse_utc_iso(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def camera_presence_verified(
    camera: Any,
    *,
    max_age_s: Optional[float] = None,
    utc_now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> bool:
    """Fail-closed anti-TOCTOU check combining capture frame_age_ms and detector last_seen_at."""
    if camera is None or not callable(getattr(camera, "status", None)):
        return False
    try:
        st = camera.status()
    except Exception:
        return False
    if not isinstance(st, dict):
        return False
    limit_s = float(max_age_s if max_age_s is not None else reasoning_config.camera_presence_max_age_s)
    if not (
        st.get("available") is True
        and st.get("camera_role") == "workstation_facing"
        and st.get("presence_state") == "ready"
        and st.get("present") is True
        and st.get("face_in_frame") is True
        and st.get("presence_reason") == "detected"
    ):
        return False
    age_ms = st.get("frame_age_ms")
    if not isinstance(age_ms, (int, float)) or not (0.0 <= float(age_ms) <= limit_s * 1000.0):
        return False
    seen_dt = _parse_utc_iso(st.get("last_seen_at"))
    if seen_dt is None:
        return False
    delta_s = (utc_now_fn() - seen_dt).total_seconds()
    return 0.0 <= delta_s <= limit_s


def extract_pdf_text(path: Path, *, section: str = "all", max_chars: int = 6000) -> str:
    """Extract text from a PDF file via PyMuPDF (fitz)."""
    import fitz
    chunks = []
    with fitz.open(str(path)) as doc:
        pages = list(doc)
        if section == "tail" and len(pages) > 2:
            pages = pages[-2:]
        for page in pages:
            txt = (page.get_text("text") or "").strip()
            if txt:
                chunks.append(txt)
    full = "\n\n".join(chunks)
    if len(full) <= max_chars:
        return full
    return full[-max_chars:] if section == "tail" else full[:max_chars] + "…"


def extract_docx_or_text(path: Path, *, section: str = "all", max_chars: int = 6000) -> str:
    """Extract text from .docx (python-docx with stdlib XML fallback) or plain .txt/.md."""
    ext = path.suffix.lower()
    if ext == ".docx":
        paras = []
        try:
            import docx
            doc = docx.Document(str(path))
            paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        except ImportError:
            with zipfile.ZipFile(str(path)) as zf:
                root = ET.fromstring(zf.read("word/document.xml"))
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            for p_el in root.iter(f"{ns}p"):
                txt = "".join(t.text or "" for t in p_el.iter(f"{ns}t")).strip()
                if txt:
                    paras.append(txt)
        full = "\n".join(paras)
    else:
        full = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(full) <= max_chars:
        return full
    return full[-max_chars:] if section == "tail" else full[:max_chars] + "…"
