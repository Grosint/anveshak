# ADR 0009: A measurement records the conditions it was made under

- Status: Accepted
- Date: 2026-10-13

## Context

Stance and hostility were read as a failed model.
Of the clustered content, 52 items were `neutral` and 1 was `opposing`, and hostility spanned 0.00025 to 0.00111 on a 0 to 1 scale.
Both columns were populated, so the conclusion drawn was that the models do not discriminate on news prose and the axis should be calibrated or removed.

That conclusion was wrong on every count, and the evidence says something more useful.

The sample is 53 rows out of 33,966 content items.
Scoring is chained from clustering and runs only on assigned items, so stance coverage can never exceed clustering coverage, which is 0.2 percent.
Hindi is 12,639 items collected and 3 scored, and Hindi is in the supported language set, so the gap is coverage and not language gating.
Nothing about a model can be concluded from 53 rows.

The hostility model is correct.
Its `id2label` is `{0: 'neutral', 1: 'toxic'}`, the scorer matches the emitted label against configured fragments and inverts the score when the label is not hostile, so a confident `neutral` at 0.9995 is stored as 0.0005.
The observed range is the model reporting accurately that ordinary news prose is not toxic.
The measurement was never broken.

`neutral` is where three unrelated outcomes land.
A top score below the confidence floor becomes `neutral`.
An unrecognised label echoed by the classifier becomes `neutral` through a dictionary default.
A genuinely neutral reading also becomes `neutral`.
With three mutually exclusive hypotheses the scores sum to one and chance is 0.33, so a floor of 0.45 is barely above chance and weak readings are the expected majority.
A coin flip and a confident judgement are stored as the same string.

Stance was scored against the cluster label as its hypothesis target, interpolated into sentences of the form `This text supports {target}.`
That label is overwritten on every clustering pass, and nothing recorded which label a given score was measured against.
The 53 existing scores are therefore not interpretable at all.

The hostility shift signal cannot fire.
Its threshold is an absolute delta of 0.15 against a corpus whose entire observed range spans 0.00086, roughly 170 times smaller.
Zero hostility shift signals exist among the 29 signals recorded, and `.env.example` documents behaviour that has never occurred.

No test in the repository loads either real checkpoint.
Every stance and hostility test asserts against a `MagicMock` or against SQL constant text, which is why a threshold 170 times out of range shipped.

## Decision

**A score is stored with the target it was measured against.**

Stance records its hypothesis target on the row.
A direction toward an unknown subject is not evidence, and `CONTEXT.md` already requires that every data point answer why it is here.
The target is the Situation's frozen name from ADR 0008, which is what makes it stable enough to be worth recording.

**Low confidence is a distinct outcome, not a neutral reading.**

`low_confidence` joins the stance set and the CHECK constraint.
Raising the confidence floor and leaving weak rows NULL was rejected, because NULL already means not yet scored, and overloading it rebuilds the same sink one level down.

**A shift is relative to the corpus's own baseline.**

The hostility shift threshold becomes a relative comparison rather than an absolute delta.
Lowering 0.15 to the observed scale was rejected because it tunes one number to one corpus and breaks the moment a channel with real abuse enters the Topic, which is the deployment where the signal matters most.

**Any threshold is tested against the scale its scorer actually produces.**

An invariant test asserts the threshold is reachable, in the spirit of the existing threshold invariant tests.
A self-defeating default is not a tuning mistake; it is a feature that silently never runs, and this repository treats that as the top class of production bug.

**The 53 existing rows are nulled rather than preserved.**

Their target is unrecoverable, and they re-score on the next pass.
Keeping unauditable scores in place until someone gets around to them is how an inert axis reached a demo in the first place.

## Consequences

Stance remains near-empty until clustering coverage rises, and that is now visible as a coverage number rather than hidden as a flat distribution.
A near-zero hostility reading on a news corpus is a correct result and is presented as one.
The axis is not removed from display, because the earlier reasoning for removing it rested on a 53-row sample.
