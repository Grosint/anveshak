"""Invariant tests for Situation Binding settings - issue #60.

The weights and the threshold must not defeat each other. A threshold no
configured type can reach binds nothing, and the Topic shows one Situation per
cluster with no error. A weak type at or above the threshold binds on a shared
news domain, and the Topic collapses into one Situation.

See: .agents/skills/learned/references/threshold-and-setting-invariants.md
"""

from __future__ import annotations

import pytest
from anveshak.analyst.settings import AnalystSettings

# The extractor's vocabulary, from identifiers.py. The binding weights are
# keyed on this and nothing else.
_EXTRACTED_IDENTIFIER_TYPES = {
    "PHONE_IN",
    "PHONE_INTL",
    "UPI",
    "EMAIL",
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

# Identifiers anyone can cite: a news domain, a bank branch code, the public
# handle of an outlet. Shared by unrelated stories as a matter of course.
_PUBLIC_TYPES = {"URL_DOMAIN", "IFSC", "X_HANDLE", "INSTAGRAM_HANDLE", "FACEBOOK_HANDLE"}

# The identifier_convergence signal's display vocabulary. A weight keyed on
# one of these matches no extracted_entities row.
_DISPLAY_VOCABULARY = {"UPI_ID", "PHONE", "CRYPTO_WALLET"}


@pytest.mark.unit
class TestSituationBindingInvariants:
    def test_the_threshold_is_reachable_by_a_single_configured_type(self):
        s = AnalystSettings()
        assert max(s.situation_binding_weights.values()) >= s.situation_binding_threshold, (
            f"no identifier type reaches the binding threshold "
            f"({s.situation_binding_threshold}), so no two clusters ever bind"
        )

    def test_the_threshold_is_positive(self):
        """At zero, two clusters sharing nothing would bind."""
        assert AnalystSettings().situation_binding_threshold > 0.0

    def test_a_url_domain_cannot_bind_on_its_own(self):
        s = AnalystSettings()
        assert s.situation_binding_weights["URL_DOMAIN"] < s.situation_binding_threshold

    def test_public_types_cannot_bind_even_together(self):
        """Every cluster in a Watch Space cites the same news sites and handles.

        A pair sharing all of them at once must still stay two Situations,
        or public identifiers collapse a Topic as surely as one domain would.
        """
        s = AnalystSettings()
        combined = sum(s.situation_binding_weights.get(t, 0.0) for t in _PUBLIC_TYPES)
        assert combined < s.situation_binding_threshold, combined

    def test_a_upi_id_binds_on_its_own(self):
        s = AnalystSettings()
        assert s.situation_binding_weights["UPI"] >= s.situation_binding_threshold

    def test_weights_are_keyed_on_the_extractor_vocabulary(self):
        keys = set(AnalystSettings().situation_binding_weights)
        assert not keys & _DISPLAY_VOCABULARY
        assert keys <= _EXTRACTED_IDENTIFIER_TYPES, keys - _EXTRACTED_IDENTIFIER_TYPES

    def test_no_weight_is_negative(self):
        assert all(w >= 0.0 for w in AnalystSettings().situation_binding_weights.values())

    def test_weights_are_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("SITUATION_BINDING_WEIGHTS", '{"UPI": 2.5}')
        monkeypatch.setenv("SITUATION_BINDING_THRESHOLD", "2.0")
        s = AnalystSettings()
        assert s.situation_binding_weights == {"UPI": 2.5}
        assert s.situation_binding_threshold == 2.0


@pytest.mark.unit
class TestTheApiReadsTheSameWeights:
    """The detail page shows which identifiers bound a Situation (#63).

    It reads the weights and threshold the binder used. Defaults that drift
    apart would show an analyst a type as binding that the binder ignores, or
    hide one it used.
    """

    def test_the_api_default_matches_the_analyst_default(self):
        from anveshak.api.settings import Settings as ApiSettings

        api, analyst = ApiSettings(), AnalystSettings()
        assert api.situation_binding_weights == analyst.situation_binding_weights
        assert api.situation_binding_threshold == analyst.situation_binding_threshold

    def test_both_read_the_same_environment_variable(self, monkeypatch):
        from anveshak.api.settings import Settings as ApiSettings

        monkeypatch.setenv("SITUATION_BINDING_WEIGHTS", '{"UPI": 2.5}')
        monkeypatch.setenv("SITUATION_BINDING_THRESHOLD", "2.0")
        for s in (ApiSettings(), AnalystSettings()):
            assert s.situation_binding_weights == {"UPI": 2.5}
            assert s.situation_binding_threshold == 2.0
