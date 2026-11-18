"""Split a live-blog page into its posts.

A live page bundles many unrelated posts under one URL, and every poll finds a
few more. Stored as one item it mixes stories: the entities of one post are
attached to the others, and each poll stores a fresh copy of the whole page
because its text has changed. Stored one item per post, each post keeps its
own entities, and a post already stored dedups by its text on the next poll.

The posts are read from schema.org JSON-LD: a ``LiveBlogPosting`` node whose
``liveBlogUpdate`` lists ``BlogPosting`` nodes. That vocabulary is schema.org,
not any one outlet's markup.

The page is adversarial input, so every walk here is bounded and reports the
bound it hit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional
from urllib.parse import urlparse

import structlog

from .jsonld import (
    MAX_JSONLD_NESTING,
    clean_string,
    jsonld_payloads,
    node_types,
)

log = structlog.get_logger(__name__)

# A live page with more posts than this is truncated to the first ones listed,
# which outlets order newest first.
_MAX_POSTS = 200
_MAX_POST_BODY_CHARS = 64 * 1024
_MAX_HEADLINE_CHARS = 1024
_MAX_POST_URL_CHARS = 2048

# An outlet that builds articleBody from the post element's textContent puts
# the text of any <style> or <script> inside the post into it: The Hindu's
# embeds append an iframe-resize stylesheet and script. A body is cut where
# the first such block starts.
#
# Every pattern scanned over the whole body is linear: the body is up to
# _MAX_POST_BODY_CHARS of adversarial text, and a selector pattern scanned
# over it can backtrack from every position. A stylesheet is found by its
# declaration block instead, a brace then a known property, and its selector
# is looked for only in the _SELECTOR_WINDOW characters before that brace.
_CSS_PROPERTIES = (
    "align-items|background(?:-color)?|border(?:-radius)?|bottom|color|display"
    "|flex|float|font-(?:family|size|weight)|gap|height|left|line-height"
    "|margin(?:-(?:top|bottom|left|right))?|max-(?:width|height)"
    "|min-(?:width|height)|opacity|overflow|padding(?:-(?:top|bottom|left|right))?"
    "|position|right|text-align|top|transform|visibility|width|z-index"
)
_EMBED_CODE = re.compile(
    "|".join(
        (
            rf"(?P<css>\{{\s*+(?:{_CSS_PROPERTIES})\s*+:)",
            # JavaScript: a function with its parameters and body, a write
            # to or call on window, a declaration, an arrow function body. Not
            # let, which English uses: "let alone = the rest".
            r"\bfunction\s*+[\w$]*+\s*+\([^()]*+\)\s*+\{",
            r"\bwindow\.[\w$]++\s*+[=(]",
            r"\b(?:var|const)\s++[\w$]++\s*+=(?!=)",
            r"=>\s*+\{",
        )
    )
)
_SELECTOR_WINDOW = 128
# A selector that ends where the declaration block starts. An element name
# needs no boundary before it, since The Hindu glues the selector onto the
# image name before it ("Akvan.jpgiframe.oembed{"); a bare class or id
# selector needs one, so the full stop ending a sentence is not taken as one.
_HTML_TAGS = "article|blockquote|div|figure|iframe|img|section|span|table|video"
_SELECTOR = re.compile(
    rf"(?:(?:{_HTML_TAGS})(?:[.#][\w-]++)*+|(?<![\w.#-])(?:[.#][\w-]++)++)\s*+\Z"
)


def _embed_code_start(body: str) -> Optional[tuple[int, str]]:
    """Where the first embedded stylesheet or script in body starts, and the
    signature that matched there, or None."""
    match = _EMBED_CODE.search(body)
    if match is None:
        return None
    start = match.start()
    if match.group("css") is not None:
        window_start = max(0, start - _SELECTOR_WINDOW)
        selector = _SELECTOR.search(body, window_start, start)
        if selector is not None:
            start = selector.start()
    return start, match.group(0)


_LIVE_BLOG_TYPE = "liveblogposting"
_POST_TYPES = {"blogposting", "newsarticle", "article", "socialmediaposting"}


@dataclass(frozen=True)
class LivePost:
    """One post of a live blog, as the page declares it."""

    url: str
    title: str
    body: str
    # UTC, or None when the post carried no parseable datePublished with a zone.
    published_at: Optional[datetime]


@dataclass(frozen=True)
class LiveBlog:
    """What a page declared about being a live blog.

    posts is empty when the page declared a LiveBlogPosting and no post in it
    could be read. A caller must not store such a page as one item: it is a
    bundle all the same.
    """

    posts: tuple[LivePost, ...]


def _find_live_blogs(node: Any, found: list[dict[str, Any]], page_url: str, depth: int = 0) -> None:
    if depth > MAX_JSONLD_NESTING:
        log.info("liveblog.too_deep", url=page_url, limit=MAX_JSONLD_NESTING)
        return
    if isinstance(node, list):
        for item in node:
            _find_live_blogs(item, found, page_url, depth + 1)
        return
    if not isinstance(node, dict):
        return
    if _LIVE_BLOG_TYPE in node_types(node):
        found.append(node)
        return
    for value in node.values():
        if isinstance(value, (dict, list)):
            _find_live_blogs(value, found, page_url, depth + 1)


def _strip_embed_code(body: str, page_url: str, post_url: str) -> str:
    """The post body before the first embedded stylesheet or script.

    A post that is only an embed leaves at most a caption or an image file
    name before the code. One word is not a post, so that remainder is
    dropped and the post with it.
    """
    found = _embed_code_start(body)
    if found is None:
        return body
    start, signature = found
    kept = body[:start].strip()
    if len(kept.split()) < 2:
        kept = ""
    log.info(
        "liveblog.embed_code_cut",
        url=page_url,
        post=post_url,
        signature=signature[:40],
        post_dropped=not kept,
        kept_chars=len(kept),
        dropped_chars=len(body) - len(kept),
    )
    return kept


def _parse_published(value: Any) -> Optional[datetime]:
    """An ISO 8601 datePublished with an explicit zone, in UTC, or None.

    A naive value is refused rather than guessed: the post's time would be
    off by the outlet's offset with nothing to show it.
    """
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _post_url(value: Any, page_url: str) -> Optional[str]:
    """The URL a post is stored under, anchored to the page it was read from.

    The page chooses its posts' ids, so an id is never trusted to name a host:
    a hostile page could otherwise store posts under another outlet's or a
    government domain, with this source's attribution. An id on the page's
    own host is kept as it is. An id on another host is kept only as a
    fragment of the page's own path, and is rebuilt on the page URL: BBC
    serves a live page from bbc.co.uk whose posts' ids name bbc.com.
    """
    if not isinstance(value, str) or len(value) > _MAX_POST_URL_CHARS:
        return None
    post = urlparse(value.strip())
    page = urlparse(page_url)
    if post.scheme not in {"http", "https"} or not post.netloc or not page.netloc:
        return None
    if post.netloc.lower() == page.netloc.lower():
        return value.strip()
    if post.fragment and post.path.rstrip("/") == page.path.rstrip("/"):
        return page._replace(fragment=post.fragment).geturl()
    return None


def _parse_post(node: Any, page_url: str) -> Optional[LivePost]:
    if not isinstance(node, dict) or not (node_types(node) & _POST_TYPES):
        return None
    url = _post_url(node.get("@id"), page_url) or _post_url(node.get("url"), page_url)
    body = clean_string(node.get("articleBody"), _MAX_POST_BODY_CHARS)
    if url is None or not body:
        return None
    body = _strip_embed_code(body, page_url, url)
    if not body:
        return None
    return LivePost(
        url=url,
        title=clean_string(node.get("headline"), _MAX_HEADLINE_CHARS),
        body=body,
        published_at=_parse_published(node.get("datePublished")),
    )


def looks_like_live_page(url: str) -> bool:
    """True when the URL path has a segment named live, as live pages do.

    Only a hint for whether to fetch the page and look: a page is a live blog
    when its JSON-LD says so, never because of its URL.
    """
    return "live" in urlparse(url).path.lower().split("/")


def parse_live_blog(html: str, page_url: str) -> Optional[LiveBlog]:
    """Return the page's live-blog posts, or None if it is not a live blog.

    A post is kept only with a non-empty ``articleBody`` and an ``@id`` (or
    ``url``) that _post_url can anchor to page_url, the URL the page was
    fetched from; the id is what makes the post addressable on its own.
    Posts are returned in the order the page lists them, with a repeated URL
    kept once.
    """
    if not html:
        return None
    live_blogs: list[dict[str, Any]] = []
    for payload in jsonld_payloads(html, page_url):
        _find_live_blogs(payload, live_blogs, page_url)
    if not live_blogs:
        return None

    posts: list[LivePost] = []
    seen: set[str] = set()
    listed = 0
    for live_blog in live_blogs:
        updates = live_blog.get("liveBlogUpdate")
        updates = updates if isinstance(updates, list) else [updates]
        for node in updates:
            listed += 1
            post = _parse_post(node, page_url)
            if post is None or post.url in seen:
                continue
            seen.add(post.url)
            posts.append(post)
            if len(posts) >= _MAX_POSTS:
                log.info("liveblog.post_cap_reached", url=page_url, limit=_MAX_POSTS)
                return LiveBlog(posts=tuple(posts))
    if listed > len(posts):
        log.info(
            "liveblog.posts_skipped",
            url=page_url,
            listed=listed,
            kept=len(posts),
            reason=(
                "post without an articleBody, an id on the page's host, "
                "text beside its embed code, or a repeat"
            ),
        )
    return LiveBlog(posts=tuple(posts))
