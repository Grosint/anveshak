"""Situation models - one developing story inside a Topic (#58). See ADR 0008.

Identity is stored and content is derived. Situation is the stored identity
the binding job writes; SituationSummary is what the API hands an analyst,
with figures computed from the member clusters on every read.
"""

from datetime import datetime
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


class SituationSummary(BaseModel):
    """One row of a Topic's Situation list.

    independent_source_count is distinct sources across the union of member
    clusters, counted rather than summed, so a source reporting in two member
    clusters counts once. former_names lists the names the Situation carried
    before its current one, most recent first.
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
    created_at: datetime
    narratives: list[SituationNarrative]
    labels: Labels
