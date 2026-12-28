# A placeholder source handle drops every item, after the spend

## Pattern

An adapter that finds content by search, not by account, has no registered source to name.
Filling `source_handle` with a stand-in, such as its own adapter id, looks harmless.
Ingest resolves the handle to a `sources` row and drops the item when none matches.
Nothing creates a row for the stand-in, so every item is dropped as `social.ingest.unknown_source`.

On a paid API it is worse than nothing.
The X spend guard charges before the search, so every poll spent up to `X_MAX_RESULTS` reads and stored zero items.
It stayed hidden because `X_ADAPTER_ENABLED=false` everywhere, and unit tests never ran the adapter's output through ingest.

## When it applies

Any adapter whose `collect` yields a `source_handle` that does not come from the platform data of the item.
Today that is X (fixed, ADR 0014) and Bluesky (`bluesky.py`, still open).

## Why a placeholder row is not the fix

Creating one `sources` row for the stand-in stops the drops.
`independent_source_count` counts distinct `source_id`, so every account then counts as one source.
A story carried by fifty independent accounts reads as one voice, and never fires a signal on X.

## Fix

The source is the account that posted the item, keyed by the platform's durable id.
Set `registers_sources = True` on the adapter, so ingest creates the row on first sight.
Put `author_handle` in the labels, so the coordination detectors can see the accounts.
See `docs/adr/0014-x-source-is-the-posting-account.md`.

## Anti-pattern

```python
yield RawItem(..., source_handle=self.adapter_id)  # matches no row, so ingest drops it
```

## Test the seam

Drive the real `poll_social_topic` with a stubbed platform client against the test DB.
A unit test of the adapter alone passes, because the handle is a valid string.
`tests/integration/test_x_search_source.py` is the model, and `tests/contracts/test_registering_adapter_source_handle.py` refuses the stand-in.
