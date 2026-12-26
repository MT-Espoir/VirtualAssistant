"""Tool registration for Standing Watch (`manage_watch`)."""

from agent.results import ActionResult
from agent.tools import Tool
from services.watch_service import create_standing_watch, handle_hub_action


def _is_create(action: str = "list", **_) -> bool:
    return str(action or "").strip().lower() == "create"


def register(registry, ctx) -> None:
    def manage_watch(
        action: str = "list",
        topic: str = "",
        tool_name: str = "",
        tool_args: dict = None,
        cadence: dict = None,
        keywords: list = None,
        semantic_criteria: str = "",
        stop_on_match: bool = True,
        watch_id: str = "",
    ) -> ActionResult:
        deps = getattr(ctx, "watch_service", None)
        if deps is None or getattr(deps, "store", None) is None:
            return ActionResult(
                "Tính năng theo dõi nền chưa sẵn sàng.",
                name="manage_watch", status="refused", reason="dependency_unavailable", layer="local",
            )
        act = str(action or "list").strip().lower()
        if act == "create":
            res = create_standing_watch(
                deps, topic=topic, tool_name=tool_name, tool_args=tool_args or {},
                cadence_spec=cadence, keywords=keywords,
                semantic_criteria=semantic_criteria, stop_on_match=bool(stop_on_match),
            )
            if not res.get("ok"):
                return ActionResult(
                    res.get("message") or "Không tạo được theo dõi nền.",
                    name="manage_watch", status="refused", reason="policy_refused", layer="local",
                )
            w = res["watch"]
            return ActionResult(
                f"Đã tạo theo dõi '{w['topic']}' (mã {w['id']}), kiểm tra kế tiếp lúc {w['next_check_utc']}.",
                name="manage_watch", status="verified", reason="ok", layer="local",
            )
        if act == "list":
            rows = deps.store.list_watches(statuses=("ACTIVE", "MATCHED_UNACKED"))
            if not rows:
                return ActionResult(
                    "Hiện không có theo dõi nền nào đang hoạt động.",
                    name="manage_watch", status="verified", reason="ok", layer="local",
                )
            lines = [f"- {r['id']}: {r['topic']} [{r['status']}, nguồn {r['source']}]" for r in rows]
            return ActionResult(
                "Các theo dõi đang hoạt động:\n" + "\n".join(lines),
                name="manage_watch", status="verified", reason="ok", layer="local",
            )
        if act == "stop":
            res = handle_hub_action(deps, {"action": "stop_watch", "watch_id": watch_id})
            if not res.get("ok"):
                return ActionResult(
                    f"Không tìm thấy theo dõi đang hoạt động với mã '{watch_id}'.",
                    name="manage_watch", status="failed", reason="target_not_found", layer="local",
                )
            return ActionResult(
                f"Đã dừng theo dõi {watch_id}.",
                name="manage_watch", status="verified", reason="ok", layer="local",
            )
        return ActionResult(
            f"Hành động '{action}' không hợp lệ (chỉ hỗ trợ create, list, stop).",
            name="manage_watch", status="failed", reason="invalid_arguments", layer="local",
        )

    registry.register(Tool(
        name="manage_watch",
        description="Tạo, liệt kê hoặc dừng theo dõi nền định kỳ (chỉ đọc mail/web).",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list", "stop"]},
                "topic": {"type": "string"},
                "tool_name": {"type": "string"},
                "tool_args": {"type": "object"},
                "cadence": {"type": "object"},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "semantic_criteria": {"type": "string"},
                "stop_on_match": {"type": "boolean"},
                "watch_id": {"type": "string"},
            },
            "required": ["action"],
        },
        handler=manage_watch,
        persistent=_is_create,
        untrusted_output=False,
        evidence_policy="local_commit",
    ))
