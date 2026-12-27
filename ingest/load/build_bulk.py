"""Write each layout's Elasticsearch bulk files from the entity records"""

from __future__ import annotations

import argparse
import gzip
import json
import shutil
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from ingest.cli import add_buckets, check_buckets
from ingest.paths import tier_dir
from ingest.transform.fold import ENTITIES, comment_key

from .mappings import LAYOUTS, S2_COPIED, S2_LINK_COPIED, THREAD, THREAD_ENTITIES

_KEY_FIELD = {
    "repository": "repo_id",
    "person": "person_id",
    "issue": "issue_key",
    "pull_request": "pr_key",
    "review": "review_id",
    "link": "link_key",
}


def record_key(entity: str, record: dict) -> str | int:
    """What identifies a record, as in Folder.records"""
    if entity == "comment":
        return comment_key(record["kind"], record["comment_id"])
    return record[_KEY_FIELD[entity]]


# Default index.mapping.nested_objects.limit. S3 documents above it are counted, not
# split, and Elasticsearch rejects them at load.
NESTED_LIMIT = 10_000


def read_records(records_dir: Path, entity: str) -> Iterator[dict]:
    with open(records_dir / f"{entity}.ndjson") as f:
        yield from map(json.loads, f)


def copy_parent(child: dict, parent: dict) -> dict:
    return child | {f"parent_{k}": parent.get(k) for k in S2_COPIED}


def copy_link_parents(link: dict, pr: dict, issue: dict | None) -> dict:
    issue = issue or {}
    return (
        link
        | {f"pr_{k}": pr.get(k) for k in S2_LINK_COPIED["pr"]}
        | {f"issue_{k}": issue.get(k) for k in S2_LINK_COPIED["issue"]}
    )


def spill(
    records_dir: Path,
    work: Path,
    buckets: int,
    entities: Iterable[str] = THREAD_ENTITIES,
    keep: set[int] | None = None,
) -> list[Path]:
    """Split entities into `buckets` gzip directories by repo_id. Every parent key lies
    in the child's repository, so this keeps families whole. `keep` limits them to some
    repositories."""
    dirs = [work / str(i) for i in range(buckets)]
    for d in dirs:
        d.mkdir(parents=True)
    for entity in entities:
        out = [
            gzip.open(d / f"{entity}.ndjson.gz", "wt", compresslevel=1) for d in dirs
        ]
        try:
            with open(records_dir / f"{entity}.ndjson") as f:
                for line in f:
                    repo_id = json.loads(line)["repo_id"]
                    if keep is None or repo_id in keep:
                        out[repo_id % buckets].write(line)
        finally:
            for g in out:
                g.close()
    return dirs


def read_bucket(bucket: Path, entity: str) -> Iterator[dict]:
    with gzip.open(bucket / f"{entity}.ndjson.gz", "rt") as f:
        yield from map(json.loads, f)


def documents(
    layout: str, records_dir: Path, buckets: int = 1, work: Path | None = None
) -> Iterator[tuple[str, str, dict]]:
    """Yield (index's entity, document id, document) for one layout.

    Document ids are the records' natural keys, so loading twice overwrites rather
    than duplicates. S2 holds every issue and PR of a bucket in memory, and S3 all their
    children. With buckets > 1 these entities are first spilled by repo_id to a
    temporary folder in `work` and each bucket is built alone.
    """
    if layout not in LAYOUTS:
        raise ValueError(layout)
    if buckets < 1:
        raise ValueError("buckets must be at least 1")

    plain = ENTITIES if layout in ("s1", "s4") else ("repository", "person")
    for entity in plain:
        for r in read_records(records_dir, entity):
            yield entity, str(record_key(entity, r)), r
    if layout in ("s1", "s4"):
        return
    if layout == "s5":
        for entity in THREAD_ENTITIES:
            for r in read_records(records_dir, entity):
                doc_id = s5_id(entity, record_key(entity, r))
                yield THREAD, doc_id, s5_document(entity, r)
        return

    linked = _s2_linked if layout == "s2" else _s3_linked
    if buckets == 1:
        yield from linked(lambda e: read_records(records_dir, e))
        return
    if work is None:
        raise ValueError("buckets > 1 needs a work directory")
    with tempfile.TemporaryDirectory(prefix="buckets-", dir=work) as tmp:
        for bucket in spill(records_dir, Path(tmp), buckets):
            yield from linked(lambda e, b=bucket: read_bucket(b, e))
            shutil.rmtree(bucket)


def _s2_linked(read: Callable[[str], Iterator[dict]]) -> Iterator[tuple]:
    issues = {r["issue_key"]: r for r in read("issue")}
    prs = {r["pr_key"]: r for r in read("pull_request")}
    for k, issue in issues.items():
        yield "issue", k, issue
    for k, pr in prs.items():
        yield "pull_request", k, pr
    for c in read("comment"):
        parents = prs if c["parent_type"] == "pr" else issues
        yield (
            "comment",
            record_key("comment", c),
            copy_parent(c, parents[c["parent_key"]]),
        )
    for r in read("review"):
        yield "review", str(r["review_id"]), copy_parent(r, prs[r["pr_key"]])
    for ln in read("link"):
        pr, issue = prs[ln["pr_key"]], issues.get(ln["issue_key"])
        yield "link", ln["link_key"], copy_link_parents(ln, pr, issue)


def _s3_linked(read: Callable[[str], Iterator[dict]]) -> Iterator[tuple]:
    comments, reviews, links = defaultdict(list), defaultdict(list), defaultdict(list)
    for c in read("comment"):
        comments[c["parent_type"], c["parent_key"]].append(c)
    for r in read("review"):
        reviews[r["pr_key"]].append(r)
    for ln in read("link"):
        links[ln["pr_key"]].append(ln)
    for issue in read("issue"):
        k = issue["issue_key"]
        yield "issue", k, s3_issue(issue, comments["issue", k])
    for pr in read("pull_request"):
        k = pr["pr_key"]
        yield "pull_request", k, s3_pr(pr, comments["pr", k], reviews[k], links[k])


def s3_issue(issue: dict, comments: list[dict]) -> dict:
    return issue | {"comments": sorted(comments, key=lambda x: x["created_at"])}


def s3_pr(pr: dict, comments: list, reviews: list, links: list) -> dict:
    return pr | {
        "comments": sorted(comments, key=lambda x: x["created_at"]),
        "reviews": sorted(reviews, key=lambda x: x["submitted_at"]),
        "links": sorted(links, key=lambda x: x["number"]),
    }


def s5_id(entity: str, k: str | int) -> str:
    """An issue and a PR, or a comment and a review, can have the same key"""
    return f"{entity}:{k}"


def s5_document(entity: str, record: dict) -> dict:
    """The record with its place in the parent-child relation"""
    if entity in ("issue", "pull_request"):
        return record | {"relation": {"name": entity}}
    parent, name = "pull_request", entity
    if entity == "comment":
        name = "pr_comment" if record["parent_type"] == "pr" else "issue_comment"
        parent = "pull_request" if record["parent_type"] == "pr" else "issue"
    parent_id = s5_id(parent, record["parent_key" if entity == "comment" else "pr_key"])
    return record | {"relation": {"name": name, "parent": parent_id}}


def bulk_target(doc_id: str, doc: dict) -> dict:
    """Where a bulk operation writes `doc`. S5 children go to their parent's shard."""
    parent = doc["relation"].get("parent") if "relation" in doc else None
    return {"_id": doc_id} | ({"routing": parent} if parent else {})


def nested_count(doc: dict) -> int:
    return sum(len(doc.get(key, [])) for key in ("comments", "reviews", "links"))


def write_bulk(
    layout: str,
    records_dir: Path,
    out_dir: Path,
    buckets: int = 1,
    work: Path | None = None,
) -> dict:
    out = out_dir / layout
    out.mkdir(parents=True, exist_ok=True)
    files, stats = {}, defaultdict(lambda: {"docs": 0, "bytes": 0})
    nested = {"max_per_doc": 0, "docs_over_limit": 0}
    try:
        for entity, doc_id, doc in documents(layout, records_dir, buckets, work or out):
            if entity not in files:
                files[entity] = open(out / f"{entity}.ndjson", "w")
            src = json.dumps(doc, ensure_ascii=False)
            files[entity].write(
                json.dumps({"index": bulk_target(doc_id, doc)}) + "\n" + src + "\n"
            )
            stats[entity]["docs"] += 1
            stats[entity]["bytes"] += len(src.encode())
            if layout == "s3":
                n = nested_count(doc)
                nested["max_per_doc"] = max(nested["max_per_doc"], n)
                nested["docs_over_limit"] += n > NESTED_LIMIT
    finally:
        for f in files.values():
            f.close()
    summary = {
        "layout": layout,
        "entities": dict(stats),
        "total_docs": sum(s["docs"] for s in stats.values()),
        "total_mb": round(sum(s["bytes"] for s in stats.values()) / 1e6, 1),
    }
    if layout == "s3":
        summary["nested"] = nested
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tier", required=True)
    p.add_argument("--layout", choices=LAYOUTS + ("all",), default="all")
    add_buckets(p)
    args = p.parse_args(argv)
    check_buckets(p, args)
    records = tier_dir(args.tier, "records")
    out = tier_dir(args.tier, "bulk")
    for layout in LAYOUTS if args.layout == "all" else (args.layout,):
        print(json.dumps(write_bulk(layout, records, out, args.buckets, args.work)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
