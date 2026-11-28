"""장애 상황의 캐시 폴백과 예외 처리 시험.

실행:  .venv/Scripts/python.exe -m backend.test_resilience   (프로젝트 루트에서)

외부 API 는 호출하지 않고(requests.get 을 모의 응답으로 교체) 임시 DB 만 사용한다.
하나라도 실패하면 종료 코드 1.
"""

import asyncio
import json
import math
import os
import sqlite3
import sys
import tempfile
import threading
import traceback
from contextlib import closing
from datetime import datetime
from pathlib import Path

import requests
from fastapi import HTTPException

from . import agent_log, database, main, providers, service
from .config import FALLBACK_TTL, KMA_SOURCE

FAKE_KEY = "resilience-test-key"
NORMAL = {"T1H": "7.5", "PTY": "0", "REH": "50", "WSD": "2.0", "RN1": "0"}


# --------------------------------------------------------------------------- #
# 모의 응답: requests.get 만 바꾸고 파싱과 예외 처리는 실제 코드를 그대로 탄다
# --------------------------------------------------------------------------- #
def response(body: str, status: int = 200) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = body.encode("utf-8")
    result.encoding = "utf-8"
    result.url = f"https://example.invalid/?serviceKey={FAKE_KEY}"
    return result


def payload(data: object) -> requests.Response:
    return response(json.dumps(data, ensure_ascii=False))


def result_code(code: str) -> requests.Response:
    return payload({"response": {"header": {"resultCode": code, "resultMsg": "MOCK"}}})


def with_items(items: object) -> requests.Response:
    return payload({"response": {
        "header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
        "body": {"items": items},
    }})


def observation(**changes: object) -> requests.Response:
    values = {**NORMAL, **changes}
    return with_items({"item": [
        {"category": key, "obsrValue": value} for key, value in values.items()
    ]})


def forecast() -> requests.Response:
    return with_items({"item": [{
        "category": "SKY", "fcstDate": "99991231", "fcstTime": "0000", "fcstValue": "1",
    }]})


def healthy(operation: str, params: dict) -> requests.Response:
    return observation() if operation == "getUltraSrtNcst" else forecast()


def always(make):
    return lambda operation, params: make()


def raises(error: type[Exception]):
    def handler(operation, params):
        # 실제 requests 예외처럼 메시지에 URL(=키)이 섞인 상황
        raise error(f"failed: /?serviceKey={FAKE_KEY}")
    return handler


class FakeKMA:
    def __init__(self) -> None:
        self.handler = healthy
        self.calls: list[tuple[str, dict]] = []
        self._lock = threading.Lock()

    def get(self, url: str, params: dict, timeout: float) -> requests.Response:
        operation = url.rsplit("/", 1)[-1]
        with self._lock:
            self.calls.append((operation, params))
        return self.handler(operation, params)


kma = FakeKMA()

# 이름: (처리기, 에이전트 로그에 남아야 하는 문구)
FAILURES = {
    **{
        f"HTTP {status}": (always(lambda s=status: response("Forbidden", s)), f"HTTP {status}")
        for status in (401, 403, 429, 500, 503)
    },
    **{
        error.__name__: (raises(error), error.__name__)
        for error in (
            requests.ConnectTimeout, requests.ReadTimeout, requests.ConnectionError,
        )
    },
    **{
        f"결과 코드 {code}": (always(lambda c=code: result_code(c)), f"{code} MOCK")
        for code in ("03", "10", "22", "30", "31")
    },
    "XML 오류 본문": (always(lambda: response(
        "<OpenAPI_ServiceResponse><cmmMsgHeader><returnReasonCode>30"
        "</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")), "JSONDecodeError"),
    "HTML 본문": (always(lambda: response("<html>error</html>")), "JSONDecodeError"),
    "빈 본문": (always(lambda: response("")), "JSONDecodeError"),
    "JSON 배열": (always(lambda: payload([])), "TypeError"),
    "JSON null": (always(lambda: payload(None)), "TypeError"),
    "response 없음": (always(lambda: payload({})), "KeyError"),
    "response 가 null": (always(lambda: payload({"response": None})), "TypeError"),
    "header 없음": (always(lambda: payload({"response": {}})), "KeyError"),
    "body 없음": (always(lambda: payload(
        {"response": {"header": {"resultCode": "00"}}})), "KeyError"),
    "items 가 빈 문자열": (always(lambda: with_items("")), "TypeError"),
    "items 가 null": (always(lambda: with_items(None)), "TypeError"),
    "item 키 없음": (always(lambda: with_items({})), "KeyError"),
    "item 이 빈 목록": (always(lambda: with_items({"item": []})), "ValueError"),
    "item 이 null": (always(lambda: with_items({"item": None})), "TypeError"),
    "item 이 객체": (always(lambda: with_items({"item": {"category": "T1H"}})), "TypeError"),
    "item 이 문자열 목록": (always(lambda: with_items({"item": ["x"]})), "TypeError"),
    "item 필드 없음": (always(lambda: with_items({"item": [{}]})), "KeyError"),
    **{
        f"기온 값 {value!r:.20}": (always(lambda v=value: observation(T1H=v)), "ValueError")
        for value in (
            None, "", "abc", [], {}, "-999", "-900", "900", "999",
            "nan", "inf", "-inf", 10**400,
        )
    },
}


# --------------------------------------------------------------------------- #
# 도우미
# --------------------------------------------------------------------------- #
def check(condition: object, detail: object = "") -> None:
    if not condition:
        raise AssertionError(detail)


def reset(folder: Path, name: str = "test.db") -> None:
    database.DB_PATH = folder / name
    service._cached = None
    service._cache_expires = 0.0
    providers._hourly_temperatures.clear()
    agent_log._logs.clear()
    kma.handler = healthy
    kma.calls.clear()


def messages() -> str:
    return "\n".join(f"{log.level} {log.agent} {log.message}" for log in agent_log.list_logs())


def row_count() -> int:
    return database.fetch_weather_logs(500)[0]


def check_sample(weather) -> None:
    check(weather.is_sample and weather.source == "샘플 데이터", weather.source)
    check(weather.trend_source == "샘플 데이터", weather.trend_source)
    check(weather.log_id is None, weather.log_id)


def expire_cache() -> None:
    service._cache_expires = 0.0


def expect_503(call) -> None:
    try:
        call()
    except HTTPException as exc:
        check(exc.status_code == 503, exc.status_code)
    else:
        raise AssertionError("503 이 아님")


# --------------------------------------------------------------------------- #
# 시험
# --------------------------------------------------------------------------- #
def test_normal(folder: Path) -> None:
    reset(folder)
    weather = service.get_weather()
    check(not weather.is_sample and weather.source == KMA_SOURCE, weather)
    check((weather.temperature, weather.condition, weather.log_id) == (7.5, "맑음", 1), weather)
    check(len(weather.trend) == 13 and row_count() == 1, weather)


def failure_without_cache(folder: Path, handler, expected: str) -> None:
    reset(folder)
    kma.handler = handler
    weather = main.api_weather()
    check_sample(weather)
    check(row_count() == 0, "샘플이 DB 에 저장됨")
    check(expected in messages(), messages())
    check(FAKE_KEY not in messages(), "로그에 키가 남음")
    calls = len(kma.calls)
    check(calls <= 2, f"실패 한 번에 {calls}회 요청")
    check(main.api_weather() is weather and len(kma.calls) == calls, "폴백이 캐시되지 않음")
    expect_503(main.api_collect_weather_log)
    check(row_count() == 0, "실패한 수집이 DB 에 저장됨")
    report = main.api_report()
    check("샘플 데이터로 작성된 리포트" in report.content, report.content)


def failure_with_cache(folder: Path, handler, expected: str) -> None:
    reset(folder)
    good = service.get_weather()
    kma.handler = handler
    for _ in range(2):          # 연속 실패에도 접미사가 겹치지 않아야 한다
        stale = main.api_sync()
        check(not stale.is_sample, "실데이터가 있는데 샘플로 전환")
        check(stale.source == KMA_SOURCE + service.STALE_SUFFIX, stale.source)
        check(stale.log_id is None, stale.log_id)
        for field in ("temperature", "condition", "observed_at", "timestamp", "trend"):
            check(getattr(stale, field) == getattr(good, field), field)
    check(row_count() == 1, "이전 값이 다시 저장됨")
    check(good.source == KMA_SOURCE and good.log_id == 1, "원본 객체가 바뀜")
    check(expected in messages() and FAKE_KEY not in messages(), messages())
    check(0 < service._cache_expires - service.time.monotonic() <= FALLBACK_TTL, "TTL")

    kma.handler = healthy
    expire_cache()
    recovered = service.get_weather()
    check(recovered.source == KMA_SOURCE and recovered.log_id == 2, recovered)


def test_missing_key(folder: Path) -> None:
    reset(folder)
    os.environ["KMA_SERVICE_KEY"] = ""
    try:
        check_sample(service.get_weather())
        check(not kma.calls and "KMA_SERVICE_KEY 미설정" in messages(), messages())
    finally:
        os.environ["KMA_SERVICE_KEY"] = FAKE_KEY


def test_no_data_then_previous_hour(folder: Path) -> None:
    reset(folder)
    first: list[str] = []

    def handler(operation, params):
        if operation == "getUltraSrtNcst" and not first:
            first.append(params["base_date"] + params["base_time"])
            return result_code("03")
        return healthy(operation, params)

    kma.handler = handler
    weather = service.get_weather()
    check(not weather.is_sample and weather.log_id == 1, weather)
    requested = datetime.strptime(first[0], "%Y%m%d%H%M")
    observed = datetime.strptime(weather.observed_at, "%Y-%m-%d %H:%M")
    check((requested - observed).total_seconds() == 3600, (requested, observed))


def optional_values(folder: Path, value: object) -> None:
    reset(folder)

    def handler(operation, params):
        if operation == "getUltraSrtNcst":
            return observation(REH=value, WSD=value, RN1=value)
        return forecast()

    kma.handler = handler
    weather = service.get_weather()
    check(not weather.is_sample and weather.log_id == 1, messages())
    check((weather.humidity, weather.wind_speed, weather.precipitation) == (None, None, None), weather)


def sky_failure(folder: Path, handler) -> None:
    reset(folder)
    kma.handler = lambda op, params: (
        observation() if op == "getUltraSrtNcst" else handler(op, params)
    )
    weather = service.get_weather()
    check(not weather.is_sample and weather.condition == "강수 없음", weather)
    check(weather.log_id == 1 and "하늘상태 조회 실패" in messages(), messages())


def partial_trend(folder: Path, bad) -> None:
    """과거 시각 조회가 일부 실패해도 현재 값은 한 번만 저장하고 정상 응답한다."""
    reset(folder)
    current: list[str] = []

    def handler(operation, params):
        if operation != "getUltraSrtNcst":
            return forecast()
        stamp = params["base_date"] + params["base_time"]
        if not current:
            current.append(stamp)
        return observation() if stamp == current[0] else bad(operation, params)

    kma.handler = handler
    weather = main.api_weather()
    check(not weather.is_sample and weather.log_id == 1, weather)
    check(len(weather.trend) == 1, weather.trend)
    check(all(math.isfinite(p.temperature) and -900 < p.temperature < 900
              for p in weather.trend), weather.trend)
    check(weather.analysis.startswith("기온 추이 데이터가 없어"), weather.analysis)
    calls = len(kma.calls)
    check(main.api_weather() is weather and len(kma.calls) == calls, "결과가 캐시되지 않음")
    check(row_count() == 1 and FAKE_KEY not in messages(), messages())


def broken_database(folder: Path, prepare) -> None:
    reset(folder)
    prepare(database.DB_PATH)

    async def start() -> None:
        async with main.lifespan(main.app):
            pass

    asyncio.run(start())
    weather = main.api_weather()
    check(not weather.is_sample and weather.temperature == 7.5, weather)
    check(weather.log_id is None and "DB 저장 실패" in messages(), messages())
    expect_503(lambda: main.api_weather_logs(limit=5, offset=0))
    expect_503(lambda: main.api_weather_log(1))
    expect_503(main.api_collect_weather_log)
    check("DB 조회 실패" in messages(), messages())


def corrupt_file(path: Path) -> None:
    path.write_bytes(b"this is not a sqlite database" * 100)


def wrong_schema(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE weather_logs (other TEXT)")


def missing_folder(path: Path) -> None:
    database.DB_PATH = path.parent / "no-such-folder" / "test.db"


def test_locked_database(folder: Path) -> None:
    reset(folder)
    database.init_db()
    with closing(sqlite3.connect(database.DB_PATH)) as locker:
        locker.execute("BEGIN EXCLUSIVE")
        weather = service.get_weather()
        locker.rollback()
    check(not weather.is_sample and weather.log_id is None, weather)
    check("DB 저장 실패 (OperationalError)" in messages(), messages())
    check(row_count() == 0, "잠금 중 저장됨")


def cases():
    yield "정상 수집", test_normal
    for name, (handler, expected) in FAILURES.items():
        yield f"캐시 없음 / {name}", lambda f, h=handler, e=expected: failure_without_cache(f, h, e)
        yield f"캐시 있음 / {name}", lambda f, h=handler, e=expected: failure_with_cache(f, h, e)
    yield "키 미설정", test_missing_key
    yield "NO_DATA 뒤 한 시간 전 자료", test_no_data_then_previous_hour
    for value in (None, "", "abc", [], "-999", "999", "inf", "nan"):
        yield f"선택 항목 값 {value!r}", lambda f, v=value: optional_values(f, v)
    for name in ("HTTP 403", "ReadTimeout", "XML 오류 본문", "items 가 빈 문자열", "item 이 null"):
        yield f"하늘상태 실패 / {name}", lambda f, h=FAILURES[name][0]: sky_failure(f, h)
    for name, (handler, _) in FAILURES.items():
        yield f"추이 일부 실패 / {name}", lambda f, h=handler: partial_trend(f, h)
    for name, prepare in (
        ("손상된 파일", corrupt_file), ("다른 스키마", wrong_schema), ("없는 폴더", missing_folder),
    ):
        yield f"DB 오류 / {name}", lambda f, p=prepare: broken_database(f, p)
    yield "DB 오류 / 잠금", test_locked_database


def run() -> int:
    real_get, real_path = requests.get, database.DB_PATH
    real_key = os.environ.get("KMA_SERVICE_KEY")
    requests.get = kma.get
    os.environ["KMA_SERVICE_KEY"] = FAKE_KEY
    total, failed = 0, []
    try:
        for name, case in cases():
            total += 1
            with tempfile.TemporaryDirectory() as folder:
                try:
                    case(Path(folder))
                except Exception as exc:
                    frame = traceback.extract_tb(exc.__traceback__)[-1]
                    detail = " ".join(str(exc).split())[:160]
                    failed.append(
                        f"{name}: {type(exc).__name__} "
                        f"({Path(frame.filename).name}:{frame.lineno}) {detail}"
                    )
    finally:
        requests.get, database.DB_PATH = real_get, real_path
        if real_key is None:
            os.environ.pop("KMA_SERVICE_KEY", None)
        else:
            os.environ["KMA_SERVICE_KEY"] = real_key
    for line in failed:
        print("FAIL", line)
    print(f"{total - len(failed)}/{total} 통과")
    print("RESILIENCE FAILED" if failed else "RESILIENCE OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(run())
