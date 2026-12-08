from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from math import gcd
import os
import threading
from pathlib import Path
import random
import re
import time
from typing import Any, Dict, List, Set, Tuple

from ortools.sat.python import cp_model

from .models import Block, BlockOccurrence, BlockSubjectEntry, ScheduleRequest, ScheduleResponse, ScheduledItem, Subject, Teacher, Timeslot


MAX_WEEKLY_WORK_MINUTES_100_PERCENT = 29 * 60

# Honour an explicit override so low-CPU deployments (e.g. Render free tier)
# can set CP_SAT_WORKERS=1 to avoid over-subscribing the allocated CPU.
# Default: use all available cores (local dev behaviour unchanged).
def _cp_sat_workers() -> int:
    env = os.environ.get("CP_SAT_WORKERS")
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    return max(1, min(8, os.cpu_count() or 1))

PREFERRED_AVOID_WEIGHT = 20
DAY_IMBALANCE_WEIGHT = 1
BOUNDARY_SLOT_WEIGHT = 1
BOUNDARY_REPEAT_EXCESS_WEIGHT = 2
TEACHER_PRESENCE_EXCESS_WEIGHT = 5
TEACHER_WORKLOAD_EXCESS_WEIGHT = 10
FELLESFAG_SAME_DAY_PENALTY_WEIGHT = 3
NORSK_VG3_NO_DOUBLE90_PENALTY_WEIGHT = 12
SOLVER_LOG_PATH = Path(__file__).resolve().parents[1] / "solver_last_run.log"
DAY_ORDER_INDEX = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def _solver_log(message: str, reset: bool = False) -> None:
    mode = "w" if reset else "a"
    try:
        with SOLVER_LOG_PATH.open(mode, encoding="utf-8") as f:
            f.write(message + "\n")
    except Exception:
        # Logging should never break scheduling.
        pass


def _normalize_workload_percent(value: int | None) -> int:
    if value is None:
        return 100
    return max(1, min(100, int(value)))


def _to_minutes(value: str | None) -> int | None:
    if not value or ":" not in value:
        return None
    parts = value.split(":")
    if len(parts) != 2:
        return None
    try:
        h = int(parts[0])
        m = int(parts[1])
    except ValueError:
        return None
    if h < 0 or h > 23 or m < 0 or m > 59:
        return None
    return h * 60 + m


def _minutes_to_hhmm(value: int) -> str:
    h = max(0, value // 60)
    m = max(0, value % 60)
    return f"{h:02d}:{m:02d}"


def _timeslot_45m_units(timeslot: Timeslot) -> int:
    # Convert slot duration to 45-minute units.
    # Example: 90 minutes -> 2 units, 45 minutes -> 1 unit.
    start = _to_minutes(timeslot.start_time)
    end = _to_minutes(timeslot.end_time)
    if start is not None and end is not None and end > start:
        duration = end - start
        units = int(round(duration / 45.0))
        return max(1, units)
    return 1


def _class_year_gap_weight(class_id: str) -> int:
    """Return a gap-penalty weight based on the school year inferred from the class ID.
    Younger students (year 1) get a higher weight since gaps are more disruptive for them.
    """
    m = re.match(r"^(\d)", class_id.strip())
    if m:
        year = int(m.group(1))
        return max(1, 4 - year)  # year 1 -> 3, year 2 -> 2, year 3 -> 1
    return 1


def _compute_teacher_overload_cautions(
    schedule: List[ScheduledItem],
    teachers_by_id: Dict[str, Any],
) -> List[str]:
    """Return caution strings for teachers with 4 or more sessions on any single day."""
    day_counts: Dict[Tuple[str, str, str], int] = defaultdict(int)
    for item in schedule:
        week_key = item.week_type or "base"
        all_tids = list(dict.fromkeys(
            ([item.teacher_id] if item.teacher_id else []) + list(item.teacher_ids or [])
        ))
        for tid in all_tids:
            if tid:
                day_counts[(tid, week_key, item.day)] += 1

    cautions: List[str] = []
    seen: Set[Tuple[str, str]] = set()
    for (tid, week_key, day), count in sorted(day_counts.items()):
        if count >= 4:
            key = (tid, day)
            prev_best = seen  # reuse to track max per (teacher, day)
            teacher = teachers_by_id.get(tid)
            name = teacher.name if teacher else tid
            week_label = f" (week {week_key})" if week_key != "base" else ""
            cautions.append(
                f"Teacher '{name}' has {count} sessions on {day}{week_label}"
            )
    return cautions


def _timeslot_bounds_minutes(timeslot: Timeslot) -> Tuple[int, int]:
    start = _to_minutes(timeslot.start_time)
    end = _to_minutes(timeslot.end_time)
    if start is not None and end is not None and end > start:
        return start, end

    fallback_start = max(0, (timeslot.period - 1) * 45)
    return fallback_start, fallback_start + 45


def _timeslots_overlapping_occurrence(
    occurrence: BlockOccurrence,
    all_timeslots: List[Timeslot],
) -> Set[str]:
    """
    Return timeslot IDs whose day and time window overlaps the given block occurrence.
    Overlap means: the timeslot starts before the occurrence ends AND ends after the occurrence starts.
    """
    occ_start = _to_minutes(occurrence.start_time)
    occ_end = _to_minutes(occurrence.end_time)
    matched: Set[str] = set()
    for ts in all_timeslots:
        if ts.day.lower() != occurrence.day.lower():
            continue
        ts_start = _to_minutes(ts.start_time)
        ts_end = _to_minutes(ts.end_time)
        if ts_start is None or ts_end is None or occ_start is None or occ_end is None:
            # Fall back: if any time is missing, match by day only
            matched.add(ts.id)
            continue
        # Overlap: ts starts before occ ends AND ts ends after occ starts
        if ts_start < occ_end and ts_end > occ_start:
            matched.add(ts.id)
    return matched


def _compute_allowed_timeslots(
    subject: Subject,
    all_timeslot_ids: Set[str],
    block_to_timeslots: Dict[str, Set[str]],
    timeslots_by_id: Dict[str, Timeslot],
) -> Set[str]:
    # Direct timeslot restriction has highest priority.
    if subject.allowed_timeslots:
        allowed = set(subject.allowed_timeslots) & all_timeslot_ids
    elif subject.allowed_block_ids:
        block_slots: Set[str] = set()
        for block_id in subject.allowed_block_ids:
            block_slots |= block_to_timeslots.get(block_id, set())
        allowed = block_slots & all_timeslot_ids
    else:
        allowed = set(all_timeslot_ids)

    filtered: Set[str] = set()
    subject_class_ids = set(subject.class_ids or [])
    for timeslot_id in allowed:
        timeslot = timeslots_by_id.get(timeslot_id)
        if not timeslot:
            continue
        if not getattr(timeslot, "excluded_from_generation", False):
            filtered.add(timeslot_id)
            continue

        allowed_class_ids = set(getattr(timeslot, "generation_allowed_class_ids", []) or [])
        if subject_class_ids and subject_class_ids.issubset(allowed_class_ids):
            filtered.add(timeslot_id)

    return filtered


def _subject_teacher_ids(subject: Subject) -> List[str]:
    # Support both legacy teacher_id and new teacher_ids.
    candidates: List[str] = []
    if getattr(subject, "teacher_id", ""):
        candidates.append(subject.teacher_id)
    candidates.extend(getattr(subject, "teacher_ids", []) or [])
    return list(dict.fromkeys([teacher_id for teacher_id in candidates if teacher_id]))


REPAIR_RELOCATION_DEPTH = 4
REPAIR_BLOCK_LOCK_SWEEPS = 4
REPAIR_FINAL_CLEANUP_RELOCATION_DEPTH = 4
ALT_DETERMINISTIC_SEEDS_PER_BATCH = 5
ALT_DETERMINISTIC_SEED_BATCHES = 4


def _subject_link_group_id(subject: Subject) -> str:
    raw_value = getattr(subject, "link_group_id", "")
    if not isinstance(raw_value, str):
        return ""
    return raw_value.strip()


def _block_entry_teacher_ids(entry: BlockSubjectEntry) -> List[str]:
    candidates: List[str] = []
    if getattr(entry, "teacher_id", ""):
        candidates.append(entry.teacher_id)
    candidates.extend(getattr(entry, "teacher_ids", []) or [])
    return list(dict.fromkeys([teacher_id for teacher_id in candidates if teacher_id]))


def _get_forced_ts_ids(subject: Subject) -> List[str]:
    """Return the consolidated list of forced timeslot IDs for a subject.

    Prefers the new ``force_timeslot_ids`` list; falls back to the legacy
    single-value ``force_timeslot_id`` field so that older data stays compatible.
    """
    multi = [ts_id for ts_id in (getattr(subject, "force_timeslot_ids", None) or []) if (ts_id or "").strip()]
    if multi:
        return multi
    single = (getattr(subject, "force_timeslot_id", "") or "").strip()
    return [single] if single else []


def _compute_allowed_weeks(
    subject: Subject,
    alternating_weeks_enabled: bool,
    blocks_by_id: Dict[str, Block],
    linked_block_ids: Dict[str, Set[str]],
) -> Set[str]:
    if not alternating_weeks_enabled:
        return {"base"}

    # Force-placed subjects: compute union of per-slot week types.
    if getattr(subject, "force_place", False) and _get_forced_ts_ids(subject):
        forced_ts_ids = _get_forced_ts_ids(subject)
        wt_dict = getattr(subject, "force_timeslot_week_types", None) or {}
        global_wt = (getattr(subject, "force_week_type", "both") or "both").strip().lower()
        allowed: Set[str] = set()
        for ts_id in forced_ts_ids:
            slot_wt = (wt_dict.get(ts_id) or global_wt).strip().lower()
            if slot_wt == "a":
                allowed.add("A")
            elif slot_wt == "b":
                allowed.add("B")
            else:
                allowed.update({"A", "B"})
        return allowed if allowed else {"A", "B"}

    relevant_block_ids: Set[str] = set(subject.allowed_block_ids or [])
    relevant_block_ids |= linked_block_ids.get(subject.id, set())

    if not relevant_block_ids:
        return {"A", "B"}

    allowed_weeks: Set[str] = set()
    for block_id in relevant_block_ids:
        block = blocks_by_id.get(block_id)
        if not block:
            continue
        # Use occurrence week_types if available, else fall back to legacy week_pattern
        if block.occurrences:
            for occ in block.occurrences:
                wt = (occ.week_type or "both").lower()
                if wt == "a":
                    allowed_weeks.add("A")
                elif wt == "b":
                    allowed_weeks.add("B")
                else:
                    allowed_weeks.update({"A", "B"})
        else:
            week_pattern = (block.week_pattern or "both").upper()
            if week_pattern == "A":
                allowed_weeks.add("A")
            elif week_pattern == "B":
                allowed_weeks.add("B")
            else:
                allowed_weeks.update({"A", "B"})

    return allowed_weeks or {"A", "B"}


def _minimum_required_units_from_blocks(
    subject: Subject,
    all_timeslot_ids: Set[str],
    all_timeslots: List[Timeslot],
    alternating_weeks_enabled: bool,
    blocks_by_id: Dict[str, Block],
    linked_block_ids: Dict[str, Set[str]],
) -> int:
    relevant_block_ids: Set[str] = set(subject.allowed_block_ids or [])
    relevant_block_ids |= linked_block_ids.get(subject.id, set())
    if not relevant_block_ids:
        return 0

    if not alternating_weeks_enabled:
        forced_base_slots: Set[str] = set()
        for block_id in relevant_block_ids:
            block = blocks_by_id.get(block_id)
            if not block:
                continue
            has_occurrences = bool(block.occurrences)
            for occ in block.occurrences:
                wt = (occ.week_type or "both").upper()
                if wt in {"A", "B"}:
                    # In non-alternating mode, A/B distinctions collapse into base week.
                    forced_base_slots |= (_timeslots_overlapping_occurrence(occ, all_timeslots) & all_timeslot_ids)
                else:
                    forced_base_slots |= (_timeslots_overlapping_occurrence(occ, all_timeslots) & all_timeslot_ids)
            if not has_occurrences:
                for ts_id in block.timeslot_ids:
                    if ts_id in all_timeslot_ids:
                        forced_base_slots.add(ts_id)
        return len(forced_base_slots)

    forced_a_slots: Set[str] = set()
    forced_b_slots: Set[str] = set()
    for block_id in relevant_block_ids:
        block = blocks_by_id.get(block_id)
        if not block:
            continue
        has_occurrences = bool(block.occurrences)

        for occ in block.occurrences:
            matched_slots = _timeslots_overlapping_occurrence(occ, all_timeslots) & all_timeslot_ids
            wt = (occ.week_type or "both").upper()
            if wt == "A":
                forced_a_slots |= matched_slots
            elif wt == "B":
                forced_b_slots |= matched_slots
            else:
                forced_a_slots |= matched_slots
                forced_b_slots |= matched_slots

        if not has_occurrences:
            legacy_weeks = _block_active_weeks(block, True)
            for ts_id in block.timeslot_ids:
                if ts_id not in all_timeslot_ids:
                    continue
                if "A" in legacy_weeks:
                    forced_a_slots.add(ts_id)
                if "B" in legacy_weeks:
                    forced_b_slots.add(ts_id)

    return max(len(forced_a_slots), len(forced_b_slots))


def _assign_rooms_to_schedule(
    schedule_items: List[ScheduledItem],
    data: ScheduleRequest,
    subjects_by_id: Dict[str, Subject],
    class_to_base_room: Dict[str, str],
    blocked_rooms: List[Tuple[str | None, str, Tuple[int, int], str, bool]] | None = None,
) -> List[ScheduledItem]:
    """
    Assign rooms to scheduled items with the following priorities:
    1. Fellesfag subjects with a base room for their class
    2. Other subjects using available rooms
    3. Handle conflicts by ensuring no room double-booking
    Sports-only subjects (listed in any sports_hall.allowed_subject_ids) are
    restricted to sports hall rooms exclusively.
    """
    sports_halls = getattr(data, "sports_halls", []) or []
    # Build a mapping of room-like objects from sports halls so the solver can
    # assign them just like regular rooms.
    sports_hall_ids: Set[str] = {sh.id for sh in sports_halls}
    sports_only_subject_ids: Set[str] = {
        sid for sh in sports_halls for sid in sh.allowed_subject_ids
    }
    # Combine regular rooms and sports halls into a single pool for the solver.
    all_rooms = list(data.rooms) + [
        type("_SHRoom", (), {"id": sh.id, "name": sh.name, "prioritize_for_preferred_subjects": False})()
        for sh in sports_halls
    ]

    if not all_rooms:
        return schedule_items

    rooms_by_id = {r.id: r for r in all_rooms}
    room_id_by_name_normalized = {
        str(getattr(room, "name", "") or "").strip().lower(): room.id
        for room in all_rooms
        if str(getattr(room, "name", "") or "").strip()
    }
    room_ids_ordered = list(rooms_by_id.keys())
    room_order_index = {room_id: idx for idx, room_id in enumerate(room_ids_ordered)}
    def _room_priority_level(room) -> str:
        mode = getattr(room, "room_priority_mode", None)
        if mode in ("strict", "medium", "relaxed"):
            return mode
        # Backward compat: prioritize_for_preferred_subjects=True → strict
        if getattr(room, "prioritize_for_preferred_subjects", False):
            return "strict"
        return "none"

    strict_prioritized_rooms = {
        room.id for room in all_rooms if _room_priority_level(room) == "strict"
    }
    medium_prioritized_rooms = {
        room.id for room in all_rooms if _room_priority_level(room) == "medium"
    }
    # "relaxed" and "none" rooms are treated as fully unrestricted
    prioritized_rooms = strict_prioritized_rooms  # kept for any legacy references
    teachers_by_id = {teacher.id: teacher for teacher in data.teachers}
    result_items: List[ScheduledItem] = []

    items_by_slot: Dict[Tuple[str, str | None], List[ScheduledItem]] = defaultdict(list)
    for item in schedule_items:
        items_by_slot[(item.timeslot_id, item.week_type)].append(item)

    remaining_by_subject_week: Dict[Tuple[str, str], int] = defaultdict(int)
    for item in schedule_items:
        remaining_by_subject_week[(item.subject_id, item.week_type or "base")] += 1

    once_mode_satisfied: Dict[Tuple[str, str, str], bool] = defaultdict(bool)
    once_preferred_grants: Dict[Tuple[str, str, str], int] = defaultdict(int)
    timeslots_by_id_for_rooms = {t.id: t for t in data.timeslots}
    subject_room_usage_any: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    subject_room_usage_by_week: Dict[Tuple[str, str], Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    subject_slot_room_by_week: Dict[Tuple[str, str, str], str] = {}

    def _opposite_week(week_key: str) -> str | None:
        if week_key == "A":
            return "B"
        if week_key == "B":
            return "A"
        return None

    def _pick_with_consistency(
        candidate_room_ids: List[str],
        subject_id: str,
        week_key: str,
        timeslot_id: str | None = None,
    ) -> str | None:
        if not candidate_room_ids:
            return None
        opposite_week = _opposite_week(week_key)
        mirrored_room = (
            subject_slot_room_by_week.get((subject_id, timeslot_id, opposite_week))
            if timeslot_id and opposite_week
            else None
        )

        # Prefer the same room across all sessions first, then within week,
        # and strongly prefer matching the opposite week's room in the same slot.
        def _score(room_id: str) -> Tuple[int, int, int, int]:
            mirror_penalty = 0 if mirrored_room and room_id == mirrored_room else 1
            any_count = subject_room_usage_any[subject_id].get(room_id, 0)
            week_count = subject_room_usage_by_week[(subject_id, week_key)].get(room_id, 0)
            order_idx = room_order_index.get(room_id, len(room_order_index))
            return (mirror_penalty, -any_count, -week_count, order_idx)

        return min(candidate_room_ids, key=_score)

    def _item_teacher_ids(item: ScheduledItem) -> List[str]:
        teacher_ids: List[str] = []
        if item.teacher_id:
            teacher_ids.append(item.teacher_id)
        teacher_ids.extend(item.teacher_ids or [])
        return list(dict.fromkeys([teacher_id for teacher_id in teacher_ids if teacher_id]))

    def _room_policy_for_item(item: ScheduledItem, subject: Subject | None) -> Tuple[List[str], str]:
        def _resolve_preferred_room_tokens(tokens: List[str] | None) -> List[str]:
            resolved: List[str] = []
            for token in (tokens or []):
                raw = str(token or "").strip()
                if not raw:
                    continue
                if raw in rooms_by_id:
                    resolved.append(raw)
                    continue
                mapped_id = room_id_by_name_normalized.get(raw.lower())
                if mapped_id:
                    resolved.append(mapped_id)
            return list(dict.fromkeys(resolved))

        subject_preferred_rooms = _resolve_preferred_room_tokens(
            getattr(subject, "preferred_room_ids", []) or []
        )
        if subject_preferred_rooms:
            return (
                subject_preferred_rooms,
                str(getattr(subject, "room_requirement_mode", "always") or "always"),
            )

        for teacher_id in _item_teacher_ids(item):
            teacher = teachers_by_id.get(teacher_id)
            if not teacher:
                continue
            teacher_preferred_rooms = _resolve_preferred_room_tokens(
                getattr(teacher, "preferred_room_ids", []) or []
            )
            if teacher_preferred_rooms:
                return (
                    teacher_preferred_rooms,
                    str(getattr(teacher, "room_requirement_mode", "always") or "always"),
                )

        return ([], "always")

    def _once_scope_keys_for_item(
        item: ScheduledItem,
        subject: Subject | None,
        week_key: str,
    ) -> List[Tuple[str, str, str]]:
        # Fellesfag should satisfy once_per_week per class, not per subject.
        if subject and subject.subject_type == "fellesfag" and item.class_ids:
            class_ids = sorted({class_id for class_id in item.class_ids if class_id})
            if class_ids:
                return [(item.subject_id, week_key, class_id) for class_id in class_ids]
        return [(item.subject_id, week_key, "*")]

    ordered_slot_keys = sorted(items_by_slot.keys(), key=lambda key: (key[1] or "base", key[0]))

    def _item_span_minutes(item: ScheduledItem) -> Tuple[int, int]:
        start = _to_minutes(item.start_time)
        end = _to_minutes(item.end_time)
        if start is not None and end is not None and end > start:
            return start, end
        slot = timeslots_by_id_for_rooms.get(item.timeslot_id)
        return _timeslot_bounds_minutes(slot) if slot else (0, 0)

    # Rooms are booked by real time, so overlapping lessons in different slot ids cannot share a room.
    room_spans: Dict[Tuple[str | None, str], List[Tuple[Tuple[int, int], str]]] = defaultdict(list)
    for preset_item in schedule_items:
        if preset_item.room_id:
            room_spans[(preset_item.week_type, (preset_item.day or "").lower())].append(
                (_item_span_minutes(preset_item), preset_item.room_id)
            )

    # Meeting rooms (week, day) -> [(span, room, soft)]: never used, soft ones only as last resort.
    meeting_blocks: Dict[Tuple[str | None, str], List[Tuple[Tuple[int, int], str, bool]]] = defaultdict(list)
    for block_week, block_day, block_span, block_room, block_soft in blocked_rooms or []:
        meeting_blocks[(block_week, block_day.lower())].append((block_span, block_room, block_soft))

    def _meeting_rooms_at(item: ScheduledItem, soft_only: bool = False) -> Set[str]:
        span = _item_span_minutes(item)
        return {
            room
            for other, room, soft in meeting_blocks.get((item.week_type, (item.day or "").lower()), [])
            if other[0] < span[1] and span[0] < other[1] and (soft or not soft_only)
        }

    for (timeslot_id, week_type) in ordered_slot_keys:
        items = items_by_slot[(timeslot_id, week_type)]

        def item_priority(item: ScheduledItem) -> Tuple[int, int, str]:
            subject = subjects_by_id.get(item.subject_id)
            preferred_rooms, mode = _room_policy_for_item(item, subject)
            if item.subject_id in sports_only_subject_ids:
                preferred_rooms = [room_id for room_id in preferred_rooms if room_id in sports_hall_ids]
            else:
                preferred_rooms = [room_id for room_id in preferred_rooms if room_id not in sports_hall_ids]
            week_key = item.week_type or "base"
            once_scope_keys = _once_scope_keys_for_item(item, subject, week_key)
            once_pending = any(not once_mode_satisfied[key] for key in once_scope_keys)
            prioritized_preferred_rooms = [room_id for room_id in preferred_rooms if room_id in prioritized_rooms]
            once_grant_count = sum(
                once_preferred_grants[(room_id, week_key, item.subject_id)]
                for room_id in prioritized_preferred_rooms
            )

            has_base_room = False
            if subject and subject.subject_type == "fellesfag" and item.class_ids:
                has_base_room = item.class_ids[0] in class_to_base_room

            # "Always" preferred rooms go first so other subjects can't take them.
            if preferred_rooms and mode == "always":
                return (-1, once_grant_count, item.subject_id)

            # Boost base-room subjects so class base-room stability wins more often.
            if has_base_room:
                return (0, once_grant_count, item.subject_id)

            if preferred_rooms and mode == "once_per_week" and once_pending:
                # Strongly prioritize guaranteeing at least one preferred-room placement.
                return (1, once_grant_count, item.subject_id)
            if preferred_rooms and mode == "always":
                return (2, once_grant_count, item.subject_id)
            if preferred_rooms and mode == "once_per_week":
                # Once guaranteed, compete at the same level as "always" so the
                # preferred room is still used for remaining sessions when free.
                # The grant_count tiebreaker spreads the room fairly across subjects.
                return (2, once_grant_count, item.subject_id)
            return (3, once_grant_count, item.subject_id)

        sorted_items = sorted(items, key=item_priority)

        for item in sorted_items:
            subject = subjects_by_id.get(item.subject_id)
            week_key = item.week_type or "base"
            subject_week_key = (item.subject_id, week_key)
            item_span_minutes = _item_span_minutes(item)
            day_room_spans = room_spans[(week_type, (item.day or "").lower())]
            used_rooms = {
                room
                for other_span, room in day_room_spans
                if other_span[0] < item_span_minutes[1] and item_span_minutes[0] < other_span[1]
            }
            lesson_rooms = set(used_rooms)
            used_rooms |= _meeting_rooms_at(item)
            is_sports_only = item.subject_id in sports_only_subject_ids

            preferred_rooms, mode = _room_policy_for_item(item, subject)
            if is_sports_only:
                preferred_rooms = [room_id for room_id in preferred_rooms if room_id in sports_hall_ids]
            else:
                preferred_rooms = [room_id for room_id in preferred_rooms if room_id not in sports_hall_ids]

            assigned_room_id: str | None = item.room_id or None
            available_preferred = [room_id for room_id in preferred_rooms if room_id not in used_rooms]
            available_any = [room_id for room_id in room_ids_ordered if room_id not in used_rooms]
            # Sports-only subjects must use sports hall rooms exclusively; all other
            # subjects must NOT use sports hall rooms.
            if is_sports_only:
                available_any = [room_id for room_id in available_any if room_id in sports_hall_ids]
            else:
                available_any = [room_id for room_id in available_any if room_id not in sports_hall_ids]
            available_non_prioritized = [room_id for room_id in available_any if room_id not in strict_prioritized_rooms and room_id not in medium_prioritized_rooms]
            available_medium_prioritized = [room_id for room_id in available_any if room_id in medium_prioritized_rooms]
            available_strict_prioritized = [room_id for room_id in available_any if room_id in strict_prioritized_rooms]
            available_prioritized = available_strict_prioritized  # legacy alias
            available_non_preferred_non_prioritized = [
                room_id for room_id in available_non_prioritized if room_id not in preferred_rooms
            ]
            available_non_preferred_medium_prioritized = [
                room_id for room_id in available_medium_prioritized if room_id not in preferred_rooms
            ]
            available_non_preferred_prioritized = [
                room_id for room_id in available_strict_prioritized if room_id not in preferred_rooms
            ]
            base_room_id: str | None = None
            if not is_sports_only and subject and subject.subject_type == "fellesfag" and item.class_ids:
                first_class_id = item.class_ids[0]
                base_room_id = class_to_base_room.get(first_class_id)

            if assigned_room_id:
                pass
            elif preferred_rooms and mode == "always":
                if available_preferred:
                    assigned_room_id = _pick_with_consistency(
                        available_preferred,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_non_preferred_non_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_preferred_non_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_non_preferred_medium_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_preferred_medium_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_non_preferred_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_preferred_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
            elif preferred_rooms and mode == "once_per_week":
                once_scope_keys = _once_scope_keys_for_item(item, subject, week_key)
                once_pending = any(not once_mode_satisfied[key] for key in once_scope_keys)
                if available_preferred:
                    # Always prefer the preferred room whenever it's free.
                    # The priority sort above ensures subjects needing the once-guarantee
                    # get processed first; grant-count tiebreaker spreads fairly.
                    assigned_room_id = _pick_with_consistency(
                        available_preferred,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                    if once_pending:
                        for scope_key in once_scope_keys:
                            once_mode_satisfied[scope_key] = True
                elif base_room_id and base_room_id not in used_rooms:
                    assigned_room_id = base_room_id
                elif available_non_preferred_non_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_preferred_non_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_non_preferred_medium_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_preferred_medium_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_non_preferred_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_preferred_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_non_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_medium_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_medium_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                elif available_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
            else:
                if base_room_id and base_room_id not in used_rooms:
                    assigned_room_id = base_room_id
                if not assigned_room_id and available_non_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_non_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                if not assigned_room_id and available_medium_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_medium_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )
                if not assigned_room_id and available_prioritized:
                    assigned_room_id = _pick_with_consistency(
                        available_prioritized,
                        item.subject_id,
                        week_key,
                        item.timeslot_id,
                    )

            if not assigned_room_id and not is_sports_only:
                assigned_room_id = next(
                    (r for r in sorted(_meeting_rooms_at(item, soft_only=True)) if r not in lesson_rooms),
                    None,
                )

            if assigned_room_id:
                if not item.room_id:
                    day_room_spans.append((item_span_minutes, assigned_room_id))
                subject_room_usage_any[item.subject_id][assigned_room_id] += 1
                subject_room_usage_by_week[(item.subject_id, week_key)][assigned_room_id] += 1
                subject_slot_room_by_week[(item.subject_id, item.timeslot_id, week_key)] = assigned_room_id
                if assigned_room_id in preferred_rooms and mode == "once_per_week":
                    once_scope_keys = _once_scope_keys_for_item(item, subject, week_key)
                    once_preferred_grants[(assigned_room_id, week_key, item.subject_id)] += 1
                    for scope_key in once_scope_keys:
                        once_mode_satisfied[scope_key] = True

            remaining_by_subject_week[subject_week_key] = max(0, remaining_by_subject_week[subject_week_key] - 1)

            result_items.append(
                ScheduledItem(
                    subject_id=item.subject_id,
                    subject_name=item.subject_name,
                    teacher_id=item.teacher_id,
                    teacher_ids=item.teacher_ids,
                    class_ids=item.class_ids,
                    timeslot_id=item.timeslot_id,
                    day=item.day,
                    period=item.period,
                    start_time=item.start_time,
                    end_time=item.end_time,
                    week_type=item.week_type,
                    room_id=assigned_room_id,
                )
            )

    # Best-effort pass for once_per_week subjects in alternating schedules:
    # ensure each week (A and B) gets at least one preferred-room placement
    # when this can be achieved by reusing a free preferred room or a safe
    # same-slot room swap.
    item_preferred_rooms: Dict[int, Set[str]] = {}
    item_pref_modes: Dict[int, str] = {}
    once_subject_ids: Set[str] = set()
    for idx, item in enumerate(result_items):
        subject = subjects_by_id.get(item.subject_id)
        subject = subjects_by_id.get(item.subject_id)
        preferred_room_list, pref_mode = _room_policy_for_item(item, subject)
        preferred_room_set = set(preferred_room_list)
        item_preferred_rooms[idx] = preferred_room_set
        item_pref_modes[idx] = pref_mode
        # The pass below is subject-level; keep it for non-fellesfag only.
        # Fellesfag once_per_week is handled per class in the main assignment pass.
        if pref_mode == "once_per_week" and preferred_room_set and not (subject and subject.subject_type == "fellesfag"):
            once_subject_ids.add(item.subject_id)

    items_by_slot_index: Dict[Tuple[str, str | None], List[int]] = defaultdict(list)
    for idx, item in enumerate(result_items):
        items_by_slot_index[(item.timeslot_id, item.week_type)].append(idx)

    def _enforced_week_keys(item: ScheduledItem) -> Tuple[str, ...]:
        # In alternating mode, a both-week item (week_type=None) satisfies both A and B.
        if data.alternating_weeks_enabled:
            if item.week_type in {"A", "B"}:
                return (item.week_type,)
            if item.week_type is None:
                return ("A", "B")
        return ((item.week_type or "base"),)

    subject_week_indexes: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    for idx, item in enumerate(result_items):
        for week_key in _enforced_week_keys(item):
            subject_week_indexes[(item.subject_id, week_key)].append(idx)

    preferred_count_by_subject_week: Dict[Tuple[str, str], int] = defaultdict(int)
    for idx, item in enumerate(result_items):
        preferred_set = item_preferred_rooms.get(idx, set())
        if item.room_id and item.room_id in preferred_set:
            for week_key in _enforced_week_keys(item):
                preferred_count_by_subject_week[(item.subject_id, week_key)] += 1

    def _set_item_room(index: int, room_id: str | None) -> None:
        item = result_items[index]
        result_items[index] = ScheduledItem(
            subject_id=item.subject_id,
            subject_name=item.subject_name,
            teacher_id=item.teacher_id,
            teacher_ids=item.teacher_ids,
            class_ids=item.class_ids,
            timeslot_id=item.timeslot_id,
            day=item.day,
            period=item.period,
            start_time=item.start_time,
            end_time=item.end_time,
            week_type=item.week_type,
            room_id=room_id,
        )

    for (subject_id, week_key), indexes in list(subject_week_indexes.items()):
        if subject_id not in once_subject_ids:
            continue
        if week_key not in ({"A", "B"} if data.alternating_weeks_enabled else {"base"}):
            continue
        if preferred_count_by_subject_week[(subject_id, week_key)] > 0:
            continue

        if not any(item_preferred_rooms.get(idx, set()) for idx in indexes):
            continue

        satisfied = False
        for idx in indexes:
            item = result_items[idx]
            preferred_set = item_preferred_rooms.get(idx, set())
            if not preferred_set:
                continue
            slot_key = (item.timeslot_id, item.week_type)
            slot_indexes = items_by_slot_index.get(slot_key, [])
            used_rooms = {
                result_items[slot_idx].room_id
                for slot_idx in slot_indexes
                if result_items[slot_idx].room_id
            }
            meeting_here = _meeting_rooms_at(item)
            used_rooms |= meeting_here

            free_preferred = [room_id for room_id in preferred_set if room_id not in used_rooms]
            if free_preferred:
                chosen_room = _pick_with_consistency(free_preferred, subject_id, week_key)
                if chosen_room:
                    _set_item_room(idx, chosen_room)
                    subject_slot_room_by_week[(subject_id, item.timeslot_id, week_key)] = chosen_room
                    preferred_count_by_subject_week[(subject_id, week_key)] += 1
                    satisfied = True
                    break

            for preferred_room_id in preferred_set:
                occupant_indexes = [
                    slot_idx
                    for slot_idx in slot_indexes
                    if result_items[slot_idx].room_id == preferred_room_id
                ]
                if not occupant_indexes:
                    continue

                occupant_idx = occupant_indexes[0]
                if occupant_idx == idx:
                    preferred_count_by_subject_week[(subject_id, week_key)] += 1
                    satisfied = True
                    break

                occupant_item = result_items[occupant_idx]
                occupant_week_keys = _enforced_week_keys(occupant_item)
                occupant_mode = item_pref_modes.get(occupant_idx, "always")
                occupant_preferred_set = item_preferred_rooms.get(occupant_idx, set())

                used_without_occupant = {
                    result_items[slot_idx].room_id
                    for slot_idx in slot_indexes
                    if slot_idx != occupant_idx and result_items[slot_idx].room_id
                }
                occupant_is_sports = occupant_item.subject_id in sports_only_subject_ids
                available_for_occupant = [
                    room_id
                    for room_id in room_ids_ordered
                    if room_id not in used_without_occupant
                    and room_id not in meeting_here
                    and room_id != preferred_room_id
                    and (room_id in sports_hall_ids) == occupant_is_sports
                ]
                if not available_for_occupant:
                    continue

                if occupant_mode == "always" and occupant_preferred_set:
                    available_for_occupant = [
                        room_id for room_id in available_for_occupant if room_id in occupant_preferred_set
                    ]
                    if not available_for_occupant:
                        continue

                if (
                    occupant_mode == "once_per_week"
                    and occupant_preferred_set
                    and preferred_room_id in occupant_preferred_set
                    and any(
                        preferred_count_by_subject_week[(occupant_item.subject_id, wk)] <= 1
                        for wk in occupant_week_keys
                    )
                ):
                    available_for_occupant = [
                        room_id for room_id in available_for_occupant if room_id in occupant_preferred_set
                    ]
                    if not available_for_occupant:
                        continue

                swap_room = _pick_with_consistency(
                    available_for_occupant,
                    occupant_item.subject_id,
                    occupant_item.week_type or "base",
                )
                if not swap_room:
                    continue

                _set_item_room(occupant_idx, swap_room)
                _set_item_room(idx, preferred_room_id)
                occupant_week_key = occupant_item.week_type or "base"
                subject_slot_room_by_week[(occupant_item.subject_id, occupant_item.timeslot_id, occupant_week_key)] = swap_room
                subject_slot_room_by_week[(subject_id, item.timeslot_id, week_key)] = preferred_room_id

                if preferred_room_id in occupant_preferred_set and swap_room not in occupant_preferred_set:
                    for wk in occupant_week_keys:
                        preferred_count_by_subject_week[(occupant_item.subject_id, wk)] -= 1
                elif preferred_room_id not in occupant_preferred_set and swap_room in occupant_preferred_set:
                    for wk in occupant_week_keys:
                        preferred_count_by_subject_week[(occupant_item.subject_id, wk)] += 1

                for wk in _enforced_week_keys(result_items[idx]):
                    preferred_count_by_subject_week[(subject_id, wk)] += 1
                satisfied = True
                break

            if satisfied:
                break

    # Mirrored best-effort pass for alternating schedules:
    # for A/B pairs of the same subject in the same slot, if one week uses a
    # preferred room and the other does not, try to mirror preferred-room usage
    # on the opposite week as well.
    if data.alternating_weeks_enabled:
        subject_slot_week_index: Dict[Tuple[str, str], Dict[str, int]] = defaultdict(dict)
        for idx, item in enumerate(result_items):
            week_label = item.week_type or "base"
            if week_label in {"A", "B"}:
                subject_slot_week_index[(item.subject_id, item.timeslot_id)][week_label] = idx

        for (subject_id, _timeslot_id), week_map in subject_slot_week_index.items():
            if subject_id not in once_subject_ids:
                continue
            if "A" not in week_map or "B" not in week_map:
                continue

            idx_a = week_map["A"]
            idx_b = week_map["B"]
            room_a = result_items[idx_a].room_id
            room_b = result_items[idx_b].room_id
            preferred_set_a = item_preferred_rooms.get(idx_a, set())
            preferred_set_b = item_preferred_rooms.get(idx_b, set())
            has_pref_a = bool(room_a and room_a in preferred_set_a)
            has_pref_b = bool(room_b and room_b in preferred_set_b)

            # Only act when one week has preferred room and the other does not.
            if has_pref_a == has_pref_b:
                continue

            source_idx = idx_a if has_pref_a else idx_b
            target_idx = idx_b if has_pref_a else idx_a
            target_item = result_items[target_idx]
            target_week_key = target_item.week_type or "base"
            target_preferred_set = item_preferred_rooms.get(target_idx, set())
            if not target_preferred_set:
                continue

            preferred_order: List[str] = []
            source_room = result_items[source_idx].room_id
            if source_room and source_room in target_preferred_set:
                preferred_order.append(source_room)
            preferred_order.extend([room_id for room_id in target_preferred_set if room_id not in preferred_order])

            slot_key = (target_item.timeslot_id, target_item.week_type)
            slot_indexes = items_by_slot_index.get(slot_key, [])
            used_rooms = {
                result_items[slot_idx].room_id
                for slot_idx in slot_indexes
                if result_items[slot_idx].room_id
            }
            meeting_here = _meeting_rooms_at(target_item)
            used_rooms |= meeting_here

            mirrored = False

            free_preferred = [room_id for room_id in preferred_order if room_id not in used_rooms]
            if free_preferred:
                chosen_room = _pick_with_consistency(free_preferred, subject_id, target_week_key)
                if chosen_room:
                    _set_item_room(target_idx, chosen_room)
                    subject_slot_room_by_week[(subject_id, target_item.timeslot_id, target_week_key)] = chosen_room
                    for wk in _enforced_week_keys(result_items[target_idx]):
                        preferred_count_by_subject_week[(subject_id, wk)] += 1
                    mirrored = True

            if mirrored:
                continue

            for preferred_room_id in preferred_order:
                occupant_indexes = [
                    slot_idx
                    for slot_idx in slot_indexes
                    if result_items[slot_idx].room_id == preferred_room_id
                ]
                if not occupant_indexes:
                    continue

                occupant_idx = occupant_indexes[0]
                if occupant_idx == target_idx:
                    for wk in _enforced_week_keys(result_items[target_idx]):
                        preferred_count_by_subject_week[(subject_id, wk)] += 1
                    mirrored = True
                    break

                occupant_item = result_items[occupant_idx]
                occupant_week_keys = _enforced_week_keys(occupant_item)
                occupant_mode = item_pref_modes.get(occupant_idx, "always")
                occupant_preferred_set = item_preferred_rooms.get(occupant_idx, set())

                used_without_occupant = {
                    result_items[slot_idx].room_id
                    for slot_idx in slot_indexes
                    if slot_idx != occupant_idx and result_items[slot_idx].room_id
                }
                occupant_is_sports = occupant_item.subject_id in sports_only_subject_ids
                available_for_occupant = [
                    room_id
                    for room_id in room_ids_ordered
                    if room_id not in used_without_occupant
                    and room_id not in meeting_here
                    and room_id != preferred_room_id
                    and (room_id in sports_hall_ids) == occupant_is_sports
                ]
                if not available_for_occupant:
                    continue

                if occupant_mode == "always" and occupant_preferred_set:
                    available_for_occupant = [
                        room_id for room_id in available_for_occupant if room_id in occupant_preferred_set
                    ]
                    if not available_for_occupant:
                        continue

                if (
                    occupant_mode == "once_per_week"
                    and occupant_preferred_set
                    and preferred_room_id in occupant_preferred_set
                    and any(
                        preferred_count_by_subject_week[(occupant_item.subject_id, wk)] <= 1
                        for wk in occupant_week_keys
                    )
                ):
                    available_for_occupant = [
                        room_id for room_id in available_for_occupant if room_id in occupant_preferred_set
                    ]
                    if not available_for_occupant:
                        continue

                swap_room = _pick_with_consistency(
                    available_for_occupant,
                    occupant_item.subject_id,
                    occupant_item.week_type or "base",
                )
                if not swap_room:
                    continue

                _set_item_room(occupant_idx, swap_room)
                _set_item_room(target_idx, preferred_room_id)
                occupant_week_key = occupant_item.week_type or "base"
                subject_slot_room_by_week[(occupant_item.subject_id, occupant_item.timeslot_id, occupant_week_key)] = swap_room
                subject_slot_room_by_week[(subject_id, target_item.timeslot_id, target_week_key)] = preferred_room_id

                if preferred_room_id in occupant_preferred_set and swap_room not in occupant_preferred_set:
                    for wk in occupant_week_keys:
                        preferred_count_by_subject_week[(occupant_item.subject_id, wk)] -= 1
                elif preferred_room_id not in occupant_preferred_set and swap_room in occupant_preferred_set:
                    for wk in occupant_week_keys:
                        preferred_count_by_subject_week[(occupant_item.subject_id, wk)] += 1

                for wk in _enforced_week_keys(result_items[target_idx]):
                    preferred_count_by_subject_week[(subject_id, wk)] += 1
                mirrored = True
                break

        # Final consistency pass: align rooms across A/B for the same
        # subject+timeslot whenever the mirrored room is available.
        for (subject_id, timeslot_id), week_map in subject_slot_week_index.items():
            if "A" not in week_map or "B" not in week_map:
                continue

            idx_a = week_map["A"]
            idx_b = week_map["B"]
            room_a = result_items[idx_a].room_id
            room_b = result_items[idx_b].room_id
            if not room_a or not room_b or room_a == room_b:
                continue

            # Prefer aligning B to A first.
            slot_key_b = (timeslot_id, result_items[idx_b].week_type)
            slot_indexes_b = items_by_slot_index.get(slot_key_b, [])
            used_rooms_b = {
                result_items[slot_idx].room_id
                for slot_idx in slot_indexes_b
                if slot_idx != idx_b and result_items[slot_idx].room_id
            }
            if room_a not in used_rooms_b:
                _set_item_room(idx_b, room_a)
                subject_slot_room_by_week[(subject_id, timeslot_id, "B")] = room_a
                continue

            # If that fails, try aligning A to B.
            slot_key_a = (timeslot_id, result_items[idx_a].week_type)
            slot_indexes_a = items_by_slot_index.get(slot_key_a, [])
            used_rooms_a = {
                result_items[slot_idx].room_id
                for slot_idx in slot_indexes_a
                if slot_idx != idx_a and result_items[slot_idx].room_id
            }
            if room_b not in used_rooms_a:
                _set_item_room(idx_a, room_b)
                subject_slot_room_by_week[(subject_id, timeslot_id, "A")] = room_b

    # Strict final normalization pass: for the same subject+timeslot in A/B,
    # use the same room whenever one side can adopt the other's room without
    # creating a room collision in that week/slot.
    items_by_slot_index_final: Dict[Tuple[str, str | None], List[int]] = defaultdict(list)
    for idx, item in enumerate(result_items):
        items_by_slot_index_final[(item.timeslot_id, item.week_type)].append(idx)

    subject_slot_week_index_final: Dict[Tuple[str, str], Dict[str, int]] = defaultdict(dict)
    for idx, item in enumerate(result_items):
        week_label = item.week_type or "base"
        if week_label in {"A", "B"}:
            subject_slot_week_index_final[(item.subject_id, item.timeslot_id)][week_label] = idx

    for (_subject_id, timeslot_id), week_map in subject_slot_week_index_final.items():
        if "A" not in week_map or "B" not in week_map:
            continue

        idx_a = week_map["A"]
        idx_b = week_map["B"]
        room_a = result_items[idx_a].room_id
        room_b = result_items[idx_b].room_id
        if not room_a or not room_b or room_a == room_b:
            continue

        slot_key_b = (timeslot_id, result_items[idx_b].week_type)
        used_rooms_b = {
            result_items[slot_idx].room_id
            for slot_idx in items_by_slot_index_final.get(slot_key_b, [])
            if slot_idx != idx_b and result_items[slot_idx].room_id
        }
        if room_a not in used_rooms_b:
            _set_item_room(idx_b, room_a)
            continue

        slot_key_a = (timeslot_id, result_items[idx_a].week_type)
        used_rooms_a = {
            result_items[slot_idx].room_id
            for slot_idx in items_by_slot_index_final.get(slot_key_a, [])
            if slot_idx != idx_a and result_items[slot_idx].room_id
        }
        if room_b not in used_rooms_a:
            _set_item_room(idx_a, room_b)

    return result_items


def _block_active_weeks(block: Block, alternating_weeks_enabled: bool) -> Set[str]:
    if not alternating_weeks_enabled:
        return {"base"}

    week_pattern = (block.week_pattern or "both").upper()
    if week_pattern == "A":
        return {"A"}
    if week_pattern == "B":
        return {"B"}
    return {"A", "B"}


def _generate_schedule_staged(
    data: ScheduleRequest,
    week_label: str | None = None,
    week_unit_overrides: Dict[str, int] | None = None,
    allow_partial_remaining: bool = False,
    allow_partial_subject_ids: Set[str] | None = None,
    partial_min_units_by_subject: Dict[str, int] | None = None,
    seed_items: List[ScheduledItem] | None = None,
    cross_week_preferred_slots_by_class: Dict[str, Set[str]] | None = None,
    cross_week_preferred_slots_by_subject: Dict[str, Set[str]] | None = None,
    partial_subject_priority: str = "first",
    subject_priority_rank: Dict[str, int] | None = None,
    target_week_units_by_class: Dict[str, int] | None = None,
    deadline_monotonic: float | None = None,
    cp_solver_seed: int = 0,
) -> ScheduleResponse:
    _solver_log(
        f"[RUN] generate_schedule_staged week={week_label or 'single'}",
        reset=(week_label is None or week_label == "A"),
    )

    def _deadline_exceeded() -> bool:
        return deadline_monotonic is not None and time.monotonic() >= deadline_monotonic

    if _deadline_exceeded():
        return ScheduleResponse(
            status="infeasible",
            message="Schedule generation timed out before staged planning started.",
            schedule=[],
            metadata={"timed_out": 1.0},
        )

    active_timeslots = list(data.timeslots)
    if not active_timeslots:
        return ScheduleResponse(status="infeasible", message="No active timeslots available.", schedule=[])

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in active_timeslots}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())
    timeslot_units_by_id: Dict[str, int] = {t.id: _timeslot_45m_units(t) for t in active_timeslots}

    teachers_by_id = {t.id: t for t in data.teachers}
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}

    class_to_base_room: Dict[str, str] = {}
    for cls in data.classes:
        if cls.base_room_id:
            class_to_base_room[cls.id] = cls.base_room_id

    subject_to_room: Dict[str, str] = {}
    for subject in data.subjects:
        if subject.subject_type != "fellesfag":
            continue
        for class_id in subject.class_ids:
            if class_id in class_to_base_room:
                subject_to_room[subject.id] = class_to_base_room[class_id]
                break

    sports_halls = data.sports_halls or []
    sports_hall_ids: Set[str] = {sh.id for sh in sports_halls}
    sports_only_subject_ids: Set[str] = {
        sid
        for sh in sports_halls
        for sid in (sh.allowed_subject_ids or [])
        if sid in subjects_by_id
    }
    sports_hall_capacity = len(sports_hall_ids)
    regular_room_capacity = len(data.rooms or [])
    sports_slot_usage_by_week: Dict[Tuple[str, str], int] = defaultdict(int)
    regular_room_slot_usage_by_week: Dict[Tuple[str, str], int] = defaultdict(int)

    def _is_force_locked_to_slot(subject: Subject | None, ts_id: str) -> bool:
        if not subject or not getattr(subject, "force_place", False):
            return False
        return ts_id in _get_forced_ts_ids(subject)

    def _room_capacity_available(subject: Subject | None, ts_id: str, week_key: str) -> bool:
        if not subject:
            return True
        # Explicit force-place overrides hall-capacity placement checks.
        if _is_force_locked_to_slot(subject, ts_id):
            return True
        if subject.id in sports_only_subject_ids:
            if sports_hall_capacity <= 0:
                return False
            return sports_slot_usage_by_week[(week_key, ts_id)] < sports_hall_capacity
        if regular_room_capacity <= 0:
            return False
        return regular_room_slot_usage_by_week[(week_key, ts_id)] < regular_room_capacity

    def _increment_room_slot_usage(subject_id: str, ts_id: str, week_key: str) -> None:
        if subject_id in sports_only_subject_ids:
            sports_slot_usage_by_week[(week_key, ts_id)] += 1
        else:
            regular_room_slot_usage_by_week[(week_key, ts_id)] += 1

    def _decrement_room_slot_usage(subject_id: str, ts_id: str, week_key: str) -> None:
        if subject_id in sports_only_subject_ids:
            key = (week_key, ts_id)
            if sports_slot_usage_by_week[key] > 0:
                sports_slot_usage_by_week[key] -= 1
        else:
            key = (week_key, ts_id)
            if regular_room_slot_usage_by_week[key] > 0:
                regular_room_slot_usage_by_week[key] -= 1

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            if week_label:
                wt = (occ.week_type or "both").lower()
                if wt not in ("both", week_label.lower()):
                    continue
            slot_set |= (_timeslots_overlapping_occurrence(occ, active_timeslots) & all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for entry in block.subject_entries:
            if entry.subject_id in subjects_by_id:
                linked_block_ids[entry.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            if subject_id in subjects_by_id:
                linked_block_ids[subject_id].add(block.id)

    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    # Teachers are immutable per subject entity. Never augment subject teachers
    # from block entries to avoid cross-subject teacher drift.
    subject_effective_teacher_ids: Dict[str, List[str]] = {s.id: _subject_teacher_ids(s) for s in data.subjects}

    teacher_meeting_unavailable: Dict[str, Set[str]] = defaultdict(set)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.teacher_id in teachers_by_id:
                teacher_meeting_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    class_occupied: Set[Tuple[str, str]] = set()
    teacher_occupied: Set[Tuple[str, str]] = set()
    schedule_items: List[ScheduledItem] = []
    reduced_tail_span_by_class_slot: Dict[Tuple[str, str], Tuple[str, str]] = {}
    class_day_load_units: Dict[Tuple[str, str], int] = defaultdict(int)
    # Track sessions per (teacher_id, day) and (class_id, day)->set(periods)
    # for teacher overload avoidance and class gap avoidance in placement scoring.
    teacher_day_count_staged: Dict[Tuple[str, str], int] = defaultdict(int)
    class_periods_by_day: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
    # Set of valid period numbers per day (from defined timeslots).
    day_valid_periods: Dict[str, Set[int]] = defaultdict(set)
    for _ts in active_timeslots:
        day_valid_periods[_ts.day].add(_ts.period)
    seeded_units_by_subject: Dict[str, int] = defaultdict(int)
    seeded_days_by_subject: Dict[str, Set[str]] = defaultdict(set)
    partial_subject_ids = allow_partial_subject_ids or set()
    partial_min_units = partial_min_units_by_subject or {}
    subject_rank = subject_priority_rank or {}
    target_class_units = target_week_units_by_class or {}
    class_week_units: Dict[str, int] = defaultdict(int)

    def _partial_infeasible_response(message: str) -> ScheduleResponse:
        metadata: Dict[str, float] = {
            "partial": 1.0,
            "placed_count": float(len(schedule_items)),
        }
        if week_label == "A":
            metadata["failed_week_a"] = 1.0
        elif week_label == "B":
            metadata["failed_week_b"] = 1.0
        else:
            metadata["failed_week_single"] = 1.0

        return ScheduleResponse(
            status="infeasible",
            message=message,
            schedule=schedule_items,
            metadata=metadata,
        )

    day_period_bounds: Dict[str, Tuple[int, int]] = {}
    for ts in active_timeslots:
        if ts.day not in day_period_bounds:
            day_period_bounds[ts.day] = (ts.period, ts.period)
        else:
            min_p, max_p = day_period_bounds[ts.day]
            day_period_bounds[ts.day] = (min(min_p, ts.period), max(max_p, ts.period))

    def _is_boundary_period(day: str, period: int) -> bool:
        min_p, max_p = day_period_bounds.get(day, (period, period))
        return period in {min_p, max_p}

    def _slot_sort_key(ts_id: str) -> Tuple[str, int]:
        ts = timeslots_by_id[ts_id]
        day_index = DAY_ORDER_INDEX.get((ts.day or "").lower(), 99)
        return (day_index, ts.period)

    if seed_items:
        for item in seed_items:
            schedule_items.append(item)
            item_units = _item_units(item, timeslot_units_by_id)
            seeded_units_by_subject[item.subject_id] += item_units
            seeded_days_by_subject[item.subject_id].add(item.day)
            _increment_room_slot_usage(item.subject_id, item.timeslot_id, (item.week_type or "base"))
            for class_id in item.class_ids:
                class_occupied.add((class_id, item.timeslot_id))
                class_day_load_units[(class_id, item.day)] += item_units
                class_week_units[class_id] += item_units
                class_periods_by_day[(class_id, item.day)].add(item.period)

            seeded_teacher_ids = list(dict.fromkeys([
                *(item.teacher_ids or []),
                *([item.teacher_id] if item.teacher_id else []),
            ]))
            for teacher_id in seeded_teacher_ids:
                teacher_occupied.add((teacher_id, item.timeslot_id))
                teacher_day_count_staged[(teacher_id, item.day)] += 1

    # Step 0: force-placed subjects (typically fellesfag class copies) are inserted
    # before block reservation. They reserve teacher/class occupancy for other
    # non-block subjects, but block subjects may still overlap by design.
    for subject in sorted(data.subjects, key=lambda s: s.name.lower()):
        if _deadline_exceeded():
            return _partial_infeasible_response("Schedule generation timed out during forced-slot placement.")
        if not getattr(subject, "force_place", False):
            continue
        forced_ts_ids = _get_forced_ts_ids(subject)
        if not forced_ts_ids:
            continue

        if week_label in {"A", "B"}:
            allowed_weeks = _compute_allowed_weeks(subject, True, blocks_by_id, linked_block_ids)
            if week_label not in allowed_weeks:
                continue

        teacher_ids = subject_effective_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
        primary_teacher_id = teacher_ids[0] if teacher_ids else ""

        for forced_ts_id in forced_ts_ids:
            if forced_ts_id not in all_timeslot_ids:
                return _partial_infeasible_response(
                    f"Forced slot '{forced_ts_id}' for subject '{subject.name}' ({subject.id}) "
                    f"does not exist in active timeslots."
                )

            # Do not duplicate if this week already has the forced slot from seeding.
            if any(
                item.subject_id == subject.id
                and item.timeslot_id == forced_ts_id
                and (item.week_type or "base") == (week_label or "base")
                for item in schedule_items
            ):
                continue

            for teacher_id in teacher_ids:
                if teacher_id in teachers_by_id:
                    if forced_ts_id in set(teachers_by_id[teacher_id].unavailable_timeslots):
                        return _partial_infeasible_response(
                            f"Forced placement for '{subject.name}' ({subject.id}) conflicts with "
                            f"teacher availability ({teacher_id}) at slot {forced_ts_id}."
                        )
                if forced_ts_id in teacher_meeting_unavailable.get(teacher_id, set()):
                    return _partial_infeasible_response(
                        f"Forced placement for '{subject.name}' ({subject.id}) conflicts with "
                        f"teacher meeting lock ({teacher_id}) at slot {forced_ts_id}."
                    )
                if (teacher_id, forced_ts_id) in teacher_occupied:
                    return _partial_infeasible_response(
                        f"Forced placement for '{subject.name}' ({subject.id}) conflicts with another "
                        f"teacher assignment ({teacher_id}) at slot {forced_ts_id}."
                    )

            for class_id in subject.class_ids:
                if (class_id, forced_ts_id) in class_occupied:
                    return _partial_infeasible_response(
                        f"Forced placement for '{subject.name}' ({subject.id}) conflicts with another "
                        f"class assignment ({class_id}) at slot {forced_ts_id}."
                    )

            ts = timeslots_by_id[forced_ts_id]
            schedule_items.append(
                ScheduledItem(
                    subject_id=subject.id,
                    subject_name=subject.name,
                    teacher_id=primary_teacher_id,
                    teacher_ids=teacher_ids,
                    class_ids=subject.class_ids,
                    timeslot_id=forced_ts_id,
                    day=ts.day,
                    period=ts.period,
                    week_type=week_label,
                    room_id=subject_to_room.get(subject.id),
                )
            )

            forced_units = timeslot_units_by_id.get(forced_ts_id, 1)
            seeded_units_by_subject[subject.id] += forced_units
            seeded_days_by_subject[subject.id].add(ts.day)
            for class_id in subject.class_ids:
                class_occupied.add((class_id, forced_ts_id))
                class_day_load_units[(class_id, ts.day)] += forced_units
                class_week_units[class_id] += forced_units
                class_periods_by_day[(class_id, ts.day)].add(ts.period)
            for teacher_id in teacher_ids:
                teacher_occupied.add((teacher_id, forced_ts_id))
                teacher_day_count_staged[(teacher_id, ts.day)] += 1
            _increment_room_slot_usage(subject.id, forced_ts_id, (week_label or "base"))

    block_subject_ids: Set[str] = set(linked_block_ids.keys())

    for block in data.blocks:
        if _deadline_exceeded():
            return _partial_infeasible_response("Schedule generation timed out during block-slot placement.")
        block_slots = sorted(block_to_timeslots.get(block.id, set()), key=_slot_sort_key)
        if not block_slots:
            continue

        week_specific_slot_ids: Set[str] = set()
        if week_label:
            for occ in block.occurrences:
                occ_week = (occ.week_type or "both").upper()
                if occ_week != week_label.upper():
                    continue
                week_specific_slot_ids |= (_timeslots_overlapping_occurrence(occ, active_timeslots) & all_timeslot_ids)

        slot_span_by_id: Dict[str, Tuple[str, str]] = {}
        for occ in block.occurrences:
            if week_label:
                wt = (occ.week_type or "both").lower()
                if wt not in ("both", week_label.lower()):
                    continue
            matched_slots = _timeslots_overlapping_occurrence(occ, active_timeslots) & all_timeslot_ids
            for ts_id in matched_slots:
                slot_span_by_id[ts_id] = (occ.start_time, occ.end_time)

            occ_start = _to_minutes(occ.start_time)
            occ_end = _to_minutes(occ.end_time)
            if occ_start is None or occ_end is None:
                continue

            # If an occurrence spills into the beginning of the next slot,
            # keep only the last 45 minutes of that slot available for these classes.
            for ts_id in matched_slots:
                ts = timeslots_by_id[ts_id]
                ts_start = _to_minutes(ts.start_time)
                ts_end = _to_minutes(ts.end_time)
                if ts_start is None or ts_end is None or ts_end <= ts_start:
                    continue
                if not (occ_start < ts_start < occ_end < ts_end):
                    continue

                reduced_start_min = ts_end - 45
                if reduced_start_min < ts_start:
                    continue
                if occ_end > reduced_start_min:
                    continue

                reduced_span = (_minutes_to_hhmm(reduced_start_min), _minutes_to_hhmm(ts_end))
                for class_id in block.class_ids:
                    reduced_tail_span_by_class_slot[(class_id, ts_id)] = reduced_span

        # Block windows reserve class capacity regardless of which block subject lands there.
        for class_id in block.class_ids:
            for ts_id in block_slots:
                if (class_id, ts_id) in reduced_tail_span_by_class_slot:
                    continue
                class_occupied.add((class_id, ts_id))

        subject_ids_for_block: Set[str] = set()
        subject_ids_for_block |= {entry.subject_id for entry in block.subject_entries if entry.subject_id in subjects_by_id}
        subject_ids_for_block |= {subject_id for subject_id in block.subject_ids if subject_id in subjects_by_id}

        relevant_subject_ids: List[str] = []
        block_classes = set(block.class_ids or [])
        for subject_id in subject_ids_for_block:
            subject = subjects_by_id[subject_id]
            if not subject.class_ids or not block_classes or any(cid in block_classes for cid in subject.class_ids):
                relevant_subject_ids.append(subject_id)

        ordered_relevant_subject_ids = sorted(relevant_subject_ids)
        if week_label and cross_week_preferred_slots_by_subject:
            ordered_relevant_subject_ids = sorted(
                relevant_subject_ids,
                key=lambda sid: (
                    -len(set(block_slots) & set(cross_week_preferred_slots_by_subject.get(sid, set()))),
                    sid,
                ),
            )

        for subject_id in ordered_relevant_subject_ids:
            subject = subjects_by_id[subject_id]
            # Classless subjects inside a block should occupy that block's class set.
            placement_class_ids = list(subject.class_ids or block.class_ids or [])
            teacher_ids = subject_effective_teacher_ids.get(subject_id, _subject_teacher_ids(subject))
            primary_teacher_id = teacher_ids[0] if teacher_ids else ""

            subject_allowed_slots = _compute_allowed_timeslots(subject, all_timeslot_ids, block_to_timeslots, timeslots_by_id)
            candidate_slots = [ts_id for ts_id in block_slots if ts_id in subject_allowed_slots]
            if week_label and week_specific_slot_ids:
                candidate_slots.sort(
                    key=lambda ts_id: (
                        0 if ts_id in week_specific_slot_ids else 1,
                        _slot_sort_key(ts_id),
                    )
                )
            if week_label and cross_week_preferred_slots_by_subject:
                preferred_cross_week_slots = set(cross_week_preferred_slots_by_subject.get(subject.id, set()))
                if preferred_cross_week_slots:
                    candidate_slots.sort(
                        key=lambda ts_id: (
                            0 if (week_specific_slot_ids and ts_id in week_specific_slot_ids) else 1,
                            0 if ts_id in preferred_cross_week_slots else 1,
                            _slot_sort_key(ts_id),
                        )
                    )
            # Block subjects are slot-driven: place according to block windows,
            # not sessions_per_week unit targets.
            fill_all_block_slots = True
            required_units = sum(timeslot_units_by_id.get(ts_id, 1) for ts_id in candidate_slots)
            subject_requires_odd_units = (required_units % 2) == 1

            units_placed = 0
            rendered_span_keys: Set[str] = set()
            for ts_id in candidate_slots:
                if not _room_capacity_available(subject, ts_id, week_label or "base"):
                    continue
                if any((teacher_id, ts_id) in teacher_occupied for teacher_id in teacher_ids):
                    continue

                custom_span = slot_span_by_id.get(ts_id)
                custom_start = custom_span[0] if custom_span else None
                custom_end = custom_span[1] if custom_span else None

                # Enforce reduced-tail parity rule in block path as well.
                if custom_start and custom_end:
                    reduced_spans_for_subject = {
                        reduced_tail_span_by_class_slot[(class_id, ts_id)]
                        for class_id in placement_class_ids
                        if (class_id, ts_id) in reduced_tail_span_by_class_slot
                    }
                    has_subject_reduced_tail = len(reduced_spans_for_subject) > 0
                    if has_subject_reduced_tail:
                        all_classes_in_tail = len(placement_class_ids) == sum(
                            1 for class_id in placement_class_ids if (class_id, ts_id) in reduced_tail_span_by_class_slot
                        )
                        if all_classes_in_tail and not subject_requires_odd_units:
                            continue

                should_render_item = True
                if custom_start and custom_end:
                    span_key = f"{timeslots_by_id[ts_id].day}|{custom_start}|{custom_end}"
                    if span_key in rendered_span_keys:
                        should_render_item = False
                    else:
                        rendered_span_keys.add(span_key)

                if should_render_item:
                    schedule_items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=primary_teacher_id,
                            teacher_ids=teacher_ids,
                            class_ids=placement_class_ids,
                            timeslot_id=ts_id,
                            day=timeslots_by_id[ts_id].day,
                            period=timeslots_by_id[ts_id].period,
                            start_time=custom_start,
                            end_time=custom_end,
                            week_type=week_label,
                            room_id=subject_to_room.get(subject.id),
                        )
                    )

                for class_id in placement_class_ids:
                    if (class_id, ts_id) not in reduced_tail_span_by_class_slot:
                        class_occupied.add((class_id, ts_id))
                if teacher_ids and not any(
                    (class_id, ts_id) in reduced_tail_span_by_class_slot for class_id in placement_class_ids
                ):
                    for teacher_id in teacher_ids:
                        teacher_occupied.add((teacher_id, ts_id))
                        teacher_day_count_staged[(teacher_id, timeslots_by_id[ts_id].day)] += 1

                units_placed += timeslot_units_by_id.get(ts_id, 1)
                _increment_room_slot_usage(subject.id, ts_id, (week_label or "base"))
                for class_id in placement_class_ids:
                    class_day_load_units[(class_id, timeslots_by_id[ts_id].day)] += timeslot_units_by_id.get(ts_id, 1)
                    class_week_units[class_id] += timeslot_units_by_id.get(ts_id, 1)
                    class_periods_by_day[(class_id, timeslots_by_id[ts_id].day)].add(timeslots_by_id[ts_id].period)
                if not fill_all_block_slots and units_placed >= required_units:
                    break

    # Step 2: meetings lock teacher availability for the rest of planning.
    for teacher_id, slot_ids in teacher_meeting_unavailable.items():
        for ts_id in slot_ids:
            teacher_occupied.add((teacher_id, ts_id))

    # Step 3: place all remaining subjects in currently available slots.
    remaining_subjects = [s for s in data.subjects if s.id not in block_subject_ids]
    remaining_subject_ids: Set[str] = {s.id for s in remaining_subjects}

    link_members_by_group_id: Dict[str, List[str]] = defaultdict(list)
    for subject in remaining_subjects:
        group_id = _subject_link_group_id(subject)
        if not group_id:
            continue
        if subject.subject_type != "fellesfag" or len(subject.class_ids or []) != 1:
            continue
        link_members_by_group_id[group_id].append(subject.id)

    for group_id, member_ids in list(link_members_by_group_id.items()):
        unique_ids = [sid for sid in dict.fromkeys(member_ids) if sid in remaining_subject_ids]
        if len(unique_ids) < 2:
            del link_members_by_group_id[group_id]
            continue
        link_members_by_group_id[group_id] = sorted(unique_ids)

    link_leader_by_group_id: Dict[str, str] = {
        group_id: member_ids[0]
        for group_id, member_ids in link_members_by_group_id.items()
        if member_ids
    }
    link_group_by_subject_id: Dict[str, str] = {}
    link_leader_by_subject_id: Dict[str, str] = {}
    link_followers_by_leader_id: Dict[str, List[str]] = defaultdict(list)
    for group_id, member_ids in link_members_by_group_id.items():
        leader_id = link_leader_by_group_id[group_id]
        for subject_id in member_ids:
            link_group_by_subject_id[subject_id] = group_id
            link_leader_by_subject_id[subject_id] = leader_id
            if subject_id != leader_id:
                link_followers_by_leader_id[leader_id].append(subject_id)

    def _required_units_for_subject(subject: Subject) -> int:
        has_week_override = bool(week_unit_overrides is not None and subject.id in week_unit_overrides)
        week_sessions = (
            week_unit_overrides.get(subject.id, subject.sessions_per_week)
            if week_unit_overrides
            else subject.sessions_per_week
        )
        if has_week_override:
            return max(0, int(week_sessions or 0))
        return max(1, int(week_sessions or 1))

    def _initial_subject_flex(subject: Subject) -> Tuple[int, int, int, int]:
        teacher_ids_local = subject_effective_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
        allowed_slots_local = _compute_allowed_timeslots(
            subject,
            all_timeslot_ids,
            block_to_timeslots,
            timeslots_by_id,
        )

        for tid in teacher_ids_local:
            if tid in teachers_by_id:
                allowed_slots_local -= set(teachers_by_id[tid].unavailable_timeslots)
                allowed_slots_local -= teacher_meeting_unavailable.get(tid, set())

        is_nv3 = _is_norsk_vg3_subject(subject)
        feasible_count = 0
        feasible_days: Set[str] = set()
        feasible_capacity_units = 0
        available_by_day_period: Dict[str, Set[int]] = defaultdict(set)
        planning_week_key_local = week_label or "base"
        for ts_id in allowed_slots_local:
            if not _room_capacity_available(subject, ts_id, planning_week_key_local):
                continue
            if any((tid, ts_id) in teacher_occupied for tid in teacher_ids_local):
                continue
            if any((cid, ts_id) in class_occupied for cid in subject.class_ids):
                continue
            ts = timeslots_by_id[ts_id]
            feasible_count += 1
            feasible_days.add(ts.day)
            feasible_capacity_units += timeslot_units_by_id.get(ts_id, 1)
            if is_nv3:
                available_by_day_period[ts.day].add(ts.period)

        if is_nv3:
            # Norsk vg3 requires adjacent period pairs ({1,2} or {3,4}).
            # Recompute effective capacity as available-pair-count x2 so the
            # MRV sort correctly places these constrained subjects early.
            pair_capacity = 0
            for _day_periods in available_by_day_period.values():
                if 1 in _day_periods and 2 in _day_periods:
                    pair_capacity += 2
                if 3 in _day_periods and 4 in _day_periods:
                    pair_capacity += 2
            feasible_capacity_units = pair_capacity

        required_units_local = _required_units_for_subject(subject)
        slack_units = feasible_capacity_units - required_units_local

        return feasible_count, len(feasible_days), feasible_capacity_units, slack_units

    subject_flex_by_id: Dict[str, Tuple[int, int]] = {
        s.id: _initial_subject_flex(s)
        for s in remaining_subjects
    }

    remaining_subjects.sort(
        key=lambda s: (
            (0 if s.id in partial_subject_ids else 1)
            if partial_subject_priority == "first"
            else (1 if s.id in partial_subject_ids else 0),
            subject_flex_by_id.get(s.id, (10_000, 10_000, 10_000, 10_000))[3],
            (
                0
                if (
                    s.id in sports_only_subject_ids
                    and subject_flex_by_id.get(s.id, (10_000, 10_000, 10_000, 10_000))[3] <= 2
                )
                else 1
            ),
            subject_flex_by_id.get(s.id, (10_000, 10_000, 10_000, 10_000))[0],
            subject_flex_by_id.get(s.id, (10_000, 10_000, 10_000, 10_000))[1],
            subject_rank.get(s.id, 10_000),
            -_required_units_for_subject(s),
            s.name.lower(),
        )
    )

    initial_order_rank: Dict[str, int] = {subject.id: idx for idx, subject in enumerate(remaining_subjects)}
    remaining_subject_by_id: Dict[str, Subject] = {subject.id: subject for subject in remaining_subjects}
    ordered_remaining_subjects: List[Subject] = []
    added_subject_ids: Set[str] = set()
    for subject in remaining_subjects:
        if subject.id in added_subject_ids:
            continue
        group_id = link_group_by_subject_id.get(subject.id, "")
        if not group_id:
            ordered_remaining_subjects.append(subject)
            added_subject_ids.add(subject.id)
            continue

        leader_id = link_leader_by_group_id.get(group_id, "")
        if not leader_id:
            ordered_remaining_subjects.append(subject)
            added_subject_ids.add(subject.id)
            continue

        member_ids = sorted(
            link_members_by_group_id.get(group_id, []),
            key=lambda sid: (0 if sid == leader_id else 1, initial_order_rank.get(sid, 10_000)),
        )
        for member_id in member_ids:
            if member_id in added_subject_ids:
                continue
            linked_subject = remaining_subject_by_id.get(member_id)
            if not linked_subject:
                continue
            ordered_remaining_subjects.append(linked_subject)
            added_subject_ids.add(member_id)

    remaining_subjects = ordered_remaining_subjects

    subject_allowed_slots_without_occupancy: Dict[str, Set[str]] = {}
    for subject in remaining_subjects:
        subject_allowed = _compute_allowed_timeslots(subject, all_timeslot_ids, block_to_timeslots, timeslots_by_id)
        teacher_ids = subject_effective_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
        for teacher_id in teacher_ids:
            if teacher_id in teachers_by_id:
                subject_allowed -= set(teachers_by_id[teacher_id].unavailable_timeslots)
                subject_allowed -= teacher_meeting_unavailable.get(teacher_id, set())
        subject_allowed_slots_without_occupancy[subject.id] = subject_allowed

    def _try_open_room_capacity_for_locked_slot(
        target_subject: Subject,
        target_slot_id: str,
        week_key: str,
        protected_subject_ids: Set[str] | None = None,
    ) -> bool:
        if _room_capacity_available(target_subject, target_slot_id, week_key):
            return True

        protected_ids = set(protected_subject_ids or set())
        target_is_sports = target_subject.id in sports_only_subject_ids

        for existing_item in schedule_items:
            if (existing_item.week_type or "base") != week_key:
                continue
            if existing_item.timeslot_id != target_slot_id:
                continue

            existing_subject = subjects_by_id.get(existing_item.subject_id)
            if not existing_subject:
                continue
            if existing_subject.id in protected_ids:
                continue
            if existing_subject.id in block_subject_ids:
                continue
            if existing_subject.id in link_group_by_subject_id:
                continue
            if existing_subject.force_place and _get_forced_ts_ids(existing_subject):
                continue
            if existing_item.start_time and existing_item.end_time:
                continue

            existing_is_sports = existing_subject.id in sports_only_subject_ids
            if existing_is_sports != target_is_sports:
                continue

            existing_teacher_ids = subject_effective_teacher_ids.get(
                existing_subject.id,
                _subject_teacher_ids(existing_subject),
            )
            existing_allowed_slots = sorted(
                list(subject_allowed_slots_without_occupancy.get(existing_subject.id, set())),
                key=_slot_sort_key,
            )
            if not existing_allowed_slots:
                continue

            old_slot_id = existing_item.timeslot_id
            old_day = existing_item.day
            old_period = existing_item.period
            existing_units = _item_units(existing_item, timeslot_units_by_id)

            for alt_slot_id in existing_allowed_slots:
                if alt_slot_id == old_slot_id:
                    continue
                if not _room_capacity_available(existing_subject, alt_slot_id, week_key):
                    continue

                for class_id in existing_subject.class_ids:
                    class_occupied.discard((class_id, old_slot_id))
                for teacher_id in existing_teacher_ids:
                    teacher_occupied.discard((teacher_id, old_slot_id))

                alt_conflict = False
                if any((teacher_id, alt_slot_id) in teacher_occupied for teacher_id in existing_teacher_ids):
                    alt_conflict = True
                if any((class_id, alt_slot_id) in class_occupied for class_id in existing_subject.class_ids):
                    alt_conflict = True

                if alt_conflict:
                    for class_id in existing_subject.class_ids:
                        class_occupied.add((class_id, old_slot_id))
                    for teacher_id in existing_teacher_ids:
                        teacher_occupied.add((teacher_id, old_slot_id))
                    continue

                alt_slot = timeslots_by_id[alt_slot_id]
                existing_item.timeslot_id = alt_slot_id
                existing_item.day = alt_slot.day
                existing_item.period = alt_slot.period
                existing_item.start_time = None
                existing_item.end_time = None

                for class_id in existing_subject.class_ids:
                    class_occupied.add((class_id, alt_slot_id))
                for teacher_id in existing_teacher_ids:
                    teacher_occupied.add((teacher_id, alt_slot_id))

                for class_id in existing_subject.class_ids:
                    class_day_load_units[(class_id, old_day)] -= existing_units
                    class_day_load_units[(class_id, alt_slot.day)] += existing_units

                _decrement_room_slot_usage(existing_subject.id, old_slot_id, week_key)
                _increment_room_slot_usage(existing_subject.id, alt_slot_id, week_key)

                if _room_capacity_available(target_subject, target_slot_id, week_key):
                    _solver_log(
                        f"[LINK-ROOM-RELOCATE] moved {existing_subject.id} {old_slot_id}->{alt_slot_id} "
                        f"to free {target_subject.id} in week {week_key}"
                    )
                    return True

                # Revert if relocation did not free enough capacity.
                _decrement_room_slot_usage(existing_subject.id, alt_slot_id, week_key)
                _increment_room_slot_usage(existing_subject.id, old_slot_id, week_key)
                for class_id in existing_subject.class_ids:
                    class_occupied.discard((class_id, alt_slot_id))
                for teacher_id in existing_teacher_ids:
                    teacher_occupied.discard((teacher_id, alt_slot_id))
                for class_id in existing_subject.class_ids:
                    class_occupied.add((class_id, old_slot_id))
                for teacher_id in existing_teacher_ids:
                    teacher_occupied.add((teacher_id, old_slot_id))
                for class_id in existing_subject.class_ids:
                    class_day_load_units[(class_id, alt_slot.day)] -= existing_units
                    class_day_load_units[(class_id, old_day)] += existing_units
                old_slot = timeslots_by_id[old_slot_id]
                existing_item.timeslot_id = old_slot_id
                existing_item.day = old_slot.day
                existing_item.period = old_period
                existing_item.start_time = None
                existing_item.end_time = None

        return False

    seeded_boundary_count_by_subject: Dict[str, int] = defaultdict(int)
    seeded_first_boundary_count_by_subject: Dict[str, int] = defaultdict(int)
    seeded_last_boundary_count_by_subject: Dict[str, int] = defaultdict(int)
    for existing_item in schedule_items:
        min_p, max_p = day_period_bounds.get(existing_item.day, (existing_item.period, existing_item.period))
        if existing_item.period == min_p or existing_item.period == max_p:
            seeded_boundary_count_by_subject[existing_item.subject_id] += 1
        if existing_item.period == min_p:
            seeded_first_boundary_count_by_subject[existing_item.subject_id] += 1
        if existing_item.period == max_p:
            seeded_last_boundary_count_by_subject[existing_item.subject_id] += 1

    for subject in remaining_subjects:
        if _deadline_exceeded():
            return _partial_infeasible_response("Schedule generation timed out during remaining-subject planning.")
        teacher_ids = subject_effective_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
        primary_teacher_id = teacher_ids[0] if teacher_ids else ""
        is_norsk_vg3 = _is_norsk_vg3_subject(subject)
        is_matematikk = "matematikk" in (subject.name or "").lower()
        required_units = _required_units_for_subject(subject)
        subject_requires_odd_units = (required_units % 2) == 1
        allowed_slots = set(subject_allowed_slots_without_occupancy.get(subject.id, set()))

        if required_units == 0:
            continue

        candidate_slots = sorted(allowed_slots, key=_slot_sort_key)
        has_thursday_candidate = any(
            (timeslots_by_id[ts_id].day or "").lower() == "thursday"
            for ts_id in candidate_slots
        )
        units_placed = seeded_units_by_subject.get(subject.id, 0)

        linked_group_id = link_group_by_subject_id.get(subject.id, "")
        linked_leader_id = link_leader_by_subject_id.get(subject.id, "")
        is_linked_follower = bool(linked_group_id and linked_leader_id and linked_leader_id != subject.id)
        planning_week_key = week_label or "base"

        if is_linked_follower:
            linked_leader_items = sorted(
                [
                    item
                    for item in schedule_items
                    if item.subject_id == linked_leader_id and (item.week_type or "base") == planning_week_key
                ],
                key=lambda item: (item.day, item.period, item.timeslot_id),
            )

            leader_required_units = sum(_item_units(item, timeslot_units_by_id) for item in linked_leader_items)
            if leader_required_units != required_units:
                return _partial_infeasible_response(
                    f"Linked subject '{subject.name}' ({subject.id}) requires {required_units}u, "
                    f"but linked leader ({linked_leader_id}) is scheduled for {leader_required_units}u in week {planning_week_key}."
                )

            existing_linked_items = sorted(
                [
                    item
                    for item in schedule_items
                    if item.subject_id == subject.id and (item.week_type or "base") == planning_week_key
                ],
                key=lambda item: (item.day, item.period, item.timeslot_id),
            )
            existing_counts: Counter[Tuple[str, int, str]] = Counter(
                (item.timeslot_id, _item_units(item, timeslot_units_by_id), item.day)
                for item in existing_linked_items
            )
            leader_counts: Counter[Tuple[str, int, str]] = Counter(
                (item.timeslot_id, _item_units(item, timeslot_units_by_id), item.day)
                for item in linked_leader_items
            )
            for signature, count in existing_counts.items():
                if count > leader_counts.get(signature, 0):
                    return _partial_infeasible_response(
                        f"Linked subject '{subject.name}' ({subject.id}) has seeded placements that cannot match "
                        f"linked leader ({linked_leader_id}) in week {planning_week_key}."
                    )

            for leader_item in linked_leader_items:
                signature = (leader_item.timeslot_id, _item_units(leader_item, timeslot_units_by_id), leader_item.day)
                if existing_counts.get(signature, 0) > 0:
                    existing_counts[signature] -= 1
                    continue

                linked_slot_id = leader_item.timeslot_id
                if linked_slot_id not in allowed_slots:
                    return _partial_infeasible_response(
                        f"Linked subject '{subject.name}' ({subject.id}) cannot use slot {linked_slot_id} "
                        f"required by its link group ({linked_group_id})."
                    )
                if not _room_capacity_available(subject, linked_slot_id, planning_week_key):
                    _try_open_room_capacity_for_locked_slot(
                        subject,
                        linked_slot_id,
                        planning_week_key,
                        protected_subject_ids={subject.id, linked_leader_id},
                    )
                if not _room_capacity_available(subject, linked_slot_id, planning_week_key):
                    return _partial_infeasible_response(
                        f"Linked subject '{subject.name}' ({subject.id}) cannot use slot {linked_slot_id} "
                        f"because no compatible room is available in week {planning_week_key}."
                    )
                if any((teacher_id, linked_slot_id) in teacher_occupied for teacher_id in teacher_ids):
                    return _partial_infeasible_response(
                        f"Linked subject '{subject.name}' ({subject.id}) conflicts with teacher occupancy "
                        f"at slot {linked_slot_id}."
                    )
                if any((class_id, linked_slot_id) in class_occupied for class_id in subject.class_ids):
                    return _partial_infeasible_response(
                        f"Linked subject '{subject.name}' ({subject.id}) conflicts with class occupancy "
                        f"at slot {linked_slot_id}."
                    )

                linked_slot = timeslots_by_id[linked_slot_id]
                placed_units = _item_units(leader_item, timeslot_units_by_id)
                schedule_items.append(
                    ScheduledItem(
                        subject_id=subject.id,
                        subject_name=subject.name,
                        teacher_id=primary_teacher_id,
                        teacher_ids=teacher_ids,
                        class_ids=subject.class_ids,
                        timeslot_id=linked_slot_id,
                        day=linked_slot.day,
                        period=linked_slot.period,
                        start_time=leader_item.start_time,
                        end_time=leader_item.end_time,
                        week_type=week_label,
                        room_id=subject_to_room.get(subject.id),
                    )
                )

                for class_id in subject.class_ids:
                    class_occupied.add((class_id, linked_slot_id))
                    class_day_load_units[(class_id, linked_slot.day)] += placed_units
                    class_week_units[class_id] += placed_units
                    class_periods_by_day[(class_id, linked_slot.day)].add(linked_slot.period)
                for teacher_id in teacher_ids:
                    teacher_occupied.add((teacher_id, linked_slot_id))
                    teacher_day_count_staged[(teacher_id, linked_slot.day)] += 1
                _increment_room_slot_usage(subject.id, linked_slot_id, planning_week_key)

                units_placed += placed_units

            continue

        subject_days_used: Set[str] = set(seeded_days_by_subject.get(subject.id, set()))
        max_units_by_day: Dict[str, int] = {}
        for ts_id in candidate_slots:
            ts_day = timeslots_by_id[ts_id].day
            max_units_by_day[ts_day] = max(max_units_by_day.get(ts_day, 0), timeslot_units_by_id.get(ts_id, 1))
        strict_day_capacity = sum(max_units_by_day.values())
        allow_same_day_if_needed = strict_day_capacity < required_units
        enforce_unique_day = not is_norsk_vg3
        subject_boundary_count = seeded_boundary_count_by_subject.get(subject.id, 0)
        subject_first_boundary_count = seeded_first_boundary_count_by_subject.get(subject.id, 0)
        subject_last_boundary_count = seeded_last_boundary_count_by_subject.get(subject.id, 0)

        subject_periods_by_day: Dict[str, Set[int]] = defaultdict(set)
        for existing_item in schedule_items:
            if existing_item.subject_id == subject.id:
                subject_periods_by_day[existing_item.day].add(existing_item.period)
        relocation_attempts_used = 0

        def _try_relocate_conflict_for_sports(target_slots: List[str], enforce_unique_day_now: bool) -> bool:
            # Sports subjects are capacity-constrained and should get first claim on compatible windows.
            if subject.id not in sports_only_subject_ids:
                return False
            if relocation_attempts_used >= 2:
                return False

            for ts_id in target_slots:
                if _deadline_exceeded():
                    return False
                ts = timeslots_by_id[ts_id]
                if enforce_unique_day_now and ts.day in subject_days_used:
                    continue
                if not _room_capacity_available(subject, ts_id, planning_week_key):
                    continue

                blocking_indexes: List[int] = []
                for idx, existing_item in enumerate(schedule_items):
                    if _deadline_exceeded():
                        return False
                    if (existing_item.week_type or "base") != planning_week_key:
                        continue
                    if existing_item.timeslot_id != ts_id:
                        continue

                    class_conflict = bool(set(existing_item.class_ids or []) & set(subject.class_ids or []))
                    teacher_conflict = bool(set(_scheduled_item_teacher_ids(existing_item)) & set(teacher_ids or []))
                    if class_conflict or teacher_conflict:
                        blocking_indexes.append(idx)

                if len(blocking_indexes) != 1:
                    continue

                blocker_idx = blocking_indexes[0]
                blocker_item = schedule_items[blocker_idx]
                blocker_subject = subjects_by_id.get(blocker_item.subject_id)
                if not blocker_subject:
                    continue
                if blocker_subject.id in sports_only_subject_ids:
                    continue
                if blocker_subject.id in block_subject_ids:
                    continue
                if blocker_subject.id in link_group_by_subject_id:
                    continue
                if blocker_item.start_time and blocker_item.end_time:
                    continue

                blocker_teacher_ids = subject_effective_teacher_ids.get(
                    blocker_subject.id,
                    _subject_teacher_ids(blocker_subject),
                )
                blocker_allowed = sorted(
                    list(subject_allowed_slots_without_occupancy.get(blocker_subject.id, set())),
                    key=_slot_sort_key,
                )
                blocker_units = _item_units(blocker_item, timeslot_units_by_id)

                for alt_ts_id in blocker_allowed:
                    if _deadline_exceeded():
                        return False
                    if alt_ts_id == ts_id:
                        continue
                    if not _room_capacity_available(blocker_subject, alt_ts_id, planning_week_key):
                        continue

                    blocker_old_slot_id = blocker_item.timeslot_id
                    old_day = blocker_item.day
                    old_period = blocker_item.period

                    for class_id in blocker_subject.class_ids:
                        class_occupied.discard((class_id, blocker_old_slot_id))
                    for teacher_id in blocker_teacher_ids:
                        teacher_occupied.discard((teacher_id, blocker_old_slot_id))

                    alt_conflict = False
                    if any((teacher_id, alt_ts_id) in teacher_occupied for teacher_id in blocker_teacher_ids):
                        alt_conflict = True
                    if any((class_id, alt_ts_id) in class_occupied for class_id in blocker_subject.class_ids):
                        alt_conflict = True

                    if alt_conflict:
                        for class_id in blocker_subject.class_ids:
                            class_occupied.add((class_id, blocker_old_slot_id))
                        for teacher_id in blocker_teacher_ids:
                            teacher_occupied.add((teacher_id, blocker_old_slot_id))
                        continue

                    alt_slot = timeslots_by_id[alt_ts_id]

                    blocker_item.timeslot_id = alt_ts_id
                    blocker_item.day = alt_slot.day
                    blocker_item.period = alt_slot.period
                    blocker_item.start_time = None
                    blocker_item.end_time = None

                    for class_id in blocker_subject.class_ids:
                        class_occupied.add((class_id, alt_ts_id))
                    for teacher_id in blocker_teacher_ids:
                        teacher_occupied.add((teacher_id, alt_ts_id))

                    for class_id in blocker_subject.class_ids:
                        class_day_load_units[(class_id, old_day)] -= blocker_units
                        class_day_load_units[(class_id, alt_slot.day)] += blocker_units
                        if old_day != alt_slot.day:
                            class_periods_by_day[(class_id, old_day)].discard(old_period)
                            class_periods_by_day[(class_id, alt_slot.day)].add(alt_slot.period)
                    for teacher_id in blocker_teacher_ids:
                        if old_day != alt_slot.day:
                            teacher_day_count_staged[(teacher_id, old_day)] = max(
                                0, teacher_day_count_staged[(teacher_id, old_day)] - 1
                            )
                            teacher_day_count_staged[(teacher_id, alt_slot.day)] += 1
                    _decrement_room_slot_usage(blocker_subject.id, blocker_old_slot_id, planning_week_key)
                    _increment_room_slot_usage(blocker_subject.id, alt_ts_id, planning_week_key)

                    _solver_log(
                        f"[SPORTS-RELOCATE] moved {blocker_subject.id} {blocker_old_slot_id}->{alt_ts_id} "
                        f"to open {subject.id} in week {planning_week_key}"
                    )
                    return True

            return False

        def _has_norsk_target_pair() -> bool:
            for periods in subject_periods_by_day.values():
                if 1 in periods and 2 in periods:
                    return True
                if 3 in periods and 4 in periods:
                    return True
                if 2 in periods and 3 in periods:
                    return True
            return False

        while units_placed < required_units:
            if _deadline_exceeded():
                return _partial_infeasible_response(
                    f"Schedule generation timed out while placing subject '{subject.name}' ({subject.id})."
                )
            remaining_units = required_units - units_placed
            prefer_single_unit_first = (
                week_label == "A"
                and subject.id in partial_subject_ids
                and (remaining_units % 2) == 1
            )

            preferred_slot_union: Set[str] = set()
            if cross_week_preferred_slots_by_subject:
                preferred_slot_union |= cross_week_preferred_slots_by_subject.get(subject.id, set())
            if not preferred_slot_union and cross_week_preferred_slots_by_class and subject.class_ids:
                for class_id in subject.class_ids:
                    preferred_slot_union |= cross_week_preferred_slots_by_class.get(class_id, set())

            slot_passes: List[List[str]] = []
            if preferred_slot_union:
                preferred_slots = [ts_id for ts_id in candidate_slots if ts_id in preferred_slot_union]
                if preferred_slots:
                    slot_passes.append(preferred_slots)
            slot_passes.append(candidate_slots)

            feasible_candidates: List[Tuple[Tuple[int, int, int, int, str, int], str, str | None, str | None, int]] = []

            for slot_candidates in slot_passes:
                if _deadline_exceeded():
                    return _partial_infeasible_response(
                        f"Schedule generation timed out while evaluating candidates for '{subject.name}' ({subject.id})."
                    )
                feasible_candidates = []
                for ts_id in slot_candidates:
                    if _deadline_exceeded():
                        return _partial_infeasible_response(
                            f"Schedule generation timed out while scoring slots for '{subject.name}' ({subject.id})."
                        )
                    if not _room_capacity_available(subject, ts_id, planning_week_key):
                        continue
                    if any((teacher_id, ts_id) in teacher_occupied for teacher_id in teacher_ids):
                        continue
                    if any((class_id, ts_id) in class_occupied for class_id in subject.class_ids):
                        continue

                    if subject.id in link_followers_by_leader_id:
                        linked_follower_ids = link_followers_by_leader_id.get(subject.id, [])
                        linked_slot_valid = True
                        for follower_id in linked_follower_ids:
                            follower_subject = subjects_by_id.get(follower_id)
                            if not follower_subject:
                                continue
                            follower_allowed_slots = subject_allowed_slots_without_occupancy.get(follower_id, set())
                            if ts_id not in follower_allowed_slots:
                                linked_slot_valid = False
                                break
                            if not _room_capacity_available(follower_subject, ts_id, planning_week_key):
                                _try_open_room_capacity_for_locked_slot(
                                    follower_subject,
                                    ts_id,
                                    planning_week_key,
                                    protected_subject_ids={subject.id, follower_id},
                                )
                                if not _room_capacity_available(follower_subject, ts_id, planning_week_key):
                                    linked_slot_valid = False
                                    break

                            follower_teacher_ids = subject_effective_teacher_ids.get(
                                follower_id,
                                _subject_teacher_ids(follower_subject),
                            )
                            if any((teacher_id, ts_id) in teacher_occupied for teacher_id in follower_teacher_ids):
                                linked_slot_valid = False
                                break
                            if any((class_id, ts_id) in class_occupied for class_id in follower_subject.class_ids):
                                linked_slot_valid = False
                                break

                        if not linked_slot_valid:
                            continue

                    ts = timeslots_by_id[ts_id]
                    if enforce_unique_day and ts.day in subject_days_used:
                        continue
                    if is_norsk_vg3 and ts.day in subject_days_used:
                        # Hard rules for Norsk vg3 same-day placement:
                        # 1) At most 2 sessions per day.
                        # 2) If one session already exists on this day, the new
                        #    session must be exactly the adjacent partner period
                        #    (pair {1,2} or {3,4} only — no cross-break pairings).
                        _norsk_day_periods = subject_periods_by_day.get(ts.day, set())
                        if len(_norsk_day_periods) >= 2:
                            continue  # Already at max 2 sessions for this day
                        if len(_norsk_day_periods) == 1:
                            _existing_period = next(iter(_norsk_day_periods))
                            _adjacent_map = {1: 2, 2: 1, 3: 4, 4: 3}
                            _required_adj = _adjacent_map.get(_existing_period)
                            if _required_adj is None or ts.period != _required_adj:
                                continue  # Non-adjacent — not allowed
                    if is_norsk_vg3:
                        same_day_repeat_penalty = 1 if ts.day in subject_days_used else 0
                        if not _has_norsk_target_pair():
                            same_day_repeat_penalty = 0 if ts.day in subject_days_used else 1
                    else:
                        same_day_repeat_penalty = 1 if ts.day in subject_days_used else 0

                    thursday_math_penalty = 0
                    if is_matematikk and has_thursday_candidate:
                        has_thursday_already = any((day or "").lower() == "thursday" for day in subject_days_used)
                        if not has_thursday_already:
                            thursday_math_penalty = 0 if (ts.day or "").lower() == "thursday" else 1

                    reduced_spans = {
                        reduced_tail_span_by_class_slot[(class_id, ts_id)]
                        for class_id in subject.class_ids
                        if (class_id, ts_id) in reduced_tail_span_by_class_slot
                    }
                    has_partial_tail = len(reduced_spans) > 0
                    if has_partial_tail:
                        # Only allow reduced-tail placement when all classes for this subject
                        # share the same reduced span.
                        if len(reduced_spans) != 1 or len(subject.class_ids) != sum(
                            1 for class_id in subject.class_ids if (class_id, ts_id) in reduced_tail_span_by_class_slot
                        ):
                            continue

                        # Partial 45-minute spillover slots are only meaningful for
                        # subjects with odd weekly unit totals, and only when the
                        # remaining required units are odd.
                        if not subject_requires_odd_units or (remaining_units % 2) == 0:
                            continue

                    custom_start: str | None = None
                    custom_end: str | None = None
                    units_for_placement = timeslot_units_by_id.get(ts_id, 1)
                    if has_partial_tail:
                        custom_start, custom_end = next(iter(reduced_spans))
                        units_for_placement = 1

                    # Guard against immediate dead-ends for this subject:
                    # after choosing this slot, the remaining currently free slots
                    # must still be able to satisfy the remaining required units.
                    remaining_capacity_after = 0
                    for other_ts_id in candidate_slots:
                        if other_ts_id == ts_id:
                            continue
                        if not _room_capacity_available(subject, other_ts_id, planning_week_key):
                            continue
                        if any((teacher_id, other_ts_id) in teacher_occupied for teacher_id in teacher_ids):
                            continue
                        if any((class_id, other_ts_id) in class_occupied for class_id in subject.class_ids):
                            continue
                        if enforce_unique_day and timeslots_by_id[other_ts_id].day in subject_days_used:
                            continue

                        other_reduced_spans = {
                            reduced_tail_span_by_class_slot[(class_id, other_ts_id)]
                            for class_id in subject.class_ids
                            if (class_id, other_ts_id) in reduced_tail_span_by_class_slot
                        }
                        other_has_partial_tail = len(other_reduced_spans) > 0
                        if other_has_partial_tail:
                            if len(other_reduced_spans) != 1 or len(subject.class_ids) != sum(
                                1 for class_id in subject.class_ids if (class_id, other_ts_id) in reduced_tail_span_by_class_slot
                            ):
                                continue
                            if not subject_requires_odd_units:
                                continue
                            remaining_capacity_after += 1
                            continue

                        remaining_capacity_after += timeslot_units_by_id.get(other_ts_id, 1)

                    if remaining_capacity_after < (remaining_units - units_for_placement):
                        continue

                    would_overshoot = 1 if units_for_placement > remaining_units else 0
                    # Excluded-from-generation slots that a subject is explicitly allowed to
                    # use via generation_allowed_class_ids are still strongly deprioritised —
                    # the solver should only place there when no normal slot is available.
                    excluded_slot_penalty = 5 if getattr(ts, "excluded_from_generation", False) else 0
                    exact_fit_penalty = 0 if units_for_placement == remaining_units else 1
                    single_unit_penalty = 0
                    if prefer_single_unit_first:
                        single_unit_penalty = 0 if units_for_placement == 1 else 1
                    odd_tail_priority_penalty = 0
                    if subject_requires_odd_units and (remaining_units % 2) == 1:
                        odd_tail_priority_penalty = 0 if has_partial_tail else 1

                    cross_week_pair_penalty = 0
                    if preferred_slot_union and ts_id not in preferred_slot_union:
                        cross_week_pair_penalty = 1

                    day_load = 0
                    if subject.class_ids:
                        day_load = sum(class_day_load_units[(class_id, ts.day)] for class_id in subject.class_ids)

                    min_p, max_p = day_period_bounds.get(ts.day, (ts.period, ts.period))
                    boundary_penalty = 1 if ts.period in {min_p, max_p} else 0
                    boundary_repeat_penalty = subject_boundary_count if boundary_penalty else 0
                    first_slot_repeat_penalty = subject_first_boundary_count if ts.period == min_p else 0
                    last_slot_repeat_penalty = subject_last_boundary_count if ts.period == max_p else 0

                    class_week_balance_penalty = 0
                    if target_class_units and subject.class_ids:
                        for class_id in subject.class_ids:
                            target_units = target_class_units.get(class_id)
                            if target_units is None:
                                continue
                            before = abs(class_week_units.get(class_id, 0) - target_units)
                            after = abs((class_week_units.get(class_id, 0) + units_for_placement) - target_units)
                            # Prefer placements that move this class closer to its A/B target.
                            class_week_balance_penalty += max(0, after - before)

                    norsk_pair_penalty = 0
                    norsk_pair_setup_penalty = 0
                    if is_norsk_vg3 and not _has_norsk_target_pair():
                        day_periods = subject_periods_by_day.get(ts.day, set())
                        completes_preferred_pair = (
                            (ts.period == 1 and 2 in day_periods)
                            or (ts.period == 2 and 1 in day_periods)
                            or (ts.period == 3 and 4 in day_periods)
                            or (ts.period == 4 and 3 in day_periods)
                        )
                        completes_fallback_pair = (
                            (ts.period == 2 and 3 in day_periods)
                            or (ts.period == 3 and 2 in day_periods)
                        )
                        if completes_preferred_pair:
                            norsk_pair_penalty = 0
                        elif completes_fallback_pair:
                            norsk_pair_penalty = 1
                        else:
                            norsk_pair_penalty = 2
                        norsk_pair_setup_penalty = 0 if ts.period in {1, 2, 3, 4} else 1

                    # Avoid giving a teacher a 4th (or more) session on the same day.
                    # Count how many extra sessions beyond 3 each teacher would accumulate;
                    # this makes the penalty graded so a 5th session is worse than a 4th.
                    teacher_four_session_penalty = sum(
                        max(0, teacher_day_count_staged.get((tid, ts.day), 0) - 2)
                        for tid in teacher_ids
                    ) if teacher_ids else 0

                    # Soft preference: avoid creating gaps for classes within the same day.
                    # Weighted by class year (younger = higher weight).
                    class_gap_penalty = 0
                    if subject.class_ids:
                        valid_periods_today = day_valid_periods.get(ts.day, set())
                        for class_id in subject.class_ids:
                            existing_ps = class_periods_by_day.get((class_id, ts.day), set())
                            if existing_ps and valid_periods_today:
                                all_ps = existing_ps | {ts.period}
                                min_p_gap = min(all_ps)
                                max_p_gap = max(all_ps)
                                gap_count = sum(
                                    1 for p in range(min_p_gap + 1, max_p_gap)
                                    if p not in all_ps and p in valid_periods_today
                                )
                                class_gap_penalty += gap_count * _class_year_gap_weight(class_id) * 15

                    score = (
                        would_overshoot,
                        excluded_slot_penalty,
                        teacher_four_session_penalty,
                        norsk_pair_penalty,
                        norsk_pair_setup_penalty,
                        same_day_repeat_penalty,
                        class_gap_penalty,
                        thursday_math_penalty,
                        single_unit_penalty,
                        odd_tail_priority_penalty,
                        exact_fit_penalty,
                        class_week_balance_penalty,
                        cross_week_pair_penalty,
                        first_slot_repeat_penalty,
                        last_slot_repeat_penalty,
                        boundary_penalty,
                        boundary_repeat_penalty,
                        day_load,
                        ts.day,
                        ts.period,
                    )
                    feasible_candidates.append((score, ts_id, custom_start, custom_end, units_for_placement))

                if feasible_candidates:
                    break

            if not feasible_candidates:
                if _try_relocate_conflict_for_sports(candidate_slots, enforce_unique_day):
                    relocation_attempts_used += 1
                    continue
                if enforce_unique_day:
                    # If strict one-per-day placement gets stuck, relax for this subject.
                    # same_day_repeat_penalty keeps this as a fallback preference.
                    enforce_unique_day = False
                    continue
                break

            feasible_candidates.sort(key=lambda x: x[0])
            _, chosen_ts_id, chosen_start, chosen_end, chosen_units = feasible_candidates[0]
            chosen_ts = timeslots_by_id[chosen_ts_id]

            schedule_items.append(
                ScheduledItem(
                    subject_id=subject.id,
                    subject_name=subject.name,
                    teacher_id=primary_teacher_id,
                    teacher_ids=teacher_ids,
                    class_ids=subject.class_ids,
                    timeslot_id=chosen_ts_id,
                    day=chosen_ts.day,
                    period=chosen_ts.period,
                    start_time=chosen_start,
                    end_time=chosen_end,
                    week_type=week_label,
                    room_id=subject_to_room.get(subject.id),
                )
            )

            for class_id in subject.class_ids:
                class_occupied.add((class_id, chosen_ts_id))
                class_day_load_units[(class_id, chosen_ts.day)] += chosen_units
                class_week_units[class_id] += chosen_units
                class_periods_by_day[(class_id, chosen_ts.day)].add(chosen_ts.period)
            for teacher_id in teacher_ids:
                teacher_occupied.add((teacher_id, chosen_ts_id))
                teacher_day_count_staged[(teacher_id, chosen_ts.day)] += 1
            _increment_room_slot_usage(subject.id, chosen_ts_id, planning_week_key)

            subject_days_used.add(chosen_ts.day)
            subject_periods_by_day[chosen_ts.day].add(chosen_ts.period)
            if _is_boundary_period(chosen_ts.day, chosen_ts.period):
                subject_boundary_count += 1
            chosen_min_p, chosen_max_p = day_period_bounds.get(chosen_ts.day, (chosen_ts.period, chosen_ts.period))
            if chosen_ts.period == chosen_min_p:
                subject_first_boundary_count += 1
            if chosen_ts.period == chosen_max_p:
                subject_last_boundary_count += 1
            units_placed += chosen_units

        if (
            units_placed < required_units
            and not allow_partial_remaining
            and subject.id not in partial_subject_ids
        ):
            feasible_capacity_now = 0
            feasible_capacity_without_room = 0
            room_blocked_slot_count = 0
            for ts_id in candidate_slots:
                if any((teacher_id, ts_id) in teacher_occupied for teacher_id in teacher_ids):
                    continue
                if any((class_id, ts_id) in class_occupied for class_id in subject.class_ids):
                    continue

                slot_units = timeslot_units_by_id.get(ts_id, 1)
                feasible_capacity_without_room += slot_units
                if not _room_capacity_available(subject, ts_id, planning_week_key):
                    room_blocked_slot_count += 1
                    continue
                feasible_capacity_now += slot_units

            room_reason = ""
            if feasible_capacity_without_room > 0 and feasible_capacity_now == 0:
                room_type_label = "Idrettshaller" if subject.id in sports_only_subject_ids else "rom"
                room_reason = (
                    f" No compatible {room_type_label} available in {room_blocked_slot_count} otherwise free allowed slot(s)."
                )

            return _partial_infeasible_response(
                f"No valid schedule found for remaining subject '{subject.name}' ({subject.id}). "
                f"Required {required_units}u, placed {units_placed}u. "
                f"Current free capacity {feasible_capacity_now}u across allowed slots.{room_reason}"
            )

        if subject.id in partial_subject_ids:
            min_partial_units = max(0, int(partial_min_units.get(subject.id, 0)))

            # Partial A/B balancing should only enforce a minimum that is
            # actually reachable given current A-week occupancy constraints.
            feasible_capacity_now = 0
            for ts_id in candidate_slots:
                if not _room_capacity_available(subject, ts_id, planning_week_key):
                    continue
                if any((teacher_id, ts_id) in teacher_occupied for teacher_id in teacher_ids):
                    continue
                if any((class_id, ts_id) in class_occupied for class_id in subject.class_ids):
                    continue

                reduced_spans_now = {
                    reduced_tail_span_by_class_slot[(class_id, ts_id)]
                    for class_id in subject.class_ids
                    if (class_id, ts_id) in reduced_tail_span_by_class_slot
                }
                has_partial_tail_now = len(reduced_spans_now) > 0
                if has_partial_tail_now:
                    all_classes_in_tail_now = len(subject.class_ids) == sum(
                        1 for class_id in subject.class_ids if (class_id, ts_id) in reduced_tail_span_by_class_slot
                    )
                    if not all_classes_in_tail_now:
                        continue
                    if not subject_requires_odd_units:
                        continue
                    feasible_capacity_now += 1
                    continue

                feasible_capacity_now += timeslot_units_by_id.get(ts_id, 1)

            effective_min_partial_units = min(
                min_partial_units,
                max(0, required_units),
                max(0, feasible_capacity_now),
            )

            if units_placed < effective_min_partial_units:
                return _partial_infeasible_response(
                    f"No valid schedule found for remaining subject '{subject.name}' ({subject.id}) "
                    f"to satisfy minimum A/B balancing load. Required at least {effective_min_partial_units}u "
                    f"(requested {min_partial_units}u), placed {units_placed}u."
                )

    return ScheduleResponse(
        status="success",
        message="Schedule generated with staged planner (blocks -> meetings -> remaining subjects).",
        schedule=schedule_items,
    )


def _item_units(item: ScheduledItem, timeslot_units_map: Dict[str, int]) -> int:
    """Return the 45-minute unit count actually consumed by a scheduled item."""
    if item.start_time and item.end_time:
        start = _to_minutes(item.start_time)
        end = _to_minutes(item.end_time)
        if start is not None and end is not None and end > start:
            return max(1, int(round((end - start) / 45.0)))
    return timeslot_units_map.get(item.timeslot_id, 1)


def _scheduled_item_teacher_ids(item: ScheduledItem) -> List[str]:
    teacher_ids: List[str] = []
    if item.teacher_id:
        teacher_ids.append(item.teacher_id)
    teacher_ids.extend(item.teacher_ids or [])
    return list(dict.fromkeys([t for t in teacher_ids if t]))


def _is_norsk_vg3_subject(subject: Subject | None) -> bool:
    if not subject:
        return False
    normalized_name = " ".join((subject.name or "").lower().split())
    return "norsk vg3" in normalized_name or ("norsk" in normalized_name and "vg3" in normalized_name)


def _is_norsk_vg3_double_session_pair(periods: List[int]) -> bool:
    if len(periods) != 2:
        return False
    return set(periods) in ({1, 2}, {3, 4})


def _subject_day_repeat_penalty(
    items: List[ScheduledItem],
    subjects_by_id: Dict[str, Subject],
) -> int:
    grouped_periods: Dict[Tuple[str, str, str], List[int]] = defaultdict(list)
    for item in items:
        subject = subjects_by_id.get(item.subject_id)
        if subject and subject.force_place and _get_forced_ts_ids(subject):
            continue
        grouped_periods[(item.subject_id, item.week_type or "base", item.day)].append(item.period)

    penalty = 0
    for (subject_id, _week, _day), periods in grouped_periods.items():
        subject = subjects_by_id.get(subject_id)
        if _is_norsk_vg3_subject(subject):
            if len(periods) <= 1:
                continue
            if len(periods) == 2 and _is_norsk_vg3_double_session_pair(sorted(periods)):
                continue
            penalty += max(1, len(periods) - 1)
            continue

        if len(periods) > 1:
            penalty += len(periods) - 1
    return penalty


def _has_opposite_week_pair(
    item: ScheduledItem,
    schedule_items: List[ScheduledItem],
    exclude_indices: Set[int] | None = None,
) -> bool:
    exclude = exclude_indices or set()
    week = item.week_type or "base"
    if week not in {"A", "B"}:
        return False
    opposite_week = "B" if week == "A" else "A"
    class_ids = set(item.class_ids)

    for idx, other in enumerate(schedule_items):
        if idx in exclude:
            continue
        if other.subject_id != item.subject_id:
            continue
        if (other.week_type or "base") != opposite_week:
            continue
        if other.timeslot_id != item.timeslot_id:
            continue
        if other.day != item.day or other.period != item.period:
            continue
        if set(other.class_ids) != class_ids:
            continue
        return True
    return False


def _find_opposite_week_pair_index(
    item: ScheduledItem,
    schedule_items: List[ScheduledItem],
    exclude_indices: Set[int] | None = None,
) -> int | None:
    exclude = exclude_indices or set()
    week = item.week_type or "base"
    if week not in {"A", "B"}:
        return None
    opposite_week = "B" if week == "A" else "A"
    class_ids = set(item.class_ids)

    for idx, other in enumerate(schedule_items):
        if idx in exclude:
            continue
        if other.subject_id != item.subject_id:
            continue
        if (other.week_type or "base") != opposite_week:
            continue
        if other.timeslot_id != item.timeslot_id:
            continue
        if other.day != item.day or other.period != item.period:
            continue
        if set(other.class_ids) != class_ids:
            continue
        return idx

    return None


def _norsk_vg3_adjacent_double90_pairs(
    items: List[ScheduledItem],
    subjects_by_id: Dict[str, Subject],
    timeslots_by_id: Dict[str, Timeslot],
    timeslot_units_map: Dict[str, int],
) -> int:
    by_subject_week_day: Dict[Tuple[str, str, str], List[ScheduledItem]] = defaultdict(list)
    for item in items:
        subject = subjects_by_id.get(item.subject_id)
        if not _is_norsk_vg3_subject(subject):
            continue
        if _item_units(item, timeslot_units_map) < 2:
            continue
        week = item.week_type or "base"
        by_subject_week_day[(item.subject_id, week, item.day)].append(item)

    pairs = 0
    for grouped_items in by_subject_week_day.values():
        periods = sorted({item.period for item in grouped_items})
        if _is_norsk_vg3_double_session_pair(periods):
            pairs += 1

    return pairs


def _odd_subject_unmatched_split_penalty(
    items: List[ScheduledItem],
    subjects_by_id: Dict[str, Subject],
) -> int:
    by_subject: Dict[str, List[ScheduledItem]] = defaultdict(list)
    for item in items:
        by_subject[item.subject_id].append(item)

    penalty = 0
    for subject_id, subject_items in by_subject.items():
        subject = subjects_by_id.get(subject_id)
        if not subject:
            continue
        if _is_norsk_vg3_subject(subject):
            continue
        if getattr(subject, "force_place", False):
            continue
        if int(subject.sessions_per_week or 1) % 2 == 0:
            continue

        a_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        b_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        for item in subject_items:
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            sig = (item.timeslot_id, item.day, item.period, item.start_time, item.end_time)
            if week == "A":
                a_counts[sig] += 1
            else:
                b_counts[sig] += 1

        matched = 0
        for sig in set(a_counts.keys()) | set(b_counts.keys()):
            matched += min(a_counts.get(sig, 0), b_counts.get(sig, 0))

        total_ab_items = sum(a_counts.values()) + sum(b_counts.values())
        unmatched = total_ab_items - 2 * matched
        if unmatched > 1:
            penalty += unmatched - 1

    return penalty


def _ab_signature_mismatch_penalty(
    items: List[ScheduledItem],
    subjects_by_id: Dict[str, Subject],
) -> int:
    """
    Penalize subject placements that do not line up between A/B weeks.
    For odd-unit subjects one unmatched signature is acceptable; for even-unit
    subjects we prefer full A/B signature alignment.
    """
    by_subject: Dict[str, List[ScheduledItem]] = defaultdict(list)
    for item in items:
        by_subject[item.subject_id].append(item)

    penalty = 0
    for subject_id, subject_items in by_subject.items():
        subject = subjects_by_id.get(subject_id)
        if not subject:
            continue
        if getattr(subject, "force_place", False):
            continue

        a_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        b_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        for item in subject_items:
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            sig = (item.timeslot_id, item.day, item.period, item.start_time, item.end_time)
            if week == "A":
                a_counts[sig] += 1
            else:
                b_counts[sig] += 1

        matched = 0
        for sig in set(a_counts.keys()) | set(b_counts.keys()):
            matched += min(a_counts.get(sig, 0), b_counts.get(sig, 0))

        total_ab_items = sum(a_counts.values()) + sum(b_counts.values())
        unmatched = total_ab_items - 2 * matched

        allowed_unmatched = 1 if (int(subject.sessions_per_week or 1) % 2 == 1) else 0
        if unmatched > allowed_unmatched:
            penalty += unmatched - allowed_unmatched

    return penalty


def _odd_subject_two_sided_split_penalty(
    items: List[ScheduledItem],
    subjects_by_id: Dict[str, Subject],
) -> int:
    """
    Penalize odd-unit subjects that keep unmatched signatures in BOTH A and B.
    Preferred odd pattern is one-sided split (e.g. shared+shared+A-only OR shared+shared+B-only),
    not dual-sided split (shared+shared+A-only+B-only).
    """
    by_subject: Dict[str, List[ScheduledItem]] = defaultdict(list)
    for item in items:
        by_subject[item.subject_id].append(item)

    penalty = 0
    for subject_id, subject_items in by_subject.items():
        subject = subjects_by_id.get(subject_id)
        if not subject:
            continue
        if getattr(subject, "force_place", False):
            continue
        if int(subject.sessions_per_week or 1) % 2 == 0:
            continue

        a_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        b_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        for item in subject_items:
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            sig = (item.timeslot_id, item.day, item.period, item.start_time, item.end_time)
            if week == "A":
                a_counts[sig] += 1
            else:
                b_counts[sig] += 1

        unmatched_a = 0
        unmatched_b = 0
        for sig in set(a_counts.keys()) | set(b_counts.keys()):
            a_val = a_counts.get(sig, 0)
            b_val = b_counts.get(sig, 0)
            if a_val > b_val:
                unmatched_a += a_val - b_val
            elif b_val > a_val:
                unmatched_b += b_val - a_val

        if unmatched_a > 0 and unmatched_b > 0:
            penalty += min(unmatched_a, unmatched_b)

    return penalty


def _reduced_tail_ab_mismatch_penalty(
    items: List[ScheduledItem],
    timeslot_units_map: Dict[str, int],
) -> int:
    """Penalize reduced-tail 45-minute placements that appear in only one of A/B."""
    a_counts: Dict[Tuple[str, str, str, str, str], int] = defaultdict(int)
    b_counts: Dict[Tuple[str, str, str, str, str], int] = defaultdict(int)

    for item in items:
        week = item.week_type or "base"
        if week not in {"A", "B"}:
            continue
        if not (item.start_time and item.end_time):
            continue
        if _item_units(item, timeslot_units_map) != 1:
            continue

        sig = (
            item.subject_id,
            item.timeslot_id,
            item.day,
            item.start_time,
            item.end_time,
        )
        if week == "A":
            a_counts[sig] += 1
        else:
            b_counts[sig] += 1

    penalty = 0
    for sig in set(a_counts.keys()) | set(b_counts.keys()):
        penalty += abs(a_counts.get(sig, 0) - b_counts.get(sig, 0))

    return penalty


def _move_item_to_slot(item: ScheduledItem, target_slot: Timeslot) -> ScheduledItem:
    return ScheduledItem(
        subject_id=item.subject_id,
        subject_name=item.subject_name,
        teacher_id=item.teacher_id,
        teacher_ids=item.teacher_ids,
        class_ids=item.class_ids,
        timeslot_id=target_slot.id,
        day=target_slot.day,
        period=target_slot.period,
        # Reset custom span when moving to a different slot.
        start_time=None,
        end_time=None,
        week_type=item.week_type,
        room_id=item.room_id,
    )


def _can_place_item_in_slot(
    item: ScheduledItem,
    target_slot_id: str,
    target_week: str,
    schedule_items: List[ScheduledItem],
    exclude_indices: Set[int],
    allowed_slots_by_subject: Dict[str, Set[str]],
    allowed_weeks_by_subject: Dict[str, Set[str]],
    teacher_unavailable: Dict[str, Set[str]],
    blocked_class_slots_by_week: Dict[Tuple[str, str], Set[str]],
) -> bool:
    if target_slot_id not in allowed_slots_by_subject.get(item.subject_id, set()):
        return False
    if target_week not in allowed_weeks_by_subject.get(item.subject_id, {target_week}):
        return False

    for class_id in item.class_ids:
        if target_slot_id in blocked_class_slots_by_week.get((class_id, target_week), set()):
            return False

    item_teacher_ids = _scheduled_item_teacher_ids(item)
    for teacher_id in item_teacher_ids:
        if target_slot_id in teacher_unavailable.get(teacher_id, set()):
            return False

    for idx, other in enumerate(schedule_items):
        if idx in exclude_indices:
            continue
        other_week = other.week_type or "base"
        if other_week != target_week:
            continue
        if other.timeslot_id != target_slot_id:
            continue

        if set(item.class_ids).intersection(other.class_ids):
            return False

        other_teacher_ids = set(_scheduled_item_teacher_ids(other))
        if any(tid in other_teacher_ids for tid in item_teacher_ids):
            return False

        # If both items already have concrete room assignments, prevent
        # same-room/same-slot overlap in lookahead moves.
        if item.room_id and other.room_id and item.room_id == other.room_id:
            return False

    return True


def _post_optimize_ab_day_uniqueness(
    data: ScheduleRequest,
    schedule_items: List[ScheduledItem],
    timeslot_units_map: Dict[str, int],
) -> List[ScheduledItem]:
    if not data.alternating_weeks_enabled or not schedule_items:
        return schedule_items

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for se in block.subject_entries:
            linked_block_ids[se.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            linked_block_ids[subject_id].add(block.id)
    block_subject_ids: Set[str] = set(linked_block_ids.keys())

    allowed_slots_by_subject: Dict[str, Set[str]] = {}
    allowed_weeks_by_subject: Dict[str, Set[str]] = {}
    for subject in data.subjects:
        allowed_slots_by_subject[subject.id] = _compute_allowed_timeslots(
            subject,
            all_timeslot_ids,
            block_to_timeslots,
            timeslots_by_id,
        )
        allowed_weeks_by_subject[subject.id] = _compute_allowed_weeks(
            subject,
            True,
            blocks_by_id,
            linked_block_ids,
        )

    teacher_unavailable: Dict[str, Set[str]] = defaultdict(set)
    for teacher in data.teachers:
        teacher_unavailable[teacher.id] |= set(teacher.unavailable_timeslots)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable":
                teacher_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    blocked_class_slots_by_week: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for block in data.blocks:
        if not block.class_ids:
            continue
        if block.occurrences:
            for occ in block.occurrences:
                matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids
                occ_week = (occ.week_type or "both").upper()
                target_weeks = ["A", "B"] if occ_week == "BOTH" else [occ_week]
                for class_id in block.class_ids:
                    for week in target_weeks:
                        blocked_class_slots_by_week[(class_id, week)].update(matched_slots)
        else:
            legacy_weeks = _block_active_weeks(block, True)
            for class_id in block.class_ids:
                for week in legacy_weeks:
                    blocked_class_slots_by_week[(class_id, week)].update(set(block.timeslot_ids) & all_timeslot_ids)

    def _score(items: List[ScheduledItem]) -> int:
        repeat_penalty = _subject_day_repeat_penalty(items, subjects_by_id)
        odd_split_penalty = _odd_subject_unmatched_split_penalty(items, subjects_by_id)
        odd_two_sided_penalty = _odd_subject_two_sided_split_penalty(items, subjects_by_id)
        ab_mismatch_penalty = _ab_signature_mismatch_penalty(items, subjects_by_id)
        reduced_tail_mismatch_penalty = _reduced_tail_ab_mismatch_penalty(items, timeslot_units_map)
        norsk_pairs = _norsk_vg3_adjacent_double90_pairs(items, subjects_by_id, timeslots_by_id, timeslot_units_map)
        # Strongly prioritize:
        # 1. odd subjects splitting only once across A/B,
        # 2. keeping reduced-tail 45m placements mirrored across A/B,
        # 3. improving generic A/B slot alignment (also for even subjects),
        # 4. removing duplicate same-day subject placements,
        # 5. Norsk vg3 adjacency as a secondary preference.
        return (
            odd_two_sided_penalty * 2400
            + odd_split_penalty * 1400
            + reduced_tail_mismatch_penalty * 700
            + ab_mismatch_penalty * 1200
            + repeat_penalty * 220
            - norsk_pairs * 450
        )

    def _slot_sort_key(ts_id: str) -> Tuple[str, int]:
        ts = timeslots_by_id[ts_id]
        return (ts.day, ts.period)

    def _item_signature(item: ScheduledItem) -> Tuple[str, str, int, str | None, str | None]:
        return (item.timeslot_id, item.day, item.period, item.start_time, item.end_time)

    def _unmatched_indices_for_subject(
        items: List[ScheduledItem],
        subject_id: str,
        week: str,
    ) -> List[int]:
        if week not in {"A", "B"}:
            return []
        opposite_week = "B" if week == "A" else "A"

        a_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        b_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
        indices_by_sig: Dict[Tuple[str, str, int, str | None, str | None], List[int]] = defaultdict(list)

        for idx, item in enumerate(items):
            if item.subject_id != subject_id:
                continue
            item_week = item.week_type or "base"
            if item_week not in {"A", "B"}:
                continue
            sig = _item_signature(item)
            if item_week == "A":
                a_counts[sig] += 1
            else:
                b_counts[sig] += 1
            if item_week == week:
                indices_by_sig[sig].append(idx)

        unmatched: List[int] = []
        for sig, idxs in indices_by_sig.items():
            primary = a_counts.get(sig, 0) if week == "A" else b_counts.get(sig, 0)
            opposite = b_counts.get(sig, 0) if week == "A" else a_counts.get(sig, 0)
            extra = max(0, primary - opposite)
            if extra > 0:
                unmatched.extend(idxs[:extra])

        unmatched.sort(key=lambda idx: (items[idx].day, items[idx].period, items[idx].timeslot_id))
        return unmatched

    working_items = list(schedule_items)
    best_score = _score(working_items)

    ordered_slots = sorted(all_timeslot_ids, key=_slot_sort_key)

    max_iterations = 80
    for _ in range(max_iterations):
        counts: Dict[Tuple[str, str], List[int]] = defaultdict(list)
        for idx, item in enumerate(working_items):
            subject = subjects_by_id.get(item.subject_id)
            if subject and subject.force_place and _get_forced_ts_ids(subject):
                continue
            counts[(item.subject_id, item.day)].append(idx)

        conflict_indices: List[int] = []
        for (subject_id, _day), grouped in counts.items():
            subject = subjects_by_id.get(subject_id)
            if _is_norsk_vg3_subject(subject):
                if len(grouped) <= 1:
                    continue
                periods = sorted([working_items[idx].period for idx in grouped])
                if len(grouped) == 2 and _is_norsk_vg3_double_session_pair(periods):
                    continue
                conflict_indices.extend(grouped)
                continue
            if len(grouped) > 1:
                conflict_indices.extend(grouped)
        if not conflict_indices:
            break

        improved = False
        for idx_a in conflict_indices:
            item_a = working_items[idx_a]
            week_a = item_a.week_type or "base"

            # Focus this pass on 90-minute swaps as requested.
            units_a = _item_units(item_a, timeslot_units_map)
            if units_a < 2:
                continue
            if item_a.subject_id in block_subject_ids:
                continue
            if item_a.start_time or item_a.end_time:
                continue
            pair_a_idx = _find_opposite_week_pair_index(item_a, working_items, {idx_a})
            pair_a_item = working_items[pair_a_idx] if pair_a_idx is not None else None

            subject_a = subjects_by_id.get(item_a.subject_id)
            if not subject_a:
                continue
            if subject_a.force_place and _get_forced_ts_ids(subject_a):
                continue

            subject_a_days_all_weeks = {
                it.day
                for it in working_items
                if it.subject_id == item_a.subject_id
            }

            # First, try relocating directly to an empty valid slot on a different day.
            for target_ts_id in ordered_slots:
                target_ts = timeslots_by_id[target_ts_id]
                if target_ts.day == item_a.day:
                    continue
                if target_ts.day in subject_a_days_all_weeks:
                    continue
                if timeslot_units_map.get(target_ts_id, 1) != units_a:
                    continue

                exclusions = {idx_a}
                can_place_a = _can_place_item_in_slot(
                    item_a,
                    target_ts_id,
                    week_a,
                    working_items,
                    exclusions,
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                )
                if not can_place_a:
                    continue

                candidate = list(working_items)
                candidate[idx_a] = _move_item_to_slot(item_a, target_ts)

                if pair_a_item is not None and pair_a_idx is not None:
                    pair_week = pair_a_item.week_type or "base"
                    pair_exclusions = {idx_a, pair_a_idx}
                    can_place_pair = _can_place_item_in_slot(
                        pair_a_item,
                        target_ts_id,
                        pair_week,
                        working_items,
                        pair_exclusions,
                        allowed_slots_by_subject,
                        allowed_weeks_by_subject,
                        teacher_unavailable,
                        blocked_class_slots_by_week,
                    )
                    if not can_place_pair:
                        continue
                    candidate[pair_a_idx] = _move_item_to_slot(pair_a_item, target_ts)

                candidate_score = _score(candidate)
                if candidate_score < best_score:
                    working_items = candidate
                    best_score = candidate_score
                    improved = True
                    break

            if improved:
                break

            for idx_b, item_b in enumerate(working_items):
                if idx_b == idx_a:
                    continue
                week_b = item_b.week_type or "base"
                if week_b != week_a:
                    continue
                if item_b.subject_id == item_a.subject_id:
                    continue
                if item_b.subject_id in block_subject_ids:
                    continue
                if item_b.start_time or item_b.end_time:
                    continue
                if set(item_b.class_ids) != set(item_a.class_ids):
                    # Swaps should stay within the same class scope.
                    continue

                subject_b = subjects_by_id.get(item_b.subject_id)
                if subject_b and subject_b.force_place and _get_forced_ts_ids(subject_b):
                    continue

                pair_b_idx = _find_opposite_week_pair_index(item_b, working_items, {idx_b})
                pair_b_item = working_items[pair_b_idx] if pair_b_idx is not None else None

                # Only do pair-preserving swaps: either both are paired or both are unpaired.
                if (pair_a_item is None) != (pair_b_item is None):
                    continue

                units_b = _item_units(item_b, timeslot_units_map)
                if units_b != units_a:
                    continue

                subject_b_days_all_weeks = {
                    it.day
                    for it in working_items
                    if it.subject_id == item_b.subject_id
                }

                target_ts_for_a = item_b.timeslot_id
                target_ts_for_b = item_a.timeslot_id
                target_day_for_a = item_b.day
                if target_day_for_a == item_a.day:
                    continue
                if target_day_for_a in subject_a_days_all_weeks and target_day_for_a != item_a.day:
                    continue
                target_day_for_b = item_a.day
                if target_day_for_b in subject_b_days_all_weeks and target_day_for_b != item_b.day:
                    continue

                if not _can_place_item_in_slot(
                    item_a,
                    target_ts_for_a,
                    week_a,
                    working_items,
                    {idx_a, idx_b},
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                ):
                    continue

                if not _can_place_item_in_slot(
                    item_b,
                    target_ts_for_b,
                    week_a,
                    working_items,
                    {idx_a, idx_b},
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                ):
                    continue

                target_slot_for_a = timeslots_by_id.get(target_ts_for_a)
                target_slot_for_b = timeslots_by_id.get(target_ts_for_b)
                if not target_slot_for_a or not target_slot_for_b:
                    continue

                candidate = list(working_items)
                candidate[idx_a] = _move_item_to_slot(item_a, target_slot_for_a)
                candidate[idx_b] = _move_item_to_slot(item_b, target_slot_for_b)

                if pair_a_item is not None and pair_a_idx is not None and pair_b_item is not None and pair_b_idx is not None:
                    pair_target_week_a = pair_a_item.week_type or "base"
                    pair_target_week_b = pair_b_item.week_type or "base"

                    if not _can_place_item_in_slot(
                        pair_a_item,
                        target_ts_for_a,
                        pair_target_week_a,
                        working_items,
                        {idx_a, idx_b, pair_a_idx, pair_b_idx},
                        allowed_slots_by_subject,
                        allowed_weeks_by_subject,
                        teacher_unavailable,
                        blocked_class_slots_by_week,
                    ):
                        continue
                    if not _can_place_item_in_slot(
                        pair_b_item,
                        target_ts_for_b,
                        pair_target_week_b,
                        working_items,
                        {idx_a, idx_b, pair_a_idx, pair_b_idx},
                        allowed_slots_by_subject,
                        allowed_weeks_by_subject,
                        teacher_unavailable,
                        blocked_class_slots_by_week,
                    ):
                        continue

                    candidate[pair_a_idx] = _move_item_to_slot(pair_a_item, target_slot_for_a)
                    candidate[pair_b_idx] = _move_item_to_slot(pair_b_item, target_slot_for_b)

                candidate_score = _score(candidate)
                if candidate_score < best_score:
                    working_items = candidate
                    best_score = candidate_score
                    improved = True
                    break

            if improved:
                break

        if not improved:
            break

    # Stage 2: chain-style subject rebalance.
    # Convert a B-only slot into a both-weeks slot by adding A there,
    # then remove another unmatched B slot for the same subject.
    # If A at the promoted slot is occupied, try a 2-step chain by moving
    # that A occupant into the removable B slot before finalizing.
    rebalance_subject_ids = [
        s.id
        for s in data.subjects
        if not _is_norsk_vg3_subject(s)
        and not (getattr(s, "force_place", False) and _get_forced_ts_ids(s))
        and s.id not in block_subject_ids
    ]

    for _ in range(60):
        improved = False
        for subject_id in rebalance_subject_ids:
            unmatched_b = _unmatched_indices_for_subject(working_items, subject_id, "B")
            if len(unmatched_b) <= 1:
                continue

            for promote_idx in unmatched_b:
                promote_item_b = working_items[promote_idx]

                promoted_item_a = ScheduledItem(
                    subject_id=promote_item_b.subject_id,
                    subject_name=promote_item_b.subject_name,
                    teacher_id=promote_item_b.teacher_id,
                    teacher_ids=promote_item_b.teacher_ids,
                    class_ids=promote_item_b.class_ids,
                    timeslot_id=promote_item_b.timeslot_id,
                    day=promote_item_b.day,
                    period=promote_item_b.period,
                    start_time=promote_item_b.start_time,
                    end_time=promote_item_b.end_time,
                    week_type="A",
                    room_id=promote_item_b.room_id,
                )

                for remove_idx in unmatched_b:
                    if remove_idx == promote_idx:
                        continue
                    remove_item_b = working_items[remove_idx]

                    if _item_units(promote_item_b, timeslot_units_map) != _item_units(remove_item_b, timeslot_units_map):
                        continue

                    direct_ok = _can_place_item_in_slot(
                        promoted_item_a,
                        promote_item_b.timeslot_id,
                        "A",
                        working_items,
                        {promote_idx, remove_idx},
                        allowed_slots_by_subject,
                        allowed_weeks_by_subject,
                        teacher_unavailable,
                        blocked_class_slots_by_week,
                    )

                    candidate: List[ScheduledItem] | None = None
                    if direct_ok:
                        candidate = [item for idx, item in enumerate(working_items) if idx != remove_idx]
                        candidate.append(promoted_item_a)
                    else:
                        conflict_indices = [
                            idx
                            for idx, item in enumerate(working_items)
                            if (item.week_type or "base") == "A"
                            and item.timeslot_id == promote_item_b.timeslot_id
                            and bool(set(item.class_ids).intersection(promote_item_b.class_ids))
                        ]
                        if len(conflict_indices) != 1:
                            continue

                        conflict_idx = conflict_indices[0]
                        conflict_item_a = working_items[conflict_idx]
                        if conflict_item_a.start_time or conflict_item_a.end_time:
                            continue

                        target_slot_for_conflict = remove_item_b.timeslot_id
                        move_conflict_ok = _can_place_item_in_slot(
                            conflict_item_a,
                            target_slot_for_conflict,
                            "A",
                            working_items,
                            {promote_idx, remove_idx, conflict_idx},
                            allowed_slots_by_subject,
                            allowed_weeks_by_subject,
                            teacher_unavailable,
                            blocked_class_slots_by_week,
                        )
                        if not move_conflict_ok:
                            continue

                        moved_conflict = _move_item_to_slot(conflict_item_a, timeslots_by_id[target_slot_for_conflict])
                        candidate = []
                        for idx, item in enumerate(working_items):
                            if idx == remove_idx:
                                continue
                            if idx == conflict_idx:
                                candidate.append(moved_conflict)
                            else:
                                candidate.append(item)
                        candidate.append(promoted_item_a)

                    if candidate is None:
                        continue

                    candidate_score = _score(candidate)
                    if candidate_score < best_score:
                        working_items = candidate
                        best_score = candidate_score
                        improved = True
                        break

                if improved:
                    break

            if improved:
                break

        if not improved:
            break

    # Stage 2d: same-subject A/B consolidation for even fellesfag.
    # If the same even-unit fellesfag subject has unmatched A and B signatures,
    # try directly moving one side to the other side's slot.
    # This addresses avoidable split patterns like A:(Mon,Tue) and B:(Mon,Fri)
    # when Tue is also feasible for B (or vice versa).
    even_fellesfag_subject_ids = {
        s.id
        for s in data.subjects
        if (s.subject_type or "").lower() == "fellesfag"
        and int(s.sessions_per_week or 1) % 2 == 0
        and not _is_norsk_vg3_subject(s)
        and not (getattr(s, "force_place", False) and _get_forced_ts_ids(s))
        and s.id not in block_subject_ids
    }

    for _ in range(56):
        improved = False
        current_ab_mismatch = _ab_signature_mismatch_penalty(working_items, subjects_by_id)
        current_repeat_penalty = _subject_day_repeat_penalty(working_items, subjects_by_id)

        for subject_id in sorted(even_fellesfag_subject_ids):
            unmatched_a_indices = _unmatched_indices_for_subject(working_items, subject_id, "A")
            unmatched_b_indices = _unmatched_indices_for_subject(working_items, subject_id, "B")
            if not unmatched_a_indices or not unmatched_b_indices:
                continue

            for idx_a in unmatched_a_indices:
                item_a = working_items[idx_a]
                if item_a.start_time or item_a.end_time:
                    continue
                units_a = _item_units(item_a, timeslot_units_map)

                for idx_b in unmatched_b_indices:
                    if idx_b == idx_a:
                        continue
                    item_b = working_items[idx_b]
                    if item_b.start_time or item_b.end_time:
                        continue

                    units_b = _item_units(item_b, timeslot_units_map)
                    if units_a != units_b:
                        continue

                    move_options = [
                        (idx_b, item_b, item_a.timeslot_id, "B", idx_a),
                        (idx_a, item_a, item_b.timeslot_id, "A", idx_b),
                    ]

                    for moving_idx, moving_item, target_slot_id, target_week, paired_idx in move_options:
                        target_slot = timeslots_by_id.get(target_slot_id)
                        if not target_slot:
                            continue

                        # Keep same-subject/day hard pattern intact.
                        if any(
                            other.subject_id == subject_id
                            and (other.week_type or "base") == target_week
                            and other.day == target_slot.day
                            and other_idx not in {moving_idx, paired_idx}
                            for other_idx, other in enumerate(working_items)
                        ):
                            continue

                        if not _can_place_item_in_slot(
                            moving_item,
                            target_slot_id,
                            target_week,
                            working_items,
                            {moving_idx, paired_idx},
                            allowed_slots_by_subject,
                            allowed_weeks_by_subject,
                            teacher_unavailable,
                            blocked_class_slots_by_week,
                        ):
                            continue

                        candidate = list(working_items)
                        candidate[moving_idx] = _move_item_to_slot(moving_item, target_slot)

                        candidate_ab_mismatch = _ab_signature_mismatch_penalty(candidate, subjects_by_id)
                        if candidate_ab_mismatch > current_ab_mismatch:
                            continue

                        candidate_repeat_penalty = _subject_day_repeat_penalty(candidate, subjects_by_id)
                        if candidate_repeat_penalty > current_repeat_penalty:
                            continue

                        candidate_score = _score(candidate)
                        if (
                            candidate_ab_mismatch < current_ab_mismatch
                            or candidate_score < best_score
                        ):
                            working_items = candidate
                            best_score = candidate_score
                            improved = True
                            break

                    if improved:
                        break

                if improved:
                    break

            if improved:
                break

        if not improved:
            break

    # Stage 2b: standalone A/B cross-week swaps.
    # Swap unmatched standalone B-week items with unmatched standalone A-week
    # items (across subjects) to improve fit without touching mirrored pairs.
    for _ in range(48):
        improved = False
        current_ab_mismatch = _ab_signature_mismatch_penalty(working_items, subjects_by_id)

        unmatched_a_indices: List[int] = []
        unmatched_b_indices: List[int] = []
        for subject_id in rebalance_subject_ids:
            unmatched_a_indices.extend(_unmatched_indices_for_subject(working_items, subject_id, "A"))
            unmatched_b_indices.extend(_unmatched_indices_for_subject(working_items, subject_id, "B"))

        standalone_a_indices = [
            idx
            for idx in unmatched_a_indices
            if _find_opposite_week_pair_index(working_items[idx], working_items, {idx}) is None
        ]
        standalone_b_indices = [
            idx
            for idx in unmatched_b_indices
            if _find_opposite_week_pair_index(working_items[idx], working_items, {idx}) is None
        ]

        if not standalone_a_indices or not standalone_b_indices:
            break

        for idx_b in standalone_b_indices:
            item_b = working_items[idx_b]
            subject_b = subjects_by_id.get(item_b.subject_id)
            if not subject_b:
                continue
            if subject_b.force_place and _get_forced_ts_ids(subject_b):
                continue
            if item_b.subject_id in block_subject_ids:
                continue
            if item_b.start_time or item_b.end_time:
                continue

            units_b = _item_units(item_b, timeslot_units_map)

            for idx_a in standalone_a_indices:
                if idx_a == idx_b:
                    continue
                item_a = working_items[idx_a]
                subject_a = subjects_by_id.get(item_a.subject_id)
                if not subject_a:
                    continue
                if subject_a.force_place and _get_forced_ts_ids(subject_a):
                    continue
                if item_a.subject_id in block_subject_ids:
                    continue
                if item_a.start_time or item_a.end_time:
                    continue
                if item_a.subject_id == item_b.subject_id:
                    continue

                # Keep swaps within same class scope.
                if set(item_a.class_ids) != set(item_b.class_ids):
                    continue

                units_a = _item_units(item_a, timeslot_units_map)
                if units_a != units_b:
                    continue

                # Preserve same-subject/day constraints by avoiding direct day duplication.
                if any(
                    other.subject_id == item_b.subject_id
                    and (other.week_type or "base") == "B"
                    and other.day == item_a.day
                    and other is not item_b
                    for other in working_items
                ):
                    continue
                if any(
                    other.subject_id == item_a.subject_id
                    and (other.week_type or "base") == "A"
                    and other.day == item_b.day
                    and other is not item_a
                    for other in working_items
                ):
                    continue

                if not _can_place_item_in_slot(
                    item_b,
                    item_a.timeslot_id,
                    "B",
                    working_items,
                    {idx_a, idx_b},
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                ):
                    continue

                if not _can_place_item_in_slot(
                    item_a,
                    item_b.timeslot_id,
                    "A",
                    working_items,
                    {idx_a, idx_b},
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                ):
                    continue

                target_slot_for_b = timeslots_by_id.get(item_a.timeslot_id)
                target_slot_for_a = timeslots_by_id.get(item_b.timeslot_id)
                if not target_slot_for_b or not target_slot_for_a:
                    continue

                candidate = list(working_items)
                candidate[idx_b] = _move_item_to_slot(item_b, target_slot_for_b)
                candidate[idx_a] = _move_item_to_slot(item_a, target_slot_for_a)

                candidate_ab_mismatch = _ab_signature_mismatch_penalty(candidate, subjects_by_id)
                candidate_score = _score(candidate)
                if (
                    candidate_ab_mismatch < current_ab_mismatch
                    or (
                        candidate_ab_mismatch == current_ab_mismatch
                        and candidate_score < best_score
                    )
                ):
                    working_items = candidate
                    best_score = candidate_score
                    improved = True
                    break

            if improved:
                break

        if not improved:
            break

    # Stage 2c: Norsk vg3 adjacency improvement.
    # When Norsk vg3 appears twice on the same day in a week, prefer contiguous
    # placement (typically periods 1+2 or 3+4) and try a local swap if needed.
    slot_id_by_day_period: Dict[Tuple[str, int], str] = {
        (ts.day, ts.period): ts.id for ts in timeslots_by_id.values()
    }

    def _norsk_non_adjacent_penalty(items: List[ScheduledItem]) -> int:
        penalty = 0
        norsk_subject_ids = {
            s.id
            for s in data.subjects
            if _is_norsk_vg3_subject(s)
            and s.id not in block_subject_ids
            and not (getattr(s, "force_place", False) and _get_forced_ts_ids(s))
        }
        for subject_id in norsk_subject_ids:
            for week_key in ["A", "B"]:
                by_day: Dict[str, List[int]] = defaultdict(list)
                for item in items:
                    if item.subject_id != subject_id:
                        continue
                    if (item.week_type or "base") != week_key:
                        continue
                    by_day[item.day].append(item.period)
                for periods in by_day.values():
                    if len(periods) < 2:
                        continue
                    periods = sorted(periods)
                    if not _is_norsk_vg3_double_session_pair(periods):
                        penalty += 1
        return penalty

    for _ in range(24):
        improved = False
        current_norsk_penalty = _norsk_non_adjacent_penalty(working_items)
        for subject in data.subjects:
            if not _is_norsk_vg3_subject(subject):
                continue
            if subject.id in block_subject_ids:
                continue
            if getattr(subject, "force_place", False) and _get_forced_ts_ids(subject):
                continue

            for week_key in ["A", "B"]:
                subject_items = [
                    (idx, item)
                    for idx, item in enumerate(working_items)
                    if item.subject_id == subject.id
                    and (item.week_type or "base") == week_key
                    and not (item.start_time or item.end_time)
                ]
                if len(subject_items) < 2:
                    continue

                by_day: Dict[str, List[Tuple[int, ScheduledItem]]] = defaultdict(list)
                for idx, item in subject_items:
                    by_day[item.day].append((idx, item))

                for day, day_items in by_day.items():
                    if len(day_items) < 2:
                        continue

                    periods = sorted(item.period for _, item in day_items)
                    has_adjacent = any((periods[i + 1] - periods[i]) == 1 for i in range(len(periods) - 1))
                    if has_adjacent:
                        continue

                    prefer_first_half = any(period <= 2 for period in periods)
                    target_pairs = [(1, 2), (3, 4)] if prefer_first_half else [(3, 4), (1, 2)]

                    for p1, p2 in target_pairs:
                        s1 = slot_id_by_day_period.get((day, p1))
                        s2 = slot_id_by_day_period.get((day, p2))
                        if not s1 or not s2:
                            continue

                        subject_slots_today = {item.timeslot_id for _, item in day_items}
                        if s1 in subject_slots_today and s2 in subject_slots_today:
                            continue

                        missing_target = s1 if s1 not in subject_slots_today else s2

                        move_candidates = [
                            (idx, item)
                            for idx, item in subject_items
                            if item.day == day
                            if item.timeslot_id != missing_target
                        ]
                        move_candidates.sort(key=lambda pair: pair[1].period)

                        for move_idx, move_item in move_candidates:
                            if move_item.timeslot_id == missing_target:
                                continue

                            exclusions = {move_idx}
                            can_direct = _can_place_item_in_slot(
                                move_item,
                                missing_target,
                                week_key,
                                working_items,
                                exclusions,
                                allowed_slots_by_subject,
                                allowed_weeks_by_subject,
                                teacher_unavailable,
                                blocked_class_slots_by_week,
                            )

                            candidate: List[ScheduledItem] | None = None
                            target_slot = timeslots_by_id.get(missing_target)
                            if not target_slot:
                                continue

                            if can_direct:
                                candidate = list(working_items)
                                candidate[move_idx] = _move_item_to_slot(move_item, target_slot)
                            else:
                                blocking_indices = [
                                    idx
                                    for idx, item in enumerate(working_items)
                                    if idx != move_idx
                                    and (item.week_type or "base") == week_key
                                    and item.timeslot_id == missing_target
                                    and bool(set(item.class_ids).intersection(move_item.class_ids))
                                ]
                                if len(blocking_indices) != 1:
                                    continue
                                block_idx = blocking_indices[0]
                                blocking_item = working_items[block_idx]
                                blocking_subject = subjects_by_id.get(blocking_item.subject_id)
                                if not blocking_subject:
                                    continue
                                if blocking_item.start_time or blocking_item.end_time:
                                    continue
                                if blocking_item.subject_id in block_subject_ids:
                                    continue
                                if getattr(blocking_subject, "force_place", False) and _get_forced_ts_ids(blocking_subject):
                                    continue
                                if _item_units(blocking_item, timeslot_units_map) != _item_units(move_item, timeslot_units_map):
                                    continue

                                can_move_blocker = _can_place_item_in_slot(
                                    blocking_item,
                                    move_item.timeslot_id,
                                    week_key,
                                    working_items,
                                    {move_idx, block_idx},
                                    allowed_slots_by_subject,
                                    allowed_weeks_by_subject,
                                    teacher_unavailable,
                                    blocked_class_slots_by_week,
                                )
                                if not can_move_blocker:
                                    continue

                                candidate = list(working_items)
                                candidate[move_idx] = _move_item_to_slot(move_item, target_slot)
                                blocker_target_slot = timeslots_by_id.get(move_item.timeslot_id)
                                if not blocker_target_slot:
                                    continue
                                candidate[block_idx] = _move_item_to_slot(blocking_item, blocker_target_slot)

                            if candidate is None:
                                continue

                            candidate_score = _score(candidate)
                            candidate_norsk_penalty = _norsk_non_adjacent_penalty(candidate)
                            if (
                                candidate_norsk_penalty < current_norsk_penalty
                                or (
                                    candidate_norsk_penalty == current_norsk_penalty
                                    and candidate_score < best_score
                                )
                            ):
                                working_items = candidate
                                best_score = candidate_score
                                current_norsk_penalty = candidate_norsk_penalty
                                improved = True
                                break

                        if improved:
                            break
                    if improved:
                        break
                if improved:
                    break
            if improved:
                break

        if not improved:
            break

    # Stage 2b: odd-subject one-to-one consolidation.
    # If a subject has exactly one A-only and one B-only signature, try to align
    # one onto the other to avoid unnecessary 4-slot fragmentation.
    odd_subject_ids = {
        s.id
        for s in data.subjects
        if int(s.sessions_per_week or 1) % 2 == 1
        and not _is_norsk_vg3_subject(s)
        and s.id not in block_subject_ids
        and not (getattr(s, "force_place", False) and _get_forced_ts_ids(s))
    }

    for _ in range(50):
        improved = False
        for subject_id in sorted(odd_subject_ids):
            unmatched_a = _unmatched_indices_for_subject(working_items, subject_id, "A")
            unmatched_b = _unmatched_indices_for_subject(working_items, subject_id, "B")
            if len(unmatched_a) != 1 or len(unmatched_b) != 1:
                continue

            idx_a = unmatched_a[0]
            idx_b = unmatched_b[0]
            item_a = working_items[idx_a]
            item_b = working_items[idx_b]

            if item_a.start_time or item_a.end_time or item_b.start_time or item_b.end_time:
                continue
            if _item_units(item_a, timeslot_units_map) != _item_units(item_b, timeslot_units_map):
                continue

            candidate_configs: List[Tuple[int, str, str]] = [
                (idx_a, item_b.timeslot_id, "A"),
                (idx_b, item_a.timeslot_id, "B"),
            ]

            for move_idx, target_ts_id, target_week in candidate_configs:
                move_item = working_items[move_idx]
                if move_item.timeslot_id == target_ts_id:
                    continue

                if not _can_place_item_in_slot(
                    move_item,
                    target_ts_id,
                    target_week,
                    working_items,
                    {idx_a, idx_b},
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                ):
                    continue

                target_slot = timeslots_by_id.get(target_ts_id)
                if not target_slot:
                    continue

                candidate = list(working_items)
                candidate[move_idx] = _move_item_to_slot(move_item, target_slot)
                candidate_score = _score(candidate)
                if candidate_score < best_score:
                    working_items = candidate
                    best_score = candidate_score
                    improved = True
                    break

            if improved:
                break

        if not improved:
            break

    # Stage 2d: Align simple A/B pairs for subjects with exactly one placement
    # in each week. This catches cases like Kroppsoving where A/B land on
    # different slots even though direct alignment is feasible.
    def _single_pair_ab_mismatch_penalty(items: List[ScheduledItem]) -> int:
        penalty = 0
        by_subject_week: Dict[str, Dict[str, List[ScheduledItem]]] = defaultdict(lambda: defaultdict(list))
        for item in items:
            week_key = item.week_type or "base"
            if week_key not in {"A", "B"}:
                continue
            by_subject_week[item.subject_id][week_key].append(item)

        for subject_id, per_week in by_subject_week.items():
            a_items = per_week.get("A", [])
            b_items = per_week.get("B", [])
            if len(a_items) != 1 or len(b_items) != 1:
                continue
            if a_items[0].timeslot_id != b_items[0].timeslot_id:
                penalty += 1
        return penalty

    for _ in range(40):
        improved = False
        current_pair_penalty = _single_pair_ab_mismatch_penalty(working_items)

        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue
            if getattr(subject, "force_place", False) and _get_forced_ts_ids(subject):
                continue

            subject_indices = [
                idx
                for idx, item in enumerate(working_items)
                if item.subject_id == subject.id and not (item.start_time or item.end_time)
            ]
            a_indices = [idx for idx in subject_indices if (working_items[idx].week_type or "base") == "A"]
            b_indices = [idx for idx in subject_indices if (working_items[idx].week_type or "base") == "B"]
            if len(a_indices) != 1 or len(b_indices) != 1:
                continue

            idx_a = a_indices[0]
            idx_b = b_indices[0]
            item_a = working_items[idx_a]
            item_b = working_items[idx_b]
            if item_a.timeslot_id == item_b.timeslot_id:
                continue
            if _item_units(item_a, timeslot_units_map) != _item_units(item_b, timeslot_units_map):
                continue

            move_options: List[Tuple[int, ScheduledItem, str, str, int]] = [
                (idx_a, item_a, "A", item_b.timeslot_id, idx_b),
                (idx_b, item_b, "B", item_a.timeslot_id, idx_a),
            ]

            for move_idx, move_item, move_week, target_ts_id, other_idx in move_options:
                if move_item.timeslot_id == target_ts_id:
                    continue

                exclusions = {move_idx, other_idx}
                can_direct = _can_place_item_in_slot(
                    move_item,
                    target_ts_id,
                    move_week,
                    working_items,
                    exclusions,
                    allowed_slots_by_subject,
                    allowed_weeks_by_subject,
                    teacher_unavailable,
                    blocked_class_slots_by_week,
                )

                candidate: List[ScheduledItem] | None = None
                target_slot = timeslots_by_id.get(target_ts_id)
                if not target_slot:
                    continue

                if can_direct:
                    candidate = list(working_items)
                    candidate[move_idx] = _move_item_to_slot(move_item, target_slot)
                else:
                    blocking_indices = [
                        idx
                        for idx, item in enumerate(working_items)
                        if idx not in exclusions
                        and (item.week_type or "base") == move_week
                        and item.timeslot_id == target_ts_id
                        and bool(set(item.class_ids).intersection(move_item.class_ids))
                    ]

                    for block_idx in blocking_indices:
                        blocking_item = working_items[block_idx]
                        blocking_subject = subjects_by_id.get(blocking_item.subject_id)
                        if not blocking_subject:
                            continue
                        if blocking_item.start_time or blocking_item.end_time:
                            continue
                        if blocking_item.subject_id in block_subject_ids:
                            continue
                        if getattr(blocking_subject, "force_place", False) and _get_forced_ts_ids(blocking_subject):
                            continue
                        if _item_units(blocking_item, timeslot_units_map) != _item_units(move_item, timeslot_units_map):
                            continue

                        can_move_blocker = _can_place_item_in_slot(
                            blocking_item,
                            move_item.timeslot_id,
                            move_week,
                            working_items,
                            {move_idx, other_idx, block_idx},
                            allowed_slots_by_subject,
                            allowed_weeks_by_subject,
                            teacher_unavailable,
                            blocked_class_slots_by_week,
                        )
                        if not can_move_blocker:
                            continue

                        blocker_target_slot = timeslots_by_id.get(move_item.timeslot_id)
                        if not blocker_target_slot:
                            continue

                        candidate = list(working_items)
                        candidate[move_idx] = _move_item_to_slot(move_item, target_slot)
                        candidate[block_idx] = _move_item_to_slot(blocking_item, blocker_target_slot)
                        break

                if candidate is None:
                    continue

                candidate_score = _score(candidate)
                candidate_pair_penalty = _single_pair_ab_mismatch_penalty(candidate)
                if (
                    candidate_pair_penalty < current_pair_penalty
                    or (
                        candidate_pair_penalty == current_pair_penalty
                        and candidate_score < best_score
                    )
                ):
                    working_items = candidate
                    best_score = candidate_score
                    current_pair_penalty = candidate_pair_penalty
                    improved = True
                    break

            if improved:
                break

        if not improved:
            break

    # Stage 3: Subject consolidation - detect subjects with 3+ placements split across both weeks
    # and attempt to merge them by swapping with other subjects.
    def _get_subject_placement_summary(items: List[ScheduledItem]) -> Dict[str, Dict[str, Set[str]]]:
        """
        For each subject, track which week/timeslot combinations it appears in.
        Returns: {subject_id: {week: {timeslot_ids}}}
        """
        summary: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
        for item in items:
            week = item.week_type or "base"
            summary[item.subject_id][week].add(item.timeslot_id)
        return summary

    subject_summary = _get_subject_placement_summary(working_items)
    subjects_to_consolidate = []
    for subject_id, week_slots in subject_summary.items():
        # Only consider subjects that appear in BOTH weeks A and B
        if "A" not in week_slots or "B" not in week_slots:
            continue
        # Only consider subjects with 3+ total placements (indicating fragmentation)
        total_placements = sum(len(slots) for slots in week_slots.values())
        if total_placements < 3:
            continue
        # Skip special subjects
        subject = subjects_by_id.get(subject_id)
        if not subject or subject.force_place or subject_id in block_subject_ids:
            continue
        subjects_to_consolidate.append(subject_id)

    # Multi-iteration consolidation pass
    for consolidation_round in range(30):
        consolidation_improved = False

        for subject_id in subjects_to_consolidate:
            if consolidation_improved:
                break

            # Get all items for this subject grouped by week and timeslot
            subject_items_by_week: Dict[str, List[Tuple[int, ScheduledItem]]] = defaultdict(list)
            for idx, item in enumerate(working_items):
                if item.subject_id == subject_id:
                    week = item.week_type or "base"
                    subject_items_by_week[week].append((idx, item))

            if "A" not in subject_items_by_week or "B" not in subject_items_by_week:
                continue

            a_items = subject_items_by_week["A"]
            b_items = subject_items_by_week["B"]

            # Look for timeslots that appear in only one week (consolidation opportunity)
            a_slots = {working_items[idx].timeslot_id for idx, _ in a_items}
            b_slots = {working_items[idx].timeslot_id for idx, _ in b_items}

            # Find B slots that don't have an A counterpart
            b_only_slots = b_slots - a_slots
            if not b_only_slots:
                continue

            # Try to consolidate: move one of the existing A occurrences to match a B slot,
            # or move a B occurrence to match an A slot and swap what's blocking
            for b_slot_id in sorted(b_only_slots):
                if consolidation_improved:
                    break

                # Find any B item in this slot to use as a reference
                b_ref_idx = None
                b_ref_item = None
                for idx, item in b_items:
                    if item.timeslot_id == b_slot_id:
                        b_ref_idx = idx
                        b_ref_item = item
                        break

                if b_ref_idx is None or b_ref_item is None:
                    continue

                # Try to find an A item that could swap into this B slot
                for a_idx, a_item in a_items:
                    if a_item.start_time or a_item.end_time:
                        continue
                    if _item_units(a_item, timeslot_units_map) != _item_units(b_ref_item, timeslot_units_map):
                        continue

                    # Check if we can directly place the A item in the B slot (in week A)
                    can_place_direct = _can_place_item_in_slot(
                        a_item,
                        b_slot_id,
                        "A",
                        working_items,
                        {a_idx, b_ref_idx},
                        allowed_slots_by_subject,
                        allowed_weeks_by_subject,
                        teacher_unavailable,
                        blocked_class_slots_by_week,
                    )

                    if can_place_direct:
                        # Direct consolidation: move A item to B's slot
                        candidate = list(working_items)
                        candidate[a_idx] = _move_item_to_slot(a_item, timeslots_by_id[b_slot_id])
                        candidate_score = _score(candidate)
                        if candidate_score < best_score:
                            working_items = candidate
                            best_score = candidate_score
                            consolidation_improved = True
                            break
                    else:
                        # Try indirect consolidation: find what's blocking and swap it
                        blocking_indices = [
                            idx
                            for idx, item in enumerate(working_items)
                            if (item.week_type or "base") == "A"
                            and item.timeslot_id == b_slot_id
                            and set(item.class_ids).intersection(a_item.class_ids)
                            and item.subject_id != subject_id
                        ]

                        for block_idx in blocking_indices:
                            if consolidation_improved:
                                break

                            blocking_item = working_items[block_idx]
                            if blocking_item.start_time or blocking_item.end_time:
                                continue
                            if _item_units(blocking_item, timeslot_units_map) != _item_units(a_item, timeslot_units_map):
                                continue

                            # Try to swap: move blocking item to a's current slot, move a to b's slot
                            can_place_blocking = _can_place_item_in_slot(
                                blocking_item,
                                a_item.timeslot_id,
                                "A",
                                working_items,
                                {a_idx, block_idx},
                                allowed_slots_by_subject,
                                allowed_weeks_by_subject,
                                teacher_unavailable,
                                blocked_class_slots_by_week,
                            )

                            if can_place_blocking:
                                candidate = list(working_items)
                                candidate[a_idx] = _move_item_to_slot(a_item, timeslots_by_id[b_slot_id])
                                candidate[block_idx] = _move_item_to_slot(blocking_item, timeslots_by_id[a_item.timeslot_id])
                                candidate_score = _score(candidate)
                                if candidate_score < best_score:
                                    working_items = candidate
                                    best_score = candidate_score
                                    consolidation_improved = True
                                    break

            if consolidation_improved:
                continue

            # Mirror pass: also handle A-only slots by moving/swapping B items.
            a_only_slots = a_slots - b_slots
            for a_slot_id in sorted(a_only_slots):
                if consolidation_improved:
                    break

                # Find any A item in this slot to use as a reference
                a_ref_idx = None
                a_ref_item = None
                for idx, item in a_items:
                    if item.timeslot_id == a_slot_id:
                        a_ref_idx = idx
                        a_ref_item = item
                        break

                if a_ref_idx is None or a_ref_item is None:
                    continue

                # Try to find a B item that could swap into this A slot
                for b_idx, b_item in b_items:
                    if b_item.start_time or b_item.end_time:
                        continue
                    if _item_units(b_item, timeslot_units_map) != _item_units(a_ref_item, timeslot_units_map):
                        continue

                    # Check if we can directly place the B item in the A slot (in week B)
                    can_place_direct = _can_place_item_in_slot(
                        b_item,
                        a_slot_id,
                        "B",
                        working_items,
                        {a_ref_idx, b_idx},
                        allowed_slots_by_subject,
                        allowed_weeks_by_subject,
                        teacher_unavailable,
                        blocked_class_slots_by_week,
                    )

                    if can_place_direct:
                        # Direct consolidation: move B item to A's slot
                        candidate = list(working_items)
                        candidate[b_idx] = _move_item_to_slot(b_item, timeslots_by_id[a_slot_id])
                        candidate_score = _score(candidate)
                        if candidate_score < best_score:
                            working_items = candidate
                            best_score = candidate_score
                            consolidation_improved = True
                            break
                    else:
                        # Try indirect consolidation: find what's blocking and swap it
                        blocking_indices = [
                            idx
                            for idx, item in enumerate(working_items)
                            if (item.week_type or "base") == "B"
                            and item.timeslot_id == a_slot_id
                            and set(item.class_ids).intersection(b_item.class_ids)
                            and item.subject_id != subject_id
                        ]

                        for block_idx in blocking_indices:
                            if consolidation_improved:
                                break

                            blocking_item = working_items[block_idx]
                            if blocking_item.start_time or blocking_item.end_time:
                                continue
                            if _item_units(blocking_item, timeslot_units_map) != _item_units(b_item, timeslot_units_map):
                                continue

                            # Try to swap: move blocking item to b's current slot, move b to a's slot
                            can_place_blocking = _can_place_item_in_slot(
                                blocking_item,
                                b_item.timeslot_id,
                                "B",
                                working_items,
                                {b_idx, block_idx},
                                allowed_slots_by_subject,
                                allowed_weeks_by_subject,
                                teacher_unavailable,
                                blocked_class_slots_by_week,
                            )

                            if can_place_blocking:
                                candidate = list(working_items)
                                candidate[b_idx] = _move_item_to_slot(b_item, timeslots_by_id[a_slot_id])
                                candidate[block_idx] = _move_item_to_slot(blocking_item, timeslots_by_id[b_item.timeslot_id])
                                candidate_score = _score(candidate)
                                if candidate_score < best_score:
                                    working_items = candidate
                                    best_score = candidate_score
                                    consolidation_improved = True
                                    break

        if not consolidation_improved:
            break

    return working_items


def _mirror_reduced_tail_for_partial_weeks(
    data: ScheduleRequest,
    schedule_items: List[ScheduledItem],
    timeslot_units_map: Dict[str, int],
) -> List[ScheduledItem]:
    """
    In partial alternating schedules, mirror reduced-tail 45m placements to the
    opposite week when feasible and when that subject is below nominal weekly load.
    """
    if not data.alternating_weeks_enabled or not schedule_items:
        return schedule_items

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for se in block.subject_entries:
            linked_block_ids[se.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            linked_block_ids[subject_id].add(block.id)

    allowed_slots_by_subject: Dict[str, Set[str]] = {}
    allowed_weeks_by_subject: Dict[str, Set[str]] = {}
    for subject in data.subjects:
        allowed_slots_by_subject[subject.id] = _compute_allowed_timeslots(
            subject,
            all_timeslot_ids,
            block_to_timeslots,
            timeslots_by_id,
        )
        allowed_weeks_by_subject[subject.id] = _compute_allowed_weeks(
            subject,
            True,
            blocks_by_id,
            linked_block_ids,
        )

    teacher_unavailable: Dict[str, Set[str]] = defaultdict(set)
    teachers_by_id = {t.id: t for t in data.teachers}
    for teacher in data.teachers:
        teacher_unavailable[teacher.id] |= set(teacher.unavailable_timeslots)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable" and assignment.teacher_id in teachers_by_id:
                teacher_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    class_occupied_by_week_slot: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    teacher_occupied_by_week_slot: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    units_by_subject_week: Dict[Tuple[str, str], int] = defaultdict(int)
    for item in schedule_items:
        week = item.week_type or "base"
        if week not in {"A", "B"}:
            continue
        for class_id in item.class_ids:
            class_occupied_by_week_slot[(week, item.timeslot_id)].add(class_id)
        for teacher_id in _scheduled_item_teacher_ids(item):
            teacher_occupied_by_week_slot[(week, item.timeslot_id)].add(teacher_id)
        units_by_subject_week[(item.subject_id, week)] += _item_units(item, timeslot_units_map)

    reduced_tail_by_sig_week: Dict[Tuple[str, str, str, str, str], Set[str]] = defaultdict(set)
    for item in schedule_items:
        week = item.week_type or "base"
        if week not in {"A", "B"}:
            continue
        if not (item.start_time and item.end_time):
            continue
        if _item_units(item, timeslot_units_map) != 1:
            continue
        sig = (item.subject_id, item.timeslot_id, item.day, item.start_time, item.end_time)
        reduced_tail_by_sig_week[sig].add(week)

    additions: List[ScheduledItem] = []
    for sig, weeks in reduced_tail_by_sig_week.items():
        if len(weeks) != 1:
            continue
        subject_id, timeslot_id, day, start_time, end_time = sig
        subject = subjects_by_id.get(subject_id)
        if not subject:
            continue

        source_week = next(iter(weeks))
        target_week = "B" if source_week == "A" else "A"
        if target_week not in allowed_weeks_by_subject.get(subject_id, {"A", "B"}):
            continue
        if timeslot_id not in allowed_slots_by_subject.get(subject_id, set()):
            continue

        nominal_units = max(0, int(subject.sessions_per_week or 0))
        if units_by_subject_week.get((subject_id, target_week), 0) >= nominal_units:
            continue

        target_class_ids = list(subject.class_ids or [])
        if any(class_id in class_occupied_by_week_slot[(target_week, timeslot_id)] for class_id in target_class_ids):
            continue

        target_teacher_ids = _subject_teacher_ids(subject)
        if any(timeslot_id in teacher_unavailable.get(teacher_id, set()) for teacher_id in target_teacher_ids):
            continue
        if any(teacher_id in teacher_occupied_by_week_slot[(target_week, timeslot_id)] for teacher_id in target_teacher_ids):
            continue

        ts = timeslots_by_id.get(timeslot_id)
        if not ts:
            continue

        primary_teacher_id = target_teacher_ids[0] if target_teacher_ids else ""
        additions.append(
            ScheduledItem(
                subject_id=subject_id,
                subject_name=subject.name,
                teacher_id=primary_teacher_id,
                teacher_ids=target_teacher_ids,
                class_ids=target_class_ids,
                timeslot_id=timeslot_id,
                day=day,
                period=ts.period,
                start_time=start_time,
                end_time=end_time,
                week_type=target_week,
            )
        )

        for class_id in target_class_ids:
            class_occupied_by_week_slot[(target_week, timeslot_id)].add(class_id)
        for teacher_id in target_teacher_ids:
            teacher_occupied_by_week_slot[(target_week, timeslot_id)].add(teacher_id)
        units_by_subject_week[(subject_id, target_week)] += 1

    if not additions:
        return schedule_items
    return schedule_items + additions


def _fill_reduced_tail_shortage_for_partial_weeks(
    data: ScheduleRequest,
    schedule_items: List[ScheduledItem],
    timeslot_units_map: Dict[str, int],
) -> List[ScheduledItem]:
    """
    In partial alternating schedules, try to add missing odd 45-minute units
    (e.g. 3x45 subjects currently at 2x45) using reduced-tail block spill slots.
    """
    if not data.alternating_weeks_enabled or not schedule_items:
        return schedule_items

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for se in block.subject_entries:
            linked_block_ids[se.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            linked_block_ids[subject_id].add(block.id)

    allowed_slots_by_subject: Dict[str, Set[str]] = {}
    allowed_weeks_by_subject: Dict[str, Set[str]] = {}
    for subject in data.subjects:
        allowed_slots_by_subject[subject.id] = _compute_allowed_timeslots(
            subject,
            all_timeslot_ids,
            block_to_timeslots,
            timeslots_by_id,
        )
        allowed_weeks_by_subject[subject.id] = _compute_allowed_weeks(
            subject,
            True,
            blocks_by_id,
            linked_block_ids,
        )

    teacher_unavailable: Dict[str, Set[str]] = defaultdict(set)
    teachers_by_id = {t.id: t for t in data.teachers}
    for teacher in data.teachers:
        teacher_unavailable[teacher.id] |= set(teacher.unavailable_timeslots)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable" and assignment.teacher_id in teachers_by_id:
                teacher_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    class_occupied_by_week_slot: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    teacher_occupied_by_week_slot: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    units_by_subject_week: Dict[Tuple[str, str], int] = defaultdict(int)
    existing_reduced_tail_sigs: Set[Tuple[str, str, str, str, str]] = set()

    for item in schedule_items:
        week = item.week_type or "base"
        if week not in {"A", "B"}:
            continue
        for class_id in item.class_ids:
            class_occupied_by_week_slot[(week, item.timeslot_id)].add(class_id)
        for teacher_id in _scheduled_item_teacher_ids(item):
            teacher_occupied_by_week_slot[(week, item.timeslot_id)].add(teacher_id)
        units_by_subject_week[(item.subject_id, week)] += _item_units(item, timeslot_units_map)

        if item.start_time and item.end_time and _item_units(item, timeslot_units_map) == 1:
            existing_reduced_tail_sigs.add(
                (item.subject_id, week, item.timeslot_id, item.start_time, item.end_time)
            )

    reduced_tail_span_by_week_class_slot: Dict[Tuple[str, str, str], Tuple[str, str]] = {}
    for block in data.blocks:
        if not block.class_ids:
            continue
        for occ in block.occurrences:
            occ_week = (occ.week_type or "both").upper()
            target_weeks = ["A", "B"] if occ_week == "BOTH" else [occ_week]
            matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids

            occ_start = _to_minutes(occ.start_time)
            occ_end = _to_minutes(occ.end_time)
            if occ_start is None or occ_end is None:
                continue

            for ts_id in matched_slots:
                ts = timeslots_by_id.get(ts_id)
                if not ts:
                    continue
                ts_start = _to_minutes(ts.start_time)
                ts_end = _to_minutes(ts.end_time)
                if ts_start is None or ts_end is None or ts_end <= ts_start:
                    continue
                if not (occ_start < ts_start < occ_end < ts_end):
                    continue

                reduced_start_min = ts_end - 45
                if reduced_start_min < ts_start:
                    continue
                if occ_end > reduced_start_min:
                    continue

                reduced_span = (_minutes_to_hhmm(reduced_start_min), _minutes_to_hhmm(ts_end))
                for week in target_weeks:
                    if week not in {"A", "B"}:
                        continue
                    for class_id in block.class_ids:
                        reduced_tail_span_by_week_class_slot[(week, class_id, ts_id)] = reduced_span

    def _slot_sort_key(ts_id: str) -> Tuple[int, int]:
        ts = timeslots_by_id[ts_id]
        day_index = DAY_ORDER_INDEX.get((ts.day or "").lower(), 99)
        return (day_index, ts.period)

    additions: List[ScheduledItem] = []
    candidate_subjects = sorted(
        data.subjects,
        key=lambda s: (
            -(
                max(0, 2 * int(s.sessions_per_week or 0) - (
                    units_by_subject_week.get((s.id, "A"), 0)
                    + units_by_subject_week.get((s.id, "B"), 0)
                ))
            ),
            s.id,
        ),
    )

    for subject in candidate_subjects:
        nominal_units = max(0, int(subject.sessions_per_week or 0))
        if nominal_units <= 0 or (nominal_units % 2) == 0:
            continue

        target_two_week_units = 2 * nominal_units
        current_two_week_units = (
            units_by_subject_week.get((subject.id, "A"), 0)
            + units_by_subject_week.get((subject.id, "B"), 0)
        )
        # Only fill subjects with an actual two-week shortage.
        if current_two_week_units >= target_two_week_units:
            continue

        subject_id = subject.id
        class_ids = list(subject.class_ids or [])
        if not class_ids:
            continue
        teacher_ids = _subject_teacher_ids(subject)
        primary_teacher_id = teacher_ids[0] if teacher_ids else ""

        for week in ("A", "B"):
            if week not in allowed_weeks_by_subject.get(subject_id, {"A", "B"}):
                continue

            current_two_week_units = (
                units_by_subject_week.get((subject_id, "A"), 0)
                + units_by_subject_week.get((subject_id, "B"), 0)
            )
            if current_two_week_units >= target_two_week_units:
                break

            missing_units = nominal_units - units_by_subject_week.get((subject_id, week), 0)
            if missing_units <= 0:
                continue

            candidate_slots = sorted(
                list(allowed_slots_by_subject.get(subject_id, set())),
                key=_slot_sort_key,
            )

            for ts_id in candidate_slots:
                if missing_units <= 0:
                    break

                reduced_spans = {
                    reduced_tail_span_by_week_class_slot[(week, class_id, ts_id)]
                    for class_id in class_ids
                    if (week, class_id, ts_id) in reduced_tail_span_by_week_class_slot
                }
                if len(reduced_spans) != 1:
                    continue

                start_time, end_time = next(iter(reduced_spans))
                sig = (subject_id, week, ts_id, start_time, end_time)
                if sig in existing_reduced_tail_sigs:
                    continue

                if any(class_id in class_occupied_by_week_slot[(week, ts_id)] for class_id in class_ids):
                    continue
                if any(ts_id in teacher_unavailable.get(teacher_id, set()) for teacher_id in teacher_ids):
                    continue
                if any(teacher_id in teacher_occupied_by_week_slot[(week, ts_id)] for teacher_id in teacher_ids):
                    continue

                ts = timeslots_by_id.get(ts_id)
                if not ts:
                    continue

                item = ScheduledItem(
                    subject_id=subject_id,
                    subject_name=subject.name,
                    teacher_id=primary_teacher_id,
                    teacher_ids=teacher_ids,
                    class_ids=class_ids,
                    timeslot_id=ts_id,
                    day=ts.day,
                    period=ts.period,
                    start_time=start_time,
                    end_time=end_time,
                    week_type=week,
                )
                additions.append(item)

                for class_id in class_ids:
                    class_occupied_by_week_slot[(week, ts_id)].add(class_id)
                for teacher_id in teacher_ids:
                    teacher_occupied_by_week_slot[(week, ts_id)].add(teacher_id)
                units_by_subject_week[(subject_id, week)] += 1
                existing_reduced_tail_sigs.add(sig)
                missing_units -= 1

    if not additions:
        return schedule_items
    return schedule_items + additions


def _fill_regular_slot_shortage_for_partial_weeks(
    data: ScheduleRequest,
    schedule_items: List[ScheduledItem],
    timeslot_units_map: Dict[str, int],
) -> List[ScheduledItem]:
    """
    In partial alternating schedules, fill missing full 90-min sessions as
    standalone A-only or B-only placements.  A/B pairing is a preference, not
    a hard requirement — when the opposite week could not be placed earlier
    (e.g. the odd last session of an odd sessions_per_week subject), any free
    slot in either week is acceptable.
    """
    if not data.alternating_weeks_enabled or not schedule_items:
        return schedule_items

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}
    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for se in block.subject_entries:
            linked_block_ids[se.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            linked_block_ids[subject_id].add(block.id)

    block_subject_ids: Set[str] = set()
    for block in data.blocks:
        for se in block.subject_entries:
            block_subject_ids.add(se.subject_id)
        for sid in block.subject_ids:
            block_subject_ids.add(sid)

    allowed_slots_by_subject: Dict[str, Set[str]] = {}
    allowed_weeks_by_subject: Dict[str, Set[str]] = {}
    for subject in data.subjects:
        allowed_slots_by_subject[subject.id] = _compute_allowed_timeslots(
            subject, all_timeslot_ids, block_to_timeslots, timeslots_by_id,
        )
        allowed_weeks_by_subject[subject.id] = _compute_allowed_weeks(
            subject, True, blocks_by_id, linked_block_ids,
        )

    teacher_unavailable: Dict[str, Set[str]] = defaultdict(set)
    teachers_by_id = {t.id: t for t in data.teachers}
    for teacher in data.teachers:
        teacher_unavailable[teacher.id] |= set(teacher.unavailable_timeslots)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable" and assignment.teacher_id in teachers_by_id:
                teacher_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    class_occupied_by_week_slot: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    teacher_occupied_by_week_slot: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    units_by_subject_week: Dict[Tuple[str, str], int] = defaultdict(int)
    days_by_subject_week: Dict[Tuple[str, str], Set[str]] = defaultdict(set)

    for item in schedule_items:
        week = item.week_type or "base"
        if week not in {"A", "B"}:
            continue
        for class_id in item.class_ids:
            class_occupied_by_week_slot[(week, item.timeslot_id)].add(class_id)
        for teacher_id in _scheduled_item_teacher_ids(item):
            teacher_occupied_by_week_slot[(week, item.timeslot_id)].add(teacher_id)
        units_by_subject_week[(item.subject_id, week)] += _item_units(item, timeslot_units_map)
        days_by_subject_week[(item.subject_id, week)].add(item.day)

    def _slot_sort_key(ts_id: str) -> Tuple[int, int]:
        ts = timeslots_by_id[ts_id]
        day_index = DAY_ORDER_INDEX.get((ts.day or "").lower(), 99)
        return (day_index, ts.period)

    additions: List[ScheduledItem] = []

    candidate_subjects = sorted(
        data.subjects,
        key=lambda s: (
            -(
                max(0, 2 * int(s.sessions_per_week or 0) - (
                    units_by_subject_week.get((s.id, "A"), 0)
                    + units_by_subject_week.get((s.id, "B"), 0)
                ))
            ),
            s.id,
        ),
    )

    for subject in candidate_subjects:
        if subject.id in block_subject_ids:
            continue
        nominal = max(0, int(subject.sessions_per_week or 0))
        if nominal <= 0:
            continue
        if not subject.class_ids:
            continue

        target_total = 2 * nominal
        hi = nominal + 1  # per-week upper bound

        a_units = units_by_subject_week.get((subject.id, "A"), 0)
        b_units = units_by_subject_week.get((subject.id, "B"), 0)
        if a_units + b_units >= target_total:
            continue

        teacher_ids = _subject_teacher_ids(subject)
        primary_teacher_id = teacher_ids[0] if teacher_ids else ""
        class_ids = list(subject.class_ids)
        allowed_slots = sorted(allowed_slots_by_subject.get(subject.id, set()), key=_slot_sort_key)
        allowed_weeks = allowed_weeks_by_subject.get(subject.id, {"A", "B"})

        made_progress = True
        while made_progress and (a_units + b_units) < target_total:
            made_progress = False

            # Determine which week(s) to try: prefer the lighter week, but respect hi bound.
            weeks_to_try: List[str] = []
            if "A" in allowed_weeks and a_units < hi:
                weeks_to_try.append("A")
            if "B" in allowed_weeks and b_units < hi:
                # Insert B before A if B is lighter
                if weeks_to_try and b_units < a_units:
                    weeks_to_try.insert(0, "B")
                else:
                    weeks_to_try.append("B")

            for target_week in weeks_to_try:
                current_week_units = a_units if target_week == "A" else b_units
                if current_week_units >= hi:
                    continue

                existing_days = days_by_subject_week.get((subject.id, target_week), set())
                placed = False

                # Only place on a day the subject does not already use in that week.
                # Allowing same-day fallback can create day-repeat violations that
                # cause _success_response_with_hard_rules to reject the whole schedule.
                for prefer_new_day in (True,):
                    # Try non-excluded slots first; fall back to excluded-override slots
                    # only if nothing else is available (low-priority use of excluded times).
                    subject_class_ids_set = set(class_ids)
                    def _ts_is_excluded_override(ts_obj: object) -> bool:
                        if not getattr(ts_obj, "excluded_from_generation", False):
                            return False
                        allowed_cids = set(getattr(ts_obj, "generation_allowed_class_ids", []) or [])
                        return bool(subject_class_ids_set and subject_class_ids_set.issubset(allowed_cids))
                    slot_pass_candidates = [
                        (ts_id, False) for ts_id in allowed_slots
                        if timeslots_by_id.get(ts_id) and not getattr(timeslots_by_id[ts_id], "excluded_from_generation", False)
                    ] + [
                        (ts_id, True) for ts_id in allowed_slots
                        if timeslots_by_id.get(ts_id) and _ts_is_excluded_override(timeslots_by_id[ts_id])
                    ]
                    for ts_id, _is_excluded_override in slot_pass_candidates:
                        ts = timeslots_by_id.get(ts_id)
                        if not ts:
                            continue
                        slot_units = timeslot_units_map.get(ts_id, 1)
                        if slot_units != 2:
                            # Only place full 90-min sessions in this pass.
                            continue
                        if current_week_units + slot_units > hi:
                            continue

                        if ts.day in existing_days:
                            continue

                        if any(
                            class_id in class_occupied_by_week_slot[(target_week, ts_id)]
                            for class_id in class_ids
                        ):
                            continue
                        if any(ts_id in teacher_unavailable.get(tid, set()) for tid in teacher_ids):
                            continue
                        if any(
                            tid in teacher_occupied_by_week_slot[(target_week, ts_id)]
                            for tid in teacher_ids
                        ):
                            continue

                        item = ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=primary_teacher_id,
                            teacher_ids=teacher_ids,
                            class_ids=class_ids,
                            timeslot_id=ts_id,
                            day=ts.day,
                            period=ts.period,
                            start_time=None,
                            end_time=None,
                            week_type=target_week,
                        )
                        additions.append(item)
                        for class_id in class_ids:
                            class_occupied_by_week_slot[(target_week, ts_id)].add(class_id)
                        for tid in teacher_ids:
                            teacher_occupied_by_week_slot[(target_week, ts_id)].add(tid)
                        units_by_subject_week[(subject.id, target_week)] += slot_units
                        days_by_subject_week[(subject.id, target_week)].add(ts.day)
                        if target_week == "A":
                            a_units += slot_units
                        else:
                            b_units += slot_units

                        placed = True
                        made_progress = True
                        break
                    if placed:
                        break
                if placed:
                    break

    if not additions:
        return schedule_items
    return schedule_items + additions


def _rebalance_1tmt_naturfag_samf_partial(
    data: ScheduleRequest,
    schedule_items: List[ScheduledItem],
) -> List[ScheduledItem]:
    """
    Targeted partial-week rebalance for 1TMT:
    - Move Naturfag from Thu-2 (B) to Fri-4 (B) when possible.
    - Place Samfunnskunnskap at Thu-2 (B).
    - If Samf teacher is blocked at Thu-2 by Norsk vg3 (3STE), try moving
      that blocker to a feasible Monday/Friday slot first.
    """
    if not data.alternating_weeks_enabled or not schedule_items:
        return schedule_items

    week = "B"
    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    if "Thu-2" not in timeslots_by_id or "Fri-4" not in timeslots_by_id:
        return schedule_items

    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())
    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, data.timeslots) & all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for se in block.subject_entries:
            linked_block_ids[se.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            linked_block_ids[subject_id].add(block.id)

    naturfag_subject = next(
        (
            s
            for s in data.subjects
            if "class_1tmt" in (s.class_ids or []) and "naturfag" in (s.name or "").lower()
        ),
        None,
    )
    samf_subject = next(
        (
            s
            for s in data.subjects
            if "class_1tmt" in (s.class_ids or []) and "samfunnskunnskap" in (s.name or "").lower()
        ),
        None,
    )
    if not naturfag_subject or not samf_subject:
        return schedule_items

    naturfag_teacher_ids = _subject_teacher_ids(naturfag_subject)
    samf_teacher_ids = _subject_teacher_ids(samf_subject)
    if not samf_teacher_ids:
        return schedule_items

    allowed_slots_naturfag = _compute_allowed_timeslots(
        naturfag_subject,
        all_timeslot_ids,
        block_to_timeslots,
        timeslots_by_id,
    )
    allowed_slots_samf = _compute_allowed_timeslots(
        samf_subject,
        all_timeslot_ids,
        block_to_timeslots,
        timeslots_by_id,
    )
    allowed_weeks_naturfag = _compute_allowed_weeks(
        naturfag_subject,
        True,
        blocks_by_id,
        linked_block_ids,
    )
    allowed_weeks_samf = _compute_allowed_weeks(
        samf_subject,
        True,
        blocks_by_id,
        linked_block_ids,
    )
    if week not in allowed_weeks_naturfag or week not in allowed_weeks_samf:
        return schedule_items
    if "Fri-4" not in allowed_slots_naturfag or "Thu-2" not in allowed_slots_samf:
        return schedule_items

    teacher_unavailable: Dict[str, Set[str]] = defaultdict(set)
    teachers_by_id = {t.id: t for t in data.teachers}
    for teacher in data.teachers:
        teacher_unavailable[teacher.id] |= set(teacher.unavailable_timeslots)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable" and assignment.teacher_id in teachers_by_id:
                teacher_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    working_items = list(schedule_items)

    def _slot_conflict_for_subject(
        items: List[ScheduledItem],
        subject: Subject,
        slot_id: str,
        planning_week: str,
        subject_teacher_ids: List[str],
        ignore_idx: int | None = None,
    ) -> bool:
        if any(slot_id in teacher_unavailable.get(tid, set()) for tid in subject_teacher_ids):
            return True

        subject_classes = set(subject.class_ids or [])
        for idx, existing in enumerate(items):
            if ignore_idx is not None and idx == ignore_idx:
                continue
            if (existing.week_type or "base") != planning_week:
                continue
            if existing.timeslot_id != slot_id:
                continue

            existing_classes = set(existing.class_ids or [])
            if subject_classes & existing_classes:
                return True

            existing_teachers = set(_scheduled_item_teacher_ids(existing))
            if any(tid in existing_teachers for tid in subject_teacher_ids):
                return True
        return False

    naturfag_idx = next(
        (
            idx
            for idx, item in enumerate(working_items)
            if item.subject_id == naturfag_subject.id
            and (item.week_type or "base") == week
            and item.timeslot_id == "Thu-2"
            and not (item.start_time or item.end_time)
        ),
        None,
    )
    if naturfag_idx is None:
        return schedule_items

    # If Samf teacher is blocked at Thu-2, try to relocate one blocker first.
    blockers = [
        idx
        for idx, item in enumerate(working_items)
        if (item.week_type or "base") == week
        and item.timeslot_id == "Thu-2"
        and any(tid in set(_scheduled_item_teacher_ids(item)) for tid in samf_teacher_ids)
        and item.subject_id != samf_subject.id
    ]

    if blockers:
        blocker_idx = blockers[0]
        blocker_item = working_items[blocker_idx]
        blocker_subject = subjects_by_id.get(blocker_item.subject_id)
        if not blocker_subject or (blocker_item.start_time or blocker_item.end_time):
            return schedule_items

        blocker_teacher_ids = _subject_teacher_ids(blocker_subject)
        blocker_allowed_slots = _compute_allowed_timeslots(
            blocker_subject,
            all_timeslot_ids,
            block_to_timeslots,
            timeslots_by_id,
        )

        preferred_order = ["Mon-1", "Mon-4", "Fri-1", "Fri-4", "Tue-1", "Wed-1"]
        remaining_slots = sorted(
            [slot_id for slot_id in blocker_allowed_slots if slot_id not in set(preferred_order)],
            key=lambda slot_id: (
                DAY_ORDER_INDEX.get((timeslots_by_id[slot_id].day or "").lower(), 99),
                timeslots_by_id[slot_id].period,
            ),
        )
        candidate_slots = [slot_id for slot_id in preferred_order if slot_id in blocker_allowed_slots] + remaining_slots

        moved_blocker = False
        for candidate_slot in candidate_slots:
            if candidate_slot == blocker_item.timeslot_id:
                continue
            if _slot_conflict_for_subject(
                working_items,
                blocker_subject,
                candidate_slot,
                week,
                blocker_teacher_ids,
                ignore_idx=blocker_idx,
            ):
                continue

            ts = timeslots_by_id[candidate_slot]
            blocker_item.timeslot_id = candidate_slot
            blocker_item.day = ts.day
            blocker_item.period = ts.period
            blocker_item.start_time = None
            blocker_item.end_time = None
            moved_blocker = True
            break

        if not moved_blocker:
            return schedule_items

    # Move Naturfag Thu-2(B) -> Fri-4(B).
    if _slot_conflict_for_subject(
        working_items,
        naturfag_subject,
        "Fri-4",
        week,
        naturfag_teacher_ids,
        ignore_idx=naturfag_idx,
    ):
        return schedule_items

    naturfag_item = working_items[naturfag_idx]
    naturfag_item.timeslot_id = "Fri-4"
    naturfag_item.day = timeslots_by_id["Fri-4"].day
    naturfag_item.period = timeslots_by_id["Fri-4"].period
    naturfag_item.start_time = None
    naturfag_item.end_time = None

    # Place Samfunnskunnskap at Thu-2(B) as a full 90-minute slot.
    if any(
        (item.week_type or "base") == week
        and item.subject_id == samf_subject.id
        and item.timeslot_id == "Thu-2"
        for item in working_items
    ):
        return working_items

    if _slot_conflict_for_subject(
        working_items,
        samf_subject,
        "Thu-2",
        week,
        samf_teacher_ids,
    ):
        return schedule_items

    working_items.append(
        ScheduledItem(
            subject_id=samf_subject.id,
            subject_name=samf_subject.name,
            teacher_id=samf_teacher_ids[0],
            teacher_ids=samf_teacher_ids,
            class_ids=list(samf_subject.class_ids or []),
            timeslot_id="Thu-2",
            day=timeslots_by_id["Thu-2"].day,
            period=timeslots_by_id["Thu-2"].period,
            week_type=week,
        )
    )

    return working_items


def _enforce_cp_sat_link_sync(
    data: ScheduleRequest,
    schedule_items: List[ScheduledItem],
) -> List[ScheduledItem]:
    """
    Post-processing pass ensuring all members of a link_group_id
    (fellesfag, single class each) end up at the same (ts_id, week_type) slots.

    This is needed because force-placed link-group leaders are pre-placed
    outside the CP-SAT model, so the CP-SAT link constraint never fires for them.
    The fill functions then place each member independently.

    Strategy:
    - Use the member with the most placements as the reference (canonical slots).
    - Re-place all other members at those same slots.
    - Teacher and class hard conflicts are still respected (skip conflicting slots).
    - allowed_timeslots restrictions are overridden: the link constraint takes
      priority, otherwise a force-placed leader outside a follower's
      allowed_timeslots would make perfect sync impossible.
    - Within the same link group, shared teachers (combined-class scenario) are
      allowed at the same slot; only cross-group/non-linked teacher conflicts
      are blocked.
    """
    # Identify non-block link groups.
    block_subject_ids: Set[str] = set()
    for _b in data.blocks:
        for _e in _b.subject_entries:
            block_subject_ids.add(_e.subject_id)
        for _sid in _b.subject_ids:
            block_subject_ids.add(_sid)

    link_members_by_group: Dict[str, List[str]] = defaultdict(list)
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    for subject in data.subjects:
        if subject.id in block_subject_ids:
            continue
        gid = _subject_link_group_id(subject)
        if not gid or subject.subject_type != "fellesfag" or len(subject.class_ids or []) != 1:
            continue
        link_members_by_group[gid].append(subject.id)

    active_groups: Dict[str, List[str]] = {}
    for gid, members in link_members_by_group.items():
        unique = list(dict.fromkeys(members))
        if len(unique) >= 2:
            active_groups[gid] = unique

    if not active_groups:
        return schedule_items

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    all_linked_ids: Set[str] = {sid for members in active_groups.values() for sid in members}

    # Index items by subject.
    items_by_subject: Dict[str, List[ScheduledItem]] = defaultdict(list)
    for item in schedule_items:
        items_by_subject[item.subject_id].append(item)

    # Baseline occupancy from NON-linked items only.
    # Class occupancy is updated per-group as we go (different classes can't share a slot).
    # Teacher occupancy uses a fixed baseline per group (within-group shared teachers are allowed).
    class_occupied: Set[Tuple[str, str, str]] = set()   # (class_id, ts_id, week_key)
    baseline_teacher_occupied: Set[Tuple[str, str, str]] = set()  # (teacher_id, ts_id, week_key)
    for item in schedule_items:
        if item.subject_id in all_linked_ids:
            continue
        week_key = item.week_type or "base"
        for cid in item.class_ids:
            class_occupied.add((cid, item.timeslot_id, week_key))
        for tid in _scheduled_item_teacher_ids(item):
            baseline_teacher_occupied.add((tid, item.timeslot_id, week_key))

    # Start result with non-linked items; linked items are rebuilt below.
    result: List[ScheduledItem] = [
        item for item in schedule_items if item.subject_id not in all_linked_ids
    ]

    for gid, member_ids in active_groups.items():
        # Reference: member with the most placed sessions.
        ref_id = max(member_ids, key=lambda sid: len(items_by_subject.get(sid, [])))
        ref_items = items_by_subject.get(ref_id, [])
        if not ref_items:
            _solver_log(f"[LINK-SYNC] group {gid}: no reference placements, skipping")
            for mid in member_ids:
                result.extend(items_by_subject.get(mid, []))
            continue

        ref_slot_map: Dict[Tuple[str, Optional[str]], ScheduledItem] = {
            (item.timeslot_id, item.week_type): item for item in ref_items
        }
        _solver_log(
            f"[LINK-SYNC] group {gid}: ref={ref_id}, "
            f"{len(ref_slot_map)} canonical slots"
        )

        # Snapshot teacher occupancy baseline before this group (prevents cross-group conflicts
        # while allowing shared teachers within the same link group).
        group_baseline_teacher = set(baseline_teacher_occupied)
        group_new_items: List[Tuple[ScheduledItem, List[str], List[str]]] = []

        for member_id in member_ids:
            member_subject = subjects_by_id.get(member_id)
            if not member_subject:
                continue
            member_teacher_ids = _subject_teacher_ids(member_subject)
            primary_teacher_id = member_teacher_ids[0] if member_teacher_ids else ""
            member_class_ids = list(member_subject.class_ids or [])

            for (ts_id, week_type), ref_item in sorted(
                ref_slot_map.items(), key=lambda kv: (kv[0][1] or "", kv[0][0])
            ):
                week_key = week_type or "base"

                # Hard class conflict: another (non-linked) subject already occupies this slot.
                if any((cid, ts_id, week_key) in class_occupied for cid in member_class_ids):
                    _solver_log(
                        f"[LINK-SYNC] {member_id}: class conflict at {ts_id}/{week_key}, skipping"
                    )
                    continue

                # Hard teacher conflict against baseline only (allows shared teachers in group).
                if any((tid, ts_id, week_key) in group_baseline_teacher for tid in member_teacher_ids):
                    _solver_log(
                        f"[LINK-SYNC] {member_id}: teacher conflict at {ts_id}/{week_key}, skipping"
                    )
                    continue

                ts = timeslots_by_id.get(ts_id)
                if not ts:
                    continue

                new_item = ScheduledItem(
                    subject_id=member_id,
                    subject_name=member_subject.name,
                    teacher_id=primary_teacher_id,
                    teacher_ids=member_teacher_ids,
                    class_ids=member_class_ids,
                    timeslot_id=ts_id,
                    day=ts.day,
                    period=ts.period,
                    start_time=ref_item.start_time,
                    end_time=ref_item.end_time,
                    week_type=week_type,
                )
                result.append(new_item)
                group_new_items.append((new_item, member_teacher_ids, member_class_ids))

                # Update class occupancy immediately so other members in the same group
                # for DIFFERENT classes can't inadvertently double-book (classes need
                # separate rooms even in combined lessons handled by the same teacher).
                for cid in member_class_ids:
                    class_occupied.add((cid, ts_id, week_key))

        # After the full group is processed, mark teacher occupancy so later groups
        # and later link group iterations see the correct teacher load.
        for new_item, teacher_ids, _ in group_new_items:
            wk = new_item.week_type or "base"
            for tid in teacher_ids:
                baseline_teacher_occupied.add((tid, new_item.timeslot_id, wk))

    return result


def _generate_schedule_cp_sat_experimental(
    data: ScheduleRequest,
    solver_timeout_seconds: int,
    random_seed: int = 0,
) -> ScheduleResponse:
    active_timeslots = list(data.timeslots)
    if not active_timeslots:
        return ScheduleResponse(status="infeasible", message="No active timeslots available.", schedule=[])

    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in active_timeslots}
    all_timeslot_ids: Set[str] = set(timeslots_by_id.keys())
    timeslot_units_by_id: Dict[str, int] = {t.id: _timeslot_45m_units(t) for t in active_timeslots}
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    teachers_by_id: Dict[str, Any] = {t.id: t for t in data.teachers}

    class_to_base_room: Dict[str, str] = {
        cls.id: cls.base_room_id
        for cls in data.classes
        if cls.base_room_id
    }

    block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, active_timeslots) & all_timeslot_ids)
        if not block.occurrences:
            slot_set |= (set(block.timeslot_ids) & all_timeslot_ids)
        block_to_timeslots[block.id] = slot_set

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        for entry in block.subject_entries:
            if entry.subject_id in subjects_by_id:
                linked_block_ids[entry.subject_id].add(block.id)
        for subject_id in block.subject_ids:
            if subject_id in subjects_by_id:
                linked_block_ids[subject_id].add(block.id)

    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    teacher_meeting_unavailable: Dict[str, Set[str]] = defaultdict(set)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable":
                teacher_meeting_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    week_labels = ["A", "B"] if data.alternating_weeks_enabled else ["base"]

    # Ordering: meetings (teacher_meeting_unavailable already built above) →
    #           forced subjects → blocks → CP-SAT subjects.

    # Shared occupancy sets — populated in priority order so CP-SAT subjects
    # see all pre-placed occupancy when their domains are filtered.
    class_block_occupied: Set[Tuple[str, str, str]] = set()   # (class_id, ts_id, week_key)
    teacher_block_occupied: Set[Tuple[str, str, str]] = set()  # (teacher_id, ts_id, week_key)

    # Seed teacher_block_occupied with meeting unavailability so blocks/CP-SAT
    # subjects both respect teacher meeting times.
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable":
                for week_key in week_labels:
                    teacher_block_occupied.add((assignment.teacher_id, meeting.timeslot_id, week_key))

    # === FORCED-SUBJECT PRE-PLACEMENT (priority 1) ===
    # Subjects with force_place=True are placed directly at their forced timeslot
    # for every week, regardless of any occupancy conflicts.
    forced_schedule_items: List[ScheduledItem] = []
    forced_subject_ids: Set[str] = set()
    # Forced class occupancy is tracked SEPARATELY so that block placement (priority 2)
    # is NOT blocked by force-placed subjects.  A force-placed Kroppsøving and a block
    # occurrence are both manually placed and can legally coexist for the same class.
    # After block processing we merge this into class_block_occupied so CP-SAT
    # non-block subjects still avoid force-placed slots.
    forced_class_occupied: Set[Tuple[str, str, str]] = set()  # (class_id, ts_id, week_key)

    for subject in data.subjects:
        forced_ts_ids_fp = _get_forced_ts_ids(subject)
        if not (getattr(subject, "force_place", False) and forced_ts_ids_fp):
            continue
        teacher_ids_forced = _subject_teacher_ids(subject)
        primary_teacher_id_forced = teacher_ids_forced[0] if teacher_ids_forced else ""
        forced_subject_ids.add(subject.id)
        for forced_ts_id_fp in forced_ts_ids_fp:
            ts_fp = timeslots_by_id.get(forced_ts_id_fp)
            if not ts_fp:
                continue
            _wt_dict_fp = getattr(subject, "force_timeslot_week_types", None) or {}
            _global_wt_fp = (getattr(subject, "force_week_type", "both") or "both").strip().lower()
            _slot_wt_fp = (_wt_dict_fp.get(forced_ts_id_fp) or _global_wt_fp).strip().lower()
            for week_key in week_labels:
                if _slot_wt_fp == "a" and week_key != "A":
                    continue
                if _slot_wt_fp == "b" and week_key != "B":
                    continue
                week_type_for_item = None if week_key == "base" else week_key
                forced_schedule_items.append(
                    ScheduledItem(
                        subject_id=subject.id,
                        subject_name=subject.name,
                        teacher_id=primary_teacher_id_forced,
                        teacher_ids=teacher_ids_forced,
                        class_ids=list(subject.class_ids or []),
                        timeslot_id=forced_ts_id_fp,
                        day=ts_fp.day,
                        period=ts_fp.period or 0,
                        week_type=week_type_for_item,
                    )
                )
                for class_id in (subject.class_ids or []):
                    forced_class_occupied.add((class_id, forced_ts_id_fp, week_key))
                for tid in teacher_ids_forced:
                    if tid:
                        teacher_block_occupied.add((tid, forced_ts_id_fp, week_key))

    # === BLOCK PRE-PLACEMENT (priority 2) ===
    # All subjects referenced in any block are placed directly from block occurrences.
    # They are immovable — CP-SAT only handles remaining non-block subjects.
    block_subject_ids: Set[str] = set()
    for block in data.blocks:
        for entry in block.subject_entries:
            block_subject_ids.add(entry.subject_id)
        for sid in (block.subject_ids or []):
            block_subject_ids.add(sid)

    block_schedule_items: List[ScheduledItem] = []

    for block in data.blocks:
        all_entries: List[BlockSubjectEntry] = list(block.subject_entries)
        existing_entry_sids = {e.subject_id for e in all_entries}
        for sid in (block.subject_ids or []):
            if sid not in existing_entry_sids:
                all_entries.append(BlockSubjectEntry(subject_id=sid))

        for occ in block.occurrences:
            occ_week_raw = (occ.week_type or "both").strip().upper()
            if occ_week_raw in ("BOTH", ""):
                occ_week_keys = list(week_labels)
            elif occ_week_raw == "A":
                occ_week_keys = ["A"] if "A" in week_labels else list(week_labels)
            elif occ_week_raw == "B":
                occ_week_keys = ["B"] if "B" in week_labels else list(week_labels)
            else:
                occ_week_keys = list(week_labels)

            overlapping_ts_ids = _timeslots_overlapping_occurrence(occ, active_timeslots) & all_timeslot_ids
            overlapping_sorted = sorted(
                [timeslots_by_id[t] for t in overlapping_ts_ids if t in timeslots_by_id],
                key=lambda t: (t.period if t.period is not None else 0),
            )
            primary_ts = overlapping_sorted[0] if overlapping_sorted else None
            primary_ts_id = primary_ts.id if primary_ts else f"{occ.day}-blk-{block.id}"
            primary_period = (primary_ts.period if primary_ts is not None else 0) or 0

            for entry in all_entries:
                subject = subjects_by_id.get(entry.subject_id)
                if not subject:
                    continue
                entry_tids: List[str] = []
                if getattr(entry, "teacher_id", ""):
                    entry_tids.append(entry.teacher_id)
                entry_tids.extend(getattr(entry, "teacher_ids", []) or [])
                if not entry_tids:
                    entry_tids = _subject_teacher_ids(subject)
                entry_tids = list(dict.fromkeys([t for t in entry_tids if t]))
                primary_teacher_id = entry_tids[0] if entry_tids else ""

                for week_key in occ_week_keys:
                    week_type_for_item = None if week_key == "base" else week_key
                    # Only include classes that haven't already been claimed by an
                    # earlier block at this timeslot (first-defined block wins).
                    eligible_classes = [
                        c for c in (block.class_ids or [])
                        if not any(
                            (c, ts_id, week_key) in class_block_occupied
                            for ts_id in overlapping_ts_ids
                        )
                    ]
                    if not eligible_classes:
                        continue
                    block_schedule_items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=primary_teacher_id,
                            teacher_ids=entry_tids,
                            class_ids=eligible_classes,
                            timeslot_id=primary_ts_id,
                            day=occ.day,
                            period=primary_period,
                            start_time=occ.start_time,
                            end_time=occ.end_time,
                            week_type=week_type_for_item,
                        )
                    )

            # Mark ALL overlapping timeslots busy (block classes + block teachers).
            # Done after entry loop so we don't repeat per-entry.
            for ts_id in overlapping_ts_ids:
                for week_key in occ_week_keys:
                    for class_id in (block.class_ids or []):
                        class_block_occupied.add((class_id, ts_id, week_key))
                    for entry in all_entries:
                        tids_occ: List[str] = []
                        if getattr(entry, "teacher_id", ""):
                            tids_occ.append(entry.teacher_id)
                        tids_occ.extend(getattr(entry, "teacher_ids", []) or [])
                        if not tids_occ:
                            s = subjects_by_id.get(entry.subject_id)
                            if s:
                                tids_occ = _subject_teacher_ids(s)
                        for teacher_id in tids_occ:
                            if teacher_id:
                                teacher_block_occupied.add((teacher_id, ts_id, week_key))

    # ── Merge forced occupancy after blocks ──────────────────────────────────
    # Now that block placement is complete, add forced-subject class occupancy so
    # CP-SAT non-block subjects still avoid force-placed timeslots.
    class_block_occupied |= forced_class_occupied

    # ── Tail-slot detection ───────────────────────────────────────────────────
    # A tail slot is a regular timeslot that a block occurrence overshoots into at
    # its start (occ_start < ts_start < occ_end < ts_end).  In that case only the
    # last 45 minutes of the underlying timeslot (ts_end-45 … ts_end) are available
    # for non-block subjects in block classes.  The reduced span is kept per
    # (class_id, ts_id) and is used in the variable / constraint build below.
    cp_sat_tail_span: Dict[Tuple[str, str], Tuple[str, str]] = {}  # (class_id, ts_id) → (start, end)
    for block in data.blocks:
        for occ in block.occurrences:
            occ_start = _to_minutes(occ.start_time)
            occ_end = _to_minutes(occ.end_time)
            if occ_start is None or occ_end is None:
                continue
            overlapping_ts_ids = _timeslots_overlapping_occurrence(occ, active_timeslots) & all_timeslot_ids
            for ts_id in overlapping_ts_ids:
                ts = timeslots_by_id[ts_id]
                ts_start = _to_minutes(ts.start_time)
                ts_end = _to_minutes(ts.end_time)
                if ts_start is None or ts_end is None or ts_end <= ts_start:
                    continue
                # Partial overlap: occ bisects the slot from the start.
                if not (occ_start < ts_start < occ_end < ts_end):
                    continue
                reduced_start_min = ts_end - 45
                if reduced_start_min < ts_start or occ_end > reduced_start_min:
                    continue
                reduced_span = (_minutes_to_hhmm(reduced_start_min), _minutes_to_hhmm(ts_end))
                for class_id in (block.class_ids or []):
                    cp_sat_tail_span[(class_id, ts_id)] = reduced_span

    # ts_id → set of class_ids that have a tail in this slot (for quick lookup)
    tail_classes_by_ts: Dict[str, Set[str]] = defaultdict(set)
    for (class_id, ts_id) in cp_sat_tail_span:
        tail_classes_by_ts[ts_id].add(class_id)

    def _is_tail_slot_for_subject(subject_obj: Subject, ts_id: str) -> bool:
        """True when ALL of the subject's classes have a tail span in ts_id."""
        if not subject_obj.class_ids:
            return False
        return all((c, ts_id) in cp_sat_tail_span for c in subject_obj.class_ids)

    def _tail_span_for_subject(subject_obj: Subject, ts_id: str) -> Tuple[str, str] | None:
        """Return the common tail span if all classes agree, else None."""
        spans = {cp_sat_tail_span[(c, ts_id)] for c in subject_obj.class_ids if (c, ts_id) in cp_sat_tail_span}
        if len(spans) == 1:
            return next(iter(spans))
        return None

    # ── Build CP-SAT model ───────────────────────────────────────────────────
    model = cp_model.CpModel()

    # x[subject_id, ts_id, week_key] – regular (full-slot) placement variable.
    x: Dict[Tuple[str, str, str], cp_model.IntVar] = {}
    # x_tail[subject_id, ts_id, week_key] – tail-slot (45-min) placement variable.
    # Only created for timeslots that are tail slots for this subject.
    x_tail: Dict[Tuple[str, str, str], cp_model.IntVar] = {}

    allowed_by_subject_week: Dict[Tuple[str, str], List[str]] = {}
    tail_slots_by_subject: Dict[str, List[str]] = {}  # subject_id → list of ts_ids that are tails

    use_ab = data.alternating_weeks_enabled  # shorthand

    for subject in data.subjects:
        if subject.id in block_subject_ids or subject.id in forced_subject_ids:
            continue  # Pre-placed directly; no CP-SAT variables needed.
        teacher_ids = _subject_teacher_ids(subject)
        allowed_slots = _compute_allowed_timeslots(
            subject,
            all_timeslot_ids,
            block_to_timeslots,
            timeslots_by_id,
        )
        forced_ts_id = (getattr(subject, "force_timeslot_id", "") or "").strip()
        if getattr(subject, "force_place", False) and forced_ts_id in all_timeslot_ids:
            allowed_slots.add(forced_ts_id)
        for _fp_ts in _get_forced_ts_ids(subject):
            if _fp_ts in all_timeslot_ids:
                allowed_slots.add(_fp_ts)
        for teacher_id in teacher_ids:
            if teacher_id in teachers_by_id:
                allowed_slots -= set(teachers_by_id[teacher_id].unavailable_timeslots)
            allowed_slots -= teacher_meeting_unavailable.get(teacher_id, set())

        subject_allowed_weeks = _compute_allowed_weeks(
            subject,
            data.alternating_weeks_enabled,
            blocks_by_id,
            linked_block_ids,
        )

        subject_class_ids_set = set(subject.class_ids or [])

        # Split allowed slots into regular and tail categories for this subject.
        tail_ts_ids: List[str] = []
        regular_ts_ids: List[str] = []
        for ts_id in sorted(allowed_slots):
            if _is_tail_slot_for_subject(subject, ts_id):
                tail_ts_ids.append(ts_id)
            else:
                regular_ts_ids.append(ts_id)
        tail_slots_by_subject[subject.id] = tail_ts_ids

        for week_key in week_labels:
            if week_key not in subject_allowed_weeks:
                allowed_by_subject_week[(subject.id, week_key)] = []
                continue
            # Regular slots: exclude timeslots fully occupied by block occurrences.
            slots_for_week = [
                ts_id for ts_id in regular_ts_ids
                if not any((c, ts_id, week_key) in class_block_occupied for c in subject_class_ids_set)
                and not any((t, ts_id, week_key) in teacher_block_occupied for t in teacher_ids)
            ]
            allowed_by_subject_week[(subject.id, week_key)] = slots_for_week
            for ts_id in slots_for_week:
                x[(subject.id, ts_id, week_key)] = model.NewBoolVar(f"x_{subject.id}_{ts_id}_{week_key}")

            # Tail slots: available even though block occupies the start of the slot.
            # The block marks the slot occupied for regular subjects, but tail slots
            # are explicitly allowed (the block only covers the first portion).
            for ts_id in tail_ts_ids:
                if any((t, ts_id, week_key) in teacher_block_occupied for t in teacher_ids):
                    continue  # Teacher is in block at this slot; can't use tail either.
                x_tail[(subject.id, ts_id, week_key)] = model.NewBoolVar(
                    f"xtail_{subject.id}_{ts_id}_{week_key}"
                )

    # ── Mirroring constraints (alternating weeks only) ───────────────────────
    # For every regular timeslot: if a subject is placed there in week A it MUST
    # also be placed there in week B (and vice versa).  This enforces mirror symmetry
    # for even-unit sessions.  Tail slots are handled separately below.
    if use_ab:
        for subject in data.subjects:
            if subject.id in block_subject_ids or subject.id in forced_subject_ids:
                continue
            for ts_id in allowed_by_subject_week.get((subject.id, "A"), []):
                key_a = (subject.id, ts_id, "A")
                key_b = (subject.id, ts_id, "B")
                if key_a in x and key_b in x:
                    model.Add(x[key_a] == x[key_b])

        # Tail slots: tail placement must also be mirrored (same slot, both weeks)
        # to count as "every-week" usage.  We allow a tail to be used in just one
        # week (making it an asymmetric extra) OR both weeks (every-week extra),
        # but NOT used in A only while the full slot is used in B or vice versa.
        # The odd-unit handling below regulates which mode is chosen per subject.
        # (No hard constraint here – the unit-count constraints do the work.)

    # ── One subject per class/week/slot (regular) ────────────────────────────
    for class_obj in data.classes:
        class_id = class_obj.id
        for week_key in week_labels:
            for ts_id in all_timeslot_ids:
                vars_in_slot: List[cp_model.IntVar] = []
                for subject in data.subjects:
                    if class_id not in (subject.class_ids or []):
                        continue
                    key = (subject.id, ts_id, week_key)
                    if key in x:
                        vars_in_slot.append(x[key])
                    key_t = (subject.id, ts_id, week_key)
                    if key_t in x_tail:
                        vars_in_slot.append(x_tail[key_t])
                if vars_in_slot:
                    model.Add(sum(vars_in_slot) <= 1)

    # ── One subject per teacher/week/slot ────────────────────────────────────
    for teacher in data.teachers:
        teacher_id = teacher.id
        for week_key in week_labels:
            for ts_id in all_timeslot_ids:
                vars_in_slot: List[cp_model.IntVar] = []
                for subject in data.subjects:
                    if teacher_id not in _subject_teacher_ids(subject):
                        continue
                    key = (subject.id, ts_id, week_key)
                    if key in x:
                        vars_in_slot.append(x[key])
                    if key in x_tail:
                        vars_in_slot.append(x_tail[key])
                if vars_in_slot:
                    model.Add(sum(vars_in_slot) <= 1)

    # ── Force-placed subjects safety guard ───────────────────────────────────
    forced_slot_issues: List[str] = []
    for subject in data.subjects:
        if subject.id in forced_subject_ids:
            continue  # Already pre-placed.
        fp_ts_ids = _get_forced_ts_ids(subject)
        if not (getattr(subject, "force_place", False) and fp_ts_ids):
            continue
        for forced_ts_id in fp_ts_ids:
            for week_key in week_labels:
                key = (subject.id, forced_ts_id, week_key)
                if key not in x:
                    forced_slot_issues.append(f"{subject.id}:{week_key}:{forced_ts_id}")
                    continue
                model.Add(x[key] == 1)

    if forced_slot_issues:
        return ScheduleResponse(
            status="infeasible",
            message=(
                "CP-SAT experimental could not satisfy forced placements. "
                f"First issue: {forced_slot_issues[0]}"
            ),
            schedule=[],
            metadata={"timed_out": 0.0},
        )

    # ── Norsk vg3 adjacency and daily-cap constraints ────────────────────────
    # For Norsk vg3 subjects:
    #   (a) At most 2 sessions per day per week.
    #   (b) If 2 sessions land on the same day, their periods must form an adjacent
    #       pair: {1,2} or {3,4}.  Non-adjacent same-day combinations are forbidden.
    for subject in data.subjects:
        if subject.id in block_subject_ids or subject.id in forced_subject_ids:
            continue
        if not _is_norsk_vg3_subject(subject):
            continue
        # Group timeslots by day.
        ts_by_day: Dict[str, List[str]] = defaultdict(list)
        for week_key in week_labels:
            for ts_id in allowed_by_subject_week.get((subject.id, week_key), []):
                day = (timeslots_by_id[ts_id].day or "").lower()
                ts_by_day[day].append(ts_id)
        for day_name, day_ts_ids in ts_by_day.items():
            # Collect unique ts_ids for this day across all weeks (variables keyed by ts_id).
            unique_ts_ids = list(dict.fromkeys(day_ts_ids))
            # (a) Max 2 sessions per day per week.
            for week_key in week_labels:
                day_vars_w = [
                    x[(subject.id, ts_id, week_key)]
                    for ts_id in unique_ts_ids
                    if (subject.id, ts_id, week_key) in x
                ]
                if day_vars_w:
                    model.Add(sum(day_vars_w) <= 2)
            # (b) Non-adjacent period pairs on the same day are forbidden.
            _adjacent_pairs: Set[Tuple[int, int]] = {(1, 2), (2, 1), (3, 4), (4, 3)}
            for i in range(len(unique_ts_ids)):
                for j in range(i + 1, len(unique_ts_ids)):
                    ts_i = timeslots_by_id.get(unique_ts_ids[i])
                    ts_j = timeslots_by_id.get(unique_ts_ids[j])
                    if ts_i is None or ts_j is None:
                        continue
                    if (ts_i.period, ts_j.period) in _adjacent_pairs:
                        continue  # Valid adjacent pair — allowed
                    # Non-adjacent: forbid both being placed in the same week
                    for week_key in week_labels:
                        key_i = (subject.id, unique_ts_ids[i], week_key)
                        key_j = (subject.id, unique_ts_ids[j], week_key)
                        if key_i in x and key_j in x:
                            model.Add(x[key_i] + x[key_j] <= 1)

    # ── Link group constraints (fellesfag synchronization) ───────────────────
    # All fellesfag subjects sharing the same link_group_id must be placed at
    # exactly the same timeslots (same-slot across different classes).
    cp_sat_link_members_by_group: Dict[str, List[str]] = defaultdict(list)
    for subject in data.subjects:
        if subject.id in block_subject_ids or subject.id in forced_subject_ids:
            continue
        group_id = _subject_link_group_id(subject)
        if not group_id:
            continue
        if subject.subject_type != "fellesfag" or len(subject.class_ids or []) != 1:
            continue
        cp_sat_link_members_by_group[group_id].append(subject.id)

    for group_id in list(cp_sat_link_members_by_group.keys()):
        unique_ids = list(dict.fromkeys(cp_sat_link_members_by_group[group_id]))
        if len(unique_ids) < 2:
            del cp_sat_link_members_by_group[group_id]
        else:
            cp_sat_link_members_by_group[group_id] = unique_ids

    for group_id, member_ids in cp_sat_link_members_by_group.items():
        leader_id = member_ids[0]
        for follower_id in member_ids[1:]:
            for week_key in week_labels:
                for ts_id in all_timeslot_ids:
                    leader_key = (leader_id, ts_id, week_key)
                    follower_key = (follower_id, ts_id, week_key)
                    leader_in_x = leader_key in x
                    follower_in_x = follower_key in x
                    if leader_in_x and follower_in_x:
                        model.Add(x[leader_key] == x[follower_key])
                    elif leader_in_x:
                        # Follower can't use this slot → leader can't either
                        model.Add(x[leader_key] == 0)
                    elif follower_in_x:
                        # Leader can't use this slot → follower can't either
                        model.Add(x[follower_key] == 0)
                    # Tail slots
                    leader_tail_key = (leader_id, ts_id, week_key)
                    follower_tail_key = (follower_id, ts_id, week_key)
                    leader_in_tail = leader_tail_key in x_tail
                    follower_in_tail = follower_tail_key in x_tail
                    if leader_in_tail and follower_in_tail:
                        model.Add(x_tail[leader_tail_key] == x_tail[follower_tail_key])
                    elif leader_in_tail:
                        model.Add(x_tail[leader_tail_key] == 0)
                    elif follower_in_tail:
                        model.Add(x_tail[follower_tail_key] == 0)

    # ── Odd-unit extra slot constraints ──────────────────────────────────────
    # For subjects with an odd total weekly-unit count (sessions_per_week is the
    # two-week total when alternating weeks are enabled), the "extra" 1 unit may be
    # placed in one of two ways:
    #   (a) EVERY-WEEK tail: x_tail[s, ts, A] == x_tail[s, ts, B] == 1 for some tail ts.
    #   (b) ONE-WEEK 90min: a regular 90-min slot used in exactly one week (A xor B).
    # We do NOT restrict which mode is chosen – the required-unit constraint drives
    # the solver to pick one.  The mirroring constraint on regular slots already
    # ensures the even portion is symmetric.
    # For subjects with even total units in non-alternating mode there is nothing
    # extra to do here.
    #
    # We DO add a soft preference: if two odd subjects share the same regular ts_id
    # for their one-week extras, prefer one being in A and the other in B.  This
    # is implemented via the odd_pair_mismatch penalty below.

    # Collect odd-unit subject info for pairing penalty.
    odd_subjects_info: List[Tuple[str, List[str]]] = []  # (subject_id, regular_allowed_A_slots)
    if use_ab:
        for subject in data.subjects:
            if subject.id in block_subject_ids or subject.id in forced_subject_ids:
                continue
            weekly_units = max(0, int(subject.sessions_per_week or 0))
            # sessions_per_week is the two-week total when alternating.
            total_units = weekly_units
            if (total_units % 2) == 1:
                slots_a = allowed_by_subject_week.get((subject.id, "A"), [])
                odd_subjects_info.append((subject.id, slots_a))

    # ── Required-unit constraints with shortfall objective ────────────────────
    shortfall_vars: List[cp_model.IntVar] = []
    for subject in data.subjects:
        if subject.id in block_subject_ids or subject.id in forced_subject_ids:
            continue  # Pre-placed; not part of CP-SAT objective.

        weekly_units = max(0, int(subject.sessions_per_week or 0))
        required_units = weekly_units * (2 if use_ab else 1)
        if required_units <= 0:
            continue

        # Gather all placement variables and their unit contributions.
        all_vars: List[cp_model.IntVar] = []
        all_coeffs: List[int] = []

        for week_key in week_labels:
            for ts_id in allowed_by_subject_week.get((subject.id, week_key), []):
                key = (subject.id, ts_id, week_key)
                if key in x:
                    all_vars.append(x[key])
                    all_coeffs.append(timeslot_units_by_id.get(ts_id, 1))
            # Tail slots each count as 1 unit.
            for ts_id in tail_slots_by_subject.get(subject.id, []):
                key_t = (subject.id, ts_id, week_key)
                if key_t in x_tail:
                    all_vars.append(x_tail[key_t])
                    all_coeffs.append(1)

        if not all_vars:
            shortfall = model.NewIntVar(required_units, required_units, f"shortfall_{subject.id}")
            shortfall_vars.append(shortfall)
            continue

        achieved = sum(var * coeff for var, coeff in zip(all_vars, all_coeffs))
        model.Add(achieved <= required_units)
        shortfall = model.NewIntVar(0, required_units, f"shortfall_{subject.id}")
        model.Add(shortfall == required_units - achieved)
        shortfall_vars.append(shortfall)

    # ── Same-day spread penalty ───────────────────────────────────────────────
    same_day_penalties: List[cp_model.IntVar] = []
    # Norsk vg3 pair bonus: reward placing both sessions of an adjacent pair on the
    # same day.  We use a negative-cost variable (subtracted from objective) so the
    # solver actively prefers the paired layout.
    norsk_pair_bonus_vars: List[cp_model.IntVar] = []
    _norsk_adjacent_pairs: Set[Tuple[int, int]] = {(1, 2), (2, 1), (3, 4), (4, 3)}
    for subject in data.subjects:
        if subject.id in block_subject_ids or subject.id in forced_subject_ids:
            continue
        is_norsk = _is_norsk_vg3_subject(subject)
        for week_key in week_labels:
            for day_name in DAY_ORDER_INDEX.keys():
                day_slots = [
                    ts_id
                    for ts_id in allowed_by_subject_week.get((subject.id, week_key), [])
                    if (timeslots_by_id.get(ts_id).day or "").lower() == day_name
                ]
                if not day_slots:
                    continue
                day_vars = [x[(subject.id, ts_id, week_key)] for ts_id in day_slots if (subject.id, ts_id, week_key) in x]
                # Also include tail slots on this day.
                for ts_id in tail_slots_by_subject.get(subject.id, []):
                    if (timeslots_by_id.get(ts_id).day or "").lower() == day_name:
                        key_t = (subject.id, ts_id, week_key)
                        if key_t in x_tail:
                            day_vars.append(x_tail[key_t])
                if not day_vars:
                    continue
                if is_norsk:
                    # Norsk vg3: skip the spread penalty (pairing on same day is desired).
                    # Instead add a bonus for each completed adjacent pair on this day.
                    for i, ts_id_i in enumerate(day_slots):
                        ts_i = timeslots_by_id.get(ts_id_i)
                        for ts_id_j in day_slots[i + 1:]:
                            ts_j = timeslots_by_id.get(ts_id_j)
                            if ts_i is None or ts_j is None:
                                continue
                            if (ts_i.period, ts_j.period) not in _norsk_adjacent_pairs:
                                continue
                            key_i = (subject.id, ts_id_i, week_key)
                            key_j = (subject.id, ts_id_j, week_key)
                            if key_i not in x or key_j not in x:
                                continue
                            # pair_placed = 1 when both slots are placed
                            pair_placed = model.NewBoolVar(
                                f"norsk_pair_{subject.id}_{ts_id_i}_{ts_id_j}_{week_key}"
                            )
                            model.AddBoolAnd([x[key_i], x[key_j]]).OnlyEnforceIf(pair_placed)
                            model.AddBoolOr([x[key_i].Not(), x[key_j].Not()]).OnlyEnforceIf(pair_placed.Not())
                            norsk_pair_bonus_vars.append(pair_placed)
                else:
                    excess = model.NewIntVar(0, len(day_vars), f"same_day_excess_{subject.id}_{week_key}_{day_name}")
                    model.Add(excess >= sum(day_vars) - 1)
                    same_day_penalties.append(excess)

    # ── Odd-extra A/B pairing soft objective ─────────────────────────────────
    # When two odd-unit subjects both pick the same regular ts_id as their one-week
    # extra, reward them for using opposite weeks (one A, one B) so the slot is
    # usefully occupied in both weeks without double-booking classes.
    # Penalty: count pairs of odd subjects with one-week extra in the same ts_id
    # that are NOT in opposite weeks.
    odd_pair_penalties: List[cp_model.IntVar] = []
    if use_ab and len(odd_subjects_info) >= 2:
        # For each odd subject, build a variable indicating it used a regular
        # ts_id in ONLY week A or ONLY week B as its extra.
        # extra_in_week[subject_id][ts_id] → (var_A_only, var_B_only)
        # A slot ts_id is used as a "one-week extra" for subject s when:
        #   x[s, ts_id, A] == 1 AND x[s, ts_id, B] == 0  (A-only extra), or
        #   x[s, ts_id, A] == 0 AND x[s, ts_id, B] == 1  (B-only extra).
        # Due to mirroring, x[A] == x[B] for most slots, so a one-week extra
        # can only happen if the mirroring constraint is overridden by the solver
        # (which it can be for odd subjects where achieved < required forces an
        # asymmetric choice).  We use auxiliary vars to detect this.
        subject_extra_a: Dict[Tuple[str, str], cp_model.IntVar] = {}  # (sid, ts_id)
        subject_extra_b: Dict[Tuple[str, str], cp_model.IntVar] = {}

        for sid, slots_a in odd_subjects_info:
            for ts_id in slots_a:
                key_a = (sid, ts_id, "A")
                key_b = (sid, ts_id, "B")
                if key_a not in x or key_b not in x:
                    continue
                # a_only = x_A AND NOT x_B
                a_only = model.NewBoolVar(f"aonly_{sid}_{ts_id}")
                model.AddBoolAnd([x[key_a], x[key_b].Not()]).OnlyEnforceIf(a_only)
                model.AddBoolOr([x[key_a].Not(), x[key_b]]).OnlyEnforceIf(a_only.Not())
                subject_extra_a[(sid, ts_id)] = a_only

                b_only = model.NewBoolVar(f"bonly_{sid}_{ts_id}")
                model.AddBoolAnd([x[key_b], x[key_a].Not()]).OnlyEnforceIf(b_only)
                model.AddBoolOr([x[key_b].Not(), x[key_a]]).OnlyEnforceIf(b_only.Not())
                subject_extra_b[(sid, ts_id)] = b_only

        # For every pair of odd subjects sharing a candidate ts_id, add a penalty
        # when they both use the same week for their one-week extra (both A or both B).
        all_ts_ids_for_odd = set(ts_id for _, slots in odd_subjects_info for ts_id in slots)
        for ts_id in all_ts_ids_for_odd:
            sids_here = [sid for sid, slots in odd_subjects_info if ts_id in slots
                         and (sid, ts_id) in subject_extra_a]
            for i in range(len(sids_here)):
                for j in range(i + 1, len(sids_here)):
                    sid_i, sid_j = sids_here[i], sids_here[j]
                    # Penalty fired when both choose A-only or both choose B-only.
                    both_a = model.NewBoolVar(f"both_a_{sid_i}_{sid_j}_{ts_id}")
                    model.AddBoolAnd([subject_extra_a[(sid_i, ts_id)], subject_extra_a[(sid_j, ts_id)]]).OnlyEnforceIf(both_a)
                    model.AddBoolOr([subject_extra_a[(sid_i, ts_id)].Not(), subject_extra_a[(sid_j, ts_id)].Not()]).OnlyEnforceIf(both_a.Not())
                    odd_pair_penalties.append(both_a)

                    both_b = model.NewBoolVar(f"both_b_{sid_i}_{sid_j}_{ts_id}")
                    model.AddBoolAnd([subject_extra_b[(sid_i, ts_id)], subject_extra_b[(sid_j, ts_id)]]).OnlyEnforceIf(both_b)
                    model.AddBoolOr([subject_extra_b[(sid_i, ts_id)].Not(), subject_extra_b[(sid_j, ts_id)].Not()]).OnlyEnforceIf(both_b.Not())
                    odd_pair_penalties.append(both_b)

    # ── Teacher >3 sessions on a single day penalty ───────────────────────────
    teacher_day_excess_vars: List[cp_model.IntVar] = []
    # Build a map: (teacher_id, day_name) → list of subjects taught by that teacher
    teacher_day_subjects: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for subject in data.subjects:
        if subject.id in block_subject_ids or subject.id in forced_subject_ids:
            continue
        for tid in _subject_teacher_ids(subject):
            for ts_id in timeslots_by_id:
                day_name = (timeslots_by_id[ts_id].day or "").lower()
                if day_name:
                    teacher_day_subjects[(tid, day_name)].append(subject.id)
    # Deduplicate
    teacher_day_subjects = {k: list(set(v)) for k, v in teacher_day_subjects.items()}

    for (teacher_id, day_name), subject_ids_on_day in teacher_day_subjects.items():
        for week_key in week_labels:
            day_session_terms = []
            for subject_id in subject_ids_on_day:
                for ts_id, ts in timeslots_by_id.items():
                    if (ts.day or "").lower() != day_name:
                        continue
                    key = (subject_id, ts_id, week_key)
                    if key in x:
                        day_session_terms.append(x[key])
                    if key in x_tail:
                        day_session_terms.append(x_tail[key])
            if not day_session_terms:
                continue
            max_sessions = len(day_session_terms)
            excess = model.NewIntVar(0, max(0, max_sessions - 3), f"t_day_excess_{teacher_id}_{week_key}_{day_name}")
            model.Add(excess >= sum(day_session_terms) - 3)
            teacher_day_excess_vars.append(excess)

    # ── Search decision strategy: locked classes first ────────────────────────
    # These class-name prefixes are ordered from most-constrained to least.
    # Subjects whose classes appear early in this list get their CP-SAT variables
    # branched on first (CHOOSE_FIRST + SELECT_MAX_VALUE = try to place them
    # before touching the remaining subjects).
    _LOCKED_CLASS_PRIORITY: List[str] = [
        "1STA", "1TMT", "1TID",
        "2TMT", "2TID", "2STA",
        "3TMT", "3TID", "3STA",
    ]

    def _subject_priority_rank(subj: Subject) -> int:
        """Return the priority rank for a subject (lower = more locked = first)."""
        best = len(_LOCKED_CLASS_PRIORITY)  # default: not in any locked class
        for cid in (subj.class_ids or []):
            for rank, prefix in enumerate(_LOCKED_CLASS_PRIORITY):
                if cid.upper().startswith(prefix):
                    best = min(best, rank)
                    break
        return best

    # Collect all placement variables per priority bucket.
    _strategy_buckets: Dict[int, List[cp_model.IntVar]] = defaultdict(list)
    for _s in data.subjects:
        if _s.id in block_subject_ids or _s.id in forced_subject_ids:
            continue
        _rank = _subject_priority_rank(_s)
        for _wk in week_labels:
            for _ts_id in allowed_by_subject_week.get((_s.id, _wk), []):
                _k = (_s.id, _ts_id, _wk)
                if _k in x:
                    _strategy_buckets[_rank].append(x[_k])
            for _ts_id in tail_slots_by_subject.get(_s.id, []):
                _kt = (_s.id, _ts_id, _wk)
                if _kt in x_tail:
                    _strategy_buckets[_rank].append(x_tail[_kt])

    # Add one strategy per bucket in priority order (locked → unlocked).
    for _rank in sorted(_strategy_buckets.keys()):
        _bucket_vars = _strategy_buckets[_rank]
        if _bucket_vars:
            model.AddDecisionStrategy(
                _bucket_vars,
                cp_model.CHOOSE_FIRST,
                cp_model.SELECT_MAX_VALUE,
            )

    # ── Objective ─────────────────────────────────────────────────────────────
    # Collect all tail-slot variables for the tail-usage penalty.
    # Weight 3: prefer a regular 90-min slot over a tail slot when both are free.
    all_tail_vars: List[cp_model.IntVar] = list(x_tail.values())

    model.Minimize(
        1_000_000 * sum(shortfall_vars)
        + 500 * sum(teacher_day_excess_vars)
        + 10 * sum(same_day_penalties)
        + 5 * sum(odd_pair_penalties)
        + 3 * sum(all_tail_vars)
        - 15 * sum(norsk_pair_bonus_vars)
    )

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(max(1, min(600, solver_timeout_seconds)))
    # When a specific seed is requested, use a single worker so the seed fully
    # controls the search path. Multi-worker mode internally diversifies with its
    # own seeds, making the external random_seed parameter nearly ineffective.
    if random_seed != 0:
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = random_seed
    else:
        solver.parameters.num_search_workers = _cp_sat_workers()

    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return ScheduleResponse(
            status="infeasible",
            message="CP-SAT experimental mode could not produce a feasible schedule.",
            schedule=[],
            metadata={"timed_out": 1.0 if status == cp_model.UNKNOWN else 0.0},
        )

    schedule_items: List[ScheduledItem] = []
    for subject in data.subjects:
        teacher_ids = _subject_teacher_ids(subject)
        primary_teacher_id = teacher_ids[0] if teacher_ids else ""
        for week_key in week_labels:
            # Regular slots.
            for ts_id in allowed_by_subject_week.get((subject.id, week_key), []):
                key = (subject.id, ts_id, week_key)
                if key not in x or solver.Value(x[key]) != 1:
                    continue
                ts = timeslots_by_id[ts_id]
                schedule_items.append(
                    ScheduledItem(
                        subject_id=subject.id,
                        subject_name=subject.name,
                        teacher_id=primary_teacher_id,
                        teacher_ids=teacher_ids,
                        class_ids=list(subject.class_ids or []),
                        timeslot_id=ts_id,
                        day=ts.day,
                        period=ts.period,
                        week_type=(None if week_key == "base" else week_key),
                    )
                )
            # Tail slots – emit with reduced start/end times.
            for ts_id in tail_slots_by_subject.get(subject.id, []):
                key_t = (subject.id, ts_id, week_key)
                if key_t not in x_tail or solver.Value(x_tail[key_t]) != 1:
                    continue
                tail_span = _tail_span_for_subject(subject, ts_id)
                if tail_span is None:
                    continue
                ts = timeslots_by_id[ts_id]
                schedule_items.append(
                    ScheduledItem(
                        subject_id=subject.id,
                        subject_name=subject.name,
                        teacher_id=primary_teacher_id,
                        teacher_ids=teacher_ids,
                        class_ids=list(subject.class_ids or []),
                        timeslot_id=ts_id,
                        day=ts.day,
                        period=ts.period,
                        start_time=tail_span[0],
                        end_time=tail_span[1],
                        week_type=(None if week_key == "base" else week_key),
                    )
                )

    subjects_by_id_for_rooms = {s.id: s for s in data.subjects}
    all_items_for_rooms = block_schedule_items + forced_schedule_items + schedule_items
    all_items_for_rooms = _assign_rooms_to_schedule(
        all_items_for_rooms,
        data,
        subjects_by_id_for_rooms,
        class_to_base_room,
    )

    return ScheduleResponse(
        status="success",
        message="Schedule generated by CP-SAT experimental engine.",
        schedule=all_items_for_rooms,
        metadata={"timed_out": 0.0},
    )


def generate_schedule(data: ScheduleRequest) -> ScheduleResponse:
    if getattr(data, "solver_engine", "cp_sat_v2") == "cp_sat_v2":
        # Imported lazily: engine.py imports helpers from this module.
        from .engine import generate_schedule_v2

        return generate_schedule_v2(data)

    _solver_log(f"[RUN] generate_schedule called with alternating_weeks_enabled={data.alternating_weeks_enabled}", reset=True)
    solver_engine = getattr(data, "solver_engine", "cp_sat_experimental")
    solver_timeout_seconds = max(5, min(600, int(getattr(data, "solver_timeout_seconds", 90) or 90)))
    deadline_monotonic = time.monotonic() + float(solver_timeout_seconds)
    generation_timed_out = False

    _gen_teachers_by_id: Dict[str, Any] = {t.id: t for t in data.teachers}

    def _cautions_for(schedule: List[ScheduledItem]) -> List[str]:
        return _compute_teacher_overload_cautions(schedule, _gen_teachers_by_id)

    def _cp_sat_has_shortfall(response: ScheduleResponse) -> bool:
        """Return True if the CP-SAT schedule is missing any required units."""
        return _cp_sat_shortfall_units(response) > 0

    def _cp_sat_shortfall_units(response: ScheduleResponse) -> int:
        """Return total missing units across all non-block subjects."""
        _block_ids: Set[str] = set()
        for _b in data.blocks:
            for _e in _b.subject_entries:
                _block_ids.add(_e.subject_id)
            for _sid in _b.subject_ids:
                _block_ids.add(_sid)
        _tum = {t.id: _timeslot_45m_units(t) for t in data.timeslots}
        _placed: Dict[str, int] = defaultdict(int)
        for _item in (response.schedule or []):
            if _item.subject_id not in _block_ids:
                _placed[_item.subject_id] += _tum.get(_item.timeslot_id, 1)
        _week_factor = 2 if data.alternating_weeks_enabled else 1
        missing = 0
        for _s in data.subjects:
            if _s.id in _block_ids:
                continue
            _required = max(0, int(_s.sessions_per_week or 0)) * _week_factor
            missing += max(0, _required - _placed.get(_s.id, 0))
        return missing

    def _finalize_cp_sat(response: ScheduleResponse) -> ScheduleResponse:
        cp_sat_metadata = dict(response.metadata or {})
        cp_sat_metadata["solver_timeout_seconds"] = float(solver_timeout_seconds)
        cp_sat_metadata["solver_engine_cp_sat_requested"] = 1.0
        cp_sat_metadata["solver_engine_effective_staged"] = 0.0
        cp_sat_metadata["solver_engine_effective_cp_sat"] = 1.0
        cp_sat_schedule = list(response.schedule or [])
        if data.alternating_weeks_enabled:
            _cp_sat_tum: Dict[str, int] = {t.id: _timeslot_45m_units(t) for t in data.timeslots}
            # Regular-slot fill runs first so full 90-min slots on free days are
            # always preferred over tail slots when both options exist.
            cp_sat_schedule = _fill_regular_slot_shortage_for_partial_weeks(
                data, cp_sat_schedule, _cp_sat_tum,
            )
            cp_sat_schedule = _fill_reduced_tail_shortage_for_partial_weeks(
                data, cp_sat_schedule, _cp_sat_tum,
            )
        # Enforce link synchronization after all placement passes.
        # This reconciles linked fellesfag subjects whose leader was force-placed
        # (and therefore bypassed the CP-SAT link constraint).
        cp_sat_schedule = _enforce_cp_sat_link_sync(data, cp_sat_schedule)
        return ScheduleResponse(
            status=response.status,
            message=response.message,
            schedule=cp_sat_schedule,
            metadata=cp_sat_metadata,
            diagnostics=dict(response.diagnostics or {}),
            cautions=_cautions_for(cp_sat_schedule),
        )

    if solver_engine == "cp_sat_experimental":
        _solver_log("[ENGINE] cp_sat_experimental requested; running CP-SAT with seed retry.")
        # Strategy: split time evenly across all seeds from the start so every
        # seed gets a fair share. Always try at least MIN_SEEDS_BEFORE_EARLY_EXIT
        # seeds before accepting any complete solution — different seeds explore
        # different parts of the objective landscape and can find better schedules
        # even when an earlier seed already found a feasible (but suboptimal) result.
        _num_seeds = max(1, min(32, int(getattr(data, "solver_num_seeds", 8) or 8)))
        MIN_SEEDS_BEFORE_EARLY_EXIT = min(5, _num_seeds)
        MIN_SEED_TIME = 5  # seconds — skip a seed if less than this remains
        best_response: ScheduleResponse | None = None

        for seed_idx in range(_num_seeds):
            time_left = int(deadline_monotonic - time.monotonic())
            if time_left < MIN_SEED_TIME:
                generation_timed_out = True
                break
            # Distribute remaining time evenly across remaining seeds.
            seeds_remaining = _num_seeds - seed_idx
            seed_timeout = max(MIN_SEED_TIME, time_left // seeds_remaining)
            _solver_log(f"[CP-SAT] seed={seed_idx} timeout={seed_timeout}s ({seed_idx + 1}/{_num_seeds})")
            response = _generate_schedule_cp_sat_experimental(data, seed_timeout, random_seed=seed_idx)

            # Track best result: fewest missing units, then most scheduled items.
            if best_response is None:
                best_response = response
            elif response.status == "success":
                new_shortfall = _cp_sat_shortfall_units(response)
                old_shortfall = _cp_sat_shortfall_units(best_response) if best_response.status == "success" else 999999
                if new_shortfall < old_shortfall or (
                    new_shortfall == old_shortfall
                    and len(response.schedule or []) > len(best_response.schedule or [])
                ):
                    best_response = response
                    _solver_log(f"[CP-SAT] new best at seed={seed_idx}: shortfall={new_shortfall}")

            # Early exit only after minimum seeds tried AND best is already complete.
            seeds_tried = seed_idx + 1
            if (
                seeds_tried >= MIN_SEEDS_BEFORE_EARLY_EXIT
                and best_response is not None
                and best_response.status == "success"
                and not _cp_sat_has_shortfall(best_response)
            ):
                _solver_log(f"[CP-SAT] complete solution confirmed after {seeds_tried} seeds; stopping early.")
                break

        cp_sat_missing = _cp_sat_shortfall_units(best_response) if (best_response and best_response.status == "success") else -1
        _solver_log(f"[CP-SAT] seed loop done; best shortfall={cp_sat_missing} units.")
        return _finalize_cp_sat(
            best_response or ScheduleResponse(
                status="infeasible",
                message="CP-SAT could not produce a feasible schedule.",
                schedule=[],
                metadata={"timed_out": 1.0 if generation_timed_out else 0.0},
            )
        )

    def _timed_out() -> bool:
        return time.monotonic() >= deadline_monotonic

    if not data.alternating_weeks_enabled:
        odd_ids = [s.id for s in data.subjects if int(s.sessions_per_week or 1) % 2 == 1]
        odd_ids_sorted = sorted(odd_ids)

        attempts: List[ScheduleResponse] = []
        non_alt_attempt_specs = [
            ("first", {sid: i for i, sid in enumerate(odd_ids_sorted)}),
            ("last", {sid: i for i, sid in enumerate(reversed(odd_ids_sorted))}),
        ]
        for partial_priority, subject_rank in non_alt_attempt_specs:
            if _timed_out():
                generation_timed_out = True
                break
            attempts.append(
                _generate_schedule_staged(
                    data,
                    partial_subject_priority=partial_priority,
                    subject_priority_rank=subject_rank,
                    deadline_monotonic=deadline_monotonic,
                )
            )

        for attempt in attempts:
            if attempt.status == "success":
                metadata = dict(attempt.metadata or {})
                metadata["timed_out"] = 1.0 if generation_timed_out else 0.0
                metadata["solver_timeout_seconds"] = float(solver_timeout_seconds)
                metadata["solver_engine_cp_sat_requested"] = 1.0 if solver_engine == "cp_sat_experimental" else 0.0
                metadata["solver_engine_effective_staged"] = 1.0
                final_schedule = list(attempt.schedule or [])
                return ScheduleResponse(
                    status=attempt.status,
                    message=attempt.message,
                    schedule=final_schedule,
                    metadata=metadata,
                    diagnostics=dict(attempt.diagnostics or {}),
                    cautions=_cautions_for(final_schedule),
                )
        if attempts:
            metadata = dict(attempts[0].metadata or {})
            metadata["timed_out"] = 1.0 if generation_timed_out else 0.0
            metadata["solver_timeout_seconds"] = float(solver_timeout_seconds)
            metadata["solver_engine_cp_sat_requested"] = 1.0 if solver_engine == "cp_sat_experimental" else 0.0
            metadata["solver_engine_effective_staged"] = 1.0
            message = attempts[0].message
            if generation_timed_out:
                message = message + f" Reached global solver timeout ({solver_timeout_seconds}s)."
            return ScheduleResponse(
                status=attempts[0].status,
                message=message,
                schedule=list(attempts[0].schedule or []),
                metadata=metadata,
                diagnostics=dict(attempts[0].diagnostics or {}),
            )

        return ScheduleResponse(
            status="infeasible",
            message=f"No valid schedule found before timeout ({solver_timeout_seconds}s).",
            schedule=[],
            metadata={
                "timed_out": 1.0 if generation_timed_out else 0.0,
                "solver_timeout_seconds": float(solver_timeout_seconds),
                "solver_engine_cp_sat_requested": 1.0 if solver_engine == "cp_sat_experimental" else 0.0,
                "solver_engine_effective_staged": 1.0,
            },
        )

    # Collect subjects linked to blocks — their placements are driven by block
    # occurrence windows, not by sessions_per_week, so they are excluded from
    # the A/B unit-balancing logic below.
    block_subject_ids: Set[str] = set()
    for block in data.blocks:
        for entry in block.subject_entries:
            block_subject_ids.add(entry.subject_id)
        for sid in block.subject_ids:
            block_subject_ids.add(sid)

    timeslot_units_map: Dict[str, int] = {t.id: _timeslot_45m_units(t) for t in data.timeslots}
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
    class_to_base_room: Dict[str, str] = {
        cls.id: cls.base_room_id
        for cls in data.classes
        if cls.base_room_id
    }

    # A/B splits are DISABLED - use auto-balancing instead
    explicit_a_overrides: Dict[str, int] = {}
    explicit_b_overrides: Dict[str, int] = {}

    auto_balanced_odd_subject_ids: Set[str] = {
        subj.id
        for subj in data.subjects
        if subj.id not in block_subject_ids
        and (int(subj.sessions_per_week or 1) % 2) == 1
        and subj.id not in explicit_a_overrides
    }

    nominal_target_units_by_class: Dict[str, int] = defaultdict(int)
    for subject in data.subjects:
        weekly_units = max(0, int(subject.sessions_per_week or 0))
        if weekly_units <= 0:
            continue
        for class_id in subject.class_ids:
            nominal_target_units_by_class[class_id] += weekly_units

    alternating_timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
    alternating_all_timeslot_ids: Set[str] = set(alternating_timeslots_by_id.keys())
    alternating_timeslot_units_by_id: Dict[str, int] = {
        t.id: _timeslot_45m_units(t) for t in data.timeslots
    }
    alternating_teachers_by_id = {t.id: t for t in data.teachers}
    alternating_teacher_meeting_unavailable: Dict[str, Set[str]] = defaultdict(set)
    for meeting in data.meetings:
        if meeting.timeslot_id not in alternating_all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.mode == "unavailable":
                alternating_teacher_meeting_unavailable[assignment.teacher_id].add(meeting.timeslot_id)

    alternating_block_to_timeslots: Dict[str, Set[str]] = {}
    for block in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(block.occurrences)
        for occ in block.occurrences:
            slot_set |= (_timeslots_overlapping_occurrence(occ, data.timeslots) & alternating_all_timeslot_ids)
        if not has_occurrences:
            slot_set |= (set(block.timeslot_ids) & alternating_all_timeslot_ids)
        alternating_block_to_timeslots[block.id] = slot_set

    alternating_subject_teacher_ids: Dict[str, List[str]] = {
        s.id: _subject_teacher_ids(s) for s in data.subjects
    }
    week_labels_for_rules: Set[str] = {"A", "B"} if data.alternating_weeks_enabled else {"base"}

    block_slots_by_subject_for_rules: Dict[str, Set[str]] = defaultdict(set)
    linked_block_ids_for_rules: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        block_slot_ids = alternating_block_to_timeslots.get(block.id, set())
        block_subject_set = {entry.subject_id for entry in block.subject_entries} | set(block.subject_ids)
        for subject_id in block_subject_set:
            if subject_id:
                block_slots_by_subject_for_rules[subject_id].update(block_slot_ids)
                linked_block_ids_for_rules[subject_id].add(block.id)

    blocks_by_id_for_rules: Dict[str, Block] = {b.id: b for b in data.blocks}
    blocked_class_slots_by_week_for_rules: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for block in data.blocks:
        block_subject_set = {entry.subject_id for entry in block.subject_entries} | set(block.subject_ids)
        has_occurrences = bool(block.occurrences)
        if has_occurrences:
            for occ in block.occurrences:
                matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots) & alternating_all_timeslot_ids
                occ_week = (occ.week_type or "both").upper()
                if data.alternating_weeks_enabled:
                    if occ_week == "A":
                        target_weeks = {"A"}
                    elif occ_week == "B":
                        target_weeks = {"B"}
                    else:
                        target_weeks = {"A", "B"}
                else:
                    target_weeks = {"base"}
                for class_id in block.class_ids:
                    class_block_subject_ids = [
                        subject_id
                        for subject_id in block_subject_set
                        if subject_id in subjects_by_id
                        and (
                            not subjects_by_id[subject_id].class_ids
                            or class_id in subjects_by_id[subject_id].class_ids
                        )
                    ]
                    if not class_block_subject_ids:
                        continue
                    for week_key in target_weeks:
                        blocked_class_slots_by_week_for_rules[(class_id, week_key)].update(matched_slots)
        else:
            legacy_weeks = _block_active_weeks(block, data.alternating_weeks_enabled)
            slot_ids = set(block.timeslot_ids) & alternating_all_timeslot_ids
            for class_id in block.class_ids:
                class_block_subject_ids = [
                    subject_id
                    for subject_id in block_subject_set
                    if subject_id in subjects_by_id
                    and (
                        not subjects_by_id[subject_id].class_ids
                        or class_id in subjects_by_id[subject_id].class_ids
                    )
                ]
                if not class_block_subject_ids:
                    continue
                for week_key in legacy_weeks:
                    blocked_class_slots_by_week_for_rules[(class_id, week_key)].update(slot_ids)

    def _item_teacher_ids_for_rules(item: ScheduledItem) -> List[str]:
        teacher_ids: List[str] = []
        if item.teacher_id:
            teacher_ids.append(item.teacher_id)
        teacher_ids.extend(item.teacher_ids or [])
        return list(dict.fromkeys([teacher_id for teacher_id in teacher_ids if teacher_id]))

    def _is_block_item_for_rules(item: ScheduledItem) -> bool:
        return item.timeslot_id in block_slots_by_subject_for_rules.get(item.subject_id, set())

    def _hard_post_rule_violation_counts(schedule_items: List[ScheduledItem]) -> Tuple[int, int]:
        # Validation-only: never drop sessions here. x45 totals must remain intact.
        subject_day_violations = 0
        grouped_by_subject_day: Dict[Tuple[str, str, str], List[int]] = defaultdict(list)
        for item in schedule_items:
            grouped_by_subject_day[(item.subject_id, item.week_type or "base", item.day)].append(item.period)
        for (subject_id, _week_key, _day), periods in grouped_by_subject_day.items():
            if subject_id in block_subject_ids:
                continue
            subject = subjects_by_id.get(subject_id)
            if _is_norsk_vg3_subject(subject):
                if len(periods) <= 1:
                    continue
                if len(periods) == 2 and _is_norsk_vg3_double_session_pair(sorted(periods)):
                    continue
                subject_day_violations += max(1, len(periods) - 1)
                continue
            if len(periods) > 1:
                subject_day_violations += len(periods) - 1

        teacher_day_violations = 0
        teacher_day_counts: Dict[Tuple[str, str, str], int] = defaultdict(int)
        for item in schedule_items:
            week_key = item.week_type or "base"
            for teacher_id in _item_teacher_ids_for_rules(item):
                teacher_day_counts[(teacher_id, week_key, item.day)] += 1
        for _key, count in teacher_day_counts.items():
            if count > 3:
                teacher_day_violations += count - 3

        return subject_day_violations, teacher_day_violations

    def _repair_missing_units(schedule_items: List[ScheduledItem]) -> Tuple[List[ScheduledItem], int]:
        nonlocal generation_timed_out
        now = time.monotonic()
        repair_budget_seconds = max(1.0, min(8.0, float(solver_timeout_seconds) * 0.25))
        repair_deadline = min(deadline_monotonic, now + repair_budget_seconds)

        def _repair_timed_out() -> bool:
            return time.monotonic() >= repair_deadline or _timed_out()

        if _repair_timed_out():
            generation_timed_out = True
            return list(schedule_items), 0

        working_items = list(schedule_items)

        placed_units_by_subject: Dict[str, int] = defaultdict(int)
        class_busy: Set[Tuple[str, str, str]] = set()
        teacher_busy: Set[Tuple[str, str, str]] = set()
        teacher_day_count: Dict[Tuple[str, str, str], int] = defaultdict(int)
        subject_day_used: Dict[Tuple[str, str, str], int] = defaultdict(int)

        for item in working_items:
            week_key = item.week_type or "base"
            item_units = _item_units(item, timeslot_units_map)
            if item.subject_id not in block_subject_ids:
                placed_units_by_subject[item.subject_id] += item_units
            subject_day_used[(item.subject_id, week_key, item.day)] += 1
            for class_id in item.class_ids:
                class_busy.add((class_id, week_key, item.timeslot_id))
            for teacher_id in _item_teacher_ids_for_rules(item):
                teacher_busy.add((teacher_id, week_key, item.timeslot_id))
                teacher_day_count[(teacher_id, week_key, item.day)] += 1

        def _rebuild_usage_maps() -> None:
            class_busy.clear()
            teacher_busy.clear()
            teacher_day_count.clear()
            subject_day_used.clear()

            for scheduled_item in working_items:
                week_key = scheduled_item.week_type or "base"
                subject_day_used[(scheduled_item.subject_id, week_key, scheduled_item.day)] += 1
                for class_id in scheduled_item.class_ids:
                    class_busy.add((class_id, week_key, scheduled_item.timeslot_id))
                for teacher_id in _item_teacher_ids_for_rules(scheduled_item):
                    teacher_busy.add((teacher_id, week_key, scheduled_item.timeslot_id))
                    teacher_day_count[(teacher_id, week_key, scheduled_item.day)] += 1

        added_count = 0
        evicted_backfill_needs: List[Tuple[str, str, int]] = []

        def _find_class_conflicting_items(
            class_ids: List[str],
            week_key: str,
            timeslot_id: str,
            exclude_subject_id: str,
        ) -> List[ScheduledItem]:
            conflicts: List[ScheduledItem] = []
            for item in working_items:
                item_week = item.week_type or "base"
                if item_week != week_key:
                    continue
                if item.timeslot_id != timeslot_id:
                    continue
                if item.subject_id == exclude_subject_id:
                    continue
                if any(class_id in (item.class_ids or []) for class_id in class_ids):
                    conflicts.append(item)
            return conflicts

        def _try_relocate_item(
            item: ScheduledItem,
            target_week_key: str,
            blocked_timeslot_id: str,
            depth_remaining: int = REPAIR_RELOCATION_DEPTH,
            seen_item_ids: Set[int] | None = None,
        ) -> bool:
            if _repair_timed_out():
                generation_timed_out = True
                return False
            if seen_item_ids is None:
                seen_item_ids = set()

            item_ref = id(item)
            if item_ref in seen_item_ids:
                return False

            # Never move block-bound placements here.
            if _is_block_item_for_rules(item):
                return False

            subject = subjects_by_id.get(item.subject_id)
            if not subject:
                return False

            old_slot = alternating_timeslots_by_id.get(item.timeslot_id)
            if not old_slot:
                return False
            old_day = item.day
            old_period = item.period
            old_units = _item_units(item, timeslot_units_map)

            allowed_slots = _compute_allowed_timeslots(
                subject,
                alternating_all_timeslot_ids,
                alternating_block_to_timeslots,
                alternating_timeslots_by_id,
            )
            allowed_weeks = _compute_allowed_weeks(
                subject,
                data.alternating_weeks_enabled,
                blocks_by_id_for_rules,
                linked_block_ids_for_rules,
            )
            if target_week_key not in allowed_weeks:
                return False

            teacher_ids = _subject_teacher_ids(subject)
            filtered_slots = set(allowed_slots)
            for teacher_id in teacher_ids:
                if teacher_id in alternating_teachers_by_id:
                    filtered_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
                filtered_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())

            subject_day_periods: Dict[str, List[int]] = defaultdict(list)
            for scheduled_item in working_items:
                scheduled_week = scheduled_item.week_type or "base"
                if scheduled_week != target_week_key:
                    continue
                if scheduled_item.subject_id != item.subject_id:
                    continue
                if scheduled_item is item:
                    continue
                subject_day_periods[scheduled_item.day].append(scheduled_item.period)

            def _can_place_subject_on_day(candidate_day: str, candidate_period: int) -> bool:
                day_periods = list(subject_day_periods.get(candidate_day, []))
                if not _is_norsk_vg3_subject(subject):
                    return len(day_periods) == 0
                if len(day_periods) == 0:
                    return True
                if len(day_periods) >= 2:
                    return False
                pair_periods = sorted([day_periods[0], candidate_period])
                return _is_norsk_vg3_double_session_pair(pair_periods)

            for candidate_slot_id in sorted(filtered_slots, key=_alternating_slot_sort_key):
                if _repair_timed_out():
                    generation_timed_out = True
                    return False
                if candidate_slot_id == item.timeslot_id or candidate_slot_id == blocked_timeslot_id:
                    continue

                candidate_slot = alternating_timeslots_by_id[candidate_slot_id]
                if timeslot_units_map.get(candidate_slot_id, 1) != old_units:
                    continue

                if not _can_place_subject_on_day(candidate_slot.day, candidate_slot.period):
                    continue

                # class checks
                class_conflict = False
                class_conflicting_items: List[ScheduledItem] = []
                for class_id in item.class_ids:
                    if _is_block_locked_for_class_slot(class_id, target_week_key, candidate_slot_id):
                        class_conflict = True
                        break
                    for other_item in working_items:
                        if other_item is item:
                            continue
                        other_week = other_item.week_type or "base"
                        if other_week != target_week_key or other_item.timeslot_id != candidate_slot_id:
                            continue
                        if class_id in (other_item.class_ids or []):
                            class_conflict = True
                            class_conflicting_items.append(other_item)
                            break
                        if item.room_id and other_item.room_id and item.room_id == other_item.room_id:
                            class_conflict = True
                            class_conflicting_items.append(other_item)
                            break
                    if class_conflict:
                        break
                if class_conflict and depth_remaining > 0 and class_conflicting_items:
                    moved_blocker = False
                    next_seen = set(seen_item_ids)
                    next_seen.add(item_ref)
                    for blocking_item in class_conflicting_items:
                        if _try_relocate_item(
                            blocking_item,
                            target_week_key,
                            candidate_slot_id,
                            depth_remaining=depth_remaining - 1,
                            seen_item_ids=next_seen,
                        ):
                            moved_blocker = True
                    if moved_blocker:
                        class_conflict = False
                        for class_id in item.class_ids:
                            for other_item in working_items:
                                if other_item is item:
                                    continue
                                other_week = other_item.week_type or "base"
                                if other_week != target_week_key or other_item.timeslot_id != candidate_slot_id:
                                    continue
                                if class_id in (other_item.class_ids or []):
                                    class_conflict = True
                                    break
                                if item.room_id and other_item.room_id and item.room_id == other_item.room_id:
                                    class_conflict = True
                                    break
                            if class_conflict:
                                break
                if class_conflict:
                    continue

                # teacher checks
                teacher_conflict = False
                for teacher_id in teacher_ids:
                    for other_item in working_items:
                        if other_item is item:
                            continue
                        other_week = other_item.week_type or "base"
                        if other_week != target_week_key or other_item.timeslot_id != candidate_slot_id:
                            continue
                        if teacher_id in _item_teacher_ids_for_rules(other_item):
                            teacher_conflict = True
                            break
                    if teacher_conflict:
                        break

                    current_day_count = teacher_day_count[(teacher_id, target_week_key, old_slot.day)]
                    new_day_count = teacher_day_count[(teacher_id, target_week_key, candidate_slot.day)]
                    adjusted_new_day_count = new_day_count + (0 if candidate_slot.day == old_slot.day else 1)
                    adjusted_current_day_count = current_day_count - (0 if candidate_slot.day == old_slot.day else 1)
                    if adjusted_new_day_count > 3 or adjusted_current_day_count < 0:
                        teacher_conflict = True
                        break
                if teacher_conflict:
                    continue

                # apply move
                for class_id in item.class_ids:
                    class_busy.discard((class_id, target_week_key, item.timeslot_id))
                    class_busy.add((class_id, target_week_key, candidate_slot_id))
                for teacher_id in teacher_ids:
                    teacher_busy.discard((teacher_id, target_week_key, item.timeslot_id))
                    teacher_busy.add((teacher_id, target_week_key, candidate_slot_id))
                    if candidate_slot.day != old_slot.day:
                        teacher_day_count[(teacher_id, target_week_key, old_slot.day)] -= 1
                        teacher_day_count[(teacher_id, target_week_key, candidate_slot.day)] += 1

                item.timeslot_id = candidate_slot_id
                item.day = candidate_slot.day
                item.period = candidate_slot.period
                item.start_time = None
                item.end_time = None

                # Keep same-day counters consistent for later checks/repairs.
                subject_day_used[(item.subject_id, target_week_key, old_day)] = max(
                    0,
                    subject_day_used[(item.subject_id, target_week_key, old_day)] - 1,
                )
                subject_day_used[(item.subject_id, target_week_key, candidate_slot.day)] += 1
                old_day_periods = subject_day_periods.get(old_day, [])
                if old_period in old_day_periods:
                    old_day_periods.remove(old_period)
                subject_day_periods[candidate_slot.day].append(candidate_slot.period)
                return True

            return False

        def _remove_item(item: ScheduledItem) -> None:
            week_key = item.week_type or "base"
            units = _item_units(item, timeslot_units_map)

            if item.subject_id not in block_subject_ids:
                placed_units_by_subject[item.subject_id] = max(0, placed_units_by_subject[item.subject_id] - units)

            subject_day_used[(item.subject_id, week_key, item.day)] = max(
                0,
                subject_day_used[(item.subject_id, week_key, item.day)] - 1,
            )

            for class_id in item.class_ids:
                class_busy.discard((class_id, week_key, item.timeslot_id))

            for teacher_id in _item_teacher_ids_for_rules(item):
                teacher_busy.discard((teacher_id, week_key, item.timeslot_id))
                teacher_day_count[(teacher_id, week_key, item.day)] = max(
                    0,
                    teacher_day_count[(teacher_id, week_key, item.day)] - 1,
                )

            if item in working_items:
                working_items.remove(item)

        def _add_item(
            subject: Subject,
            teacher_ids: List[str],
            primary_teacher_id: str,
            week_key: str,
            ts_id: str,
            start_time: str | None = None,
            end_time: str | None = None,
        ) -> int:
            ts = alternating_timeslots_by_id[ts_id]
            new_item = ScheduledItem(
                subject_id=subject.id,
                subject_name=subject.name,
                teacher_id=primary_teacher_id,
                teacher_ids=teacher_ids,
                class_ids=list(subject.class_ids),
                timeslot_id=ts_id,
                day=ts.day,
                period=ts.period,
                start_time=start_time,
                end_time=end_time,
                week_type=(None if week_key == "base" else week_key),
            )
            working_items.append(new_item)

            units = _item_units(new_item, timeslot_units_map)
            if subject.id not in block_subject_ids:
                placed_units_by_subject[subject.id] += units
            subject_day_used[(subject.id, week_key, ts.day)] += 1
            for class_id in subject.class_ids:
                class_busy.add((class_id, week_key, ts_id))
            for teacher_id in teacher_ids:
                teacher_busy.add((teacher_id, week_key, ts_id))
                teacher_day_count[(teacher_id, week_key, ts.day)] += 1
            return units

        def _is_block_locked_for_class_slot(class_id: str, week_key: str, ts_id: str) -> bool:
            return ts_id in blocked_class_slots_by_week_for_rules.get((class_id, week_key), set())

        def _can_place_subject_on_day(
            subject: Subject,
            week_key: str,
            day: str,
            period: int,
        ) -> bool:
            periods = [
                scheduled_item.period
                for scheduled_item in working_items
                if scheduled_item.subject_id == subject.id
                and (scheduled_item.week_type or "base") == week_key
                and scheduled_item.day == day
            ]

            if not _is_norsk_vg3_subject(subject):
                return len(periods) == 0
            if len(periods) == 0:
                return True
            if len(periods) >= 2:
                return False
            return _is_norsk_vg3_double_session_pair(sorted([periods[0], period]))

        def _is_non_block_item_in_locked_slot(item: ScheduledItem) -> bool:
            if item.subject_id in block_subject_ids:
                return False
            week_key = item.week_type or "base"
            for class_id in item.class_ids:
                if _is_block_locked_for_class_slot(class_id, week_key, item.timeslot_id):
                    return True
            return False

        # Enforce strict block-window reservation: non-block subjects must not occupy
        # class/week slots reserved by blocks, even if they were inserted earlier.
        removed_for_block_lock = 0
        for _ in range(REPAIR_BLOCK_LOCK_SWEEPS):
            if _repair_timed_out():
                generation_timed_out = True
                break
            changed = False
            for item in list(working_items):
                if _repair_timed_out():
                    generation_timed_out = True
                    break
                if not _is_non_block_item_in_locked_slot(item):
                    continue

                week_key = item.week_type or "base"
                if _try_relocate_item(
                    item,
                    week_key,
                    item.timeslot_id,
                    depth_remaining=REPAIR_RELOCATION_DEPTH,
                ):
                    changed = True
                    continue

                _remove_item(item)
                removed_for_block_lock += 1
                changed = True

            if not changed:
                break

        if removed_for_block_lock:
            _rebuild_usage_maps()

        def _try_add_mirrored_from_opposite_week(
            subject: Subject,
            teacher_ids: List[str],
            primary_teacher_id: str,
            target_week_key: str,
            shortfall_units: int,
        ) -> int:
            if target_week_key not in {"A", "B"}:
                return 0

            opposite_week_key = "B" if target_week_key == "A" else "A"
            source_items = [
                item
                for item in working_items
                if item.subject_id == subject.id and (item.week_type or "base") == opposite_week_key
            ]
            if not source_items:
                return 0

            # Prefer reduced-tail mirrors first (often the missing final 1u), then by stable slot order.
            source_items.sort(
                key=lambda item: (
                    0 if (item.start_time and item.end_time) else 1,
                    _item_units(item, timeslot_units_map),
                    DAY_ORDER_INDEX.get((item.day or "").lower(), 99),
                    item.period,
                )
            )

            existing_target_signatures = {
                (item.timeslot_id, item.start_time, item.end_time)
                for item in working_items
                if item.subject_id == subject.id and (item.week_type or "base") == target_week_key
            }

            for src_item in source_items:
                signature = (src_item.timeslot_id, src_item.start_time, src_item.end_time)
                if signature in existing_target_signatures:
                    continue

                ts = alternating_timeslots_by_id.get(src_item.timeslot_id)
                if not ts:
                    continue

                units_to_add = _item_units(src_item, timeslot_units_map)
                if units_to_add > shortfall_units:
                    continue

                # Keep reduced-tail 45-minute additions constrained to Wednesday.
                if src_item.start_time and src_item.end_time and units_to_add == 1:
                    if (ts.day or "").lower() != "wednesday":
                        continue

                class_conflict = False
                for class_id in subject.class_ids:
                    if (class_id, target_week_key, src_item.timeslot_id) in class_busy:
                        class_conflict = True
                        break
                    if (
                        not (src_item.start_time and src_item.end_time)
                        and _is_block_locked_for_class_slot(class_id, target_week_key, src_item.timeslot_id)
                    ):
                        class_conflict = True
                        break
                if class_conflict:
                    class_blockers = [
                        item
                        for item in working_items
                        if (item.week_type or "base") == target_week_key
                        and item.timeslot_id == src_item.timeslot_id
                        and item.subject_id != subject.id
                        and any(class_id in (item.class_ids or []) for class_id in subject.class_ids)
                    ]
                    moved_any_blocker = False
                    for blocker in class_blockers:
                        if _try_relocate_item(blocker, target_week_key, src_item.timeslot_id, depth_remaining=1):
                            moved_any_blocker = True
                    if moved_any_blocker:
                        class_conflict = any(
                            (class_id, target_week_key, src_item.timeslot_id) in class_busy
                            or (
                                not (src_item.start_time and src_item.end_time)
                                and _is_block_locked_for_class_slot(class_id, target_week_key, src_item.timeslot_id)
                            )
                            for class_id in subject.class_ids
                        )
                if class_conflict:
                    continue

                teacher_conflict = False
                for teacher_id in teacher_ids:
                    if (teacher_id, target_week_key, src_item.timeslot_id) in teacher_busy:
                        teacher_conflict = True
                        break
                    if teacher_day_count[(teacher_id, target_week_key, ts.day)] >= 3:
                        teacher_conflict = True
                        break
                if teacher_conflict:
                    teacher_blockers = [
                        item
                        for item in working_items
                        if (item.week_type or "base") == target_week_key
                        and item.timeslot_id == src_item.timeslot_id
                        and item.subject_id != subject.id
                        and (set(_item_teacher_ids_for_rules(item)) & set(teacher_ids))
                    ]
                    moved_any_blocker = False
                    for blocker in teacher_blockers:
                        if _try_relocate_item(blocker, target_week_key, src_item.timeslot_id, depth_remaining=1):
                            moved_any_blocker = True
                    if moved_any_blocker:
                        teacher_conflict = False
                        for teacher_id in teacher_ids:
                            if (teacher_id, target_week_key, src_item.timeslot_id) in teacher_busy:
                                teacher_conflict = True
                                break
                            if teacher_day_count[(teacher_id, target_week_key, ts.day)] >= 3:
                                teacher_conflict = True
                                break
                if teacher_conflict:
                    continue

                if not _can_place_subject_on_day(subject, target_week_key, ts.day, ts.period):
                    continue

                mirrored_item = ScheduledItem(
                    subject_id=subject.id,
                    subject_name=subject.name,
                    teacher_id=primary_teacher_id,
                    teacher_ids=teacher_ids,
                    class_ids=list(subject.class_ids),
                    timeslot_id=src_item.timeslot_id,
                    day=ts.day,
                    period=ts.period,
                    start_time=src_item.start_time,
                    end_time=src_item.end_time,
                    week_type=(None if target_week_key == "base" else target_week_key),
                )
                working_items.append(mirrored_item)

                placed_units_by_subject[subject.id] += units_to_add
                subject_day_used[(subject.id, target_week_key, ts.day)] += 1
                for class_id in subject.class_ids:
                    class_busy.add((class_id, target_week_key, src_item.timeslot_id))
                for teacher_id in teacher_ids:
                    teacher_busy.add((teacher_id, target_week_key, src_item.timeslot_id))
                    teacher_day_count[(teacher_id, target_week_key, ts.day)] += 1

                return units_to_add

            return 0

        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue

            weekly_units = max(0, int(subject.sessions_per_week or 0))
            expected_total = weekly_units * (2 if data.alternating_weeks_enabled else 1)
            shortfall = expected_total - placed_units_by_subject.get(subject.id, 0)

            teacher_ids = alternating_subject_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
            primary_teacher_id = teacher_ids[0] if teacher_ids else ""

            # Hard repair for force-placed subjects: each forced slot must exist in
            # every eligible week. Try to relocate blockers before giving up.
            if getattr(subject, "force_place", False):
                for forced_ts_id in _get_forced_ts_ids(subject):
                    if forced_ts_id not in alternating_all_timeslot_ids:
                        continue
                    forced_units = timeslot_units_map.get(forced_ts_id, 1)
                    eligible_weeks = sorted(set(allowed_weeks) & set(week_labels_for_rules))
                    for target_week in eligible_weeks:
                        already_forced = any(
                            item.subject_id == subject.id
                            and (item.week_type or "base") == target_week
                            and item.timeslot_id == forced_ts_id
                            for item in working_items
                        )
                        if already_forced:
                            continue

                        # If totals are already saturated, remove one non-forced item of
                        # equal units in the same week to make room for the forced slot.
                        if placed_units_by_subject.get(subject.id, 0) >= expected_total:
                            removable_item = next(
                                (
                                    item for item in working_items
                                    if item.subject_id == subject.id
                                    and (item.week_type or "base") == target_week
                                    and item.timeslot_id != forced_ts_id
                                    and _item_units(item, timeslot_units_map) == forced_units
                                ),
                                None,
                            )
                            if removable_item is not None:
                                _remove_item(removable_item)
                                shortfall += forced_units

                        # Try to free class blockers at forced slot.
                        for blocking_item in _find_class_conflicting_items(
                            list(subject.class_ids),
                            target_week,
                            forced_ts_id,
                            subject.id,
                        ):
                            _try_relocate_item(blocking_item, target_week, forced_ts_id, depth_remaining=1)

                        # Try to free teacher blockers at forced slot.
                        for blocking_item in [
                            item
                            for item in working_items
                            if (item.week_type or "base") == target_week
                            and item.timeslot_id == forced_ts_id
                            and item.subject_id != subject.id
                            and (set(_item_teacher_ids_for_rules(item)) & set(teacher_ids))
                        ]:
                            _try_relocate_item(blocking_item, target_week, forced_ts_id, depth_remaining=1)

                        forced_ts = alternating_timeslots_by_id[forced_ts_id]
                        class_conflict = any((class_id, target_week, forced_ts_id) in class_busy for class_id in subject.class_ids)
                        teacher_conflict = any((teacher_id, target_week, forced_ts_id) in teacher_busy for teacher_id in teacher_ids)
                        teacher_day_conflict = any(
                            teacher_day_count[(teacher_id, target_week, forced_ts.day)] >= 3
                            for teacher_id in teacher_ids
                        )

                        # Final force-place priority: if blockers remain, force-placed subjects
                        # take precedence over non-force, non-block items.
                        if class_conflict or teacher_conflict:
                            blocking_items = [
                                item
                                for item in working_items
                                if (item.week_type or "base") == target_week
                                and item.timeslot_id == forced_ts_id
                                and item.subject_id != subject.id
                                and (
                                    any(class_id in (item.class_ids or []) for class_id in subject.class_ids)
                                    or (set(_item_teacher_ids_for_rules(item)) & set(teacher_ids))
                                )
                            ]

                            can_evict_all = True
                            for blocking_item in blocking_items:
                                blocking_subject = subjects_by_id.get(blocking_item.subject_id)
                                if _is_block_item_for_rules(blocking_item):
                                    can_evict_all = False
                                    break
                                if blocking_subject and getattr(blocking_subject, "force_place", False) and _get_forced_ts_ids(blocking_subject):
                                    can_evict_all = False
                                    break

                            if can_evict_all and blocking_items:
                                for blocking_item in blocking_items:
                                    evicted_units = _item_units(blocking_item, timeslot_units_map)
                                    evicted_backfill_needs.append(
                                        (blocking_item.subject_id, target_week, evicted_units)
                                    )
                                    _remove_item(blocking_item)

                                class_conflict = any((class_id, target_week, forced_ts_id) in class_busy for class_id in subject.class_ids)
                                teacher_conflict = any((teacher_id, target_week, forced_ts_id) in teacher_busy for teacher_id in teacher_ids)

                        if class_conflict or teacher_conflict or teacher_day_conflict:
                            continue

                        added_units = _add_item(
                            subject,
                            teacher_ids,
                            primary_teacher_id,
                            target_week,
                            forced_ts_id,
                        )
                        added_count += 1
                        shortfall = max(0, shortfall - added_units)

            # If totals are already satisfied, we still allow force-slot repair above
            # but do not continue with generic backfill placement.
            if shortfall <= 0:
                continue

            allowed_slots = _compute_allowed_timeslots(
                subject,
                alternating_all_timeslot_ids,
                alternating_block_to_timeslots,
                alternating_timeslots_by_id,
            )
            allowed_weeks = _compute_allowed_weeks(
                subject,
                data.alternating_weeks_enabled,
                blocks_by_id_for_rules,
                linked_block_ids_for_rules,
            )

            # Respect teacher unavailability and meeting locks.
            filtered_slots = set(allowed_slots)
            for teacher_id in teacher_ids:
                if teacher_id in alternating_teachers_by_id:
                    filtered_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
                filtered_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())
            allowed_slots = filtered_slots

            candidate_keys: List[Tuple[str, str]] = [
                (week_key, ts_id)
                for week_key in sorted(allowed_weeks)
                for ts_id in sorted(allowed_slots, key=_alternating_slot_sort_key)
                if week_key in week_labels_for_rules
            ]

            subject_slots_by_week: Dict[str, Set[str]] = {"A": set(), "B": set(), "base": set()}
            for scheduled_item in working_items:
                if scheduled_item.subject_id != subject.id:
                    continue
                scheduled_week = scheduled_item.week_type or "base"
                subject_slots_by_week.setdefault(scheduled_week, set()).add(scheduled_item.timeslot_id)

            # Prefer Thursday last period for samfunnskunnskap where feasible.
            def _candidate_rank(week_key: str, ts_id: str) -> Tuple[int, int, int, str, str]:
                ts = alternating_timeslots_by_id[ts_id]
                is_target_samf_tail = (
                    ("samfunnskunnskap" in (subject.name or "").lower())
                    and ts.day.lower() == "thursday"
                    and ts.period == 4
                )

                # First preference: mirror a slot already used in the opposite week.
                opposite_week = "B" if week_key == "A" else ("A" if week_key == "B" else "base")
                mirrored_slot = ts_id in subject_slots_by_week.get(opposite_week, set())
                same_week_existing_slot = ts_id in subject_slots_by_week.get(week_key, set())

                return (
                    0 if mirrored_slot else 1,
                    0 if same_week_existing_slot else 1,
                    0 if is_target_samf_tail else 1,
                    DAY_ORDER_INDEX.get(ts.day.lower(), 99),
                    ts.period,
                    week_key,
                    ts_id,
                )

            candidate_keys.sort(key=lambda k: _candidate_rank(k[0], k[1]))

            progress = True
            while shortfall > 0 and progress:
                progress = False

                if data.alternating_weeks_enabled:
                    for target_week_key in sorted(set(allowed_weeks) & {"A", "B"}):
                        mirrored_added_units = _try_add_mirrored_from_opposite_week(
                            subject,
                            teacher_ids,
                            primary_teacher_id,
                            target_week_key,
                            shortfall,
                        )
                        if mirrored_added_units <= 0:
                            continue
                        added_count += 1
                        shortfall -= mirrored_added_units
                        progress = True
                        break

                    if progress:
                        continue

                for week_key, ts_id in candidate_keys:
                    ts = alternating_timeslots_by_id[ts_id]
                    slot_units = timeslot_units_map.get(ts_id, 1)
                    if slot_units > shortfall:
                        continue

                    # Class conflict checks, including block lock windows.
                    class_conflict = False
                    for class_id in subject.class_ids:
                        if (class_id, week_key, ts_id) in class_busy:
                            class_conflict = True
                            break
                        if _is_block_locked_for_class_slot(class_id, week_key, ts_id):
                            class_conflict = True
                            break
                    if class_conflict:
                        conflicting_items = _find_class_conflicting_items(
                            list(subject.class_ids),
                            week_key,
                            ts_id,
                            subject.id,
                        )
                        moved_any = False
                        for conflicting_item in conflicting_items:
                            if _try_relocate_item(
                                conflicting_item,
                                week_key,
                                ts_id,
                                depth_remaining=REPAIR_RELOCATION_DEPTH,
                            ):
                                moved_any = True
                        if moved_any:
                            class_conflict = False
                            for class_id in subject.class_ids:
                                if (class_id, week_key, ts_id) in class_busy:
                                    class_conflict = True
                                    break
                        # Non-forced fallback: if relocation could not free the slot,
                        # allow a direct one-item swap by evicting a single equal-size
                        # blocker and backfilling it later.
                        if class_conflict:
                            if len(conflicting_items) == 1:
                                blocking_item = conflicting_items[0]
                                blocking_subject = subjects_by_id.get(blocking_item.subject_id)
                                if (
                                    not _is_block_item_for_rules(blocking_item)
                                    and not (
                                        blocking_subject
                                        and getattr(blocking_subject, "force_place", False)
                                        and _get_forced_ts_ids(blocking_subject)
                                    )
                                    and _item_units(blocking_item, timeslot_units_map) == slot_units
                                ):
                                    evicted_backfill_needs.append((blocking_item.subject_id, week_key, slot_units))
                                    _remove_item(blocking_item)
                                    class_conflict = any(
                                        (class_id, week_key, ts_id) in class_busy
                                        for class_id in subject.class_ids
                                    )
                        if class_conflict:
                            continue

                    # Teacher conflict and daily cap.
                    teacher_conflict = False
                    teacher_blockers: List[ScheduledItem] = []
                    for teacher_id in teacher_ids:
                        if (teacher_id, week_key, ts_id) in teacher_busy:
                            teacher_conflict = True
                            teacher_blockers.extend(
                                [
                                    other_item
                                    for other_item in working_items
                                    if (other_item.week_type or "base") == week_key
                                    and other_item.timeslot_id == ts_id
                                    and teacher_id in _item_teacher_ids_for_rules(other_item)
                                    and other_item.subject_id != subject.id
                                ]
                            )
                            break
                        if teacher_day_count[(teacher_id, week_key, ts.day)] >= 3:
                            teacher_conflict = True
                            teacher_blockers.extend(
                                [
                                    other_item
                                    for other_item in working_items
                                    if (other_item.week_type or "base") == week_key
                                    and other_item.day == ts.day
                                    and teacher_id in _item_teacher_ids_for_rules(other_item)
                                    and other_item.subject_id != subject.id
                                ]
                            )
                            break
                    if teacher_conflict:
                        moved_any = False
                        for blocker in teacher_blockers:
                            if _try_relocate_item(
                                blocker,
                                week_key,
                                ts_id,
                                depth_remaining=REPAIR_RELOCATION_DEPTH,
                            ):
                                moved_any = True

                        if moved_any:
                            teacher_conflict = False
                            for teacher_id in teacher_ids:
                                if (teacher_id, week_key, ts_id) in teacher_busy:
                                    teacher_conflict = True
                                    break
                                if teacher_day_count[(teacher_id, week_key, ts.day)] >= 3:
                                    teacher_conflict = True
                                    break

                    if teacher_conflict:
                        continue

                    # Same-subject/day rule (except Norsk vg3).
                    if not _can_place_subject_on_day(subject, week_key, ts.day, ts.period):
                        continue

                    new_item = ScheduledItem(
                        subject_id=subject.id,
                        subject_name=subject.name,
                        teacher_id=primary_teacher_id,
                        teacher_ids=teacher_ids,
                        class_ids=list(subject.class_ids),
                        timeslot_id=ts_id,
                        day=ts.day,
                        period=ts.period,
                        week_type=(None if week_key == "base" else week_key),
                    )
                    working_items.append(new_item)
                    added_count += 1
                    shortfall -= slot_units
                    placed_units_by_subject[subject.id] += slot_units
                    subject_day_used[(subject.id, week_key, ts.day)] += 1
                    for class_id in subject.class_ids:
                        class_busy.add((class_id, week_key, ts_id))
                    for teacher_id in teacher_ids:
                        teacher_busy.add((teacher_id, week_key, ts_id))
                        teacher_day_count[(teacher_id, week_key, ts.day)] += 1

                    progress = True
                    break

        # General cleanup pass: try to reinsert units that were evicted while
        # prioritizing forced placements.
        if evicted_backfill_needs:
            for evicted_subject_id, evicted_week_key, evicted_units in evicted_backfill_needs:
                if evicted_units <= 0:
                    continue
                evicted_subject = subjects_by_id.get(evicted_subject_id)
                if not evicted_subject or evicted_subject.id in block_subject_ids:
                    continue

                teacher_ids = alternating_subject_teacher_ids.get(evicted_subject.id, _subject_teacher_ids(evicted_subject))
                primary_teacher_id = teacher_ids[0] if teacher_ids else ""

                allowed_slots = _compute_allowed_timeslots(
                    evicted_subject,
                    alternating_all_timeslot_ids,
                    alternating_block_to_timeslots,
                    alternating_timeslots_by_id,
                )
                allowed_weeks = _compute_allowed_weeks(
                    evicted_subject,
                    data.alternating_weeks_enabled,
                    blocks_by_id_for_rules,
                    linked_block_ids_for_rules,
                )
                if evicted_week_key not in allowed_weeks:
                    continue

                filtered_slots = set(allowed_slots)
                for teacher_id in teacher_ids:
                    if teacher_id in alternating_teachers_by_id:
                        filtered_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
                    filtered_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())

                remaining = evicted_units
                while remaining > 0:
                    placed_any = False
                    for ts_id in sorted(filtered_slots, key=_alternating_slot_sort_key):
                        ts = alternating_timeslots_by_id[ts_id]
                        slot_units = timeslot_units_map.get(ts_id, 1)
                        if slot_units > remaining:
                            continue

                        if any((class_id, evicted_week_key, ts_id) in class_busy for class_id in evicted_subject.class_ids):
                            conflicting_items = _find_class_conflicting_items(
                                list(evicted_subject.class_ids),
                                evicted_week_key,
                                ts_id,
                                evicted_subject.id,
                            )
                            moved_any = False
                            for conflicting_item in conflicting_items:
                                if _try_relocate_item(
                                    conflicting_item,
                                    evicted_week_key,
                                    ts_id,
                                    depth_remaining=REPAIR_RELOCATION_DEPTH,
                                ):
                                    moved_any = True
                            if moved_any:
                                if any((class_id, evicted_week_key, ts_id) in class_busy for class_id in evicted_subject.class_ids):
                                    continue
                            else:
                                # Fallback: swap out a single movable blocker of equal units,
                                # then try to backfill that blocker later.
                                if len(conflicting_items) != 1:
                                    continue
                                blocker = conflicting_items[0]
                                blocker_subject = subjects_by_id.get(blocker.subject_id)
                                if _is_block_item_for_rules(blocker):
                                    continue
                                if blocker_subject and getattr(blocker_subject, "force_place", False) and _get_forced_ts_ids(blocker_subject):
                                    continue
                                if _item_units(blocker, timeslot_units_map) != slot_units:
                                    continue

                                _remove_item(blocker)
                                evicted_backfill_needs.append((blocker.subject_id, evicted_week_key, slot_units))
                        if any(
                            _is_block_locked_for_class_slot(class_id, evicted_week_key, ts_id)
                            for class_id in evicted_subject.class_ids
                        ):
                            continue

                        teacher_conflict = False
                        teacher_blockers: List[ScheduledItem] = []
                        for teacher_id in teacher_ids:
                            if (teacher_id, evicted_week_key, ts_id) in teacher_busy:
                                teacher_conflict = True
                                teacher_blockers.extend(
                                    [
                                        other_item
                                        for other_item in working_items
                                        if (other_item.week_type or "base") == evicted_week_key
                                        and other_item.timeslot_id == ts_id
                                        and teacher_id in _item_teacher_ids_for_rules(other_item)
                                        and other_item.subject_id != evicted_subject.id
                                    ]
                                )
                                break
                            if teacher_day_count[(teacher_id, evicted_week_key, ts.day)] >= 3:
                                teacher_conflict = True
                                teacher_blockers.extend(
                                    [
                                        other_item
                                        for other_item in working_items
                                        if (other_item.week_type or "base") == evicted_week_key
                                        and other_item.day == ts.day
                                        and teacher_id in _item_teacher_ids_for_rules(other_item)
                                        and other_item.subject_id != evicted_subject.id
                                    ]
                                )
                                break
                        if teacher_conflict:
                            moved_any = False
                            for blocker in teacher_blockers:
                                if _try_relocate_item(
                                    blocker,
                                    evicted_week_key,
                                    ts_id,
                                    depth_remaining=REPAIR_RELOCATION_DEPTH,
                                ):
                                    moved_any = True

                            if moved_any:
                                teacher_conflict = False
                                for teacher_id in teacher_ids:
                                    if (teacher_id, evicted_week_key, ts_id) in teacher_busy:
                                        teacher_conflict = True
                                        break
                                    if teacher_day_count[(teacher_id, evicted_week_key, ts.day)] >= 3:
                                        teacher_conflict = True
                                        break

                        if teacher_conflict:
                            continue

                        if not _can_place_subject_on_day(evicted_subject, evicted_week_key, ts.day, ts.period):
                            continue

                        added_units = _add_item(
                            evicted_subject,
                            teacher_ids,
                            primary_teacher_id,
                            evicted_week_key,
                            ts_id,
                        )
                        added_count += 1
                        remaining -= added_units
                        placed_any = True
                        break

                    if not placed_any:
                        break

        # Final global recovery sweep: after force-priority swaps and backfills,
        # some subjects may become placeable again in newly opened slots.
        placed_units_snapshot: Dict[str, int] = defaultdict(int)
        for scheduled_item in working_items:
            if scheduled_item.subject_id in block_subject_ids:
                continue
            placed_units_snapshot[scheduled_item.subject_id] += _item_units(scheduled_item, timeslot_units_map)

        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue

            weekly_units = max(0, int(subject.sessions_per_week or 0))
            expected_total = weekly_units * (2 if data.alternating_weeks_enabled else 1)
            remaining_shortfall = expected_total - placed_units_snapshot.get(subject.id, 0)
            if remaining_shortfall <= 0:
                continue

            teacher_ids = alternating_subject_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
            primary_teacher_id = teacher_ids[0] if teacher_ids else ""

            allowed_slots = _compute_allowed_timeslots(
                subject,
                alternating_all_timeslot_ids,
                alternating_block_to_timeslots,
                alternating_timeslots_by_id,
            )
            allowed_weeks = _compute_allowed_weeks(
                subject,
                data.alternating_weeks_enabled,
                blocks_by_id_for_rules,
                linked_block_ids_for_rules,
            )

            filtered_slots = set(allowed_slots)
            for teacher_id in teacher_ids:
                if teacher_id in alternating_teachers_by_id:
                    filtered_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
                filtered_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())

            candidate_keys = [
                (week_key, ts_id)
                for week_key in sorted(allowed_weeks)
                for ts_id in sorted(filtered_slots, key=_alternating_slot_sort_key)
                if week_key in week_labels_for_rules
            ]

            progress = True
            while remaining_shortfall > 0 and progress:
                progress = False
                for week_key, ts_id in candidate_keys:
                    ts = alternating_timeslots_by_id[ts_id]
                    slot_units = timeslot_units_map.get(ts_id, 1)
                    if slot_units > remaining_shortfall:
                        continue

                    class_conflict = False
                    for class_id in subject.class_ids:
                        if (class_id, week_key, ts_id) in class_busy:
                            class_conflict = True
                            break
                        if _is_block_locked_for_class_slot(class_id, week_key, ts_id):
                            class_conflict = True
                            break
                    if class_conflict:
                        conflicting_items = _find_class_conflicting_items(
                            list(subject.class_ids),
                            week_key,
                            ts_id,
                            subject.id,
                        )
                        moved_any = False
                        for conflicting_item in conflicting_items:
                            if _try_relocate_item(
                                conflicting_item,
                                week_key,
                                ts_id,
                                depth_remaining=REPAIR_RELOCATION_DEPTH,
                            ):
                                moved_any = True
                        if moved_any:
                            class_conflict = any(
                                (class_id, week_key, ts_id) in class_busy
                                for class_id in subject.class_ids
                            )
                        if class_conflict:
                            continue

                    teacher_conflict = False
                    teacher_blockers: List[ScheduledItem] = []
                    for teacher_id in teacher_ids:
                        if (teacher_id, week_key, ts_id) in teacher_busy:
                            teacher_conflict = True
                            teacher_blockers.extend(
                                [
                                    other_item
                                    for other_item in working_items
                                    if (other_item.week_type or "base") == week_key
                                    and other_item.timeslot_id == ts_id
                                    and teacher_id in _item_teacher_ids_for_rules(other_item)
                                    and other_item.subject_id != subject.id
                                ]
                            )
                            break
                        if teacher_day_count[(teacher_id, week_key, ts.day)] >= 3:
                            teacher_conflict = True
                            teacher_blockers.extend(
                                [
                                    other_item
                                    for other_item in working_items
                                    if (other_item.week_type or "base") == week_key
                                    and other_item.day == ts.day
                                    and teacher_id in _item_teacher_ids_for_rules(other_item)
                                    and other_item.subject_id != subject.id
                                ]
                            )
                            break
                    if teacher_conflict:
                        moved_any = False
                        for blocker in teacher_blockers:
                            if _try_relocate_item(
                                blocker,
                                week_key,
                                ts_id,
                                depth_remaining=REPAIR_RELOCATION_DEPTH,
                            ):
                                moved_any = True

                        if moved_any:
                            teacher_conflict = False
                            for teacher_id in teacher_ids:
                                if (teacher_id, week_key, ts_id) in teacher_busy:
                                    teacher_conflict = True
                                    break
                                if teacher_day_count[(teacher_id, week_key, ts.day)] >= 3:
                                    teacher_conflict = True
                                    break

                    if teacher_conflict:
                        continue

                    if not _can_place_subject_on_day(subject, week_key, ts.day, ts.period):
                        continue

                    added_units = _add_item(
                        subject,
                        teacher_ids,
                        primary_teacher_id,
                        week_key,
                        ts_id,
                    )
                    added_count += 1
                    placed_units_snapshot[subject.id] += added_units
                    remaining_shortfall -= added_units
                    progress = True
                    break

        # Second-stage local search: fix remaining hard-rule violations via relocations
        # without changing totals.
        def _subject_day_violation_items() -> List[ScheduledItem]:
            grouped: Dict[Tuple[str, str, str], List[ScheduledItem]] = defaultdict(list)
            for scheduled_item in working_items:
                grouped[(scheduled_item.subject_id, scheduled_item.week_type or "base", scheduled_item.day)].append(scheduled_item)

            candidates: List[ScheduledItem] = []
            for (subject_id, _week_key, _day), grouped_items in grouped.items():
                subject = subjects_by_id.get(subject_id)
                if _is_norsk_vg3_subject(subject):
                    if len(grouped_items) <= 1:
                        continue
                    if len(grouped_items) == 2 and _is_norsk_vg3_double_session_pair(sorted([grouped_items[0].period, grouped_items[1].period])):
                        continue
                    # Keep one in place and move the rest to restore valid day pattern.
                    for idx, grouped_item in enumerate(sorted(grouped_items, key=lambda it: it.period)):
                        if idx == 0:
                            continue
                        candidates.append(grouped_item)
                    continue
                if len(grouped_items) <= 1:
                    continue
                for idx, grouped_item in enumerate(grouped_items):
                    if idx == 0:
                        continue
                    candidates.append(grouped_item)
            return candidates

        def _teacher_day_violation_items() -> List[ScheduledItem]:
            grouped: Dict[Tuple[str, str, str], List[ScheduledItem]] = defaultdict(list)
            for scheduled_item in working_items:
                week_key = scheduled_item.week_type or "base"
                for teacher_id in _item_teacher_ids_for_rules(scheduled_item):
                    grouped[(teacher_id, week_key, scheduled_item.day)].append(scheduled_item)

            candidates: List[ScheduledItem] = []
            for (_teacher_id, _week_key, _day), grouped_items in grouped.items():
                if len(grouped_items) <= 3:
                    continue
                for grouped_item in grouped_items:
                    candidates.append(grouped_item)

            # Try moving non-block items first.
            candidates.sort(key=lambda it: 1 if _is_block_item_for_rules(it) else 0)
            return candidates

        max_violation_moves = 120
        for _ in range(max_violation_moves):
            moved_any = False

            # Prioritize removing same-subject/day duplicates first.
            for violating_item in _subject_day_violation_items():
                week_key = violating_item.week_type or "base"
                if _try_relocate_item(violating_item, week_key, ""):
                    moved_any = True
                    break

            if moved_any:
                continue

            # Then reduce teacher daily overloads.
            for violating_item in _teacher_day_violation_items():
                week_key = violating_item.week_type or "base"
                if _try_relocate_item(violating_item, week_key, ""):
                    moved_any = True
                    break

            if not moved_any:
                break

        _rebuild_usage_maps()

        def _local_cp_sat_violation_repair() -> bool:
            violation_seed_items = _subject_day_violation_items() + _teacher_day_violation_items()
            if not violation_seed_items:
                return False

            affected_weeks: Set[str] = set()
            affected_classes: Set[str] = set()
            affected_teachers: Set[str] = set()
            affected_subjects: Set[str] = set()
            for seed_item in violation_seed_items:
                week_key = seed_item.week_type or "base"
                affected_weeks.add(week_key)
                affected_subjects.add(seed_item.subject_id)
                for class_id in seed_item.class_ids:
                    affected_classes.add(class_id)
                for teacher_id in _item_teacher_ids_for_rules(seed_item):
                    affected_teachers.add(teacher_id)

            movable_indices: List[int] = []
            for idx, scheduled_item in enumerate(working_items):
                if _is_block_item_for_rules(scheduled_item):
                    continue
                week_key = scheduled_item.week_type or "base"
                if week_key not in affected_weeks:
                    continue
                item_teacher_ids = set(_item_teacher_ids_for_rules(scheduled_item))
                if (
                    any(class_id in affected_classes for class_id in scheduled_item.class_ids)
                    or any(teacher_id in affected_teachers for teacher_id in item_teacher_ids)
                    or scheduled_item.subject_id in affected_subjects
                ):
                    movable_indices.append(idx)

            if not movable_indices:
                return False

            # Keep neighborhood bounded for stable runtime.
            movable_indices = movable_indices[:80]
            movable_index_set = set(movable_indices)

            fixed_class_slot_count: Dict[Tuple[str, str, str], int] = defaultdict(int)
            fixed_teacher_slot_count: Dict[Tuple[str, str, str], int] = defaultdict(int)
            fixed_teacher_day_count: Dict[Tuple[str, str, str], int] = defaultdict(int)
            fixed_subject_day_count: Dict[Tuple[str, str, str], int] = defaultdict(int)

            for idx, scheduled_item in enumerate(working_items):
                if idx in movable_index_set:
                    continue
                week_key = scheduled_item.week_type or "base"
                for class_id in scheduled_item.class_ids:
                    fixed_class_slot_count[(class_id, week_key, scheduled_item.timeslot_id)] += 1
                for teacher_id in _item_teacher_ids_for_rules(scheduled_item):
                    fixed_teacher_slot_count[(teacher_id, week_key, scheduled_item.timeslot_id)] += 1
                    fixed_teacher_day_count[(teacher_id, week_key, scheduled_item.day)] += 1
                fixed_subject_day_count[(scheduled_item.subject_id, week_key, scheduled_item.day)] += 1

            model = cp_model.CpModel()
            y: Dict[Tuple[int, str], cp_model.IntVar] = {}
            candidate_days: Dict[Tuple[int, str], str] = {}
            current_slot_by_index: Dict[int, str] = {}

            for idx in movable_indices:
                item = working_items[idx]
                week_key = item.week_type or "base"
                subject = subjects_by_id.get(item.subject_id)
                if not subject:
                    continue

                current_slot_by_index[idx] = item.timeslot_id
                item_units = _item_units(item, timeslot_units_map)

                allowed_slots = _compute_allowed_timeslots(
                    subject,
                    alternating_all_timeslot_ids,
                    alternating_block_to_timeslots,
                    alternating_timeslots_by_id,
                )
                allowed_weeks = _compute_allowed_weeks(
                    subject,
                    data.alternating_weeks_enabled,
                    blocks_by_id_for_rules,
                    linked_block_ids_for_rules,
                )

                candidate_slot_ids: Set[str] = {item.timeslot_id}
                if week_key in allowed_weeks:
                    for slot_id in allowed_slots:
                        if timeslot_units_map.get(slot_id, 1) != item_units:
                            continue

                        class_blocked = any(
                            _is_block_locked_for_class_slot(class_id, week_key, slot_id)
                            for class_id in item.class_ids
                        )
                        if class_blocked and slot_id != item.timeslot_id:
                            continue

                        teacher_unavailable = False
                        for teacher_id in _item_teacher_ids_for_rules(item):
                            if teacher_id in alternating_teachers_by_id and slot_id in set(alternating_teachers_by_id[teacher_id].unavailable_timeslots):
                                teacher_unavailable = True
                                break
                            if slot_id in alternating_teacher_meeting_unavailable.get(teacher_id, set()):
                                teacher_unavailable = True
                                break
                        if teacher_unavailable and slot_id != item.timeslot_id:
                            continue

                        candidate_slot_ids.add(slot_id)

                slot_var_keys: List[Tuple[int, str]] = []
                for slot_id in sorted(candidate_slot_ids, key=_alternating_slot_sort_key):
                    key = (idx, slot_id)
                    y[key] = model.NewBoolVar(f"move_{idx}_{slot_id}")
                    slot_var_keys.append(key)
                    ts = alternating_timeslots_by_id[slot_id]
                    candidate_days[key] = ts.day

                if not slot_var_keys:
                    return False
                model.Add(sum(y[key] for key in slot_var_keys) == 1)

            if not y:
                return False

            # No class slot collisions.
            class_slot_keys: Set[Tuple[str, str, str]] = set(fixed_class_slot_count.keys())
            for idx in movable_indices:
                item = working_items[idx]
                week_key = item.week_type or "base"
                for slot_id in {slot for (item_idx, slot) in y if item_idx == idx}:
                    for class_id in item.class_ids:
                        class_slot_keys.add((class_id, week_key, slot_id))

            for class_id, week_key, slot_id in class_slot_keys:
                expr_terms = [
                    y[(idx, cand_slot)]
                    for (idx, cand_slot) in y
                    if (working_items[idx].week_type or "base") == week_key
                    and cand_slot == slot_id
                    and class_id in (working_items[idx].class_ids or [])
                ]
                model.Add(fixed_class_slot_count.get((class_id, week_key, slot_id), 0) + sum(expr_terms) <= 1)

            # No teacher slot collisions.
            teacher_slot_keys: Set[Tuple[str, str, str]] = set(fixed_teacher_slot_count.keys())
            for idx in movable_indices:
                item = working_items[idx]
                week_key = item.week_type or "base"
                item_teacher_ids = _item_teacher_ids_for_rules(item)
                for slot_id in {slot for (item_idx, slot) in y if item_idx == idx}:
                    for teacher_id in item_teacher_ids:
                        teacher_slot_keys.add((teacher_id, week_key, slot_id))

            for teacher_id, week_key, slot_id in teacher_slot_keys:
                expr_terms = [
                    y[(idx, cand_slot)]
                    for (idx, cand_slot) in y
                    if (working_items[idx].week_type or "base") == week_key
                    and cand_slot == slot_id
                    and teacher_id in _item_teacher_ids_for_rules(working_items[idx])
                ]
                model.Add(fixed_teacher_slot_count.get((teacher_id, week_key, slot_id), 0) + sum(expr_terms) <= 1)

            teacher_over_vars: List[cp_model.IntVar] = []
            for teacher_id in affected_teachers:
                for week_key in affected_weeks:
                    for day in DAY_ORDER_INDEX.keys():
                        expr_terms = [
                            y[(idx, cand_slot)]
                            for (idx, cand_slot) in y
                            if (working_items[idx].week_type or "base") == week_key
                            and teacher_id in _item_teacher_ids_for_rules(working_items[idx])
                            and candidate_days[(idx, cand_slot)].lower() == day
                        ]
                        if not expr_terms and fixed_teacher_day_count.get((teacher_id, week_key, day.title()), 0) == 0:
                            continue
                        over = model.NewIntVar(0, 10, f"teacher_over_{teacher_id}_{week_key}_{day}")
                        day_total = fixed_teacher_day_count.get((teacher_id, week_key, day.title()), 0) + sum(expr_terms)
                        model.Add(over >= day_total - 3)
                        teacher_over_vars.append(over)

            subject_over_vars: List[cp_model.IntVar] = []
            for subject_id in affected_subjects:
                subject = subjects_by_id.get(subject_id)
                if _is_norsk_vg3_subject(subject):
                    continue
                for week_key in affected_weeks:
                    for day in DAY_ORDER_INDEX.keys():
                        expr_terms = [
                            y[(idx, cand_slot)]
                            for (idx, cand_slot) in y
                            if working_items[idx].subject_id == subject_id
                            and (working_items[idx].week_type or "base") == week_key
                            and candidate_days[(idx, cand_slot)].lower() == day
                        ]
                        if not expr_terms and fixed_subject_day_count.get((subject_id, week_key, day.title()), 0) == 0:
                            continue
                        over = model.NewIntVar(0, 10, f"subject_over_{subject_id}_{week_key}_{day}")
                        day_total = fixed_subject_day_count.get((subject_id, week_key, day.title()), 0) + sum(expr_terms)
                        model.Add(over >= day_total - 1)
                        subject_over_vars.append(over)

            moved_vars: List[cp_model.IntVar] = []
            for idx in movable_indices:
                current_slot_id = current_slot_by_index.get(idx)
                if not current_slot_id or (idx, current_slot_id) not in y:
                    continue
                moved = model.NewBoolVar(f"moved_{idx}")
                model.Add(y[(idx, current_slot_id)] == 0).OnlyEnforceIf(moved)
                model.Add(y[(idx, current_slot_id)] == 1).OnlyEnforceIf(moved.Not())
                moved_vars.append(moved)

            model.Minimize(
                1000 * sum(teacher_over_vars)
                + 800 * sum(subject_over_vars)
                + 3 * sum(moved_vars)
            )

            solver = cp_model.CpSolver()
            solver.parameters.max_time_in_seconds = 15.0
            solver.parameters.num_search_workers = _cp_sat_workers()
            status = solver.Solve(model)
            if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                return False

            changed = False
            for idx in movable_indices:
                chosen_slot_id = None
                for slot_id in {slot for (item_idx, slot) in y if item_idx == idx}:
                    if solver.Value(y[(idx, slot_id)]) == 1:
                        chosen_slot_id = slot_id
                        break
                if not chosen_slot_id:
                    continue

                item = working_items[idx]
                if item.timeslot_id == chosen_slot_id:
                    continue
                ts = alternating_timeslots_by_id[chosen_slot_id]
                item.timeslot_id = chosen_slot_id
                item.day = ts.day
                item.period = ts.period
                item.start_time = None
                item.end_time = None
                changed = True

            return changed

        if _local_cp_sat_violation_repair():
            _rebuild_usage_maps()

        def _collect_invalid_subject_day_groups() -> List[Tuple[Tuple[str, str, str], List[ScheduledItem]]]:
            grouped: Dict[Tuple[str, str, str], List[ScheduledItem]] = defaultdict(list)
            for scheduled_item in working_items:
                grouped[(scheduled_item.subject_id, scheduled_item.week_type or "base", scheduled_item.day)].append(scheduled_item)

            invalid_groups: List[Tuple[Tuple[str, str, str], List[ScheduledItem]]] = []
            for key, grouped_items in grouped.items():
                subject_id, _week_key, _day = key
                if subject_id in block_subject_ids:
                    continue
                subject = subjects_by_id.get(subject_id)
                periods = sorted(item.period for item in grouped_items)

                if _is_norsk_vg3_subject(subject):
                    if len(grouped_items) <= 1:
                        continue
                    if len(grouped_items) == 2 and _is_norsk_vg3_double_session_pair(periods):
                        continue
                    invalid_groups.append((key, sorted(grouped_items, key=lambda it: it.period)))
                    continue

                if len(grouped_items) > 1:
                    invalid_groups.append((key, sorted(grouped_items, key=lambda it: it.period)))

            return invalid_groups

        # Final hard cleanup: enforce one-subject-per-day everywhere, with the
        # only exception that Norsk vg3 may appear exactly twice as period pair
        # 1+2 or 3+4 on the same day.
        for _ in range(200):
            invalid_groups = _collect_invalid_subject_day_groups()
            if not invalid_groups:
                break

            changed = False
            for (subject_id, _week_key, _day), grouped_items in invalid_groups:
                subject = subjects_by_id.get(subject_id)

                keep_ids: Set[int] = set()
                if _is_norsk_vg3_subject(subject):
                    valid_pair: Tuple[ScheduledItem, ScheduledItem] | None = None
                    for i in range(len(grouped_items)):
                        for j in range(i + 1, len(grouped_items)):
                            pair_periods = sorted([grouped_items[i].period, grouped_items[j].period])
                            if _is_norsk_vg3_double_session_pair(pair_periods):
                                valid_pair = (grouped_items[i], grouped_items[j])
                                break
                        if valid_pair is not None:
                            break
                    if valid_pair is not None:
                        keep_ids = {id(valid_pair[0]), id(valid_pair[1])}
                    elif grouped_items:
                        keep_ids = {id(grouped_items[0])}
                elif grouped_items:
                    keep_ids = {id(grouped_items[0])}

                for grouped_item in grouped_items:
                    if id(grouped_item) in keep_ids:
                        continue
                    week_key = grouped_item.week_type or "base"
                    if _try_relocate_item(
                        grouped_item,
                        week_key,
                        grouped_item.timeslot_id,
                        depth_remaining=REPAIR_FINAL_CLEANUP_RELOCATION_DEPTH,
                    ):
                        changed = True
                        continue

                    _remove_item(grouped_item)
                    changed = True

                if changed:
                    _rebuild_usage_maps()
                    break

            if not changed:
                break

        return working_items, added_count

    def _success_response_with_hard_rules(response: ScheduleResponse) -> ScheduleResponse:
        if response.status != "success":
            return response
        if _timed_out():
            generation_timed_out = True
            metadata = dict(response.metadata or {})
            metadata["timed_out"] = 1.0
            return ScheduleResponse(
                status="infeasible",
                message=f"Global solver timeout reached ({solver_timeout_seconds}s) before post-processing.",
                schedule=list(response.schedule or []),
                metadata=metadata,
                diagnostics=dict(response.diagnostics or {}),
            )

        remaining_budget = deadline_monotonic - time.monotonic()
        if solver_timeout_seconds <= 30 or remaining_budget <= 15.0:
            metadata = dict(response.metadata or {})
            metadata["postprocess_skipped_timeout"] = 1.0
            metadata["remaining_budget_seconds"] = float(max(0.0, remaining_budget))
            sched = list(response.schedule or [])
            return ScheduleResponse(
                status=response.status,
                message=response.message,
                schedule=sched,
                metadata=metadata,
                diagnostics=dict(response.diagnostics or {}),
                cautions=_cautions_for(sched),
            )

        def _enforce_strict_subject_day_pattern(items: List[ScheduledItem]) -> List[ScheduledItem]:
            grouped: Dict[Tuple[str, str, str], List[ScheduledItem]] = defaultdict(list)
            for item in items:
                grouped[(item.subject_id, item.week_type or "base", item.day)].append(item)

            keep_item_ids: Set[int] = set()
            for (subject_id, _week_key, _day), grouped_items in grouped.items():
                # Block-linked subjects are block entities and must never be
                # collapsed by name-like cleanup here; they are distinct by ID.
                if subject_id in block_subject_ids:
                    keep_item_ids.update(id(it) for it in grouped_items)
                    continue

                subject = subjects_by_id.get(subject_id)
                ordered_items = sorted(grouped_items, key=lambda it: (it.period, it.timeslot_id))

                if _is_norsk_vg3_subject(subject):
                    if len(ordered_items) <= 1:
                        keep_item_ids.update(id(it) for it in ordered_items)
                        continue

                    pair_items: Tuple[ScheduledItem, ScheduledItem] | None = None
                    for i in range(len(ordered_items)):
                        for j in range(i + 1, len(ordered_items)):
                            pair_periods = sorted([ordered_items[i].period, ordered_items[j].period])
                            if _is_norsk_vg3_double_session_pair(pair_periods):
                                pair_items = (ordered_items[i], ordered_items[j])
                                break
                        if pair_items is not None:
                            break

                    if pair_items is not None:
                        keep_item_ids.add(id(pair_items[0]))
                        keep_item_ids.add(id(pair_items[1]))
                    elif ordered_items:
                        keep_item_ids.add(id(ordered_items[0]))
                    continue

                if ordered_items:
                    keep_item_ids.add(id(ordered_items[0]))

            return [item for item in items if id(item) in keep_item_ids]

        repaired_schedule, repaired_count = _repair_missing_units(list(response.schedule or []))
        if _timed_out():
            generation_timed_out = True
            metadata = dict(response.metadata or {})
            metadata["timed_out"] = 1.0
            return ScheduleResponse(
                status="infeasible",
                message=f"Global solver timeout reached ({solver_timeout_seconds}s) during repair stage.",
                schedule=repaired_schedule,
                metadata=metadata,
                diagnostics=dict(response.diagnostics or {}),
            )
        sanitized_schedule = _post_optimize_ab_day_uniqueness(
            data,
            repaired_schedule,
            timeslot_units_map,
        )
        sanitized_schedule = _enforce_strict_subject_day_pattern(sanitized_schedule)
        # After enforcement may have stripped post-optimization sessions that were placed on
        # the same day as another occurrence, re-fill any remaining full-slot shortages as
        # standalone A-only or B-only placements (pairing is a preference, not a requirement).
        if data.alternating_weeks_enabled:
            sanitized_schedule = _fill_reduced_tail_shortage_for_partial_weeks(
                data,
                sanitized_schedule,
                timeslot_units_map,
            )
            sanitized_schedule = _fill_regular_slot_shortage_for_partial_weeks(
                data,
                sanitized_schedule,
                timeslot_units_map,
            )
        sanitized_schedule = _assign_rooms_to_schedule(
            sanitized_schedule,
            data,
            {s.id: s for s in data.subjects},
            {cls.id: cls.base_room_id for cls in data.classes if cls.base_room_id},
        )
        subject_day_violations, teacher_day_violations = _hard_post_rule_violation_counts(sanitized_schedule)

        # Hard guard: keep required x45 totals exact for non-block subjects.
        placed_units_by_subject: Dict[str, int] = defaultdict(int)
        for item in sanitized_schedule:
            if item.subject_id in block_subject_ids:
                continue
            placed_units_by_subject[item.subject_id] += _item_units(item, timeslot_units_map)

        mismatches: List[Tuple[str, int, int]] = []
        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue
            weekly_units = max(0, int(subject.sessions_per_week or 0))
            expected_total = weekly_units * (2 if data.alternating_weeks_enabled else 1)
            actual_total = placed_units_by_subject.get(subject.id, 0)
            if actual_total != expected_total:
                mismatches.append((subject.id, expected_total, actual_total))

        def _missing_subject_blocker_traces(
            items: List[ScheduledItem],
            mismatched: List[Tuple[str, int, int]],
        ) -> List[Dict[str, Any]]:
            if not mismatched:
                return []

            items_by_week_slot: Dict[Tuple[str, str], List[ScheduledItem]] = defaultdict(list)
            teacher_day_counts: Dict[Tuple[str, str, str], int] = defaultdict(int)
            subject_day_counts: Dict[Tuple[str, str, str], int] = defaultdict(int)
            placed_by_subject_week: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))

            for it in items:
                wk = it.week_type or "base"
                items_by_week_slot[(wk, it.timeslot_id)].append(it)
                subject_day_counts[(it.subject_id, wk, it.day)] += 1
                placed_by_subject_week[it.subject_id][wk] += _item_units(it, timeslot_units_map)
                for tid in _item_teacher_ids_for_rules(it):
                    teacher_day_counts[(tid, wk, it.day)] += 1

            week_keys = ["A", "B"] if data.alternating_weeks_enabled else ["base"]
            subject_by_id = {s.id: s for s in data.subjects}
            traces: List[Dict[str, Any]] = []

            def _diag_can_place_subject_on_day(
                subject: Subject,
                week_key: str,
                day: str,
                period: int,
            ) -> bool:
                periods = [
                    it.period
                    for it in items
                    if it.subject_id == subject.id
                    and (it.week_type or "base") == week_key
                    and it.day == day
                ]
                if not _is_norsk_vg3_subject(subject):
                    return len(periods) == 0
                if len(periods) == 0:
                    return True
                if len(periods) >= 2:
                    return False
                return _is_norsk_vg3_double_session_pair(sorted([periods[0], period]))

            for subject_id, expected_total, actual_total in sorted(mismatched, key=lambda t: (t[1] - t[2]), reverse=True):
                subject = subject_by_id.get(subject_id)
                if not subject:
                    continue

                teacher_ids = alternating_subject_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
                allowed_slots = _compute_allowed_timeslots(
                    subject,
                    alternating_all_timeslot_ids,
                    alternating_block_to_timeslots,
                    alternating_timeslots_by_id,
                )
                allowed_weeks = _compute_allowed_weeks(
                    subject,
                    data.alternating_weeks_enabled,
                    blocks_by_id_for_rules,
                    linked_block_ids_for_rules,
                )

                filtered_slots = set(allowed_slots)
                for teacher_id in teacher_ids:
                    if teacher_id in alternating_teachers_by_id:
                        filtered_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
                    filtered_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())

                class_hits = 0
                teacher_slot_hits = 0
                teacher_day_cap_hits = 0
                same_day_rule_hits = 0
                sample_reasons: List[str] = []

                for week_key in week_keys:
                    if week_key not in allowed_weeks:
                        continue
                    for ts_id in sorted(filtered_slots, key=_alternating_slot_sort_key):
                        ts = alternating_timeslots_by_id.get(ts_id)
                        if not ts:
                            continue

                        slot_items = items_by_week_slot.get((week_key, ts_id), [])

                        class_conflict_item = next(
                            (
                                other
                                for other in slot_items
                                if bool(set(other.class_ids or []) & set(subject.class_ids or []))
                            ),
                            None,
                        )
                        if class_conflict_item is not None:
                            class_hits += 1
                            if len(sample_reasons) < 3:
                                sample_reasons.append(
                                    f"class-slot {week_key} {ts.day} p{ts.period} blocked by {class_conflict_item.subject_id}"
                                )
                            continue

                        teacher_slot_conflict_item = None
                        if teacher_ids:
                            teacher_slot_conflict_item = next(
                                (
                                    other
                                    for other in slot_items
                                    if bool(set(_item_teacher_ids_for_rules(other)) & set(teacher_ids))
                                ),
                                None,
                            )
                        if teacher_slot_conflict_item is not None:
                            teacher_slot_hits += 1
                            if len(sample_reasons) < 3:
                                sample_reasons.append(
                                    f"teacher-slot {week_key} {ts.day} p{ts.period} blocked by {teacher_slot_conflict_item.subject_id}"
                                )
                            continue

                        day_cap_hit = False
                        for teacher_id in teacher_ids:
                            if teacher_day_counts[(teacher_id, week_key, ts.day)] >= 3:
                                day_cap_hit = True
                                break
                        if day_cap_hit:
                            teacher_day_cap_hits += 1
                            if len(sample_reasons) < 3:
                                sample_reasons.append(
                                    f"teacher-day-cap {week_key} {ts.day} already at 3"
                                )
                            continue

                        if not _diag_can_place_subject_on_day(subject, week_key, ts.day, ts.period):
                            same_day_rule_hits += 1
                            if len(sample_reasons) < 3:
                                sample_reasons.append(
                                    f"same-subject/day rule blocks {week_key} {ts.day} p{ts.period}"
                                )
                            continue

                missing_units = max(0, expected_total - actual_total)
                traces.append(
                    {
                        "subject_id": subject.id,
                        "subject_name": subject.name,
                        "expected_units": expected_total,
                        "actual_units": actual_total,
                        "missing_units": missing_units,
                        "placed_units_by_week": {
                            wk: placed_by_subject_week[subject.id].get(wk, 0)
                            for wk in week_keys
                        },
                        "blockers": {
                            "class_slot": class_hits,
                            "teacher_slot": teacher_slot_hits,
                            "teacher_day_cap": teacher_day_cap_hits,
                            "same_day_rule": same_day_rule_hits,
                        },
                        "samples": sample_reasons[:3],
                    }
                )

            return traces

        if mismatches:
            preview = ", ".join(
                f"{subject_id}: exp={expected}u act={actual}u"
                for subject_id, expected, actual in mismatches[:5]
            )
            traces = _missing_subject_blocker_traces(sanitized_schedule, mismatches)
            traces_text_lines: List[str] = []
            for trace in traces[:14]:
                per_week_text = ", ".join(
                    f"{wk}:{int(units)}u"
                    for wk, units in (trace.get("placed_units_by_week") or {}).items()
                )
                blockers = trace.get("blockers") or {}
                samples = trace.get("samples") or []
                samples_text = " | ".join(samples) if samples else "no candidate blockers sampled"
                traces_text_lines.append(
                    f"{trace.get('subject_name')} ({trace.get('subject_id')}) missing {trace.get('missing_units')}u "
                    f"[{per_week_text}] -> class_slot={int(blockers.get('class_slot', 0))}, "
                    f"teacher_slot={int(blockers.get('teacher_slot', 0))}, "
                    f"teacher_day_cap={int(blockers.get('teacher_day_cap', 0))}, "
                    f"same_day_rule={int(blockers.get('same_day_rule', 0))}. samples: {samples_text}"
                )
            traces_text = "\n".join(f"- {line}" for line in traces_text_lines)
            return ScheduleResponse(
                status="infeasible",
                message=(
                    "Rejected schedule because required x45 totals are not exact for one or more subjects. "
                    f"Examples: {preview}."
                    + ("\nBlocker diagnostics by subject:\n" + traces_text if traces_text else "")
                ),
                schedule=sanitized_schedule,
                metadata=dict(response.metadata or {}),
                diagnostics={
                    "missing_subjects": traces,
                },
            )

        if subject_day_violations > 0 or teacher_day_violations > 0:
            return ScheduleResponse(
                status="infeasible",
                message=(
                    "Rejected schedule because hard placement rules were violated after repair "
                    f"(subject-day: {subject_day_violations}, teacher-day: {teacher_day_violations})."
                ),
                schedule=sanitized_schedule,
                metadata=dict(response.metadata or {}),
                diagnostics=dict(response.diagnostics or {}),
            )

        message = response.message
        if repaired_count > 0:
            message = f"{message} Repaired {repaired_count} missing placements while preserving x45 totals."
        return ScheduleResponse(
            status="success",
            message=message,
            schedule=sanitized_schedule,
            metadata=dict(response.metadata or {}),
            diagnostics=dict(response.diagnostics or {}),
            cautions=_cautions_for(sanitized_schedule),
        )

    def _alternating_slot_sort_key(ts_id: str) -> Tuple[str, int]:
        ts = alternating_timeslots_by_id[ts_id]
        return (ts.day, ts.period)

    def _odd_subject_can_hit_exact_week_units(subject: Subject) -> bool:
        target_units = max(0, int(subject.sessions_per_week or 0))
        if target_units <= 0:
            return True

        allowed_slots = _compute_allowed_timeslots(
            subject,
            alternating_all_timeslot_ids,
            alternating_block_to_timeslots,
            alternating_timeslots_by_id,
        )

        teacher_ids = alternating_subject_teacher_ids.get(subject.id, _subject_teacher_ids(subject))
        for teacher_id in teacher_ids:
            if teacher_id in alternating_teachers_by_id:
                allowed_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
            allowed_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())

        reachable_units: Set[int] = {0}
        for ts_id in sorted(allowed_slots, key=_alternating_slot_sort_key):
            slot_units = alternating_timeslot_units_by_id.get(ts_id, 1)
            additions = {
                used_units + slot_units
                for used_units in reachable_units
                if used_units + slot_units <= target_units
            }
            reachable_units |= additions
            if target_units in reachable_units:
                return True

        return target_units in reachable_units

    odd_subject_needs_oriented_split: Set[str] = {
        subject.id
        for subject in data.subjects
        if subject.id in auto_balanced_odd_subject_ids
        and not _odd_subject_can_hit_exact_week_units(subject)
    }

    def _build_partial_odd_subject_ids(strategy: str) -> Set[str]:
        if strategy == "all_partial":
            return set(auto_balanced_odd_subject_ids)

        # Alternate A-heavy/B-heavy odd subjects per class bucket.
        # A-heavy subjects are not marked partial in A-week; B-heavy are partial.
        if strategy == "alternate_heavy":
            bucketed: Dict[str, List[Subject]] = defaultdict(list)
            odd_by_id = {s.id: s for s in data.subjects if s.id in auto_balanced_odd_subject_ids}
            for subject in odd_by_id.values():
                bucket = subject.class_ids[0] if subject.class_ids else "__global__"
                bucketed[bucket].append(subject)

            a_heavy_ids: Set[str] = set()
            for subjects_in_bucket in bucketed.values():
                subjects_in_bucket.sort(
                    key=lambda s: (int(s.sessions_per_week or 1), s.name.lower(), s.id)
                )
                for idx, subject in enumerate(subjects_in_bucket):
                    if idx % 2 == 0:
                        a_heavy_ids.add(subject.id)

            return set(auto_balanced_odd_subject_ids) - a_heavy_ids

        return set(auto_balanced_odd_subject_ids)

    def _build_odd_heavy_week_by_subject(
        strategy: str,
        odd_order_variant: int,
        seed_variant: int,
    ) -> Dict[str, str]:
        if strategy != "alternate_heavy":
            return {}

        bucketed: Dict[str, List[Subject]] = defaultdict(list)
        for subject in data.subjects:
            if subject.id not in odd_subject_needs_oriented_split:
                continue
            bucket = subject.class_ids[0] if subject.class_ids else "__global__"
            bucketed[bucket].append(subject)

        heavy_week_by_subject: Dict[str, str] = {}
        for subjects_in_bucket in bucketed.values():
            ordered_subjects = sorted(
                subjects_in_bucket,
                key=lambda s: (int(s.sessions_per_week or 1), s.name.lower(), s.id),
            )
            if ordered_subjects:
                if odd_order_variant == 1:
                    ordered_subjects = list(reversed(ordered_subjects))
                elif odd_order_variant == 2:
                    ordered_subjects = ordered_subjects[1:] + ordered_subjects[:1]
                elif odd_order_variant >= 3:
                    seeded_subjects = list(ordered_subjects)
                    random.Random(23_911 + odd_order_variant * 4_321 + seed_variant * 10_003).shuffle(seeded_subjects)
                    ordered_subjects = seeded_subjects

            start_week = "A" if (odd_order_variant % 2) == 0 else "B"
            for idx, subject in enumerate(ordered_subjects):
                if start_week == "A":
                    heavy_week_by_subject[subject.id] = "A" if idx % 2 == 0 else "B"
                else:
                    heavy_week_by_subject[subject.id] = "B" if idx % 2 == 0 else "A"

        return heavy_week_by_subject

    def _schedule_quality(items: List[ScheduledItem]) -> int:
        subjects_by_id = {s.id: s for s in data.subjects}
        class_units_by_week: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        total_units_by_week: Counter[str] = Counter()
        for item in items:
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            item_units = _item_units(item, timeslot_units_map)
            total_units_by_week[week] += item_units
            for class_id in item.class_ids:
                class_units_by_week[class_id][week] += item_units

        class_ab_imbalance = 0
        max_class_imbalance = 0
        class_target_deviation = 0
        for class_id, week_units in class_units_by_week.items():
            a_units = week_units.get("A", 0)
            b_units = week_units.get("B", 0)
            imbalance = abs(a_units - b_units)
            class_ab_imbalance += imbalance
            max_class_imbalance = max(max_class_imbalance, imbalance)

            target_units = nominal_target_units_by_class.get(class_id)
            if target_units is not None:
                class_target_deviation += abs(a_units - target_units) + abs(b_units - target_units)

        global_ab_imbalance = abs(total_units_by_week.get("A", 0) - total_units_by_week.get("B", 0))
        reduced_tail_mismatch_penalty = _reduced_tail_ab_mismatch_penalty(items, timeslot_units_map)

        return (
            class_target_deviation * 20_000
            + global_ab_imbalance * 10_000
            + max_class_imbalance * 2_000
            + class_ab_imbalance * 1_000
            + reduced_tail_mismatch_penalty * 600
            +
            _odd_subject_unmatched_split_penalty(items, subjects_by_id) * 1000
            + _subject_day_repeat_penalty(items, subjects_by_id) * 100
            - _norsk_vg3_adjacent_double90_pairs(
                items,
                subjects_by_id,
                {t.id: t for t in data.timeslots},
                timeslot_units_map,
            ) * 5
        )

    def _hard_ab_balance_ok(items: List[ScheduledItem]) -> Tuple[bool, str]:
        units_by_subject_week: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        items_by_subject: Dict[str, List[ScheduledItem]] = defaultdict(list)
        for item in items:
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            units_by_subject_week[item.subject_id][week] += _item_units(item, timeslot_units_map)
            items_by_subject[item.subject_id].append(item)

        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue

            nominal = int(subject.sessions_per_week or 1)
            a_units = units_by_subject_week[subject.id].get("A", 0)
            b_units = units_by_subject_week[subject.id].get("B", 0)

            # Hard two-week conservation.
            if a_units + b_units != 2 * nominal:
                return (
                    False,
                    f"Hard A/B load violated for '{subject.name}' ({subject.id}): "
                    f"A={a_units}u, B={b_units}u, expected total {2 * nominal}u.",
                )

            # Hard per-week bound: each week can differ by at most 1 from nominal.
            lo = max(0, nominal - 1)
            hi = nominal + 1
            if a_units < lo or a_units > hi or b_units < lo or b_units > hi:
                return (
                    False,
                    f"Hard A/B load violated for '{subject.name}' ({subject.id}): "
                    f"A={a_units}u, B={b_units}u, allowed range per week [{lo}u, {hi}u].",
                )

            # Hard same-session pairing rule across A/B:
            # even subjects must pair all signatures; odd subjects may have one unmatched.
            a_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
            b_counts: Dict[Tuple[str, str, int, str | None, str | None], int] = defaultdict(int)
            for item in items_by_subject.get(subject.id, []):
                wk = item.week_type or "base"
                if wk not in {"A", "B"}:
                    continue
                sig = (item.timeslot_id, item.day, item.period, item.start_time, item.end_time)
                if wk == "A":
                    a_counts[sig] += 1
                else:
                    b_counts[sig] += 1

            matched = 0
            for sig in set(a_counts.keys()) | set(b_counts.keys()):
                matched += min(a_counts.get(sig, 0), b_counts.get(sig, 0))

            total_items = sum(a_counts.values()) + sum(b_counts.values())
            unmatched = total_items - 2 * matched
            allowed_unmatched = 1 if (nominal % 2 == 1) else 0
            if unmatched > allowed_unmatched:
                return (
                    False,
                    f"Hard A/B signature pairing violated for '{subject.name}' ({subject.id}): "
                    f"unmatched signatures={unmatched}, allowed={allowed_unmatched}.",
                )

        return True, ""

    def _target_units_for_week(
        subject: Subject,
        week_label: str,
        odd_split_mode: str,
        odd_heavy_week_by_subject: Dict[str, str],
    ) -> int:
        if week_label == "A" and subject.id in explicit_a_overrides:
            return max(0, int(explicit_a_overrides[subject.id]))
        if week_label == "B" and subject.id in explicit_b_overrides:
            return max(0, int(explicit_b_overrides[subject.id]))

        base_units = int(subject.sessions_per_week or 1)
        if subject.id not in auto_balanced_odd_subject_ids or subject.id in block_subject_ids:
            return max(0, base_units)
        if odd_split_mode == "balanced":
            preferred_heavy_week = odd_heavy_week_by_subject.get(subject.id)
            if preferred_heavy_week in {"A", "B"}:
                return max(0, base_units + 1 if week_label == preferred_heavy_week else base_units - 1)
            return max(0, base_units)
        if odd_split_mode == "a_heavy":
            return max(0, base_units + 1 if week_label == "A" else base_units - 1)
        return max(0, base_units - 1 if week_label == "A" else base_units + 1)

    def _desired_units_for_secondary_week(
        subject: Subject,
        primary_placed_units: int,
        secondary_week_label: str,
        odd_split_mode: str,
        odd_heavy_week_by_subject: Dict[str, str],
    ) -> int:
        if subject.id in odd_heavy_week_by_subject or odd_split_mode in {"a_heavy", "a_light"}:
            return _target_units_for_week(
                subject,
                secondary_week_label,
                odd_split_mode,
                odd_heavy_week_by_subject,
            )

        nominal_units = max(0, int(subject.sessions_per_week or 1))
        # Keep even-load subjects symmetric across A/B.
        # Dynamic two-week compensation is only needed for odd loads.
        if nominal_units % 2 == 0:
            return nominal_units

        total_two_week = 2 * nominal_units
        return max(0, total_two_week - primary_placed_units)

    reduced_tail_fallback_by_subject: Dict[str, bool] = {}

    def _subject_has_both_week_reduced_tail_capacity(subject_id: str) -> bool:
        cached = reduced_tail_fallback_by_subject.get(subject_id)
        if cached is not None:
            return cached

        subject = next((s for s in data.subjects if s.id == subject_id), None)
        if (
            not subject
            or subject.id not in auto_balanced_odd_subject_ids
            or subject.id in block_subject_ids
            or not subject.class_ids
        ):
            reduced_tail_fallback_by_subject[subject_id] = False
            return False

        teacher_ids = alternating_subject_teacher_ids.get(subject.id, _subject_teacher_ids(subject))

        def _reduced_tail_slots_for_week(week_label: str) -> Set[str]:
            allowed_slots = _compute_allowed_timeslots(
                subject,
                alternating_all_timeslot_ids,
                alternating_block_to_timeslots,
                alternating_timeslots_by_id,
            )

            for teacher_id in teacher_ids:
                if teacher_id in alternating_teachers_by_id:
                    allowed_slots -= set(alternating_teachers_by_id[teacher_id].unavailable_timeslots)
                allowed_slots -= alternating_teacher_meeting_unavailable.get(teacher_id, set())

            reduced_tail_by_class_slot: Set[Tuple[str, str]] = set()
            for block in data.blocks:
                if not block.class_ids:
                    continue
                for occ in block.occurrences:
                    occ_week = (occ.week_type or "both").upper()
                    if occ_week not in {"BOTH", week_label}:
                        continue

                    matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots) & alternating_all_timeslot_ids
                    occ_start = _to_minutes(occ.start_time)
                    occ_end = _to_minutes(occ.end_time)
                    if occ_start is None or occ_end is None:
                        continue

                    for ts_id in matched_slots:
                        ts = alternating_timeslots_by_id.get(ts_id)
                        if not ts:
                            continue
                        ts_start = _to_minutes(ts.start_time)
                        ts_end = _to_minutes(ts.end_time)
                        if ts_start is None or ts_end is None or ts_end <= ts_start:
                            continue
                        if not (occ_start < ts_start < occ_end < ts_end):
                            continue

                        reduced_start_min = ts_end - 45
                        if reduced_start_min < ts_start:
                            continue
                        if occ_end > reduced_start_min:
                            continue

                        for class_id in block.class_ids:
                            reduced_tail_by_class_slot.add((class_id, ts_id))

            return {
                ts_id
                for ts_id in allowed_slots
                if all((class_id, ts_id) in reduced_tail_by_class_slot for class_id in subject.class_ids)
            }

        result = bool(_reduced_tail_slots_for_week("A")) and bool(_reduced_tail_slots_for_week("B"))
        reduced_tail_fallback_by_subject[subject_id] = result
        return result

    def _run_alternating_attempt(
        primary_week_label: str,
        partial_priority: str,
        enforce_odd_min_a: bool,
        odd_strategy: str,
        odd_order_variant: int,
        odd_split_mode: str,
        exact_week_subject_ids: Set[str] | None = None,
        seed_variant: int = 0,
    ) -> ScheduleResponse:
        nonlocal generation_timed_out
        if _timed_out():
            generation_timed_out = True
            return ScheduleResponse(
                status="infeasible",
                message=f"Timed out before starting alternating attempt ({solver_timeout_seconds}s global limit).",
                schedule=[],
                metadata={"timed_out": 1.0},
            )
        exact_week_subject_ids = set(exact_week_subject_ids or set())
        secondary_week_label = "B" if primary_week_label == "A" else "A"
        odd_heavy_week_by_subject = _build_odd_heavy_week_by_subject(
            odd_strategy,
            odd_order_variant,
            seed_variant,
        )
        # Try both odd-subject orientations:
        # - "balanced": A gets sessions, B gets sessions (preferred)
        # - "a_light": A gets (sessions-1), B gets (sessions+1)
        # - "a_heavy": A gets (sessions+1), B gets (sessions-1)
        primary_week_overrides: Dict[str, int] = dict(
            explicit_a_overrides if primary_week_label == "A" else explicit_b_overrides
        )
        for subj in data.subjects:
            if subj.id in auto_balanced_odd_subject_ids and subj.id not in block_subject_ids:
                if subj.id in exact_week_subject_ids:
                    primary_week_overrides[subj.id] = max(0, int(subj.sessions_per_week or 1))
                    continue
                primary_week_overrides[subj.id] = _target_units_for_week(
                    subj,
                    primary_week_label,
                    odd_split_mode,
                    odd_heavy_week_by_subject,
                )

        # Relaxed attempts may allow odd subjects to underfill A when strict feasibility fails.
        partial_odd_subject_ids = _build_partial_odd_subject_ids(odd_strategy) if not enforce_odd_min_a else set()
        partial_min_units_primary: Dict[str, int] = {}
        if partial_odd_subject_ids:
            for subj in data.subjects:
                if subj.id in partial_odd_subject_ids and subj.id not in block_subject_ids:
                    partial_min_units_primary[subj.id] = max(0, int(subj.sessions_per_week or 1) - 1)

        odd_subject_ids_for_order = [s.id for s in data.subjects if s.id in auto_balanced_odd_subject_ids]
        odd_subject_ids_for_order.sort()
        if odd_subject_ids_for_order:
            if odd_order_variant == 1:
                odd_subject_ids_for_order = list(reversed(odd_subject_ids_for_order))
            elif odd_order_variant == 2:
                odd_subject_ids_for_order = odd_subject_ids_for_order[1:] + odd_subject_ids_for_order[:1]
            elif odd_order_variant >= 3:
                # Deterministic shuffle variants to explore additional placement orders.
                seeded = list(odd_subject_ids_for_order)
                random.Random(17_171 + odd_order_variant * 9_973 + seed_variant * 20_011).shuffle(seeded)
                odd_subject_ids_for_order = seeded
        subject_rank = {sid: i for i, sid in enumerate(odd_subject_ids_for_order)}

        response_primary = _generate_schedule_staged(
            data,
            week_label=primary_week_label,
            week_unit_overrides=primary_week_overrides or None,
            allow_partial_subject_ids=(partial_odd_subject_ids or None),
            partial_min_units_by_subject=(partial_min_units_primary or None),
            partial_subject_priority=partial_priority,
            subject_priority_rank=subject_rank,
            target_week_units_by_class=nominal_target_units_by_class,
            deadline_monotonic=deadline_monotonic,
            cp_solver_seed=seed_variant,
        )
        if _timed_out():
            generation_timed_out = True
            return ScheduleResponse(
                status="infeasible",
                message=(
                    f"Timed out after {primary_week_label}-week build "
                    f"({solver_timeout_seconds}s global limit)."
                ),
                schedule=list(response_primary.schedule or []),
                metadata={"timed_out": 1.0},
            )
        if response_primary.status != "success":
            failed_subject_match = re.search(r"\(([^)]+)\)", response_primary.message or "")
            failed_subject_id = failed_subject_match.group(1) if failed_subject_match else None

            # Retry once with a relaxed primary-week target for the failing odd subject.
            # This keeps alternating-week generation alive and lets the opposite week
            # absorb the extra odd-unit load (e.g. 2u + 4u) instead of hard-failing early.
            if failed_subject_id and failed_subject_id in auto_balanced_odd_subject_ids and failed_subject_id not in block_subject_ids:
                failed_subject = next((s for s in data.subjects if s.id == failed_subject_id), None)
                if failed_subject is not None:
                    relaxed_primary_overrides = dict(primary_week_overrides)
                    relaxed_target = max(0, int(failed_subject.sessions_per_week or 1) - 1)
                    relaxed_primary_overrides[failed_subject_id] = relaxed_target

                    response_primary_relaxed = _generate_schedule_staged(
                        data,
                        week_label=primary_week_label,
                        week_unit_overrides=relaxed_primary_overrides or None,
                        allow_partial_subject_ids={failed_subject_id},
                        partial_min_units_by_subject={failed_subject_id: relaxed_target},
                        partial_subject_priority=partial_priority,
                        subject_priority_rank=subject_rank,
                        target_week_units_by_class=nominal_target_units_by_class,
                        cp_solver_seed=seed_variant,
                        deadline_monotonic=deadline_monotonic,
                    )
                    if response_primary_relaxed.status == "success":
                        response_primary = response_primary_relaxed

            if response_primary.status != "success":
                failed_subject_match = re.search(r"\(([^)]+)\)", response_primary.message or "")
                failed_subject_id = failed_subject_match.group(1) if failed_subject_match else None
            if (
                not exact_week_subject_ids
                and failed_subject_id
                and _subject_has_both_week_reduced_tail_capacity(failed_subject_id)
            ):
                return _run_alternating_attempt(
                    primary_week_label,
                    partial_priority,
                    enforce_odd_min_a,
                    odd_strategy,
                    odd_order_variant,
                    odd_split_mode,
                    {failed_subject_id},
                    seed_variant,
                )

            metadata = dict(response_primary.metadata or {})
            partial_primary_schedule = list(response_primary.schedule or [])
            has_primary_week_items = any(
                (item.week_type or "base") == primary_week_label
                for item in partial_primary_schedule
            )
            metadata[f"failed_week_{primary_week_label.lower()}"] = 0.0 if has_primary_week_items else 1.0
            if partial_primary_schedule:
                metadata["partial"] = 1.0
                metadata["placed_count"] = float(len(partial_primary_schedule))
            return ScheduleResponse(
                status=response_primary.status,
                message=(
                    f"{primary_week_label}-week: {response_primary.message}"
                    if not partial_primary_schedule
                    else (
                        f"{primary_week_label}-week: {response_primary.message}"
                    )
                ),
                schedule=partial_primary_schedule,
                metadata=metadata,
            )

        subject_items_in_primary: Dict[str, List[ScheduledItem]] = defaultdict(list)
        primary_placed: Dict[str, int] = defaultdict(int)
        for item in response_primary.schedule:
            subject_items_in_primary[item.subject_id].append(item)
            if item.subject_id not in block_subject_ids:
                primary_placed[item.subject_id] += _item_units(item, timeslot_units_map)

        mirrored_fellesfag_subject_ids: Set[str] = set()
        for subj in data.subjects:
            if subj.subject_type != "fellesfag" or subj.id in block_subject_ids:
                continue
            nominal_units = max(0, int(subj.sessions_per_week or 0))
            if nominal_units % 2 == 1:
                continue
            allowed_weeks = _compute_allowed_weeks(
                subj,
                True,
                blocks_by_id_for_rules,
                linked_block_ids_for_rules,
            )
            if {"A", "B"}.issubset(allowed_weeks):
                mirrored_fellesfag_subject_ids.add(subj.id)

        seeded_secondary_items: List[ScheduledItem] = []
        mirrored_secondary_units_by_subject: Dict[str, int] = defaultdict(int)
        primary_slots_by_class: Dict[str, Set[str]] = defaultdict(set)
        primary_slots_by_subject: Dict[str, Set[str]] = defaultdict(set)
        primary_units_by_class: Dict[str, int] = defaultdict(int)
        for item in response_primary.schedule:
            item_units = _item_units(item, timeslot_units_map)
            primary_slots_by_subject[item.subject_id].add(item.timeslot_id)
            for class_id in item.class_ids:
                primary_slots_by_class[class_id].add(item.timeslot_id)
                primary_units_by_class[class_id] += item_units

        secondary_blocked_slots_by_class: Dict[str, Set[str]] = defaultdict(set)
        for block in data.blocks:
            if not block.class_ids:
                continue

            if block.occurrences:
                for occ in block.occurrences:
                    occ_week = (occ.week_type or "both").upper()
                    if occ_week not in {"BOTH", secondary_week_label}:
                        continue
                    matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots) & alternating_all_timeslot_ids
                    for class_id in block.class_ids:
                        secondary_blocked_slots_by_class[class_id].update(matched_slots)
                continue

            legacy_weeks = _block_active_weeks(block, True)
            if secondary_week_label not in legacy_weeks:
                continue
            matched_slots = set(block.timeslot_ids) & alternating_all_timeslot_ids
            for class_id in block.class_ids:
                secondary_blocked_slots_by_class[class_id].update(matched_slots)

        for subj in data.subjects:
            if subj.id in block_subject_ids:
                continue

            subject_items = sorted(
                subject_items_in_primary.get(subj.id, []),
                key=lambda item: (item.day, item.period, item.start_time or "", item.end_time or ""),
            )
            if not subject_items:
                continue

            if subj.id in mirrored_fellesfag_subject_ids:
                # Keep non-block fellesfag mirrored across A/B in staged generation.
                lock_units = primary_placed.get(subj.id, 0)
            else:
                secondary_target_units = _desired_units_for_secondary_week(
                    subj,
                    primary_placed.get(subj.id, 0),
                    secondary_week_label,
                    odd_split_mode,
                    odd_heavy_week_by_subject,
                )
                lock_units = min(primary_placed.get(subj.id, 0), secondary_target_units)

            locked_units = 0
            for item in subject_items:
                item_units = _item_units(item, timeslot_units_map)
                if locked_units + item_units > lock_units:
                    continue
                if any(
                    item.timeslot_id in secondary_blocked_slots_by_class.get(class_id, set())
                    for class_id in item.class_ids
                ):
                    continue
                seeded_secondary_items.append(
                    ScheduledItem(
                        subject_id=item.subject_id,
                        subject_name=item.subject_name,
                        teacher_id=item.teacher_id,
                        teacher_ids=item.teacher_ids,
                        class_ids=item.class_ids,
                        timeslot_id=item.timeslot_id,
                        day=item.day,
                        period=item.period,
                        start_time=item.start_time,
                        end_time=item.end_time,
                        week_type=secondary_week_label,
                        room_id=item.room_id,
                    )
                )
                locked_units += item_units
                mirrored_secondary_units_by_subject[subj.id] += item_units
                if locked_units >= lock_units:
                    break

        secondary_overrides: Dict[str, int] = dict(
            explicit_b_overrides if secondary_week_label == "B" else explicit_a_overrides
        )
        for subj in data.subjects:
            if subj.id in block_subject_ids:
                continue
            if subj.id in secondary_overrides:
                continue
            if subj.id in mirrored_fellesfag_subject_ids:
                secondary_overrides[subj.id] = mirrored_secondary_units_by_subject.get(subj.id, 0)
                continue
            if subj.id in exact_week_subject_ids:
                secondary_overrides[subj.id] = max(0, int(subj.sessions_per_week or 1))
                continue
            secondary_overrides[subj.id] = _desired_units_for_secondary_week(
                subj,
                primary_placed.get(subj.id, 0),
                secondary_week_label,
                odd_split_mode,
                odd_heavy_week_by_subject,
            )

        response_secondary = _generate_schedule_staged(
            data,
            week_label=secondary_week_label,
            week_unit_overrides=secondary_overrides or None,
            seed_items=seeded_secondary_items,
            cross_week_preferred_slots_by_class=primary_slots_by_class,
            cross_week_preferred_slots_by_subject=primary_slots_by_subject,
            partial_subject_priority=partial_priority,
            subject_priority_rank=subject_rank,
            target_week_units_by_class=nominal_target_units_by_class,
            deadline_monotonic=deadline_monotonic,
            cp_solver_seed=seed_variant,
        )
        if _timed_out():
            generation_timed_out = True
            return ScheduleResponse(
                status="infeasible",
                message=(
                    f"Timed out after {secondary_week_label}-week build "
                    f"({solver_timeout_seconds}s global limit)."
                ),
                schedule=response_primary.schedule + list(response_secondary.schedule or []),
                metadata={"timed_out": 1.0},
            )
        if response_secondary.status != "success":
            failed_subject_id: str | None = None
            failed_required_units: int | None = None
            failed_placed_units: int | None = None

            m_id = re.search(r"\(([^)]+)\)", response_secondary.message or "")
            if m_id:
                failed_subject_id = m_id.group(1)
            m_req = re.search(r"Required\s+(\d+)u", response_secondary.message or "")
            if m_req:
                failed_required_units = int(m_req.group(1))
            m_placed = re.search(r"placed\s+(\d+)u", response_secondary.message or "")
            if m_placed:
                failed_placed_units = int(m_placed.group(1))

            # Retry 1: remove seeded B items for the failing subject so B can place it more freely.
            if failed_subject_id and failed_subject_id in secondary_overrides and failed_subject_id not in mirrored_fellesfag_subject_ids:
                retry_seed_items = [it for it in seeded_secondary_items if it.subject_id != failed_subject_id]
                response_secondary_retry = _generate_schedule_staged(
                    data,
                    week_label=secondary_week_label,
                    week_unit_overrides=secondary_overrides or None,
                    seed_items=retry_seed_items,
                    cross_week_preferred_slots_by_class=primary_slots_by_class,
                    cross_week_preferred_slots_by_subject=primary_slots_by_subject,
                    partial_subject_priority=partial_priority,
                    subject_priority_rank=subject_rank,
                    target_week_units_by_class=nominal_target_units_by_class,
                    deadline_monotonic=deadline_monotonic,
                    cp_solver_seed=seed_variant,
                )
                if response_secondary_retry.status == "success":
                    response_secondary = response_secondary_retry

            # Retry 2: controlled partial fallback for the same subject only.
            # Keep at least currently achievable units (or required-2 when parsing is unavailable).
            if (
                response_secondary.status != "success"
                and failed_subject_id
                and failed_subject_id in secondary_overrides
                and failed_subject_id not in mirrored_fellesfag_subject_ids
            ):
                target_required = int(secondary_overrides.get(failed_subject_id, 0))
                failed_subject = next((s for s in data.subjects if s.id == failed_subject_id), None)
                if failed_subject is not None:
                    nominal = int(failed_subject.sessions_per_week or 1)
                    # For odd-unit subjects, ensure at least nominal-1 per week to maintain A/B balance.
                    # This prevents odd subjects from being completely missing from one week.
                    if nominal % 2 == 1:
                        min_units = max(0, nominal - 1)
                    else:
                        min_units = max(0, target_required - 2)
                else:
                    min_units = max(0, target_required - 2)
                
                if failed_placed_units is not None:
                    min_units = max(min_units, failed_placed_units)
                if failed_required_units is not None and failed_required_units < target_required:
                    min_units = min(min_units, failed_required_units)

                response_secondary_partial = _generate_schedule_staged(
                    data,
                    week_label=secondary_week_label,
                    week_unit_overrides=secondary_overrides or None,
                    seed_items=[it for it in seeded_secondary_items if it.subject_id != failed_subject_id],
                    cross_week_preferred_slots_by_class=primary_slots_by_class,
                    cross_week_preferred_slots_by_subject=primary_slots_by_subject,
                    allow_partial_subject_ids={failed_subject_id},
                    partial_min_units_by_subject={failed_subject_id: min_units},
                    partial_subject_priority=partial_priority,
                    subject_priority_rank=subject_rank,
                    target_week_units_by_class=nominal_target_units_by_class,
                    deadline_monotonic=deadline_monotonic,
                    cp_solver_seed=seed_variant,
                )
                if response_secondary_partial.status == "success":
                    response_secondary = response_secondary_partial

        if response_secondary.status != "success":
            retry_subject_match = re.search(r"\(([^)]+)\)", response_secondary.message or "")
            retry_subject_id = retry_subject_match.group(1) if retry_subject_match else None
            if (
                not exact_week_subject_ids
                and retry_subject_id
                and _subject_has_both_week_reduced_tail_capacity(retry_subject_id)
            ):
                return _run_alternating_attempt(
                    primary_week_label,
                    partial_priority,
                    enforce_odd_min_a,
                    odd_strategy,
                    odd_order_variant,
                    odd_split_mode,
                    {retry_subject_id},
                    seed_variant,
                )

            combined_partial_schedule = response_primary.schedule + response_secondary.schedule
            combined_partial_schedule = _mirror_reduced_tail_for_partial_weeks(
                data,
                combined_partial_schedule,
                timeslot_units_map,
            )
            combined_partial_schedule = _fill_reduced_tail_shortage_for_partial_weeks(
                data,
                combined_partial_schedule,
                timeslot_units_map,
            )
            combined_partial_schedule = _fill_regular_slot_shortage_for_partial_weeks(
                data,
                combined_partial_schedule,
                timeslot_units_map,
            )
            combined_partial_schedule = _rebalance_1tmt_naturfag_samf_partial(
                data,
                combined_partial_schedule,
            )
            combined_partial_schedule = _assign_rooms_to_schedule(
                combined_partial_schedule,
                data,
                {s.id: s for s in data.subjects},
                {cls.id: cls.base_room_id for cls in data.classes if cls.base_room_id},
            )
            metadata = dict(response_secondary.metadata or {})
            if combined_partial_schedule:
                metadata["partial"] = 1.0
                metadata["placed_count"] = float(len(combined_partial_schedule))
            has_week_a = any((item.week_type or "base") == "A" for item in combined_partial_schedule)
            has_week_b = any((item.week_type or "base") == "B" for item in combined_partial_schedule)
            metadata["failed_week_a"] = 0.0 if has_week_a else 1.0
            metadata["failed_week_b"] = 0.0 if has_week_b else 1.0

            if combined_partial_schedule:
                return _success_response_with_hard_rules(ScheduleResponse(
                    status="success",
                    message=(
                        "Schedule generated with current constraints. "
                        f"{secondary_week_label}-week could not place all preferred units."
                    ),
                    schedule=combined_partial_schedule,
                    metadata=metadata,
                ))

            return ScheduleResponse(
                status=response_secondary.status,
                message=f"{secondary_week_label}-week: {response_secondary.message}",
                schedule=combined_partial_schedule,
                metadata=metadata,
            )

        combined_schedule = response_primary.schedule + response_secondary.schedule
        combined_schedule = _post_optimize_ab_day_uniqueness(
            data,
            combined_schedule,
            timeslot_units_map,
        )

        hard_ok, hard_message = _hard_ab_balance_ok(combined_schedule)
        if not hard_ok:
            return ScheduleResponse(
                status="infeasible",
                message=hard_message,
                schedule=[],
            )

        combined_schedule = _assign_rooms_to_schedule(
            combined_schedule,
            data,
            {s.id: s for s in data.subjects},
            {cls.id: cls.base_room_id for cls in data.classes if cls.base_room_id},
        )

        return _success_response_with_hard_rules(ScheduleResponse(
            status="success",
            message="Schedule generated for A and B weeks.",
            schedule=combined_schedule,
        ))

    attempts: List[ScheduleResponse] = []
    failures: List[ScheduleResponse] = []
    total_attempts_planned = 0
    total_attempts_executed = 0
    total_attempts_valid = 0
    total_attempts_rejected = 0
    total_attempts_failed = 0
    tested_seed_variants: Set[int] = set()
    attempt_workers_used = 1

    # Keep alternating search focused on balanced A/B behavior first.
    # Use a compact attempt matrix to avoid long runtimes when seed attempts
    # run sequentially.
    # 3 configs × 2 seeds = 6 attempts max (with early exit on first valid result).
    # Ordered from most-likely-to-succeed to relaxed fallback.
    attempt_configs: List[Tuple[str, str, bool, str, int, str]] = [
        ("A", "first", True, "alternate_heavy", 0, "balanced"),   # primary: A-week first, natural order
        ("B", "first", True, "alternate_heavy", 0, "balanced"),   # primary: B-week first, natural order
        ("A", "first", True, "all_partial", 0, "balanced"),       # relaxed fallback: allow partial odd subjects
    ]

    # Deterministic seed search:
    # - Run a single deterministic seed batch per generate call.
    for seed_batch in range(ALT_DETERMINISTIC_SEED_BATCHES):
        if attempts:
            break
        if _timed_out():
            generation_timed_out = True
            break

        seed_start = seed_batch * ALT_DETERMINISTIC_SEEDS_PER_BATCH
        seed_end = seed_start + ALT_DETERMINISTIC_SEEDS_PER_BATCH
        batch_attempt_configs: List[Tuple[str, str, bool, str, int, str, int]] = []

        for seed_variant in range(seed_start, seed_end):
            for (
                primary_week_label,
                partial_priority,
                enforce_odd_min_a,
                odd_strategy,
                odd_order_variant,
                odd_split_mode,
            ) in attempt_configs:
                varied_variant = odd_order_variant
                if odd_order_variant >= 3:
                    varied_variant = odd_order_variant + (seed_variant * 37)
                batch_attempt_configs.append(
                    (
                        primary_week_label,
                        partial_priority,
                        enforce_odd_min_a,
                        odd_strategy,
                        varied_variant,
                        odd_split_mode,
                        seed_variant,
                    )
                )

        total_attempts_planned += len(batch_attempt_configs)

        # Run seed attempts sequentially with early exit on first valid result.
        # Submitting all futures upfront to an executor prevents early cancellation,
        # so we use a plain loop and break as soon as a valid schedule is found.
        attempt_workers_used = 1
        for (
            primary_week_label,
            partial_priority,
            enforce_odd_min_a,
            odd_strategy,
            odd_order_variant,
            odd_split_mode,
            seed_variant,
        ) in batch_attempt_configs:
            if _timed_out():
                generation_timed_out = True
                break
            config = (primary_week_label, partial_priority, enforce_odd_min_a, odd_strategy, odd_order_variant, odd_split_mode, seed_variant)
            attempt = _run_alternating_attempt(
                primary_week_label,
                partial_priority,
                enforce_odd_min_a,
                odd_strategy,
                odd_order_variant,
                odd_split_mode,
                None,
                seed_variant,
            )
            total_attempts_executed += 1
            tested_seed_variants.add(seed_variant)
            if attempt.status == "success":
                validated_attempt = _success_response_with_hard_rules(attempt)
                a_units = sum(_item_units(item, timeslot_units_map) for item in attempt.schedule if (item.week_type or "base") == "A")
                b_units = sum(_item_units(item, timeslot_units_map) for item in attempt.schedule if (item.week_type or "base") == "B")
                if validated_attempt.status == "success":
                    _solver_log(
                        "[ALT-SUCCESS] config="
                        f"{config} quality={_schedule_quality(validated_attempt.schedule)} "
                        f"a_units={a_units} b_units={b_units} items={len(validated_attempt.schedule)}"
                    )
                    attempts.append(validated_attempt)
                    total_attempts_valid += 1
                    break  # Stop on first valid result — no need to run remaining attempts
                else:
                    _solver_log(
                        "[ALT-REJECTED] config="
                        f"{config} status={validated_attempt.status} message={validated_attempt.message}"
                    )
                    failures.append(validated_attempt)
                    total_attempts_rejected += 1
            else:
                _solver_log(
                    "[ALT-FAIL] config="
                    f"{config} status={attempt.status} message={attempt.message}"
                )
                failures.append(attempt)
                total_attempts_failed += 1

        if attempts:
            break
        if generation_timed_out:
            break

        # Single-batch mode: no automatic retry pass.

    def _response_total_shortage_units(response: ScheduleResponse) -> int:
        items = response.schedule or []
        units_by_subject: Dict[str, int] = defaultdict(int)
        for item in items:
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            units_by_subject[item.subject_id] += _item_units(item, timeslot_units_map)

        shortage = 0
        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue
            expected_units = max(0, 2 * int(subject.sessions_per_week or 1))
            placed_units = units_by_subject.get(subject.id, 0)
            if placed_units < expected_units:
                shortage += expected_units - placed_units
        return shortage

    def _attach_alternating_run_stats(response: ScheduleResponse, selection_code: float) -> ScheduleResponse:
        metadata = dict(response.metadata or {})
        items = response.schedule or []

        required_units_non_block = 0
        placed_units_non_block = 0
        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue
            required_units_non_block += max(0, 2 * int(subject.sessions_per_week or 1))

        for item in items:
            if item.subject_id in block_subject_ids:
                continue
            week = item.week_type or "base"
            if week not in {"A", "B"}:
                continue
            placed_units_non_block += _item_units(item, timeslot_units_map)

        metadata["attempt_total_planned"] = float(total_attempts_planned)
        metadata["attempt_total_executed"] = float(total_attempts_executed)
        metadata["attempt_success_valid"] = float(total_attempts_valid)
        metadata["attempt_success_rejected"] = float(total_attempts_rejected)
        metadata["attempt_failed"] = float(total_attempts_failed)
        metadata["attempt_seed_variants_tested"] = float(len(tested_seed_variants))
        metadata["attempt_workers"] = float(attempt_workers_used)
        metadata["placed_items"] = float(len(items))
        metadata["placed_units_non_block"] = float(placed_units_non_block)
        metadata["required_units_non_block"] = float(required_units_non_block)
        metadata["selected_shortage_units"] = float(_response_total_shortage_units(response))
        metadata["selection_code"] = float(selection_code)
        metadata["timed_out"] = 1.0 if generation_timed_out else 0.0
        metadata["solver_timeout_seconds"] = float(solver_timeout_seconds)
        metadata["solver_engine_cp_sat_requested"] = 1.0 if solver_engine == "cp_sat_experimental" else 0.0
        metadata["solver_engine_effective_staged"] = 1.0

        return ScheduleResponse(
            status=response.status,
            message=response.message,
            schedule=list(response.schedule or []),
            metadata=metadata,
            diagnostics=dict(response.diagnostics or {}),
            cautions=list(response.cautions or []),
        )
        """Keep block-step semantics in partial outputs.

        When alternating fallback selects a partial schedule, it may come from an
        attempt where one week is underrepresented even though block-step can
        produce valid block placements there. Rebuild block items per week from
        staged generation and merge them back in, evicting conflicting non-block
        items in the same week/slot.
        """
        merged_items = list(schedule_items)

        # Collect canonical block placements from week-isolated staged runs.
        canonical_block_items_by_week: Dict[str, List[ScheduledItem]] = {"A": [], "B": []}
        for week_key in ("A", "B"):
            week_attempt = _generate_schedule_staged(
                data,
                week_label=week_key,
                deadline_monotonic=deadline_monotonic,
            )
            canonical_block_items_by_week[week_key] = [
                item
                for item in (week_attempt.schedule or [])
                if item.subject_id in block_subject_ids
                and (item.week_type or "base") == week_key
            ]

        for week_key in ("A", "B"):
            canonical_block_items = canonical_block_items_by_week.get(week_key, [])
            if not canonical_block_items:
                continue

            # Remove all existing block items for that week; they will be replaced
            # by canonical week-staged block placements.
            merged_items = [
                item
                for item in merged_items
                if not (
                    item.subject_id in block_subject_ids
                    and (item.week_type or "base") == week_key
                )
            ]

            # Evict conflicting non-block items occupying the same week/slot for
            # any block class or teacher.
            for block_item in canonical_block_items:
                block_teacher_ids = set(_item_teacher_ids_for_rules(block_item))
                block_class_ids = set(block_item.class_ids or [])
                block_slot = block_item.timeslot_id

                filtered_items: List[ScheduledItem] = []
                for item in merged_items:
                    item_week = item.week_type or "base"
                    if item_week != week_key or item.timeslot_id != block_slot:
                        filtered_items.append(item)
                        continue
                    if item.subject_id in block_subject_ids:
                        # Other block items for this week are already removed above.
                        filtered_items.append(item)
                        continue

                    item_teacher_ids = set(_item_teacher_ids_for_rules(item))
                    item_class_ids = set(item.class_ids or [])
                    class_conflict = bool(block_class_ids and item_class_ids and (block_class_ids & item_class_ids))
                    teacher_conflict = bool(block_teacher_ids and item_teacher_ids and (block_teacher_ids & item_teacher_ids))

                    if class_conflict or teacher_conflict:
                        continue
                    filtered_items.append(item)

                merged_items = filtered_items

            merged_items.extend(canonical_block_items)

        return merged_items

    if attempts:
        attempts.sort(key=lambda response: (_response_total_shortage_units(response), _schedule_quality(response.schedule)))
        return _attach_alternating_run_stats(attempts[0], 1.0)

    if failures:
        def _week_item_counts(response: ScheduleResponse) -> Tuple[int, int]:
            items = response.schedule or []
            a_count = sum(1 for item in items if (item.week_type or "base") == "A")
            b_count = sum(1 for item in items if (item.week_type or "base") == "B")
            return a_count, b_count

        def _failure_rank(response: ScheduleResponse) -> Tuple[int, int, int, int]:
            items = response.schedule or []
            a_count = sum(1 for item in items if (item.week_type or "base") == "A")
            b_count = sum(1 for item in items if (item.week_type or "base") == "B")
            both_weeks_present = 1 if (a_count > 0 and b_count > 0) else 0
            week_balance = -abs(a_count - b_count)
            shortage_units = _response_total_shortage_units(response)
            subject_day_violations, teacher_day_violations = _hard_post_rule_violation_counts(items)
            hard_violation_total = subject_day_violations + teacher_day_violations
            quality = _schedule_quality(items) if items else 10**9
            return (
                both_weeks_present,
                -shortage_units,
                -hard_violation_total,
                -teacher_day_violations,
                -subject_day_violations,
                -quality,
                len(items),
                week_balance,
                b_count,
            )

        failures_with_both_weeks = [
            response
            for response in failures
            if any((item.week_type or "base") == "A" for item in (response.schedule or []))
            and any((item.week_type or "base") == "B" for item in (response.schedule or []))
        ]

        if failures_with_both_weeks:
            best_failure = max(failures_with_both_weeks, key=_failure_rank)
            best_failure_schedule = _mirror_reduced_tail_for_partial_weeks(
                data,
                list(best_failure.schedule or []),
                timeslot_units_map,
            )
            best_failure_schedule = _fill_reduced_tail_shortage_for_partial_weeks(
                data,
                best_failure_schedule,
                timeslot_units_map,
            )
            best_failure_schedule = _fill_regular_slot_shortage_for_partial_weeks(
                data,
                best_failure_schedule,
                timeslot_units_map,
            )
            best_failure_schedule = _rebalance_1tmt_naturfag_samf_partial(
                data,
                best_failure_schedule,
            )
            best_failure_schedule = _reinject_block_step_items_for_partial(best_failure_schedule)
            merged_metadata = dict(best_failure.metadata or {})
            merged_metadata["partial"] = 1.0
            merged_metadata["placed_count"] = float(len(best_failure_schedule))
            partial_response = _success_response_with_hard_rules(ScheduleResponse(
                status="success",
                message=best_failure.message,
                schedule=best_failure_schedule,
                metadata=merged_metadata,
            ))
            return _attach_alternating_run_stats(partial_response, 2.0)

        failures_with_any_schedule = [response for response in failures if response.schedule]
        if failures_with_any_schedule:
            best_partial = max(failures_with_any_schedule, key=_failure_rank)
            best_partial_schedule = _mirror_reduced_tail_for_partial_weeks(
                data,
                list(best_partial.schedule or []),
                timeslot_units_map,
            )
            best_partial_schedule = _fill_reduced_tail_shortage_for_partial_weeks(
                data,
                best_partial_schedule,
                timeslot_units_map,
            )
            best_partial_schedule = _fill_regular_slot_shortage_for_partial_weeks(
                data,
                best_partial_schedule,
                timeslot_units_map,
            )
            best_partial_schedule = _rebalance_1tmt_naturfag_samf_partial(
                data,
                best_partial_schedule,
            )
            best_partial_schedule = _reinject_block_step_items_for_partial(best_partial_schedule)
            merged_metadata = dict(best_partial.metadata or {})
            merged_metadata["partial"] = 1.0
            merged_metadata["placed_count"] = float(len(best_partial_schedule))
            has_week_a = any((item.week_type or "base") == "A" for item in best_partial_schedule)
            has_week_b = any((item.week_type or "base") == "B" for item in best_partial_schedule)
            merged_metadata["failed_week_a"] = 0.0 if has_week_a else 1.0
            merged_metadata["failed_week_b"] = 0.0 if has_week_b else 1.0
            partial_response = _success_response_with_hard_rules(ScheduleResponse(
                status="success",
                message=(
                    "Schedule generated with current constraints. "
                    "Alternating-week mode could not fully place both weeks."
                ),
                schedule=best_partial_schedule,
                metadata=merged_metadata,
            ))
            return _attach_alternating_run_stats(partial_response, 3.0)

        best_failure = max(failures, key=_failure_rank)
        metadata = dict(best_failure.metadata or {})
        metadata["failed_week_a"] = 1.0
        metadata["failed_week_b"] = 1.0
        best_message = best_failure.message
        if generation_timed_out:
            best_message = best_message + f" Global solver timeout reached ({solver_timeout_seconds}s)."
        return _attach_alternating_run_stats(ScheduleResponse(
            status="infeasible",
            message=(
                best_message
                + " Alternating-week mode could not place both A and B weeks with current constraints."
            ),
            schedule=[],
            metadata=metadata,
        ), 4.0)

    if generation_timed_out:
        return _attach_alternating_run_stats(ScheduleResponse(
            status="infeasible",
            message=f"No valid alternating-week schedule found before timeout ({solver_timeout_seconds}s).",
            schedule=[],
            metadata={
                "timed_out": 1.0,
                "solver_timeout_seconds": float(solver_timeout_seconds),
            },
        ), 5.0)

    return _attach_alternating_run_stats(ScheduleResponse(
        status="infeasible",
        message="No valid alternating-week schedule could be generated.",
        schedule=[],
    ), 5.0)

    def _duplicate_ids(values: List[str]) -> List[str]:
        seen: Set[str] = set()
        duplicates: Set[str] = set()
        for value in values:
            if value in seen:
                duplicates.add(value)
            else:
                seen.add(value)
        return sorted(duplicates)

    duplicate_subject_ids = _duplicate_ids([s.id for s in data.subjects])
    duplicate_teacher_ids = _duplicate_ids([t.id for t in data.teachers])
    duplicate_class_ids = _duplicate_ids([c.id for c in data.classes])
    duplicate_timeslot_ids = _duplicate_ids([t.id for t in data.timeslots])
    duplicate_block_ids = _duplicate_ids([b.id for b in data.blocks])

    duplicate_messages: List[str] = []
    if duplicate_subject_ids:
        duplicate_messages.append("subject ids: " + ", ".join(duplicate_subject_ids[:10]))
    if duplicate_teacher_ids:
        duplicate_messages.append("teacher ids: " + ", ".join(duplicate_teacher_ids[:10]))
    if duplicate_class_ids:
        duplicate_messages.append("class ids: " + ", ".join(duplicate_class_ids[:10]))
    if duplicate_timeslot_ids:
        duplicate_messages.append("timeslot ids: " + ", ".join(duplicate_timeslot_ids[:10]))
    if duplicate_block_ids:
        duplicate_messages.append("block ids: " + ", ".join(duplicate_block_ids[:10]))

    if duplicate_messages:
        message = "Duplicate IDs detected in input data: " + " | ".join(duplicate_messages)
        _solver_log("[INFEASIBLE] " + message)
        return ScheduleResponse(
            status="infeasible",
            message=message,
            schedule=[],
        )

    active_timeslots = list(data.timeslots)
    timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in active_timeslots}
    timeslot_bounds_by_id: Dict[str, Tuple[int, int]] = {
        t.id: _timeslot_bounds_minutes(t) for t in active_timeslots
    }
    timeslot_units_by_id: Dict[str, int] = {
        t.id: _timeslot_45m_units(t) for t in active_timeslots
    }
    all_timeslot_ids = set(timeslots_by_id.keys())
    day_slot_ids: Dict[str, List[str]] = defaultdict(list)
    for timeslot in active_timeslots:
        day_slot_ids[timeslot.day].append(timeslot.id)
    for day in day_slot_ids:
        day_slot_ids[day].sort(key=lambda ts_id: timeslots_by_id[ts_id].period)
    teachers_by_id = {t.id: t for t in data.teachers}

    # Build class_id -> base_room_id mapping
    class_to_base_room: Dict[str, str] = {}
    for cls in data.classes:
        if cls.base_room_id:
            class_to_base_room[cls.id] = cls.base_room_id

    # Build subject_id -> room_id mapping (use first class's base room if available)
    subject_to_room: Dict[str, str] = {}
    for subject in data.subjects:
        if subject.subject_type != "fellesfag":
            continue
        if subject.class_ids:
            for class_id in subject.class_ids:
                if class_id in class_to_base_room:
                    subject_to_room[subject.id] = class_to_base_room[class_id]
                    break

    teacher_meeting_unavailable: Dict[str, Set[str]] = defaultdict(set)
    teacher_meeting_preferred: Dict[str, Set[str]] = defaultdict(set)
    for meeting in data.meetings:
        if meeting.timeslot_id not in all_timeslot_ids:
            continue
        for assignment in meeting.teacher_assignments:
            if assignment.teacher_id not in teachers_by_id:
                continue
            if assignment.mode == "unavailable":
                teacher_meeting_unavailable[assignment.teacher_id].add(meeting.timeslot_id)
            elif assignment.mode == "preferred":
                teacher_meeting_preferred[assignment.teacher_id].add(meeting.timeslot_id)

    block_to_timeslots: Dict[str, Set[str]] = {}
    for b in data.blocks:
        slot_set: Set[str] = set()
        has_occurrences = bool(b.occurrences)
        # New format: occurrences with day/time
        for occ in b.occurrences:
            slot_set |= _timeslots_overlapping_occurrence(occ, data.timeslots)
        # Legacy format: explicit timeslot_ids
        if not has_occurrences:
            for ts_id in b.timeslot_ids:
                if ts_id in all_timeslot_ids:
                    slot_set.add(ts_id)
        block_to_timeslots[b.id] = slot_set

    blocks_by_id: Dict[str, Block] = {b.id: b for b in data.blocks}

    linked_block_ids: Dict[str, Set[str]] = defaultdict(set)
    for block in data.blocks:
        # New format: subject_entries
        for se in block.subject_entries:
            linked_block_ids[se.subject_id].add(block.id)
        # Legacy format: subject_ids
        for subject_id in block.subject_ids:
            linked_block_ids[subject_id].add(block.id)

    # Augment block subjects with block bindings while preserving each subject's own class_ids.
    # Don't override sessions_per_week - let the solver use the subject's pre-defined value
    # and choose from the available block timeslots.
    block_subject_ids: Set[str] = set(linked_block_ids.keys())
    augmented_subjects: List[Subject] = []
    for subject in data.subjects:
        if subject.id not in block_subject_ids:
            augmented_subjects.append(subject)
            continue
        merged_block_ids: List[str] = list(subject.allowed_block_ids or [])
        teacher_override: str = subject.teacher_id
        for block in data.blocks:
            for se in block.subject_entries:
                if se.subject_id != subject.id:
                    continue
                if block.id not in merged_block_ids:
                    merged_block_ids.append(block.id)
                if se.teacher_id and not teacher_override:
                    teacher_override = se.teacher_id
        augmented_subjects.append(Subject(
            id=subject.id,
            name=subject.name,
            teacher_id=teacher_override,
            teacher_ids=list(subject.teacher_ids or []),
            class_ids=list(subject.class_ids),
            subject_type=subject.subject_type,
            sessions_per_week=subject.sessions_per_week,
            force_place=subject.force_place,
            force_timeslot_id=subject.force_timeslot_id,
            allowed_timeslots=subject.allowed_timeslots,
            allowed_block_ids=merged_block_ids if merged_block_ids else None,
            preferred_room_ids=list(subject.preferred_room_ids or []),
            room_requirement_mode=(subject.room_requirement_mode or "always"),
        ))
    data = ScheduleRequest(
        subjects=augmented_subjects,
        teachers=data.teachers,
        classes=data.classes,
        timeslots=data.timeslots,
        blocks=data.blocks,
        meetings=data.meetings,
        rooms=data.rooms,
        alternating_weeks_enabled=data.alternating_weeks_enabled,
        alternate_non_block_subjects=data.alternate_non_block_subjects,
    )

    # Ignore template-only subjects in the solver.
    # A subject is schedulable only if it belongs to at least one class
    # or is explicitly linked to one or more blocks.
    schedulable_subjects = [
        s for s in data.subjects
        if s.class_ids or (s.allowed_block_ids and len(s.allowed_block_ids) > 0) or s.id in block_subject_ids
    ]
    data = ScheduleRequest(
        subjects=schedulable_subjects,
        teachers=data.teachers,
        classes=data.classes,
        timeslots=data.timeslots,
        blocks=data.blocks,
        meetings=data.meetings,
        rooms=data.rooms,
        alternating_weeks_enabled=data.alternating_weeks_enabled,
        alternate_non_block_subjects=data.alternate_non_block_subjects,
    )

    week_labels = ["A", "B"] if data.alternating_weeks_enabled else ["base"]

    # Decision variable x[(subject_id, timeslot_id, week_label)] == 1 when subject is placed there.
    x: Dict[Tuple[str, str, str], cp_model.IntVar] = {}

    subject_allowed: Dict[str, List[str]] = {}
    subject_allowed_weeks: Dict[str, List[str]] = {}
    subject_sessions_required: Dict[str, int] = {}
    subject_total_units_across_weeks: Dict[str, int] = {}
    for subject in data.subjects:
        requested_units = max(1, int(subject.sessions_per_week or 1))
        block_min_units = _minimum_required_units_from_blocks(
            subject,
            all_timeslot_ids,
            data.timeslots,
            data.alternating_weeks_enabled,
            blocks_by_id,
            linked_block_ids,
        )
        # For block-linked subjects, never use sessions_per_week as a target.
        # They are governed by explicit block slot/week constraints.
        if subject.id in block_subject_ids:
            required_units = max(0, block_min_units)
        else:
            required_units = max(requested_units, block_min_units)
        subject_sessions_required[subject.id] = required_units

        allowed = _compute_allowed_timeslots(subject, all_timeslot_ids, block_to_timeslots, timeslots_by_id)
        if getattr(subject, "force_place", False):
            for forced_ts_id in _get_forced_ts_ids(subject):
                if forced_ts_id not in all_timeslot_ids:
                    return ScheduleResponse(
                        status="infeasible",
                        message=(
                            f"Forced slot '{forced_ts_id}' for subject '{subject.name}' ({subject.id}) "
                            "does not exist in active timeslots."
                        ),
                        schedule=[],
                    )
                # Force placement must not be filtered out by allowed_timeslots.
                allowed.add(forced_ts_id)

        teacher = teachers_by_id.get(subject.teacher_id)
        if teacher:
            allowed -= set(teacher.unavailable_timeslots)
            allowed -= teacher_meeting_unavailable.get(subject.teacher_id, set())

        allowed_list = sorted(allowed)
        subject_allowed[subject.id] = allowed_list

        allowed_weeks = sorted(
            _compute_allowed_weeks(
                subject,
                data.alternating_weeks_enabled,
                blocks_by_id,
                linked_block_ids,
            )
        )
        subject_allowed_weeks[subject.id] = allowed_weeks

        allowed_weeks_set = set(allowed_weeks)
        if data.alternating_weeks_enabled and allowed_weeks_set == {"A", "B"}:
            # In alternating mode with both weeks available:
            # - even n: n units in A and n in B (2n total)
            # - odd n: n units in heavy week, n-1 in light week (2n-1 total)
            if required_units % 2 == 0:
                subject_total_units_across_weeks[subject.id] = required_units * 2
            else:
                subject_total_units_across_weeks[subject.id] = required_units * 2 - 1
        else:
            subject_total_units_across_weeks[subject.id] = required_units

        if not allowed_list:
            return ScheduleResponse(
                status="infeasible",
                message=f"No valid timeslots for subject '{subject.name}' ({subject.id}).",
                schedule=[],
            )

        if not allowed_weeks:
            return ScheduleResponse(
                status="infeasible",
                message=f"No valid A/B week assignment for subject '{subject.name}' ({subject.id}).",
                schedule=[],
            )

        for timeslot_id in allowed_list:
            for week_label in week_labels:
                if week_label not in allowed_weeks:
                    continue
                x[(subject.id, timeslot_id, week_label)] = model.NewBoolVar(
                    f"subject_{subject.id}_timeslot_{timeslot_id}_week_{week_label}"
                )

    # Search guidance: prioritize block subjects first, then decisions in meeting slots.
    meeting_timeslot_ids = {
        meeting.timeslot_id for meeting in data.meetings if meeting.timeslot_id in all_timeslot_ids
    }
    block_priority_vars: List[cp_model.IntVar] = []
    meeting_priority_vars: List[cp_model.IntVar] = []
    remaining_priority_vars: List[cp_model.IntVar] = []
    for (subject_id, timeslot_id, _week_label), decision_var in x.items():
        if subject_id in block_subject_ids:
            block_priority_vars.append(decision_var)
        elif timeslot_id in meeting_timeslot_ids:
            meeting_priority_vars.append(decision_var)
        else:
            remaining_priority_vars.append(decision_var)

    if block_priority_vars:
        model.AddDecisionStrategy(
            block_priority_vars,
            cp_model.CHOOSE_FIRST,
            cp_model.SELECT_MAX_VALUE,
        )
    if meeting_priority_vars:
        model.AddDecisionStrategy(
            meeting_priority_vars,
            cp_model.CHOOSE_FIRST,
            cp_model.SELECT_MIN_VALUE,
        )
    if remaining_priority_vars:
        model.AddDecisionStrategy(
            remaining_priority_vars,
            cp_model.CHOOSE_FIRST,
            cp_model.SELECT_MAX_VALUE,
        )

    # Allow block subjects to run in parallel for classes inside their block windows.
    # key = (class_id, subject_id, timeslot_id, week_label)
    block_parallel_allowed_keys: Set[Tuple[str, str, str, str]] = set()
    # key = (subject_id, timeslot_id, week_label)
    block_subject_slot_week_keys: Set[Tuple[str, str, str]] = set()
    forced_zero_keys: Set[Tuple[str, str, str]] = set()
    forced_one_reasons: Dict[Tuple[str, str, str], str] = {}
    forced_zero_reasons: Dict[Tuple[str, str, str], str] = {}
    force_conflicts: List[str] = []
    subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}

    def _subject_is_relevant_to_block(subject_id: str, block: Block) -> bool:
        subject = subjects_by_id.get(subject_id)
        if not subject:
            return False
        # Classless subjects are treated as globally relevant (shared offerings).
        if not subject.class_ids:
            return True
        block_classes = set(block.class_ids or [])
        if not block_classes:
            return True
        return any(class_id in block_classes for class_id in subject.class_ids)

    def _force_key(key: Tuple[str, str, str], value: int, reason: str) -> None:
        if key not in x:
            return
        if value == 1:
            conflict_reason = forced_zero_reasons.get(key)
            if conflict_reason:
                force_conflicts.append(
                    f"{key} forced to 1 by {reason} but already forced to 0 by {conflict_reason}"
                )
                return
            existing_reason = forced_one_reasons.get(key)
            if existing_reason:
                return
            model.Add(x[key] == 1)
            forced_one_reasons[key] = reason
            return

        conflict_reason = forced_one_reasons.get(key)
        if conflict_reason:
            force_conflicts.append(
                f"{key} forced to 0 by {reason} but already forced to 1 by {conflict_reason}"
            )
            return
        existing_reason = forced_zero_reasons.get(key)
        if existing_reason:
            return
        model.Add(x[key] == 0)
        forced_zero_keys.add(key)
        forced_zero_reasons[key] = reason

    for block in data.blocks:
        block_timeslot_ids = block_to_timeslots.get(block.id, set())
        if not block_timeslot_ids:
            continue
        has_occurrences = bool(block.occurrences)

        occ_week_by_slot: Dict[str, Set[str]] = defaultdict(set)
        for occ in block.occurrences:
            matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots)
            wt = (occ.week_type or "both").upper()
            if wt == "A":
                weeks_for_occ = {"A"} if data.alternating_weeks_enabled else {"base"}
            elif wt == "B":
                weeks_for_occ = {"B"} if data.alternating_weeks_enabled else {"base"}
            else:
                weeks_for_occ = {"A", "B"} if data.alternating_weeks_enabled else {"base"}
            for ts_id in matched_slots:
                occ_week_by_slot[ts_id] |= weeks_for_occ

        if not has_occurrences:
            legacy_active_weeks = _block_active_weeks(block, data.alternating_weeks_enabled)
            for ts_id in block.timeslot_ids:
                occ_week_by_slot[ts_id] |= legacy_active_weeks

        block_subject_set = {
            subject_id
            for subject_id in ({se.subject_id for se in block.subject_entries} | set(block.subject_ids))
            if _subject_is_relevant_to_block(subject_id, block)
        }
        for subject_id in block_subject_set:
            for timeslot_id, blocked_weeks in occ_week_by_slot.items():
                if timeslot_id not in all_timeslot_ids:
                    continue
                for week_label in blocked_weeks:
                    block_subject_slot_week_keys.add((subject_id, timeslot_id, week_label))
        for class_id in block.class_ids:
            for subject in data.subjects:
                if subject.id not in block_subject_set:
                    continue
                subject_applies_to_class = (not subject.class_ids) or (class_id in subject.class_ids)
                if not subject_applies_to_class:
                    continue
                for timeslot_id, blocked_weeks in occ_week_by_slot.items():
                    if timeslot_id not in all_timeslot_ids:
                        continue
                    for week_label in blocked_weeks:
                        block_parallel_allowed_keys.add((class_id, subject.id, timeslot_id, week_label))

    # Constraint 1: session load per subject.

    # When alternating weeks are enabled and both weeks are available:
    # - even load n (45-min units): same load in A and B weeks (fully mirrored)
    # - odd load n: one heavy week n and one light week n-1,
    #   where light-week slots must be a subset of heavy-week slots.
    for subject in data.subjects:
        # Block-linked subjects are fully governed by block constraints
        # (forced slot/week membership), so skip generic load equations
        # that can conflict with asymmetric A/B block patterns.
        if subject.id in block_subject_ids:
            continue

        required_units = subject_sessions_required[subject.id]
        allowed_weeks_set = set(subject_allowed_weeks[subject.id])
        allowed_slot_ids = subject_allowed[subject.id]

        if data.alternating_weeks_enabled and allowed_weeks_set == {"A", "B"}:
            vars_a = [
                x[(subject.id, t_id, "A")]
                for t_id in allowed_slot_ids
                if (subject.id, t_id, "A") in x
            ]
            vars_b = [
                x[(subject.id, t_id, "B")]
                for t_id in allowed_slot_ids
                if (subject.id, t_id, "B") in x
            ]

            max_units_a = sum(timeslot_units_by_id.get(t_id, 1) for t_id in allowed_slot_ids)
            max_units_b = sum(timeslot_units_by_id.get(t_id, 1) for t_id in allowed_slot_ids)

            if max_units_a < required_units or max_units_b < required_units:
                return ScheduleResponse(
                    status="infeasible",
                    message=(
                        f"Not enough valid load capacity for subject '{subject.name}' ({subject.id}) "
                        f"to place {required_units}x45 in alternating weeks."
                    ),
                    schedule=[],
                )

            units_sum_a = sum(
                timeslot_units_by_id.get(t_id, 1) * x[(subject.id, t_id, "A")]
                for t_id in allowed_slot_ids
                if (subject.id, t_id, "A") in x
            )
            units_sum_b = sum(
                timeslot_units_by_id.get(t_id, 1) * x[(subject.id, t_id, "B")]
                for t_id in allowed_slot_ids
                if (subject.id, t_id, "B") in x
            )

            # alternating_week_split parsing and handling DISABLED - feature removed

            unit_gcd = 0
            for t_id in allowed_slot_ids:
                if (subject.id, t_id, "A") in x or (subject.id, t_id, "B") in x:
                    u = max(1, timeslot_units_by_id.get(t_id, 1))
                    unit_gcd = u if unit_gcd == 0 else gcd(unit_gcd, u)
            unit_gcd = max(1, unit_gcd)

            # Fellesfag should not alternate unnecessarily across A/B weeks.
            # Mirror slot decisions and keep equal weekly load unless a block
            # explicitly restricts the subject to one week (handled above).
            if subject.subject_type == "fellesfag" and (required_units % 2 == 0):
                for t_id in allowed_slot_ids:
                    key_a = (subject.id, t_id, "A")
                    key_b = (subject.id, t_id, "B")
                    if key_a in x and key_b in x:
                        model.Add(x[key_a] == x[key_b])

                if required_units % unit_gcd == 0:
                    target_week_units = required_units
                else:
                    lower_target = (required_units // unit_gcd) * unit_gcd
                    upper_target = ((required_units + unit_gcd - 1) // unit_gcd) * unit_gcd

                    feasible_week_targets: List[int] = []
                    for candidate in (lower_target, upper_target):
                        if candidate not in feasible_week_targets and candidate <= max_units_a and candidate <= max_units_b:
                            feasible_week_targets.append(candidate)

                    if not feasible_week_targets:
                        return ScheduleResponse(
                            status="infeasible",
                            message=(
                                f"No representable mirrored weekly load for fellesfag '{subject.name}' ({subject.id}). "
                                f"Required {required_units}x45 but slot granularity is {unit_gcd}x45."
                            ),
                            schedule=[],
                        )

                    target_week_units = min(feasible_week_targets, key=lambda v: abs(v - required_units))

                model.Add(units_sum_a == target_week_units)
                model.Add(units_sum_b == target_week_units)
                continue

            if not data.alternate_non_block_subjects:
                # When non-block alternation is off, keep weekly load equal for even subjects,
                # but for odd subjects allow a light/heavy split across A/B so week-specific
                # lockouts do not create false infeasibility.
                if required_units % 2 == 0 and required_units % unit_gcd == 0:
                    model.Add(units_sum_a >= max(0, required_units - 1))
                    model.Add(units_sum_a <= required_units + 1)
                    model.Add(units_sum_b >= max(0, required_units - 1))
                    model.Add(units_sum_b <= required_units + 1)
                    model.Add(units_sum_a + units_sum_b == required_units * 2)
                else:
                    lower_week = max(0, required_units - 1)
                    if required_units % 2 == 1 and unit_gcd == 1:
                        upper_week = required_units
                    else:
                        # With coarse slot units (e.g. 2-unit slots), odd totals may require
                        # one week to go slightly above n to hit a representable two-week sum.
                        upper_week = required_units + 1
                    model.Add(units_sum_a >= lower_week)
                    model.Add(units_sum_a <= upper_week)
                    model.Add(units_sum_b >= lower_week)
                    model.Add(units_sum_b <= upper_week)

                    preferred_total = required_units * 2 - (1 if required_units % 2 == 1 else 0)
                    lower_total = (preferred_total // unit_gcd) * unit_gcd
                    upper_total = ((preferred_total + unit_gcd - 1) // unit_gcd) * unit_gcd
                    target_total = upper_total if (upper_total - preferred_total) <= (preferred_total - lower_total) else lower_total
                    model.Add(units_sum_a + units_sum_b == target_total)
            elif required_units % 2 == 0:
                if max_units_a < required_units or max_units_b < required_units:
                    return ScheduleResponse(
                        status="infeasible",
                        message=(
                            f"Not enough valid load capacity for subject '{subject.name}' ({subject.id}) "
                            f"to place {required_units}x45 in alternating weeks."
                        ),
                        schedule=[],
                    )
                # Even load: keep balanced across weeks but do not require exact n/n,
                # since strict equality can create false infeasibility under tight
                # block/week interactions.
                model.Add(units_sum_a >= max(0, required_units - 1))
                model.Add(units_sum_a <= required_units + 1)
                model.Add(units_sum_b >= max(0, required_units - 1))
                model.Add(units_sum_b <= required_units + 1)
                model.Add(units_sum_a + units_sum_b == required_units * 2)
            else:
                light_week_units = max(0, required_units - 1)
                # Odd load: prefer 2n-1 total units with each week in [n-1, n].
                if max(max_units_a, max_units_b) < required_units or min(max_units_a, max_units_b) < light_week_units:
                    return ScheduleResponse(
                        status="infeasible",
                        message=(
                            f"Not enough valid load capacity for subject '{subject.name}' ({subject.id}) "
                            f"to place {required_units}x45 in alternating weeks."
                        ),
                        schedule=[],
                    )

                # If slot units are coarse (e.g. only 2-unit slots), exact 2n-1 can be impossible.
                # In that case, target the nearest feasible total and allow one-week +/-1 around n.
                preferred_total = required_units * 2 - 1
                if preferred_total % unit_gcd == 0:
                    target_total = preferred_total
                    model.Add(units_sum_a >= light_week_units)
                    model.Add(units_sum_a <= required_units)
                    model.Add(units_sum_b >= light_week_units)
                    model.Add(units_sum_b <= required_units)
                else:
                    # Example: n=5 with 2-unit slots => target 10 with bounds [4,6].
                    lower_total = (preferred_total // unit_gcd) * unit_gcd
                    upper_total = ((preferred_total + unit_gcd - 1) // unit_gcd) * unit_gcd
                    target_total = upper_total if (upper_total - preferred_total) <= (preferred_total - lower_total) else lower_total
                    model.Add(units_sum_a >= max(0, required_units - 1))
                    model.Add(units_sum_a <= required_units + 1)
                    model.Add(units_sum_b >= max(0, required_units - 1))
                    model.Add(units_sum_b <= required_units + 1)

                model.Add(units_sum_a + units_sum_b == target_total)
        else:
            vars_for_subject = [
                x[(subject.id, t_id, week_label)]
                for t_id in allowed_slot_ids
                for week_label in subject_allowed_weeks[subject.id]
                if (subject.id, t_id, week_label) in x
            ]
            unit_gcd = 0
            for t_id in allowed_slot_ids:
                for week_label in subject_allowed_weeks[subject.id]:
                    if (subject.id, t_id, week_label) in x:
                        u = max(1, timeslot_units_by_id.get(t_id, 1))
                        unit_gcd = u if unit_gcd == 0 else gcd(unit_gcd, u)
            unit_gcd = max(1, unit_gcd)

            max_units = sum(
                timeslot_units_by_id.get(t_id, 1)
                for t_id in allowed_slot_ids
                for week_label in subject_allowed_weeks[subject.id]
                if (subject.id, t_id, week_label) in x
            )
            if max_units < required_units:
                return ScheduleResponse(
                    status="infeasible",
                    message=(
                        f"Not enough valid load capacity for subject '{subject.name}' ({subject.id}) "
                        f"to place {required_units}x45."
                    ),
                    schedule=[],
                )
            units_expr = sum(
                timeslot_units_by_id.get(t_id, 1) * x[(subject.id, t_id, week_label)]
                for t_id in allowed_slot_ids
                for week_label in subject_allowed_weeks[subject.id]
                if (subject.id, t_id, week_label) in x
            )
            if required_units % unit_gcd == 0:
                model.Add(units_expr == required_units)
            else:
                # Exact load can be impossible with coarse slots (e.g., only 2-unit slots).
                lower_target = (required_units // unit_gcd) * unit_gcd
                upper_target = ((required_units + unit_gcd - 1) // unit_gcd) * unit_gcd

                feasible_targets: List[int] = []
                if 0 <= lower_target <= max_units:
                    feasible_targets.append(lower_target)
                if 0 <= upper_target <= max_units and upper_target != lower_target:
                    feasible_targets.append(upper_target)

                if not feasible_targets:
                    return ScheduleResponse(
                        status="infeasible",
                        message=(
                            f"No representable load for subject '{subject.name}' ({subject.id}). "
                            f"Required {required_units}x45 but available slot granularity is {unit_gcd}x45."
                        ),
                        schedule=[],
                    )

                target_units = min(feasible_targets, key=lambda v: abs(v - required_units))
                model.Add(units_expr == target_units)

    # Constraint 2: a teacher cannot teach multiple subjects in the same timeslot,
    # except block-subject placements inside their own block-covered slots.
    for teacher in data.teachers:
        teacher_subjects = [s for s in data.subjects if s.teacher_id == teacher.id]
        for week_label in week_labels:
            for timeslot_id in all_timeslot_ids:
                vars_same_slot = [
                    x[(s.id, timeslot_id, week_label)]
                    for s in teacher_subjects
                    if (s.id, timeslot_id, week_label) not in block_subject_slot_week_keys
                    if (s.id, timeslot_id, week_label) in x
                ]
                if vars_same_slot:
                    model.Add(sum(vars_same_slot) <= 1)

    # Constraint 2a: a teacher can have at most 3 sessions in one day.
    # Count all subject sessions, including block sessions.
    for teacher in data.teachers:
        teacher_subjects = [s for s in data.subjects if s.teacher_id == teacher.id]
        if not teacher_subjects:
            continue
        for week_label in week_labels:
            for day, slot_ids_for_day in day_slot_ids.items():
                daily_session_literals: List[cp_model.IntVar] = [
                    x[(subject.id, timeslot_id, week_label)]
                    for subject in teacher_subjects
                    for timeslot_id in slot_ids_for_day
                    if (subject.id, timeslot_id, week_label) in x
                ]
                if daily_session_literals:
                    model.Add(sum(daily_session_literals) <= 3)

    # Constraint 2b: cap teacher load by their workload percentage.
    teacher_max_units_by_week: Dict[Tuple[str, str], int] = {}
    teacher_workload_excess_terms: List[cp_model.IntVar] = []
    for teacher in data.teachers:
        teacher_subjects = [s for s in data.subjects if s.teacher_id == teacher.id]
        if not teacher_subjects:
            continue

        unavailable_slots = set(teacher.unavailable_timeslots)
        unavailable_slots |= teacher_meeting_unavailable.get(teacher.id, set())
        available_slot_ids = [
            ts_id
            for ts_id in all_timeslot_ids
            if ts_id not in unavailable_slots
        ]
        available_capacity_units = sum(timeslot_units_by_id.get(ts_id, 1) for ts_id in available_slot_ids)
        workload_percent = _normalize_workload_percent(getattr(teacher, "workload_percent", 100))
        max_units_for_week = (available_capacity_units * workload_percent) // 100

        for week_label in week_labels:
            teacher_max_units_by_week[(teacher.id, week_label)] = max_units_for_week
            teacher_units = [
                timeslot_units_by_id.get(timeslot_id, 1) * x[(subject.id, timeslot_id, week_label)]
                for subject in teacher_subjects
                for timeslot_id in subject_allowed[subject.id]
                if (subject.id, timeslot_id, week_label) not in block_subject_slot_week_keys
                if (subject.id, timeslot_id, week_label) in x
            ]
            if teacher_units:
                teacher_units_sum = model.NewIntVar(
                    0,
                    available_capacity_units,
                    f"teacher_units_sum_{teacher.id}_{week_label}",
                )
                model.Add(teacher_units_sum == sum(teacher_units))
                teacher_excess = model.NewIntVar(
                    0,
                    available_capacity_units,
                    f"teacher_workload_excess_{teacher.id}_{week_label}",
                )
                model.Add(teacher_excess >= teacher_units_sum - max_units_for_week)
                teacher_workload_excess_terms.append(teacher_excess)

    # Constraint 2c: cap teacher on-site span (first lesson start to last lesson end each day).
    # Weekly total is the sum of daily spans. Keep as a soft cap to avoid hard infeasibility.
    teacher_presence_minutes_by_week: Dict[Tuple[str, str], cp_model.IntVar] = {}
    teacher_presence_excess_terms: List[cp_model.IntVar] = []
    teacher_meeting_presence_by_day_week: Dict[Tuple[str, str, str], List[Tuple[int, int]]] = defaultdict(list)
    for meeting in data.meetings:
        if meeting.timeslot_id not in timeslots_by_id:
            continue
        timeslot = timeslots_by_id[meeting.timeslot_id]
        start_min, end_min = timeslot_bounds_by_id[meeting.timeslot_id]
        for assignment in meeting.teacher_assignments:
            if assignment.teacher_id not in teachers_by_id:
                continue
            # "preferred" meeting assignments are treated as fixed presence for on-site time.
            if assignment.mode != "preferred":
                continue
            for week_label in week_labels:
                teacher_meeting_presence_by_day_week[(assignment.teacher_id, timeslot.day, week_label)].append(
                    (start_min, end_min)
                )

    days = sorted({t.day for t in data.timeslots})
    for teacher in data.teachers:
        teacher_subjects = [s for s in data.subjects if s.teacher_id == teacher.id]
        workload_percent = _normalize_workload_percent(getattr(teacher, "workload_percent", 100))
        max_week_minutes = (MAX_WEEKLY_WORK_MINUTES_100_PERCENT * workload_percent) // 100

        for week_label in week_labels:
            day_span_vars: List[cp_model.IntVar] = []

            for day in days:
                slot_ids_for_day = day_slot_ids.get(day, [])
                subject_slot_literals: List[Tuple[cp_model.IntVar, int, int]] = []
                for subject in teacher_subjects:
                    for timeslot_id in slot_ids_for_day:
                        key = (subject.id, timeslot_id, week_label)
                        if key not in x:
                            continue
                        if key in block_subject_slot_week_keys:
                            continue
                        start_min, end_min = timeslot_bounds_by_id[timeslot_id]
                        subject_slot_literals.append((x[key], start_min, end_min))

                fixed_presence = teacher_meeting_presence_by_day_week.get((teacher.id, day, week_label), [])
                if not subject_slot_literals and not fixed_presence:
                    continue

                has_presence = model.NewBoolVar(f"teacher_presence_{teacher.id}_{week_label}_{day}")
                if fixed_presence:
                    model.Add(has_presence == 1)
                else:
                    lesson_literals = [literal for literal, _, _ in subject_slot_literals]
                    if lesson_literals:
                        model.Add(sum(lesson_literals) >= 1).OnlyEnforceIf(has_presence)
                        model.Add(sum(lesson_literals) == 0).OnlyEnforceIf(has_presence.Not())
                    else:
                        model.Add(has_presence == 0)

                min_candidates: List[cp_model.IntVar] = []
                max_candidates: List[cp_model.IntVar] = []
                for idx, (literal, start_min, end_min) in enumerate(subject_slot_literals):
                    min_candidate = model.NewIntVar(0, 24 * 60, f"mincand_{teacher.id}_{week_label}_{day}_{idx}")
                    max_candidate = model.NewIntVar(0, 24 * 60, f"maxcand_{teacher.id}_{week_label}_{day}_{idx}")
                    model.Add(min_candidate == start_min).OnlyEnforceIf(literal)
                    model.Add(min_candidate == 24 * 60).OnlyEnforceIf(literal.Not())
                    model.Add(max_candidate == end_min).OnlyEnforceIf(literal)
                    model.Add(max_candidate == 0).OnlyEnforceIf(literal.Not())
                    min_candidates.append(min_candidate)
                    max_candidates.append(max_candidate)

                for fixed_start_min, fixed_end_min in fixed_presence:
                    min_candidates.append(model.NewConstant(fixed_start_min))
                    max_candidates.append(model.NewConstant(fixed_end_min))

                if not min_candidates or not max_candidates:
                    continue

                day_start = model.NewIntVar(0, 24 * 60, f"day_start_{teacher.id}_{week_label}_{day}")
                day_end = model.NewIntVar(0, 24 * 60, f"day_end_{teacher.id}_{week_label}_{day}")
                model.AddMinEquality(day_start, min_candidates)
                model.AddMaxEquality(day_end, max_candidates)

                day_span = model.NewIntVar(0, 24 * 60, f"day_span_{teacher.id}_{week_label}_{day}")
                model.Add(day_span == day_end - day_start).OnlyEnforceIf(has_presence)
                model.Add(day_span == 0).OnlyEnforceIf(has_presence.Not())
                day_span_vars.append(day_span)

            if day_span_vars:
                total_week_span = model.NewIntVar(
                    0,
                    len(days) * 24 * 60,
                    f"week_span_{teacher.id}_{week_label}",
                )
                model.Add(total_week_span == sum(day_span_vars))
                teacher_presence_minutes_by_week[(teacher.id, week_label)] = total_week_span

        if data.alternating_weeks_enabled and "A" in week_labels and "B" in week_labels:
            week_a_span = teacher_presence_minutes_by_week.get((teacher.id, "A"), model.NewConstant(0))
            week_b_span = teacher_presence_minutes_by_week.get((teacher.id, "B"), model.NewConstant(0))
            total_span = model.NewIntVar(0, 2 * len(days) * 24 * 60, f"presence_total_{teacher.id}")
            model.Add(total_span == week_a_span + week_b_span)

            presence_excess = model.NewIntVar(0, 2 * len(days) * 24 * 60, f"presence_excess_{teacher.id}")
            model.Add(presence_excess >= total_span - (2 * max_week_minutes))
            teacher_presence_excess_terms.append(presence_excess)
        else:
            for week_label in week_labels:
                week_span = teacher_presence_minutes_by_week.get((teacher.id, week_label), model.NewConstant(0))
                presence_excess = model.NewIntVar(0, len(days) * 24 * 60, f"presence_excess_{teacher.id}_{week_label}")
                model.Add(presence_excess >= week_span - max_week_minutes)
                teacher_presence_excess_terms.append(presence_excess)

    # Constraint 3 + 6: each class has at most one subject in each timeslot,
    # except block-subject placements inside their own block-covered slots.
    # Multi-class subjects naturally block all involved classes at that timeslot.
    for school_class in data.classes:
        class_subjects = [s for s in data.subjects if school_class.id in s.class_ids]
        for week_label in week_labels:
            for timeslot_id in all_timeslot_ids:
                vars_same_slot = [
                    x[(s.id, timeslot_id, week_label)]
                    for s in class_subjects
                    if (s.id, timeslot_id, week_label) not in block_subject_slot_week_keys
                    if (school_class.id, s.id, timeslot_id, week_label) not in block_parallel_allowed_keys
                    if (s.id, timeslot_id, week_label) in x
                ]
                if vars_same_slot:
                    model.Add(sum(vars_same_slot) <= 1)

    # Constraint 7: block lock.
    # For classes attached to a block, non-block subjects are not allowed in that block's slots/weeks.
    # Also, block subject_entries fix their subjects to those slots.
    for block in data.blocks:
        block_timeslot_ids = block_to_timeslots.get(block.id, set())
        if not block_timeslot_ids:
            continue
        has_occurrences = bool(block.occurrences)

        # Build set of which week_labels are covered, per timeslot (from occurrences)
        # occ_week_by_slot: slot_id -> set of week_labels blocked by this block
        occ_week_by_slot: Dict[str, Set[str]] = defaultdict(set)
        for occ in block.occurrences:
            matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots)
            wt = (occ.week_type or "both").upper()
            if wt == "A":
                weeks_for_occ = {"A"} if data.alternating_weeks_enabled else {"base"}
            elif wt == "B":
                weeks_for_occ = {"B"} if data.alternating_weeks_enabled else set()
            else:
                weeks_for_occ = {"A", "B"} if data.alternating_weeks_enabled else {"base"}
            for ts_id in matched_slots:
                occ_week_by_slot[ts_id] |= weeks_for_occ

        # Legacy timeslot_ids: block all week_labels active for this block
        if not has_occurrences:
            legacy_active_weeks = _block_active_weeks(block, data.alternating_weeks_enabled)
            for ts_id in block.timeslot_ids:
                occ_week_by_slot[ts_id] |= legacy_active_weeks

        # Subject IDs that belong to this block (new + legacy)
        block_subject_set = {
            subject_id
            for subject_id in ({se.subject_id for se in block.subject_entries} | set(block.subject_ids))
            if _subject_is_relevant_to_block(subject_id, block)
        }

        # Ensure each block-covered slot/week is populated by at least one block subject.
        for timeslot_id, blocked_weeks in occ_week_by_slot.items():
            if timeslot_id not in all_timeslot_ids:
                continue
            for week_label in blocked_weeks:
                block_vars = [
                    x[(subject_id, timeslot_id, week_label)]
                    for subject_id in block_subject_set
                    if (subject_id, timeslot_id, week_label) in x
                ]
                if block_vars:
                    model.Add(sum(block_vars) >= 1)

        # If there is exactly one relevant block subject, force it into all covered
        # slot/week pairs. For multi-subject blocks, forcing every subject into every
        # slot can overconstrain the model; keep only the per-slot "at least one"
        # block-subject requirement above.
        if len(block_subject_set) == 1:
            only_subject_id = next(iter(block_subject_set))
            for timeslot_id, blocked_weeks in occ_week_by_slot.items():
                if timeslot_id not in all_timeslot_ids:
                    continue
                for week_label in blocked_weeks:
                    key = (only_subject_id, timeslot_id, week_label)
                    _force_key(key, 1, f"block {block.id} active slot")

        # Enforce occurrence week_type per slot for all block subjects, regardless of class_ids.
        # This prevents block subjects from leaking into the wrong A/B week when class_ids differ.
        block_subjects = [s for s in data.subjects if s.id in block_subject_set]
        for subject in block_subjects:
            for timeslot_id, blocked_weeks in occ_week_by_slot.items():
                if timeslot_id not in all_timeslot_ids:
                    continue
                for week_label in week_labels:
                    if week_label in blocked_weeks:
                        continue
                    key = (subject.id, timeslot_id, week_label)
                    _force_key(key, 0, f"block {block.id} inactive week")

        # Block windows are reserved for block subjects for participating classes.
        for class_id in block.class_ids:
            class_subjects = [s for s in data.subjects if class_id in s.class_ids]
            disallowed_subjects = [s for s in class_subjects if s.id not in block_subject_set]

            class_block_subject_ids = [
                subject_id
                for subject_id in block_subject_set
                if subject_id in subjects_by_id
                and (
                    not subjects_by_id[subject_id].class_ids
                    or class_id in subjects_by_id[subject_id].class_ids
                )
            ]

            for subject in disallowed_subjects:
                for timeslot_id, blocked_weeks in occ_week_by_slot.items():
                    if timeslot_id not in all_timeslot_ids:
                        continue
                    for week_label in blocked_weeks:
                        # Only reserve this window if the class actually has a block-subject
                        # option in the same slot/week.
                        has_relevant_block_option = any(
                            (bs_id, timeslot_id, week_label) in x
                            for bs_id in class_block_subject_ids
                        )
                        if not has_relevant_block_option:
                            continue
                        key = (subject.id, timeslot_id, week_label)
                        _force_key(key, 0, f"block {block.id} class lock for {class_id}")

        # Hard-lock force-placed subjects to their forced slot in every eligible week.
        for subject in data.subjects:
            if not getattr(subject, "force_place", False):
                continue
            fp_ts_ids = _get_forced_ts_ids(subject)
            if not fp_ts_ids:
                continue

            allowed_weeks_set = set(subject_allowed_weeks.get(subject.id, []))
            for forced_ts_id in fp_ts_ids:
                for week_label in week_labels:
                    if week_label not in allowed_weeks_set:
                        continue
                    key = (subject.id, forced_ts_id, week_label)
                    if key not in x:
                        return ScheduleResponse(
                            status="infeasible",
                            message=(
                                f"Forced placement for subject '{subject.name}' ({subject.id}) "
                                f"at slot {forced_ts_id} is not feasible in week {week_label}."
                            ),
                            schedule=[],
                        )
                    _force_key(key, 1, "subject force_place")

    if force_conflicts:
        preview = " | ".join(force_conflicts[:5])
        _solver_log(f"[INFEASIBLE] Contradictory forced block assignments: {preview}")
        return ScheduleResponse(
            status="infeasible",
            message="Contradictory forced block assignments. " + preview,
            schedule=[],
        )

    # Post-lock feasibility guard:
    # After block lock constraints set many decisions to zero, some subjects may no longer
    # have enough remaining unit capacity to satisfy their required weekly load.
    subject_capacity_issues: List[str] = []
    for subject in data.subjects:
        if subject.id in block_subject_ids:
            continue

        required_units = subject_sessions_required[subject.id]
        allowed_weeks_set = set(subject_allowed_weeks[subject.id])

        def _max_units_for_week(week_label: str) -> int:
            return sum(
                timeslot_units_by_id.get(ts_id, 1)
                for ts_id in subject_allowed[subject.id]
                if (subject.id, ts_id, week_label) in x
                and (subject.id, ts_id, week_label) not in forced_zero_keys
            )

        if data.alternating_weeks_enabled and allowed_weeks_set == {"A", "B"}:
            max_a = _max_units_for_week("A")
            max_b = _max_units_for_week("B")

            if not data.alternate_non_block_subjects:
                if required_units % 2 == 0:
                    min_a = max(0, required_units - 1)
                    min_b = max(0, required_units - 1)
                else:
                    min_a = max(0, required_units - 1)
                    min_b = max(0, required_units - 1)
            elif required_units % 2 == 0:
                min_a = max(0, required_units - 1)
                min_b = max(0, required_units - 1)
            else:
                min_a = max(0, required_units - 1)
                min_b = max(0, required_units - 1)

            if max_a < min_a:
                subject_capacity_issues.append(
                    f"{subject.name} ({subject.id}) week A needs >= {min_a}u but has {max_a}u"
                )
            if max_b < min_b:
                subject_capacity_issues.append(
                    f"{subject.name} ({subject.id}) week B needs >= {min_b}u but has {max_b}u"
                )
        else:
            for week_label in subject_allowed_weeks[subject.id]:
                max_units = _max_units_for_week(week_label)
                if max_units < required_units:
                    subject_capacity_issues.append(
                        f"{subject.name} ({subject.id}) week {week_label} needs {required_units}u but has {max_units}u"
                    )

    if subject_capacity_issues:
        preview = " | ".join(subject_capacity_issues[:8])
        _solver_log(f"[INFEASIBLE] Subject capacity after block lock: {preview}")
        return ScheduleResponse(
            status="infeasible",
            message="No valid schedule found after block lock. " + preview,
            schedule=[],
        )

    # Optional optimization: spread subjects for each class across days.
    class_day_counts: Dict[Tuple[str, str], cp_model.IntVar] = {}
    day_imbalance_terms: List[cp_model.IntVar] = []
    preferred_avoid_penalty_vars: List[cp_model.IntVar] = []
    boundary_slot_penalty_vars: List[cp_model.IntVar] = []
    boundary_repeat_excess_terms: List[cp_model.IntVar] = []

    for school_class in data.classes:
        class_subjects = [
            s for s in data.subjects
            if school_class.id in s.class_ids and s.id not in block_subject_ids
        ]
        total_load = sum(subject_total_units_across_weeks.get(s.id, 0) for s in class_subjects)
        if not days:
            continue

        min_target = total_load // len(days)
        max_target = (total_load + len(days) - 1) // len(days)

        for day in days:
            day_timeslot_ids = [t.id for t in data.timeslots if t.day == day]
            day_count = model.NewIntVar(0, total_load, f"count_{school_class.id}_{day}")
            class_day_counts[(school_class.id, day)] = day_count

            vars_for_day = [
                timeslot_units_by_id.get(ts_id, 1) * x[(s.id, ts_id, week_label)]
                    for s in class_subjects
                for ts_id in day_timeslot_ids
                for week_label in week_labels
                if (s.id, ts_id, week_label) in x
            ]
            if vars_for_day:
                model.Add(day_count == sum(vars_for_day))
            else:
                model.Add(day_count == 0)

            under = model.NewIntVar(0, total_load, f"under_{school_class.id}_{day}")
            over = model.NewIntVar(0, total_load, f"over_{school_class.id}_{day}")
            model.Add(day_count + under >= min_target)
            model.Add(day_count - over <= max_target)
            day_imbalance_terms.extend([under, over])

    # Soft preference: avoid assigning too much only to first/last slot of each day.
    first_slot_ids: Set[str] = set()
    last_slot_ids: Set[str] = set()
    for day in days:
        day_slots = [t for t in data.timeslots if t.day == day]
        if not day_slots:
            continue
        sorted_day_slots = sorted(day_slots, key=lambda t: t.period)
        first_slot_ids.add(sorted_day_slots[0].id)
        last_slot_ids.add(sorted_day_slots[-1].id)

    boundary_slot_ids = first_slot_ids | last_slot_ids

    if boundary_slot_ids:
        for subject in data.subjects:
            for timeslot_id in boundary_slot_ids:
                for week_label in week_labels:
                    key = (subject.id, timeslot_id, week_label)
                    if key in x:
                        boundary_slot_penalty_vars.append(x[key])

        # Low-priority preference: avoid repeatedly placing a subject in the first
        # or last period. Allow at most one per side without extra penalty.
        for subject in data.subjects:
            if subject.id in block_subject_ids:
                continue
            for week_label in week_labels:
                first_literals = [
                    x[(subject.id, timeslot_id, week_label)]
                    for timeslot_id in first_slot_ids
                    if (subject.id, timeslot_id, week_label) in x
                ]
                if first_literals:
                    max_first_count = len(first_literals)
                    first_count = model.NewIntVar(
                        0,
                        max_first_count,
                        f"first_count_{subject.id}_{week_label}",
                    )
                    model.Add(first_count == sum(first_literals))
                    first_excess = model.NewIntVar(
                        0,
                        max_first_count,
                        f"first_excess_{subject.id}_{week_label}",
                    )
                    model.Add(first_excess >= first_count - 1)
                    boundary_repeat_excess_terms.append(first_excess)

                last_literals = [
                    x[(subject.id, timeslot_id, week_label)]
                    for timeslot_id in last_slot_ids
                    if (subject.id, timeslot_id, week_label) in x
                ]
                if last_literals:
                    max_last_count = len(last_literals)
                    last_count = model.NewIntVar(
                        0,
                        max_last_count,
                        f"last_count_{subject.id}_{week_label}",
                    )
                    model.Add(last_count == sum(last_literals))
                    last_excess = model.NewIntVar(
                        0,
                        max_last_count,
                        f"last_excess_{subject.id}_{week_label}",
                    )
                    model.Add(last_excess >= last_count - 1)
                    boundary_repeat_excess_terms.append(last_excess)

    # Soft preference: avoid orange (preferred_avoid_timeslots) when possible.
    for subject in data.subjects:
        if subject.id in block_subject_ids:
            continue
        teacher = teachers_by_id.get(subject.teacher_id)
        if not teacher:
            continue

        preferred_avoid = set(teacher.preferred_avoid_timeslots)
        preferred_avoid |= teacher_meeting_preferred.get(subject.teacher_id, set())
        if not preferred_avoid:
            continue

        for timeslot_id in preferred_avoid:
            for week_label in week_labels:
                key = (subject.id, timeslot_id, week_label)
                if key in x:
                    preferred_avoid_penalty_vars.append(x[key])

    objective_parts = []
    if day_imbalance_terms:
        objective_parts.append(DAY_IMBALANCE_WEIGHT * sum(day_imbalance_terms))
    if preferred_avoid_penalty_vars:
        # Keep this as a soft penalty but prioritize it above generic balancing.
        objective_parts.append(PREFERRED_AVOID_WEIGHT * sum(preferred_avoid_penalty_vars))
    if boundary_slot_penalty_vars:
        objective_parts.append(BOUNDARY_SLOT_WEIGHT * sum(boundary_slot_penalty_vars))
    if boundary_repeat_excess_terms:
        objective_parts.append(BOUNDARY_REPEAT_EXCESS_WEIGHT * sum(boundary_repeat_excess_terms))
    if teacher_presence_excess_terms:
        objective_parts.append(TEACHER_PRESENCE_EXCESS_WEIGHT * sum(teacher_presence_excess_terms))
    if teacher_workload_excess_terms:
        objective_parts.append(TEACHER_WORKLOAD_EXCESS_WEIGHT * sum(teacher_workload_excess_terms))

    # Subject day-distribution rules:
    # - For all subjects except Norsk vg3, allow at most one lesson per day.
    # - For Norsk vg3, prefer at least one double lesson in periods 1+2 or 3+4 each week.
    norsk_vg3_no_double90_terms: List[cp_model.IntVar] = []

    for subject in data.subjects:
        is_norsk_vg3 = _is_norsk_vg3_subject(subject)

        relevant_weeks = subject_allowed_weeks.get(subject.id, [])
        for week_label in relevant_weeks:
            if week_label not in week_labels:
                continue

            if is_norsk_vg3:
                pair_literals: List[cp_model.IntVar] = []
                for day, slot_ids in day_slot_ids.items():
                    ordered = sorted(slot_ids, key=lambda sid: timeslots_by_id[sid].period)
                    for i in range(len(ordered) - 1):
                        ts_a = timeslots_by_id[ordered[i]]
                        ts_b = timeslots_by_id[ordered[i + 1]]
                        if ts_a.period + 1 != ts_b.period:
                            continue
                        if (ts_a.period, ts_b.period) not in {(1, 2), (3, 4)}:
                            continue
                        key_a = (subject.id, ts_a.id, week_label)
                        key_b = (subject.id, ts_b.id, week_label)
                        if key_a not in x or key_b not in x:
                            continue
                        if key_a in forced_zero_keys or key_b in forced_zero_keys:
                            continue

                        pair_lit = model.NewBoolVar(f"norsk_vg3_pair_{subject.id}_{week_label}_{day}_{i}")
                        model.Add(pair_lit <= x[key_a])
                        model.Add(pair_lit <= x[key_b])
                        model.Add(pair_lit >= x[key_a] + x[key_b] - 1)
                        pair_literals.append(pair_lit)

                if pair_literals:
                    no_pair = model.NewBoolVar(f"norsk_vg3_no_pair_{subject.id}_{week_label}")
                    model.Add(sum(pair_literals) >= 1).OnlyEnforceIf(no_pair.Not())
                    model.Add(sum(pair_literals) == 0).OnlyEnforceIf(no_pair)
                    norsk_vg3_no_double90_terms.append(no_pair)
                continue

            # Non-Norsk vg3 subjects: enforce at most one lesson on the same day.
            for day, slot_ids in day_slot_ids.items():
                day_literals = [
                    x[(subject.id, ts_id, week_label)]
                    for ts_id in slot_ids
                    if (subject.id, ts_id, week_label) in x
                    if (subject.id, ts_id, week_label) not in forced_zero_keys
                ]
                if len(day_literals) <= 1:
                    continue
                model.Add(sum(day_literals) <= 1)
    if norsk_vg3_no_double90_terms:
        objective_parts.append(NORSK_VG3_NO_DOUBLE90_PENALTY_WEIGHT * sum(norsk_vg3_no_double90_terms))

    if objective_parts:
        model.Minimize(sum(objective_parts))

    def _lower_bound_units_for_week(subject: Subject, week_label: str) -> int:
        required_units = subject_sessions_required[subject.id]
        allowed_weeks = set(subject_allowed_weeks[subject.id])
        if week_label not in allowed_weeks:
            return 0
        if data.alternating_weeks_enabled and allowed_weeks == {"A", "B"}:
            if not data.alternate_non_block_subjects:
                if required_units % 2 == 0:
                    return required_units
                return max(0, required_units - 1)
            if required_units % 2 == 0:
                return required_units
            return max(0, required_units - 1)
        return required_units

    def _build_infeasibility_hints() -> List[str]:
        hints: List[str] = []

        def _max_flow(capacity: List[List[int]], source: int, sink: int) -> int:
            n = len(capacity)
            flow = 0
            parent = [-1] * n

            while True:
                for i in range(n):
                    parent[i] = -1
                parent[source] = source
                queue = [source]
                q_idx = 0

                while q_idx < len(queue) and parent[sink] == -1:
                    u = queue[q_idx]
                    q_idx += 1
                    for v in range(n):
                        if parent[v] == -1 and capacity[u][v] > 0:
                            parent[v] = u
                            queue.append(v)

                if parent[sink] == -1:
                    break

                aug = 10**9
                v = sink
                while v != source:
                    u = parent[v]
                    aug = min(aug, capacity[u][v])
                    v = u

                v = sink
                while v != source:
                    u = parent[v]
                    capacity[u][v] -= aug
                    capacity[v][u] += aug
                    v = u

                flow += aug

            return flow

        class_issues: List[str] = []
        class_tight: List[Tuple[int, str]] = []
        class_slot_issues: List[str] = []
        focus_class_subject_issues: List[str] = []
        focus_class_subject_tight: List[Tuple[int, str]] = []
        focus_class_names = {"2STB", "2STC", "2TID"}
        focus_classes_seen: Set[str] = set()
        for school_class in data.classes:
            class_subjects = [s for s in data.subjects if school_class.id in s.class_ids]
            is_focus_class = (school_class.name or "").strip().upper() in focus_class_names
            if is_focus_class:
                focus_classes_seen.add((school_class.name or "").strip())
            for week_label in week_labels:
                demand = 0
                feasible_slot_ids: Set[str] = set()
                subject_demands: List[Tuple[Subject, int, Set[str]]] = []

                for subject in class_subjects:
                    lb = _lower_bound_units_for_week(subject, week_label)
                    if lb <= 0:
                        continue

                    consuming_slot_ids = {
                        ts_id
                        for ts_id in subject_allowed[subject.id]
                        if (subject.id, ts_id, week_label) in x
                        and (subject.id, ts_id, week_label) not in forced_zero_keys
                        and (school_class.id, subject.id, ts_id, week_label) not in block_parallel_allowed_keys
                    }
                    if not consuming_slot_ids:
                        if is_focus_class:
                            focus_class_subject_issues.append(
                                f"{school_class.name} ({week_label}) subject {subject.name} ({subject.id}): "
                                f"needs >= {lb}u, feasible 0u"
                            )
                        continue

                    demand += lb
                    feasible_slot_ids |= consuming_slot_ids
                    subject_demands.append((subject, lb, consuming_slot_ids))

                    if is_focus_class:
                        subject_capacity = sum(
                            timeslot_units_by_id.get(ts_id, 1)
                            for ts_id in consuming_slot_ids
                        )
                        focus_class_subject_tight.append(
                            (
                                subject_capacity - lb,
                                f"{school_class.name} ({week_label}) subject {subject.name} ({subject.id}): "
                                f"demand {lb}u / feasible {subject_capacity}u",
                            )
                        )
                        if subject_capacity < lb:
                            focus_class_subject_issues.append(
                                f"{school_class.name} ({week_label}) subject {subject.name} ({subject.id}): "
                                f"needs >= {lb}u, feasible {subject_capacity}u"
                            )

                capacity = sum(timeslot_units_by_id.get(ts_id, 1) for ts_id in feasible_slot_ids)
                if demand > 0:
                    class_tight.append((capacity - demand, f"class {school_class.name} ({week_label}): demand {demand}u / capacity {capacity}u"))
                if demand > capacity:
                    class_issues.append(
                        f"class {school_class.name} ({week_label}): demand {demand}u > feasible capacity {capacity}u"
                    )

                # Stronger necessary condition: can subject-level demands fit available class slots
                # given each subject's own allowed slot set?
                if subject_demands and feasible_slot_ids:
                    slot_list = sorted(feasible_slot_ids)
                    subj_count = len(subject_demands)
                    slot_count = len(slot_list)
                    source = 0
                    subj_offset = 1
                    slot_offset = subj_offset + subj_count
                    sink = slot_offset + slot_count
                    graph_size = sink + 1
                    cap = [[0 for _ in range(graph_size)] for _ in range(graph_size)]

                    for i, (_subject, lb, allowed_slots) in enumerate(subject_demands):
                        subj_node = subj_offset + i
                        cap[source][subj_node] = lb
                        for j, ts_id in enumerate(slot_list):
                            if ts_id not in allowed_slots:
                                continue
                            slot_units = max(1, timeslot_units_by_id.get(ts_id, 1))
                            cap[subj_node][slot_offset + j] = slot_units

                    for j, ts_id in enumerate(slot_list):
                        slot_units = max(1, timeslot_units_by_id.get(ts_id, 1))
                        cap[slot_offset + j][sink] = slot_units

                    max_assignable = _max_flow(cap, source, sink)
                    if max_assignable < demand:
                        class_slot_issues.append(
                            f"class {school_class.name} ({week_label}): subject-slot fit {max_assignable}u < demand {demand}u"
                        )

        if class_issues:
            hints.append("Class bottlenecks: " + "; ".join(class_issues[:5]))
        elif class_tight:
            class_tight_sorted = sorted(class_tight, key=lambda x: x[0])
            hints.append("Tightest classes: " + "; ".join(msg for _, msg in class_tight_sorted[:5]))

        if class_slot_issues:
            hints.append("Class slot bottlenecks: " + "; ".join(class_slot_issues[:5]))
        if focus_class_subject_issues:
            hints.append("Focus class subject fit: " + "; ".join(focus_class_subject_issues[:8]))
        elif focus_class_subject_tight:
            focus_sorted = sorted(focus_class_subject_tight, key=lambda x: x[0])
            hints.append("Focus class tightest subjects: " + "; ".join(msg for _, msg in focus_sorted[:8]))
        else:
            if focus_classes_seen:
                hints.append(
                    "Focus class scan: matched " + ", ".join(sorted(focus_classes_seen)) +
                    " but no subject demand survived filters"
                )
            else:
                hints.append("Focus class scan: no class-name match for 2STB/2STC/2TID")

        teacher_issues: List[str] = []
        teacher_tight: List[Tuple[int, str]] = []
        teacher_slot_issues: List[str] = []
        teacher_subject_slot_issues: List[str] = []
        teacher_block_load_info: List[str] = []
        for teacher in data.teachers:
            teacher_subjects = [s for s in data.subjects if s.teacher_id == teacher.id]
            if not teacher_subjects:
                continue
            for week_label in week_labels:
                constrained_subjects = [s for s in teacher_subjects if s.id not in block_subject_ids]
                block_subjects_for_teacher = [s for s in teacher_subjects if s.id in block_subject_ids]

                demand = sum(_lower_bound_units_for_week(s, week_label) for s in constrained_subjects)
                block_demand = sum(_lower_bound_units_for_week(s, week_label) for s in block_subjects_for_teacher)
                capacity = teacher_max_units_by_week.get((teacher.id, week_label), 0)
                if demand > 0:
                    teacher_tight.append((capacity - demand, f"teacher {teacher.name} ({week_label}): demand {demand}u / capacity {capacity}u"))
                if demand > capacity:
                    teacher_issues.append(
                        f"teacher {teacher.name} ({week_label}): demand {demand} > unit capacity {capacity}"
                    )

                if block_demand > 0:
                    teacher_block_load_info.append(
                        f"teacher {teacher.name} ({week_label}) block-load {block_demand}u (checked by block rules)"
                    )

                feasible_slot_ids: Set[str] = set()
                subject_demands: List[Tuple[Subject, int, Set[str]]] = []
                for subject in constrained_subjects:
                    lb = _lower_bound_units_for_week(subject, week_label)
                    if lb <= 0:
                        continue
                    consuming_slot_ids: Set[str] = set()
                    for ts_id in subject_allowed[subject.id]:
                        key = (subject.id, ts_id, week_label)
                        if key not in x:
                            continue
                        if key in block_subject_slot_week_keys:
                            continue
                        if key in forced_zero_keys:
                            continue
                        feasible_slot_ids.add(ts_id)
                        consuming_slot_ids.add(ts_id)
                    if consuming_slot_ids:
                        subject_demands.append((subject, lb, consuming_slot_ids))

                slot_capacity_units = sum(timeslot_units_by_id.get(ts_id, 1) for ts_id in feasible_slot_ids)
                if demand > slot_capacity_units:
                    teacher_slot_issues.append(
                        f"teacher {teacher.name} ({week_label}): demand {demand}u > feasible slot capacity {slot_capacity_units}u"
                    )

                if subject_demands and feasible_slot_ids:
                    slot_list = sorted(feasible_slot_ids)
                    subj_count = len(subject_demands)
                    slot_count = len(slot_list)
                    source = 0
                    subj_offset = 1
                    slot_offset = subj_offset + subj_count
                    sink = slot_offset + slot_count
                    graph_size = sink + 1
                    cap = [[0 for _ in range(graph_size)] for _ in range(graph_size)]

                    for i, (_subject, lb, allowed_slots) in enumerate(subject_demands):
                        subj_node = subj_offset + i
                        cap[source][subj_node] = lb
                        for j, ts_id in enumerate(slot_list):
                            if ts_id not in allowed_slots:
                                continue
                            slot_units = max(1, timeslot_units_by_id.get(ts_id, 1))
                            cap[subj_node][slot_offset + j] = slot_units

                    for j, ts_id in enumerate(slot_list):
                        slot_units = max(1, timeslot_units_by_id.get(ts_id, 1))
                        cap[slot_offset + j][sink] = slot_units

                    max_assignable = _max_flow(cap, source, sink)
                    if max_assignable < demand:
                        teacher_subject_slot_issues.append(
                            f"teacher {teacher.name} ({week_label}): subject-slot fit {max_assignable}u < demand {demand}u"
                        )

        if teacher_issues:
            hints.append("Teacher bottlenecks: " + "; ".join(teacher_issues[:5]))
        elif teacher_tight:
            teacher_tight_sorted = sorted(teacher_tight, key=lambda x: x[0])
            hints.append("Tightest teachers: " + "; ".join(msg for _, msg in teacher_tight_sorted[:5]))

        if teacher_slot_issues:
            hints.append("Teacher slot bottlenecks: " + "; ".join(teacher_slot_issues[:5]))
        if teacher_subject_slot_issues:
            hints.append("Teacher subject-slot bottlenecks: " + "; ".join(teacher_subject_slot_issues[:5]))
        elif teacher_block_load_info:
            hints.append("Teacher block-load info: " + "; ".join(teacher_block_load_info[:5]))

        block_issues: List[str] = []
        for block in data.blocks:
            has_occurrences = bool(block.occurrences)
            occ_week_by_slot: Dict[str, Set[str]] = defaultdict(set)

            for occ in block.occurrences:
                matched_slots = _timeslots_overlapping_occurrence(occ, data.timeslots)
                wt = (occ.week_type or "both").upper()
                if wt == "A":
                    weeks_for_occ = {"A"} if data.alternating_weeks_enabled else {"base"}
                elif wt == "B":
                    weeks_for_occ = {"B"} if data.alternating_weeks_enabled else set()
                else:
                    weeks_for_occ = {"A", "B"} if data.alternating_weeks_enabled else {"base"}
                for ts_id in matched_slots:
                    if ts_id in all_timeslot_ids:
                        occ_week_by_slot[ts_id] |= weeks_for_occ

            if not has_occurrences:
                legacy_active_weeks = _block_active_weeks(block, data.alternating_weeks_enabled)
                for ts_id in block.timeslot_ids:
                    if ts_id in all_timeslot_ids:
                        occ_week_by_slot[ts_id] |= legacy_active_weeks

            block_subject_set = {
                subject_id
                for subject_id in ({se.subject_id for se in block.subject_entries} | set(block.subject_ids))
                if _subject_is_relevant_to_block(subject_id, block)
            }

            for timeslot_id, blocked_weeks in occ_week_by_slot.items():
                for week_label in blocked_weeks:
                    eligible = [
                        subject_id
                        for subject_id in block_subject_set
                        if (subject_id, timeslot_id, week_label) in x
                        and (subject_id, timeslot_id, week_label) not in forced_zero_keys
                    ]
                    if not eligible:
                        ts = timeslots_by_id.get(timeslot_id)
                        day = ts.day if ts else "?"
                        period = ts.period if ts else "?"
                        block_issues.append(
                            f"block {block.name} has no eligible subject at {day} p{period} ({week_label})"
                        )

        if block_issues:
            hints.append("Block eligibility issues: " + "; ".join(block_issues[:5]))

        return hints

    print("[DEBUG] === Pre-solve summary ===")
    _solver_log("[DEBUG] === Pre-solve summary ===")
    print(f"[DEBUG] alternating_weeks_enabled={data.alternating_weeks_enabled}, week_labels={week_labels}")
    _solver_log(f"[DEBUG] alternating_weeks_enabled={data.alternating_weeks_enabled}, week_labels={week_labels}")
    for subject in data.subjects:
        line = (
            f"[DEBUG] subject={subject.id!r} name={subject.name!r} teacher={subject.teacher_id!r}"
            f" class_ids={subject.class_ids} allowed_block_ids={subject.allowed_block_ids}"
            f" sessions_req={subject_sessions_required[subject.id]}"
            f" allowed_weeks={subject_allowed_weeks[subject.id]}"
            f" allowed_slots({len(subject_allowed[subject.id])})={subject_allowed[subject.id]}"
        )
        print(line)
        _solver_log(line)
    print(f"[DEBUG] block_parallel_allowed_keys ({len(block_parallel_allowed_keys)}):")
    _solver_log(f"[DEBUG] block_parallel_allowed_keys ({len(block_parallel_allowed_keys)}):")
    for key in sorted(block_parallel_allowed_keys):
        line = f"  {key}"
        print(line)
        _solver_log(line)
    print(f"[DEBUG] block_to_timeslots:")
    _solver_log("[DEBUG] block_to_timeslots:")
    for bid, slots in block_to_timeslots.items():
        line = f"  {bid}: {sorted(slots)}"
        print(line)
        _solver_log(line)
    forced_line = f"[DEBUG] forced_zero_keys={len(forced_zero_keys)}"
    print(forced_line)
    _solver_log(forced_line)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(max(5, min(600, data.solver_timeout_seconds)))
    solver.parameters.num_search_workers = _cp_sat_workers()
    solver.parameters.search_branching = cp_model.FIXED_SEARCH
    solver.parameters.random_seed = cp_solver_seed

    status = solver.Solve(model)
    status_line = f"[SOLVER] status={status} (OPTIMAL={cp_model.OPTIMAL}, FEASIBLE={cp_model.FEASIBLE}, INFEASIBLE={cp_model.INFEASIBLE}, UNKNOWN={cp_model.UNKNOWN})"
    print(status_line)
    _solver_log(status_line)

    if status == cp_model.UNKNOWN:
        return ScheduleResponse(
            status="infeasible",
            message="Schedule generation timed out. Try removing some constraints or reducing the number of subjects.",
            schedule=[],
        )

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        hints = _build_infeasibility_hints()
        message = "No valid schedule found for the provided constraints. [diag:v2]"
        if hints:
            message = message + " " + " | ".join(hints)
        print("[INFEASIBLE]", message)
        _solver_log(f"[INFEASIBLE] {message}")
        return ScheduleResponse(
            status="infeasible",
            message=message,
            schedule=[],
        )

    schedule_items: List[ScheduledItem] = []
    
    # Debug: log the week split extraction
    _solver_log(f"[DEBUG] Extracting solution: alternating_weeks_enabled={data.alternating_weeks_enabled}")
    for subject in data.subjects:
        subject_line = (
            f"[DEBUG] subject={subject.id} name={subject.name!r} allowed_weeks={subject_allowed_weeks.get(subject.id)} "
            f"total_units_across_weeks={subject_total_units_across_weeks.get(subject.id)}"
        )
        _solver_log(subject_line)
    
    for subject in data.subjects:
        for timeslot_id in subject_allowed[subject.id]:
            if data.alternating_weeks_enabled and set(subject_allowed_weeks[subject.id]) == {"A", "B"}:
                key_a = (subject.id, timeslot_id, "A")
                key_b = (subject.id, timeslot_id, "B")
                in_a = key_a in x and solver.Value(x[key_a]) == 1
                in_b = key_b in x and solver.Value(x[key_b]) == 1

                if not in_a and not in_b:
                    continue

                ts = timeslots_by_id[timeslot_id]
                if in_a and in_b:
                    schedule_items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=subject.teacher_id,
                            class_ids=subject.class_ids,
                            timeslot_id=timeslot_id,
                            day=ts.day,
                            period=ts.period,
                            week_type=None,
                            room_id=subject_to_room.get(subject.id),
                        )
                    )
                elif in_a:
                    schedule_items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=subject.teacher_id,
                            class_ids=subject.class_ids,
                            timeslot_id=timeslot_id,
                            day=ts.day,
                            period=ts.period,
                            week_type="A",
                            room_id=subject_to_room.get(subject.id),
                        )
                    )
                else:
                    schedule_items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=subject.teacher_id,
                            class_ids=subject.class_ids,
                            timeslot_id=timeslot_id,
                            day=ts.day,
                            period=ts.period,
                            week_type="B",
                            room_id=subject_to_room.get(subject.id),
                        )
                    )
            else:
                for week_label in subject_allowed_weeks[subject.id]:
                    if (subject.id, timeslot_id, week_label) in x and solver.Value(
                        x[(subject.id, timeslot_id, week_label)]
                    ) == 1:
                        ts = timeslots_by_id[timeslot_id]
                        schedule_items.append(
                            ScheduledItem(
                                subject_id=subject.id,
                                subject_name=subject.name,
                                teacher_id=subject.teacher_id,
                                class_ids=subject.class_ids,
                                timeslot_id=timeslot_id,
                                day=ts.day,
                                period=ts.period,
                                week_type=None if week_label == "base" else week_label,
                                room_id=subject_to_room.get(subject.id),
                            )
                        )

    _solver_log(f"[DEBUG] Total schedule items created: {len(schedule_items)}")
    week_type_counts = {}
    for item in schedule_items:
        wt = item.week_type or "None"
        week_type_counts[wt] = week_type_counts.get(wt, 0) + 1
    _solver_log(f"[DEBUG] Schedule items by week_type: {week_type_counts}")

    schedule_items.sort(
        key=lambda item: (
            item.week_type or "",
            item.day,
            item.period,
            item.subject_name,
        )
    )

    preferred_avoid_by_teacher = {
        teacher.id: set(teacher.preferred_avoid_timeslots) for teacher in data.teachers
    }
    preferred_avoid_assignments = sum(
        1
        for item in schedule_items
        if item.timeslot_id in preferred_avoid_by_teacher.get(item.teacher_id, set())
    )

    # Assign rooms to schedule items
    subjects_by_id = {s.id: s for s in data.subjects}
    schedule_items = _assign_rooms_to_schedule(
        schedule_items,
        data,
        subjects_by_id,
        class_to_base_room,
    )

    return ScheduleResponse(
        status="success",
        message="Schedule generated successfully.",
        schedule=schedule_items,
        metadata={
            "objective_value": float(solver.ObjectiveValue()) if objective_parts else 0.0,
            "wall_time_seconds": solver.WallTime(),
            "preferred_avoid_assignments": preferred_avoid_assignments,
        },
    )
