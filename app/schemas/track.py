from typing import Optional

from pydantic import BaseModel


class TrackPoint(BaseModel):
    x: float
    y: float


class TrackCorner(BaseModel):
    number: int
    letter: str = ""
    x: float
    y: float
    distance: Optional[float] = None


class TrackResponse(BaseModel):
    year: int
    round: int
    session: str
    outline: list[TrackPoint]
    corners: list[TrackCorner]
