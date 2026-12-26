"""Khai báo Feature `pim`."""

from features.contract import Feature
from features.pim import tools
from features.pim.prompt import CASE_PIM, ROUTER_HINT

FEATURE = Feature(
    name="pim",
    register=tools.register,
    # KHÔNG khai `requires`: hai nguồn độc lập, thiếu một cái thì phần kia
    # vẫn dùng được — `register` tự bỏ qua nguồn nào là None.
    prompt=CASE_PIM,
    router_hint=ROUTER_HINT,
    max_spec_chars=1_500,
    # Allowlist tường minh chỉ các tool ĐỌC lịch Google sang case `schedule`;
    # tuyệt đối không dùng heuristic để tránh lộ tool Gmail.
    share_with_cases={"schedule": ("gws_calendar_today", "gws_calendar_upcoming")},
)
