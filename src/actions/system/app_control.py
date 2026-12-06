"""Mở/đóng ứng dụng — có ánh xạ tên thân thiện (kể cả tiếng Việt) sang file thực thi."""

import os
import re
import subprocess

from agent.results import ActionResult, observation
from utils.data_loader import DataLoader
from utils.logger import get_logger

logger = get_logger(__name__)

_data = DataLoader()

# Chỉ cho phép tên thực thi "lành" (chữ/số/dấu chấm/gạch/khoảng trắng). Chặn ký tự shell
# (& | ; $ > < ` ...) để không thể tiêm lệnh. Dùng chung cho mở/đóng app.
_SAFE_EXE_RE = re.compile(r"^[\w.\-+ ]{1,60}$", re.UNICODE)


def _is_safe_exe(exe):
    return bool(exe) and bool(_SAFE_EXE_RE.match(exe))


def resolve_app_command(name):
    """Ánh xạ tên thân thiện -> lệnh thực thi dựa trên applications.json.

    'google chrome' / 'trình duyệt google' -> 'chrome'; 'văn bản' -> 'winword'.
    Không khớp thì trả về chính tên (để hệ điều hành tự thử).
    """
    if not name:
        return name
    key = name.strip().lower()
    aliases = _data.get_app_keywords()          # canonical -> [aliases]
    executables = _data.get_app_executables()   # canonical -> exe

    canonical = None
    for cano, alias_list in aliases.items():
        if key == cano or key in [a.lower() for a in alias_list]:
            canonical = cano
            break
    if canonical is None:  # khớp một phần (câu chứa alias)
        for cano, alias_list in aliases.items():
            if any(a.lower() in key for a in [cano] + alias_list):
                canonical = cano
                break
    if canonical is None:
        return key
    return executables.get(canonical, canonical)


def _app_result(text, name, status, reason, exit_code=None, app=None):
    evidence = ()
    if exit_code is not None:
        evidence = (observation("process_exit", "local", target={"app": app},
                                value={"exit_code": exit_code}),)
    return ActionResult(text, name=name, status=status, reason=reason, layer="local",
                        evidence=evidence)


def open_application(app_name):
    """Mở app -> `ActionResult`. `dispatch_only`: hệ điều hành nhận lệnh chạy, Alice chưa
    thấy cửa sổ hiện ra, nên câu nói là "đang mở" chứ không phải "đã mở" (spec §5)."""
    exe = resolve_app_command(app_name)
    if not _is_safe_exe(exe):
        logger.warning("Từ chối mở app tên không hợp lệ: %r", app_name)
        return _app_result(f"Tên ứng dụng không hợp lệ: {app_name}.", "open_app",
                           "not_attempted", "invalid_arguments")
    try:
        if os.name == 'nt':
            os.startfile(exe)
        elif os.uname().sysname == 'Darwin':
            subprocess.Popen(['open', '-a', exe])
        else:
            subprocess.Popen([exe])
    except OSError as e:
        logger.error("Không mở được %s (exe=%s): %s", app_name, exe, e)
        reason = "target_not_found" if isinstance(e, FileNotFoundError) else "handler_exception"
        return _app_result(f"Không mở được {app_name}.", "open_app", "failed", reason)
    return _app_result(f"Đang mở {app_name}.", "open_app", "dispatched", "accepted_unverified")


def close_application(app_name):
    """Đóng app nhẹ nhàng -> `ActionResult`. `dispatch_only`: taskkill không /f chỉ gửi
    yêu cầu đóng; app có thể còn hỏi lưu tệp, nên mã 0 là `dispatched`, không `verified`."""
    exe = resolve_app_command(app_name)
    if not _is_safe_exe(exe):
        logger.warning("Từ chối đóng app tên không hợp lệ: %r", app_name)
        return _app_result(f"Tên ứng dụng không hợp lệ: {app_name}.", "close_app",
                           "not_attempted", "invalid_arguments")
    try:
        if os.name == 'nt':
            # Truyền dạng ARGV (không qua shell) -> không thể tiêm lệnh; không /f để đóng
            # nhẹ nhàng, tránh mất dữ liệu chưa lưu.
            code = subprocess.run(['taskkill', '/im', f'{exe}.exe'], check=False).returncode
        else:
            code = subprocess.call(['pkill', exe])
    except OSError as e:
        logger.error("Không đóng được %s: %s", app_name, e)
        return _app_result(f"Không đóng được {app_name}.", "close_app", "failed",
                           "handler_exception")
    if code == 0:
        return _app_result(f"Đã yêu cầu {app_name} đóng lại.", "close_app", "dispatched",
                           "accepted_unverified", code, exe)
    # 128 (taskkill) / 1 (pkill): không có tiến trình nào khớp (spec §13).
    reason = "target_not_found" if code in (128, 1) else "process_exit_nonzero"
    return _app_result(f"Không đóng được {app_name} (mã lỗi {code}).", "close_app",
                       "failed", reason, code, exe)
