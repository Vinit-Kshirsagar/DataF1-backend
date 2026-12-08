import json
import logging

import httpx

from app.redis_client import get_redis
from app.schemas.standings import (
    ConstructorStanding,
    DriverStanding,
    StandingsResponse,
)

logger = logging.getLogger(__name__)

STANDINGS_TTL = 60 * 30
_BASE = "https://api.jolpi.ca/ergast/f1"


async def get_standings(year: int) -> StandingsResponse:
    """Current world championship tables. Cached for 30 minutes."""
    cache_key = f"standings:{year}"
    redis = await get_redis()
    cached = await redis.get(cache_key)
    if cached:
        return StandingsResponse(**json.loads(cached))

    async with httpx.AsyncClient(timeout=12.0) as client:
        drivers_resp, constructors_resp = await _fetch_pair(client, year)

    drivers_payload = drivers_resp.json()
    constructors_payload = constructors_resp.json()
    driver_list = _driver_rows(drivers_payload)
    constructor_list = _constructor_rows(constructors_payload)
    if not driver_list and not constructor_list:
        raise ValueError(f"No championship standings for {year}")

    round_number = _round_number(drivers_payload) or _round_number(constructors_payload) or 0
    response = StandingsResponse(
        year=year,
        round=round_number,
        drivers=driver_list,
        constructors=constructor_list,
    )
    try:
        await redis.setex(cache_key, STANDINGS_TTL, json.dumps(response.model_dump()))
    except Exception as e:
        logger.warning(f"Failed to cache standings: {e}")
    return response


async def _fetch_pair(client: httpx.AsyncClient, year: int):
    drivers = await client.get(f"{_BASE}/{year}/driverStandings.json")
    constructors = await client.get(f"{_BASE}/{year}/constructorStandings.json")
    drivers.raise_for_status()
    constructors.raise_for_status()
    return drivers, constructors


def _lists(payload: dict) -> dict:
    table = payload.get("MRData", {}).get("StandingsTable", {})
    lists = table.get("StandingsLists") or []
    return lists[0] if lists else {}


def _round_number(payload: dict) -> int:
    try:
        return int(_lists(payload).get("round") or 0)
    except (TypeError, ValueError):
        return 0


def _driver_rows(payload: dict) -> list[DriverStanding]:
    rows = []
    for item in _lists(payload).get("DriverStandings") or []:
        driver = item.get("Driver") or {}
        constructors = item.get("Constructors") or [{}]
        given = driver.get("givenName") or ""
        family = driver.get("familyName") or ""
        code = driver.get("code") or (family[:3].upper() if family else "???")
        try:
            rows.append(
                DriverStanding(
                    position=int(item.get("position") or 0),
                    code=str(code),
                    full_name=f"{given} {family}".strip() or str(code),
                    team=str(constructors[0].get("name") or "Unknown"),
                    points=float(item.get("points") or 0),
                    wins=int(item.get("wins") or 0),
                )
            )
        except (TypeError, ValueError):
            continue
    return rows


def _constructor_rows(payload: dict) -> list[ConstructorStanding]:
    rows = []
    for item in _lists(payload).get("ConstructorStandings") or []:
        team = (item.get("Constructor") or {}).get("name") or "Unknown"
        try:
            rows.append(
                ConstructorStanding(
                    position=int(item.get("position") or 0),
                    team=str(team),
                    points=float(item.get("points") or 0),
                    wins=int(item.get("wins") or 0),
                )
            )
        except (TypeError, ValueError):
            continue
    return rows
