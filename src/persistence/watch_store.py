"""SQLite v7 schema migration and CRUD helpers for standing watches and Universal Hub items."""

import json
from types import SimpleNamespace
from typing import Any, Optional

VALID_WATCH_STATUSES = frozenset({"ACTIVE", "MATCHED_UNACKED", "COMPLETED", "STOPPED"})
VALID_HUB_KINDS = frozenset({"proposal", "watch_finding", "info_card", "notice"})
VALID_HUB_ACK_STATES = frozenset({"UNREAD", "ACKED", "DISMISSED"})


def _json_dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_load(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def apply_migration_v7(connection, now_fn) -> None:
    """Upgrade schema v6 -> v7: standing_watches and hub_items tables."""
    connection.execute(
        "CREATE TABLE IF NOT EXISTS standing_watches ("
        "id TEXT PRIMARY KEY, "
        "topic TEXT NOT NULL, "
        "source TEXT NOT NULL, "
        "check_spec_json TEXT NOT NULL, "
        "cadence_spec_json TEXT NOT NULL, "
        "stop_on_match INTEGER NOT NULL DEFAULT 1 CHECK(stop_on_match IN (0, 1)), "
        "tainted_at_create INTEGER NOT NULL DEFAULT 0 CHECK(tainted_at_create IN (0, 1)), "
        "status TEXT NOT NULL DEFAULT 'ACTIVE' "
        "CHECK(status IN ('ACTIVE', 'MATCHED_UNACKED', 'COMPLETED', 'STOPPED')), "
        "last_seen_cursor_json TEXT NOT NULL DEFAULT '{}', "
        "next_check_utc TEXT NOT NULL, "
        "checks_today INTEGER NOT NULL DEFAULT 0, "
        "llm_evals_today INTEGER NOT NULL DEFAULT 0, "
        "fail_streak INTEGER NOT NULL DEFAULT 0, "
        "last_reset_day TEXT NOT NULL DEFAULT '', "
        "created_at_utc TEXT NOT NULL, "
        "updated_at_utc TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_standing_watches_due "
        "ON standing_watches(status, next_check_utc)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS hub_items ("
        "item_id TEXT PRIMARY KEY, "
        "kind TEXT NOT NULL CHECK(kind IN ('proposal', 'watch_finding', 'info_card', 'notice')), "
        "source_trust TEXT NOT NULL, "
        "title TEXT NOT NULL, "
        "display_blocks_json TEXT NOT NULL, "
        "ref_id TEXT NOT NULL DEFAULT '', "
        "ack_state TEXT NOT NULL DEFAULT 'UNREAD' "
        "CHECK(ack_state IN ('UNREAD', 'ACKED', 'DISMISSED')), "
        "created_at_utc TEXT NOT NULL, "
        "expires_at_utc TEXT)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_hub_items_active "
        "ON hub_items(ack_state, created_at_utc)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(7, ?)",
        (now_fn(),),
    )
    connection.execute("PRAGMA user_version = 7")


def _decode_watch(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    d["check_spec"] = _json_load(d.get("check_spec_json"), {})
    d["cadence_spec"] = _json_load(d.get("cadence_spec_json"), {})
    d["last_seen_cursor"] = _json_load(d.get("last_seen_cursor_json"), {})
    d["stop_on_match"] = bool(d.get("stop_on_match"))
    d["tainted_at_create"] = int(bool(d.get("tainted_at_create")))
    return d


def _decode_hub_item(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    d["display_blocks"] = _json_load(d.get("display_blocks_json"), [])
    return d


def create_watch(
    connection,
    *,
    watch_id: str,
    topic: str,
    source: str,
    check_spec: dict,
    cadence_spec: dict,
    stop_on_match: bool,
    tainted_at_create: int,
    next_check_utc: str,
    now_utc: str,
    last_reset_day: str,
) -> dict:
    connection.execute(
        "INSERT INTO standing_watches("
        "id, topic, source, check_spec_json, cadence_spec_json, stop_on_match, "
        "tainted_at_create, status, last_seen_cursor_json, next_check_utc, "
        "checks_today, llm_evals_today, fail_streak, last_reset_day, "
        "created_at_utc, updated_at_utc) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, 'ACTIVE', '{}', ?, 0, 0, 0, ?, ?, ?)",
        (
            str(watch_id), str(topic), str(source),
            _json_dump(check_spec), _json_dump(cadence_spec),
            1 if stop_on_match else 0, 1 if tainted_at_create else 0,
            str(next_check_utc), str(last_reset_day), str(now_utc), str(now_utc),
        ),
    )
    return get_watch(connection, watch_id)


def get_watch(connection, watch_id: str) -> Optional[dict]:
    row = connection.execute(
        "SELECT * FROM standing_watches WHERE id = ?", (str(watch_id),)
    ).fetchone()
    return _decode_watch(row)


def list_watches(connection, *, statuses=None) -> list[dict]:
    if statuses:
        clean = [s for s in statuses if s in VALID_WATCH_STATUSES]
        if not clean:
            return []
        marks = ",".join("?" for _ in clean)
        rows = connection.execute(
            f"SELECT * FROM standing_watches WHERE status IN ({marks}) ORDER BY created_at_utc DESC",
            tuple(clean),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM standing_watches ORDER BY created_at_utc DESC"
        ).fetchall()
    return [_decode_watch(r) for r in rows]


def count_active_watches(connection) -> int:
    row = connection.execute(
        "SELECT COUNT(*) FROM standing_watches WHERE status IN ('ACTIVE', 'MATCHED_UNACKED')"
    ).fetchone()
    return int(row[0]) if row is not None else 0


def fetch_due_watch(connection, now_utc: str) -> Optional[dict]:
    row = connection.execute(
        "SELECT * FROM standing_watches "
        "WHERE status = 'ACTIVE' AND next_check_utc <= ? "
        "ORDER BY next_check_utc ASC LIMIT 1",
        (str(now_utc),),
    ).fetchone()
    return _decode_watch(row)


def update_watch_after_tick(
    connection,
    watch_id: str,
    *,
    next_check_utc: str,
    last_seen_cursor: dict,
    checks_today: int,
    llm_evals_today: int,
    fail_streak: int,
    last_reset_day: str,
    now_utc: str,
    status: Optional[str] = None,
) -> bool:
    if status is not None and status not in VALID_WATCH_STATUSES:
        raise ValueError(f"Invalid watch status: {status}")
    if status is None:
        cur = connection.execute(
            "UPDATE standing_watches SET next_check_utc = ?, last_seen_cursor_json = ?, "
            "checks_today = ?, llm_evals_today = ?, fail_streak = ?, last_reset_day = ?, "
            "updated_at_utc = ? WHERE id = ?",
            (
                str(next_check_utc), _json_dump(last_seen_cursor or {}),
                int(checks_today), int(llm_evals_today), int(fail_streak),
                str(last_reset_day), str(now_utc), str(watch_id),
            ),
        )
    else:
        cur = connection.execute(
            "UPDATE standing_watches SET next_check_utc = ?, last_seen_cursor_json = ?, "
            "checks_today = ?, llm_evals_today = ?, fail_streak = ?, last_reset_day = ?, "
            "status = ?, updated_at_utc = ? WHERE id = ?",
            (
                str(next_check_utc), _json_dump(last_seen_cursor or {}),
                int(checks_today), int(llm_evals_today), int(fail_streak),
                str(last_reset_day), str(status), str(now_utc), str(watch_id),
            ),
        )
    return cur.rowcount == 1


def update_watch_status(
    connection,
    watch_id: str,
    status: str,
    *,
    now_utc: str,
    last_seen_cursor: Optional[dict] = None,
    next_check_utc: Optional[str] = None,
) -> bool:
    if status not in VALID_WATCH_STATUSES:
        raise ValueError(f"Invalid watch status: {status}")
    fields = ["status = ?", "updated_at_utc = ?"]
    params: list[Any] = [status, str(now_utc)]
    if last_seen_cursor is not None:
        fields.append("last_seen_cursor_json = ?")
        params.append(_json_dump(last_seen_cursor))
    if next_check_utc is not None:
        fields.append("next_check_utc = ?")
        params.append(str(next_check_utc))
    params.append(str(watch_id))
    cur = connection.execute(
        f"UPDATE standing_watches SET {', '.join(fields)} WHERE id = ?", tuple(params)
    )
    return cur.rowcount == 1


def upsert_hub_item(
    connection,
    *,
    item_id: str,
    kind: str,
    source_trust: str,
    title: str,
    display_blocks: list,
    ref_id: str = "",
    ack_state: str = "UNREAD",
    created_at_utc: str,
    expires_at_utc: Optional[str] = None,
) -> dict:
    if kind not in VALID_HUB_KINDS:
        raise ValueError(f"Invalid hub kind: {kind}")
    if ack_state not in VALID_HUB_ACK_STATES:
        raise ValueError(f"Invalid ack_state: {ack_state}")
    connection.execute(
        "INSERT OR REPLACE INTO hub_items("
        "item_id, kind, source_trust, title, display_blocks_json, ref_id, "
        "ack_state, created_at_utc, expires_at_utc) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(item_id), str(kind), str(source_trust), str(title),
            _json_dump(display_blocks or []), str(ref_id or ""),
            str(ack_state), str(created_at_utc), expires_at_utc,
        ),
    )
    return get_hub_item(connection, item_id)


def get_hub_item(connection, item_id: str) -> Optional[dict]:
    row = connection.execute(
        "SELECT * FROM hub_items WHERE item_id = ?", (str(item_id),)
    ).fetchone()
    return _decode_hub_item(row)


def list_active_hub_items(connection, *, now_utc: Optional[str] = None) -> list[dict]:
    if now_utc:
        rows = connection.execute(
            "SELECT * FROM hub_items WHERE ack_state = 'UNREAD' "
            "AND (expires_at_utc IS NULL OR expires_at_utc > ?) "
            "ORDER BY created_at_utc DESC",
            (str(now_utc),),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM hub_items WHERE ack_state = 'UNREAD' "
            "ORDER BY created_at_utc DESC"
        ).fetchall()
    return [_decode_hub_item(r) for r in rows]


def set_hub_item_ack_state(connection, item_id: str, ack_state: str) -> bool:
    if ack_state not in VALID_HUB_ACK_STATES:
        raise ValueError(f"Invalid ack_state: {ack_state}")
    cur = connection.execute(
        "UPDATE hub_items SET ack_state = ? WHERE item_id = ?",
        (str(ack_state), str(item_id)),
    )
    return cur.rowcount == 1


def set_hub_items_ack_by_ref(connection, ref_id: str, ack_state: str) -> int:
    if ack_state not in VALID_HUB_ACK_STATES:
        raise ValueError(f"Invalid ack_state: {ack_state}")
    cur = connection.execute(
        "UPDATE hub_items SET ack_state = ? WHERE ref_id = ? AND ack_state = 'UNREAD'",
        (str(ack_state), str(ref_id)),
    )
    return max(0, cur.rowcount)


def purge_expired_hub_items(connection, now_utc: str) -> int:
    cur = connection.execute(
        "DELETE FROM hub_items WHERE expires_at_utc IS NOT NULL AND expires_at_utc <= ?",
        (str(now_utc),),
    )
    return max(0, cur.rowcount)


def bind_watch_store(database) -> SimpleNamespace:
    """Bind pure watch/hub CRUD functions to LocalDatabase for DI into services/."""
    return SimpleNamespace(
        create_watch=lambda **kw: database.watch_write(create_watch, **kw),
        get_watch=lambda wid: database.watch_read(get_watch, wid),
        list_watches=lambda **kw: database.watch_read(list_watches, **kw),
        count_active_watches=lambda: database.watch_read(count_active_watches),
        fetch_due_watch=lambda now_utc: database.watch_read(fetch_due_watch, now_utc),
        update_watch_after_tick=lambda wid, **kw: database.watch_write(update_watch_after_tick, wid, **kw),
        update_watch_status=lambda wid, st, **kw: database.watch_write(update_watch_status, wid, st, **kw),
        upsert_hub_item=lambda **kw: database.watch_write(upsert_hub_item, **kw),
        get_hub_item=lambda iid: database.watch_read(get_hub_item, iid),
        list_active_hub_items=lambda **kw: database.watch_read(list_active_hub_items, **kw),
        set_hub_item_ack_state=lambda iid, st: database.watch_write(set_hub_item_ack_state, iid, st),
        set_hub_items_ack_by_ref=lambda ref, st: database.watch_write(set_hub_items_ack_by_ref, ref, st),
        purge_expired_hub_items=lambda now_utc: database.watch_write(purge_expired_hub_items, now_utc),
    )
