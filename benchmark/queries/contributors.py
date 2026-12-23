"""Each person's activity times in a repository: issues, PRs, comments and reviews by
humans in the window, as sorted epoch seconds per author id
"""

from __future__ import annotations

from collections import defaultdict

from .common import (
    composite_all,
    in_window,
    index_name,
    parse_time,
    window_filter,
)


def epoch(value) -> int:
    """Seconds from an ISO timestamp or from epoch milliseconds (aggregation keys)"""
    if isinstance(value, (int, float)):
        return int(value // 1000)
    return int(parse_time(value).timestamp())


def _add(times: dict, rec: dict, field: str = "created_at") -> None:
    if not rec["author_is_bot"] and in_window(rec[field]):
        times[rec["author_id"]].add(epoch(rec[field]))


def _finish(times: dict) -> dict:
    return {p: sorted(t) for p, t in times.items()}


def reference(data, repo_id: int) -> dict:
    times: dict = defaultdict(set)
    for entity, field in (
        ("issue", "created_at"),
        ("pull_request", "created_at"),
        ("comment", "created_at"),
        ("review", "submitted_at"),
    ):
        for r in data.records(entity, repo_id):
            _add(times, r, field)
    return _finish(times)


def flat_indexes(es, layout: str, tier: str, repo_id: int):
    """For layouts with one index per entity: S1 and S2"""
    times: dict = defaultdict(set)
    requests = 0
    created = ",".join(
        index_name(layout, tier, e) for e in ("issue", "pull_request", "comment")
    )
    for index, field in (
        (created, "created_at"),
        (index_name(layout, tier, "review"), "submitted_at"),
    ):
        buckets, n = composite_all(
            es,
            index,
            {
                "bool": {
                    "filter": [
                        {"term": {"repo_id": repo_id}},
                        {"term": {"author_is_bot": False}},
                        window_filter(field),
                    ]
                }
            },
            [
                {"who": {"terms": {"field": "author_id"}}},
                {"t": {"terms": {"field": field}}},
            ],
            {},
        )
        requests += n
        for b in buckets:
            times[b["key"]["who"]].add(epoch(b["key"]["t"]))
    return _finish(times), requests


def nested(es, tier: str, repo_id: int, page: int = 1000):
    """For S3, where comments and reviews are nested in their parent. One request
    aggregates all three, and is repeated only for those with more pages."""
    fields = {"own": "created_at", "comments": "created_at", "reviews": "submitted_at"}
    times: dict = defaultdict(set)
    requests = 0
    after: dict = dict.fromkeys(fields)
    while after:
        resp = es.search(
            index=",".join(
                index_name("s3", tier, e) for e in ("issue", "pull_request")
            ),
            size=0,
            query={"term": {"repo_id": repo_id}},
            aggs={k: _nested_agg(k, fields[k], after[k], page) for k in after},
        )
        requests += 1
        more = {}
        for k in after:
            found = resp["aggregations"][k]["human"]["c"]
            for b in found["buckets"]:
                times[b["key"]["who"]].add(epoch(b["key"]["t"]))
            if len(found["buckets"]) == page:
                more[k] = found["after_key"]
        after = more
    return _finish(times), requests


def _nested_agg(path: str, field: str, after: dict | None, page: int) -> dict:
    """Each human's activity times in the issues and PRs themselves ("own") or in the
    children nested under `path`"""
    prefix = "" if path == "own" else f"{path}."
    composite = {
        "size": page,
        "sources": [
            {"who": {"terms": {"field": f"{prefix}author_id"}}},
            {"t": {"terms": {"field": f"{prefix}{field}"}}},
        ],
    }
    if after:
        composite["after"] = after
    human = {
        "filter": {
            "bool": {
                "filter": [
                    {"term": {f"{prefix}author_is_bot": False}},
                    window_filter(f"{prefix}{field}"),
                ]
            }
        },
        "aggs": {"c": {"composite": composite}},
    }
    # Both kinds hold {"human": ...}: every document matches, or its nested children
    scope = (
        {"filter": {"match_all": {}}} if path == "own" else {"nested": {"path": path}}
    )
    return scope | {"aggs": {"human": human}}
