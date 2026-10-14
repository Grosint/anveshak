"""Situation models - one developing story inside a Topic (#58). See ADR 0008.

Identity is stored and content is derived. Situation is the stored identity
the binding job writes; SituationSummary is what the API hands an analyst,
with figures computed from the member clusters on every read.
"""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict

from .base import AuditedModel, Labels


class Situation(AuditedModel):
    """A Topic's story, assembled from every Narrative Cluster bound to it.

    Detected, not declared: it exists whether or not an analyst has acted on
    it. name is None until the naming job has run, and is never borrowed from
    a cluster label, because cluster labels are regenerated every pass.
    """

    org_id: str
    topic_id: str
    name: Optional[str] = None
    named_at: Optional[datetime] = None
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
    clusters counts once.
    """

    model_config = ConfigDict(strict=True)

    id: str
    topic_id: str
    name: Optional[str]
    named_at: Optional[datetime]
    cluster_count: int
    independent_source_count: int
    created_at: datetime
    narratives: list[SituationNarrative]
    labels: Labels
