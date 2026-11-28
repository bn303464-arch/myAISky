"""SQLite 적재 허브: backend/weather_logs.db 의 weather_logs 테이블.

모든 값은 파라미터 바인딩으로 전달하고, 연결은 작업마다 열고 닫는다.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import Optional

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    temperature REAL    NOT NULL,
    condition   TEXT    NOT NULL,
    timestamp   TEXT    NOT NULL
)
"""


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """성공하면 commit, 예외면 rollback 한 뒤 연결을 닫는다."""
    with closing(sqlite3.connect(DB_PATH, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            yield conn


def init_db() -> None:
    """DB 파일과 테이블이 없으면 만든다."""
    with _connect() as conn:
        conn.execute(SCHEMA)


def insert_weather_log(temperature: float, condition: str, timestamp: str) -> int:
    init_db()      # 실행 중에 DB 파일이 지워져도 다시 만든다
    with _connect() as conn:
        return conn.execute(
            "INSERT INTO weather_logs (temperature, condition, timestamp) "
            "VALUES (?, ?, ?)",
            (temperature, condition, timestamp),
        ).lastrowid


def fetch_weather_logs(limit: int, offset: int = 0) -> tuple[int, list[dict]]:
    """(전체 건수, 최신순 목록)."""
    init_db()
    with _connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]
        rows = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return total, [dict(row) for row in rows]


def fetch_weather_log(log_id: int) -> Optional[dict]:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs "
            "WHERE id = ?",
            (log_id,),
        ).fetchone()
    return dict(row) if row else None
