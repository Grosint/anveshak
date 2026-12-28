"""A long item is translated a chunk per job, and joins clustering once complete.

Covers the offsets translate_to_english reports, the decision of where the
next chunk starts, analyse_content starting the chain, translate_chunk
running it, and the scheduler's sweep for a stalled chain.

pytest.mark.unit: no DB, no Redis, no model. NLLB is an echo pipeline.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.analyst.translation import (
    TranslationResult,
    split_sentence_spans,
    translate_to_english,
)
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_MOD = "anveshak.analyst.jobs"


class _FakeTokenizer:
    """Tokenises on whitespace, so every sentence here fits one segment."""

    src_lang = ""

    def __call__(self, text: str, add_special_tokens: bool = False) -> dict:
        return {"input_ids": text.split()}


def _echo_pipeline() -> MagicMock:
    def translate(segments: list[str], **_: object) -> list[dict[str, str]]:
        return [{"translation_text": f"EN({s})"} for s in segments]

    pipe = MagicMock(side_effect=translate)
    pipe.tokenizer = _FakeTokenizer()
    return pipe


def _translate(text: str, max_chars: int) -> TranslationResult | None:
    with patch("anveshak.analyst.translation._get_pipeline", return_value=_echo_pipeline()):
        return translate_to_english(text, "hi", max_chars=max_chars)


# ---------------------------------------------------------------------------
# Offsets
# ---------------------------------------------------------------------------


class TestSentenceSpans:
    @pytest.mark.parametrize(
        "text",
        [
            "एक. दो।\nतीन.",
            "  एक.   दो।  \r\n\r\n तीन. ",
            "Dr. Singh met U.S. officials. Lt. Gen. A. K. Rao left.",
            "他说：“好。”然后走了。\n第二行。",
        ],
    )
    def test_each_sentence_is_the_source_slice_it_names(self, text: str):
        for sentences in split_sentence_spans(text):
            for sentence in sentences:
                assert text[sentence.start : sentence.end] == sentence.text
                assert sentence.text == sentence.text.strip()


class TestConsumedChars:
    def test_whole_text_within_budget_consumes_to_the_last_sentence(self):
        text = "पहला वाक्य यहाँ है. दूसरा वाक्य यहाँ है.  \n"
        result = _translate(text, max_chars=1000)
        assert result is not None
        assert result.consumed_chars == len(text.rstrip())

    def test_overrunning_sentence_is_left_whole_for_the_next_chunk(self):
        text = "पहला वाक्य यहाँ है. दूसरा वाक्य यहाँ है. तीसरा वाक्य यहाँ है."
        first = "पहला वाक्य यहाँ है."
        result = _translate(text, max_chars=len(first) + 3)
        assert result is not None
        assert result.text == f"EN({first})"
        assert result.consumed_chars == len(first)

    def test_first_sentence_over_budget_is_cut_at_a_word(self):
        text = "पहला वाक्य यहाँ है और यह बहुत लंबा है. दूसरा."
        result = _translate(text, max_chars=12)
        assert result is not None
        assert result.text == "EN(पहला वाक्य)"
        assert text[result.consumed_chars :].startswith(" यहाँ")

    def test_cjk_is_cut_at_the_character(self):
        text = "中国人民解放军在南海举行大规模军事演习。第二句话在这里。"
        result = _translate(text, max_chars=20)
        assert result is not None
        assert result.consumed_chars == 20
        assert result.text == f"EN({text[:20]})"

    def test_chunks_resumed_at_consumed_cover_every_sentence_once(self):
        sentences = [f"वाक्य संख्या {i} यहाँ है." for i in range(12)]
        text = " ".join(sentences)
        offset, translated = 0, []
        while offset < len(text):
            result = _translate(text[offset:], max_chars=60)
            assert result is not None and result.consumed_chars > 0
            translated.append(result.text)
            offset += result.consumed_chars
            if not text[offset:].strip():
                break
        joined = " ".join(translated)
        for sentence in sentences:
            assert joined.count(f"EN({sentence})") == 1


# ---------------------------------------------------------------------------
# Where the next chunk starts
# ---------------------------------------------------------------------------


class TestNextOffset:
    def test_consumed_text_leaves_nothing(self):
        from anveshak.analyst.translation_progress import next_offset

        assert next_offset("abc.", 4, content_item_id="ci") is None
        assert next_offset("abc.", 9, content_item_id="ci") is None

    def test_punctuation_only_remainder_leaves_nothing(self):
        from anveshak.analyst.translation_progress import next_offset

        assert next_offset("abc. ... !!", 4, content_item_id="ci") is None

    def test_text_left_returns_the_offset(self):
        from anveshak.analyst.translation_progress import next_offset

        assert next_offset("abc. def.", 4, content_item_id="ci") == 4

    def test_total_cap_stops_the_chain_and_says_so(self):
        from anveshak.analyst import translation_progress

        with patch.object(translation_progress, "settings") as mock_settings:
            mock_settings.translation_max_total_chars = 10
            with capture_logs() as logs:
                result = translation_progress.next_offset(
                    "x" * 10 + " more text", 10, content_item_id="ci"
                )
        assert result is None
        capped = [e for e in logs if e["event"] == "translation.total_cap_reached"]
        assert capped and capped[0]["untranslated_chars"] == 10

    def test_chunk_budget_never_crosses_the_total_cap(self):
        from anveshak.analyst import translation_progress

        with patch.object(translation_progress, "settings") as mock_settings:
            mock_settings.translation_max_chars = 1500
            mock_settings.translation_max_total_chars = 2000
            assert translation_progress.chunk_budget(0) == 1500
            assert translation_progress.chunk_budget(1500) == 500


# ---------------------------------------------------------------------------
# analyse_content starts the chain
# ---------------------------------------------------------------------------


@dataclass
class _Sentiment:
    compound: float = 0.0
    positive: float = 0.0
    negative: float = 0.0
    neutral: float = 1.0


def _pool(fetchrow=None, execute=None, fetch=None) -> tuple[MagicMock, AsyncMock]:
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=fetchrow)
    conn.execute = AsyncMock(return_value=execute or "UPDATE 1")
    conn.fetch = AsyncMock(return_value=fetch or [])
    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    acq = AsyncMock()
    acq.__aenter__ = AsyncMock(return_value=conn)
    acq.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acq)
    return pool, conn


def _content_row(clean_text: str) -> dict:
    return {
        "id": "ci-1",
        "clean_text": clean_text,
        "topic_id": "topic-1",
        "topic_name": "Topic",
        "topic_keywords": ["x"],
        "topic_relevance_threshold": None,
        "platform": "rss",
        "content_quality": "good",
        "quality_gate": "passed",
        "already_analysed": False,
        "item_labels": {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"},
    }


async def _run_analyse(clean_text: str, translation: TranslationResult):
    from anveshak.analyst.jobs import SQL_UPDATE_CONTENT_NLP, analyse_content

    pool, conn = _pool(fetchrow=_content_row(clean_text))
    redis = AsyncMock()
    with (
        patch(f"{_MOD}.detect_language", return_value="hi"),
        patch(f"{_MOD}.needs_translation", return_value=True),
        patch(f"{_MOD}.translate_to_english", return_value=translation) as mock_translate,
        patch(f"{_MOD}.is_model_loaded", return_value=True),
        patch(f"{_MOD}.parse_entities", return_value=[]),
        patch(f"{_MOD}.encode_text", return_value=[0.1] * 384),
        patch(f"{_MOD}.build_topic_query_embedding", return_value=[0.1] * 384),
        patch(f"{_MOD}.compute_topic_relevance", return_value=0.5),
        patch(f"{_MOD}.analyse_sentiment", return_value=_Sentiment()),
        patch(f"{_MOD}.extract_keywords", return_value=[]),
        patch(f"{_MOD}.check_keyword_alerts", new=AsyncMock()),
        patch(f"{_MOD}.enqueue_translate_chunk", new=AsyncMock()) as mock_enqueue,
    ):
        await analyse_content({"db_pool": pool, "redis": redis}, "ci-1")
    update = next(c for c in conn.execute.call_args_list if c.args[0] == SQL_UPDATE_CONTENT_NLP)
    return update.args, mock_enqueue, mock_translate


class TestAnalyseContentStartsTheChain:
    @pytest.mark.asyncio
    async def test_text_left_sets_pending_and_enqueues_the_first_chunk(self):
        text = "पहला वाक्य. " * 300
        args, enqueue, translate = await _run_analyse(text, TranslationResult("EN", 1500))

        assert translate.call_args.kwargs["max_chars"] == 1500
        assert args[10] == 1500  # $10 translation_pending_from
        enqueue.assert_awaited_once()
        assert enqueue.call_args.args[1:] == ("ci-1", 1500)

    @pytest.mark.asyncio
    async def test_whole_text_translated_sets_nothing_pending(self):
        text = "पहला वाक्य. दूसरा वाक्य."
        args, enqueue, _ = await _run_analyse(text, TranslationResult("EN", len(text)))

        assert args[10] is None
        enqueue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_identifier_in_the_untranslated_tail_is_stored(self):
        from anveshak.analyst.jobs import SQL_INSERT_ENTITY, analyse_content

        text = "पहला वाक्य. " * 200 + "संपर्क करें ९८७६५४३२१० पर."
        pool, conn = _pool(fetchrow=_content_row(text))
        with (
            patch(f"{_MOD}.detect_language", return_value="hi"),
            patch(f"{_MOD}.needs_translation", return_value=True),
            patch(f"{_MOD}.translate_to_english", return_value=TranslationResult("EN", 1500)),
            patch(f"{_MOD}.is_model_loaded", return_value=True),
            patch(f"{_MOD}.parse_entities", return_value=[]),
            patch(f"{_MOD}.encode_text", return_value=[0.1] * 384),
            patch(f"{_MOD}.build_topic_query_embedding", return_value=[0.1] * 384),
            patch(f"{_MOD}.compute_topic_relevance", return_value=0.5),
            patch(f"{_MOD}.analyse_sentiment", return_value=_Sentiment()),
            patch(f"{_MOD}.extract_keywords", return_value=[]),
            patch(f"{_MOD}.check_keyword_alerts", new=AsyncMock()),
            patch(f"{_MOD}.enqueue_translate_chunk", new=AsyncMock()),
        ):
            await analyse_content({"db_pool": pool, "redis": AsyncMock()}, "ci-1")

        stored = [
            (c.args[3], c.args[4])
            for c in conn.execute.call_args_list
            if c.args[0] == SQL_INSERT_ENTITY
        ]
        assert ("PHONE_IN", "9876543210") in stored


# ---------------------------------------------------------------------------
# translate_chunk runs the chain
# ---------------------------------------------------------------------------


_LONG = "वाक्य यहाँ है. " * 400


def _chunk_row(pending_from: int | None = 1500, quality: str = "good") -> dict:
    return {
        "clean_text": _LONG,
        "language": "hi",
        "content_quality": quality,
        "translation_pending_from": pending_from,
        "item_labels": {"classification": "RESTRICTED", "domain": "darkweb", "owner_org": "a"},
    }


@dataclass
class _Entity:
    entity_type: str
    entity_text: str
    confidence: float = 0.9
    language: str = "en"


async def _run_chunk(
    row: dict | None,
    translation: TranslationResult | None | Exception,
    *,
    offset: int = 1500,
    update_status: str = "UPDATE 1",
    entities: list | None = None,
    stored_entities: list | None = None,
):
    from anveshak.analyst.jobs import translate_chunk

    pool, conn = _pool(fetchrow=row, execute=update_status, fetch=stored_entities)
    redis = AsyncMock()
    translate = (
        MagicMock(side_effect=translation)
        if isinstance(translation, Exception)
        else MagicMock(return_value=translation)
    )
    with (
        patch(f"{_MOD}.translate_to_english", new=translate),
        patch(f"{_MOD}.is_model_loaded", return_value=True),
        patch(f"{_MOD}.parse_entities", return_value=entities or []) as mock_ner,
        patch(f"{_MOD}.geocode_and_store", new=AsyncMock(return_value=0)) as mock_geo,
        patch(f"{_MOD}.enqueue_translate_chunk", new=AsyncMock()) as mock_enqueue,
        capture_logs() as logs,
    ):
        await translate_chunk({"db_pool": pool, "redis": redis}, "ci-1", offset)
    return conn, translate, mock_ner, mock_geo, mock_enqueue, logs


def _calls(conn: AsyncMock, sql: str) -> list:
    return [c for c in conn.execute.call_args_list if c.args[0] == sql]


class TestTranslateChunk:
    @pytest.mark.asyncio
    async def test_appends_the_chunk_stores_entities_and_enqueues_the_next(self):
        from anveshak.analyst.jobs import SQL_APPEND_CHUNK, SQL_INSERT_ENTITY

        conn, translate, ner, geo, enqueue, logs = await _run_chunk(
            _chunk_row(), TranslationResult("EN chunk", 1500), entities=[_Entity("PERSON", "Rao")]
        )

        assert translate.call_args.args[0] == _LONG[1500:]
        ner.assert_called_once_with("EN chunk", "en")
        (append,) = _calls(conn, SQL_APPEND_CHUNK)
        assert append.args[1:5] == ("ci-1", "EN chunk", 3000, 1500)
        assert append.args[6] is None  # not the last chunk, MinHash untouched
        (entity,) = _calls(conn, SQL_INSERT_ENTITY)
        assert entity.args[3:5] == ("PERSON", "Rao")
        # The chunk's entities carry the item's classification.
        assert entity.args[8]["classification"] == "RESTRICTED"
        geo.assert_awaited_once()
        enqueue.assert_awaited_once()
        assert enqueue.call_args.args[1:] == ("ci-1", 3000)
        assert any(e["event"] == "translation.chunk_done" for e in logs)

    @pytest.mark.asyncio
    async def test_last_chunk_completes_and_fingerprints_every_entity(self):
        from anveshak.analyst.entity_minhash import compute_entity_minhash
        from anveshak.analyst.jobs import SQL_APPEND_CHUNK

        rest = len(_LONG) - 1500
        conn, _, _, _, enqueue, _ = await _run_chunk(
            _chunk_row(),
            TranslationResult("EN last", rest),
            entities=[_Entity("GPE", "Delhi")],
            stored_entities=[{"entity_text": "Rao"}],
        )

        (append,) = _calls(conn, SQL_APPEND_CHUNK)
        assert append.args[3] is None  # complete
        assert append.args[6] == compute_entity_minhash(["Rao", "Delhi"])
        enqueue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_duplicate_run_inserts_no_entity(self):
        from anveshak.analyst.jobs import SQL_INSERT_ENTITY

        conn, _, _, geo, enqueue, logs = await _run_chunk(
            _chunk_row(),
            TranslationResult("EN chunk", 1500),
            update_status="UPDATE 0",
            entities=[_Entity("PERSON", "Rao")],
        )

        assert _calls(conn, SQL_INSERT_ENTITY) == []
        geo.assert_not_awaited()
        enqueue.assert_not_awaited()
        assert any(e["event"] == "translation.chunk_stale" for e in logs)

    @pytest.mark.parametrize(
        "row",
        [
            None,
            _chunk_row(pending_from=3000),
            _chunk_row(pending_from=None),
            _chunk_row(quality="low_quality"),
        ],
        ids=["missing", "other_offset", "complete", "low_quality"],
    )
    @pytest.mark.asyncio
    async def test_stale_chunk_is_a_no_op(self, row):
        conn, translate, _, _, enqueue, logs = await _run_chunk(row, TranslationResult("EN", 1500))

        translate.assert_not_called()
        conn.execute.assert_not_called()
        enqueue.assert_not_awaited()
        assert [e["event"] for e in logs] == ["translation.chunk_stale"]

    @pytest.mark.asyncio
    async def test_failed_translation_completes_the_item_with_what_it_has(self):
        from anveshak.analyst.translation_progress import SQL_FINISH_TRANSLATION

        conn, _, ner, _, enqueue, logs = await _run_chunk(
            _chunk_row(), None, stored_entities=[{"entity_text": "Rao"}]
        )

        (finish,) = _calls(conn, SQL_FINISH_TRANSLATION)
        assert finish.args[1] == "ci-1"
        assert finish.args[3] == 1500
        assert finish.args[2] is not None  # fingerprinted on the stored entities
        ner.assert_not_called()
        enqueue.assert_not_awaited()
        abandoned = [e for e in logs if e["event"] == "translation.chunk_abandoned"]
        assert abandoned and abandoned[0]["log_level"] == "warning"
        assert abandoned[0]["offset"] == 1500

    @pytest.mark.asyncio
    async def test_timeout_completes_the_item_and_is_not_retried(self):
        from anveshak.analyst import jobs
        from anveshak.analyst.translation_progress import SQL_FINISH_TRANSLATION

        def slow(*_: object, **__: object) -> TranslationResult:
            import time

            time.sleep(0.5)
            return TranslationResult("late", 1500)

        pool, conn = _pool(fetchrow=_chunk_row())
        with patch.object(jobs.settings, "translation_chunk_timeout_s", 0.05):
            with (
                patch(f"{_MOD}.translate_to_english", new=slow),
                patch(f"{_MOD}.enqueue_translate_chunk", new=AsyncMock()) as enqueue,
                capture_logs() as logs,
            ):
                await jobs.translate_chunk({"db_pool": pool, "redis": AsyncMock()}, "ci-1", 1500)

        assert len(_calls(conn, SQL_FINISH_TRANSLATION)) == 1
        enqueue.assert_not_awaited()
        abandoned = [e for e in logs if e["event"] == "translation.chunk_abandoned"]
        assert abandoned and "0.05s" in abandoned[0]["reason"]

    def test_registered_without_retry(self):
        from anveshak.analyst.jobs import WorkerSettings

        (func,) = [f for f in WorkerSettings.functions if f.name == "translate_chunk"]
        assert func.max_tries == 1
        assert func.keep_result_s == 0


# ---------------------------------------------------------------------------
# The scheduler's sweep
# ---------------------------------------------------------------------------


class TestTranslationSweep:
    @pytest.mark.asyncio
    async def test_reenqueues_stalled_and_gives_up_on_old(self):
        from anveshak.analyst import scheduler
        from anveshak.analyst.translation_progress import SQL_FINISH_TRANSLATION

        rows = [
            {"id": "ci-stalled", "translation_pending_from": 1500, "give_up": False},
            {"id": "ci-old", "translation_pending_from": 3000, "give_up": True},
        ]
        pool, conn = _pool()
        # The sweep's select, then the give-up's read of the stored entities.
        conn.fetch = AsyncMock(side_effect=[rows, [{"entity_text": "Rao"}]])
        redis = AsyncMock()
        with (
            patch.object(
                scheduler, "enqueue_translate_chunk", new=AsyncMock(return_value=True)
            ) as enqueue,
            capture_logs() as logs,
        ):
            result = await scheduler.sweep_stalled_translations(pool, redis)

        assert result == (1, 1)
        enqueue.assert_awaited_once_with(redis, "ci-stalled", 1500)
        (finish,) = _calls(conn, SQL_FINISH_TRANSLATION)
        assert finish.args[1] == "ci-old" and finish.args[3] == 3000
        given_up = [e for e in logs if e["event"] == "translation.pending_given_up"]
        assert given_up and given_up[0]["log_level"] == "warning"

    @pytest.mark.asyncio
    async def test_one_failing_item_does_not_stop_the_pass(self):
        from anveshak.analyst import scheduler

        rows = [
            {"id": "ci-1", "translation_pending_from": 1, "give_up": False},
            {"id": "ci-2", "translation_pending_from": 2, "give_up": False},
        ]
        pool, _ = _pool(fetch=rows)
        with patch.object(
            scheduler,
            "enqueue_translate_chunk",
            new=AsyncMock(side_effect=[RuntimeError("redis down"), True]),
        ):
            assert await scheduler.sweep_stalled_translations(pool, AsyncMock()) == (1, 0)

    def test_sweep_is_started_with_the_scheduler(self):
        import inspect

        from anveshak.analyst import scheduler

        assert "translation_sweep(pool, redis)" in inspect.getsource(scheduler.lifespan)


# ---------------------------------------------------------------------------
# Settings that must not defeat each other
# ---------------------------------------------------------------------------


class TestChunkSettingInvariants:
    def test_defaults_hold_together(self):
        from anveshak.analyst.jobs import WorkerSettings
        from anveshak.analyst.settings import settings

        # A chunk must be recorded abandoned before ARQ cancels the job.
        assert settings.translation_chunk_timeout_s < WorkerSettings.job_timeout
        # The sweep must re-enqueue before it gives up, and must not re-enqueue
        # a chunk that may still be translating.
        assert settings.translation_chunk_timeout_s < settings.translation_pending_resweep_s
        assert settings.translation_pending_resweep_s < settings.translation_pending_give_up_s
        # A total cap below one chunk would make every item a single chunk.
        assert settings.translation_max_total_chars >= settings.translation_max_chars

    @pytest.mark.parametrize(
        "field",
        [
            "translation_max_total_chars",
            "translation_chunk_timeout_s",
            "translation_pending_resweep_s",
            "translation_pending_give_up_s",
        ],
    )
    def test_out_of_range_value_is_refused(self, field: str):
        from anveshak.analyst.settings import AnalystSettings
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AnalystSettings(**{field: 0})


def test_clear_derived_also_stops_the_chain():
    """A low_quality verdict clears the pending offset, so a queued chunk no-ops."""
    from anveshak.quality_db import SQL_CLEAR_DERIVED

    assert "translation_pending_from = NULL" in SQL_CLEAR_DERIVED
    assert "translation_pending_since = NULL" in SQL_CLEAR_DERIVED


def test_echo_pipeline_runs_in_a_thread():
    """translate_to_english is plain sync code, safe for asyncio.to_thread."""
    result = asyncio.run(asyncio.to_thread(_translate, "एक. दो.", 100))
    assert result is not None and result.consumed_chars == len("एक. दो.")
