"""Article extraction on real pages: the story, not the site around it.

The fixtures are pages Crawl4AI rendered inside the scraper container, trimmed
of scripts, styles and inline images. Extraction on each trimmed page was
checked to match extraction on the page as rendered.

These pin the bug that kept signals from firing: storing Crawl4AI raw_markdown
put menus, share buttons and footers into clean_text, so embeddings encoded the
site layout and every cluster held one outlet. The Hindu's account menu also
made its real article read as a paywall, leaving only the RSS summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from anveshak.scraper.clean import clean_extracted_text, extract_title, usable_title
from anveshak.scraper.fetch import FetchedArticle, extract_article
from anveshak.scraper.rss import body_from_article
from bs4 import BeautifulSoup

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction"

# Text every outlet's chrome carries and no story does.
_GENERIC_CLUTTER = (
    "_Sections_",
    "arrow-down top-nav",
    "Subscribe now",
    "You are logged in",
    "Install Now",
)


@dataclass(frozen=True)
class Page:
    fixture: str
    url: str
    title: str
    first: str
    last: str
    # Text present on the rendered page but outside the story.
    clutter: tuple[str, ...]


PAGES = (
    Page(
        fixture="ie_kaziranga.html",
        url="https://indianexpress.com/article/india/kaziranga-crash-assam-police-speed-limiter-removed-10963430/",
        title="Kaziranga crash: Speed limiter removed to make more trips, police find",
        first="Police probe into the Kaziranga collision that led to the death of 26 people",
        last="Strict measures will be enforced to ensure such tragedies are not repeated",
        clutter=("Trending", "Advertisement", "Follow Us", "ePaper"),
    ),
    Page(
        fixture="ndtv_kaziranga.html",
        url="https://www.ndtv.com/india-news/assams-kaziranga-crash-vehicle-owner-arrested-overspeeding-record-under-scanner-12329184",
        title="Kaziranga Crash Vehicle Owner Arrested, Overspeeding Record Under Scanner",
        first="Police have found multiple instances of alleged overspeeding",
        last="investigators are examining whether violations of safety regulations",
        clutter=("Trending", "Live TV", "Follow Us", "Track Latest News Live on NDTV.com"),
    ),
    Page(
        fixture="hindu_kaziranga.html",
        url="https://www.thehindu.com/news/national/assam/owner-of-minibus-in-assam-accident-that-killed-26-arrested/article71704816.ece",
        title="Owner of minibus in Assam accident that killed 26 arrested",
        first="The police arrested the owner of the minibus involved in the fatal accident",
        last="the driver could have lost control of the vehicle",
        clutter=("active subscription", "Subscribed with another email", "e-Paper"),
    ),
    Page(
        fixture="bbc_hindi_border.html",
        url="https://www.bbc.com/hindi/articles/cw4gnrnz7pr4o",
        title=("भारत-बांग्लादेश सीमा पर पांच दिनों से नो-मैन्स लैंड में फंसी है महिला, कोई देश अपनाने को तैयार नहीं"),
        first="भारत-बांग्लादेश सीमा पर पांच दिनों से नो-मैन्स लैंड में फंसी है महिला",
        last="बीबीसी के लिए कलेक्टिव न्यूज़रूम की ओर से प्रकाशित",
        clutter=("सामग्री को स्किप करें", "निजता की नीति", "इस्तेमाल की शर्तें"),
    ),
    Page(
        fixture="ie_kishtwar.html",
        url="https://indianexpress.com/article/india/kishtwar-killings-spo-killed-jammu-concerns-over-deployment-10963429/",
        title="SPO killed in Jammu had raised concerns over deployment, locals tell police",
        first="Special Police Officer (SPO) Bobby Chand",
        last="but I have not seen such incompetence so far",
        clutter=("Trending", "Advertisement", "Follow Us", "ePaper"),
    ),
    Page(
        fixture="ie_mahadev.html",
        url="https://indianexpress.com/article/india/mahadev-betting-empire-proceeds-crime-92000-crore-app-still-running-ed-saurabh-chandrakar-10963725/",
        title="Mahadev betting app proceeds of crime hit Rs 92,000 crore, app still running: ED",
        first="The proceeds of crime in the Mahadev betting app case have risen exponentially",
        last="professional Hawala operators in Mumbai and Gujarat to send the money abroad",
        clutter=("Trending", "Advertisement", "Follow Us", "ePaper"),
    ),
)


def _html(page: Page) -> str:
    return (FIXTURES / page.fixture).read_text(encoding="utf-8")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.fixture)
class TestExtractArticleOnRealPages:
    def test_text_spans_the_story(self, page: Page) -> None:
        text = extract_article(_html(page), page.url).text
        assert text is not None
        assert text.startswith(page.first)
        assert page.last in text[-400:]

    def test_text_carries_no_site_chrome(self, page: Page) -> None:
        text = extract_article(_html(page), page.url).text or ""
        for marker in _GENERIC_CLUTTER + page.clutter:
            assert marker not in text, marker

    def test_clutter_markers_are_on_the_rendered_page(self, page: Page) -> None:
        # Without this, the test above would pass on markers no page carries.
        rendered = BeautifulSoup(_html(page), "lxml").get_text("\n")
        missing = [m for m in page.clutter if m not in rendered]
        # NDTV's trailer is a script-injected line the trimmed page lacks.
        assert missing in ([], ["Track Latest News Live on NDTV.com"])

    def test_title_is_the_headline(self, page: Page) -> None:
        assert extract_article(_html(page), page.url).title == page.title

    def test_second_cleaning_pass_keeps_the_story(self, page: Page) -> None:
        text = extract_article(_html(page), page.url).text or ""
        cleaned = clean_extracted_text(text)
        assert len(cleaned) >= 0.95 * len(text)
        assert page.first in cleaned


class TestTheHinduIsNotAPaywall:
    """The Hindu's account menu made the whole rendered page read as a paywall."""

    PAGE = next(p for p in PAGES if p.fixture == "hindu_kaziranga.html")

    def test_rendered_page_text_reads_as_paywall(self) -> None:
        from anveshak.scraper.clean import is_paywall_page

        # Pins the original failure, so the next test is a real regression test.
        rendered = BeautifulSoup(_html(self.PAGE), "lxml").get_text("\n")
        assert is_paywall_page(rendered)

    def test_extracted_body_is_accepted(self) -> None:
        extracted = extract_article(_html(self.PAGE), self.PAGE.url)
        article = FetchedArticle(text=extracted.text, html=None, title=extracted.title)
        body = body_from_article(article, self.PAGE.url)
        assert body is not None
        assert len(body) > 1000


class TestExtractArticleEdgeCases:
    def test_empty_document(self) -> None:
        extracted = extract_article("", "https://example.com/a")
        assert extracted.text is None
        assert extracted.title is None

    def test_garbage_document_does_not_raise(self) -> None:
        extracted = extract_article("<<<>>>\x00not html", "https://example.com/a")
        assert extracted.title is None
        assert extracted.text is None or len(extracted.text) < 50

    def test_site_name_suffix_is_kept_when_it_is_the_whole_title(self) -> None:
        html = (
            "<html><head><title>The Hindu</title>"
            '<meta property="og:site_name" content="The Hindu"></head>'
            "<body><p>x</p></body></html>"
        )
        assert extract_article(html, "https://example.com/a").title == "The Hindu"


class TestTitleRejectsMenuText:
    def test_markup_wrapped_menu_label_is_not_a_title(self) -> None:
        text = "_Sections_\nPolice probe into the Kaziranga collision found a removed limiter."
        assert extract_title(text) == (
            "Police probe into the Kaziranga collision found a removed limiter."
        )

    def test_line_with_no_letters_is_not_a_title(self) -> None:
        text = "**__ ## __**\n2026 - 11 - 15\nOwner of minibus in Assam accident arrested"
        assert extract_title(text) == "Owner of minibus in Assam accident arrested"

    def test_nav_line_is_not_a_title(self) -> None:
        text = "Home India World Business Sports Entertainment Opinion\nA real headline here."
        assert extract_title(text) == "A real headline here."

    def test_only_menu_text_yields_none(self) -> None:
        assert extract_title("_Sections_") is None

    @pytest.mark.parametrize(
        "candidate",
        ["_Sections_", "", "   ", "**", "## __ ##"],
    )
    def test_usable_title_rejects(self, candidate: str) -> None:
        assert usable_title(candidate) is None

    def test_usable_title_accepts_and_strips(self) -> None:
        assert usable_title("  Kaziranga crash: limiter removed  ") == (
            "Kaziranga crash: limiter removed"
        )

    def test_usable_title_accepts_title_case_headline(self) -> None:
        # NDTV writes headlines in Title Case, which the body nav-line test
        # would read as a menu. A declared title is not judged by that test.
        headline = "Amit Shah Interacts With IPS Trainees, Interaction Focuses On National Security"
        assert usable_title(headline) == headline

    def test_every_fixture_headline_is_usable(self) -> None:
        for page in PAGES:
            assert usable_title(page.title) == page.title, page.fixture

    def test_usable_title_accepts_devanagari(self) -> None:
        assert usable_title("नो-मैन्स लैंड में फंसी महिला") == "नो-मैन्स लैंड में फंसी महिला"
