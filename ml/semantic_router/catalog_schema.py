"""Single-source-of-truth catalog extraction (59 real ALICE tools) + 200-tool scale catalog.

Exports:
- Canonical group passages & tool passages extracted directly from `src/features/`.
- A realistic 200-tool stress catalog (59 real tools + 141 future Vietnamese assistant tools
  across 12 additional domains) to benchmark O(1) Bi-Encoder scaling at N = 200.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


from agent.semantic_encoder import format_group_passage, format_tool_passage  # noqa: E402


def _normalize_group_router_hint(group_name: str, raw_hint: str) -> str:
    """Ensure identical `- <group>: <body>` router_hint format across real and synthetic groups."""
    body = (raw_hint or "").strip().lstrip("-").strip()
    pref = f"{group_name.lower()}:"
    if body.lower().startswith(pref):
        body = body[len(pref):].strip()
    return f"- {group_name}: {body}"


def _extract_real_tool_desc(raw_desc: str, max_chars: int = 180) -> str:
    """Extract clean summary from multi-line real tool descriptions without dropping key 2nd-line context."""
    lines = [ln.strip() for ln in (raw_desc or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    summary = lines[0]
    if len(lines) > 1 and len(summary) < 85:
        nxt = lines[1]
        if not nxt.startswith(("-", "*", "•")) and not nxt.lower().startswith(("tham số", "ví dụ", "trả về", "args:")):
            combined = f"{summary.rstrip('.')} — {nxt}"
            if len(combined) <= max_chars:
                summary = combined
    return summary


def load_real_catalog() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load all 13 feature groups and 59 real tools directly from `src/features/`."""
    from features.contract import FeatureContext
    from features.registry import build_registry
    from scheduler.alice_bridge import ScheduleHudController
    from scheduler.service import SchedulerService

    ctx_kwargs: Dict[str, Any] = {
        f.name: MagicMock() for f in dataclasses.fields(FeatureContext)
    }
    ctx_kwargs["scheduler_core"] = MagicMock(spec=SchedulerService)
    ctx_kwargs["schedule_hud"] = MagicMock(spec=ScheduleHudController)
    ctx_kwargs["mcp"] = None

    registry, report = build_registry(FeatureContext(**ctx_kwargs))

    groups: List[Dict[str, Any]] = []
    tools: List[Dict[str, Any]] = []

    for feat in report.loaded:
        if not feat.tools:
            continue
        norm_hint = _normalize_group_router_hint(feat.name, feat.router_hint)
        tool_briefs: List[str] = []
        for tname in feat.tools:
            if not registry.has(tname):
                continue
            spec = registry.get(tname).spec()
            desc = (spec.get("description") or "").strip()
            short_desc = _extract_real_tool_desc(desc)
            tool_briefs.append(f"{tname}: {short_desc}")
            tools.append({
                "name": tname,
                "group": feat.name,
                "description": short_desc,
                "passage": format_tool_passage(
                    tname, feat.name, short_desc, norm_hint
                ),
                "is_real": True,
            })

        groups.append({
            "name": feat.name,
            "router_hint": norm_hint,
            "tools": list(feat.tools),
            "passage": format_group_passage(feat.name, norm_hint, tool_briefs),
            "is_real": True,
        })

    return groups, tools


# --------------------------------------------------------------------------- #
# Realistic 141 future tools (12 new domains) to reach EXACTLY 200 tools      #
# --------------------------------------------------------------------------- #
# Designed with deliberate semantic overlaps against existing ALICE domains
# (e.g., music_spotify vs browser/web, smarthome_ext vs iot, notes_wiki vs
# task/profile, comms_chat vs pim) so the 200-tool benchmark is genuinely hard.

_FUTURE_DOMAINS: List[Dict[str, Any]] = [
    {
        "group": "git_dev",
        "router_hint": "quản lý mã nguồn Git, branch, commit, pull request, diff, stash, log và review code trong repo",
        "tools": [
            ("git_status", "Xem trạng thái các file đã sửa, staged và untracked trong kho Git"),
            ("git_diff", "Xem chi tiết thay đổi dòng code chưa commit trong dự án"),
            ("git_commit", "Tạo commit mới kèm thông điệp mô tả các thay đổi đã stage"),
            ("git_push", "Đẩy các commit từ nhánh hiện tại lên remote repository"),
            ("git_pull", "Kéo và gộp thay đổi mới nhất từ remote về nhánh hiện tại"),
            ("git_checkout_branch", "Chuyển sang nhánh Git khác hoặc tạo nhánh mới"),
            ("git_list_branches", "Liệt kê các nhánh local và remote trong kho mã nguồn"),
            ("git_stash_changes", "Lưu tạm thay đổi chưa commit vào stash để làm việc khác"),
            ("git_log_history", "Xem lịch sử các commit gần đây kèm tác giả và thời gian"),
            ("git_create_pr", "Tạo pull request trên GitHub từ nhánh hiện tại vào nhánh đích"),
            ("git_list_prs", "Liệt kê các pull request đang mở và trạng thái review"),
            ("git_merge_pr", "Gộp pull request đã được duyệt vào nhánh chính"),
        ],
    },
    {
        "group": "docker_ops",
        "router_hint": "quản lý container Docker, image, docker compose, xem log service và kiểm tra cổng đang chạy",
        "tools": [
            ("docker_list_containers", "Liệt kê các container Docker đang chạy hoặc đã dừng"),
            ("docker_start_container", "Khởi động một container Docker đã tồn tại theo tên hoặc ID"),
            ("docker_stop_container", "Dừng một container Docker đang hoạt động"),
            ("docker_restart_container", "Khởi động lại container Docker khi dịch vụ bị treo"),
            ("docker_container_logs", "Đọc log đầu ra mới nhất của một container Docker"),
            ("docker_compose_up", "Khởi chạy toàn bộ stack dịch vụ bằng docker compose"),
            ("docker_compose_down", "Tắt và dọn dẹp stack dịch vụ docker compose"),
            ("docker_list_images", "Xem danh sách các Docker image đang lưu trên máy"),
            ("docker_prune_unused", "Dọn dẹp image, container và volume Docker không dùng để giải phóng ổ đĩa"),
            ("docker_exec_command", "Chạy một lệnh chẩn đoán bên trong container đang chạy"),
            ("docker_inspect_ports", "Kiểm tra ánh xạ cổng mạng của các container Docker"),
            ("docker_stats_usage", "Theo dõi mức tiêu thụ CPU và RAM của từng container Docker"),
        ],
    },
    {
        "group": "pdf_office",
        "router_hint": "xử lý tài liệu PDF, Word, Excel, PowerPoint — trích xuất văn bản, ghép/tách PDF, chuyển định dạng và đọc bảng tính",
        "tools": [
            ("pdf_extract_text", "Trích xuất toàn bộ nội dung văn bản từ file PDF trên máy"),
            ("pdf_summarize_pages", "Tóm tắt nội dung một đoạn trang cụ thể trong tài liệu PDF"),
            ("pdf_merge_files", "Ghép nhiều file PDF thành một file tài liệu duy nhất"),
            ("pdf_split_pages", "Tách một file PDF thành nhiều file nhỏ theo khoảng trang"),
            ("pdf_compress_size", "Nén dung lượng file PDF để dễ gửi qua email"),
            ("docx_to_pdf", "Chuyển đổi tài liệu Word DOCX sang định dạng PDF"),
            ("pdf_to_docx", "Chuyển file PDF sang tài liệu Word có thể chỉnh sửa"),
            ("excel_read_sheet", "Đọc dữ liệu bảng và công thức từ một sheet trong file Excel"),
            ("excel_filter_rows", "Lọc và tổng hợp các dòng thoả điều kiện trong bảng tính Excel"),
            ("excel_export_csv", "Xuất một sheet Excel ra định dạng CSV chuẩn UTF-8"),
            ("pptx_extract_outline", "Lấy dàn ý tiêu đề và nội dung các slide trong bài thuyết trình PowerPoint"),
            ("ocr_scanned_pdf", "Nhận dạng chữ tiếng Việt từ tài liệu PDF dạng ảnh scan"),
        ],
    },
    {
        "group": "notes_wiki",
        "router_hint": "ghi chú cá nhân, tài liệu Notion, Obsidian, sổ tay kiến thức, lưu ý tưởng, tìm kiếm ghi chú và gắn thẻ",
        "tools": [
            ("note_create", "Tạo một ghi chú mới trong kho sổ tay cá nhân kèm tiêu đề và thẻ"),
            ("note_append", "Nối thêm đoạn nội dung mới vào cuối một ghi chú sẵn có"),
            ("note_search", "Tìm kiếm các ghi chú theo từ khoá, chủ đề hoặc thẻ gắn"),
            ("note_read", "Mở và đọc toàn bộ nội dung một ghi chú cụ thể"),
            ("note_delete", "Xoá một ghi chú không còn cần thiết khỏi sổ tay"),
            ("note_list_recent", "Liệt kê các ghi chú được chỉnh sửa gần đây nhất"),
            ("note_tag_add", "Gắn thêm thẻ phân loại vào một ghi chú"),
            ("notion_search_pages", "Tìm trang tài liệu hoặc cơ sở dữ liệu trong workspace Notion"),
            ("notion_create_page", "Tạo trang tài liệu mới trong Notion dưới một mục cha"),
            ("notion_update_status", "Cập nhật trạng thái một mục trong bảng dự án Notion"),
            ("obsidian_daily_note", "Mở hoặc thêm mục vào ghi chú hằng ngày trên Obsidian"),
            ("meeting_minutes_save", "Lưu biên bản cuộc họp và danh sách đầu việc vào sổ tay"),
        ],
    },
    {
        "group": "music_spotify",
        "router_hint": "nghe nhạc trên Spotify và ứng dụng nhạc chuyên dụng — tìm bài hát, phát playlist, thích bài, xếp hàng đợi và đổi thiết bị Spotify",
        "tools": [
            ("spotify_play_track", "Tìm và phát một bài hát cụ thể trên ứng dụng Spotify"),
            ("spotify_play_playlist", "Phát một playlist nhạc theo tên hoặc tâm trạng trên Spotify"),
            ("spotify_pause_resume", "Tạm dừng hoặc phát tiếp bài nhạc đang chạy trên Spotify"),
            ("spotify_next_previous", "Chuyển sang bài kế tiếp hoặc quay lại bài trước trên Spotify"),
            ("spotify_add_to_queue", "Thêm bài hát vào hàng đợi phát tiếp theo của Spotify"),
            ("spotify_like_current", "Lưu bài hát đang nghe vào danh sách Yêu thích trên Spotify"),
            ("spotify_current_track", "Cho biết tên bài hát, ca sĩ và album đang phát trên Spotify"),
            ("spotify_create_playlist", "Tạo playlist Spotify mới theo chủ đề yêu cầu"),
            ("spotify_shuffle_repeat", "Bật hoặc tắt chế độ phát ngẫu nhiên và lặp lại trên Spotify"),
            ("spotify_set_volume", "Chỉnh âm lượng phát nhạc riêng trong Spotify"),
            ("spotify_switch_device", "Chuyển phát nhạc Spotify sang loa hoặc điện thoại khác"),
            ("podcast_play_episode", "Tìm và phát một tập podcast mới theo kênh hoặc chủ đề"),
        ],
    },
    {
        "group": "smarthome_ext",
        "router_hint": "điều khiển thiết bị nhà thông minh mở rộng — đèn phòng, rèm cửa, quạt, máy lọc không khí, ổ cắm, khoá cửa và kịch bản nhà",
        "tools": [
            ("light_set_power", "Bật hoặc tắt đèn thông minh tại phòng chỉ định"),
            ("light_set_brightness_color", "Chỉnh độ sáng và màu sắc ánh sáng của đèn phòng thông minh"),
            ("curtain_control", "Mở hoặc đóng rèm cửa tự động theo phần trăm"),
            ("fan_set_speed", "Bật tắt quạt thông minh và chỉnh tốc độ gió hoặc chế độ quay"),
            ("air_purifier_mode", "Chỉnh chế độ hoạt động và xem chỉ số bụi mịn PM2.5 của máy lọc không khí"),
            ("smart_plug_toggle", "Bật tắt ổ cắm thông minh và xem công suất điện đang tiêu thụ"),
            ("door_lock_status", "Kiểm tra trạng thái khoá cửa thông minh đã khoá an toàn chưa"),
            ("robot_vacuum_start", "Ra lệnh robot hút bụi bắt đầu dọn dẹp theo phòng hoặc quay về dock sạc"),
            ("home_scene_activate", "Kích hoạt kịch bản nhà thông minh như về nhà, đi ngủ, xem phim"),
            ("water_heater_schedule", "Bật bình nóng lạnh và hẹn tự ngắt sau số phút định sẵn"),
            ("energy_consumption_report", "Xem báo cáo điện năng tiêu thụ hôm nay và tháng này của các thiết bị"),
            ("motion_sensor_history", "Kiểm tra lịch sử phát hiện chuyển động của cảm biến an ninh"),
        ],
    },
    {
        "group": "finance_budget",
        "router_hint": "quản lý chi tiêu cá nhân, ghi sổ thu chi, ngân sách tháng, quy đổi tỷ giá ngoại tệ, giá vàng và theo dõi chứng khoán",
        "tools": [
            ("expense_log", "Ghi nhận một khoản chi tiêu mới kèm số tiền và danh mục"),
            ("income_log", "Ghi nhận một khoản thu nhập mới vào sổ tài chính cá nhân"),
            ("budget_monthly_summary", "Tổng kết tổng chi tiêu theo từng danh mục trong tháng hiện tại"),
            ("budget_set_limit", "Đặt hạn mức chi tiêu tháng cho một danh mục như ăn uống hoặc mua sắm"),
            ("budget_check_remaining", "Kiểm tra số tiền ngân sách còn lại có thể chi trong tháng"),
            ("currency_convert", "Quy đổi số tiền giữa các đơn vị tiền tệ như VND, USD, EUR, JPY"),
            ("gold_price_lookup", "Tra cứu giá vàng SJC và vàng nhẫn mới nhất trong nước"),
            ("stock_quote_lookup", "Xem giá cổ phiếu, biến động trong ngày theo mã chứng khoán"),
            ("crypto_price_lookup", "Kiểm tra tỷ giá hiện tại của đồng tiền mã hoá như BTC, ETH"),
            ("bill_reminder_list", "Xem danh sách các hoá đơn định kỳ sắp tới hạn thanh toán"),
            ("split_bill_calculate", "Chia tiền hoá đơn nhóm ăn uống cho từng thành viên"),
            ("savings_goal_progress", "Theo dõi tiến độ mục tiêu tiết kiệm cá nhân"),
        ],
    },
    {
        "group": "translate_lang",
        "router_hint": "dịch thuật đa ngôn ngữ, tra từ điển Anh-Việt, giải thích ngữ pháp, sửa lỗi viết tiếng Anh và luyện phát âm",
        "tools": [
            ("translate_text", "Dịch một đoạn văn bản giữa tiếng Việt, tiếng Anh, tiếng Nhật và ngôn ngữ khác"),
            ("dictionary_define", "Tra nghĩa, từ loại, ví dụ và từ đồng nghĩa của một từ vựng"),
            ("grammar_check_en", "Kiểm tra và sửa lỗi ngữ pháp, diễn đạt tự nhiên cho câu tiếng Anh"),
            ("rewrite_tone_formal", "Viết lại đoạn văn hoặc email sang giọng văn trang trọng, lịch sự hơn"),
            ("pronunciation_guide", "Hướng dẫn phiên âm IPA và cách đọc chuẩn của từ tiếng Anh"),
            ("idiom_explain", "Giải thích ý nghĩa và cách dùng của thành ngữ hoặc cụm động từ"),
            ("flashcard_add_vocab", "Lưu từ vựng mới kèm nghĩa vào bộ thẻ ôn tập flashcard"),
            ("flashcard_quiz_next", "Lấy thẻ từ vựng tiếp theo để kiểm tra trí nhớ nhanh"),
            ("detect_language", "Nhận diện ngôn ngữ của một đoạn văn bản bất kỳ"),
            ("summarize_bilingual", "Tóm tắt bài viết tiếng Anh sang tiếng Việt ngắn gọn"),
            ("ipa_transcribe_sentence", "Chuyển cả câu tiếng Anh sang ký hiệu phiên âm IPA"),
        ],
    },
    {
        "group": "network_vpn",
        "router_hint": "chẩn đoán mạng Internet, đo tốc độ đường truyền, ping host, quản lý kết nối Wi-Fi, VPN, DNS và tường lửa",
        "tools": [
            ("net_speedtest", "Đo tốc độ tải xuống, tải lên và độ trễ ping của mạng hiện tại"),
            ("net_ping_host", "Kiểm tra kết nối và độ trễ ping tới một tên miền hoặc địa chỉ IP"),
            ("net_dns_lookup", "Tra cứu bản ghi DNS A, CNAME, MX của một tên miền"),
            ("wifi_list_networks", "Quét và liệt kê các mạng Wi-Fi khả dụng xung quanh"),
            ("wifi_connect_network", "Kết nối máy tính vào một mạng Wi-Fi đã lưu theo tên SSID"),
            ("vpn_connect_profile", "Bật kết nối VPN theo hồ sơ công ty hoặc khu vực chọn sẵn"),
            ("vpn_disconnect", "Ngắt kết nối VPN hiện tại để dùng mạng trực tiếp"),
            ("vpn_status", "Kiểm tra trạng thái kết nối VPN và địa chỉ IP công khai hiện tại"),
            ("net_open_ports", "Liệt kê các cổng TCP/UDP đang lắng nghe trên máy tính"),
            ("net_flush_dns", "Xoá bộ nhớ đệm DNS cục bộ để khắc phục lỗi không vào được web"),
            ("net_traceroute", "Theo dõi đường đi các nút mạng tới máy chủ đích để tìm điểm nghẽn"),
        ],
    },
    {
        "group": "clipboard_files",
        "router_hint": "thao tác tệp tin, thư mục trên ổ đĩa, giải nén zip, tìm file theo tên, đổi tên hàng loạt và quản lý lịch sử clipboard",
        "tools": [
            ("file_search_local", "Tìm tệp tin trên máy tính theo tên, đuôi file hoặc ngày sửa đổi"),
            ("file_list_directory", "Liệt kê các tệp và thư mục con bên trong một đường dẫn"),
            ("file_move_rename", "Di chuyển hoặc đổi tên tệp tin trong thư mục người dùng"),
            ("file_copy_backup", "Sao chép tệp hoặc thư mục sang vị trí sao lưu"),
            ("file_zip_compress", "Nén các tệp hoặc thư mục thành một tệp lưu trữ ZIP"),
            ("file_unzip_extract", "Giải nén tệp ZIP hoặc RAR vào thư mục đích"),
            ("file_disk_largest", "Tìm các tệp tin chiếm nhiều dung lượng ổ cứng nhất để dọn dẹp"),
            ("file_recent_downloads", "Xem danh sách các tệp mới tải về trong thư mục Downloads"),
            ("clipboard_get_history", "Xem các mục văn bản đã sao chép gần đây trong lịch sử clipboard"),
            ("clipboard_copy_text", "Chép một chuỗi văn bản vào bộ nhớ tạm clipboard"),
            ("file_hash_checksum", "Tính mã băm SHA256 hoặc MD5 của một tệp tin để kiểm tra toàn vẹn"),
            ("folder_open_explorer", "Mở thư mục cụ thể trong cửa sổ Windows File Explorer"),
        ],
    },
    {
        "group": "comms_chat",
        "router_hint": "nhắn tin đội nhóm trên Slack, Teams, Discord, Zalo — đọc tin nhắn chưa đọc, gửi tin vào kênh, tìm cuộc hội thoại và đặt trạng thái bận",
        "tools": [
            ("slack_list_unread", "Xem các tin nhắn và kênh chưa đọc gần đây trên Slack"),
            ("slack_send_message", "Gửi tin nhắn văn bản vào một kênh hoặc người nhận trên Slack"),
            ("slack_search_messages", "Tìm kiếm nội dung thảo luận cũ trong workspace Slack"),
            ("slack_set_status", "Cập nhật trạng thái làm việc hoặc đang họp trên Slack"),
            ("teams_list_chats", "Liệt kê các cuộc trò chuyện mới nhất trên Microsoft Teams"),
            ("teams_send_reply", "Trả lời tin nhắn trong một đoạn chat Microsoft Teams"),
            ("teams_join_meeting", "Mở và tham gia phòng họp trực tuyến Microsoft Teams sắp tới"),
            ("discord_send_channel", "Gửi thông báo vào một kênh văn bản trên máy chủ Discord"),
            ("discord_unread_mentions", "Kiểm tra các lượt nhắc tên chưa đọc trên Discord"),
            ("zalo_check_unread", "Kiểm tra số tin nhắn mới chưa đọc từ ứng dụng Zalo trên máy"),
            ("meeting_zoom_launch", "Mở link phòng họp Zoom từ mã cuộc họp hoặc lịch hẹn"),
        ],
    },
    {
        "group": "security_vault",
        "router_hint": "bảo mật cá nhân, tạo mật khẩu mạnh, quản lý kho mật khẩu, kiểm tra rò rỉ tài khoản, mã hoá file và tạo mã xác thực 2FA",
        "tools": [
            ("password_generate_strong", "Tạo mật khẩu ngẫu nhiên độ mạnh cao theo độ dài và ký tự tuỳ chọn"),
            ("vault_lookup_entry", "Tra cứu tên đăng nhập của dịch vụ lưu trong kho mật khẩu an toàn"),
            ("totp_get_code", "Sinh mã xác thực hai lớp 2FA tạm thời cho một tài khoản"),
            ("breach_check_email", "Kiểm tra xem địa chỉ email có từng xuất hiện trong vụ rò rỉ dữ liệu nào không"),
            ("url_safety_scan", "Kiểm tra đường link đáng ngờ có dấu hiệu lừa đảo hoặc mã độc không"),
            ("file_encrypt_aes", "Mã hoá một tệp nhạy cảm bằng mật khẩu bảo vệ trước khi lưu trữ"),
            ("file_decrypt_aes", "Giải mã tệp đã mã hoá khi cung cấp đúng khoá bảo vệ"),
            ("ssl_cert_inspect", "Kiểm tra hạn chứng chỉ bảo mật SSL/TLS của một trang web"),
            ("ssh_key_list", "Liệt kê các khoá công khai SSH hiện có trong thư mục người dùng"),
            ("privacy_clear_temp", "Xoá tệp tạm và bộ nhớ cache trình duyệt để bảo vệ quyền riêng tư"),
            ("process_signature_check", "Kiểm tra chữ ký số nhà phát hành của một tiến trình khả nghi trên máy"),
            ("firewall_status_check", "Kiểm tra trạng thái bật tắt của tường lửa Windows Defender"),
        ],
    },
]


def _expand_future_tool_desc(tdesc: str, ghint: str) -> str:
    """Align synthetic tool description detail/length (~125-130 chars) with real ALICE tool specs (~128.4 chars)."""
    base = tdesc.strip().rstrip(".")
    scope = ghint.split("—")[0].split(",")[0].strip()
    return f"{base} — phục vụ trực tiếp tác vụ {scope}."


def load_scale_200_catalog() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Build the 200-tool stress catalog: 59 real ALICE tools + 141 realistic future tools."""
    real_groups, real_tools = load_real_catalog()
    groups = list(real_groups)
    tools = list(real_tools)

    for dom in _FUTURE_DOMAINS:
        if len(tools) >= 200:
            break
        gname = dom["group"]
        ghint = dom["router_hint"]
        norm_hint = _normalize_group_router_hint(gname, ghint)
        tool_briefs: List[str] = []
        t_names: List[str] = []
        for tname, tdesc in dom["tools"]:
            if len(tools) >= 200:
                break
            rich_desc = _expand_future_tool_desc(tdesc, ghint)
            t_names.append(tname)
            tool_briefs.append(f"{tname}: {rich_desc}")
            tools.append({
                "name": tname,
                "group": gname,
                "description": rich_desc,
                "passage": format_tool_passage(tname, gname, rich_desc, norm_hint),
                "is_real": False,
            })
        if t_names:
            groups.append({
                "name": gname,
                "router_hint": norm_hint,
                "tools": t_names,
                "passage": format_group_passage(gname, norm_hint, tool_briefs),
                "is_real": False,
            })

    assert len(tools) == 200, f"Expected exactly 200 tools, got {len(tools)}"
    return groups, tools


if __name__ == "__main__":
    rg, rt = load_real_catalog()
    sg, st = load_scale_200_catalog()
    print(f"Real catalog: {len(rg)} groups, {len(rt)} tools")
    print(f"Scale-200 catalog: {len(sg)} groups, {len(st)} tools")
