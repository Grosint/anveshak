"""The gate every writer of a fetched page body applies before storing it.

A fetched page is stored as the article only when it has text, is long
enough, and is not a paywall. A paywall is either wording in the extracted
text (anveshak.quality.is_paywall_page), or a wall the document declares in
its markup (walls.document_wall). The second is a teaser of the article's own
first paragraphs: it has no paywall wording and reads as a short article, so
nothing downstream would refuse it.

The RSS poll adds one rule of its own on top, that the page beats the feed
body (rss.judge_fetched_body).
"""

from __future__ import annotations

from typing import Final, Literal, Optional

import structlog
from anveshak.quality import is_paywall_page

from .fetch import FetchedArticle
from .walls import document_wall

log = structlog.get_logger(__name__)

# Why a fetched page body was refused, as logged and as the RSS feed fallback
# records it. no text means no page text at all: a fetch that raised, a URL
# refused by the address guard or robots.txt, or an extraction that found none.
RefusalReason = Literal["fetch_failed", "too_short", "paywall"]
REFUSED_FETCH_FAILED: Final[RefusalReason] = "fetch_failed"
REFUSED_TOO_SHORT: Final[RefusalReason] = "too_short"
REFUSED_PAYWALL: Final[RefusalReason] = "paywall"


def judge_page_body(
    article: FetchedArticle,
    url: str,
    *,
    min_chars: int,
    paywall: bool = True,
) -> tuple[Optional[str], Optional[RefusalReason]]:
    """Return (body, None) when the fetched page is usable, else (None, reason).

    The body is the article's text, stripped. min_chars is the caller's own
    setting, since each writer's bar has its own purpose. paywall=False skips
    both paywall checks, for a writer whose pages they have not been measured
    against.
    """
    text = (article.text or "").strip()
    if not text:
        return None, REFUSED_FETCH_FAILED
    if paywall:
        wall = document_wall(article.html)
        if wall is not None:
            log.warning(
                "scraper.paywall_detected", url=url, marker=wall.css_class, outlet=wall.outlet
            )
            return None, REFUSED_PAYWALL
    if len(text) < min_chars:
        return None, REFUSED_TOO_SHORT
    # A paywall interstitial is longer than the bar and is not the article.
    if paywall and is_paywall_page(text):
        log.warning("scraper.paywall_detected", url=url, marker="text")
        return None, REFUSED_PAYWALL
    return text, None
