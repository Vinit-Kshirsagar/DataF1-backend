import asyncio
import logging
from fastapi import APIRouter, HTTPException, status

from app.schemas.telemetry import (
    ComparisonRequest,
    ComparisonResponse,
    SummaryRequest,
    SummaryResponse,
    TelemetryRequest,
    TelemetryResponse,
    WarmRequest,
)
from app.services import session_cache, telemetry_service

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/warm")
async def warm_session(payload: WarmRequest):
    """Load a session into memory before the user picks a driver."""

    async def _run() -> None:
        try:
            async with session_cache.user_request_priority():
                await session_cache.get_loaded_session(
                    payload.year,
                    payload.round,
                    payload.session,
                    telemetry=True,
                    laps=True,
                )
        except Exception as e:
            logger.info(f"Session warm skipped {payload.year} R{payload.round} {payload.session}: {e}")

    asyncio.create_task(_run())
    return {"status": "warming"}


@router.post("/", response_model=TelemetryResponse)
async def get_telemetry(payload: TelemetryRequest):
    """
    Fetch telemetry for a driver + metric + optional specific lap.
    lap_number=0 (default) returns fastest lap.
    Response includes all lap infos for the lap picker sheet.
    """
    try:
        async with session_cache.user_request_priority():
            return await telemetry_service.get_telemetry(
                year=payload.year,
                round_number=payload.round,
                session_key=payload.session,
                driver_code=payload.driver,
                metric=payload.metric,
                lap_number=payload.lap_number,
                window_start=payload.window_start,
                window_end=payload.window_end,
            )
    except ValueError as e:
        logger.warning(f"Telemetry not available: {e}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Data not available for selected parameters",
        )
    except Exception as e:
        logger.error(f"Telemetry error: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Data not available for selected parameters",
        )


@router.post("/compare", response_model=ComparisonResponse)
async def get_comparison(payload: ComparisonRequest):
    """
    Fetch telemetry for two drivers on the same metric.
    Returns both data sets and a combined AI summary.
    """
    if payload.driver1 == payload.driver2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select two different drivers to compare",
        )
    try:
        async with session_cache.user_request_priority():
            return await telemetry_service.get_comparison(
                year=payload.year,
                round_number=payload.round,
                session_key=payload.session,
                driver1_code=payload.driver1,
                driver2_code=payload.driver2,
                metric=payload.metric,
                lap_number=payload.lap_number,
            )
    except ValueError as e:
        logger.warning(f"Comparison not available: {e}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Data not available for selected parameters",
        )
    except Exception as e:
        logger.error(f"Comparison error: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Data not available for selected parameters",
        )



@router.post("/compare/summary", response_model=SummaryResponse)
async def get_comparison_summary(payload: ComparisonRequest):
    """AI text for an overlay. The graph is already drawn from /compare."""
    try:
        summary = await telemetry_service.get_or_generate_comparison_summary(
            year=payload.year,
            round_number=payload.round,
            session_key=payload.session,
            driver1_code=payload.driver1,
            driver2_code=payload.driver2,
            metric=payload.metric,
            lap_number=payload.lap_number,
        )
        return SummaryResponse(summary=summary)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Data not available for selected parameters",
        )
    except Exception as e:
        logger.error(f"Comparison summary error: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Summary temporarily unavailable",
        )


@router.post("/summary", response_model=SummaryResponse)
async def get_telemetry_summary(payload: SummaryRequest):
    """Fetch or generate the AI insight summary asynchronously after graph load."""
    try:
        summary = await telemetry_service.get_or_generate_summary(
            year=payload.year,
            round_number=payload.round,
            session_key=payload.session,
            driver_code=payload.driver,
            metric=payload.metric,
            lap_number=payload.lap_number,
        )
        return SummaryResponse(summary=summary)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Data not available for selected parameters",
        )
    except Exception as e:
        logger.error(f"Summary error: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Summary temporarily unavailable",
        )
