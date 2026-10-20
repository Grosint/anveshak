# ADR 0008: A Situation is detected, a Case is declared

- Status: Accepted
- Date: 2026-10-13

## Context

The detection engine works and its output is invisible.

For the Watch Space `Youth Grievance`, the engine had already recorded a complete arc: reading circles converging across three independent sources in May, spreading across campuses through June, hardening into stated demands, then a public call naming a date ten days ahead, all dated on Publication Time and all sourced.
Reading that arc required an ad hoc `JOIN` from `signals` to `narrative_clusters` run by hand against the database.
No view, endpoint or page presents a narrative as one dated story.
The Topic workspace lists clusters, and a cluster is not a story.

Three properties of the existing rows make the story unreadable even to someone willing to write the query.

The same story is split across three clusters.
Centroid cosine between them is 0.2756 to 0.5580, so no similarity threshold and no merge will join them, yet they share a UPI ID, two Telegram handles, a phone number, a crypto wallet and a domain.
Note added later (issue #67): that overlap is synthetic, planted by `scripts/seed_youth_grievance_capabilities.sql`, and no collected item carries it.
The decision does not rest on it, since binding is the mechanism and the seed only supplies evidence for a walkthrough.
Their independent source counts of 10, 8 and 7 are reported separately, which understates the one thing the product exists to measure.

Cluster labels are regenerated on every clustering pass and overwritten in place.
One cluster was successively `Youth Grievance: cjp`, `Student Grievance Movement Expansion`, `Student Union CJP Demands & Grievances` and `Protests against education policy reforms`.
A timeline cannot be built on an identity that changes underneath it, and an analyst cannot tell those are one story.

Signal rows are stamped with Reference Time, not with the publication time of their evidence.
Dated that way, this arc appears to resurge on 2026-09-16 at an independent source count of 10.
No member content was published after 2026-07-30.
The September convergence is a clustering run under the real clock re-firing on the same items, and any timeline built on `signals.created_at` would show an event that did not happen.

A Case already exists for the long-running investigation an analyst commits to, with a case number, an analyst-owned title that no job overwrites, notes, an audit log and content matching against a frozen centroid.
It is the wrong home for this.
A Case requires an analyst to create it, and the gap being closed is that nothing is visible before an analyst acts.
The `tracker_signals` table makes the point: the read path and the Signals tab exist, nothing ever writes a row, and the tab renders "No signals linked to this case" forever.

## Decision

**A Situation is the assembled story. It is detected, always present, and read-only in substance.**

Identity is stored and content is not.
A `situations` row holds the id, the name, when it was named, and its labels; a `situation_clusters` table holds membership.
The timeline, the phase, the pooled independent source count, the warning time and the claims are computed from `signals` and `content_items` on every read.
Storing the computed arc would create a cache that can disagree with its own evidence, and the whole value of this object is that it cannot.

Identity has to be stored rather than derived, because the name is consumed outside the request that renders it.
Stance scoring runs in an ARQ worker and needs a stable target, and a name recomputed per request is not one.

**A Situation spans clusters, bound by shared identifiers weighted by type.**

Binding on embedding distance was rejected because the live data proves it cannot work: the three clusters telling one story are as far apart as unrelated ones.
Binding on any shared identifier was rejected because every cluster in a Watch Space cites the same few news domains, so a flat rule collapses a Topic into one meaningless Situation.
Weights live in `settings.py`, never in service code, per architectural rule 6.

Membership is recomputed each pass.
A cluster whose binding score falls leaves, and a Situation whose membership empties is archived rather than deleted, matching how `narrative_clusters.archived_at` already behaves and keeping the id stable for anything referencing it.
Splitting and merging whole Situations is deliberately not designed yet, because one Topic with content is not enough evidence to design it from.

**The name is chosen once, with the whole arc in view.**

One LLM call over the full membership at creation, validated through a Pydantic model per architectural rule 9, then frozen with `named_at`.
Superseded candidates are kept as history so an analyst can see what a Situation used to be called.
Re-naming happens on analyst action, or when membership turns over past a configured fraction, and never on an ordinary clustering pass.

Freezing the first cluster label instead was rejected: the earliest label is the one generated from the least content, and here it would have been the fallback `Youth Grievance: cjp`.
The defect was never that labels are LLM-generated, it was that they are generated per pass over partial content and overwritten.

**Every date an analyst reads is a Publication Time.**

A signal is placed on the timeline at the latest publication time among its evidence items, which is the defensible claim that by that date N independent sources had published.
The evidence window is available on drill-down.
Items without a publication time are excluded and reported as a footnote count, as the Sentiment Timeline already does.

**The pooled independent source count is distinct sources across the union of member clusters**, counted rather than summed or maximised, per the existing definition of ISC.

**A Situation never spans Topics.**

A Case already owns that reach and has the case number, notes and audit log that justify it.
Duplicating the reach would also widen the org isolation surface: every cross-topic query would need `t1.org_id = t2.org_id`, and one missed sub-query leaks across organisations.

## Consequences

Cluster labels stay disposable, and that is now deliberate rather than a defect.
The unstable name was never worth fixing in place, because the Situation above it is what needed a name.

Stance gains a stable target, which is the precondition for ADR 0009.

A Situation is derived, so the September phantom cannot recur: there is no stored arc to go stale, and no path that dates evidence by detection time.

Promotion from Situation to Case becomes the single analyst write that turns a detected story into a committed investigation, and it is the obvious place to finally populate `tracker_signals`.
