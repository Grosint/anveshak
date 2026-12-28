"""Integration test: real article pages from three outlets form one cluster and fire a signal.

pytest.mark.integration - requires running Docker Compose services:
  make up

Run with:
  uv run --package anveshak-tests pytest tests/integration/test_real_page_cluster.py -v -m integration

This is the test that would have caught the bug where signals never fired.
The scraper stored Crawl4AI raw_markdown, the whole page as text, so menus and
footers dominated the embedding window and every cluster held one outlet.

The path is the production one end to end, with nothing synthetic in between:
saved pages, extract_article, clean_extracted_text, the analyst's own
encode_text running inside the analyst container on the deployed model, then
run_clustering and check_signals against the test database.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest
from anveshak.analyst.clustering import run_clustering
from anveshak.analyst.signal_engine import check_signals
from anveshak.scraper.clean import clean_extracted_text
from anveshak.scraper.fetch import extract_article

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction"

# The analyst container holds the deployed embedding model, so the vectors are
# the ones production would compute.
ENCODER_CONTAINER = os.environ.get("ANVESHAK_ENCODER_CONTAINER", "anveshak-analyse-worker-1")

# Runs inside the analyst container: the analyst's own encoder, texts on stdin,
# one JSON line of vectors on stdout. Logs may share stdout, so the caller reads
# the last line.
_ENCODE_SCRIPT = (
    "import json, sys\n"
    "from anveshak.analyst.embeddings import encode_text, load_encoder\n"
    "texts = json.load(sys.stdin)\n"
    "load_encoder()\n"
    "sys.stdout.write('\\n' + json.dumps([encode_text(t) for t in texts]) + '\\n')\n"
)

# Same story, three outlets.
SAME_STORY = {
    "The Indian Express": ("ie_kaziranga.html", "https://indianexpress.com/kaziranga"),
    "NDTV": ("ndtv_kaziranga.html", "https://www.ndtv.com/kaziranga"),
    "The Hindu": ("hindu_kaziranga.html", "https://www.thehindu.com/kaziranga"),
}
# Two unrelated stories from the outlet already in SAME_STORY. Under the bug,
# the shared site chrome pulled pages like these into one cluster.
SAME_OUTLET_OTHER_STORIES = {
    "kishtwar": ("ie_kishtwar.html", "https://indianexpress.com/kishtwar"),
    "mahadev": ("ie_mahadev.html", "https://indianexpress.com/mahadev"),
}


def _clean_text(fixture: str, url: str) -> str:
    extracted = extract_article((FIXTURES / fixture).read_text(encoding="utf-8"), url)
    assert extracted.text, f"{fixture} produced no article"
    return clean_extracted_text(extracted.text) or extracted.text


def _encode_in_analyst_container(texts: list[str]) -> list[list[float]]:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available - cannot reach the analyst encoder")
    try:
        completed = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
            ["docker", "exec", "-i", ENCODER_CONTAINER, "python", "-c", _ENCODE_SCRIPT],
            input=json.dumps(texts),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("analyst encoder timed out after 300s")
    if completed.returncode != 0:
        if "No such container" in completed.stderr or "is not running" in completed.stderr:
            pytest.skip(f"{ENCODER_CONTAINER} not running - run `make up`")
        pytest.fail(f"analyst encoder failed: {completed.stderr[-2000:]}")
    lines = [line for line in completed.stdout.splitlines() if line.startswith("[[")]
    assert lines, f"no vectors in encoder output: {completed.stdout[-2000:]}"
    return json.loads(lines[-1])


async def _insert(
    pool: asyncpg.Pool,
    *,
    topic_id: str,
    source_id: str,
    org_id: str,
    text: str,
    url: str,
    embedding: list[float],
) -> str:
    item_id = str(uuid.uuid4())
    # Unique per run, so a leftover row from an aborted run cannot dedup this one.
    content_hash = hashlib.sha256(f"{text}\n{item_id}".encode()).hexdigest()
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, raw_text, clean_text, language,
                content_hash, url, captured_at, credibility_score_at_capture,
                embedding, created_at, updated_at, labels, org_id, content_quality, quality_gate, quality_ruleset
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::vector,$12,$13,$14,$15, 'good', 'passed', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            text,
            text,
            "en",
            content_hash,
            f"{url}/{item_id}",
            now,
            70.0,
            "[" + ",".join(f"{x:.8f}" for x in embedding) + "]",
            now,
            now,
            {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"},
            org_id,
        )
    return item_id


async def test_same_story_from_three_outlets_forms_one_cluster_and_fires(
    db_pool, make_topic, make_source, ensure_org
):
    topic_id = await make_topic(
        name="Real page cluster test",
        keywords=["Kaziranga", "Assam"],
        signal_threshold=3,
    )

    sources = {
        name: await make_source(
            name=f"{name} {uuid.uuid4().hex[:6]}",
            url_or_handle=url.rsplit("/", 1)[0],
            platform="web",
            credibility_score=70.0,
        )
        for name, (_, url) in SAME_STORY.items()
    }

    pages = [(sources[name], fixture, url) for name, (fixture, url) in SAME_STORY.items()]
    pages += [
        (sources["The Indian Express"], fixture, url)
        for fixture, url in SAME_OUTLET_OTHER_STORIES.values()
    ]
    texts = [_clean_text(fixture, url) for _, fixture, url in pages]
    vectors = _encode_in_analyst_container(texts)

    item_ids = [
        await _insert(
            db_pool,
            topic_id=topic_id,
            source_id=source_id,
            org_id=ensure_org,
            text=text,
            url=url,
            embedding=vector,
        )
        for (source_id, _, url), text, vector in zip(pages, texts, vectors)
    ]
    story_ids, (kishtwar_id, mahadev_id) = item_ids[:3], item_ids[3:]

    await run_clustering(topic_id, db_pool)

    async with db_pool.acquire() as conn:
        membership = {
            row["id"]: row["narrative_cluster_id"]
            for row in await conn.fetch(
                "SELECT id, narrative_cluster_id FROM content_items WHERE id = ANY($1::text[])",
                item_ids,
            )
        }
        story_clusters = {membership[i] for i in story_ids}
        assert len(story_clusters) == 1 and None not in story_clusters, (
            f"same story from three outlets split across clusters: {story_clusters}"
        )
        story_cluster = story_clusters.pop()

        isc = await conn.fetchval(
            "SELECT independent_source_count FROM narrative_clusters WHERE id = $1",
            story_cluster,
        )
        assert isc == 3

    # The control: shared site chrome must not pull one outlet's pages together.
    assert membership[kishtwar_id] != story_cluster
    assert membership[mahadev_id] != story_cluster
    assert membership[kishtwar_id] is None or membership[kishtwar_id] != membership[mahadev_id]

    async def _discard(_payload: dict) -> None:
        return None

    await check_signals(db_pool, _discard)

    async with db_pool.acquire() as conn:
        signals = await conn.fetch(
            "SELECT cluster_id FROM signals WHERE topic_id = $1",
            topic_id,
        )
    assert [row["cluster_id"] for row in signals] == [story_cluster]
