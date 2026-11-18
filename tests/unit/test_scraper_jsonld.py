"""A body hidden behind a registration wall is completed from the page's free JSON-LD.

The fixture is an Indian Express article as the scraper container rendered it
on 2026-11-18, trimmed to its head metadata, its JSON-LD and the article block.
On that render IE's script hid the rest of the article under a registration
wall, so trafilatura kept only the 686 characters above it. The page's own
NewsArticle JSON-LD carries the whole article and declares it free.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from anveshak.scraper import fetch as fetch_mod
from anveshak.scraper.derive import derive_content
from anveshak.scraper.fetch import extend_from_jsonld, extract_article
from anveshak.scraper.jsonld import free_article_body
from anveshak.scraper.metrics import scraper_body_extended_total
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "article_extraction"
    / "indianexpress_register_wall.html"
)
_NO_WALL_FIXTURE = _FIXTURE.with_name("indianexpress_no_wall.html")
_IE_URL = (
    "https://indianexpress.com/article/india/telangana-chhattisgarh-sammakka-sagar-"
    "godavari-river-project-revanth-reddy-vishnu-deo-sai-meeting-10967470/"
)
_IE_LAST_SENTENCE = (
    "affecting the five villages, and we have to take this into account,” an official said."
)


class TestRegistrationWall:
    def test_hidden_part_of_a_free_article_is_completed_from_jsonld(self):
        extracted = extract_article(_FIXTURE.read_text(encoding="utf-8"), _IE_URL)

        assert extracted.text is not None
        assert len(extracted.text) >= 2200
        assert extracted.text.startswith("Telangana Chief Minister A Revanth Reddy met")
        assert extracted.text.endswith(_IE_LAST_SENTENCE)
        assert extracted.body_extension == "jsonld_free"

    def test_paragraph_breaks_of_the_seen_part_are_kept(self):
        extracted = extract_article(_FIXTURE.read_text(encoding="utf-8"), _IE_URL)

        assert extracted.text is not None
        lines = extracted.text.split("\n")
        assert lines[1].startswith("During the meeting at Sai’s official residence")
        assert len(lines) == 3

    def test_paid_declaration_keeps_the_text_above_the_wall(self):
        html = _FIXTURE.read_text(encoding="utf-8").replace(
            '"isAccessibleForFree":"True"', '"isAccessibleForFree":"False"'
        )
        extracted = extract_article(html, _IE_URL)

        assert extracted.body_extension is None
        assert extracted.text is not None
        assert len(extracted.text) == 686

    def test_body_that_does_not_continue_the_text_is_ignored_and_logged(self):
        html = _FIXTURE.read_text(encoding="utf-8").replace(
            '"articleBody":"Telangana Chief', '"articleBody":"Andhra Chief'
        )
        with capture_logs() as logs:
            extracted = extract_article(html, _IE_URL)

        assert extracted.body_extension is None
        assert extracted.text is not None
        assert len(extracted.text) == 686
        assert "scraper.jsonld_body_not_used" in [e["event"] for e in logs]
        assert "scraper.body_extended_from_jsonld" not in [e["event"] for e in logs]

    def test_walled_render_stores_the_same_hash_as_an_unwalled_render(self):
        """Rule 3: the same article, rendered with and without the wall, dedups."""
        walled = extract_article(_FIXTURE.read_text(encoding="utf-8"), _IE_URL)
        unwalled = extract_article(_NO_WALL_FIXTURE.read_text(encoding="utf-8"), _IE_URL)

        assert unwalled.body_extension is None
        assert walled.text is not None and unwalled.text is not None
        assert derive_content(walled.text).content_hash == (
            derive_content(unwalled.text).content_hash
        )

    def test_extension_is_counted(self):
        before = scraper_body_extended_total._value.get()
        extract_article(_FIXTURE.read_text(encoding="utf-8"), _IE_URL)

        assert scraper_body_extended_total._value.get() == before + 1

    def test_an_error_while_extending_keeps_the_extracted_text(self):
        with (
            patch.object(fetch_mod, "free_article_body", side_effect=RuntimeError("boom")),
            capture_logs() as logs,
        ):
            extracted = extract_article(_FIXTURE.read_text(encoding="utf-8"), _IE_URL)

        assert extracted.text is not None and len(extracted.text) == 686
        assert extracted.body_extension is None
        assert "scraper.jsonld_extension_failed" in [e["event"] for e in logs]

    def test_extension_is_logged(self):
        with capture_logs() as logs:
            extract_article(_FIXTURE.read_text(encoding="utf-8"), _IE_URL)

        (event,) = [e for e in logs if e["event"] == "scraper.body_extended_from_jsonld"]
        assert event["extracted_chars"] == 686
        assert event["final_chars"] >= 2200


_PAGE_URL = "https://news.example/story/river-project-123/"
_OPENING = (
    "The chief minister met his counterpart on Tuesday to discuss a clearance for the "
    "river project, which would allow full storage in the barrage."
)
_SEEN = "During the meeting, the two agreed to continue talks and to complete three surveys."
_HIDDEN = (
    "Officials said the surveys would map the land that a full reservoir could submerge. "
    "Public hearings will be held in five villages along the river before any decision. "
    "In the rare case of floods, about 250 hectares may be submerged, an official said."
)
_FULL_BODY = f"{_OPENING} {_SEEN} {_HIDDEN}"


def _article_node(body: str = _FULL_BODY, **extra: object) -> dict:
    node: dict = {
        "@type": "NewsArticle",
        "url": _PAGE_URL,
        "headline": "A river project",
        "articleBody": body,
        "isAccessibleForFree": "True",
    }
    node.update(extra)
    return {k: v for k, v in node.items() if v is not None}


_SEEN_TEXT = f"{_OPENING}\n{_SEEN}"


def _page(*nodes: object) -> str:
    scripts = "".join(
        f'<script type="application/ld+json">{json.dumps(node)}</script>' for node in nodes
    )
    return f"<html><head>{scripts}</head><body></body></html>"


class TestFreeDeclaration:
    @pytest.mark.parametrize("flag", ["True", "true", True])
    def test_explicit_true_is_free(self, flag):
        body = free_article_body(_page(_article_node(isAccessibleForFree=flag)), _PAGE_URL)

        assert body == _FULL_BODY

    @pytest.mark.parametrize("flag", [False, "False", "false", None, "yes", 1])
    def test_anything_but_explicit_true_is_not_free(self, flag):
        assert free_article_body(_page(_article_node(isAccessibleForFree=flag)), _PAGE_URL) is None

    def test_paid_page_with_dateline_and_related_cards_is_not_free(self):
        # The Hindu's shape: a dateline before the opening, related-story
        # cards appended, and the article declared paid.
        body = f"KATHMANDU {_OPENING} {_SEEN} {_HIDDEN} Related stories: Floods hit the valley"
        page = _page(_article_node(body=body, isAccessibleForFree=False))

        assert free_article_body(page, _PAGE_URL) is None


class TestWhichNode:
    def test_node_for_another_url_is_ignored(self):
        related = _article_node(url="https://news.example/story/another-456/")
        body = free_article_body(_page(related), _PAGE_URL)

        assert body is None

    def test_node_named_by_main_entity_of_page_is_used(self):
        node = _article_node(url=None, mainEntityOfPage={"@type": "WebPage", "@id": _PAGE_URL})
        body = free_article_body(
            _page(node), "HTTPS://NEWS.EXAMPLE/story/river-project-123#comments"
        )

        assert body is not None

    def test_page_node_is_found_among_related_nodes_in_a_graph(self):
        related = _article_node(url="https://news.example/story/another-456/")
        graph = {"@context": "https://schema.org", "@graph": [related, _article_node()]}
        body = free_article_body(_page(graph), _PAGE_URL)

        assert body is not None

    def test_single_node_naming_no_url_is_used(self):
        body = free_article_body(_page(_article_node(url=None)), _PAGE_URL)

        assert body is not None

    def test_two_nodes_naming_no_url_are_ambiguous(self):
        other = _article_node(url=None, articleBody=f"{_OPENING} Something else entirely.")
        body = free_article_body(_page(_article_node(url=None), other), _PAGE_URL)

        assert body is None

    def test_related_story_on_the_same_path_with_another_query_is_ignored(self):
        related = _article_node(url=_PAGE_URL + "?id=456")

        assert free_article_body(_page(related), _PAGE_URL) is None

    @pytest.mark.parametrize(
        "query", ["?ref=myie_ReadNext_article_1", "?utm_source=rss&utm_medium=feed"]
    )
    def test_tracking_query_on_the_page_url_still_matches(self, query):
        assert free_article_body(_page(_article_node()), _PAGE_URL.rstrip("/") + query) is not None

    def test_live_blog_nested_in_an_article_vetoes(self):
        node = _article_node(hasPart={"@type": "LiveBlogPosting", "liveBlogUpdate": []})

        assert free_article_body(_page(node), _PAGE_URL) is None

    def test_live_blog_listed_after_the_article_cap_vetoes(self):
        related = [_article_node(url=f"https://news.example/story/r-{i}/") for i in range(40)]
        live = {"@type": "LiveBlogPosting", "liveBlogUpdate": []}

        assert (
            free_article_body(_page({"@graph": [_article_node(), *related, live]}), _PAGE_URL)
            is None
        )

    def test_node_naming_a_fragment_of_the_page_is_ignored(self):
        post = _article_node(url=_PAGE_URL + "#update-7")

        assert free_article_body(_page(post), _PAGE_URL) is None

    @pytest.mark.parametrize("bad", ["http://[bad", "https://[::1", "javascript:alert(1)"])
    def test_url_that_does_not_parse_is_not_raised(self, bad):
        assert free_article_body(_page(_article_node(url=bad)), _PAGE_URL) is None
        # The page itself still reads as its article.
        assert (
            extract_article(
                _FIXTURE.read_text(encoding="utf-8").replace(
                    '"isAccessibleForFree"', f'"url":"{bad}","isAccessibleForFree"', 1
                ),
                _IE_URL,
            ).text
            is not None
        )

    def test_no_page_article_is_logged(self):
        related = _article_node(url="https://news.example/story/another-456/")
        with capture_logs() as logs:
            free_article_body(_page(related), _PAGE_URL)

        assert "jsonld.no_page_article" in [e["event"] for e in logs]

    def test_section_marked_paid_makes_the_article_not_free(self):
        node = _article_node(
            hasPart=[{"@type": "WebPageElement", "isAccessibleForFree": False, "cssSelector": ".x"}]
        )

        assert free_article_body(_page(node), _PAGE_URL) is None

    def test_page_that_is_a_live_blog_is_never_read_as_one_article(self):
        live = {"@type": "LiveBlogPosting", "url": _PAGE_URL, "liveBlogUpdate": []}

        assert free_article_body(_page(_article_node(), live), _PAGE_URL) is None

    def test_live_blog_posts_are_never_used(self):
        live = {
            "@type": "LiveBlogPosting",
            "url": _PAGE_URL,
            "isAccessibleForFree": True,
            "liveBlogUpdate": [_article_node()],
        }
        body = free_article_body(_page(live), _PAGE_URL)

        assert body is None


class TestContinuation:
    def test_hidden_remainder_is_appended_after_the_seen_paragraphs(self):
        assert extend_from_jsonld(_SEEN_TEXT, _FULL_BODY)[0] == f"{_SEEN_TEXT}\n{_HIDDEN}"

    def test_whitespace_differences_do_not_matter(self):
        body = _FULL_BODY.replace(" the ", "\xa0the  ")
        extended = extend_from_jsonld(_SEEN_TEXT, body)[0]

        assert extended is not None
        assert extended.startswith(_SEEN_TEXT + "\n")

    def test_body_without_the_extracted_opening_is_not_used(self):
        body = "An unrelated story. " * 10 + _HIDDEN

        assert extend_from_jsonld(_SEEN_TEXT, body)[0] is None

    def test_opening_far_into_the_body_is_not_used(self):
        body = "Related: " + "another story " * 30 + _FULL_BODY

        assert extend_from_jsonld(_SEEN_TEXT, body)[0] is None

    def test_body_only_a_little_longer_keeps_the_text(self):
        body = f"{_OPENING} {_SEEN} " + "x" * 150

        assert extend_from_jsonld(_SEEN_TEXT, body)[0] is None

    def test_trailing_paragraphs_not_in_the_body_are_dropped(self):
        text = f"{_SEEN_TEXT}\nAdvertisement\nSubscribe to our newsletter."

        assert extend_from_jsonld(text, _FULL_BODY)[0] == f"{_SEEN_TEXT}\n{_HIDDEN}"

    def test_three_trailing_paragraphs_not_in_the_body_are_not_a_continuation(self):
        text = f"{_SEEN_TEXT}\nOne aside.\nTwo asides.\nThree asides."

        assert extend_from_jsonld(text, _FULL_BODY)[0] is None

    def test_middle_paragraph_not_in_the_body_is_not_a_continuation(self):
        text = f"{_OPENING}\nAn aside the body does not carry.\n{_SEEN}\nOne.\nTwo."

        assert extend_from_jsonld(text, _FULL_BODY)[0] is None

    def test_paragraphs_must_occur_in_the_body_in_order(self):
        reordered = f"{_OPENING} {_HIDDEN} {_SEEN} " + "More hidden text. " * 20

        assert extend_from_jsonld(_SEEN_TEXT, f"{_OPENING} {_SEEN} {_HIDDEN} " * 2)[0] is not None
        # _SEEN is in the body, but after text the page did not show first.
        assert extend_from_jsonld(_SEEN_TEXT, reordered)[0] is None

    def test_short_paragraph_far_down_the_body_does_not_skip_the_text_between(self):
        # A byline that recurs at the end of the body must not swallow the
        # hidden passage between.
        text = f"{_SEEN_TEXT}\nPTI"
        body = f"{_FULL_BODY} " + "Further hidden reporting. " * 20 + "PTI"

        extended = extend_from_jsonld(text, body)[0]

        assert extended is not None
        assert extended == f"{_SEEN_TEXT}\n{_HIDDEN} " + ("Further hidden reporting. " * 20) + "PTI"

    def test_a_dateline_alone_is_too_little_to_match(self):
        assert (
            extend_from_jsonld("Express News Service", f"Express News Service {_FULL_BODY}")[0]
            is None
        )

    def test_opening_must_start_at_a_word(self):
        assert extend_from_jsonld(_SEEN_TEXT, f"Pre{_FULL_BODY}")[0] is None

    def test_dateline_before_the_opening_is_allowed(self):
        extended = extend_from_jsonld(_SEEN_TEXT, f"Kathmandu: {_FULL_BODY}")[0]

        assert extended == f"{_SEEN_TEXT}\n{_HIDDEN}"


class TestBounds:
    def test_body_is_cut_to_the_bound(self):
        body = _FULL_BODY + " word" * 40_000
        cut = free_article_body(_page(_article_node(body=body)), _PAGE_URL)

        assert cut is not None
        assert cut.startswith(_FULL_BODY)
        assert len(cut) <= 64 * 1024

    def test_too_many_scripts_are_capped(self):
        decoys = [{"@type": "WebSite"}] * 40
        page = _page(*decoys, _article_node())
        with capture_logs() as logs:
            # The article node is the 41st script, past the 32-script cap.
            assert free_article_body(page, _PAGE_URL) is None
        assert "jsonld.script_cap_reached" in [e["event"] for e in logs]

    def test_total_jsonld_is_capped(self):
        filler = {"@type": "WebSite", "description": "x" * (3 * 1024 * 1024)}
        page = _page(filler, filler, filler, _article_node())
        with capture_logs() as logs:
            assert free_article_body(page, _PAGE_URL) is None
        assert "jsonld.total_cap_reached" in [e["event"] for e in logs]

    def test_article_nodes_are_capped(self):
        related = [_article_node(url=f"https://news.example/story/r-{i}/") for i in range(40)]
        with capture_logs() as logs:
            assert (
                free_article_body(_page({"@graph": [*related, _article_node()]}), _PAGE_URL) is None
            )
        assert "jsonld.article_cap_reached" in [e["event"] for e in logs]

    def test_oversized_script_is_skipped(self):
        big = _article_node(body=_FULL_BODY + " x" * (2 * 1024 * 1024 + 1))
        assert free_article_body(_page(big), _PAGE_URL) is None

    def test_deep_nesting_is_bounded_not_raised(self):
        nested: object = _article_node()
        for _ in range(20):
            nested = {"@type": "WebPage", "hasPart": nested}
        with capture_logs() as logs:
            assert free_article_body(_page(nested), _PAGE_URL) is None
        assert "jsonld.too_deep" in [e["event"] for e in logs]

    def test_unparseable_nesting_is_skipped_not_raised(self):
        nested = "[" * 200_000 + "]" * 200_000
        page = (
            f'<html><head><script type="application/ld+json">{nested}</script>'
            f"</head><body>isAccessibleForFree</body></html>"
        )
        assert free_article_body(page, _PAGE_URL) is None


class TestFetchPaths:
    """The flag reaches FetchedArticle on every path that extracts with trafilatura."""

    @pytest.fixture(autouse=True)
    def _allow_address(self):
        async def allow(url: str):
            return SimpleNamespace(url=url)

        with patch.object(fetch_mod, "guard_for", return_value=allow):
            yield

    async def test_browser_path(self):
        result = SimpleNamespace(
            success=True,
            html=_FIXTURE.read_text(encoding="utf-8"),
            markdown=SimpleNamespace(raw_markdown="", fit_markdown=None),
        )
        crawler = SimpleNamespace(arun=AsyncMock(return_value=result))

        article = await fetch_mod.fetch_article_with_crawler(_IE_URL, crawler)

        assert article.body_extension == "jsonld_free"
        assert article.text is not None and article.text.endswith(_IE_LAST_SENTENCE)

    async def test_httpx_path(self):
        html = _FIXTURE.read_text(encoding="utf-8")
        with patch.object(fetch_mod, "fetch_text", new_callable=AsyncMock, return_value=html):
            article = await fetch_mod.fetch_article_over_httpx(_IE_URL)

        assert article.body_extension == "jsonld_free"

    async def test_pruned_markdown_is_never_marked_extended(self):
        result = SimpleNamespace(
            success=True,
            html="<html><body></body></html>",
            markdown=SimpleNamespace(raw_markdown="", fit_markdown="A pruned body. " * 10),
        )
        crawler = SimpleNamespace(arun=AsyncMock(return_value=result))

        article = await fetch_mod.fetch_article_with_crawler(_IE_URL, crawler)

        assert article.text is not None
        assert article.body_extension is None
