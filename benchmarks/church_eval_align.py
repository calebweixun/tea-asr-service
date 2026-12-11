"""Estimate a constant SRT-vs-audio offset by decoding shifted item spans.

For a sample of items, decode the audio at ``start + delta`` for each candidate
``delta`` and score it against the item reference.  The delta with the lowest pooled
CER is the offset to *add* to the SRT times.  Only metrics are written.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

from benchmarks.cer_eval import edit_counts, normalize
from benchmarks.gold_offline_eval import SAMPLE_RATE, load_items, read_wav
from tea_asr.backend import TeaMlxBackend


def pick_items(items: list[dict], count: int, min_s: float) -> list[dict]:
    usable = [i for i in items if i["end_s"] - i["start_s"] >= min_s and len(i["reference"]) >= 8]
    if len(usable) <= count:
        return usable
    step = len(usable) / count
    return [usable[int(k * step)] for k in range(count)]


def evaluate_alignment(
    samples: np.ndarray,
    items: list[dict],
    backend: object,
    *,
    count: int = 30,
    min_s: float = 4.0,
    deltas: tuple[float, ...] = (-0.25, 0.0, 0.25),
) -> dict:
    """Score sampled item spans at nearby offsets using an already-loaded backend."""
    selected = pick_items(items, count, min_s)
    errors = {delta: 0 for delta in deltas}
    reference_chars = 0
    per_item: list[dict] = []
    for item in selected:
        reference = normalize(item["reference"])
        reference_chars += len(reference)
        row = {"id": item["id"], "cer_by_delta": {}}
        for delta in deltas:
            start = max(0, round((item["start_s"] + delta) * SAMPLE_RATE))
            end = min(samples.size, round((item["end_s"] + delta) * SAMPLE_RATE))
            if end - start < SAMPLE_RATE // 2:
                text = ""
            else:
                result = backend.transcribe(np.ascontiguousarray(samples[start:end]))
                text = str(result.text)
            counts = edit_counts(reference, normalize(text))
            errors[delta] += counts.errors
            row["cer_by_delta"][str(delta)] = round(
                counts.errors / max(1, len(reference)), 4
            )
        per_item.append(row)
    pooled = {
        str(delta): round(errors[delta] / max(1, reference_chars), 4)
        for delta in deltas
    }
    best_delta = (
        min(deltas, key=lambda delta: (errors[delta], delta))
        if selected and deltas
        else None
    )
    return {
        "items": len(selected),
        "pooled_cer_by_delta": pooled,
        "best_delta_s": best_delta,
        "per_item": per_item,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--wav", type=Path, required=True)
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--min-s", type=float, default=4.0)
    parser.add_argument(
        "--deltas", type=float, nargs="+",
        default=[-4, -3, -2, -1.5, -1, -0.5, 0, 0.5, 1, 1.5, 2, 3, 4],
    )
    args = parser.parse_args(argv)
    samples = read_wav(args.wav)
    items = load_items(args.answers)
    backend = TeaMlxBackend(args.model_path)
    backend.load()
    try:
        report = evaluate_alignment(
            samples,
            items,
            backend,
            count=args.count,
            min_s=args.min_s,
            deltas=tuple(args.deltas),
        )
    finally:
        backend.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        f"{args.answers.name}: best delta {report['best_delta_s']}s; "
        f"pooled {report['pooled_cer_by_delta']}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
