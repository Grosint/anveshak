"""Dynamic labels helper — replaces hardcoded label constants."""

from __future__ import annotations


def make_labels(domain: str = "osint", **extra: str) -> dict[str, str]:
    """Build a labels object with classification and domain.

    The object is bound to a jsonb parameter as is; the pool's codec serialises
    it, so it is never passed through json.dumps first (ADR 0012).

    Usage:
        make_labels()  # {"classification": "OPEN", "domain": "osint"}
        make_labels(domain="report", topic_id="t-1")
    """
    return {"classification": "OPEN", "domain": domain, **extra}
