#!/usr/bin/env python3
"""Measure what one embedding model costs to load and run on this hardware.

Prints, for one model at one max sequence length: cold load time, resident
memory after load, encode latency per item (batch 1, p50 and p95) over real
items, and the process's peak resident memory. One model per process, so the
peak belongs to that model alone.

Run inside an analyst image, where the model cache lives in the
analyst_models volume (HF_HOME=/app/models), so a download here is reused:

    docker cp scripts/probe_embedding_cost.py anveshak-analyse-worker-1:/tmp/
    docker cp tests/fixtures/relevance anveshak-analyse-worker-1:/tmp/relevance
    docker exec anveshak-analyse-worker-1 python -I /tmp/probe_embedding_cost.py \\
        /tmp/relevance/india_pakistan_border_fulltext.jsonl \\
        --model intfloat/multilingual-e5-small --max-seq-length 512 --threads 2

To check the scheduler's memory budget, run the same command in a throwaway
container from the analyst image started with --memory 1g.
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import numpy as np


def _status_kib(field: str) -> int | None:
    """A memory field from /proc/self/status, in KiB; None off Linux."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(f"{field}:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def _mib(kib: int | None) -> str:
    return "n/a" if kib is None else f"{kib / 1024:.0f} MiB"


def _texts(path: Path, limit: int, field: str) -> list[str]:
    texts = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            texts.append(row.get(field) or row["text"])
        if len(texts) == limit:
            break
    return texts


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("items", type=Path, help="golden set JSONL to take texts from")
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-seq-length", type=int, required=True)
    parser.add_argument(
        "--threads",
        type=int,
        help="torch threads (default: TORCH_NUM_THREADS, as the analyst worker sets it)",
    )
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--prefix", default="", help='e.g. "passage: " for e5')
    parser.add_argument(
        "--field",
        default="text",
        help='item field to encode; "translated_text" is what MiniLM embeds today',
    )
    args = parser.parse_args(argv)

    import torch

    if args.threads is None:
        from anveshak.analyst.settings import settings

        args.threads = settings.torch_num_threads
    torch.set_num_threads(args.threads)
    texts = [args.prefix + text for text in _texts(args.items, args.limit, args.field)]
    baseline_rss = _status_kib("VmRSS")

    started = time.perf_counter()
    from sentence_transformers import SentenceTransformer

    encoder = SentenceTransformer(args.model, device="cpu")
    encoder.max_seq_length = args.max_seq_length
    load_seconds = time.perf_counter() - started
    loaded_rss = _status_kib("VmRSS")
    load_peak = _status_kib("VmHWM")

    encoder.encode(texts[:1], normalize_embeddings=True)  # warm-up, not timed
    latencies = []
    tokens = []
    for text in texts:
        tokens.append(min(len(encoder.tokenizer(text)["input_ids"]), args.max_seq_length))
        tick = time.perf_counter()
        encoder.encode([text], normalize_embeddings=True)
        latencies.append(time.perf_counter() - tick)

    p50, p95 = np.percentile(latencies, [50, 95])
    peak = _status_kib("VmHWM")
    if peak is None:  # ru_maxrss is KiB on Linux, bytes on macOS
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    print(
        "\n".join(
            [
                f"model: {args.model}",
                f"max tokens: {args.max_seq_length}, torch threads: {torch.get_num_threads()}",
                f"items: {len(texts)}, tokens read p50 {int(np.median(tokens))} max {max(tokens)}",
                f"cold load: {load_seconds:.1f} s",
                f"RSS before load {_mib(baseline_rss)}, after load {_mib(loaded_rss)}"
                f" (peak during load {_mib(load_peak)})",
                f"encode per item: p50 {p50 * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms",
                f"peak RSS: {_mib(peak)}",
            ]
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
