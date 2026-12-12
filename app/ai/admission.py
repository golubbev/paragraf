import asyncio
from contextlib import asynccontextmanager

from app.ai.adapters import ProviderError


class AIAdmission:
    def __init__(self, workers, backlog, traffic):
        self.slots = asyncio.Semaphore(workers)
        self.limit = workers + backlog
        self.scopes = set()
        self.active = 0
        self.traffic = traffic

    @property
    def pending(self):
        return len(self.scopes) - self.active

    @asynccontextmanager
    async def enter(self, scope, wait):
        if scope in self.scopes or len(self.scopes) >= self.limit:
            self.traffic.count("throttled")
            raise ProviderError("busy")
        self.scopes.add(scope)
        try:
            try:
                async with asyncio.timeout(wait):
                    await self.slots.acquire()
            except TimeoutError as error:
                self.traffic.count("throttled")
                raise ProviderError("busy") from error
            self.active += 1
            try:
                yield
            finally:
                self.active -= 1
                self.slots.release()
        finally:
            self.scopes.remove(scope)
