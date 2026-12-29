import asyncio
import threading

import pytest

from jendhub.services.site.rendered import FileKey, Render, RenderedFile, RenderedFiles

FIRST, SECOND, THIRD = (FileKey(1, "app@1.0.0.0", f"{name}.bend") for name in "abc")


def render(calls: list[str], path: str, size: int = 10) -> Render:
    async def rendered() -> RenderedFile:
        calls.append(path)
        await asyncio.sleep(0)
        return RenderedFile("app@1.0.0.0", None, path, 1, 1, b"x" * size)

    return rendered


async def test_requests_at_the_same_time_share_one_render() -> None:
    calls: list[str] = []
    files = RenderedFiles(60, 100)
    found = await asyncio.gather(*(files.get(FIRST, render(calls, "a")) for _ in range(5)))
    assert calls == ["a"]
    assert len({id(file) for file in found}) == 1
    assert not files.pending


async def test_the_least_recently_used_file_goes_first() -> None:
    calls: list[str] = []
    files = RenderedFiles(60, 20)
    for key, path in ((FIRST, "a"), (SECOND, "b"), (FIRST, "a"), (THIRD, "c"), (FIRST, "a")):
        await files.get(key, render(calls, path))
    assert calls == ["a", "b", "c"]
    assert files.size == 20
    await files.get(SECOND, render(calls, "b"))
    assert calls == ["a", "b", "c", "b"]


async def test_an_old_or_too_large_file_is_rendered_again() -> None:
    calls: list[str] = []
    old, small = RenderedFiles(0, 100), RenderedFiles(60, 5)
    for files in (old, old, small, small):
        await files.get(FIRST, render(calls, "a"))
    assert calls == ["a"] * 4
    assert small.size == 0


async def test_a_failed_render_is_not_kept() -> None:
    files = RenderedFiles(60, 100)

    async def broken() -> RenderedFile:
        raise RuntimeError("broken")

    with pytest.raises(RuntimeError, match="broken"):
        await files.get(FIRST, broken)
    calls: list[str] = []
    assert (await files.get(FIRST, render(calls, "a"))).path == "a"


async def test_a_waiting_request_survives_one_that_stops() -> None:
    calls: list[str] = []
    files = RenderedFiles(60, 100)
    stopped = asyncio.create_task(files.get(FIRST, render(calls, "a")))
    waiting = asyncio.create_task(files.get(FIRST, render(calls, "a")))
    await asyncio.sleep(0)
    stopped.cancel()
    assert (await waiting).path == "a"
    assert calls == ["a"]


async def test_slow_renders_leave_the_default_threads_free() -> None:
    files = RenderedFiles(60, 100)
    release = threading.Event()
    slow = [asyncio.create_task(files.run(release.wait, 10)) for _ in range(50)]
    try:
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 5) == "free"
    finally:
        release.set()
    assert all(await asyncio.gather(*slow))
