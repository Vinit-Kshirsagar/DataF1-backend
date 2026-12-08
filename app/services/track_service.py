import asyncio
import json
import logging
from typing import Optional

import numpy as np
from fastf1 import api
from fastf1.core import Telemetry
from fastf1.mvapi import get_circuit_info as load_circuit_info

from app.redis_client import get_redis
from app.schemas.track import TrackCorner, TrackPoint, TrackResponse
from app.services import session_cache
from app.services.session_cache import _load_car_data_only

logger = logging.getLogger(__name__)

TRACK_TTL = 60 * 60 * 24


async def get_track(year: int, round_number: int, session_key: str) -> TrackResponse:
    cache_key = f"track:v3:{year}:{round_number}:{session_key}"
    redis = await get_redis()
    cached = await redis.get(cache_key)
    if cached:
        return TrackResponse(**json.loads(cached))

    session = await session_cache.get_loaded_session(
        year, round_number, session_key, telemetry=False, laps=True
    )
    outline, corners = await asyncio.to_thread(_build_track, session)
    if not outline and not corners:
        raise ValueError(f"No track map for {year} R{round_number} {session_key}")

    response = TrackResponse(
        year=year,
        round=round_number,
        session=session_key,
        outline=[TrackPoint(**p) for p in outline],
        corners=[TrackCorner(**c) for c in corners],
    )
    try:
        await redis.setex(cache_key, TRACK_TTL, json.dumps(response.model_dump()))
    except Exception as e:
        logger.warning(f"Failed to cache track: {e}")
    return response


def _build_track(session) -> tuple[list[dict], list[dict]]:
    corners: list[dict] = []
    outline: list[dict] = []
    rotation = 0.0
    info = None
    try:
        meeting = (getattr(session, "session_info", None) or {}).get("Meeting") or {}
        circuit_key = (meeting.get("Circuit") or {}).get("Key")
        year = int(session.event.year)
        if circuit_key is not None:
            info = load_circuit_info(year=year, circuit_key=int(circuit_key))
    except Exception as e:
        logger.warning(f"Circuit info unavailable: {e}")

    reference = None
    try:
        reference = session.laps.pick_fastest()
    except Exception:
        reference = None

    if info is not None:
        rotation = float(getattr(info, "rotation", 0) or 0)
        if reference is not None:
            try:
                _ensure_reference_channels(session, reference)
                info.add_marker_distance(reference_lap=reference)
            except Exception as e:
                logger.info(f"Corner distances unavailable: {e}")
        for _, row in info.corners.iterrows():
            number = _safe_int(row.get("Number"))
            if number is None:
                continue
            letter = row.get("Letter")
            letter_s = "" if letter is None or str(letter) == "nan" else str(letter)
            corners.append(
                {
                    "number": number,
                    "letter": letter_s,
                    "x": float(row["X"]),
                    "y": float(row["Y"]),
                    "distance": _safe_float(row.get("Distance")),
                }
            )
        corners.sort(key=lambda c: (c["number"], c["letter"]))

    if reference is not None:
        try:
            tel = reference.get_telemetry()
            if tel is not None and len(tel) > 2 and "X" in tel.columns and "Y" in tel.columns:
                step = max(1, len(tel) // 220)
                sampled = tel.iloc[::step]
                angle = np.deg2rad(rotation)
                rot = np.array(
                    [[np.cos(angle), np.sin(angle)], [-np.sin(angle), np.cos(angle)]]
                )
                xy = sampled.loc[:, ["X", "Y"]].to_numpy(dtype=float)
                # Corner X/Y are already in map space. Rotate the lap trace to match.
                rotated = xy @ rot if abs(rotation) > 0.5 else xy
                outline = [
                    {"x": float(p[0]), "y": float(p[1])}
                    for p in rotated
                    if np.isfinite(p[0]) and np.isfinite(p[1])
                ]
                if corners and not _same_frame(outline, corners):
                    outline = []
        except Exception as e:
            logger.info(f"Track outline from telemetry failed: {e}")

    if not outline and corners:
        outline = [{"x": c["x"], "y": c["y"]} for c in corners]
    return outline, corners


def _same_frame(outline: list[dict], corners: list[dict]) -> bool:
    """True when the lap trace and the corner markers share one coordinate frame."""
    if len(outline) < 2 or not corners:
        return False
    ox = [p["x"] for p in outline]
    oy = [p["y"] for p in outline]
    cx = [c["x"] for c in corners]
    cy = [c["y"] for c in corners]
    oc = (sum(ox) / len(ox), sum(oy) / len(oy))
    cc = (sum(cx) / len(cx), sum(cy) / len(cy))
    span = max(max(ox) - min(ox), max(oy) - min(oy), 1.0)
    return abs(oc[0] - cc[0]) < span * 0.6 and abs(oc[1] - cc[1]) < span * 0.6


def _ensure_reference_channels(session, lap) -> None:
    """Load car and position samples for the reference driver so corner distances exist."""
    driver_number = str(lap["DriverNumber"])
    car = getattr(session, "_car_data", None) or {}
    if driver_number not in car:
        _load_car_data_only(session)
    pos = getattr(session, "_pos_data", None) or {}
    if driver_number in pos and len(pos[driver_number]) > 0:
        return
    try:
        raw = api.position_data(session.api_path, livedata=None)
    except api.SessionNotAvailableError:
        raw = {}
    if not raw or driver_number not in raw:
        return
    if getattr(session, "t0_date", None) is None:
        session._calculate_t0_date(getattr(session, "_car_data", {}) or {}, raw)
    frame = Telemetry(
        raw[driver_number].drop(labels="Time", axis=1),
        session=session,
        driver=driver_number,
        _cast_default_cols=True,
    )
    frame["Date"] = frame["Date"].dt.round("ms")
    frame["Time"] = frame["Date"] - session.t0_date
    frame["SessionTime"] = frame["Time"]
    session._pos_data = dict(pos)
    session._pos_data[driver_number] = frame


def _safe_int(value) -> Optional[int]:
    try:
        f = float(value)
        if np.isnan(f):
            return None
        return int(f)
    except (TypeError, ValueError):
        return None


def _safe_float(value) -> Optional[float]:
    try:
        f = float(value)
        if np.isnan(f):
            return None
        return f
    except (TypeError, ValueError):
        return None
