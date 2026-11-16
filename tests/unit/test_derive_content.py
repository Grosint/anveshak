"""derive_content is the one place a scraped item's stored fields come from.

The scrape jobs and scripts/reextract_content.py both call it. Re-extracting in
place works only because the next poll derives the same content_hash from the
same page and deduplicates against the rewritten row.
"""

from __future__ import annotations

import pytest
from anveshak.quality import ContentOrigin, classify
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


def test_verdict_is_the_scraped_page_verdict_of_the_cleaned_text() -> None:
    """The scraper classifies as a scraped page, so the ratio rule applies."""
    # Markdown images the cleaner strips whole, so the clean text is a sliver.
    page = ("![](https://example.com/" + "p" * 200 + ".png)\n") * 50 + BODY
    derived = derive_content(page)
    expected = classify(page, derived.clean_text, origin=ContentOrigin.SCRAPED_PAGE)
    assert (derived.content_quality, derived.quality_gate, derived.quality_ruleset) == (
        expected.quality,
        expected.gate,
        expected.ruleset,
    )
    assert derived.quality_gate == "ratio"


def test_nav_only_page_is_low_quality() -> None:
    raw = (
        "arrow-down comments printer search bell top-nav right-arrow "
        "left-arrow arrow-down\n"
        "menu close hamburger search user account cart\n"
        "share facebook twitter whatsapp telegram\n"
    )
    assert derive_content(raw).content_quality == "low_quality"


def test_nav_prefix_is_stripped_before_the_verdict() -> None:
    raw = (
        "arrow-down comments printer search bell top-nav right-arrow "
        "left-arrow arrow-down , Why Reservation For Their Children?: "
        "Supreme Court"
    )
    assert "arrow-down" not in derive_content(raw).clean_text
