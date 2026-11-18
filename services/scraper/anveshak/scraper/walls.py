"""Recognise a page that declares itself walled in its own markup.

is_paywall_page in anveshak.quality reads the extracted text for paywall
wording. A teaser the outlet serves in place of the article has none: it is the
article's own first paragraphs, so it reads as a short article and is stored as
one. Some outlets say so in the document instead, on the element that holds
the page, and that is what this module reads.

The marker is read from the start tag of <html> or <body> only, never searched
for as a substring: the same outlets name the class in a style sheet on every
page, walled or not.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal, Optional

import structlog

log = structlog.get_logger(__name__)

DocumentElement = Literal["html", "body"]


@dataclass(frozen=True)
class DocumentWall:
    """One outlet's way of marking a walled page: a class on a document element."""

    outlet: str
    element: DocumentElement
    css_class: str


# One entry per outlet, each with a fixture under tests/fixtures/article_extraction.
DOCUMENT_WALLS: tuple[DocumentWall, ...] = (
    # The Hindu serves a premium article to everyone as a two-paragraph teaser,
    # and walls a free article the same way once a browser session has read
    # two. Both render <body class="art articlepaywall">. The data layer's
    # 'articleType' : 'premium' is on every article, free ones too, and
    # isAccessibleForFree in the JSON-LD is False on free ones, so neither
    # marks a wall. Fixtures: hindu_premium.html, hindu_metered.html.
    DocumentWall(outlet="The Hindu", element="body", css_class="articlepaywall"),
)


# The document is read up to this many characters for its <body> start tag.
# Rendered pages open <body> by 530 KB at most (Indian Express, 2026-11-18),
# The Hindu by 100 KB. A page that opens it later is read as declaring no
# wall, and says so in the log: parsing is pure Python, and a hostile page
# could otherwise hold the caller for seconds per megabyte.
_MAX_SCAN_CHARS = 1_048_576


class _BodyOpenedError(Exception):
    """Raised once <body> opens: no document element is left to read."""


class _DocumentClasses(HTMLParser):
    """Collect the classes on <html> and <body>, stopping at <body>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.classes: dict[str, frozenset[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag not in ("html", "body") or tag in self.classes:
            return
        names = " ".join(value or "" for name, value in attrs if name == "class")
        self.classes[tag] = frozenset(names.lower().split())
        if tag == "body":
            raise _BodyOpenedError


def document_wall(html: Optional[str]) -> Optional[DocumentWall]:
    """Return the wall the document declares, or None for a page that declares none.

    The page is adversarial input, so a parser failure reads as no declaration
    and is logged, rather than raised. So does a <body> start tag past the
    first _MAX_SCAN_CHARS characters.
    """
    if not html:
        return None
    parser = _DocumentClasses()
    try:
        parser.feed(html[:_MAX_SCAN_CHARS])
        parser.close()
    except _BodyOpenedError:
        pass
    except Exception as exc:
        log.info("scraper.document_wall_unreadable", error=type(exc).__name__)
    else:
        if len(html) > _MAX_SCAN_CHARS and "body" not in parser.classes:
            log.info(
                "scraper.document_wall_unreadable",
                reason="no <body> start tag within the scan bound",
                limit=_MAX_SCAN_CHARS,
            )
    for wall in DOCUMENT_WALLS:
        if wall.css_class in parser.classes.get(wall.element, frozenset()):
            return wall
    return None
