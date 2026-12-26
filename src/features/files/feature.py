"""Feature khai báo cho thao tác quét và đọc tệp cục bộ an toàn."""

from features.contract import Feature
from features.files import prompt, tools

FEATURE = Feature(
    name="files",
    register=tools.register,
    requires=(),
    prompt=prompt.CASE_FILES,
    router_hint=prompt.ROUTER_HINT,
    max_spec_chars=850,
)
