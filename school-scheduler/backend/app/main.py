import os
import re
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from . import progress
from .models import ScheduleRequest, ScheduleResponse, TeacherSwapResponse
from .solver import generate_schedule
from .swaps import suggest_teacher_swaps


LAST_REQUEST_PATH = Path(__file__).resolve().parents[1] / "last_generate_request.json"
PROGRESS_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

app = FastAPI(title="School Scheduler API", version="0.1.0")

_default_origins = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3001",
]
_env_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
# Optional file with one origin per line, e.g. the deployed site that should use this PC's solver.
_origins_file = Path(__file__).resolve().parents[1] / "cors_origins.txt"
_file_origins = (
    [line.strip().rstrip("/") for line in _origins_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if _origins_file.exists()
    else []
)
_allowed_origins = list(dict.fromkeys(_default_origins + _env_origins + _file_origins))

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def allow_private_network_access(request, call_next):
    # Lets Chrome/Edge call this local server from an https site (Private Network Access preflight).
    response = await call_next(request)
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/generate-schedule", response_model=ScheduleResponse)
def generate_schedule_endpoint(
    payload: ScheduleRequest,
    x_progress_id: Optional[str] = Header(default=None),
) -> ScheduleResponse:
    progress_key = x_progress_id if x_progress_id and PROGRESS_KEY_PATTERN.match(x_progress_id) else None
    if progress_key:
        progress.start(progress_key)
    token = progress.current_key.set(progress_key)
    try:
        try:
            payload_json = ""
            if hasattr(payload, "model_dump_json"):
                payload_json = payload.model_dump_json(indent=2)  # Pydantic v2
            else:
                payload_json = payload.json(indent=2)  # Pydantic v1
            LAST_REQUEST_PATH.write_text(
                payload_json,
                encoding="utf-8",
            )
        except Exception:
            pass

        print(
            "[API] /generate-schedule alternating_weeks_enabled=",
            payload.alternating_weeks_enabled,
            "alternate_non_block_subjects=",
            payload.alternate_non_block_subjects,
        )
        response = generate_schedule(payload)
        counts: dict[str, int] = {}
        for item in response.schedule:
            key = item.week_type or "None"
            counts[key] = counts.get(key, 0) + 1
        print(
            "[API] response status=",
            response.status,
            "message=",
            response.message,
            "items=",
            len(response.schedule),
            "week_counts=",
            counts,
        )
        return response
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        progress.report(progress_key, done=True)
        progress.current_key.reset(token)


@app.get("/generate-progress/{key}")
def generate_progress_endpoint(key: str) -> dict:
    run = progress.get(key) if PROGRESS_KEY_PATTERN.match(key) else None
    if run is None:
        raise HTTPException(status_code=404, detail="Ukjent kjøring")
    return run


@app.post("/suggest-teacher-swaps", response_model=TeacherSwapResponse)
def suggest_teacher_swaps_endpoint(payload: ScheduleRequest) -> TeacherSwapResponse:
    try:
        return suggest_teacher_swaps(payload)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# Desktop zip: the launcher points this at the built website, so one program serves everything.
# Mounted last so the API routes above take precedence.
_static_dir = os.environ.get("TIMEPLAN_STATIC_DIR")
if _static_dir and Path(_static_dir).is_dir():
    app.mount("/", StaticFiles(directory=_static_dir, html=True), name="frontend")
