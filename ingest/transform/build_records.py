"""Transform GH Archive hourly files into one NDJSON file per entity"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

from ingest.paths import require_repo_list, tier_dir

from .fold import ENTITIES, Folder
from .links import add_links
from .screen import Screen
from .validate import Validator, get


def accepted(
    files: Iterable[Path],
    keep: set[int] | None,
    screen: Screen,
    validate: Validator,
    counts: Counter[str],
) -> Iterator[dict]:
    """Steps 1 to 3. The repository screen runs before validation, so rejection
    counts describe the kept repositories only."""
    for ev in screen(files):
        if keep is not None:
            if (repo_id := get(ev, "repo.id")) is None:
                counts["no_repo_id"] += 1
                continue
            if repo_id not in keep:
                counts["outside_repo_list"] += 1
                continue
        if validate(ev):
            yield ev


def drop_forks(folder: Folder) -> Counter[str]:
    """Remove fork repositories and their records. People are kept: they may be
    active in other repositories."""
    forks = {
        rid: r["events"]
        for rid, r in folder.records["repository"].items()
        if r["is_fork"]
    }
    if forks:
        for entity in ("repository", "issue", "pull_request", "comment", "review"):
            table = folder.records[entity]
            for k in [k for k, r in table.items() if r["repo_id"] in forks]:
                del table[k]
    return Counter(repos=len(forks), events=sum(forks.values()))


def fold(events: Iterable[dict]) -> tuple[Folder, dict, Counter[str]]:
    """Steps 4 and 5. Forks are dropped before linking, so no link enters a fork."""
    folder = Folder()
    for ev in events:
        folder.add(ev)
    forks = drop_forks(folder)
    return folder, add_links(folder), forks


def _authored(folder: Folder) -> Counter[str]:
    return Counter(
        "bot" if r["author_is_bot"] else "human"
        for entity in ("issue", "pull_request", "comment", "review")
        for r in folder.records[entity].values()
    )


def run(
    files: Iterable[Path],
    keep: set[int] | None,
    out: Path,
    buckets: int = 1,
    work: Path | None = None,
) -> dict:
    """Write one NDJSON file per entity to `out` and return the summary.

    Accepted events are spilled to `buckets` files by repository id and each bucket
    is folded alone, so memory holds one bucket. This is exact because no record or
    link spans repositories. People do, so each keeps its latest version across
    buckets. The spilled files go to a temporary folder in `work` (default `out`).
    """
    screen, validate, counts = Screen(), Validator(), Counter()
    start = time.perf_counter()
    out.mkdir(parents=True, exist_ok=True)
    records, links, authored, forks = Counter(), Counter(), Counter(), Counter()
    raw: Counter[int] = Counter()  # each repository's event bytes
    raw_kept = 0
    people: dict[int, tuple] = {}
    with tempfile.TemporaryDirectory(prefix="buckets-", dir=work or out) as tmp:
        paths = [Path(tmp) / f"{i}.ndjson.gz" for i in range(buckets)]
        spill = [gzip.open(p, "wb", compresslevel=1) for p in paths]
        try:
            for ev in accepted(files, keep, screen, validate, counts):
                # GH Archive's own format, so its length is the event's raw size
                text = json.dumps(ev, separators=(",", ":"), ensure_ascii=False)
                line = text.encode("utf-8", "surrogatepass")
                repo_id = ev["repo"]["id"]
                raw[repo_id] += len(line)
                spill[repo_id % buckets].write(line + b"\n")
        finally:
            for f in spill:
                f.close()

        outputs = {e: open(out / f"{e}.ndjson", "w") for e in ENTITIES if e != "person"}
        try:
            for path in paths:
                with gzip.open(path, "rb") as f:
                    folder, bucket_links, bucket_forks = fold(map(json.loads, f))
                path.unlink()
                links.update(bucket_links)
                forks.update(bucket_forks)
                authored.update(_authored(folder))
                # Forks are gone from the folder by now
                raw_kept += sum(raw[r] for r in folder.records["repository"])
                for entity, f in outputs.items():
                    for rec in folder.records[entity].values():
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        records[entity] += 1
                for pid, rec in folder.records["person"].items():
                    version = folder.versions[("person", pid)]
                    if version >= people.get(pid, (("", -1),))[0]:
                        people[pid] = (version, rec)
        finally:
            for f in outputs.values():
                f.close()

    with open(out / "person.ndjson", "w") as f:
        for _, rec in people.values():
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    records["person"] = len(people)

    total = authored["bot"] + authored["human"]
    return {
        "seconds": round(time.perf_counter() - start, 1),
        "events_unparseable": screen.counts["unparseable"],
        "events_other_types": screen.counts["other_types"],
        "events_no_repo_id": counts["no_repo_id"],
        "events_outside_repo_list": counts["outside_repo_list"],
        "events_rejected": dict(validate.rejected),
        "events_accepted": validate.accepted,
        "raw_mb": round(raw_kept / 1e6, 1),
        "forks_dropped": {"repos": forks["repos"], "events": forks["events"]},
        "records": {e: records[e] for e in ENTITIES},
        "links": dict(links),
        "authored_records": {
            "total": total,
            "bot": authored["bot"],
            "bot_share": round(authored["bot"] / total, 4) if total else None,
        },
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--tier", required=True)
    p.add_argument("--out", type=Path, help="default: data/<tier>/records")
    p.add_argument(
        "--repos", type=Path, help="file of repository ids to keep (one per line)"
    )
    p.add_argument(
        "--buckets",
        type=int,
        default=1,
        help="fold N repository buckets one at a time to bound memory",
    )
    p.add_argument(
        "--work",
        type=Path,
        help="existing folder for temporary files (default: the output folder)",
    )
    args = p.parse_args(argv)
    if args.buckets < 1:
        p.error("--buckets must be at least 1")
    if args.work and not args.work.is_dir():
        p.error(f"--work is not an existing folder: {args.work}")
    require_repo_list(p, args.tier, args.repos)

    files = sorted(args.folder.glob("*.json.gz"))
    if not files:
        print(f"No *.json.gz files in {args.folder}", file=sys.stderr)
        return 1
    out = args.out or tier_dir(args.tier, "records")
    keep = {int(x) for x in args.repos.read_text().split()} if args.repos else None

    summary = {
        "files": len(files),
        "repo_list": str(args.repos) if args.repos else None,
        "buckets": args.buckets,
        **run(files, keep, out, args.buckets, args.work),
    }
    text = json.dumps(summary, indent=2)
    (out / "summary.json").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
