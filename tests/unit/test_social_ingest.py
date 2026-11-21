"""Unit tests for social content ingestion pipeline.

pytest.mark.unit — mocks all DB and ARQ calls, no external dependencies.
Tests real business logic: normalisation, hashing, dedup, source lookup, media dispatch.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from anveshak.source_rubric import creation_score

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_raw_item(
    raw_text="UAV spotted near border checkpoint",
    url="https://reddit.com/r/test/1",
    platform="reddit",
    source_handle="r/test",
    media_urls=None,
    language=None,
    stable_id=None,
):
    from anveshak.social.adapters.base import RawItem

    return RawItem(
        raw_text=raw_text,
        url=url,
        platform=platform,
        captured_at=datetime.now(UTC),
        source_handle=source_handle,
        media_urls=media_urls or [],
        language=language,
        stable_id=stable_id,
    )


def _make_source_row(source_id="src-1", credibility_score=75.0):
    return {"id": source_id, "credibility_score": credibility_score}


def _mock_pool():
    """Create a mock asyncpg pool with acquire() async context manager."""
    pool = MagicMock()
    conn = AsyncMock()
    acm = MagicMock()
    acm.__aenter__ = AsyncMock(return_value=conn)
    acm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire.return_value = acm
    # Source resolution and the content insert run in one transaction.
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    return pool, conn


# ---------------------------------------------------------------------------
# _normalise tests
# ---------------------------------------------------------------------------


class TestNormalise:
    def test_lowercases_and_collapses_whitespace(self):
        from anveshak.social.ingest import _normalise

        result = _normalise("  Hello   World  ")
        assert result == "hello world"

    def test_strips_leading_trailing(self):
        from anveshak.social.ingest import _normalise

        result = _normalise("\n\t  Test  \n")
        assert result == "test"

    def test_empty_string(self):
        from anveshak.social.ingest import _normalise

        result = _normalise("   ")
        assert result == ""


# ---------------------------------------------------------------------------
# Dedup key tests — ingest defers to RawItem.content_hash()
# ---------------------------------------------------------------------------


class TestContentHash:
    def test_deterministic(self):
        h1 = _make_raw_item(raw_text="UAV spotted near border").content_hash()
        h2 = _make_raw_item(raw_text="UAV spotted near border").content_hash()
        assert h1 == h2

    def test_different_for_different_text(self):
        h1 = _make_raw_item(raw_text="UAV spotted near border").content_hash()
        h2 = _make_raw_item(raw_text="Tank convoy moving south").content_hash()
        assert h1 != h2

    def test_normalises_before_hashing(self):
        """Same text with different whitespace/case -> same hash."""
        h1 = _make_raw_item(raw_text="UAV Spotted  Near Border").content_hash()
        h2 = _make_raw_item(raw_text="uav spotted near border").content_hash()
        assert h1 == h2

    def test_matches_scraper_normalisation(self):
        """Must stay byte-identical to _normalise, which produces clean_text."""
        import hashlib

        from anveshak.social.ingest import _normalise

        raw = _make_raw_item(raw_text="UAV Spotted  Near Border")
        expected = hashlib.sha256(_normalise(raw.raw_text).encode("utf-8")).hexdigest()
        assert raw.content_hash() == expected


class TestStableIdDedup:
    """A RawItem carrying stable_id must be deduped on that, not on its text."""

    @pytest.mark.asyncio
    async def test_insert_uses_raw_item_content_hash(self):
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item(
            raw_text="Video title\n\n[TRANSCRIPT]\nfirst asr pass",
            platform="youtube",
            source_handle="@ch",
            stable_id="video:abc123",
        )
        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-1"}])
        arq_pool = AsyncMock()

        assert await ingest_raw_item(raw, "topic-1", pool, arq_pool, "youtube-v1") is True

        insert_args = conn.fetchrow.await_args_list[1].args
        assert raw.content_hash() in insert_args

    @pytest.mark.asyncio
    async def test_recaptioned_video_hashes_identically(self):
        """An ASR re-run rewrites the transcript; the dedup key must not move."""
        from anveshak.social.ingest import ingest_raw_item

        hashes = []
        for transcript in ("first asr pass", "second asr pass, more accurate"):
            raw = _make_raw_item(
                raw_text=f"Video title\n\n[TRANSCRIPT]\n{transcript}",
                platform="youtube",
                source_handle="@ch",
                stable_id="video:abc123",
            )
            pool, conn = _mock_pool()
            conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-1"}])
            await ingest_raw_item(raw, "topic-1", pool, AsyncMock(), "youtube-v1")
            hashes.append(conn.fetchrow.await_args_list[1].args)

        # The hash is whichever positional arg the two inserts share; assert the
        # key itself rather than an index, so a column reorder does not silently pass.
        assert hashes[0].index(raw.content_hash()) == hashes[1].index(raw.content_hash())


# ---------------------------------------------------------------------------
# ingest_raw_item tests
# ---------------------------------------------------------------------------


class TestIngestRawItem:
    @pytest.mark.asyncio
    async def test_empty_text_returns_false(self):
        """raw_text of only whitespace -> False."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item(raw_text="   \n\t   ")
        pool, conn = _mock_pool()
        arq_pool = AsyncMock()

        result = await ingest_raw_item(raw, "topic-1", pool, arq_pool, "reddit-v1")
        assert result is False

    @pytest.mark.asyncio
    async def test_unknown_source_returns_false(self):
        """Source lookup returns None -> False."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(return_value=None)  # source not found
        arq_pool = AsyncMock()

        result = await ingest_raw_item(raw, "topic-1", pool, arq_pool, "reddit-v1")
        assert result is False

    @pytest.mark.asyncio
    async def test_dedup_returns_false(self):
        """ON CONFLICT -> fetchrow returns None for insert -> False."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        pool, conn = _mock_pool()
        # First fetchrow: source lookup succeeds
        # Second fetchrow: INSERT returns None (dedup hit)
        conn.fetchrow = AsyncMock(
            side_effect=[
                _make_source_row(),
                None,  # ON CONFLICT DO NOTHING -> no row returned
            ]
        )
        arq_pool = AsyncMock()

        result = await ingest_raw_item(raw, "topic-1", pool, arq_pool, "reddit-v1")
        assert result is False
        # analyse_content should NOT be enqueued on dedup
        arq_pool.enqueue_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_new_item_returns_true(self):
        """New item inserted -> True, analyse_content enqueued."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        pool, conn = _mock_pool()
        content_item_id = "ci-new-1"
        # First fetchrow: source lookup
        # Second fetchrow: INSERT returns the new row
        conn.fetchrow = AsyncMock(
            side_effect=[
                _make_source_row(),
                {"id": content_item_id},  # INSERT succeeded
            ]
        )
        arq_pool = AsyncMock()

        result = await ingest_raw_item(raw, "topic-1", pool, arq_pool, "reddit-v1")
        assert result is True
        arq_pool.enqueue_job.assert_awaited_once_with(
            "analyse_content",
            content_item_id,
            _job_id=f"analyse_content:{content_item_id}",
            _queue_name="arq:analyst",
        )

    @pytest.mark.asyncio
    async def test_insert_sql_passes_org_id(self):
        """SQL_INSERT_CONTENT has 20 params: org_id is $16, published_at $17, verdict $18-$20."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        pool, conn = _mock_pool()
        content_item_id = "ci-org-1"
        conn.fetchrow = AsyncMock(
            side_effect=[
                _make_source_row(),
                {"id": content_item_id},
            ]
        )
        arq_pool = AsyncMock()

        result = await ingest_raw_item(
            raw,
            "topic-1",
            pool,
            arq_pool,
            "reddit-v1",
            org_id="org_cyber",
        )
        assert result is True
        # Verify INSERT call received 20 args (SQL has $1-$20)
        insert_call = conn.fetchrow.call_args_list[1]
        insert_args = insert_call.args
        # First arg is SQL string, rest are positional params
        assert len(insert_args) == 21  # SQL + 20 params
        assert insert_args[16] == "org_cyber"  # $16 = org_id

    @pytest.mark.asyncio
    async def test_insert_sql_passes_none_org_id_by_default(self):
        """When org_id is not provided, $16 is None."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        pool, conn = _mock_pool()
        content_item_id = "ci-org-2"
        conn.fetchrow = AsyncMock(
            side_effect=[
                _make_source_row(),
                {"id": content_item_id},
            ]
        )
        arq_pool = AsyncMock()

        result = await ingest_raw_item(raw, "topic-1", pool, arq_pool, "reddit-v1")
        assert result is True
        insert_call = conn.fetchrow.call_args_list[1]
        insert_args = insert_call.args
        assert len(insert_args) == 21  # SQL + 20 params
        assert insert_args[16] is None  # $16 = org_id defaults to None
        # $17 = published_at. The fixture RawItem sets none, so it stays NULL
        # rather than inheriting the collection time.
        assert insert_args[17] is None

    @pytest.mark.asyncio
    async def test_enqueues_vision_for_media(self):
        """raw.media_urls not empty -> _download_media_attachments called."""
        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item(media_urls=["https://example.com/image.jpg"])
        pool, conn = _mock_pool()
        content_item_id = "ci-media-1"
        conn.fetchrow = AsyncMock(
            side_effect=[
                _make_source_row(),
                {"id": content_item_id},
            ]
        )
        arq_pool = AsyncMock()

        with patch(
            "anveshak.social.ingest._download_media_attachments", new_callable=AsyncMock
        ) as mock_dl:
            result = await ingest_raw_item(raw, "topic-1", pool, arq_pool, "reddit-v1")

        assert result is True
        mock_dl.assert_awaited_once()
        call_kwargs = mock_dl.call_args[1]
        assert call_kwargs["media_urls"] == ["https://example.com/image.jpg"]
        assert call_kwargs["content_item_id"] == content_item_id


# ---------------------------------------------------------------------------
# Publication Time provenance — issue #45
# ---------------------------------------------------------------------------


class TestPublicationTimeSignalLabel:
    """Where a date came from is answerable from the row it was written on."""

    @pytest.mark.asyncio
    async def test_the_signal_name_is_written_into_labels(self):

        from anveshak.social.ingest import PUBLICATION_TIME_SIGNAL_LABEL, ingest_raw_item

        raw = _make_raw_item()
        raw.published_at = datetime(2026, 5, 16, 9, 30, tzinfo=UTC)
        raw.published_at_signal = "jsonld_date_published"
        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-1"}])

        await ingest_raw_item(raw, "topic-1", pool, AsyncMock(), "corpus-import-v1")

        insert_args = conn.fetchrow.await_args_list[1].args
        labels = next(a for a in insert_args if isinstance(a, dict) and "domain" in a)
        assert labels[PUBLICATION_TIME_SIGNAL_LABEL] == "jsonld_date_published"

    @pytest.mark.asyncio
    async def test_no_signal_writes_no_key(self):
        """An absent signal is an absent key, never an empty string."""

        from anveshak.social.ingest import PUBLICATION_TIME_SIGNAL_LABEL, ingest_raw_item

        raw = _make_raw_item()
        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-1"}])

        await ingest_raw_item(raw, "topic-1", pool, AsyncMock(), "reddit-v1")

        insert_args = conn.fetchrow.await_args_list[1].args
        labels = next(a for a in insert_args if isinstance(a, dict) and "domain" in a)
        assert PUBLICATION_TIME_SIGNAL_LABEL not in labels

    def test_the_label_key_matches_the_scraper(self):
        """One key across collected and imported content, or an analyst reads two.

        The two services cannot share a module, so the constant is duplicated
        and this test is what keeps the duplicate honest.
        """
        from anveshak.scraper.publication_time import (
            PUBLICATION_TIME_SIGNAL_LABEL as SCRAPER_LABEL,
        )
        from anveshak.social.ingest import PUBLICATION_TIME_SIGNAL_LABEL as SOCIAL_LABEL

        assert SOCIAL_LABEL == SCRAPER_LABEL


class TestExtraLabels:
    """An item may add provenance to its labels, but not reclassify itself."""

    @pytest.mark.asyncio
    async def test_extra_labels_are_merged(self):

        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        raw.extra_labels = {"discovery": "archive_sitemap", "body_source": "archive"}
        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-1"}])

        await ingest_raw_item(raw, "topic-1", pool, AsyncMock(), "corpus-import-v1")

        insert_args = conn.fetchrow.await_args_list[1].args
        labels = next(a for a in insert_args if isinstance(a, dict) and "domain" in a)
        assert labels["discovery"] == "archive_sitemap"
        assert labels["body_source"] == "archive"

    @pytest.mark.asyncio
    async def test_reserved_keys_are_ignored(self):
        """Classification is the pipeline's to assert, never the item's."""

        from anveshak.social.ingest import ingest_raw_item

        raw = _make_raw_item()
        raw.extra_labels = {"classification": "OPEN_PUBLIC", "owner_org": "somebody-else"}
        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-1"}])

        await ingest_raw_item(raw, "topic-1", pool, AsyncMock(), "corpus-import-v1")

        insert_args = conn.fetchrow.await_args_list[1].args
        labels = next(a for a in insert_args if isinstance(a, dict) and "domain" in a)
        assert labels["classification"] == "OPEN"
        assert labels["owner_org"] == "anveshak"


class TestQualityVerdictAtInsert:
    """Social items are classified before insert, not defaulted to good (ADR 0011)."""

    async def _insert_args(self, raw):
        from unittest.mock import patch

        from anveshak.social.ingest import ingest_raw_item

        pool, conn = _mock_pool()
        conn.fetchrow = AsyncMock(side_effect=[_make_source_row(), {"id": "ci-q"}])
        with patch("anveshak.social.ingest._download_media_attachments", new=AsyncMock()):
            await ingest_raw_item(raw, "topic-1", pool, AsyncMock(), "reddit-v1")
        return conn.fetchrow.call_args_list[1].args

    @pytest.mark.asyncio
    async def test_short_text_post_is_low_quality(self):
        from anveshak.quality import current_ruleset

        args = await self._insert_args(_make_raw_item(raw_text="UAV spotted near border"))
        assert args[18:21] == ("low_quality", "too_short", current_ruleset())

    @pytest.mark.asyncio
    async def test_post_with_media_is_exempt(self):
        raw = _make_raw_item(raw_text="lol look", media_urls=["https://example.com/image.jpg"])
        args = await self._insert_args(raw)
        assert args[18:20] == ("good", "exempt_media")

    @pytest.mark.asyncio
    async def test_real_post_passes_as_a_social_post(self):
        text = (
            "Police refused permission for the march on Friday and the organisers "
            "said they would gather at the station regardless of the order."
        )
        args = await self._insert_args(_make_raw_item(raw_text=text))
        assert args[18:20] == ("good", "passed")


# ---------------------------------------------------------------------------
# Source registration by search adapters - ADR 0014
# ---------------------------------------------------------------------------


X_HANDLE = "https://x.com/i/user/42"
NAME = "@border_watch (Border Watch)"


def _x_item(source_name: str | None = NAME, author_handle: str | None = "border_watch"):
    from anveshak.social.adapters.base import RawItem

    return RawItem(
        raw_text="IAF jets",
        url="https://x.com/i/web/status/1",
        platform="twitter",
        captured_at=datetime.now(UTC),
        source_handle=X_HANDLE,
        source_name=source_name,
        author_id="42",
        author_handle=author_handle,
    )


def _discovered_id(handle: str = X_HANDLE) -> str:
    from anveshak.social.ingest import discovered_source_id

    return discovered_source_id("twitter", handle)


class _FakeSources:
    """A conn whose fetchrow and execute answer by SQL constant.

    Records every statement so a test can assert what was written without
    depending on the call position of each fetchrow. Which rows the lookup
    may return is the SQL's job, and the integration tests check that.
    """

    def __init__(self, conn, *, usable=None, by_id=None, insert_status="INSERT 0 1"):
        from anveshak.social import ingest

        self.ingest = ingest
        self.usable = usable
        self.by_id = by_id
        self.insert_status = insert_status
        self.calls: list[tuple[str, tuple]] = []
        conn.fetchrow = AsyncMock(side_effect=self._fetchrow)
        conn.execute = AsyncMock(side_effect=self._execute)

    async def _fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if sql == self.ingest.SQL_GET_SOURCE_BY_HANDLE:
            return self.usable
        if sql == self.ingest.SQL_GET_USABLE_SOURCE_BY_HANDLE:
            return self.usable
        if sql == self.ingest.SQL_GET_SOURCE_BY_ID:
            return self.by_id
        if sql == self.ingest.SQL_INSERT_CONTENT:
            return {"id": "ci-x-1"}
        raise AssertionError(f"unexpected fetchrow: {sql}")

    async def _execute(self, sql, *args):
        self.calls.append((sql, args))
        if sql == self.ingest.SQL_INSERT_DISCOVERED_SOURCE:
            return self.insert_status
        return "OK"

    def sql(self, statement: str) -> list[tuple]:
        return [args for sql, args in self.calls if sql == statement]


def _source(source_id="src-x", name=NAME, labels=None, is_active=True):
    return {
        "id": source_id,
        "name": name,
        "credibility_score": 50.0,
        "is_active": is_active,
        "labels": (
            labels
            if labels is not None
            else {"discovered_by": "x-polling-v1", "discovered_name": name}
        ),
    }


async def _ingest(raw, pool, *, registers_sources: bool, org_id: str | None = "org-a"):
    from anveshak.social.ingest import ingest_raw_item

    return await ingest_raw_item(
        raw,
        "topic-1",
        pool,
        AsyncMock(),
        "x-polling-v1",
        org_id=org_id,
        registers_sources=registers_sources,
    )


def _dropped(platform: str, reason: str) -> float:
    from anveshak.social.metrics import social_ingest_source_dropped_total

    return social_ingest_source_dropped_total.labels(platform=platform, reason=reason)._value.get()


class TestStrictAdaptersNeverRegister:
    async def test_registered_handle_uses_the_existing_row(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source(labels={"classification": "OPEN"}))
        assert await _ingest(_make_raw_item(), pool, registers_sources=False) is True
        assert fake.sql(ingest.SQL_GET_USABLE_SOURCE_BY_HANDLE) == []
        assert fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE) == []
        assert fake.sql(ingest.SQL_LINK_ORG_SOURCE) == []
        assert fake.sql(ingest.SQL_INSERT_CONTENT)[0][2] == "src-x"

    async def test_unknown_handle_is_dropped_and_counted(self):
        from anveshak.social import ingest

        before = _dropped("reddit", "unknown_source")
        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=None)
        assert await _ingest(_make_raw_item(), pool, registers_sources=False) is False
        assert _dropped("reddit", "unknown_source") == before + 1
        assert fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE) == []
        assert fake.sql(ingest.SQL_INSERT_CONTENT) == []

    async def test_default_is_strict(self):
        """A caller that does not say otherwise never creates a source."""
        from anveshak.social import ingest
        from anveshak.social.ingest import ingest_raw_item

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=None)
        assert await ingest_raw_item(_x_item(), "t", pool, AsyncMock(), "x", org_id="o") is False
        assert fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE) == []


class TestSearchAdapterRegistersTheAuthor:
    async def test_lookup_is_scoped_to_the_topic_org(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source())
        await _ingest(_x_item(), pool, registers_sources=True, org_id="org-b")
        assert fake.sql(ingest.SQL_GET_USABLE_SOURCE_BY_HANDLE) == [(X_HANDLE, "twitter", "org-b")]

    async def test_unknown_author_is_registered_linked_and_ingested(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=None, by_id=_source(source_id=_discovered_id()))
        with structlog.testing.capture_logs() as logs:
            assert await _ingest(_x_item(), pool, registers_sources=True) is True

        [insert] = fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE)
        source_id, name, handle, platform, credibility, labels, org_id = insert
        assert source_id == _discovered_id()
        assert name == NAME
        assert handle == X_HANDLE
        assert platform == "twitter"
        assert credibility == creation_score(X_HANDLE)[0]
        assert labels == {
            "classification": "OPEN",
            "domain": "social",
            "owner_org": "anveshak",
            "discovered_by": "x-polling-v1",
            "discovered_name": NAME,
        }
        assert org_id == "org-a"
        assert fake.sql(ingest.SQL_LINK_ORG_SOURCE) == [("org-a", _discovered_id())]
        assert fake.sql(ingest.SQL_INSERT_CONTENT)[0][2] == _discovered_id()
        registered = [e for e in logs if e["event"] == "social.ingest.source_registered"]
        assert registered and registered[0]["log_level"] == "info"
        assert registered[0]["handle"] == X_HANDLE
        assert registered[0]["credibility_basis"] == creation_score(X_HANDLE)[1]

    async def test_neutral_creation_writes_no_audit_row(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=None, by_id=_source(source_id=_discovered_id()))
        await _ingest(_x_item(), pool, registers_sources=True)
        assert fake.sql(ingest.SQL_INSERT_CREDIBILITY_AUDIT) == []

    async def test_rubric_baseline_is_audit_logged_as_the_api_does(self):
        """ADR 0004: a source the rubric places away from neutral says why."""
        from anveshak.social import ingest

        rubric = MagicMock(version=3)
        rubric.reason_for = MagicMock(return_value="rubric v3: names editor")
        declaration = MagicMock()
        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=None, by_id=_source(source_id=_discovered_id()))
        with (
            patch.object(ingest, "creation_score", return_value=(68.0, "rubric", declaration)),
            patch.object(ingest, "load_rubric", return_value=rubric),
        ):
            await _ingest(_x_item(), pool, registers_sources=True)

        [audit] = fake.sql(ingest.SQL_INSERT_CREDIBILITY_AUDIT)
        _, source_id, old, new, reason, changed_by, _, labels, org_id = audit
        assert source_id == _discovered_id()
        assert (old, new) == (50.0, 68.0)
        assert reason == "rubric v3: names editor"
        assert changed_by.endswith("3")
        assert labels["classification"] == "OPEN"
        assert org_id == "org-a"

    async def test_lost_race_writes_no_audit_row_and_logs_no_registration(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(
            conn,
            usable=None,
            by_id=_source(source_id=_discovered_id()),
            insert_status="INSERT 0 0",
        )
        with (
            patch.object(ingest, "creation_score", return_value=(68.0, "rubric", MagicMock())),
            structlog.testing.capture_logs() as logs,
        ):
            assert await _ingest(_x_item(), pool, registers_sources=True) is True
        assert fake.sql(ingest.SQL_INSERT_CREDIBILITY_AUDIT) == []
        assert not [e for e in logs if e["event"] == "social.ingest.source_registered"]

    async def test_source_and_item_are_written_in_one_transaction(self):
        pool, conn = _mock_pool()
        _FakeSources(conn, usable=None, by_id=_source(source_id=_discovered_id()))
        await _ingest(_x_item(), pool, registers_sources=True)
        conn.transaction.assert_called_once()

    def test_id_is_the_same_for_every_worker(self):
        """Two workers discovering one account write one row (ON CONFLICT (id))."""
        from anveshak.social.ingest import SQL_INSERT_DISCOVERED_SOURCE, discovered_source_id

        assert "ON CONFLICT (id) DO NOTHING" in " ".join(SQL_INSERT_DISCOVERED_SOURCE.split())
        # The formula is pinned once here: changing it would orphan every row.
        import uuid

        assert discovered_source_id("twitter", X_HANDLE) == str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"anveshak:source:twitter:{X_HANDLE}")
        )
        assert discovered_source_id("bluesky", X_HANDLE) != _discovered_id()

    async def test_known_source_only_adds_a_link(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source())
        assert await _ingest(_x_item(), pool, registers_sources=True, org_id="org-b") is True
        assert fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE) == []
        assert fake.sql(ingest.SQL_LINK_ORG_SOURCE) == [("org-b", "src-x")]
        assert fake.sql(ingest.SQL_REFRESH_DISCOVERED_SOURCE_NAME) == []

    async def test_renamed_author_updates_the_name(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source(name="@old_name"))
        await _ingest(_x_item(source_name="@new_name"), pool, registers_sources=True)
        assert fake.sql(ingest.SQL_REFRESH_DISCOVERED_SOURCE_NAME) == [("src-x", "@new_name")]

    async def test_analyst_registered_name_is_never_changed(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(
            conn, usable=_source(name="Border Watch (verified)", labels={"classification": "OPEN"})
        )
        assert await _ingest(_x_item(), pool, registers_sources=True) is True
        assert fake.sql(ingest.SQL_REFRESH_DISCOVERED_SOURCE_NAME) == []

    async def test_analyst_rename_of_a_discovered_row_is_kept(self):
        """The account owner must not be able to overwrite what an analyst wrote."""
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        labels = {"discovered_by": "x-polling-v1", "discovered_name": "@border_watch"}
        fake = _FakeSources(conn, usable=_source(name="Handler, op LEH", labels=labels))
        await _ingest(_x_item(source_name="@border_watch_in"), pool, registers_sources=True)
        assert fake.sql(ingest.SQL_REFRESH_DISCOVERED_SOURCE_NAME) == []

    def test_rename_sql_guards_analyst_names_itself(self):
        """The guard holds in SQL too, not only in the Python check before it."""
        from anveshak.social.ingest import SQL_REFRESH_DISCOVERED_SOURCE_NAME

        sql = " ".join(SQL_REFRESH_DISCOVERED_SOURCE_NAME.split())
        assert "labels ? 'discovered_by'" in sql
        assert "name = labels->>'discovered_name'" in sql
        assert "name <> $2" in sql

    async def test_fallback_name_never_replaces_a_real_one(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source())
        await _ingest(
            _x_item(source_name="X user 42", author_handle=None), pool, registers_sources=True
        )
        assert fake.sql(ingest.SQL_REFRESH_DISCOVERED_SOURCE_NAME) == []

    async def test_item_without_a_source_name_does_not_rename(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source(name="@old_name"))
        await _ingest(_x_item(source_name=None), pool, registers_sources=True)
        assert fake.sql(ingest.SQL_REFRESH_DISCOVERED_SOURCE_NAME) == []

    async def test_topic_without_an_org_is_dropped_even_for_a_known_account(self):
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source())
        assert await _ingest(_x_item(), pool, registers_sources=True, org_id=None) is False
        assert fake.sql(ingest.SQL_INSERT_CONTENT) == []
        assert fake.sql(ingest.SQL_LINK_ORG_SOURCE) == []

    async def test_topic_without_an_org_is_dropped_and_counted(self):
        from anveshak.social import ingest

        before = _dropped("twitter", "topic_has_no_org")
        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=None)
        with structlog.testing.capture_logs() as logs:
            assert await _ingest(_x_item(), pool, registers_sources=True, org_id=None) is False
        assert fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE) == []
        assert fake.sql(ingest.SQL_INSERT_CONTENT) == []
        assert _dropped("twitter", "topic_has_no_org") == before + 1
        [entry] = [e for e in logs if e["event"] == "social.ingest.source_not_registered"]
        assert entry["reason"] == "topic_has_no_org"

    async def test_switched_off_source_stays_off(self):
        """An analyst switched the account off. Rediscovery must not ingest it."""
        from anveshak.social import ingest

        before = _dropped("twitter", "source_inactive")
        pool, conn = _mock_pool()
        fake = _FakeSources(conn, usable=_source(is_active=False))
        with structlog.testing.capture_logs() as logs:
            assert await _ingest(_x_item(), pool, registers_sources=True) is False
        assert fake.sql(ingest.SQL_INSERT_DISCOVERED_SOURCE) == []
        assert fake.sql(ingest.SQL_INSERT_CONTENT) == []
        assert fake.sql(ingest.SQL_LINK_ORG_SOURCE) == []
        assert _dropped("twitter", "source_inactive") == before + 1
        assert any(e["event"] == "social.ingest.source_inactive" for e in logs)

    async def test_switched_off_after_the_lookup_stays_off(self):
        """A row switched off between the lookup and the insert is caught on re-read."""
        from anveshak.social import ingest

        pool, conn = _mock_pool()
        fake = _FakeSources(
            conn,
            usable=None,
            by_id=_source(source_id=_discovered_id(), is_active=False),
            insert_status="INSERT 0 0",
        )
        assert await _ingest(_x_item(), pool, registers_sources=True) is False
        assert fake.sql(ingest.SQL_INSERT_CONTENT) == []
