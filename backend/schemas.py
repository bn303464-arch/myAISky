"""API 요청/응답 데이터 모델."""

from typing import Literal, Optional

from pydantic import BaseModel


class TrendPoint(BaseModel):
    time: str                # "HH:00"
    temperature: float


class Weather(BaseModel):
    location: str
    temperature: float
    condition: str
    humidity: Optional[float] = None       # %
    wind_speed: Optional[float] = None     # m/s
    precipitation: Optional[float] = None  # mm
    observed_at: str                       # 관측(발표) 시각
    timestamp: str                         # 서버가 수집한 시각 (KST)
    source: str
    is_sample: bool = False
    log_id: Optional[int] = None           # weather_logs 에 저장된 행 번호
    trend: list[TrendPoint] = []
    trend_source: str = ""
    analysis: str = ""


class LogEntry(BaseModel):
    id: int
    time: str
    level: Literal["INFO", "OK", "WARN"]
    agent: str
    message: str


class Report(BaseModel):
    generated_at: str
    filename: str
    content: str


class WeatherRecord(BaseModel):
    """weather_logs 테이블의 한 행."""

    id: int
    temperature: float
    condition: str
    timestamp: str


class WeatherRecordPage(BaseModel):
    total: int                 # 저장된 전체 건수
    limit: int
    offset: int
    items: list[WeatherRecord]  # 최신순
