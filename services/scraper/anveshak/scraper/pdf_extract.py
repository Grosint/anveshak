"""PDF text extraction for the scraper service.

Uses PyMuPDF (fitz) to extract text from downloaded PDF files.
fetch_article routes a PDF URL here instead of to the browser, so a PDF is
inserted as a content_item just like web page text.

A PDF is adversarial input twice over: its size is the server's to choose, and
a small compressed file can inflate to any amount of text. The download is
bounded in bytes and time, and the parse in pages and characters.

AGENTS.md rule 6: timeouts and extraction bounds come from settings.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import structlog
from anveshak.net.safe_fetch import Guard, fetch_bytes

from .settings import settings

log = structlog.get_logger(__name__)

# A PDF is served by whoever the scraped page linked to, so its size is theirs
# to choose and ours to bound. Measured after decompression.
_MAX_PDF_BYTES = 32 * 1024 * 1024

# The PDF header. The spec lets it sit anywhere in the first 1024 bytes. A .pdf
# URL answered with an HTML error or paywall page has none, and is refused
# rather than handed to the parser.
_PDF_MAGIC = b"%PDF-"
_PDF_MAGIC_WINDOW = 1024

# A declared title is metadata the PDF's author wrote, so its length is bounded
# like any other field read from adversarial input.
_MAX_TITLE_CHARS = 512

# A declared title that names the file or the authoring tool rather than the
# document, as exported PDFs often carry. Such a title is dropped, and the
# writer falls back to the first line of the body.
_FILE_TITLE = re.compile(
    r"^(untitled|microsoft (word|powerpoint|excel) - .*)$|\.(pdf|docx?|pptx?|xlsx?|odt|rtf)$",
    re.IGNORECASE,
)

_PAGE_SEPARATOR = "\n\n"

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None  # type: ignore[assignment]
    log.info("scraper.pymupdf_not_installed", hint="pip install pymupdf to enable PDF extraction")


@dataclass(frozen=True)
class PdfDocument:
    """The text read out of one PDF, and the title its metadata declares.

    title is None when the PDF declares none, or declares a file name.
    """

    text: str
    title: Optional[str]


def _document_title(metadata: Optional[dict]) -> Optional[str]:
    """The title a PDF's metadata declares, or None when it names no document."""
    title = (metadata or {}).get("title")
    if not isinstance(title, str):
        return None
    title = " ".join(title.split())[:_MAX_TITLE_CHARS]
    if not title or _FILE_TITLE.search(title):
        return None
    return title


def read_pdf(pdf_bytes: bytes) -> Optional[PdfDocument]:
    """Read text and title from PDF bytes.

    Returns the text of each page, joined by blank lines, up to
    scraper_pdf_max_pages pages and scraper_pdf_max_chars characters. Reading
    stops at whichever bound is met first, and a bounded read is logged.
    Returns None if extraction fails or the PDF has no text layer (a scan, for
    example).
    """
    if fitz is None:
        log.warning("scraper.pdf_extract_unavailable", hint="pymupdf not installed")
        return None

    max_pages = settings.scraper_pdf_max_pages
    max_chars = settings.scraper_pdf_max_chars
    try:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            pages: list[str] = []
            used = 0
            for index in range(doc.page_count):
                if index >= max_pages or used >= max_chars:
                    log.info(
                        "scraper.pdf_truncated",
                        pages_read=index,
                        pages_total=doc.page_count,
                        chars_read=used,
                        max_pages=max_pages,
                        max_chars=max_chars,
                    )
                    break
                page = doc.load_page(index)
                # get_text() returns str, list or dict depending on the option
                # arg. With no arg it is str, but narrow rather than assume.
                text = page.get_text()
                if not isinstance(text, str) or not text.strip():
                    continue
                if pages:
                    used += len(_PAGE_SEPARATOR)
                text = text.strip()[: max(max_chars - used, 0)]
                pages.append(text)
                used += len(text)
            title = _document_title(doc.metadata)
    except Exception as exc:
        log.warning("scraper.pdf_extract_failed", error=str(exc))
        return None

    body = _PAGE_SEPARATOR.join(pages)[:max_chars]
    if not body.strip():
        return None
    return PdfDocument(text=body, title=title)


def _is_onion(url: str) -> bool:
    return (urlparse(url).hostname or "").endswith(".onion")


async def fetch_pdf_document(
    url: str,
    *,
    timeout: Optional[float] = None,
    guard: Optional[Guard] = None,
    proxy: Optional[str] = None,
) -> Optional[PdfDocument]:
    """Download a PDF through the guarded path and read its text and title.

    The URL is a link found in scraped markup, so the destination is validated
    at every redirect hop and the document is bounded rather than buffered
    whole. A body that is not a PDF is refused before it reaches the parser,
    and the parse runs off the event loop because PyMuPDF is CPU-bound.

    timeout defaults to scraper_request_timeout_s and bounds the whole
    download, not only each read, so a server trickling bytes cannot hold the
    worker. guard and proxy are for a fetch routed through a proxy, which the
    caller's guard must suit. A .onion URL with no proxy is refused, since it
    would otherwise reach the clearnet resolver.

    Returns None on fetch failure, a body that is not a PDF, or a PDF with no
    text layer, such as a scan.
    """
    if not proxy and _is_onion(url):
        log.error("scraper.darkweb_fetch_refused", url=url, reason="no tor proxy configured")
        return None

    budget = timeout if timeout is not None else settings.scraper_request_timeout_s
    try:
        async with asyncio.timeout(budget):
            result = await fetch_bytes(
                url,
                timeout=budget,
                headers={"User-Agent": "Mozilla/5.0 (compatible; Anveshak/1.0)"},
                guard=guard,
                max_redirects=settings.scraper_max_redirects,
                limit=_MAX_PDF_BYTES,
                proxy=proxy,
            )
    except TimeoutError:
        log.warning("scraper.pdf_fetch_failed", url=url, reason="timeout", budget_s=budget)
        return None
    if result is None:
        log.warning("scraper.pdf_fetch_failed", url=url)
        return None
    if _PDF_MAGIC not in result.body[:_PDF_MAGIC_WINDOW]:
        log.warning(
            "scraper.pdf_not_pdf",
            url=url,
            content_type=result.headers.get("content-type"),
            reason="body has no PDF header",
        )
        return None
    # Bounded in pages and characters, so the thread finishes on its own even
    # when the caller has stopped waiting for it.
    document = await asyncio.to_thread(read_pdf, result.body)
    if document is None:
        log.info("scraper.pdf_no_text", url=url, reason="no text layer, or unreadable")
    return document
