from pydantic import Field
from pydantic_settings import BaseSettings


class AnalystSettings(BaseSettings):
    postgres_url: str = "postgresql://anveshak:anveshak@localhost:5433/anveshak"
    redis_url: str = "redis://localhost:6379"
    ollama_host: str = "http://ollama:11434"

    # NLP — hardware-controlled, see hardware.md
    # English-only NER. Non-English content is translated to English by NLLB first.
    spacy_en_model: str = "en_core_web_md"

    # Translation — hardware-controlled, see hardware.md
    # NLLB-200 translates non-English articles to English before NLP/embedding.
    # Upgrade: facebook/nllb-200-1.3B or facebook/nllb-200-3.3B on GPU.
    translation_enabled: bool = True
    translation_model: str = "facebook/nllb-200-distilled-600M"
    # Source chars translated per item. Whole sentences are kept while they
    # fit, the one that overruns is cut at a word boundary, and the rest is
    # not translated. Bounds the CPU cost per item.
    translation_max_chars: int = Field(default=1500, gt=0)
    # Source chars translated per item in total, across analyse_content and
    # the translate_chunk jobs that follow it, one translation_max_chars
    # chunk per job. Past it the rest of the item is not translated, and
    # translation.total_cap_reached says so. 20000 is about 14 chunks, and
    # about 23 minutes of CPU for the largest item seen (17651 chars).
    translation_max_total_chars: int = Field(default=20000, gt=0)
    # Timeout for one translate_chunk translation. Must stay inside the
    # analyst worker's job_timeout, so the job records an abandoned chunk
    # rather than being cancelled with the item still pending.
    translation_chunk_timeout_s: int = Field(default=240, gt=0)
    # An item whose translation has not advanced for this long has its next
    # chunk re-enqueued by the scheduler's sweep. The job id is the item and
    # offset, so a chunk still queued or running refuses the copy.
    translation_pending_resweep_s: int = Field(default=1800, gt=0)
    # An item whose translation has not advanced for this long is marked
    # complete with the translation it has, so it is clustered on that rather
    # than held out forever. translation.pending_given_up says so.
    translation_pending_give_up_s: int = Field(default=86400, gt=0)
    # Max output tokens per translated segment.
    translation_max_tokens: int = Field(default=512, gt=0)
    # Hard cap on ENCODER INPUT tokens per segment. Text is translated one
    # sentence per segment (see translation.py), and a sentence longer than
    # this is split into windows of this many tokens rather than cut. Must
    # stay well below the model's 512 position limit: past it generation
    # enters a degenerate regime that never terminates, and long before it
    # NLLB, a sentence-level model, starts dropping and inventing content.
    translation_max_input_tokens: int = Field(default=160, gt=0, lt=512)
    # Segments per forward pass. Hardware-controlled, see hardware.md: each
    # extra segment in a batch adds its activations to the job's peak memory.
    translation_batch_size: int = Field(default=8, ge=1)
    # Segments translated per item. Each one is a generate call, so text cut
    # into hundreds of tiny sentences would run past the job timeout. Segments
    # past the cap are not translated, and translation.segments_capped says so.
    translation_max_segments: int = Field(default=64, ge=1)
    # Device the NLLB pipeline is built on. Rule 6: never a literal in
    # service code. Accepts the transformers device strings, so "cuda:1"
    # names a card on a multi-GPU host.
    #
    # Setting this to cuda on a CPU-only torch wheel does NOT stop the worker.
    # _get_pipeline() is called inside the try in translate_to_english, so the
    # RuntimeError is caught, the item logs translation.failed, and jobs.py
    # falls back to untranslated text. Every item then repeats the failed load,
    # because _pipeline stays None and nothing caches the failure. The symptom
    # is a corpus quietly embedded in its own script, not an outage. Check
    # translation.failed before trusting a device change. See hardware.md.
    translation_device: str = "cpu"
    # Threads per torch op. Torch defaults to os.cpu_count(), so max_jobs
    # concurrent analyse jobs oversubscribe every core (4 jobs x 12 threads on
    # 12 cores). Hardware-controlled, see hardware.md.
    torch_num_threads: int = 2
    # Concurrent ARQ jobs in one analyst worker. Hardware-controlled, because
    # it is the term that decides peak memory: the resident models are a fixed
    # cost and every concurrent job adds its own inference activations on top.
    # A host whose mem_limit this overruns does not slow down, it OOMs and the
    # container restarts mid-job, which loses the chained work the job had not
    # enqueued yet. See hardware.md.
    analyst_max_jobs: int = 4
    # Concurrent jobs in the control worker: clustering, labelling, stance,
    # binding, naming, discovery and the crons (#70). Most of its jobs wait on
    # Ollama or Postgres rather than holding activations, so a second slot lets
    # binding run while a label is generated. Stance and hostility are the
    # memory term here. Hardware-controlled, see hardware.md.
    analyst_control_max_jobs: int = 2

    # Embeddings — hardware-controlled, see hardware.md
    embedding_model: str = "all-MiniLM-L6-v2"
    embedding_dimensions: int = 384

    # LLM — hardware-controlled, see hardware.md
    # Single model handles cluster labelling. All input text is English (post-translation).
    # Upgrade path: qwen2.5:72b on RTX 4090 — see hardware.md
    ollama_model: str = "qwen2:7b"
    # A cluster label is a short phrase. Named for the job rather than
    # LLM_MAX_TOKENS, because reporter and api both define an unrelated
    # llm_max_tokens of 2048 and one shared env var would silently cut
    # report generation to 512 the moment it reached those containers.
    llm_label_max_tokens: int = 512
    # Source-type suggestion returns a JSON list, so it needs a wider budget
    # than a cluster label. Separate setting, separate purpose.
    llm_discovery_max_tokens: int = 2048
    # Confidence stamped on a source the LLM suggested. The LLM returns no
    # calibrated score, so this is an operator judgement about how far to
    # trust a suggestion, and it is tuning rather than a constant. Distinct
    # from templates._CONFIDENCE_THRESHOLD, which is an accept floor for a
    # template match: same value today, different purpose.
    # Bounded: an out-of-range env var would outrank every genuinely derived
    # suggestion, so fail startup rather than corrupt the ranking silently.
    llm_discovery_confidence: float = Field(default=0.5, ge=0.0, le=1.0)

    # Clustering — Leiden community detection on blended similarity graph
    # Min blended similarity to form an edge in the graph. The blend lowers
    # every score, so this sits below cluster_assign_threshold (cosine only).
    # 0.50 for the border pilot; see docs/tuning_history.md and issue #108.
    clustering_similarity_threshold: float = 0.50
    clustering_min_cluster_size: int = 2  # communities smaller than this are discarded
    clustering_window_days: int = 30  # only cluster content from last N days (0 = no filter)
    cluster_archive_after_days: int = 90  # archive clusters older than N days
    cluster_assign_threshold: float = 0.60  # cosine sim to assign new item to existing cluster
    entity_blend_weight: float = (
        0.3  # weight of entity similarity in distance matrix (0=embedding only, 1=entity only)
    )
    minhash_num_perm: int = 128  # MinHash permutations (higher=more accurate, slower)

    # Stance and hostility — hardware-controlled, see hardware.md
    # Two models because the measures are independent: stance is direction
    # toward a narrative, hostility is intensity, and neither predicts the
    # other. Both are multilingual so content is read in its own language
    # rather than through a translation.
    # Upgrade: stance_device=cuda and larger batch sizes on GPU.
    stance_model: str = "MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7"
    stance_device: str = "cpu"
    stance_batch_size: int = 8
    stance_max_chars: int = 1000  # truncate before inference
    # Below this the zero-shot model is guessing between three hypotheses,
    # so the result is recorded as neutral rather than as a direction.
    stance_confidence_floor: float = 0.45
    # Clusters smaller than this are not scored. A timeline is only drawn
    # where there is something to draw, and inference is expensive on CPU.
    stance_min_cluster_size: int = 5
    stance_max_items_per_cluster: int = 500
    # Languages both models read well enough to trust. Content outside this
    # set is marked unsupported_language rather than silently scored.
    stance_supported_languages: list[str] = [
        "en",
        "hi",
        "bn",
        "ta",
        "te",
        "mr",
        "gu",
        "kn",
        "ml",
        "pa",
        "ur",
        "ne",
        "si",
        "ar",
        "fr",
        "de",
        "es",
        "ru",
        "zh",
        "tr",
    ]

    hostility_model: str = "textdetox/xlmr-large-toxicity-classifier"
    hostility_device: str = "cpu"
    hostility_batch_size: int = 8
    hostility_max_chars: int = 1000
    # Label fragments the toxicity head uses for its hostile class. The head
    # reports the winning class, which may be the benign one, so a confident
    # benign label inverts to a low hostility rather than a high one.
    hostility_positive_labels: list[str] = ["toxic", "offensive", "hate", "label_1"]

    # Candidate Topic promotion gates — issue #26. All four must pass.
    promotion_min_independent_sources: int = 3
    promotion_min_item_count: int = 10
    # Novelty: a cluster closer than this to an existing Topic centroid is a
    # rediscovery, and the inbox fills with them if this gate is omitted.
    promotion_max_similarity_to_existing: float = 0.80
    # Persistence across clustering runs. Below two, a single spike promotes.
    promotion_min_runs: int = 2
    # Bounds one detection pass. The loop issues two further queries
    # per cluster, one of them a pgvector scan.
    detection_max_clusters_per_pass: int = 500

    # Situation Binding - issue #60, ADR 0008. Two Narrative Clusters in a
    # Topic join one Situation when the identifiers they share score at or
    # above the threshold. Each identifier type contributes its weight once,
    # however many values of it the pair shares, so five shared news domains
    # weigh no more than one.
    #
    # Keys are extracted_entities.entity_type, identifiers.IDENTIFIER_TYPES.
    # NEVER a spelling the extractor does not write (UPI_ID, PHONE,
    # CRYPTO_WALLET): keyed on that, binding silently matches nothing.
    # A type absent here weighs 0.0.
    #
    # Strong financial and messaging identifiers bind on their own. Weak types
    # (URL_DOMAIN, IFSC, public social handles) sit below the threshold,
    # because every cluster in a Watch Space cites the same few news domains
    # and a flat rule would collapse a Topic into one meaningless Situation.
    # The public types sum below the threshold even together, so a pair
    # sharing a news domain and the same public handles still stays apart.
    situation_binding_threshold: float = 1.0
    situation_binding_weights: dict[str, float] = {
        "UPI": 1.0,
        "PHONE_IN": 1.0,
        "PHONE_INTL": 1.0,
        "CRYPTO_BTC": 1.0,
        "CRYPTO_ETH": 1.0,
        "CRYPTO_TRC20": 1.0,
        "TELEGRAM_HANDLE": 1.0,
        "BANK_ACCOUNT": 1.0,
        "EMAIL": 0.6,
        "PAN": 0.6,
        "GSTIN": 0.6,
        "UDYAM": 0.6,
        "SEBI_REG": 0.6,
        "X_HANDLE": 0.15,
        "INSTAGRAM_HANDLE": 0.15,
        "FACEBOOK_HANDLE": 0.15,
        "URL_DOMAIN": 0.2,
        "IFSC": 0.15,
    }

    # Situation naming - issue #62, ADR 0008. A Situation is named once, by
    # one LLM call over its full membership, and the name is frozen. It is
    # named again only when membership has turned over past this fraction of
    # the clusters the name was chosen from, measured as the Jaccard distance
    # between that set and the current one, so clusters leaving and clusters
    # joining both count. Strictly above 0, or every pass that moved a single
    # cluster would rename; at 1.0 only a complete turnover renames.
    situation_rename_turnover_fraction: float = Field(default=0.5, gt=0.0, le=1.0)
    # Items sampled from each member cluster, earliest published first, so
    # the prompt covers the whole arc rather than its loudest cluster.
    situation_naming_items_per_cluster: int = Field(default=5, ge=1)
    # Hard cap on scraped text in the prompt, across every member. A large
    # CPU prompt makes Ollama return 500 rather than slow down.
    situation_naming_max_chars: int = Field(default=6000, ge=500)
    # A name is a short phrase. Its own setting, not llm_label_max_tokens:
    # cluster labels also carry a summary and need the wider budget.
    situation_naming_max_tokens: int = Field(default=128, ge=16)
    situation_naming_timeout_s: int = Field(default=300, ge=1)

    # Manufactured Narrative signal — issue #32. The inverse of the existing
    # convergence rule: item and account counts climb while independent
    # source count stays flat. The ceiling must sit strictly below
    # promotion_min_independent_sources, or one cluster qualifies as both a
    # promotion candidate and a manufactured narrative at the same time.
    manufactured_max_independent_sources: int = 2
    manufactured_min_item_count: int = 15
    manufactured_min_account_count: int = 5
    # Items sampled to show the repeated claim across accounts. Bounded
    # because the card shows a sentence, not the whole cluster.
    manufactured_claim_sample_size: int = 25
    # Bounds one pass. Unbounded, this is a GROUP BY join across every
    # active cluster and all of its content, every signal cycle.
    manufactured_max_clusters_per_pass: int = 500

    # Mobilization lexicon — issue #33. A versioned file rather than
    # patterns in code, because the customer owns this vocabulary and an
    # analyst must be able to read exactly what fired a signal.
    mobilization_lexicon_path: str = "/workspace/infra/configs/lexicons/mobilization.yaml"
    mobilization_min_items: int = 2  # items in a cluster carrying a call
    mobilization_window_days: int = 7  # how far back a pass looks
    # Per topic, not global. A global cap ordered by cluster UUID
    # starved every organisation whose UUIDs sorted late.
    mobilization_max_items_per_topic: int = 500
    # Hard cap on text handed to the lexicon. The patterns come from a
    # file the customer edits, so an unbounded input is an unbounded
    # regex run on the scheduler's event loop.
    mobilization_max_text_chars: int = 20000
    # Model confirmation of lexicon candidates — issue #34. Off until
    # both acceptance bars are measured on a labelled set drawn from
    # public reporting. The lexicon runs alone meanwhile, which still
    # produces a defensible signal because it cites its phrase.
    mobilization_confirm_enabled: bool = False
    mobilization_confirm_max_chars: int = 1500
    mobilization_confirm_max_tokens: int = 256
    mobilization_confirm_timeout_s: int = 120

    # Label staleness detection
    label_staleness_change_threshold: float = 0.30  # re-label if >30% items changed

    # Credibility auto-update (deepfake drop — 7.3, 7.4)
    credibility_deepfake_drop: float = 1.0  # pts subtracted per high-risk deepfake item
    credibility_min_auto_drop: float = 1.0  # minimum drop delta to write audit log (noise filter)

    # Cross-verification boost (7.1) — hardware-controlled, see hardware.md
    credibility_high_threshold: float = 60.0  # min score for a source to be "high credibility"
    credibility_cross_verify_boost: float = 5.0  # pts added per cross-verification pass
    credibility_min_auto_boost: float = (
        1.0  # minimum boost delta to write audit log (separate from drops)
    )

    # Contradiction scoring (7.2)
    credibility_contradiction_drop: float = 5.0  # pts subtracted per contradiction pass
    credibility_noise_ratio_threshold: float = 0.6  # fraction of unclustered items to trigger drop
    credibility_contradiction_min_items: int = 5  # source must have >= N items to be evaluated

    # Content quality thresholds moved to anveshak.quality_settings (ADR 0011):
    # the verdict is decided at insert, and the analyst trusts the stored one.

    # Topic relevance gate — filter irrelevant content before clustering
    # Cosine similarity floor between content embedding and topic query embedding.
    # Per-topic override via topics.topic_relevance_threshold (auto-calibrated).
    # Global default is fallback for topics with < min_items scored content.
    topic_relevance_threshold: float = 0.35

    # Auto-calibration of per-topic relevance thresholds.
    # Runs periodically. Per topic, over the last 7 days of scores, an item
    # stands out at median + noise_k * 1.4826 * MAD, and that is the cutoff,
    # capped at topic_relevance_threshold and floored at floor. So it only
    # ever lowers the cutoff, and only for a topic whose whole background is
    # low. It never passes a fixed share of a topic.
    relevance_calibration_interval_s: int = 21600  # 6 hours
    # Robust standard deviations above the background an item must reach.
    relevance_calibration_noise_k: float = Field(default=3.0, gt=0)
    relevance_calibration_floor: float = 0.08  # never accept pure noise
    relevance_calibration_min_items: int = 20  # skip topics with too few scored items

    # Near-duplicate detection (semantic dedup)
    near_duplicate_similarity_threshold: float = 0.95  # cosine similarity floor
    near_duplicate_batch_size: int = 200  # max items to compare per topic per run

    # pgvector HNSW index — migration-only params, see hardware.md
    hnsw_m: int = 16  # max connections per layer
    hnsw_ef_construction: int = 64  # build-time search width

    # Engine C — Identifier intelligence
    identifier_extraction_enabled: bool = True  # extract phones, UPI, crypto, etc. from content
    template_matching_enabled: bool = True  # match content against scam/fraud templates
    identifier_cluster_interval_s: int = 300  # identifier clustering loop interval (seconds)

    # Redis TTL on anveshak:geocode:v2:* cache keys. geocoded_locations in
    # Postgres is the durable copy, so expiry costs one lookup, never data.
    # Redis runs noeviction, so a cache key with no TTL stays until deleted
    # and the key space grows with every new place name. 30 days by default.
    geocode_cache_ttl_s: int = Field(default=2_592_000, ge=1)

    # Signal engine
    signal_check_interval_s: int = 300  # check every 5 minutes

    # Hostility shift signal — issue #30. Fires when the multilingual
    # hostility measure rises sharply against its own baseline.
    #
    # It used to fire on the English VADER lexicon applied to
    # machine-translated text, which for Hindi discourse is a false positive
    # waiting to be raised to an intelligence customer. The lexicon score
    # survives as a content filter, where a rough value is acceptable
    # because nothing alerts on it.
    hostility_shift_threshold: float = 0.15  # min rise in mean hostility (0.0-1.0)
    hostility_shift_window_hours: int = 24  # recent window to compare
    hostility_shift_baseline_days: int = 7  # baseline average window

    # Cross-topic cluster convergence
    cross_topic_similarity_threshold: float = 0.85  # centroid cosine similarity
    cross_topic_check_interval_s: int = 900  # 15 minutes (0 = disabled)
    cross_topic_max_pairs: int = 50  # max convergence pairs per cycle

    # Historical backfill — criterion 2.9
    backfill_similarity_threshold: float = 0.85  # cosine similarity floor; see hardware.md
    backfill_interval_s: int = 600  # continuous backfill interval (0 = disabled)

    # Content archive + retention (0 = disabled, keep forever in PostgreSQL)
    # Items older than N days AND already clustered are archived to disk, then deleted.
    content_retention_days: int = 0
    content_archive_root: str = "/app/media/archive"

    # Scheduler throttling — max topics per clustering cycle (0 = unlimited)
    max_topics_per_cycle: int = 0

    # Prometheus metrics HTTP server port (8A.17)
    metrics_port: int = 8004  # Prometheus port; compose sets it per analyst container

    log_level: str = "INFO"
    model_config = {"env_prefix": "", "case_sensitive": False}


settings = AnalystSettings()
