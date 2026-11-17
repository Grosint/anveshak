# NLLB Given A Multi-Sentence Passage Drops And Invents Content

## Pattern

NLLB-200 is trained on single sentences.
Translate one sentence per segment, send all the segments in one batched pipeline call, and rejoin the translations in order.
Never pass a paragraph or a whole article as one input, even when it fits under the 512-token position limit.

## Symptom

Nothing raises and `translation.success` is logged.
The output is fluent English, so it looks correct at a glance.
Compared with the source, it is missing sentences, it names people who are not in the article, and it ends in a loop on one clause.

Measured on 2026-11-16 on a BBC Hindi article of 1500 characters, about 480 tokens, sent as one input:

- the headline sentence was dropped
- "Akhilesh Yadav, Dimple Yadav" became "Ambedkar Sancheev, Manisha Timbel Abdullah"
- the last third was "she also said that she had no such fear of becoming a prime minister", repeated with small variations

English NER then runs on the translation, so the invented names were stored as extracted entities.
They reached the entity graph and the clustering signal as if the article had named them.

## Why packing is not the fix

Packing consecutive sentences up to a token budget was measured on the same article:

- 128 tokens per chunk: 4 chunks, the headline and two sentences still dropped
- 256 tokens per chunk: 2 chunks, an invented "Ambedkar Yadav" appeared twice

One sentence per segment translated every sentence and every name.

It is slower, and the cost is set by the output tokens.
Re-measured on 2026-11-17 on the same article, 14 segments, one process on a shared 4-core CPU with `TORCH_NUM_THREADS=2`:

- whole 480-token passage: 67 to 77s, for about 850 chars of English that was partly invented
- one sentence per segment, batch 8, segments sorted by length: 99s, for about 1640 chars of English
- the same, unsorted: 111s; batch 1: 122s

Per char of correct English the per-sentence path is the cheaper one.
Sort segments by length before batching: a batch runs as long as its longest segment, and the rest is padding.

## When it applies

Any seq2seq translation model trained on sentence pairs: NLLB, M2M-100, MarianMT.
Any language: the failure is the passage length, not the script.

## Anti-pattern

```python
# Fits the position limit, and still drops and invents content
pipe(article_text[:1500], src_lang="hin_Deva", tgt_lang="eng_Latn")
```

A token clamp on the whole passage protects against non-termination past the position limit.
It does nothing for the quality failure, which starts far below that limit.

## Where

`services/analyst/anveshak/analyst/translation.py`: `split_sentences` and `translate_to_english`.
`TRANSLATION_MAX_INPUT_TOKENS` is now the cap per segment, and a sentence longer than it is split into token windows rather than cut.
