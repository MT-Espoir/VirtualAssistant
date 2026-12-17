"""SQLite storage, schema migrations, default seeds, and legacy JSON import."""

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from scheduler.models import (
    DEFAULT_TZ,
    AuditLogEntry,
    DayOverride,
    Item,
    ItemOverride,
    PolicyRule,
    Reminder,
    Routine,
    format_utc,
)

SCHEMA_VERSION = 5
MIN_SQLITE_VERSION = (3, 31, 0)

_MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version     INTEGER PRIMARY KEY,
  applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS legacy_imports (
  source_path   TEXT PRIMARY KEY,
  imported_at   TEXT NOT NULL,
  rows_imported INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS routines (
  id            INTEGER PRIMARY KEY,
  title         TEXT NOT NULL,
  context_tag   TEXT NOT NULL,
  rrule         TEXT NOT NULL,
  dtstart_local TEXT NOT NULL,
  duration_min  INTEGER NOT NULL,
  tz            TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
  active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS day_overrides (
  id                   INTEGER PRIMARY KEY,
  date_from            TEXT NOT NULL,
  date_to              TEXT NOT NULL,
  context_tag          TEXT NOT NULL,
  mode                 TEXT NOT NULL CHECK (mode IN ('disable','replace')),
  replace_with_context TEXT,
  note                 TEXT
);

CREATE TABLE IF NOT EXISTS items (
  id                    INTEGER PRIMARY KEY,
  kind                  TEXT NOT NULL CHECK (kind IN ('EVENT','TASK','ACTION','GOAL')),
  title                 TEXT NOT NULL,
  context_tag           TEXT NOT NULL,
  status                TEXT NOT NULL DEFAULT 'SCHEDULED'
                        CHECK (status IN ('UNSCHEDULED','SCHEDULED','DONE','CANCELLED')),
  hardness              TEXT NOT NULL DEFAULT 'STRICT'
                        CHECK (hardness IN ('STRICT','SOFT')),
  flexibility           TEXT NOT NULL DEFAULT 'FIXED'
                        CHECK (flexibility IN ('FIXED','MOVABLE')),
  priority              INTEGER NOT NULL DEFAULT 3,
  duration_min          INTEGER NOT NULL,
  start_utc             TEXT,
  end_utc               TEXT,
  is_all_day            INTEGER NOT NULL DEFAULT 0,
  date_local            TEXT,
  rrule                 TEXT,
  dtstart_local         TEXT,
  tz                    TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
  exdates               TEXT,
  travel_before_min     INTEGER NOT NULL DEFAULT 0,
  travel_after_min      INTEGER NOT NULL DEFAULT 0,
  reminder_offsets_json TEXT,
  earliest_utc          TEXT,
  deadline_utc          TEXT,
  action_command        TEXT,
  tainted_at_schedule   INTEGER NOT NULL DEFAULT 1,
  action_task_id        TEXT,
  frozen_intent_json    TEXT,
  version               INTEGER NOT NULL DEFAULT 1,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_status_start ON items(status, start_utc);

CREATE TABLE IF NOT EXISTS item_overrides (
  item_id        INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  recurrence_id  TEXT NOT NULL,
  cancelled      INTEGER NOT NULL DEFAULT 0,
  new_start_utc  TEXT,
  new_end_utc    TEXT,
  PRIMARY KEY (item_id, recurrence_id)
);
CREATE INDEX IF NOT EXISTS idx_overrides_new_range ON item_overrides(new_start_utc, new_end_utc)
  WHERE cancelled = 0;

CREATE TABLE IF NOT EXISTS policy_rules (
  task_context     TEXT NOT NULL,
  blocker_kind     TEXT NOT NULL
                   CHECK (blocker_kind IN ('ITEM_STRICT','ITEM_SOFT','ROUTINE')),
  blocker_context  TEXT NOT NULL DEFAULT '*',
  severity         TEXT NOT NULL CHECK (severity IN ('OK','WARN','CONFLICT')),
  PRIMARY KEY (task_context, blocker_kind, blocker_context)
);

CREATE TABLE IF NOT EXISTS reminders (
  id                    INTEGER PRIMARY KEY,
  item_id               INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  occurrence_start_utc  TEXT NOT NULL,
  offset_min            INTEGER NOT NULL,
  next_fire_utc         TEXT NOT NULL,
  snoozed_until_utc     TEXT,
  snooze_count          INTEGER NOT NULL DEFAULT 0,
  status                TEXT NOT NULL DEFAULT 'PENDING'
                        CHECK (status IN ('PENDING','FIRED','DISMISSED','MISSED')),
  fire_at_utc           TEXT GENERATED ALWAYS AS
                        (COALESCE(snoozed_until_utc, next_fire_utc)) VIRTUAL,
  next_attempt_utc      TEXT,
  missed_reason         TEXT,
  UNIQUE (item_id, occurrence_start_utc, offset_min)
);
CREATE INDEX IF NOT EXISTS idx_rem_fire ON reminders(fire_at_utc) WHERE status = 'PENDING';

CREATE TABLE IF NOT EXISTS audit_log (
  id          INTEGER PRIMARY KEY,
  ts_utc      TEXT NOT NULL,
  actor       TEXT NOT NULL,
  action      TEXT NOT NULL,
  item_id     INTEGER,
  before_json TEXT,
  after_json  TEXT,
  reason      TEXT,
  undone      INTEGER NOT NULL DEFAULT 0
);
"""

DEFAULT_POLICY_ROWS = (
    # work
    ("work", "ITEM_STRICT", "*", "CONFLICT"),
    ("work", "ITEM_SOFT", "*", "WARN"),
    ("work", "ROUTINE", "work", "OK"),
    ("work", "ROUTINE", "morning_peak", "OK"),
    ("work", "ROUTINE", "sleep", "CONFLICT"),
    # leisure
    ("leisure", "ITEM_STRICT", "*", "CONFLICT"),
    ("leisure", "ITEM_SOFT", "*", "WARN"),
    ("leisure", "ROUTINE", "work", "WARN"),
    ("leisure", "ROUTINE", "sleep", "CONFLICT"),
    ("leisure", "ROUTINE", "leisure", "OK"),
    # personal
    ("personal", "ITEM_STRICT", "*", "CONFLICT"),
    ("personal", "ITEM_SOFT", "*", "WARN"),
    ("personal", "ROUTINE", "work", "WARN"),
    ("personal", "ROUTINE", "sleep", "CONFLICT"),
    ("personal", "ROUTINE", "personal", "OK"),
    # morning_peak
    ("morning_peak", "ITEM_STRICT", "*", "CONFLICT"),
    ("morning_peak", "ITEM_SOFT", "*", "WARN"),
    ("morning_peak", "ROUTINE", "work", "OK"),
    ("morning_peak", "ROUTINE", "morning_peak", "OK"),
    ("morning_peak", "ROUTINE", "sleep", "CONFLICT"),
    # sleep
    ("sleep", "ITEM_STRICT", "*", "CONFLICT"),
    ("sleep", "ITEM_SOFT", "*", "WARN"),
    ("sleep", "ROUTINE", "sleep", "OK"),
)

DEFAULT_ROUTINE_ROWS = (
    (
        "Giờ làm việc",
        "work",
        "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
        "2026-01-05T08:00",
        540,
        DEFAULT_TZ,
        1,
    ),
    (
        "Giờ ngủ",
        "sleep",
        "FREQ=DAILY",
        "2026-01-01T23:00",
        480,
        DEFAULT_TZ,
        1,
    ),
)


def check_sqlite_version() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} quá cũ; cần >= "
            f"{'.'.join(map(str, MIN_SQLITE_VERSION))} cho generated column."
        )


def _now_utc_str() -> str:
    return format_utc(datetime.now(timezone.utc))


class SchedulerStore:
    """Low-level SQLite persistence for the Context-Aware Scheduling Core."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        seed_defaults: bool = True,
    ) -> None:
        check_sqlite_version()
        self.path = Path(db_path)
        self.busy_timeout_ms = max(100, int(busy_timeout_ms))
        self.seed_defaults = bool(seed_defaults)
        self._migration_lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(
            str(self.path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def read(self):
        with self.connection() as conn:
            yield conn

    @contextmanager
    def write(self):
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def _migrate(self) -> None:
        with self._migration_lock, self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Scheduler DB schema {current} mới hơn code {SCHEMA_VERSION}"
                )
            if current == SCHEMA_VERSION:
                return
            fk_disabled = False
            if 0 < current < 5:
                # Must disable FK outside any transaction so DROP TABLE items preserves children.
                conn.execute("PRAGMA foreign_keys = OFF")
                fk_disabled = True
            conn.execute("BEGIN IMMEDIATE")
            try:
                now_s = _now_utc_str()
                if current < 1:
                    for stmt in _MIGRATION_1.split(";"):
                        if stmt.strip():
                            conn.execute(stmt)
                    for ver in (1, 2, 3, 4, 5):
                        conn.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(?, ?)",
                            (ver, now_s),
                        )
                    self._seed_defaults_in_tx(conn)
                    conn.execute("PRAGMA user_version = 5")
                else:
                    if current < 2:
                        cols = {r["name"] for r in conn.execute("PRAGMA table_info(reminders)").fetchall()}
                        if "next_attempt_utc" not in cols:
                            conn.execute("ALTER TABLE reminders ADD COLUMN next_attempt_utc TEXT")
                        if "missed_reason" not in cols:
                            conn.execute("ALTER TABLE reminders ADD COLUMN missed_reason TEXT")
                        conn.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(2, ?)",
                            (now_s,),
                        )
                        conn.execute("PRAGMA user_version = 2")
                    if current < 3:
                        self._migrate_v2_to_v3_in_tx(conn, now_s)
                    if current < 4:
                        icols = {r["name"] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
                        if "frozen_intent_json" not in icols:
                            conn.execute("ALTER TABLE items ADD COLUMN frozen_intent_json TEXT")
                        conn.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(4, ?)",
                            (now_s,),
                        )
                        conn.execute("PRAGMA user_version = 4")
                    if current < 5:
                        self._migrate_v4_to_v5_in_tx(conn, now_s)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if fk_disabled:
                    conn.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _rebuild_items_table_in_tx(
        conn: sqlite3.Connection,
        *,
        version: int,
        now_s: str,
        include_frozen_intent: bool,
    ) -> None:
        frozen_col_ddl = "  frozen_intent_json    TEXT,\n" if include_frozen_intent else ""
        frozen_col = ", frozen_intent_json" if include_frozen_intent else ""
        conn.execute(
            f"""
            CREATE TABLE items_new (
              id                    INTEGER PRIMARY KEY,
              kind                  TEXT NOT NULL CHECK (kind IN ('EVENT','TASK','ACTION','GOAL')),
              title                 TEXT NOT NULL,
              context_tag           TEXT NOT NULL,
              status                TEXT NOT NULL DEFAULT 'SCHEDULED'
                                    CHECK (status IN ('UNSCHEDULED','SCHEDULED','DONE','CANCELLED')),
              hardness              TEXT NOT NULL DEFAULT 'STRICT'
                                    CHECK (hardness IN ('STRICT','SOFT')),
              flexibility           TEXT NOT NULL DEFAULT 'FIXED'
                                    CHECK (flexibility IN ('FIXED','MOVABLE')),
              priority              INTEGER NOT NULL DEFAULT 3,
              duration_min          INTEGER NOT NULL,
              start_utc             TEXT,
              end_utc               TEXT,
              is_all_day            INTEGER NOT NULL DEFAULT 0,
              date_local            TEXT,
              rrule                 TEXT,
              dtstart_local         TEXT,
              tz                    TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
              exdates               TEXT,
              travel_before_min     INTEGER NOT NULL DEFAULT 0,
              travel_after_min      INTEGER NOT NULL DEFAULT 0,
              reminder_offsets_json TEXT,
              earliest_utc          TEXT,
              deadline_utc          TEXT,
              action_command        TEXT,
              tainted_at_schedule   INTEGER NOT NULL DEFAULT 1,
              action_task_id        TEXT,
{frozen_col_ddl}              version               INTEGER NOT NULL DEFAULT 1,
              created_at            TEXT NOT NULL,
              updated_at            TEXT NOT NULL
            )
            """
        )
        select_extra = (
            f"action_command, tainted_at_schedule, action_task_id{frozen_col}"
            if include_frozen_intent
            else "NULL, 1, NULL"
        )
        conn.execute(
            f"""
            INSERT INTO items_new (
              id, kind, title, context_tag, status, hardness, flexibility,
              priority, duration_min, start_utc, end_utc, is_all_day, date_local,
              rrule, dtstart_local, tz, exdates, travel_before_min, travel_after_min,
              reminder_offsets_json, earliest_utc, deadline_utc,
              action_command, tainted_at_schedule, action_task_id{frozen_col},
              version, created_at, updated_at
            ) SELECT
              id, kind, title, context_tag, status, hardness, flexibility,
              priority, duration_min, start_utc, end_utc, is_all_day, date_local,
              rrule, dtstart_local, tz, exdates, travel_before_min, travel_after_min,
              reminder_offsets_json, earliest_utc, deadline_utc,
              {select_extra},
              version, created_at, updated_at
            FROM items
            """
        )
        conn.execute("DROP TABLE items")
        conn.execute("ALTER TABLE items_new RENAME TO items")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_status_start ON items(status, start_utc)")
        fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise sqlite3.IntegrityError(f"PRAGMA foreign_key_check failed: {[tuple(r) for r in fk_errors]}")
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(?, ?)",
            (version, now_s),
        )
        conn.execute(f"PRAGMA user_version = {version}")

    @classmethod
    def _migrate_v2_to_v3_in_tx(cls, conn: sqlite3.Connection, now_s: str) -> None:
        cls._rebuild_items_table_in_tx(conn, version=3, now_s=now_s, include_frozen_intent=False)

    @classmethod
    def _migrate_v4_to_v5_in_tx(cls, conn: sqlite3.Connection, now_s: str) -> None:
        cls._rebuild_items_table_in_tx(conn, version=5, now_s=now_s, include_frozen_intent=True)

    def _seed_defaults_in_tx(self, conn: sqlite3.Connection) -> None:
        if not self.seed_defaults:
            return
        conn.executemany(
            "INSERT OR IGNORE INTO policy_rules(task_context, blocker_kind, blocker_context, severity) "
            "VALUES (?, ?, ?, ?)",
            DEFAULT_POLICY_ROWS,
        )
        existing_routines = conn.execute("SELECT COUNT(*) FROM routines").fetchone()[0]
        if existing_routines == 0:
            conn.executemany(
                "INSERT INTO routines(title, context_tag, rrule, dtstart_local, duration_min, tz, active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                DEFAULT_ROUTINE_ROWS,
            )

    # ------------------------- Row mappers ------------------------- #

    @staticmethod
    def row_to_routine(row: sqlite3.Row) -> Routine:
        return Routine(
            id=int(row["id"]),
            title=row["title"],
            context_tag=row["context_tag"],
            rrule=row["rrule"],
            dtstart_local=row["dtstart_local"],
            duration_min=int(row["duration_min"]),
            tz=row["tz"],
            active=bool(row["active"]),
        )

    @staticmethod
    def row_to_day_override(row: sqlite3.Row) -> DayOverride:
        return DayOverride(
            id=int(row["id"]),
            date_from=row["date_from"],
            date_to=row["date_to"],
            context_tag=row["context_tag"],
            mode=row["mode"],
            replace_with_context=row["replace_with_context"],
            note=row["note"],
        )

    @staticmethod
    def row_to_item(row: sqlite3.Row) -> Item:
        keys = row.keys()
        exdates_raw = row["exdates"]
        offsets_raw = row["reminder_offsets_json"]
        raw_taint = row["tainted_at_schedule"] if "tainted_at_schedule" in keys else None
        action_tid = row["action_task_id"] if "action_task_id" in keys else None
        frozen_raw = row["frozen_intent_json"] if "frozen_intent_json" in keys else None
        frozen_val = json.loads(frozen_raw) if frozen_raw else None
        return Item(
            id=int(row["id"]),
            kind=row["kind"],
            title=row["title"],
            context_tag=row["context_tag"],
            status=row["status"],
            hardness=row["hardness"],
            flexibility=row["flexibility"],
            priority=int(row["priority"]),
            duration_min=int(row["duration_min"]),
            start_utc=row["start_utc"],
            end_utc=row["end_utc"],
            is_all_day=bool(row["is_all_day"]),
            date_local=row["date_local"],
            rrule=row["rrule"],
            dtstart_local=row["dtstart_local"],
            tz=row["tz"],
            exdates=json.loads(exdates_raw) if exdates_raw else [],
            travel_before_min=int(row["travel_before_min"] or 0),
            travel_after_min=int(row["travel_after_min"] or 0),
            reminder_offsets=json.loads(offsets_raw) if offsets_raw is not None else None,
            earliest_utc=row["earliest_utc"],
            deadline_utc=row["deadline_utc"],
            action_command=row["action_command"] if "action_command" in keys else None,
            tainted_at_schedule=True if raw_taint is None else bool(raw_taint),
            action_task_id=action_tid,
            frozen_intent=frozen_val,
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def item_to_dict(item: Item) -> Dict[str, Any]:
        return {
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "context_tag": item.context_tag,
            "status": item.status,
            "hardness": item.hardness,
            "flexibility": item.flexibility,
            "priority": item.priority,
            "duration_min": item.duration_min,
            "start_utc": item.start_utc,
            "end_utc": item.end_utc,
            "is_all_day": item.is_all_day,
            "date_local": item.date_local,
            "rrule": item.rrule,
            "dtstart_local": item.dtstart_local,
            "tz": item.tz,
            "exdates": list(item.exdates),
            "travel_before_min": item.travel_before_min,
            "travel_after_min": item.travel_after_min,
            "reminder_offsets": (
                list(item.reminder_offsets) if item.reminder_offsets is not None else None
            ),
            "earliest_utc": item.earliest_utc,
            "deadline_utc": item.deadline_utc,
            "action_command": item.action_command,
            "tainted_at_schedule": item.tainted_at_schedule,
            "action_task_id": item.action_task_id,
            "frozen_intent": dict(item.frozen_intent) if item.frozen_intent is not None else None,
            "version": item.version,
            "created_at": item.created_at,
            "updated_at": item.updated_at,
        }

    @staticmethod
    def row_to_item_override(row: sqlite3.Row) -> ItemOverride:
        return ItemOverride(
            item_id=int(row["item_id"]),
            recurrence_id=row["recurrence_id"],
            cancelled=bool(row["cancelled"]),
            new_start_utc=row["new_start_utc"],
            new_end_utc=row["new_end_utc"],
        )

    @staticmethod
    def row_to_policy_rule(row: sqlite3.Row) -> PolicyRule:
        return PolicyRule(
            task_context=row["task_context"],
            blocker_kind=row["blocker_kind"],
            blocker_context=row["blocker_context"],
            severity=row["severity"],
        )

    @staticmethod
    def row_to_reminder(row: sqlite3.Row) -> Reminder:
        keys = row.keys()
        return Reminder(
            id=int(row["id"]),
            item_id=int(row["item_id"]),
            occurrence_start_utc=row["occurrence_start_utc"],
            offset_min=int(row["offset_min"]),
            next_fire_utc=row["next_fire_utc"],
            snoozed_until_utc=row["snoozed_until_utc"],
            snooze_count=int(row["snooze_count"]),
            status=row["status"],
            fire_at_utc=row["fire_at_utc"],
            next_attempt_utc=row["next_attempt_utc"] if "next_attempt_utc" in keys else None,
            missed_reason=row["missed_reason"] if "missed_reason" in keys else None,
        )

    @staticmethod
    def row_to_audit(row: sqlite3.Row) -> AuditLogEntry:
        return AuditLogEntry(
            id=int(row["id"]),
            ts_utc=row["ts_utc"],
            actor=row["actor"],
            action=row["action"],
            item_id=int(row["item_id"]) if row["item_id"] is not None else None,
            before_json=row["before_json"],
            after_json=row["after_json"],
            reason=row["reason"],
            undone=bool(row["undone"]),
        )

    # ------------------------- Legacy JSON import ------------------------- #

    def migrate_legacy_json(
        self,
        tasks_path: Optional[str | Path] = None,
        reminders_path: Optional[str | Path] = None,
        tz_name: str = DEFAULT_TZ,
    ) -> Dict[str, int]:
        """One-time idempotent import from legacy tasks.json and reminders.json (kind='remind')."""
        imported = {"tasks": 0, "reminders": 0}
        tz = ZoneInfo(tz_name)
        now_str = _now_utc_str()

        with self.write() as conn:
            if tasks_path and os.path.exists(tasks_path):
                key = str(Path(tasks_path).resolve())
                seen = conn.execute(
                    "SELECT 1 FROM legacy_imports WHERE source_path = ?", (key,)
                ).fetchone()
                if not seen:
                    try:
                        data = json.loads(Path(tasks_path).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        data = []
                    count = 0
                    for entry in data if isinstance(data, list) else []:
                        title = str(entry.get("text") or "").strip()
                        if not title:
                            continue
                        status = "DONE" if entry.get("done") else "UNSCHEDULED"
                        created_raw = entry.get("created_at") or now_str
                        try:
                            created_dt = datetime.fromisoformat(str(created_raw))
                            created_str = format_utc(created_dt, default_tz=tz_name)
                        except (TypeError, ValueError):
                            created_str = now_str
                        conn.execute(
                            """
                            INSERT INTO items (
                              kind, title, context_tag, status, hardness, flexibility,
                              priority, duration_min, tz, created_at, updated_at
                            ) VALUES ('TASK', ?, 'personal', ?, 'SOFT', 'MOVABLE', 3, 30, ?, ?, ?)
                            """,
                            (title, status, tz_name, created_str, now_str),
                        )
                        count += 1
                    conn.execute(
                        "INSERT INTO legacy_imports(source_path, imported_at, rows_imported) VALUES(?, ?, ?)",
                        (key, now_str, count),
                    )
                    imported["tasks"] = count

            if reminders_path and os.path.exists(reminders_path):
                key = str(Path(reminders_path).resolve())
                seen = conn.execute(
                    "SELECT 1 FROM legacy_imports WHERE source_path = ?", (key,)
                ).fetchone()
                if not seen:
                    try:
                        data = json.loads(Path(reminders_path).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        data = []
                    count = 0
                    for entry in data if isinstance(data, list) else []:
                        entry_kind = entry.get("kind", "remind")
                        title = str(entry.get("message") or "").strip()
                        raw_due = entry.get("due_at") or entry.get("fire_at")
                        if not title or not raw_due:
                            continue
                        try:
                            due_dt = datetime.fromisoformat(str(raw_due))
                            if due_dt.tzinfo is None:
                                due_dt = due_dt.replace(tzinfo=tz)
                            start_utc = format_utc(due_dt, default_tz=tz_name)
                            end_utc = format_utc(due_dt + timedelta(minutes=15), default_tz=tz_name)
                        except (TypeError, ValueError):
                            continue
                        if entry_kind == "do":
                            taint_raw = entry.get("tainted_at_schedule")
                            tainted_int = 1 if taint_raw is None else int(bool(taint_raw))
                            action_tid = str(entry.get("task_id") or entry.get("id") or "").strip() or None
                            conn.execute(
                                """
                                INSERT INTO items (
                                  kind, title, context_tag, status, hardness, flexibility,
                                  priority, duration_min, start_utc, end_utc, tz,
                                  action_command, tainted_at_schedule, action_task_id,
                                  created_at, updated_at
                                ) VALUES (
                                  'ACTION', ?, 'personal', 'SCHEDULED', 'SOFT', 'FIXED',
                                  2, 5, ?, ?, ?, ?, ?, ?, ?, ?
                                )
                                """,
                                (title, start_utc, end_utc, tz_name, title, tainted_int, action_tid, now_str, now_str),
                            )
                            count += 1
                            continue
                        if entry_kind != "remind":
                            continue
                        cur = conn.execute(
                            """
                            INSERT INTO items (
                              kind, title, context_tag, status, hardness, flexibility,
                              priority, duration_min, start_utc, end_utc, tz,
                              reminder_offsets_json, created_at, updated_at
                            ) VALUES (
                              'TASK', ?, 'personal', 'SCHEDULED', 'SOFT', 'MOVABLE',
                              3, 15, ?, ?, ?, '[0]', ?, ?
                            )
                            """,
                            (title, start_utc, end_utc, tz_name, now_str, now_str),
                        )
                        item_id = int(cur.lastrowid)
                        fire_raw = entry.get("fire_at") or raw_due
                        try:
                            fire_dt = datetime.fromisoformat(str(fire_raw))
                            if fire_dt.tzinfo is None:
                                fire_dt = fire_dt.replace(tzinfo=tz)
                            fire_utc = format_utc(fire_dt, default_tz=tz_name)
                        except (TypeError, ValueError):
                            fire_utc = start_utc
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO reminders (
                              item_id, occurrence_start_utc, offset_min, next_fire_utc, status
                            ) VALUES (?, ?, 0, ?, 'PENDING')
                            """,
                            (item_id, start_utc, fire_utc),
                        )
                        count += 1
                    conn.execute(
                        "INSERT INTO legacy_imports(source_path, imported_at, rows_imported) VALUES(?, ?, ?)",
                        (key, now_str, count),
                    )
                    imported["reminders"] = count

        return imported
