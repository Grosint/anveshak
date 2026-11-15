"""scripts/reextract_content.py: what one stored item becomes."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from anveshak.scraper.derive import derive_content

pytestmark = pytest.mark.unit


def _load():
    path = Path(__file__).resolve()
    while not (path / "uv.lock").is_file():
        path = path.parent
    spec = importlib.util.spec_from_file_location(
        "reextract_content", path / "scripts" / "reextract_content.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rx = _load()

BODY = "Police probe into the Kaziranga collision found the speed limiter had been removed. " * 3


def _plan(**overrides):
    args = dict(
        platform="web",
        stored_hash="old",
        stored_raw_chars=9000,
        body=BODY,
        declared_title="Kaziranga crash",
        rss_min_chars=200,
    )
    args.update(overrides)
    return rx.plan_item(**args)


def test_new_text_is_replaced_with_derived_fields() -> None:
    outcome, derived = _plan()
    assert outcome == rx.REPLACED
    assert derived == derive_content(BODY, "Kaziranga crash")


def test_same_hash_is_unchanged() -> None:
    outcome, derived = _plan(stored_hash=derive_content(BODY).content_hash)
    assert (outcome, derived) == (rx.UNCHANGED, None)


def test_web_item_without_a_body_is_unfetchable() -> None:
    assert _plan(body=None) == (rx.UNFETCHABLE, None)


def test_rss_item_holding_its_feed_summary_is_kept() -> None:
    # The poll keeps a feed summary when the page fetch fails or is a paywall.
    assert _plan(platform="rss", body=None, stored_raw_chars=173) == (rx.KEPT_SUMMARY, None)


def test_rss_item_holding_page_clutter_is_unfetchable() -> None:
    assert _plan(platform="rss", body=None, stored_raw_chars=9000) == (rx.UNFETCHABLE, None)


@pytest.mark.parametrize(
    ("typed", "escaped"),
    [("Hindu", "Hindu"), ("100%", "100\\%"), ("a_b", "a\\_b"), ("x\\y", "x\\\\y")],
)
def test_source_filter_escapes_like_wildcards(typed: str, escaped: str) -> None:
    assert rx.escape_like(typed) == escaped
