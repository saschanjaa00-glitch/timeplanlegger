"""CP-SAT timetable engine (v2).

Blocks and forced lessons are fixed up front; every other lesson is decided by
one CP-SAT model. The model is solved in two stages: stage A places as many
required hours as possible (45-min tails, then excluded slots, only as last
resort), stage B keeps that result and improves the soft goals.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from ortools.sat.python import cp_model

from . import progress
from .evaluation import block_subject_ids, evaluate_schedule, item_span, item_weeks, missing_units_by_subject
from .models import BlockOccurrence, BlockSubjectEntry, ScheduleRequest, ScheduleResponse, ScheduledItem, Subject, Timeslot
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
    _assign_rooms_to_schedule,
    _block_entry_teacher_ids,
    _compute_allowed_timeslots,
    _compute_allowed_weeks,
    _get_forced_ts_ids,
    _minutes_to_hhmm,
    _solver_log,
    _subject_link_group_id,
    _subject_teacher_ids,
    _timeslot_bounds_minutes,
    _timeslots_overlapping_occurrence,
    _to_minutes,
)

Span = Tuple[int, int]

# Objective weights, highest priority first.
W_SHORTFALL = 100_000_000  # per missing 45-min unit
W_SECONDARY_TEACHER = 20_000_000  # per lesson a non-starred teacher cannot join
W_SPLIT_LESSON = 10_000_000  # per missing 45-min unit of an optional "delingstime"
W_EXCLUDED_SLOT = 5_000_000  # per lesson in a slot marked "excluded from generation" (e.g. meeting time)
W_TAIL = 2_000_000  # per 45-min tail lesson
W_ROOM_ONCE = 300_000  # per subject-week without its once-per-week preferred room
W_MEETING_ROOM = 250_000  # per meeting slot that gives up its soft-locked room
W_AVOID = 200_000  # per lesson in a teacher's avoid time
W_DOUBLE = 60_000  # per subject-week without a wanted double lesson
W_DOUBLE_LUNCH = 35_000  # reward when the only double is across lunch (periods 2+3)
W_TEACHER_DAY = 20_000  # per lesson above the daily limit for a teacher
W_AB_DIFF_PER_MIN = 60  # per minute of A/B load difference for a class
W_CLASS_GAP = 600  # per free slot inside a class day (x year weight)
W_ON_SITE_PER_MIN = 1  # per minute of teacher time on site

PATTERN_WEEKS: Dict[str, Tuple[str, ...]] = {"AB": ("A", "B"), "A": ("A",), "B": ("B",), "base": ("base",)}
POST_PROCESS_RESERVE_SECONDS = 4.0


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


def _workers() -> int:
    env = os.environ.get("CP_SAT_WORKERS")
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    return max(1, min(16, os.cpu_count() or 1))


def _occurrence_weeks(occ: BlockOccurrence, weeks: List[str]) -> List[str]:
    raw = (occ.week_type or "both").strip().upper()
    if raw in ("A", "B") and raw in weeks:
        return [raw]
    return list(weeks)


def _place_block_items(data: ScheduleRequest, weeks: List[str]) -> List[ScheduledItem]:
    """Block lessons are fixed at their occurrences; the first block defined for a class wins."""
    subjects_by_id = {s.id: s for s in data.subjects}
    all_ids = {t.id for t in data.timeslots}
    claimed: Set[Tuple[str, str, str]] = set()
    items: List[ScheduledItem] = []
    for block in data.blocks:
        entries = list(block.subject_entries)
        existing = {e.subject_id for e in entries}
        for subject_id in block.subject_ids or []:
            if subject_id not in existing:
                entries.append(BlockSubjectEntry(subject_id=subject_id))
        for occ in block.occurrences:
            occ_weeks = _occurrence_weeks(occ, weeks)
            overlapping = _timeslots_overlapping_occurrence(occ, data.timeslots) & all_ids
            ordered = sorted((t for t in data.timeslots if t.id in overlapping), key=lambda t: t.period or 0)
            primary = ordered[0] if ordered else None
            primary_id = primary.id if primary else f"{occ.day}-blk-{block.id}"
            primary_period = (primary.period if primary else 0) or 0
            for entry in entries:
                subject = subjects_by_id.get(entry.subject_id)
                if subject is None:
                    continue
                teacher_ids = _block_entry_teacher_ids(entry) or _subject_teacher_ids(subject)
                for week in occ_weeks:
                    eligible = [
                        c for c in block.class_ids or []
                        if not any((c, ts_id, week) in claimed for ts_id in overlapping)
                    ]
                    if not eligible:
                        continue
                    items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=teacher_ids[0] if teacher_ids else "",
                            teacher_ids=teacher_ids,
                            class_ids=eligible,
                            timeslot_id=primary_id,
                            day=occ.day,
                            period=primary_period,
                            start_time=occ.start_time,
                            end_time=occ.end_time,
                            week_type=None if week == "base" else week,
                        )
                    )
            for ts_id in overlapping:
                for week in occ_weeks:
                    for class_id in block.class_ids or []:
                        claimed.add((class_id, ts_id, week))
    return items


@dataclass
class _Option:
    var: Any
    subject_id: str
    ts_id: str
    day: str
    period: int
    span: Span
    pattern: str
    is_tail: bool
    is_excluded: bool
    # Non-starred teacher -> "joins this lesson" literal (None: never free then).
    soft_attend: Dict[str, Any] = field(default_factory=dict)

    @property
    def weeks(self) -> Tuple[str, ...]:
        return PATTERN_WEEKS[self.pattern]

    @property
    def minutes(self) -> int:
        return self.span[1] - self.span[0]

    @property
    def units_per_week(self) -> int:
        return _units(self.span)

    @property
    def is_single(self) -> bool:
        return self.pattern in ("A", "B")


class _Progress(cp_model.CpSolverSolutionCallback):
    def __init__(self, label: str, progress_key: Optional[str] = None) -> None:
        super().__init__()
        self._label = label
        self._progress_key = progress_key
        self._last_log = -10.0
        self.solutions = 0

    def on_solution_callback(self) -> None:
        self.solutions += 1
        progress.report(
            self._progress_key,
            stage=self._label,
            objective=self.objective_value,
            bound=self.best_objective_bound,
            solutions=self.solutions,
        )
        now = self.wall_time
        if now - self._last_log >= 2.0:
            self._last_log = now
            _solver_log(
                f"[V2:{self._label}] t={now:.1f}s solutions={self.solutions} "
                f"objective={self.objective_value:.0f} bound={self.best_objective_bound:.0f}"
            )


class _Engine:
    def __init__(self, data: ScheduleRequest) -> None:
        self.data = data
        self.progress_key = progress.current_key.get()
        self.alternating = bool(data.alternating_weeks_enabled)
        self.weeks: List[str] = ["A", "B"] if self.alternating else ["base"]
        self.patterns: List[str] = ["AB", "A", "B"] if self.alternating else ["base"]
        self.timeslots_by_id: Dict[str, Timeslot] = {t.id: t for t in data.timeslots}
        self.all_ts_ids: Set[str] = set(self.timeslots_by_id)
        self.subjects_by_id: Dict[str, Subject] = {s.id: s for s in data.subjects}
        self.teachers_by_id = {t.id: t for t in data.teachers}
        self.class_names = {c.id: c.name for c in data.classes}
        self.block_ids = block_subject_ids(data)
        self.warnings: List[str] = []

        self.model = cp_model.CpModel()
        self.options: List[_Option] = []
        self.options_by_subject: Dict[str, List[_Option]] = defaultdict(list)
        self.option_vars: Dict[int, Any] = {}
        self.option_by_key: Dict[Tuple[str, str, Span, str], _Option] = {}
        self.required: Dict[str, int] = {}
        # Units of required that are an optional "delingstime" (may be left out).
        self.optional_units: Dict[str, int] = {}
        self.shortfall: Dict[str, Any] = {}
        self.optional_shortfall: Dict[str, Any] = {}
        # (option, room-use literal, preferred rooms, week)
        self.room_once_vars: List[Tuple[_Option, Any, List[str], str]] = []
        # (index into fixed_items, room-use literal, preferred rooms)
        self.fixed_room_vars: List[Tuple[int, Any, List[str]]] = []

        self.block_to_timeslots: Dict[str, Set[str]] = {}
        for block in data.blocks:
            slots: Set[str] = set()
            for occ in block.occurrences:
                slots |= _timeslots_overlapping_occurrence(occ, data.timeslots) & self.all_ts_ids
            if not block.occurrences:
                slots |= set(block.timeslot_ids) & self.all_ts_ids
            self.block_to_timeslots[block.id] = slots

        self.stage_a_terms: List[Tuple[Any, int]] = []
        self.soft_terms: List[Tuple[Any, int]] = []
        self.soft_constant = 0

        self._link_groups()
        self._fixed_items()
        self._availability()

    # ── Setup ──────────────────────────────────────────────────────────────
    def _link_groups(self) -> None:
        groups: Dict[str, List[str]] = defaultdict(list)
        for subject in self.data.subjects:
            group = _subject_link_group_id(subject)
            if (
                group
                and subject.id not in self.block_ids
                and subject.subject_type == "fellesfag"
                and len(subject.class_ids or []) == 1
            ):
                groups[group].append(subject.id)
        self.link_groups = {g: list(dict.fromkeys(m)) for g, m in groups.items() if len(set(m)) >= 2}
        self.link_group_of = {m: g for g, members in self.link_groups.items() for m in members}

    def _fixed_items(self) -> None:
        self.block_items = _place_block_items(self.data, self.weeks)

        forced: Dict[str, List[Tuple[str, Tuple[str, ...]]]] = {}
        for subject in self.data.subjects:
            ts_ids = _get_forced_ts_ids(subject)
            if subject.id in self.block_ids or not (subject.force_place and ts_ids):
                continue
            entries: List[Tuple[str, Tuple[str, ...]]] = []
            for ts_id in ts_ids:
                if ts_id not in self.timeslots_by_id:
                    self.warnings.append(f"{subject.name}: fast tid {ts_id} finnes ikke.")
                    continue
                week_type = (
                    (subject.force_timeslot_week_types or {}).get(ts_id) or subject.force_week_type or "both"
                ).strip().upper()
                weeks = tuple(w for w in self.weeks if not self.alternating or week_type not in ("A", "B") or w == week_type)
                entries.append((ts_id, weeks))
            forced[subject.id] = entries

        # A forced lesson for one member of a link group applies to the whole group.
        for members in self.link_groups.values():
            union: List[Tuple[str, Tuple[str, ...]]] = []
            for member in members:
                for entry in forced.get(member, []):
                    if entry not in union:
                        union.append(entry)
            if union:
                for member in members:
                    forced[member] = list(union)

        self.forced_slots: Dict[str, Set[str]] = {sid: {ts for ts, _ in entries} for sid, entries in forced.items()}
        self.forced_items: List[ScheduledItem] = []
        for subject_id, entries in forced.items():
            subject = self.subjects_by_id[subject_id]
            teacher_ids = _subject_teacher_ids(subject)
            for ts_id, weeks in entries:
                ts = self.timeslots_by_id[ts_id]
                for week in weeks:
                    self.forced_items.append(
                        ScheduledItem(
                            subject_id=subject.id,
                            subject_name=subject.name,
                            teacher_id=teacher_ids[0] if teacher_ids else "",
                            teacher_ids=teacher_ids,
                            class_ids=list(subject.class_ids or []),
                            timeslot_id=ts_id,
                            day=ts.day,
                            period=ts.period,
                            week_type=None if week == "base" else week,
                        )
                    )

        self.fixed_items = self.block_items + self.forced_items

        # Busy times from fixed lessons. Block occurrences make all block classes busy.
        self.fixed_class: Dict[Tuple[str, str, str], List[Span]] = defaultdict(list)
        self.fixed_teacher: Dict[Tuple[str, str, str], List[Span]] = defaultdict(list)
        for block in self.data.blocks:
            teacher_ids: Set[str] = set()
            for entry in block.subject_entries:
                subject = self.subjects_by_id.get(entry.subject_id)
                teacher_ids.update(_block_entry_teacher_ids(entry) or (_subject_teacher_ids(subject) if subject else []))
            for subject_id in block.subject_ids or []:
                subject = self.subjects_by_id.get(subject_id)
                if subject:
                    teacher_ids.update(_subject_teacher_ids(subject))
            for occ in block.occurrences:
                start, end = _to_minutes(occ.start_time), _to_minutes(occ.end_time)
                if start is not None and end is not None and end > start:
                    spans = [(start, end)]
                else:
                    spans = [
                        _timeslot_bounds_minutes(t)
                        for t in self.data.timeslots
                        if t.id in _timeslots_overlapping_occurrence(occ, self.data.timeslots)
                    ]
                day = occ.day.lower()
                for week in _occurrence_weeks(occ, self.weeks):
                    for span in spans:
                        for class_id in block.class_ids or []:
                            self.fixed_class[(class_id, week, day)].append(span)
                        for teacher_id in teacher_ids:
                            self.fixed_teacher[(teacher_id, week, day)].append(span)

        self.fixed_units: Dict[str, int] = defaultdict(int)
        self.fixed_subject_periods: Dict[Tuple[str, str, str], List[int]] = defaultdict(list)
        self.fixed_lesson_spans: Dict[Tuple[str, str, str], Set[Span]] = defaultdict(set)
        warned: Set[Tuple[str, str]] = set()
        for item in self.forced_items:
            span = item_span(item, self.timeslots_by_id)
            day = item.day.lower()
            for week in item_weeks(item, self.alternating):
                for class_id in item.class_ids:
                    if (item.subject_id, item.timeslot_id) not in warned and not self._class_free([class_id], week, day, span):
                        warned.add((item.subject_id, item.timeslot_id))
                        self.warnings.append(
                            f"{item.subject_name} ({self.class_names.get(class_id, class_id)}): fast tid "
                            f"{item.timeslot_id} overlapper en blokk eller annen fast time for klassen."
                        )
            for week in item_weeks(item, self.alternating):
                self.fixed_units[item.subject_id] += _units(span)
                self.fixed_subject_periods[(item.subject_id, week, day)].append(item.period)
                for class_id in item.class_ids:
                    self.fixed_class[(class_id, week, day)].append(span)
                for teacher_id in item.teacher_ids or []:
                    self.fixed_teacher[(teacher_id, week, day)].append(span)
        for item in self.fixed_items:
            span = item_span(item, self.timeslots_by_id)
            for week in item_weeks(item, self.alternating):
                for teacher_id in item.teacher_ids or []:
                    self.fixed_lesson_spans[(teacher_id, week, item.day.lower())].add(span)

    def _slot_span(self, ts_id: str) -> Optional[Tuple[str, Span]]:
        ts = self.timeslots_by_id.get(ts_id)
        if ts is None:
            return None
        return (ts.day or "").lower(), _timeslot_bounds_minutes(ts)

    def _availability(self) -> None:
        self.unavailable: Dict[Tuple[str, str], List[Span]] = defaultdict(list)
        self.avoid: Dict[Tuple[str, str], List[Span]] = defaultdict(list)
        self.meeting_presence: Dict[Tuple[str, str], List[Span]] = defaultdict(list)
        # (meeting name, room id, day, span, soft lock)
        self.meeting_rooms: List[Tuple[str, str, str, Span, bool]] = []
        self.meeting_room_keep: Dict[Tuple[int, str], Any] = {}
        room_ids = {r.id for r in self.data.rooms}
        for teacher in self.data.teachers:
            for ts_id in teacher.unavailable_timeslots or []:
                resolved = self._slot_span(ts_id)
                if resolved:
                    self.unavailable[(teacher.id, resolved[0])].append(resolved[1])
            for ts_id in teacher.preferred_avoid_timeslots or []:
                resolved = self._slot_span(ts_id)
                if resolved:
                    self.avoid[(teacher.id, resolved[0])].append(resolved[1])
        for meeting in self.data.meetings:
            for slot_id in meeting.slot_ids():
                resolved = self._slot_span(slot_id)
                if not resolved:
                    continue
                day, span = resolved
                if meeting.room_id in room_ids:
                    self.meeting_rooms.append((meeting.name, meeting.room_id, day, span, meeting.room_lock == "soft"))
                for assignment in meeting.teacher_assignments:
                    self.meeting_presence[(assignment.teacher_id, day)].append(span)
                    target = self.unavailable if assignment.mode == "unavailable" else self.avoid
                    target[(assignment.teacher_id, day)].append(span)

    def _class_free(self, class_ids: List[str], week: str, day: str, span: Span) -> bool:
        return not any(_overlaps(span, s) for c in class_ids for s in self.fixed_class.get((c, week, day), []))

    def _teacher_free(self, teacher_ids: List[str], week: str, day: str, span: Span) -> bool:
        for teacher_id in teacher_ids:
            if any(_overlaps(span, s) for s in self.fixed_teacher.get((teacher_id, week, day), [])):
                return False
            if any(_overlaps(span, s) for s in self.unavailable.get((teacher_id, day), [])):
                return False
        return True

    # ── Options (placement variables) ──────────────────────────────────────
    @staticmethod
    def _hard_teacher_ids(subject: Subject) -> List[str]:
        """Teachers that must be free: only the starred one when a subject has several."""
        teacher_ids = _subject_teacher_ids(subject)
        primary = subject.primary_teacher_id
        if primary and primary in teacher_ids and len(teacher_ids) > 1:
            return [primary]
        return teacher_ids

    def _soft_teacher_ids(self, subject: Subject) -> List[str]:
        hard = set(self._hard_teacher_ids(subject))
        return [t for t in _subject_teacher_ids(subject) if t not in hard]

    def _candidates(self, subject: Subject) -> Dict[Tuple[str, Span, str], Tuple[bool, bool]]:
        """Return {(ts_id, span, pattern): (is_tail, is_excluded)} for one subject."""
        allowed = _compute_allowed_timeslots(subject, self.all_ts_ids, self.block_to_timeslots, self.timeslots_by_id)
        allowed -= self.forced_slots.get(subject.id, set())
        allowed_weeks = _compute_allowed_weeks(
            subject, self.alternating, {b.id: b for b in self.data.blocks}, defaultdict(set)
        )
        class_ids = list(subject.class_ids or [])
        teacher_ids = self._hard_teacher_ids(subject)
        single_allowed = self.alternating and (
            self.required[subject.id] % 4 != 0
            or (self.required[subject.id] - self.optional_units.get(subject.id, 0)) % 4 != 0
            or subject.allow_uneven_weeks
        )

        def free(pattern: str, day: str, span: Span) -> bool:
            return all(
                self._class_free(class_ids, week, day, span) and self._teacher_free(teacher_ids, week, day, span)
                for week in PATTERN_WEEKS[pattern]
            )

        result: Dict[Tuple[str, Span, str], Tuple[bool, bool]] = {}
        for ts_id in sorted(allowed):
            ts = self.timeslots_by_id[ts_id]
            day = (ts.day or "").lower()
            full = _timeslot_bounds_minutes(ts)
            excluded = bool(ts.excluded_from_generation)
            for pattern in self.patterns:
                if not set(PATTERN_WEEKS[pattern]) <= set(allowed_weeks):
                    continue
                if pattern in ("A", "B") and not single_allowed:
                    continue
                if free(pattern, day, full):
                    result[(ts_id, full, pattern)] = (False, excluded)
                    continue
                # Last 45 minutes of a slot whose start is taken by a block or fixed lesson.
                if pattern in ("A", "B") or _units(full) < 2:
                    continue
                tail = (full[1] - 45, full[1])
                if free(pattern, day, tail):
                    result[(ts_id, tail, pattern)] = (True, excluded)
        return result

    def _build_options(self) -> None:
        for subject in self.data.subjects:
            if subject.id in self.block_ids:
                continue
            total = max(0, int(subject.sessions_per_week or 0)) * len(self.weeks)
            remaining = total - self.fixed_units.get(subject.id, 0)
            if remaining < 0:
                self.warnings.append(f"{subject.name}: faste timer gir mer enn {subject.sessions_per_week}x45 per uke.")
            extra = len(self.weeks) if subject.split_lesson else 0
            self.required[subject.id] = max(0, remaining + extra)
            self.optional_units[subject.id] = min(extra, self.required[subject.id])

        candidates: Dict[str, Dict[Tuple[str, Span, str], Tuple[bool, bool]]] = {}
        for subject_id, required in self.required.items():
            if required > 0:
                candidates[subject_id] = self._candidates(self.subjects_by_id[subject_id])

        shared_vars: Dict[Tuple[str, Tuple[str, Span, str]], Any] = {}
        for group, members in self.link_groups.items():
            active = [m for m in members if m in candidates]
            if len(active) < 2:
                continue
            common = set(candidates[active[0]])
            for member in active[1:]:
                common &= set(candidates[member])
            for member in active:
                candidates[member] = {k: v for k, v in candidates[member].items() if k in common}
            for key in common:
                shared_vars[(group, key)] = self.model.new_bool_var(f"x_{group}_{key[0]}_{key[1][0]}_{key[2]}")

        for subject_id, subject_candidates in candidates.items():
            subject = self.subjects_by_id[subject_id]
            group = self.link_group_of.get(subject_id)
            for key, (is_tail, is_excluded) in sorted(subject_candidates.items()):
                ts_id, span, pattern = key
                var = shared_vars.get((group, key)) if group else None
                if var is None:
                    var = self.model.new_bool_var(f"x_{subject_id}_{ts_id}_{span[0]}_{pattern}")
                ts = self.timeslots_by_id[ts_id]
                option = _Option(
                    var=var,
                    subject_id=subject_id,
                    ts_id=ts_id,
                    day=(ts.day or "").lower(),
                    period=ts.period,
                    span=span,
                    pattern=pattern,
                    is_tail=is_tail,
                    is_excluded=is_excluded,
                )
                self.options.append(option)
                self.options_by_subject[subject_id].append(option)
                self.option_vars[var.index] = var
                self.option_by_key[(subject_id, ts_id, span, pattern)] = option
            if not subject_candidates:
                self.warnings.append(f"{subject.name} ({', '.join(subject.class_ids or [])}): ingen ledige tider.")

    # ── Hard rules ─────────────────────────────────────────────────────────
    def _add_cells(self, rows: List[Tuple[Any, Span]], fixed: List[Span], capacity: int) -> None:
        """At any moment, at most `capacity` of rows (plus fixed spans) may be running."""
        if not rows:
            return
        bounds = sorted({p for _, s in rows for p in s} | {p for s in fixed for p in s})
        seen: Set[Tuple[int, ...]] = set()
        for lo, hi in zip(bounds, bounds[1:]):
            covering = [v for v, s in rows if s[0] <= lo and s[1] >= hi]
            if not covering:
                continue
            allowed = max(0, capacity - sum(1 for s in fixed if s[0] <= lo and s[1] >= hi))
            if len(covering) <= allowed:
                continue
            key = tuple(sorted(v.index for v in covering)) + (allowed,)
            if key in seen:
                continue
            seen.add(key)
            self.model.add(cp_model.LinearExpr.sum(covering) <= allowed)

    @staticmethod
    def _dedupe(rows: List[Tuple[Any, Span]]) -> List[Tuple[Any, Span]]:
        seen: Set[int] = set()
        result = []
        for var, span in rows:
            if var.index not in seen:
                seen.add(var.index)
                result.append((var, span))
        return result

    def _add_subject_rules(self) -> None:
        for subject_id, required in self.required.items():
            options = self.options_by_subject.get(subject_id, [])
            if required <= 0:
                continue
            subject = self.subjects_by_id[subject_id]
            optional = self.optional_units.get(subject_id, 0)
            shortfall = self.model.new_int_var(0, required - optional, f"short_{subject_id}")
            self.shortfall[subject_id] = shortfall
            short_vars = [shortfall]
            if optional:
                optional_short = self.model.new_int_var(0, optional, f"short_extra_{subject_id}")
                self.optional_shortfall[subject_id] = optional_short
                short_vars.append(optional_short)
            self.model.add(
                cp_model.LinearExpr.weighted_sum(
                    [o.var for o in options] + short_vars,
                    [o.units_per_week * len(o.weeks) for o in options] + [1] * len(short_vars),
                )
                == required
            )

            by_slot: Dict[str, List[Any]] = defaultdict(list)
            for option in options:
                by_slot[option.ts_id].append(option.var)
            for vars_at_slot in by_slot.values():
                if len(vars_at_slot) > 1:
                    self.model.add_at_most_one(vars_at_slot)

            singles = [o.var for o in options if o.is_single]
            if singles:
                self.model.add(cp_model.LinearExpr.sum(singles) <= 1)
                # Without its delingstime, an even subject must be the same in both weeks.
                if optional and (required - optional) % 4 == 0 and not subject.allow_uneven_weeks:
                    extra_missing = self.model.new_bool_var(f"extra_missing_{subject_id}")
                    self.model.add(self.optional_shortfall[subject_id] <= optional * extra_missing)
                    self.model.add(cp_model.LinearExpr.sum(singles) == 0).only_enforce_if(extra_missing)

            wants_double = prefers_double_lesson(subject)
            across_lunch = allows_lunch_double(subject)
            for week in self.weeks:
                by_day: Dict[str, List[_Option]] = defaultdict(list)
                for option in options:
                    if week in option.weeks:
                        by_day[option.day].append(option)
                for day, day_options in by_day.items():
                    fixed_periods = self.fixed_subject_periods.get((subject_id, week, day), [])
                    day_vars = [o.var for o in day_options]
                    if not wants_double:
                        self.model.add(cp_model.LinearExpr.sum(day_vars) <= max(0, 1 - len(fixed_periods)))
                        continue
                    self.model.add(cp_model.LinearExpr.sum(day_vars) <= max(0, 2 - len(fixed_periods)))
                    for option in day_options:
                        if any(not is_double_period_pair(p, option.period, across_lunch) for p in fixed_periods):
                            self.model.add(option.var == 0)
                    for i, first in enumerate(day_options):
                        for second in day_options[i + 1:]:
                            if first.ts_id != second.ts_id and not is_double_period_pair(
                                first.period, second.period, across_lunch
                            ):
                                self.model.add(first.var + second.var <= 1)

    def _options_for(self, subject_ids: Set[str], week: str, day: str) -> List[_Option]:
        return [
            o for sid in subject_ids for o in self.options_by_subject.get(sid, [])
            if week in o.weeks and o.day == day
        ]

    def _days(self) -> List[str]:
        return sorted({(t.day or "").lower() for t in self.data.timeslots})

    def _add_secondary_teachers(self) -> None:
        """A non-starred teacher joins a lesson only when free; leaving them out is allowed but costly."""
        attend_vars: Dict[Tuple[int, str], Any] = {}
        for option in self.options:
            subject = self.subjects_by_id[option.subject_id]
            for teacher_id in self._soft_teacher_ids(subject):
                lessons = len(option.weeks)
                self.stage_a_terms.append((option.var, W_SECONDARY_TEACHER * lessons))
                if not all(self._teacher_free([teacher_id], week, option.day, option.span) for week in option.weeks):
                    option.soft_attend[teacher_id] = None
                    continue
                # Linked subjects share one lesson variable, so they share the teacher's literal too.
                key = (option.var.index, teacher_id)
                if key not in attend_vars:
                    attend = self.model.new_bool_var(f"with_{teacher_id}_{option.var.index}")
                    self.model.add(attend <= option.var)
                    attend_vars[key] = attend
                option.soft_attend[teacher_id] = attend_vars[key]
                self.stage_a_terms.append((attend_vars[key], -W_SECONDARY_TEACHER * lessons))

    def _teacher_rows(self, teacher_id: str, week: str, day: str) -> List[Tuple[Any, Span]]:
        """Lessons that occupy this teacher; as a non-starred teacher only when they join."""
        rows: List[Tuple[Any, Span]] = []
        for option in self._options_for(self.subjects_by_teacher.get(teacher_id, set()), week, day):
            if teacher_id not in option.soft_attend:
                rows.append((option.var, option.span))
            elif option.soft_attend[teacher_id] is not None:
                rows.append((option.soft_attend[teacher_id], option.span))
        return self._dedupe(rows)

    def _add_clash_rules(self) -> None:
        subjects_by_class: Dict[str, Set[str]] = defaultdict(set)
        subjects_by_teacher: Dict[str, Set[str]] = defaultdict(set)
        for subject_id in self.options_by_subject:
            subject = self.subjects_by_id[subject_id]
            for class_id in subject.class_ids or []:
                subjects_by_class[class_id].add(subject_id)
            for teacher_id in _subject_teacher_ids(subject):
                subjects_by_teacher[teacher_id].add(subject_id)
        self.subjects_by_class = subjects_by_class
        self.subjects_by_teacher = subjects_by_teacher

        for week in self.weeks:
            for day in self._days():
                for subject_ids in subjects_by_class.values():
                    rows = self._dedupe([(o.var, o.span) for o in self._options_for(subject_ids, week, day)])
                    self._add_cells(rows, [], 1)
                for teacher_id in subjects_by_teacher:
                    self._add_cells(self._teacher_rows(teacher_id, week, day), [], 1)

    def _add_teacher_time_rules(self) -> None:
        """Hard cap on time on site per week, plus soft goals for day load and compactness."""
        for teacher_id in self.subjects_by_teacher:
            teacher = self.teachers_by_id.get(teacher_id)
            for week in self.weeks:
                span_vars: List[Any] = []
                constant = 0
                fixed_total = 0
                for day in self._days():
                    rows = self._teacher_rows(teacher_id, week, day)
                    fixed = list(self.fixed_teacher.get((teacher_id, week, day), []))
                    fixed += self.meeting_presence.get((teacher_id, day), [])
                    if fixed:
                        fixed_total += max(e for _, e in fixed) - min(s for s, _ in fixed)
                    lessons = self.fixed_lesson_spans.get((teacher_id, week, day), set())
                    if len(rows) + len(lessons) > MAX_LESSONS_PER_TEACHER_DAY and rows:
                        excess = self.model.new_int_var(0, len(rows) + len(lessons), f"tday_{teacher_id}_{week}_{day}")
                        self.model.add(
                            excess >= cp_model.LinearExpr.sum([v for v, _ in rows]) + len(lessons) - MAX_LESSONS_PER_TEACHER_DAY
                        )
                        self.soft_terms.append((excess, W_TEACHER_DAY))
                    if not rows:
                        if fixed:
                            constant += max(e for _, e in fixed) - min(s for s, _ in fixed)
                        continue
                    starts = [s for _, (s, _e) in rows] + [s for s, _ in fixed]
                    ends = [e for _, (_s, e) in rows] + [e for _, e in fixed]
                    first = self.model.new_int_var(min(starts), max(starts), f"first_{teacher_id}_{week}_{day}")
                    last = self.model.new_int_var(min(ends), max(ends), f"last_{teacher_id}_{week}_{day}")
                    span_var = self.model.new_int_var(0, max(ends) - min(starts), f"onsite_{teacher_id}_{week}_{day}")
                    for var, (start, end) in rows:
                        self.model.add(first <= start).only_enforce_if(var)
                        self.model.add(last >= end).only_enforce_if(var)
                    for start, end in fixed:
                        self.model.add(first <= start)
                        self.model.add(last >= end)
                    if fixed:
                        self.model.add(span_var >= last - first)
                    else:
                        present = self.model.new_bool_var(f"present_{teacher_id}_{week}_{day}")
                        for var, _ in rows:
                            self.model.add_implication(var, present)
                        self.model.add(span_var >= last - first).only_enforce_if(present)
                    span_vars.append(span_var)
                    self.soft_terms.append((span_var, W_ON_SITE_PER_MIN))
                if teacher is None:
                    continue
                cap = on_site_cap_minutes(teacher)
                if fixed_total > cap:
                    self.warnings.append(
                        f"{teacher.name}: faste timer og møter gir allerede {fixed_total / 60:.1f} t på skolen"
                        f"{'' if week == 'base' else ' i uke ' + week} (grense {cap / 60:.1f} t)."
                    )
                    cap = fixed_total
                if span_vars:
                    self.model.add(cp_model.LinearExpr.sum(span_vars) + constant <= cap)

    def _add_room_rules(self) -> None:
        sports_only: Dict[str, frozenset] = {}
        for hall in self.data.sports_halls:
            for subject_id in hall.allowed_subject_ids:
                sports_only[subject_id] = sports_only.get(subject_id, frozenset()) | {hall.id}
        fixed_by_week_day: Dict[Tuple[str, str], List[Tuple[str, Span]]] = defaultdict(list)
        for item in self.fixed_items:
            span = item_span(item, self.timeslots_by_id)
            for week in item_weeks(item, self.alternating):
                fixed_by_week_day[(week, item.day.lower())].append((item.subject_id, span))

        all_halls = frozenset(h.id for h in self.data.sports_halls)
        hall_sets = set(sports_only.values()) | ({all_halls} if all_halls else set())
        regular_rooms = len(self.data.rooms)

        # Meeting rooms: hard locks take the room; soft locks keep it unless lessons need it.
        meeting_fixed: Dict[Tuple[str, str], List[Tuple[str, Span]]] = defaultdict(list)
        meeting_rows: Dict[Tuple[str, str], List[Tuple[str, Any, Span]]] = defaultdict(list)
        for index, (_name, room_id, day, span, soft) in enumerate(self.meeting_rooms):
            for week in self.weeks:
                if not soft:
                    meeting_fixed[(week, day)].append((room_id, span))
                    continue
                keep = self.model.new_bool_var(f"meeting_room_{index}_{week}")
                self.meeting_room_keep[(index, week)] = keep
                meeting_rows[(week, day)].append((room_id, keep, span))
                self.soft_terms.append((keep, -W_MEETING_ROOM))
                self.soft_constant += W_MEETING_ROOM

        for week in self.weeks:
            for day in self._days():
                day_options = [o for o in self.options if week in o.weeks and o.day == day]
                fixed = fixed_by_week_day.get((week, day), [])
                for hall_set in hall_sets:
                    members = {sid for sid, halls in sports_only.items() if halls <= hall_set}
                    rows = [(o.var, o.span) for o in day_options if o.subject_id in members]
                    self._add_cells(rows, [s for sid, s in fixed if sid in members], len(hall_set))
                if regular_rooms:
                    rows = [(o.var, o.span) for o in day_options if o.subject_id not in sports_only]
                    rows += [(keep, span) for _room, keep, span in meeting_rows.get((week, day), [])]
                    fixed_spans = [s for sid, s in fixed if sid not in sports_only]
                    fixed_spans += [span for _room, span in meeting_fixed.get((week, day), [])]
                    self._add_cells(rows, fixed_spans, regular_rooms)

        # Once-per-week preferred rooms: pick one lesson per week that gets the room.
        room_ids = {r.id for r in self.data.rooms}
        users_by_room_set: Dict[frozenset, List[Tuple[str, Span, Any, str]]] = defaultdict(list)
        always_fixed: Dict[frozenset, List[Tuple[str, str, Span]]] = defaultdict(list)
        for subject in self.data.subjects:
            preferred = frozenset(r for r in subject.preferred_room_ids or [] if r in room_ids)
            if not preferred:
                continue
            fixed_indexes = [i for i, item in enumerate(self.fixed_items) if item.subject_id == subject.id]
            if subject.room_requirement_mode == "always":
                for index in fixed_indexes:
                    item = self.fixed_items[index]
                    span = item_span(item, self.timeslots_by_id)
                    for week in item_weeks(item, self.alternating):
                        always_fixed[preferred].append((week, item.day.lower(), span))
                continue
            options = self.options_by_subject.get(subject.id, [])
            for week in self.weeks:
                week_vars = []
                for option in options:
                    if week not in option.weeks:
                        continue
                    use = self.model.new_bool_var(f"room_{subject.id}_{option.ts_id}_{option.pattern}_{week}")
                    self.model.add_implication(use, option.var)
                    week_vars.append(use)
                    users_by_room_set[preferred].append((option.day, option.span, use, week))
                    self.room_once_vars.append((option, use, sorted(preferred), week))
                for index in fixed_indexes:
                    item = self.fixed_items[index]
                    if week not in item_weeks(item, self.alternating):
                        continue
                    use = self.model.new_bool_var(f"room_fixed_{subject.id}_{index}_{week}")
                    week_vars.append(use)
                    users_by_room_set[preferred].append((item.day.lower(), item_span(item, self.timeslots_by_id), use, week))
                    self.fixed_room_vars.append((index, use, sorted(preferred)))
                if not week_vars:
                    continue
                miss = self.model.new_bool_var(f"room_miss_{subject.id}_{week}")
                self.model.add(cp_model.LinearExpr.sum(week_vars) + miss >= 1)
                self.soft_terms.append((miss, W_ROOM_ONCE))
        for room_set, users in users_by_room_set.items():
            for week in self.weeks:
                for day in self._days():
                    rows = [(use, span) for d, span, use, w in users if w == week and d == day]
                    rows += [(keep, span) for room, keep, span in meeting_rows.get((week, day), []) if room in room_set]
                    fixed = [s for w, d, s in always_fixed.get(room_set, []) if w == week and d == day]
                    fixed += [span for room, span in meeting_fixed.get((week, day), []) if room in room_set]
                    self._add_cells(rows, fixed, len(room_set))

    def _add_ab_rules(self) -> None:
        if not self.alternating:
            return
        fixed_spans: Dict[Tuple[str, str, str], List[Span]] = defaultdict(list)
        for item in self.fixed_items:
            span = item_span(item, self.timeslots_by_id)
            for week in item_weeks(item, True):
                for class_id in item.class_ids:
                    fixed_spans[(class_id, week, item.day.lower())].append(span)
        limit = AB_DIFF_LIMIT_UNITS * 45
        for class_obj in self.data.classes:
            fixed_diff = sum(
                _union_minutes(fixed_spans.get((class_obj.id, "A", day), []))
                - _union_minutes(fixed_spans.get((class_obj.id, "B", day), []))
                for day in self._days()
            )
            singles: Dict[int, Tuple[Any, int]] = {}
            for subject_id in self.subjects_by_class.get(class_obj.id, set()):
                for option in self.options_by_subject.get(subject_id, []):
                    if option.is_single:
                        sign = 1 if option.pattern == "A" else -1
                        singles[option.var.index] = (option.var, sign * option.minutes)
            bound = abs(fixed_diff) + sum(abs(m) for _, m in singles.values())
            if bound == 0:
                continue
            diff = self.model.new_int_var(-bound, bound, f"abdiff_{class_obj.id}")
            self.model.add(
                diff
                == fixed_diff
                + cp_model.LinearExpr.weighted_sum([v for v, _ in singles.values()], [m for _, m in singles.values()])
            )
            abs_diff = self.model.new_int_var(0, bound, f"abs_abdiff_{class_obj.id}")
            self.model.add_abs_equality(abs_diff, diff)
            if abs(fixed_diff) > limit:
                self.warnings.append(
                    f"{class_obj.name}: blokker/faste timer gir allerede {abs(fixed_diff)} min forskjell mellom uke A og B."
                )
            self.model.add(abs_diff <= max(limit, abs(fixed_diff)))
            self.soft_terms.append((abs_diff, W_AB_DIFF_PER_MIN))

    # ── Soft goals ─────────────────────────────────────────────────────────
    def _add_soft_goals(self) -> None:
        for option in self.options:
            lessons = len(option.weeks)
            if option.is_tail:
                self.stage_a_terms.append((option.var, W_TAIL * lessons))
            if option.is_excluded:
                self.stage_a_terms.append((option.var, W_EXCLUDED_SLOT * lessons))
        for subject_id, shortfall in self.shortfall.items():
            self.stage_a_terms.append((shortfall, W_SHORTFALL))
        for subject_id, optional_short in self.optional_shortfall.items():
            self.stage_a_terms.append((optional_short, W_SPLIT_LESSON))

        avoid_seen: Set[Tuple[str, int]] = set()
        for option in self.options:
            subject = self.subjects_by_id[option.subject_id]
            for teacher_id in _subject_teacher_ids(subject):
                var = option.soft_attend[teacher_id] if teacher_id in option.soft_attend else option.var
                if var is None or (teacher_id, var.index) in avoid_seen:
                    continue
                if any(_overlaps(option.span, s) for s in self.avoid.get((teacher_id, option.day), [])):
                    avoid_seen.add((teacher_id, var.index))
                    self.soft_terms.append((var, W_AVOID * len(option.weeks)))

        for subject_id, options in self.options_by_subject.items():
            subject = self.subjects_by_id[subject_id]
            if not wants_double_lesson(subject):
                continue
            across_lunch = allows_lunch_double(subject)
            for week in self.weeks:
                at_slot: Dict[str, List[Any]] = defaultdict(list)
                period_day: Dict[str, Tuple[str, int]] = {}
                for option in options:
                    if week in option.weeks:
                        at_slot[option.ts_id].append(option.var)
                        period_day[option.ts_id] = (option.day, option.period)
                pair_vars = []
                good_pair_vars = []
                slot_ids = sorted(at_slot)
                for i, first in enumerate(slot_ids):
                    for second in slot_ids[i + 1:]:
                        (day_a, period_a), (day_b, period_b) = period_day[first], period_day[second]
                        if day_a != day_b or not is_double_period_pair(period_a, period_b, across_lunch):
                            continue
                        pair = self.model.new_bool_var(f"double_{subject_id}_{week}_{first}_{second}")
                        self.model.add(pair <= cp_model.LinearExpr.sum(at_slot[first]))
                        self.model.add(pair <= cp_model.LinearExpr.sum(at_slot[second]))
                        pair_vars.append(pair)
                        if is_double_period_pair(period_a, period_b):
                            good_pair_vars.append(pair)
                if not pair_vars:
                    continue
                has_double = self.model.new_bool_var(f"has_double_{subject_id}_{week}")
                self.model.add(has_double <= cp_model.LinearExpr.sum(pair_vars))
                self.soft_constant += W_DOUBLE
                if len(good_pair_vars) == len(pair_vars):
                    self.soft_terms.append((has_double, -W_DOUBLE))
                    continue
                # A double across lunch earns less than one in periods 1+2 or 3+4.
                self.soft_terms.append((has_double, -W_DOUBLE_LUNCH))
                if good_pair_vars:
                    has_good = self.model.new_bool_var(f"has_good_double_{subject_id}_{week}")
                    self.model.add(has_good <= cp_model.LinearExpr.sum(good_pair_vars))
                    self.model.add(has_good <= has_double)
                    self.soft_terms.append((has_good, -(W_DOUBLE - W_DOUBLE_LUNCH)))

        self._add_class_gaps()

    def _add_class_gaps(self) -> None:
        fixed_spans: Dict[Tuple[str, str, str], List[Span]] = defaultdict(list)
        for item in self.fixed_items:
            span = item_span(item, self.timeslots_by_id)
            for week in item_weeks(item, self.alternating):
                for class_id in item.class_ids:
                    fixed_spans[(class_id, week, item.day.lower())].append(span)
        for class_obj in self.data.classes:
            class_id = class_obj.id
            weight = W_CLASS_GAP * class_year_weight(class_id, class_obj.name)
            subject_ids = self.subjects_by_class.get(class_id, set())
            for week in self.weeks:
                for day in self._days():
                    slots = sorted(
                        _timeslot_bounds_minutes(t)
                        for t in self.data.timeslots
                        if (t.day or "").lower() == day
                        and (not t.excluded_from_generation or class_id in (t.generation_allowed_class_ids or []))
                    )
                    if len(slots) < 3:
                        continue
                    day_options = self._dedupe([(o.var, o.span) for o in self._options_for(subject_ids, week, day)])
                    fixed = fixed_spans.get((class_id, week, day), [])
                    occupancy: List[Any] = []
                    for slot in slots:
                        if any(_overlaps(slot, s) for s in fixed):
                            occupancy.append(1)
                            continue
                        covering = [v for v, s in day_options if _overlaps(slot, s)]
                        if not covering:
                            occupancy.append(0)
                            continue
                        occ = self.model.new_bool_var(f"occ_{class_id}_{week}_{day}_{slot[0]}")
                        self.model.add_max_equality(occ, covering)
                        occupancy.append(occ)
                    if all(isinstance(o, int) for o in occupancy):
                        continue
                    for i in range(1, len(slots) - 1):
                        if isinstance(occupancy[i], int) and occupancy[i] == 1:
                            continue
                        before = self._or(occupancy[:i], f"before_{class_id}_{week}_{day}_{i}")
                        after = self._or(occupancy[i + 1:], f"after_{class_id}_{week}_{day}_{i}")
                        if isinstance(before, int) and before == 0 or isinstance(after, int) and after == 0:
                            continue
                        gap = self.model.new_bool_var(f"gap_{class_id}_{week}_{day}_{i}")
                        self.model.add(gap >= before + after - occupancy[i] - 1)
                        self.soft_terms.append((gap, weight))

    def _or(self, values: List[Any], name: str) -> Any:
        if any(isinstance(v, int) and v == 1 for v in values):
            return 1
        variables = [v for v in values if not isinstance(v, int)]
        if not variables:
            return 0
        if len(variables) == 1:
            return variables[0]
        result = self.model.new_bool_var(name)
        self.model.add_max_equality(result, variables)
        return result

    # ── Solving ────────────────────────────────────────────────────────────
    def build(self) -> None:
        self._build_options()
        self._add_secondary_teachers()
        self._add_subject_rules()
        self._add_clash_rules()
        self._add_teacher_time_rules()
        self._add_room_rules()
        self._add_ab_rules()
        self._add_soft_goals()

    def _objective(self, terms: List[Tuple[Any, int]]) -> Any:
        return cp_model.LinearExpr.weighted_sum([t for t, _ in terms], [w for _, w in terms])

    def _hint_from_schedule(self, items: List[ScheduledItem]) -> Dict[int, int]:
        weeks_by_key: Dict[Tuple[str, str, Span], Set[str]] = defaultdict(set)
        rooms: Dict[Tuple[str, str, Span, str], str] = {}
        for item in items:
            span = item_span(item, self.timeslots_by_id)
            for week in item_weeks(item, self.alternating):
                if item.room_id:
                    rooms[(item.subject_id, item.timeslot_id, span, week)] = item.room_id
            if item.subject_id in self.options_by_subject:
                weeks_by_key[(item.subject_id, item.timeslot_id, span)].update(item_weeks(item, self.alternating))
        hint = {index: 0 for index in self.option_vars}
        for (subject_id, ts_id, span), weeks in weeks_by_key.items():
            if not self.alternating:
                pattern = "base"
            elif weeks >= {"A", "B"}:
                pattern = "AB"
            else:
                pattern = next(iter(weeks))
            option = self.option_by_key.get((subject_id, ts_id, span, pattern))
            if option is not None:
                hint[option.var.index] = 1
        for option, use, preferred, week in self.room_once_vars:
            room = rooms.get((option.subject_id, option.ts_id, option.span, week))
            hint[use.index] = int(hint[option.var.index] == 1 and room in preferred)
        for index, use, preferred in self.fixed_room_vars:
            item = self.fixed_items[index]
            span = item_span(item, self.timeslots_by_id)
            room = rooms.get((item.subject_id, item.timeslot_id, span, item.week_type or "base"))
            hint[use.index] = int(room in preferred)
        return hint

    def _complete_hint(self, decisions: Dict[int, int], workers: int) -> Optional[List[int]]:
        """Values for every model variable given the placement decisions (None if they break a rule)."""
        model = self.model.clone()
        for index, value in decisions.items():
            model.add(model.get_int_var_from_proto_index(index) == value)
        terms = self.stage_a_terms + self.soft_terms
        model.minimize(
            cp_model.LinearExpr.weighted_sum(
                [model.get_int_var_from_proto_index(t.index) for t, _ in terms], [w for _, w in terms]
            )
        )
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 15.0
        solver.parameters.num_workers = workers
        status = solver.solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return None
        return list(solver.response_proto.solution)

    def solve(self, deadline: float) -> Dict[str, Any]:
        workers = _workers()
        stats: Dict[str, Any] = {"workers": workers, "stages": []}
        decision_vars = (
            list(self.option_vars.values())
            + [use for _, use, _, _ in self.room_once_vars]
            + [use for _, use, _ in self.fixed_room_vars]
            + [v for o in self.options for v in o.soft_attend.values() if v is not None]
            + list(self.meeting_room_keep.values())
        )

        # CP-SAT only reliably starts from a hint that covers every variable.
        warm: Optional[List[int]] = None
        if self.data.warm_start_schedule:
            decisions = self._hint_from_schedule(self.data.warm_start_schedule)
            warm = self._complete_hint(decisions, workers)
            stats["warm_start"] = "used" if warm is not None else "rejected (breaks a rule with current data)"

        def run(label: str, terms: List[Tuple[Any, int]], limit: float, full_hint: Optional[List[int]]):
            self.model.minimize(self._objective(terms))
            self.model.clear_hints()
            if full_hint:
                for index, value in enumerate(full_hint):
                    self.model.add_hint(self.model.get_int_var_from_proto_index(index), value)
            solver = cp_model.CpSolver()
            solver.parameters.max_time_in_seconds = max(1.0, limit)
            solver.parameters.num_workers = workers
            tracker = _Progress(label, self.progress_key)
            status = solver.solve(self.model, tracker)
            found = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
            stage = {
                "stage": label,
                "status": solver.status_name(status),
                "seconds": round(solver.wall_time, 1),
                "objective": solver.objective_value if found else None,
                "bound": solver.best_objective_bound if found else None,
                "solutions": tracker.solutions,
            }
            stats["stages"].append(stage)
            _solver_log(f"[V2:{label}] done {stage}")
            if not found:
                return status, None
            return status, list(solver.response_proto.solution)

        remaining = deadline - time.monotonic() - POST_PROCESS_RESERVE_SECONDS
        stage_a_limit = max(5.0, remaining * 0.4)
        status_a, solution = run("A", self.stage_a_terms, stage_a_limit, warm)
        stats["shortfall_proven"] = status_a == cp_model.OPTIMAL
        stats["fully_optimal"] = False
        if solution is None:
            return {"values": None, "stats": stats}
        shortfall_a = sum(solution[v.index] for v in self.shortfall.values())
        stats["shortfall_after_a"] = shortfall_a

        remaining = deadline - time.monotonic() - POST_PROCESS_RESERVE_SECONDS
        if remaining >= 2.0:
            if self.shortfall:
                self.model.add(cp_model.LinearExpr.sum(list(self.shortfall.values())) <= shortfall_a)
            # Continue from the previous result unless stage A found something better
            # (e.g. a delingstime that fits after a teacher swap).
            hint_b = solution
            if warm is not None:
                def stage_a_cost(vector: List[int]) -> int:
                    return sum(vector[t.index] * w for t, w in self.stage_a_terms)

                if stage_a_cost(warm) <= stage_a_cost(solution):
                    hint_b = warm
                    stats["continued_from_warm_start"] = True
            status_b, solution_b = run("B", self.stage_a_terms + self.soft_terms, remaining, hint_b)
            if solution_b is not None:
                solution = solution_b
            if status_b == cp_model.OPTIMAL:
                stats["shortfall_proven"] = True
                stats["fully_optimal"] = True
        values = {var.index: solution[var.index] for var in decision_vars}
        return {"values": values, "stats": stats}

    def solve_placement(self, limit: float) -> Optional[Dict[str, Any]]:
        """Stage A only (most hours placed, fewest tails/excluded slots); for quick what-if checks."""
        self.model.minimize(self._objective(self.stage_a_terms))
        self.model.clear_hints()
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = max(1.0, limit)
        solver.parameters.num_workers = _workers()
        status = solver.solve(self.model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return None
        chosen = [o for o in self.options if solver.value(o.var)]
        return {
            "missing": {sid: int(solver.value(v)) for sid, v in self.shortfall.items() if solver.value(v)},
            "missing_extra": {sid: int(solver.value(v)) for sid, v in self.optional_shortfall.items() if solver.value(v)},
            "tail_lessons": sum(len(o.weeks) for o in chosen if o.is_tail),
            "excluded_slot_lessons": sum(len(o.weeks) for o in chosen if o.is_excluded),
            "optimal": status == cp_model.OPTIMAL,
        }

    # ── Output ─────────────────────────────────────────────────────────────
    def extract(self, values: Dict[int, int]) -> List[ScheduledItem]:
        """Return fixed lessons plus chosen lessons; preferred rooms picked by the model are set."""
        taken: Dict[Tuple[str, str], List[Tuple[Span, str]]] = defaultdict(list)

        def pick(rooms: List[str], week: str, day: str, span: Span) -> Optional[str]:
            busy = {room for other, room in taken[(week, day)] if _overlaps(other, span)}
            room = next((r for r in rooms if r not in busy), None)
            if room:
                taken[(week, day)].append((span, room))
            return room

        for index, (_name, room_id, day, span, soft) in enumerate(self.meeting_rooms):
            for week in self.weeks:
                keep = self.meeting_room_keep.get((index, week))
                if not soft or values.get(keep.index) == 1:
                    taken[(week, day)].append((span, room_id))

        fixed_rooms: Dict[int, str] = {}
        for index, use, rooms in self.fixed_room_vars:
            if values.get(use.index) != 1:
                continue
            item = self.fixed_items[index]
            room = pick(rooms, item.week_type or "base", item.day.lower(), item_span(item, self.timeslots_by_id))
            if room:
                fixed_rooms[index] = room
        items: List[ScheduledItem] = [
            item.model_copy(update={"room_id": fixed_rooms[index]}) if index in fixed_rooms else item
            for index, item in enumerate(self.fixed_items)
        ]

        room_for: Dict[Tuple[int, str], str] = {}
        for option, use, rooms, week in self.room_once_vars:
            if values.get(use.index) != 1:
                continue
            room = pick(rooms, week, option.day, option.span)
            if room:
                room_for[(id(option), week)] = room
        for option in self.options:
            if values.get(option.var.index) != 1:
                continue
            subject = self.subjects_by_id[option.subject_id]
            joined = [t for t, v in option.soft_attend.items() if v is not None and values.get(v.index) == 1]
            teacher_ids = self._hard_teacher_ids(subject) + joined
            ts = self.timeslots_by_id[option.ts_id]
            for week in option.weeks:
                items.append(
                    ScheduledItem(
                        subject_id=subject.id,
                        subject_name=subject.name,
                        teacher_id=teacher_ids[0] if teacher_ids else "",
                        teacher_ids=teacher_ids,
                        class_ids=list(subject.class_ids or []),
                        timeslot_id=option.ts_id,
                        day=ts.day,
                        period=ts.period,
                        start_time=_minutes_to_hhmm(option.span[0]) if option.is_tail else None,
                        end_time=_minutes_to_hhmm(option.span[1]) if option.is_tail else None,
                        week_type=None if week == "base" else week,
                        room_id=room_for.get((id(option), week)),
                    )
                )
        return items

    def capacity_issues(self) -> Dict[str, str]:
        """Classes and teachers that need more 45-min units than they have free (key: class/teacher id)."""
        issues: Dict[str, str] = {}

        def free_units(class_ids: List[str], teacher_ids: List[str], class_id: str = "") -> int:
            total = 0
            for week in self.weeks:
                for ts in self.data.timeslots:
                    if ts.excluded_from_generation and class_id not in (ts.generation_allowed_class_ids or []):
                        continue
                    day = (ts.day or "").lower()
                    span = _timeslot_bounds_minutes(ts)
                    if self._class_free(class_ids, week, day, span) and self._teacher_free(teacher_ids, week, day, span):
                        total += _units(span)
            return total

        for class_obj in self.data.classes:
            need = sum(
                self.required.get(s.id, 0) - self.optional_units.get(s.id, 0)
                for s in self.data.subjects
                if class_obj.id in (s.class_ids or []) and s.id not in self.block_ids
            )
            if need <= 0:
                continue
            free = free_units([class_obj.id], [], class_obj.id)
            if need > free:
                issues[class_obj.id] = (
                    f"Klassen {class_obj.name} trenger {need}x45 min, men har bare {free}x45 min ledig "
                    f"utenom blokker og faste timer."
                )

        for teacher in self.data.teachers:
            counted_groups: Set[str] = set()
            need = 0
            for subject in self.data.subjects:
                if subject.id in self.block_ids or teacher.id not in self._hard_teacher_ids(subject):
                    continue
                group = self.link_group_of.get(subject.id)
                if group:
                    if group in counted_groups:
                        continue
                    counted_groups.add(group)
                need += self.required.get(subject.id, 0) - self.optional_units.get(subject.id, 0)
            if need <= 0:
                continue
            free = free_units([], [teacher.id])
            if need > free:
                issues[teacher.id] = (
                    f"{teacher.name} trenger {need}x45 min, men er bare ledig {free}x45 min "
                    f"(blokker, faste timer og utilgjengelige tider trukket fra)."
                )
        return issues

    def explain_missing(self, subject_id: str, schedule: List[ScheduledItem]) -> Dict[str, Any]:
        subject = self.subjects_by_id[subject_id]
        class_ids = list(subject.class_ids or [])
        teacher_ids = self._hard_teacher_ids(subject)
        busy_class: Dict[Tuple[str, str, str], List[Tuple[Span, str]]] = defaultdict(list)
        busy_teacher: Dict[Tuple[str, str, str], List[Tuple[Span, str]]] = defaultdict(list)
        subject_days: Set[Tuple[str, str]] = set()
        for item in schedule:
            span = item_span(item, self.timeslots_by_id)
            for week in item_weeks(item, self.alternating):
                day = item.day.lower()
                if item.subject_id == subject_id:
                    subject_days.add((week, day))
                    continue
                for class_id in item.class_ids:
                    busy_class[(class_id, week, day)].append((span, item.subject_name))
                for teacher_id in item.teacher_ids or []:
                    busy_teacher[(teacher_id, week, day)].append((span, item.subject_name))

        allowed = _compute_allowed_timeslots(subject, self.all_ts_ids, self.block_to_timeslots, self.timeslots_by_id)
        blockers = {"class_slot": 0, "teacher_slot": 0, "teacher_day_cap": 0, "same_day_rule": 0, "not_allowed": 0, "other": 0}
        samples: List[str] = []
        for ts in sorted(self.data.timeslots, key=lambda t: (t.day, t.period)):
            if ts.excluded_from_generation and ts.id not in allowed:
                continue
            day = (ts.day or "").lower()
            span = _timeslot_bounds_minutes(ts)
            for week in self.weeks:
                label = f"{ts.id}{'' if week == 'base' else ' ' + week}"
                if ts.id not in allowed:
                    blockers["not_allowed"] += 1
                    continue
                clash = next(
                    (name for c in class_ids for s, name in busy_class.get((c, week, day), []) if _overlaps(span, s)),
                    None,
                )
                if clash:
                    blockers["class_slot"] += 1
                    if len(samples) < 4:
                        samples.append(f"{label}: klassen har {clash}")
                    continue
                if not self._teacher_free(teacher_ids, week, day, span):
                    blockers["teacher_slot"] += 1
                    continue
                teacher_clash = next(
                    (name for t in teacher_ids for s, name in busy_teacher.get((t, week, day), []) if _overlaps(span, s)),
                    None,
                )
                if teacher_clash:
                    blockers["teacher_slot"] += 1
                    if len(samples) < 4:
                        samples.append(f"{label}: læreren har {teacher_clash}")
                    continue
                if (week, day) in subject_days:
                    blockers["same_day_rule"] += 1
                    continue
                blockers["other"] += 1
                if len(samples) < 4:
                    samples.append(f"{label}: ledig, men stengt av tilstedeværelsesgrense, rom/hall eller A/B-balanse")
        return {"blockers": blockers, "samples": samples}


def generate_schedule_v2(data: ScheduleRequest) -> ScheduleResponse:
    started = time.monotonic()
    deadline = started + float(data.solver_timeout_seconds)
    _solver_log(f"[V2] start timeout={data.solver_timeout_seconds}s alternating={data.alternating_weeks_enabled}", reset=True)

    engine = _Engine(data)
    engine.build()
    _solver_log(
        f"[V2] model built in {time.monotonic() - started:.1f}s: options={len(engine.options)} "
        f"subjects={len(engine.options_by_subject)}"
    )
    result = engine.solve(deadline)
    values = result["values"]
    stats = result["stats"]
    if values is None:
        return ScheduleResponse(
            status="infeasible",
            message="Løseren fant ingen gyldig timeplan innen tidsgrensen.",
            schedule=[],
            metadata={"timed_out": 1.0, "solver_timeout_seconds": float(data.solver_timeout_seconds)},
            diagnostics={"engine": "cp_sat_v2", "warnings": engine.warnings, "solver": stats},
            cautions=engine.warnings,
        )

    placed = engine.extract(values)
    schedule = _assign_rooms_to_schedule(
        placed,
        data,
        engine.subjects_by_id,
        {c.id: c.base_room_id for c in data.classes if c.base_room_id},
        blocked_rooms=[
            (None if week == "base" else week, day, span, room_id, soft)
            for _name, room_id, day, span, soft in engine.meeting_rooms
            for week in engine.weeks
        ],
    )

    report = evaluate_schedule(data, schedule)
    short = missing_units_by_subject(data, schedule)
    missing_units = sum(required - got for required, got in short.values())
    required_total = sum(
        max(0, int(s.sessions_per_week or 0)) * len(engine.weeks) for s in data.subjects if s.id not in engine.block_ids
    )

    capacity = engine.capacity_issues() if short else {}
    missing_subjects = []
    for subject_id, (required, got) in sorted(short.items(), key=lambda kv: -(kv[1][0] - kv[1][1])):
        subject = engine.subjects_by_id[subject_id]
        explanation = engine.explain_missing(subject_id, schedule)
        reasons = [
            capacity[key]
            for key in list(subject.class_ids or []) + _subject_teacher_ids(subject)
            if key in capacity
        ]
        if not engine.alternating and (required - got) % 2 == 1:
            reasons.append(
                f"{subject.name} trenger {required}x45 min per uke; et oddetall passer ikke i 90-minutters økter "
                f"uten A/B-uker eller en ledig 45-minutters tid."
            )
        explanation["samples"] = reasons + explanation["samples"]
        missing_subjects.append(
            {
                "subject_id": subject_id,
                "subject_name": subject.name,
                "class_ids": list(subject.class_ids or []),
                "expected_units": required,
                "actual_units": got,
                "missing_units": required - got,
                "capacity_reasons": reasons,
                **explanation,
            }
        )

    proven = bool(stats.get("shortfall_proven"))
    if missing_units == 0:
        status = "success"
        message = "Alle timer er plassert."
    else:
        status = "partial"
        message = f"{missing_units}x45 min mangler for {len(short)} fag."
        if proven:
            message += " Løseren har bevist at mer ikke kan plasseres med dagens regler."
        else:
            message += " Tiden gikk ut før løseren ble ferdig – prøv «Fortsett søket» eller øk tidsgrensen."
        if capacity:
            message += " " + " ".join(sorted(set(r for m in missing_subjects for r in m["capacity_reasons"])))

    wall = time.monotonic() - started
    metadata = {
        "timed_out": 0.0 if stats.get("fully_optimal") else 1.0,
        "proven_optimal": 1.0 if stats.get("fully_optimal") else 0.0,
        "solver_timeout_seconds": float(data.solver_timeout_seconds),
        "solver_engine_cp_sat_requested": 1.0,
        "solver_engine_effective_cp_sat": 1.0,
        "solver_engine_effective_staged": 0.0,
        "solver_engine_v2": 1.0,
        "wall_seconds": round(wall, 1),
        "attempt_workers": float(stats.get("workers", 0)),
        "required_units_non_block": float(required_total),
        "placed_units_non_block": float(required_total - missing_units),
        "selected_shortage_units": float(missing_units),
        "split_lesson_missing_units": float(report["soft"]["split_lesson_missing"]["count"]),
        "hard_violations": float(report["summary"]["hard_violations"]),
    }
    _solver_log(f"[V2] finished in {wall:.1f}s status={status} missing={missing_units} hard={report['summary']['hard_violations']}")
    return ScheduleResponse(
        status=status,
        message=message,
        schedule=schedule,
        metadata=metadata,
        diagnostics={
            "engine": "cp_sat_v2",
            "missing_subjects": missing_subjects,
            "warnings": engine.warnings,
            "capacity_issues": list(capacity.values()),
            "solver": stats,
            "evaluation": report["summary"],
        },
        cautions=engine.warnings
        + _teacher_day_cautions(engine, schedule)
        + _secondary_teacher_cautions(engine, values, schedule)
        + _meeting_room_cautions(engine, schedule)
        + _split_lesson_cautions(engine, schedule),
    )


DAY_NAMES_NO = {
    "monday": "mandag",
    "tuesday": "tirsdag",
    "wednesday": "onsdag",
    "thursday": "torsdag",
    "friday": "fredag",
    "saturday": "lørdag",
    "sunday": "søndag",
}


def _split_lesson_cautions(engine: _Engine, schedule: List[ScheduledItem]) -> List[str]:
    """Subjects whose optional "delingstime" did not fit (regular hours all placed)."""
    placed: Dict[str, int] = defaultdict(int)
    for item in schedule:
        placed[item.subject_id] += _units(item_span(item, engine.timeslots_by_id)) * len(item_weeks(item, engine.alternating))
    weeks = len(engine.weeks)
    cautions: List[str] = []
    for subject in engine.data.subjects:
        if not subject.split_lesson or subject.id in engine.block_ids:
            continue
        base = max(0, int(subject.sessions_per_week or 0))
        units = placed.get(subject.id, 0)
        if units >= (base + 1) * weeks or units < base * weeks:
            continue
        per_week = f"{units / weeks:.1f}".rstrip("0").rstrip(".").replace(".", ",")
        classes = ", ".join(engine.class_names.get(c, c) for c in subject.class_ids or [])
        cautions.append(
            f"{subject.name} ({classes}): delingstimen fikk ikke plass – {per_week} av {base + 1} timer per uke."
        )
    return cautions


def _meeting_room_cautions(engine: _Engine, schedule: List[ScheduledItem]) -> List[str]:
    """Meetings whose room ended up used by a lesson."""
    room_names = {r.id: r.name for r in engine.data.rooms}
    cautions: List[str] = []
    for name, room_id, day, span, soft in engine.meeting_rooms:
        users: Set[str] = set()
        weeks: Set[str] = set()
        for item in schedule:
            if item.room_id != room_id or item.day.lower() != day:
                continue
            if not _overlaps(item_span(item, engine.timeslots_by_id), span):
                continue
            classes = ", ".join(engine.class_names.get(c, c) for c in item.class_ids)
            users.add(f"{item.subject_name} ({classes})" if classes else item.subject_name)
            weeks.update(w for w in item_weeks(item, engine.alternating) if w != "base")
        if not users:
            continue
        week_label = f" (uke {' og '.join(sorted(weeks))})" if weeks else ""
        consequence = "møtet trenger et annet rom" if soft else "rommet var låst"
        cautions.append(
            f"Møte «{name}» {DAY_NAMES_NO.get(day, day)} {_minutes_to_hhmm(span[0])}{week_label}: "
            f"rom {room_names.get(room_id, room_id)} brukes av {', '.join(sorted(users))} – {consequence}."
        )
    return cautions


def _secondary_teacher_cautions(engine: _Engine, values: Dict[int, int], schedule: List[ScheduledItem]) -> List[str]:
    """One line per placed lesson that a non-starred teacher could not join, with the reason."""
    busy: Dict[Tuple[str, str, str], List[Tuple[Span, str]]] = defaultdict(list)
    for item in schedule:
        span = item_span(item, engine.timeslots_by_id)
        classes = ", ".join(engine.class_names.get(c, c) for c in item.class_ids)
        label = f"{item.subject_name} ({classes})" if classes else item.subject_name
        for week in item_weeks(item, engine.alternating):
            for teacher_id in item.teacher_ids or []:
                busy[(teacher_id, week, item.day.lower())].append((span, label))

    cautions: List[str] = []
    for option in engine.options:
        if values.get(option.var.index) != 1:
            continue
        subject = engine.subjects_by_id[option.subject_id]
        classes = ", ".join(engine.class_names.get(c, c) for c in subject.class_ids or [])
        for teacher_id, attend in option.soft_attend.items():
            if attend is not None and values.get(attend.index) == 1:
                continue
            teacher = engine.teachers_by_id.get(teacher_id)
            name = teacher.name if teacher else teacher_id
            clashes = sorted({
                label
                for week in option.weeks
                for span, label in busy.get((teacher_id, week, option.day), [])
                if _overlaps(span, option.span)
            })
            reason = f"har {', '.join(clashes)}" if clashes else "er utilgjengelig eller i møte"
            week_label = "" if option.weeks == ("base",) else f" (uke {' og '.join(option.weeks)})"
            cautions.append(
                f"{subject.name} ({classes}) {DAY_NAMES_NO.get(option.day, option.day)} "
                f"{_minutes_to_hhmm(option.span[0])}{week_label}: {name} er ikke med – {reason}."
            )
    return cautions


def _teacher_day_cautions(engine: _Engine, schedule: List[ScheduledItem]) -> List[str]:
    spans: Dict[Tuple[str, str, str], Set[Span]] = defaultdict(set)
    for item in schedule:
        span = item_span(item, engine.timeslots_by_id)
        for week in item_weeks(item, engine.alternating):
            for teacher_id in item.teacher_ids or ([item.teacher_id] if item.teacher_id else []):
                spans[(teacher_id, week, item.day.lower())].add(span)
    cautions = []
    for (teacher_id, week, day), lesson_spans in sorted(spans.items()):
        if len(lesson_spans) <= MAX_LESSONS_PER_TEACHER_DAY:
            continue
        teacher = engine.teachers_by_id.get(teacher_id)
        name = teacher.name if teacher else teacher_id
        week_label = "" if week == "base" else f" (uke {week})"
        cautions.append(f"{name} har {len(lesson_spans)} økter på {DAY_NAMES_NO.get(day, day)}{week_label}.")
    return cautions
