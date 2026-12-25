"""Write Rally's track parameters for one tier and one repetition"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

from benchmark.repositories import QUERIES, WHOLE_TIER, saved_repos
from ingest.load.connect import RESULTS_DIR
from ingest.load.mappings import LAYOUTS

# (warm-up runs, timed runs) at most, for what takes seconds per query: a larger tier's
# own largest repository, and the query over the whole tier. They still give p90, which
# the read score uses, but not p99 (Rally reports it from 100 runs)
MOST_RUNS = {"largest": (20, 50), "all": (5, 20)}


def rotated(layouts: tuple[str, ...], repetition: int) -> tuple[str, ...]:
    k = repetition % len(layouts)
    return layouts[k:] + layouts[:k]


def latest_check(
    tier: str, repo_ids: Iterable[int], layouts: tuple[str, ...], results_dir: Path
) -> tuple[Path, dict[tuple[str, str, int], str]]:
    """Newest check_answers result that covers every query, repository and the
    layouts being timed, with its status per (query, layout, repo_id)."""
    needed = {(q, s, r) for q in QUERIES for s in layouts for r in repo_ids}
    needed |= {(q, s, r) for q, (_, r) in WHOLE_TIER.items() for s in layouts}
    for path in sorted(results_dir.glob(f"check-{tier}-*.json"), reverse=True):
        results = json.loads(path.read_text())["results"]
        status = {(x["query"], x["layout"], x["repo_id"]): x["status"] for x in results}
        if needed <= status.keys():
            return path, status
    raise SystemExit(f"No complete check_answers result for tier {tier!r}")


def combinations(
    repos: dict[str, int],
    status: dict[tuple[str, str, int], str],
    layouts: tuple[str, ...],
    repetition: int,
) -> list[dict]:
    failed = sorted(k for k, s in status.items() if s == "fail" and k[1] in layouts)
    if failed:
        raise SystemExit(f"check_answers has failures, not timing them: {failed}")
    asked = [(q, label, r) for q in QUERIES for label, r in repos.items()]
    asked += [(q, label, r) for q, (label, r) in WHOLE_TIER.items()]
    return [
        {"query": q, "repo": label, "repo_id": repo_id, "layout": s}
        for q, label, repo_id in asked
        for s in rotated(layouts, repetition)
        if status[(q, s, repo_id)] == "pass"
    ]


def common_mix(
    sample: list[int],
    status: dict[tuple[str, str, int], str],
    layouts: tuple[str, ...],
) -> tuple[list[dict], list[tuple[str, int]]]:
    """The (query, sampled repository) pairs that every layout passed, and the rest.
    Throughput sends this one mix to every layout. Otherwise a layout that cannot
    answer a hard query would skip it and look faster."""
    mix, left_out = [], []
    for q in QUERIES:
        for r in sample:
            if all(status[q, s, r] == "pass" for s in layouts):
                mix.append({"query": q, "repo_id": r})
            else:
                left_out.append((q, r))
    if not mix:
        raise SystemExit(f"No query and repository that all of {layouts} passed")
    return mix, left_out


def runs(repo: str, warmup: int, iterations: int) -> dict[str, int]:
    most = MOST_RUNS.get(repo, (warmup, iterations))
    return {"warmup": min(warmup, most[0]), "iterations": min(iterations, most[1])}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--tier", required=True)
    p.add_argument("--repetition", type=int, default=0)
    p.add_argument(
        "--layouts",
        default=",".join(LAYOUTS),
        help="comma-separated layouts to time (default: all). Each must be "
        "verified by check_answers",
    )
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--warmup", type=int, default=20, help="latency warm-up runs")
    p.add_argument("--iterations", type=int, default=200, help="latency runs")
    p.add_argument("--clients", type=int, default=8, help="throughput clients")
    p.add_argument("--throughput-warmup", type=int, default=60, help="seconds")
    p.add_argument("--throughput-time", type=int, default=180, help="seconds")
    args = p.parse_args(argv)

    layouts = tuple(args.layouts.split(","))
    unknown = [s for s in layouts if s not in LAYOUTS]
    if unknown:
        raise SystemExit(f"Unknown layouts {unknown}, expected some of {LAYOUTS}")

    picks = saved_repos(args.tier)
    repos, sample = picks["repos"], picks["sample"]
    check, status = latest_check(
        args.tier, {*repos.values(), *sample}, layouts, RESULTS_DIR
    )
    combos = combinations(repos, status, layouts, args.repetition)
    mix, left_out = common_mix(sample, status, layouts)
    limited = sorted(
        (q, s, label)
        for q in QUERIES
        for s in layouts
        for label, r in repos.items()
        if status[q, s, r] == "limit"
    )

    order = rotated(layouts, args.repetition)
    track_params = {
        "tier": args.tier,
        "combos": [c | runs(c["repo"], args.warmup, args.iterations) for c in combos],
        "layouts": list(order),
        "mix": mix,
        "seed": args.repetition,
        "clients": args.clients,
        "throughput_warmup": args.throughput_warmup,
        "throughput_time": args.throughput_time,
    }
    args.out.write_text(json.dumps(track_params, indent=2))
    print(f"Verified by {check}")
    print(f"{len(combos)} combinations, layouts in order {order}")
    if limited:
        print(f"Not timed (ES|QL row limit): {limited}")
    print(f"Throughput mix: {len(mix)} pairs that every layout passed")
    if left_out:
        print(f"Left out of the mix for every layout: {left_out}")
    print(f"Saved {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
