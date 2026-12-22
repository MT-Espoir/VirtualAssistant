"""SQLite v6 memory schema migration, CAS updates, F10 contradiction, and pending turns."""

import hashlib
import uuid

from utils.text_norm import facts_contradict

MAX_PENDING_TURNS = 100
PENDING_TURNS_TTL_DAYS = 7


def _table_columns(connection, table: str) -> set:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_column_if_missing(connection, table: str, column: str, definition: str) -> None:
    if column not in _table_columns(connection, table):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def apply_migration_v6(connection, now_fn) -> None:
    """Upgrade schema v5 -> v6: lineage columns, CAS version, superseded_by, and pending turns."""
    _add_column_if_missing(connection, "memory_facts", "version", "INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing(connection, "memory_facts", "source_trust", "TEXT NOT NULL DEFAULT 'legacy_unknown'")
    _add_column_if_missing(connection, "memory_facts", "tainted", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(connection, "memory_facts", "superseded_by", "TEXT")
    _add_column_if_missing(connection, "habit_observations", "source_trust", "TEXT NOT NULL DEFAULT 'legacy_unknown'")

    connection.execute(
        "CREATE TABLE IF NOT EXISTS pending_memory_turns ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "turn_uid TEXT NOT NULL UNIQUE, "
        "session_id TEXT NOT NULL, "
        "role TEXT NOT NULL, "
        "text TEXT NOT NULL, "
        "tainted INTEGER NOT NULL DEFAULT 0 CHECK(tainted IN (0, 1)), "
        "source_trust TEXT NOT NULL DEFAULT 'user', "
        "created_at TEXT NOT NULL, "
        "expires_at TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_memory_turns_expiry "
        "ON pending_memory_turns(tainted, expires_at)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(6, ?)",
        (now_fn(),),
    )
    connection.execute("PRAGMA user_version = 6")


def _field(item, name, default=None):
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def enqueue_pending_turns(
    connection, turns, *, session_id: str, now_iso: str, expires_iso: str, max_rows: int = MAX_PENDING_TURNS,
) -> int:
    """Persist untainted turns into pending_memory_turns with TTL and max-row cap."""
    connection.execute("DELETE FROM pending_memory_turns WHERE expires_at < ?", (now_iso,))
    items = list(turns or ())
    if not items or any(
        bool(_field(t, "tainted", False)) or _field(t, "source_trust", "user") == "external_untrusted"
        for t in items
    ):
        return 0
    inserted = 0
    for idx, turn in enumerate(items):
        text = str(_field(turn, "text", "") or "").strip()
        role = str(_field(turn, "role", "user") or "user")
        if not text:
            continue
        trust = str(_field(turn, "source_trust", None) or ("user" if role == "user" else "local_verified"))
        uid = f"{session_id}:{hashlib.sha256(f'{session_id}|{now_iso}|{idx}|{role}|{text}'.encode('utf-8')).hexdigest()[:16]}:{uuid.uuid4().hex[:8]}"
        cur = connection.execute(
            "INSERT OR IGNORE INTO pending_memory_turns("
            "turn_uid, session_id, role, text, tainted, source_trust, created_at, expires_at) "
            "VALUES(?, ?, ?, ?, 0, ?, ?, ?)",
            (uid, str(session_id), role, text, trust, now_iso, expires_iso),
        )
        inserted += max(0, cur.rowcount)
    cap = max(1, int(max_rows))
    total = int(connection.execute("SELECT COUNT(*) FROM pending_memory_turns").fetchone()[0])
    if total > cap:
        connection.execute(
            "DELETE FROM pending_memory_turns WHERE id IN ("
            "SELECT id FROM pending_memory_turns ORDER BY id ASC LIMIT ?)",
            (total - cap,),
        )
    return inserted


def fetch_pending_turns(connection, *, now_iso: str, limit: int = 40) -> list:
    rows = connection.execute(
        "SELECT id, turn_uid, session_id, role, text, tainted, source_trust, created_at, expires_at "
        "FROM pending_memory_turns "
        "WHERE tainted = 0 AND source_trust <> 'external_untrusted' AND expires_at >= ? "
        "ORDER BY id ASC LIMIT ?",
        (now_iso, max(1, int(limit))),
    ).fetchall()
    return [dict(r) for r in rows]


def delete_pending_turns(connection, ids) -> int:
    clean_ids = [int(i) for i in (ids or ()) if i is not None]
    if not clean_ids:
        return 0
    placeholders = ",".join("?" for _ in clean_ids)
    cur = connection.execute(f"DELETE FROM pending_memory_turns WHERE id IN ({placeholders})", clean_ids)
    return max(0, cur.rowcount)


def purge_expired_pending_turns(connection, *, now_iso: str) -> int:
    cur = connection.execute("DELETE FROM pending_memory_turns WHERE expires_at < ?", (now_iso,))
    return max(0, cur.rowcount)


def update_memory_fact_cas(
    connection, fact_id: str, *, expected_version: int, actor: str = "ai_inferred",
    now_iso: str, **fields,
) -> bool:
    """Update a memory_facts row guarded by expected_version CAS and user_stated immutability."""
    allowed = ("value_json", "status", "confidence", "sensitivity", "consent_scope", "superseded_by")
    sets = [f"{col} = ?" for col in allowed if col in fields]
    params = [fields[col] for col in allowed if col in fields]
    sets.append("version = version + 1")
    sets.append("updated_at = ?")
    params.extend([now_iso, str(fact_id), int(expected_version), str(actor)])
    cur = connection.execute(
        f"UPDATE memory_facts SET {', '.join(sets)} "
        "WHERE fact_id = ? AND version = ? AND (user_corrected = 0 OR ? = 'user_stated')",
        params,
    )
    return cur.rowcount == 1


def mark_contradicted_facts(
    connection, *, new_fact_id: str, new_text: str, new_user_corrected: bool, now_iso: str,
) -> tuple:
    """Mark lower/equal-authority contradicting facts; block ai_inferred against user_stated."""
    import json

    rows = connection.execute(
        "SELECT fact_id, value_json, version, user_corrected FROM memory_facts "
        "WHERE namespace IN ('profile.note', 'profile.auto_fact') "
        "AND status IN ('confirmed', 'candidate') AND fact_id <> ?",
        (str(new_fact_id),),
    ).fetchall()
    contradicting = []
    for row in rows:
        try:
            text = json.loads(row["value_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(text, str) and facts_contradict(new_text, text):
            if not new_user_corrected and bool(row["user_corrected"]):
                return 0, True
            contradicting.append(row)
    marked = 0
    actor = "user_stated" if new_user_corrected else "ai_inferred"
    for row in contradicting:
        ok = update_memory_fact_cas(
            connection, row["fact_id"], expected_version=int(row["version"]),
            actor=actor, now_iso=now_iso, status="contradicted", superseded_by=str(new_fact_id),
        )
        if ok:
            marked += 1
    return marked, False
