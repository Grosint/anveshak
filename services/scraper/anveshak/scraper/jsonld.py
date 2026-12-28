"""Bounded reading of a page's schema.org JSON-LD.

The page is adversarial input, so every read here is bounded and logs the
bound it hit: how many scripts, how large each one is, how deep a walk goes.

Two readers share it. liveblog.py splits a LiveBlogPosting into its posts.
free_article_body returns the full text of an article the page declares free
to read, which fetch.py uses to complete a body that a registration wall hid
from the rendered page.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse

import structlog
from bs4 import BeautifulSoup

log = structlog.get_logger(__name__)

MAX_JSONLD_SCRIPTS = 32
MAX_JSONLD_SCRIPT_CHARS = 4 * 1024 * 1024
# All the JSON-LD on one page together. Parsed, a few MiB of tiny objects is
# hundreds of MiB of dicts, and the per-script bound alone allows 32 times that.
MAX_JSONLD_TOTAL_CHARS = 8 * 1024 * 1024
MAX_JSONLD_NESTING = 16
# The longest article body read from JSON-LD, the same bound as a live post.
MAX_ARTICLE_BODY_CHARS = 64 * 1024
_MAX_URL_CHARS = 2048
# A page lists one article, and a few related ones at most.
_MAX_ARTICLE_NODES = 32

# Article types whose articleBody is the article on the page. Not
# LiveBlogPosting or its posts: liveblog.py owns those, and a live page is
# stored one item per post, never as one article.
_ARTICLE_TYPES = {
    "article",
    "newsarticle",
    "reportagenewsarticle",
    "analysisnewsarticle",
    "opinionnewsarticle",
}
_LIVE_BLOG_TYPE = "liveblogposting"
# Query parameters that say how a reader arrived, not which article it is.
# Feed and crawl links carry them, and a page's JSON-LD names the clean URL.
_TRACKING_PARAMS = re.compile(r"^(?:utm_\w*|ref|ref_\w*|fbclid|gclid|ito|amp)$", re.I)
_FREE_FLAG = "isAccessibleForFree"


def node_types(node: dict[str, Any]) -> set[str]:
    """The node's @type values, lower-cased. A list of types is allowed."""
    declared = node.get("@type")
    values = declared if isinstance(declared, list) else [declared]
    return {v.lower() for v in values if isinstance(v, str)}


def collapse_spaces(text: str) -> str:
    """text with every run of whitespace one space. A non-breaking space is
    padding, not a word, so it counts as whitespace."""
    return " ".join(text.replace("\xa0", " ").split())


def clean_string(value: Any, limit: int) -> str:
    """A string value cut to limit characters with its whitespace collapsed.

    Anything that is not a string reads as empty.
    """
    if not isinstance(value, str):
        return ""
    return collapse_spaces(value[:limit])


def jsonld_payloads(html: str, page_url: str) -> list[Any]:
    """The parsed payload of every JSON-LD script on the page, within the bounds.

    A script past the size bound, or one that does not parse, is skipped and
    logged rather than raised: one hostile page must not fail its whole feed.
    """
    soup = BeautifulSoup(html, "lxml")
    scripts = soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)})
    if len(scripts) > MAX_JSONLD_SCRIPTS:
        log.info("jsonld.script_cap_reached", url=page_url, limit=MAX_JSONLD_SCRIPTS)
        scripts = scripts[:MAX_JSONLD_SCRIPTS]
    payloads: list[Any] = []
    total = 0
    for script in scripts:
        text = (script.string or script.get_text() or "").strip()
        if not text:
            continue
        if len(text) > MAX_JSONLD_SCRIPT_CHARS:
            log.info(
                "jsonld.script_too_large",
                url=page_url,
                size=len(text),
                limit=MAX_JSONLD_SCRIPT_CHARS,
            )
            continue
        total += len(text)
        if total > MAX_JSONLD_TOTAL_CHARS:
            log.info("jsonld.total_cap_reached", url=page_url, limit=MAX_JSONLD_TOTAL_CHARS)
            break
        try:
            payloads.append(json.loads(text))
        except (ValueError, RecursionError):
            # A payload nested deeply enough exhausts the parser's recursion
            # well inside the size cap, and RecursionError is not a ValueError.
            log.info("jsonld.unparseable", url=page_url)
    return payloads


class _ArticleWalk:
    """What one walk over a page's JSON-LD found: article nodes, and whether
    the page declared a live blog anywhere."""

    def __init__(self, page_url: str) -> None:
        self.page_url = page_url
        self.articles: list[dict[str, Any]] = []
        self.live_blog = False
        self.full = False

    def visit(self, node: Any, depth: int = 0) -> None:
        if self.live_blog:
            return
        if depth > MAX_JSONLD_NESTING:
            log.info("jsonld.too_deep", url=self.page_url, limit=MAX_JSONLD_NESTING)
            return
        if isinstance(node, list):
            for item in node:
                self.visit(item, depth + 1)
            return
        if not isinstance(node, dict):
            return
        types = node_types(node)
        if _LIVE_BLOG_TYPE in types:
            # A live page is stored one item per post, never as one article,
            # and its posts are typed as articles too.
            self.live_blog = True
            return
        if not self.full and types & _ARTICLE_TYPES and isinstance(node.get("articleBody"), str):
            self.articles.append(node)
            if len(self.articles) >= _MAX_ARTICLE_NODES:
                log.info("jsonld.article_cap_reached", url=self.page_url, limit=_MAX_ARTICLE_NODES)
                self.full = True
        # Inside an article too, and past the article cap: a live blog
        # anywhere on the page vetoes reading it as one article. The walk is
        # bounded by MAX_JSONLD_TOTAL_CHARS and MAX_JSONLD_NESTING.
        for value in node.values():
            if isinstance(value, (dict, list)):
                self.visit(value, depth + 1)


def _url_key(value: Any, *, page: bool = False) -> Optional[tuple[str, str, str]]:
    """The host, path and query a URL names, for comparing two URLs of one page.

    The scheme and a trailing slash do not change which article a URL names,
    and a host is case-insensitive. The query does: a related story is often
    the same path with another id. Tracking parameters (_TRACKING_PARAMS) do
    not, and are dropped. A node URL with a fragment names a part of
    a page, such as a live post, and never the page's article, so it has no
    key; the page URL's own fragment is ignored. A URL that does not parse
    has no key.
    """
    if not isinstance(value, str) or len(value) > _MAX_URL_CHARS:
        return None
    try:
        parsed = urlparse(value.strip())
        netloc = parsed.netloc.lower()
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not netloc:
        return None
    if parsed.fragment and not page:
        return None
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if not _TRACKING_PARAMS.match(k)
        )
    )
    return netloc, parsed.path.rstrip("/"), query


def _declared_urls(node: dict[str, Any]) -> list[Any]:
    entity = node.get("mainEntityOfPage")
    if isinstance(entity, dict):
        entity = entity.get("@id")
    return [node.get("url"), node.get("@id"), entity]


def _flag(node: dict[str, Any]) -> Optional[bool]:
    """isAccessibleForFree as a JSON boolean or a "true"/"false" string, else None."""
    flag = node.get(_FREE_FLAG)
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str) and flag.strip().lower() in {"true", "false"}:
        return flag.strip().lower() == "true"
    return None


def _is_declared_free(node: dict[str, Any]) -> bool:
    """True only for an explicit true, with no part of the article marked paid.

    schema.org marks a paywalled section as a hasPart entry with
    isAccessibleForFree false, and the articleBody then includes that section.
    """
    if _flag(node) is not True:
        return False
    parts = node.get("hasPart")
    parts = parts if isinstance(parts, list) else [parts]
    return not any(isinstance(p, dict) and _flag(p) is False for p in parts[:_MAX_ARTICLE_NODES])


def _page_article(articles: list[dict[str, Any]], page_url: str) -> Optional[dict[str, Any]]:
    """The article node that describes this page, or None.

    A node naming this page's URL (_url_key) is the one. A page whose article
    nodes name no URL at all is taken at its word only when it has exactly one: a second
    node is a related story, and nothing says which is which.
    """
    page_key = _url_key(page_url, page=True)
    named = False
    for node in articles:
        declared = [v for v in _declared_urls(node) if isinstance(v, str) and v.strip()]
        # A node that names any URL names one, even one that does not parse or
        # names a fragment: it is not the "no URL at all" case.
        named = named or bool(declared)
        if page_key is not None and page_key in (_url_key(v) for v in declared):
            return node
    if not named and len(articles) == 1:
        return articles[0]
    return None


def free_article_body(html: str, page_url: str) -> Optional[str]:
    """The full articleBody of this page's article, when the page declares it free.

    Returns None unless the page's own article node sets isAccessibleForFree
    to true. A page that declares the article paid, or says nothing, is never
    read from JSON-LD: its structured body is what a subscriber sees, not
    what the page shows everyone. The body is cut to MAX_ARTICLE_BODY_CHARS
    and its whitespace collapsed.
    """
    # A page that never names the flag is not parsed a second time. Pages that
    # do, free or paid, are: trafilatura's parse does not keep the JSON-LD.
    if not html or _FREE_FLAG not in html:
        return None
    walk = _ArticleWalk(page_url)
    for payload in jsonld_payloads(html, page_url):
        walk.visit(payload)
    if walk.live_blog or not walk.articles:
        return None
    node = _page_article(walk.articles, page_url)
    if node is None:
        # A page that used to extend and stopped after a URL change shows up here.
        log.info(
            "jsonld.no_page_article",
            url=page_url,
            article_nodes=len(walk.articles),
            reason="no article node names this page, or several name no URL",
        )
        return None
    if not _is_declared_free(node):
        return None
    return clean_string(node.get("articleBody"), MAX_ARTICLE_BODY_CHARS) or None
