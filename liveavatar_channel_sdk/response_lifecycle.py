"""Internal response lifecycle correlation and deduplication."""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from dataclasses import dataclass

from liveavatar_channel_sdk.response_state import ResponseStateEvent

_TERMINAL_STATES = {"REJECTED", "FINISHED"}


@dataclass
class _PendingResponse:
    session_id: str
    request_id: str
    response_id: str
    _future: asyncio.Future[ResponseStateEvent]
    latest: ResponseStateEvent | None = None
    terminal: ResponseStateEvent | None = None

    @property
    def is_finished(self) -> bool:
        return self.terminal is not None

    async def wait_finished(self) -> ResponseStateEvent:
        return await asyncio.shield(self._future)


def _record_sequence(ranges: list[tuple[int, int]], seq: int) -> bool:
    """Insert an unseen sequence into sorted, disjoint inclusive ranges."""
    index = bisect_left(ranges, (seq, seq))
    if index < len(ranges) and ranges[index][0] == seq:
        return False
    start = end = seq
    first = index
    if index > 0:
        left_start, left_end = ranges[index - 1]
        if seq <= left_end:
            return False
        if seq - left_end == 1:
            first = index - 1
            start = left_start
    last = index
    if index < len(ranges) and ranges[index][0] - seq == 1:
        last = index + 1
        end = ranges[index][1]
    ranges[first:last] = [(start, end)]
    return True


class _ResponseLifecycleCoordinator:
    """Deduplicates session events and correlates locally-created responses."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._seen_sequences: dict[str, list[tuple[int, int]]] = {}
        self._pending: dict[tuple[str, str], _PendingResponse] = {}

    async def register(
        self, session_id: str, request_id: str, response_id: str
    ) -> _PendingResponse:
        key = (session_id, response_id)
        async with self._lock:
            if key in self._pending:
                raise ValueError(
                    f"response {response_id!r} is already registered for session {session_id!r}"
                )
            pending = _PendingResponse(
                session_id=session_id,
                request_id=request_id,
                response_id=response_id,
                _future=asyncio.get_running_loop().create_future(),
            )
            self._pending[key] = pending
            return pending

    async def rollback(self, pending: _PendingResponse, error: BaseException) -> None:
        async with self._lock:
            key = (pending.session_id, pending.response_id)
            if self._pending.get(key) is pending:
                self._pending.pop(key)
        if pending._future.done():
            return
        if isinstance(error, asyncio.CancelledError):
            pending._future.cancel()
        else:
            pending._future.add_done_callback(_consume_future_exception)
            pending._future.set_exception(error)

    async def handle(self, event: ResponseStateEvent) -> bool:
        completed: asyncio.Future[ResponseStateEvent] | None = None
        async with self._lock:
            seen = self._seen_sequences.setdefault(event.session_id, [])
            if not _record_sequence(seen, event.seq):
                return False

            pending = self._pending.get((event.session_id, event.response_id))
            if pending is not None and pending.request_id == event.request_id:
                if pending.terminal is None:
                    pending.latest = event
                    if event.state in _TERMINAL_STATES:
                        pending.terminal = event
                        completed = pending._future

        if completed is not None and not completed.done():
            completed.set_result(event)
        return True

    async def reset(self) -> None:
        async with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
            self._seen_sequences.clear()
        for response in pending:
            if not response._future.done():
                response._future.cancel()


def _consume_future_exception(future: asyncio.Future) -> None:
    if not future.cancelled():
        future.exception()
