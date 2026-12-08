from pydantic import BaseModel


class DriverStanding(BaseModel):
    position: int
    code: str
    full_name: str
    team: str
    points: float
    wins: int


class ConstructorStanding(BaseModel):
    position: int
    team: str
    points: float
    wins: int


class StandingsResponse(BaseModel):
    year: int
    round: int
    drivers: list[DriverStanding]
    constructors: list[ConstructorStanding]
