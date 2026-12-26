"""Feature declaration for Standing Watch (`manage_watch`)."""

from features.contract import Feature
from features.watch import prompt, tools

FEATURE = Feature(
    name="watch",
    register=tools.register,
    requires=(),
    prompt=prompt.CASE_WATCH,
    router_hint=prompt.ROUTER_HINT,
    max_spec_chars=650,
)
