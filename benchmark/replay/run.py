"""Replay one layout's derived writes, N events per bulk request, timed.

The timed window is every bulk request plus one refresh at the end (batch mode, as
in index_bulk). Speeds leave out the time spent reading the writes file. Indexes must
be fresh clones (reset.py): their counts are checked against the base- copies first,
and against derive's expected counts after.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from ingest.cli import add_data
from ingest.common import BULK_ERRORS, bulk_errors, timed_reads
from ingest.load.connect import client, save_result
from ingest.load.mappings import LAYOUTS
from ingest.paths import tier_dir

from .reset import BASE

# Elasticsearch refuses requests over 100 MB (http.max_content_length). This counts the
# documents only, and leaves room for the action lines
MAX_BYTES = 90_000_000


def batches(path: Path, batch_events: int) -> Iterator[tuple[list, int]]:
    """Yield (bulk operations, events) per `batch_events` events. Events with no
    writes count towards the batch, so every layout gets the same event batches. A
    batch over MAX_BYTES is split between two events, in the same order."""
    ops, events, size = [], 0, 0
    with open(path) as f:
        for position, line in enumerate(f, 1):
            event = json.loads(line)
            if ops and size + event["bytes"] > MAX_BYTES:
                yield ops, events
                ops, events, size = [], 0, 0
            for op in event["ops"]:
                ops += op  # action dict, then the source as a JSON string
            events += 1
            size += event["bytes"]
            if position % batch_events == 0:
                yield ops, events
                ops, events, size = [], 0, 0
    if events:
        yield ops, events


def replay(es, path: Path, indexes: list[str], batch_events: int) -> dict:
    events = requests = errors = 0
    first_errors: list[dict] = []
    waited = [0.0]
    start = time.perf_counter()
    for ops, n in timed_reads(batches(path, batch_events), waited):
        events += n
        if not ops:
            continue
        found = bulk_errors(es.bulk(operations=ops, filter_path=BULK_ERRORS))
        requests += 1
        errors += len(found)
        first_errors = (first_errors + found)[:3]
    refresh_start = time.perf_counter()
    es.indices.refresh(index=",".join(indexes))
    end = time.perf_counter()
    return {
        "events": events,
        "requests": requests,
        "errors": errors,
        "first_errors": first_errors,
        "seconds": round(end - start, 2),
        "refresh_seconds": round(end - refresh_start, 2),
        "read_seconds": round(waited[0], 2),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--layout", choices=LAYOUTS, required=True)
    p.add_argument("--tier", required=True)
    add_data(p, "replay")
    p.add_argument("--batch-events", type=int, default=1000)
    p.add_argument("--repetition", type=int, default=0)
    p.add_argument(
        "--warm-up",
        action="store_true",
        help="save nothing: the first replay on a cluster is slower than later ones",
    )
    p.add_argument("--env-file", type=Path)
    args = p.parse_args(argv)
    if args.batch_events < 1:
        p.error("--batch-events must be at least 1")

    writes = tier_dir(args.tier, "replay", args.data) / args.layout
    derived = json.loads((writes / "summary.json").read_text())
    expected = derived["expected_counts"]
    indexes = sorted(expected)
    if not all(i.startswith(f"{args.layout}-{args.tier}-") for i in indexes):
        sys.exit(f"Writes in {writes} are not for {args.layout} {args.tier}")

    es = client(args.env_file)
    for i in indexes:
        now, base = (es.count(index=x)["count"] for x in (i, BASE + i))
        if now != base:
            sys.exit(f"{i} has {now} docs, {BASE}{i} has {base}: run reset.py first")

    r = replay(es, writes / "writes.ndjson", indexes, args.batch_events)
    if args.warm_up:
        print(f"Warm-up: {r['events']:,} events, {r['errors']} errors, nothing saved")
        return 1 if r["errors"] else 0
    es.indices.put_settings(
        index=",".join(indexes), settings={"index": {"refresh_interval": None}}
    )
    counts = {i: es.count(index=i)["count"] for i in indexes}
    count_errors = {i: (counts[i], n) for i, n in expected.items() if counts[i] != n}

    # One sender: while it reads the next batch, Elasticsearch has nothing to do
    sending = r["seconds"] - r["read_seconds"]
    result = {
        "layout": args.layout,
        "tier": args.tier,
        "repetition": args.repetition,
        "batch_events": args.batch_events,
        **r,
        "events_per_s": round(r["events"] / sending, 1) if sending else None,
        "ops_per_s": round(derived["ops"] / sending, 1) if sending else None,
        "docs_per_s": round(derived["docs"] / sending, 1) if sending else None,
        "source_mb_per_s": (
            round(derived["bytes"] / 1e6 / sending, 2) if sending else None
        ),
        "write_amplification": {
            k: derived[k]
            for k in ("ops_per_event", "docs_per_event", "bytes_per_event")
        },
        "counts": counts,
        "count_errors": count_errors,
    }
    path = save_result(
        f"replay-{args.layout}-{args.tier}-r{args.repetition}", es, result
    )
    print(
        f"{args.layout}: {r['events']:,} events in {sending:.1f} s "
        f"({result['events_per_s'] or 0:,} events/s), {r['errors']} errors, "
        f"{len(count_errors)} count mismatches. Results: {path}"
    )
    return 1 if r["errors"] or count_errors else 0


if __name__ == "__main__":
    sys.exit(main())
