"""The stored fields of a content item, derived from its text in one place.

Every path that writes a scraped item computes these the same way: the scrape
jobs, and scripts/reextract_content.py rewriting rows in place. That sameness is
load-bearing. Re-extraction keeps a row instead of inserting a new one only
because the next poll computes the same content_hash from the same page.
"""

from __future__ import annotations

from dataclasses import dataclass

from anveshak.quality import ContentOrigin, classify

from .clean import (
    clean_extracted_text,
    compute_clean_hash,
    extract_title,
    usable_title,
)
from .lang import detect_language
from .normalise import compute_content_hash


@dataclass(frozen=True)
class DerivedContent:
    """The fields of a content_items row that follow from its raw text."""

    raw_text: str
    clean_text: str
    content_hash: str
    clean_hash: str
    title: str | None
    content_quality: str
    quality_gate: str
    quality_ruleset: str
    language: str | None


def derive_content(raw_text: str, declared_title: str | None = None) -> DerivedContent:
    """Derive a row's fields from its raw text and the title its source declared.

    declared_title is the headline from the feed or the page metadata. A title
    guessed from the first line of the body is the fallback, because that line
    is as often a menu label as a headline.
    """
    effective_clean = clean_extracted_text(raw_text) or raw_text
    verdict = classify(raw_text, effective_clean, origin=ContentOrigin.SCRAPED_PAGE)
    return DerivedContent(
        raw_text=raw_text,
        clean_text=effective_clean,
        content_hash=compute_content_hash(raw_text),
        clean_hash=compute_clean_hash(effective_clean),
        title=usable_title(declared_title) or extract_title(effective_clean),
        content_quality=verdict.quality,
        quality_gate=verdict.gate,
        quality_ruleset=verdict.ruleset,
        language=detect_language(effective_clean),
    )
