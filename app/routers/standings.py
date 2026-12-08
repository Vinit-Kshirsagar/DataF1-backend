import logging

from fastapi import APIRouter, HTTPException, status

from app.schemas.standings import StandingsResponse
from app.services import standings_service

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/{year}", response_model=StandingsResponse)
async def championship_standings(year: int):
    """World Drivers' and Constructors' championship tables."""
    if year < 2018 or year > 2026:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Year must be between 2018 and 2026",
        )
    try:
        return await standings_service.get_standings(year)
    except Exception as e:
        logger.error(f"Standings error {year}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Championship standings are not available",
        )
