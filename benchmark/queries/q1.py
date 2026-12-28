"""Q1: issues and PRs opened per month in a repository (single-entity baseline)"""

from __future__ import annotations

from collections import defaultdict

from .common import (
    all_of,
    in_repo,
    in_window,
    index_name,
    index_names,
    per_month,
    relation,
    window_filter,
)

informative = bool


def _empty() -> dict:
    return defaultdict(lambda: {"issues": 0, "prs": 0})


def _shape(counts: dict) -> dict:
    return dict(sorted(counts.items()))


def _kind(index: str) -> str:
    return "issues" if index.endswith("-issue") else "prs"


def reference(data, repo_id: int) -> dict:
    counts = _empty()
    for kind, entity in (("issues", "issue"), ("prs", "pull_request")):
        for r in data.records(entity, repo_id):
            if in_window(r["created_at"]):
                counts[r["created_at"][:7]][kind] += 1
    return _shape(counts)


def _dsl(es, layout: str, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_names(layout, tier, "issue", "pull_request"),
        size=0,
        query=all_of(in_repo(repo_id), window_filter("created_at")),
        aggs={
            "by_index": {
                "terms": {"field": "_index", "size": 2},
                "aggs": {"per_month": per_month("created_at")},
            }
        },
    )
    counts = _empty()
    for b in resp["aggregations"]["by_index"]["buckets"]:
        for m in b["per_month"]["buckets"]:
            counts[m["key_as_string"]][_kind(b["key"])] = m["doc_count"]
    return _shape(counts), 1


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s1", tier, repo_id)


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s2", tier, repo_id)


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s3", tier, repo_id)


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s4", tier, repo_id)  # needs no join, so no ES|QL


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_name("s5", tier, "issue"),
        size=0,
        query=all_of(
            in_repo(repo_id),
            window_filter("created_at"),
            relation("issue", "pull_request"),
        ),
        aggs={
            "by_kind": {
                "terms": {"field": "relation", "size": 2},
                "aggs": {"per_month": per_month("created_at")},
            }
        },
    )
    counts = _empty()
    for b in resp["aggregations"]["by_kind"]["buckets"]:
        kind = "issues" if b["key"] == "issue" else "prs"
        for m in b["per_month"]["buckets"]:
            counts[m["key_as_string"]][kind] = m["doc_count"]
    return _shape(counts), 1
