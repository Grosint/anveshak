"""scripts/reclassify_quality.py against the real test database (ADR 0011).

It finds rows decided under any ruleset but the current one, classifies them
with the origin their writer would have used, and passes each through
apply_verdict. A dry run writes nothing.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from anveshak.quality import OVERRIDE_RULESET, current_ruleset

from tests.conftest import insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ARTICLE = (
    "The coastal guard intercepted a trawler carrying contraband near the harbour "
    "mouth on Tuesday, and officials said three crew members were detained."
)
MENU = "Home News Sports Business World " * 20


def _script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "reclassify_quality.py"
    spec = importlib.util.spec_from_file_location("reclassify_quality", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["reclassify_quality"] = module
    spec.loader.exec_module(module)
    return module


async def _rows(db_pool, make_topic, make_source) -> dict[str, str]:
    topic_id = await make_topic(name=f"Test Topic reclassify {uuid.uuid4().hex[:6]}")
    web = await make_source(platform="web")
    telegram = await make_source(platform="telegram")
    tipline = await make_source(platform="tipline")
    ref = uuid.uuid4().hex
    ids = {
        "article": await insert_content_item(db_pool, topic_id, web, f"{ARTICLE} {ref}a"),
        "menu": await insert_content_item(db_pool, topic_id, web, f"{MENU} {ref}"),
        "short_post": await insert_content_item(db_pool, topic_id, telegram, f"ok then {ref}"),
        "short_tip": await insert_content_item(db_pool, topic_id, tipline, f"call me {ref}"),
        "duplicate": await insert_content_item(
            db_pool,
            topic_id,
            web,
            f"{ARTICLE} {ref}d",
            content_quality="low_quality",
            quality_gate="duplicate",
        ),
    }
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE content_items SET quality_gate = 'legacy', quality_ruleset = '0:legacy' "
            "WHERE id = ANY($1::text[])",
            [v for k, v in ids.items() if k != "duplicate"],
        )
        await conn.execute(
            "UPDATE content_items SET quality_ruleset = $2 WHERE id = $1",
            ids["duplicate"],
            OVERRIDE_RULESET,
        )
    return ids


async def _state(db_pool, ids: dict[str, str]) -> dict[str, tuple[str, str, str]]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, content_quality, quality_gate, quality_ruleset FROM content_items "
            "WHERE id = ANY($1::text[])",
            list(ids.values()),
        )
    by_id = {r["id"]: (r["content_quality"], r["quality_gate"], r["quality_ruleset"]) for r in rows}
    return {name: by_id[item] for name, item in ids.items()}


async def test_reclassify_brings_every_row_to_the_current_ruleset(
    db_pool, make_topic, make_source
):
    ids = await _rows(db_pool, make_topic, make_source)
    arq = AsyncMock()
    summary = await _script().reclassify(db_pool, arq, dry_run=False, batch_size=2)

    state = await _state(db_pool, ids)
    ruleset = current_ruleset()
    assert state["article"] == ("good", "passed", ruleset)
    assert state["menu"] == ("low_quality", "unique_ratio", ruleset)
    # The ratio rule is for scraped pages; a short post fails on length alone.
    assert state["short_post"] == ("low_quality", "too_short", ruleset)
    assert state["short_tip"] == ("good", "exempt_tipline", ruleset)
    # An override is a decision the rules cannot remake, so it is kept.
    assert state["duplicate"] == ("low_quality", "duplicate", OVERRIDE_RULESET)
    assert summary.by_gate["unique_ratio"] >= 1
    assert summary.changed >= 2


async def test_dry_run_writes_nothing(db_pool, make_topic, make_source):
    ids = await _rows(db_pool, make_topic, make_source)
    before = await _state(db_pool, ids)
    arq = AsyncMock()

    summary = await _script().reclassify(db_pool, arq, dry_run=True, batch_size=100)

    assert await _state(db_pool, ids) == before
    arq.enqueue_job.assert_not_called()
    assert summary.changed >= 2
    assert summary.by_change["downgraded"] >= 2


async def test_a_second_run_finds_nothing(db_pool, make_topic, make_source):
    ids = await _rows(db_pool, make_topic, make_source)
    script = _script()
    await script.reclassify(db_pool, AsyncMock(), dry_run=False, batch_size=50)
    async with db_pool.acquire() as conn:
        stale = await conn.fetchval(
            "SELECT COUNT(*) FROM content_items WHERE id = ANY($1::text[]) "
            "AND quality_ruleset NOT IN ($2, $3)",
            list(ids.values()),
            current_ruleset(),
            OVERRIDE_RULESET,
        )
    assert stale == 0


async def test_a_media_exemption_survives_a_failed_download(db_pool, make_topic, make_source):
    """The writer saw media on the post; a missing asset row does not undo that."""
    topic_id = await make_topic(name=f"Test Topic reclassify {uuid.uuid4().hex[:6]}")
    item = await insert_content_item(
        db_pool,
        topic_id,
        await make_source(platform="telegram"),
        f"lol {uuid.uuid4().hex}",
        quality_gate="exempt_media",
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE content_items SET quality_ruleset = '0:legacy' WHERE id = $1", item
        )

    await _script().reclassify(db_pool, AsyncMock(), dry_run=False, batch_size=100)

    state = await _state(db_pool, {"post": item})
    assert state["post"] == ("good", "exempt_media", current_ruleset())
