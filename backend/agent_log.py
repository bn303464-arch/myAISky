"""에이전트 로그 (메모리 보관, 최근 100건)."""

import threading
from collections import deque
from datetime import datetime
from itertools import count

from .config import KST
from .schemas import LogEntry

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


def list_logs() -> list[LogEntry]:
    with _log_lock:
        return list(_logs)
