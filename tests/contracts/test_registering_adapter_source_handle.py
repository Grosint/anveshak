"""An adapter that registers sources yields a real account as each item's source.

ingest registers whatever source_handle a registers_sources adapter yields as a
new sources row (ADR 0014). If such an adapter yields one fixed value, its own
adapter_id or a setting, every item lands on one shared row. Every account
then counts as one source in independent_source_count, which defeats the
reason the adapter registers sources at all.

Deny by default: an adapter that declares registers_sources must have a driver
here that runs its collect path on stubbed platform data. A new registering
adapter with no driver fails this test until one is written.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
import tweepy
from anveshak.social import adapters as adapters_pkg
from anveshak.social.adapters.base import RawItem, SourceAdapterBase
from anveshak.social.adapters.x_adapter import XPollingAdapter
from anveshak.social.settings import settings

pytestmark = pytest.mark.contract


def _registering_adapters() -> list[type[SourceAdapterBase]]:
    for module in pkgutil.iter_modules(adapters_pkg.__path__):
        importlib.import_module(f"{adapters_pkg.__name__}.{module.name}")
    found: list[type[SourceAdapterBase]] = []
    pending = list(SourceAdapterBase.__subclasses__())
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        if cls.registers_sources:
            found.append(cls)
    return found


async def _drive_x_polling() -> tuple[SourceAdapterBase, list[RawItem]]:
    adapter = XPollingAdapter(MagicMock())
    tweets = [
        tweepy.Tweet(
            {
                "id": str(i),
                "text": f"post {i}",
                "author_id": author,
                "edit_history_tweet_ids": [str(i)],
            }
        )
        for i, author in enumerate(["101", "102", "103"])
    ]
    users = [
        tweepy.User({"id": "101", "username": "first", "name": "First"}),
        tweepy.User({"id": "102", "username": "second", "name": "second"}),
    ]  # 103 is missing from includes: the fallback path must also be per account
    client = MagicMock()
    client.search_recent_tweets = AsyncMock(
        return_value=tweepy.Response(data=tweets, includes={"users": users}, errors=[], meta={})
    )
    guard = MagicMock()
    guard.check_and_increment = AsyncMock(return_value=True)
    adapter._client = client
    adapter._spend_guard = guard
    items = [item async for item in adapter.collect(["post"], [], "topic-1")]
    return adapter, items


DRIVERS: dict[type[SourceAdapterBase], Callable[[], Awaitable[tuple]]] = {
    XPollingAdapter: _drive_x_polling,
}


def _setting_values() -> set[str]:
    return {str(v) for v in settings.model_dump().values() if isinstance(v, (str, int)) and v}


def test_every_registering_adapter_has_a_driver():
    missing = [cls.__name__ for cls in _registering_adapters() if cls not in DRIVERS]
    assert not missing, f"registers_sources adapters with no contract driver: {missing}"


@pytest.mark.parametrize("adapter_cls", list(DRIVERS), ids=lambda c: c.__name__)
async def test_source_handle_is_never_the_adapter_or_a_setting(adapter_cls):
    adapter, items = await DRIVERS[adapter_cls]()
    assert items, "driver yielded nothing, so the contract checked nothing"
    forbidden = {adapter.adapter_id, adapter.platform} | _setting_values()
    for item in items:
        assert item.source_handle not in forbidden
        assert item.source_name, "a registered source needs a name an analyst can read"


@pytest.mark.parametrize("adapter_cls", list(DRIVERS), ids=lambda c: c.__name__)
async def test_distinct_authors_get_distinct_sources(adapter_cls):
    _, items = await DRIVERS[adapter_cls]()
    assert len({i.source_handle for i in items}) == len({i.author_id for i in items})
