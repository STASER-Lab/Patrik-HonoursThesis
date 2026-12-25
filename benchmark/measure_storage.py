"""Measure each layout's index storage as loaded and after force-merging to one segment

Size as loaded depends on when Elasticsearch last merged, so only the merged size is
comparable between layouts and runs. Merging rewrites the indexes, so a campaign runs
this before copying them: queries and replays then start from merged indexes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ingest.cli import add_layouts
from ingest.load.connect import client, save_result
from ingest.load.mappings import index_definitions
from ingest.paths import tier_dir


def store_stats(es, indexes: list[str]) -> dict[str, dict]:
    """Sizes of the segments that searches use, primaries only.

    Right after a merge, the index's own store size (`disk_mb`) can still count the old
    segments' files, so it is recorded only as a check."""
    names = ",".join(indexes)
    disk = es.indices.stats(index=names, metric="store")["indices"]
    segments = es.indices.segments(index=names)["indices"]
    out = {}
    for name in indexes:
        shards = segments[name]["shards"]  # by shard number, as text
        primaries = [
            [g for g in copy["segments"].values() if g["search"]]
            for number in sorted(shards, key=int)
            for copy in shards[number]
            if copy["routing"]["primary"]
        ]
        sizes = [sum(g["size_in_bytes"] for g in shard) for shard in primaries]
        disk_bytes = disk[name]["primaries"]["store"]["size_in_bytes"]
        out[name] = {
            "store_mb": round(sum(sizes) / 1e6, 1),
            "disk_mb": round(disk_bytes / 1e6, 1),
            "segments": sum(len(shard) for shard in primaries),
            "lucene_docs": sum(g["num_docs"] for shard in primaries for g in shard),
            "primary_shards_mb": [round(size / 1e6, 1) for size in sizes],
        }
    return out


def measure(es, indexes: list[str]) -> dict[str, dict]:
    names = ",".join(indexes)
    before = store_stats(es, indexes)
    es.indices.forcemerge(index=names, max_num_segments=1, wait_for_completion=True)
    es.indices.refresh(index=names)
    after = store_stats(es, indexes)
    return {n: {"as_loaded": before[n], "merged": after[n]} for n in indexes}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tier", required=True)
    add_layouts(p)
    p.add_argument("--env-file", type=Path)
    args = p.parse_args(argv)

    es = client(args.env_file)
    # The raw events behind the records: one size to compare every layout with
    records = json.loads((tier_dir(args.tier, "records") / "summary.json").read_text())
    report = {"tier": args.tier, "raw_mb": records.get("raw_mb"), "layouts": {}}
    for layout in args.layouts:
        sizes = measure(es, list(index_definitions(layout, args.tier)))
        total = round(sum(v["merged"]["store_mb"] for v in sizes.values()), 1)
        report["layouts"][layout] = {"indexes": sizes, "total_store_mb_merged": total}
        print(f"{layout}: {total:>8} MB merged")
        for name, size in sizes.items():
            loaded, merged = size["as_loaded"], size["merged"]
            print(
                f"   {name:24} loaded {loaded['store_mb']:>7} MB "
                f"/ {loaded['segments']:>3} seg  ->  merged {merged['store_mb']:>7} MB"
            )
    print(f"Saved {save_result(f'storage-{args.tier}', es, report)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
