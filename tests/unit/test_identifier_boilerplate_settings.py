"""Invariant tests for the Key Identifiers chrome threshold - issue #78.

An identifier one news source repeats on at least this many of its items in a
topic is treated as site chrome. At 1, every identifier a news source names
even once is chrome, and Key Identifiers loses every news-sourced lead.

See: .agents/skills/learned/references/threshold-and-setting-invariants.md
"""

from __future__ import annotations

import pytest
from anveshak.api.settings import Settings


@pytest.mark.unit
class TestIdentifierBoilerplateThreshold:
    def test_one_mention_is_never_chrome(self):
        assert Settings().identifier_boilerplate_min_items >= 2

    def test_the_threshold_is_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("IDENTIFIER_BOILERPLATE_MIN_ITEMS", "25")
        assert Settings().identifier_boilerplate_min_items == 25
