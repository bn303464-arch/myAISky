"""myAISky - AI Weather & Agent Monitoring Dashboard (1교시: 백엔드 + 대시보드)

실행:  uvicorn app:app --reload
접속:  http://127.0.0.1:8000

날씨 데이터 우선순위
  1) 기상청 초단기실황 API  (환경변수 KMA_SERVICE_KEY 가 있을 때)
  2) Open-Meteo 공개 API    (키 불필요)
  3) 내장 샘플 데이터        (네트워크가 막힌 샌드박스용, 화면에 '샘플'로 표시)
"""

import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import unquote

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"

KST = timezone(timedelta(hours=9))

# 서울 (위경도 = Open-Meteo, nx/ny = 기상청 격자 좌표)
LOCATION_NAME = "서울"
LATITUDE, LONGITUDE = 37.5665, 126.9780
KMA_NX, KMA_NY = 60, 127

KMA_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

REQUEST_TIMEOUT = 5          # 초
CACHE_TTL = 300              # 실데이터 캐시 (초)
FALLBACK_TTL = 30            # 샘플/이전 값은 짧게 캐시하고 곧 재시도


# --------------------------------------------------------------------------- #
# 데이터 모델
# --------------------------------------------------------------------------- #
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
    observed_at: str
    source: str
    is_sample: bool = False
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


# --------------------------------------------------------------------------- #
# 에이전트 로그 (메모리 보관, 최근 100건)
# --------------------------------------------------------------------------- #
_logs: deque[LogEntry] = deque(maxlen=100)
_log_ids = count(1)
_log_lock = threading.Lock()


def add_log(level: str, agent: str, message: str) -> None:
    with _log_lock:
        _logs.append(
            LogEntry(
                id=next(_log_ids),
                time=datetime.now(KST).strftime("%H:%M:%S"),
                level=level,
                agent=agent,
                message=message,
            )
        )


def describe_error(exc: Exception) -> str:
    """예외 메시지에는 요청 URL(=서비스 키)이 섞일 수 있어 종류만 남긴다."""
    response = getattr(exc, "response", None)
    if response is not None:
        return f"HTTP {response.status_code}"
    return type(exc).__name__


# --------------------------------------------------------------------------- #
# 날씨 수집
# --------------------------------------------------------------------------- #
KMA_PTY = {
    "0": "강수 없음", "1": "비", "2": "비/눈", "3": "눈",
    "5": "빗방울", "6": "빗방울/눈날림", "7": "눈날림",
}

WMO_CODES = {
    0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림",
    45: "안개", 48: "서리 안개",
    51: "약한 이슬비", 53: "이슬비", 55: "강한 이슬비",
    56: "어는 이슬비", 57: "강한 어는 이슬비",
    61: "약한 비", 63: "비", 65: "강한 비",
    66: "어는 비", 67: "강한 어는 비",
    71: "약한 눈", 73: "눈", 75: "강한 눈", 77: "싸락눈",
    80: "약한 소나기", 81: "소나기", 82: "강한 소나기",
    85: "약한 소낙눈", 86: "강한 소낙눈",
    95: "뇌우", 96: "우박 동반 뇌우", 99: "강한 우박 동반 뇌우",
}


def fetch_kma_weather(service_key: str) -> Weather:
    """[초안] 기상청 초단기실황 조회. 키는 공공데이터포털(data.go.kr)에서 발급."""
    # 정시 자료가 올라오기까지 시간이 걸리므로 45분 전 시각을 기준으로 요청
    base = datetime.now(KST) - timedelta(minutes=45)
    response = requests.get(
        KMA_URL,
        params={
            "serviceKey": unquote(service_key),  # Encoding/Decoding 키 모두 허용
            "pageNo": 1,
            "numOfRows": 100,
            "dataType": "JSON",
            "base_date": base.strftime("%Y%m%d"),
            "base_time": base.strftime("%H00"),
            "nx": KMA_NX,
            "ny": KMA_NY,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    body = response.json()["response"]
    if body["header"]["resultCode"] != "00":
        raise ValueError(body["header"]["resultMsg"])

    values = {i["category"]: i["obsrValue"] for i in body["body"]["items"]["item"]}

    def number(key: str) -> Optional[float]:
        try:
            value = float(values[key])
        except (KeyError, ValueError):
            return None
        return value if value > -900 else None   # -900 이하는 결측값

    temperature = number("T1H")
    if temperature is None:
        raise ValueError("기온(T1H) 값이 없습니다")

    return Weather(
        location=LOCATION_NAME,
        temperature=temperature,
        condition=KMA_PTY.get(str(values.get("PTY")), "정보 없음"),
        humidity=number("REH"),
        wind_speed=number("WSD"),
        precipitation=number("RN1"),
        observed_at=base.strftime("%Y-%m-%d %H:00"),
        source="기상청 초단기실황",
    )


def fetch_open_meteo() -> Weather:
    """Open-Meteo: 현재 날씨 + 최근 12시간 기온 (수치예보 모델 기반 값)."""
    response = requests.get(
        OPEN_METEO_URL,
        params={
            "latitude": LATITUDE,
            "longitude": LONGITUDE,
            "current": "temperature_2m,relative_humidity_2m,weather_code,"
                       "wind_speed_10m,precipitation",
            "hourly": "temperature_2m",
            "past_hours": 12,
            "forecast_hours": 1,
            "wind_speed_unit": "ms",
            "timezone": "Asia/Seoul",
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    current, hourly = data["current"], data["hourly"]

    trend = [
        TrendPoint(time=stamp[11:16], temperature=temp)
        for stamp, temp in zip(hourly["time"], hourly["temperature_2m"])
        if temp is not None
    ]
    return Weather(
        location=LOCATION_NAME,
        temperature=current["temperature_2m"],
        condition=WMO_CODES.get(current["weather_code"], "정보 없음"),
        humidity=current.get("relative_humidity_2m"),
        wind_speed=current.get("wind_speed_10m"),
        precipitation=current.get("precipitation"),
        observed_at=current["time"].replace("T", " "),
        source="Open-Meteo",
        trend=trend,
        trend_source="Open-Meteo",
    )


def sample_weather() -> Weather:
    """외부 API 를 쓸 수 없을 때 화면 확인용으로 쓰는 가짜 데이터."""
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
        source="샘플 데이터",
        is_sample=True,
        trend=trend,
        trend_source="샘플 데이터",
    )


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
    """실데이터 수집. 모든 소스가 실패하면 None."""
    weather: Optional[Weather] = None
    service_key = os.getenv("KMA_SERVICE_KEY", "").strip()

    if service_key:
        try:
            weather = fetch_kma_weather(service_key)
            add_log("OK", "WeatherAgent", f"기상청 실황 수신: {weather.temperature}°C")
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            add_log("WARN", "WeatherAgent", f"기상청 API 실패 ({describe_error(exc)})")

    # 기상청이 성공해도 기온 추이는 Open-Meteo 에서 가져온다
    try:
        meteo = fetch_open_meteo()
        if weather is None:
            weather = meteo
            add_log("OK", "WeatherAgent", f"Open-Meteo 수신: {weather.temperature}°C")
        else:
            weather.trend = meteo.trend
            weather.trend_source = meteo.trend_source
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        add_log("WARN", "WeatherAgent", f"Open-Meteo 실패 ({describe_error(exc)})")

    return weather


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
                source = _cached.source.split(" (")[0]
                weather = _cached.model_copy(update={"source": f"{source} (갱신 실패, 이전 값)"})
                add_log("WARN", "SyncAgent", "갱신 실패: 마지막 수신 값을 유지합니다")
            else:
                weather = sample_weather()
                weather.analysis = analyze(weather.trend)
                add_log("WARN", "SyncAgent", "외부 API 연결 불가: 샘플 데이터로 전환")

        _cached = weather
        _cache_expires = time.monotonic() + ttl
        return weather


# --------------------------------------------------------------------------- #
# 대시보드 화면
# --------------------------------------------------------------------------- #
DASHBOARD_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>myAISky · AI Weather &amp; Agent Monitoring Dashboard</title>
<link rel="icon" href="data:,">
<style>
  :root {
    --cream: rgba(248, 245, 238, .93);
    --card: #fffdf8;
    --line: #e8e2d4;
    --ink: #1f2a56;
    --muted: #5f6785;
    --blue: #2f5fb3;
    --coral: #e8706b;
    --charcoal: #1e2127;
    --shadow: 0 18px 48px rgba(31, 42, 86, .18);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    min-height: 100vh;
    padding: 40px 20px;
    font-family: "Pretendard", "Noto Sans KR", "Segoe UI", "Malgun Gothic", sans-serif;
    color: var(--ink);
    background-color: #dbe6f6;
    background-image: url("/images/sky.jpg");
    background-repeat: no-repeat;
    background-size: cover;
    background-position: center;
    background-attachment: fixed;
  }
  .container {
    max-width: 1120px;
    margin: 0 auto;
    padding: 32px;
    background: var(--cream);
    -webkit-backdrop-filter: blur(14px);
    backdrop-filter: blur(14px);       /* 배경의 글자가 비쳐 보이지 않게 흐림 처리 */
    border: 1px solid rgba(255, 255, 255, .7);
    border-radius: 26px;
    box-shadow: var(--shadow);
  }
  header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
  h1 { font-size: 2.2rem; letter-spacing: -.02em; }
  h1 span { color: var(--coral); }
  .subtitle { color: var(--muted); margin-top: 2px; }
  .badge {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 8px 14px; border-radius: 999px;
    background: #e5f4e8; color: #1d6b34; border: 1px solid #bfe3c8;
    font-size: .85rem; font-weight: 600;
  }
  .badge i { width: 9px; height: 9px; border-radius: 50%; background: #2ea44f; animation: pulse 1.8s infinite; }
  .badge.offline { background: #fdeceb; color: #a1302b; border-color: #f3c6c3; }
  .badge.offline i { background: #d0453f; animation: none; }
  @keyframes pulse { 50% { opacity: .35; } }

  .notice {
    margin-top: 18px; padding: 10px 14px; border-radius: 12px;
    background: #fff3d6; border: 1px solid #efd791; color: #6d5200; font-size: .9rem;
  }
  [hidden] { display: none !important; }

  .card {
    background: var(--card); border: 1px solid var(--line); border-radius: 18px;
    box-shadow: 0 4px 14px rgba(31, 42, 86, .07);
  }
  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-top: 24px; }
  .stat { padding: 16px 18px; }
  .stat .label { font-size: .8rem; color: var(--muted); }
  .stat .value { font-size: 1.75rem; font-weight: 700; margin-top: 4px; line-height: 1.3; }
  .stat .value small { font-size: .9rem; font-weight: 500; color: var(--muted); margin-left: 3px; }

  .main { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr); gap: 16px; margin-top: 16px; }
  .weather { padding: 22px; }
  h2 { font-size: 1.05rem; }
  h3 { font-size: .9rem; margin-top: 20px; }
  .meta { color: var(--muted); font-size: .8rem; margin-top: 3px; }
  .analysis {
    margin-top: 14px; padding: 12px 14px; border-left: 4px solid var(--coral);
    background: #fbf1ea; border-radius: 0 10px 10px 0; font-size: .92rem; line-height: 1.6;
  }
  .chart { position: relative; margin-top: 8px; height: 220px; }
  .chart svg { display: block; width: 100%; height: 100%; outline-offset: 2px; }
  .chart text { font-size: 11px; fill: var(--muted); }
  .chart text.end { font-size: 12px; font-weight: 700; fill: var(--ink); }
  .tooltip {
    position: absolute; top: 0; pointer-events: none; white-space: nowrap;
    transform: translateX(-50%); padding: 5px 10px; border-radius: 8px;
    background: var(--ink); color: #fff; font-size: .78rem;
  }
  details { margin-top: 8px; font-size: .82rem; color: var(--muted); }
  summary { cursor: pointer; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-variant-numeric: tabular-nums; }
  th, td { text-align: left; padding: 4px 8px; border-bottom: 1px solid var(--line); }

  .logs {
    display: flex; flex-direction: column; min-height: 420px;
    background: var(--charcoal); color: #d7dae0; border-radius: 18px; padding: 20px;
    box-shadow: 0 10px 26px rgba(20, 22, 28, .28);
  }
  .logs h2 { color: #fff; }
  .logs .meta { color: #8d94a3; }
  .log-body { position: relative; flex: 1; margin-top: 14px; }
  #logList {
    position: absolute; inset: 0; overflow-y: auto; list-style: none;
    font: .78rem/1.65 "Cascadia Code", Consolas, "Malgun Gothic", monospace;
  }
  #logList li { padding: 3px 0; border-bottom: 1px solid rgba(255, 255, 255, .06); overflow-wrap: anywhere; }
  .t { color: #7f8797; }
  .lv { display: inline-block; min-width: 3.6em; font-weight: 700; }
  .INFO { color: #7db4ff; } .OK { color: #6fd08c; } .WARN { color: #f2c14e; }
  .agent { color: #f29a95; }

  .control { margin-top: 16px; padding: 20px 22px; }
  .control-row { display: flex; justify-content: space-between; align-items: center; gap: 14px; flex-wrap: wrap; }
  .buttons { display: flex; gap: 10px; flex-wrap: wrap; }
  button {
    font: inherit; font-size: .9rem; font-weight: 600; cursor: pointer;
    padding: 10px 18px; border-radius: 12px; border: 1px solid var(--ink);
    background: var(--ink); color: #fff;
  }
  button.secondary { background: transparent; color: var(--ink); }
  button:hover { filter: brightness(1.12); }
  button:disabled { opacity: .5; cursor: wait; }
  #status { margin-top: 10px; font-size: .85rem; color: var(--muted); min-height: 1.3em; }
  pre {
    margin: 10px 0; padding: 14px; border-radius: 12px; background: #f3eee2;
    white-space: pre-wrap; font: .82rem/1.7 Consolas, "Malgun Gothic", monospace;
  }

  @media (max-width: 860px) {
    .main { grid-template-columns: minmax(0, 1fr); }
    .stats { grid-template-columns: repeat(2, 1fr); }
  }
  @media (max-width: 520px) {
    body { padding: 12px; }
    .container { padding: 18px; }
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>myAI<span>Sky</span></h1>
      <p class="subtitle">AI Weather &amp; Agent Monitoring Dashboard</p>
    </div>
    <div class="badge" id="badge" role="status"><i></i><span id="badgeText">24/7 Sandbox Active</span></div>
  </header>

  <p class="notice" id="notice" hidden>외부 날씨 API에 연결할 수 없어 <b>샘플 데이터</b>를 표시 중입니다. 실제 날씨가 아닙니다.</p>

  <section class="stats" aria-label="현재 날씨 요약">
    <div class="card stat"><div class="label">현재 기온</div><div class="value"><span id="temp">–</span><small>°C</small></div></div>
    <div class="card stat"><div class="label">날씨 상태</div><div class="value" id="condition">–</div></div>
    <div class="card stat"><div class="label">습도</div><div class="value"><span id="humidity">–</span><small>%</small></div></div>
    <div class="card stat"><div class="label">풍속</div><div class="value"><span id="wind">–</span><small>m/s</small></div></div>
  </section>

  <main class="main">
    <section class="card weather">
      <h2>실시간 기상 데이터 분석</h2>
      <p class="meta" id="meta">데이터를 불러오는 중…</p>
      <p class="analysis" id="analysis">분석 대기 중</p>
      <h3>온도 트렌드 (최근 12시간, °C)</h3>
      <p class="meta" id="trendMeta"></p>
      <div class="chart" id="chart"></div>
      <details>
        <summary>표로 보기</summary>
        <table><thead><tr><th>시각</th><th>기온 (°C)</th></tr></thead><tbody id="trendRows"></tbody></table>
      </details>
    </section>

    <aside class="logs">
      <h2>AI 에이전트 실시간 로그</h2>
      <p class="meta">3초마다 갱신 · 최근 100건</p>
      <div class="log-body"><ul id="logList" aria-live="polite"></ul></div>
    </aside>
  </main>

  <section class="card control">
    <div class="control-row">
      <div>
        <h2>Manual Control Panel</h2>
        <p class="meta">데이터를 즉시 동기화하거나 현재 상태 리포트를 생성합니다.</p>
      </div>
      <div class="buttons">
        <button id="syncBtn" type="button">데이터 동기화</button>
        <button id="reportBtn" type="button" class="secondary">리포트 생성</button>
      </div>
    </div>
    <p id="status" role="status"></p>
    <div id="reportBox" hidden>
      <pre id="reportText"></pre>
      <button id="downloadBtn" type="button" class="secondary">TXT 다운로드</button>
    </div>
  </section>
</div>

<script>
  const $ = (id) => document.getElementById(id);
  const SVG_NS = "http://www.w3.org/2000/svg";
  let trend = [];
  let report = null;
  let lastLogId = "";

  async function api(path, options) {
    const res = await fetch(path, options);
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  const show = (value) => (value === null || value === undefined ? "–" : value);

  function renderWeather(w) {
    $("temp").textContent = w.temperature.toFixed(1);
    $("condition").textContent = w.condition;
    $("humidity").textContent = show(w.humidity);
    $("wind").textContent = show(w.wind_speed);
    $("meta").textContent = `${w.location} · ${w.observed_at} 기준 · 출처: ${w.source}`
      + (w.precipitation === null ? "" : ` · 강수량 ${w.precipitation}mm`);
    $("analysis").textContent = w.analysis;
    $("trendMeta").textContent = w.trend_source ? `출처: ${w.trend_source}` : "";
    $("notice").hidden = !w.is_sample;
    trend = w.trend;
    drawChart();
    $("trendRows").replaceChildren(...trend.map((p) => {
      const tr = document.createElement("tr");
      for (const v of [p.time, p.temperature.toFixed(1)]) {
        const td = document.createElement("td");
        td.textContent = v;
        tr.appendChild(td);
      }
      return tr;
    }));
  }

  function el(name, attrs, text) {
    const node = document.createElementNS(SVG_NS, name);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function drawChart() {
    const box = $("chart");
    box.replaceChildren();
    if (trend.length < 2) {
      box.textContent = "표시할 기온 추이 데이터가 없습니다.";
      return;
    }
    const W = box.clientWidth, H = box.clientHeight;
    const pad = { left: 34, right: 46, top: 30, bottom: 24 };
    const temps = trend.map((p) => p.temperature);
    const lo = Math.floor(Math.min(...temps) - 1);
    const step = Math.max(1, Math.ceil((Math.max(...temps) + 1 - lo) / 4));
    const hi = lo + step * 4;
    const x = (i) => pad.left + (i * (W - pad.left - pad.right)) / (trend.length - 1);
    const y = (t) => pad.top + ((hi - t) * (H - pad.top - pad.bottom)) / (hi - lo);

    const svg = el("svg", {
      viewBox: `0 0 ${W} ${H}`, role: "img", tabindex: "0",
      "aria-label": "최근 기온 추이 선 그래프. 좌우 화살표 키로 시각별 값을 확인합니다.",
    });
    for (let t = lo; t <= hi; t += step) {
      svg.append(
        el("line", { x1: pad.left, x2: W - pad.right, y1: y(t), y2: y(t), stroke: "#e8e2d4" }),
        el("text", { x: pad.left - 8, y: y(t) + 4, "text-anchor": "end" }, t));
    }
    const every = Math.ceil(trend.length / Math.max(2, Math.floor(W / 70)));
    trend.forEach((p, i) => {
      if ((trend.length - 1 - i) % every === 0) {
        svg.append(el("text", { x: x(i), y: H - 6, "text-anchor": "middle" }, p.time));
      }
    });
    const points = trend.map((p, i) => `${x(i)},${y(p.temperature)}`).join(" ");
    const last = trend.length - 1;
    svg.append(
      el("polygon", { points: `${x(0)},${y(lo)} ${points} ${x(last)},${y(lo)}`, fill: "#2f5fb3", opacity: ".1" }),
      el("polyline", { points, fill: "none", stroke: "#2f5fb3", "stroke-width": 2,
                       "stroke-linejoin": "round", "stroke-linecap": "round" }),
      el("circle", { cx: x(last), cy: y(temps[last]), r: 4.5, fill: "#2f5fb3", stroke: "#fffdf8", "stroke-width": 2 }),
      el("text", { class: "end", x: x(last) + 9, y: y(temps[last]) + 4 }, temps[last].toFixed(1) + "°"));

    const cross = el("line", { y1: pad.top, y2: H - pad.bottom, stroke: "#5f6785", visibility: "hidden" });
    const dot = el("circle", { r: 4.5, fill: "#2f5fb3", stroke: "#fffdf8", "stroke-width": 2, visibility: "hidden" });
    svg.append(cross, dot);
    const tip = document.createElement("div");
    tip.className = "tooltip";
    tip.hidden = true;

    let active = last;
    function focusPoint(i) {
      active = Math.max(0, Math.min(last, i));
      const px = x(active);
      cross.setAttribute("x1", px);
      cross.setAttribute("x2", px);
      dot.setAttribute("cx", px);
      dot.setAttribute("cy", y(temps[active]));
      cross.setAttribute("visibility", "visible");
      dot.setAttribute("visibility", "visible");
      tip.textContent = `${trend[active].time} · ${temps[active].toFixed(1)}°C`;
      tip.hidden = false;
      tip.style.left = Math.max(55, Math.min(W - 55, px)) + "px";
    }
    function clearPoint() {
      cross.setAttribute("visibility", "hidden");
      dot.setAttribute("visibility", "hidden");
      tip.hidden = true;
    }
    svg.addEventListener("pointermove", (e) => {
      const px = e.clientX - svg.getBoundingClientRect().left;
      focusPoint(Math.round(((px - pad.left) / (W - pad.left - pad.right)) * last));
    });
    svg.addEventListener("pointerleave", clearPoint);
    svg.addEventListener("focus", () => focusPoint(active));
    svg.addEventListener("blur", clearPoint);
    svg.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      focusPoint(active + (e.key === "ArrowLeft" ? -1 : 1));
    });
    box.append(svg, tip);
  }

  function setOnline(online) {
    $("badge").classList.toggle("offline", !online);
    $("badgeText").textContent = online ? "24/7 Sandbox Active" : "Sandbox Offline";
  }

  async function loadWeather() {
    try {
      renderWeather(await api("/api/weather"));
    } catch (err) {
      $("meta").textContent = "날씨 데이터를 불러오지 못했습니다. (" + err.message + ")";
    }
  }

  async function loadLogs() {
    try {
      const logs = await api("/api/logs");
      setOnline(true);
      const newest = logs.length ? `${logs.at(-1).id}:${logs.at(-1).time}` : "";
      if (newest === lastLogId) return;
      const list = $("logList");
      const atBottom = !lastLogId || list.scrollHeight - list.scrollTop - list.clientHeight < 30;
      lastLogId = newest;
      list.replaceChildren(...logs.map((log) => {
        const li = document.createElement("li");
        for (const [cls, text] of [["t", log.time], ["lv " + log.level, log.level],
                                   ["agent", "[" + log.agent + "]"], ["", log.message]]) {
          const span = document.createElement("span");
          span.className = cls;
          span.textContent = text;
          li.append(span, " ");
        }
        return li;
      }));
      if (atBottom) list.scrollTop = list.scrollHeight;
    } catch {
      setOnline(false);
    }
  }

  async function runAction(button, label, action) {
    button.disabled = true;
    $("status").textContent = label + " 중…";
    try {
      $("status").textContent = await action();
    } catch (err) {
      $("status").textContent = `${label} 실패 (${err.message})`;
    } finally {
      button.disabled = false;
      loadLogs();
    }
  }

  $("syncBtn").addEventListener("click", (e) => runAction(e.currentTarget, "데이터 동기화", async () => {
    const w = await api("/api/sync", { method: "POST" });
    renderWeather(w);
    if (w.is_sample) return "외부 API에 연결하지 못해 샘플 데이터를 표시합니다.";
    if (w.source.includes("갱신 실패")) return "갱신에 실패해 이전 값을 유지합니다.";
    return `동기화 완료 (${new Date().toLocaleTimeString("ko-KR")})`;
  }));

  $("reportBtn").addEventListener("click", (e) => runAction(e.currentTarget, "리포트 생성", async () => {
    report = await api("/api/report", { method: "POST" });
    $("reportText").textContent = report.content;
    $("reportBox").hidden = false;
    return `리포트 생성 완료 (${report.generated_at})`;
  }));

  $("downloadBtn").addEventListener("click", () => {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob(["\\ufeff" + report.content], { type: "text/plain;charset=utf-8" }));
    link.download = report.filename;
    link.click();
    URL.revokeObjectURL(link.href);
  });

  new ResizeObserver(() => { if (trend.length) drawChart(); }).observe($("chart"));
  loadWeather().then(loadLogs);
  setInterval(loadLogs, 3000);
  setInterval(loadWeather, 60000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# FastAPI 앱
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_: FastAPI):
    add_log("INFO", "System", "myAISky 서버가 시작되었습니다")
    if not os.getenv("KMA_SERVICE_KEY", "").strip():
        add_log("INFO", "System", "KMA_SERVICE_KEY 미설정: Open-Meteo 를 사용합니다")
    yield


app = FastAPI(title="myAISky", version="0.1.0", lifespan=lifespan)

# 배경 이미지: /images/sky.jpg  (실행 위치와 무관하게 app.py 기준 경로 사용)
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD_HTML


@app.get("/api/weather", response_model=Weather)
def api_weather() -> Weather:
    return get_weather()


@app.post("/api/sync", response_model=Weather)
def api_sync() -> Weather:
    add_log("INFO", "SyncAgent", "수동 동기화 요청")
    return get_weather(force=True)


@app.get("/api/logs", response_model=list[LogEntry])
def api_logs() -> list[LogEntry]:
    with _log_lock:
        return list(_logs)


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
