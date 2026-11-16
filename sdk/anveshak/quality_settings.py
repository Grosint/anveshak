"""Thresholds for the content quality classifier, anveshak.quality (ADR 0011).

A settings class in the SDK rather than a field on a service settings object,
because every service that inserts a content item classifies it, and none of
them owns the rules. The env names are the ones the analyst read before, so
existing .env files keep working.

Every field here feeds the ruleset hash in anveshak.quality.current_ruleset.
Adding a threshold means adding it here, and the hash picks it up without
further work, so a row decided under the old value is found by
scripts/reclassify_quality.py.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class QualitySettings(BaseSettings):
    """Thresholds that decide whether a content item is usable."""

    # Words, not characters: a character floor only measures volume in Latin
    # script and rejected compact Hindi that an English equal cleared.
    # 8, not 12: a one-sentence Telugu item counts 8 words and a Tamil one 9,
    # because Dravidian agglutination packs into one word what English spreads
    # over three. tests/unit/test_word_counter.py pins every supported language
    # above this floor.
    content_min_words: int = 8
    # Unique words over total words, averaged over consecutive windows of
    # content_unique_ratio_window_words words. Catches a navigation menu
    # repeated down the page.
    content_min_unique_word_ratio: float = 0.4
    # Over a whole text the ratio falls as the text grows, because function
    # words recur, so a whole-text ratio rejects every long article: on
    # 2026-11-16 it rejected 37 of 514 live articles, at 0.23 to 0.40, all of
    # them real. Over 100-word windows the same articles measured 0.49 or more,
    # and a twenty-item menu repeated down the page 0.20. A text no longer
    # than one window is measured whole.
    content_unique_ratio_window_words: int = 100
    # Punctuation characters over total characters. Catches separator-heavy
    # link lists.
    content_max_punctuation_ratio: float = 0.3
    # Clean text at least this many characters long is exempt from the
    # clean-to-raw ratio rule, and from that rule only. HTML-heavy sites
    # produce legitimately low ratios for real articles.
    content_ratio_waiver_min_chars: int = 500
    # Clean text under this fraction of the raw page is boilerplate with a
    # sliver of content left over. Scraped pages only.
    content_min_clean_ratio: float = 0.08

    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")
