# ANVESHAK — HARDWARE UPGRADE MATRIX

This file documents every hardware-constrained decision in the codebase.
Before adding any ML component, add its entry here.
The AGENTS.md hardware independence rule requires all settings to be env-var driven.

**Production hardware tiers:**

| Tier | Hardware | Cost | Throughput |
|------|----------|------|------------|
| CPU-only (dev/testing) | 16-core, 32GB RAM, 512GB NVMe | ~₹80K | ~1.5K articles/day at 50% non-English, 5min/report |
| Demo/eval (recommended) | RTX 3080 (10GB), 32GB RAM, 1TB NVMe | ~₹1.5–2L | ~2K articles/day, 30s/report |
| IAF production | RTX 4090 (24GB), 64GB RAM, 2TB NVMe | ~₹3–4L | ~10K articles/day, 10s/report, 72b LLM |

**Critical CPU-only constraints (measured 2026-04-17, two figures re-measured 2026-09-15):**
- Analyst worker needs **12GB RAM on CPU**, not 6GB. See the re-measurement below.
- Analyst scheduler needs only **512MB RAM** (no ML models, just asyncpg + numpy + hdbscan)
- NLLB translation: **45 to 70s per article on CPU**, not 4 minutes. See the re-measurement below.
- NLLB model cold-load: ~25s on CPU (cached in Docker volume after first load)
- `TRANSLATION_MAX_CHARS=1500` required on CPU (Chinese chars are about 1 token, NLLB max 1024)
- GPU eliminates all above constraints; `TRANSLATION_MAX_CHARS=5000` safe on GPU

### Re-measurement 2026-09-15

Two figures in this file were wrong in opposite directions, and both were found by triaging a stalled pipeline rather than by a benchmark.
Superseded values are kept here rather than deleted, because the original measurement was correct for the configuration it was taken on.

**Translation speed was pessimistic by roughly 4x.**
The 4-minute figure was measured before `TRANSLATION_MAX_CHARS=1500` and before the 480-token encoder clamp existed.
Both truncate the input, so the generation is far shorter than the one that was originally timed.
Measured on the development deployment, Hindi articles through the full `analyse_content` job:

```
45.23s ← a6b02913b46d4e43a04ceb473dbc6e59:analyse_content  (hi, translated=True)
69.83s ← 23c2a5b69f9e44a99d6bfd4307784536:analyse_content  (hi, translated=True)
 1.10s ← 82ffda528c6841dca2831bf44cc340f4:analyse_content  (en, 199 entities)
 0.18s ← 71c0989b616241df8364ea8d9de35a74:analyse_content  (en)
```

English is two orders of magnitude cheaper because it skips NLLB entirely.
`needs_translation()` tests membership in `_NLLB_SRC_CODES`, and `en` is not a key: English is the target language, never a source.
So the CPU throughput ceiling is set by the non-English fraction, not by total volume.

The practical consequence is that the "~50 articles/day" headline for the CPU tier is too low by about 4x.
A correctly configured CPU worker handles roughly **1,500 to 2,000 articles/day at a 50% non-English mix**.
That is still far below production volume, so the conclusion that production needs a GPU is unchanged.
Only the size of the gap was wrong.

**Analyst worker memory was optimistic, and the 6g limit does not hold.**
The original figure of `1.5 GiB idle / 5.6 GiB with NLLB` fits under `mem_limit: 6g` on paper.
In practice the worker was OOM-killed 12 times in 15 hours, each kill losing its in-flight jobs:

```
Memory cgroup out of memory: Killed process 67657 (python) anon-rss:6270008kB
oom-kill:constraint=CONSTRAINT_MEMCG,...,oom_memcg=/docker/85e664f389b7...  (anveshak-analyse-worker-1)
```

The missing term is allocator retention.
Torch and glibc do not return freed inference activations to the OS, so the idle baseline creeps upward over a worker's life rather than returning to 1.5 GiB.
Measured idle, queue empty, 0.37% CPU, on a worker that had been running for minutes:

```
anveshak-analyse-worker-1   2.994GiB / 6GiB   0.37%
```

Usable headroom on a worked worker is therefore about 3 GB, not the 4.5 GB the original figure implies, and `max_jobs=4` concurrent activations overrun it.

This failure is almost invisible from the outside, which is why it ran for 21 hours before anyone looked.
`docker inspect` reported `exit=0 OOM=false`, because Docker only sets its `OOMKilled` flag when PID 1 is the victim and here the kernel killed a worker process inside the container.
`restart: unless-stopped` then brought it straight back, the ARQ heartbeat resumed, and `failed_jobs` stayed empty because a `SIGKILL` cannot write a dead letter row.
The container read `healthy` throughout while 6,573 jobs went nowhere.

**Resolved 2026-09-15: `mem_limit` raised to `12g`.**
`infra/compose.yml` now reads `mem_limit: ${ANALYST_MEM_LIMIT:-12g}` on `analyse-worker`, which covers the 3.0 GiB baseline plus roughly 1.6 GiB per concurrent job at `ANALYST_MAX_JOBS=4`.

The alternative was to hold `6g` and drop `ANALYST_MAX_JOBS` to 1.
`ANALYST_MAX_JOBS=2` was rejected: it only clears `6g` if the worker is restarted at the same moment, because the restart is what resets the allocator baseline, and a correct setting that depends on an operator remembering to restart is not a correct setting.

`tests/unit/test_analyst_memory_invariant.py` now pins the two values against each other, so neither can be tuned back into the failing pair.
The formula it encodes is `3.0 + 1.6 x ANALYST_MAX_JOBS` GiB, both terms measured rather than estimated.

`ANALYST_MEM_LIMIT` exists because the limit must also stay **below the Docker VM's total RAM**.
A limit above it can never bind, and the host-wide OOM killer then fires first and picks a fatter victim, usually postgres or ollama, leaving the worker alive and the kill unattributed.
The development laptop's Colima VM has 11934 MB, so `12g` does not bind there and that host must set `ANALYST_MEM_LIMIT` lower **and** lower `ANALYST_MAX_JOBS` to match.
A production node built to the sizing below has 64 GB and needs no override.

On GPU the question disappears: the activations that overrun the cgroup move to VRAM, and `6g` becomes correct again.

---

## Analyst Service — Scheduler/Worker Split (2026-04-29)

The analyst service is split into two containers from the same Docker image:

| Container | Role | Memory | Scaling |
|-----------|------|--------|---------|
| `analyst-scheduler` | Clustering, signals, convergence, orphan sweep | 124 MiB (limit: 512m) | Always 1 instance |
| `analyst-worker` | `analyse_content` only: translation, NER, embedding, identifiers | 3.0 GiB idle after work / 6.3 GiB peak at `max_jobs=4` (limit: `${ANALYST_MEM_LIMIT:-12g}`, raised from 6g, see Re-measurement) | `ANALYST_WORKER_REPLICAS` (default: 1) |
| `analyse-control-worker` | Every other analyst job and every analyst cron: clustering, labels, stance, credibility, backfill, Situation binding and naming, discovery | Encoder at startup; stance and hostility load on the first scored cluster (limit: `${ANALYST_CONTROL_MEM_LIMIT:-4g}`) | Always 1 instance; `ANALYST_CONTROL_MAX_JOBS` (default: 2) |

### Control queue (2026-10-20, issue #70)

Every analyst job used to share `arq:analyst` with `analyse_content`.
On a host running `ANALYST_MAX_JOBS=1`, one CPU Ollama call from `suggest_source_types_job` held the only slot for minutes while 5,000 content items waited, and `bind_situations_job` waited behind all of them.
The control jobs now run on `arq:analyst-control` in `analyse-control-worker`, from the same image.
The content worker no longer loads the stance and hostility models, so the memory they take moves to the control worker rather than adding to the total.
Most control jobs wait on Ollama or Postgres rather than holding activations, which is why the control worker defaults to two concurrent jobs.

**Scaling guide:**

| Tier | Worker Replicas | Total Worker RAM | Throughput |
|------|----------------|-----------------|------------|
| CPU-only (dev) | 1 | 6 GB | ~50 articles/day |
| Demo/eval | 2 | 12 GB | ~100 articles/day |
| IAF production | 4 | 24 GB | ~400 articles/day |

**Config change:**
```
ANALYST_WORKER_REPLICAS=1  →  ANALYST_WORKER_REPLICAS=4
```

**Code change:** Zero. ARQ Redis BLPOP guarantees each job goes to exactly one worker.

---

## Clustering — `analyst-scheduler` service (2026-05-06)

**Current implementation:**
- Mode: Incremental assignment + HDBSCAN fallback
- Distance: 70% cosine + 30% entity MinHash (precomputed, `metric="precomputed"`)
- Adaptive min_cluster_size: `max(2, min(default, N//5))`
- Entity fingerprint: datasketch MinHash (128 permutations, BIGINT[] in PostgreSQL)
- Cost per cycle: O(new_items × existing_clusters) — not O(N²)
- Full HDBSCAN only runs on truly unassigned items or fresh topics

**Scaling bottleneck:** At 1000+ topics × 500+ items, even incremental clustering adds up. The scheduler runs clustering sequentially per topic.

**Upgrade path:**
- Parallelize clustering across topics (asyncio.gather or thread pool)
- GPU-accelerated HDBSCAN via cuML (RAPIDS) for full re-cluster cycles
- Hardware needed: NVIDIA GPU with RAPIDS support (RTX 3080+ for cuML)

**Config change:**
```
HDBSCAN_MIN_CLUSTER_SIZE=3           # production default
HDBSCAN_MIN_SAMPLES=2                # density core point definition
CLUSTER_ASSIGN_THRESHOLD=0.75        # cosine sim for incremental assignment
ENTITY_BLEND_WEIGHT=0.3              # 0=embedding only, 1=entity only
TOPIC_RELEVANCE_THRESHOLD=0.35       # pre-clustering filter
```

**Code change:** Zero for config tuning. GPU acceleration requires cuML dependency swap.

---

## NLP Models — `analyst-worker` service

**Current implementation:**
- English: `en_core_web_md` (43MB, ~85-90% NER F1)
- Russian: `ru_core_news_md` (91MB, ~82% NER F1)
- Chinese: `zh_core_web_md` (74MB, ~80% NER F1)
- Lazy-loaded per language (langdetect routes first)
- Total RAM: ~210MB for all three models

**Upgrade when available:**
- English: `en_core_web_trf` (438MB, ~94% NER F1) — transformer-based
- Russian: `ru_core_news_lg` (545MB, ~90% NER F1)
- Chinese: `zh_core_web_trf` (416MB, ~93% NER F1)

**Hardware needed:** 32GB RAM (no GPU required for NLP)

**Config change:**
```
SPACY_EN_MODEL=en_core_web_md  →  SPACY_EN_MODEL=en_core_web_trf
SPACY_RU_MODEL=ru_core_news_md →  SPACY_RU_MODEL=ru_core_news_lg
SPACY_ZH_MODEL=zh_core_web_md  →  SPACY_ZH_MODEL=zh_core_web_trf
```

**Code change:** Zero. `analyst/settings.py` maps env vars to model names.
Service loads model by config value, never hardcoded.

---

## LLM — Unified Model (cluster labels + reports) — `analyst` + `reporter` services

**Current implementation:**
- Model: `qwen2:7b` (4.4GB, single model for both cluster labelling and report generation)
- Replaced: `llama3.2:3b` (labels) + `mistral:7b` (reports) — net saving 2GB disk
- Speed: ~10-15s per label, ~3-5min per report on CPU
- All input text is English (post-translation) — no multilingual LLM needed
- Env var: `OLLAMA_MODEL=qwen2:7b` (shared by analyst and reporter)

**Upgrade when available:**
- Model: `qwen2.5:72b` (~40GB VRAM, ~2s/label, ~45s/report)
- Or split: `llama3.1:8b` for labels + `llama3.1:70b` for reports

**Hardware needed:** RTX 4090 (24GB VRAM) for 72b — or dual A100

**Config change:**
```
OLLAMA_MODEL=qwen2:7b  →  OLLAMA_MODEL=qwen2.5:72b
```

**Code change:** Zero. Both analyst and reporter read `settings.ollama_model`.

---

## Ollama Model Keep-Alive — all services using LLM

**Current implementation:**
- `OLLAMA_KEEP_ALIVE=5m` — model evicted from RAM after 5 minutes idle
- Saves RAM on constrained hardware (16GB laptop)
- Cold-start on first inference: 25-40s (qwen2:7b from SSD)
- Mitigation: pre-warm via dummy inference call in FastAPI lifespan startup

**Upgrade when available:**
- `OLLAMA_KEEP_ALIVE=-1` — model stays in VRAM permanently, zero cold-start

**Hardware needed:** GPU with sufficient VRAM (8GB for qwen2:7b, 40GB for 72b)

**Config change:**
```
OLLAMA_KEEP_ALIVE=5m  →  OLLAMA_KEEP_ALIVE=-1
```

**Code change:** Zero. Env var passed directly to Ollama container in compose.yml.

---

## Deepfake Detection — Image/Face — `vision` service

**Current implementation:**
- Model: `dima806/deepfake_vs_real_faces` (ConvNeXt-Tiny, HuggingFace → ONNX)
- ONNX size: ~110MB | Inference RAM: ~300MB
- Speed: ~8-12s per image on CPU
- Accuracy: ~96% on FaceForensics++/DFDC/GAN faces
- Detects: face manipulation, face swap, neural rendering artifacts
- License: Apache 2.0

**Upgrade when available:**
- Same Facetorch model with CUDA execution provider
- Speed: ~0.3s per image on GPU

**Hardware needed:** Any CUDA GPU (GTX 1080+)

**Config change:**
```
VISION_DEVICE=cpu  →  VISION_DEVICE=cuda
```

**Code change:** Zero. Vision service passes device to ONNX `ExecutionProvider`:
`CPUExecutionProvider` → `CUDAExecutionProvider`. Abstract `DeepfakeDetector` base class
handles the switch transparently.

---

## Deepfake Detection — Non-Face/Video/Landscape — `vision` service

**Current implementation:**
- Model: EfficientNet-B0 proxy classifier (CPU, ONNX)
- Speed: ~2s per frame on CPU
- Accuracy: ~85% on GenImage synthetic detection benchmark
- Limitation: less accurate than DIRE on landscape/construction content
- Pre-caches demo video results for live demo scenario

**Upgrade when available:**
- Model: DIRE (Detecting AI-Generated Images via Reconstruction Error)
- Speed: ~2s per frame on GPU (vs 90s on CPU — impractical without GPU)
- Accuracy: ~94% on GenImage benchmark

**Hardware needed:** RTX 3080+ (8GB VRAM — DIRE needs diffusion model in VRAM)

**Config change:**
```
VISION_DEEPFAKE_VIDEO_MODEL=efficientnet  →  VISION_DEEPFAKE_VIDEO_MODEL=dire
```

**Code change:** Zero. Both implement `DeepfakeDetector` ABC with `.score(image_bytes) -> float`.
Vision service instantiates by `settings.VISION_DEEPFAKE_VIDEO_MODEL`. No other changes.

---

## Object Detection — `vision` service

**Current implementation:**
- Model: YOLOv8n (nano, 6MB, CPU)
- Speed: ~200ms per image on CPU
- mAP50: 37.3 (good enough for prototype demo)
- Detects: 80 COCO classes — weapons, vehicles, aircraft, persons, etc.

**Upgrade when available:**
- Model: YOLOv8x (extra-large, 131MB, GPU)
- Speed: ~15ms per image on GPU
- mAP50: 53.9 — significantly better recall on small objects and cluttered scenes

**Hardware needed:** RTX 3080+ for meaningful speed improvement

**Config change:**
```
YOLO_MODEL_SIZE=nano  →  YOLO_MODEL_SIZE=xlarge
```

**Code change:** Zero. `MODEL_MAP` in vision/settings.py maps size string to model file.

---

## Sentence Embeddings — `analyst` service

**Current implementation:**
- Model: `all-MiniLM-L6-v2` (22MB, 384 dimensions)
- Speed: ~14ms per sentence on CPU
- Quality: Good for semantic similarity; adequate for OSINT clustering

**Upgrade when available:**
- Model: `BAAI/bge-large-en-v1.5` (1.3GB, 1024 dimensions)
- Speed: ~5ms per sentence on GPU
- Quality: Significantly better semantic precision on technical/intelligence content
- NOTE: Requires re-embedding entire corpus (migration V3 handles this)
- NOTE: pgvector column dimension changes from 384 → 1024 (migration required)

**Hardware needed:** 16GB RAM minimum; GPU for speed

**Config change:**
```
EMBEDDING_MODEL=all-MiniLM-L6-v2       →  EMBEDDING_MODEL=BAAI/bge-large-en-v1.5
EMBEDDING_DIMENSIONS=384               →  EMBEDDING_DIMENSIONS=1024
```

**Code change:** Run migration V3 to re-embed corpus and change vector column dimension.
Application code reads dimension from settings — zero other changes.

**Topic relevance baseline (2026-11-18):**
A change of embedding model, or of how the topic query is built, must be measured against this before it is kept.
Run `scripts/eval_relevance.py` inside the analyst container over `tests/fixtures/relevance/india_pakistan_border.jsonl`, 70 hand-labelled items of which 10 are relevant.
Each item keeps the first 1200 characters of its text, about what MiniLM reads in its 256 word pieces.
With `all-MiniLM-L6-v2` and the joined query (topic name plus keywords), average precision is 0.991.
The gap between the lowest-scored relevant item and the highest-scored irrelevant one is -0.016, so the two overlap.
At the 0.35 cutoff, 11 items pass, 10 of them relevant, so precision is 0.909 and recall is 1.000.
At 0.30, 22 pass and precision falls to 0.455.
Scoring each keyword separately, scoring the name alone, and the cached mDeBERTa NLI model as a zero-shot judge were all tried and were worse.
A multilingual embedding model such as multilingual-e5-small was the next candidate; switching means re-embedding and re-clustering.

**Embedding model gate, `intfloat/multilingual-e5-small` (2026-11-23): no-go.**
Measured on `tests/fixtures/relevance/india_pakistan_border_fulltext.jsonl`: 311 items with full `clean_text`, 40 relevant, 32 multi-item stories labelled with `story_id`, labels frozen in commit `d633959` before any run.
28 of the 40 relevant items come from the pre-reset backup of 2026-11-21, because the live DB alone held about 13.
Runs: `scripts/eval_relevance.py`, `scripts/eval_clustering.py` (five Leiden seeds per threshold) and `scripts/probe_embedding_cost.py`, inside `analyse-worker`.
M1 is today's setup: MiniLM-L6 on the NLLB translation, 256 tokens.
e5 runs use the `query: ` / `passage: ` prefixes and 512 tokens.

Relevance (topic name plus keywords as the query), average precision and best F1:

| Setup | AP full text | best F1 | AP old 1200-char set |
|---|---|---|---|
| M1 MiniLM, translation, 256 | 0.504 | 0.515 | 0.991 |
| M2 MiniLM, translation, 512 | 0.639 | 0.602 | 0.991 |
| E1 e5, original, whole | 0.656 | 0.645 | 0.935 |
| E2 e5, original, best chunk | 0.566 | 0.644 | 0.935 |
| E2 e5, original, mean of chunks | 0.534 | 0.633 | 0.935 |
| E3 e5, translation, whole | 0.683 | 0.653 | 0.935 |

Most of the full-text gain comes from reading more tokens: MiniLM at 512 (M2) is within 0.02 AP of e5 on the original (E1).
Scoring by chunk is worse than scoring the whole item.
e5 scores sit in a narrow band (relevant median 0.826, irrelevant 0.793), so a cutoff for e5 would sit near 0.82, not 0.35.

Clustering, best pairwise F1 over thresholds 0.40 to 0.975 on the 40 relevant items, and same-story AUC over Hindi-English pairs of all 311 items (127 same-story pairs, 15 stories):

| Setup | best F1, relevant | at threshold | cross-language AUC, all |
|---|---|---|---|
| M1 MiniLM, translation, 256 | 0.754 | 0.650 | 0.993 |
| M2 MiniLM, translation, 512 | 0.647 | 0.625 | 0.993 |
| E1 e5, original, `passage:` | 0.564 | 0.875 | 0.994 |
| E1 e5, original, `query:` | 0.551 | 0.850 | 0.991 |
| E2 e5, original, mean of chunks, `query:` | 0.609 | 0.925 | 0.982 |
| E3 e5, translation, `query:` | 0.692 | 0.900 | 0.993 |

MiniLM on the NLLB translation already separates same-story Hindi-English pairs (AUC 0.993), so e5 has no cross-language gain to offer on this data, and it clusters the relevant items worse.
The Malik-visit miss of 2026-11-21 came from the relevance gate (7 of 443 items passed 0.35), not from clustering.

Cost, 50 real items, 512 tokens: e5-small encodes at p50 110 ms and p95 142 ms on 2 threads in the worker, and peaks at 994 MiB RSS in a strict 1 GiB container (MiniLM: 550 MiB).
The peak comes from the first encode, not the sequence length (960 MiB at 256 tokens), so the scheduler's 1 GiB `mem_limit` would not hold it.

Against the criteria pinned in the plan before the run, e5-small fails cross-language AUC (no gain), clustering F1 (0.69 at best against 0.75) and the old-set check (AP down 0.056 against a 0.02 allowance).
It passes on full-text relevance and on encode speed.
The `BAAI/bge-large-en-v1.5` upgrade path above is English-only and conflicts with ADR 0007, and is not a fix for this either.

**Relevance go/no-go rule (recorded 2026-11-24, before any baseline run).**
This rule decides whether a change to topic relevance is better than the baseline it replaces.
It follows ADR 0007 decision 8: the criteria are written down before the run, so the result cannot shape them.
It is committed on its own, before the baseline of issue #104 is measured, and before any candidate is measured against that baseline.
A relevance change is any change to how a Content Item is scored against its Topic, such as the embedding model, the sequence length, chunking, or how the topic query is built.

What is measured, per labelled Topic:

- Relevance is average precision (AP) from `scripts/eval_relevance.py`.
  Its interval is a paired bootstrap at 95% confidence whose unit is the item: candidate and baseline are scored on the same resampled items, and the interval is of their difference.
- Clustering is best pairwise F1 over the threshold sweep from `scripts/eval_clustering.py`, averaged over five Leiden seeds as today.
  Its interval is a bootstrap at 95% confidence whose unit is the story: each resampled story carries all its items, and an item with no `story_id` is a one-item story.
  The statistic on each draw is the same number the gate reports, best pairwise F1 over the sweep, so the best threshold is chosen again on every draw.
  The clustering eval gains this bootstrap in issue #99; until then rule 2 cannot be applied.
- Both bootstraps are seeded, and the record of every run names the seed and the number of resamples (ADR 0009).
- The labelled Topics are every golden set frozen at the time of the run: today the full-text border set, `tests/fixtures/relevance/india_pakistan_border_fulltext.jsonl`, joined by the Malik-visit set (#102) and the cyber fraud set (#103) once each is frozen in its own commit.

The rule:

1. **Gain on every Topic separately.**
   A change counts as better only if, on each labelled Topic separately, the 95% interval of its AP gain over the baseline lies wholly above zero.
   An interval that contains zero, or lies below it, on any one Topic means the change is not better.
   "Excludes zero" is read as "lies above zero", because an interval wholly below zero also excludes it and records a loss.
   A gain on one Topic never offsets a loss or a non-result on another.
2. **Clustering floor.**
   A change is rejected if, on any labelled Topic, its best pairwise F1 falls below the lower edge of the baseline's 95% interval for that Topic.
   This applies whatever the relevance gain, so relevance work cannot quietly damage clustering.
   The floor asks only that clustering not get worse beyond its noise; a relevance change does not have to improve clustering.
3. **Pooled AP is a tiebreak only.**
   Pooled AP is one AP over the items of all labelled Topics together, each item scored against its own Topic.
   It is used only to choose between candidates that all pass rules 1 and 2, and the higher pooled AP wins.
   No script computes it yet; it is added to `scripts/eval_relevance.py` before two passing candidates first need a tiebreak.
   It never makes a change pass that fails rule 1 or 2, so a large Topic cannot dominate the verdict.

When no candidate passes, the baseline stays.
A change that is also a new embedding pack must, in addition, fit the memory of every process that loads its encoder, as decision 8 requires.

**Relevance and clustering baseline on three Topics (2026-12-05, issue #104).**
This is the measured starting point every later relevance change is judged against under the go/no-go rule above.
No setting changed.

Conditions (ADR 0009):

- Labels: the full-text border set `tests/fixtures/relevance/india_pakistan_border_fulltext.jsonl`, whose content was last changed in `d2f9845` and declared frozen by the empty commit `d633959`; the Malik-visit set `tests/fixtures/relevance/malik_visit.jsonl` frozen in `ba056e8`; the cyber fraud set `tests/fixtures/relevance/cyber_fraud.jsonl` frozen in `d89abba`.
- Model `all-MiniLM-L6-v2` on the stored NLLB translation (`--text translation`), scoring the whole item, query built from the Topic name plus keywords (`--query joined`), at 256 tokens (today's setup) against 512 tokens.
- Relevance: `scripts/eval_relevance.py`, paired bootstrap over items.
  Clustering: `scripts/eval_clustering.py` on the relevant items only (`--items relevant`), thresholds 0.400 to 0.975 in steps of 0.025, Leiden seeds 0 to 4, paired bootstrap over stories.
- Both bootstraps: 10,000 resamples, seed 0, 95% intervals.
- Runs inside `analyse-worker` (image `anveshak-analyst:latest`, 4 CPUs, 6 GiB limit, sentence-transformers 3.4.1, torch 2.14.1+cpu) on Colima, 4 vCPU and 12 GiB, on an Apple M3 Pro.
- Eval scripts as last changed in `4b12be8`.
- The Malik and cyber fraud labels were labelled blind by the maintainer, then reconciled against claude-haiku-5-5 verdicts through the cloud guard of ADR 0002 (each call logged with its payload hash), at the maintainer's choice because local qwen2 on CPU timed out; the model decided no label.
- The Malik numbers are from a run after the freeze in `ba056e8`; an earlier run on the unreconciled labels (24 relevant) is superseded.

The border numbers reproduce the earlier embedding model gate exactly (AP 0.504 at 256 and 0.639 at 512, F1 0.754 and 0.647), so the bootstrap changed nothing in the point estimates.

Relevance, average precision with its 95% interval:

| Topic | items, relevant | AP at 256 | AP at 512 | 512 minus 256 |
|---|---|---|---|---|
| Border | 311, 40 | 0.504 (0.352 to 0.661) | 0.639 (0.485 to 0.768) | +0.134 (+0.038 to +0.222), above zero |
| Malik visit | 311, 23 | 0.941 (0.852 to 0.997) | 0.954 (0.877 to 1.000) | +0.013 (-0.008 to +0.046), contains zero |
| Cyber fraud | 172, 43 | 0.893 (0.810 to 0.951) | 0.894 (0.814 to 0.951) | +0.002 (-0.029 to +0.031), contains zero |

Clustering, best pairwise F1 over the threshold sweep with its 95% interval, on the relevant items:

| Topic | relevant items, stories of 2+ | F1 at 256 | F1 at 512 | 512 minus 256 |
|---|---|---|---|---|
| Border | 40, 7 | 0.754 (0.635 to 1.000) at 0.650 | 0.647 (0.572 to 1.000) at 0.625 | -0.106 (-0.194 to +0.030), contains zero |
| Malik visit | 23, 2 | 0.866 (0.866 to 1.000) at 0.600 | 0.723 (0.723 to 1.000) at 0.700 | -0.144 (-0.144 to +0.000), contains zero at its edge |
| Cyber fraud | 43, 4 | 0.333 (0.024 to 0.857) at 0.875 | 0.357 (0.010 to 0.923) at 0.850 | +0.024 (-0.267 to +0.258), contains zero |

What the baseline shows:

- **The clustering drop from 256 to 512 tokens is not distinguishable from zero** on any Topic.
  On the border set the point estimate is a drop of 0.106, but its interval reaches +0.030.
  On the Malik set the interval reaches zero only at its upper edge.
  Its 23 relevant items form exactly two stories, the visit (17) and the SCO forum (6), so a story bootstrap can draw only three distinct sets and its intervals are degenerate: that set cannot settle a clustering question.
  The two-vector design of Phase 3 cannot rest on a measured clustering loss at 512 tokens; it would have to be justified on its own measurement.
- **Under the go/no-go rule, 512 tokens is not better than 256.**
  Rule 1 fails: the AP gain lies above zero on the border Topic only, and contains zero on the Malik and cyber fraud Topics.
  Rule 2 fails on the Malik Topic only: F1 at 512 is 0.723 against the lower edge 0.866 of the 256 interval, a floor taken from the degenerate two-story bootstrap above.
  It passes on the border (0.647 against 0.635) and cyber fraud (0.357 against 0.024) Topics.
  The baseline, MiniLM at 256 tokens, stays.
- The narrow named-subject Topic and the cyber fraud domain are already ranked well at 256 tokens (AP about 0.9); the broad border Topic is where relevance is weak.
- Best relevance F1 at 512 tokens sits at cutoffs of 0.354 (border), 0.470 (Malik) and 0.490 (cyber fraud), against the live 0.35.
- The clustering intervals are wide on every Topic, because the relevant items hold few multi-item stories (7, 2 and 4).
  A clustering floor taken from them is loose on the border and cyber fraud Topics and degenerate on the Malik Topic, so more labelled multi-item stories are needed before rule 2 can be trusted to reject or admit a modest clustering change.

**Story recall Replay (2026-12-05, issue #104).**
The Replay Corpora, `corpora/border_malik_stories.jsonl` and `corpora/cyber_fraud_stories.jsonl`, are built from the frozen golden sets and carry their `story_id`; each file states its provenance in its header.
The border corpus carries the story groups of the Malik-visit set, the maintainer's newer grouping of the same 311 items; the older grouping of the border set (frozen with it in `d633959`) differs on 160 items and is not what this Replay measured.
They were replayed by `scripts/replay_corpus.py` at commit `44d6023`, at the stack's settings of the day (`all-MiniLM-L6-v2` at 256 tokens on the NLLB translation, topic relevance cutoff 0.35 on both Topics, `TRANSLATION_MAX_CHARS=1500`), into the two live Topics of the development stack, on the same machine and `analyse-worker` image as the baseline above.
The stack was backed up first and restored afterwards.
Each Replay used one-week stages, and every item was embedded except one cyber fraud item the analyst worker skipped once its queue was empty.

| Corpus | Topic | items, stages | multi-Source stories | story recall | Signals |
|---|---|---|---|---|---|
| `corpora/border_malik_stories.jsonl` | India Pakistan Border Tension | 311, 5 | 28 | 0.14 (4 of 28) | 2 |
| `corpora/cyber_fraud_stories.jsonl` | Cyber Fraud India | 172, 1 | 4 | 0.25 (1 of 4) | 1 |

- **Must-pass `musadik-malik-sco-visit`: passed.**
  It was replayed into the border Topic, where the miss of 2026-11-21 happened; only 4 of its 17 items cleared that Topic's 0.35 gate (their scores ran from 0.19 to 0.43), and NDTV, The Hindu and BBC items of it landed in one Narrative Cluster.
  That cluster also holds 5 items of the `rahul-gandhi-chicago-remarks` story, so the pass rests on a mixed cluster, not a clean one.
- Border stories passed: `lateef-bhat-killing`, `musadik-malik-sco-visit`, `nia-surinder-singh-rail-blast`, `rahul-gandhi-chicago-remarks`.
  The other 24 failed, among them the border-relevant `kishtwar-spo-killing` (2 of 3 items over the gate) and `nia-anti-terror-conference` (none over it).
  Most failed stories are off the border Topic, so the relevance gate is right to drop them; recall over all 28 is the analyst-facing number, not a clustering score.
- 14 of the 39 border-relevant URLs cleared the 0.35 gate, and 13 irrelevant ones cleared it too.
- Cyber fraud stories: `rbi-draft-fraud-safeguards` passed.
  `prayagraj-mule-account-gang`, the other multi-Source story with relevant items, failed: both its items cleared the gate (0.61 and 0.65), but only one was clustered.
  `cisco-openai-shirudo` and `crowdstrike-zscaler-deal` failed and are off the Topic.
- All 43 relevant cyber fraud items cleared the 0.35 gate, and so did 33 irrelevant ones.
- The first two attempts at the border Replay clustered nothing: a stage stopped waiting after 180 seconds with no item finishing, while the worker was still translating Hindi chunks.
  `44d6023` fixed the wait, and only the run after it is recorded here.

**Clustering baseline on the live entity blend (2026-12-07, issue #107).**
The #104 clustering numbers above were measured on cosine-only clustering, because `scripts/eval_clustering.py` gave every item an empty entity fingerprint.
The analyst clusters on `(1 - w) * cosine + w * entity MinHash Jaccard` with `ENTITY_BLEND_WEIGHT=0.3` at `CLUSTERING_SIMILARITY_THRESHOLD=0.55`, so the eval now builds each item's fingerprint with the analyst's own NER and MinHash and clusters on that blend by default.
This entry re-records the clustering baseline on the deployed system and leaves the #104 entry as it was.
No setting changed.

Conditions (ADR 0009):

- Labels: the same three frozen golden sets as the #104 baseline, at the same commits.
- Model `all-MiniLM-L6-v2` at 256 tokens on the stored NLLB translation (`--text translation`), scoring the whole item, on the relevant items only (`--items relevant`).
- Candidate: entity blend weight 0.3, the live setting; baseline: weight 0 (`--baseline-entity-blend-weight 0 --baseline-text translation`), paired bootstrap over stories.
- Fingerprints: spaCy `en_core_web_md` 3.8.0 NER (spaCy 3.8.14) on the same text that is embedded, MinHash with 128 permutations (datasketch 1.10.0); an item with no entity is scored on cosine alone, as in production.
  The analyst runs NER per translated chunk and pools the entities, where the eval runs it on the whole stored translation.
- Thresholds 0.400 to 0.975 in steps of 0.025, which include the live 0.550; Leiden seeds 0 to 4; 10,000 resamples, seed 0, 95% intervals.
- Same `analyse-worker` container and image as the #104 baseline (`anveshak-analyst:latest`, built 2026-11-21, 4 CPUs, 6 GiB limit, sentence-transformers 3.4.1, torch 2.14.1+cpu), on Colima on an Apple M3 Pro.
- Eval scripts as changed in `dabd93e`.

With `--entity-blend-weight 0` the eval reproduces the #104 clustering numbers exactly on all three Topics: best F1 0.754 (0.635 to 1.000) at 0.650, 0.866 (0.866 to 1.000) at 0.600 and 0.333 (0.024 to 0.857) at 0.875.

Clustering, best pairwise F1 over the threshold sweep with its 95% interval, and F1 at the live threshold:

| Topic | cosine only, best | live blend, best | blend minus cosine | live 0.55, cosine only | live 0.55, live blend |
|---|---|---|---|---|---|
| Border | 0.754 (0.635 to 1.000) at 0.650 | 0.754 (0.635 to 1.000) at 0.475 | +0.000 (-0.021 to +0.021) | F1 0.647, recall 0.881 | F1 0.534, recall 0.409 |
| Malik visit | 0.866 (0.866 to 1.000) at 0.600 | 0.866 (0.866 to 1.000) at 0.450 | +0.000 (+0.000 to +0.000) | F1 0.852, recall 0.801 | F1 0.441, recall 0.311 |
| Cyber fraud | 0.333 (0.024 to 0.857) at 0.875 | 0.533 (0.020 to 1.000) at 0.650 | +0.200 (-0.050 to +0.457) | F1 0.069, recall 1.000 | F1 0.265, recall 0.900 |

Same-story pair AUC over all pairs, cosine against blend: border 0.922 and 0.925, Malik 0.748 and 0.743, cyber fraud 0.951 and 0.974.

What the re-recorded baseline shows:

- **Rule 2's floor barely moved.**
  The lower edge of the baseline interval stays 0.635 on the border Topic and 0.866 on the Malik Topic, and moves from 0.024 to 0.020 on the cyber fraud Topic.
  From this entry on, rule 2 reads its floor from the live blend column, since that is the system the analyst runs.
- **At its best threshold, the blend clusters as well as cosine alone.**
  No difference is distinguishable from zero on any Topic; on cyber fraud the point estimate gains 0.200, but its interval reaches -0.050.
- **The live threshold is in the wrong place for the blend.**
  The blend lowers every score, so the best threshold falls from 0.650 to 0.475 on the border Topic and from 0.600 to 0.450 on the Malik Topic.
  At the live 0.55 the blend recovers 41% of same-story pairs on the border Topic and 31% on the Malik Topic, against 88% and 80% on cosine alone.
  This matches the pair-level finding of issue #107, and agrees with the cyber fraud Replay miss of `prayagraj-mule-account-gang`.
  Moving the threshold or the blend weight is a separate change, measured on its own against this baseline; nothing changed here.

---

## pgvector Index — PostgreSQL

**Current implementation (migration 003):**
- Index type: HNSW (Hierarchical Navigable Small World)
- Params: m=16, ef_construction=64 (env: HNSW_M, HNSW_EF_CONSTRUCTION)
- Performance: Self-tuning recall regardless of corpus size
- Build time: <60s for <100K vectors, ~5 minutes at 1M vectors
- Query latency: ~50ms at 1M vectors

**Upgrade for production (RTX 4090 tier):**
- Params: m=32, ef_construction=128 (higher recall, more RAM)
- Hardware needed: 32GB RAM (HNSW graph lives in memory)

**Config change:**
```
HNSW_M=32
HNSW_EF_CONSTRUCTION=128
```

**Code change:** Zero in application code. The `<=>` operator works identically.
Re-run migration 003 with new params if upgrading.

---

## X/Twitter Adapter — `social` service

**Current implementation:**
- Mode: Pay-per-use polling (tweepy + Bearer Token)
- Access: 7-day recent search only, polling every 15 minutes per topic
- Cost: $0.005/read — budget cap enforced via X_MONTHLY_READ_CAP env var
- Default cap: $200/month (40,000 reads) — adjustable
- No filtered stream (real-time push not available on pay-per-use)

**Upgrade when available:**
- Mode: Filtered stream (real-time push — posts arrive instantly)
- Access: Full-archive search (back to 2006) + real-time stream
- Requirement: X Enterprise API — negotiate contract with X Corp post-award

**Hardware needed:** None — contractual/budget requirement

**Config change:**
```
X_ADAPTER_MODE=polling          →  X_ADAPTER_MODE=stream
X_MONTHLY_READ_CAP=40000        →  X_MONTHLY_READ_CAP=unlimited
X_BEARER_TOKEN=<same key>       →  X_BEARER_TOKEN=<enterprise token>
```

**Code change:** Zero. `XPollingAdapter` and `XStreamAdapter` both implement
`SourceAdapterBase`. Social service loads by `settings.X_ADAPTER_MODE`.

---

## X/Twitter API Application — Approved Use Case

See `docs/x_api_application.md` for the exact use case description to submit
to developer.x.com when applying for API access.

Steps to activate X adapter:
1. Create X account with any email
2. Go to developer.x.com → sign up → fill use case form (use docs/x_api_application.md)
3. Instant approval for pay-per-use
4. Set X_ADAPTER_ENABLED=true and X_BEARER_TOKEN in .env
5. Set X_MONTHLY_READ_CAP to desired budget limit

---

## CLIP Semantic Classification — `vision` service

**Current implementation:**
- Model: `openai/clip-vit-base-patch32` (CPU, ~1.5GB RAM, ~800ms/image)
- Used for: analyst-defined category classification of ingested images
- Categories: user-defined at topic creation (`topic.clip_categories`)

**Upgrade when available:**
- Model: `openai/clip-vit-large-patch14` (GPU, ~6GB VRAM, ~50ms/image)
- Significantly better zero-shot accuracy on domain-specific categories

**Hardware needed:** Any CUDA GPU (GTX 1080+) for meaningful speed improvement

**Config change:**
```
CLIP_MODEL_NAME=openai/clip-vit-base-patch32  →  CLIP_MODEL_NAME=openai/clip-vit-large-patch14
```

**Code change:** Zero. `CLIPClassifier` reads `settings.clip_model_name`. No other changes.

---

## EfficientNet-B0 Deepfake (non-face/video) — `vision` service

**Current implementation:**
- Model: `umm-maybe/AI-image-detector` (EfficientNet-B0, HuggingFace → ONNX)
- ONNX size: ~20MB | Inference RAM: ~100MB
- Speed: ~2s per frame on CPU
- Accuracy: ~87% on CIFAKE, ~80-85% on out-of-distribution GenImage
- Used for: landscape, architecture, and non-face AI-generation detection
- License: Apache 2.0

**Upgrade when available:**
- Model: DIRE (Detecting AI-Generated Images via Reconstruction Error)
- Set `VISION_DEEPFAKE_VIDEO_MODEL=dire` and `VISION_DEVICE=cuda`
- Speed: ~2s per frame on GPU (vs 90s on CPU — impractical without GPU)
- Accuracy: ~94% on GenImage benchmark

**Hardware needed:** RTX 3080+ (8GB VRAM — DIRE uses diffusion model in VRAM)

**Config change:**
```
VISION_DEEPFAKE_VIDEO_MODEL=efficientnet  →  VISION_DEEPFAKE_VIDEO_MODEL=dire
VISION_DEVICE=cpu                         →  VISION_DEVICE=cuda
```

**Code change:** Zero. Both implement `DeepfakeDetector` ABC. Factory function in
`detectors/__init__.py` instantiates by `settings.vision_deepfake_video_model`.

---

## pHash Perceptual Hashing — `vision` service

**Current implementation:**
- Library: `imagehash` (pure Python, <1ms/image)
- Hash: 64-bit integer stored as BIGINT in `media_assets.phash`
- Lookup: SQL `BIT_COUNT(phash # query_phash) <= threshold` (Hamming distance)
- Default threshold: `PHASH_DUPLICATE_THRESHOLD=8` (near-duplicate)

**Upgrade path:** None required — pHash is CPU-native, no GPU benefit.

**Config change:**
```
PHASH_DUPLICATE_THRESHOLD=8  →  adjust threshold for precision/recall trade-off
```

**Code change:** Zero. Threshold read from `settings.phash_duplicate_threshold`.

---

## Offline Geocoding — `reporter` service

**Current implementation:**
- Library: `geonamescache` (bundled offline city/country data — ~5MB)
- No network calls, no API key required
- Coverage: ~50,000+ cities + all countries
- Speed: <1ms per lookup (in-memory dict)

**Upgrade path:** None required — geonamescache is hardware-agnostic.
For higher-precision geocoding (street-level), switch to Nominatim (self-hosted
OSM) by replacing `geocoder.py` logic. No settings.py change required.

**Config change:** None required.

**Code change:** Replace `geocoder.py` lookup logic only.

---

## Article Browser - `scraper` service (2026-11-18)

**Current implementation:**
- Crawl4AI over Playwright Chromium, one browser per article (`fetch_article`).
  A browser shared across articles carried outlet meter cookies: The Hindu walls every free article after the second read in one session.
- Memory: about 350-450 MB per running Chromium (compose note on `scrape-web-worker`).
  At most `SCRAPER_CONCURRENCY` (2) run at once, inside `SCRAPER_MEM_LIMIT` (3g).
- Time: each article pays a browser start, bounded by `SCRAPER_BROWSER_LAUNCH_TIMEOUT_S` (15) apart from the page's `SCRAPER_REQUEST_TIMEOUT_S` (30).

**Upgrade path:** None needed for a GPU.
On a larger node, raise `SCRAPER_CONCURRENCY` together with `SCRAPER_MEM_LIMIT`, about 450 MB per slot.

**Config change:** `SCRAPER_CONCURRENCY`, `SCRAPER_MEM_LIMIT`.

**Code change:** None.

---

## PDF Text Extraction — `scraper` service

**Current implementation:**
- Library: PyMuPDF (`pymupdf>=1.24`, ~15MB)
- Type: CPU-only text extraction from PDF pages
- Speed: ~50ms per page on CPU (negligible)
- Memory: ~50MB per open document (released after extraction)
- Optional dependency: if not installed, feature silently disabled with INFO log

**Upgrade path:** None required — PyMuPDF is CPU-native, no GPU benefit.
For OCR on scanned PDFs (image-only pages), add Tesseract + pytesseract.

**Config change:** None. Install dependency: `pip install pymupdf`

**Code change:** None. `pdf_extract.py` handles missing import gracefully.

---

## PDF Rendering — `reporter` service

**Current implementation:**
- Library: WeasyPrint (HTML → PDF via Cairo + Pango rendering stack)
- No hardware dependency — CPU-only, ~500ms per report PDF
- Requires system libs: libcairo2, libpango, libgdk-pixbuf (in Dockerfile)

**Upgrade path:** None required — WeasyPrint is hardware-agnostic.

**Config change:** None required.

**Code change:** None.

---

## Translation — `analyst` service

**Current implementation:**
- Model: `facebook/nllb-200-distilled-600M` (~2.4GB, CPU-capable)
- Languages: 200+ — zh, hi, ar, ur, ru all handled by single model
- Speed: **45 to 70s per article on CPU** (measured 2026-09-15 on Hindi, end to end through `analyse_content`)
- Speed with one sentence per segment: **about 100s for a 1500-char Hindi item on CPU** (2026-11-17, 14 segments, batch 8 sorted by length, shared 4 cores). A live item took 160s end to end under contention, inside `job_timeout = 300` with little margin. Do not raise `TRANSLATION_MAX_CHARS` on CPU without raising the job timeout too, since it is the size of every chunk.
- Superseded: "~4 min per article", measured 2026-04-17 before the char and token clamps existed
- Model cold-load: ~25s on CPU from HF cache volume
- Chunk size: `TRANSLATION_MAX_CHARS=1500` source chars per job (Chinese chars ≈ 1 token each, NLLB max 1024 tokens).
  Raised to 5000 on GPU, it cuts the number of chunks, not what is translated.
- Chunked translation (2026-11-17): the whole item is translated, one chunk per job.
  `analyse_content` translates the first chunk; when text is left it sets `content_items.translation_pending_from` to the source offset the next chunk starts at, and enqueues `translate_chunk` on `arq:analyst`.
  Each `translate_chunk` translates the next chunk, appends it to `translated_text`, stores and geocodes its entities, and enqueues the next one.
  A chunk ends at the last whole sentence that fits, so no sentence is split between two chunks.
  The cap that bounded CPU per item is now the cap per job; before this, 1500 chars left 78% of live BBC Hindi text untranslated.
- Chunk cost on CPU: about 100s for a 1500-char Hindi chunk (the per-segment figure above).
  A median item needs about 290s in total and the largest seen (17651 chars) about 1165s, in 12 to 14 jobs.
- Total cap: `TRANSLATION_MAX_TOTAL_CHARS=20000` per item across all its chunks.
  Past it the rest is not translated and `translation.total_cap_reached` says so.
- Chunk timeout: `TRANSLATION_CHUNK_TIMEOUT_S=240`, inside the worker's `job_timeout = 300`.
  A chunk past it, or one whose translation fails, is not retried (`max_tries=1`, ADR 0007 decision 7): the item is completed with the translation it has, and `translation.chunk_abandoned` logs at WARNING.
  The torch thread runs on until it returns; the timeout bounds the job, not the thread.
- The gate: an item with a pending offset is held out of clustering, near-duplicate detection, tracker matching and RAG (`anveshak.quality_db.SQL_TRANSLATION_COMPLETE`), so it is clustered once, on the entities of its whole text.
  The entity MinHash is recomputed over all its entities on completion.
- Head only, by design: the embedding (MiniLM reads 256 word pieces, which the first chunk fills), topic relevance, sentiment, keywords, the concern score and template matching.
  Identifiers are read from the whole source text in `analyse_content`, with Indic digits mapped to ASCII.
- Sweep: the analyst scheduler re-enqueues the next chunk of an item that has not advanced for `TRANSLATION_PENDING_RESWEEP_S=1800`, and completes one that has not advanced for `TRANSLATION_PENDING_GIVE_UP_S=86400` (`translation.pending_given_up`, WARNING).
- Throughput: chunks share the analyst worker's `ANALYST_MAX_JOBS` slots with new items, so a backlog of long items slows new analysis rather than needing a second resident NLLB copy (about 2.4 GB more).
  A dedicated translation worker, as ADR 0007 describes, is the step up when that contention shows.
- Segmentation: one sentence per segment, never a whole passage. NLLB is sentence-level, and a 480-token passage dropped sentences and invented names (2026-11-16). `TRANSLATION_MAX_INPUT_TOKENS=160` caps each segment; a longer sentence is split into token windows. See `.agents/skills/learned/references/nllb-multi-sentence-passage-hallucinates.md`.
- Batch: `TRANSLATION_BATCH_SIZE=8` segments per forward pass. Raise on GPU; on CPU each extra segment adds activation memory to every concurrent analyse job.
- Segment cap: `TRANSLATION_MAX_SEGMENTS=64` per item. Each segment is a generate call of up to `TRANSLATION_MAX_TOKENS`, so text split into hundreds of tiny sentences would otherwise run past the job timeout. `translation.segments_capped` logs when it applies.
- Translates non-English `clean_text` → English `translated_text` before NLP/embedding
- All downstream NLP, clustering, RAG, and reports operate on English text
- **Memory:** analyst container needs **12GB RAM on CPU** at `ANALYST_MAX_JOBS=4`. The 6GB figure OOM-killed the worker 12 times in 15 hours. See Re-measurement 2026-09-15.
- **Bottleneck:** CPU translation is the slowest step, and it sits on the embedding critical path rather than beside it. `all-MiniLM-L6-v2` has an English WordPiece vocabulary, so a non-English item cannot be embedded until it has been translated, and clustering, signals, relevance and candidate promotion all wait behind that. See [ADR 0007](docs/adr/0007-language-packs.md).
- **Device:** `TRANSLATION_DEVICE` (added 2026-09-15). Was a hardcoded `device=-1` in both `translation.py` and `download_models.py`, which made this whole section unreachable by env var. Both sites now read the setting, and `analyse-init` is given the var alongside `STANCE_DEVICE` and `HOSTILITY_DEVICE`: pre-caching on a different device than the worker loads on raises nothing.

**Upgrade when available:**
- Model: `facebook/nllb-200-1.3B` (~5.2GB, ~3s/article on GPU)
- Model: `facebook/nllb-200-3.3B` (~13GB, ~1s/article on GPU) — best quality for Arabic/Urdu
- With GPU: `TRANSLATION_MAX_CHARS=5000` is safe (GPU handles longer sequences fast), and an item needs a third as many chunks

**Hardware needed:** RTX 3080+ (8GB VRAM for 1.3B, 16GB for 3.3B)

**Config change:**
```
TRANSLATION_MODEL=facebook/nllb-200-distilled-600M  →  TRANSLATION_MODEL=facebook/nllb-200-1.3B
TRANSLATION_MAX_CHARS=1500                          →  TRANSLATION_MAX_CHARS=5000
TRANSLATION_DEVICE=cpu                              →  TRANSLATION_DEVICE=cuda
```

`TRANSLATION_DEVICE` takes the transformers device strings, so `cuda:1` names a card on a multi-GPU host.

**Code change:** Zero. `analyst/translation.py` and `analyst/download_models.py` both read `settings.translation_device`.

Both images pin the CPU torch wheel, so `cuda` raises `Torch not compiled with CUDA enabled` until they are rebuilt against a CUDA index.
That error does not stop the worker.
`_get_pipeline()` is called inside the `try` in `translate_to_english`, so the item logs `translation.failed`, `jobs.py` logs `analyst.translation_failed_fallback`, and the pipeline continues with untranslated text.
Every subsequent item repeats the failed model load, because `_pipeline` stays `None` and nothing caches the failure.
So a device set ahead of the image rebuild degrades the corpus quietly rather than failing the deployment.
Verify a device change by reading `translation.failed`, not by watching for a crash.
A startup preflight that loads the pipeline once at worker start would make this loud, and is not implemented yet.
See Torch Wheel Variant.

---

## Sentiment Analysis — `analyst` service

**Current implementation:**
- Library: VADER (Valence Aware Dictionary and sEntiment Reasoner)
- Type: Rule-based, pure Python, ~1MB memory
- Speed: <1ms per article (negligible)
- Output: compound score [-1.0, 1.0] stored in `content_items.labels.sentiment`

**Upgrade path:** None required — VADER is CPU-native, no GPU benefit.
For domain-specific sentiment (military/intelligence language), consider fine-tuning
a DistilBERT classifier on labelled OSINT data when GPU available.

**Config change:** None required.
**Code change:** None.

---

## Keyword Extraction — `analyst` service

**Current implementation:**
- Library: YAKE (Yet Another Keyword Extractor)
- Type: Unsupervised, statistical, pure Python
- Speed: <10ms per article (negligible)
- Output: top-10 key phrases stored in `content_items.labels.keywords`

**Upgrade path:** None required — YAKE is CPU-native, no GPU benefit.

**Config change:** None required.
**Code change:** None.

---

## Stance and Hostility — `analyst-worker` service

Added for issue #28. Two models, because the measures are independent: stance is
direction toward a narrative, hostility is intensity, and neither predicts the
other. A furious post supporting a narrative and a calm post opposing it are
opposite in stance and indistinguishable to any single sentiment score.

Both are multilingual, so content is read in its own language rather than
through a translation. The existing VADER score stays as a content filter,
where a rough English-only value is acceptable because nothing alerts on it.

**Current implementation:**
- Stance: `MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7`, zero-shot NLI, ~560 MB, CPU
- Hostility: `textdetox/xlmr-large-toxicity-classifier`, text classification, ~2.2 GB, CPU
- Batch size: 8 each
- Speed on CPU: roughly 300 to 800ms per item for the pair
- Output: `content_items.stance` and `content_items.hostility` columns

Cost is bounded by `STANCE_MIN_CLUSTER_SIZE`: only clusters at or above it are
scored, because a timeline is only drawn where there is something to draw.
`STANCE_MIN_CLUSTER_SIZE` must stay at or below `PROMOTION_MIN_ITEM_COUNT`, or a
promoted Topic arrives with no stance data and its timeline renders empty. That
is an invariant test rather than a note.

**Upgrade path (GPU):**
- `STANCE_DEVICE=cuda`, `HOSTILITY_DEVICE=cuda`
- `STANCE_BATCH_SIZE=32`, `HOSTILITY_BATCH_SIZE=32`
- `STANCE_MODEL=MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7` still
  fits comfortably; on a 24 GB card `joeddav/xlm-roberta-large-xnli` is the
  quality step up
- `STANCE_MIN_CLUSTER_SIZE` can drop to 2 once inference is cheap, which
  extends the timeline to smaller narratives

**Config change:** env vars only.
**Code change:** None.

---

## Torch Wheel Variant - `analyst` and `vision` services

Both services install torch from the PyTorch CPU index rather than from PyPI:

```dockerfile
RUN uv pip install --system --no-deps torch --index-url https://download.pytorch.org/whl/cpu
```

The version is the one `uv.lock` pins, because the build sets `UV_CONSTRAINT` from the lock before this line.
`2.14.1+cpu` satisfies the locked `torch==2.14.1`.
`--no-deps` leaves torch's own dependencies to the next install, which takes them from PyPI under the same constraints, since the CPU index does not carry every version the lock pins.
To move torch, change the lock with `uv lock --upgrade-package torch`, not the Dockerfile.
See `.agents/skills/learned/references/docker-build-ignores-uv-lock.md`.

The default PyPI torch wheel declares the CUDA runtime as hard dependencies.
That was once an x86_64-only problem, but current torch ships CUDA-enabled aarch64 wheels too, so an ARM CPU-only host pulls them as well.
Measured in this repo: `nvidia-cuda-runtime`, `nvidia-cudnn`, `nvidia-curand`, `nvidia-nvjitlink`, `nvidia-nvshmem-cu13` and `triton`, roughly 10 GB of wheels that cannot execute without a GPU.
The analyst image reached 9.93 GB, most of it dead weight, and two consecutive builds died with `No space left on device` after filling a 60 GB Docker VM disk.

This is a build-time packaging choice, not a runtime device string, so it does not weaken the hardware independence rule.
`STANCE_DEVICE`, `HOSTILITY_DEVICE` and `VISION_DEVICE` still come from env vars.
A CPU wheel raises `Torch not compiled with CUDA enabled` when one of them is set to `cuda`, which is the loud failure the rule wants, not a silent fallback to CPU.

**Upgrade path (GPU):**
- Change `--index-url` to the CUDA build matching the host driver, for example `https://download.pytorch.org/whl/cu124`, in `services/analyst/Dockerfile` and `services/vision/Dockerfile`
- Rebuild both images
- Then set the device env vars listed in the summary checklist below

**Config change:** None.
**Code change:** One line per Dockerfile, plus an image rebuild.

---

## Production Node Sizing (2026-09-15)

Derived from the re-measurement above rather than from the tier table at the top of this file.
The tier table sizes a class of machine; this section sizes the one node a deployment actually buys.

### Why the GPU decision is architectural, not a throughput preference

Translation is on the embedding critical path.
A non-English item cannot be embedded until NLLB has rendered it into English, because `all-MiniLM-L6-v2` reads an English WordPiece vocabulary, and NLLB generates autoregressively.
So the whole downstream pipeline, clustering through candidate promotion, waits on a 600M-parameter generation for every non-English item.

For an Indian-language OSINT deployment that is the majority of the corpus.
Measured on the development deployment's largest Topic: `hi=436, en=426`.
At that mix a CPU node tops out near 1,500 to 2,000 articles/day, against a production target of 10K.

This is the reason a GPU is mandatory rather than merely faster.
It is also the reason [ADR 0007](docs/adr/0007-language-packs.md) treats the embedding model and its calibrated thresholds as one versioned pack: a multilingual embedding model would take translation off the critical path entirely and change this sizing.

### Recommended node

Single node, on-premise.
Architectural rule 10 forbids a cloud LLM with real intel data, so this is an appliance rather than a cloud shape.

| | Spec | Reason |
|---|---|---|
| GPU | 1x L4 24GB (rack) or RTX 4090 24GB (appliance) | See VRAM budget below |
| CPU | 16 cores | Playwright, postgres, and the 90% of report generation that is SQL rather than LLM |
| RAM | 64 GB | Container limits already sum to ~27 GB, leaving nothing for postgres page cache on a 32 GB host |
| Storage | 2 TB NVMe, database on a volume separate from Docker | See storage budget below |

### VRAM budget, and why not to buy for a 72b model

`docs/gpu_reference.md` already contains the decision:

| GPU | Ollama model | Remaining for everything else |
|---|---|---|
| 24 GB | `qwen3:32b` (~22 GB) | ~2 GB, tight |
| 24 GB | `qwen3:14b` (~11 GB) | ~13 GB, comfortable |

Take the comfortable row.
`qwen3:72b` needs ~48 GB, which forces a dual-GPU or A100 build, and the LLM is not the quality bottleneck: report generation is roughly 90% SQL and 10% LLM.
Spending the VRAM on translation buys more than spending it on a larger language model.

The 13 GB that `qwen3:14b` leaves covers the analyst stack with room:

| Model | VRAM at fp16 |
|---|---|
| `facebook/nllb-200-1.3B` | ~2.6 GB |
| `MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7` (stance) | ~0.6 GB |
| `textdetox/xlmr-large-toxicity-classifier` (hostility) | ~2.2 GB |
| `BAAI/bge-large-en-v1.5` (embeddings) | ~1.3 GB |
| Total | ~7 GB |

Expected effect on the bottleneck: translation falls from 45 to 70s per article to roughly 3s, so the CPU ceiling of ~1,500/day becomes ~10,000/day, and `TRANSLATION_MAX_CHARS` can go from 1500 to 5000.
That last change matters for quality as well as speed: the 1500-char clamp currently truncates long articles, so part of the measured CPU speed is work not being done.

### Memory limits to change

Current `mem_limit` values in `infra/compose.yml` sum to ~23.9 GB for the application stack and ~26.7 GB with the observability profile.
Three are wrong, each with evidence from a real failure rather than from a model:

| Container | Now | Change to | Evidence |
|---|---|---|---|
| `analyse-worker` | ~~6g~~ 12g | done 2026-09-15; revert to 6g once on GPU | `anon-rss:6270008kB` at kill, 12 kills in 15 hours |
| `scrape-web-worker` | 3g | 6g | 2.469 GiB resident at 82% of limit, 6 `headless_shell` OOM kills |
| `postgres` | 1g | 8g | The HNSW graph is resident, and `HNSW_M=32` is the production target |

64 GB of host RAM also buys `ANALYST_WORKER_REPLICAS=2` to 4, which `compose.yml` already supports with zero code change.

### Storage budget

Measured on the development deployment:

| Item | Size |
|---|---|
| Docker images | 24.8 GB |
| `anveshak_analyst_models` volume | 6.75 GB |
| `anveshak_ollama_models` volume | 4.43 GB |
| `anveshak_vision_models` volume | 2.96 GB |
| Database | 153 MB at ~2,400 content items |

The database works out to about 64 KB per content item including the 384-dimension vector and its indexes.
Upgrading to `bge-large-en-v1.5` takes the vector from 384 to 1024 dimensions, so budget ~100 KB per item.
One million items is then ~100 GB before the HNSW graph.

2 TB, because the fixed costs are larger than the table suggests.
CUDA torch wheels take the images to roughly 40 GB, GPU models to roughly 20 GB (`qwen3:14b` at 9 GB, NLLB-1.3B at 5.2 GB), and on top of those sit the database, YouTube video at `YOUTUBE_MAX_VIDEO_SIZE_MB=500` per file, and the JSONL archives written before any retention purge.

Put the database on its own volume.
A Docker image pull must not be able to fill the disk postgres is writing to.
This has already happened once: two consecutive builds died with `No space left on device` after filling a 60 GB Docker VM disk. See Torch Wheel Variant.

---

## Summary Upgrade Checklist

When production hardware (RTX 3080+, 32GB RAM) is available, update these env vars in .env:

```bash
# NLP — upgrade to transformer models
SPACY_EN_MODEL=en_core_web_trf
SPACY_RU_MODEL=ru_core_news_lg
SPACY_ZH_MODEL=zh_core_web_trf

# LLM — upgrade to larger model (single model handles labels + reports)
OLLAMA_MODEL=qwen2.5:72b
OLLAMA_KEEP_ALIVE=-1

# Translation — upgrade to higher-quality model, and move it off the CPU
TRANSLATION_MODEL=facebook/nllb-200-1.3B
TRANSLATION_DEVICE=cuda
TRANSLATION_MAX_CHARS=5000

# Vision — enable GPU + better models
VISION_DEVICE=cuda
YOLO_MODEL_SIZE=xlarge
VISION_DEEPFAKE_VIDEO_MODEL=dire
CLIP_MODEL_NAME=openai/clip-vit-large-patch14

# Stance and hostility — enable GPU
STANCE_DEVICE=cuda
STANCE_BATCH_SIZE=32
HOSTILITY_DEVICE=cuda
HOSTILITY_BATCH_SIZE=32
# Cheap inference lets the timeline cover smaller narratives
STANCE_MIN_CLUSTER_SIZE=2

# Embeddings — upgrade (requires re-embedding migration)
EMBEDDING_MODEL=BAAI/bge-large-en-v1.5
EMBEDDING_DIMENSIONS=1024

# pgvector — upgrade index (run: make migrate-hnsw)
# No env var — run migration V2b
```

Pull Ollama model after hardware upgrade:
```bash
ollama pull qwen2.5:72b
ollama rm qwen2:7b
```

Zero application code changes required for any of the above.
The one exception is the torch wheel index, which is a build-time choice rather than an env var.
See the Torch Wheel Variant section above.

---

## YouTube Adapter — `social` service (2026-06-21)

**Current implementation:**
- YouTube Data API v3 for video metadata + comments (API key, free tier)
- `youtube-transcript-api` for caption extraction (zero API quota cost)
- On-demand video download via `yt-dlp` → existing vision pipeline
- No ML models — purely API-driven text extraction

**Hardware impact:**
- Caption extraction: ~0 CPU (text download, <1KB per video)
- Comment ingestion: ~0 CPU (API response parsing)
- On-demand video deepfake analysis: uses existing EfficientNet keyframe pipeline
  - 10-min video at 5s intervals = ~120 frames × ~200ms/frame = ~24s on CPU
  - Per-video only, analyst-triggered, not bulk
- Storage: video files 100MB-1GB each — `YOUTUBE_MAX_VIDEO_SIZE_MB=500` default

**Quota constraints (not hardware):**
- YouTube Data API v3: 10,000 units/day (free tier)
- `playlistItems.list` = 1 unit, `videos.list` = 1 unit, `commentThreads.list` = 1 unit
- `YouTubeQuotaGuard` enforces daily cap via Redis atomic counter (same pattern as `XSpendGuard`)
- `YOUTUBE_DAILY_QUOTA_CAP=9000` (reserve 1K headroom)

**Upgrade path:** Apply for elevated API quota through Google Cloud console for government use.

**Config change:**
```
YOUTUBE_API_KEY=<key>
YOUTUBE_ADAPTER_ENABLED=true
YOUTUBE_DAILY_QUOTA_CAP=9000
YOUTUBE_FETCH_COMMENTS=true
```

**Code change:** None required for hardware upgrades. GPU improves video deepfake speed only.
