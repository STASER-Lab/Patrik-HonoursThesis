"""Each person's activity times in a repository: issues, PRs, comments and reviews by
humans in the window, as sorted epoch seconds per author id
"""

from __future__ import annotations

from collections import defaultdict

from .common import (
    PAGE,
    all_of,
    composite,
    in_repo,
    in_window,
    index_names,
    parse_time,
    window_filter,
)

# The field that says when each kind of record was written
WRITTEN_AT = {
    "issue": "created_at",
    "pull_request": "created_at",
    "comment": "created_at",
    "review": "submitted_at",
}


def epoch(value) -> int:
    """Seconds from an ISO timestamp or from epoch milliseconds (aggregation keys)"""
    if isinstance(value, (int, float)):
        return int(value // 1000)
    return int(parse_time(value).timestamp())


def _finish(times: dict) -> dict:
    return {p: sorted(t) for p, t in times.items()}


def reference(data, repo_id: int) -> dict:
    times: dict = defaultdict(set)
    for entity, field in WRITTEN_AT.items():
        for r in data.records(entity, repo_id):
            if not r["author_is_bot"] and in_window(r[field]):
                times[r["author_id"]].add(epoch(r[field]))
    return _finish(times)


def activity(es, layout: str, tier: str, repo_id: int, page: int = PAGE):
    """`reference` from S1, S2, S3 or S5, as (answer, requests). One request aggregates
    all kinds of activity, and is repeated only for those with more pages."""
    if layout == "s3":  # comments and reviews are nested in their parent
        fields = {"": "created_at", "comments": "created_at", "reviews": "submitted_at"}
    else:  # only reviews have a submitted_at, and they have no created_at
        fields = {"": "created_at", "reviews": "submitted_at"}
    entities = ("issue", "pull_request") if layout == "s3" else tuple(WRITTEN_AT)
    times: dict = defaultdict(set)
    requests = 0
    after: dict = dict.fromkeys(fields)
    while after:
        resp = es.search(
            index=index_names(layout, tier, *entities),
            size=0,
            query=in_repo(repo_id),
            aggs={
                kind or "own": _activity_agg(
                    kind if layout == "s3" else "", fields[kind], after[kind], page
                )
                for kind in after
            },
        )
        requests += 1
        more = {}
        for kind in after:
            found = resp["aggregations"][kind or "own"]["human"]["c"]
            for b in found["buckets"]:
                times[b["key"]["who"]].add(epoch(b["key"]["t"]))
            if len(found["buckets"]) == page:
                more[kind] = found["after_key"]
        after = more
    return _finish(times), requests


def _activity_agg(path: str, field: str, after: dict | None, page: int) -> dict:
    """Each human's times in `field`, of the documents themselves or of the children
    nested under `path`"""
    prefix = f"{path}." if path else ""
    keys = {"who": f"{prefix}author_id", "t": f"{prefix}{field}"}
    human = {
        "filter": all_of(
            {"term": {f"{prefix}author_is_bot": False}},
            window_filter(f"{prefix}{field}"),
        ),
        "aggs": {"c": {"composite": composite(keys, page, after)}},
    }
    # Both hold {"human": ...}: every document matches, or its nested children
    scope = {"nested": {"path": path}} if path else {"filter": {"match_all": {}}}
    return scope | {"aggs": {"human": human}}
