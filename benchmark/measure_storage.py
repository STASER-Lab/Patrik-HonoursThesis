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

from ingest.load.connect import client, save_result
from ingest.load.mappings import LAYOUTS, index_definitions
from ingest.paths import tier_dir


def store_stats(es, indexes: list[str]) -> dict[str, dict]:
    """Sizes of the segments that searches use, primaries only.

    Right after a merge, the index's own store size (`disk_mb`) can still count the old
    segments' files, so it is recorded only as a check."""
    names = ",".join(indexes)
    disk = es.indices.stats(index=names, metric="store")["indices"]
    shards = es.indices.segments(index=names)["indices"]
    out = {}
    for name in indexes:
        primaries = [
            [g for g in copy["segments"].values() if g["search"]]
            for _, copies in sorted(
                shards[name]["shards"].items(), key=lambda kv: int(kv[0])
            )
            for copy in copies
            if copy["routing"]["primary"]
        ]
        sizes = [sum(g["size_in_bytes"] for g in shard) for shard in primaries]
        out[name] = {
            "store_mb": round(sum(sizes) / 1e6, 1),
            "disk_mb": round(
                disk[name]["primaries"]["store"]["size_in_bytes"] / 1e6, 1
            ),
            "segments": sum(len(shard) for shard in primaries),
            "lucene_docs": sum(g["num_docs"] for shard in primaries for g in shard),
            "primary_shards_mb": [round(size / 1e6, 1) for size in sizes],
        }
    return out


def measure(es, indexes: list[str], force_merge: bool = True) -> dict[str, dict]:
    before = store_stats(es, indexes)
    if not force_merge:
        return {n: {"as_loaded": before[n]} for n in indexes}
    es.options(request_timeout=3600).indices.forcemerge(
        index=",".join(indexes), max_num_segments=1, wait_for_completion=True
    )
    es.indices.refresh(index=",".join(indexes))
    after = store_stats(es, indexes)
    return {n: {"as_loaded": before[n], "merged": after[n]} for n in indexes}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--layouts", default=",".join(LAYOUTS))
    p.add_argument("--tier", required=True)
    p.add_argument("--env-file", type=Path)
    p.add_argument("--no-force-merge", action="store_true")
    args = p.parse_args(argv)

    es = client(args.env_file)
    key = "as_loaded" if args.no_force_merge else "merged"
    # The raw events behind the records: one size to compare every layout with
    records = json.loads((tier_dir(args.tier, "records") / "summary.json").read_text())
    report = {"tier": args.tier, "raw_mb": records.get("raw_mb"), "layouts": {}}
    for s in args.layouts.split(","):
        names = list(index_definitions(s, args.tier))
        m = measure(es, names, force_merge=not args.no_force_merge)
        total = round(sum(v[key]["store_mb"] for v in m.values()), 1)
        report["layouts"][s] = {"indexes": m, f"total_store_mb_{key}": total}
        print(f"{s}: {total:>8} MB ({key})")
        for n, v in m.items():
            a = v["as_loaded"]
            line = f"   {n:24} loaded {a['store_mb']:>7} MB / {a['segments']:>3} seg"
            if "merged" in v:
                line += f"  ->  merged {v['merged']['store_mb']:>7} MB"
            print(line)
    print(f"Saved {save_result(f'storage-{args.tier}', es, report)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
