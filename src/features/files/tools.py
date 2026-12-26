"""Local file discovery and reading tools (all untrusted_output=True + anti-TOCTOU camera)."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent.results import ActionResult
from agent.tools import Tool, ToolRegistry
from features.files.policy import (
    approved_dirs,
    camera_presence_verified,
    extract_docx_or_text,
    extract_pdf_text,
    is_blocked_path,
    is_within_approved_dirs,
    resolve_safe_path,
    safe_listed_file,
)

_TEXT_DOC_EXTS = frozenset({".docx", ".txt", ".md", ".csv", ".json"})


def _refused(name: str, msg: str, requirement: str) -> ActionResult:
    return ActionResult(
        msg, name=name, status="refused", reason="data_scope_not_authorized", layer="local",
        llm_context=({"kind": "auth_requirement", "items": [requirement]},),
    )


def _needs_confirm(raw_path: str, settings=None) -> bool:
    resolved, err = resolve_safe_path(raw_path)
    if err is not None or resolved is None:
        return False
    return not is_within_approved_dirs(resolved, approved_dirs(settings))


def _authorize(name: str, resolved: Path, *, camera: Any, settings=None) -> ActionResult | None:
    if is_within_approved_dirs(resolved, approved_dirs(settings)):
        return None
    if camera_presence_verified(camera):
        return None
    return _refused(
        name,
        "Không thể truy cập tệp ngoài thư mục được cấp phép khi chưa xác thực có bạn ngồi trước màn hình.",
        "folder_whitelist_or_camera_presence",
    )


def register(reg: ToolRegistry, ctx) -> None:
    camera = getattr(ctx, "camera", None)
    settings = getattr(ctx, "control_settings", None)

    def list_local_files(directory: str, limit: int = 10):
        resolved, err = resolve_safe_path(directory)
        if err in ("unc_or_device_path", "ntfs_ads_forbidden", "blocked_sensitive_path", "null_byte"):
            return _refused("list_local_files", "Đường dẫn không hợp lệ hoặc thuộc vùng nhạy cảm bị chặn.", err)
        if err or resolved is None or not resolved.is_dir():
            return ActionResult(
                "Không tìm thấy thư mục được yêu cầu.",
                name="list_local_files", status="failed", reason="target_not_found", layer="local",
            )
        denied = _authorize("list_local_files", resolved, camera=camera, settings=settings)
        if denied is not None:
            return denied
        cap = max(1, min(20, int(limit or 10)))
        dirs = approved_dirs(settings)
        in_approved = is_within_approved_dirs(resolved, dirs)
        entries = []
        for child in resolved.iterdir():
            target = safe_listed_file(child, approved=dirs, require_approved=in_approved)
            if target is None:
                continue
            try:
                st = target.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, child, st.st_size))
        entries.sort(key=lambda row: (-row[0], row[1].name.lower()))
        items = []
        for mtime, child, size in entries[:cap]:
            ts = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            items.append({"name": child.name, "path": str(child), "ext": child.suffix.lower(), "mtime_utc": ts, "size": size})
        if not items:
            return ActionResult("Thư mục không có tệp nào phù hợp.", name="list_local_files",
                                status="verified", reason="ok", layer="local")
        lines = ", ".join(f"{it['name']} ({it['mtime_utc']})" for it in items[:5])
        return ActionResult(
            f"Tìm thấy {len(items)} tệp mới nhất: {lines}.",
            name="list_local_files", status="verified", reason="ok", layer="local",
            llm_context=({"kind": "candidates", "items": items},),
        )

    def read_pdf_file(path: str, section: str = "all"):
        resolved, err = resolve_safe_path(path)
        if err in ("unc_or_device_path", "ntfs_ads_forbidden", "blocked_sensitive_path", "null_byte"):
            return _refused("read_pdf_file", "Đường dẫn tệp bị chặn vì lý do bảo mật.", err)
        if err or resolved is None or not resolved.is_file():
            return ActionResult("Không tìm thấy tệp.", name="read_pdf_file",
                                status="failed", reason="target_not_found", layer="local")
        denied = _authorize("read_pdf_file", resolved, camera=camera, settings=settings)
        if denied is not None:
            return denied
        ext = resolved.suffix.lower()
        if ext != ".pdf":
            suggested = "read_document_file" if ext in _TEXT_DOC_EXTS else ""
            return ActionResult(
                f"Tệp có định dạng '{ext}', không phải PDF.",
                name="read_pdf_file", status="not_attempted", reason="unsupported_format", layer="local",
                llm_context=({"kind": "format_hint", "items": [{"path": str(resolved), "detected_format": ext, "suggested_tool": suggested}]},),
            )
        try:
            text = extract_pdf_text(resolved, section=("tail" if section == "tail" else "all"))
        except Exception as exc:
            return ActionResult(f"Không đọc được PDF: {exc}", name="read_pdf_file",
                                status="failed", reason="handler_exception", layer="local")
        return ActionResult(text or "(PDF không có văn bản thuần)", name="read_pdf_file",
                            status="verified", reason="ok", layer="local")

    def read_document_file(path: str, section: str = "all"):
        resolved, err = resolve_safe_path(path)
        if err in ("unc_or_device_path", "ntfs_ads_forbidden", "blocked_sensitive_path", "null_byte"):
            return _refused("read_document_file", "Đường dẫn tệp bị chặn vì lý do bảo mật.", err)
        if err or resolved is None or not resolved.is_file():
            return ActionResult("Không tìm thấy tệp.", name="read_document_file",
                                status="failed", reason="target_not_found", layer="local")
        denied = _authorize("read_document_file", resolved, camera=camera, settings=settings)
        if denied is not None:
            return denied
        ext = resolved.suffix.lower()
        if ext not in _TEXT_DOC_EXTS:
            suggested = "read_pdf_file" if ext == ".pdf" else ""
            return ActionResult(
                f"Không hỗ trợ đọc định dạng '{ext}'.",
                name="read_document_file", status="not_attempted", reason="unsupported_format", layer="local",
                llm_context=({"kind": "format_hint", "items": [{"path": str(resolved), "detected_format": ext, "suggested_tool": suggested}]},),
            )
        try:
            text = extract_docx_or_text(resolved, section=("tail" if section == "tail" else "all"))
        except Exception as exc:
            return ActionResult(f"Không đọc được tài liệu: {exc}", name="read_document_file",
                                status="failed", reason="handler_exception", layer="local")
        return ActionResult(text or "(tài liệu rỗng)", name="read_document_file",
                            status="verified", reason="ok", layer="local")

    reg.register(Tool(
        name="list_local_files",
        description="Quét tệp mới nhất trong thư mục cục bộ theo mtime.",
        input_schema={
            "type": "object",
            "properties": {
                "directory": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["directory"],
        },
        handler=list_local_files,
        destructive=lambda directory="", **_: _needs_confirm(directory, settings),
        confirm_message=lambda directory="", **_: f"quét thư mục ngoài phạm vi duyệt: {directory}",
        untrusted_output=True,
        evidence_policy="read",
    ))

    reg.register(Tool(
        name="read_pdf_file",
        description="Đọc nội dung tệp .pdf (section: all|tail).",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "section": {"type": "string", "enum": ["all", "tail"]},
            },
            "required": ["path"],
        },
        handler=read_pdf_file,
        destructive=lambda path="", **_: _needs_confirm(path, settings),
        confirm_message=lambda path="", **_: f"đọc tệp ngoài phạm vi duyệt: {path}",
        untrusted_output=True,
        evidence_policy="read",
    ))

    reg.register(Tool(
        name="read_document_file",
        description="Đọc tệp .docx/.txt/.md (section: all|tail).",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "section": {"type": "string", "enum": ["all", "tail"]},
            },
            "required": ["path"],
        },
        handler=read_document_file,
        destructive=lambda path="", **_: _needs_confirm(path, settings),
        confirm_message=lambda path="", **_: f"đọc tài liệu ngoài phạm vi duyệt: {path}",
        untrusted_output=True,
        evidence_policy="read",
    ))
