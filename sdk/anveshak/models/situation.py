"""Situation models - one developing story inside a Topic (#58). See ADR 0008.

Identity is stored and content is derived. Situation is the stored identity
the binding job writes; SituationSummary is what the API hands an analyst,
with figures computed from the member clusters on every read.
"""

from datetime import date, datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from .base import AuditedModel, Labels


class SituationFormerName(BaseModel):
    """A name a Situation carried before it was named again (#62).

    Kept so an analyst can reconcile notes written under an older name.
    Exists only inside Situation.name_history and SituationSummary, and
    inherits their labels.
    """

    model_config = ConfigDict(strict=True)

    name: str
    named_at: datetime
    superseded_at: datetime


class Situation(AuditedModel):
    """A Topic's story, assembled from every Narrative Cluster bound to it.

    Detected, not declared: it exists whether or not an analyst has acted on
    it. name is None until the naming job has run, and is never borrowed from
    a cluster label, because cluster labels are regenerated every pass.

    A name is frozen once chosen (#62). It is replaced only when membership
    has turned over past the configured fraction of named_cluster_ids, the
    clusters it was chosen from, and the name it replaces moves into
    name_history, oldest first.
    """

    org_id: str
    topic_id: str
    name: Optional[str] = None
    named_at: Optional[datetime] = None
    named_cluster_ids: list[str] = Field(default_factory=list)
    name_history: list[SituationFormerName] = Field(default_factory=list)
    archived_at: Optional[datetime] = None


class SituationNarrative(BaseModel):
    """A Narrative Cluster bound into a Situation, as the list shows it.

    Drill-down detail, not identity: the label is the cluster's current one
    and changes every clustering pass, which is why it is never a Situation's
    name. Exists only inside SituationSummary and inherits its labels.
    """

    model_config = ConfigDict(strict=True)

    id: str
    label: str


class SituationPhase(str, Enum):
    """Where a Situation stands in its own life (#64), derived on read.

    Every date it is derived from is a Publication Time. There is
    deliberately no event phase: Anveshak observes that a date was stated,
    never that an event occurred.
    """

    # Activity inside the quiet window, and neither of the phases below.
    FORMING = "forming"
    # A mobilisation call whose stated date is still ahead of Reference Time,
    # or which was published inside the quiet window.
    MOBILISING = "mobilising"
    # No signal and no member content published inside the quiet window.
    QUIET = "quiet"
    # New convergence after a silence longer than the resurgent window.
    RESURGENT = "resurgent"


class SituationWarning(BaseModel):
    """How early a stated date was knowable, and how long it was watched (#64).

    warning_time_days is stated_date minus first_stated_at, the earliest
    Publication Time of an item stating that date: the lead time a reader of
    the open source had. observed_for_days is stated_date minus the
    Situation's earliest signal date: how long the Situation was visible
    before it. They are different claims and never substituted for each
    other. observed_for_days is None when no signal is dated before the
    stated date, since a negative figure would be detection lag, which is
    not analyst-facing.

    Absent from a Situation with no mobilisation call stating a future date,
    rather than reported as zero. Exists only inside SituationSummary and
    inherits its labels.
    """

    model_config = ConfigDict(strict=True)

    stated_date: date
    first_stated_at: datetime
    warning_time_days: int
    observed_for_days: Optional[int]


class SituationSummary(BaseModel):
    """One row of a Topic's Situation list.

    independent_source_count is distinct sources across the union of member
    clusters, counted rather than summed, so a source reporting in two member
    clusters counts once. former_names lists the names the Situation carried
    before its current one, most recent first.

    unacknowledged_signal_count is the Situation's signals still in status
    new, so an analyst sees what changed since they last looked without
    anything tracking their reading. warning is None when no mobilisation
    call states a future date.
    """

    model_config = ConfigDict(strict=True)

    id: str
    topic_id: str
    name: Optional[str]
    named_at: Optional[datetime]
    # Required, not defaulted: this model is only ever produced by the API,
    # and a default would let a response that forgot the field still
    # validate, while making the generated frontend type optional.
    former_names: list[SituationFormerName]
    cluster_count: int
    independent_source_count: int
    phase: SituationPhase
    unacknowledged_signal_count: int
    warning: Optional[SituationWarning]
    created_at: datetime
    narratives: list[SituationNarrative]
    labels: Labels


class SituationTimelineEntry(BaseModel):
    """One signal on a Situation's timeline, dated on Publication Time (#63).

    published_at is the latest Publication Time among the signal's evidence
    items: the defensible claim that by that date the evidence had been
    published. earliest_published_at opens the evidence window. Neither is
    ever the signal's creation time, which is when a detection pass ran and
    is what once placed a resurgence in a month with no new content.
    Exists only inside SituationDetail and inherits its labels.
    """

    model_config = ConfigDict(strict=True)

    signal_id: str
    signal_type: str
    description: str
    cluster_id: str
    published_at: datetime
    earliest_published_at: datetime
    evidence_item_count: int


class SituationIdentifier(BaseModel):
    """An identifier shared by two or more of a Situation's clusters (#63).

    The set an analyst judges the join by. binds_alone is whether its type
    reaches the binding threshold on its own, as a UPI ID or a phone number
    does: those are the connected set an analyst takes into an FIR. A type
    that does not, such as a news domain, only adds to a join, and is shown
    so the analyst sees everything the score was built from.
    Exists only inside SituationDetail and inherits its labels.
    """

    model_config = ConfigDict(strict=True)

    entity_type: str
    entity_text: str
    cluster_count: int
    binds_alone: bool


class SituationDetail(SituationSummary):
    """A Situation's arc, assembled from signals and content items on read (#63).

    The timeline holds only signals with dated evidence, oldest first.
    undated_item_count is the member items with no Publication Time, and
    undated_signal_count the signals whose evidence has none, both reported
    rather than silently dropped. binding_identifiers is None when the
    identifier detail could not be read: it is enrichment, and the arc is
    valid without it.
    """

    timeline: list[SituationTimelineEntry]
    undated_item_count: int
    undated_signal_count: int
    binding_identifiers: Optional[list[SituationIdentifier]]


class SituationEvidenceItem(BaseModel):
    """A content item behind a timeline entry, with its source (#63).

    published_at is None for an item with no Publication Time; it is listed
    so the evidence stays traceable, but it never dates the entry.
    source_credibility is the source's current credibility score.
    Exists only inside SituationEvidence and inherits its labels.
    """

    model_config = ConfigDict(strict=True)

    id: str
    title: Optional[str]
    url: Optional[str]
    published_at: Optional[datetime]
    source_id: str
    source_name: str
    platform: str
    source_credibility: float


class SituationEvidence(BaseModel):
    """The evidence behind one entry on a Situation's timeline (#63).

    The window runs from earliest_published_at to published_at, over the
    dated items only, and is None at both ends when no item is dated.
    """

    model_config = ConfigDict(strict=True)

    situation_id: str
    signal_id: str
    signal_type: str
    published_at: Optional[datetime]
    earliest_published_at: Optional[datetime]
    items: list[SituationEvidenceItem]
    labels: Labels
