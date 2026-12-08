import asyncio
import json
import logging
from typing import Optional

import numpy as np

from app.redis_client import get_redis
from app.schemas.telemetry import (
    ComparisonDriver,
    ComparisonResponse,
    DataPoint,
    LapInfo,
    TelemetryResponse,
)
from app.services import session_cache, summary_service

logger = logging.getLogger(__name__)

TELEMETRY_TTL = 60 * 60 * 12
TARGET_POINTS = 300

METRIC_META = {
    "throttle":  {"label": "Throttle",  "unit": "%",    "channel": "Throttle"},
    "brake":     {"label": "Brake",     "unit": "%",    "channel": "Brake"},
    "speed":     {"label": "Speed",     "unit": "km/h", "channel": "Speed"},
    "lap_time":  {"label": "Lap Time",  "unit": "s",    "channel": None},
    "top_speed": {"label": "Top Speed", "unit": "km/h", "channel": None},
}

CHANNEL_METRICS = ("throttle", "brake", "speed")


def _safe_float(value) -> Optional[float]:
    try:
        f = float(value)
        if np.isnan(f) or np.isinf(f):
            return None
        return round(f, 4)
    except (TypeError, ValueError):
        return None


def _smooth_and_resample(
    x_raw: np.ndarray,
    y_raw: np.ndarray,
    n_points: int,
    channel: str,
    x0: Optional[float] = None,
    x1: Optional[float] = None,
) -> list[DataPoint]:
    """Resample to even grid, smooth, keep x in real metres."""
    mask = np.isfinite(x_raw) & np.isfinite(y_raw)
    if x0 is not None and x1 is not None:
        mask = mask & (x_raw >= x0) & (x_raw <= x1)
    x_raw, y_raw = x_raw[mask], y_raw[mask]
    if len(x_raw) < 2:
        return []
    sort_idx = np.argsort(x_raw)
    x_raw, y_raw = x_raw[sort_idx], y_raw[sort_idx]
    x_even = np.linspace(x_raw[0], x_raw[-1], n_points)
    y_interp = np.interp(x_even, x_raw, y_raw)
    window = 3 if channel == "Brake" else (7 if channel == "Throttle" else 5)
    kernel = np.ones(window) / window
    y_smooth = np.convolve(y_interp, kernel, mode="same")
    if channel in ("Throttle", "Brake"):
        y_smooth = np.clip(y_smooth, 0, 100)
    return [
        DataPoint(x=round(float(x_even[i]), 1), y=round(float(y_smooth[i]), 2))
        for i in range(n_points)
    ]


def _get_lap_car_telemetry(lap):
    """Prefer car_data + add_distance() (no position_data needed); fallback to get_telemetry()."""
    try:
        car = lap.get_car_data()
        if car is not None and len(car) > 0:
            if "Distance" not in car.columns:
                car = car.add_distance()
            return car
    except Exception:
        pass
    return lap.get_telemetry()


def _extract_all_lap_channels(
    lap,
    x0: Optional[float] = None,
    x1: Optional[float] = None,
) -> dict[str, list[DataPoint]]:
    """Extract throttle, brake, and speed in a single car_data call."""
    out: dict[str, list[DataPoint]] = {}
    try:
        tel = _get_lap_car_telemetry(lap)
        if tel is None or len(tel) == 0 or "Distance" not in tel.columns:
            return out
        x_raw = tel["Distance"].values.astype(float)
        for m_key in CHANNEL_METRICS:
            channel = METRIC_META[m_key]["channel"]
            if channel not in tel.columns:
                continue
            y_raw = tel[channel].values.astype(float)
            if channel == "Brake":
                y_raw = (y_raw > 0).astype(float) * 100.0
            pts = _smooth_and_resample(x_raw, y_raw, TARGET_POINTS, channel, x0, x1)
            if pts:
                out[m_key] = pts
    except Exception as e:
        logger.warning(f"Lap telemetry extraction failed: {e}")
    return out


def _extract_lap_telemetry(lap, channel: str) -> list[DataPoint]:
    """Extract smoothed distance-based telemetry for one lap."""
    try:
        tel = _get_lap_car_telemetry(lap)
        if tel is None or len(tel) == 0 or channel not in tel.columns:
            return []
        x_raw = tel["Distance"].values.astype(float)
        y_raw = tel[channel].values.astype(float)
        if channel == "Brake":
            y_raw = (y_raw > 0).astype(float) * 100.0
        return _smooth_and_resample(x_raw, y_raw, TARGET_POINTS, channel)
    except Exception as e:
        logger.warning(f"Lap telemetry extraction failed: {e}")
        return []


def _extract_top_speeds_fast(session, laps, driver_code: str) -> tuple[list[DataPoint], bool]:
    """
    Compute per-lap top speed using O(log N) searchsorted slicing on session.car_data
    instead of calling lap.get_telemetry() 60+ times.
    """
    data_points: list[DataPoint] = []
    partial = False

    # Try fast car_data slicing first
    car_df = None
    try:
        driver_num = None
        if not laps.empty and "DriverNumber" in laps.columns:
            driver_num = str(laps.iloc[0]["DriverNumber"])
        if driver_num and hasattr(session, "car_data") and driver_num in session.car_data:
            car_df = session.car_data[driver_num]
    except Exception:
        car_df = None

    if car_df is not None and len(car_df) > 0 and "SessionTime" in car_df.columns and "Speed" in car_df.columns:
        car_times = car_df["SessionTime"].values
        car_speeds = car_df["Speed"].values.astype(float)
        for _, lap in laps.iterrows():
            ln = _safe_float(lap.get("LapNumber"))
            if ln is None:
                continue
            start_t = lap.get("LapStartTime")
            end_t = lap.get("Time")
            if start_t is None or end_t is None:
                partial = True
                continue
            try:
                i0 = int(np.searchsorted(car_times, start_t, side="left"))
                i1 = int(np.searchsorted(car_times, end_t, side="right"))
                if i1 <= i0:
                    partial = True
                    continue
                seg = car_speeds[i0:i1]
                valid = seg[np.isfinite(seg)]
                if len(valid) == 0:
                    partial = True
                    continue
                max_speed = _safe_float(np.max(valid))
                if max_speed and max_speed > 100:
                    data_points.append(DataPoint(x=ln, y=max_speed))
            except Exception:
                partial = True
        return data_points, partial

    # Fallback if car_data dict is unavailable
    for _, lap in laps.iterrows():
        ln = _safe_float(lap.get("LapNumber"))
        if ln is None:
            continue
        try:
            tel = lap.get_telemetry()
            if tel is None or len(tel) == 0:
                partial = True
                continue
            max_speed = _safe_float(tel["Speed"].dropna().max())
            if max_speed and max_speed > 100:
                data_points.append(DataPoint(x=ln, y=max_speed))
        except Exception:
            partial = True
    return data_points, partial


def _build_lap_infos(laps, fastest_lap_num: Optional[int]) -> list[LapInfo]:
    """Build lap list for the picker sheet."""
    infos = []
    for _, lap in laps.iterrows():
        ln = _safe_float(lap.get("LapNumber"))
        if ln is None:
            continue
        ln_int = int(ln)
        lt = lap.get("LapTime")
        seconds = None
        try:
            if hasattr(lt, "total_seconds"):
                s = lt.total_seconds()
                if 60 < s < 300:
                    seconds = round(s, 3)
        except Exception:
            pass
        infos.append(LapInfo(
            lap_number=ln_int,
            lap_time=seconds,
            is_fastest=(ln_int == fastest_lap_num),
        ))
    return sorted(infos, key=lambda x: x.lap_number)


def _driver_meta(session, driver_code: str) -> tuple[str, str]:
    results = session.results
    driver_row = results[results["Abbreviation"] == driver_code]
    if not driver_row.empty:
        return (
            str(driver_row.iloc[0].get("FullName", driver_code)),
            str(driver_row.iloc[0].get("TeamName", "Unknown")),
        )
    return driver_code, "Unknown"


def _clip_points(
    points: list[DataPoint],
    x0: Optional[float],
    x1: Optional[float],
) -> list[DataPoint]:
    if x0 is None or x1 is None:
        return points
    clipped = [p for p in points if x0 <= p.x <= x1]
    return clipped if len(clipped) >= 2 else points


def _extract_telemetry_sync(
    session,
    driver_code: str,
    metric: str,
    lap_number: int,
    window_start: Optional[float] = None,
    window_end: Optional[float] = None,
) -> dict:
    """Synchronous extraction run in a worker thread."""
    driver_full_name, team = _driver_meta(session, driver_code)
    laps = session.laps.pick_drivers(driver_code)
    partial = False
    data_points: list[DataPoint] = []
    extra_channels: dict[str, list[DataPoint]] = {}
    fastest_lap_time: Optional[float] = None
    total_laps = len(laps)
    selected_lap = lap_number

    fastest_lap_num = None
    try:
        fl = laps.pick_fastest()
        fastest_lap_num = int(fl.get("LapNumber"))
    except Exception:
        pass

    lap_infos = _build_lap_infos(laps, fastest_lap_num)

    if metric == "lap_time":
        for _, lap in laps.iterrows():
            ln = _safe_float(lap.get("LapNumber"))
            lt = lap.get("LapTime")
            if ln is None:
                continue
            try:
                s = lt.total_seconds() if hasattr(lt, "total_seconds") else None
                if s and 60 < s < 300:
                    data_points.append(DataPoint(x=ln, y=round(s, 3)))
            except Exception:
                partial = True
        if data_points:
            fastest_lap_time = min(dp.y for dp in data_points)
        data_points = _clip_points(data_points, window_start, window_end)
        selected_lap = 0

    elif metric == "top_speed":
        data_points, partial = _extract_top_speeds_fast(session, laps, driver_code)
        data_points = _clip_points(data_points, window_start, window_end)
        selected_lap = 0

    else:
        try:
            if lap_number == 0:
                target_lap = laps.pick_fastest()
                selected_lap = fastest_lap_num or 0
            else:
                mask = laps["LapNumber"] == lap_number
                if not mask.any():
                    raise ValueError(f"Lap {lap_number} not found for {driver_code}")
                target_lap = laps[mask].iloc[0]
                selected_lap = lap_number

            all_channels = _extract_all_lap_channels(target_lap, window_start, window_end)
            data_points = all_channels.get(metric, [])
            for m_key, pts in all_channels.items():
                if m_key != metric and pts:
                    extra_channels[m_key] = pts

            lt = target_lap.get("LapTime")
            if lt is not None:
                try:
                    fastest_lap_time = round(lt.total_seconds(), 3)
                except Exception:
                    pass
            if not data_points:
                partial = True
        except ValueError:
            raise
        except Exception as e:
            logger.warning(f"Lap telemetry failed for {driver_code}: {e}")
            partial = True

    if not data_points:
        raise ValueError(f"No telemetry data available for {driver_code} {metric}")

    return {
        "driver_full_name": driver_full_name,
        "team": team,
        "data_points": data_points,
        "extra_channels": extra_channels,
        "total_laps": total_laps,
        "fastest_lap_time": fastest_lap_time,
        "selected_lap": selected_lap,
        "lap_infos": lap_infos,
        "partial": partial,
    }


def _telemetry_cache_key(
    year: int,
    round_number: int,
    session_key: str,
    driver_code: str,
    metric: str,
    lap_number: int,
) -> str:
    return (
        f"telemetry:{year}:{round_number}:{session_key}"
        f":{driver_code}:{metric}:{lap_number}"
    )


def _summary_cache_key(
    year: int,
    round_number: int,
    session_key: str,
    driver_code: str,
    metric: str,
    lap_number: int,
) -> str:
    return (
        f"summary:{year}:{round_number}:{session_key}"
        f":{driver_code}:{metric}:{lap_number}"
    )


def _parse_points(raw_points) -> list[DataPoint]:
    points: list[DataPoint] = []
    for point in raw_points or []:
        if isinstance(point, dict):
            points.append(DataPoint(**point))
        elif isinstance(point, DataPoint):
            points.append(point)
    return points


async def _channels_from_redis(
    redis,
    year: int,
    round_number: int,
    session_key: str,
    driver_code: str,
    lap_number: int,
    metric: str,
) -> dict[str, list[DataPoint]]:
    """Read sibling channel series already stored under their own keys."""
    channels: dict[str, list[DataPoint]] = {}
    for m_key in CHANNEL_METRICS:
        if m_key == metric:
            continue
        raw = await redis.get(
            _telemetry_cache_key(year, round_number, session_key, driver_code, m_key, lap_number)
        )
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        points = _parse_points(payload.get("data"))
        if points:
            channels[m_key] = points
        for other_key, other_pts in (payload.get("channels") or {}).items():
            if other_key == metric or other_key in channels or other_key not in CHANNEL_METRICS:
                continue
            parsed = _parse_points(other_pts)
            if parsed:
                channels[other_key] = parsed
    return channels


async def _store_series(
    redis,
    year: int,
    round_number: int,
    session_key: str,
    driver_code: str,
    lap_number: int,
    base_kwargs: dict,
    series: dict[str, list[DataPoint]],
) -> None:
    """Write every extracted series, each carrying the other channels."""
    for m_key, pts in series.items():
        meta = METRIC_META[m_key]
        quick = summary_service.build_quick_summary(
            driver=driver_code,
            metric=m_key,
            data_points=[{"x": dp.x, "y": dp.y} for dp in pts],
            fastest_lap=base_kwargs.get("fastest_lap"),
        )
        resp = TelemetryResponse(
            **base_kwargs,
            metric=m_key,
            metric_label=meta["label"],
            metric_unit=meta["unit"],
            data=pts,
            channels={k: v for k, v in series.items() if k != m_key},
            summary=quick,
        )
        await redis.setex(
            _telemetry_cache_key(year, round_number, session_key, driver_code, m_key, lap_number),
            TELEMETRY_TTL,
            json.dumps(resp.model_dump()),
        )


async def get_telemetry(
    year: int,
    round_number: int,
    session_key: str,
    driver_code: str,
    metric: str,
    lap_number: int = 0,
    window_start: Optional[float] = None,
    window_end: Optional[float] = None,
) -> TelemetryResponse:
    """
    Fetch telemetry for a driver + metric.
    Returns graph data immediately without blocking on LLM summary generation.
    """
    if metric not in METRIC_META:
        raise ValueError(f"Unknown metric: {metric}")

    windowed = (
        window_start is not None
        and window_end is not None
        and window_end > window_start
    )
    cache_key = _telemetry_cache_key(
        year, round_number, session_key, driver_code, metric, lap_number
    )
    if windowed:
        cache_key += f":w{int(round(window_start))}-{int(round(window_end))}"
    summary_key = _summary_cache_key(
        year, round_number, session_key, driver_code, metric, lap_number
    )
    redis = await get_redis()

    cached = await redis.get(cache_key)
    if cached:
        logger.info(f"Cache HIT: {cache_key}")
        resp = TelemetryResponse(**json.loads(cached))
        cached_summary = await redis.get(summary_key)
        if cached_summary and not windowed:
            resp.summary = cached_summary
        if metric in CHANNEL_METRICS and not resp.channels and not windowed:
            resp.channels = await _channels_from_redis(
                redis, year, round_number, session_key, driver_code, lap_number, metric
            )
        return resp

    logger.info(f"Cache MISS: {cache_key}")

    needs_telemetry = metric != "lap_time"
    session = await session_cache.get_loaded_session(
        year, round_number, session_key, telemetry=needs_telemetry, laps=True
    )

    extracted = await asyncio.to_thread(
        _extract_telemetry_sync,
        session,
        driver_code,
        metric,
        lap_number,
        window_start if windowed else None,
        window_end if windowed else None,
    )

    data_points = extracted["data_points"]
    cached_summary = await redis.get(summary_key)
    summary = cached_summary or summary_service.build_quick_summary(
        driver=driver_code,
        metric=metric,
        data_points=[{"x": dp.x, "y": dp.y} for dp in data_points],
        fastest_lap=extracted["fastest_lap_time"],
    )

    meta = METRIC_META[metric]
    base_kwargs = dict(
        year=year,
        round=round_number,
        session=session_key,
        driver=driver_code,
        driver_full_name=extracted["driver_full_name"],
        team=extracted["team"],
        total_laps=extracted["total_laps"],
        fastest_lap=extracted["fastest_lap_time"],
        selected_lap=extracted["selected_lap"],
        laps=extracted["lap_infos"],
        partial=extracted["partial"],
    )

    series = {metric: data_points}
    if metric in CHANNEL_METRICS:
        series.update(extracted["extra_channels"])

    response = TelemetryResponse(
        **base_kwargs,
        metric=metric,
        metric_label=meta["label"],
        metric_unit=meta["unit"],
        data=data_points,
        channels={k: v for k, v in series.items() if k != metric},
        summary=summary,
    )

    try:
        if windowed:
            await redis.setex(cache_key, TELEMETRY_TTL, json.dumps(response.model_dump()))
        else:
            await _store_series(
                redis,
                year,
                round_number,
                session_key,
                driver_code,
                lap_number,
                base_kwargs,
                series,
            )
    except Exception as e:
        logger.warning(f"Failed to cache: {e}")

    return response


async def get_or_generate_summary(
    year: int,
    round_number: int,
    session_key: str,
    driver_code: str,
    metric: str,
    lap_number: int = 0,
) -> str:
    """Return cached AI summary or generate it asynchronously via Groq."""
    if metric not in METRIC_META:
        raise ValueError(f"Unknown metric: {metric}")

    summary_key = _summary_cache_key(
        year, round_number, session_key, driver_code, metric, lap_number
    )
    redis = await get_redis()
    cached_summary = await redis.get(summary_key)
    if cached_summary:
        return cached_summary

    tel_resp = await get_telemetry(
        year=year,
        round_number=round_number,
        session_key=session_key,
        driver_code=driver_code,
        metric=metric,
        lap_number=lap_number,
    )

    race_name = f"Round {round_number}"
    try:
        session = await session_cache.get_loaded_session(
            year, round_number, session_key, telemetry=False, laps=False
        )
        race_name = str(session.event.get("EventName", race_name))
    except Exception:
        pass

    summary = await summary_service.generate_summary(
        driver=driver_code,
        team=tel_resp.team,
        metric=metric,
        session=session_key,
        race=race_name,
        year=year,
        data_points=[{"x": dp.x, "y": dp.y} for dp in tel_resp.data],
        fastest_lap=tel_resp.fastest_lap,
    )

    try:
        await redis.setex(summary_key, TELEMETRY_TTL, summary)
    except Exception as e:
        logger.warning(f"Failed to cache summary: {e}")

    return summary


def _extract_comparison_sync(
    session,
    driver1_code: str,
    driver2_code: str,
    metric: str,
    lap_number: int,
) -> tuple[ComparisonDriver, ComparisonDriver, str]:
    meta = METRIC_META[metric]
    race_name = str(session.event.get("EventName", f"Round {session.event.get('RoundNumber', '')}"))

    def _build_driver(code: str) -> ComparisonDriver:
        full_name, team = _driver_meta(session, code)
        driver_laps = session.laps.pick_drivers(code)
        data_points: list[DataPoint] = []
        lap_time: Optional[float] = None
        sel_lap = lap_number

        if metric == "lap_time":
            for _, lap in driver_laps.iterrows():
                ln = _safe_float(lap.get("LapNumber"))
                if ln is None:
                    continue
                lt = lap.get("LapTime")
                try:
                    s = lt.total_seconds() if hasattr(lt, "total_seconds") else None
                    if s and 60 < s < 300:
                        data_points.append(DataPoint(x=ln, y=round(s, 3)))
                except Exception:
                    pass
            if data_points:
                lap_time = min(dp.y for dp in data_points)
            sel_lap = 0
        elif metric == "top_speed":
            data_points, _ = _extract_top_speeds_fast(session, driver_laps, code)
            sel_lap = 0
        else:
            channel = meta["channel"]
            try:
                if lap_number == 0:
                    target = driver_laps.pick_fastest()
                    try:
                        sel_lap = int(target.get("LapNumber"))
                    except Exception:
                        sel_lap = 0
                else:
                    mask = driver_laps["LapNumber"] == lap_number
                    target = driver_laps[mask].iloc[0] if mask.any() else driver_laps.pick_fastest()
                    sel_lap = lap_number
                data_points = _extract_lap_telemetry(target, channel)
                lt = target.get("LapTime")
                if lt is not None:
                    try:
                        lap_time = round(lt.total_seconds(), 3)
                    except Exception:
                        pass
            except Exception as e:
                logger.warning(f"Comparison lap failed for {code}: {e}")

        return ComparisonDriver(
            driver=code,
            driver_full_name=full_name,
            team=team,
            data=data_points,
            fastest_lap=lap_time,
            selected_lap=sel_lap,
        )

    return _build_driver(driver1_code), _build_driver(driver2_code), race_name


async def get_comparison(
    year: int,
    round_number: int,
    session_key: str,
    driver1_code: str,
    driver2_code: str,
    metric: str,
    lap_number: int = 0,
) -> ComparisonResponse:
    """Fetch telemetry for two drivers overlaid on the same graph."""
    if metric not in METRIC_META:
        raise ValueError(f"Unknown metric: {metric}")

    cache_key = (
        f"comparison:{year}:{round_number}:{session_key}"
        f":{driver1_code}:{driver2_code}:{metric}:{lap_number}"
    )
    redis = await get_redis()
    cached = await redis.get(cache_key)
    if cached:
        logger.info(f"Cache HIT: {cache_key}")
        return ComparisonResponse(**json.loads(cached))

    meta = METRIC_META[metric]
    from_cache = await _comparison_from_driver_cache(
        redis, year, round_number, session_key, driver1_code, driver2_code, metric, lap_number
    )
    if from_cache is not None:
        try:
            await redis.setex(cache_key, TELEMETRY_TTL, json.dumps(from_cache.model_dump()))
        except Exception as e:
            logger.warning(f"Failed to cache comparison: {e}")
        return from_cache

    needs_telemetry = metric != "lap_time"
    session = await session_cache.get_loaded_session(
        year, round_number, session_key, telemetry=needs_telemetry, laps=True
    )

    d1, d2, _race_name = await asyncio.to_thread(
        _extract_comparison_sync, session, driver1_code, driver2_code, metric, lap_number
    )

    sample = [{"x": dp.x, "y": dp.y} for dp in d1.data[:30] + d2.data[:30]]
    summary = summary_service.build_quick_summary(
        driver=f"{driver1_code} vs {driver2_code}",
        metric=metric,
        data_points=sample,
        fastest_lap=d1.fastest_lap,
    )

    response = ComparisonResponse(
        year=year,
        round=round_number,
        session=session_key,
        metric=metric,
        metric_label=meta["label"],
        metric_unit=meta["unit"],
        driver1=d1,
        driver2=d2,
        summary=summary,
    )

    try:
        await redis.setex(cache_key, TELEMETRY_TTL, json.dumps(response.model_dump()))
    except Exception as e:
        logger.warning(f"Failed to cache comparison: {e}")

    return response


async def _comparison_from_driver_cache(
    redis,
    year: int,
    round_number: int,
    session_key: str,
    driver1_code: str,
    driver2_code: str,
    metric: str,
    lap_number: int,
) -> Optional[ComparisonResponse]:
    """Build an overlay from the two single-driver series already in Redis."""
    raw1, raw2 = await asyncio.gather(
        redis.get(_telemetry_cache_key(year, round_number, session_key, driver1_code, metric, lap_number)),
        redis.get(_telemetry_cache_key(year, round_number, session_key, driver2_code, metric, lap_number)),
    )
    if not raw1 or not raw2:
        return None
    try:
        r1 = TelemetryResponse(**json.loads(raw1))
        r2 = TelemetryResponse(**json.loads(raw2))
    except Exception:
        return None
    if not r1.data or not r2.data:
        return None

    meta = METRIC_META[metric]
    sample = [{"x": dp.x, "y": dp.y} for dp in list(r1.data[:30]) + list(r2.data[:30])]
    summary = summary_service.build_quick_summary(
        driver=f"{driver1_code} vs {driver2_code}",
        metric=metric,
        data_points=sample,
        fastest_lap=r1.fastest_lap,
    )
    logger.info(f"Comparison built from cached series: {driver1_code} vs {driver2_code} {metric}")
    return ComparisonResponse(
        year=year,
        round=round_number,
        session=session_key,
        metric=metric,
        metric_label=meta["label"],
        metric_unit=meta["unit"],
        driver1=ComparisonDriver(
            driver=r1.driver,
            driver_full_name=r1.driver_full_name,
            team=r1.team,
            data=r1.data,
            fastest_lap=r1.fastest_lap,
            selected_lap=r1.selected_lap,
        ),
        driver2=ComparisonDriver(
            driver=r2.driver,
            driver_full_name=r2.driver_full_name,
            team=r2.team,
            data=r2.data,
            fastest_lap=r2.fastest_lap,
            selected_lap=r2.selected_lap,
        ),
        summary=summary,
    )


async def get_or_generate_comparison_summary(
    year: int,
    round_number: int,
    session_key: str,
    driver1_code: str,
    driver2_code: str,
    metric: str,
    lap_number: int = 0,
) -> str:
    """AI comparison text, fetched after the overlay is already on screen."""
    if metric not in METRIC_META:
        raise ValueError(f"Unknown metric: {metric}")

    summary_key = (
        f"summary:comparison:{year}:{round_number}:{session_key}"
        f":{driver1_code}:{driver2_code}:{metric}:{lap_number}"
    )
    redis = await get_redis()
    cached_summary = await redis.get(summary_key)
    if cached_summary:
        return cached_summary

    comp = await get_comparison(
        year=year,
        round_number=round_number,
        session_key=session_key,
        driver1_code=driver1_code,
        driver2_code=driver2_code,
        metric=metric,
        lap_number=lap_number,
    )
    race_name = f"Round {round_number}"
    try:
        session = await session_cache.get_loaded_session(
            year, round_number, session_key, telemetry=False, laps=False
        )
        race_name = str(session.event.get("EventName", race_name))
    except Exception:
        pass

    sample = [{"x": dp.x, "y": dp.y} for dp in list(comp.driver1.data[:30]) + list(comp.driver2.data[:30])]
    summary = await summary_service.generate_summary(
        driver=f"{driver1_code} vs {driver2_code}",
        team=f"{comp.driver1.team} vs {comp.driver2.team}",
        metric=metric,
        session=session_key,
        race=race_name,
        year=year,
        data_points=sample,
        fastest_lap=comp.driver1.fastest_lap,
    )
    try:
        await redis.setex(summary_key, TELEMETRY_TTL, summary)
    except Exception as e:
        logger.warning(f"Failed to cache comparison summary: {e}")
    return summary
