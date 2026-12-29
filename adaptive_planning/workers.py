"""Bound the synchronous work shared by a service's dashboard and MCP tools."""
from __future__ import annotations

from collections.abc import Callable
import threading
from weakref import WeakValueDictionary

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread


class ServiceWorkers:
    def __init__(self, service: object) -> None:
        # Keep the identity key valid for as long as any caller holds these gates.
        self._service = service
        self.capacity = anyio.CapacityLimiter(2)
        self.writer = anyio.Lock()

    async def run(self, fn: Callable, *args):
        # Keep admission and submission in the request task. No child can
        # race ahead of a cancellation at the last checkpoint in run_sync.
        async with self.capacity, anyio.to_thread.current_default_thread_limiter():
            return await _run_admitted(fn, *args)

    async def write(self, fn: Callable, *args):
        # Queue writers before taking capacity so a slow mutation leaves room for reads.
        async with self.writer:
            return await self.run(fn, *args)


async def _run_admitted(fn: Callable, *args):
    """Cancel before the handler starts, or join it before returning the permits."""
    gate = threading.Lock()
    running = False
    cancel_waiter: anyio.Event | None = None

    def invoke():
        nonlocal running
        with gate:
            if cancel_waiter is not None:
                return
            running = True
        try:
            return fn(*args)
        finally:
            with gate:
                running = False
                waiter = cancel_waiter
            if waiter is not None:
                anyio.from_thread.run_sync(waiter.set)

    try:
        # The request already holds the host permit.
        return await anyio.to_thread.run_sync(invoke, limiter=anyio.CapacityLimiter(1))
    except anyio.get_cancelled_exc_class():
        # Native Task.cancel() can interrupt AnyIO's shield while a thread
        # continues. Only a handler that won the gate needs to be joined.
        with gate:
            cancel_waiter = anyio.Event()
            if not running:
                raise
        with anyio.CancelScope(shield=True):
            while not cancel_waiter.is_set():
                try:
                    await cancel_waiter.wait()
                except anyio.get_cancelled_exc_class():
                    continue
        raise


_WORKERS: anyio.lowlevel.RunVar[WeakValueDictionary[int, ServiceWorkers]] = anyio.lowlevel.RunVar(
    "_adaptive_planning_workers"
)


def workers_for(service: object) -> ServiceWorkers:
    """Share limits across overlapping calls, including unhashable service adapters."""
    workers = _WORKERS.get(None)
    if workers is None:
        workers = WeakValueDictionary()
        _WORKERS.set(workers)
    key = id(service)
    current = workers.get(key)
    if current is None:
        current = ServiceWorkers(service)
        workers[key] = current
    return current
