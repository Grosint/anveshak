"""Invariant tests for the Situation Phase windows - issue #64.

Two windows govern the phase, one for entering quiet and one for calling
resurgent, because a single window silently forces the smaller-delta
direction. A resurgent window shorter than the quiet window would call a
Situation resurgent after a silence too short ever to have made it quiet.

See: .agents/skills/learned/references/threshold-and-setting-invariants.md
"""

from __future__ import annotations

import pytest
from anveshak.api.settings import Settings


@pytest.mark.unit
class TestSituationPhaseWindows:
    def test_the_resurgent_window_is_at_least_the_quiet_window(self):
        s = Settings()
        assert s.situation_resurgent_window_days >= s.situation_quiet_window_days, (
            f"resurgent window ({s.situation_resurgent_window_days} days) is shorter "
            f"than the quiet window ({s.situation_quiet_window_days} days), so a "
            f"Situation can resurge without ever having been quiet"
        )

    def test_the_quiet_window_is_positive(self):
        """At zero, every Situation without activity today reads as quiet."""
        assert Settings().situation_quiet_window_days > 0

    def test_both_windows_are_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("SITUATION_QUIET_WINDOW_DAYS", "7")
        monkeypatch.setenv("SITUATION_RESURGENT_WINDOW_DAYS", "45")
        s = Settings()
        assert s.situation_quiet_window_days == 7
        assert s.situation_resurgent_window_days == 45
