"""Unit tests: the Intelligence overview queries stay index-backed - issue #83.

A partial index serves a query only while every type the query asks for is
inside the index predicate. AIRCRAFT_ID was added to IDENTIFIER_TYPES with no
migration, the planner silently stopped using idx_entities_identifier_types,
and the Intelligence tab took 15s to load.

The migration that last built each index freezes the types it covers. These
tests fail when the API's types drift from them, which means a new migration
has to rebuild the index. tests/integration/test_intelligence_overview_queries.py
checks the same thing against the live planner.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.unit

_VERSIONS = Path(__file__).resolve().parents[2] / "services" / "api" / "migrations" / "versions"


def _latest_migration_building(index_name: str) -> ModuleType:
    # Matches a plain, IF NOT EXISTS or CONCURRENTLY build, and 014's build
    # under a temporary name that is then renamed.
    builds = re.compile(rf"CREATE INDEX\b[^\n(]*\b{index_name}(_new)?\b")
    paths = sorted(p for p in _VERSIONS.glob("[0-9]*.py") if builds.search(p.read_text()))
    assert paths, f"no migration builds {index_name}"
    spec = importlib.util.spec_from_file_location(paths[-1].stem, paths[-1])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestIndexPredicatesMatchQueries:
    def test_identifier_index_covers_every_identifier_type(self) -> None:
        from services.api.anveshak.api.db.identifiers import IDENTIFIER_TYPES

        migration = _latest_migration_building("idx_entities_identifier_types")

        assert set(migration.IDENTIFIER_INDEX_TYPES) == set(IDENTIFIER_TYPES), (
            f"{migration.__name__} indexes a different identifier type list than "
            "IDENTIFIER_TYPES. Write a migration that rebuilds "
            "idx_entities_identifier_types over the new list."
        )

    def test_location_index_covers_every_location_type(self) -> None:
        from services.api.anveshak.api.db.provenance import LOCATION_ENTITY_TYPES

        migration = _latest_migration_building("idx_entities_location_text")

        assert set(migration.LOCATION_INDEX_TYPES) == set(LOCATION_ENTITY_TYPES), (
            f"{migration.__name__} indexes a different location type list than "
            "LOCATION_ENTITY_TYPES. Write a migration that rebuilds "
            "idx_entities_location_text over the new list."
        )

    def test_location_query_filters_on_the_indexed_types(self) -> None:
        from services.api.anveshak.api.db.provenance import (
            LOCATION_ENTITY_TYPES,
            SQL_INTELLIGENCE_LOCATIONS,
        )

        in_list = ", ".join(f"'{t}'" for t in LOCATION_ENTITY_TYPES)
        assert f"ee.entity_type IN ({in_list})" in SQL_INTELLIGENCE_LOCATIONS
        assert "LOWER(ee.entity_text)" in SQL_INTELLIGENCE_LOCATIONS


class TestApiPoolSettings:
    @pytest.mark.asyncio
    async def test_api_connections_run_without_jit(self) -> None:
        """JIT compilation cost 5s of a 15s overview query and saves nothing on
        queries this short, so the API's connections turn it off."""
        from services.api.anveshak.api.db import pool

        # create_pool() stores the pool in a module global; restore it after.
        with (
            patch.object(pool, "_pool", None),
            patch.object(pool.asyncpg, "create_pool", new_callable=AsyncMock) as create,
        ):
            await pool.create_pool()

        assert create.await_args is not None
        assert create.await_args.kwargs["server_settings"] == {"jit": "off"}
