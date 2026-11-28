"""날씨 수집 흐름: 수집, 적재, 분석, 캐시."""

import sqlite3
import threading
import time
from typing import Optional

import requests

from . import database
from .agent_log import add_log
from .config import CACHE_TTL, FALLBACK_TTL, KMA_SOURCE, kma_service_key
from .providers import (
    describe_error, fetch_kma_trend, fetch_kma_weather, sample_weather,
)
from .schemas import TrendPoint, Weather


def save_weather_log(weather: Weather) -> Optional[int]:
    """기온, 날씨 상태, 수집 시각을 적재한다. 실패해도 날씨 응답은 유지한다."""
    try:
        row_id = database.insert_weather_log(
            weather.temperature, weather.condition, weather.timestamp
        )
    except sqlite3.Error as exc:
        add_log("WARN", "StorageAgent", f"DB 저장 실패 ({type(exc).__name__})")
        return None
    add_log("OK", "StorageAgent", f"weather_logs #{row_id} 저장 완료")
    return row_id


def analyze(trend: list[TrendPoint]) -> str:
    if len(trend) < 2:
        return "기온 추이 데이터가 없어 분석할 수 없습니다."
    temps = [p.temperature for p in trend]
    change = temps[-1] - temps[0]
    if change >= 1:
        direction = f"{change:.1f}°C 올랐습니다"
    elif change <= -1:
        direction = f"{abs(change):.1f}°C 내렸습니다"
    else:
        direction = "큰 변화가 없습니다"
    return (
        f"{trend[0].time} 대비 {trend[-1].time} 기온은 {direction}. "
        f"구간 최고 {max(temps):.1f}°C, 최저 {min(temps):.1f}°C, "
        f"변동 폭 {max(temps) - min(temps):.1f}°C 입니다."
    )


def collect_weather() -> Optional[Weather]:
    """기상청에서 실황과 기온 추이를 수집해 적재한다. 실패하면 None."""
    service_key = kma_service_key()
    if not service_key:
        add_log("WARN", "WeatherAgent", f"KMA_SERVICE_KEY 미설정: {KMA_SOURCE} 조회 불가")
        return None

    try:
        weather = fetch_kma_weather(service_key)
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        add_log("WARN", "WeatherAgent", f"{KMA_SOURCE} 조회 실패 ({describe_error(exc)})")
        return None
    add_log(
        "OK", "WeatherAgent",
        f"{KMA_SOURCE} 실황 수신: {weather.temperature}°C, {weather.condition}",
    )
    weather.log_id = save_weather_log(weather)    # 기상청 값만 적재

    weather.trend = fetch_kma_trend(service_key, weather)
    weather.trend_source = KMA_SOURCE
    add_log("OK", "WeatherAgent", f"{KMA_SOURCE} 기온 추이 {len(weather.trend)}개 시각 확보")
    return weather


STALE_SUFFIX = " (갱신 실패, 이전 값)"

_cache_lock = threading.Lock()
_cached: Optional[Weather] = None
_cache_expires = 0.0


def get_weather(force: bool = False) -> Weather:
    global _cached, _cache_expires
    with _cache_lock:
        if not force and _cached and time.monotonic() < _cache_expires:
            return _cached

        weather = collect_weather()
        ttl = CACHE_TTL
        if weather is not None:
            weather.analysis = analyze(weather.trend)
            add_log("INFO", "AnalysisAgent", "기온 추이 분석 완료")
        else:
            ttl = FALLBACK_TTL
            if _cached and not _cached.is_sample:
                # 일시적 장애라면 샘플보다 마지막 실데이터가 낫다
                source = _cached.source.removesuffix(STALE_SUFFIX)
                weather = _cached.model_copy(update={
                    "source": source + STALE_SUFFIX,
                    "log_id": None,
                })
                add_log("WARN", "SyncAgent", f"{KMA_SOURCE} 갱신 실패: 마지막 수신 값을 유지합니다")
            else:
                weather = sample_weather()
                weather.analysis = analyze(weather.trend)
                add_log("WARN", "SyncAgent", f"{KMA_SOURCE} 데이터 없음: 샘플 데이터로 전환")

        _cached = weather
        _cache_expires = time.monotonic() + ttl
        return weather
