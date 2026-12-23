"""Reset one layout's indexes to the untouched 2024 state before each replay.

--prepare (once, after loading): write-block each index and clone it to
base-<index>, which stays write-blocked, has no replicas and is never replayed on.
With --recreate it replaces existing base- copies. Without it, it refuses.
Default (before every repetition): delete the layout's indexes and clone them back
from base-, with --replicas replicas and refresh off. Clones hard-link segment files,
so primaries take seconds and little disk. Replicas are full copies.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ingest.load.connect import client
from ingest.load.mappings import LAYOUTS, index_definitions

BASE = "base-"
# Clone keeps the source's settings, including its write block, but not
# number_of_replicas, so reset sets both on every clone. The request cache is turned
# off here too, for indexes restored from snapshots older than that setting
CLONE_SETTINGS = {
    "index.requests.cache.enable": False,
    "index.refresh_interval": "-1",
    "index.blocks.write": None,
}


def names(layout: str, tier: str) -> list[str]:
    return list(index_definitions(layout, tier))


def _clone(es, source: str, target: str, settings: dict) -> None:
    es.indices.clone(index=source, target=target, settings=settings)
    health = es.cluster.health(index=target, wait_for_status="green", timeout="30m")
    if health["timed_out"]:
        sys.exit(f"{target} is still {health['status']} after 30 minutes, not green")


def prepare(es, indexes: list[str], recreate: bool = False) -> None:
    existing = [BASE + i for i in indexes if es.indices.exists(index=BASE + i)]
    if existing and not recreate:
        sys.exit(f"Already prepared: {existing} (use --recreate to replace them)")
    if missing := [i for i in indexes if not es.indices.exists(index=i)]:
        sys.exit(f"No index to copy for {missing}")
    for i in existing:
        es.indices.delete(index=i)
    for i in indexes:
        es.indices.put_settings(index=i, settings={"index.blocks.write": True})
        _clone(es, i, BASE + i, {"index.number_of_replicas": 0})


def reset(es, indexes: list[str], replicas: int = 0) -> None:
    if missing := [i for i in indexes if not es.indices.exists(index=BASE + i)]:
        sys.exit(f"No base copy for {missing}: run with --prepare first")
    for i in indexes:
        if es.indices.exists(index=i):
            es.indices.delete(index=i)
        _clone(es, BASE + i, i, CLONE_SETTINGS | {"index.number_of_replicas": replicas})


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--layout", choices=LAYOUTS, required=True)
    p.add_argument("--tier", required=True)
    p.add_argument("--prepare", action="store_true", help="make the base- copies")
    p.add_argument(
        "--recreate", action="store_true", help="--prepare replaces old base- copies"
    )
    p.add_argument("--replicas", type=int, default=0, help="not used by --prepare")
    p.add_argument("--env-file", type=Path)
    args = p.parse_args(argv)

    es = client(args.env_file)
    indexes = names(args.layout, args.tier)
    start = time.perf_counter()
    if args.prepare:
        prepare(es, indexes, args.recreate)
    else:
        reset(es, indexes, args.replicas)
    seconds = round(time.perf_counter() - start, 1)
    counts = {i: es.count(index=i)["count"] for i in indexes}
    print(json.dumps({"prepare": args.prepare, "seconds": seconds, "counts": counts}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
