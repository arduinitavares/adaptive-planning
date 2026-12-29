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
        # Native Task.cancel() can interrupt run_sync while its thread keeps
        # running. A task group cancels a queued offload but joins an active
        # one before we release the service slot and (for writes) the lock.
        result = None
        error = None

        async def offload():
            nonlocal result, error
            try:
                result = await anyio.to_thread.run_sync(fn, *args)
            except Exception as exc:
                # Preserve handler errors without wrapping them in an ExceptionGroup.
                error = exc

        async with self.capacity:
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
