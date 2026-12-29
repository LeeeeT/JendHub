import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial

RENDERS = 2
THREADS = 2 * RENDERS


@dataclass(frozen=True)
class RenderedFile:
    release: str
    hash: str | None
    path: str
    lines: int
    definitions: int
    code: bytes


@dataclass(frozen=True)
class FileKey:
    generation: int
    release: str
    path: str


type Render = Callable[[], Awaitable[RenderedFile]]


@dataclass(frozen=True)
class Kept:
    file: RenderedFile
    until: float


@dataclass
class RenderedFiles:
    lifetime: float
    capacity: int
    kept: OrderedDict[FileKey, Kept] = field(default_factory=OrderedDict[FileKey, Kept])
    pending: dict[FileKey, asyncio.Task[RenderedFile]] = field(
        default_factory=dict[FileKey, asyncio.Task[RenderedFile]]
    )
    size: int = 0
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(RENDERS))
    threads: ThreadPoolExecutor = field(
        default_factory=lambda: ThreadPoolExecutor(THREADS, thread_name_prefix="render")
    )

    async def run[**P, T](self, step: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.threads, partial(step, *args, **kwargs))

    async def get(self, key: FileKey, render: Render) -> RenderedFile:
        found = self.kept.get(key)
        if found is not None and time.monotonic() < found.until:
            self.kept.move_to_end(key)
            return found.file
        task = self.pending.get(key)
        if task is None:
            task = asyncio.create_task(self.rendered(key, render))
            self.pending[key] = task
            task.add_done_callback(lambda _: self.pending.pop(key, None))
        return await asyncio.shield(task)

    async def rendered(self, key: FileKey, render: Render) -> RenderedFile:
        async with self.slots:
            file = await render()
        self.keep(key, file)
        return file

    def keep(self, key: FileKey, file: RenderedFile) -> None:
        self.drop(key)
        if len(file.code) > self.capacity:
            return
        self.kept[key] = Kept(file, time.monotonic() + self.lifetime)
        self.size += len(file.code)
        while self.size > self.capacity:
            self.drop(next(iter(self.kept)))

    def drop(self, key: FileKey) -> None:
        dropped = self.kept.pop(key, None)
        if dropped is not None:
            self.size -= len(dropped.file.code)
