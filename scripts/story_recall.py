"""Story recall: did a multi-source story end up in one Narrative Cluster - issue #97.

Item counts and Signal counts say how much a Replay produced. Story recall says
whether it produced the thing an analyst needs: a story that several outlets
reported, held together in one Narrative Cluster, where its independent source
count can fire a Signal.

A corpus item may carry a story_id, the story a person labelled it as
reporting. At the end of a Replay each labelled story is scored against the
final Narrative Clusters:

  counted  the story's items come from two or more Sources
  passed   at least two of those Sources have an item in one live cluster

and story recall is passed / counted. Independence counts Sources, not
platforms, the way the independent source count does: two items from one
outlet in one cluster are one Source repeating itself, so they do not make a
story pass. A Source is a handle on a platform, the key the ingest path looks
one up by.

The near-duplicate exclusion the cluster's independent source count applies is
not applied here. Story recall measures whether clustering kept the story
together, and a republished copy clustered beside its original is clustering
doing that; whether the copy should also count towards a Signal is the
independent source count's question, not this one.

Eligibility comes from the corpus and the outcome from the database. A story
whose second Source was dropped at ingest still counts, and fails, rather than
quietly leaving the denominator: a missing item is a miss the run should show.

A corpus with no story_id has no story recall at all, never a recall of zero,
so an unlabelled Replay does not read as one where clustering kept nothing.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Mapping, Sequence

import asyncpg
import structlog

from scripts.import_corpus import CorpusItem, to_raw_item

log = structlog.get_logger(__name__)

# Where every labelled item ended up. The cluster is read only when it is
# live: every reader of narrative_clusters filters archived_at IS NULL, so an
# item in an archived cluster is in no cluster an analyst or the signal engine
# can see.
SQL_STORY_PLACEMENTS = """
    SELECT ci.content_hash, ci.source_id, nc.id AS cluster_id
    FROM content_items ci
    LEFT JOIN narrative_clusters nc
      ON nc.id = ci.narrative_cluster_id AND nc.archived_at IS NULL
    WHERE ci.topic_id = $1
      AND ci.content_hash = ANY($2::text[])
"""

# The hash ignores Capture Time, but a RawItem cannot be built without one.
_HASH_ONLY_CAPTURED_AT = datetime(1970, 1, 1, tzinfo=UTC)


class StoryRecallError(ValueError):
    """Story recall was asked for something the corpus cannot answer."""


@dataclass(frozen=True)
class Placement:
    """Where one stored content item ended up: its Source and its live cluster."""

    source_id: str
    cluster_id: str | None


@dataclass(frozen=True)
class StoryRecall:
    """The story outcome of one Replay.

    passed, failed and single_source hold story ids in sorted order, so two
    runs of the same corpus print the same lines. must_pass holds each named
    story with its outcome, in the order the operator named them.
    """

    passed: tuple[str, ...]
    failed: tuple[str, ...]
    single_source: tuple[str, ...]
    must_pass: tuple[tuple[str, bool], ...] = ()

    @property
    def recall(self) -> float | None:
        """Share of multi-source stories that passed, or None where there are none.

        None rather than zero: with nothing to score, zero would claim that
        clustering split every story.
        """
        return len(self.passed) / self.counted if self.counted else None

    @property
    def counted(self) -> int:
        """Stories with two or more Sources, the denominator of recall."""
        return len(self.passed) + len(self.failed)

    @property
    def must_pass_failed(self) -> tuple[str, ...]:
        return tuple(story for story, passed in self.must_pass if not passed)


def corpus_content_hash(item: CorpusItem) -> str:
    """The content hash the import stores for this item."""
    return to_raw_item(item, captured_at=_HASH_ONLY_CAPTURED_AT).content_hash()


def _story_sources(items: Sequence[CorpusItem]) -> dict[str, set[tuple[str, str]]]:
    """Each labelled story's Sources, as the corpus names them."""
    sources: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for item in items:
        if item.story_id is not None:
            sources[item.story_id].add((item.source.handle, item.source.platform))
    return sources


def verify_must_pass(items: Sequence[CorpusItem], must_pass: Sequence[str]) -> None:
    """Refuse a must-pass story the corpus cannot score.

    Run before a Replay resets, since a Replay takes hours: a story id with a
    typo, or one whose items all come from one Source, can never pass, and
    finding that out at the end would waste the run.
    """
    sources = _story_sources(items)
    for story in must_pass:
        if story not in sources:
            raise StoryRecallError(
                f"must-pass story {story!r} labels no item in the corpus. "
                "Check the story_id against the corpus."
            )
        if len(sources[story]) < 2:
            raise StoryRecallError(
                f"must-pass story {story!r} is reported by one Source only, so it "
                "can never pass. Story recall counts stories with two or more "
                "independent Sources."
            )


def score_stories(
    items: Sequence[CorpusItem],
    placements: Mapping[str, Placement],
    *,
    must_pass: Sequence[str] = (),
) -> StoryRecall | None:
    """Score each labelled story against where its items ended up.

    placements maps a content hash to the row stored under it. An item with no
    row never arrived, so it is in no cluster. Returns None when no item carries
    a story_id.
    """
    sources = _story_sources(items)
    if not sources:
        return None

    # Clusters per story, each with the Sources the story has in it. Read off
    # the stored row rather than the corpus line, because two items with the
    # same body are one row carrying one Source.
    in_cluster: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for item in items:
        if item.story_id is None:
            continue
        placement = placements.get(corpus_content_hash(item))
        if placement is not None and placement.cluster_id is not None:
            in_cluster[item.story_id][placement.cluster_id].add(placement.source_id)

    passed: list[str] = []
    failed: list[str] = []
    single_source: list[str] = []
    for story in sorted(sources):
        if len(sources[story]) < 2:
            single_source.append(story)
        elif any(len(held) >= 2 for held in in_cluster[story].values()):
            passed.append(story)
        else:
            failed.append(story)

    kept = set(passed)
    return StoryRecall(
        passed=tuple(passed),
        failed=tuple(failed),
        single_source=tuple(single_source),
        must_pass=tuple((story, story in kept) for story in must_pass),
    )


async def measure_story_recall(
    pool: asyncpg.Pool,
    topic_id: str,
    items: Sequence[CorpusItem],
    *,
    must_pass: Sequence[str] = (),
) -> StoryRecall | None:
    """Story recall over the Topic's final Narrative Clusters."""
    labelled = [item for item in items if item.story_id is not None]
    if not labelled:
        return None
    hashes = sorted({corpus_content_hash(item) for item in labelled})
    rows = await pool.fetch(SQL_STORY_PLACEMENTS, topic_id, hashes)
    placements = {
        row["content_hash"]: Placement(
            source_id=str(row["source_id"]),
            cluster_id=str(row["cluster_id"]) if row["cluster_id"] is not None else None,
        )
        for row in rows
    }
    missing = len(hashes) - len(placements)
    if missing:
        # Each one fails its story. Saying so separates "clustering split the
        # story" from "the item never reached this Topic", which the dedup
        # rule causes when another Topic already holds the same body.
        log.warning(
            "replay.story_items_missing",
            topic_id=topic_id,
            missing=missing,
            reason="a labelled item has no row in this Topic, so it is in no cluster",
        )
    return score_stories(items, placements, must_pass=must_pass)


def story_recall_lines(recall: StoryRecall | None) -> list[str]:
    """The lines a Replay prints for story recall, under its other counts.

    Every story is named rather than counted, so a failed one can be opened
    and inspected without rerunning anything.
    """
    if recall is None:
        return ["story recall: none, no corpus item carries a story_id"]

    value = recall.recall
    if value is None:
        lines = ["story recall: none, no labelled story has two or more Sources"]
    else:
        lines = [
            f"story recall: {value:.2f}, {len(recall.passed)} of {recall.counted} "
            "multi-Source stories in one Narrative Cluster"
        ]
    for heading, stories in (
        ("passed", recall.passed),
        ("failed", recall.failed),
        ("one Source only, not counted", recall.single_source),
    ):
        if stories:
            lines.append(f"  {heading}: {', '.join(stories)}")
    for story, passed in recall.must_pass:
        lines.append(f"  must-pass {story}: {'passed' if passed else 'FAILED'}")
    return lines
