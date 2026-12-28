"""ContentItem model — a scraped/ingested piece of open-source content."""

from datetime import UTC, datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from .base import AuditedModel


class ExtractedEntity(BaseModel):
    """An NLP-extracted entity from a content item."""

    model_config = ConfigDict(strict=True)

    entity_type: str  # PERSON|ORG|LOCATION|FACILITY|DATE|EVENT
    entity_text: str
    confidence: float = 1.0
    language: str = "en"


class ContentItem(AuditedModel):
    """A single piece of ingested open-source content.

    content_hash is the deduplication key — SHA-256 of normalised clean_text.
    Inserts use ON CONFLICT(content_hash) DO NOTHING.
    """

    model_config = ConfigDict(strict=True)
    topic_id: Optional[str] = None  # associated topic (set after backfill)
    source_id: str
    raw_text: str
    clean_text: str  # trafilatura-extracted clean text
    language: str = "en"  # detected language code
    content_hash: str  # SHA-256 of normalised clean_text — MANDATORY
    url: Optional[str] = None
    captured_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    credibility_score_at_capture: float = 50.0
    extracted_entities: list[ExtractedEntity] = Field(default_factory=list)
    # Translation — populated by analyst service for non-English content
    translated_text: Optional[str] = (
        None  # English translation of clean_text (None if original is English)
    )
    translation_model: Optional[str] = None  # model used for translation (audit trail)
    # Offset in clean_text where the next translation chunk starts. None when
    # the translation is complete, which is when the item is clustered.
    translation_pending_from: Optional[int] = Field(default=None, ge=0)
    # When the item entered the pending state or last advanced in it.
    translation_pending_since: Optional[datetime] = None
    # Publication time as the platform stated it. None means the platform gave
    # none, and it stays None: captured_at is collection time, and conflating
    # the two is what made a timeline built on captured_at untruthful.
    published_at: Optional[datetime] = None
    # Stance toward the item's narrative cluster and hostility intensity.
    # Columns rather than labels metadata because the Sentiment Timeline
    # aggregates them per day across the whole table. See migration 006.
    # supporting | opposing | neutral | unsupported_language
    stance: Optional[str] = None
    hostility: Optional[float] = None  # 0.0 to 1.0, None when not measured
    # embedding stored in PostgreSQL directly as vector — not in this model
