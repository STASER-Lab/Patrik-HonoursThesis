"""Reference data, and the fixed repositories the queries ask about.

Latency is timed on a small, a median and a large repository. Throughput draws from a
random sample. Both are picked once, from the 10 GB tier, and asked about again in the
larger tiers, which hold the same repositories. A change between tiers then comes from
the data around a repository, not from asking about another one. Each larger tier adds
its own largest repository, which shows the effect of a repository's size.
"""

from __future__ import annotations

import importlib
import json
import random
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path

from ingest.load.build_bulk import read_bucket, read_records, spill

CHILD_ENTITIES = ("issue", "pull_request", "comment", "review", "link")
QUERIES = ("q1", "q2", "q3", "q4", "q5", "q6", "q7", "q8")
# Q9 asks about every repository at once. It stands under this label and id
WHOLE_TIER = {"q9": ("all", 0)}
REPOSITORIES_FILE = Path(__file__).with_suffix(".json")
SHARED_TIER = "10gb"
LARGER_TIERS = ("100gb", "1tb")
SAMPLE_SIZE = 100
SAMPLE_SEED = 2024
# Records are read into memory about this many bytes of files at a time. In memory
# they take a few times more
BUCKET_BYTES = 2_000_000_000


class ReferenceData:
    """Records of `repo_ids` only, by entity and repository"""

    def __init__(
        self,
        records_dir: Path,
        repo_ids: set[int],
        read: Callable[[Path, str], Iterator[dict]] = read_records,
    ):
        self.records_dir = records_dir
        self.by_repo: dict[str, dict[int, list]] = {
            e: defaultdict(list) for e in CHILD_ENTITIES
        }
        for entity in CHILD_ENTITIES:
            for r in read(records_dir, entity):
                if r["repo_id"] in repo_ids:
                    self.by_repo[entity][r["repo_id"]].append(r)

    def records(self, entity: str, repo_id: int) -> list[dict]:
        return self.by_repo[entity][repo_id]


def repo_sizes(records_dir: Path) -> dict[int, int]:
    return {r["repo_id"]: r["events"] for r in read_records(records_dir, "repository")}


def _link_candidates(records_dir: Path) -> set[int]:
    """Repositories with a PR-to-issue link: only these can be informative for Q6
    and Q7"""
    return {
        r["repo_id"]
        for r in read_records(records_dir, "link")
        if r["target_type"] == "issue"
    }


def _bucket_count(records_dir: Path) -> int:
    files = (records_dir / f"{e}.ndjson" for e in CHILD_ENTITIES)
    return sum(f.stat().st_size for f in files) // BUCKET_BYTES + 1


def _candidate_data(
    records_dir: Path, candidates: set[int], buckets: int
) -> Iterator[tuple[set[int], ReferenceData]]:
    """The candidates' records, one bucket of repositories at a time. Each query asks
    about one repository, so buckets do not change any answer."""
    if buckets == 1:
        yield candidates, ReferenceData(records_dir, candidates)
        return
    with tempfile.TemporaryDirectory(prefix="buckets-", dir=records_dir) as tmp:
        dirs = spill(records_dir, Path(tmp), buckets, CHILD_ENTITIES, candidates)
        for i, bucket in enumerate(dirs):
            repo_ids = {r for r in candidates if r % buckets == i}
            yield repo_ids, ReferenceData(bucket, repo_ids, read_bucket)
            shutil.rmtree(bucket)


def eligible_repos(
    records_dir: Path, sizes: dict[int, int], buckets: int | None = None
) -> list[int]:
    """The repositories that are informative for every query, fewest events first. By
    default, the number of buckets follows the size of the records."""
    candidates = _link_candidates(records_dir)
    mods = [importlib.import_module(f"benchmark.queries.{q}") for q in QUERIES]
    eligible = []
    for repo_ids, data in _candidate_data(
        records_dir, candidates, buckets or _bucket_count(records_dir)
    ):
        eligible += [
            r
            for r in repo_ids
            if all(m.informative(m.reference(data, r)) for m in mods)
        ]
        del data  # or it stays in memory while the next bucket is read
    if not eligible:
        raise ValueError("no repository has an informative answer for every query")
    return sorted(eligible, key=lambda r: (sizes[r], r))


def pick_repos(tier: str, records_dir: Path, buckets: int | None = None) -> dict:
    """What `tier` adds to the repositories asked about: only its largest one for a
    larger tier, otherwise all of them."""
    sizes = repo_sizes(records_dir)
    eligible = eligible_repos(records_dir, sizes, buckets)
    if tier in LARGER_TIERS:
        repos = {"largest": eligible[-1]}
    else:
        repos = {
            "small": eligible[0],
            "median": eligible[len(eligible) // 2],
            "large": eligible[-1],
        }
    picks = {
        "repos": repos,
        "sizes": {label: sizes[r] for label, r in repos.items()},
        "eligible": len(eligible),
    }
    if tier not in LARGER_TIERS:
        n = min(SAMPLE_SIZE, len(eligible))
        picks["sample"] = sorted(random.Random(SAMPLE_SEED).sample(eligible, n))
    return picks


def _read_saved() -> dict:
    if not REPOSITORIES_FILE.exists():
        return {}
    return json.loads(REPOSITORIES_FILE.read_text())


def saved_repos(tier: str) -> dict:
    """`repos` (label to id, for latency) and `sample` (ids, for throughput)"""
    saved = _read_saved()
    needed = (SHARED_TIER, tier) if tier in LARGER_TIERS else (tier,)
    for t in needed:
        if t not in saved:
            raise SystemExit(f"No repositories picked for {t}: run check_answers on it")
    first = saved[needed[0]]
    repos = dict(first["repos"])
    if tier in LARGER_TIERS:
        # The same repository under two labels would be timed twice
        own = saved[tier]["repos"].items()
        repos |= {label: r for label, r in own if r not in repos.values()}
    return {"repos": repos, "sample": first["sample"]}


def load_or_pick(tier: str, records_dir: Path, repick: bool = False) -> dict:
    """Read the saved repositories for `tier`, or pick and save them. Saved picks
    keep every run on the same repositories. Repick after the tier's records change."""
    saved = _read_saved()
    if tier in LARGER_TIERS and SHARED_TIER not in saved:
        raise SystemExit(f"Pick the {SHARED_TIER} repositories first: {tier} uses them")
    if tier not in saved or repick:
        saved[tier] = pick_repos(tier, records_dir)
        REPOSITORIES_FILE.write_text(json.dumps(saved, indent=2) + "\n")
    return saved_repos(tier)
