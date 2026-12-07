import asyncio
import logging
import os
from collections import OrderedDict
from typing import Tuple

import fastf1
from fastf1 import api
from fastf1.core import Telemetry

from app.config import settings

logger = logging.getLogger(__name__)

os.makedirs(settings.FASTF1_CACHE_DIR, exist_ok=True)
fastf1.Cache.enable_cache(settings.FASTF1_CACHE_DIR)

# Keep recent sessions in RAM to avoid repeated disk unpickling
MAX_CACHED_SESSIONS = 4

_SessionKey = Tuple[int, int, str]
_cache: OrderedDict[_SessionKey, dict] = OrderedDict()
_locks: dict[_SessionKey, asyncio.Lock] = {}
_registry_lock = asyncio.Lock()

# Priority gate: background precaching yields whenever a live user request is active
_active_user_requests = 0
_user_idle_event = asyncio.Event()
_user_idle_event.set()


class user_request_priority:
    """Async context manager that pauses background precaching while a user request runs."""

    async def __aenter__(self):
        global _active_user_requests
        _active_user_requests += 1
        _user_idle_event.clear()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        global _active_user_requests
        _active_user_requests = max(0, _active_user_requests - 1)
        if _active_user_requests == 0:
            _user_idle_event.set()


async def wait_until_user_idle() -> None:
    """Called by background precache tasks so they never starve live user requests."""
    await _user_idle_event.wait()


async def _get_key_lock(key: _SessionKey) -> asyncio.Lock:
    async with _registry_lock:
        lock = _locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _locks[key] = lock
        return lock


def _load_car_data_only(session) -> None:
    """
    Load only car_data (Speed, Throttle, Brake, RPM, nGear, DRS) and skip
    heavy position_data downloads/parsing.
    """
    try:
        car_data = api.car_data(session.api_path, livedata=None)
    except api.SessionNotAvailableError:
        logger.warning("Car telemetry data is unavailable!")
        car_data = {}

    if not car_data:
        raise ValueError("Car telemetry data is unavailable for this session")

    session._calculate_t0_date(car_data, {})
    session._car_data = {}
    session._pos_data = {}

    for drv in session.drivers:
        try:
            drv_car = Telemetry(
                car_data[drv].drop(labels="Time", axis=1),
                session=session,
                driver=drv,
                _cast_default_cols=True,
            )
        except KeyError:
            continue

        drv_car["Date"] = drv_car["Date"].dt.round("ms")
        drv_car["Time"] = drv_car["Date"] - session.t0_date
        drv_car["SessionTime"] = drv_car["Time"]
        session._car_data[drv] = drv_car

    if hasattr(session, "_laps"):
        session._laps["LapStartDate"] = session._laps["LapStartTime"] + session.t0_date


def _load_session_sync(
    year: int,
    round_number: int,
    session_key: str,
    telemetry: bool,
    laps: bool,
    existing_session=None,
):
    session = existing_session or fastf1.get_session(year, round_number, session_key)

    if existing_session is None:
        session.load(
            telemetry=False,
            weather=False,
            messages=False,
            laps=laps,
            livedata=None,
        )
    elif laps and getattr(session, "_laps", None) is None:
        session.load(
            telemetry=False,
            weather=False,
            messages=False,
            laps=True,
            livedata=None,
        )

    if not getattr(session, "drivers", None):
        raise ValueError(f"No session data available for {year} R{round_number} {session_key}")

    if telemetry and getattr(session, "f1_api_support", False):
        if getattr(session, "_car_data", None) is None:
            _load_car_data_only(session)

    return session


async def get_loaded_session(
    year: int,
    round_number: int,
    session_key: str,
    *,
    telemetry: bool = False,
    laps: bool = True,
):
    """
    Return a loaded FastF1 Session from the in-memory LRU cache or load it
    in a worker thread. Concurrent callers for the same session share one load.
    """
    key: _SessionKey = (year, round_number, session_key)
    lock = await _get_key_lock(key)

    async with lock:
        entry = _cache.get(key)
        if entry is not None:
            has_tel = entry["telemetry"]
            has_laps = entry["laps"]
            if (not telemetry or has_tel) and (not laps or has_laps):
                _cache.move_to_end(key)
                return entry["session"]

            logger.info(f"SessionCache UPGRADE: {key} telemetry={telemetry} laps={laps}")
            session = await asyncio.to_thread(
                _load_session_sync,
                year,
                round_number,
                session_key,
                telemetry or has_tel,
                laps or has_laps,
                entry["session"],
            )
            entry["session"] = session
            entry["telemetry"] = telemetry or has_tel
            entry["laps"] = laps or has_laps
            _cache.move_to_end(key)
            return session

        logger.info(f"SessionCache MISS: {key} telemetry={telemetry} laps={laps}")
        session = await asyncio.to_thread(
            _load_session_sync,
            year,
            round_number,
            session_key,
            telemetry,
            laps,
            None,
        )

        _cache[key] = {
            "session": session,
            "telemetry": telemetry,
            "laps": laps,
        }
        _cache.move_to_end(key)
        while len(_cache) > MAX_CACHED_SESSIONS:
            evicted_key, _ = _cache.popitem(last=False)
            logger.info(f"SessionCache EVICT: {evicted_key}")

        return session


def clear_session_cache() -> None:
    _cache.clear()
