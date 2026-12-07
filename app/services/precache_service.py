import asyncio
import logging
from datetime import datetime

import fastf1
import pandas as pd

from app.redis_client import get_redis
from app.services import races_service, session_cache, telemetry_service

logger = logging.getLogger(__name__)

PRIORITY_DRIVERS = ["VER", "NOR", "LEC", "HAM", "RUS", "SAI", "ANT", "PIA"]
# Fetching "throttle" extracts & caches "speed" and "brake" in the same pass
PRIORITY_METRICS = ["throttle", "lap_time"]
LAST_N_RACES = 3


def _is_session_missing(exc: Exception) -> bool:
    """True only when the whole session has no data, not one driver or lap."""
    msg = str(exc).lower()
    return "no session data" in msg or "unavailable for this session" in msg


def _get_completed_rounds_sync(year: int) -> tuple[list[int], list[int]]:
    """Return (last_n_completed_rounds, all_valid_rounds) safely in a thread."""
    schedule = fastf1.get_event_schedule(year, include_testing=False)
    if schedule.empty:
        return [1], [1]

    valid_rounds = [int(r) for r in schedule["RoundNumber"].tolist() if int(r) > 0]
    event_dates = pd.to_datetime(schedule["EventDate"], errors="coerce").dt.tz_localize(None)
    # Require event date to be strictly before today (UTC) so ongoing race-day
    # events without published telemetry aren't treated as completed yet.
    today_midnight = pd.Timestamp.utcnow().tz_localize(None).normalize()

    past = schedule[event_dates < today_midnight]
    if past.empty:
        return (valid_rounds[:1] or [1]), valid_rounds

    completed = [int(r) for r in past["RoundNumber"].tolist() if int(r) > 0]
    return completed[-LAST_N_RACES:], valid_rounds


async def get_completed_rounds(year: int) -> list[int]:
    """Get the last N completed race rounds without blocking the event loop."""
    try:
        completed, _ = await asyncio.to_thread(_get_completed_rounds_sync, year)
        return completed
    except Exception as e:
        logger.warning(f"Could not get completed rounds: {e}")
        return [1]


async def precache_race_schedule(year: int) -> None:
    """Pre-cache full season schedule — never changes."""
    try:
        logger.info(f"Pre-caching {year} schedule...")
        await races_service.get_races(year)
        logger.info("✓ Schedule cached")
    except Exception as e:
        logger.error(f"Schedule cache failed: {e}")


async def precache_all_sessions_and_drivers(year: int, rounds: list[int]) -> None:
    """Pre-cache sessions + drivers for given rounds."""
    for round_number in rounds:
        try:
            logger.info(f"Pre-caching sessions+drivers R{round_number}...")
            sessions = await races_service.get_sessions(year, round_number)
            for session in sessions:
                try:
                    await races_service.get_drivers(year, round_number, session.key)
                    logger.info(f"  ✓ R{round_number} {session.name} drivers")
                except Exception as e:
                    logger.warning(f"  ✗ R{round_number} {session.name}: {e}")
        except Exception as e:
            logger.error(f"Sessions cache failed R{round_number}: {e}")


async def precache_telemetry_batch(year: int, rounds: list[int]) -> None:
    """Pre-cache Race (then Qualifying) telemetry for priority drivers × metrics."""
    redis = await get_redis()

    # Warm Race ('R') for all 3 recent rounds first, then Qualifying ('Q'),
    # most recent round first, yielding whenever a user request is active.
    for session_key in ("R", "Q"):
        for round_number in reversed(rounds):
            logger.info(f"Pre-caching telemetry R{round_number} {session_key}...")
            session_unavailable = False
            for driver in PRIORITY_DRIVERS:
                if session_unavailable:
                    break
                for metric in PRIORITY_METRICS:
                    await session_cache.wait_until_user_idle()
                    cache_key = (
                        f"telemetry:{year}:{round_number}:{session_key}"
                        f":{driver}:{metric}:0"
                    )
                    try:
                        if await redis.get(cache_key):
                            continue

                        await telemetry_service.get_telemetry(
                            year=year,
                            round_number=round_number,
                            session_key=session_key,
                            driver_code=driver,
                            metric=metric,
                            lap_number=0,
                        )
                        logger.info(f"  ✓ R{round_number} {session_key} {driver} {metric}")
                        await asyncio.sleep(0.05)
                    except ValueError as e:
                        # One driver with no trace must not skip the rest of the session.
                        if _is_session_missing(e):
                            logger.warning(f"  ✗ R{round_number} {session_key} unavailable: {e}")
                            session_unavailable = True
                            break
                        logger.warning(f"  ✗ R{round_number} {session_key} {driver} {metric}: {e}")
                    except Exception as e:
                        logger.warning(f"  ✗ R{round_number} {session_key} {driver} {metric}: {e}")


async def run_startup_precache() -> None:
    """Full pre-cache — runs in background on startup."""
    year = datetime.now().year
    logger.info("═══ DataF1 startup pre-cache starting ═══")

    try:
        rounds, valid_rounds = await asyncio.to_thread(_get_completed_rounds_sync, year)
    except Exception as e:
        logger.warning(f"Completed rounds lookup failed: {e}")
        rounds, valid_rounds = [1], [1]

    logger.info(f"Pre-caching last {LAST_N_RACES} rounds: {rounds}")

    # 1. Race schedule (fast)
    await precache_race_schedule(year)

    # 2. Sessions + drivers for last 3 races + next valid race (if any)
    all_rounds_to_cache = list(rounds)
    if rounds:
        next_round = max(rounds) + 1
        if next_round in valid_rounds and next_round not in all_rounds_to_cache:
            all_rounds_to_cache.append(next_round)
    await precache_all_sessions_and_drivers(year, all_rounds_to_cache)

    # 3. Telemetry for last 3 completed races (most recent first)
    await precache_telemetry_batch(year, rounds)

    logger.info("═══ Pre-cache complete ═══")
