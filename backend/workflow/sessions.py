import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from config import settings


@dataclass
class SchemaSession:
    session_id: str
    mode: str
    catalogue: Dict[str, Any]
    relationships: List[Dict[str, Any]]
    retriever: Any = None
    executor: Any = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    last_used: float = 0.0


class SessionStore:
    """In-memory session registry with TTL expiry and an LRU cap."""

    def __init__(
        self,
        ttl_seconds: Optional[int] = None,
        max_sessions: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
        sweep_interval_seconds: Optional[float] = None,
    ):
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.SESSION_TTL_SECONDS
        self.max_sessions = max(
            1, max_sessions if max_sessions is not None else settings.MAX_SESSIONS
        )
        self.sweep_interval_seconds = (
            sweep_interval_seconds
            if sweep_interval_seconds is not None
            else settings.SESSION_SWEEP_INTERVAL_SECONDS
        )
        self._clock = clock
        self._sessions: Dict[str, SchemaSession] = {}
        self._lock = threading.RLock()
        self._sweeper: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def _new_id_locked(self) -> str:
        session_id = secrets.token_urlsafe(32)
        while session_id in self._sessions:
            session_id = secrets.token_urlsafe(32)
        return session_id

    def _collect_expired_locked(self, now: float) -> List[SchemaSession]:
        expired = [
            session
            for session in self._sessions.values()
            if now - session.last_used > self.ttl_seconds
        ]
        for session in expired:
            self._sessions.pop(session.session_id, None)
        return expired

    def create(
        self,
        mode: str,
        catalogue: Dict[str, Any],
        relationships: List[Dict[str, Any]],
        retriever: Any = None,
        executor: Any = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SchemaSession:
        with self._lock:
            now = self._clock()
            self._collect_expired_locked(now)
            while len(self._sessions) >= self.max_sessions:
                oldest = min(self._sessions.values(), key=lambda item: item.last_used)
                self._sessions.pop(oldest.session_id, None)
            session = SchemaSession(
                session_id=self._new_id_locked(),
                mode=mode,
                catalogue=catalogue,
                relationships=relationships,
                retriever=retriever,
                executor=executor,
                metadata=metadata or {},
                created_at=now,
                last_used=now,
            )
            self._sessions[session.session_id] = session
        return session

    def get(self, session_id: Optional[str]) -> Optional[SchemaSession]:
        if not session_id:
            return None
        with self._lock:
            now = self._clock()
            self._collect_expired_locked(now)
            session = self._sessions.get(session_id)
            if session is not None:
                session.last_used = now
        return session

    def remove(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        return session is not None

    def purge_expired(self) -> int:
        with self._lock:
            expired = self._collect_expired_locked(self._clock())
        return len(expired)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()

    def __len__(self) -> int:
        self.purge_expired()
        with self._lock:
            return len(self._sessions)

    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(self.sweep_interval_seconds):
            self.purge_expired()

    def start_sweeper(self) -> None:
        if self._sweeper is not None and self._sweeper.is_alive():
            return
        self._stop_event.clear()
        self._sweeper = threading.Thread(
            target=self._sweep_loop, daemon=True, name="session-sweeper"
        )
        self._sweeper.start()

    def stop_sweeper(self) -> None:
        self._stop_event.set()
        if self._sweeper is not None:
            self._sweeper.join(timeout=2)
            self._sweeper = None
