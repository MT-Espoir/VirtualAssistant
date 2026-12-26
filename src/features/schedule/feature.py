"""Khai báo Feature `schedule`."""

from features.contract import Feature
from features.schedule import tools
from features.schedule.prompt import CASE_SCHEDULE, ROUTER_HINT

FEATURE = Feature(
    name="schedule",
    register=tools.register,
    requires=(),
    prompt=CASE_SCHEDULE,
    router_hint=ROUTER_HINT,
    max_spec_chars=2_300,
    share_with_cases={"pim": ("smart_schedule", "list_reminders")},
)
