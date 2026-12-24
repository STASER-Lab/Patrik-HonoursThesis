"""Create one layout's indexes and load its bulk files in fixed-size batches, timed.

Several clients send batches at the same time. With one, the cluster mostly waits for
the next batch, so the load would measure the client's round trips.
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

from ingest.paths import DATA, tier_dir, timed_reads

from .connect import client, save_result
from .mappings import LAYOUTS, index_definitions, index_name


def batches(path: Path, batch_docs: int):
    """Yield (operations, source bytes) per `batch_docs` documents. The file must
    alternate action and source lines. They are sent as they are: parsing them would
    add the client's work to the timed load."""
    ops, nbytes = [], 0
    with open(path, "rb") as f:
        for action, source in zip(f, f, strict=True):
            ops += [action.rstrip(b"\n"), source.rstrip(b"\n")]
            nbytes += len(ops[-1])
            if len(ops) == 2 * batch_docs:
                yield ops, nbytes
                ops, nbytes = [], 0
    if ops:
        yield ops, nbytes


def create_indexes(es, defs: dict, recreate: bool) -> None:
    for name, d in defs.items():
        if es.indices.exists(index=name):
            if not recreate:
                sys.exit(f"{name} already exists (use --recreate to replace it)")
            es.indices.delete(index=name)
        settings = {"index": {**d["settings"]["index"], "refresh_interval": "-1"}}
        es.indices.create(index=name, settings=settings, mappings=d["mappings"])


def load_index(es, index: str, path: Path, batch_docs: int, clients: int = 1) -> dict:
    """Batches can arrive in any order: every document in a file has its own id."""
    docs = errors = nbytes = 0
    first_errors: list = []

    def send(ops: list):
        return es.bulk(index=index, operations=ops, filter_path="errors,items.*.error")

    def collect(done: set[Future]) -> None:
        nonlocal errors
        for future in done:
            for item in future.result().get("items", ()):
                if err := next(iter(item.values())).get("error"):
                    errors += 1
                    if len(first_errors) < 3:
                        first_errors.append(err)

    waited = [0.0]
    start = time.perf_counter()
    with ThreadPoolExecutor(clients) as pool:
        sending: set[Future] = set()
        for ops, b in timed_reads(batches(path, batch_docs), waited):
            # At most `clients` batches are sent at once, and one more is in memory
            if len(sending) == clients:
                done, sending = wait(sending, return_when=FIRST_COMPLETED)
                collect(done)
            sending.add(pool.submit(send, ops))
            docs += len(ops) // 2
            nbytes += b
        collect(wait(sending).done)
    refresh_start = time.perf_counter()
    es.indices.refresh(index=index)
    seconds = time.perf_counter() - start
    mb = nbytes / 1e6
    return {
        "index": index,
        "docs": docs,
        "errors": errors,
        "first_errors": first_errors,
        "seconds": round(seconds, 2),
        "refresh_seconds": round(seconds - (refresh_start - start), 2),
        "read_seconds": round(waited[0], 2),
        "docs_per_s": round(docs / seconds) if seconds else None,
        "source_mb": round(mb, 1),
        "source_mb_per_s": round(mb / seconds, 2) if seconds else None,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--layout", choices=LAYOUTS, required=True)
    p.add_argument("--tier", required=True)
    p.add_argument(
        "--data",
        type=Path,
        default=DATA,
        help="folder holding <tier>/bulk, on a fast local disk when timing matters",
    )
    p.add_argument("--batch-docs", type=int, default=1000)
    p.add_argument(
        "--clients", type=int, default=16, help="batches sent at the same time"
    )
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--replicas", type=int, default=0)
    p.add_argument("--env-file", type=Path)
    p.add_argument("--recreate", action="store_true", help="replace existing indexes")
    args = p.parse_args(argv)
    if args.clients < 1:
        p.error("--clients must be at least 1")

    bulk_dir = tier_dir(args.tier, "bulk", args.data)
    files = sorted((bulk_dir / args.layout).glob("*.ndjson"))
    defs = index_definitions(args.layout, args.tier, args.shards, args.replicas)
    plan = [(index_name(args.layout, args.tier, f.stem), f) for f in files]
    for idx, path in plan:
        if idx not in defs:
            sys.exit(f"{path} has no index in layout {args.layout}")
    if missing := sorted(set(defs) - {idx for idx, _ in plan}):
        sys.exit(f"No bulk file in {bulk_dir / args.layout} for {missing}")

    es = client(args.env_file, connections=args.clients)
    create_indexes(es, defs, args.recreate)
    results = []
    for idx, path in plan:
        r = load_index(es, idx, path, args.batch_docs, args.clients)
        print(
            f"{r['index']:30} {r['docs']:>9,} docs {r['seconds']:>8.1f} s "
            f"{r['docs_per_s'] or 0:>8,} docs/s errors {r['errors']}"
        )
        results.append(r)
    es.indices.put_settings(
        index=",".join(defs), settings={"index": {"refresh_interval": None}}
    )
    for r in results:
        r["docs_counted"] = es.count(index=r["index"])["count"]

    total_docs = sum(r["docs"] for r in results)
    total_errors = sum(r["errors"] for r in results)
    mismatched = [r["index"] for r in results if r["docs_counted"] != r["docs"]]
    path = save_result(
        f"load-{args.layout}-{args.tier}",
        es,
        {
            "layout": args.layout,
            "tier": args.tier,
            "batch_docs": args.batch_docs,
            "clients": args.clients,
            "shards": args.shards,
            "replicas": args.replicas,
            "indexes": results,
            "total_docs": total_docs,
            "total_errors": total_errors,
            "count_mismatches": mismatched,
            "total_source_mb": round(sum(r["source_mb"] for r in results), 1),
        },
    )
    print(f"Total {total_docs:,} docs, {total_errors} errors. Results: {path}")
    if mismatched:
        print(f"Documents sent and counted differ in {mismatched}", file=sys.stderr)
    return 1 if total_errors or mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
