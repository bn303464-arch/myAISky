"""경로, 환경 변수, 상수 설정."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_DIR / "frontend"
IMAGES_DIR = FRONTEND_DIR / "images"
DB_PATH = BACKEND_DIR / "weather_logs.db"


def load_env_file(path: Path) -> None:
    """.env 의 KEY=VALUE 를 환경 변수로 등록한다. 이미 설정된 환경 변수가 우선."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and not name.startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


load_env_file(PROJECT_DIR / ".env")


def kma_service_key() -> str:
    return os.getenv("KMA_SERVICE_KEY", "").strip()


KST = timezone(timedelta(hours=9))


def now_text() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


# 서울 (nx/ny = 기상청 격자 좌표)
LOCATION_NAME = "서울"
KMA_NX, KMA_NY = 55, 127

# 화면과 에이전트 로그에 표시하는 데이터 출처
KMA_SOURCE = "Korea Meteorological Administration (KMA)"

KMA_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"

REQUEST_TIMEOUT = 5          # 초
TREND_HOURS = 12             # 온도 트렌드 구간 (실황은 최근 24시간까지 제공)
TREND_WORKERS = 4            # 과거 시각 동시 조회 수
CACHE_TTL = 300              # 실데이터 캐시 (초)
FALLBACK_TTL = 30            # 샘플/이전 값은 짧게 캐시하고 곧 재시도
