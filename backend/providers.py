"""날씨 소스: 기상청(KMA) API 와 내장 샘플."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import unquote

import requests

from .agent_log import add_log
from .config import (
    KMA_BASE_URL, KMA_NX, KMA_NY, KMA_SOURCE, KST, LOCATION_NAME,
    REQUEST_TIMEOUT, TREND_HOURS, TREND_WORKERS, now_text,
)
from .schemas import TrendPoint, Weather


class KMAError(ValueError):
    """기상청 API 가 정상(00)이 아닌 결과 코드를 돌려준 경우."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code} {message}")
        self.code = code


def describe_error(exc: Exception) -> str:
    """예외 메시지에는 요청 URL(=서비스 키)이 섞일 수 있어 종류만 남긴다."""
    if isinstance(exc, KMAError):
        return str(exc)
    response = getattr(exc, "response", None)
    if response is not None:
        return f"HTTP {response.status_code}"
    return type(exc).__name__


KMA_SKY = {"1": "맑음", "3": "구름많음", "4": "흐림"}

KMA_PTY = {
    "0": "강수 없음", "1": "비", "2": "비/눈", "3": "눈",
    "5": "빗방울", "6": "빗방울/눈날림", "7": "눈날림",
}

def request_kma(
    operation: str, service_key: str, base: datetime, minute: str
) -> list[dict]:
    response = requests.get(
        f"{KMA_BASE_URL}/{operation}",
        params={
            "serviceKey": unquote(service_key),  # Encoding/Decoding 키 모두 허용
            "pageNo": 1,
            "numOfRows": 100,
            "dataType": "JSON",
            "base_date": base.strftime("%Y%m%d"),
            "base_time": base.strftime("%H") + minute,
            "nx": KMA_NX,
            "ny": KMA_NY,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    body = response.json()["response"]
    header = body["header"]
    if header["resultCode"] != "00":
        raise KMAError(header["resultCode"], header["resultMsg"])
    return body["body"]["items"]["item"]


def request_kma_latest(
    operation: str, service_key: str, base: datetime, minute: str
) -> tuple[list[dict], datetime]:
    """최신 발표분을 요청하고, 아직 없으면(03 NO_DATA) 한 시간 전 자료를 쓴다."""
    try:
        return request_kma(operation, service_key, base, minute), base
    except KMAError as exc:
        if exc.code != "03":
            raise
    base -= timedelta(hours=1)
    return request_kma(operation, service_key, base, minute), base


def fetch_kma_sky(service_key: str) -> Optional[str]:
    """초단기예보에서 현재 시각에 가장 가까운 하늘상태(SKY)를 고른다."""
    now = datetime.now(KST)
    # 매시 30분 발표분은 45분 이후에 제공된다
    items, _ = request_kma_latest(
        "getUltraSrtFcst", service_key, now - timedelta(minutes=45), "30"
    )
    forecasts = sorted(
        (i["fcstDate"] + i["fcstTime"], str(i["fcstValue"]))
        for i in items
        if i["category"] == "SKY"
    )
    if not forecasts:
        return None
    current_hour = now.strftime("%Y%m%d%H00")
    code = next(
        (value for stamp, value in forecasts if stamp >= current_hour),
        forecasts[-1][1],
    )
    return KMA_SKY.get(code)


def parse_number(values: dict, key: str) -> Optional[float]:
    try:
        value = float(values[key])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    # +900 이상, -900 이하는 결측값. NaN 과 무한대도 여기서 걸러진다
    return value if -900 < value < 900 else None


def fetch_kma_weather(service_key: str) -> Weather:
    """기상청 실황 + 하늘상태 조회. 키는 공공데이터포털(data.go.kr)에서 발급."""
    # 정시 실황은 10분 이후에 제공된다
    items, base = request_kma_latest(
        "getUltraSrtNcst",
        service_key,
        datetime.now(KST) - timedelta(minutes=10),
        "00",
    )
    values = {i["category"]: i["obsrValue"] for i in items}

    temperature = parse_number(values, "T1H")
    if temperature is None:
        raise ValueError("기온(T1H) 값이 없습니다")

    # 비/눈이 오면 강수 형태를, 아니면 하늘상태를 날씨 상태로 쓴다
    precipitation_type = str(values.get("PTY"))
    condition = KMA_PTY.get(precipitation_type, "정보 없음")
    if precipitation_type == "0":
        try:
            sky = fetch_kma_sky(service_key)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            sky = None
            add_log("WARN", "WeatherAgent", f"하늘상태 조회 실패 ({describe_error(exc)})")
        if sky:
            condition = sky

    return Weather(
        location=LOCATION_NAME,
        temperature=temperature,
        condition=condition,
        humidity=parse_number(values, "REH"),
        wind_speed=parse_number(values, "WSD"),
        precipitation=parse_number(values, "RN1"),
        observed_at=base.strftime("%Y-%m-%d %H:00"),
        timestamp=now_text(),
        source=KMA_SOURCE,
    )


# 지난 정시의 실황은 바뀌지 않으므로 한 번 받은 기온은 다시 요청하지 않는다
_hourly_temperatures: dict[datetime, float] = {}


def fetch_kma_trend(service_key: str, current: Weather) -> list[TrendPoint]:
    """초단기실황을 시각별로 조회해 최근 기온 추이를 만든다.

    일부 시각의 조회가 실패하면 그 시각만 빼고 돌려준다.
    """
    latest = datetime.strptime(current.observed_at, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    hours = [latest - timedelta(hours=back) for back in range(TREND_HOURS, -1, -1)]
    _hourly_temperatures[latest] = current.temperature
    for stale in [hour for hour in _hourly_temperatures if hour < hours[0]]:
        del _hourly_temperatures[stale]

    def temperature_at(hour: datetime) -> Optional[float]:
        try:
            items = request_kma("getUltraSrtNcst", service_key, hour, "00")
            values = {i["category"]: i["obsrValue"] for i in items}
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            add_log(
                "WARN", "WeatherAgent",
                f"{KMA_SOURCE} {hour:%H}:00 실황 조회 실패 ({describe_error(exc)})",
            )
            return None
        return parse_number(values, "T1H")

    missing = [hour for hour in hours if hour not in _hourly_temperatures]
    if missing:
        with ThreadPoolExecutor(max_workers=TREND_WORKERS) as pool:
            for hour, temperature in zip(missing, pool.map(temperature_at, missing)):
                if temperature is not None:
                    _hourly_temperatures[hour] = temperature

    return [
        TrendPoint(time=f"{hour:%H}:00", temperature=_hourly_temperatures[hour])
        for hour in hours
        if hour in _hourly_temperatures
    ]


def sample_weather() -> Weather:
    """기상청 API 를 쓸 수 없을 때 화면 확인용으로 쓰는 가짜 데이터."""
    now = datetime.now(KST)
    temps = [3.1, 2.6, 2.2, 2.0, 2.4, 3.3, 4.8, 6.2, 7.5, 8.4, 9.0, 9.1, 8.7]
    trend = [
        TrendPoint(
            time=(now - timedelta(hours=len(temps) - 1 - i)).strftime("%H:00"),
            temperature=temp,
        )
        for i, temp in enumerate(temps)
    ]
    return Weather(
        location=LOCATION_NAME,
        temperature=temps[-1],
        condition="맑음",
        humidity=48,
        wind_speed=2.1,
        precipitation=0,
        observed_at=now.strftime("%Y-%m-%d %H:%M"),
        timestamp=now_text(),
        source="샘플 데이터",
        is_sample=True,
        trend=trend,
        trend_source="샘플 데이터",
    )
