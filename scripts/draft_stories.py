"""Draft story groups for a labelling sheet - issue #100.

The labelling export pre-fills story_id with these drafts, so the maintainer
corrects groups rather than building them from nothing. A draft is a starting
point only: every draft id starts with "draft-", and the import refuses one,
so a group reaches a frozen golden set only once the maintainer has renamed it.

Two items are alike when their titles and their named entities overlap. An
item's features are the words of its title, in any script, and the words of
the proper-noun spans in its English title and in the opening of its English
text: the translation for an item that has one, the text otherwise. A proper
noun is found by its capital letter, so extraction is plain string work on
CPU, needs no model, and treats a golden set on disk and live Content Items the
same way. On the 163 items of the frozen border set still in the database, it
groups as well as the spaCy entities the analyst stored for them (pairwise F1
0.83 for both, measured with an earlier version of this module).

Two kinds of feature are left out, because they repeat across one Source's
items whatever the story: the words of the item's own Source name, as in the
byline "Amar Ujala Network", and that Source's boilerplate, a feature far more
common in its items than in other Sources' (see BOILERPLATE_SHARE).

Each feature is weighted by its inverse document frequency in the set being
exported, so a name every item carries, such as "India" in an India Pakistan
Topic, joins nothing. Likeness is the weighted Jaccard of two feature sets.
Groups are built by average-linkage agglomeration: the most alike pair of
groups merges first, and merging stops when no pair reaches DRAFT_THRESHOLD.
Average rather than single linkage, because a chain of pairwise matches would
otherwise join stories that share one person.

No group spans more than DRAFT_WINDOW of Publication Time, from its earliest
item to its latest, so two items further apart than that are never drafted
together, even through a chain of items between them. An item with no
Publication Time does not stretch a group's span.

Stdlib only, so a golden-set export still needs nothing beyond the standard
library.
"""

from __future__ import annotations

import heapq
import html
import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

DRAFT_PREFIX = "draft-"

# A news story is reported, followed up and commented on within about three
# days; an item later than that is a new story, even about the same people.
DRAFT_WINDOW = timedelta(days=3)

# Calibrated on the frozen border set (311 items, 33 labelled stories). Pairwise
# precision and recall against the maintainer's stories were 0.55 and 0.90 at
# 0.08, 0.65 and 0.81 at 0.10, 0.76 and 0.71 at 0.12. 0.12 favours precision:
# in a spreadsheet, joining two drafts is one find-and-replace, while taking a
# wrong item out of a draft is an edit per row.
DRAFT_THRESHOLD = 0.12

# The opening of the English text read for proper nouns. A news item names its
# subject early; reading further adds names of background figures.
LEAD_CHARS = 800

# Title words shorter than this carry no story.
MIN_WORD = 3

STOPWORDS = frozenset(
    """
    about after amid and are been before but can could down for from had has have
    her his how into its just more most new not now over said says than that the
    their them then these they this those under was were what when where who why
    will with would
    में लिए बाद साथ क्या कैसे नहीं बीच रहे रही किया करने
    """.split()
)

# A capitalised run of words, such as "Musadik Malik" or "Nitish Setu".
PROPER_NOUN = re.compile(r"[A-Z][\w'’-]*(?:\s+[A-Z][\w'’-]*)*")

# Capitalised only because a sentence or a byline starts with them.
NOT_NAMES = frozenset(
    """
    The A An In On At It He She They This That But And Or For With As After
    Before When While If What Who How Why Where Mr Ms Dr Read Also Author Image
    Getty Published Reading Watch Explained According Did Does Has Have Is Are
    Was Were Will Can Updated
    """.split()
)

# Dates are not names; spaCy labels them DATE, not PERSON or ORG.
DATE_WORDS = frozenset(
    """
    january february march april may june july august september october november
    december monday tuesday wednesday thursday friday saturday sunday
    jan feb mar apr jun jul aug sep sept oct nov dec mon tue wed thu fri sat sun
    ist utc gmt
    """.split()
)

# A feature on at least this share of one Source's items, and at least
# BOILERPLATE_RATIO times as common there as in the other Sources, is that
# Source's boilerplate: a byline, a section label, a promotion linked from every
# article. the420 links "FCRF Launches Certified Chief Risk Officer (CRO)
# Program" from 80 of its 122 cyber fraud items, and would otherwise draft
# unrelated items into one group. The ratio keeps the subject of a narrow Topic,
# which every Source carries.
BOILERPLATE_SHARE = 0.25
BOILERPLATE_RATIO = 4.0
# A Source with fewer items than this has no share to speak of.
BOILERPLATE_MIN_ITEMS = 8

WORD = re.compile(r"\w+")
SLUG_WORD = re.compile(r"[a-z0-9]+")


def _words(text: str) -> list[str]:
    return [
        word
        for word in (w.lower() for w in WORD.findall(text))
        if len(word) >= MIN_WORD and word not in STOPWORDS
    ]


def _names(text: str) -> set[str]:
    names: set[str] = set()
    for span in PROPER_NOUN.findall(text):
        tokens = span.split()
        while tokens and tokens[0] in NOT_NAMES:
            tokens.pop(0)
        names.update(word for word in _words(" ".join(tokens)) if word not in DATE_WORDS)
    return names


def _english(item: dict[str, Any]) -> tuple[str, str]:
    """The item's title and text to read names from.

    A translated item gives its translation and no title, since the title is
    in the original language. Any other item gives its own title and text.
    """
    translated = item.get("translated_text")
    if item.get("language", "en") != "en" and translated:
        return "", html.unescape(translated)
    return _title(item), html.unescape(item.get("text") or "")


def _title(item: dict[str, Any]) -> str:
    # Some feeds store entities in titles, "Gold&#039;s share", and "039" is no word.
    return html.unescape(item.get("title") or "")


def features(item: dict[str, Any], lead: int | None = LEAD_CHARS) -> set[str]:
    """The words of the title and the names in the first `lead` characters of the text.

    lead=None reads the whole text, where a Source's boilerplate sits.
    """
    title, text = _english(item)
    words = {"title:" + word for word in _words(_title(item))}
    # A name in an English title counts twice, as a title word and as a name.
    # Measured on the border set, that weight helps: without it pairwise F1 at
    # DRAFT_THRESHOLD falls from 0.73 to 0.69.
    words.update("name:" + name for name in _names(title) | _names(text[:lead]))
    return words


def _source(item: dict[str, Any]) -> str:
    return item.get("source_id") or item.get("source") or ""


def _own_name(item: dict[str, Any]) -> set[str]:
    """The item's Source naming itself, as in the byline "Amar Ujala Network", is no story."""
    words = _words(item.get("source") or "")
    return {prefix + word for word in words for prefix in ("title:", "name:")}


def boilerplate(items: Sequence[dict[str, Any]]) -> dict[str, set[str]]:
    """For each Source, the features that are its boilerplate rather than a story."""
    by_source: dict[str, list[set[str]]] = defaultdict(list)
    for item in items:
        by_source[_source(item)].append(features(item, lead=None))
    counts = {
        source: Counter(f for item_features in sets for f in item_features)
        for source, sets in by_source.items()
    }
    total = Counter[str]()
    for count in counts.values():
        total.update(count)
    noise: dict[str, set[str]] = {}
    for source, count in counts.items():
        size, rest = len(by_source[source]), len(items) - len(by_source[source])
        # With one Source in the set, its boilerplate and the Topic look alike.
        if size < BOILERPLATE_MIN_ITEMS or rest == 0:
            continue
        noise[source] = {
            feature
            for feature, n in count.items()
            if n / size >= BOILERPLATE_SHARE
            and n / size >= BOILERPLATE_RATIO * (total[feature] - n) / rest
        }
    return noise


class _Groups:
    """Average-linkage agglomeration over a sparse likeness matrix."""

    def __init__(self, published: Sequence[datetime | None]) -> None:
        self.members: dict[int, list[int]] = {index: [index] for index in range(len(published))}
        # The earliest and latest Publication Time of each group, when it has one.
        self.span: dict[int, tuple[datetime, datetime] | None] = {
            index: (time, time) if time is not None else None
            for index, time in enumerate(published)
        }
        # Total likeness between the members of two groups, both ways round.
        self.total: dict[int, dict[int, float]] = defaultdict(dict)
        self.heap: list[tuple[float, int, int, int, int]] = []

    def link(self, a: int, b: int, likeness: float) -> None:
        self.total[a][b] = self.total[b][a] = likeness
        self._push(a, b)

    def _push(self, a: int, b: int) -> None:
        sizes = len(self.members[a]) * len(self.members[b])
        average = self.total[a][b] / sizes
        heapq.heappush(self.heap, (-average, a, b, len(self.members[a]), len(self.members[b])))

    def _current(self, a: int, b: int, size_a: int, size_b: int) -> bool:
        # A group only grows, so an entry whose sizes still match is not stale.
        return (
            a in self.members
            and b in self.members
            and len(self.members[a]) == size_a
            and len(self.members[b]) == size_b
        )

    def merge_while(self, threshold: float) -> list[list[int]]:
        while self.heap:
            negative, a, b, size_a, size_b = heapq.heappop(self.heap)
            if -negative < threshold:
                break
            if not self._current(a, b, size_a, size_b):
                continue
            span = self._joined_span(a, b)
            if span is not None and span[1] - span[0] > DRAFT_WINDOW:
                # A span only widens, so this pair can never merge; drop it.
                continue
            self._merge(a, b, span)
        return list(self.members.values())

    def _joined_span(self, a: int, b: int) -> tuple[datetime, datetime] | None:
        spans = [span for span in (self.span[a], self.span[b]) if span is not None]
        if not spans:
            return None
        return min(s[0] for s in spans), max(s[1] for s in spans)

    def _merge(self, a: int, b: int, span: tuple[datetime, datetime] | None) -> None:
        self.members[a].extend(self.members.pop(b))
        self.span[a] = span
        del self.span[b]
        absorbed = self.total.pop(b)
        del self.total[a][b]
        for other, likeness in absorbed.items():
            if other == a:
                continue
            del self.total[other][b]
            joined = self.total[a].get(other, 0.0) + likeness
            self.total[a][other] = self.total[other][a] = joined
        for other in self.total[a]:
            self._push(a, other)


def _name_group(
    members: Sequence[int],
    item_features: Sequence[set[str]],
    weight: dict[str, float],
    taken: set[str],
) -> str:
    """draft- plus the two words the group most shares, so the maintainer sees the story."""
    counts = Counter(feature for index in members for feature in item_features[index])
    # Shared by most members first, then a title word, which reads as the story.
    ranked = sorted(
        counts,
        key=lambda f: (-counts[f], not f.startswith("title:"), -weight[f], f),
    )
    words: list[str] = []
    for feature in ranked:
        word = feature.split(":", 1)[1]
        if SLUG_WORD.fullmatch(word) and word not in words:
            words.append(word)
        if len(words) == 2:
            break
    base = DRAFT_PREFIX + ("-".join(words) if words else "story")
    name, suffix = base, 2
    while name in taken:
        name, suffix = f"{base}-{suffix}", suffix + 1
    taken.add(name)
    return name


def _published(item: dict[str, Any]) -> datetime | None:
    """Publication Time from its ISO string, read as UTC when it carries no offset.

    A hand-edited golden set may drop the offset, and a time without one cannot
    be compared with a time that has one.
    """
    value = item.get("published_at")
    if not value:
        return None
    published = datetime.fromisoformat(value)
    return published if published.tzinfo is not None else published.replace(tzinfo=UTC)


def draft_story_ids(items: Sequence[dict[str, Any]]) -> list[str | None]:
    """A draft story_id for each item, in order; None for an item alike to no other."""
    noise = boilerplate(items)
    per_item = [
        features(item) - noise.get(_source(item), set()) - _own_name(item) for item in items
    ]
    frequency = Counter(feature for item_features in per_item for feature in item_features)
    weight = {feature: math.log(len(items) / count) for feature, count in frequency.items()}

    by_feature: dict[str, list[int]] = defaultdict(list)
    for index, item_features in enumerate(per_item):
        for feature in item_features:
            if weight[feature] > 0:
                by_feature[feature].append(index)
    candidates = {
        (a, b)
        for indexes in by_feature.values()
        for position, a in enumerate(indexes)
        for b in indexes[position + 1 :]
    }

    groups = _Groups([_published(item) for item in items])
    for a, b in sorted(candidates):
        shared = sum(weight[feature] for feature in per_item[a] & per_item[b])
        either = sum(weight[feature] for feature in per_item[a] | per_item[b])
        groups.link(a, b, shared / either)

    drafts: list[str | None] = [None] * len(items)
    taken: set[str] = set()
    for members in sorted(groups.merge_while(DRAFT_THRESHOLD), key=min):
        if len(members) < 2:
            continue
        name = _name_group(members, per_item, weight, taken)
        for index in members:
            drafts[index] = name
    return drafts
