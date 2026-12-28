## Problem Statement

An analyst opens a Topic and sees a list of Narrative Clusters. A cluster is not a story, so the analyst cannot answer the one question the product exists to answer: what is forming here, and how much warning do I have?

For the Watch Space `Youth Grievance`, the detection engine has already recorded a complete arc. Reading circles converged across three independent sources in May. They spread across campuses through June. Demands hardened. A public call named a date ten days ahead. Every step is dated on Publication Time and every step is sourced.

Reading that arc today requires writing a JOIN from `signals` to `narrative_clusters` by hand against the database. No view, endpoint or page presents it. The detection is correct and the output is invisible.

Three properties of the stored rows make the story unreadable even to someone willing to write the query.

The same story is split across three Narrative Clusters whose centroid cosine ranges from 0.2756 to 0.5580, so no similarity threshold and no merge will ever join them.
They share a UPI ID, two Telegram handles, a phone number, a crypto wallet and a domain.
That overlap is synthetic: `scripts/seed_youth_grievance_capabilities.sql` plants it, no collected item carries any of those values, and only the UPI ID, one Telegram handle and the domain sit on clustered items in more than one cluster (issue #67).
Their independent source counts of 10, 8 and 7 are reported separately, which understates the single thing the product measures.

Cluster labels are regenerated on every clustering pass and overwritten in place. One cluster was successively `Youth Grievance: cjp`, then `Student Grievance Movement Expansion`, then `Student Union CJP Demands & Grievances`, then `Protests against education policy reforms`. An analyst cannot tell those are one story, and a timeline cannot be built on an identity that changes underneath it.

Signal rows are stamped with Reference Time rather than with the Publication Time of their evidence. Dated that way, the arc appears to resurge on 2026-09-16 at an independent source count of 10. No member content was published after 2026-07-30. The September convergence is a clustering run under the real clock re-firing on the same items, so any timeline built on signal creation time displays an event that did not happen.

## Solution

Anveshak presents a **Situation**: one developing story inside a Topic, assembled from every Narrative Cluster bound to it, shown as a single dated arc.

An analyst opening a Topic sees Situations rather than clusters. Each Situation carries a name that does not change under them, a Situation Phase, pooled independent source count, Warning Time, a timeline on Publication Time, and the claims with their sources and credibility. Clusters become a drill-down detail rather than the headline.

A Situation is detected, not declared. It exists whether or not an analyst has acted on it, which is the gap being closed. A Case remains the analyst's deliberate commitment to investigate, and promoting a Situation to a Case stays the single analyst write that turns a detected story into a committed investigation.

See ADR 0008 for the decision and its rejected alternatives.

## User Stories

1. As an analyst, I want to open a Topic and see the stories forming inside it rather than a list of clusters, so that I can tell what is happening without writing a database query.
2. As an analyst, I want each Situation to keep the same name every time I look at it, so that I can recognise a story I reviewed last week.
3. As an analyst, I want to see what a Situation used to be called, so that I can reconcile it against notes I wrote under an older name.
4. As an analyst, I want one story told across several Narrative Clusters to appear as one Situation, so that I am not shown the same event three times as three weak findings.
5. As an analyst, I want to see which identifiers bound a Situation's clusters together, so that I can judge whether the join is sound before I rely on it.
6. As an analyst, I want a Situation's independent source count to count distinct sources across all its clusters, so that the breadth figure I quote in a report is the real one.
7. As an analyst, I want to see a Situation's timeline on Publication Time, so that the dates I read are the dates the story happened rather than the dates Anveshak happened to look.
8. As an analyst, I want items with no Publication Time excluded from the timeline and reported as a count, so that I know evidence exists that could not be dated.
9. As an analyst, I want a Situation's phase stated as forming, mobilising, quiet or resurgent, so that I can triage many Situations without reading each timeline.
10. As an analyst, I want the system never to tell me an event occurred, so that I am not shown a conclusion Anveshak did not observe.
11. As an analyst, I want Warning Time shown as the lead time a reader of the open source actually had, so that I can state in a brief how early this was knowable.
12. As an analyst, I want Observed For shown separately from Warning Time, so that how long we watched is not confused with how much warning existed.
13. As an analyst, I want each entry on the timeline to name the signal type that produced it, so that I can tell convergence from a mobilisation call at a glance.
14. As an analyst, I want to click a timeline entry and see the content items behind it with their sources, so that every claim is traceable to evidence.
15. As an analyst, I want to see which Situations contain signals I have not acknowledged, so that I know what changed since I last looked without the system tracking my reading habits.
16. As an analyst, I want a Situation that goes silent to be marked quiet rather than disappearing, so that a dormant story is still findable.
17. As an analyst, I want a Situation whose clusters all fall away to be archived rather than deleted, so that a story I referenced does not vanish.
18. As an LEA cyber analyst, I want the identifiers that bind a Situation surfaced together, so that I can take phone numbers, UPI IDs and handles into an FIR as one connected set.
19. As an IB officer, I want a Situation framed as an assessment with its warning time and source breadth, so that I can brief a decision maker without a prosecution framing.
20. As an MEA analyst, I want a Situation's arc visible across its whole lifecycle, so that I can see a narrative form, spread and recur rather than only its current state.
21. As an analyst, I want Situations scoped strictly to one Topic, so that I am never shown a story assembled from another organisation's data.
22. As an analyst in a multi-organisation deployment, I want every Situation query scoped to my organisation, so that no cross-organisation content reaches me.
23. As an analyst, I want to promote a Situation to a Case, so that a detected story becomes a committed investigation with a case number and an audit trail.
24. As an analyst, I want the signals of a promoted Situation linked to the resulting Case, so that the Case's signal view is populated rather than empty.
25. As a presenter, I want the Situation view to be the same screen an analyst uses, so that a demo shows the product rather than a mock.
26. As an engineer, I want the Situation contract typed and shared, so that renaming a field breaks the build rather than silently emptying a panel.
27. As an engineer, I want identifier binding weights read from configuration, so that tuning the join does not require a code change.
28. As an engineer, I want the assembly computed at read time, so that a stored arc can never disagree with the rows beneath it.
29. As an engineer, I want the binding job to leave a log line when it declines to bind, so that an unexpected split is debuggable rather than silent.
30. As an operator, I want a Situation that renders correctly on CPU with default configuration, so that the view works on a laptop deployment.

## Implementation Decisions

**Identity is stored, content is derived.** A `situations` root entity holds id, org_id, topic_id, name, named_at and labels. A `situation_clusters` membership table links a Situation to its Narrative Clusters with the binding score that admitted each one. Everything an analyst reads is computed on every request from `signals` and `content_items`: the timeline, the phase, the pooled independent source count, Warning Time, Observed For, and the claims. Storing the computed arc was rejected because it creates a cache that can disagree with its own evidence.

Identity has to be persisted rather than derived because the name is consumed outside the request that renders it. Stance scoring runs in an ARQ worker and needs a stable target, and a name recomputed per request is not one.

Schema shape, which encodes the decision more precisely than prose:

```
situations(id, org_id, topic_id, name, named_at, name_history jsonb,
           archived_at, created_at, updated_at, labels jsonb NOT NULL)
situation_clusters(situation_id, cluster_id, binding_score, bound_at,
                   PRIMARY KEY (situation_id, cluster_id))
```

`org_id` sits on `situations` as a root entity per the multi-tenancy rule. `situation_clusters` inherits through the FK and carries no org_id. `labels` is mandatory and non-Optional per architectural rule 2.

**Situation Binding joins clusters on shared identifiers weighted by type.** The binding path runs from `extracted_entities` through `content_items.narrative_cluster_id`, so a cluster's identifiers are those carried by its member items. Weights are keyed on `extracted_entities.entity_type` and read from settings per architectural rule 6, never hardcoded.

A vocabulary trap must be avoided here.
`extracted_entities.entity_type` uses values such as `UPI`, `PHONE_IN`, `PHONE_INTL`, `TELEGRAM_HANDLE`, `URL_DOMAIN` and `CRYPTO_TRC20`.
The `identifier_convergence` signals on the Youth Grievance Topic said `CRYPTO_WALLET`, `UPI_ID` and `PHONE`.
That was not a second vocabulary: the signal copies `identifier_clusters.identifier_type`, and a seed had written those spellings there (issue #67).
No extractor writes them, so keying binding weights on them silently matches nothing.
`identifiers.IDENTIFIER_TYPES` is the vocabulary, and `tests/unit/test_seed_identifier_vocabulary.py` rejects a seed that strays from it.

Weak types such as `URL_DOMAIN` must not bind on their own, because every cluster in a Watch Space cites the same handful of news domains and a flat rule collapses a Topic into one meaningless Situation. Strong financial and messaging identifiers bind at low counts.

Binding on embedding distance was rejected on evidence: the three clusters telling one story sit at cosine 0.2756 to 0.5580, as far apart as unrelated ones.

**Membership is recomputed each pass.** A cluster whose binding score falls leaves. A Situation whose membership empties is archived rather than deleted, matching how cluster archival already works and keeping the id stable for anything referencing it. Splitting and merging whole Situations is not designed in this spec.

**The name is chosen once over the full membership.** One LLM call at creation, dispatched as an ARQ job per architectural rule 5, validated through a Pydantic model per architectural rule 9, then frozen with `named_at`. Superseded candidates are retained as history. Re-naming happens on analyst action, or when membership turns over past a configured fraction, and never on an ordinary clustering pass.

Freezing the earliest cluster label instead was rejected: the earliest label is generated from the least content, and here it would have been the fallback `Youth Grievance: cjp`. The defect was never that labels are LLM-generated, it was that they are generated per pass over partial content and overwritten.

**Every date an analyst reads is a Publication Time.** A signal is placed on the timeline at the latest Publication Time among its evidence items, which is the defensible claim that by that date N independent sources had published. The evidence window, earliest to latest, is available on drill-down. Items without a Publication Time are excluded and reported as a footnote count, matching the existing Sentiment Timeline rule. Dating by signal creation time is the defect that produces the September phantom and is explicitly forbidden.

**Pooled independent source count is distinct sources across the union of member clusters**, counted rather than summed or maximised, per the existing definition of ISC.

**Situation Phase is derived from signal types and their dates.** Forming means convergence signals only, with no mobilisation call. Mobilising means a mobilisation call exists whose stated date is still ahead of Reference Time, or which fired inside the recency window. Quiet means no new signal and no new member content inside the recency window. Resurgent means new convergence after a quiet stretch. There is no event phase, because Anveshak observes that a date was stated and never that an event occurred.

Two separate settings govern the windows, one for entering quiet and one for calling resurgent, because a single window silently forces the smaller-delta direction. An invariant test asserts the resurgent window is at least the quiet window.

**Warning Time is the stated future date minus the earliest Publication Time of an item stating it.** Observed For is the stated date minus the Situation's earliest signal date. Both are reported, never conflated. Detection lag relative to the stated date may be logged but is not analyst-facing.

**Situations are strictly Topic-scoped.** A Case already owns the span-multiple-Topics role and has the case number, notes and audit log that justify it. Duplicating that reach would widen the org isolation surface, since every cross-topic query would then need matching org_id on both sides and one missed sub-query leaks across organisations.

**API contract.** Two new routes: a list of Situations for a Topic, and a Situation detail carrying the assembled arc. Both are typed with a `response_model` and a Pydantic model carrying `labels`, which makes them the first typed routes in the service. The frontend type derives from that model rather than being hand-written. A new React Query key prefix is used, separate from the existing topic intelligence aggregate, so the Situation arc does not make that payload heavier for views that do not need it.

The Situation list renders as a new section in the existing Topic workspace intelligence view, and the detail is its own route. Replacing the existing narrative cards outright is the intended destination but is not in this spec, so there is a fallback while binding proves out on real data.

**Access control.** Both routes verify Topic access as the primary layer, with Row-Level Security as the secondary net. Every SQL constant carries org scoping. The repository functions take org_id as a keyword-only parameter so it cannot be forgotten positionally.

**Silent failure prevention.** The binding job logs at INFO when it declines to bind two clusters and why. The naming job logs at WARNING when the LLM call fails and the Situation stays unnamed rather than silently taking a cluster label. Non-critical enrichment within assembly, such as identifier detail, is wrapped and fails open with a structured log, because the arc is valid without it. Membership and dated timeline entries are not fail-open, because downstream requires them.

## Testing Decisions

A good test here asserts external behaviour only: given rows in the database, what does the endpoint return, and given a payload, what does the screen render. No test asserts the shape of an internal function, the text of a SQL constant, or that a symbol exists. Tests pass on CPU with default configuration and never assume a GPU. The LLM naming call is mocked; no test calls a real model.

**Seam 1, primary and new: seeded database, then binding job, then HTTP route.** One integration test file. It seeds sources, content items with real Publication Times, three Narrative Clusters, extracted entities and signals; runs the binding job; then calls both routes through an in-process ASGI client and asserts the JSON.

Assertions: the three clusters bind into one Situation; pooled independent source count counts distinct sources rather than summing 10, 8 and 7; phase resolves to quiet for an arc that ended; the timeline spans 2026-05-19 to 2026-07-30 with no September entry; Warning Time against the stated 2026-07-20 is correct; the two items lacking a Publication Time appear as a footnote count rather than being silently dropped; a cluster pair sharing only a URL domain stays two Situations; a cluster pair sharing a UPI ID becomes one; the name survives a second binding pass unchanged; a Situation whose membership empties is archived and not deleted; a request from another organisation returns nothing.

Binding weights are exercised at this same seam by varying the seed rather than through a separate unit seam for the scorer.

Prior art: the existing cluster-to-signal pipeline test and the mobilisation pipeline test for the job-then-assert shape; the demo org API seam test and the candidate topic pipeline test for the in-process ASGI client; the sentiment timeline query test for seeding by SQL and asserting a real query. Test database safety and FK teardown order follow the existing fixtures.

**The seam 2 fixture is generated, never hand-written.** After asserting, the seam 1 test writes the real endpoint response to a committed JSON fixture. This closes the gap where a frontend test stays green against a payload the server does not produce. Renaming a field changes the committed fixture on the next integration run, which fails the frontend test. Precedent exists for committing generated JSON fixtures in the benchmark corpus.

**Seam 2, existing kind: frontend component test against that generated fixture.** Assertions: the phase badge renders the phase; the timeline plots dated entries in order; pooled independent source count is displayed; a Situation with no mobilisation call renders no Warning Time field rather than a zero; the undated-item footnote is visible; an empty Situation list renders an explicit empty state rather than a blank panel. Prior art is the existing sentiment timeline component test. Hollow assertions that always pass are rejected in review.

**Invariant tests.** The resurgent window is at least the quiet window. Binding weights and their threshold are reachable, meaning the configured threshold can be met by the weights that exist. Both follow the existing threshold invariant test pattern.

**Wiring check after green.** Every new symbol has a caller: the binding job is registered with the worker, the naming job is registered, the router is mounted, and the new component is rendered by the route that claims to render it.

## Out of Scope

Track B, the stance and hostility work settled in ADR 0009, is separate scope: adding low confidence as a distinct stance outcome, storing the hypothesis target alongside each score, making the hostility shift threshold relative to the corpus baseline, and nulling the 53 existing uninterpretable rows. It depends on Situation names existing, so it follows this spec rather than accompanying it.

Replacing the Topic workspace's narrative cluster cards with Situations outright. That is the intended destination once binding proves out on real data, but doing it in the same change removes the fallback.

Splitting and merging whole Situations when binding changes shape. One Topic with content is not enough evidence to design the semantics from.

Situations spanning Topics. A Case owns that reach.

Raising clustering coverage. Clustering reaches 53 of 33,966 content items, bounded by an analyst queue of roughly 8,500 jobs at 60 to 190 seconds each on CPU, almost all of it translation. That ceiling limits every number a Situation reports, but it is an optimisation and must not be attacked before the output is legible.

Re-staging the Replay so a demo shows a Situation mobilising rather than quiet. The arc genuinely ended 2026-07-30, so quiet is the correct phase today. Re-staging is a deliberate operational decision, not part of this change, and it is destructive: it deletes the live scraped corpus and scopes its reset to the single organisation this deployment has, so a freeze must precede it.

The pre-existing defects found by review in an earlier session and deliberately left alone: prompt template boundary stripping in the reporter, the unauthenticated internal embedding endpoint published to the host, the Ollama circuit breaker that exists only in tests, and the reporter worker's unset max jobs. Each needs its own change and its own tests.

## Further Notes

The demo asset is this feature, not a dataset. The arc already in the database came from a Replay of the committed Cockroach Janta Party corpus plan: weeks of narrative history staged in minutes, every item carrying its real Publication Time, detection re-run between stages so the cluster grew the way the story did. A synthetic demo would be weaker than what is already stored.

The live collection is larger than the handoff recorded. Content items have grown from 25,463 to 33,966 while the clustered subset remains 53.

Two observations worth keeping in view during implementation. The six identifier convergence signals in this Topic carry a null cluster id, so they currently attach to nothing; Situation binding is the first thing that gives them a home, and surfacing them on the Situation is the natural follow-up. And the Case signal link table has a read path, a route and a UI tab but no writer and no frontend caller, so the Case signals tab renders empty forever; promoting a Situation to a Case is the obvious place to finally populate it.

The phase vocabulary deliberately omits an event phase. A reader shown the word event will take it as confirmation that something happened, and Anveshak only ever observed that a date was stated.
