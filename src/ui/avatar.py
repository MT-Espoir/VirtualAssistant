"""
Cửa sổ avatar (Tkinter) — hiện nhân vật bằng ẢNH, mỗi cảm xúc một khung hình.

Khung hình nằm ở `ui/image/frames/`, do `packaging/make_avatar_frames.py` cắt ra từ
ảnh gốc toàn thân trong `ui/image/`. Cửa sổ không tự cắt/canh gì cả: mọi tấm đã cùng
cỡ và khớp nhau từ lúc bake, nên đổi cảm xúc chỉ là đổi ảnh.
"""

import logging
import random
import tkinter as tk
from tkinter import messagebox
from pathlib import Path

from utils.attention import (CARE_PULSE_TICK_MS, care_opacity,
                             care_progress_steps)
from ui.avatar_face import BLINK_FRAME, blink_frame, frame_spec
from ui.scale import ContinuousScale
from ui.control_panel import ControlPanelHost

try:
    from PIL import Image, ImageTk
except ImportError:
    # Thiếu Pillow thì cửa sổ vẫn mở và vẫn báo được lý do, thay vì làm chết cả trợ lý
    # ngay từ lúc import.
    Image = ImageTk = None

try:
    from utils.config import config
    _DEF_SCALE = float(getattr(config, "AVATAR_SCALE", 0.7))
    _DEF_OPACITY = float(getattr(config, "AVATAR_OPACITY", 1.0))
except Exception:
    _DEF_SCALE, _DEF_OPACITY = 0.7, 1.0

# Màu "chìa khoá" cho vùng trong suốt (Windows -transparentcolor). Phải KHÁC mọi màu
# có trong khung hình để không đục thủng nhầm vào người nhân vật.
TRANSPARENT_KEY = "#ff00ff"
HINT_COLOR = "#4cc9f0"                     # cùng tông với panel HUD (`ui/hud.py`)

BLINK_MIN_MS, BLINK_MAX_MS = 3000, 5500   # khoảng ngẫu nhiên giữa 2 lần chớp mắt
BLINK_DURATION_MS = 150
EMOTION_HOLD_MS = 5000                     # giữ cảm xúc rồi tự về neutral

FRAMES_DIR = Path(__file__).resolve().parent / "image" / "frames"
FRAME_OVERSAMPLE = 2                       # khung hình bake ở 2x cỡ gốc cho nét
ALPHA_CUT = 128                            # ngưỡng ép alpha nhị phân, xem `_photo`
FALLBACK_SIZE = (305, 280)                 # cỡ cửa sổ khi chưa nạp được khung hình nào
MISSING_FRAMES_HINT = ("Thiếu khung hình avatar.\n"
                       "Chạy: python packaging/make_avatar_frames.py")

SCALE_MIN, SCALE_MAX = 0.4, 1.5
OPACITY_MIN, OPACITY_MAX = 0.25, 1.0

logger = logging.getLogger(__name__)


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _load_frames():
    """{tên: ảnh RGBA} đọc từ `FRAMES_DIR`. Thiếu Pillow hoặc thiếu thư mục -> {}.

    Nạp một lần lúc dựng cửa sổ: thêm ảnh mới thì phải bake lại VÀ mở lại trợ lý.
    """
    if Image is None:
        logger.warning("Không có Pillow -> avatar không hiện được khung hình")
        return {}
    frames = {}
    for path in sorted(FRAMES_DIR.glob("*.png")):
        try:
            frames[path.stem] = Image.open(path).convert("RGBA")
        except OSError:
            logger.warning("Không đọc được khung hình %s", path.name, exc_info=True)
    if not frames:
        logger.warning("Không thấy khung hình nào trong %s", FRAMES_DIR)
    return frames


class AvatarWindow(ControlPanelHost):
    def __init__(self, bus=None, title="Trợ lý AI", scale=None, opacity=None,
                 emotion_hold_ms=None, on_open_place=None, on_draft_decision=None,
                 on_open_mail=None, on_care_style_action=None,
                 on_activity_action=None, on_schedule_action=None,
                 on_schedule_visibility=None, on_proposal_decision=None,
                 debug_panel=False, camera_service=None,
                 system_controls=None, on_restart=None):
        self.bus = bus
        # Panel dùng chung khung HUD (`ui/hud.py`), tạo LƯỜI ở lần dùng đầu: phiên nào
        # không dùng tới tính năng đó thì không phải trả chi phí dựng cửa sổ nào.
        self._panels = {}
        self._visible_panels = set()
        self._pending_panels = set()
        # Scale HUD sống ở host thay vì từng panel: lệnh vẫn có hiệu lực khi chưa panel
        # nào mở, và mọi panel mở sau đó nhận đúng cùng một tỷ lệ liên tục.
        self._hud_scale = ContinuousScale()
        self.debug_panel = None
        self._debug_enabled = False
        self.camera_service = camera_service
        self.system_controls = system_controls
        self.on_restart = on_restart
        self._control_signature = None
        self._control_section = "Thiết bị trong phòng"
        self._control_checked_at = 0.0
        self.on_open_place = on_open_place
        self.on_draft_decision = on_draft_decision
        self.on_proposal_decision = on_proposal_decision
        self.on_open_mail = on_open_mail
        self.on_care_style_action = on_care_style_action
        self.on_activity_action = on_activity_action
        self.on_schedule_action = on_schedule_action
        self.on_schedule_visibility = on_schedule_visibility
        self._activity_payload = {}
        self._schedule_payload = {}
        self.state, self.emotion, self.message = "idle", "neutral", ""
        # Giữ cảm xúc bao lâu rồi tự về neutral. <=0 = KHÔNG tự reset (để Persona/tâm trạng
        # dẫn dắt khuôn mặt). None = dùng mặc định EMOTION_HOLD_MS.
        self.emotion_hold_ms = EMOTION_HOLD_MS if emotion_hold_ms is None else emotion_hold_ms
        self._blinking = False
        self._emotion_reset_id = None
        self._care_token = None
        self._care_after_ids = []
        self._care_base_opacity = None
        self._drag_origin = (0, 0)
        self._frames = _load_frames()
        # Ảnh đã thu về đúng cỡ đang hiển thị. Tk KHÔNG giữ tham chiếu ảnh nên phải tự
        # giữ, nếu không ảnh bị thu gom và canvas trống trơn.
        self._photos = {}
        self.base_w, self.base_h = self._base_size()
        self.scale = _clamp(_DEF_SCALE if scale is None else scale, SCALE_MIN, SCALE_MAX)
        self.opacity = _clamp(_DEF_OPACITY if opacity is None else opacity,
                              OPACITY_MIN, OPACITY_MAX)
        self.W, self.H = self._scaled_size()

        self.root = tk.Tk()
        self.root.title(title)
        self.root.configure(bg=TRANSPARENT_KEY)
        self._place_top_right()
        self._setup_frameless()      # bỏ viền + nền trong suốt: chỉ hiện nhân vật
        self._apply_opacity()

        self.canvas = tk.Canvas(self.root, width=self.W, height=self.H,
                                highlightthickness=0, bg=TRANSPARENT_KEY)
        self.canvas.pack(fill="both", expand=True)
        self._bind_controls()
        self._render()
        if debug_panel:
            try:
                self.set_debug_enabled(True)
            except Exception:
                pass
        if bus is not None:
            self.root.after(100, self._poll)

        self.root.bind("<F9>", lambda _e: self._toggle_schedule_hud())
        self.root.bind("<F10>", lambda _e: self._show_control())
        self._schedule_blink()

    def set_debug_enabled(self, enabled):
        """Create the diagnostic window lazily; stop preview when switched off."""
        if enabled:
            try:
                if self.debug_panel is None:
                    from ui.debug_panel import DebugPanel
                    self.debug_panel = DebugPanel(self.root, camera=self.camera_service)
                self.debug_panel.show()
                self.root.bind("<F12>", lambda _e: self.debug_panel.toggle())
                self._debug_enabled = True
            except Exception:
                logger.warning("Không mở được panel debug", exc_info=True)
                raise
        else:
            self._debug_enabled = False
            self.root.unbind("<F12>")
            if self.debug_panel is not None:
                self.debug_panel.hide()

    def _base_size(self):
        """Cỡ cửa sổ ở scale 1.0, suy từ chính khung hình đã bake."""
        frame = next(iter(self._frames.values()), None)
        if frame is None:
            return FALLBACK_SIZE
        return (frame.width // FRAME_OVERSAMPLE, frame.height // FRAME_OVERSAMPLE)

    def _scaled_size(self):
        return int(self.base_w * self.scale), int(self.base_h * self.scale)

    # ------------------------- kích thước / độ mờ ------------------------- #
    def set_scale(self, value):
        self.scale = _clamp(value, SCALE_MIN, SCALE_MAX)
        self.W, self.H = self._scaled_size()
        self._photos.clear()               # ảnh cũ sai cỡ, thu lại từ khung hình gốc
        self.canvas.config(width=self.W, height=self.H)
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{self.W}x{self.H}+{x}+{y}")
        self._render()

    def nudge_scale(self, delta):
        self.set_scale(self.scale + delta)

    def set_opacity(self, value):
        if self._care_token is not None:
            self._cancel_care()
        self.opacity = _clamp(value, OPACITY_MIN, OPACITY_MAX)
        self._apply_opacity()

    def nudge_opacity(self, delta):
        self.set_opacity(self.opacity + delta)

    def _apply_opacity(self):
        try:
            self.root.wm_attributes("-alpha", self.opacity)
        except tk.TclError:
            pass

    def _apply_ui(self, ui):
        """Áp lệnh từ bus; ``target=hud`` tách hẳn khỏi scale của avatar."""
        if ui.get("target") == "hud":
            if "scale" in ui:
                self._hud_scale.set(ui["scale"])
            if "scale_delta" in ui:
                self._hud_scale.adjust(ui["scale_delta"])
            for panel in self._panels.values():
                if panel is not None:
                    panel.set_scale(self._hud_scale.value)
            return
        if "scale" in ui:
            self.set_scale(ui["scale"])
        if "scale_delta" in ui:
            self.nudge_scale(ui["scale_delta"])
        if "opacity" in ui:
            self.set_opacity(ui["opacity"])
        if "opacity_delta" in ui:
            self.nudge_opacity(ui["opacity_delta"])

    # ------------------------- cửa sổ không viền / trong suốt ------------------------- #
    def _place_top_right(self):
        """Đặt cửa sổ ở góc trên phải màn hình."""
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        self.root.geometry(f"{self.W}x{self.H}+{max(0, sw - self.W - 40)}+40")

    def _setup_frameless(self):
        """Chỉ hiện nhân vật: bỏ viền cửa sổ + nền trong suốt (Windows). Nền tảng
        không hỗ trợ thì giữ cửa sổ thường (không làm vỡ app)."""
        try:
            self.root.overrideredirect(True)
            self.root.wm_attributes("-topmost", True)
            self.root.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
        except tk.TclError:
            pass

    def _bind_controls(self):
        """Không có thanh tiêu đề: kéo chuột trái để di chuyển, Esc/chuột phải để đóng."""
        self.canvas.bind("<Button-1>", self._start_drag)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<Button-3>", lambda e: self.root.destroy())
        self.root.bind("<Escape>", lambda e: self.root.destroy())
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def _start_drag(self, e):
        self._drag_origin = (e.x, e.y)

    def _on_drag(self, e):
        x = self.root.winfo_x() + e.x - self._drag_origin[0]
        y = self.root.winfo_y() + e.y - self._drag_origin[1]
        self.root.geometry(f"+{x}+{y}")

    # ------------------------- cảm xúc tự về neutral ------------------------- #
    def _schedule_emotion_reset(self):
        """Sau emotion_hold_ms kể từ cảm xúc gần nhất, đưa mặt về neutral.
        emotion_hold_ms <= 0 -> KHÔNG tự reset (Persona/tâm trạng dẫn dắt)."""
        if self._emotion_reset_id is not None:
            self.root.after_cancel(self._emotion_reset_id)
            self._emotion_reset_id = None
        if self.emotion_hold_ms and self.emotion_hold_ms > 0 and self.emotion != "neutral":
            self._emotion_reset_id = self.root.after(self.emotion_hold_ms, self._reset_emotion)

    def _reset_emotion(self):
        self._emotion_reset_id = None
        self.emotion = "neutral"
        self._render()

    def _panel(self, key, title, on_pick, close_value=None):
        """Lấy (hoặc dựng lười) một HudPanel theo khoá. Mọi panel dùng CHUNG khung HUD."""
        if self._panels.get(key) is None:
            from ui.hud import HudPanel
            if key == "control":
                size = (min(520, self.root.winfo_screenwidth() - 60),
                        min(700, self.root.winfo_screenheight() - 60))
            elif key == "schedule":
                size = (min(510, self.root.winfo_screenwidth() - 60),
                        min(670, self.root.winfo_screenheight() - 60))
            else:
                size = (430, 560)
            self._panels[key] = HudPanel(self.root, title=title, on_pick=on_pick,
                                         close_value=close_value,
                                         size=size,
                                         scale=self._hud_scale.value,
                                         on_visibility=lambda visible, panel_key=key:
                                         self._panel_visibility(panel_key, visible))
        return self._panels[key]

    def _panel_visibility(self, key, visible):
        """Đồng bộ panel thật đang mở với ngữ cảnh dùng để hiểu lệnh rút gọn."""
        if visible:
            self._visible_panels.add(key)
        else:
            self._visible_panels.discard(key)
        if self.bus is not None and hasattr(self.bus, "set_ui_target"):
            self.bus.set_ui_target("hud" if self._visible_panels else "avatar")
        if key == "schedule" and self.on_schedule_visibility is not None:
            try:
                self.on_schedule_visibility(bool(visible))
            except Exception:
                pass

    # cập nhật trực tiếp (dùng ở demo/test tay)
    def _show_places(self, payload):
        """Mở/cập nhật panel kết quả địa điểm. Tạo lười — không hỏi địa điểm thì không tốn gì.

        Panel là tầng KIỂM CHỨNG BẰNG MẮT cho các thuộc tính không đo được (yên tĩnh,
        nhiều cây, phong cách cổ).
        """
        try:
            from ui.panels import places_blocks
            panel = self._panel("places", "CHỖ TÌM ĐƯỢC", self.on_open_place)
            panel.show(places_blocks(payload.get("rows"), payload.get("need")))
        except Exception:
            # Panel hỏng KHÔNG được làm chết avatar hay vòng lặp trợ lý.
            import logging
            logging.getLogger(__name__).warning("Không mở được panel địa điểm", exc_info=True)

    def _show_draft(self, draft):
        """Mở/cập nhật panel nháp email; dict rỗng = đóng.

        Panel hỏng KHÔNG được nuốt mất việc xác nhận: người dùng vẫn nói được 'có'/'không'
        vì đường xác nhận bằng giọng nằm ở agent, không nằm ở đây.
        """
        if hasattr(self, "_pending_panels"):
            self._pending_panels.discard("draft")
        try:
            from ui.panels import pending_blocks, pending_title
            # Đóng panel = KHÔNG gửi. Im lặng đóng rồi vẫn gửi là cái bẫy tệ nhất.
            panel = self._panel("draft", "NHÁP EMAIL", self.on_draft_decision,
                                close_value="no")
            panel.title = pending_title(draft)   # panel dùng chung cho mọi hành động chờ duyệt
            panel.show(pending_blocks(draft))
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được panel nháp", exc_info=True)

    def _show_proposal(self, proposal):
        """Mở/cập nhật thẻ xem trước đề xuất nền (duyệt qua UI gắn proposal_id); {} = đóng."""
        if hasattr(self, "_pending_panels"):
            self._pending_panels.discard("proposal")
        try:
            from ui.panels import proposal_blocks
            pid = str((proposal or {}).get("proposal_id") or "")
            close_val = {"proposal_id": pid, "decision": "reject"} if pid else None
            panel = self._panel("proposal", "ĐỀ XUẤT NỀN", self.on_proposal_decision, close_value=close_val)
            panel.title = str((proposal or {}).get("title") or "ĐỀ XUẤT NỀN")
            panel.show(proposal_blocks(proposal))
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được panel đề xuất nền", exc_info=True)

    def _show_mail(self, mail):
        """Mở/cập nhật panel THƯ ĐẾN; dict rỗng = đóng.

        Không truyền `on_pick` thật và không có `close_value`: panel này chỉ để ĐỌC, đóng
        nó không kích hoạt hành động nào. Xem `ui/panels.py::mail_blocks`.
        """
        try:
            from ui.panels import mail_blocks
            panel = self._panel("mail", "THƯ ĐẾN", self.on_open_mail)
            panel.title = "THƯ ĐẾN"       # dùng CHUNG panel với danh sách -> phải đặt lại mỗi lần
            panel.show(mail_blocks(mail))
        except Exception:
            # Panel hỏng KHÔNG được làm chết avatar hay vòng lặp trợ lý.
            import logging
            logging.getLogger(__name__).warning("Không mở được panel thư", exc_info=True)

    def _show_mail_list(self, payload):
        """Mở/cập nhật panel DANH SÁCH thư; danh sách rỗng = đóng.

        Dùng CHUNG panel "mail" với `_show_mail`: bấm một thẻ thì chi tiết thư thay chỗ
        danh sách, thay vì mở thêm một cửa sổ nữa đè lên nhân vật.
        """
        try:
            from ui.panels import mail_list_blocks
            panel = self._panel("mail", "THƯ TÌM ĐƯỢC", self.on_open_mail)
            panel.title = "THƯ TÌM ĐƯỢC"
            panel.show(mail_list_blocks(payload.get("rows"), payload.get("q")))
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được panel danh sách thư",
                                                exc_info=True)

    def _show_system(self, payload):
        """Mở/cập nhật panel quản trị máy; payload rỗng/không có dòng = đóng."""
        try:
            from ui.panels import audio_device_blocks, process_blocks
            kind = payload.get("kind")
            if kind == "processes":
                title = "TIẾN TRÌNH"
                blocks = process_blocks(payload.get("rows"), payload.get("sort_by"))
            elif kind == "audio_devices":
                title = "THIẾT BỊ ÂM THANH"
                blocks = audio_device_blocks(payload.get("rows"))
            else:
                return
            panel = self._panel("system", title, None)
            panel.title = title
            panel.show(blocks)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được panel quản trị máy",
                                                exc_info=True)

    def _show_care_style(self, payload):
        try:
            from ui.panels import care_style_blocks
            panel = self._panel("care_style", "PHONG CÁCH NHẮC NGHỈ",
                                self.on_care_style_action)
            panel.show(care_style_blocks(payload))
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được panel care style",
                                                exc_info=True)

    def _show_activity(self, payload):
        """Mở Activity Insights; analytics chỉ đọc, preference đổi qua callback service."""
        if hasattr(self, "_pending_panels"):
            self._pending_panels.discard("activity")
        try:
            from ui.panels import activity_insights_blocks
            self._activity_payload = dict(payload or {})
            panel = self._panel("activity", "ACTIVITY INSIGHTS",
                                self._activity_panel_pick)
            panel.title = "ACTIVITY INSIGHTS"
            panel.show(activity_insights_blocks(self._activity_payload))
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được panel Activity Insights",
                                                exc_info=True)

    def _activity_panel_pick(self, action):
        if not isinstance(action, dict):
            return
        kind = action.get("action")
        panel = self._panels.get("activity")
        if panel is None:
            return
        if kind == "choose_app":
            from ui.panels import activity_classification_blocks
            panel.show(activity_classification_blocks(
                self._activity_payload, action.get("app_id")))
            return
        if kind == "back":
            from ui.panels import activity_insights_blocks
            panel.show(activity_insights_blocks(self._activity_payload))
            return
        if self.on_activity_action is None:
            return
        pending = getattr(self, "_pending_panels", None)
        if pending is not None and "activity" in pending:
            return
        request = dict(action)
        request["period"] = self._activity_payload.get("period", "7_days")
        request["view"] = self._activity_payload.get("view", "overview")
        if pending is not None:
            pending.add("activity")
        updated = self.on_activity_action(request)
        if isinstance(updated, dict) and updated:
            if pending is not None:
                pending.discard("activity")
            self._show_activity(updated)
        elif updated is False and pending is not None:
            pending.discard("activity")

    def _toggle_schedule_hud(self):
        panel = self._panels.get("schedule")
        if panel is not None and getattr(panel, "_visible", False):
            panel.hide()
            return
        if self.on_schedule_action is not None:
            updated = self.on_schedule_action({"action": "refresh"})
            if isinstance(updated, dict) and updated:
                self._show_schedule_hud(updated)

    def _show_schedule_hud(self, payload):
        """Mở/cập nhật HUD Lịch trình, Timeline & Tasklist."""
        if hasattr(self, "_pending_panels"):
            self._pending_panels.discard("schedule")
        try:
            if isinstance(payload, dict) and payload.get("action") == "hide":
                panel = self._panels.get("schedule")
                if panel is not None:
                    panel.hide()
                return
            if not payload:
                return
            from ui.schedule_hud import schedule_hud_blocks
            prev_view = (self._schedule_payload.get("view"), self._schedule_payload.get("sub_view"))
            self._schedule_payload = dict(payload)
            panel = self._panel("schedule", "LỊCH & TASKLIST", self._schedule_panel_pick)
            panel.title = "LỊCH & TASKLIST"
            pos = panel.inner.yview()[0] if (panel.inner is not None and panel._visible) else 0
            panel.show(schedule_hud_blocks(self._schedule_payload))
            if panel.inner is not None and pos and prev_view == (payload.get("view"), payload.get("sub_view")):
                panel.inner.yview_moveto(pos)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Không mở được HUD Lịch", exc_info=True)

    def _schedule_dialog_callbacks(self):
        from tkinter import simpledialog

        def _confirm_cancel(title):
            return messagebox.askyesno("Huỷ lịch", f"Huỷ mục '{title}'?", parent=self.root)

        def _prompt_edit_time(item_dict):
            default_start = (item_dict or {}).get("start_local_iso") or ""
            start_str = simpledialog.askstring(
                "Sửa giờ", "Thời gian bắt đầu (YYYY-MM-DD HH:MM):",
                initialvalue=default_start, parent=self.root,
            )
            if not start_str:
                return None
            dur = simpledialog.askinteger(
                "Thời lượng", "Thời lượng (phút):",
                initialvalue=int((item_dict or {}).get("duration_min") or 30),
                minvalue=1, maxvalue=1440, parent=self.root,
            )
            if dur is None:
                return None
            return {"start_local": start_str.strip(), "duration_min": dur}

        def _prompt_create(default_date):
            title = simpledialog.askstring("Thêm lịch / việc mới", "Tiêu đề:", parent=self.root)
            if not title or not title.strip():
                return None
            default_dt = f"{default_date.isoformat()} 09:00" if default_date else ""
            start_str = simpledialog.askstring(
                "Thời gian", "Thời gian (YYYY-MM-DD HH:MM, bỏ trống = Tasklist chưa xếp giờ):",
                initialvalue=default_dt, parent=self.root,
            )
            if start_str is None:
                return None
            dur = simpledialog.askinteger(
                "Thời lượng", "Thời lượng (phút):",
                initialvalue=30, minvalue=1, maxvalue=1440, parent=self.root,
            )
            if dur is None:
                return None
            ctx_tag = simpledialog.askstring(
                "Ngữ cảnh", "Ngữ cảnh (work / personal / leisure):",
                initialvalue="personal", parent=self.root,
            ) or "personal"
            return {
                "title": title.strip(),
                "kind": "TASK",
                "start_local": start_str.strip(),
                "duration_min": dur,
                "context_tag": ctx_tag.strip() or "personal",
                "flexibility": "MOVABLE",
            }

        return {
            "confirm_cancel": _confirm_cancel,
            "prompt_edit_time": _prompt_edit_time,
            "prompt_create": _prompt_create,
        }

    def _schedule_panel_pick(self, action):
        if not isinstance(action, dict) or self.on_schedule_action is None:
            return
        pending = getattr(self, "_pending_panels", None)
        if pending is not None and "schedule" in pending:
            return
        payload = dict(action)
        act_name = payload.get("action")
        if act_name in ("cancel_item", "open_edit_time", "open_create"):
            cbs = self._schedule_dialog_callbacks()
            detail = (getattr(self, "_schedule_payload", {}) or {}).get("detail") or {}
            if act_name == "cancel_item":
                if not cbs["confirm_cancel"](detail.get("title") or payload.get("title") or ""):
                    return
                payload["_confirmed"] = True
            elif act_name == "open_edit_time":
                edited = cbs["prompt_edit_time"](detail)
                if not edited:
                    return
                payload["_edited"] = edited
            elif act_name == "open_create":
                from datetime import date as _date
                raw_date = (getattr(self, "_schedule_payload", {}) or {}).get("target_date")
                try:
                    default_date = _date.fromisoformat(raw_date) if raw_date else _date.today()
                except ValueError:
                    default_date = _date.today()
                created = cbs["prompt_create"](default_date)
                if not created:
                    return
                payload["_created"] = created
        if pending is not None:
            pending.add("schedule")
        try:
            updated = self.on_schedule_action(
                payload, dialog_callbacks=self._schedule_dialog_callbacks()
            )
        except TypeError:
            updated = self.on_schedule_action(payload)
        if isinstance(updated, dict) and updated:
            if pending is not None:
                pending.discard("schedule")
            self._show_schedule_hud(updated)
        elif updated is False and pending is not None:
            pending.discard("schedule")

    def set(self, state=None, emotion=None, text=None):
        if state:
            self.state = state
        if emotion:
            self.emotion = emotion
            self._schedule_emotion_reset()
        if text is not None:
            self.message = text
        self._render()

    def _poll(self):
        emotion_changed = False
        debug_events = self.bus.drain_debug()
        if self._debug_enabled and self.debug_panel is not None:
            for event in debug_events:
                self.debug_panel.append(event)
        for ev in self.bus.drain():
            if getattr(ev, "control", None) is not None:
                self._show_control(ev.control["action"])
                continue
            if getattr(ev, "care", None) is not None:
                action = ev.care.get("action")
                token = ev.care.get("token")
                if action == "pulse":
                    self._start_care(token)
                elif action == "cancel":
                    self._cancel_care(token)
                continue
            if getattr(ev, "ui", None):        # lệnh giao diện (đổi size/độ mờ)
                self._apply_ui(ev.ui)
                continue
            if getattr(ev, "places", None) is not None:
                self._show_places(ev.places)
                continue
            if getattr(ev, "draft", None) is not None:
                self._show_draft(ev.draft)
                continue
            if getattr(ev, "proposal", None) is not None:
                self._show_proposal(ev.proposal)
                continue
            if getattr(ev, "mail", None) is not None:
                self._show_mail(ev.mail)
                continue
            if getattr(ev, "mails", None) is not None:
                self._show_mail_list(ev.mails)
                continue
            if getattr(ev, "system", None) is not None:
                self._show_system(ev.system)
                continue
            if getattr(ev, "care_style", None) is not None:
                self._show_care_style(ev.care_style)
                continue
            if getattr(ev, "activity", None) is not None:
                self._show_activity(ev.activity)
                continue
            if getattr(ev, "schedule_hud", None) is not None:
                self._show_schedule_hud(ev.schedule_hud)
                continue
            if ev.state:
                self.state = ev.state
                if self.debug_panel is not None:
                    self.debug_panel.update_state(ev.state)
            if ev.emotion:
                self.emotion = ev.emotion
                emotion_changed = True
            if ev.text is not None:
                self.message = ev.text
        if emotion_changed:
            self._schedule_emotion_reset()
        self._render()
        self._control_refresh()
        self.root.after(100, self._poll)

    # ------------------------- chớp mắt ------------------------- #
    def _start_care(self, token):
        """Phát một nhịp quan tâm im lặng bằng chính default frame + opacity.

        Không đổi size/vị trí, không lấy focus, không text và không TTS. Token khiến
        callback/cancel cũ không thể đụng nhầm một cue mới hơn.
        """
        self._cancel_care()
        self._care_token = token
        self._care_base_opacity = self.opacity
        self._render()
        for index, progress in enumerate(care_progress_steps()[1:], start=1):
            after_id = self.root.after(
                index * CARE_PULSE_TICK_MS,
                lambda p=progress, t=token: self._apply_care_step(t, p))
            self._care_after_ids.append(after_id)

    def _apply_care_step(self, token, progress):
        if token != self._care_token:
            return
        try:
            self.root.wm_attributes(
                "-alpha", care_opacity(self._care_base_opacity, progress))
        except tk.TclError:
            pass
        if progress >= 1.0:
            self._cancel_care(token)

    def _cancel_care(self, token=None):
        if token is not None and token != self._care_token:
            return
        if self._care_token is None:
            return
        self._care_token = None
        for after_id in self._care_after_ids:
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self._care_after_ids.clear()
        self._care_base_opacity = None
        self._apply_opacity()
        self._render()

    def _schedule_blink(self):
        """Hẹn lần chớp mắt kế tiếp. Chưa có ảnh chớp mắt thì không hẹn gì cả."""
        if BLINK_FRAME not in self._frames:
            return
        self.root.after(random.randint(BLINK_MIN_MS, BLINK_MAX_MS), self._start_blink)

    def _start_blink(self):
        self._blinking = True
        self._render()
        self.root.after(BLINK_DURATION_MS, self._end_blink)

    def _end_blink(self):
        self._blinking = False
        self._render()
        self._schedule_blink()

    # ------------------------- vẽ ------------------------- #
    def _render(self):
        name = ("default" if self._care_token is not None
                else frame_spec(self.state, self.emotion)["frame"])
        if self._blinking and self._care_token is None:
            # Chỉ vài tư thế chớp được, và chỉ khi ảnh chớp đã có mặt.
            blink = blink_frame(name)
            if blink in self._frames:
                name = blink

        c = self.canvas
        c.delete("all")
        c.configure(bg=TRANSPARENT_KEY)     # nền trong suốt: chỉ nhân vật hiện ra

        photo = self._photo(name)
        if photo is None:
            c.create_text(self.W // 2, self.H // 2, text=MISSING_FRAMES_HINT,
                          fill=HINT_COLOR, justify="center", width=self.W - 20)
        else:
            c.create_image(self.W // 2, self.H // 2, image=photo)

    def _photo(self, name):
        """Khung hình `name` đã thu về đúng cỡ cửa sổ hiện tại; không có -> None.

        Thu bằng Pillow chứ không phải `canvas.scale` như hồi vẽ tay: đây là ảnh bitmap,
        `canvas.scale` chỉ kéo giãn toạ độ của hình vẽ chứ không đụng tới ảnh.

        Thu xong phải ÉP LẠI alpha về nhị phân: khung hình bake ra đã nhị phân, nhưng
        phép thu làm mềm mép trở lại, mà `-transparentcolor` không có alpha nửa vời —
        mép mềm sẽ trộn với màu chìa khoá và hiện thành quầng hồng quanh nhân vật.
        """
        photo = self._photos.get(name)
        if photo is not None:
            return photo
        frame = self._frames.get(name)
        if frame is None:
            return None
        small = frame.resize((self.W, self.H), Image.LANCZOS)
        small.putalpha(small.getchannel("A").point(
            lambda v: 255 if v >= ALPHA_CUT else 0))
        photo = ImageTk.PhotoImage(small)
        self._photos[name] = photo
        return photo

    def run(self):
        self.root.mainloop()


def demo():
    """Xem thử: tự đổi trạng thái/cảm xúc mỗi 1.8s (không cần Ollama/mic)."""
    win = AvatarWindow(title="Trợ lý AI — Demo")
    seq = [("idle", "neutral"), ("listening", "happy"), ("thinking", "neutral"),
           ("speaking", "happy"), ("idle", "sad"), ("speaking", "cry"), ("idle", "neutral")]
    i = {"k": 0}

    def tick():
        s, e = seq[i["k"] % len(seq)]
        win.set(state=s, emotion=e, text=f"Demo: {s} / {e}")
        i["k"] += 1
        win.root.after(1800, tick)

    win.root.after(400, tick)
    win.run()


if __name__ == "__main__":
    demo()
