# DataF1 — Backend

FastAPI service that turns Formula 1 session data into graph-ready telemetry, race results, a circuit map, and short insight text.

The Flutter app in [DataF1-flutter](https://github.com/Vinit-Kshirsagar/DataF1-flutter) is the client. This repo does not store lap traces in Postgres. Postgres holds user accounts. Lap data comes from FastF1, and the three caches below keep a repeat graph from downloading the session again.

## What it serves

- Season calendar, sessions, and the drivers in a session
- Telemetry for throttle, brake, speed, lap time, and top speed
- A distance window of a lap, resampled so a short stretch stays detailed
- Throttle, brake, and speed extracted together and returned in one response
- A statistical summary immediately, and a Groq paragraph on a separate call
- Two-driver comparison
- Race and qualifying results
- Circuit outline and numbered corners, with each corner's distance along the lap
- Current World Drivers' and Constructors' Championship tables
- JWT registration and login

On startup the process warms Redis for the last three completed rounds: the season schedule, sessions, drivers, and telemetry for a short list of drivers. `GET /warmup` starts that again.

## Stack

| Concern | Library |
|---|---|
| API | FastAPI 0.110, Uvicorn 0.29 |
| F1 data | FastF1 3.8 |
| Response cache | Redis (redis-py 5) |
| Session memory | In-process LRU of 4 loaded sessions |
| Accounts | SQLAlchemy 2 async, Alembic, PostgreSQL |
| Auth | python-jose JWT, passlib bcrypt |
| Insights | Groq, `llama-3.1-8b-instant` |
| Validation | Pydantic 2 |

## Layout

```
app/
  main.py                 app, CORS, gzip, startup precache
  config.py               environment settings
  database.py             async Postgres
  redis_client.py         shared Redis client
  routers/                HTTP handlers
  schemas/                request and response models
  services/               FastF1 loading, caching, summaries
  models/                 user table
alembic/                  migrations (psycopg2 at migrate time)
tests/
requirements.txt
render.yaml               Render web service
```

## Run it locally

You need Python 3.11, Redis, and PostgreSQL.

```bash
git clone https://github.com/Vinit-Kshirsagar/DataF1-backend.git
cd DataF1-backend

python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# create .env — see below
alembic upgrade head
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

The API is at `http://127.0.0.1:8000`. Interactive docs are at `http://127.0.0.1:8000/docs`.

### Environment

Create a `.env` file in the repo root. Do not commit it.

```bash
DATABASE_URL=postgresql+asyncpg://postgres:password@localhost:5432/dataf1
REDIS_URL=redis://localhost:6379
JWT_SECRET=replace-with-a-long-random-string
FASTF1_CACHE_DIR=/tmp/fastf1
GROQ_API_KEY=
```

`GROQ_API_KEY` is optional. Without it, insight text stays the statistical summary. Alembic rewrites `postgresql+asyncpg://` to the sync driver when applying migrations.

## HTTP API

Public data routes do not require a token. `/auth/me` does.

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Liveness |
| GET | `/health` | Liveness plus Redis ping |
| GET | `/warmup` | Start background precache |
| GET | `/cache-status` | Counts of cached keys |
| POST | `/auth/register` | Create an account |
| POST | `/auth/login` | Access and refresh tokens |
| POST | `/auth/refresh` | New access token |
| GET | `/auth/me` | Current user |
| GET | `/races/metrics` | Metric names and units |
| GET | `/races/{year}` | Season calendar. Years 2018–2026 |
| GET | `/races/{year}/{round}/sessions` | Sessions in a weekend |
| GET | `/races/{year}/{round}/sessions/{session}/drivers` | Drivers in that session |
| GET | `/races/{year}/{round}/track?session=R` | Outline and corners |
| GET | `/races/{year}/{round}/results?session=R` | Classification. `R`, `Q`, `SQ`, `FP1`, `FP2`, `FP3` |
| GET | `/standings/{year}` | Drivers' and constructors' tables |
| POST | `/telemetry/warm` | Load a session into memory |
| POST | `/telemetry/` | One driver, one metric. Optional `window_start` and `window_end` |
| POST | `/telemetry/summary` | Groq paragraph for that series |
| POST | `/telemetry/compare` | Two drivers, one metric |
| POST | `/telemetry/compare/summary` | Groq paragraph for the overlay |

`lap_number` of `0` means the fastest lap. Throttle, brake, and speed responses also include the other two channels under `channels`.

A telemetry body looks like this:

```json
{
  "year": 2026,
  "round": 22,
  "session": "R",
  "driver": "VER",
  "metric": "throttle",
  "lap_number": 0
}
```

## How a graph request is answered

1. Redis, if that exact series was stored in the last 12 hours.
2. Otherwise the in-memory FastF1 session, shared by concurrent callers for the same weekend.
3. Otherwise the FastF1 files under `FASTF1_CACHE_DIR`, then the F1 APIs.

JSON responses use these lifetimes: calendar and results 24 hours, sessions and drivers 6 hours, telemetry and summaries 12 hours, championship tables 30 minutes. The track map is cached for 24 hours under `track:v3:{year}:{round}:{session}`.

The first call returns a one-line statistical summary. `POST /telemetry/summary` writes the Groq text under a separate key and later graph reads pick it up.

## How caching works

A graph request walks three stores, in this order. The first one that has the data answers.

1. **Redis** holds the finished JSON: a driver's series, a comparison, a summary, the calendar, results, standings, and the track map. Keys include year, round, session, driver, metric, and lap. A corner or slider window is stored under its own key (`:w{start}-{end}`), so zooming in does not replace the full-lap series. Throttle, brake, and speed are extracted together and saved as sibling keys, so switching metric after the first fetch is a cache hit.
2. **An in-process session cache** keeps up to four loaded FastF1 sessions. Callers for the same weekend share one load, so two drivers requested at once do not download the session twice. `POST /telemetry/warm` fills this cache before a driver is chosen.
3. **FastF1's file cache** at `FASTF1_CACHE_DIR` (default `/tmp/fastf1`) keeps the raw downloads. A miss here is the slow path: FastF1 fetches from the F1 timing APIs, then the result is written back to Redis.

On startup the process precaches the last three completed rounds: the calendar, sessions, drivers, and telemetry for a short list of drivers. That is what makes the first opens in the app fast after a restart. `GET /warmup` starts the same job again. Championship tables come from the Jolpica Ergast API and sit in Redis for 30 minutes, separate from the FastF1 data.

## Tests and checks

```bash
pytest tests/
black app/
flake8 app/
mypy app/
```

## Deploy

`render.yaml` describes a Python web service on Render, with Postgres and Redis supplied as environment variables and a disk mounted at `/tmp/fastf1` for the FastF1 file cache. Set `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, and `GROQ_API_KEY` in the host's dashboard.
