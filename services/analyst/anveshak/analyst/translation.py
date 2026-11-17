"""NLLB-200 translation module — sovereign, offline, CPU-capable.

Translates non-English article text to English before NLP/embedding.
This ensures:
  - pgvector cosine similarity works in a single English semantic space
  - extracted entities are in English (readable by IAF analysts)
  - LLM prompts always receive English context regardless of source language

Supported source languages (currently active):
  zh  → Chinese (Simplified)  — zho_Hans
  hi  → Hindi                 — hin_Deva
  ar  → Arabic                — arb_Arab
  ur  → Urdu                  — urd_Arab
  ru  → Russian               — rus_Cyrl
  bn  → Bengali               — ben_Beng
  te  → Telugu                — tel_Telu
  ta  → Tamil                 — tam_Taml
  or  → Odia                  — ory_Orya
  ml  → Malayalam             — mal_Mlym

Model: facebook/nllb-200-distilled-600M (~2.4GB, CPU-capable)
GPU upgrade: facebook/nllb-200-1.3B or facebook/nllb-200-3.3B — see hardware.md
"""

from __future__ import annotations

import re
from typing import Any

import structlog

from .settings import settings

log = structlog.get_logger(__name__)

# NLLB-200 language codes for supported source languages.
# Keys are ISO 639-1 codes (from langdetect); values are NLLB flores-200 codes.
_NLLB_SRC_CODES: dict[str, str] = {
    "zh": "zho_Hans",  # Chinese Simplified
    "zh-cn": "zho_Hans",
    "zh-tw": "zho_Hant",
    "hi": "hin_Deva",  # Hindi
    "ar": "arb_Arab",  # Arabic
    "ur": "urd_Arab",  # Urdu
    "ru": "rus_Cyrl",  # Russian
    "bn": "ben_Beng",  # Bengali
    "te": "tel_Telu",  # Telugu
    "ta": "tam_Taml",  # Tamil
    "or": "ory_Orya",  # Odia
    "ml": "mal_Mlym",  # Malayalam
}

_NLLB_TGT_CODE = "eng_Latn"  # English (Latin script) — always the target

# Module-level cache — model loaded once at first use (lazy).
_pipeline = None


def _get_pipeline() -> Any:
    """Lazy-load the NLLB translation pipeline."""
    global _pipeline
    if _pipeline is not None:
        return _pipeline

    import torch
    from transformers import pipeline as hf_pipeline

    # Bound torch to its configured thread budget BEFORE the model is built.
    # Left unset, torch grabs os.cpu_count() threads per op and WorkerSettings
    # runs several analyse jobs at once, so every core is oversubscribed and
    # each translation gets slower the more of them are in flight.
    torch.set_num_threads(settings.torch_num_threads)
    torch.set_num_interop_threads(settings.torch_num_threads)

    log.info(
        "translation.loading_model",
        model=settings.translation_model,
        device=settings.translation_device,
        torch_threads=settings.torch_num_threads,
    )
    _pipeline = hf_pipeline(
        "translation",
        model=settings.translation_model,
        device=settings.translation_device,
        max_length=settings.translation_max_tokens,
    )
    log.info(
        "translation.model_loaded",
        model=settings.translation_model,
        device=settings.translation_device,
    )
    return _pipeline


def needs_translation(lang: str) -> bool:
    """Return True if this language code requires translation to English."""
    return lang in _NLLB_SRC_CODES


# A sentence ends at a terminator followed by whitespace, or at a full-width
# CJK terminator, which is not followed by a space. A closing quote or bracket
# right after the terminator stays with the sentence it closes. Covers Latin
# and Cyrillic ".!?", the Devanagari danda and double danda (also used by
# Bengali and Odia), the Arabic question mark and the Urdu full stop.
_SENTENCE_END = re.compile(
    r"(?<=[.!?\u0964\u0965\u061f\u06d4])\s+"
    r"|(?<=[.!?\u0964\u0965\u061f\u06d4][\"'\u201d\u2019)\]])\s+"
    r"|(?<=[\u3002\uff01\uff1f])(?![\u300d\u300f\u201d\u2019\uff09)\"'])"
    r"|(?<=[\u3002\uff01\uff1f][\u300d\u300f\u201d\u2019\uff09)\"'])"
)

# A piece ending in one of these is an abbreviation, not a sentence, and is
# joined to the piece after it, so "Dr. Singh" or "U.S. Army" reach the model
# as one segment rather than a name split in two. A run of single letters
# each followed by a full stop is an initial or a dotted acronym in any script.
_ABBREVIATION_END = re.compile(
    r"(?:^|\s)(?:(?:[^\W\d_]\.)+|"
    r"(?:Dr|Mr|Mrs|Ms|Prof|Sh|Smt|Shri|Lt|Gen|Col|Maj|Capt|Brig|Cdr|Adm|Hon|"
    r"Rs|No|Nos|St|Jr|Sr|vs|Govt|Dept|Pvt|Ltd|Co|Inc|Corp|Mt|Fig|approx|"
    r"\u0921\u0949|\u0936\u094d\u0930\u0940)\.|"
    # Latin initials as Hindi spells them, "\u0938\u0940." for "C.". A
    # Devanagari initial carries a vowel sign, so the single-letter rule
    # above cannot see it.
    r"(?:\u090f|\u092c\u0940|\u0938\u0940|\u0921\u0940|\u0908|\u090f\u092b|\u091c\u0940|\u090f\u091a|\u0906\u0908|\u091c\u0947|\u0915\u0947|\u090f\u0932|\u090f\u092e|\u090f\u0928|\u0913|\u092a\u0940|\u0915\u094d\u092f\u0942|\u0906\u0930|\u090f\u0938|\u091f\u0940|\u092f\u0942|\u0935\u0940|\u0921\u092c\u094d\u0932\u094d\u092f\u0942|\u090f\u0915\u094d\u0938|\u0935\u093e\u0908|\u091c\u093c\u0947\u0921)\.)$",
    re.IGNORECASE,
)

# A segment with no letter or digit, such as a run of punctuation or emoji,
# carries nothing to translate, and NLLB invents a sentence for it.
_HAS_WORD = re.compile(r"[^\W_]")


def split_sentences(text: str) -> list[list[str]]:
    """Split text into paragraphs, and each paragraph into sentences.

    A paragraph is a non-blank line. Blank lines, surrounding whitespace and
    sentences with no letter or digit are dropped. A piece ending in an
    abbreviation is joined to the next one. A paragraph with no terminator is
    a single sentence.
    """
    paragraphs: list[list[str]] = []
    for line in text.splitlines():
        sentences: list[str] = []
        pending = ""
        for piece in _SENTENCE_END.split(line):
            piece = piece.strip()
            if not piece:
                continue
            pending = f"{pending} {piece}" if pending else piece
            if not _ABBREVIATION_END.search(pending):
                sentences.append(pending)
                pending = ""
        if pending:
            sentences.append(pending)
        sentences = [s for s in sentences if _HAS_WORD.search(s)]
        if sentences:
            paragraphs.append(sentences)
    return paragraphs


def _cut_to(sentence: str, budget: int) -> str:
    """Cut a sentence longer than budget chars, at a word boundary if it has one.

    Script without spaces between words, such as Chinese, is cut at the
    character. Returns "" if what is left has no letter or digit.
    """
    cut = sentence[:budget]
    if not sentence[budget].isspace() and " " in cut:
        cut = cut[: cut.rindex(" ")]
    cut = cut.strip()
    return cut if _HAS_WORD.search(cut) else ""


def _within_char_budget(paragraphs: list[list[str]], max_chars: int) -> tuple[list[list[str]], int]:
    """Keep sentences, in order, while their total length fits max_chars.

    The sentence that would overrun the budget is cut to the budget left, at
    a word boundary, and everything after it is dropped. Cutting rather than
    dropping the overrunning sentence matters for a social post with a short
    first line and then one long unpunctuated run: dropping it would leave
    only the first line.

    Returns the kept paragraphs and the number of source chars dropped.
    """
    kept: list[list[str]] = []
    used = 0
    total = sum(len(s) for sentences in paragraphs for s in sentences)
    for sentences in paragraphs:
        kept_here: list[str] = []
        for sentence in sentences:
            if used + len(sentence) > max_chars:
                cut = _cut_to(sentence, max_chars - used)
                if cut:
                    kept_here.append(cut)
                    used += len(cut)
                if kept_here:
                    kept.append(kept_here)
                return kept, total - used
            kept_here.append(sentence)
            used += len(sentence)
        kept.append(kept_here)
    return kept, 0


def _token_windows(sentence: str, tokenizer: Any, max_tokens: int) -> list[str]:
    """Return the sentence as one segment, or as windows of at most max_tokens.

    Only a run with no sentence terminator, such as an unpunctuated caption,
    is long enough to be windowed. Windowing keeps every token, where the
    clamp this replaced discarded everything past the limit. A window ends
    before the last word-start token ("\u2581") in its range, so no word is cut
    in two unless one word is longer than the whole window.
    """
    token_ids: list[int] = tokenizer(sentence, add_special_tokens=False)["input_ids"]
    if len(token_ids) <= max_tokens:
        return [sentence]
    pieces: list[str] = tokenizer.convert_ids_to_tokens(token_ids)
    windows: list[str] = []
    start = 0
    while start < len(token_ids):
        end = min(start + max_tokens, len(token_ids))
        if end < len(token_ids):
            word_start = next(
                (i for i in range(end, start, -1) if pieces[i].startswith("\u2581")),
                None,
            )
            if word_start is not None:
                end = word_start
        windows.append(tokenizer.decode(token_ids[start:end], skip_special_tokens=True))
        start = end
    return windows


def translate_to_english(text: str, src_lang: str) -> str | None:
    """Translate text from src_lang to English, one sentence at a time.

    NLLB-200 is trained on single sentences. Given a multi-sentence passage
    it drops sentences, invents names and loops on a clause, and the English
    NER that runs on the result then stores the invented names as entities.
    Measured on a BBC Hindi article on 2026-11-16: the whole 480-token
    passage lost its headline and named two politicians who do not exist,
    and passages packed to 128 or 256 tokens still dropped sentences. One
    sentence per segment translated every sentence and every name, and
    produced about twice the English, in about 1.3x the wall time. So each
    sentence is its own segment, all segments go in one batched call, and
    the translations are rejoined paragraph by paragraph. See
    .agents/skills/learned/references/nllb-multi-sentence-passage-hallucinates.md.

    Returns the translated string, or None if translation fails.
    Caller should fall back to clean_text on None.

    Args:
        text:     Source text (any supported language).
        src_lang: ISO 639-1 code from langdetect (e.g. "zh", "hi").

    Returns:
        English translation string, or None on failure.
    """
    nllb_src = _NLLB_SRC_CODES.get(src_lang)
    if nllb_src is None:
        log.warning(
            "translation.unsupported_language",
            lang=src_lang,
            fallback="skip_translation",
        )
        return None

    # A character budget bounds the CPU cost per item. It does NOT bound the
    # tokens in any one segment; the token windows below do that.
    paragraphs, dropped_chars = _within_char_budget(
        split_sentences(text), settings.translation_max_chars
    )
    if not paragraphs:
        log.info("translation.empty_text", lang=src_lang)
        return None
    if dropped_chars:
        # The English text, and every entity NER finds in it, covers only the
        # start of this item. Say so, or a missing entity has no explanation.
        log.info(
            "translation.text_truncated",
            lang=src_lang,
            kept_chars=sum(len(s) for sentences in paragraphs for s in sentences),
            dropped_chars=dropped_chars,
            max_chars=settings.translation_max_chars,
        )

    try:
        pipe = _get_pipeline()

        tokenizer = pipe.tokenizer
        if tokenizer is None:
            # Fail closed. The token windows are the only thing standing
            # between a dense-script input and the non-terminating generation
            # that wedged the analyst worker for 40 minutes. Translating
            # without them is worse than not translating.
            log.warning(
                "translation.no_tokenizer",
                lang=src_lang,
                model=settings.translation_model,
                reason="pipeline exposes no tokenizer, cannot bound segment tokens",
            )
            return None
        tokenizer.src_lang = nllb_src

        # Segments in reading order, each tagged with its paragraph index.
        segments: list[tuple[int, str]] = []
        windowed = 0
        for index, sentences in enumerate(paragraphs):
            for sentence in sentences:
                windows = _token_windows(sentence, tokenizer, settings.translation_max_input_tokens)
                windowed += len(windows) > 1
                segments.extend((index, window) for window in windows)
        if windowed:
            # Each window boundary is a cut inside a sentence, which the model
            # translates with less context than a whole sentence.
            log.info(
                "translation.sentences_windowed",
                lang=src_lang,
                sentences=windowed,
                max_input_tokens=settings.translation_max_input_tokens,
            )
        if len(segments) > settings.translation_max_segments:
            # Every segment is one generate call of up to translation_max_tokens.
            # Text split into hundreds of tiny sentences would otherwise cost
            # hundreds of calls and run past the job timeout.
            log.info(
                "translation.segments_capped",
                lang=src_lang,
                segments=len(segments),
                max_segments=settings.translation_max_segments,
            )
            segments = segments[: settings.translation_max_segments]
            paragraphs = paragraphs[: segments[-1][0] + 1]

        # A batch runs until its slowest segment is done, and every shorter
        # one is padded to it. Batching segments of similar length wastes
        # less: 99s against 111s unsorted on the 2026-11-16 Hindi article.
        # The translations are put back in reading order below.
        order = sorted(range(len(segments)), key=lambda i: len(segments[i][1]))
        sorted_results = pipe(
            [segments[i][1] for i in order],
            src_lang=nllb_src,
            tgt_lang=_NLLB_TGT_CODE,
            truncation=True,
            max_length=settings.translation_max_tokens,
            batch_size=settings.translation_batch_size,
        )
        if len(sorted_results) != len(segments):
            # zip would silently pair a sentence with another's translation.
            log.error(
                "translation.segment_count_mismatch",
                lang=src_lang,
                segments=len(segments),
                results=len(sorted_results),
            )
            return None
        results: list[Any] = [None] * len(segments)
        for position, result in zip(order, sorted_results, strict=True):
            results[position] = result

        translated_paragraphs: list[list[str]] = [[] for _ in paragraphs]
        for (index, _), result in zip(segments, results, strict=True):
            translated_paragraphs[index].append(result["translation_text"].strip())
        translated = "\n".join(" ".join(p) for p in translated_paragraphs)
        log.info(
            "translation.success",
            src_lang=src_lang,
            src_chars=sum(len(s) for _, s in segments),
            segments=len(segments),
            tgt_chars=len(translated),
            model=settings.translation_model,
        )
        return translated

    except Exception as exc:
        log.error(
            "translation.failed",
            lang=src_lang,
            model=settings.translation_model,
            device=settings.translation_device,
            error=str(exc)[:200],
        )
        return None
