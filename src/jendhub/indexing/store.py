from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from jendhub.corpus.definitions import Definition, Origin
from jendhub.db.pool import Pool
from jendhub.embedding.model import digest
from jendhub.errors import JendHubError
from jendhub.hub.api import Release
from jendhub.indexing.artifacts import Artifacts
from jendhub.search.sources import BASE_RELEASE
from jendhub.uses.failures import LoadError, errors_json, missing_inputs, summary
from jendhub.vectors.index import Quantization, VectorConfig, collection_name

INDEXER_VERSION = 6
LIVE = "live"
MAX_ATTEMPTS = 5
RETRY_BASE = timedelta(minutes=1)
RETRY_LIMIT = timedelta(hours=1)
RETRY_EXPONENT_LIMIT = 16

type GenerationState = Literal["building", "live", "retired"]


class IndexStoreError(JendHubError):
    pass


@dataclass(frozen=True)
class Generation:
    id: int
    corpus: str
    base_tag: str
    indexer_version: int
    state: GenerationState
    config: VectorConfig

    @property
    def collection(self) -> str:
        return collection_name(self.id, self.config)


@dataclass(frozen=True)
class Job:
    generation: int
    release: str
    name: str | None
    attempts: int


@dataclass(frozen=True)
class Written:
    points: list[int]
    removed: list[str]


@dataclass(frozen=True)
class Superseded:
    by: str


def source_order(definition: Definition) -> tuple[bool, str, str, int]:
    release = definition.origin.release
    module = f"{definition.origin.module}.bend"
    return (release is not None, str(release or ""), module, definition.start)


GENERATION_COLUMNS = sql.SQL(", ").join(
    map(
        sql.Identifier,
        ["id", "corpus", "base_tag", "indexer_version", "state", "dimensions", "quantization"],
    )
)

type GenerationRow = tuple[int, str, str, int, GenerationState, int, Quantization]


def generation(row: GenerationRow) -> Generation:
    id_, corpus, base_tag, indexer_version, state, dimensions, quantization = row
    config = VectorConfig(dimensions, quantization)
    return Generation(id_, corpus, base_tag, indexer_version, state, config)


class IndexStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def create_generation(
        self, corpus: str, base_tag: str, config: VectorConfig
    ) -> Generation:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                sql.SQL(
                    "INSERT INTO generations"
                    " (corpus, base_tag, indexer_version, dimensions, quantization)"
                    " VALUES (%s, %s, %s, %s, %s) RETURNING {}"
                ).format(GENERATION_COLUMNS),
                (corpus, base_tag, INDEXER_VERSION, config.dimensions, config.quantization),
            )
            row = await cursor.fetchone()
        if row is None:
            raise IndexStoreError("the new generation has no row")
        return generation(row)

    async def generation(self, generation_id: int) -> Generation:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                sql.SQL("SELECT {} FROM generations WHERE id = %s").format(GENERATION_COLUMNS),
                (generation_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(generation_id)
        return generation(row)

    async def generations(self, corpus: str | None) -> list[Generation]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                sql.SQL(
                    "SELECT {} FROM generations WHERE state <> 'retired'"
                    " AND (%(corpus)s::text IS NULL OR corpus = %(corpus)s) ORDER BY id"
                ).format(GENERATION_COLUMNS),
                {"corpus": corpus},
            )
            return [generation(row) for row in await cursor.fetchall()]

    async def live(self, corpus: str) -> Generation | None:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                sql.SQL("SELECT {} FROM generations WHERE corpus = %s AND state = 'live'").format(
                    GENERATION_COLUMNS
                ),
                (corpus,),
            )
            row = await cursor.fetchone()
        return None if row is None else generation(row)

    async def enqueue(self, generation_id: int, releases: list[tuple[str, str | None]]) -> None:
        async with self.pool.connection() as connection, connection.cursor() as cursor:
            await cursor.executemany(
                "INSERT INTO index_jobs (generation, release, name) VALUES (%s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                [(generation_id, release, name) for release, name in releases],
            )

    async def revalidate_invalid(self, base_tag: str, revision: int) -> None:
        async with self.pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                "DELETE FROM invalid_releases WHERE base_tag <> %s"
                " OR indexer_version <> %s OR (library_revision <> %s AND ("
                " EXISTS (SELECT FROM releases r WHERE r.id = ANY(missing_names))"
                " OR EXISTS (SELECT FROM packages p WHERE p.hash = ANY(missing_hashes))))"
                " RETURNING release",
                (base_tag, INDEXER_VERSION, revision),
            )
            releases = [release for (release,) in await cursor.fetchall()]
            await connection.execute(
                "UPDATE invalid_releases SET library_revision = %s WHERE library_revision <> %s",
                (revision, revision),
            )
            if releases:
                await connection.execute(
                    "UPDATE index_jobs j SET state = 'queued', attempts = 0, run_after = now(),"
                    " lease_until = NULL, error = NULL, finished_at = NULL FROM generations g"
                    " WHERE g.id = j.generation AND g.state <> 'retired'"
                    " AND g.base_tag = %s AND g.indexer_version = %s"
                    " AND j.release = ANY(%s) AND j.state = 'invalid'",
                    (base_tag, INDEXER_VERSION, releases),
                )

    async def latest_valid_releases(self) -> dict[str, str]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT DISTINCT ON (name) name, id FROM releases"
                " WHERE id NOT IN (SELECT release FROM invalid_releases)"
                " ORDER BY name, version_order DESC"
            )
            return dict(await cursor.fetchall())

    async def invalid_releases(self) -> set[str]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute("SELECT release FROM invalid_releases")
            return {release for (release,) in await cursor.fetchall()}

    async def is_invalid(self, release: str) -> bool:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT 1 FROM invalid_releases WHERE release = %s", (release,)
            )
            return await cursor.fetchone() is not None

    async def mark_invalid(
        self,
        job: Job,
        base_tag: str,
        errors: dict[str, LoadError],
        revision: int,
        stored: set[str],
    ) -> str | None:
        names, hashes = missing_inputs(errors, stored)
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute(
                "INSERT INTO invalid_releases"
                " (release, base_tag, errors, library_revision, indexer_version,"
                " missing_names, missing_hashes) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (release) DO UPDATE SET base_tag = EXCLUDED.base_tag,"
                " errors = EXCLUDED.errors, library_revision = EXCLUDED.library_revision,"
                " indexer_version = EXCLUDED.indexer_version, found_at = now(),"
                " missing_names = EXCLUDED.missing_names, missing_hashes = EXCLUDED.missing_hashes",
                (
                    job.release,
                    base_tag,
                    Jsonb(errors_json(errors)),
                    revision,
                    INDEXER_VERSION,
                    names,
                    hashes,
                ),
            )
            await connection.execute(
                "UPDATE index_jobs SET state = 'invalid', finished_at = now(), error = %s,"
                " lease_until = NULL WHERE generation = %s AND release = %s",
                (summary(errors), job.generation, job.release),
            )
            cursor = await connection.execute(
                "SELECT p.id FROM releases p JOIN releases own ON own.id = %s"
                " WHERE p.name = own.name AND p.version_order < own.version_order"
                " AND p.id NOT IN (SELECT release FROM invalid_releases)"
                " ORDER BY p.version_order DESC LIMIT 1",
                (job.release,),
            )
            row = await cursor.fetchone()
        return None if row is None else row[0]

    async def fail_abandoned(self) -> list[str]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "UPDATE index_jobs SET state = 'failed', lease_until = NULL,"
                " error = 'its worker stopped during each attempt'"
                " WHERE state = 'running' AND lease_until < now() AND attempts >= %s"
                " RETURNING release",
                (MAX_ATTEMPTS,),
            )
            return [release for (release,) in await cursor.fetchall()]

    async def claim(self, lease: timedelta) -> Job | None:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "UPDATE index_jobs SET state = 'running', attempts = attempts + 1,"
                " lease_until = now() + %s"
                " WHERE (generation, release) = ("
                "   SELECT j.generation, j.release FROM index_jobs j"
                "   JOIN generations g ON g.id = j.generation"
                "   WHERE g.state <> 'retired' AND j.run_after <= now()"
                "   AND (j.state = 'queued' OR (j.state = 'running' AND j.lease_until < now()))"
                "   ORDER BY j.release <> 'base', j.run_after, j.created_at, j.release"
                "   FOR UPDATE OF j SKIP LOCKED LIMIT 1)"
                " RETURNING generation, release, name, attempts",
                (lease,),
            )
            row = await cursor.fetchone()
        return None if row is None else Job(*row)

    async def finish(self, job: Job, state: Literal["done", "superseded", "invalid"]) -> None:
        async with self.pool.connection() as connection:
            await connection.execute(
                "UPDATE index_jobs SET state = %s, finished_at = now(), error = NULL,"
                " lease_until = NULL WHERE generation = %s AND release = %s",
                (state, job.generation, job.release),
            )

    async def fail(self, job: Job, error: str) -> bool:
        delay = min(RETRY_BASE * 2 ** (job.attempts - 1), RETRY_LIMIT)
        final = job.attempts >= MAX_ATTEMPTS
        async with self.pool.connection() as connection:
            await connection.execute(
                "UPDATE index_jobs SET state = %s, error = %s, run_after = now() + %s,"
                " lease_until = NULL WHERE generation = %s AND release = %s",
                ("failed" if final else "queued", error, delay, job.generation, job.release),
            )
        return final

    async def postpone(self, job: Job, error: str) -> None:
        async with self.pool.connection() as connection:
            await connection.execute(
                "UPDATE index_jobs SET state = 'queued', error = %s, attempts = attempts - 1,"
                " postponements = postponements + 1, lease_until = NULL,"
                " run_after = now() + least(%s * power(2, least(postponements, %s)), %s)"
                " WHERE generation = %s AND release = %s",
                (
                    error,
                    RETRY_BASE,
                    RETRY_EXPONENT_LIMIT,
                    RETRY_LIMIT,
                    job.generation,
                    job.release,
                ),
            )

    async def retry_failed(self, generation_id: int) -> None:
        async with self.pool.connection() as connection:
            await connection.execute(
                "UPDATE index_jobs SET state = 'queued', attempts = 0, postponements = 0,"
                " run_after = now()"
                " WHERE generation = %s AND state = 'failed'",
                (generation_id,),
            )

    async def job_states(self, generation_id: int) -> dict[str, int]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT state, count(*) FROM index_jobs WHERE generation = %s GROUP BY state",
                (generation_id,),
            )
            return dict(await cursor.fetchall())

    async def corpus(self, generation_id: int) -> tuple[list[Definition], list[tuple[str, str]]]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT id, kind, name, package, version, module, text, head, first_line, end_line"
                " FROM definitions WHERE generation = %s",
                (generation_id,),
            )
            rows = await cursor.fetchall()
            cursor = await connection.execute(
                "SELECT u.id, t.id FROM uses JOIN definitions u ON u.point = uses.user_point"
                " JOIN definitions t ON t.point = uses.target_point WHERE u.generation = %s",
                (generation_id,),
            )
            edges = [(user, target) for user, target in await cursor.fetchall()]
        definitions = [
            Definition(
                id_,
                kind,
                name,
                Origin(None if package is None else Release(package, version), module),
                text,
                head,
                first,
                end,
            )
            for id_, kind, name, package, version, module, text, head, first, end in rows
        ]
        definitions.sort(key=source_order)
        return definitions, sorted(edges)

    async def blockers(self, generation_id: int) -> int:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT count(*) FROM index_jobs WHERE generation = %s"
                " AND (state IN ('queued', 'running') OR (state = 'failed' AND release = %s))",
                (generation_id, BASE_RELEASE),
            )
            row = await cursor.fetchone()
        return 0 if row is None else row[0]

    async def promote(self, generation_id: int) -> None:
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute(
                "UPDATE generations SET state = 'retired', retired_at = now()"
                " WHERE corpus = (SELECT corpus FROM generations WHERE id = %s) AND id <> %s"
                " AND (state = 'live' OR (state = 'building' AND id < %s))",
                (generation_id, generation_id, generation_id),
            )
            await connection.execute(
                "UPDATE generations SET state = 'live' WHERE id = %s", (generation_id,)
            )

    async def retired(self, grace: timedelta) -> list[Generation]:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                sql.SQL(
                    "SELECT {} FROM generations WHERE state = 'retired' AND retired_at < now() - %s"
                ).format(GENERATION_COLUMNS),
                (grace,),
            )
            return [generation(row) for row in await cursor.fetchall()]

    async def delete_generation(self, generation_id: int) -> None:
        async with self.pool.connection() as connection:
            await connection.execute("DELETE FROM generations WHERE id = %s", (generation_id,))

    async def write(self, generation_id: int, artifacts: Artifacts) -> Written | Superseded:
        async with self.pool.connection() as connection, connection.transaction():
            removed = [artifacts.release]
            if artifacts.package is not None:
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
                    (generation_id, artifacts.package.name),
                )
                newer = await newer_release(connection, generation_id, artifacts)
                if newer is not None:
                    return Superseded(newer)
                removed += await older_releases(connection, generation_id, artifacts)
            changes = await delete_releases(connection, generation_id, removed)
            points = await insert(connection, generation_id, artifacts)
            changes.update(added_users(artifacts))
            await count_users(connection, generation_id, artifacts, changes)
        return Written(points, removed)

    async def release_size(self, generation_id: int, release: str) -> int:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT count(*) FROM definitions WHERE generation = %s AND release = %s",
                (generation_id, release),
            )
            row = await cursor.fetchone()
        return 0 if row is None else row[0]


async def newer_release(
    connection: AsyncConnection, generation_id: int, artifacts: Artifacts
) -> str | None:
    cursor = await connection.execute(
        "SELECT h.release FROM releases own JOIN releases p ON p.name = own.name"
        " JOIN highlights h ON h.release = p.id"
        " WHERE own.id = %s AND h.generation = %s AND p.version_order > own.version_order"
        " LIMIT 1",
        (artifacts.release, generation_id),
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]


async def older_releases(
    connection: AsyncConnection, generation_id: int, artifacts: Artifacts
) -> list[str]:
    if artifacts.package is None:
        return []
    cursor = await connection.execute(
        "SELECT DISTINCT h.release FROM releases p JOIN highlights h ON h.release = p.id"
        " WHERE p.name = %s AND h.generation = %s AND h.release <> %s",
        (artifacts.package.name, generation_id, artifacts.release),
    )
    return [release for (release,) in await cursor.fetchall()]


async def delete_releases(
    connection: AsyncConnection, generation_id: int, releases: list[str]
) -> Counter[str]:
    cursor = await connection.execute(
        "SELECT key, release_users FROM definitions"
        " WHERE generation = %(generation)s AND release = ANY(%(releases)s)"
        " UNION ALL SELECT e.target_key, count(*) FROM external_uses e"
        " JOIN definitions d ON d.point = e.user_point"
        " WHERE d.generation = %(generation)s AND d.release = ANY(%(releases)s)"
        " GROUP BY e.target_key",
        {"generation": generation_id, "releases": releases},
    )
    changes: Counter[str] = Counter()
    for key, users in await cursor.fetchall():
        changes[key] -= users
    await connection.execute(
        "DELETE FROM definitions WHERE generation = %s AND release = ANY(%s)",
        (generation_id, releases),
    )
    await connection.execute(
        "DELETE FROM highlights WHERE generation = %s AND release = ANY(%s)",
        (generation_id, releases),
    )
    return changes


def added_users(artifacts: Artifacts) -> Counter[str]:
    changes: Counter[str] = Counter()
    for indexed in artifacts.definitions:
        changes[indexed.key] += indexed.release_users
        for key in indexed.external_targets:
            changes[key] += 1
    return changes


async def count_users(
    connection: AsyncConnection, generation_id: int, artifacts: Artifacts, changes: Counter[str]
) -> None:
    keys = sorted(
        {key for key, change in changes.items() if change}
        | {indexed.key for indexed in artifacts.definitions}
    )
    await connection.execute(
        "INSERT INTO user_counts (generation, target_key, users)"
        " SELECT %s, target_key, users FROM unnest(%s::text[], %s::integer[])"
        " AS changed (target_key, users) ORDER BY target_key"
        " ON CONFLICT (generation, target_key)"
        " DO UPDATE SET users = user_counts.users + EXCLUDED.users",
        (generation_id, keys, [changes[key] for key in keys]),
    )


async def insert(
    connection: AsyncConnection, generation_id: int, artifacts: Artifacts
) -> list[int]:
    count = len(artifacts.definitions)
    cursor = await connection.execute(
        "SELECT nextval(pg_get_serial_sequence('definitions', 'point'))"
        " FROM generate_series(1, %s)",
        (count,),
    )
    points = [point for (point,) in await cursor.fetchall()]
    by_id = {
        indexed.definition.id: point
        for indexed, point in zip(artifacts.definitions, points, strict=True)
    }
    children: dict[str, list[int]] = {}
    for indexed in artifacts.definitions:
        if indexed.parent is not None:
            children.setdefault(indexed.parent, []).append(by_id[indexed.definition.id])
    rows = (
        (
            point,
            generation_id,
            artifacts.release,
            indexed.definition.id,
            indexed.key,
            indexed.definition.kind,
            indexed.definition.name,
            None if artifacts.package is None else artifacts.package.name,
            None if artifacts.package is None else artifacts.package.version,
            indexed.definition.origin.module,
            indexed.definition.text,
            indexed.definition.head,
            indexed.definition.start,
            indexed.definition.end,
            digest(indexed.document),
            digest(indexed.name_document),
            None if indexed.signature is None else Jsonb(indexed.signature.parameters_json()),
            None if indexed.signature is None else Jsonb(indexed.signature.result_json()),
            indexed.documented,
            indexed.helper,
            indexed.release_users,
            None if indexed.parent is None else by_id[indexed.parent],
            sorted(children.get(indexed.definition.id, [])),
        )
        for indexed, point in zip(artifacts.definitions, points, strict=True)
    )
    async with connection.cursor() as many:
        async with many.copy(
            "COPY definitions (point, generation, release, id, key, kind, name, package,"
            " version, module, text, head, first_line, end_line, document_digest, name_digest,"
            " parameters, result, documented, helper, release_users, parent, children) FROM STDIN"
        ) as copied:
            for row in rows:
                await copied.write_row(row)
        async with many.copy("COPY uses (user_point, target_point) FROM STDIN") as copied:
            for user, target in artifacts.uses:
                await copied.write_row((by_id[user], by_id[target]))
        async with many.copy(
            "COPY external_uses (generation, user_point, target_key) FROM STDIN"
        ) as copied:
            for indexed in artifacts.definitions:
                for key in sorted(indexed.external_targets):
                    await copied.write_row((generation_id, by_id[indexed.definition.id], key))
        async with many.copy(
            "COPY highlights (generation, release, module, lines) FROM STDIN"
        ) as copied:
            for module, lines in sorted(artifacts.highlights.items()):
                await copied.write_row(
                    (generation_id, artifacts.release, module, Jsonb(lines, dumps=str))
                )
    return points


@dataclass(frozen=True)
class Projection:
    release: str
    points: list[int]
    digests: list[bytes]
    name_digests: list[bytes]
    modules: list[str]


async def projections(pool: Pool, generation_id: int) -> list[Projection]:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            "SELECT release, array_agg(point ORDER BY point),"
            " array_agg(document_digest ORDER BY point), array_agg(name_digest ORDER BY point),"
            " array_agg(module ORDER BY point)"
            " FROM definitions WHERE generation = %s GROUP BY release ORDER BY release",
            (generation_id,),
        )
        rows = await cursor.fetchall()
    return [
        Projection(release, list(points), list(digests), list(name_digests), list(modules))
        for release, points, digests, name_digests, modules in rows
    ]


async def used_keys(pool: Pool, generation_id: int, release: str) -> dict[int, list[str]]:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            "SELECT used.user_point, array_agg(used.key ORDER BY used.key) FROM ("
            " SELECT uses.user_point, t.key FROM definitions d"
            " JOIN uses ON uses.user_point = d.point"
            " JOIN definitions t ON t.point = uses.target_point"
            " WHERE d.generation = %(generation)s AND d.release = %(release)s"
            " UNION SELECT e.user_point, e.target_key FROM definitions d"
            " JOIN external_uses e ON e.user_point = d.point"
            " WHERE d.generation = %(generation)s AND d.release = %(release)s"
            ") used (user_point, key) GROUP BY used.user_point",
            {"generation": generation_id, "release": release},
        )
        return {point: list(keys) for point, keys in await cursor.fetchall()}
