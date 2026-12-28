"""Unit tests for multilingual NLP pipeline — translation, language detection, NER.

Tests cover:
  - Chinese language detection via langdetect
  - NLLB translation module (mocked — no real model loaded in unit tests)
  - needs_translation() routing logic
  - NER on translated English text
  - Embedding on translated English text
  - analyse_content job with translation wired in (fully mocked)
  - ContentItem model has translated_text / translation_model fields

pytest.mark.unit — no DB, no network, no real ML models.
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.analyst.translation import TranslationResult
from structlog.testing import capture_logs

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

CHINESE_TEXT = (
    "中国人民解放军在南海举行大规模军事演习，"
    "习近平主席视察了参演部队并发表重要讲话。"
    "此次演习被外界认为是针对台湾局势的重要信号。"
    "多国对此表示关注，美国国防部发言人在记者会上对演习规模表示关切，"
    "日本防卫省也发布了紧急声明。分析人士认为这将加剧地区紧张局势。"
)

EXPECTED_TRANSLATION = (
    "The Chinese People's Liberation Army held large-scale military exercises in the "
    "South China Sea. President Xi Jinping inspected the participating troops and "
    "delivered an important speech. The exercise is seen as an important signal "
    "regarding the Taiwan situation."
)


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------


class TestDetectLanguageChinese:
    """langdetect correctly identifies Chinese text as 'zh' or 'zh-cn'."""

    def test_chinese_text_detected(self):
        """Long Chinese text must detect as a zh variant."""
        from langdetect import detect

        result = detect(CHINESE_TEXT)
        assert result.startswith("zh"), f"Expected zh*, got {result!r}"

    def test_short_text_defaults_to_en(self):
        """Texts shorter than _MIN_LANGDETECT_LEN fall back to 'en'."""
        from anveshak.analyst.nlp import _MODELS, detect_language

        # Inject a fake zh model so it's in _MODELS — avoids unsupported lang fallback
        _MODELS["zh"] = MagicMock()
        result = detect_language("短文")  # 2 chars — below minimum
        assert result == "en"
        del _MODELS["zh"]


# ---------------------------------------------------------------------------
# needs_translation() routing
# ---------------------------------------------------------------------------


class TestNeedsTranslation:
    def test_zh_needs_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("zh") is True

    def test_zh_cn_needs_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("zh-cn") is True

    def test_hi_needs_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("hi") is True

    def test_ar_needs_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("ar") is True

    def test_ur_needs_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("ur") is True

    def test_ru_needs_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("ru") is True

    def test_en_does_not_need_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("en") is False

    def test_unknown_lang_does_not_need_translation(self):
        from anveshak.analyst.translation import needs_translation

        assert needs_translation("xx") is False


# ---------------------------------------------------------------------------
# translate_to_english() — mocked NLLB pipeline
# ---------------------------------------------------------------------------


class _FakeTokenizer:
    """One token per whitespace-separated word, so token budgets are countable."""

    src_lang: str | None = None

    def __call__(self, text: str, add_special_tokens: bool = True) -> dict[str, list[str]]:
        return {"input_ids": text.split()}

    def decode(self, ids: list[str], skip_special_tokens: bool = True) -> str:
        return " ".join(ids)

    def convert_ids_to_tokens(self, ids: list[str]) -> list[str]:
        return ["\u2581" + i for i in ids]


class _SubwordTokenizer:
    """Splits each word into a word-start piece and a continuation, like NLLB."""

    src_lang: str | None = None

    def __call__(self, text: str, add_special_tokens: bool = True) -> dict[str, list[str]]:
        pieces: list[str] = []
        for word in text.split():
            pieces.append("\u2581" + word[:2])
            if word[2:]:
                pieces.append(word[2:])
        return {"input_ids": pieces}

    def decode(self, ids: list[str], skip_special_tokens: bool = True) -> str:
        return "".join(ids).replace("\u2581", " ").strip()

    def convert_ids_to_tokens(self, ids: list[str]) -> list[str]:
        return list(ids)


def _segments_in(result: TranslationResult | None) -> list[str]:
    """The segments an echo pipeline translated, in the order they were rejoined.

    The pipeline is called with segments sorted by length, so its input is
    not reading order; the rejoined output is.
    """
    assert result is not None
    return re.findall(r"EN\((.*?)\)(?=[ \n]|$)", result.text)


def _mock_translation_settings(mock_settings: MagicMock, **overrides: int) -> None:
    """Give a patched settings object every value translate_to_english reads."""
    values = {
        "translation_max_chars": 1500,
        "translation_max_input_tokens": 160,
        "translation_max_tokens": 512,
        "translation_batch_size": 8,
        "translation_max_segments": 64,
    }
    values.update(overrides)
    for name, value in values.items():
        setattr(mock_settings, name, value)


def _echo_pipeline() -> MagicMock:
    """A pipeline that translates each segment it is given to EN(<segment>)."""

    def translate(segments: list[str], **_: object) -> list[dict[str, str]]:
        return [{"translation_text": f"EN({s})"} for s in segments]

    pipe = MagicMock(side_effect=translate)
    pipe.tokenizer = _FakeTokenizer()
    return pipe


# A BBC Hindi article as the scraper stores it: a headline line, then a
# paragraph of several sentences ended by a full stop or a danda. Sent to NLLB
# whole, this exact shape dropped the headline, invented two politicians'
# names and looped on one clause (2026-11-16, content item 564f2156).
HINDI_ARTICLE = (
    "सोनिया गांधी ने बताया क्यों लगता था इंदिरा गांधी से डर?\n"
    "दिल्ली में किताब के लॉन्च पर उन्होंने बात की. "
    "इस कार्यक्रम में कई प्रमुख नेता शामिल हुए। "
    "सोनिया गांधी ने कहा कि वह इंदिरा गांधी से डरती थीं."
)


class TestSplitSentences:
    def test_splits_on_full_stop_danda_and_question_mark(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences(HINDI_ARTICLE) == [
            ["सोनिया गांधी ने बताया क्यों लगता था इंदिरा गांधी से डर?"],
            [
                "दिल्ली में किताब के लॉन्च पर उन्होंने बात की.",
                "इस कार्यक्रम में कई प्रमुख नेता शामिल हुए।",
                "सोनिया गांधी ने कहा कि वह इंदिरा गांधी से डरती थीं.",
            ],
        ]

    def test_splits_cjk_terminators_without_following_space(self):
        from anveshak.analyst.translation import split_sentences

        paragraphs = split_sentences(CHINESE_TEXT)
        assert len(paragraphs) == 1
        assert (
            paragraphs[0][0]
            == "中国人民解放军在南海举行大规模军事演习，习近平主席视察了参演部队并发表重要讲话。"
        )
        assert len(paragraphs[0]) == 4

    def test_splits_arabic_question_mark(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("ما هذا؟ هذا كتاب.") == [["ما هذا؟", "هذا كتاب."]]

    def test_blank_lines_and_whitespace_dropped(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("\n\n  एक.  \n\n दो। \n") == [["एक."], ["दो।"]]

    def test_text_without_terminator_is_one_sentence(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("बिना विराम का पाठ") == [["बिना विराम का पाठ"]]

    def test_splits_urdu_full_stop(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("یہ کتاب ہے۔ وہ قلم ہے۔") == [["یہ کتاب ہے۔", "وہ قلم ہے۔"]]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("এটা বই। ওটা কলম।", ["এটা বই।", "ওটা কলম।"]),  # Bengali danda
            ("ଏହା ବହି। ସେହା କଲମ।", ["ଏହା ବହି।", "ସେହା କଲମ।"]),  # Odia danda
            ("இது புத்தகம். அது பேனா.", ["இது புத்தகம்.", "அது பேனா."]),  # Tamil
            ("ఇది పుస్తకం. అది కలం.", ["ఇది పుస్తకం.", "అది కలం."]),  # Telugu
            ("ഇത് പുസ്തകം. അത് പേന.", ["ഇത് പുസ്തകം.", "അത് പേന."]),  # Malayalam
            ("Это книга. Это ручка!", ["Это книга.", "Это ручка!"]),  # Russian
        ],
    )
    def test_splits_every_supported_script(self, text: str, expected: list[str]) -> None:
        from anveshak.analyst.translation import split_sentences

        assert split_sentences(text) == [expected]

    def test_abbreviation_does_not_split_a_name(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("Dr. Singh met U.S. officials. Lt. Gen. A. K. Rao left.") == [
            ["Dr. Singh met U.S. officials.", "Lt. Gen. A. K. Rao left."]
        ]

    def test_abbreviation_at_end_of_line_is_kept(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("He joined Acme Pvt. Ltd.\nNext line.") == [
            ["He joined Acme Pvt. Ltd."],
            ["Next line."],
        ]

    def test_hindi_spelled_initial_does_not_split_a_name(self):
        """From the BBC Hindi article: "C. Joseph Vijay" spelled in Devanagari."""
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("मुख्यमंत्री सी. जोसेफ विजय आए. वे बोले।") == [
            ["मुख्यमंत्री सी. जोसेफ विजय आए.", "वे बोले।"]
        ]

    def test_hindi_sentence_ending_in_a_short_word_still_splits(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("यह सच है. वह गई थी. फिर आई.") == [
            ["यह सच है.", "वह गई थी.", "फिर आई."]
        ]

    def test_hindi_doctor_abbreviation_does_not_split(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("डॉ. शर्मा आए. वे बोले।") == [["डॉ. शर्मा आए.", "वे बोले।"]]

    def test_closing_quote_stays_with_its_sentence(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("他说：“好。”然后走了。") == [["他说：“好。”", "然后走了。"]]
        assert split_sentences('He said "yes." Then he left.') == [
            ['He said "yes."', "Then he left."]
        ]

    def test_sentence_with_no_letter_or_digit_is_dropped(self):
        from anveshak.analyst.translation import split_sentences

        assert split_sentences("एक. ??? दो।\n!!! ...\n。。。") == [["एक.", "दो।"]]


class TestTranslateBySentence:
    """NLLB is a sentence-level model: each sentence is its own segment."""

    def test_each_sentence_is_a_separate_segment_in_one_batched_call(self):
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.settings import settings
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(HINDI_ARTICLE, "hi")

        pipe.assert_called_once()
        segments = _segments_in(result)
        assert segments == [
            "सोनिया गांधी ने बताया क्यों लगता था इंदिरा गांधी से डर?",
            "दिल्ली में किताब के लॉन्च पर उन्होंने बात की.",
            "इस कार्यक्रम में कई प्रमुख नेता शामिल हुए।",
            "सोनिया गांधी ने कहा कि वह इंदिरा गांधी से डरती थीं.",
        ]
        assert pipe.call_args.kwargs["batch_size"] == settings.translation_batch_size

    def test_segments_batched_shortest_first_and_rejoined_in_reading_order(self):
        """Similar lengths share a batch, so less padding; output order is kept."""
        text = "एक बहुत लंबा वाक्य जिसमें कई शब्द हैं. छोटा. मध्यम लंबाई वाक्य."
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(text, "hi")

        assert pipe.call_args.args[0] == [
            "छोटा.",
            "मध्यम लंबाई वाक्य.",
            "एक बहुत लंबा वाक्य जिसमें कई शब्द हैं.",
        ]
        assert result is not None
        assert result.consumed_chars == len(text)
        assert result.text == ("EN(एक बहुत लंबा वाक्य जिसमें कई शब्द हैं.) EN(छोटा.) EN(मध्यम लंबाई वाक्य.)")

    def test_translations_rejoined_keeping_paragraphs(self):
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(HINDI_ARTICLE, "hi")

        assert result is not None
        assert result.consumed_chars == len(HINDI_ARTICLE)
        assert result.text == (
            "EN(सोनिया गांधी ने बताया क्यों लगता था इंदिरा गांधी से डर?)\n"
            "EN(दिल्ली में किताब के लॉन्च पर उन्होंने बात की.) "
            "EN(इस कार्यक्रम में कई प्रमुख नेता शामिल हुए।) "
            "EN(सोनिया गांधी ने कहा कि वह इंदिरा गांधी से डरती थीं.)"
        )

    def test_character_budget_stops_at_the_last_whole_sentence(self):
        """The sentence that overruns is left whole for the next chunk."""
        text = "पहला वाक्य यहाँ है. दूसरा वाक्य यहाँ है. तीसरा वाक्य यहाँ है."
        pipe = _echo_pipeline()
        with (
            patch("anveshak.analyst.translation._get_pipeline", return_value=pipe),
            patch("anveshak.analyst.translation.settings") as mock_settings,
        ):
            _mock_translation_settings(mock_settings, translation_max_chars=45)
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(text, "hi")

        assert _segments_in(result) == ["पहला वाक्य यहाँ है.", "दूसरा वाक्य यहाँ है."]
        assert result is not None
        assert text[result.consumed_chars :] == " तीसरा वाक्य यहाँ है."

    def test_long_unpunctuated_run_after_short_line_is_left_for_the_next_chunk(self):
        """A social post: short first line, then one long run with no terminator.

        The run is translated as the next chunk, whole up to that chunk's
        budget, rather than cut after ten words here.
        """
        text = "ताज़ा खबर.\n" + " ".join(["शब्द"] * 100)
        pipe = _echo_pipeline()
        with (
            patch("anveshak.analyst.translation._get_pipeline", return_value=pipe),
            patch("anveshak.analyst.translation.settings") as mock_settings,
        ):
            _mock_translation_settings(mock_settings, translation_max_chars=60)
            from anveshak.analyst.translation import translate_to_english

            with capture_logs() as logs:
                result = translate_to_english(text, "hi")
                rest = translate_to_english(text[result.consumed_chars :], "hi")

        assert _segments_in(result) == ["ताज़ा खबर."]
        # The next chunk starts with the run, and cuts it at a word.
        assert _segments_in(rest) == [" ".join(["शब्द"] * 12)]
        truncated = [e for e in logs if e["event"] == "translation.text_truncated"]
        assert truncated[0]["kept_chars"] == len("ताज़ा खबर.")
        assert truncated[0]["dropped_chars"] > 0
        assert truncated[0]["consumed_chars"] == len("ताज़ा खबर.")
        assert truncated[0]["max_chars"] == 60

    def test_text_within_budget_logs_no_truncation(self):
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            with capture_logs() as logs:
                translate_to_english(HINDI_ARTICLE, "hi")

        assert not [e for e in logs if e["event"] == "translation.text_truncated"]

    def test_first_sentence_over_character_budget_is_cut_not_dropped(self):
        text = "क" * 50 + ". दूसरा."
        pipe = _echo_pipeline()
        with (
            patch("anveshak.analyst.translation._get_pipeline", return_value=pipe),
            patch("anveshak.analyst.translation.settings") as mock_settings,
        ):
            _mock_translation_settings(mock_settings, translation_max_chars=20)
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(text, "hi")

        assert _segments_in(result) == ["क" * 20]

    def test_sentence_over_token_cap_is_windowed_not_dropped(self):
        """An unpunctuated run longer than the cap becomes several segments."""
        text = " ".join(f"शब्द{i}" for i in range(10))
        pipe = _echo_pipeline()
        with (
            patch("anveshak.analyst.translation._get_pipeline", return_value=pipe),
            patch("anveshak.analyst.translation.settings") as mock_settings,
        ):
            _mock_translation_settings(mock_settings, translation_max_input_tokens=4)
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(text, "hi")

        segments = _segments_in(result)
        assert segments == [
            "शब्द0 शब्द1 शब्द2 शब्द3",
            "शब्द4 शब्द5 शब्द6 शब्द7",
            "शब्द8 शब्द9",
        ]
        assert result is not None
        assert result.text == " ".join(f"EN({s})" for s in segments)
        assert result.consumed_chars == len(text)

    def test_window_ends_at_a_word_start_not_inside_a_word(self):
        text = "abcd efgh ijkl"
        pipe = _echo_pipeline()
        pipe.tokenizer = _SubwordTokenizer()
        with (
            patch("anveshak.analyst.translation._get_pipeline", return_value=pipe),
            patch("anveshak.analyst.translation.settings") as mock_settings,
        ):
            _mock_translation_settings(mock_settings, translation_max_input_tokens=3)
            from anveshak.analyst.translation import translate_to_english

            with capture_logs() as logs:
                result = translate_to_english(text, "hi")

        assert _segments_in(result) == ["abcd", "efgh", "ijkl"]
        windowed = [e for e in logs if e["event"] == "translation.sentences_windowed"]
        assert len(windowed) == 1
        assert windowed[0]["sentences"] == 1

    def test_segments_past_the_cap_are_not_translated_and_logged(self):
        pipe = _echo_pipeline()
        with (
            patch("anveshak.analyst.translation._get_pipeline", return_value=pipe),
            patch("anveshak.analyst.translation.settings") as mock_settings,
        ):
            _mock_translation_settings(mock_settings, translation_max_segments=2)
            from anveshak.analyst.translation import translate_to_english

            with capture_logs() as logs:
                result = translate_to_english(HINDI_ARTICLE, "hi")

        assert _segments_in(result) == [
            "सोनिया गांधी ने बताया क्यों लगता था इंदिरा गांधी से डर?",
            "दिल्ली में किताब के लॉन्च पर उन्होंने बात की.",
        ]
        assert result is not None
        # Resumes at the sentence after the last one translated.
        assert result.consumed_chars == HINDI_ARTICLE.index(".") + 1
        assert result.text == (
            "EN(सोनिया गांधी ने बताया क्यों लगता था इंदिरा गांधी से डर?)\n"
            "EN(दिल्ली में किताब के लॉन्च पर उन्होंने बात की.)"
        )
        capped = [e for e in logs if e["event"] == "translation.segments_capped"]
        assert len(capped) == 1
        assert capped[0]["segments"] == 4
        assert capped[0]["max_segments"] == 2

    def test_empty_text_returns_none_without_calling_model(self):
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            assert translate_to_english("  \n ", "hi") is None
        pipe.assert_not_called()

    def test_segment_count_mismatch_returns_none(self):
        """A pipeline returning fewer results than segments must not misalign."""
        pipe = _echo_pipeline()
        pipe.side_effect = lambda segments, **_: [{"translation_text": "only one"}]
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            assert translate_to_english(HINDI_ARTICLE, "hi") is None


class TestTranslateToEnglish:
    def test_successful_translation(self):
        """translate_to_english returns string when pipeline succeeds."""
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(CHINESE_TEXT, "zh")

        assert result is not None
        assert result.text.startswith("EN(中国人民解放军在南海举行大规模军事演习")
        pipe.assert_called_once()
        assert pipe.call_args.kwargs.get("src_lang") == "zho_Hans"
        assert pipe.call_args.kwargs.get("tgt_lang") == "eng_Latn"
        assert pipe.tokenizer.src_lang == "zho_Hans"

    def test_translation_failure_returns_none(self):
        """translate_to_english returns None when pipeline raises."""
        with patch("anveshak.analyst.translation._get_pipeline") as mock_get:
            mock_pipe = MagicMock(side_effect=RuntimeError("model error"))
            mock_get.return_value = mock_pipe

            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(CHINESE_TEXT, "zh")

        assert result is None

    def test_unsupported_language_returns_none(self):
        """Unsupported language codes return None without calling pipeline."""
        with patch("anveshak.analyst.translation._get_pipeline") as mock_get:
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english("some text", "xx")

        assert result is None
        mock_get.assert_not_called()

    def test_text_truncation(self):
        """Very long text is truncated before translation."""
        long_text = "中" * 10000  # 10K chars, far over translation_max_chars
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.settings import settings
            from anveshak.analyst.translation import translate_to_english

            result = translate_to_english(long_text, "zh")

        assert result is not None
        passed = pipe.call_args.args[0]
        assert sum(len(s) for s in passed) <= settings.translation_max_chars

    def test_punctuation_only_text_returns_none_without_calling_model(self):
        pipe = _echo_pipeline()
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            assert translate_to_english("。" * 1500, "zh") is None
        pipe.assert_not_called()

    def test_missing_tokenizer_fails_closed(self):
        pipe = _echo_pipeline()
        pipe.tokenizer = None
        with patch("anveshak.analyst.translation._get_pipeline", return_value=pipe):
            from anveshak.analyst.translation import translate_to_english

            assert translate_to_english(CHINESE_TEXT, "zh") is None
        pipe.assert_not_called()


# ---------------------------------------------------------------------------
# NER on translated English text
# ---------------------------------------------------------------------------


class TestNEROnTranslatedText:
    def test_english_ner_on_translated_chinese(self):
        """English NER extracts entities from the translated English text."""
        from anveshak.analyst.nlp import _MODELS

        mock_doc = MagicMock()
        entities = [
            ("Xi Jinping", "PERSON"),
            ("South China Sea", "LOC"),
            ("People's Liberation Army", "ORG"),
        ]
        mock_spans = []
        for text, label in entities:
            span = MagicMock()
            span.text = text
            span.label_ = label
            mock_spans.append(span)
        mock_doc.ents = mock_spans

        mock_nlp = MagicMock(return_value=mock_doc)
        _MODELS["en"] = mock_nlp

        from anveshak.analyst.nlp import parse_entities

        result = parse_entities(EXPECTED_TRANSLATION, "en")

        assert len(result) == 3
        texts = {e.entity_text for e in result}
        assert "Xi Jinping" in texts
        assert "South China Sea" in texts
        assert "People's Liberation Army" in texts
        # All entities tagged with English language code
        assert all(e.language == "en" for e in result)

        del _MODELS["en"]


# ---------------------------------------------------------------------------
# Embedding on translated text
# ---------------------------------------------------------------------------


class TestEmbeddingOnTranslatedText:
    def test_encode_text_returns_vector(self):
        """encode_text produces a list of floats for English translated text."""
        import numpy as np

        expected_dim = 384
        fake_vector = np.array([0.1] * expected_dim, dtype=np.float32)
        with patch("anveshak.analyst.embeddings._encoder") as mock_enc:
            mock_enc.encode.return_value = fake_vector

            from anveshak.analyst.embeddings import encode_text

            result = encode_text(EXPECTED_TRANSLATION)

        assert isinstance(result, list)
        assert len(result) == expected_dim
        assert all(isinstance(x, float) for x in result)


# ---------------------------------------------------------------------------
# analyse_content job — translation path (fully mocked)
# ---------------------------------------------------------------------------


class TestAnalyseContentWithTranslation:
    """Verify the full analyse_content ARQ job wires translation correctly."""

    @pytest.mark.asyncio
    async def test_chinese_content_translated_before_ner(self):
        """analyse_content translates Chinese text; entities extracted in English."""
        from unittest.mock import AsyncMock, MagicMock, patch

        content_id = "test-zh-001"
        fake_row = {
            "id": content_id,
            "clean_text": CHINESE_TEXT,
            "topic_id": "topic-zh-test",
            "topic_name": "South China Sea",
            "topic_keywords": ["PLA", "military", "exercises"],
            "topic_relevance_threshold": None,
            "platform": "web",
            "content_quality": "good",
            "quality_gate": "passed",
            "already_analysed": False,
        }

        # Mock DB pool
        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(return_value=fake_row)
        mock_conn.execute = AsyncMock()
        mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_conn.__aexit__ = AsyncMock(return_value=False)

        mock_transaction = AsyncMock()
        mock_transaction.__aenter__ = AsyncMock(return_value=None)
        mock_transaction.__aexit__ = AsyncMock(return_value=False)
        mock_conn.transaction = MagicMock(return_value=mock_transaction)

        mock_pool = MagicMock()
        mock_pool.acquire = MagicMock(return_value=mock_conn)

        ctx = {"db_pool": mock_pool}

        fake_entity = MagicMock()
        fake_entity.entity_type = "PERSON"
        fake_entity.entity_text = "Xi Jinping"
        fake_entity.confidence = 1.0
        fake_entity.language = "en"

        with (
            patch("anveshak.analyst.jobs.detect_language", return_value="zh"),
            patch("anveshak.analyst.jobs.needs_translation", return_value=True),
            patch(
                "anveshak.analyst.jobs.translate_to_english",
                return_value=TranslationResult(EXPECTED_TRANSLATION, len(fake_row["clean_text"])),
            ),
            patch("anveshak.analyst.jobs.is_model_loaded", return_value=True),
            patch("anveshak.analyst.jobs.parse_entities", return_value=[fake_entity]) as mock_ner,
            patch("anveshak.analyst.jobs.encode_text", return_value=[0.1] * 384),
            patch("anveshak.analyst.jobs.build_topic_query_embedding", return_value=[0.1] * 384),
            patch("anveshak.analyst.jobs.settings") as mock_settings,
        ):
            mock_settings.translation_enabled = True
            mock_settings.translation_model = "facebook/nllb-200-distilled-600M"
            mock_settings.minhash_num_perm = 128

            from anveshak.analyst.jobs import analyse_content

            await analyse_content(ctx, content_id)

        # NER must have received the TRANSLATED English text, not the Chinese original
        mock_ner.assert_called_once_with(EXPECTED_TRANSLATION, "en")

    @pytest.mark.asyncio
    async def test_english_content_skips_translation(self):
        """analyse_content does NOT call translate_to_english for English content."""
        # Long enough to clear the content quality gate. The original fixture was
        # 52 characters, which the gate's old 100-character floor rejected, so
        # analyse_content returned before the translation branch and the
        # assertion below passed without ever exercising it.
        english_text = (
            "The PLA conducted military drills near Taiwan today. "
            "The exercises involved naval and air assets operating together."
        )
        fake_row = {
            "id": "test-en-001",
            "clean_text": english_text,
            "topic_id": "topic-en-test",
            "topic_name": "Taiwan Strait",
            "topic_keywords": ["PLA", "drills", "Taiwan"],
            "topic_relevance_threshold": None,
            "platform": "web",
            "content_quality": "good",
            "quality_gate": "passed",
            "already_analysed": False,
        }

        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(return_value=fake_row)
        mock_conn.execute = AsyncMock()
        mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_conn.__aexit__ = AsyncMock(return_value=False)
        mock_transaction = AsyncMock()
        mock_transaction.__aenter__ = AsyncMock(return_value=None)
        mock_transaction.__aexit__ = AsyncMock(return_value=False)
        mock_conn.transaction = MagicMock(return_value=mock_transaction)

        mock_pool = MagicMock()
        mock_pool.acquire = MagicMock(return_value=mock_conn)

        ctx = {"db_pool": mock_pool}

        with (
            patch("anveshak.analyst.jobs.detect_language", return_value="en"),
            patch("anveshak.analyst.jobs.needs_translation", return_value=False),
            patch("anveshak.analyst.jobs.translate_to_english") as mock_translate,
            patch("anveshak.analyst.jobs.is_model_loaded", return_value=True),
            patch("anveshak.analyst.jobs.parse_entities", return_value=[]),
            patch("anveshak.analyst.jobs.encode_text", return_value=[0.1] * 384) as mock_encode,
            patch("anveshak.analyst.jobs.build_topic_query_embedding", return_value=[0.1] * 384),
            patch("anveshak.analyst.jobs.settings") as mock_settings,
        ):
            mock_settings.translation_enabled = True
            mock_settings.translation_model = "facebook/nllb-200-distilled-600M"
            mock_settings.minhash_num_perm = 128

            from anveshak.analyst.jobs import analyse_content

            await analyse_content(ctx, "test-en-001")

        mock_translate.assert_not_called()
        # The item must actually have been processed, or the assertion above is
        # vacuous: a rejected item never reaches the translation branch either.
        mock_encode.assert_called()


# ---------------------------------------------------------------------------
# ContentItem model — translated_text fields (labels mandatory)
# ---------------------------------------------------------------------------


class TestContentItemTranslationFields:
    def test_translated_text_optional(self):
        """ContentItem accepts translated_text=None (English articles)."""
        import hashlib

        from anveshak.models.base import Labels
        from anveshak.models.content import ContentItem

        item = ContentItem(
            source_id="src-001",
            raw_text="raw",
            clean_text="clean text for testing",
            content_hash=hashlib.sha256(b"clean text for testing").hexdigest(),
            labels=Labels(),
        )
        assert item.translated_text is None
        assert item.translation_model is None

    def test_translated_text_populated(self):
        """ContentItem stores translated_text and translation_model when set."""
        import hashlib

        from anveshak.models.base import Labels
        from anveshak.models.content import ContentItem

        item = ContentItem(
            source_id="src-002",
            raw_text="中文原文",
            clean_text="中文原文清洗后",
            language="zh",
            content_hash=hashlib.sha256("中文原文清洗后".encode()).hexdigest(),
            translated_text=EXPECTED_TRANSLATION,
            translation_model="facebook/nllb-200-distilled-600M",
            labels=Labels(),
        )
        assert item.translated_text == EXPECTED_TRANSLATION
        assert item.translation_model == "facebook/nllb-200-distilled-600M"
        assert item.language == "zh"

    def test_labels_mandatory(self):
        """ContentItem.labels is non-Optional — omitting it raises ValidationError."""
        import hashlib

        from anveshak.models.content import ContentItem
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ContentItem(  # pyright: ignore[reportCallIssue] - the omission is the test
                source_id="src-003",
                raw_text="raw",
                clean_text="clean",
                content_hash=hashlib.sha256(b"clean").hexdigest(),
                # labels intentionally omitted
            )


# ---------------------------------------------------------------------------
# Translation settings invariants
# ---------------------------------------------------------------------------


class TestTranslationSettingsInvariants:
    def test_defaults_hold_the_invariants(self) -> None:
        from anveshak.analyst.settings import settings

        # Past the 512 position limit generation never terminates.
        assert 0 < settings.translation_max_input_tokens < 512
        assert settings.translation_batch_size >= 1
        assert settings.translation_max_segments >= 1
        # A segment can be translated into more tokens than it has.
        assert settings.translation_max_tokens >= settings.translation_max_input_tokens

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("translation_max_input_tokens", 0),
            ("translation_max_input_tokens", 512),
            ("translation_batch_size", 0),
            ("translation_max_segments", 0),
            ("translation_max_chars", 0),
        ],
    )
    def test_out_of_range_value_is_refused(self, field: str, value: int) -> None:
        from anveshak.analyst.settings import AnalystSettings
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AnalystSettings(**{field: value})
