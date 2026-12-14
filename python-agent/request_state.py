"""Bounded, process-local request state; durable ticket uniqueness stays in Java."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Any, Callable

from tools import UserContext


class RequestConflict(ValueError):
    """The same user/request ID was reused with different original input."""


class RequestCapacityError(RuntimeError):
    """All retained request slots are still within their retention period."""


class RequestReleased(RuntimeError):
    """A completed read-only result was evicted; the old ID must not execute again."""


class RequestDeadlineExceeded(RuntimeError):
    """The per-request budget expired while waiting for a reusable request lock."""


@dataclass
class _ReleasedRequest:
    session_id: str
    message: str
    expires_at: float


@dataclass
class RequestState:
    session_id: str
    message: str
    context: UserContext
    last_used: float
    active: int = 0
    response: Any = None
    lock: Any = field(default_factory=Lock)


class RequestStateCache:
    def __init__(self, ttl_seconds: float, max_entries: int,
                 clock: Callable[[], float] = monotonic,
                 lock_wait: Callable[[Any, float], bool] | None = None):
        if ttl_seconds <= 0 or max_entries < 1:
            raise ValueError("request cache TTL and capacity must be positive")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._lock_wait = lock_wait or (lambda lock, timeout: lock.acquire(timeout=timeout))
        self._guard = Lock()
        self._entries: dict[tuple[int, str], RequestState] = {}
        self._released: dict[tuple[int, str], _ReleasedRequest] = {}

    @staticmethod
    def _is_releasable(state: RequestState) -> bool:
        """Only a finished, fully responded request with no write fact is safe to drop."""
        context = state.context
        response = state.response
        return (state.active == 0 and response is not None
                and response.outcome == "completed"
                and not context.write_result_unknown
                and context.ticket_no is None
                and context.ticket_error is None
                and context._ticket_payload is None
                and "create_ticket" not in (response.toolCalls or []))

    def _release(self, key, state: RequestState, now: float) -> None:
        if key not in self._released and len(self._released) >= self.max_entries:
            # 只允许驱逐“已经到期”的旧标记；所有标记都还在原 TTL 内时，
            # 提前驱逐最早标记会让旧 ID 被当作全新请求放行，重新进入写工具。
            unexpired = [marker for marker in self._released.values()
                         if marker.expires_at > now]
            if len(unexpired) >= self.max_entries:
                raise RequestCapacityError("released markers are still within retention period")
            expired = [stored_key for stored_key, marker in self._released.items()
                       if marker.expires_at <= now]
            for stored_key in expired:
                del self._released[stored_key]
        self._released[key] = _ReleasedRequest(
            state.session_id, state.message, state.last_used + self.ttl_seconds)
        del self._entries[key]

    @contextmanager
    def lease(self, user_id: int, request_id: str, session_id: str, message: str,
              remaining: float | None = None):
        key = (user_id, request_id)
        with self._guard:
            now = self._clock()
            expired = [existing for existing, state in self._entries.items()
                       if state.active == 0 and now - state.last_used >= self.ttl_seconds]
            for existing in expired:
                del self._entries[existing]
            for released_key, marker in list(self._released.items()):
                if marker.expires_at <= now:
                    del self._released[released_key]
            state = self._entries.get(key)
            if state is None:
                marker = self._released.get(key)
                if marker is not None:
                    if marker.session_id != session_id or marker.message != message:
                        raise RequestConflict("request ID is bound to different input")
                    raise RequestReleased("a completed read-only response was released")
                # Retain unexpired write/unknown facts. Under pressure only the
                # least-recently-used completed read-only state may be released.
                if len(self._entries) >= self.max_entries:
                    candidates = sorted(
                        (existing for existing, candidate in self._entries.items()
                         if self._is_releasable(candidate)),
                        key=lambda existing: self._entries[existing].last_used)
                    if candidates:
                        # 若标记表也已占满且旧标记都未到期，_release 直接抛
                        # RequestCapacityError；旧只读 ID 的 TTL 保护因此不被新请求挤出。
                        self._release(candidates[0], self._entries[candidates[0]], now)
                if len(self._entries) >= self.max_entries:
                    raise RequestCapacityError("request state cache is full")
                state = RequestState(session_id, message, UserContext(user_id, request_id), now)
                self._entries[key] = state
            elif state.session_id != session_id or state.message != message:
                raise RequestConflict("request ID is bound to different input")
            state.active += 1
        acquired = False
        try:
            if remaining is not None:
                if remaining <= 0:
                    raise RequestDeadlineExceeded("no time remaining for request lock")
                acquired = self._lock_wait(state.lock, remaining)
                if not acquired:
                    raise RequestDeadlineExceeded("request lock wait exhausted budget")
            else:
                state.lock.acquire()
                acquired = True
            yield state
        finally:
            if acquired:
                state.lock.release()
            with self._guard:
                state.active -= 1
                state.last_used = self._clock()
