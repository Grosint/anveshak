"""Unit tests for scraper PDF text extraction.

Tests:
  - read_pdf returns text from a PDF byte stream, within page and char bounds
  - Empty/corrupt PDF returns None
  - PDF text is cleaned (whitespace normalised)
  - fetch_pdf_document fetches + extracts in one step, through the guarded path

pytest.mark.unit - real PDFs are built in memory with PyMuPDF; no network.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


class TestReadPdf:
    """read_pdf extracts text from PDF bytes."""

    def test_returns_text_from_valid_pdf(self):
        """Valid PDF bytes → extracted text string."""
        from anveshak.scraper.pdf_extract import read_pdf

        result = read_pdf(_real_pdf("Intelligence report content here."))
        assert result is not None
        assert result.text == "Intelligence report content here."

    def test_empty_pdf_returns_none(self):
        """PDF with no text pages → None."""
        from anveshak.scraper.pdf_extract import read_pdf

        assert read_pdf(_real_pdf("")) is None

    def test_corrupt_pdf_returns_none(self):
        """Corrupt/invalid PDF bytes → None, no crash."""
        from anveshak.scraper.pdf_extract import read_pdf

        with patch("anveshak.scraper.pdf_extract.fitz") as mock_fitz:
            mock_fitz.open.side_effect = RuntimeError("corrupt PDF")

            result = read_pdf(b"not-a-pdf")
            assert result is None

    def test_multipage_text_concatenated(self):
        """Multiple pages → text concatenated with blank lines."""
        from anveshak.scraper.pdf_extract import read_pdf

        result = read_pdf(_real_pdf("Page one content.", "Page two content."))
        assert result is not None
        assert result.text == "Page one content.\n\nPage two content."


def _real_pdf(*pages: str, title: str = "") -> bytes:
    """A real PDF with one text page per argument, built with PyMuPDF."""
    import fitz

    doc = fitz.open()
    for text in pages:
        doc.new_page().insert_text((72, 72), text)
    doc.set_metadata({"title": title})
    data = doc.tobytes()
    doc.close()
    return data


class TestFetchPdfText:
    """fetch_pdf_document downloads a PDF through the guarded path and reads it."""

    @pytest.mark.asyncio
    async def test_reads_the_text_and_the_declared_title(self, serve_bytes):
        from anveshak.scraper.pdf_extract import PdfDocument, fetch_pdf_document

        body = _real_pdf("Page one of the circular.", "Page two.", title="RBI Circular 42")
        with serve_bytes(body):
            result = await fetch_pdf_document("https://example.com/report.pdf")

        assert result == PdfDocument(
            text="Page one of the circular.\n\nPage two.", title="RBI Circular 42"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "declared", ["", "   ", "untitled", "Microsoft Word - circular_42.docx", "scan0001.pdf"]
    )
    async def test_a_title_that_names_a_file_rather_than_the_document_is_dropped(
        self, serve_bytes, declared
    ):
        from anveshak.scraper.pdf_extract import fetch_pdf_document

        with serve_bytes(_real_pdf("Body text.", title=declared)):
            result = await fetch_pdf_document("https://example.com/report.pdf")

        assert result is not None
        assert result.title is None

    @pytest.mark.asyncio
    async def test_a_pdf_with_no_text_layer_reads_as_nothing(self, serve_bytes):
        from anveshak.scraper.pdf_extract import fetch_pdf_document

        with serve_bytes(_real_pdf("")):
            assert await fetch_pdf_document("https://example.com/scan.pdf") is None

    @pytest.mark.asyncio
    async def test_an_html_page_served_under_a_pdf_url_is_not_parsed(self, serve_bytes):
        """RBI answers a missing .pdf with a 200 HTML error page."""
        from anveshak.scraper import pdf_extract

        log = MagicMock()
        with (
            serve_bytes(b"<html><body>Sorry for your inconvenience.</body></html>"),
            patch.object(pdf_extract, "read_pdf") as extract,
            patch.object(pdf_extract, "log", new=log),
        ):
            result = await pdf_extract.fetch_pdf_document("https://example.com/report.pdf")

        assert result is None
        extract.assert_not_called()
        log.warning.assert_called_once()
        assert log.warning.call_args.args[0] == "scraper.pdf_not_pdf"

    @pytest.mark.asyncio
    async def test_the_fetch_takes_its_bounds_from_settings(self):
        from anveshak.scraper import pdf_extract
        from anveshak.scraper.settings import settings

        fetch = AsyncMock(return_value=None)
        with (
            patch.object(pdf_extract, "fetch_bytes", new=fetch),
            patch.object(settings, "scraper_request_timeout_s", 17),
            patch.object(settings, "scraper_max_redirects", 2),
        ):
            await pdf_extract.fetch_pdf_document("https://example.com/report.pdf")

        kwargs = fetch.call_args.kwargs
        assert kwargs["timeout"] == 17
        assert kwargs["max_redirects"] == 2
        assert kwargs["limit"] == pdf_extract._MAX_PDF_BYTES

    @pytest.mark.asyncio
    async def test_a_proxied_fetch_goes_through_the_proxy_and_its_guard(self):
        from anveshak.scraper import pdf_extract

        fetch = AsyncMock(return_value=None)
        guard = AsyncMock()
        with patch.object(pdf_extract, "fetch_bytes", new=fetch):
            await pdf_extract.fetch_pdf_document(
                "http://abc.onion/r.pdf", proxy="socks5://tor:9050", guard=guard, timeout=90
            )

        kwargs = fetch.call_args.kwargs
        assert kwargs["proxy"] == "socks5://tor:9050"
        assert kwargs["guard"] is guard
        assert kwargs["timeout"] == 90

    @pytest.mark.asyncio
    async def test_fetch_failure_returns_none(self, serve_error):
        import httpx
        from anveshak.scraper.pdf_extract import fetch_pdf_document

        with serve_error(httpx.ConnectError("network error")):
            assert await fetch_pdf_document("https://example.com/report.pdf") is None

    @pytest.mark.asyncio
    async def test_a_redirect_into_the_deployment_is_refused(self, serve_handler):
        """The PDF link is markup someone else wrote, so every hop is judged."""
        import httpx
        from anveshak.scraper.pdf_extract import fetch_pdf_document

        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(request.headers["host"])
            return httpx.Response(302, headers={"location": "http://ollama:11434/api/tags"})

        async def _resolve(hostname: str) -> list[str]:
            return ["172.28.0.9"] if hostname == "ollama" else ["93.184.216.34"]

        with serve_handler(handler):
            with patch("anveshak.net.url_safety._resolve_host", new=_resolve):
                result = await fetch_pdf_document("https://example.com/report.pdf")

        assert result is None
        assert requested == ["example.com"]


class TestPdfBounds:
    """A PDF is adversarial: a small file can inflate to any length of text."""

    def test_pages_past_the_page_bound_are_not_read(self):
        from anveshak.scraper.pdf_extract import read_pdf
        from anveshak.scraper.settings import settings

        with patch.object(settings, "scraper_pdf_max_pages", 2):
            result = read_pdf(_real_pdf("Page one.", "Page two.", "Page three."))

        assert result is not None
        assert result.text == "Page one.\n\nPage two."

    def test_text_stops_at_the_char_bound(self):
        from anveshak.scraper.pdf_extract import read_pdf
        from anveshak.scraper.settings import settings

        with patch.object(settings, "scraper_pdf_max_chars", 12):
            result = read_pdf(_real_pdf("Page one is long.", "Page two."))

        assert result is not None
        assert result.text == "Page one is "

    def test_a_long_declared_title_is_cut_to_the_title_bound(self):
        from anveshak.scraper.pdf_extract import _MAX_TITLE_CHARS, read_pdf

        result = read_pdf(_real_pdf("Body.", title="T" * (_MAX_TITLE_CHARS + 50)))

        assert result is not None
        assert result.title == "T" * _MAX_TITLE_CHARS

    def test_the_bounds_do_not_defeat_each_other(self):
        """Threshold invariant: a bound of zero would store nothing at all."""
        from anveshak.scraper.settings import settings

        assert settings.scraper_pdf_max_pages >= 1
        assert settings.scraper_pdf_max_chars >= settings.scraper_page_body_min_chars

    @pytest.mark.asyncio
    async def test_a_header_after_leading_junk_is_still_a_pdf(self, serve_bytes):
        """The PDF spec allows the header anywhere in the first 1024 bytes."""
        from anveshak.scraper.pdf_extract import fetch_pdf_document

        with serve_bytes(b"\r\n" * 10 + _real_pdf("Body text.")):
            result = await fetch_pdf_document("https://example.com/report.pdf")

        assert result is not None
        assert result.text == "Body text."

    @pytest.mark.asyncio
    async def test_a_download_past_its_budget_is_abandoned(self):
        import asyncio

        from anveshak.scraper import pdf_extract

        async def slow(*args, **kwargs):
            await asyncio.sleep(5)

        with patch.object(pdf_extract, "fetch_bytes", new=slow):
            result = await pdf_extract.fetch_pdf_document(
                "https://example.com/report.pdf", timeout=0.05
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_an_onion_pdf_with_no_proxy_is_refused_before_any_fetch(self):
        from anveshak.scraper import pdf_extract

        fetch = AsyncMock()
        with patch.object(pdf_extract, "fetch_bytes", new=fetch):
            result = await pdf_extract.fetch_pdf_document("http://abc.onion/r.pdf", proxy="")

        assert result is None
        fetch.assert_not_called()
