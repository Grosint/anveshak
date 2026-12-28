---
name: Persisted verdict nobody downstream reads
description: A stored quality verdict that the next stage never reads protects nothing; the next stage judges again, disagrees, and both answers leak
type: pattern
confidence: high
---

# A persisted verdict nobody downstream reads

## When: a pipeline stage stores a judgement about a row and a later stage does work on that row

## Problem

The scraper classified every page and stored `content_quality`.
The analyst never read that column.
It ran a classifier of its own on the text, kept its answer in memory to decide whether to embed, and discarded it.

On live data on 2026-11-16, 578 of 609 items stored as `low_quality` had embeddings, and between them they carried 84,034 extracted entities, almost all of it menu and footer text.
Every reader that did not repeat the `content_quality` filter received that text, and about 20 modules that query `content_items` did not.

The reverse leaked too.
An item the analyst refused to embed stayed `good` in the database, so every SQL filter on `content_quality` let it through.
Writers other than the scraper never classified at all: social, tipline and vision rows took the column default `'good'`.

Nothing failed.
Each stage was correct by its own rules, and the two sets of rules disagreed silently.

## Pattern

One judgement, decided once, stored, and obeyed by every stage after it.

- Decide the verdict at the point every row passes through on its way in, which is the insert, not a later stage some rows never reach.
- Make the database refuse a row without one: NOT NULL, no default. A default of "usable" is a verdict nobody decided.
- The next stage reads the stored verdict and does no work on a rejected row, so its outputs are clean by construction rather than by every reader remembering a filter.
- Store why, not only what: the gate that decided, and the version of the rules, so a later rule change can find the rows decided under the old one.
- Change a stored verdict in one function, which also undoes what was derived while the row was accepted.

In this repository: `anveshak.quality.classify` at every insert, `anveshak.quality_db.apply_verdict` for every change, and `analyse_content` returning early on `low_quality`.
See ADR 0011 and AGENTS.md rule 13.

## Anti-pattern

- A second classifier "for defence in depth" in a later stage. It is not depth, it is a second opinion that nobody reconciles with the first.
- A column default standing in for a decision a writer never made.
- A downgrade written as a bare `UPDATE ... SET content_quality = 'low_quality'`, which leaves the embedding, entities and cluster link built from the text it just rejected.

## How to spot it

For any stored judgement column, grep every stage that does work on the row and check that it reads the column before doing the work.
Then count rows whose stored verdict contradicts what was derived from them, such as rejected rows that have embeddings.
A nonzero count is this failure.
