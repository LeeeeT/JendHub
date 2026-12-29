from collections.abc import AsyncGenerator
from itertools import count

import httpx
import numpy as np
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.conversions.common_types import QueryResponse
from qdrant_client.http.exceptions import ResponseHandlingException

from jendhub.embedding.model import Vectors
from jendhub.settings import QdrantSettings
from jendhub.vectors import index as vector_module
from jendhub.vectors.index import (
    CODE,
    NAME,
    Projected,
    VectorConfig,
    VectorIndex,
    open_vector_index,
)

COLLECTIONS = count()
CONFIGS = [VectorConfig(8, "none"), VectorConfig(8, "int8"), VectorConfig(4, "binary")]


def basis(size: int, dimensions: int = 8) -> np.ndarray[tuple[int, int], np.dtype[np.float32]]:
    vectors = np.zeros((size, dimensions), dtype=np.float32)
    for row in range(size):
        vectors[row, row % dimensions] = 1.0
        vectors[row, (row + 1) % dimensions] = 0.5
    return vectors


def projected(
    points: list[int], code: np.ndarray[tuple[int, int], np.dtype[np.float32]]
) -> Projected:
    modules = [f"module{point}" for point in points]
    return Projected(
        points, code, code[::-1].copy(), modules, [[f"use{point}"] for point in points]
    )


@pytest.fixture
async def index(qdrant_settings: QdrantSettings) -> AsyncGenerator[VectorIndex]:
    async with open_vector_index(qdrant_settings) as opened:
        yield opened


@pytest.mark.parametrize("config", CONFIGS, ids=lambda config: config.label)
async def test_search_finds_the_nearest_point(index: VectorIndex, config: VectorConfig) -> None:
    name = f"test-{next(COLLECTIONS)}"
    await index.create(name, config)
    vectors = basis(4)
    await index.upsert(name, config, projected([10, 11, 12, 13], vectors), "release")
    found = await index.search(name, config, vectors[2], 2)
    assert found[0].point == 12
    assert found[0].score == pytest.approx(1.0, abs=0.05)
    assert (found[0].release, found[0].module) == ("release", "module12")


async def test_delete_release_removes_only_its_points(index: VectorIndex) -> None:
    name = f"test-{next(COLLECTIONS)}"
    config = CONFIGS[0]
    await index.create(name, config)
    await index.upsert(name, config, projected([1, 2], basis(2)), "old")
    await index.upsert(name, config, projected([3], basis(3)[2:]), "new")
    await index.delete_release(name, "old")
    found = await index.search(name, config, basis(1)[0], 10)
    assert [neighbor.point for neighbor in found] == [3]


@pytest.mark.parametrize("config", CONFIGS, ids=lambda config: config.label)
async def test_scores_gives_the_exact_cosine_of_the_named_points(
    index: VectorIndex, config: VectorConfig
) -> None:
    name = f"test-{next(COLLECTIONS)}"
    await index.create(name, config)
    vectors = basis(3)
    await index.upsert(name, config, projected([5, 6, 7], vectors), "release")
    query = vectors[1]
    code = await index.scores(name, config, query, [6, 7, 8], CODE)
    names = await index.scores(name, config, query, [5], NAME)
    expected = config.project(vectors) @ config.project(query.reshape(1, -1))[0]
    tolerance = 0.02 if config.quantization == "int8" else 1e-5
    assert sorted(code) == [6, 7]
    assert code[7] == pytest.approx(float(expected[2]), abs=tolerance)
    assert names[5] == pytest.approx(float(expected[2]), abs=tolerance)


async def test_create_twice_keeps_the_points(index: VectorIndex) -> None:
    name = f"test-{next(COLLECTIONS)}"
    config = CONFIGS[0]
    await index.create(name, config)
    await index.upsert(name, config, projected([1], basis(1)), "release")
    await index.create(name, config)
    assert [neighbor.point for neighbor in await index.search(name, config, basis(1)[0], 1)] == [1]


async def test_upsert_projects_only_the_current_batch(
    index: VectorIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"test-{next(COLLECTIONS)}"
    config = CONFIGS[0]
    await index.create(name, config)
    project = VectorConfig.project
    sizes: list[int] = []

    def measure(self: VectorConfig, vectors: Vectors) -> Vectors:
        sizes.append(len(vectors))
        return project(self, vectors)

    monkeypatch.setattr(vector_module, "UPSERT_BATCH", 2)
    monkeypatch.setattr(VectorConfig, "project", measure)
    await index.upsert(name, config, projected([1, 2, 3, 4, 5], basis(5)), "release")
    assert sizes == [2, 2, 2, 2, 1, 1]
    assert await index.release_size(name, "release") == 5


class DroppingClient(AsyncQdrantClient):
    def __init__(self, failures: list[Exception]) -> None:
        super().__init__(location=":memory:")
        self.failures = failures

    async def query_points(self, *_: object, **__: object) -> QueryResponse:
        if self.failures:
            raise ResponseHandlingException(self.failures.pop())
        return QueryResponse(points=[])


@pytest.mark.parametrize("error", [httpx.ReadError(""), httpx.RemoteProtocolError("")])
async def test_a_search_asks_again_after_a_dropped_connection(error: Exception) -> None:
    config = CONFIGS[0]
    assert await VectorIndex(DroppingClient([error])).search("x", config, basis(1)[0], 5) == []
    with pytest.raises(ResponseHandlingException):
        await VectorIndex(DroppingClient([error, error])).search("x", config, basis(1)[0], 5)


async def test_a_search_does_not_ask_again_after_a_timeout() -> None:
    index = VectorIndex(DroppingClient([httpx.ReadTimeout("")]))
    with pytest.raises(ResponseHandlingException):
        await index.search("x", CONFIGS[0], basis(1)[0], 5)
