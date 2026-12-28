# Anveshak — Domain Glossary

Terms used across the codebase and product. Canonical meanings only — no implementation details.

---

## Core Entities

**Topic** — A collection scope that defines what gets scraped and monitored. An analyst creates a topic to track a subject (e.g., "Kerala Cyber Fraud Ring"). Topics own sources, content items, clusters, signals, and reports. Topics are *not* cases — they are data collection boundaries.

**Source** — A feed, channel, or account that produces content. Global entity (an RSS feed is the same feed regardless of who monitors it). Linked to topics via `topic_sources`. Has credibility score and health status.

**Discovered source** - A Source a search adapter registered on its own, because no analyst chose it: the account that posted an item the search returned. Marked by `labels.discovered_by`, visible to an org through `org_sources`, and never linked to a topic through `topic_sources`. Only an adapter with `registers_sources` creates one. See ADR 0014.

**Structural baseline** — The credibility score a Source is created at, summed from verifiable properties of the outlet rather than from a view about its politics. Configured in `infra/configs/credibility/source_rubric.yaml`. Everything after creation is behavioural and audited. See ADR 0004.

**Content Item** — A single scraped artifact: article, post, message, image. Always belongs to one source and one topic. Carries `content_hash` for dedup, `credibility_score_at_capture` for audit. The atomic unit of evidence.

**Narrative Cluster** — A group of content items about the same emerging story, detected via embedding similarity (Leiden). Has a label, independent source count (ISC), and growth rate. Clusters are topic-scoped.

**Signal** — An alert fired when a narrative cluster's independent source count crosses the topic's threshold. Signals have status: `new → acknowledged → dismissed`. The primary "pay attention" mechanism.

**Identifier** — A structured entity extracted from content: phone number, UPI ID, bank account, crypto wallet, Telegram handle, email, GSTIN, PAN, etc. Stored in `extracted_entities`. The primary cross-topic linkage point — same identifier in multiple topics indicates convergence.

**Case** — A long-running investigation tracked by an analyst. Can span multiple topics. Has status (`watching`, `active`, `concluded`) and priority (`critical`, `high`, `medium`, `low`). Previously called "Tracker" in engineering; renamed to match LEA vocabulary.

**Report** — An immutable point-in-time intelligence output. Once `generated_at` is set, never modified. Contains `source_snapshot` capturing credibility at generation time. Updated intelligence requires a new report.

---

## UX Concepts

**Provenance Chain** — The traceable lineage of any data point back to its origin. Every entity in the system must answer "why am I here?" The canonical chain is: `Identifier → Content Item(s) → Source(s) → Cluster → Topic`. Works bidirectionally.

**Intelligence View** — The default view when opening a topic workspace. Shows signals, narrative clusters, key identifiers, source health, and location pills — everything an analyst needs to answer "what's happening?" Single scrollable page, no tabs within it.

**Content View** — Full evidence feed for a topic. Infinite-scroll content items with filters (platform, language, sentiment, date range, credibility). Answers "show me the proof."

**Map View** — Full-screen MapLibre visualization of geographic data within a topic. Primary tool for LEA field operations. Not a widget — a first-class view.

**Provenance Panel** — A right-side panel that opens on clicking any entity. Shows the full provenance chain for that entity. Stack-based navigation: clicking an item inside the panel pushes a new view (with back button), allowing analysts to follow investigation trails.

**Location Pill** — A compact geographic indicator (e.g., `Kochi (12)`) shown on the Intelligence View. Clicking opens Map View. The count represents content items mentioning that location.

---

## Cross-Cutting Concepts

**Pre-prod** - A deployment that is production in every respect except one: its LLM calls go to a cloud model.
Runs on its own VM with `DEPLOY_ENV=preprod`, on real collected data, and holds no client organisation or client data.
Never promoted to production, because its database holds content that went through a cloud model.
The workbench shows a banner on every page of it.
See [ADR 0010](docs/adr/0010-preprod-may-use-a-cloud-model.md).

**Convergence** — When the same identifier appears in multiple topics, indicating a connection between seemingly unrelated investigations. Detected via cross-topic identifier search.

**Urgency** — The computed priority of a topic based on: unacknowledged signal count, new content in last 24h, and source health. Used to sort the Topics Dashboard so analysts see what needs attention first.

**ISC (Independent Source Count)** — Count of distinct sources (not platforms) contributing to a narrative cluster. Core metric for signal firing. Three RSS sources = ISC 3, not ISC 1.

**Severity** - A neutral magnitude indicator on a signal, computed from propagation facts alone (independent source count, item count, contributing account count), never from a judgement about content. Rendered alongside the arithmetic that produced it. A severity badge is a measurement, not an accusation. See ADR 0001.

**Capture Time** - When Anveshak first saw a content item.
A property of the collection run, not of the story.
Always known, because it is set by the act of collecting.

**Publication Time** - When the source published the content item.
A property of the story, not of the collection run.
Unknown for some sources, and never inferred from Capture Time when absent.
Anything an analyst reads as a date - a timeline, a date filter, a report window - means Publication Time.

**Backfill** - Loading content that was published before Anveshak began watching, carrying its real Publication Time.
Necessary because sources expose only a recent window, so a narrative older than that window cannot be collected by ordinary polling.
A Backfill's Capture Times are all the day it was loaded; its Publication Times span the real history.

**Replay** - Ingesting a Backfill in chronological stages rather than as one load, running detection between stages.
Detection then unfolds in the order the story did, so a cluster grows, a baseline forms, and a shift is measured against what preceded it.
A single bulk load produces the same end state with none of the history that makes it meaningful.
See [docs/replay.md](docs/replay.md).

**Reference Time** - The moment a detection pass treats as now.
Defaults to the current time, so live detection is unaffected, and is set to a stage's date during a Replay so that a Signal carries the date its evidence existed.
It bounds every relative window the pass reads and stamps every row the pass writes, so one pass reads and writes a single moment.
Overriding it is refused unless `VIRTUAL_CLOCK_ENABLED` is on, and it never rewrites a row after the fact.
See [docs/adr/0003-virtual-clock.md](docs/adr/0003-virtual-clock.md).

**Corpus** - A committed file of dated items that a Backfill or Replay is loaded from.
It is the source of truth for a dataset, and a database dump is only an artifact of a run over it.
Each item carries its Publication Time and the name of the signal that produced it, so a date is defensible from the row rather than from whoever collected it.
See [docs/corpus_format.md](docs/corpus_format.md).

**Corpus Plan** - The file a corpus is collected against and the run afterwards is measured against.
It carries the arc and its phases, the collection targets, the report points, and the Signal each phase is expected to fire with the reasoning behind the expectation.
The expectations are written before the run, which is what makes a Signal that does not fire a finding to investigate rather than a threshold to tune away.
Lives in `infra/configs/corpora/`, and is read by `scripts/build_corpus.py` and `scripts/assert_demo_run.py`.

**Story Recall** - The share of labelled stories with two or more independent Sources where at least two of those Sources land in one Narrative Cluster.
Reported by every Replay whose Corpus carries `story_id` labels, with the passed and failed stories named, and absent rather than zero when the Corpus labels none.
Independence counts Sources, not platforms, as ISC does, so one outlet twice in a cluster does not make a story pass.
See [docs/replay.md](docs/replay.md#story-recall).

---

## Narrative Detection

**Watch Space** - A Topic that collects across a whole domain of interest rather than one named subject. Technically an ordinary Topic (`is_watch_space = TRUE`) with broad keywords and many attached sources. Its keywords describe a domain and name no specific organisation, party, or individual. It is what gives narrative detection something to detect within.

**Candidate Topic** - A narrative cluster inside a Watch Space that crossed all four promotion gates and is proposed to the analyst for triage. Has status `pending`, `accepted`, or `dismissed`. Nothing is monitored until an analyst accepts. Accepting creates a child Topic linked back to the Watch Space via `parent_topic_id`.

**Promotion Gates** - The four independent conditions a cluster must all pass to become a Candidate Topic: independent source count, cluster size, novelty (distance from every existing Topic centroid), and persistence across clustering runs. Novelty prevents rediscovery of Topics the analyst already tracks. Persistence eliminates single transient spikes.

**Stance** - The direction of a content item toward a named target: `supporting`, `opposing`, `neutral`, `low_confidence`, or `unsupported_language`.
The target is recorded alongside the score, because a direction toward an unknown subject is not evidence.
`low_confidence` is distinct from `neutral`: one is the absence of a reading, the other is a reading.
Scored after cluster assignment, because the target is not known at ingest.
Assessed in the content's own language where the model supports it, and marked `unsupported_language` otherwise rather than silently scored.
See ADR 0009.

**Hostility** - The intensity of a content item, 0.0 to 1.0, independent of stance.
A furious supporting post and a calm opposing post differ in stance and in hostility, and no single sentiment score separates them.
NULL on scoring error, never 0.0.
Ordinary news prose sits honestly near zero, so a shift in hostility is measured relative to that corpus's own baseline and never as a fixed absolute delta.
See ADR 0009.

**Sentiment Timeline** - A chart of a narrative over publication time: supporting and opposing volume as separate series, with mean hostility overlaid on a secondary axis. Plots `published_at` and excludes items lacking it, reporting them as a footnote count.

**Manufactured Narrative** - A signal that fires when item count and contributing account count climb while independent source count stays flat. That is amplification rather than reporting. The signal reports that spread lacks independent sourcing. It never asserts that a narrative is false.

**Mobilization Signal** - A signal that fires when public content contains an explicit call for people to assemble, carrying the extracted date and place and the exact phrase that triggered it. Reports what was publicly said. Never predicts that an event will occur and carries no probability that one will.

**Actor View** - A view of the public content authored by a single handle within a Topic, reached from any handle in the Provenance Panel. A query, not a stored entity: no actor table and no persistent per-person record exists.

**Concern Category** - A behaviour-based or harm-based label from a versioned taxonomy the customer owns. Available to the analyst as a filter. Orders nothing, anywhere, and is never surfaced unprompted. See ADR 0001.

**Situation** - One developing story inside a Topic, assembled from every narrative cluster bound to it, and presented as a single dated arc.
Its identity, name and membership are stored; everything an analyst reads - the timeline, the phase, the pooled independent source count, the claims - is derived from `signals` and `content_items` at read time, so it can never disagree with the rows beneath it.
A Situation is detected rather than declared, and exists whether or not an analyst has acted on it.
Topic-scoped: a Situation never spans Topics, because that is what a Case is for.
See ADR 0008.

**Situation Binding** - The rule deciding whether two narrative clusters belong to the same Situation: shared extracted identifiers, weighted by identifier type, above a configured score.
Embedding distance does not bind, because one story told in different registers produces clusters too far apart to join, while a shared UPI ID or Telegram handle is near conclusive.

**Situation Phase** - Where a Situation stands in its own life: `forming`, `mobilising`, `quiet`, or `resurgent`.
Derived from which signal types have appeared and when, by Publication Time.
There is deliberately no `event` phase, because Anveshak observes that a date was stated and never that an event occurred.

**Warning Time** - The interval between the earliest publication that states a future date and that date itself.
The lead time a reader of the open source actually had.
Never a measure of Anveshak's own detection lag.

**Observed For** - The interval between a Situation's earliest signal and a stated future date.
How long the Situation was visible before that date, which is a different claim from Warning Time and is never substituted for it.
