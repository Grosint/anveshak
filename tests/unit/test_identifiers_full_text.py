"""Identifiers come from the whole source text, in any digit script.

Before this, identifiers were read from the translated head of an item only.
NLLB can mangle a UPI ID or a phone number, the untranslated rest was never
searched, and a number written in Devanagari digits was never matched.

pytest.mark.unit: pure functions.
"""

from __future__ import annotations

import pytest
from anveshak.analyst.identifiers import (
    ascii_digits,
    extract_identifiers,
    extract_identifiers_from,
)

pytestmark = pytest.mark.unit

# Devanagari 9876543210, built from code points.
_DEVANAGARI_PHONE = "".join(chr(0x0966 + int(d)) for d in "9876543210")


def _pairs(matches) -> set[tuple[str, str]]:
    return {(m.identifier_type, m.normalized_value) for m in matches}


class TestDigitScripts:
    def test_devanagari_digit_phone_is_found(self):
        text = f"संपर्क करें {_DEVANAGARI_PHONE} पर"
        assert ("PHONE_IN", "9876543210") in _pairs(extract_identifiers(text))

    @pytest.mark.parametrize(
        "zero",
        [0x0660, 0x06F0, 0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6, 0x0D66],
    )
    def test_every_supported_digit_block_maps_to_ascii(self, zero: int):
        assert ascii_digits("".join(chr(zero + n) for n in range(10))) == "0123456789"

    def test_mapping_keeps_length_and_other_text(self):
        text = f"फ़ोन {_DEVANAGARI_PHONE}."
        mapped = ascii_digits(text)
        assert len(mapped) == len(text)
        assert mapped == "फ़ोन 9876543210."


class TestSourceAndTranslation:
    def test_identifier_only_in_the_source_tail_is_found(self):
        head = "यह एक लंबा लेख है. " * 100
        source = head + "भुगतान fraud.pay@okaxis पर करें."
        translation = "This is a long article."  # covers the head only
        assert ("UPI", "fraud.pay@okaxis") in _pairs(extract_identifiers_from(source, translation))

    def test_value_found_in_both_texts_is_stored_once_at_the_higher_confidence(self):
        source = "कॉल करें 9876543210"
        translation = "Call on WhatsApp number 9876543210"
        merged = extract_identifiers_from(source, translation)

        phones = [m for m in merged if m.identifier_type == "PHONE_IN"]
        assert len(phones) == 1
        best = max(
            m.confidence
            for text in (source, translation)
            for m in extract_identifiers(text)
            if m.identifier_type == "PHONE_IN"
        )
        assert phones[0].confidence == best

    def test_missing_translation_is_skipped(self):
        assert _pairs(extract_identifiers_from("9876543210", None)) == {("PHONE_IN", "9876543210")}


class TestTranslationOnlyMatches:
    def test_a_number_only_the_translation_shows_is_not_stored(self):
        # NLLB changed one digit: the mangled number would link sources falsely.
        source = "कॉल करें 9876543210"
        translation = "Call 9876543219"
        pairs = _pairs(extract_identifiers_from(source, translation))
        assert ("PHONE_IN", "9876543210") in pairs
        assert ("PHONE_IN", "9876543219") not in pairs

    def test_a_pan_only_the_translation_exposes_is_stored(self):
        source = "उसका पैन ABCDE1234F है"
        translation = "His PAN card number is ABCDE1234F"
        # The Hindi word for PAN is not an English context word, so the source
        # alone yields nothing.
        assert ("PAN", "ABCDE1234F") not in _pairs(extract_identifiers(source))
        assert ("PAN", "ABCDE1234F") in _pairs(extract_identifiers_from(source, translation))
