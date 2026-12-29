"""Bound the synchronous work shared by a service's dashboard and MCP tools."""
from __future__ import annotations

from collections.abc import Callable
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
        result = None
        error = None

        async def offload():
            nonlocal result, error
            try:
                # The request already owns a host token. A private limiter
                # keeps run_sync from borrowing a second one.
                result = await anyio.to_thread.run_sync(fn, *args, limiter=anyio.CapacityLimiter(1))
            except Exception as exc:
                # Preserve handler errors without wrapping them in an ExceptionGroup.
                error = exc

        # Keep both queues in the request task so cancellation wins a race
        # with a permit handoff. Join an admitted worker before releasing
        # either token or the writer lock, even on native Task.cancel().
        async with self.capacity, anyio.to_thread.current_default_thread_limiter():
            async with anyio.create_task_group() as group:
                group.start_soon(offload)
        if error is not None:
            raise error
        return result

    async def write(self, fn: Callable, *args):
        # Queue writers before taking capacity so a slow mutation leaves room for reads.
        async with self.writer:
            return await self.run(fn, *args)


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
