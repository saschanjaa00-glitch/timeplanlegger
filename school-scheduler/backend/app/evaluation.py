"""Scores a generated schedule against every hard rule and soft goal.

Used by the CLI (evaluate_schedule.py) for benchmarking and by the engine to
decide whether a result is complete.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import ScheduleRequest, ScheduledItem
from .rules import (
    AB_DIFF_LIMIT_UNITS,
    MAX_LESSONS_PER_TEACHER_DAY,
    allows_lunch_double,
    class_year_weight,
    is_double_period_pair,
    on_site_cap_minutes,
    prefers_double_lesson,
    wants_double_lesson,
)
from .solver import (
    _get_forced_ts_ids,
    _scheduled_item_teacher_ids,
    _subject_link_group_id,
    _timeslot_bounds_minutes,
    _to_minutes,
)

Span = Tuple[int, int]


def _overlaps(a: Span, b: Span) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _units(span: Span) -> int:
    return max(1, int(round((span[1] - span[0]) / 45.0)))


def _union_minutes(spans: List[Span]) -> int:
    total = 0
    current: Optional[Span] = None
    for start, end in sorted(spans):
        if current is None or start > current[1]:
            if current is not None:
                total += current[1] - current[0]
            current = (start, end)
        else:
            current = (current[0], max(current[1], end))
    if current is not None:
        total += current[1] - current[0]
    return total


class _Counter:
    def __init__(self, limit: int) -> None:
        self.count = 0
        self.details: List[Any] = []
        self._limit = limit

    def add(self, detail: Any, amount: int = 1) -> None:
        self.count += amount
        if len(self.details) < self._limit:
            self.details.append(detail)

    def as_dict(self) -> Dict[str, Any]:
        return {"count": self.count, "details": self.details}


def block_subject_ids(data: ScheduleRequest) -> Set[str]:
    ids: Set[str] = set()
    for block in data.blocks:
        ids.update(entry.subject_id for entry in block.subject_entries)
        ids.update(block.subject_ids or [])
    return ids


def item_span(item: ScheduledItem, timeslots_by_id: Dict[str, Any]) -> Span:
    start = _to_minutes(item.start_time)
    end = _to_minutes(item.end_time)
    if start is not None and end is not None and end > start:
        return start, end
    timeslot = timeslots_by_id.get(item.timeslot_id)
    if timeslot is not None:
        return _timeslot_bounds_minutes(timeslot)
    return 0, 45


def item_weeks(item: ScheduledItem, alternating: bool) -> Tuple[str, ...]:
    if not alternating:
        return ("base",)
    if item.week_type in ("A", "B"):
        return (item.week_type,)
    return ("A", "B")


def missing_units_by_subject(data: ScheduleRequest, items: List[ScheduledItem]) -> Dict[str, Tuple[int, int]]:
    """Return {subject_id: (required, placed)} for non-block subjects that are short."""
    alternating = bool(data.alternating_weeks_enabled)
    timeslots_by_id = {t.id: t for t in data.timeslots}
    block_ids = block_subject_ids(data)
    placed: Dict[str, int] = defaultdict(int)
    for item in items:
        if item.subject_id in block_ids:
            continue
        placed[item.subject_id] += _units(item_span(item, timeslots_by_id)) * len(item_weeks(item, alternating))
    factor = 2 if alternating else 1
    short: Dict[str, Tuple[int, int]] = {}
    for subject in data.subjects:
        if subject.id in block_ids:
            continue
        required = max(0, int(subject.sessions_per_week or 0)) * factor
        if placed.get(subject.id, 0) < required:
            short[subject.id] = (required, placed.get(subject.id, 0))
    return short


def evaluate_schedule(
    data: ScheduleRequest,
    items: List[ScheduledItem],
    detail_limit: int = 40,
) -> Dict[str, Any]:
    alternating = bool(data.alternating_weeks_enabled)
    weeks = ["A", "B"] if alternating else ["base"]
    timeslots_by_id = {t.id: t for t in data.timeslots}
    subjects_by_id = {s.id: s for s in data.subjects}
    teachers_by_id = {t.id: t for t in data.teachers}
    class_names = {c.id: c.name for c in data.classes}
    block_ids = block_subject_ids(data)
    sports_only = {sid for hall in data.sports_halls for sid in hall.allowed_subject_ids}
    hall_ids = {hall.id for hall in data.sports_halls}
    has_rooms = bool(data.rooms or data.sports_halls)

    def slot_span(ts_id: str) -> Optional[Tuple[str, Span]]:
        timeslot = timeslots_by_id.get(ts_id)
        if timeslot is None:
            return None
        return (timeslot.day or "").lower(), _timeslot_bounds_minutes(timeslot)

    forced_slots: Dict[str, Set[str]] = {}
    for subject in data.subjects:
        if subject.force_place and _get_forced_ts_ids(subject):
            forced_slots[subject.id] = set(_get_forced_ts_ids(subject))

    link_group_of: Dict[str, str] = {}
    for subject in data.subjects:
        group = _subject_link_group_id(subject)
        if group and subject.id not in block_ids and subject.subject_type == "fellesfag" and len(subject.class_ids or []) == 1:
            link_group_of[subject.id] = group

    # A forced lesson for one link-group member is fixed for the whole group.
    group_forced: Dict[str, Set[str]] = defaultdict(set)
    for subject_id, slots in forced_slots.items():
        if subject_id in link_group_of:
            group_forced[link_group_of[subject_id]] |= slots
    fixed_slots: Dict[str, Set[str]] = {sid: set(slots) for sid, slots in forced_slots.items()}
    for subject_id, group in link_group_of.items():
        if group_forced.get(group):
            fixed_slots.setdefault(subject_id, set()).update(group_forced[group])

    def is_block(item: ScheduledItem) -> bool:
        return item.subject_id in block_ids

    def is_fixed(item: ScheduledItem) -> bool:
        return is_block(item) or item.timeslot_id in fixed_slots.get(item.subject_id, set())

    def label(item: ScheduledItem, week: str) -> str:
        span = item_span(item, timeslots_by_id)
        week_txt = "" if week == "base" else f" {week}"
        return f"{item.subject_name} [{item.subject_id}] {item.day} {span[0] // 60:02d}:{span[0] % 60:02d}{week_txt}"

    # entries: (index, week, day, span)
    entries: List[Tuple[int, str, str, Span]] = []
    for idx, item in enumerate(items):
        span = item_span(item, timeslots_by_id)
        for week in item_weeks(item, alternating):
            entries.append((idx, week, (item.day or "").lower(), span))

    hard: Dict[str, _Counter] = {
        name: _Counter(detail_limit)
        for name in (
            "class_clashes",
            "teacher_clashes",
            "teacher_unavailable",
            "missing_units",
            "forced_missing",
            "mirror_violations",
            "odd_pattern_violations",
            "same_day_violations",
            "teacher_on_site_over_cap",
            "ab_diff_over_limit",
            "items_without_room",
            "room_double_bookings",
            "sports_hall_misuse",
            "meeting_room_taken",
            "link_group_mismatch",
        )
    }
    info: Dict[str, _Counter] = {
        name: _Counter(detail_limit)
        for name in ("fixed_overlaps", "fixed_teacher_unavailable", "block_items_missing", "excess_units")
    }
    soft: Dict[str, _Counter] = {
        name: _Counter(detail_limit)
        for name in (
            "avoid_time_hits",
            "missing_double_lessons",
            "teacher_over_3_per_day",
            "ab_diff_total_units",
            "class_gaps",
            "class_gaps_weighted",
            "tails_used",
            "excluded_slot_lessons",
            "preferred_room_once_missing",
            "preferred_room_always_missing",
            "split_lesson_missing",
        )
    }

    # ── Class and teacher clashes ──────────────────────────────────────────
    by_class: Dict[Tuple[str, str, str], List[Tuple[int, Span]]] = defaultdict(list)
    by_teacher: Dict[Tuple[str, str, str], List[Tuple[int, Span]]] = defaultdict(list)
    for idx, week, day, span in entries:
        item = items[idx]
        for class_id in item.class_ids or []:
            by_class[(class_id, week, day)].append((idx, span))
        for teacher_id in _scheduled_item_teacher_ids(item):
            by_teacher[(teacher_id, week, day)].append((idx, span))

    for (class_id, week, _day), rows in by_class.items():
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                (ia, sa), (ib, sb) = rows[i], rows[j]
                if not _overlaps(sa, sb):
                    continue
                a, b = items[ia], items[ib]
                if is_block(a) and is_block(b):
                    continue
                if is_fixed(a) and is_fixed(b):
                    info["fixed_overlaps"].add(f"class {class_id}: {label(a, week)} <> {label(b, week)}")
                    continue
                hard["class_clashes"].add(f"class {class_id}: {label(a, week)} <> {label(b, week)}")

    for (teacher_id, week, _day), rows in by_teacher.items():
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                (ia, sa), (ib, sb) = rows[i], rows[j]
                if not _overlaps(sa, sb):
                    continue
                a, b = items[ia], items[ib]
                group_a = link_group_of.get(a.subject_id)
                if group_a and group_a == link_group_of.get(b.subject_id) and sa == sb:
                    continue
                if is_fixed(a) and is_fixed(b):
                    info["fixed_overlaps"].add(f"teacher {teacher_id}: {label(a, week)} <> {label(b, week)}")
                    continue
                hard["teacher_clashes"].add(f"teacher {teacher_id}: {label(a, week)} <> {label(b, week)}")

    # ── Teacher unavailability, avoid times and meetings ──────────────────
    unavailable: Dict[str, List[Tuple[str, Span]]] = defaultdict(list)
    avoid: Dict[str, List[Tuple[str, Span]]] = defaultdict(list)
    meeting_presence: Dict[str, List[Tuple[str, Span]]] = defaultdict(list)
    for teacher in data.teachers:
        for ts_id in teacher.unavailable_timeslots or []:
            resolved = slot_span(ts_id)
            if resolved:
                unavailable[teacher.id].append(resolved)
        for ts_id in teacher.preferred_avoid_timeslots or []:
            resolved = slot_span(ts_id)
            if resolved:
                avoid[teacher.id].append(resolved)
    for meeting in data.meetings:
        for slot_id in meeting.slot_ids():
            resolved = slot_span(slot_id)
            if not resolved:
                continue
            for assignment in meeting.teacher_assignments:
                meeting_presence[assignment.teacher_id].append(resolved)
                if assignment.mode == "unavailable":
                    unavailable[assignment.teacher_id].append(resolved)
                else:
                    avoid[assignment.teacher_id].append(resolved)

    for idx, week, day, span in entries:
        item = items[idx]
        for teacher_id in _scheduled_item_teacher_ids(item):
            if any(d == day and _overlaps(span, s) for d, s in unavailable.get(teacher_id, [])):
                target = info["fixed_teacher_unavailable"] if is_fixed(item) else hard["teacher_unavailable"]
                target.add(f"{teacher_id}: {label(item, week)}")
            if any(d == day and _overlaps(span, s) for d, s in avoid.get(teacher_id, [])):
                soft["avoid_time_hits"].add(f"{teacher_id}: {label(item, week)}")

    # ── Units, A/B patterns, same-day, doubles ────────────────────────────
    placed_units: Dict[Tuple[str, str], int] = defaultdict(int)
    placements: Dict[Tuple[str, str], List[Tuple[str, Span, int]]] = defaultdict(list)
    for idx, week, day, span in entries:
        item = items[idx]
        placed_units[(item.subject_id, week)] += _units(span)
        placements[(item.subject_id, week)].append((day, span, item.period))
        if not is_block(item):
            timeslot = timeslots_by_id.get(item.timeslot_id)
            if timeslot is not None and span != _timeslot_bounds_minutes(timeslot):
                soft["tails_used"].add(label(item, week))
            if timeslot is not None and timeslot.excluded_from_generation and not is_fixed(item):
                soft["excluded_slot_lessons"].add(label(item, week))

    for subject in data.subjects:
        if subject.id in block_ids:
            continue
        spw = max(0, int(subject.sessions_per_week or 0))
        required = spw * len(weeks)
        extra = len(weeks) if subject.split_lesson else 0
        placed = sum(placed_units.get((subject.id, week), 0) for week in weeks)
        if placed < required:
            hard["missing_units"].add(
                f"{subject.name} [{subject.id}] {','.join(subject.class_ids or [])}: {placed}/{required}",
                required - placed,
            )
        elif placed > required + extra:
            info["excess_units"].add(f"{subject.name} [{subject.id}]: {placed}/{required + extra}", placed - required - extra)
        if extra and placed < required + extra:
            soft["split_lesson_missing"].add(
                f"{subject.name} [{subject.id}]: {placed}/{required + extra}", min(extra, required + extra - placed)
            )

        if alternating:
            signature = {
                week: sorted((day, span) for day, span, _period in placements.get((subject.id, week), []))
                for week in ("A", "B")
            }
            only_a = [p for p in signature["A"] if p not in signature["B"]]
            only_b = [p for p in signature["B"] if p not in signature["A"]]
            singles = len(only_a) + len(only_b)
            weekly_hours = spw + 1 if extra and placed >= required + extra else spw
            if weekly_hours % 2 == 0 and not subject.allow_uneven_weeks:
                if singles:
                    hard["mirror_violations"].add(f"{subject.name} [{subject.id}]: {singles} single-week lessons", singles)
            elif singles > 1:
                hard["odd_pattern_violations"].add(f"{subject.name} [{subject.id}]: {singles} single-week lessons")

        prefers_double = prefers_double_lesson(subject)
        across_lunch = allows_lunch_double(subject)
        for week in weeks:
            per_day: Dict[str, List[int]] = defaultdict(list)
            for day, _span, period in placements.get((subject.id, week), []):
                per_day[day].append(period)
            has_double = False
            for day, periods in per_day.items():
                if len(periods) <= 1:
                    continue
                if prefers_double and len(periods) == 2 and is_double_period_pair(periods[0], periods[1], across_lunch):
                    has_double = True
                    continue
                hard["same_day_violations"].add(f"{subject.name} [{subject.id}] {week} {day}: {len(periods)} lessons")
            if wants_double_lesson(subject) and not has_double:
                soft["missing_double_lessons"].add(f"{subject.name} [{subject.id}] {week}")

    # ── Forced placements ──────────────────────────────────────────────────
    present = {(item.subject_id, item.timeslot_id, week) for item in items for week in item_weeks(item, alternating)}
    for subject in data.subjects:
        if subject.id not in forced_slots:
            continue
        week_types = subject.force_timeslot_week_types or {}
        for ts_id in forced_slots[subject.id]:
            wanted = (week_types.get(ts_id) or subject.force_week_type or "both").strip().upper()
            for week in weeks:
                if alternating and wanted in ("A", "B") and week != wanted:
                    continue
                if (subject.id, ts_id, week) not in present:
                    hard["forced_missing"].add(f"{subject.name} [{subject.id}] {ts_id} {week}")

    # ── Block integrity (informational) ────────────────────────────────────
    block_present = {
        (item.subject_id, (item.day or "").lower(), item.start_time, week)
        for item in items
        if is_block(item)
        for week in item_weeks(item, alternating)
    }
    for block in data.blocks:
        entry_ids = list(dict.fromkeys([e.subject_id for e in block.subject_entries] + list(block.subject_ids or [])))
        for occ in block.occurrences:
            occ_week = (occ.week_type or "both").strip().upper()
            occ_weeks = [w for w in weeks if not alternating or occ_week not in ("A", "B") or w == occ_week]
            for subject_id in entry_ids:
                if subject_id not in subjects_by_id:
                    continue
                for week in occ_weeks:
                    if (subject_id, occ.day.lower(), occ.start_time, week) not in block_present:
                        info["block_items_missing"].add(f"{block.name}: {subject_id} {occ.day} {occ.start_time} {week}")

    # ── Teacher day load and on-site time ──────────────────────────────────
    teacher_day_spans: Dict[Tuple[str, str, str], Set[Span]] = defaultdict(set)
    for idx, week, day, span in entries:
        for teacher_id in _scheduled_item_teacher_ids(items[idx]):
            teacher_day_spans[(teacher_id, week, day)].add(span)
    for (teacher_id, week, day), spans in teacher_day_spans.items():
        excess = len(spans) - MAX_LESSONS_PER_TEACHER_DAY
        if excess > 0:
            soft["teacher_over_3_per_day"].add(f"{teacher_id} {week} {day}: {len(spans)} lessons", excess)

    on_site: Dict[Tuple[str, str, str], List[Span]] = defaultdict(list)
    for (teacher_id, week, day), spans in teacher_day_spans.items():
        on_site[(teacher_id, week, day)].extend(spans)
    for teacher_id, rows in meeting_presence.items():
        for day, span in rows:
            for week in weeks:
                on_site[(teacher_id, week, day)].append(span)
    on_site_week: Dict[Tuple[str, str], int] = defaultdict(int)
    for (teacher_id, week, _day), spans in on_site.items():
        on_site_week[(teacher_id, week)] += max(e for _s, e in spans) - min(s for s, _e in spans)
    total_on_site = 0
    for (teacher_id, week), minutes in sorted(on_site_week.items()):
        total_on_site += minutes
        teacher = teachers_by_id.get(teacher_id)
        if teacher is None:
            continue
        cap = on_site_cap_minutes(teacher)
        if minutes > cap:
            hard["teacher_on_site_over_cap"].add(f"{teacher.name} [{teacher_id}] {week}: {minutes / 60:.1f}h > {cap / 60:.1f}h")

    # ── Class load: A/B difference and gaps ────────────────────────────────
    class_day_spans: Dict[Tuple[str, str, str], List[Span]] = defaultdict(list)
    for idx, week, day, span in entries:
        for class_id in items[idx].class_ids or []:
            class_day_spans[(class_id, week, day)].append(span)

    if alternating:
        for class_obj in data.classes:
            load = {
                week: sum(
                    _union_minutes(spans)
                    for (class_id, w, _day), spans in class_day_spans.items()
                    if class_id == class_obj.id and w == week
                )
                for week in ("A", "B")
            }
            diff_units = abs(load["A"] - load["B"]) // 45
            if diff_units:
                soft["ab_diff_total_units"].add(f"{class_obj.name}: A={load['A']}min B={load['B']}min", diff_units)
            if diff_units > AB_DIFF_LIMIT_UNITS:
                hard["ab_diff_over_limit"].add(f"{class_obj.name}: {diff_units} units")

    for (class_id, week, day), spans in class_day_spans.items():
        candidate_slots = sorted(
            _timeslot_bounds_minutes(ts)
            for ts in data.timeslots
            if (ts.day or "").lower() == day
            and (not ts.excluded_from_generation or class_id in (ts.generation_allowed_class_ids or []))
        )
        occupied = [any(_overlaps(slot, span) for span in spans) for slot in candidate_slots]
        if True not in occupied:
            continue
        first = occupied.index(True)
        last = len(occupied) - 1 - occupied[::-1].index(True)
        gaps = sum(1 for flag in occupied[first:last + 1] if not flag)
        if gaps:
            soft["class_gaps"].add(f"{class_names.get(class_id, class_id)} {week} {day}: {gaps}", gaps)
            soft["class_gaps_weighted"].add(
                f"{class_names.get(class_id, class_id)} {week} {day}",
                gaps * class_year_weight(class_id, class_names.get(class_id, "")),
            )

    # ── Rooms ──────────────────────────────────────────────────────────────
    if has_rooms:
        room_rows: Dict[Tuple[str, str, str], List[Tuple[int, Span]]] = defaultdict(list)
        for idx, week, day, span in entries:
            item = items[idx]
            if not item.room_id:
                hard["items_without_room"].add(label(item, week))
                continue
            room_rows[(item.room_id, week, day)].append((idx, span))
            in_hall = item.room_id in hall_ids
            if (item.subject_id in sports_only) != in_hall:
                hard["sports_hall_misuse"].add(f"{label(item, week)} in {item.room_id}")
        for (room_id, week, _day), rows in room_rows.items():
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    if _overlaps(rows[i][1], rows[j][1]):
                        hard["room_double_bookings"].add(
                            f"{room_id}: {label(items[rows[i][0]], week)} <> {label(items[rows[j][0]], week)}"
                        )

        for meeting in data.meetings:
            if not meeting.room_id or meeting.room_lock != "hard":
                continue
            for slot_id in meeting.slot_ids():
                resolved = slot_span(slot_id)
                if not resolved:
                    continue
                meeting_day, meeting_span = resolved
                for week in weeks:
                    for idx, span in room_rows.get((meeting.room_id, week, meeting_day), []):
                        if _overlaps(span, meeting_span):
                            hard["meeting_room_taken"].add(f"{meeting.name}: {label(items[idx], week)} in {meeting.room_id}")

        for subject in data.subjects:
            preferred = set(subject.preferred_room_ids or [])
            if not preferred:
                continue
            subject_items = [(items[idx], week) for idx, week, _d, _s in entries if items[idx].subject_id == subject.id]
            if subject.room_requirement_mode == "once_per_week":
                for week in weeks:
                    week_items = [item for item, w in subject_items if w == week]
                    if week_items and not any(item.room_id in preferred for item in week_items):
                        soft["preferred_room_once_missing"].add(f"{subject.name} [{subject.id}] {week}")
            else:
                for item, week in subject_items:
                    if item.room_id not in preferred:
                        soft["preferred_room_always_missing"].add(label(item, week))

    # ── Link groups ────────────────────────────────────────────────────────
    members_by_group: Dict[str, List[str]] = defaultdict(list)
    for subject_id, group in link_group_of.items():
        members_by_group[group].append(subject_id)
    for group, members in members_by_group.items():
        if len(members) < 2:
            continue
        signatures = {
            member: sorted(
                (week, day, span)
                for idx, week, day, span in entries
                if items[idx].subject_id == member
            )
            for member in members
        }
        reference = signatures[members[0]]
        for member in members[1:]:
            if signatures[member] != reference:
                hard["link_group_mismatch"].add(f"{group}: {member} differs from {members[0]}")

    hard_dict = {name: counter.as_dict() for name, counter in hard.items()}
    soft_dict = {name: counter.as_dict() for name, counter in soft.items()}
    info_dict = {name: counter.as_dict() for name, counter in info.items()}
    summary: Dict[str, Any] = {
        "items": len(items),
        "missing_units": hard["missing_units"].count,
        "hard_violations": sum(c.count for name, c in hard.items() if name != "missing_units"),
        "teacher_on_site_hours_total": round(total_on_site / 60, 1),
    }
    summary.update({f"hard.{name}": c.count for name, c in hard.items()})
    summary.update({f"soft.{name}": c.count for name, c in soft.items()})
    summary.update({f"info.{name}": c.count for name, c in info.items()})
    return {"summary": summary, "hard": hard_dict, "soft": soft_dict, "info": info_dict}


def format_report(report: Dict[str, Any], show_details: int = 8) -> str:
    lines: List[str] = []
    summary = report["summary"]
    lines.append(
        f"items={summary['items']}  missing_units={summary['missing_units']}  "
        f"hard_violations={summary['hard_violations']}  teacher_on_site_total={summary['teacher_on_site_hours_total']}h"
    )
    for section in ("hard", "soft", "info"):
        lines.append(f"-- {section} --")
        for name, block in report[section].items():
            lines.append(f"  {name}: {block['count']}")
            for detail in block["details"][:show_details]:
                lines.append(f"      {detail}")
    return "\n".join(lines)
