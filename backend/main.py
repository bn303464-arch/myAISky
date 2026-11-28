"""myAISky - AI Weather & Agent Monitoring Dashboard

실행:  run.bat   또는   uvicorn backend.main:app --reload   (프로젝트 루트에서)
접속:  http://127.0.0.1:8000          API 문서: http://127.0.0.1:8000/docs

날씨 데이터 우선순위
  1) Korea Meteorological Administration (KMA)   (환경변수 KMA_SERVICE_KEY 필요)
       - 초단기실황(getUltraSrtNcst): 기온, 습도, 풍속, 강수, 최근 12시간 기온 추이
       - 초단기예보(getUltraSrtFcst): 하늘상태(맑음/구름많음/흐림)
  2) 마지막으로 받은 기상청 값    (일시적 장애일 때)
  3) 내장 샘플 데이터             (받은 값이 없을 때, 화면에 '샘플'로 표시)

기상청에서 받은 값은 backend/weather_logs.db 의 weather_logs 테이블에 저장한다.

모듈 구성
  config.py     경로, 환경 변수, 상수
  schemas.py    데이터 모델
  providers.py  기상청 API, 샘플 데이터
  service.py    수집 흐름, 분석, 캐시
  database.py   SQLite 적재와 조회
  agent_log.py  에이전트 로그
"""

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import database
from .agent_log import add_log, list_logs
from .config import FRONTEND_DIR, IMAGES_DIR, KMA_SOURCE, KST, kma_service_key
from .schemas import LogEntry, Report, Weather, WeatherRecord, WeatherRecordPage
from .service import get_weather


@asynccontextmanager
async def lifespan(_: FastAPI):
    add_log("INFO", "System", "myAISky 서버가 시작되었습니다")
    try:
        database.init_db()
    except sqlite3.Error as exc:
        add_log("WARN", "StorageAgent", f"DB 초기화 실패 ({type(exc).__name__})")
    if not kma_service_key():
        add_log("WARN", "System", "KMA_SERVICE_KEY 미설정: 샘플 데이터를 표시합니다")
    else:
        add_log("INFO", "System", f"데이터 소스: {KMA_SOURCE}")
    yield


app = FastAPI(title="myAISky", version="0.3.0", lifespan=lifespan)

# 실행 위치와 무관하게 config.py 의 절대 경로 사용
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


# --------------------------------------------------------------------------- #
# 화면
# --------------------------------------------------------------------------- #
@app.get("/", response_class=FileResponse)
def dashboard() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


# --------------------------------------------------------------------------- #
# 날씨
# --------------------------------------------------------------------------- #
@app.get("/api/weather", response_model=Weather)
def api_weather() -> Weather:
    return get_weather()


@app.post("/api/sync", response_model=Weather)
def api_sync() -> Weather:
    add_log("INFO", "SyncAgent", "수동 동기화 요청")
    return get_weather(force=True)


# --------------------------------------------------------------------------- #
# 적재 기록 (weather_logs)
# --------------------------------------------------------------------------- #
DB_ERROR = "weather_logs.db 를 읽을 수 없습니다."


@app.get("/api/weather/logs", response_model=WeatherRecordPage)
def api_weather_logs(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0, le=1_000_000_000),
) -> WeatherRecordPage:
    try:
        total, items = database.fetch_weather_logs(limit, offset)
    except sqlite3.Error as exc:
        add_log("WARN", "StorageAgent", f"DB 조회 실패 ({type(exc).__name__})")
        raise HTTPException(503, DB_ERROR) from None
    return WeatherRecordPage(total=total, limit=limit, offset=offset, items=items)


@app.get("/api/weather/logs/{log_id}", response_model=WeatherRecord)
def api_weather_log(log_id: int) -> WeatherRecord:
    try:
        # SQLite 정수 범위를 벗어난 번호는 없는 기록으로 본다
        record = database.fetch_weather_log(log_id) if 0 < log_id < 2**63 else None
    except sqlite3.Error as exc:
        add_log("WARN", "StorageAgent", f"DB 조회 실패 ({type(exc).__name__})")
        raise HTTPException(503, DB_ERROR) from None
    if record is None:
        raise HTTPException(404, "해당 번호의 기록이 없습니다.")
    return WeatherRecord(**record)


@app.post("/api/weather/logs", response_model=WeatherRecord, status_code=201)
def api_collect_weather_log() -> WeatherRecord:
    """기상청에서 새로 받아 적재한 뒤 저장된 행을 돌려준다. 본문은 받지 않는다."""
    add_log("INFO", "SyncAgent", "수집·적재 요청")
    weather = get_weather(force=True)
    if weather.log_id is None:
        raise HTTPException(
            503, "저장하지 못했습니다. 기상청 수신 또는 DB 상태를 /api/logs 에서 확인하세요."
        )
    return WeatherRecord(
        id=weather.log_id,
        temperature=weather.temperature,
        condition=weather.condition,
        timestamp=weather.timestamp,
    )


# --------------------------------------------------------------------------- #
# 에이전트 로그, 리포트
# --------------------------------------------------------------------------- #
@app.get("/api/logs", response_model=list[LogEntry])
def api_logs() -> list[LogEntry]:
    return list_logs()


@app.post("/api/report", response_model=Report)
def api_report() -> Report:
    weather = get_weather()
    now = datetime.now(KST)
    generated_at = now.strftime("%Y-%m-%d %H:%M:%S")

    def show(value: Optional[float], unit: str) -> str:
        return "정보 없음" if value is None else f"{value}{unit}"

    lines = [
        "myAISky 기상 리포트",
        f"생성 시각 : {generated_at} (KST)",
        f"지역      : {weather.location}",
        f"기준 시각 : {weather.observed_at}",
        f"데이터    : {weather.source}",
        "",
        f"기온      : {weather.temperature}°C",
        f"상태      : {weather.condition}",
        f"습도      : {show(weather.humidity, '%')}",
        f"풍속      : {show(weather.wind_speed, 'm/s')}",
        f"강수량    : {show(weather.precipitation, 'mm')}",
        "",
        f"분석      : {weather.analysis}",
    ]
    if weather.is_sample:
        lines += ["", "※ 샘플 데이터로 작성된 리포트입니다. 실제 날씨가 아닙니다."]

    add_log("OK", "ReportAgent", "리포트 생성 완료")
    return Report(
        generated_at=generated_at,
        filename=f"myAISky_report_{now:%Y%m%d_%H%M%S}.txt",
        content="\n".join(lines),
    )
