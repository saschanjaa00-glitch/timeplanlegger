"""Shared rule definitions used by both the solver engine and the evaluator."""

from __future__ import annotations

import re
from typing import Any, Optional

MAX_WEEKLY_ON_SITE_MINUTES_100 = 29 * 60
# Max difference in a class's load between week A and week B (2 x 90 min).
AB_DIFF_LIMIT_UNITS = 4
MAX_LESSONS_PER_TEACHER_DAY = 3
DOUBLE_PERIOD_PAIRS = (frozenset({1, 2}), frozenset({3, 4}))
# Periods 2+3 have lunch in between; allowed for Norsk vg3 doubles, but worth less.
LUNCH_DOUBLE_PAIR = frozenset({2, 3})


def _normalized_name(value: Optional[str]) -> str:
    return " ".join((value or "").lower().split())


def is_norsk_vg3_name(name: Optional[str]) -> bool:
    normalized = _normalized_name(name)
    return "norsk vg3" in normalized or ("norsk" in normalized and "vg3" in normalized)


def prefers_double_lesson(subject: Any) -> bool:
    if subject is None:
        return False
    flag = getattr(subject, "prefer_double_lesson", None)
    if flag is not None:
        return bool(flag)
    return is_norsk_vg3_name(getattr(subject, "name", ""))


def wants_double_lesson(subject: Any) -> bool:
    """A double lesson is only possible with at least two 90-min lessons per week."""
    return prefers_double_lesson(subject) and int(getattr(subject, "sessions_per_week", 0) or 0) >= 4


def allows_lunch_double(subject: Any) -> bool:
    return prefers_double_lesson(subject) and is_norsk_vg3_name(getattr(subject, "name", ""))


def is_double_period_pair(period_a: int, period_b: int, across_lunch: bool = False) -> bool:
    pair = frozenset({period_a, period_b})
    return pair in DOUBLE_PERIOD_PAIRS or (across_lunch and pair == LUNCH_DOUBLE_PAIR)


def workload_percent(teacher: Any) -> int:
    value = getattr(teacher, "workload_percent", 100)
    if value is None:
        return 100
    return max(1, min(100, int(value)))


def on_site_cap_minutes(teacher: Any) -> int:
    return (MAX_WEEKLY_ON_SITE_MINUTES_100 * workload_percent(teacher)) // 100


def class_year_weight(class_id: str, class_name: str = "") -> int:
    """Year 1 classes weigh 3, year 2 weigh 2, year 3+ weigh 1."""
    for raw in (class_name, class_id):
        match = re.match(r"^\s*(?:class_)?(\d)", raw or "", flags=re.IGNORECASE)
        if match:
            return max(1, 4 - int(match.group(1)))
    return 1
