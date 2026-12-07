"""Benchmark the scheduler against a saved request.

Examples:
  python evaluate_schedule.py run --name baseline --engine cp_sat_experimental --timeout 120
  python evaluate_schedule.py eval --response eval_runs/baseline/response.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from app.evaluation import evaluate_schedule, format_report
from app.models import ScheduleRequest, ScheduleResponse
from app.solver import generate_schedule

BACKEND_DIR = Path(__file__).resolve().parent
# Frozen copy of a real request; last_generate_request.json changes on every API call.
DEFAULT_REQUEST = BACKEND_DIR / "benchmark_request.json"
RUNS_DIR = BACKEND_DIR / "eval_runs"


def _load_request(path: Path) -> ScheduleRequest:
    return ScheduleRequest.model_validate_json(path.read_text(encoding="utf-8"))


def _run(args: argparse.Namespace) -> int:
    request = _load_request(Path(args.request))
    overrides = {"solver_timeout_seconds": args.timeout}
    if args.engine:
        overrides["solver_engine"] = args.engine
    if args.seeds:
        overrides["solver_num_seeds"] = args.seeds
    if args.single_week:
        overrides["alternating_weeks_enabled"] = False
    if args.warm_start:
        previous = ScheduleResponse.model_validate_json(Path(args.warm_start).read_text(encoding="utf-8"))
        overrides["warm_start_schedule"] = previous.schedule
    request = request.model_copy(update=overrides)

    started = time.monotonic()
    response = generate_schedule(request)
    elapsed = time.monotonic() - started

    report = evaluate_schedule(request, response.schedule)
    report["summary"]["wall_seconds"] = round(elapsed, 1)
    report["summary"]["status"] = response.status

    out_dir = RUNS_DIR / args.name
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "response.json").write_text(response.model_dump_json(indent=2), encoding="utf-8")
    (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"status={response.status} wall={elapsed:.1f}s message={response.message}")
    print(format_report(report))
    print(f"saved to {out_dir}")
    return 0


def _eval(args: argparse.Namespace) -> int:
    request = _load_request(Path(args.request))
    response = ScheduleResponse.model_validate_json(Path(args.response).read_text(encoding="utf-8"))
    report = evaluate_schedule(request, response.schedule)
    print(f"status={response.status} message={response.message}")
    print(format_report(report))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="generate a schedule and evaluate it")
    run.add_argument("--request", default=str(DEFAULT_REQUEST))
    run.add_argument("--name", default="latest")
    run.add_argument("--engine", default="cp_sat_v2", help="cp_sat_v2, cp_sat_experimental or staged")
    run.add_argument("--timeout", type=int, default=120)
    run.add_argument("--seeds", type=int, default=0)
    run.add_argument("--single-week", action="store_true", help="disable A/B weeks")
    run.add_argument("--warm-start", default="", help="response.json to continue from")
    run.set_defaults(func=_run)

    ev = sub.add_parser("eval", help="evaluate a saved response")
    ev.add_argument("--request", default=str(DEFAULT_REQUEST))
    ev.add_argument("--response", required=True)
    ev.set_defaults(func=_eval)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
