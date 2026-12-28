# Relevance plan

This is a living document.
In this document, "item" means Content Item, and "border Topic" means India Pakistan Border Tension.

## 1. Goal

The analyst sees the right stories and misses few.

## 2. Problem

The relevance filter decides which items belong to a Topic.
Today the filter uses the MiniLM model with a cutoff of 0.35.
We measured it on 311 labelled items from the border Topic.
- It keeps 15 of 40 relevant items.
- It passes 28 items, and 13 of them are not relevant.

Clustering does not receive a rejected item.

## 3. Approach under test

1. MiniLM with a low cutoff removes clear junk.
2. A local LLM reads the Topic description and decides if each remaining item is relevant.

This is a test, not a decision.
No production data goes to a cloud model.

## 4. Current tasks

Do the tasks in order.

| No. | Task | Owner | Status | Done when |
|---|---|---|---|---|
| 1 | Decide the scope of the border Topic | Product owner | Waiting for decision | The scope is written in this document |
| 2 | Check the 40 relevant labels and the unclear items against the scope | Not assigned | Not started | Each checked label agrees with the scope |
| 3 | Label a fresh set of border items | Not assigned | Not started | A person has labelled all items before any model runs on them |
| 4 | Test qwen2:7b and one newer local model on the fresh set | Not assigned | Not started | Each model has a PASS or FAIL in the results log |

**Pass mark for task 4:** the filter keeps at least 75% of relevant items, and at least 70% of passed items are relevant.

A PASS in task 4 does not change the app.
The change must also pass the "Relevance go/no-go rule" in `hardware.md`.

**Open question for task 1:** which scope is correct?
- A: Border security and militancy only.
- B: Border security and militancy, plus general India-Pakistan diplomacy.
  Examples are minister visits, the Indus Waters Treaty and UN statements.

Steps for task 1:
1. Read options A and B.
2. Select one option.
3. Write the selected scope in this section.
4. Change the status of task 1 to "Done".

## 5. Not now

| Work | Reason |
|---|---|
| RAG | RAG finds text for an answer. It does not decide the scope of a Topic. |
| A model trained from scratch | We have too few labelled items to train one. |
| New clustering work | Clustering cannot use items that the filter rejects. |
| Scraper search | More items do not help a weak filter. Start this after the filter passes. |

## 6. Results log (newest first)

| Date | Test | Result | Decision |
|---|---|---|---|
| 2026-12-28 | MiniLM cutoff 0.25, then qwen2:7b, on the border Topic | Kept 12 of 40 relevant items (mark: 30). 12 of 14 passed items were relevant (mark: 70%). | FAIL. Decide the scope first (task 1). |

Notes on 2026-12-28:
- Main cause of loss: 14 relevant items did not match the written scope, by our reading of the lost items.
- Even with those 14 items, the result is 26, which is below 30.
- Limits: one model, one description and one Topic.
- The labels were recorded as "accepted as drafted", so they can contain errors.

## 7. How to update

1. Add a row to the results log after each result.
2. Change the task status.
3. Keep at most 4 current tasks.

Never change a pass mark after its test starts.
