"""X tweets carry their author as the source - ADR 0014.

XPollingAdapter used to yield every tweet with its own adapter id as the
source_handle. No sources row matched, so ingest dropped every tweet after the
spend guard had charged for it. The source of a tweet is the account that
posted it, keyed by the author id, which survives a rename.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
import tweepy
from anveshak.social.adapters.base import SourceAdapterBase
from anveshak.social.adapters.x_adapter import XPollingAdapter
from anveshak.social.settings import settings

pytestmark = pytest.mark.unit


def _tweet(tweet_id: str, author_id: str | None, text: str = "IAF jets near LoC") -> tweepy.Tweet:
    data: dict = {
        "id": tweet_id,
        "text": text,
        "edit_history_tweet_ids": [tweet_id],
        "created_at": "2026-11-20T10:00:00.000Z",
        "lang": "en",
    }
    if author_id is not None:
        data["author_id"] = author_id
    return tweepy.Tweet(data)


def _user(user_id: str, username: str, name: str) -> tweepy.User:
    return tweepy.User({"id": user_id, "username": username, "name": name})


def _make_adapter(response: tweepy.Response, *, allowed: bool = True) -> XPollingAdapter:
    adapter = XPollingAdapter(MagicMock())
    client = MagicMock()
    client.search_recent_tweets = AsyncMock(return_value=response)
    guard = MagicMock()
    guard.check_and_increment = AsyncMock(return_value=allowed)
    adapter._client = client
    adapter._spend_guard = guard
    return adapter


def _response(tweets: list[tweepy.Tweet], users: list[tweepy.User] | None) -> tweepy.Response:
    includes = {"users": users} if users is not None else {}
    return tweepy.Response(data=tweets, includes=includes, errors=[], meta={})


async def _collect(adapter: XPollingAdapter) -> list:
    return [item async for item in adapter.collect(["IAF"], [], "topic-1")]


class TestOnlySearchAdaptersRegisterSources:
    def test_base_default_is_strict(self):
        assert SourceAdapterBase.registers_sources is False

    def test_x_polling_registers_sources(self):
        assert XPollingAdapter.registers_sources is True


class TestSearchRequestsAuthors:
    async def test_search_expands_the_author(self):
        adapter = _make_adapter(_response([], []))
        await _collect(adapter)
        kwargs = adapter._client.search_recent_tweets.await_args.kwargs
        assert kwargs["expansions"] == ["author_id"]
        assert set(kwargs["user_fields"]) >= {"username", "name"}
        assert "author_id" in kwargs["tweet_fields"]


class TestSourceIsTheAuthor:
    async def test_source_handle_is_the_account_url_by_author_id(self):
        adapter = _make_adapter(
            _response([_tweet("1", "42")], [_user("42", "border_watch", "Border Watch")])
        )
        [item] = await _collect(adapter)
        assert item.source_handle == "https://x.com/i/user/42"
        assert item.source_handle != adapter.adapter_id
        assert item.author_id == "42"
        assert item.author_handle == "border_watch"

    async def test_name_shows_display_name_when_it_differs(self):
        adapter = _make_adapter(
            _response([_tweet("1", "42")], [_user("42", "border_watch", "Border Watch")])
        )
        [item] = await _collect(adapter)
        assert item.source_name == "@border_watch (Border Watch)"

    async def test_name_is_username_only_when_display_name_matches(self):
        adapter = _make_adapter(
            _response([_tweet("1", "42")], [_user("42", "leh_reporter", "leh_reporter")])
        )
        [item] = await _collect(adapter)
        assert item.source_name == "@leh_reporter"

    async def test_author_missing_from_includes_falls_back_to_the_id(self):
        adapter = _make_adapter(_response([_tweet("1", "42")], []))
        with structlog.testing.capture_logs() as logs:
            [item] = await _collect(adapter)
        assert item.source_handle == "https://x.com/i/user/42"
        assert item.source_name == "X user 42"
        assert item.author_handle is None
        assert any(
            e["event"] == "x.author.not_expanded" and e["log_level"] == "warning" for e in logs
        )

    async def test_response_with_no_includes_falls_back_to_the_id(self):
        adapter = _make_adapter(_response([_tweet("1", "42")], None))
        [item] = await _collect(adapter)
        assert item.source_name == "X user 42"

    async def test_tweet_with_no_author_is_skipped(self):
        adapter = _make_adapter(
            _response(
                [_tweet("1", None, "no author here"), _tweet("2", "42", "has an author")],
                [_user("42", "border_watch", "Border Watch")],
            )
        )
        with structlog.testing.capture_logs() as logs:
            items = await _collect(adapter)
        assert [i.raw_text for i in items] == ["has an author"]
        assert any(e["event"] == "x.tweet.no_author" for e in logs)


class TestGuardChargesForAuthors:
    async def test_charge_is_worst_case_of_one_author_per_tweet(self):
        adapter = _make_adapter(_response([], []))
        with (
            patch.object(settings, "x_max_results", 10),
            patch.object(settings, "x_user_read_units", 2),
        ):
            await _collect(adapter)
        assert adapter._spend_guard.check_and_increment.await_args.kwargs["units"] == 30

    async def test_zero_user_units_charges_posts_only(self):
        adapter = _make_adapter(_response([], []))
        with (
            patch.object(settings, "x_max_results", 10),
            patch.object(settings, "x_user_read_units", 0),
        ):
            await _collect(adapter)
        assert adapter._spend_guard.check_and_increment.await_args.kwargs["units"] == 10

    async def test_refused_charge_makes_no_api_call(self):
        adapter = _make_adapter(_response([], []), allowed=False)
        assert await _collect(adapter) == []
        adapter._client.search_recent_tweets.assert_not_awaited()


class TestSettingsInvariant:
    def test_one_call_always_fits_the_monthly_cap(self):
        """A call the cap can never permit would silently stop X for good."""
        assert (
            settings.x_max_results * (1 + settings.x_user_read_units) <= settings.x_monthly_read_cap
        )

    def test_user_read_units_is_not_negative(self):
        assert settings.x_user_read_units >= 0


class TestAccountControlledNamesAreCleaned:
    """The account owner writes the display name, and analysts read it."""

    async def test_bidi_and_zero_width_characters_are_removed(self):
        spoof = "PIB‮ Fact​ Check⁦"
        adapter = _make_adapter(_response([_tweet("1", "42")], [_user("42", "pib_fc", spoof)]))
        [item] = await _collect(adapter)
        assert item.source_name == "@pib_fc (PIB Fact Check)"

    async def test_long_display_name_is_capped(self):
        adapter = _make_adapter(
            _response([_tweet("1", "42")], [_user("42", "longname", "A" * 500)])
        )
        [item] = await _collect(adapter)
        assert item.source_name == f"@longname ({'A' * 100})"

    async def test_display_name_never_stands_alone(self):
        """Without a valid username the source is named by id, not by display name."""
        adapter = _make_adapter(
            _response([_tweet("1", "42")], [_user("42", "not a username!", "PIB Fact Check")])
        )
        [item] = await _collect(adapter)
        assert item.source_name == "X user 42"
        assert item.author_handle is None

    async def test_non_numeric_author_id_is_skipped(self):
        """tweepy parses author_id as int today. The adapter does not rely on it,
        because the id goes into the source URL."""
        tweet = MagicMock(id="1", text="t", author_id="42/../evil", created_at=None)
        tweet.public_metrics = {}
        adapter = _make_adapter(_response([tweet], []))
        assert await _collect(adapter) == []

    async def test_username_past_the_documented_length_keeps_its_name(self):
        adapter = _make_adapter(
            _response([_tweet("1", "42")], [_user("42", "e2e_border_watch_in", "x")])
        )
        [item] = await _collect(adapter)
        assert item.source_name == "@e2e_border_watch_in (x)"
        assert item.author_handle == "e2e_border_watch_in"
