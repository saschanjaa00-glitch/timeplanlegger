"""Suggest teacher swaps between same-name subjects when lessons are missing.

Last resort, started by the user. Each candidate swap is tested with a
placement-only solve; helpful swaps are combined greedily (at most MAX_SWAPS).
Block subjects can swap too (e.g. Fysikk 1 in Blokk 1 and Blokk 2), which
moves the teachers' busy times and can free them for other lessons.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Tuple

from .engine import _Engine
from .evaluation import block_subject_ids
from .models import ScheduleRequest, Subject, TeacherSwap, TeacherSwapResponse, TeacherSwapSuggestion
from .solver import _block_entry_teacher_ids, _solver_log, _subject_link_group_id, _subject_teacher_ids

MAX_SWAPS = 4
MAX_SUGGESTIONS = 5
TIME_BUDGET_SECONDS = 180.0
TEST_LIMIT_SECONDS = 10.0
MAX_SINGLE_CANDIDATES = 40
MAX_EXTEND_CANDIDATES = 12
# When no single swap helps, try pairs among this many top candidates.
MAX_PAIR_POOL = 8

Pair = Tuple[str, str]


@dataclass
class _Outcome:
    swaps: Tuple[Pair, ...]
    missing: Dict[str, int]
    missing_extra: Dict[str, int]
    tail_lessons: int
    excluded_slot_lessons: int
    optimal: bool

    @property
    def missing_units(self) -> int:
        return sum(self.missing.values())

    @property
    def missing_extra_units(self) -> int:
        return sum(self.missing_extra.values())

    @property
    def shortage(self) -> Tuple[int, int]:
        """Regular units first, then optional delingstime units."""
        return self.missing_units, self.missing_extra_units


def _name_key(subject: Subject) -> str:
    return " ".join(subject.name.lower().split())


def _with_teachers(
    data: ScheduleRequest, teachers: Dict[str, List[str]], primaries: Optional[Dict[str, Optional[str]]] = None
) -> ScheduleRequest:
    subjects = [
        s.model_copy(update={
            "teacher_id": teachers[s.id][0],
            "teacher_ids": list(teachers[s.id]),
            "primary_teacher_id": (primaries or {}).get(s.id),
        })
        if s.id in teachers
        else s
        for s in data.subjects
    ]
    # Block lessons take their teachers from the block entries.
    blocks = [
        block.model_copy(update={
            "subject_entries": [
                entry.model_copy(update={
                    "teacher_id": teachers[entry.subject_id][0],
                    "teacher_ids": list(teachers[entry.subject_id]),
                })
                if entry.subject_id in teachers
                else entry
                for entry in block.subject_entries
            ]
        })
        for block in data.blocks
    ]
    return data.model_copy(update={"subjects": subjects, "blocks": blocks})


def _placement(data: ScheduleRequest, limit: float) -> Optional[Dict]:
    engine = _Engine(data)
    engine.build()
    return engine.solve_placement(limit)


def _shortage_text(missing: int, extra: int) -> str:
    parts = []
    if missing:
        parts.append(f"{missing}x45 min mangler")
    if extra:
        parts.append(f"{extra}x45 min delingstime mangler")
    return " og ".join(parts) if parts else "alt får plass"


def suggest_teacher_swaps(data: ScheduleRequest) -> TeacherSwapResponse:
    started = time.monotonic()
    deadline = started + TIME_BUDGET_SECONDS
    data = data.model_copy(update={"warm_start_schedule": []})
    by_id = {s.id: s for s in data.subjects}
    blocked = block_subject_ids(data)

    block_teachers: Dict[str, List[str]] = {}
    block_of: Dict[str, str] = {}
    for block in data.blocks:
        for entry in block.subject_entries:
            subject = by_id.get(entry.subject_id)
            found = _block_entry_teacher_ids(entry) or (_subject_teacher_ids(subject) if subject else [])
            block_teachers[entry.subject_id] = list(dict.fromkeys(block_teachers.get(entry.subject_id, []) + found))
            block_of.setdefault(entry.subject_id, block.name or block.id)
        for subject_id in block.subject_ids or []:
            block_of.setdefault(subject_id, block.name or block.id)

    def teachers_of(subject_id: str) -> List[str]:
        return block_teachers.get(subject_id) or _subject_teacher_ids(by_id[subject_id])

    # Class subjects, plus block subjects (they have no classes of their own).
    eligible = {
        s.id: s for s in data.subjects
        if teachers_of(s.id) and (s.class_ids or s.id in blocked)
    }
    by_name: Dict[str, List[str]] = defaultdict(list)
    for subject in eligible.values():
        by_name[_name_key(subject)].append(subject.id)

    def partners(subject_id: str) -> List[str]:
        subject = eligible[subject_id]
        own = set(teachers_of(subject_id))
        link = _subject_link_group_id(subject)
        return [
            other for other in by_name[_name_key(subject)]
            if other != subject_id
            and set(teachers_of(other)) != own
            and not (link and _subject_link_group_id(eligible[other]) == link)
            # Two groups in the same block share the same times, so swapping changes nothing.
            and not (subject_id in block_of and block_of.get(other) == block_of[subject_id])
        ]

    def size(pair: Pair) -> int:
        return max(int(by_id[sid].sessions_per_week or 0) for sid in pair)

    tested = 0
    outcomes: Dict[FrozenSet[Pair], Optional[_Outcome]] = {}

    def test(swaps: Tuple[Pair, ...]) -> Optional[_Outcome]:
        nonlocal tested
        key = frozenset(swaps)
        if key in outcomes:
            return outcomes[key]
        left = deadline - time.monotonic()
        if left < 2.0:
            return None
        teachers: Dict[str, List[str]] = {}
        primaries: Dict[str, Optional[str]] = {}
        for a, b in swaps:
            teachers[a] = teachers_of(b)
            teachers[b] = teachers_of(a)
            primaries[a] = by_id[b].primary_teacher_id
            primaries[b] = by_id[a].primary_teacher_id
        result = _placement(_with_teachers(data, teachers, primaries), min(TEST_LIMIT_SECONDS, left))
        tested += 1
        outcome = (
            _Outcome(
                swaps,
                result["missing"],
                result["missing_extra"],
                result["tail_lessons"],
                result["excluded_slot_lessons"],
                result["optimal"],
            )
            if result
            else None
        )
        outcomes[key] = outcome
        return outcome

    def rank(outcome: _Outcome) -> Tuple[int, ...]:
        return (
            outcome.missing_units,
            outcome.missing_extra_units,
            len(outcome.swaps),
            sum(size(p) for p in outcome.swaps),
            outcome.excluded_slot_lessons,
            outcome.tail_lessons,
        )

    def candidates(state: _Outcome) -> List[Pair]:
        """Swaps that could help: the missing subjects, subjects of their teachers (incl. block subjects),
        other subjects of their classes."""
        used = {sid for pair in state.swaps for sid in pair}
        current_teachers = {sid: set(teachers_of(sid)) for sid in eligible}
        for a, b in state.swaps:
            current_teachers[a], current_teachers[b] = set(teachers_of(b)), set(teachers_of(a))
        missing_ids = set(state.missing) | set(state.missing_extra)
        missing_teachers = {t for sid in missing_ids for t in current_teachers.get(sid, set(teachers_of(sid)))}
        missing_classes = {c for sid in missing_ids for c in by_id[sid].class_ids}
        scores: Dict[Pair, Tuple[int, int, Pair]] = {}
        for subject_id in eligible:
            if subject_id in used:
                continue
            if subject_id in missing_ids:
                reason = 0
            elif current_teachers[subject_id] & missing_teachers:
                reason = 1
            elif missing_classes & set(eligible[subject_id].class_ids):
                reason = 2
            else:
                continue
            for other in partners(subject_id):
                if other in used:
                    continue
                pair: Pair = tuple(sorted((subject_id, other)))  # type: ignore[assignment]
                score = (reason, size(pair), pair)
                if pair not in scores or score < scores[pair]:
                    scores[pair] = score
        return sorted(scores, key=lambda p: scores[p])

    def finish(status: str, message: str, baseline: Optional[_Outcome] = None, best_possible: Optional[int] = None,
               found: Optional[List[_Outcome]] = None) -> TeacherSwapResponse:
        base_missing = baseline.missing_units if baseline else 0
        base_extra = baseline.missing_extra_units if baseline else 0
        suggestions = [
            TeacherSwapSuggestion(
                swaps=[
                    TeacherSwap(
                        subject_a_id=a,
                        subject_b_id=b,
                        subject_name=by_id[a].name,
                        class_a_ids=list(by_id[a].class_ids),
                        class_b_ids=list(by_id[b].class_ids),
                        teachers_a=teachers_of(a),
                        teachers_b=teachers_of(b),
                        hours_a=int(by_id[a].sessions_per_week or 0),
                        hours_b=int(by_id[b].sessions_per_week or 0),
                        block_a=block_of.get(a),
                        block_b=block_of.get(b),
                    )
                    for a, b in outcome.swaps
                ],
                missing_units=outcome.missing_units,
                gained_units=base_missing - outcome.missing_units,
                missing_extra_units=outcome.missing_extra_units,
                gained_extra_units=base_extra - outcome.missing_extra_units,
                tail_lessons=outcome.tail_lessons,
                excluded_slot_lessons=outcome.excluded_slot_lessons,
                proven=outcome.optimal,
            )
            for outcome in (found or [])
        ]
        seconds = round(time.monotonic() - started, 1)
        _solver_log(f"[SWAP] {status}: {message} tested={tested} seconds={seconds}")
        return TeacherSwapResponse(
            status=status,  # type: ignore[arg-type]
            message=message,
            baseline_missing_units=base_missing,
            baseline_missing_extra_units=base_extra,
            best_possible_missing_units=best_possible,
            suggestions=suggestions,
            tested=tested,
            seconds=seconds,
        )

    baseline = test(())
    if baseline is None:
        return finish("failed", "Løseren fant ingen gyldig timeplan for dagens data.")
    if baseline.shortage == (0, 0):
        return finish(
            "nothing_missing",
            "Alle timer og delingstimer får plass uten lærerbytter. Prøv «Fortsett søket» eller en høyere tidsgrense.",
        )
    swappable = [sid for sid in eligible if partners(sid)]
    if not swappable:
        return finish("no_candidates", "Ingen fag med samme navn og annen lærer å bytte med.", baseline)

    # Upper bound: teachers of all swappable subjects ignored.
    relaxed = _placement(
        _with_teachers(data, {sid: [f"__swap_free_{sid}"] for sid in swappable}),
        min(TEST_LIMIT_SECONDS, deadline - time.monotonic()),
    )
    best_possible: Optional[int] = None
    best_shortage: Tuple[int, int] = (0, 0)
    if relaxed and relaxed["optimal"]:
        best_shortage = (sum(relaxed["missing"].values()), sum(relaxed["missing_extra"].values()))
        best_possible = best_shortage[0]
        if best_shortage >= baseline.shortage:
            return finish(
                "no_help",
                "Lærerbytter kan ikke hjelpe: selv uten lærerkollisjoner ville de samme timene mangle. "
                "Årsaken er klassens tid, rom eller blokker.",
                baseline,
                best_possible,
            )

    singles = candidates(baseline)[:MAX_SINGLE_CANDIDATES]
    helpful: List[_Outcome] = []
    for pair in singles:
        outcome = test((pair,))
        if outcome and outcome.shortage < baseline.shortage:
            helpful.append(outcome)

    if not helpful:
        pool = singles[:MAX_PAIR_POOL]
        for i, first in enumerate(pool):
            for second in pool[i + 1:]:
                if set(first) & set(second):
                    continue
                outcome = test((first, second))
                if outcome and outcome.shortage < baseline.shortage:
                    helpful.append(outcome)

    helpful.sort(key=rank)
    current = helpful[0] if helpful else None
    while (
        current is not None
        and current.shortage > best_shortage
        and len(current.swaps) < MAX_SWAPS
        and deadline - time.monotonic() > 2.0
    ):
        used = {sid for pair in current.swaps for sid in pair}
        extra: List[Pair] = []
        for pair in [o.swaps[0] for o in helpful if len(o.swaps) == 1] + candidates(current):
            if pair not in extra and not used & set(pair):
                extra.append(pair)
        better: Optional[_Outcome] = None
        for pair in extra[:MAX_EXTEND_CANDIDATES]:
            outcome = test(current.swaps + (pair,))
            if outcome and outcome.shortage < current.shortage and (better is None or rank(outcome) < rank(better)):
                better = outcome
        if better is None:
            break
        helpful.append(better)
        current = better

    before = _shortage_text(baseline.missing_units, baseline.missing_extra_units)
    if not helpful:
        return finish(
            "no_help",
            f"Fant ingen lærerbytter som gir plass til flere timer ({tested} kombinasjoner testet). Nå: {before}.",
            baseline,
            best_possible,
        )
    found = sorted({frozenset(o.swaps): o for o in helpful}.values(), key=rank)[:MAX_SUGGESTIONS]
    best = found[0]
    return finish(
        "suggestions",
        f"Beste forslag: {len(best.swaps)} bytte{'' if len(best.swaps) == 1 else 'r'}, "
        f"{_shortage_text(best.missing_units, best.missing_extra_units)} (før: {before}). "
        f"{tested} kombinasjoner testet.",
        baseline,
        best_possible,
        found,
    )
