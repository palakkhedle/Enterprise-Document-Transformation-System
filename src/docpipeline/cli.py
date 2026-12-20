"""Command-line runner for the document pipeline.

docpipeline --samples                 # run all bundled sample documents
docpipeline --file note.txt           # run one document from a file
docpipeline --dir ./inbox             # run every document in a directory
cat note.txt | docpipeline            # or pipe a document on stdin
docpipeline --samples --json          # machine-readable output
docpipeline --dir ./inbox --metrics --workers 8   # batch with aggregate metrics
docpipeline --dir ./inbox --calibrate             # suggest per-type thresholds
docpipeline --dir ./inbox --min-confidence 0.3 --min-confidence lab_report=0.7
docpipeline --samples --stream        # watch each node land as it happens
docpipeline --dir ./inbox --review    # report what a human would have to supply
docpipeline --dir ./inbox --corrections fixes.json   # ...then hand it back
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from .agents import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MIN_CONFIDENCE,
    POLICY_DEFAULT_KEY,
    ConfidencePolicy,
    validate_confidence_policy,
)
from .batch import calibrate_thresholds, render_calibration, run_batch, summarize_batch
from .engine import Engine, get_engine
from .graph import build_pipeline
from .review import ReviewRequest, render_review, review_pipeline
from .samples import load_samples
from .stream import stream_pipeline

# Extensions treated as documents when reading a directory.
DOC_SUFFIXES = (".txt", ".md")


def _render(result: dict[str, Any], show_trace: bool = True) -> str:
    lines = [
        f"── {result.get('doc_id', 'doc')} — type={result.get('doc_type')} "
        f"status={result.get('status')}"
    ]
    if fields := result.get("fields"):
        lines.append("  fields:")
        lines.extend(f"    {k}: {v}" for k, v in fields.items())
    if errors := result.get("errors"):
        lines.append(f"  errors: {errors}")
    if warnings := result.get("warnings"):
        lines.append(f"  warnings: {warnings}")
    lines.append(f"  summary: {result.get('summary')}")
    # Streaming already printed the trace live, node by node; repeating it under
    # the result would just be the same lines a second time.
    if show_trace:
        lines.append("  trace:")
        lines.extend(f"    • {step}" for step in result.get("trace", []))
    return "\n".join(lines)


def _stream_docs(
    docs: list[dict[str, str]],
    engine: Engine,
    max_attempts: int,
    min_confidence: ConfidencePolicy,
) -> tuple[list[dict[str, Any]], float]:
    """Run documents one at a time, printing each node as it lands.

    Returns the same per-document results the batch runner would, plus the wall
    time, so the metrics and calibration blocks are computed from streamed runs
    exactly as they are from batched ones. The pipeline is compiled once and
    reused, which is also why this does not simply call ``run_batch``: the point
    is to emit output *during* a document, not after it.
    """
    pipeline = build_pipeline(
        engine=engine, max_attempts=max_attempts, min_confidence=min_confidence
    )
    results: list[dict[str, Any]] = []

    started = time.perf_counter()
    for doc in docs:
        doc_id = doc["id"]
        print(f"── {doc_id} — streaming", flush=True)
        state: dict[str, Any] = {}
        for event in stream_pipeline(pipeline, doc["text"], doc_id):
            print(event.render(), flush=True)
            state = event.state
        results.append(state)
        print(_render(state, show_trace=False))
        print()
    elapsed = time.perf_counter() - started

    return results, elapsed


def _review_docs(
    docs: list[dict[str, str]],
    engine: Engine,
    max_attempts: int,
    min_confidence: ConfidencePolicy,
    corrections: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], float, list[ReviewRequest], list[str]]:
    """Run documents with a human in the loop, applying corrections by doc id.

    A document the pipeline can finish alone is never interrupted, so this is
    the ordinary run for most of a corpus. The ones that do pause are collected
    as requests — the form a reviewer has to fill in — and resumed with whatever
    ``corrections`` carries for them. With nothing supplied a paused document is
    still resumed and finished as ``needs_review``: the two-step workflow is
    *report, then fix*, and the first step has to produce a complete run.

    Returns the per-document results, the wall time, the requests raised, and
    the ids that the supplied corrections actually completed.
    """
    pipeline = build_pipeline(
        engine=engine,
        max_attempts=max_attempts,
        min_confidence=min_confidence,
        interrupt_on_review=True,
    )
    results: list[dict[str, Any]] = []
    requests: list[ReviewRequest] = []
    resolved: list[str] = []

    started = time.perf_counter()
    for doc in docs:
        session = review_pipeline(pipeline, doc["text"], doc["id"])
        if session.paused:
            requests.append(session.request)
            result = session.resume(corrections.get(doc["id"]))
            if result.get("status") == "ok":
                resolved.append(doc["id"])
        results.append(session.result)
    elapsed = time.perf_counter() - started

    return results, elapsed, requests, resolved


def _load_corrections(path: str, parser: argparse.ArgumentParser) -> dict[str, dict[str, Any]]:
    """Read ``{doc_id: {field: value}}`` from a JSON file a reviewer filled in.

    Everything is checked here rather than at resume time: a typo in a file of
    corrections should fail before the run starts, not part-way through a corpus
    with some documents already finished.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        parser.error(f"--corrections {path!r}: {exc.strerror or exc}")
    except json.JSONDecodeError as exc:
        parser.error(f"--corrections {path!r} is not valid JSON: {exc}")

    if not isinstance(data, dict):
        parser.error(f"--corrections {path!r} must be a JSON object of doc_id → fields")
    for doc_id, fields in data.items():
        if not isinstance(fields, dict):
            parser.error(f"--corrections: {doc_id!r} must map to an object of field → value")
        if blank := sorted(k for k, v in fields.items() if not str(v).strip()):
            parser.error(
                f"--corrections: {doc_id!r} supplies no value for {', '.join(blank)} — "
                "a blank cannot satisfy a required field"
            )
    return data


def _read_directory(root: Path) -> list[dict[str, str]]:
    """Load every document file under ``root``, sorted for a reproducible order."""
    paths = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in DOC_SUFFIXES)
    return [
        {"id": str(p.relative_to(root).with_suffix("")), "text": p.read_text(encoding="utf-8")}
        for p in paths
    ]


def _parse_confidence_policy(
    values: list[str] | None, parser: argparse.ArgumentParser
) -> ConfidencePolicy:
    """Turn repeated ``--min-confidence`` values into a scalar or a per-type policy.

    A bare number sets the threshold for every type; ``TYPE=NUMBER`` sets it for
    one. Mixing them is the point — a default, plus the types that have earned
    something different. When only a bare number is given the result stays a
    plain float, so the simple case never pays for the general one.
    """
    if not values:
        return DEFAULT_MIN_CONFIDENCE

    policy: dict[str, float] = {}
    for raw in values:
        doc_type, _, number = raw.rpartition("=")
        try:
            policy[doc_type or POLICY_DEFAULT_KEY] = float(number)
        except ValueError:
            parser.error(f"--min-confidence {raw!r} is not a NUMBER or a TYPE=NUMBER pair")

    resolved: ConfidencePolicy = (
        policy[POLICY_DEFAULT_KEY] if set(policy) == {POLICY_DEFAULT_KEY} else policy
    )
    try:
        return validate_confidence_policy(resolved)
    except ValueError as exc:
        parser.error(f"--min-confidence: {exc}")


def _collect_docs(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> list[dict[str, str]]:
    if args.file:
        path = Path(args.file)
        return [{"id": path.stem, "text": path.read_text(encoding="utf-8")}]
    if args.dir:
        root = Path(args.dir)
        if not root.is_dir():
            parser.error(f"--dir {args.dir!r} is not a directory")
        docs = _read_directory(root)
        if not docs:
            parser.error(f"no {'/'.join(DOC_SUFFIXES)} documents found under {args.dir!r}")
        return docs
    if args.samples:
        return load_samples()
    piped = sys.stdin.read()
    if not piped.strip():
        parser.error("provide --samples, --file PATH, --dir PATH, or pipe a document on stdin")
    return [{"id": "stdin", "text": piped}]


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="docpipeline",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--samples", action="store_true", help="run all bundled sample documents")
    source.add_argument("--file", help="path to a document to process")
    source.add_argument("--dir", help="directory of documents to process as a batch")
    parser.add_argument("--engine", default="rule", choices=["rule", "openai"])
    parser.add_argument("--json", action="store_true", dest="as_json", help="emit JSON output")
    parser.add_argument(
        "--metrics", action="store_true", help="report aggregate metrics for the run"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="documents to process concurrently (default: 1)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=f"ceiling on extraction passes per document (default: {DEFAULT_MAX_ATTEMPTS})",
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="print each pipeline node as it completes, instead of only the finished result",
    )
    parser.add_argument(
        "--calibrate",
        action="store_true",
        help="suggest a per-type --min-confidence fitted to this run's outcomes",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help=(
            "pause documents the retry loop could not complete and report the "
            "fields a human would have to supply"
        ),
    )
    parser.add_argument(
        "--corrections",
        metavar="PATH",
        help=(
            'JSON file of {"doc_id": {"field": "value"}} to hand back to paused '
            "documents; implies --review"
        ),
    )
    parser.add_argument(
        "--min-confidence",
        action="append",
        metavar="[TYPE=]VALUE",
        help=(
            "classifications below this confidence skip extraction and are "
            "flagged for review. Repeatable: a bare number sets the default, "
            "TYPE=NUMBER overrides one document type "
            f"(default: {DEFAULT_MIN_CONFIDENCE})"
        ),
    )
    args = parser.parse_args()

    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.max_attempts < 1:
        parser.error("--max-attempts must be >= 1")
    # Streaming is a live view of one document at a time. Interleaving several
    # documents' nodes would make the order meaningless, and JSON cannot be
    # emitted progressively without changing what --json means.
    if args.stream and args.as_json:
        parser.error("--stream is a live text view and cannot be combined with --json")
    if args.stream and args.workers > 1:
        parser.error("--stream processes one document at a time; --workers must be 1")
    # Supplying corrections without asking for review would silently ignore the
    # file, so the flag that does the work implies the mode it needs.
    args.review = args.review or bool(args.corrections)
    if args.review and args.stream:
        parser.error("--review pauses mid-run and cannot be combined with --stream")
    if args.review and args.workers > 1:
        parser.error("--review resumes documents one at a time; --workers must be 1")
    min_confidence = _parse_confidence_policy(args.min_confidence, parser)
    corrections = _load_corrections(args.corrections, parser) if args.corrections else {}

    docs = _collect_docs(args, parser)
    engine = get_engine(args.engine)
    requests: list[ReviewRequest] = []
    resolved: list[str] = []

    if args.review:
        results, elapsed, requests, resolved = _review_docs(
            docs, engine, args.max_attempts, min_confidence, corrections
        )
        metrics = summarize_batch(results, elapsed)
    elif args.stream:
        results, elapsed = _stream_docs(docs, engine, args.max_attempts, min_confidence)
        metrics = summarize_batch(results, elapsed)
    else:
        batch = run_batch(
            docs,
            engine=engine,
            max_attempts=args.max_attempts,
            min_confidence=min_confidence,
            workers=args.workers,
        )
        results, metrics = batch.results, batch.metrics
    suggestions = calibrate_thresholds(results, min_confidence) if args.calibrate else {}

    if args.as_json:
        serializable = [{k: v for k, v in r.items() if k != "raw_text"} for r in results]
        # With neither --metrics nor --calibrate the payload stays a bare list,
        # so existing consumers that index into it keep working.
        payload: Any = serializable
        if args.metrics or args.calibrate or args.review:
            payload = {"results": serializable}
            if args.metrics:
                payload["metrics"] = metrics.as_dict()
            if args.calibrate:
                payload["calibration"] = {k: v.as_dict() for k, v in suggestions.items()}
            if args.review:
                payload["review"] = {
                    "requests": [r.as_dict() for r in requests],
                    "resolved": resolved,
                }
        print(json.dumps(payload, indent=2, default=str))
    else:
        # A streamed run has already printed each document as it went.
        if not args.stream:
            for result in results:
                print(_render(result))
                print()
        flagged = sum(1 for r in results if r.get("status") == "needs_review")
        print(f"Processed {len(results)} document(s); {flagged} flagged for review.")
        if args.metrics:
            print()
            print(metrics.render())
            print()
            print(metrics.render_types())
        if args.review:
            print()
            print(render_review(requests, resolved))
        if args.calibrate:
            print()
            print(render_calibration(suggestions))


if __name__ == "__main__":
    main()
