"""Bound the synchronous work shared by a service's dashboard and MCP tools."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import copy_context
import threading
from weakref import WeakValueDictionary

import anyio
import anyio.lowlevel
import anyio.to_thread


class ServiceWorkers:
    def __init__(self, service: object) -> None:
        # Keep the identity key valid for as long as any caller holds these gates.
        self._service = service
        self.capacity = anyio.CapacityLimiter(2)
        self.writer = anyio.Lock()

    async def run(self, fn: Callable, *args):
        async with self.capacity, anyio.to_thread.current_default_thread_limiter():
            # Admission can yield with cancellation shielded. Check the
            # enclosing deadline before submitting directly from this task.
            await anyio.lowlevel.checkpoint_if_cancelled()
            return await _run_admitted(fn, *args)

    async def write(self, fn: Callable, *args):
        # Queue writers before taking capacity so a slow mutation leaves room for reads.
        async with self.writer:
            return await self.run(fn, *args)


async def _run_admitted(fn: Callable, *args):
    """Use the event loop's executor and drain only work that has started."""
    started = threading.Event()
    cancelled = threading.Event()

    def invoke():
        started.set()
        if not cancelled.is_set():
            return fn(*args)

    work = asyncio.get_running_loop().run_in_executor(None, copy_context().run, invoke)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # Publish cancellation before checking for a start, so even a job
        # dequeued concurrently either skips the handler or is joined here.
        cancelled.set()
        if not started.is_set():
            work.cancel()
            raise
        with anyio.CancelScope(shield=True):
            while not work.done():
                try:
                    await asyncio.wait([work])
                except asyncio.CancelledError:
                    continue
        if not work.cancelled():
            work.exception()  # Observe a late failure while preserving cancellation.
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
