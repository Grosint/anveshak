"""The one content quality classifier (ADR 0011).

Every writer of content_items calls classify() before it inserts, and writes
the verdict's three fields as content_quality, quality_gate and
quality_ruleset. The database refuses a row without them. A verdict on an
existing row changes only through anveshak.quality_db.apply_verdict.

Rules, first match wins:

1. origin TIPLINE or MEDIA is good, with the exemption recorded as the gate
2. too_short: fewer than content_min_words words
3. paywall: three or more paywall phrases in the raw or the clean text
4. nav_icon: 40 percent or more of the words are icon or menu vocabulary
5. unique_ratio: too few distinct words per window, a menu repeated down
   the page
6. punctuation: too many separator characters, a link list
7. ratio: scraped pages only, short clean text that is a sliver of the page
8. otherwise good, gate passed

Rules 5 and 6 run before the length waiver of rule 7. Before this module, the
scraper waived every remaining rule for clean text of 500 characters or more,
so a long repeated menu was stored as good while the analyst refused to embed
it. The waiver now waives rule 7 and nothing else.

Changing what a rule does, rather than a threshold, means bumping
RULESET_VERSION. Threshold changes are picked up by the hash on their own.
"""

from __future__ import annotations

import hashlib
import json
import re
import string
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from .quality_settings import QualitySettings
from .text import extract_words

# Bump when a rule changes meaning. The legacy ruleset of rows that predate
# this module is "0:legacy", deliberately older than any real one.
RULESET_VERSION = 1

Quality = Literal["good", "low_quality"]
Gate = Literal[
    "too_short",
    "paywall",
    "nav_icon",
    "unique_ratio",
    "punctuation",
    "ratio",
    "passed",
    "exempt_tipline",
    "exempt_media",
    "unfetchable",
    "duplicate",
]

# Gates a script sets from what it knows and the text cannot show: a page
# that no longer yields an article, text identical to another row's, or a
# stored body that is the teaser a walled page shows, which reads as a short
# article and declares its wall only in the page's markup.
OverrideGate = Literal["unfetchable", "duplicate", "paywall"]

# The ruleset of an override. It has no version and no colon, so it is never
# mistaken for a rules ruleset, and scripts/reclassify_quality.py leaves such
# rows alone: running the rules again would resurface a known duplicate.
OVERRIDE_RULESET = "override"


class ContentOrigin(StrEnum):
    """Where a content item came from, which decides the rules that apply."""

    SCRAPED_PAGE = "scraped_page"  # web, rss: raw and clean text differ
    SOCIAL_POST = "social_post"  # telegram, youtube, x, bluesky, reddit, whatsapp
    TIPLINE = "tipline"  # exempt, a person sent it on purpose
    MEDIA = "media"  # exempt, the substance is the asset


@dataclass(frozen=True)
class QualityVerdict:
    """A classification, with the gate that decided it and the rules it used."""

    quality: Quality
    gate: Gate
    ruleset: str


# Platforms whose items are fetched pages, with a raw text distinct from the
# clean text the cleaner leaves.
_SCRAPED_PLATFORMS = frozenset({"rss", "web", "darkweb"})


def origin_for(platform: str | None, *, has_media: bool) -> ContentOrigin:
    """The origin a row's writer used, from its source platform.

    For classifying rows already stored, where only the platform and whether
    a media asset is attached survive. An unknown platform is judged as a
    post: the text rules apply, and the scraped-page ratio does not.
    """
    if platform == "tipline":
        return ContentOrigin.TIPLINE
    if platform == "manual":
        return ContentOrigin.MEDIA
    if platform in _SCRAPED_PLATFORMS:
        return ContentOrigin.SCRAPED_PAGE
    return ContentOrigin.MEDIA if has_media else ContentOrigin.SOCIAL_POST


def override_verdict(gate: OverrideGate) -> QualityVerdict:
    """A low_quality verdict decided outside the rules, kept by reclassify."""
    return QualityVerdict(quality="low_quality", gate=gate, ruleset=OVERRIDE_RULESET)


# ---------------------------------------------------------------------------
# Paywall and login-wall detection
# ---------------------------------------------------------------------------

PAYWALL_INDICATORS: tuple[str, ...] = (
    "you are logged in",
    "you don't have any active subscription",
    "no active subscription",
    "active subscription",
    "subscribed with another email",
    "account subscription benefits",
    "premium content",
    "premium member",
    "subscribers only",
    "subscriber only",
    "sign in to read",
    "sign in to continue",
    "create an account to read",
    "subscribe to read",
    "subscribe to continue",
    "login to continue",
    "logout and login",
    "your active subscription",
)

# Three distinct phrases, so an article about subscriptions is not a paywall.
PAYWALL_THRESHOLD = 3


def is_paywall_page(text: str | None) -> bool:
    """True when text carries three or more distinct paywall phrases.

    Whole-page detection. RSS and archive backfill also use it to decide
    whether a feed summary is worth keeping over a fetched page.
    """
    if not text:
        return False
    lower = text.lower()
    hits = sum(1 for indicator in PAYWALL_INDICATORS if indicator in lower)
    return hits >= PAYWALL_THRESHOLD


# ---------------------------------------------------------------------------
# Nav-icon garbage detection: UI element names scraped as content
# ---------------------------------------------------------------------------

# Icon alt-text and aria-labels found in scraped news pages, such as NDTV's.
NAV_ICON_WORDS: frozenset[str] = frozenset(
    {
        # Directional icons
        "arrow-down",
        "arrow-up",
        "arrow-left",
        "arrow-right",
        "chevron-down",
        "chevron-up",
        "chevron-left",
        "chevron-right",
        "left-arrow",
        "right-arrow",
        "top-nav",
        "caret-down",
        "caret-up",
        # Action icons
        "search",
        "menu",
        "close",
        "hamburger",
        "printer",
        "print",
        "share",
        "bookmark",
        "copy-link",
        "download",
        "upload",
        # Social icons
        "facebook",
        "twitter",
        "whatsapp",
        "telegram",
        "instagram",
        "linkedin",
        "youtube",
        "email",
        # UI elements
        "comments",
        "bell",
        "user",
        "account",
        "cart",
        "settings",
        "notifications",
    }
)

NAV_ICON_MIN_WORDS = 5
NAV_ICON_HIT_RATIO = 0.40

_RE_NAV_ICON_SPLIT = re.compile(r"[\s,;:()]+")


def is_nav_icon_garbage(text: str | None) -> bool:
    """True when 40 percent or more of at least five words are icon labels.

    Tokenises on whitespace and separators rather than with the script-aware
    word counter, because the vocabulary is hyphenated tokens such as
    "arrow-down" that the counter would split.
    """
    if not text:
        return False
    words = [w for w in _RE_NAV_ICON_SPLIT.split(text.lower().strip()) if w]
    if len(words) < NAV_ICON_MIN_WORDS:
        return False
    hits = sum(1 for w in words if w in NAV_ICON_WORDS)
    return hits / len(words) >= NAV_ICON_HIT_RATIO


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

_PUNCTUATION_SET = frozenset(string.punctuation + "·|—–»«►▸›‹•")

_default_settings: QualitySettings | None = None


def _settings(settings: QualitySettings | None) -> QualitySettings:
    """The given settings, or the process-wide ones read from env once."""
    global _default_settings
    if settings is not None:
        return settings
    if _default_settings is None:
        _default_settings = QualitySettings()
    return _default_settings


def unique_word_ratio(words: list[str], window: int) -> float:
    """Mean ratio of distinct to total words over consecutive windows.

    A whole-text ratio is not comparable across lengths: function words recur,
    so the ratio of any real text sinks as it grows. A window fixes the length
    the ratio is measured over. The trailing partial window is left out, as in
    the mean segmental type-token ratio this is. A text no longer than one
    window is measured whole. words must be non-empty.
    """
    size = max(window, 1)
    if len(words) <= size:
        return len(set(words)) / len(words)
    starts = range(0, len(words) - size + 1, size)
    return sum(len(set(words[i : i + size])) for i in starts) / (len(starts) * size)


def current_ruleset(settings: QualitySettings | None = None) -> str:
    """Identify the rule code version and the threshold values in force.

    "{RULESET_VERSION}:{first 8 hex of a SHA-256 over the thresholds}". Two
    processes with the same thresholds compute the same string, so the
    reclassify script can find rows decided under any other.
    """
    values = _settings(settings).model_dump(mode="json")
    digest = hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()
    return f"{RULESET_VERSION}:{digest[:8]}"


def classify(
    raw_text: str | None,
    clean_text: str | None,
    *,
    origin: ContentOrigin,
    settings: QualitySettings | None = None,
) -> QualityVerdict:
    """Decide whether a content item is usable, and say which rule decided.

    raw_text is the text as fetched and clean_text the text after boilerplate
    stripping. For every origin but SCRAPED_PAGE the two are the same text.
    settings defaults to the process-wide QualitySettings read from env.
    """
    resolved = _settings(settings)
    ruleset = current_ruleset(resolved)

    def verdict(quality: Quality, gate: Gate) -> QualityVerdict:
        return QualityVerdict(quality=quality, gate=gate, ruleset=ruleset)

    # Rule 1: exemptions, recorded rather than implicit.
    if origin is ContentOrigin.TIPLINE:
        return verdict("good", "exempt_tipline")
    if origin is ContentOrigin.MEDIA:
        return verdict("good", "exempt_media")

    clean = (clean_text or "").strip()
    raw = raw_text or ""

    # Rule 2: volume in words, so every script is held to one standard.
    # Wordless input is rejected structurally rather than through the floor,
    # so CONTENT_MIN_WORDS=0 cannot reach a division by zero below.
    words = extract_words(clean)
    if not words or len(words) < resolved.content_min_words:
        return verdict("low_quality", "too_short")

    # Rule 3: the cleaner strips paywall lines, so the raw page is read too.
    if is_paywall_page(raw) or is_paywall_page(clean):
        return verdict("low_quality", "paywall")

    # Rule 4
    if is_nav_icon_garbage(clean):
        return verdict("low_quality", "nav_icon")

    # Rule 5
    ratio = unique_word_ratio(words, resolved.content_unique_ratio_window_words)
    if ratio < resolved.content_min_unique_word_ratio:
        return verdict("low_quality", "unique_ratio")

    # Rule 6
    punctuation = sum(1 for c in clean if c in _PUNCTUATION_SET)
    if punctuation / len(clean) > resolved.content_max_punctuation_ratio:
        return verdict("low_quality", "punctuation")

    # Rule 7: only a scraped page has a raw text distinct from its clean text.
    if (
        origin is ContentOrigin.SCRAPED_PAGE
        and raw
        and len(clean) < resolved.content_ratio_waiver_min_chars
        and len(clean) / len(raw) < resolved.content_min_clean_ratio
    ):
        return verdict("low_quality", "ratio")

    return verdict("good", "passed")
