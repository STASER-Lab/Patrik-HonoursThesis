"""Check every layout's answer against the Python reference"""

from __future__ import annotations

import argparse
import importlib
import sys
import time
import traceback
from pathlib import Path

from benchmark.queries.common import EsqlRowLimit
from benchmark.repositories import (
    QUERIES,
    WHOLE_TIER,
    ReferenceData,
    load_or_pick,
)
from ingest.cli import add_layouts
from ingest.load.connect import client, save_result
from ingest.paths import tier_dir


def diff(expected, actual, limit: int = 3) -> str:
    """How two answers differ, with up to `limit` examples of each kind"""
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return f"expected {expected!r}, got {actual!r}"
    missing = [k for k in expected if k not in actual]
    extra = [k for k in actual if k not in expected]
    wrong = [
        (k, expected[k], actual[k])
        for k in expected
        if k in actual and expected[k] != actual[k]
    ]
    parts = [f"{len(expected)} expected keys"]
    for label, items in (("missing", missing), ("extra", extra), ("wrong", wrong)):
        if items:
            parts.append(f"{label} {len(items)} e.g. {items[:limit]}")
    return ". ".join(parts)


def run_one(query, layout: str, es, tier: str, repo_id: int, expected) -> dict:
    """Status is pass, fail, or limit: the layout hit the ES|QL row limit, so it
    cannot answer exactly."""
    try:
        start = time.perf_counter()
        actual, requests = getattr(query, layout)(es, tier, repo_id)
        ms = round((time.perf_counter() - start) * 1000, 1)
    except EsqlRowLimit as e:
        return {"status": "limit", "error": str(e)}
    except Exception as e:
        return {
            "status": "fail",
            "error": f"{type(e).__name__}: {e}",
            "trace": traceback.format_exc(limit=3),
        }
    result = {"status": "pass", "ms": ms, "requests": requests}
    if actual != expected:
        result |= {"status": "fail", "diff": diff(expected, actual)}
    return result


def report(row: dict) -> None:
    """Print one result, except for the sample's passes: there are hundreds, and the
    counts and the file have them"""
    is_sample = row["repo"] == "sample"
    if is_sample and row["status"] == "pass":
        return
    repo = f"sample {row['repo_id']}" if is_sample else row["repo"]
    detail = row.get("error") or row.get("diff")
    detail = detail or f"{row['requests']} req, {row['ms']} ms"
    status = row["status"].upper()
    print(f"{status:5} {row['query']} {repo:8} {row['layout']}  {detail}")


def to_check(picks: dict) -> list[tuple[str, int]]:
    """(label, repository) for each pick, then for the sample, every repository once"""
    named = list(picks["repos"].items())
    done = set(picks["repos"].values())
    return named + [("sample", r) for r in picks["sample"] if r not in done]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tier", required=True)
    p.add_argument("--queries", default=",".join([*QUERIES, *WHOLE_TIER]))
    p.add_argument(
        "--repos",
        default="auto",
        help="'auto' reads benchmark/repositories.json (picking and saving it "
        "if missing), or a comma-separated list of repo ids",
    )
    p.add_argument(
        "--repick", action="store_true", help="pick repositories again and save"
    )
    add_layouts(p)
    p.add_argument("--env-file", type=Path)
    args = p.parse_args(argv)

    records = tier_dir(args.tier, "records")
    if args.repos == "auto":
        picks = load_or_pick(args.tier, records, args.repick)
    else:
        ids = [int(x) for x in args.repos.split(",")]
        picks = {"repos": {f"repo{i}": r for i, r in enumerate(ids)}, "sample": []}
    repos = to_check(picks)
    print(f"Repositories: {picks['repos']}, and a sample of {len(picks['sample'])}")
    data = ReferenceData(records, {repo_id for _, repo_id in repos})
    es = client(args.env_file)

    results = []
    for name in args.queries.split(","):
        query = importlib.import_module(f"benchmark.queries.{name}")
        for label, repo_id in [WHOLE_TIER[name]] if name in WHOLE_TIER else repos:
            expected = query.reference(data, repo_id)
            for layout in args.layouts:
                row = {
                    "query": name,
                    "repo": label,
                    "repo_id": repo_id,
                    "layout": layout,
                    **run_one(query, layout, es, args.tier, repo_id, expected),
                }
                results.append(row)
                report(row)

    counts = {
        k: sum(r["status"] == k for r in results) for k in ("pass", "fail", "limit")
    }
    out = save_result(
        f"check-{args.tier}",
        es,
        {"tier": args.tier, **picks, "counts": counts, "results": results},
    )
    print(
        f"{counts['pass']} passed, {counts['fail']} failed, "
        f"{counts['limit']} hit the ES|QL row limit. Saved {out}"
    )
    return 1 if counts["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
