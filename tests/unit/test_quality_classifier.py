"""The single content quality classifier, anveshak.quality.classify (ADR 0011).

Ported from the two classifiers it replaces: the analyst's is_quality_content
(tests/unit/test_content_quality.py) and the scraper's score_content_quality
(the quality parts of tests/unit/test_scraper_clean.py). Their fixtures are kept
verbatim, so a verdict that changed in the merge shows up here as a changed
expectation with a reason rather than as a silently rewritten fixture.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from anveshak.quality import (
    OVERRIDE_RULESET,
    ContentOrigin,
    QualityVerdict,
    classify,
    current_ruleset,
    is_nav_icon_garbage,
    is_paywall_page,
    origin_for,
    override_verdict,
)
from anveshak.quality_settings import QualitySettings
from anveshak.text import count_words

pytestmark = pytest.mark.unit

SCRAPED = ContentOrigin.SCRAPED_PAGE
SOCIAL = ContentOrigin.SOCIAL_POST

# The shipped defaults, spelled out, so a test does not depend on whatever
# CONTENT_* variables the shell running the suite happens to export.
DEFAULTS = QualitySettings(
    content_min_words=8,
    content_min_unique_word_ratio=0.4,
    content_max_punctuation_ratio=0.3,
    content_ratio_waiver_min_chars=500,
    content_min_clean_ratio=0.08,
    content_unique_ratio_window_words=100,
)


def verdict(clean: str, *, raw: str | None = None, origin: ContentOrigin = SOCIAL) -> tuple:
    """Classify under the default thresholds and return (quality, gate)."""
    result = classify(clean if raw is None else raw, clean, origin=origin, settings=DEFAULTS)
    return (result.quality, result.gate)


def _corpus_items() -> list[dict]:
    """The golden corpus, found by walking up to the directory that holds it."""
    relative = Path("corpora") / "synthetic_cockroach_janta_party.jsonl"
    root = Path(__file__).resolve()
    while not (root / relative).exists():
        assert root != root.parent, f"{relative} not found above {__file__}"
        root = root.parent
    return [
        json.loads(line)
        for line in (root / relative).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


ARTICLE = (
    "India conducted a successful test of the BrahMos supersonic cruise missile "
    "from a naval destroyer in the Arabian Sea on Thursday. The missile hit its "
    "designated target with precision, according to the defence ministry statement."
)


class TestVerdictShape:
    def test_verdict_is_frozen_and_carries_the_ruleset(self):
        result = classify(ARTICLE, ARTICLE, origin=SCRAPED, settings=DEFAULTS)
        assert isinstance(result, QualityVerdict)
        assert result.quality == "good"
        assert result.gate == "passed"
        assert result.ruleset == current_ruleset(DEFAULTS)
        with pytest.raises(AttributeError):
            result.quality = "low_quality"  # type: ignore[misc]

    def test_ruleset_is_version_colon_eight_hex(self):
        version, _, digest = current_ruleset(DEFAULTS).partition(":")
        assert version.isdigit() and int(version) >= 1
        assert len(digest) == 8
        int(digest, 16)


# ---------------------------------------------------------------------------
# Rule 1: origin exemptions
# ---------------------------------------------------------------------------


class TestOriginExemptions:
    def test_tipline_is_good_however_short(self):
        assert verdict("help", origin=ContentOrigin.TIPLINE) == ("good", "exempt_tipline")

    def test_empty_tipline_is_still_exempt(self):
        """A person sent it on purpose; a photo tip can arrive with no text."""
        assert verdict("", origin=ContentOrigin.TIPLINE) == ("good", "exempt_tipline")

    def test_media_is_good_however_short(self):
        assert verdict("lol", origin=ContentOrigin.MEDIA) == ("good", "exempt_media")

    def test_exemption_wins_over_every_rule(self):
        paywall = TestPaywall.THEHINDU_PAYWALL
        assert verdict(paywall, origin=ContentOrigin.MEDIA) == ("good", "exempt_media")


# ---------------------------------------------------------------------------
# Rule 2: too_short, counted in words across every script
# ---------------------------------------------------------------------------


class TestTooShort:
    def test_short_text_rejected(self):
        assert verdict("Hello world") == ("low_quality", "too_short")

    def test_empty_and_blank_rejected(self):
        assert verdict("") == ("low_quality", "too_short")
        assert verdict("   ") == ("low_quality", "too_short")

    def test_none_clean_text_rejected(self):
        result = classify("raw", None, origin=SCRAPED, settings=DEFAULTS)  # type: ignore[arg-type]
        assert (result.quality, result.gate) == ("low_quality", "too_short")

    def test_wordless_text_rejected_by_length_not_a_second_gate(self):
        assert verdict("A" * 200) == ("low_quality", "too_short")

    def test_zero_word_floor_degrades_rather_than_dividing_by_zero(self):
        """CONTENT_MIN_WORDS=0 must not raise ZeroDivisionError in the ratios."""
        zero = DEFAULTS.model_copy(update={"content_min_words": 0})
        result = classify("!!!", "!!!", origin=SOCIAL, settings=zero)
        assert (result.quality, result.gate) == ("low_quality", "too_short")


# Verbatim from corpora/synthetic_cockroach_janta_party.jsonl, the nine items
# the old 100-character gate rejected. Every one is Hindi, every one carries
# 16 or more words, and every one clears the unique-word-ratio floor.
HINDI_CORPUS_ITEMS = [
    "CJP के नाम से वायरल परिपत्र फ़र्ज़ी निकला। यह परिपत्र संगठन ने जारी नहीं किया है।",
    "लाठीचार्ज की न्यायिक जांच के आदेश दिए गए हैं। जांच रिपोर्ट तीन महीने में देनी होगी।",
    "शिक्षा मंत्री ने शुक्रवार को इस्तीफ़ा दे दिया। इस्तीफ़े में आंदोलन का कोई ज़िक्र नहीं है।",
    "रांची पुलिस ने CJP मार्च की अनुमति देने से इनकार कर दिया। संगठन ने कहा कि वह मार्च करेगा।",
    "भोपाल पुलिस ने CJP मार्च की अनुमति देने से इनकार कर दिया। संगठन ने कहा कि वह मार्च करेगा।",
    "दिल्ली पुलिस ने CJP मार्च की अनुमति देने से इनकार कर दिया। संगठन ने कहा कि वह मार्च करेगा।",
    "फिर से संसद चलो का ऐलान, सभी कार्यकर्ता तय तारीख़ को पहुंचें। अनुमति के लिए आवेदन दिया गया है।",
    "पुलिस ने लाठीचार्ज किया, कई कार्यकर्ता घायल हुए। यह शर्मनाक है, बैठे हुए छात्रों पर लाठी चलाई गई।",
    "संसद चलो मार्च में हज़ारों लोग शामिल हुए, पुलिस ने बैरिकेड पर रोका। मेट्रो स्टेशन चार घंटे बंद रहे।",
]


class TestScriptFairness:
    """Hindi, Arabic and CJK pass too_short at the same word floor as English."""

    @pytest.mark.parametrize("text", HINDI_CORPUS_ITEMS)
    @pytest.mark.parametrize("origin", [SCRAPED, SOCIAL])
    def test_real_hindi_item_accepted(self, text: str, origin: ContentOrigin):
        assert len(text) < 100, "fixture must stay under the old character floor"
        assert verdict(text, origin=origin) == ("good", "passed")

    def test_hindi_and_its_english_equal_agree(self):
        hindi = "रांची पुलिस ने CJP मार्च की अनुमति देने से इनकार कर दिया। संगठन ने कहा कि वह मार्च करेगा।"
        english = (
            "Ranchi police refused permission for the CJP march. "
            "The organisation said that it would march anyway."
        )
        assert len(hindi) < 100 <= len(english), "the character counts must differ"
        assert verdict(hindi) == verdict(english) == ("good", "passed")

    def test_arabic_accepted(self):
        text = (
            "أعلنت الشرطة أنها رفضت منح الترخيص للمسيرة المقررة في العاصمة "
            "يوم الجمعة، وقالت المنظمة إنها ستمضي في المسيرة على أي حال."
        )
        assert verdict(text) == ("good", "passed")

    def test_bengali_accepted(self):
        text = (
            "পুলিশ রাজধানীতে নির্ধারিত মিছিলের অনুমতি দিতে অস্বীকার করেছে বলে জানিয়েছে, "
            "এবং সংগঠনটি বলেছে তারা যেভাবেই হোক মিছিল করবে।"
        )
        assert verdict(text) == ("good", "passed")

    def test_chinese_paragraph_accepted(self):
        text = (
            "中国国防部发布最新声明表示南海局势总体稳定可控各方应当保持克制避免采取任何可能"
            "导致局势升级的行动中方将继续坚定维护国家主权和领土完整同时致力于通过对话协商"
            "和平解决有关争议中方强调南海航行自由从来不是问题"
        )
        assert verdict(text) == ("good", "passed")

    def test_a_real_cjk_sentence_passes(self):
        assert verdict("警方拒绝批准游行申请。该组织表示无论如何都会举行游行。") == (
            "good",
            "passed",
        )

    def test_very_short_cjk_rejected_because_each_ideograph_is_one_word(self):
        """Pinned, not accidental: six ideographs are six words, under the floor of 8."""
        assert verdict("警方拒绝游行") == ("low_quality", "too_short")


# ---------------------------------------------------------------------------
# Rule 3: paywall
# ---------------------------------------------------------------------------


class TestPaywall:
    THEHINDU_PAYWALL = (
        "You are logged in\n"
        "Loading...\n"
        "LOGOUT\n"
        "You don't have any Active Subscription.\n"
        "\n"
        "Subscribed with another email? Logout and Login with that one.\n"
        "Your active subscription(s) Account subscription benefits alongside Premium..."
    )

    def test_thehindu_paywall_detected(self):
        assert is_paywall_page(self.THEHINDU_PAYWALL) is True
        assert verdict(self.THEHINDU_PAYWALL, origin=SCRAPED) == ("low_quality", "paywall")

    def test_real_article_not_flagged(self):
        article = (
            "China conducted military exercises near Taiwan on Wednesday, "
            "involving naval and air assets in a display that analysts said "
            "was intended to signal displeasure with recent diplomatic moves. "
            "The PLA Eastern Theatre Command confirmed the drills."
        )
        assert is_paywall_page(article) is False

    def test_empty_text(self):
        assert is_paywall_page("") is False

    def test_generic_paywall(self):
        text = (
            "Subscribe to read the full article.\n"
            "Premium content is available to subscribers only.\n"
            "Sign in to read this premium member exclusive."
        )
        assert is_paywall_page(text) is True

    def test_article_mentioning_subscription_not_flagged(self):
        text = (
            "Netflix announced new subscription tiers today, with premium content "
            "being made available to a wider audience. The company said subscribers "
            "would benefit from lower prices across all regions."
        )
        assert is_paywall_page(text) is False
        assert verdict(text) == ("good", "passed")

    def test_paywall_phrases_in_raw_text_alone_reject(self):
        """The cleaner strips paywall lines, so the raw page is checked too."""
        clean = ARTICLE
        assert verdict(clean, raw=self.THEHINDU_PAYWALL + "\n" + clean, origin=SCRAPED) == (
            "low_quality",
            "paywall",
        )

    def test_paywall_with_long_text_still_rejected(self):
        paywall_text = (
            "You don't have any active subscription. "
            "Subscribed with another email? Logout and login with that one. "
            "Your active subscription benefits include full access to all "
            "articles, premium content, and subscriber only features. "
            "Account subscription benefits are managed from your profile. "
            "Please sign in to continue reading this article. " * 3
        )
        assert len(paywall_text) >= 500
        assert verdict(paywall_text, origin=SCRAPED) == ("low_quality", "paywall")


# ---------------------------------------------------------------------------
# Rule 4: nav_icon
# ---------------------------------------------------------------------------


class TestNavIcon:
    def test_ndtv_arrow_nav_detected(self):
        text = "arrow-down comments printer search bell top-nav right-arrow left-arrow arrow-down"
        assert is_nav_icon_garbage(text) is True

    def test_ndtv_mixed_garbage(self):
        text = (
            "arrow-down comments printer search bell top-nav right-arrow "
            "left-arrow arrow-down , Why Reservation For Their Children?: "
            "Supreme Court"
        )
        assert is_nav_icon_garbage(text) is True

    def test_real_article_not_flagged(self):
        text = (
            "India's Supreme Court ruled on reservation policies affecting "
            "children of government employees. The landmark judgment sets "
            "new precedent for affirmative action in education."
        )
        assert is_nav_icon_garbage(text) is False

    def test_military_article_with_directional_words_not_flagged(self):
        text = (
            "The fighter jet turned left and executed a right banking maneuver "
            "before descending to search for the target below."
        )
        assert is_nav_icon_garbage(text) is False

    def test_short_text_not_flagged(self):
        assert is_nav_icon_garbage("hello") is False
        assert is_nav_icon_garbage("") is False

    def test_social_share_icons(self):
        text = "share facebook twitter whatsapp telegram copy-link email print bookmark"
        assert is_nav_icon_garbage(text) is True

    def test_nav_icon_gate(self):
        nav = (
            "arrow-down comments printer search bell top-nav right-arrow "
            "left-arrow menu close hamburger share facebook twitter whatsapp "
        ) * 3
        assert verdict(nav, origin=SCRAPED) == ("low_quality", "nav_icon")


# ---------------------------------------------------------------------------
# Rules 5 and 6: unique_ratio and punctuation
# ---------------------------------------------------------------------------


class TestUniqueRatio:
    def test_navigation_boilerplate_rejected(self):
        text = (
            "Military Diplomacy Politics Science China Future Tech Science "
            "Military Diplomacy Politics Science China Future Tech Science "
            "Military Diplomacy Politics Science China Future Tech Science "
            "Military Diplomacy Politics Science China Future Tech Science"
        )
        assert verdict(text) == ("low_quality", "unique_ratio")

    def test_repeated_menu_rejected(self):
        text = (
            "Latest China Economy Hong Kong Asia Business Tech Lifestyle World Opinion Video Sport "
        ) * 3
        assert verdict(text) == ("low_quality", "unique_ratio")

    def test_long_repeated_menu_no_longer_passes_on_length(self):
        """The bug ADR 0011 fixes: the 500-character waiver let this through.

        The scraper waived every rule after nav_icon for clean text of 500
        characters or more, so a long repeated menu was stored as good while
        the analyst refused to embed it.
        """
        menu = "Home News Sports Business Technology Lifestyle Videos Photos " * 12
        assert len(menu) >= 500
        assert verdict(menu, raw="x" * 20_000, origin=SCRAPED) == ("low_quality", "unique_ratio")

    @pytest.mark.parametrize("language", ["hi", "en"])
    def test_long_real_text_passes_although_words_recur(self, language: str):
        """Calibration finding, 2026-11-16: 37 of 514 live articles failed.

        Over a whole text the unique-word ratio falls as the text grows, since
        function words recur, so every long article sank below the floor. Long
        Hindi BBC pieces sat at 0.23 to 0.40, and the analyst had already
        refused to embed all 37. The ratio is now measured over fixed windows of
        words, which a real text clears at any length and a repeated menu fails
        in every window.
        """
        text = " ".join(
            item["text"] for item in _corpus_items() if item.get("language") == language
        )
        words = count_words(text)
        assert words > 500, "fixture must be long enough for the whole-text ratio to sink"
        assert verdict(text, origin=SCRAPED) == ("good", "passed")

    def test_long_menu_of_twenty_items_fails_in_every_window(self):
        menu = (
            "News Sports Business World India Opinion Videos Photos Live Cricket "
            "Tech Auto Lifestyle Education Jobs Astrology Health Food Travel Weather "
        ) * 30
        assert verdict(menu, raw="x" * 50_000, origin=SCRAPED) == ("low_quality", "unique_ratio")

    def test_window_size_is_a_threshold(self):
        text = " ".join(item["text"] for item in _corpus_items() if item.get("language") == "hi")
        whole = DEFAULTS.model_copy(update={"content_unique_ratio_window_words": 1_000_000})
        result = classify(text, text, origin=SCRAPED, settings=whole)
        assert (result.quality, result.gate) == ("low_quality", "unique_ratio")

    def test_exactly_at_threshold_passes(self):
        """Ten words, four distinct: a ratio of exactly 0.4 is not below 0.4."""
        text = "alpha beta gamma delta alpha beta alpha beta alpha beta"
        assert count_words(text) == 10
        assert verdict(text) == ("good", "passed")


class TestPunctuation:
    TEXT = (
        "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu "
        ">>> --- ||| === *** $$$ @@@ ### ^^^ &&& <<< >>> --- ||| === *** "
        "$$$ @@@ ### ^^^ &&& <<< >>> --- ||| === *** $$$ @@@ ### ^^^ &&& "
        "<<< >>> --- ||| === *** $$$ @@@ ### ^^^ &&& <<< >>> --- ||| === "
    )

    def test_high_punctuation_rejected(self):
        assert verdict(self.TEXT) == ("low_quality", "punctuation")

    def test_unique_ratio_is_checked_before_punctuation(self):
        text = "alpha beta " * 10 + ">>> --- ||| " * 40
        assert verdict(text) == ("low_quality", "unique_ratio")


class TestKnownFalseAccept:
    """A one-shot navigation menu passes, and that is a recorded decision.

    Every word is distinct and there is no punctuation, so no rule can see it.
    The page clutter rule plan is where this closes.
    """

    def test_non_repeating_navigation_menu_is_accepted(self):
        text = (
            "Home News Sports Business Technology Lifestyle "
            "Videos Photos About Contact Subscribe Login"
        )
        assert verdict(text) == ("good", "passed"), "a new boilerplate rule landed?"


# ---------------------------------------------------------------------------
# Rule 7: the clean-to-raw ratio, scraped pages only
# ---------------------------------------------------------------------------

SHORT_DISTINCT = (
    "The defence ministry approved acquisition of six additional P-8I "
    "maritime patrol aircraft to bolster anti-submarine warfare capabilities "
    "in the Indian Ocean Region. The contract is worth approximately twelve "
    "thousand crore rupees and includes weapons systems integration."
)


class TestRatio:
    def test_low_ratio_short_text_rejected(self):
        raw = "a" * 5_000
        assert len(SHORT_DISTINCT) < 500
        assert len(SHORT_DISTINCT) / len(raw) < 0.08
        assert verdict(SHORT_DISTINCT, raw=raw, origin=SCRAPED) == ("low_quality", "ratio")

    def test_ratio_band_0_08_to_0_15_accepted(self):
        raw = "n" * 2_000
        assert 0.08 <= len(SHORT_DISTINCT) / len(raw) < 0.15
        assert verdict(SHORT_DISTINCT, raw=raw, origin=SCRAPED) == ("good", "passed")

    def test_long_clean_text_waives_the_ratio(self):
        """The waiver now waives rule 7 only, and reports passed, not bypass."""
        raw = "x" * 10_000
        clean = (
            "India conducted a major joint military exercise involving all three "
            "services in the Rajasthan desert. The exercise tested integrated "
            "operations doctrine adopted after the 2020 Galwan standoff. "
            "All branches operated under a unified theatre command structure "
            "for the first time. The Navy contributed maritime patrol assets "
            "coordinating with ground forces via encrypted satellite links. "
            "Exercise duration was 14 days with over 30,000 troops participating. "
            "The exercise validated new communication protocols and joint logistics "
            "chains across service boundaries under simulated combat conditions."
        )
        assert len(clean) >= 500
        assert len(clean) / len(raw) < 0.08
        assert verdict(clean, raw=raw, origin=SCRAPED) == ("good", "passed")

    def test_ratio_is_not_applied_to_a_social_post(self):
        """Only a scraped page has a raw text distinct from its clean text."""
        assert verdict(SHORT_DISTINCT, raw="a" * 5_000, origin=SOCIAL) == ("good", "passed")

    def test_no_raw_text_passes(self):
        assert verdict(SHORT_DISTINCT, raw="", origin=SCRAPED) == ("good", "passed")


class TestRuleOrder:
    def test_too_short_wins_over_paywall(self):
        assert verdict("subscribers only", raw=TestPaywall.THEHINDU_PAYWALL, origin=SCRAPED) == (
            "low_quality",
            "too_short",
        )

    def test_paywall_wins_over_unique_ratio(self):
        text = TestPaywall.THEHINDU_PAYWALL * 4
        assert verdict(text, origin=SCRAPED) == ("low_quality", "paywall")

    def test_punctuation_wins_over_ratio(self):
        assert verdict(TestPunctuation.TEXT, raw="z" * 50_000, origin=SCRAPED) == (
            "low_quality",
            "punctuation",
        )


# ---------------------------------------------------------------------------
# Ruleset identity
# ---------------------------------------------------------------------------


class TestRuleset:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("content_min_words", 9),
            ("content_min_unique_word_ratio", 0.41),
            ("content_max_punctuation_ratio", 0.31),
            ("content_ratio_waiver_min_chars", 501),
            ("content_min_clean_ratio", 0.09),
            ("content_unique_ratio_window_words", 120),
        ],
    )
    def test_ruleset_changes_when_any_threshold_changes(self, field: str, value: float):
        tuned = DEFAULTS.model_copy(update={field: value})
        assert current_ruleset(tuned) != current_ruleset(DEFAULTS)

    def test_ruleset_is_stable_for_equal_thresholds(self):
        assert current_ruleset(DEFAULTS) == current_ruleset(DEFAULTS.model_copy())

    def test_every_verdict_records_the_ruleset_it_was_decided_under(self):
        tuned = DEFAULTS.model_copy(update={"content_min_words": 3})
        for origin in ContentOrigin:
            assert classify("a b", "a b", origin=origin, settings=tuned).ruleset == (
                current_ruleset(tuned)
            )


class TestSettings:
    def test_reads_the_existing_env_names(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("CONTENT_MIN_WORDS", "11")
        monkeypatch.setenv("CONTENT_MIN_UNIQUE_WORD_RATIO", "0.5")
        monkeypatch.setenv("CONTENT_MAX_PUNCTUATION_RATIO", "0.2")
        loaded = QualitySettings()
        assert loaded.content_min_words == 11
        assert loaded.content_min_unique_word_ratio == 0.5
        assert loaded.content_max_punctuation_ratio == 0.2

    def test_shipped_defaults(self, monkeypatch: pytest.MonkeyPatch):
        for name in QualitySettings.model_fields:
            monkeypatch.delenv(name.upper(), raising=False)
        assert QualitySettings() == DEFAULTS

    def test_min_words_below_smallest_genuine_corpus_item(self, monkeypatch: pytest.MonkeyPatch):
        """The shipped floor must not eat the golden corpus."""
        monkeypatch.delenv("CONTENT_MIN_WORDS", raising=False)
        counts = [count_words(item["text"]) for item in _corpus_items()]
        assert counts, "corpus parsed to zero items"
        assert QualitySettings().content_min_words < min(counts)

    def test_waiver_and_ratio_are_sane(self):
        assert DEFAULTS.content_ratio_waiver_min_chars > 0
        assert 0.0 < DEFAULTS.content_min_clean_ratio < 1.0
        assert 0.0 < DEFAULTS.content_min_unique_word_ratio <= 1.0
        assert 0.0 < DEFAULTS.content_max_punctuation_ratio < 1.0
        assert DEFAULTS.content_unique_ratio_window_words >= DEFAULTS.content_min_words


class TestOriginFor:
    """The origin a stored row's writer would have used, from its source platform."""

    @pytest.mark.parametrize("platform", ["rss", "web", "darkweb"])
    def test_fetched_pages_are_scraped(self, platform: str):
        assert origin_for(platform, has_media=False) is ContentOrigin.SCRAPED_PAGE

    @pytest.mark.parametrize(
        "platform", ["telegram", "youtube", "x", "twitter", "bluesky", "reddit", "whatsapp"]
    )
    def test_social_platforms_are_posts_unless_media_is_attached(self, platform: str):
        assert origin_for(platform, has_media=False) is ContentOrigin.SOCIAL_POST
        assert origin_for(platform, has_media=True) is ContentOrigin.MEDIA

    def test_tipline_is_exempt_with_or_without_media(self):
        assert origin_for("tipline", has_media=True) is ContentOrigin.TIPLINE

    def test_manual_upload_is_media(self):
        assert origin_for("manual", has_media=False) is ContentOrigin.MEDIA

    def test_unknown_platform_is_judged_as_a_post(self):
        """The text rules apply, the scraped-page ratio does not."""
        assert origin_for("mastodon", has_media=False) is ContentOrigin.SOCIAL_POST


class TestOverrideVerdict:
    """A verdict decided by a script that knows what the text cannot show."""

    @pytest.mark.parametrize("gate", ["unfetchable", "duplicate", "paywall"])
    def test_override_is_low_quality_under_its_own_ruleset(self, gate: str):
        verdict = override_verdict(gate)  # type: ignore[arg-type]
        assert (verdict.quality, verdict.gate, verdict.ruleset) == (
            "low_quality",
            gate,
            OVERRIDE_RULESET,
        )

    def test_override_ruleset_is_never_a_rules_ruleset(self):
        assert OVERRIDE_RULESET != current_ruleset(DEFAULTS)
        assert ":" not in OVERRIDE_RULESET
