# School Scheduler (Next.js + FastAPI + OR-Tools)

Minimal working school scheduling app with automatic timetable generation using CP-SAT.

## 1) Project Structure

```text
school-scheduler/
  backend/
    app/
      __init__.py
      main.py
      models.py
      solver.py
    requirements.txt
  frontend/
    app/
      globals.css
      layout.tsx
      page.tsx
    .eslintrc.json
    next-env.d.ts
    next.config.ts
    package.json
    tsconfig.json
  examples.request.json
  .gitignore
  README.md
```

## 2) Backend (FastAPI + OR-Tools)

- Health endpoint: `GET /health`
- Scheduler endpoint: `POST /generate-schedule`
- In-memory request payload only (no database)

Scheduling engine (`backend/app/engine.py`, CP-SAT v2):

- Blocks and forced lessons are fixed; every other lesson is placed by one CP-SAT model.
- Hard rules: no class/teacher/room clashes (by clock time), teacher unavailable times, same slot in
  week A and B (odd subjects: 2 lessons one week, 1 the other), max one lesson per subject per day
  (subjects marked "Dobbelttime" may have a back-to-back pair 1+2 or 3+4), teacher time on site
  <= 29 h x workload %, class A/B difference <= 2 x 90 min, sports-hall and room capacity.
- Soft goals in priority order: teacher avoid times, double lessons, max 3 lessons per teacher/day,
  A/B balance, class gaps, compact teacher days. 45-min tail lessons only as a last resort.
- Status is `success` only when every hour is placed, otherwise `partial` with reasons per subject.
- `warm_start_schedule` in the request continues from a previous result ("Fortsett søket").
- Rule definitions shared with the evaluator live in `backend/app/rules.py`.

Benchmark/evaluate a schedule against all rules:

```bash
cd backend
.\.venv\Scripts\python.exe evaluate_schedule.py run --name test --timeout 120
.\.venv\Scripts\python.exe evaluate_schedule.py run --name more --timeout 120 --warm-start eval_runs/test/response.json
```

Use this PC's solver from the deployed site: put the site address (e.g. `https://my-app.vercel.app`)
in `backend/cors_origins.txt`, run `start-local.bat`, then tick "Bruk løser på denne PC-en" in the
Generer tab.

## 3) Frontend (Next.js + TypeScript)

- Forms to add teachers, classes, timeslots, blocks, subjects
- Permanent meeting management with per-teacher busy vs preferred-busy states
- Generate button calls backend via `fetch()`
- Timetable grid: rows=timeslots, columns=classes

## 4) Example Request/Response

Example request file: `examples.request.json`

Example response (success):

```json
{
  "status": "success",
  "message": "Schedule generated successfully.",
  "schedule": [
    {
      "subject_id": "sub_math_8a",
      "subject_name": "Mathematics",
      "teacher_id": "t_alice",
      "class_ids": ["c_8a"],
      "timeslot_id": "tue_p1",
      "day": "Tuesday",
      "period": 1
    }
  ],
  "metadata": {
    "objective_value": 0.0,
    "wall_time_seconds": 0.02
  }
}
```

## 5) Run Instructions

### Backend

```bash
cd backend
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:3000.

## 6) Minimal Working Flow

1. Start backend and frontend
2. Add teachers/classes/timeslots/subjects (and optional blocks)
3. Click Generate Schedule
4. Inspect output in the timetable grid

## 7) Improvements (Next Iteration)

- Persist data in PostgreSQL
- Add edit/delete UI controls
- Add stronger optimization (gap minimization, preferred periods)
- Add validation for duplicate IDs and broken references
- Export timetable as CSV/PDF
