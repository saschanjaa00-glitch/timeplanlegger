from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class Subject(BaseModel):
    id: str
    name: str
    teacher_id: str
    teacher_ids: List[str] = Field(default_factory=list)
    class_ids: List[str]
    subject_type: str = "fellesfag"
    sessions_per_week: int = 1
    force_place: bool = False
    force_timeslot_id: Optional[str] = None
    force_timeslot_ids: List[str] = Field(default_factory=list)
    force_week_type: str = "both"  # "A", "B", or "both" — global fallback
    force_timeslot_week_types: Dict[str, str] = Field(default_factory=dict)  # per-slot week type
    allowed_timeslots: Optional[List[str]] = None
    # Optional extension to support blocks as grouped timeslot candidates.
    allowed_block_ids: Optional[List[str]] = None
    link_group_id: Optional[str] = None
    preferred_room_ids: List[str] = Field(default_factory=list)
    room_requirement_mode: Literal["always", "once_per_week"] = "always"
    # None = auto (Norsk vg3 by name); True/False overrides.
    prefer_double_lesson: Optional[bool] = None
    # Allows one single-week lesson even for even hours, e.g. 6x45 as 7x45 + 5x45.
    allow_uneven_weeks: bool = False
    # Starred teacher (with several teachers): must be free; the others join when they can.
    primary_teacher_id: Optional[str] = None
    # "Delingstime": try one extra 45 min per week on top of sessions_per_week; dropped if it doesn't fit.
    split_lesson: bool = False


class Teacher(BaseModel):
    id: str
    name: str
    preferred_avoid_timeslots: List[str] = Field(default_factory=list)
    unavailable_timeslots: List[str] = Field(default_factory=list)
    workload_percent: int = Field(default=100, ge=1, le=100)
    preferred_room_ids: List[str] = Field(default_factory=list)
    room_requirement_mode: Literal["always", "once_per_week"] = "always"


class MeetingTeacherAssignment(BaseModel):
    teacher_id: str
    mode: Literal["preferred", "unavailable"]


class Meeting(BaseModel):
    id: str
    name: str
    timeslot_id: str
    # All slots of the meeting; older files only have timeslot_id.
    timeslot_ids: List[str] = Field(default_factory=list)
    teacher_assignments: List[MeetingTeacherAssignment] = Field(default_factory=list)
    # "hard": lessons never use the room then; "soft": lessons may take it if no other room fits.
    room_id: Optional[str] = None
    room_lock: Literal["hard", "soft"] = "hard"

    def slot_ids(self) -> List[str]:
        return list(dict.fromkeys(self.timeslot_ids or [self.timeslot_id]))


class Class(BaseModel):
    id: str
    name: str
    base_room_id: Optional[str] = None


class Timeslot(BaseModel):
    id: str
    day: str
    period: int
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    excluded_from_generation: bool = False
    generation_allowed_class_ids: List[str] = Field(default_factory=list)


class BlockOccurrence(BaseModel):
    id: str
    day: str
    start_time: str
    end_time: str
    week_type: str = "both"  # "both", "A", or "B"


class BlockSubjectEntry(BaseModel):
    subject_id: str
    teacher_id: str = ""
    teacher_ids: List[str] = Field(default_factory=list)
    preferred_room_id: str = ""


class Block(BaseModel):
    id: str
    name: str
    occurrences: List[BlockOccurrence] = Field(default_factory=list)
    class_ids: List[str] = Field(default_factory=list)
    subject_entries: List[BlockSubjectEntry] = Field(default_factory=list)
    # Legacy fields kept for backwards compatibility
    timeslot_ids: List[str] = Field(default_factory=list)
    week_pattern: Optional[str] = None
    subject_ids: List[str] = Field(default_factory=list)


class Room(BaseModel):
    id: str
    name: str
    prioritize_for_preferred_subjects: bool = False
    # "strict" = old behaviour (others use only as last resort)
    # "medium"  = others prefer non-prioritised rooms but can use this one before strict rooms
    # "relaxed" = freely available to all (helps avoid hull-times)
    # None      = no restriction (same as relaxed / prioritize_for_preferred_subjects=False)
    room_priority_mode: Optional[str] = None


class SportsHall(BaseModel):
    id: str
    name: str
    allowed_subject_ids: List[str] = Field(default_factory=list)


class ScheduledItem(BaseModel):
    subject_id: str
    subject_name: str
    teacher_id: str
    teacher_ids: List[str] = Field(default_factory=list)
    class_ids: List[str]
    timeslot_id: str
    day: str
    period: int
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    week_type: Optional[str] = None
    room_id: Optional[str] = None


class ScheduleRequest(BaseModel):
    subjects: List[Subject]
    teachers: List[Teacher]
    classes: List[Class]
    timeslots: List[Timeslot]
    blocks: List[Block] = Field(default_factory=list)
    meetings: List[Meeting] = Field(default_factory=list)
    rooms: List[Room] = Field(default_factory=list)
    sports_halls: List[SportsHall] = Field(default_factory=list)
    alternating_weeks_enabled: bool = False
    alternate_non_block_subjects: bool = False
    solver_engine: Literal["staged", "cp_sat_experimental", "cp_sat_v2"] = "cp_sat_v2"
    solver_timeout_seconds: int = Field(default=90, ge=5, le=3600)
    solver_num_seeds: int = Field(default=8, ge=1, le=32)
    # Previous result used as a starting point ("keep searching").
    warm_start_schedule: List[ScheduledItem] = Field(default_factory=list)


class ScheduleResponse(BaseModel):
    status: str
    message: str
    schedule: List[ScheduledItem]
    metadata: Dict[str, float] = Field(default_factory=dict)
    diagnostics: Dict[str, Any] = Field(default_factory=dict)
    cautions: List[str] = Field(default_factory=list)


class TeacherSwap(BaseModel):
    """Subject A gets subject B's teachers and vice versa."""

    subject_a_id: str
    subject_b_id: str
    subject_name: str
    class_a_ids: List[str]
    class_b_ids: List[str]
    teachers_a: List[str]
    teachers_b: List[str]
    hours_a: int
    hours_b: int
    # Block names when the subjects are block subjects (no classes of their own).
    block_a: Optional[str] = None
    block_b: Optional[str] = None


class TeacherSwapSuggestion(BaseModel):
    swaps: List[TeacherSwap]
    missing_units: int
    gained_units: int
    # Optional "delingstime" units still missing / gained.
    missing_extra_units: int = 0
    gained_extra_units: int = 0
    tail_lessons: int
    excluded_slot_lessons: int
    proven: bool


class TeacherSwapResponse(BaseModel):
    status: Literal["suggestions", "no_help", "nothing_missing", "no_candidates", "failed"]
    message: str
    baseline_missing_units: int = 0
    baseline_missing_extra_units: int = 0
    # Fewest missing units possible with any swaps (None if not proven).
    best_possible_missing_units: Optional[int] = None
    suggestions: List[TeacherSwapSuggestion] = Field(default_factory=list)
    tested: int = 0
    seconds: float = 0.0
