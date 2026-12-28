"""Engine C — Identifier Extraction (Step 1).

Extract actionable identifiers from content text using regex + context validation.
Called from analyse_content ARQ job AFTER spaCy NER. Works on clean_text
(post-translation English).

Pure functions — no DB, no I/O. Safe to unit-test without infrastructure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IdentifierMatch:
    """Single extracted identifier."""

    identifier_type: str
    raw_value: str
    normalized_value: str
    confidence: float


# Every identifier_type extract_identifiers() can emit. This is the vocabulary
# of extracted_entities.entity_type and identifier_clusters.identifier_type for
# identifiers, so a seed or a consumer keyed on any other spelling (UPI_ID,
# PHONE, CRYPTO_WALLET) matches no row the pipeline writes. A unit test scans
# this module's source and fails if an emitted type is missing here.
IDENTIFIER_TYPES = frozenset(
    {
        "UPI",
        "EMAIL",
        "PHONE_IN",
        "PHONE_INTL",
        "CRYPTO_BTC",
        "CRYPTO_ETH",
        "CRYPTO_TRC20",
        "TELEGRAM_HANDLE",
        "INSTAGRAM_HANDLE",
        "FACEBOOK_HANDLE",
        "X_HANDLE",
        "URL_DOMAIN",
        "GSTIN",
        "UDYAM",
        "PAN",
        "BANK_ACCOUNT",
        "SEBI_REG",
        "IFSC",
    }
)


# ---------------------------------------------------------------------------
# UPI bank suffixes (used to distinguish UPI from EMAIL)
# ---------------------------------------------------------------------------

UPI_BANK_SUFFIXES = frozenset(
    {
        "ybl",
        "paytm",
        "okaxis",
        "oksbi",
        "ibl",
        "upi",
        "axl",
        "icici",
        "apl",
        "barodampay",
        "okhdfcbank",
        "okicici",
        "jupiteraxis",
        "freecharge",
        "phonepe",
        "gpay",
        "postbank",
        "sbi",
        "kotak",
        "indus",
        "federal",
    }
)

# ---------------------------------------------------------------------------
# Compiled regex patterns
# ---------------------------------------------------------------------------

# PHONE_IN: Indian mobile — +91/0 prefix optional, digits 6-9 start, 10 digits
# Allow spaces, dashes, dots between digit groups
_RE_PHONE_IN = re.compile(
    r"""
    (?<!\d)                       # not preceded by digit
    (?:\+91[\s.-]?|0)?            # optional +91 or 0 prefix
    ([6-9]\d[\s.-]?\d{3}[\s.-]?\d{4,5})  # 10 digits with optional separators
    (?!\d)                        # not followed by digit
    """,
    re.VERBOSE,
)

# PHONE_INTL: international phone with explicit country code prefix
# Country codes → expected subscriber digit lengths
_INTL_PHONE_CODES: dict[str, tuple[int, ...]] = {
    "86": (11,),  # China
    "852": (8,),  # Hong Kong
    "971": (9,),  # UAE
    "92": (10,),  # Pakistan
    "977": (10,),  # Nepal
    "880": (10,),  # Bangladesh
    "95": (7, 8, 9),  # Myanmar
}

_RE_PHONE_INTL = re.compile(
    r"""
    (?<!\d)
    (\+(?:852|880|977|971|86|92|95)[\s.-]?\d[\d\s.-]{4,14}\d)
    (?!\d)
    """,
    re.VERBOSE,
)

# UPI: user@bank where bank is a known UPI suffix
_RE_UPI = re.compile(
    r"([a-zA-Z0-9._-]+@(?:" + "|".join(UPI_BANK_SUFFIXES) + r"))\b",
    re.IGNORECASE,
)

# EMAIL: standard email with TLD (min 2 chars after last dot)
_RE_EMAIL = re.compile(
    r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b",
)

# CRYPTO_BTC: Legacy (1/3) or bech32 (bc1) addresses
_RE_CRYPTO_BTC = re.compile(
    r"\b((?:bc1)[a-zA-HJ-NP-Za-km-z0-9]{25,62}|[13][a-km-zA-HJ-NP-Z1-9]{25,34})\b"
)

# CRYPTO_ETH: 0x + exactly 40 hex chars
_RE_CRYPTO_ETH = re.compile(r"\b(0x[a-fA-F0-9]{40})\b")

# CRYPTO_TRC20: T + exactly 33 alphanumeric chars
_RE_CRYPTO_TRC20 = re.compile(r"\b(T[a-zA-Z0-9]{33})\b")

# SOCIAL HANDLES: @letter followed by 4-31 more alphanumeric/underscore chars
_RE_SOCIAL_HANDLE = re.compile(r"(?<!\w)@([a-zA-Z][a-zA-Z0-9_]{4,31})(?!\w)")

# The line an outlet's embedded tweet ends with, "— Name (@handle) Month D,
# YYYY", and the line of tweet text above it. A handle in either is on X.
# Without this, a news page quoting a tweet stored the police and ministers it
# named as Telegram handles. Only one preceding line is taken: an embed puts
# the tweet text there, and a wider reach would take the article's own text.
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_RE_X_EMBED = re.compile(
    rf"(?m)(?:^[^\n]*\n)?^[ \t]*[—–-][ \t]*[^\n()]{{1,80}}\(@(?P<author>[A-Za-z0-9_]{{1,15}})\)"
    rf"[ \t]+(?:{_MONTHS})[ \t]+\d{{1,2}},[ \t]+\d{{4}}"
)
# Platforms whose posts are on X, where every bare @handle is an X handle.
_X_PLATFORMS = frozenset({"twitter", "x"})


def _x_embed_handles(text: str, platform: str) -> set[str]:
    """Lowercased handles the text's embedded tweets show to be on X.

    A handle named in an embed is on X wherever else the text names it, so
    the same account is never stored as both an X and a Telegram handle.
    On Telegram only the quoted author counts, not the line above: a channel
    could otherwise append a fake signature line and move its own handle out
    of Telegram cross-domain matching.
    """
    handles: set[str] = set()
    for embed in _RE_X_EMBED.finditer(text):
        handles.add(embed.group("author").lower())
        if platform != "telegram":
            handles.update(h.lower() for h in _RE_SOCIAL_HANDLE.findall(embed.group(0)))
    return handles


# URL: http(s) URLs
_RE_URL = re.compile(
    r"(https?://[^\s<>\"']+)",
    re.IGNORECASE,
)

# SPONSORED LINK: an ad widget scraped in with an article body, issue #78.
# Crawl4AI renders each ad as one markdown link whose text carries the
# widget's "Sponsored" label, e.g. [SponsoredSponsored Learn More](url "title")
# or [22 Stars ... [See photos]Trips-shop | SponsoredSponsored ](url). Its
# target URL is the advertiser's, not an identifier from the story. Link text
# may hold one level of nested brackets. Every repeat is bounded so a page of
# unbalanced brackets cannot backtrack for long.
_LINK_TEXT_PART = r"(?:[^\[\]\n]|\[[^\[\]\n]*\])"
_RE_SPONSORED_LINK = re.compile(
    r"\["
    + _LINK_TEXT_PART
    + r"{0,300}?Sponsored"
    + _LINK_TEXT_PART
    + r"{0,300}\]\(\s*(?P<target>[^\s()]{1,2000})(?:[^()\n]|\([^()\n]*\)){0,2000}\)"
)

# Only article pages carry ad widgets. Anyone can write the same markup into a
# post, so on any other platform a "Sponsored" link is the author's own text,
# and hiding its target would let a campaign hide its own link.
_AD_WIDGET_PLATFORMS = frozenset({"rss", "web"})

# GSTIN: 2-digit state code + 10-char PAN + 1 entity + Z + 1 check
_RE_GSTIN = re.compile(
    r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d])\b",
    re.IGNORECASE,
)

# UDYAM: UDYAM-SS-DD-NNNNNNN (state 2-letter, district 2-digit, serial 7-digit)
_RE_UDYAM = re.compile(
    r"\b(UDYAM-[A-Z]{2}-\d{2}-\d{7})\b",
    re.IGNORECASE,
)

# PAN: AAAAA9999A — 5 letters + 4 digits + 1 letter (exactly 10 chars)
_RE_PAN = re.compile(
    r"\b([A-Z]{5}\d{4}[A-Z])\b",
    re.IGNORECASE,
)

# IFSC: 4 letters + 0 + 6 alphanumeric (exactly 11 chars)
_RE_IFSC = re.compile(
    r"\b([A-Z]{4}0[A-Z0-9]{6})\b",
    re.IGNORECASE,
)

# BANK_ACCOUNT: 9-18 digits (with optional spaces)
_RE_BANK_ACCOUNT = re.compile(
    r"(?<!\w)(\d[\d ]{8,19}\d)(?!\d)",
)

# SEBI_REG: IN + letter + 12 digits
_RE_SEBI_REG = re.compile(
    r"\b(IN[A-Z]\d{12})\b",
    re.IGNORECASE,
)

# Phone context words — boost confidence when near phone number
_PHONE_CONTEXT_WORDS = frozenset(
    {
        "call",
        "whatsapp",
        "ws",
        "phone",
        "mobile",
        "contact",
        "dial",
        "reach",
        "sms",
        "text",
        "msg",
        "telegram",
        "signal",
        "number",
        "helpline",
    }
)

# PAN context words — required to extract PAN (moderate FP risk)
_PAN_CONTEXT_WORDS = frozenset(
    {
        "pan",
        "pan card",
        "income tax",
        "tax id",
        "permanent account",
        "tax",
        "itr",
        "assessment",
    }
)

# Bank account context words — required (HIGH FP risk)
_BANK_ACCOUNT_CONTEXT_WORDS = frozenset(
    {
        "account",
        "a/c",
        "ac no",
        "bank",
        "neft",
        "rtgs",
        "imps",
        "beneficiary",
        "credit to",
        "transfer to",
    }
)


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------


def _normalize_phone(raw: str) -> str:
    """Strip to 10 digits."""
    digits = re.sub(r"\D", "", raw)
    # If starts with 91 and has 12 digits, strip country code
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    # If starts with 0 and has 11 digits, strip trunk prefix
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def _has_context(
    text: str, match_start: int, context_words: frozenset[str], window: int = 80
) -> bool:
    """Check if match is near any of the context words."""
    start = max(0, match_start - window)
    end = min(len(text), match_start + window)
    snippet = text[start:end].lower()
    return any(w in snippet for w in context_words)


def _normalize_domain(url: str) -> str:
    """Extract and normalize domain from URL."""
    parsed = urlparse(url)
    domain = parsed.hostname or ""
    if domain.startswith("www."):
        domain = domain[4:]
    return domain.lower()


def _normalize_url_path(url: str) -> str:
    """Extract domain + path from URL (strip protocol, www, query, fragment)."""
    parsed = urlparse(url)
    domain = parsed.hostname or ""
    if domain.startswith("www."):
        domain = domain[4:]
    domain = domain.lower()
    path = parsed.path.rstrip("/")
    if path:
        return f"{domain}{path}"
    return domain


# Social platform domains → (identifier_type, noise_paths)
# Path segment after domain = handle/page/profile name
_SOCIAL_URL_DOMAINS: dict[str, tuple[str, frozenset[str]]] = {
    "t.me": (
        "TELEGRAM_HANDLE",
        frozenset(
            {
                "s",
                "share",
                "joinchat",
                "addstickers",
            }
        ),
    ),
    "facebook.com": (
        "FACEBOOK_HANDLE",
        frozenset(
            {
                "share",
                "sharer",
                "sharer.php",
                "dialog",
                "login",
                "help",
                "privacy",
                "policies",
                "settings",
                "watch",
                "marketplace",
                "groups",
                "events",
                "profile.php",
            }
        ),
    ),
    "fb.com": (
        "FACEBOOK_HANDLE",
        frozenset(
            {
                "share",
                "sharer",
                "sharer.php",
                "dialog",
                "login",
                "help",
            }
        ),
    ),
    "twitter.com": (
        "X_HANDLE",
        frozenset(
            {
                "share",
                "intent",
                "login",
                "i",
                "settings",
                "explore",
                "search",
                "home",
                "tos",
                "privacy",
                "hashtag",
            }
        ),
    ),
    "x.com": (
        "X_HANDLE",
        frozenset(
            {
                "share",
                "intent",
                "login",
                "i",
                "settings",
                "explore",
                "search",
                "home",
                "tos",
                "privacy",
                "hashtag",
            }
        ),
    ),
    "instagram.com": (
        "INSTAGRAM_HANDLE",
        frozenset(
            {
                "explore",
                "reels",
                "stories",
                "direct",
                "accounts",
                "about",
                "legal",
                "p",
            }
        ),
    ),
}


def _normalize_phone_intl(raw: str) -> str | None:
    """Normalize to E.164: +{country_code}{subscriber_digits}.

    Returns None if the number doesn't match expected length for its country code.
    """
    digits = re.sub(r"[^\d]", "", raw)
    # Match against known country codes (longest first to avoid prefix collision)
    for code in sorted(_INTL_PHONE_CODES, key=len, reverse=True):
        if digits.startswith(code):
            subscriber = digits[len(code) :]
            if len(subscriber) in _INTL_PHONE_CODES[code]:
                return f"+{digits}"
            return None
    return None


def _has_prefix(text: str, match_start: int) -> bool:
    """Check if phone match is preceded by +91 or standalone 0 trunk prefix."""
    prefix_region = text[max(0, match_start - 5) : match_start].strip()
    if "+91" in prefix_region:
        return True
    # Standalone 0 trunk prefix: "0" preceded by non-digit or start of region
    if prefix_region.endswith("0"):
        before_zero = prefix_region[:-1].rstrip()
        return not before_zero or not before_zero[-1].isdigit()
    return False


# ---------------------------------------------------------------------------
# Main extraction function
# ---------------------------------------------------------------------------


def _split_sponsored_links(text: str, platform: str) -> tuple[str, str]:
    """Separate the target URLs of scraped ad links from the rest of the text.

    Only the target URL is taken out. The link text and title stay, so an
    identifier written inside an ad is still extracted; the advertiser's URL
    is not. Text from a platform without ad widgets is returned unchanged.

    Returns the text with every ad target URL removed, and those URLs joined
    one per line.
    """
    if platform.lower() not in _AD_WIDGET_PLATFORMS:
        return text, ""
    targets: list[str] = []
    parts: list[str] = []
    last = 0
    for m in _RE_SPONSORED_LINK.finditer(text):
        targets.append(m.group("target"))
        parts.append(text[last : m.start("target")])
        last = m.end("target")
    if not targets:
        return text, ""
    parts.append(text[last:])
    return "".join(parts), "\n".join(targets)


# The zero of every decimal digit block a supported language writes numbers
# in: Arabic-Indic, Extended Arabic-Indic (Urdu), Devanagari, Bengali,
# Gurmukhi, Gujarati, Odia, Tamil, Telugu, Kannada and Malayalam. Each block
# runs zero to nine. Built from code points so no file encoding can alter it.
_INDIC_DIGIT_ZEROS = (
    0x0660,
    0x06F0,
    0x0966,
    0x09E6,
    0x0A66,
    0x0AE6,
    0x0B66,
    0x0BE6,
    0x0C66,
    0x0CE6,
    0x0D66,
)
_TO_ASCII_DIGITS = {zero + n: ord("0") + n for zero in _INDIC_DIGIT_ZEROS for n in range(10)}


def ascii_digits(text: str) -> str:
    """text with every Indic and Arabic-Indic digit written as its ASCII digit.

    The identifier patterns spell their digit ranges in ASCII, so a phone
    number written in Devanagari digits would otherwise never match. The
    mapping is one char to one char, so offsets are unchanged.
    """
    return text.translate(_TO_ASCII_DIGITS)


def extract_identifiers(text: str, platform: str = "") -> list[IdentifierMatch]:
    """Extract actionable identifiers from text.

    Digits in any supported script are read as ASCII digits first.

    The context words that admit a PAN or a bank account number are English
    only, so in untranslated text those two types are found only where the
    text itself uses the English word.

    Args:
        text: Clean text, in its own language or translated to English.
        platform: Source platform hint (e.g. "telegram", "instagram").
            Used for handle disambiguation and confidence adjustment.

    Returns:
        List of IdentifierMatch, deduplicated by (type, normalized_value).
    """
    # An ad's target URL is the advertiser's, so it never becomes an
    # identifier. The same URL named in the story itself is still extracted.
    body, _ = _split_sponsored_links(ascii_digits(text or ""), platform)
    return _extract(body, platform)


# The types whose pattern admits a match only beside an English context word.
# Untranslated text rarely has that word, so for these alone a match found
# only in the translation is kept.
_CONTEXT_WORD_TYPES = frozenset({"PAN", "BANK_ACCOUNT"})


def extract_identifiers_from(
    source: str, translation: str | None, platform: str = ""
) -> list[IdentifierMatch]:
    """Identifiers of an item, read from its source text and its translation.

    The source text is the reliable copy: it covers the whole item, and
    translation can mangle a UPI ID or a phone number, so a value with one
    wrong digit that only the translation shows would link sources falsely.
    A match found only in the translation is therefore kept only for a type
    that needs an English context word (PAN, bank account). Where both texts
    find a value, it is kept once, at the higher confidence.
    """
    best: dict[tuple[str, str], IdentifierMatch] = {}
    for match in extract_identifiers(source, platform):
        best[(match.identifier_type, match.normalized_value)] = match
    for match in extract_identifiers(translation or "", platform):
        key = (match.identifier_type, match.normalized_value)
        kept = best.get(key)
        if kept is None:
            if match.identifier_type in _CONTEXT_WORD_TYPES:
                best[key] = match
        elif match.confidence > kept.confidence:
            best[key] = match
    return list(best.values())


def sponsored_only_identifiers(text: str, platform: str = "") -> list[IdentifierMatch]:
    """Identifiers that come only from the text's ad target URLs.

    These are what extract_identifiers produced for the text before it learned
    to skip ads, and no longer produces. A backfill deletes them from rows
    extracted earlier.
    """
    body, targets = _split_sponsored_links(ascii_digits(text or ""), platform)
    if not targets:
        return []
    kept = {(m.identifier_type, m.normalized_value) for m in _extract(body, platform)}
    return [
        m
        for m in _extract(targets, platform)
        if (m.identifier_type, m.normalized_value) not in kept
    ]


def _extract(text: str, platform: str) -> list[IdentifierMatch]:
    """Run every identifier pattern over text, with no ad handling."""
    if not text or not text.strip():
        return []

    results: list[IdentifierMatch] = []
    seen: set[tuple[str, str]] = set()  # (type, normalized_value)

    def _add(id_type: str, raw: str, normalized: str, confidence: float) -> None:
        key = (id_type, normalized)
        if key not in seen:
            seen.add(key)
            results.append(
                IdentifierMatch(
                    identifier_type=id_type,
                    raw_value=raw,
                    normalized_value=normalized,
                    confidence=confidence,
                )
            )

    # --- UPI (before EMAIL to mark UPI domains) ---
    upi_normalized: set[str] = set()
    for m in _RE_UPI.finditer(text):
        raw = m.group(1)
        norm = raw.lower()
        upi_normalized.add(norm)
        _add("UPI", raw, norm, 1.0)

    # --- EMAIL (exclude UPI matches) ---
    for m in _RE_EMAIL.finditer(text):
        raw = m.group(1)
        norm = raw.lower()
        # Skip if this is a UPI ID
        if norm in upi_normalized:
            continue
        # Also check if the domain part is a UPI bank suffix
        domain = norm.split("@", 1)[1] if "@" in norm else ""
        if domain in UPI_BANK_SUFFIXES:
            continue
        _add("EMAIL", raw, norm, 1.0)

    # --- PHONE_IN ---
    for m in _RE_PHONE_IN.finditer(text):
        raw = m.group(0)
        digits = _normalize_phone(raw)
        if len(digits) != 10:
            continue
        if digits[0] not in "6789":
            continue
        # Confidence based on context
        has_prefix = _has_prefix(text, m.start())
        has_context = _has_context(text, m.start(), _PHONE_CONTEXT_WORDS, window=60)
        if has_prefix:
            confidence = 0.95
        elif has_context:
            confidence = 0.85
        else:
            confidence = 0.6
        _add("PHONE_IN", raw, digits, confidence)

    # --- PHONE_INTL (international with explicit country code) ---
    for m in _RE_PHONE_INTL.finditer(text):
        raw = m.group(1)
        normalized = _normalize_phone_intl(raw)
        if normalized is None:
            continue
        has_context = _has_context(text, m.start(), _PHONE_CONTEXT_WORDS, window=60)
        confidence = 0.95 if has_context else 0.85
        _add("PHONE_INTL", raw, normalized, confidence)

    # --- CRYPTO_BTC ---
    for m in _RE_CRYPTO_BTC.finditer(text):
        raw = m.group(1)
        _add("CRYPTO_BTC", raw, raw, 1.0)  # preserve case

    # --- CRYPTO_ETH ---
    for m in _RE_CRYPTO_ETH.finditer(text):
        raw = m.group(1)
        _add("CRYPTO_ETH", raw, raw.lower(), 1.0)

    # --- CRYPTO_TRC20 ---
    for m in _RE_CRYPTO_TRC20.finditer(text):
        raw = m.group(1)
        _add("CRYPTO_TRC20", raw, raw, 0.9)  # preserve case

    # --- SOCIAL HANDLES (@username) ---
    platform_lower = platform.lower() if platform else ""
    x_handles = _x_embed_handles(text, platform_lower)
    for m in _RE_SOCIAL_HANDLE.finditer(text):
        raw_handle = m.group(1)
        norm = raw_handle.lower()

        if platform_lower in _X_PLATFORMS or norm in x_handles:
            _add("X_HANDLE", f"@{raw_handle}", norm, 0.9)
        elif platform_lower == "instagram":
            confidence = 0.9
            _add("INSTAGRAM_HANDLE", f"@{raw_handle}", norm, confidence)
        else:
            confidence = 0.9 if platform_lower == "telegram" else 0.7
            _add("TELEGRAM_HANDLE", f"@{raw_handle}", norm, confidence)

    # --- URL_DOMAIN / social handle extraction ---
    for m in _RE_URL.finditer(text):
        raw = m.group(1)
        # Strip trailing punctuation that may have been captured
        raw = raw.rstrip(".,;:!?)")
        domain = _normalize_domain(raw)
        if not domain or "." not in domain:
            continue
        # Social platform URLs → extract as handle, not URL_DOMAIN
        social = _SOCIAL_URL_DOMAINS.get(domain)
        if social is not None:
            id_type, noise_paths = social
            path = urlparse(raw).path.strip("/").split("/")[0]
            if path and path.lower() not in noise_paths:
                _add(id_type, raw, path.lower(), 0.9)
            continue
        # Generic URLs → full domain+path as normalized_value
        _add("URL_DOMAIN", raw, _normalize_url_path(raw), 0.9)

    # --- GSTIN ---
    # Collect GSTIN normalized values to exclude PAN-like substrings later
    gstin_ranges: list[tuple[int, int]] = []
    for m in _RE_GSTIN.finditer(text):
        raw = m.group(1)
        _add("GSTIN", raw, raw.upper(), 1.0)
        gstin_ranges.append((m.start(), m.end()))

    # --- UDYAM ---
    for m in _RE_UDYAM.finditer(text):
        raw = m.group(1)
        _add("UDYAM", raw, raw.upper(), 1.0)

    # --- SEBI_REG ---
    sebi_ranges: list[tuple[int, int]] = []
    for m in _RE_SEBI_REG.finditer(text):
        raw = m.group(1)
        _add("SEBI_REG", raw, raw.upper(), 1.0)
        sebi_ranges.append((m.start(), m.end()))

    # --- IFSC ---
    ifsc_ranges: list[tuple[int, int]] = []
    for m in _RE_IFSC.finditer(text):
        raw = m.group(1)
        _add("IFSC", raw, raw.upper(), 0.95)
        ifsc_ranges.append((m.start(), m.end()))

    # --- PAN (context-required, skip if inside GSTIN/IFSC/SEBI) ---
    occupied_ranges = gstin_ranges + ifsc_ranges + sebi_ranges
    for m in _RE_PAN.finditer(text):
        # Skip if this PAN match is inside a GSTIN, IFSC, or SEBI match
        if any(s <= m.start() < e for s, e in occupied_ranges):
            continue
        raw = m.group(1)
        if not _has_context(text, m.start(), _PAN_CONTEXT_WORDS):
            continue
        _add("PAN", raw, raw.upper(), 0.8)

    # --- BANK_ACCOUNT (context-required, HIGH FP) ---
    for m in _RE_BANK_ACCOUNT.finditer(text):
        raw = m.group(1)
        digits = re.sub(r"\D", "", raw)
        if len(digits) < 9 or len(digits) > 18:
            continue
        if not _has_context(text, m.start(), _BANK_ACCOUNT_CONTEXT_WORDS):
            continue
        _add("BANK_ACCOUNT", raw, digits, 0.7)

    return results
