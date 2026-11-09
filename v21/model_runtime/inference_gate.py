"""Bounded FIFO admission. A running worker alone owns and releases its slot."""
import asyncio
from collections import deque
import threading
import time
import uuid


class QueueFull(Exception):
    pass


class QueueWaitTimeout(Exception):
    pass


class ClientGone(Exception):
    pass


class GenerationGate:
    def __init__(self, max_pending=4, wait_seconds=90):
        if type(max_pending) is not int or not 1 <= max_pending <= 16:
            raise ValueError('max_pending must be 1..16')
        if not 0 < wait_seconds <= 300:
            raise ValueError('wait_seconds must be positive and <=300')
        self.max_pending = max_pending
        self.wait_seconds = wait_seconds
        self._lock = threading.Lock()
        self._pending = deque()
        self._active = None

    def snapshot(self):
        with self._lock:
            return {'active': int(self._active is not None), 'pending': len(self._pending)}

    async def acquire(self, disconnected=None):
        ticket = uuid.uuid4().hex
        started = time.monotonic()
        with self._lock:
            if self._active is not None and len(self._pending) >= self.max_pending:
                raise QueueFull()
            # Also enforce the cap while the previous worker has finished but
            # the head waiter has not yet been scheduled by the event loop.
            if self._pending and len(self._pending) >= self.max_pending:
                raise QueueFull()
            self._pending.append(ticket)
        try:
            while True:
                if disconnected is not None and await disconnected():
                    raise ClientGone()
                with self._lock:
                    if self._active is None and self._pending[0] == ticket:
                        self._pending.popleft()
                        self._active = ticket
                        return ticket, time.monotonic() - started
                if time.monotonic() - started >= self.wait_seconds:
                    raise QueueWaitTimeout()
                await asyncio.sleep(min(0.025, self.wait_seconds / 4))
        except BaseException:
            with self._lock:
                if ticket in self._pending:
                    self._pending.remove(ticket)
            raise

    def release(self, ticket):
        with self._lock:
            if self._active != ticket:
                raise RuntimeError('Only the active inference worker may release its slot')
            self._active = None
