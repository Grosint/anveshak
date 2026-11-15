"""derive_content is the one place a scraped item's stored fields come from.

The scrape jobs and scripts/reextract_content.py both call it. Re-extracting in
place works only because the next poll derives the same content_hash from the
same page and deduplicates against the rewritten row.
"""

from __future__ import annotations

import pytest
from anveshak.scraper.clean import clean_extracted_text
from anveshak.scraper.derive import derive_content
from anveshak.scraper.normalise import compute_content_hash

pytestmark = pytest.mark.unit

BODY = (
    "Police probe into the Kaziranga collision that led to the death of 26 people has "
    "revealed that the owner of the minibus had removed a mandatory speed-limiting device."
)


def test_hash_is_of_the_raw_text() -> None:
    assert derive_content(BODY).content_hash == compute_content_hash(BODY)


def test_clean_text_is_the_cleaned_body() -> None:
    assert derive_content(BODY).clean_text == (clean_extracted_text(BODY) or BODY)


def test_declared_title_wins() -> None:
    assert derive_content(BODY, "Kaziranga crash").title == "Kaziranga crash"


def test_menu_label_title_falls_back_to_the_body() -> None:
    title = derive_content(BODY, "_Sections_").title
    assert title is not None
    assert title.startswith("Police probe into the Kaziranga collision")


def test_language_and_quality_are_set() -> None:
    derived = derive_content(BODY)
    assert derived.language == "en"
    assert derived.content_quality
    assert derived.quality_gate
