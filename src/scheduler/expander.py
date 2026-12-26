"""Deterministic RRULE expansion for Items and Routines with overrides."""

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, TypeVar, Union
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

from scheduler.models import (
    DEFAULT_TZ,
    DayOverride,
    Item,
    ItemOccurrence,
    ItemOverride,
    Routine,
    RoutineWindow,
    ensure_aware_utc,
    format_utc,
    parse_utc,
)
from scheduler.store import SchedulerStore

_T = TypeVar("_T")


def _query_rows(
    conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any] = (),
) -> List[sqlite3.Row]:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    cur.execute(sql, params)
    return cur.fetchall()


def _with_conn(
    conn_or_store: Union[sqlite3.Connection, SchedulerStore],
    fn: Callable[[sqlite3.Connection], _T],
) -> _T:
    if isinstance(conn_or_store, sqlite3.Connection):
        return fn(conn_or_store)
    with conn_or_store.read() as conn:
        return fn(conn)


def _parse_local_dt(raw: str, tz: ZoneInfo, *, all_day: bool = False) -> datetime:
    s = str(raw).strip()
    if len(s) == 10:
        d = date.fromisoformat(s)
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    if all_day:
        dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return dt


def _parse_local_date(raw: str, tz: ZoneInfo) -> date:
    s = str(raw).strip()
    if len(s) == 10:
        return date.fromisoformat(s)
    return _parse_local_dt(s, tz).date()


def _parse_rid_matchers(
    values: Sequence[str],
    tz: ZoneInfo,
) -> Tuple[Set[str], Set[date], Set[datetime]]:
    raw_strs: Set[str] = set()
    dates: Set[date] = set()
    dts_utc: Set[datetime] = set()
    for val in values:
        if not val:
            continue
        s = str(val).strip()
        raw_strs.add(s)
        if len(s) == 10:
            try:
                dates.add(date.fromisoformat(s))
                continue
            except ValueError:
                pass
        try:
            dt = _parse_local_dt(s, tz)
            dts_utc.add(dt.astimezone(timezone.utc).replace(microsecond=0))
        except ValueError:
            pass
    return raw_strs, dates, dts_utc


def _canonical_rid_key(rid: str, tz: ZoneInfo) -> str:
    s = str(rid).strip()
    if len(s) == 10:
        try:
            return f"date:{date.fromisoformat(s).isoformat()}"
        except ValueError:
            return f"raw:{s}"
    try:
        dt = _parse_local_dt(s, tz)
        return f"utc:{format_utc(dt.astimezone(timezone.utc).replace(microsecond=0))}"
    except ValueError:
        return f"raw:{s}"


def _expand_rrule_between(
    rrule_text: str,
    dtstart_local: datetime,
    q_start_utc: datetime,
    q_end_utc: datetime,
    tz: ZoneInfo,
) -> List[datetime]:
    q_start_local = q_start_utc.astimezone(tz)
    q_end_local = q_end_utc.astimezone(tz)
    try:
        rule = rrulestr(rrule_text, dtstart=dtstart_local)
        occs = rule.between(q_start_local, q_end_local, inc=True)
        result: List[datetime] = []
        for occ in occs:
            if occ.tzinfo is None:
                result.append(occ.replace(tzinfo=tz))
            else:
                result.append(occ.astimezone(tz))
        return result
    except ValueError:
        # Handle RRULEs with naive UNTIL values alongside aware local dtstart
        dtstart_naive = dtstart_local.replace(tzinfo=None)
        rule = rrulestr(rrule_text, dtstart=dtstart_naive)
        occs = rule.between(
            q_start_local.replace(tzinfo=None),
            q_end_local.replace(tzinfo=None),
            inc=True,
        )
        return [occ.replace(tzinfo=tz) for occ in occs]


def _row_to_item(row: sqlite3.Row) -> Item:
    return SchedulerStore.row_to_item(row)


def _expand_items_conn(
    conn: sqlite3.Connection,
    window_start: datetime,
    window_end: datetime,
    *,
    include_statuses: Sequence[str] = ("SCHEDULED",),
) -> List[ItemOccurrence]:
    w_start = ensure_aware_utc(window_start)
    w_end = ensure_aware_utc(window_end)
    if w_end <= w_start or not include_statuses:
        return []

    statuses = tuple(include_statuses)
    placeholders = ",".join("?" for _ in statuses)

    # Step 1: Compute padded query window Q = [w_start - max_duration - max_travel, w_end + max_travel]
    agg_row = _query_rows(
        conn,
        f"""
        SELECT
            COALESCE(MAX(duration_min), 0) AS max_dur,
            COALESCE(MAX(travel_before_min), 0) AS max_tb,
            COALESCE(MAX(travel_after_min), 0) AS max_ta,
            COALESCE(MAX(CASE WHEN is_all_day = 1 THEN 1440 ELSE 0 END), 0) AS max_allday,
            COALESCE(MAX(
                CASE WHEN start_utc IS NOT NULL AND end_utc IS NOT NULL
                     THEN CAST((julianday(end_utc) - julianday(start_utc)) * 1440 AS INTEGER)
                     ELSE 0 END
            ), 0) AS max_span
        FROM items
        WHERE status IN ({placeholders})
        """,
        statuses,
    )[0]

    max_dur_min = max(1440, int(agg_row["max_dur"] or 0), int(agg_row["max_allday"] or 0), int(agg_row["max_span"] or 0))
    max_travel_min = max(1440, int(agg_row["max_tb"] or 0), int(agg_row["max_ta"] or 0))
    max_dur_td = timedelta(minutes=max_dur_min)
    max_travel_td = timedelta(minutes=max_travel_min)

    q_start = w_start - max_dur_td - max_travel_td
    q_end = w_end + max_travel_td

    item_rows = _query_rows(
        conn,
        f"SELECT * FROM items WHERE status IN ({placeholders})",
        statuses,
    )
    items = [_row_to_item(r) for r in item_rows]
    if not items:
        return []

    item_ids = [it.id for it in items if it.id is not None]
    overrides_by_item: Dict[int, List[ItemOverride]] = {}
    if item_ids:
        id_placeholders = ",".join("?" for _ in item_ids)
        ov_rows = _query_rows(
            conn,
            f"SELECT * FROM item_overrides WHERE item_id IN ({id_placeholders})",
            item_ids,
        )
        for ov_row in ov_rows:
            ov = SchedulerStore.row_to_item_override(ov_row)
            overrides_by_item.setdefault(ov.item_id, []).append(ov)

    # Candidates: (Item, recurrence_id, raw_start_utc, raw_end_utc)
    candidates: List[Tuple[Item, Optional[str], datetime, datetime]] = []
    seen_recurrences: Set[Tuple[int, str]] = set()

    # Steps 2 & 3: Expand recurring items and single items; apply exdates and item_overrides
    for item in items:
        if item.id is None or item.kind in ("ACTION", "GOAL"):
            continue
        tz_name = item.tz or DEFAULT_TZ
        tz = ZoneInfo(tz_name)

        if item.rrule:
            if item.dtstart_local:
                dtstart_local = _parse_local_dt(item.dtstart_local, tz, all_day=item.is_all_day)
            elif item.date_local:
                dtstart_local = _parse_local_dt(item.date_local, tz, all_day=True)
            elif item.start_utc:
                dtstart_local = parse_utc(item.start_utc, default_tz=tz_name).astimezone(tz)
                if item.is_all_day:
                    dtstart_local = dtstart_local.replace(hour=0, minute=0, second=0, microsecond=0)
            else:
                continue

            ex_raw, ex_dates, ex_dts_utc = _parse_rid_matchers(item.exdates or [], tz)
            item_ovs = overrides_by_item.get(item.id, [])
            ov_raw, ov_dates, ov_dts_utc = _parse_rid_matchers(
                [ov.recurrence_id for ov in item_ovs],
                tz,
            )

            occs = _expand_rrule_between(item.rrule, dtstart_local, q_start, q_end, tz)
            for occ_local in occs:
                if item.is_all_day:
                    occ_start_local = datetime(
                        occ_local.year, occ_local.month, occ_local.day, 0, 0, 0, tzinfo=tz
                    )
                    raw_start_utc = occ_start_local.astimezone(timezone.utc)
                    raw_end_utc = (occ_start_local + timedelta(days=1)).astimezone(timezone.utc)
                    rid = occ_start_local.date().isoformat()
                else:
                    raw_start_utc = occ_local.astimezone(timezone.utc)
                    raw_end_utc = raw_start_utc + timedelta(minutes=max(0, item.duration_min))
                    rid = (
                        occ_local.strftime("%Y-%m-%dT%H:%M:%S")
                        if occ_local.second
                        else occ_local.strftime("%Y-%m-%dT%H:%M")
                    )

                occ_date = occ_local.date()
                occ_key_dt = raw_start_utc.replace(microsecond=0)

                # Step 3: Exclude exdates and overridden (cancelled or moved) occurrences
                if (
                    rid in ex_raw
                    or occ_date in ex_dates
                    or occ_key_dt in ex_dts_utc
                ):
                    continue
                if (
                    rid in ov_raw
                    or occ_date in ov_dates
                    or occ_key_dt in ov_dts_utc
                ):
                    continue

                canon = (
                    (item.id, f"date:{occ_date.isoformat()}")
                    if item.is_all_day
                    else (item.id, f"utc:{format_utc(occ_key_dt)}")
                )
                if canon in seen_recurrences:
                    continue
                seen_recurrences.add(canon)
                candidates.append((item, rid, raw_start_utc, raw_end_utc))
        else:
            if item.is_all_day:
                if item.date_local:
                    d = _parse_local_date(item.date_local, tz)
                elif item.dtstart_local:
                    d = _parse_local_date(item.dtstart_local, tz)
                elif item.start_utc:
                    d = parse_utc(item.start_utc, default_tz=tz_name).astimezone(tz).date()
                else:
                    continue
                s_local = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
                e_local = s_local + timedelta(days=1)
                raw_start_utc = s_local.astimezone(timezone.utc)
                raw_end_utc = e_local.astimezone(timezone.utc)
            else:
                if not item.start_utc:
                    continue
                raw_start_utc = parse_utc(item.start_utc, default_tz=tz_name)
                if item.end_utc:
                    raw_end_utc = parse_utc(item.end_utc, default_tz=tz_name)
                else:
                    raw_end_utc = raw_start_utc + timedelta(minutes=max(0, item.duration_min))

            candidates.append((item, None, raw_start_utc, raw_end_utc))

    # Step 4: Independent query on item_overrides for cancelled = 0 overlapping Q
    sql_q_start = format_utc(q_start - max_travel_td - timedelta(days=1))
    sql_q_end = format_utc(q_end + max_travel_td + timedelta(days=1))
    moved_rows = _query_rows(
        conn,
        f"""
        SELECT o.recurrence_id AS ov_recurrence_id,
               o.new_start_utc AS ov_new_start_utc,
               o.new_end_utc AS ov_new_end_utc,
               i.*
        FROM item_overrides o
        JOIN items i ON i.id = o.item_id
        WHERE o.cancelled = 0
          AND i.status IN ({placeholders})
          AND o.new_start_utc IS NOT NULL
          AND o.new_start_utc < ?
          AND (o.new_end_utc IS NULL OR o.new_end_utc > ?)
        """,
        (*statuses, sql_q_end, sql_q_start),
    )

    for row in moved_rows:
        item = _row_to_item(row)
        if item.id is None:
            continue
        tz_name = item.tz or DEFAULT_TZ
        tz = ZoneInfo(tz_name)
        rid = row["ov_recurrence_id"]
        raw_start_utc = parse_utc(row["ov_new_start_utc"], default_tz=tz_name)
        if row["ov_new_end_utc"]:
            raw_end_utc = parse_utc(row["ov_new_end_utc"], default_tz=tz_name)
        else:
            dur = 1440 if item.is_all_day else max(0, item.duration_min)
            raw_end_utc = raw_start_utc + timedelta(minutes=dur)

        trv_s = raw_start_utc - timedelta(minutes=max(0, item.travel_before_min))
        trv_e = raw_end_utc + timedelta(minutes=max(0, item.travel_after_min))
        if trv_e <= q_start or trv_s >= q_end:
            continue

        canon = (item.id, _canonical_rid_key(rid, tz))
        if canon in seen_recurrences:
            continue
        seen_recurrences.add(canon)
        candidates.append((item, rid, raw_start_utc, raw_end_utc))

    # Step 5 & Step 7: Apply travel padding, then clip start_utc/end_utc to [w_start, w_end)
    occurrences: List[ItemOccurrence] = []
    for item, rid, raw_start_utc, raw_end_utc in candidates:
        if item.id is None:
            continue
        start_with_travel = raw_start_utc - timedelta(minutes=max(0, item.travel_before_min))
        end_with_travel = raw_end_utc + timedelta(minutes=max(0, item.travel_after_min))
        if end_with_travel <= start_with_travel:
            continue

        clipped_start = max(start_with_travel, w_start)
        clipped_end = min(end_with_travel, w_end)
        if clipped_end <= clipped_start:
            continue

        occurrences.append(
            ItemOccurrence(
                item_id=item.id,
                title=item.title,
                kind=item.kind,
                context_tag=item.context_tag,
                hardness=item.hardness,
                flexibility=item.flexibility,
                priority=item.priority,
                recurrence_id=rid,
                raw_start_utc=raw_start_utc,
                raw_end_utc=raw_end_utc,
                start_utc=clipped_start,
                end_utc=clipped_end,
                is_all_day=item.is_all_day,
            )
        )

    occurrences.sort(
        key=lambda occ: (occ.start_utc, occ.end_utc, occ.item_id, occ.recurrence_id or "")
    )
    return occurrences


def _expand_routines_conn(
    conn: sqlite3.Connection,
    window_start: datetime,
    window_end: datetime,
) -> List[RoutineWindow]:
    w_start = ensure_aware_utc(window_start)
    w_end = ensure_aware_utc(window_end)
    if w_end <= w_start:
        return []

    routine_rows = _query_rows(conn, "SELECT * FROM routines WHERE active = 1")
    routines = [SchedulerStore.row_to_routine(r) for r in routine_rows]
    if not routines:
        return []

    max_dur_min = max(1440, max(r.duration_min for r in routines))
    q_start = w_start - timedelta(minutes=max_dur_min)
    q_end = w_end + timedelta(days=1)

    q_date_min = (q_start - timedelta(days=1)).date().isoformat()
    q_date_max = (q_end + timedelta(days=1)).date().isoformat()
    override_rows = _query_rows(
        conn,
        """
        SELECT * FROM day_overrides
        WHERE date_to >= ? AND date_from <= ?
        ORDER BY id ASC
        """,
        (q_date_min, q_date_max),
    )
    day_overrides = [SchedulerStore.row_to_day_override(r) for r in override_rows]

    windows: List[RoutineWindow] = []
    for routine in routines:
        if routine.id is None or routine.duration_min <= 0:
            continue
        tz_name = routine.tz or DEFAULT_TZ
        tz = ZoneInfo(tz_name)
        dtstart_local = _parse_local_dt(routine.dtstart_local, tz)
        occs = _expand_rrule_between(routine.rrule, dtstart_local, q_start, q_end, tz)

        # Precompute override UTC intervals in this routine's timezone
        ov_intervals: List[Tuple[datetime, datetime, DayOverride]] = []
        for ov in day_overrides:
            try:
                d_from = date.fromisoformat(ov.date_from)
                d_to = date.fromisoformat(ov.date_to)
            except ValueError:
                continue
            if d_to < d_from:
                continue
            ov_start_utc = datetime(d_from.year, d_from.month, d_from.day, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
            ov_end_utc = (
                datetime(d_to.year, d_to.month, d_to.day, 0, 0, 0, tzinfo=tz) + timedelta(days=1)
            ).astimezone(timezone.utc)
            if ov_end_utc <= w_start or ov_start_utc >= w_end:
                continue
            ov_intervals.append((ov_start_utc, ov_end_utc, ov))

        for occ_local in occs:
            occ_start_utc = occ_local.astimezone(timezone.utc)
            occ_end_utc = occ_start_utc + timedelta(minutes=routine.duration_min)
            if occ_end_utc <= w_start or occ_start_utc >= w_end:
                continue

            pieces: List[Tuple[datetime, datetime, str]] = [
                (occ_start_utc, occ_end_utc, routine.context_tag)
            ]

            # Step 6: Apply DayOverrides
            for ov_start_utc, ov_end_utc, ov in ov_intervals:
                next_pieces: List[Tuple[datetime, datetime, str]] = []
                for ps, pe, ptag in pieces:
                    if ptag != ov.context_tag or pe <= ov_start_utc or ps >= ov_end_utc:
                        next_pieces.append((ps, pe, ptag))
                        continue
                    if ps < ov_start_utc:
                        next_pieces.append((ps, ov_start_utc, ptag))
                    mid_s = max(ps, ov_start_utc)
                    mid_e = min(pe, ov_end_utc)
                    if ov.mode == "replace" and ov.replace_with_context:
                        next_pieces.append((mid_s, mid_e, ov.replace_with_context))
                    # mode == 'disable' or replace_with_context is None -> dropped
                    if pe > ov_end_utc:
                        next_pieces.append((ov_end_utc, pe, ptag))
                pieces = next_pieces
                if not pieces:
                    break

            # Step 7: Clip to [w_start, w_end)
            for ps, pe, ptag in pieces:
                cs = max(ps, w_start)
                ce = min(pe, w_end)
                if cs < ce:
                    windows.append(
                        RoutineWindow(
                            routine_id=routine.id,
                            title=routine.title,
                            context_tag=ptag,
                            start_utc=cs,
                            end_utc=ce,
                        )
                    )

    windows.sort(key=lambda rw: (rw.start_utc, rw.end_utc, rw.routine_id, rw.context_tag))
    return windows


def expand_items(
    conn_or_store: Union[sqlite3.Connection, SchedulerStore],
    window_start: datetime,
    window_end: datetime,
    *,
    include_statuses: Sequence[str] = ("SCHEDULED",),
) -> List[ItemOccurrence]:
    """Expand scheduled items (single, all-day, recurring, overridden) in `[window_start, window_end)`."""
    return _with_conn(
        conn_or_store,
        lambda conn: _expand_items_conn(
            conn,
            window_start,
            window_end,
            include_statuses=include_statuses,
        ),
    )


def expand_routines(
    conn_or_store: Union[sqlite3.Connection, SchedulerStore],
    window_start: datetime,
    window_end: datetime,
) -> List[RoutineWindow]:
    """Expand active routines with DayOverrides applied in `[window_start, window_end)`."""
    return _with_conn(
        conn_or_store,
        lambda conn: _expand_routines_conn(conn, window_start, window_end),
    )


def expand_window(
    conn_or_store: Union[sqlite3.Connection, SchedulerStore],
    window_start: datetime,
    window_end: datetime,
    *,
    include_statuses: Sequence[str] = ("SCHEDULED",),
) -> Tuple[List[ItemOccurrence], List[RoutineWindow]]:
    """Expand both items and routines in a single consistent read snapshot."""
    return _with_conn(
        conn_or_store,
        lambda conn: (
            _expand_items_conn(
                conn,
                window_start,
                window_end,
                include_statuses=include_statuses,
            ),
            _expand_routines_conn(conn, window_start, window_end),
        ),
    )
